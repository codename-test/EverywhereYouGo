#!/usr/bin/python3
# -*- coding: UTF-8 -*-
"""api/context.py — 请求级“当前是谁/什么角色”的唯一口径

放在独立模块是为了让各蓝图（users/keys/…）都能用同一判据，
不必 import api 包本身（避免循环导入）。
"""

from flask import current_app, session

import auth_users


def current_role():
    """返回 'admin' | 'operator' | 'viewer' | None。

    后门模式（EGO_AUTH_DISABLED）视为 admin——否则像 /api/users、/api/keys
    这类“仅 WebUI”端点在开后门的测试实例里连自己的页面都调不动。
    """
    if current_app.config.get("EGO_AUTH_DISABLED"):
        return "admin"

    uid = session.get("uid")
    if uid is None:
        # 全局 token 登录 / 引导模式没有账号 id，沿用 session 里的角色
        role = session.get("role")
        if role:
            return role
        if session.get("authenticated"):
            return "admin"
        return None

    # 有账号 id：一律以库为准。停用 / 删除 / 改角色 / 改口令 → 版本号不符，会话立即作废
    rec = auth_users.session_user(uid)
    if not rec or not rec["enabled"] or rec["session_version"] != session.get("sv"):
        session.clear()
        return None
    session["role"] = rec["role"]
    session["username"] = rec["username"]
    return rec["role"]


def auth_disabled():
    return bool(current_app.config.get("EGO_AUTH_DISABLED"))
