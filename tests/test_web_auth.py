# tests/test_web_auth.py
"""WebUI 鉴权（多用户 + 角色分级 + 引导模式 + 后门开关）。

覆盖用户裁定：
  1. 多用户：admin 全部 / operator 可编辑但不可上传 / viewer 只读；
  2. 自助设置口令：还没有口令时可用但每次都要进登录页，设了口令后必须口令进入；
  3. 允许后门：EGO_AUTH_DISABLED=1 时完全免鉴权。
"""
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

os.environ["EGO_SSL_ENABLED"] = "0"


def _fresh_client(disabled=False, auth_token=None):
    """按当前 env 造一个全新 app（create_app 在调用时读 env）。"""
    import auth_users
    import api.auth as auth_mod
    auth_users.invalidate_password_cache()
    auth_mod.reset_throttle()      # 登录失败计数是进程级的，用例之间必须清（含锁定与连续触发）
    from api import create_app
    return create_app().test_client()


def _wipe_users():
    import db, auth_users
    conn = db._conn()
    conn.execute("DELETE FROM users")
    conn.commit()
    auth_users.invalidate_password_cache()


class TestPasswordHash:
    def test_hash_roundtrip_and_no_plaintext(self):
        import auth_users
        h = auth_users.hash_password("s3cret-pass")
        assert h.startswith("pbkdf2_sha256$")
        assert "s3cret-pass" not in h, "哈希里不能含明文"
        assert auth_users.verify_password("s3cret-pass", h)
        assert not auth_users.verify_password("wrong", h)
        assert not auth_users.verify_password("s3cret-pass", "")
        assert not auth_users.verify_password("", h)

    def test_role_matrix_rules(self):
        import auth_users
        assert auth_users.role_allows("viewer", "read")
        assert not auth_users.role_allows("viewer", "write")
        assert auth_users.role_allows("operator", "write")
        assert not auth_users.role_allows("operator", "code")
        assert not auth_users.role_allows("operator", "system")
        assert auth_users.role_allows("admin", "code") and auth_users.role_allows("admin", "system")
        assert auth_users.role_allows("viewer", "self"), "任何角色都能改自己口令"
        assert auth_users.normalize_role("hacker", "viewer") == "viewer"


@pytest.fixture(autouse=True, scope="module")
def _no_global_token():
    orig_tok = os.environ.pop("EGO_AUTH_TOKEN", None)
    orig_bd = os.environ.pop("EGO_AUTH_DISABLED", None)
    orig_ack = os.environ.pop("EGO_AUTH_DISABLED_ACK", None)
    try:
        yield
    finally:
        if orig_tok:
            os.environ["EGO_AUTH_TOKEN"] = orig_tok
        if orig_bd:
            os.environ["EGO_AUTH_DISABLED"] = orig_bd
        if orig_ack:
            os.environ["EGO_AUTH_DISABLED_ACK"] = orig_ack


class TestSetupMode:
    """还没有任何口令：可用，但页面必须每次先进登录页。"""

    @classmethod
    def setup_class(cls):
        import db
        db.init_db()
        cls.client = _fresh_client()

    def setup_method(self):
        _wipe_users()

    def test_page_requires_clickthrough(self):
        r = self.client.get("/settings")
        assert r.status_code == 302 and "/login" in r.headers["Location"]
        r2 = self.client.get("/settings", follow_redirects=False)
        assert r2.status_code == 302, "没登录就还是不能看页面"

    def test_enter_grants_non_persistent_session(self):
        r = self.client.post("/login", data={"action": "enter"})
        assert r.status_code == 302
        assert self.client.get("/settings").status_code == 200
        cookie = r.headers.get("Set-Cookie", "")
        assert "Max-Age" not in cookie and "expires" not in cookie.lower(), \
            "引导模式会话必须是会话级（关浏览器就得重新进）"

    def test_api_still_open_in_setup_mode(self):
        assert self.client.get("/api/sources").status_code == 200

    def test_setup_page_shows_warning(self):
        c = _fresh_client()          # 换无 session 的新 client（共享 client 已被前面的用例登录）
        html = c.get("/login").data.decode("utf-8")
        assert "action" in html and "setup" in html and "enter" in html

    def test_setup_creates_admin_and_switches_to_strict(self):
        r = self.client.post("/login", data={"action": "setup", "username": "owner",
                                             "password": "good-pass-1"})
        assert r.status_code == 302
        # 设了口令之后：免口令进入必须被拒
        c2 = _fresh_client()
        assert c2.post("/login", data={"action": "enter"}).status_code == 401
        assert c2.post("/login", data={"action": "setup", "username": "x",
                                       "password": "another-pass"}).status_code == 403
        # 必须账号口令登录
        assert c2.get("/settings").status_code == 302
        assert c2.post("/login", data={"action": "login", "username": "owner",
                                       "password": "good-pass-1"}).status_code == 302
        assert c2.get("/settings").status_code == 200

    def test_short_password_rejected(self):
        r = self.client.post("/login", data={"action": "setup", "username": "owner",
                                             "password": "123"})
        assert r.status_code == 400


