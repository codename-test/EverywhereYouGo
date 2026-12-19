#!/usr/bin/python3
# -*- coding: UTF-8 -*-
"""api/auth.py — 登录/登出"""

import hmac
import ipaddress
import math
import secrets
import os
import time
import threading
import i18n
import log
import auth_users
from flask import (Blueprint, request, session, redirect, render_template,
                     current_app, jsonify, g, make_response)

auth_bp = Blueprint("auth", __name__)


# ── 登录暴力破解防护：按桶计数 + 递增锁定 ──
_login_lock = threading.Lock()
_login_fails = {}      # bucket -> [失败时间戳]（只在固定计数窗口内统计）
_lockouts = {}         # bucket -> 解锁时间戳
_strikes = {}          # bucket -> (连续触发次数, 记录过期时间)
_LOGIN_MAX_FAILS = 5           # IP 维度：窗口内 5 次即锁
_ACCOUNT_MAX_FAILS = 15        # 账号维度阈值更高（见下面的区别说明）
_LOGIN_WINDOW = 300            # 计数窗口固定 300s，不随触发次数拉长
_LOGIN_BASE_LOCKOUT = 300      # 第 1 次触发锁 300s，之后 600/1200… 递增
_LOGIN_MAX_LOCKOUT = 3600      # 递增上限（1 小时）
_STRIKE_TTL = 3600             # 锁解除后 1h 内再犯算「连续触发」，否则归零
_LOGIN_MAX_KEYS = 10000        # 防 dict 无限增长

# 桶名：ip:<地址> / user:<账号> / pwme:<账号>
# 两类桶的语义必须不同（否则错误口令就能把别人的账号锁死 = 账号拒绝服务）：
#   ip:   真的拒绝登录（含正确口令），因为来源可疑；
#   user:/pwme: 只加重对**错误凭据**的惩罚——正确口令永远能登录。
# 渐进式锁定：计数窗口固定，锁定时长按「连续触发次数」翻倍，且从最后一次失败起算；
# 触发后清空计数，避免每个请求都重新触发导致永远解不了锁。


def throttle_blocked(bucket, max_fails=None):
    # 阈值运行时取模块常量：默认参数会在定义时绑死，改常量/测试都失效
    if max_fails is None:
        max_fails = _LOGIN_MAX_FAILS
    now = time.time()
    with _login_lock:
        until = _lockouts.get(bucket, 0)
        if now < until:
            return True
        fails = [t for t in _login_fails.get(bucket, []) if now - t < _LOGIN_WINDOW]
        _login_fails[bucket] = fails
        if len(fails) < max_fails:
            return False
        prev, exp = _strikes.get(bucket, (0, 0))
        strikes = prev + 1 if exp > now else 1
        lockout = min(_LOGIN_MAX_LOCKOUT, _LOGIN_BASE_LOCKOUT * (2 ** (strikes - 1)))
        _strikes[bucket] = (strikes, fails[-1] + lockout + _STRIKE_TTL)
        _lockouts[bucket] = fails[-1] + lockout      # 从最后一次失败起算
        _login_fails[bucket] = []                    # 触发后清零
        log.logger.warning("throttle: bucket=%s locked=%ds strikes=%d", bucket, lockout, strikes)
        return True


def throttle_retry_after(bucket):
    now = time.time()
    with _login_lock:
        # 向上取整：Retry-After 往下取整会让客户端提前重试，也便于断言
        return max(0, int(math.ceil(_lockouts.get(bucket, 0) - now)))


def throttle_hit(bucket):
    now = time.time()
    with _login_lock:
        if len(_login_fails) > _LOGIN_MAX_KEYS:
            for k in [k for k, v in _login_fails.items() if not v]:
                del _login_fails[k]
            for k in [k for k, until in _lockouts.items() if until < now]:
                del _lockouts[k]
            for k in [k for k, (_s, exp) in _strikes.items() if exp < now]:
                del _strikes[k]
        _login_fails.setdefault(bucket, []).append(now)


def throttle_clear(bucket):
    with _login_lock:
        _login_fails.pop(bucket, None)
        _lockouts.pop(bucket, None)
        _strikes.pop(bucket, None)



def reset_throttle():
    """清空全部限流状态（测试与运维排障用）。"""
    with _login_lock:
        _login_fails.clear()
        _lockouts.clear()
        _strikes.clear()

def _login_throttled(ip):
    return throttle_blocked("ip:" + ip)


def _login_record_fail(ip):
    throttle_hit("ip:" + ip)


def _login_clear(ip):
    throttle_clear("ip:" + ip)


