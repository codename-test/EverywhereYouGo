#!/usr/bin/python3
# -*- coding: UTF-8 -*-
"""api_keys.py — 外部集成密钥：签发、验签、scope 判定

用户裁定（1.3.3「API 完善」三步）：
  - **K1** = `key_id` + `secret` 一对，请求带 HMAC-SHA256 签名；
  - **严格模式**：集成调用方必须签名，不接受裸 secret；
  - scope 细分（“分细一点不是坏事”）；
  - **代码上传类端点（parsers / channel_plugins）永不纳入 scope** ——
    只能在 WebUI（session）里用，后续再给 WebUI 本身加鉴权。

零第三方依赖：只用 stdlib `hashlib` / `hmac` / `secrets`。

⚠ 为什么 secret 明文入库（不是哈希）：HMAC 是对称签名，服务端必须能重算
  签名才能验签 → secret 必须可还原。缓解措施：读接口一律只回显掩码，明文
  只在签发那一刻返回一次；与现有 channels.config 里 token 明文入库的现状一致。
  若要「服务端只存哈希」，必须换成非对称（Ed25519），那要引入 cryptography 依赖。

签名规范（客户端照此实现，/docs 里有 curl 示例）：
    StringToSign =
        key_id + "\n" + timestamp + "\n" + nonce + "\n"
      + METHOD + "\n" + request_target + "\n" + sha256_hex(raw_body)
    X-EGo-Signature: hex( HMAC_SHA256(secret, StringToSign) )
  请求头：X-EGo-Key-Id / X-EGo-Timestamp(unix 秒) / X-EGo-Nonce / X-EGo-Signature
  request_target = path [+ "?" + query]；无 body 时对空字节串取摘要。
"""

import hashlib
import hmac
import re
import secrets
import time

import db
import log

# 时间窗：容忍客户端与服务器 ±120s 时钟差；超出即拒绝（配合 nonce 防重放）
TIMESTAMP_WINDOW = 120
# nonce 保留时长：必须 ≥ 2×时间窗，否则窗口边缘的重放挡不住
NONCE_TTL = 300

KEY_ID_BYTES = 8       # key_id = 16 位 hex
SECRET_BYTES = 32      # secret = 43 字符 url-safe base64

# ── 细粒度 scope ──
SCOPES = {
    "read:components": "读组件目录（GET /api/config）",
    "read:health":     "读健康检查（GET /api/health）",
    "read:delivery":   "按 trace_id 核对投递结果（GET /api/delivery/<id>，脱敏）",
    "source:create":   "组装完整转发流（POST /api/sources/full）",
    "source:update":   "改数据源（PUT /api/sources/<id>）",
    "source:delete":   "删数据源（DELETE /api/sources/<id>）",
    "template:create": "建模板（POST /api/templates）",
    "template:update": "改模板（PUT /api/templates/<id>）",
}

# 批量别名：签发时展开成细粒度集合，库里只存展开后的规范值
SCOPE_ALIASES = {
    "read": ("read:components", "read:health", "read:delivery"),
    "assemble": ("source:create", "source:update", "source:delete",
                 "template:create", "template:update"),
}

# 端点 → 所需 scope。未列出的端点对集成密钥一律 403（默认拒绝）。
# 故意不含：/api/parsers*、/api/channel_plugins*（上传=远程执行代码，WebUI 专属）、
#            /api/channels*（含密钥）、/api/backup|restore|import、/api/settings、
#            /api/logs、/api/messages（管理员运维面）。
_SCOPE_ROUTES = (
    ("GET",    re.compile(r"^/api/config$"),                    "read:components"),
    ("GET",    re.compile(r"^/api/health$"),                    "read:health"),
    ("GET",    re.compile(r"^/api/delivery/[A-Za-z0-9_-]+$"),   "read:delivery"),
    ("POST",   re.compile(r"^/api/sources/full$"),              "source:create"),
    ("PUT",    re.compile(r"^/api/sources/\d+$"),               "source:update"),
    ("DELETE", re.compile(r"^/api/sources/\d+$"),              "source:delete"),
    ("POST",   re.compile(r"^/api/templates$"),                 "template:create"),
    ("PUT",    re.compile(r"^/api/templates/\d+$"),            "template:update"),
)

# 请求头名（大小写不敏感由 werkzeug 处理）
H_KEY_ID = "X-EGo-Key-Id"
H_TS = "X-EGo-Timestamp"
H_NONCE = "X-EGo-Nonce"
H_SIG = "X-EGo-Signature"


# ──────────────── scope ────────────────

def canonical_scopes(raw):
    """把 scope 输入（list 或逗号串，含别名）展开成排序后的规范列表。

    未知 scope 抛 ValueError —— 宁可签发时失败，也不要签发出一个
    “看起来有权限其实没权限”的密钥。
    """
    if raw is None:
        raw = []
    if isinstance(raw, str):
        items = [s.strip() for s in raw.split(",")]
    elif isinstance(raw, (list, tuple, set)):
        items = [str(s).strip() for s in raw]
    else:
        raise ValueError("scopes must be a list or comma-separated string")

    out = set()
    for item in items:
        if not item:
            continue
        low = item.lower()
        if low in SCOPE_ALIASES:
            out.update(SCOPE_ALIASES[low])
        elif low in SCOPES:
            out.add(low)
        else:
            raise ValueError("unknown scope: %s" % item)
    return sorted(out)


