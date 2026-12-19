#!/usr/bin/python3
# -*- coding: UTF-8 -*-
"""api/keys.py — 外部集成密钥管理（**仅限 WebUI/session**）

密钥的签发/吊销等于发权限，所以这里明确拒绝集成密钥调用方：
集成密钥只能用它自己的 scope 访问业务端点，不能管理密钥。
"""

from flask import Blueprint, jsonify, request, g

import api_keys
import db
import i18n
import log
from api.validation import require_name, optional_int, ValidationError

keys_bp = Blueprint("keys", __name__)


def _deny_integration():
    """集成密钥不得管理密钥（WebUI session 与无 token 部署不受限）。"""
    if getattr(g, "ego_key", None) is not None:
        return jsonify({"status": "error",
                        "error": "key management is WebUI-only",
                        "error_code": "webui_only"}), 403
    return None


def _public(row):
    """列表/详情响应：脱敏，绝不含 secret。"""
    out = dict(row)
    out["scopes"] = [s for s in (row.get("scopes") or "").split(",") if s]
    return out


@keys_bp.route("/api/keys", methods=["GET"])
def api_list_keys():
    err = _deny_integration()
    if err:
        return err
    return jsonify(api_keys_masked(db.get_api_keys()))


def api_keys_masked(rows):
    """给列表加掩码提示（库里本来就不返回 secret，这里只加可读线索）。"""
    out = []
    for row in rows:
        item = _public(row)
        item["secret"] = "(hidden)"
        out.append(item)
    return out


@keys_bp.route("/api/keys", methods=["POST"])
def api_create_key():
    err = _deny_integration()
    if err:
        return err
    data = request.json or {}
    name = require_name(data)
    try:
        info, secret = api_keys.generate(
            name,
            scopes=data.get("scopes"),
            expires_days=optional_int(data, "expires_days", 1, 3650, default=None),
        )
    except ValueError as e:
        # error 保持稳定英文（对外契约），error_code 供界面本地化显示
        msg = str(e)
        code = "scopes_empty" if "empty" in msg else "scope_unknown"
        return jsonify({"status": "error", "error": msg, "error_code": code}), 400
    # 明文 secret 只有这一次机会，界面必须提示用户立刻保存
    return jsonify({"key": info, "secret": secret,
                    "notice": "secret 只显示这一次，请立即保存"}), 201


@keys_bp.route("/api/keys/<int:key_row_id>", methods=["PUT"])
def api_update_key(key_row_id):
    err = _deny_integration()
    if err:
        return err
    if db.get_api_key(key_row_id) is None:
        return jsonify({"status": "error", "error": "key not found",
                        "error_code": "key_not_found"}), 404
    data = request.json or {}
    patch = {}
    if "name" in data:
        patch["name"] = require_name(data)
    if "scopes" in data:
        try:
            scopes = api_keys.canonical_scopes(data.get("scopes"))
        except ValueError as e:
            msg = str(e)
            return jsonify({"status": "error", "error": msg,
                            "error_code": "scope_unknown"}), 400
        if not scopes:
            return jsonify({"status": "error", "error": "scopes cannot be empty",
                            "error_code": "scopes_empty"}), 400
        patch["scopes"] = ",".join(scopes)
    if "enabled" in data:
        patch["enabled"] = 1 if data.get("enabled") in (1, True, "1", "true") else 0
    db.update_api_key(key_row_id, **patch)
    return jsonify(_public(db.get_api_key(key_row_id)))


@keys_bp.route("/api/keys/<int:key_row_id>/rotate", methods=["POST"])
def api_rotate_key(key_row_id):
    """换 secret、保留 key_id：调用方只改 secret，不用重新配 scope。"""
    err = _deny_integration()
    if err:
        return err
    row = db.get_api_key_by_id_with_secret(key_row_id)
    if not row:
        return jsonify({"status": "error", "error": "key not found",
                        "error_code": "key_not_found"}), 404
    import secrets as _secrets
    new_secret = _secrets.token_urlsafe(api_keys.SECRET_BYTES)
    db.set_api_key_secret(key_row_id, new_secret)
    db.delete_api_nonces_for_key_id(row["key_id"])
    log.logger.info("API key rotated: key_id=%s", row["key_id"])
    return jsonify({"status": "ok", "key_id": row["key_id"], "secret": new_secret,
                    "notice": "新 secret 只显示这一次"}), 200


@keys_bp.route("/api/keys/<int:key_row_id>", methods=["DELETE"])
def api_delete_key(key_row_id):
    err = _deny_integration()
    if err:
        return err
    row = db.get_api_key(key_row_id)
    if not row:
        return jsonify({"status": "error", "error": "key not found",
                        "error_code": "key_not_found"}), 404
    db.delete_api_key(key_row_id)
    log.logger.warning("API key revoked: key_id=%s name=%s",
                       row["key_id"], row["name"])
    return jsonify({"status": "ok"})


@keys_bp.route("/api/key_scopes", methods=["GET"])
def api_key_scopes():
    """scope 字典（WebUI 勾选框用它渲染，避免界面硬编码 scope 列表）。"""
    err = _deny_integration()
    if err:
        return err
    # 界面可见文案只出当前语种：desc=完整说明，short=表格里用的短标签。
    # scope 标识符本身（read:components 等）是对外协议名，不能翻译，只作为 title 提示。
    scopes = []
    for name in api_keys.SCOPES:
        code = name.replace(":", "_")
        scopes.append({
            "name": name,
            "desc": i18n._("scope." + code),
            "short": i18n._("scope_short." + code),
        })
    return jsonify({
        "scopes": scopes,
        "aliases": {k: list(v) for k, v in api_keys.SCOPE_ALIASES.items()},
        "signature_spec": {
            "headers": [api_keys.H_KEY_ID, api_keys.H_TS, api_keys.H_NONCE, api_keys.H_SIG],
            "window_seconds": api_keys.TIMESTAMP_WINDOW,
            "algorithm": "HMAC-SHA256(secret, key_id\n timestamp\n nonce\n METHOD\n path?query\n sha256_hex(body))",
        },
    })