def _safe_next(nxt):
    """只允许站内相对跳转，防开放重定向（review #1）。"""
    if not nxt or not nxt.startswith("/"):
        return "/"
    if nxt.startswith("//") or nxt.startswith("/\\"):
        return "/"
    return nxt


# ── 客户端 IP：X-Forwarded-For 默认不可信（v1.3.3 安全加固）──
_trusted_nets = None
_trusted_raw = None
_xff_warned = False

def _trusted_proxies():
    """EGO_TRUSTED_PROXIES：逗号分隔 IP/CIDR。默认空 = 不信任任何转发头。"""
    global _trusted_nets, _trusted_raw
    raw = os.getenv("EGO_TRUSTED_PROXIES", "").strip()
    if raw != _trusted_raw:
        _trusted_raw = raw
        nets = []
        for item in [x.strip() for x in raw.split(",") if x.strip()]:
            try:
                nets.append(ipaddress.ip_network(item if "/" in item else item + "/32", strict=False))
            except ValueError:
                log.logger.error("EGO_TRUSTED_PROXIES 忽略无法解析的条目: %s", item)
        _trusted_nets = nets
    return _trusted_nets or []

def _is_trusted(addr):
    try:
        ip = ipaddress.ip_address(addr)
    except ValueError:
        return False
    return any(ip in n for n in _trusted_proxies())

def client_ip():
    """只有直连方是可信代理时才读 X-Forwarded-For，并从右往左取第一个不可信地址。

    直连方不可信时客户端自带的 XFF 一律忽略——伪造该头就能换掉限流桶，
    登录锁定与改口令限流都会形同虚设。"""
    remote = request.remote_addr or "?"
    xff = request.headers.get("X-Forwarded-For", "")
    global _xff_warned
    if not _is_trusted(remote):
        if xff and not _xff_warned:
            _xff_warned = True
            log.logger.warning("检测到 X-Forwarded-For 但 EGO_TRUSTED_PROXIES 未配置：按 remote_addr 计数；反代部署请配置可信代理")
        return remote
    hops = [h.strip() for h in xff.split(",") if h.strip()]
    for hop in reversed(hops):
        if not _is_trusted(hop):
            return hop
    return hops[0] if hops else remote

def _client_ip():  # 兼容旧调用点
    return client_ip()


def _mode():
    """disabled=后门 | setup=还没有口令（引导模式）| strict=必须口令登录"""
    if current_app.config.get("EGO_AUTH_DISABLED"):
        return "disabled"
    import auth_users
    return "strict" if auth_users.password_exists(force=True) else "setup"


@auth_bp.route("/login", methods=["GET"])
def login_page():
    if session.get("role") or session.get("authenticated"):
        return redirect("/")
    if _mode() == "disabled":
        resp = redirect("/")            # 后门模式不需要登录
        resp.headers["X-EGo-Auth"] = "disabled"
        return resp
    return render_template("login.html", title=i18n._("login.title"), error=None,
                           mode=_mode(), has_token=bool(getattr(current_app, "auth_token", "")),
                           lang=i18n.get_lang())