def scopes_of(row):
    """从密钥行取 scope 集合。"""
    return {s for s in (row.get("scopes") or "").split(",") if s}


def has_scope(row, scope):
    return scope in scopes_of(row)


def required_scope(method, path):
    """返回该请求所需 scope；None = 该端点不对集成密钥开放。"""
    m = (method or "").upper()
    for meth, rx, scope in _SCOPE_ROUTES:
        if meth == m and rx.match(path or ""):
            return scope
    return None


# ──────────────── 签发 / 吊销 ────────────────

def mask(secret):
    """掩码显示：只留头 4 位与尾 4 位。"""
    s = secret or ""
    if len(s) <= 12:
        return "*" * len(s)
    return "%s****%s" % (s[:4], s[-4:])


def generate(name, scopes=None, expires_days=None):
    """签发一把集成密钥，返回 (行 dict, 明文 secret)。

    明文 secret 只在这里返回一次；库里存明文（验签需要），
    但所有读接口走脱敏查询，绝不回显。
    """
    scope_list = canonical_scopes(scopes)
    if not scope_list:
        raise ValueError("scopes cannot be empty")
    key_id = secrets.token_hex(KEY_ID_BYTES)
    secret = secrets.token_urlsafe(SECRET_BYTES)
    expires_at = None
    if expires_days:
        days = int(expires_days)
        if days <= 0:
            raise ValueError("expires_days must be positive")
        expires_at = _utc_after(days * 86400)
    row_id = db.create_api_key(key_id, name, secret, ",".join(scope_list), expires_at)
    log.logger.info("API key issued: key_id=%s name=%s scopes=%s expires=%s",
                    key_id, name, ",".join(scope_list), expires_at or "-")
    return {"id": row_id, "key_id": key_id, "name": name,
            "scopes": scope_list, "expires_at": expires_at}, secret


def _utc_after(seconds):
    import datetime
    return (datetime.datetime.utcnow() + datetime.timedelta(seconds=seconds)).strftime(
        "%Y-%m-%d %H:%M:%S")


# ──────────────── 验签 ────────────────

def string_to_sign(key_id, timestamp, nonce, method, target, body):
    return "\n".join([
        key_id, str(timestamp), nonce, (method or "").upper(), target,
        hashlib.sha256(body or b"").hexdigest(),
    ])


def sign(secret, key_id, timestamp, nonce, method, target, body):
    """客户端侧同款实现（测试与文档示例都用它）。"""
    msg = string_to_sign(key_id, timestamp, nonce, method, target, body)
    return hmac.new(secret.encode("utf-8"), msg.encode("utf-8"), hashlib.sha256).hexdigest()


def request_target(request):
    """签名里的 request_target：path（带 query 时一并纳入，防参数篡改）。"""
    qs = request.query_string.decode("utf-8", "replace")
    return request.path + ("?" + qs if qs else "")


def verify(request):
    """校验一个集成请求。返回 (key_row, error_or_None)。

    失败一律返回 (None, 原因)；调用方据此 401/403，且不外泄密钥是否存在
    的细节给未鉴权方（日志里记全，响应里给通用原因）。
    """
    key_id = (request.headers.get(H_KEY_ID) or "").strip()
    ts = (request.headers.get(H_TS) or "").strip()
    nonce = (request.headers.get(H_NONCE) or "").strip()
    sig = (request.headers.get(H_SIG) or "").strip()

    if not (key_id and ts and nonce and sig):
        return None, "missing signature headers"
    if len(nonce) > 64 or len(sig) > 128 or len(key_id) > 64:
        return None, "malformed signature headers"

    row = db.get_api_key_by_key_id(key_id)
    if not row:
        return None, "unknown key_id"
    if not row.get("enabled"):
        return None, "key revoked"
    if row.get("expires_at") and row["expires_at"] < _utc_now_str():
        return None, "key expired"

    try:
        ts_val = int(ts)
    except ValueError:
        return None, "timestamp must be unix seconds"
    if abs(int(time.time()) - ts_val) > TIMESTAMP_WINDOW:
        return None, "timestamp out of window"

    # 先验签、再占 nonce：否则知道 key_id 的人能用错误签名往 api_nonces 灌行，
    # 还会把合法调用正要用的 nonce 提前占掉（真请求反被判重放）。
    expect = sign(row["secret"], key_id, ts, nonce,
                  request.method, request_target(request), request.get_data())
    if not hmac.compare_digest(expect, sig):
        log.logger.warning("API key %s: signature mismatch on %s %s",
                           key_id, request.method, request.path)
        return None, "bad signature"

    # api_nonces 主键是 (key_id, nonce)，INSERT OR IGNORE 即原子占位
    if not db.claim_api_nonce(key_id, nonce):
        return None, "nonce already used (replay?)"

    db.touch_api_key(key_id)
    return row, None


def _utc_now_str():
    import datetime
    return datetime.datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")
