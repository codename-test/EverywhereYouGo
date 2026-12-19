#!/usr/bin/python3
# -*- coding: UTF-8 -*-
"""api/users.py — WebUI 账号管理（仅 admin）

角色分级由 api/__init__.py 的 guard 统一执行：/api/users* 属 system 类动作 → 只有 admin 能碰。
例外：/api/users/me* 允许任何已登录角色（改自己的口令）。
"""

from flask import Blueprint, jsonify, request, session

import auth_users
import log
from api.context import current_role
from api.auth import throttle_blocked, throttle_hit, throttle_retry_after, throttle_clear

users_bp = Blueprint("users", __name__)


def _deny_role():
    """guard 已经拦过一层；这里做第二道闸，避免路由被绕过时失守。
    后门模式由 current_role() 统一视为 admin。"""
    role = current_role()
    if not role or not auth_users.role_allows(role, "system"):
        return jsonify({"status": "error", "error": "admin role required",
                        "error_code": "insufficient_role", "required_role": "admin"}), 403
    return None


@users_bp.route("/api/users", methods=["GET"])
def api_users_list():
    err = _deny_role()
    if err:
        return err
    return jsonify(auth_users.list_users())


@users_bp.route("/api/users", methods=["POST"])
def api_users_create():
    err = _deny_role()
    if err:
        return err
    data = request.json or {}
    password = data.get("password") or ""
    try:
        if len(password) < auth_users.PW_MIN_LEN:
            raise ValueError("password too short (min %d)" % auth_users.PW_MIN_LEN)
        if len(password) > auth_users.PW_MAX_LEN:
            raise ValueError("password too long (max %d)" % auth_users.PW_MAX_LEN)
        uid = auth_users.create_user(data.get("username", ""), password,
                                     data.get("role", "viewer"))
    except ValueError as e:
        return jsonify({"status": "error", "error": str(e)}), 400
    return jsonify(auth_users.get_user_by_id(uid)), 201


@users_bp.route("/api/users/<int:user_id>", methods=["PUT"])
def api_users_update(user_id):
    err = _deny_role()
    if err:
        return err
    if not auth_users.get_user_by_id(user_id):
        return jsonify({"status": "error", "error": "user not found",
                        "error_code": "user_not_found"}), 404
    data = request.json or {}
    if "role" in data:
        auth_users.set_role(user_id, data.get("role"))
    if "enabled" in data:
        auth_users.set_enabled(user_id, data.get("enabled"))
    if data.get("password"):
        try:
            if len(data["password"]) < auth_users.PW_MIN_LEN:
                raise ValueError("password too short (min %d)" % auth_users.PW_MIN_LEN)
            if len(data["password"]) > auth_users.PW_MAX_LEN:
                raise ValueError("password too long (max %d)" % auth_users.PW_MAX_LEN)
            auth_users.set_password(user_id, data["password"])
        except ValueError as e:
            return jsonify({"status": "error", "error": str(e)}), 400
    return jsonify(auth_users.get_user_by_id(user_id))


@users_bp.route("/api/users/<int:user_id>", methods=["DELETE"])
def api_users_delete(user_id):
    err = _deny_role()
    if err:
        return err
    me = session.get("username")
    row = auth_users.get_user_by_id(user_id)
    if not row:
        return jsonify({"status": "error", "error": "user not found",
                        "error_code": "user_not_found"}), 404
    if row["username"] == me:
        # 不让管理员把自己锁死
        return jsonify({"status": "error",
                        "error": "cannot delete the account you are logged in with",
                        "error_code": "cannot_delete_self"}), 400
    auth_users.delete_user(user_id)
    log.logger.warning("user deleted: %s (by %s)", row["username"], me or "?")
    return jsonify({"status": "ok"})


@users_bp.route("/api/users/me/password", methods=["POST"])
def api_users_me_password():
    """改自己的口令：任何已登录角色都可以（不要求 admin）。"""
    data = request.json or {}
    username = session.get("username")
    if not username:
        return jsonify({"status": "error", "error": "no session user",
                        "error_code": "no_session_user"}), 400
    user = auth_users.get_user(username)
    if not user:
        return jsonify({"status": "error", "error": "user not found",
                        "error_code": "user_not_found"}), 404
    # 旧口令可被在线暴力猜：纳入限流（v1.3.3 安全加固，原先这里是个空函数）
    bucket = "pwme:" + (username or "").lower()
    if throttle_blocked(bucket):
        resp = jsonify({"status": "error", "error": "too many attempts",
                        "error_code": "too_many_attempts"})
        resp.headers["Retry-After"] = str(throttle_retry_after(bucket) or 300)
        return resp, 429
    # 改口令必须证明知道旧口令
    if not auth_users.verify_password(data.get("old_password", ""), user.get("pw_hash") or ""):
        throttle_hit(bucket)
        log.logger.warning("password change rejected (old password mismatch): %s", username)
        return jsonify({"status": "error", "error": "old password mismatch",
                        "error_code": "old_password_mismatch"}), 403
    new = data.get("password") or ""
    if len(new) < auth_users.PW_MIN_LEN or len(new) > auth_users.PW_MAX_LEN:
        return jsonify({"status": "error", "error": "password too short (min 6)"}), 400
    auth_users.set_password(user["id"], new)
    throttle_clear(bucket)
    # 改自己的口令：其它设备的会话作废，当前设备保持（把本会话的版本号跟上新值）
    _rec = auth_users.session_user(user["id"])
    if _rec and session.get("uid") == _rec["id"]:
        session["sv"] = _rec["session_version"]
    log.logger.info("password changed by self: %s", username)
    return jsonify({"status": "ok"})