@auth_bp.route("/login", methods=["POST"])
def login_action():
    # P0-2 边界：带 Bearer 头的是 API 调用方，禁止经 /login 换交互式 session，
    # 以免持集成 token 的程序登录后绕过 guard 的写限制。人工登录走表单，无此头。
    if request.headers.get("Authorization", "").startswith("Bearer "):
        return jsonify({"error": "API token cannot establish a web session"}), 403
    # 集成密钥同理：能验签通过不等于能拿交互式 session，
    # 否则可以直接绕开 scope 限制去用 WebUI 专属端点（如上传解析器）。
    # 注意：/login 在鉴权白名单里，中间件不会为它设置 g.ego_key，
    # 所以这里直接看头——带 X-EGo-Key-Id 的请求一律不许登录。
    if request.headers.get("X-EGo-Key-Id"):
        return jsonify({"error": "integration key cannot establish a web session"}), 403
    ip = client_ip()
    uname = (request.form.get("username") or "").strip().lower()
    # 只有 IP 桶能在认证前拒绝；账号桶留到凭据确认失败之后再罚（否则错误口令可锁死他人账号）
    if _login_throttled(ip):
        resp = make_response(render_template("login.html", title=i18n._("login.title"),
                                             error=i18n._("login.too_many_attempts"),
                                             mode=_mode(), lang=i18n.get_lang()), 429)
        resp.headers["Retry-After"] = str(max(1, throttle_retry_after("ip:" + ip)))
        return resp

    mode = _mode()
    action = (request.form.get("action") or "login").strip()
    nxt = _safe_next(request.args.get("next", "/"))

    def _ok(none=False):
        _login_clear(ip)
        if not session.get("csrf"):
            session["csrf"] = secrets.token_hex(16)   # CSRF token 随会话签发
        if uname:
            throttle_clear("user:" + uname)
        return redirect(nxt)

    # 引导模式：还没有任何口令 —— 允许“先进去用”，但会话不持久（关掉浏览器就要再点一次）
    if action == "enter":
        if mode != "setup":
            _login_record_fail(ip)
            return render_template("login.html", title=i18n._("login.title"),
                                   error=i18n._("login.password_required"),
                                   mode=mode, lang=i18n.get_lang()), 401
        session.permanent = False          # 关键：不启用 24h 持久会话 → “每次都登录”
        session["role"] = "admin"         # 与 1.3.2 的全开姿态一致
        session["username"] = ""
        session["auth_kind"] = "setup"      # 显式身份来源（无账号 id）
        log.logger.warning("setup-mode login (no password set yet) from %s — set a password to lock it down", ip)
        return _ok()

    # 引导模式：自助设置第一个管理员口令（设完立刻进入严格模式）
    if action == "setup":
        if mode != "setup":
            _login_record_fail(ip)
            return render_template("login.html", title=i18n._("login.title"),
                                   error=i18n._("login.setup_done"),
                                   mode=mode, lang=i18n.get_lang()), 403
        import auth_users
        username = (request.form.get("username") or "").strip()
        password = request.form.get("password") or ""
        try:
            if len(password) < auth_users.PW_MIN_LEN:
                raise ValueError("password too short (min %d)" % auth_users.PW_MIN_LEN)
            if len(password) > auth_users.PW_MAX_LEN:
                raise ValueError("password too long (max %d)" % auth_users.PW_MAX_LEN)
            uid = auth_users.create_user(username or "admin", password, "admin")
        except ValueError as e:
            _login_record_fail(ip)
            return render_template("login.html", title=i18n._("login.title"),
                                   error=str(e), mode=mode, lang=i18n.get_lang()), 400
        session.permanent = True
        session["role"] = "admin"
        session["username"] = username or "admin"
        session["auth_kind"] = "user"
        _rec = auth_users.session_user(uid)
        if _rec:
            session["uid"] = _rec["id"]
            session["sv"] = _rec["session_version"]
        log.logger.warning("first admin account created id=%s name=%s via setup page", uid, username or "admin")
        return _ok()

    # 兼容 1.3.2：全局 token 登录（管理员级）
    token = request.form.get("token", "")
    auth_token = current_app.auth_token
    if auth_token and hmac.compare_digest(token, auth_token):
        session.permanent = True
        session["authenticated"] = True
        session["role"] = "admin"
        session["auth_kind"] = "token"     # 全局 token：无账号 id，不受 session_version 撤销
        return _ok()

    # 账号口令登录
    import auth_users
    user = auth_users.authenticate(request.form.get("username", ""),
                                   request.form.get("password", ""))
    if user:
        session.permanent = True
        session["role"] = user["role"]
        session["username"] = user["username"]
        session["auth_kind"] = "user"
        _rec = auth_users.session_user(user["id"]) if user.get("id") is not None else None
        if _rec:
            session["uid"] = _rec["id"]
            session["sv"] = _rec["session_version"]
        log.logger.info("login ok: %s role=%s ip=%s", user["username"], user["role"], ip)
        return _ok()

    _login_record_fail(ip)
    if uname:
        ubucket = "user:" + uname
        throttle_hit(ubucket)
        # 注意：这条惩罚只作用于错误凭据；合法用户输入正确口令仍能登录
        if throttle_blocked(ubucket, max_fails=_ACCOUNT_MAX_FAILS):
            resp = make_response(render_template("login.html", title=i18n._("login.title"),
                                                 error=i18n._("login.too_many_attempts"),
                                                 mode=mode, lang=i18n.get_lang()), 429)
            resp.headers["Retry-After"] = str(max(1, throttle_retry_after(ubucket)))
            log.logger.warning("login: account bucket %s over threshold (wrong credentials only)", ubucket)
            return resp
    return render_template("login.html", title=i18n._("login.title"),
                           error=i18n._("login.token_invalid"),
                           mode=mode, lang=i18n.get_lang()), 401


@auth_bp.route("/logout", methods=["POST"])
def logout():
    session.clear()
    return redirect("/login")

@auth_bp.route("/api/lang", methods=["POST"])
def api_set_lang():
    data = request.get_json(silent=True) or {}
    lang = data.get("lang", "zh")
    i18n.set_lang(lang)
    return {"status": "ok", "lang": lang}
