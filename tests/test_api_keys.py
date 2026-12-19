# tests/test_api_keys.py
"""外部集成密钥（K1：key_id + secret 一对，HMAC 请求签名）。

覆盖用户裁定的三件事：
  1. 签发密钥对（明文只返回一次，列表脱敏）；
  2. 严格验签（缺头/错签/重放/超窗/吊销/过期都必须 401）+ scope 边界（403）；
  3. 用这套鉴权取组件目录、组装转发流、核对投递（且投递结果脱敏）。

另外锁死两条升级路径：集成密钥不能管密钥、不能换 WebUI session。
"""
import json
import os
import sys
import time

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import api_keys
import i18n

os.environ["EGO_SSL_ENABLED"] = "0"
ADMIN_TOKEN = "keys-admin-token"


@pytest.fixture(autouse=True, scope="module")
def _auth_token():
    """整模块开启认证（create_app 在 setup 期捕获 token）。"""
    orig = os.environ.get("EGO_AUTH_TOKEN")
    os.environ["EGO_AUTH_TOKEN"] = ADMIN_TOKEN
    try:
        yield
    finally:
        if orig is None:
            os.environ.pop("EGO_AUTH_TOKEN", None)
        else:
            os.environ["EGO_AUTH_TOKEN"] = orig


def _nonce():
    return "n%012x" % int.from_bytes(os.urandom(6), "big")


