#!/usr/bin/python3
# -*- coding: UTF-8 -*-
"""
api/__init__.py — Flask app 初始化 + 蓝图注册。
"""

import os
import re
import secrets
import hmac
from datetime import timedelta

import log
import i18n
import api_keys
import auth_users
from api.context import current_role
from flask import Flask, request, jsonify, session, redirect, g
from urllib.parse import urlsplit


def create_app(source_mgr=None):
    """创建并配置 Flask app。"""
    app = Flask(__name__,
                template_folder=os.path.join(os.path.dirname(os.path.dirname(__file__)), "templates"))
    app.config["TEMPLATES_AUTO_RELOAD"] = True
    app.jinja_env.globals["_"] = i18n._

    # ── Secret Key + Session 过期 ──
    secret = os.getenv("EGO_SECRET_KEY", "")
    if not secret:
        secret = secrets.token_hex(16)
        log.logger.warning("EGO_SECRET_KEY not set, using random key (sessions invalidated on restart). "
                           "Set EGO_SECRET_KEY env var for persistent sessions.")
    elif len(secret) < 16:
        log.logger.warning("EGO_SECRET_KEY is too short (< 16 chars). Consider using a stronger key.")

    app.secret_key = secret
    app.config["PERMANENT_SESSION_LIFETIME"] = timedelta(hours=24)

    # ── 上传体积上限（v1.3.2 review #11）──
    # 第一层防护：超过上限的请求由 Flask 直接以 413 拒绝，**不进入视图函数**，
    # 因此超大 body 不会被 file.read() 整个读进内存。
    # 备份上传另有 MAX_BACKUP_UPLOAD_SIZE（api/backup.py）做友好报错。
    _max_upload_mb = int(os.getenv("EGO_MAX_UPLOAD_MB", "32"))
    app.config["MAX_CONTENT_LENGTH"] = _max_upload_mb * 1024 * 1024

    # ── CSRF 缓解（最小化，#24）──
    # 内网自管理场景无需引入完整 Flask-WTF CSRF：
    #   SameSite=Lax 阻断跨站顶层表单提交（主要 CSRF 向量），
    #   HttpOnly 禁止 JS 读取 Cookie。
    app.config["SESSION_COOKIE_HTTPONLY"] = True
    app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
    # 仅在启用 HTTPS 时追加 Secure（禁止明文传 Cookie），
    # 证书探测与 web_ui.py 保持一致。
    _root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    _cert_dir = os.getenv("EGO_SSL_DIR", os.path.join(_root, "certs"))
    _cert = os.getenv("EGO_SSL_CERT", os.path.join(_cert_dir, "ego.crt"))
    _key = os.getenv("EGO_SSL_KEY", os.path.join(_cert_dir, "ego.key"))
    _ssl_env = os.getenv("EGO_SSL_ENABLED", "1").strip().lower() not in ("0", "false", "no", "off")
    _ssl_enabled = _ssl_env and os.path.isfile(_cert) and os.path.isfile(_key)
    app.config["EGO_SSL_ENABLED"] = _ssl_enabled
    app.config["EGO_SSL_PORT"] = int(os.getenv("WEB_SSL_PORT", "5001"))
    if _ssl_enabled:
        app.config["SESSION_COOKIE_SECURE"] = True

    # ── 认证 ──
    AUTH_TOKEN = os.getenv("EGO_AUTH_TOKEN", "")
    _AUTH_WHITELIST = {"/login", "/logout", "/api/health", "/api/lang"}

    # 后门开关（用户明确批准保留）：EGO_AUTH_DISABLED=1 时 WebUI 完全不鉴权。
    # 只应在内网测试实例用；启动与每个请求都会打日志，避免“忘了自己开着后门”。
    AUTH_DISABLED = os.getenv("EGO_AUTH_DISABLED", "").strip().lower() in ("1", "true", "yes", "on")
    if AUTH_DISABLED:
        # v1.3.3 起需显式确认风险：只配 EGO_AUTH_DISABLED 不再生效（防误配 / 防复制别人的 compose）。
        ack = os.getenv("EGO_AUTH_DISABLED_ACK", "").strip().lower()
        if ack != "risk":
            AUTH_DISABLED = False
            log.logger.error("EGO_AUTH_DISABLED=1 被忽略：必须同时设 EGO_AUTH_DISABLED_ACK=risk 才生效。"
                           "这是显式风险确认——后门等于任何能访问该端口的人都是 admin。"
                           "若只是想临时调试，建议改用一次性管理员账号（见 EGO_V134_TODO）。")
        else:
            log.logger.error("EGO_AUTH_DISABLED is ON（已 ACK）— WebUI auth is BYPASSED (backdoor mode). "
                           "Anyone who can reach this port is admin. Never enable it on a reachable "
                           "network; /api/health exposes checks.auth.auth_disabled=true.")

    def _web_mode():
        """disabled=后门全开 | setup=库里还没有任何口令（引导模式）| strict=必须口令登录"""
        if AUTH_DISABLED:
            return "disabled"
        return "strict" if auth_users.password_exists() else "setup"

    app.config["EGO_AUTH_DISABLED"] = AUTH_DISABLED

    # CSRF（v1.3.3 安全加固）：Cookie 会话的状态修改请求必须带 X-CSRF-Token。
    # EGO_CSRF_ENFORCE=0 只作过渡逃生口（只告警不拦），下个小版本移除。
    app.config["EGO_CSRF_ENFORCE"] = os.getenv(
        "EGO_CSRF_ENFORCE", "1").strip().lower() not in ("0", "false", "no", "off")

    # 模板用：顶部横幅（引导模式提示设口令）+ 右上角账号显示
    @app.context_processor
    def _auth_ctx():
        user = None
        if session.get("username"):
            user = {"username": session.get("username"),
                    "role": current_role() or session.get("role") or "admin"}
        # CSRF token 一律签发：引导模式的 session 里没有 username，但也需要能写
        tok = session.get("csrf")
        if not tok:
            tok = secrets.token_hex(16)
            session["csrf"] = tok
        return {"web_mode": _web_mode(), "current_user": user, "csrf_token": tok or ""}

    def _is_authenticated():
        # 1) 外部集成密钥（X-EGo-Key-Id + HMAC 签名）——严格模式：
        #    带了这个头就必须验签通过，不接受裸 secret，也不回退到其它方式。
        #    放在 AUTH_TOKEN 判断之前，这样未配 EGO_AUTH_TOKEN 的部署一样能用集成密钥。
        if request.headers.get(api_keys.H_KEY_ID):
            row, err = api_keys.verify(request)
            if row is None:
                log.logger.warning("Integration auth rejected: %s (%s %s)",
                                   err, request.method, request.path)
                # 后门模式下不因此拒绝，按匿名处理（集成密钥语义仍可测）
                return AUTH_DISABLED
            g.ego_key = row          # guard 据此做 scope 判定
            return True

        # 2) WebUI 账号 session（角色决定能做什么，见 guard）。
        #    一律经 current_role() 以库为准：账号被停用/改角色/改口令 → 会话即失效
        if current_role():
            return True

        mode = _web_mode()

        # 3) 后门：完全免鉴权
        if mode == "disabled":
            return True

        # 4) 兼容 1.3.2：token 登录的 session、或 Bearer 全局 token（管理员级）
        if session.get("authenticated"):
            return True
        if AUTH_TOKEN:
            auth = request.headers.get("Authorization", "")
            if auth.startswith("Bearer ") and hmac.compare_digest(auth[7:], AUTH_TOKEN):
                return True
            # 配了 EGO_AUTH_TOKEN 就必须出示凭据——引导模式也不允许把 API 敞开
            return False

        # 5) 引导模式（既没配 token 也没有任何口令）：API 与 1.3.2 一样开放；
        #    人类页面由 _page_gate 强制“每次点一次登录”，直到设了口令
        if mode == "setup":
            return True
        return False

    @app.before_request
    def _https_redirect():
        """管理页面强制 HTTPS：HTTP 访问 301 跳转到 HTTPS 端口。

        webhook 接收器（/in/...）与健康检查保持 HTTP，不跳转。
        仅对幂等的 GET/HEAD 跳转，避免改变 POST 语义。
        支持反向代理：检查 X-Forwarded-Proto 头。
        """
        if not app.config.get("EGO_SSL_ENABLED"):
            return
        # 检查是否为 HTTPS（支持反向代理）
        if request.scheme == "https":
            return
        if request.headers.get("X-Forwarded-Proto", "").lower() == "https":
            return
        path = request.path
        if path.startswith("/static"):
            return
        prefix = getattr(app, "_path_prefix", "in")
        if path.startswith(f"/{prefix}/") or path == f"/{prefix}":
            return
        if path == "/api/health":
            return
        if request.method not in ("GET", "HEAD"):
            return
        host = request.host.split(":")[0]
        ssl_port = app.config.get("EGO_SSL_PORT", 5001)
        qs = f"?{request.query_string.decode()}" if request.query_string else ""
        return redirect(f"https://{host}:{ssl_port}{path}{qs}", code=301)

    @app.before_request
    def _auth_middleware():
        if request.path in _AUTH_WHITELIST or request.path.startswith("/static"):
            return
        # Path routing endpoints bypass WebUI auth (webhook receivers)
        prefix = getattr(app, "_path_prefix", "in")
        if request.path.startswith(f"/{prefix}/") or request.path == f"/{prefix}":
            return
        if not _is_authenticated():
            if request.path.startswith("/api/"):
                # error 文案随界面语言本地化（可能不是英文），
                # 机器可读一律看 status + error_code。
                return jsonify({"error": i18n._("err.unauthorized"),
                                "error_code": "unauthorized"}), 401
            return redirect("/login")

    # 外部集成（Bearer token）白名单：默认拒绝，只显式放行组装所需的最小面。
    #   读：只允许组件目录 + 健康检查；写：只允许"创建完整数据源"。
    # WebUI(session) 与无 token 部署不受 guard 限制（见下）。
    _READ_ALLOWLIST = {"/api/config", "/api/health"}
    _WRITE_ALLOWLIST = {"/api/sources/full"}

    # 端点 → 动作分级：read / write / code（上传代码、恢复备份）/ system（凭据、设置、密钥、账号）
    _CODE_RE = re.compile(r"^/api/(parsers|channel_plugins)(/|$)|^/api/restore(/|$)")
    _SYSTEM_RE = re.compile(r"^/api/(settings|backup|keys|key_scopes|users)(/|$)")

    def _action_class(method, path):
        m = (method or "").upper()
        if (path or "").startswith("/api/users/me"):
            return "self"          # 任何已登录角色都可以操作自己的口令
        if m in ("GET", "HEAD"):
            if _SYSTEM_RE.match(path or ""):
                return "system"          # 备份/密钥列表含敏感信息，只给 admin
            return "read"
        if _CODE_RE.match(path or ""):
            return "code"
        if _SYSTEM_RE.match(path or ""):
            return "system"
        return "write"

    _UNSAFE_METHODS = ("POST", "PUT", "PATCH", "DELETE")

    def _session_authenticated():
        return bool(current_role())

    @app.before_request
    def _csrf_guard():
        """Cookie 会话的状态修改请求必须带 CSRF token（v1.3.3 安全加固）。

        只管浏览器会话：Bearer / 集成密钥调用方不带 cookie，天然不参与这套。
        页面写请求由 base.html 的 fetch 包装自动带 X-CSRF-Token；
        真正的 <form> 提交（退出登录）带 csrf_token 字段。跨站 Origin/Referer 一票否决。
        """
        if request.method not in _UNSAFE_METHODS:
            return None
        if app.config.get("EGO_AUTH_DISABLED"):
            return None      # 后门模式本来就没有鉴权，无从保护
        if not _session_authenticated():
            return None
        origin = request.headers.get("Origin") or request.headers.get("Referer") or ""
        if origin:
            host = (urlsplit(origin).netloc or "").lower()
            if host and host != (request.host or "").lower():
                log.logger.warning("CSRF: cross-origin %s %s from %s rejected",
                                   request.method, request.path, host)
                return jsonify({"status": "error", "error": "cross-origin request rejected",
                                "error_code": "cross_origin"}), 403
        expect = session.get("csrf") or ""
        got = request.headers.get("X-CSRF-Token") or ""
        if not got and request.mimetype == "application/x-www-form-urlencoded":
            got = request.form.get("csrf_token") or ""
        if expect and got and hmac.compare_digest(got, expect):
            return None
        if not app.config.get("EGO_CSRF_ENFORCE"):
            log.logger.warning("CSRF token missing on %s %s (EGO_CSRF_ENFORCE=off: 只告警)",
                               request.method, request.path)
            return None
        log.logger.warning("CSRF: %s %s rejected (token missing or mismatched)",
                           request.method, request.path)
        return jsonify({"status": "error", "error": "CSRF token missing or mismatched",
                        "error_code": "csrf_missing" if not got else "csrf_mismatch"}), 403


    @app.before_request
    def _query_only_guard():
        """外部集成权限边界（仅约束 Bearer token 调用方）：/api/ 下默认拒绝，
        只放行读白名单(GET/HEAD) 与写白名单，其余一律 403。

        直接放行（不启用 guard）：
          - 未配置 EGO_AUTH_TOKEN：无外部 token 调用方，guard 无意义；
          - session 已登录：WebUI 用户，保留完整读写权限。
        webhook 接收器在 /<prefix>/ 下、登录在 /login，均不在 /api/ 下，不受 guard 影响。

        边界说明：guard 是"请求行为限制"，不是独立权限体系——持同一 token 仍可
        经表单登录换 session。真正的 WebUI/外部 API 角色隔离待后续专用集成密钥实现。
        """
        # 账号调用方：按角色分级（viewer 只读 / operator 可编辑但不可上传代码与系统面 / admin 全权）
        role = current_role()
        if role and getattr(g, "ego_key", None) is None:
            action = _action_class(request.method, request.path)
            if not auth_users.role_allows(role, action):
                log.logger.warning("role denied: user=%s role=%s action=%s %s %s",
                                   session.get("username"), role, action,
                                   request.method, request.path)
                return jsonify({"status": "error",
                                "error": "insufficient role for this operation",
                                "error_code": "insufficient_role",
                                "action": action,
                                "required_role": "admin" if action in ("code", "system") else "operator"}), 403
            return

        # 集成密钥调用方：scope 驱动（细粒度），未列出的端点一律 403
        key = getattr(g, "ego_key", None)
        if key is not None:
            scope = api_keys.required_scope(request.method, request.path)
            if scope is None:
                log.logger.warning("Integration key %s denied (endpoint not exposed): %s %s",
                                   key["key_id"], request.method, request.path)
                # error 是对外稳定英文契约，error_code 供调用方/界面本地化
                return jsonify({"status": "error",
                                "error": "endpoint not available for integration keys",
                                "error_code": "endpoint_not_exposed"}), 403
            if not api_keys.has_scope(key, scope):
                log.logger.warning("Integration key %s denied (missing scope %s): %s %s",
                                   key["key_id"], scope, request.method, request.path)
                return jsonify({"status": "error",
                                "error": "key lacks required scope: %s" % scope,
                                "error_code": "missing_scope",
                                "required_scope": scope}), 403
            return

        if not AUTH_TOKEN:
            return
        if session.get("authenticated"):
            return
        if not request.path.startswith("/api/"):
            return
        if request.method in ("GET", "HEAD"):
            if request.path in _READ_ALLOWLIST:
                return
            return jsonify({"status": "error", "error": "read API not permitted for integration token"}), 403
        if request.path in _WRITE_ALLOWLIST:
            return
        return jsonify({"status": "error", "error": "operation APIs disabled (query-only mode)"}), 403

    # ── 注册蓝图 ──
    from api.auth import auth_bp
    from api.sources import sources_bp
    from api.parsers import parsers_bp
    from api.channels import channels_bp
    from api.templates import templates_bp
    from api.messages import messages_bp
    from api.logs import logs_bp
    from api.system import system_bp
    from api.backup import backup_bp
    from api.pages import pages_bp
    from api.keys import keys_bp
    from api.users import users_bp
    from api.context import current_role

    app.register_blueprint(auth_bp)
    app.register_blueprint(sources_bp)
    app.register_blueprint(parsers_bp)
    app.register_blueprint(channels_bp)
    app.register_blueprint(templates_bp)
    app.register_blueprint(messages_bp)
    app.register_blueprint(logs_bp)
    app.register_blueprint(system_bp)
    app.register_blueprint(backup_bp)
    app.register_blueprint(pages_bp)
    app.register_blueprint(keys_bp)
    app.register_blueprint(users_bp)

    # ── 页面闸门：引导模式下也必须“每次点一次登录”（用户：初始没密码可用但每次都登录）──
    @app.before_request
    def _page_gate():
        if _web_mode() == "disabled":
            return
        if request.path in _AUTH_WHITELIST or request.path.startswith("/static"):
            return
        prefix = getattr(app, "_path_prefix", "in")
        if request.path.startswith("/" + prefix):        # webhook 接收器不拦
            return
        if request.path.startswith("/api/"):
            return                                        # API 由 _is_authenticated + guard 管
        if current_role():
            return
        # 未登录访问页面 → 送他去登录页（引导模式给“先进去用”，严格模式必须口令）
        if request.accept_mimetypes.accept_html or request.method in ("GET", "HEAD"):
            log.logger.info("page gate: %s %s -> /login (mode=%s)",
                            request.method, request.path, _web_mode())
            return redirect("/login")
        return jsonify({"error": i18n._("err.unauthorized"),
                        "error_code": "unauthorized"}), 401

    # ── 注入 source_mgr ──
    app.source_mgr = source_mgr
    app.auth_token = AUTH_TOKEN

    # ── 统一的入参校验错误处理（improvement #27）──
    # 业务代码里直接 raise ValidationError 即可，无需每处 try/except
    from api.validation import ValidationError

    @app.errorhandler(ValidationError)
    def _handle_validation_error(e):
        return jsonify({"status": "error", "error": str(e)}), 400

    # ── 413：请求体超过 MAX_CONTENT_LENGTH（review #11）──
    @app.errorhandler(413)
    def _handle_request_too_large(e):
        msg = i18n._("err.upload_too_large").replace(
            "{size}", str(app.config.get("MAX_CONTENT_LENGTH", 0) // (1024 * 1024)))
        if request.path.startswith("/api/"):
            return jsonify({"error": msg}), 413
        return msg, 413

    # ── 未捕获异常统一兜底（review #6）：/api/ 返 JSON，其余返纯文本 500。
    #    HTTPException（404/405/…）交回 Flask 默认处理，不改语义。──
    @app.errorhandler(Exception)
    def _handle_unexpected(e):
        from werkzeug.exceptions import HTTPException
        if isinstance(e, HTTPException):
            return e
        log.logger.exception(f"Unhandled error on {request.method} {request.path}")
        if request.path.startswith("/api/"):
            return jsonify({"status": "error", "error": i18n._("err.internal")}), 500
        return "Internal Server Error", 500

    return app
