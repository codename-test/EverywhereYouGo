# 外部集成 API（集成密钥 + 请求签名）

> **只讲程序集成。** 用浏览器 Cookie 会话调写接口属于 WebUI 内部路径，v1.3.3 起需要 `X-CSRF-Token`；
> 脚本一律走本文的集成密钥（无需 cookie，也不受 CSRF 影响）。
外部程序可以：**读取 EGo 已配置的组件** → **组装出一条完整的转发流（数据源）** → **按 trace_id 核对投递结果**。
鉴权用「集成密钥」：一把 `key_id` + `secret` 一对凭据，请求必须带 HMAC-SHA256 签名。

## 1. 签发密钥

系统设置 → 外部集成密钥 → 填名称、勾选权限范围（scope）→ 生成。
**secret 只显示一次**，请立即保存。泄露就用「轮换」（key_id 不变，secret 换新）。

## 2. 权限范围（scope）

| scope | 能做 | 端点 |
|---|---|---|
| `read:components` | 读组件目录（解析器/模板/通道 id 与类型） | `GET /api/config` |
| `read:health` | 健康检查 | `GET /api/health` |
| `read:delivery` | 按 trace_id 核对投递结果（脱敏） | `GET /api/delivery/<trace_id>` |
| `source:create` | 创建完整转发流 | `POST /api/sources/full` |
| `source:update` | 改数据源 | `PUT /api/sources/<id>` |
| `source:delete` | 删数据源 | `DELETE /api/sources/<id>` |
| `template:create` | 建模板 | `POST /api/templates` |
| `template:update` | 改模板 | `PUT /api/templates/<id>` |

上表的 `read:components` 等是**协议标识符**（存进数据库、出现在调用参数里，不翻译）；
WebUI 的「权限范围」勾选框显示的是它们的本地化说明，对应关系以本表为准。

**故意不开放**（只能在 WebUI 里做）：解析器/通道插件上传（等于远程执行代码）、通道凭据（token/webhook）、备份与恢复、系统设置、日志与消息管理。集成密钥也不能登录换取 WebUI 会话。

## 3. 签名规范

请求头：

```
X-EGo-Key-Id:    <key_id>
X-EGo-Timestamp: <unix 秒>
X-EGo-Nonce:     <随机串，窗口内不可重复>
X-EGo-Signature: <hex(hmac_sha256(secret, StringToSign))>
```

`StringToSign` 用换行拼 6 段（**末尾不加换行**）：

```
key_id
timestamp
nonce
METHOD            (大写，如 POST)
/path?query       (带 query 时一并签名)
sha256_hex(body)  (无 body 时取空字节串的摘要：e3b0c442…)
```

时间窗 ±120 秒；nonce 在窗口内只能用一次（防重放）。

## 4. 例：取组件目录（GET，无 body）

```bash
EGO=http://192.168.2.2:50001
KEY_ID=xxxxxxxxxxxxxxxx; SECRET=xxxxxxxx

TS=$(date +%s); NONCE=$(openssl rand -hex 12); P=/api/config
BODYHASH=$(printf '' | sha256sum | cut -d" " -f1)
SIG=$(printf "%s\n%s\n%s\n%s\n%s\n%s" "$KEY_ID" "$TS" "$NONCE" "GET" "$P" "$BODYHASH" \
      | openssl dgst -sha256 -hmac "$SECRET" -hex | sed "s/^.*= //")

curl -s "$EGO$P" -H "X-EGo-Key-Id: $KEY_ID" -H "X-EGo-Timestamp: $TS" \
          -H "X-EGo-Nonce: $NONCE" -H "X-EGo-Signature: $SIG"
```

## 5. 例：组装完整转发流（POST）

```bash
BODY='{"name":"NAS 告警流","slug":"nas-alert","parser_id":3,
       "bindings":[{"channel_id":1,"template_id":1,"priority":10}]}'
TS=$(date +%s); NONCE=$(openssl rand -hex 12); P=/api/sources/full
BODYHASH=$(printf "%s" "$BODY" | sha256sum | cut -d" " -f1)
SIG=$(printf "%s\n%s\n%s\n%s\n%s\n%s" "$KEY_ID" "$TS" "$NONCE" "POST" "$P" "$BODYHASH" \
      | openssl dgst -sha256 -hmac "$SECRET" -hex | sed "s/^.*= //")

curl -s -X POST "$EGO$P" -H "Content-Type: application/json" \
          -H "X-EGo-Key-Id: $KEY_ID" -H "X-EGo-Timestamp: $TS" \
          -H "X-EGo-Nonce: $NONCE" -H "X-EGo-Signature: $SIG" -d "$BODY"
```