class TestIntegrationKeys:
    @classmethod
    def setup_class(cls):
        import db
        db.init_db()
        from api import create_app
        cls.app = create_app()

    def setup_method(self):
        self.client = self.app.test_client()
        conn = self._db()._conn()
        conn.execute("DELETE FROM api_keys")
        conn.execute("DELETE FROM api_nonces")
        conn.commit()

    @staticmethod
    def _db():
        import db
        return db

    def _issue(self, scopes=("read", "assemble")):
        import api_keys
        info, secret = api_keys.generate("t-%d" % int(time.time() * 1000), scopes)
        return info, secret

    def _call(self, method, path, key=None, body=None, ts=None, nonce=None,
              tamper=False, drop=None):
        """发一个（可选签名的）请求；签名必须覆盖服务端将看到的原始字节。"""
        import api_keys
        raw = b"" if body is None else json.dumps(body).encode("utf-8")
        ts = str(int(time.time()) if ts is None else ts)
        nonce = nonce or _nonce()
        hdrs = {}
        if key:
            key_id, secret = key
            sig = api_keys.sign(secret, key_id, ts, nonce, method, path, raw)
            if tamper:
                sig = ("0" if sig[0] != "0" else "1") + sig[1:]
            hdrs = {api_keys.H_KEY_ID: key_id, api_keys.H_TS: ts,
                    api_keys.H_NONCE: nonce, api_keys.H_SIG: sig}
            if drop:
                hdrs.pop(drop)
        kw = {"headers": hdrs}
        if body is not None:
            kw["data"] = raw
            kw["content_type"] = "application/json"
        return self.client.open(path, method=method, **kw)

    # ── 1. 签发 ──

    def test_secret_returned_once_and_not_in_listing(self):
        import api_keys
        info, secret = self._issue(["read"])
        assert secret and len(secret) > 20
        assert info["scopes"] == ["read:components", "read:delivery", "read:health"]
        rows = self._db().get_api_keys()
        assert rows, "列表应有数据"
        for row in rows:
            assert "secret" not in row, "脱敏查询里根本不该出现 secret 列"
        # 库里确实是明文（验签需要），但接口层永不外泄
        full = self._db().get_api_key_by_key_id(info["key_id"])
        assert full["secret"] == secret

    def test_scope_alias_and_unknown(self):
        import api_keys
        assert api_keys.canonical_scopes(["assemble"]) == [
            "source:create", "source:delete", "source:update",
            "template:create", "template:update"]
        with pytest.raises(ValueError):
            api_keys.canonical_scopes(["read", "channel:secret"])
        assert api_keys.canonical_scopes("read,source:create") == [
            "read:components", "read:delivery", "read:health", "source:create"]

    def test_scope_route_map(self):
        import api_keys
        assert api_keys.required_scope("GET", "/api/config") == "read:components"
        assert api_keys.required_scope("GET", "/api/delivery/abc123") == "read:delivery"
        assert api_keys.required_scope("POST", "/api/sources/full") == "source:create"
        assert api_keys.required_scope("PUT", "/api/sources/7") == "source:update"
        assert api_keys.required_scope("DELETE", "/api/sources/7") == "source:delete"
        # 代码上传类与凭据类端点绝不纳入（用户：限制在能用 WebUI 的地方）
        for path in ("/api/parsers", "/api/channel_plugins", "/api/channels",
                     "/api/backup", "/api/restore", "/api/settings", "/api/keys"):
            assert api_keys.required_scope("POST", path) is None, path

    # ── 2. 严格验签 ──

    def test_signed_read_ok(self):
        key, _ = self._issue(["read"])
        resp = self._call("GET", "/api/config", key=(key["key_id"], _))
        assert resp.status_code == 200, resp.data[:200]

    def test_missing_headers_rejected(self):
        key, secret = self._issue(["read"])
        resp = self._call("GET", "/api/config", key=(key["key_id"], secret),
                        drop="X-EGo-Signature")
        assert resp.status_code == 401, "缺签名头不能当已认证"
        # 401 的 error 文案会随界面语言本地化，所以必须有机读字段可依赖
        assert json.loads(resp.data).get("error_code") == "unauthorized"

    def test_tampered_signature_rejected(self):
        key, secret = self._issue(["read"])
        resp = self._call("GET", "/api/config", key=(key["key_id"], secret), tamper=True)
        assert resp.status_code == 401

    def test_replay_same_nonce_rejected(self):
        key, secret = self._issue(["read"])
        n = _nonce()
        first = self._call("GET", "/api/config", key=(key["key_id"], secret), nonce=n)
        second = self._call("GET", "/api/config", key=(key["key_id"], secret), nonce=n)
        assert first.status_code == 200
        assert second.status_code == 401, "同一个 nonce 必须第二次失败"

    def test_timestamp_out_of_window_rejected(self):
        key, secret = self._issue(["read"])
        old = int(time.time()) - 3600
        resp = self._call("GET", "/api/config", key=(key["key_id"], secret), ts=old)
        assert resp.status_code == 401

    def test_revoked_key_rejected(self):
        key, secret = self._issue(["read"])
        row = self._db().get_api_key_by_key_id(key["key_id"])
        self._db().update_api_key(row["id"], enabled=0)
        resp = self._call("GET", "/api/config", key=(key["key_id"], secret))
        assert resp.status_code == 401, "吊销后必须失效"

    def test_expired_key_rejected(self):
        db = self._db()
        db.create_api_key("expiredkey", "exp", "s3cret", "read:components",
                          expires_at="2020-01-01 00:00:00")
        resp = self._call("GET", "/api/config", key=("expiredkey", "s3cret"))
        assert resp.status_code == 401

    def test_rotate_invalidates_old_secret(self):
        key, secret = self._issue(["read"])
        row = self._db().get_api_key_by_key_id(key["key_id"])
        self._db().set_api_key_secret(row["id"], "brand-new-secret")
        old = self._call("GET", "/api/config", key=(key["key_id"], secret))
        new = self._call("GET", "/api/config", key=(key["key_id"], "brand-new-secret"))
        assert old.status_code == 401 and new.status_code == 200

    # ── 3. scope 边界 ──

    def test_endpoint_not_exposed_for_keys(self):
        key, secret = self._issue(["read", "assemble"])
        for path in ("/api/channels", "/api/messages", "/api/logs", "/api/parsers"):
            resp = self._call("GET", path, key=(key["key_id"], secret))
            assert resp.status_code == 403, (path, resp.data[:150])
            assert "not available for integration keys" in resp.data.decode()

    def test_missing_scope_403_names_the_scope(self):
        key, secret = self._issue(["read"])          # 只读，没有 source:create
        resp = self._call("POST", "/api/sources/full", key=(key["key_id"], secret),
                          body={"name": "x", "parser_id": 1, "bindings": []})
        assert resp.status_code == 403
        assert "source:create" in resp.data.decode(), "403 要说明缺哪个 scope"

    def test_key_management_is_webui_only(self):
        key, secret = self._issue(["read", "assemble"])
        resp = self._call("GET", "/api/keys", key=(key["key_id"], secret))
        assert resp.status_code == 403
        # guard 会先短路（端点未开放）；视图层的 _deny_integration 是第二道闸
        assert "not available for integration keys" in resp.data.decode()
        resp2 = self._call("POST", "/api/keys", key=(key["key_id"], secret),
                           body={"name": "x", "scopes": ["read"]})
        assert resp2.status_code == 403
        # guard 先短路（端点未开放），错误里带 code 供调用方本地化
        assert json.loads(resp2.data).get("error_code") == "endpoint_not_exposed"
        # 缺 scope 的错误必须点名 scope（机读字段）
        ro, ro_secret = self._issue(["read"])
        resp3 = self._call("POST", "/api/sources/full", key=(ro["key_id"], ro_secret),
                           body={"name": "n", "parser_id": 1, "bindings": []})
        d = json.loads(resp3.data)
        assert d.get("error_code") == "missing_scope" and d.get("required_scope") == "source:create"

    def test_key_error_codes_for_ui(self):
        """错误响应带 error_code：英文 error 是对外契约，界面用 code 出双语本地文案。"""
        self.client.post("/login", data={"token": ADMIN_TOKEN})
        bad = self.client.post("/api/keys", json={"name": "e", "scopes": ["channel:secret"]})
        assert bad.status_code == 400
        assert json.loads(bad.data)["error_code"] == "scope_unknown"
        empty = self.client.post("/api/keys", json={"name": "e", "scopes": []})
        assert empty.status_code == 400
        assert json.loads(empty.data)["error_code"] == "scopes_empty"
        missing = self.client.put("/api/keys/999999", json={"name": "e"})
        assert missing.status_code == 404
        assert json.loads(missing.data)["error_code"] == "key_not_found"

    def test_integration_key_cannot_establish_session(self):
        key, secret = self._issue(["read"])
        # 带集成密钥头但签名故意错：验签失败 → 不该建立 session
        resp = self.client.post("/login", data={"token": ADMIN_TOKEN},
                                headers={api_keys.H_KEY_ID: key["key_id"],
                                         api_keys.H_TS: str(int(time.time())),
                                         api_keys.H_NONCE: _nonce(),
                                         api_keys.H_SIG: "deadbeef"})
        assert resp.status_code == 403, "集成密钥不得换 session（否则绕过 scope）"

    def test_key_scope_labels_follow_ui_language(self):
        """权限说明必须**跟随语言切换**：切到中文只出中文，切到英文只出英文。

        两种语言的文案都必须存在（否则切到英文会掉回 scope 标识），
        但接口只返回当前语种一份，不做同屏双语。
        """
        # 1) 中英词典都必须有 scope 说明（切语言才不会掉回标识名）
        for name in api_keys.SCOPES:
            key = "scope." + name.replace(":", "_")
            for lang in ("zh", "en"):
                assert i18n.TRANSLATIONS[lang].get(key), (lang, key)
        # 2) 接口按 session/cookie 语种返回，且只返回一份
        login = self.client.post("/login", data={"token": ADMIN_TOKEN})
        assert login.status_code in (200, 302), login.status_code
        for lang in ("zh", "en"):
            # TestClient 自带 cookie jar 会覆盖手写 Cookie 头，必须用 set_cookie
            self.client.set_cookie(key="lang", value=lang)
            resp = self.client.get("/api/key_scopes")
            assert resp.status_code == 200, resp.data[:200]
            scopes = json.loads(resp.data)["scopes"]
            assert len(scopes) == len(api_keys.SCOPES)
            for s in scopes:
                assert set(s) == {"name", "desc", "short"}, "接口字段应为 name/desc/short"
                code = s["name"].replace(":", "_")
                assert s["desc"] == i18n.TRANSLATIONS[lang]["scope." + code]
                assert s["short"] == i18n.TRANSLATIONS[lang]["scope_short." + code]
                # 界面上可见的就是 desc/short —— 不能是英文标识符本身
                assert s["desc"] != s["name"] and s["short"] != s["name"]
                assert ":" not in s["desc"] and ":" not in s["short"], "可见文案里不该混入协议标识符"
            other = "en" if lang == "zh" else "zh"
            sample = scopes[0]["desc"]
            foreign = i18n.TRANSLATIONS[other]["scope." + scopes[0]["name"].replace(":", "_")]
            assert foreign not in sample, "不该出现另一语种文案（用户：不要同屏双语）"

    # ── 4. 组装完整转发流 + 投递核对 ──

    def _seed_components(self):
        db = self._db()
        conn = db._conn()
        conn.execute("INSERT OR IGNORE INTO parsers (name, filename) "
                     "VALUES ('集成测试解析器', 't_int.py')")
        pid = conn.execute("SELECT id FROM parsers WHERE filename='t_int.py'").fetchone()[0]
        conn.execute("INSERT INTO channels (name, type, config) "
                     "VALUES ('密钥测试通道', 'dingtalk', '{\"token\":\"SECRET-CONFIG-1\"}')")
        cid = conn.execute("SELECT id FROM channels WHERE name='密钥测试通道'").fetchone()[0]
        tid = db.get_templates()[0]["id"]        # 建库时种下的默认模板
        conn.commit()
        return pid, cid, tid

    def test_external_can_assemble_full_flow(self):
        pid, cid, tid = self._seed_components()
        key, secret = self._issue(["assemble", "read"])
        resp = self._call("POST", "/api/sources/full", key=(key["key_id"], secret),
                          body={"name": "外部组装流", "slug": "ext-flow", "parser_id": pid,
                                "bindings": [{"channel_id": cid, "template_id": tid}]})
        assert resp.status_code == 201, resp.data[:300]
        out = json.loads(resp.data)
        assert out["status"] == "ok" and out["id"] and len(out["bindings"]) == 1

    def test_delivery_status_is_masked(self):
        db = self._db()
        _, cid, _ = self._seed_components()
        conn = db._conn()
        results = json.dumps([{
            "ch_name": "密钥测试通道", "ch_type": "dingtalk", "channel_id": cid,
            "ok": True, "error": None, "raw_body": "SECRET-RAW-9", "msg_json": "{}",
        }], ensure_ascii=False)
        conn.execute("INSERT INTO message_log (trace_id, source_id, source_name, raw_body, "
                     "status, channel_results) VALUES ('TR-DEL-1', 1, 'src', "
                     "'RAW-SECRET-7', 'SUCCESS', ?)", (results,))
        conn.commit()
        key, secret = self._issue(["read"])
        resp = self._call("GET", "/api/delivery/TR-DEL-1", key=(key["key_id"], secret))
        assert resp.status_code == 200, resp.data[:200]
        body = resp.data.decode()
        payload = json.loads(body)
        assert payload["status"] == "SUCCESS"
        assert payload["channel_results"][0]["ok"] is True
        # 脱敏：原始 webhook 内容与通道凭据都不许出现
        for leak in ("SECRET-RAW-9", "RAW-SECRET-7", "SECRET-CONFIG-1", "msg_json"):
            assert leak not in body, "投递状态接口泄露了 %s" % leak

    def test_delivery_unknown_trace_404(self):
        key, secret = self._issue(["read"])
        resp = self._call("GET", "/api/delivery/NOPE-1", key=(key["key_id"], secret))
        assert resp.status_code == 404

    def test_last_used_at_recorded(self):
        key, secret = self._issue(["read"])
        self._call("GET", "/api/config", key=(key["key_id"], secret))
        row = self._db().get_api_key_by_key_id(key["key_id"])
        assert row["last_used_at"], "审计字段应记录最后使用时间"
