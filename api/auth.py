#!/usr/bin/python3
# -*- coding: UTF-8 -*-
"""api/auth.py — 登录/登出"""

import hmac
import time
import threading
import i18n
import log
import auth_users
from flask import Blueprint, request, session, redirect, render_template, current_app, jsonify, g

auth_bp = Blueprint("auth", __name__)


# ── 登录暴力破解防护：per-IP 失败计数（review #2）──
_login_lock = threading.Lock()
_login_fails = {}                 # ip -> [失败时间戳]
_LOGIN_MAX_FAILS = 5
_LOGIN_WINDOW = 300               # 秒
_LOGIN_MAX_KEYS = 10000           # 防 dict 无限增长


def _login_throttled(ip):
    now = time.time()
    with _login_lock:
        fails = [t for t in _login_fails.get(ip, []) if now - t < _LOGIN_WINDOW]
        _login_fails[ip] = fails
        return len(fails) >= _LOGIN_MAX_FAILS


def _login_record_fail(ip):
    now = time.time()
    with _login_lock:
        if len(_login_fails) > _LOGIN_MAX_KEYS:
            cutoff = now - _LOGIN_WINDOW
            for k in [k for k, v in _login_fails.items() if not v or v[-1] < cutoff]:
                del _login_fails[k]
        _login_fails.setdefault(ip, []).append(now)


def _login_clear(ip):
    with _login_lock:
        _login_fails.pop(ip, None)


def _safe_next(nxt):
    """只允许站内相对跳转，防开放重定向（review #1）。"""
    if not nxt or not nxt.startswith("/"):
        return "/"
    if nxt.startswith("//") or nxt.startswith("/\\"):
        return "/"
    return nxt


def _client_ip():
    """取真实客户端 IP：应用挂在 nginx 反代后，remote_addr 会是代理 IP（全员共享，
    一人失败会锁全站）。与 _https_redirect 一致地信任 X-Forwarded-For 首跳。"""
    xff = request.headers.get("X-Forwarded-For", "")
    if xff:
        return xff.split(",")[0].strip()
    return request.remote_addr or "?"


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
    ip = _client_ip()
    if _login_throttled(ip):
        return render_template("login.html", title=i18n._("login.title"),
                               error=i18n._("login.too_many_attempts"),
                               mode=_mode(), lang=i18n.get_lang()), 429

    mode = _mode()
    action = (request.form.get("action") or "login").strip()
    nxt = _safe_next(request.args.get("next", "/"))

    def _ok(none=False):
        _login_clear(ip)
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
            if len(password) < 6:
                raise ValueError("password too short (min 6)")
            uid = auth_users.create_user(username or "admin", password, "admin")
        except ValueError as e:
            _login_record_fail(ip)
            return render_template("login.html", title=i18n._("login.title"),
                                   error=str(e), mode=mode, lang=i18n.get_lang()), 400
        session.permanent = True
        session["role"] = "admin"
        session["username"] = username or "admin"
        log.logger.warning("first admin account created id=%s name=%s via setup page", uid, username or "admin")
        return _ok()

    # 兼容 1.3.2：全局 token 登录（管理员级）
    token = request.form.get("token", "")
    auth_token = current_app.auth_token
    if auth_token and hmac.compare_digest(token, auth_token):
        session.permanent = True
        session["authenticated"] = True
        session["role"] = "admin"
        return _ok()

    # 账号口令登录
    import auth_users
    user = auth_users.authenticate(request.form.get("username", ""),
                                   request.form.get("password", ""))
    if user:
        session.permanent = True
        session["role"] = user["role"]
        session["username"] = user["username"]
        log.logger.info("login ok: %s role=%s ip=%s", user["username"], user["role"], ip)
        return _ok()

    _login_record_fail(ip)
    return render_template("login.html", title=i18n._("login.title"),
                           error=i18n._("login.token_invalid"),
                           mode=mode, lang=i18n.get_lang()), 401


@auth_bp.route("/logout")
def logout():
    session.clear()
    return redirect("/login")

@auth_bp.route("/api/lang", methods=["POST"])
def api_set_lang():
    data = request.get_json(silent=True) or {}
    lang = data.get("lang", "zh")
    i18n.set_lang(lang)
    return {"status": "ok", "lang": lang}
