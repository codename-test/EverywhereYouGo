#!/usr/bin/python3
# -*- coding: UTF-8 -*-
"""auth_users.py — WebUI 账号与口令（多用户 + 角色）

角色（用户裁定）：
  admin     全部权限（含上传解析器/通道插件、备份恢复、系统设置、密钥与账号管理）
  operator  可编辑业务对象（数据源/通道/模板/队列等），但**不能上传代码**，
            也不能碰备份/恢复/系统设置/密钥/账号
  viewer    只读

口令只存 pbkdf2-hmac-sha256 加盐哈希（纯标准库，零第三方依赖），
格式： pbkdf2_sha256$<迭代数>$<盐hex>$<哈希hex>
"""

import hashlib
import hmac
import os
import secrets
import time

import db
import log

PBKDF2_ITERATIONS = 100_000
_ITERS_MIN, _ITERS_MAX = 1_000, 1_000_000   # verify 允许范围，超出视为损坏/恶意
PW_MIN_LEN, PW_MAX_LEN = 6, 128     # 路由器是 ARM，10 万次约 0.5~1.5s；登录频次低，可接受
ROLES = ("admin", "operator", "viewer")
_ALGO = "pbkdf2_sha256"


def hash_password(password, iterations=PBKDF2_ITERATIONS):
    salt = secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"),
                             bytes.fromhex(salt), iterations)
    return "%s$%d$%s$%s" % (_ALGO, iterations, salt, dk.hex())


def verify_password(password, stored):
    """恒时比较；哈希格式不符或口令为空一律 False。"""
    if not password or not stored:
        return False
    try:
        algo, iters, salt, want = stored.split("$")
        if algo != _ALGO:
            return False
        iters = int(iters)
        if iters < _ITERS_MIN or iters > _ITERS_MAX:
            log.logger.error("user hash has out-of-range iterations=%s; refusing to compute", iters)
            return False
        dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"),
                                 bytes.fromhex(salt), iters)
        return hmac.compare_digest(dk.hex(), want)
    except (ValueError, TypeError):
        return False


def normalize_role(role, default="viewer"):
    role = (role or default).strip().lower()
    return role if role in ROLES else default


def create_user(username, password, role="viewer"):
    """返回新账号 id。password 传空串表示「先建账号后设密码」。"""
    username = (username or "").strip()
    if not username:
        raise ValueError("username cannot be empty")
    if len(username) > 32:
        raise ValueError("username too long (max 32)")
    role = normalize_role(role)
    pw_hash = hash_password(password) if password else ""
    conn = db._conn()
    try:
        cur = conn.execute(
            "INSERT INTO users (username, pw_hash, role, enabled) VALUES (?,?,?,1)",
            (username, pw_hash, role))
        conn.commit()
    except Exception as e:            # sqlite3.IntegrityError 等
        raise ValueError("username already exists: %s" % username) from e
    invalidate_password_cache()
    log.logger.info("user created: %s role=%s has_password=%s",
                    username, role, bool(pw_hash))
    return cur.lastrowid


def list_users():
    """脱敏：不返回 pw_hash。"""
    rows = db._conn().execute(
        "SELECT id, username, role, enabled, session_version, created_at, last_login_at, "
        "CASE WHEN pw_hash = '' THEN 0 ELSE 1 END AS has_password "
        "FROM users ORDER BY id").fetchall()
    return [dict(r) for r in rows]


def get_user(username):
    row = db._conn().execute("SELECT * FROM users WHERE username=?",
                             (username or "",)).fetchone()
    return dict(row) if row else None


def get_user_by_id(user_id):
    row = db._conn().execute(
        "SELECT id, username, role, enabled, session_version, created_at, last_login_at, "
        "CASE WHEN pw_hash = '' THEN 0 ELSE 1 END AS has_password "
        "FROM users WHERE id=?", (user_id,)).fetchone()
    return dict(row) if row else None


_sv_cache = {}
_SV_TTL = 5.0            # 秒；账号状态读多写少，5 秒缓存足够