class TestStrictRoles:
    """有口令后：角色决定能做什么。"""

    @classmethod
    def setup_class(cls):
        import db
        db.init_db()

    def setup_method(self):
        _wipe_users()
        self.client = _fresh_client()
        assert self.client.post("/login", data={"action": "setup", "username": "root",
                                                "password": "root-pass-1"}).status_code == 302
        for name, role in (("op", "operator"), ("ro", "viewer")):
            r = self.client.post("/api/users", json={"username": name,
                                                     "password": "pass-" + role,
                                                     "role": role})
            assert r.status_code == 201, r.data[:200]
        self.admin = self.client

    def _client_as(self, username, password):
        c = _fresh_client()
        r = c.post("/login", data={"action": "login", "username": username, "password": password})
        assert r.status_code == 302, (username, r.status_code)
        return c

    def test_viewer_is_read_only(self):
        ro = self._client_as("ro", "pass-viewer")
        assert ro.get("/api/sources").status_code == 200
        r = ro.post("/api/templates", json={"name": "viewer-write-should-fail"})
        assert r.status_code == 403, r.data[:200]
        assert json.loads(r.data)["error_code"] == "insufficient_role"
        assert json.loads(r.data)["required_role"] == "operator"

    def test_operator_can_edit_but_not_upload_or_system(self):
        op = self._client_as("op", "pass-operator")
        ok = op.post("/api/templates", json={"name": "op-can-create"})
        assert ok.status_code in (200, 201), ok.data[:200]
        # 上传代码必须拒
        up = op.post("/api/parsers", data={"name": "op-upload", "content": "def parse(x): return x"})
        assert up.status_code == 403, up.data[:200]
        assert json.loads(up.data)["error_code"] == "insufficient_role"
        # 系统面（设置 / 备份 / 账号）必须拒
        assert op.post("/api/settings", json={"log_level": "INFO"}).status_code == 403
        assert op.get("/api/backup").status_code == 403, "操作员不能下载含凭据的备份"
        assert op.get("/api/users").status_code == 403

    def test_admin_can_do_all_managed_endpoints(self):
        assert self.admin.get("/api/users").status_code == 200
        assert self.admin.get("/api/backup").status_code == 200

    def test_wrong_password_and_throttle(self):
        c = _fresh_client()
        for _ in range(5):
            r = c.post("/login", data={"action": "login", "username": "root", "password": "nope"})
            assert r.status_code == 401
        assert c.post("/login", data={"action": "login", "username": "root",
                                      "password": "nope"}).status_code == 429, "失败 5 次应锁"

    def test_change_own_password_requires_old(self):
        ro = self._client_as("ro", "pass-viewer")
        bad = ro.post("/api/users/me/password", json={"old_password": "wrong",
                                                      "password": "brand-new-1"})
        assert bad.status_code == 403
        assert json.loads(bad.data)["error_code"] == "old_password_mismatch"
        good = ro.post("/api/users/me/password", json={"old_password": "pass-viewer",
                                                       "password": "brand-new-1"})
        assert good.status_code == 200
        c2 = _fresh_client()
        assert c2.post("/login", data={"action": "login", "username": "ro",
                                       "password": "brand-new-1"}).status_code == 302

    def test_admin_cannot_delete_self(self):
        users = json.loads(self.admin.get("/api/users").data)
        me = [u for u in users if u["username"] == "root"][0]
        r = self.admin.delete("/api/users/%d" % me["id"])
        assert r.status_code == 400
        assert json.loads(r.data)["error_code"] == "cannot_delete_self"

    def test_password_not_stored_in_plaintext(self):
        import db
        row = db._conn().execute("SELECT pw_hash FROM users WHERE username='root'").fetchone()
        assert "root-pass-1" not in row["pw_hash"]
        assert row["pw_hash"].startswith("pbkdf2_sha256$")


class TestBackdoor:
    """EGO_AUTH_DISABLED=1：完全免鉴权（用户批准保留的后门）。"""

    def _client(self, ack=True):
        os.environ["EGO_AUTH_DISABLED"] = "1"
        if ack:
            os.environ["EGO_AUTH_DISABLED_ACK"] = "risk"
        else:
            os.environ.pop("EGO_AUTH_DISABLED_ACK", None)
        try:
            return _fresh_client()
        finally:
            os.environ.pop("EGO_AUTH_DISABLED", None)
            os.environ.pop("EGO_AUTH_DISABLED_ACK", None)

    def test_pages_and_api_open_without_login(self):
        c = self._client()
        assert c.get("/settings").status_code == 200
        assert c.get("/api/users").status_code == 200
        assert c.get("/api/backup").status_code == 200

    def test_backdoor_ignored_without_ack(self):
        """v1.3.3 起：只配 EGO_AUTH_DISABLED 不生效，必须 EGO_AUTH_DISABLED_ACK=risk。"""
        c = self._client(ack=False)
        assert c.get("/api/users").status_code == 401, "未 ACK 时后门不应生效"
        assert c.get("/settings").status_code == 302, "未 ACK 时页面要跳登录"

    def test_login_page_redirects_home(self):
        c = self._client()
        r = c.get("/login")
        assert r.status_code == 302 and r.headers["Location"] == "/"