返回 `201 {"status":"ok","id":42,"slug":"nas-alert","parser_id":3,"bindings":[…]}`。
一次请求会同时建好数据源 + 绑定（解析器与模板、通道都用 `GET /api/config` 里的 id 引用）；
端口监听建失败会**整体回滚**，不会留下半条流。

## 6. 例：核对投递

```bash
curl -s "$EGO/api/delivery/<trace_id>" -H "X-EGo-Key-Id: …" -H "X-EGo-Timestamp: …" \
          -H "X-EGo-Nonce: …" -H "X-EGo-Signature: …"
```

返回 `status`、逐通道结果（`ch_name/ch_type/channel_id/ok/error/deferred/defer_seconds`）、
还在排队的任务、死信记录。**不含**原始 webhook 内容（raw_body/msg_json）与通道凭据。

## 7. Python 客户端（零依赖）

```python
import hashlib, hmac, json, time, urllib.request, urllib.error, secrets

class EGoClient:
    def __init__(self, base, key_id, secret):
        self.base, self.key_id, self.secret = base.rstrip("/"), key_id, secret

    def _sign(self, method, target, body):
        ts, nonce = str(int(time.time())), secrets.token_hex(12)
        msg = "\n".join([self.key_id, ts, nonce, method, target,
                       hashlib.sha256(body).hexdigest()])
        sig = hmac.new(self.secret.encode(), msg.encode(), hashlib.sha256).hexdigest()
        return {"X-EGo-Key-Id": self.key_id, "X-EGo-Timestamp": ts,
                "X-EGo-Nonce": nonce, "X-EGo-Signature": sig}

    def call(self, method, path, payload=None):
        raw = b"" if payload is None else json.dumps(payload).encode()
        req = urllib.request.Request(self.base + path, data=raw or None, method=method)
        req.add_header("Content-Type", "application/json")
        for k, v in self._sign(method, path, raw).items():
            req.add_header(k, v)
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            body = json.loads(e.read() or b"{}")
            if body.get("error_code") == "missing_scope":
                print("缺少权限范围:", body.get("required_scope"))
            return e.code, body

c = EGoClient("http://192.168.2.2:50001", "KEY_ID", "SECRET")
status, cfg = c.call("GET", "/api/config")
pid = next(p["id"] for p in cfg["parsers"] if p["name"] == "Emby Webhook")
cid, tid = cfg["channels"][0]["id"], cfg["templates"][0]["id"]
status, res = c.call("POST", "/api/sources/full", {
    "name": "NAS 告警流", "slug": "nas-alert", "parser_id": pid,
    "bindings": [{"channel_id": cid, "template_id": tid}]})
```

## 8. 错误语义

**`error` 是给人看的文案，会按请求的语言偏好本地化**（session / `Cookie: lang=en`；无偏好时默认中文）。实测同一 401：

```
无 Cookie        -> {"error":"未授权","error_code":"unauthorized"}
Cookie: lang=en  -> {"error":"Unauthorized","error_code":"unauthorized"}
```

所以程序一律看 `status` + `error_code`，不要匹配 `error` 文本。

| 情况 | 状态码 | `error_code` | 附带字段 |
|---|---|---|---|
| 缺签名头 / 签名不符 / 时间超窗 / nonce 重复 / 密钥停用或过期 | 401 | `unauthorized` | 具体原因只写服务端日志，不进响应 |
| 端点不对集成密钥开放（解析器/插件上传、通道凭据、备份等） | 403 | `endpoint_not_exposed` | — |
| 密钥缺少该端点的权限范围 | 403 | `missing_scope` | `required_scope`（如 `source:create`） |
| slug / 名称冲突 | 409 | — | `error`: `slug already exists` |