def session_user(user_id):
    """请求级会话校验用：{id, username, role, enabled, session_version} 或 None。

    SQLite 单实例下一次轻量 SELECT 即可，配 5 秒进程内缓存，不需要外部存储。
    """
    now = time.time()
    hit = _sv_cache.get(user_id)
    if hit and now - hit[0] < _SV_TTL:
        return hit[1]
    row = db._conn().execute(
        "SELECT id, username, role, enabled, session_version FROM users WHERE id=?",
        (user_id,)).fetchone()
    rec = dict(row) if row else None
    _sv_cache[user_id] = (now, rec)
    return rec


def bump_session_version(user_id):
    """让该账号所有已登录会话作废。返回新号（账号不存在返回 0）。"""
    conn = db._conn()
    cur = conn.execute("UPDATE users SET session_version = session_version + 1 WHERE id=?",
                       (user_id,))
    conn.commit()
    _sv_cache.pop(user_id, None)
    if not cur.rowcount:
        return 0
    row = conn.execute("SELECT session_version FROM users WHERE id=?", (user_id,)).fetchone()
    return int(row[0]) if row else 0


def invalidate_session_cache():
    _sv_cache.clear()


def set_password(user_id, password):
    if not password:
        raise ValueError("password cannot be empty")
    conn = db._conn()
    conn.execute("UPDATE users SET pw_hash=? WHERE id=?",
                 (hash_password(password), user_id))
    conn.commit()
    invalidate_password_cache()
    bump_session_version(user_id)      # 改口令 → 旧会话作废（其它设备要重新登录）


def set_role(user_id, role):
    conn = db._conn()
    conn.execute("UPDATE users SET role=? WHERE id=?",
                 (normalize_role(role), user_id))
    conn.commit()
    bump_session_version(user_id)      # 改角色 → 立即按新角色生效


def set_enabled(user_id, enabled):
    conn = db._conn()
    conn.execute("UPDATE users SET enabled=? WHERE id=?",
                 (1 if enabled in (1, True, "1", "true") else 0, user_id))
    conn.commit()
    invalidate_password_cache()
    bump_session_version(user_id)      # 停用/启用 → 旧会话作废


def delete_user(user_id):
    conn = db._conn()
    conn.execute("DELETE FROM users WHERE id=?", (user_id,))
    conn.commit()
    invalidate_password_cache()


def touch_login(username):
    conn = db._conn()
    conn.execute("UPDATE users SET last_login_at=CURRENT_TIMESTAMP WHERE username=?",
                 (username,))
    conn.commit()


_pw_cache = None


def invalidate_password_cache():
    global _pw_cache
    _pw_cache = None


def password_exists(force=False):
    """库里是否已有任何可用口令——决定 WebUI 是「引导模式」还是「必须口令登录」。

    热路径（每个请求都要判）走缓存，避免每请求多一次 SELECT；
    账号写操作会自动失效缓存，登录路径用 force=True 取实时值。
    """
    global _pw_cache
    if _pw_cache is not None and not force:
        return _pw_cache
    row = db._conn().execute(
        "SELECT COUNT(*) AS n FROM users WHERE pw_hash <> '' AND enabled=1").fetchone()
    _pw_cache = bool(row and row["n"])
    return _pw_cache


def authenticate(username, password):
    """口令校验。返回账号 dict（脱敏）或 None。"""
    user = get_user(username)
    if not user or not user.get("enabled"):
        # 用户不存在也要做一次哈希，避免通过响应时间枚举账号
        verify_password(password or "x", hash_password("dummy"))
        return None
    if not verify_password(password, user.get("pw_hash") or ""):
        return None
    out = dict(user)
    out.pop("pw_hash", None)
    touch_login(username)
    return out


def role_allows(role, action):
    """action: read | write | code | system"""
    role = normalize_role(role)
    if action in ("read", "self"):
        return True          # self = 只动自己的口令，任何角色都可以
    if action == "write":
        return role in ("admin", "operator")
    # 上传代码 / 备份恢复 / 系统设置 / 密钥 / 账号 —— 只有 admin
    return role == "admin"
