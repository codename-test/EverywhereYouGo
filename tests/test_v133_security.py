# tests/test_v133_security.py
# v1.3.3 安全加固回归用例：CSRF / 会话撤销 / 可信代理 / 改口令限流 /
# nonce 顺序 / PBKDF2 参数范围 / SMTP 部分成功 / health 暴露后门
import json
import os
import smtplib
import sys
import time

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

os.environ["EGO_SSL_ENABLED"] = "0"

ADMIN = "sec_admin"
ADMIN_PW = "sec-pass-1"
OP = "sec_op"
OP_PW = "sec-op-pass-1"


def _clear_throttle():
    import api.auth as auth_mod
    auth_mod.reset_throttle()


def _wipe_users():
    import db, auth_users
    conn = db._conn()
    conn.execute("DELETE FROM users")
    conn.commit()
    auth_users.invalidate_password_cache()
    auth_users.invalidate_session_cache()


def _fresh_client(disabled=False, clear_throttle=True):
    import auth_users
    auth_users.invalidate_password_cache()
    if clear_throttle:
        _clear_throttle()
    from api import create_app
    return create_app().test_client()


def _admin_client():
    # 引导模式建第一个管理员：拿到带 csrf/uid/sv 的会话
    _wipe_users()
    os.environ.pop("EGO_AUTH_DISABLED", None)
    os.environ.pop("EGO_AUTH_DISABLED_ACK", None)
    c = _fresh_client()
    r = c.post("/login", data={"action": "setup", "username": ADMIN, "password": ADMIN_PW})
    assert r.status_code == 302, r.data[:200]
    return c


def _csrf_of(client):
    with client.session_transaction() as s:
        return s.get("csrf")


def _make_op(admin):
    r = admin.post("/api/users", json={"username": OP, "password": OP_PW, "role": "operator"})
    assert r.status_code == 201, r.data[:200]
    users = json.loads(admin.get("/api/users").data)
    return [u for u in users if u["username"] == OP][0]


def _login(user, pw, remote=None, clear=True):
    c = _fresh_client(clear_throttle=clear)
    kw = {"environ_base": {"REMOTE_ADDR": remote}} if remote else {}
    r = c.post("/login", data={"action": "login", "username": user, "password": pw}, **kw)
    return c, r


class TestCsrf:
    def test_missing_token_rejected(self):
        admin = _admin_client()
        with admin.session_transaction() as s:
            s.pop("csrf", None)          # 模拟没带 token 的跨站表单
        r = admin.post("/api/users", json={"username": "x1", "password": "abcdef1", "role": "viewer"})
        assert r.status_code == 403
        assert json.loads(r.data)["error_code"] == "csrf_missing"

    def test_wrong_token_rejected(self):
        admin = _admin_client()
        assert _csrf_of(admin), "登录后应签发 csrf"
        r = admin.post("/api/users", json={"username": "x2", "password": "abcdef1", "role": "viewer"},
                       headers={"X-CSRF-Token": "bogus"})
        assert r.status_code == 403
        assert json.loads(r.data)["error_code"] == "csrf_mismatch"

    def test_cross_origin_rejected(self):
        admin = _admin_client()
        tok = _csrf_of(admin)
        r = admin.post("/api/users", json={"username": "x3", "password": "abcdef1", "role": "viewer"},
                       headers={"X-CSRF-Token": tok, "Origin": "https://evil.example"})
        assert r.status_code == 403
        assert json.loads(r.data)["error_code"] == "cross_origin"

    def test_same_origin_post_ok(self):
        admin = _admin_client()
        tok = _csrf_of(admin)
        r = admin.post("/api/users", json={"username": "ok1", "password": "abcdef1", "role": "viewer"},
                       headers={"X-CSRF-Token": tok, "Origin": "http://localhost"})
        assert r.status_code == 201, r.data[:200]

    def test_unauthenticated_post_not_blocked_by_csrf(self):
        # 登录页的 lang 切换没有会话，不该被 CSRF 拦
        c = _fresh_client()
        r = c.post("/api/lang", json={"lang": "en"})
        assert r.status_code == 200

    def test_logout_requires_post_and_token(self):
        admin = _admin_client()
        assert admin.get("/logout").status_code == 405, "退出登录不能再是 GET"
        tok = _csrf_of(admin)
        r = admin.post("/logout", data={"csrf_token": tok})
        assert r.status_code == 302


    def test_backdoor_mode_exempt_from_csrf(self):
        # 后门模式没有鉴权可保护，页面写请求不该被 CSRF 闸拦死
        _wipe_users()
        os.environ["EGO_AUTH_DISABLED"] = "1"
        os.environ["EGO_AUTH_DISABLED_ACK"] = "risk"
        try:
            c = _fresh_client()
            r = c.post("/api/users", json={"username": "bd1", "password": "abcdef1", "role": "viewer"})
            assert r.status_code == 201, r.data[:200]
        finally:
            os.environ.pop("EGO_AUTH_DISABLED", None)
            os.environ.pop("EGO_AUTH_DISABLED_ACK", None)

    def test_setup_mode_session_still_csrf_protected(self):
        # 引导模式点「进入」产生的 session 也要受 CSRF 保护
        _wipe_users()
        c = _fresh_client()
        r = c.post("/login", data={"action": "enter"})
        assert r.status_code == 302
        with c.session_transaction() as s:
            assert s.get("csrf"), "引导模式 session 也要签发 csrf"
            s.pop("csrf")
        bad = c.post("/api/templates", json={"name": "t", "engine": "jinja2"})
        assert bad.status_code == 403

class TestSessionRevocation:
    def test_role_change_takes_effect_immediately(self):
        admin = _admin_client()
        op = _make_op(admin)
        opc, r = _login(OP, OP_PW)
        assert r.status_code == 302
        assert admin.put("/api/users/%d" % op["id"], json={"role": "viewer"}).status_code == 200
        # 旧会话立即作废（版本号不符），必须重新登录
        assert opc.get("/api/sources").status_code == 401
        # 重新登录后按新角色判定：viewer 不能碰 system 动作
        opc2, r2 = _login(OP, OP_PW)
        assert r2.status_code == 302
        bad = opc2.post("/api/keys", json={"name": "k", "scopes": ["read:health"]})
        assert bad.status_code == 403
        assert json.loads(bad.data)["error_code"] == "insufficient_role"

    def test_disabled_account_session_rejected(self):
        admin = _admin_client()
        op = _make_op(admin)
        opc, r = _login(OP, OP_PW)
        assert r.status_code == 302
        assert admin.put("/api/users/%d" % op["id"], json={"enabled": False}).status_code == 200
        assert opc.get("/api/users").status_code == 401

    def test_admin_reset_password_revokes_other_session(self):
        admin = _admin_client()
        op = _make_op(admin)
        opc, r = _login(OP, OP_PW)
        assert r.status_code == 302
        assert admin.put("/api/users/%d" % op["id"], json={"password": "rotated-1"}).status_code == 200
        assert opc.get("/api/users").status_code == 401

    def test_self_password_change_keeps_current_session(self):
        admin = _admin_client()
        _make_op(admin)
        opc, r = _login(OP, OP_PW)
        assert r.status_code == 302
        ch = opc.post("/api/users/me/password", json={"old_password": OP_PW, "password": "new-op-1"})
        assert ch.status_code == 200, ch.data[:200]
        # 当前设备保持登录（读得到只读端点），其它设备要重新登录
        assert opc.get("/api/sources").status_code == 200
        c2, r2 = _login(OP, OP_PW)
        assert r2.status_code == 401, "旧口令必须失效"
        c3, r3 = _login(OP, "new-op-1")
        assert r3.status_code == 302

    def test_session_version_defaults_to_one(self):
        import db
        row = db._conn().execute("SELECT session_version FROM users WHERE username=?",
                                 (ADMIN,)).fetchone()
        assert row and int(row[0]) >= 1


class TestNonceOrdering:
    def test_bad_signature_does_not_consume_nonce(self):
        import api_keys, db
        from flask import request as fl_req
        row, secret = api_keys.generate("nonce-order-test", ["read:health"])
        kid = row["key_id"]
        ts = str(int(time.time()))
        nonce = "nonce-order-1"
        app = _fresh_client()
        with app.application.test_request_context(
                "/api/config", method="GET",
                headers={api_keys.H_KEY_ID: kid, api_keys.H_TS: ts,
                         api_keys.H_NONCE: nonce, api_keys.H_SIG: "deadbeef"}):
            got, err = api_keys.verify(fl_req)
        assert got is None and err == "bad signature"
        n = db._conn().execute("SELECT COUNT(*) AS c FROM api_nonces WHERE key_id=?",
                               (kid,)).fetchone()["c"]
        assert n == 0, "错签名不该写 api_nonces"
        sig = None
        with app.application.test_request_context("/api/config", method="GET"):
            sig = api_keys.sign(secret, kid, ts, nonce, "GET",
                                api_keys.request_target(fl_req), b"")
        with app.application.test_request_context(
                "/api/config", method="GET",
                headers={api_keys.H_KEY_ID: kid, api_keys.H_TS: ts,
                         api_keys.H_NONCE: nonce, api_keys.H_SIG: sig}):
            got, err = api_keys.verify(fl_req)
        assert got is not None, err
        n2 = db._conn().execute("SELECT COUNT(*) AS c FROM api_nonces WHERE key_id=?",
                                (kid,)).fetchone()["c"]
        assert n2 == 1
        with app.application.test_request_context(
                "/api/config", method="GET",
                headers={api_keys.H_KEY_ID: kid, api_keys.H_TS: ts,
                         api_keys.H_NONCE: nonce, api_keys.H_SIG: sig}):
            got, err = api_keys.verify(fl_req)
        assert got is None and "replay" in (err or "")


class TestTrustedProxy:
    def test_forged_xff_cannot_move_the_bucket(self, monkeypatch):
        # 默认不信 XFF：伪造这个头既不能把计数挪走，也不能挪回来
        monkeypatch.delenv("EGO_TRUSTED_PROXIES", raising=False)
        _admin_client()
        c = _fresh_client(clear_throttle=False)
        codes = []
        for i in range(6):
            r = c.post("/login", data={"action": "login", "username": ADMIN,
                                      "password": "wrong-%d" % i},
                       headers={"X-Forwarded-For": "9.9.9.%d" % i},
                       environ_base={"REMOTE_ADDR": "10.9.9.9"})
            codes.append(r.status_code)
        assert codes[:5] == [401] * 5
        assert codes[5] == 429, "伪造 XFF 不该换掉限流桶：同一直连 IP 第 6 次必须被锁"

    def test_client_ip_trust_boundary(self, monkeypatch):
        # 默认：不信任何 X-Forwarded-For
        monkeypatch.delenv("EGO_TRUSTED_PROXIES", raising=False)
        app = _fresh_client().application
        import api.auth as auth_mod
        with app.test_request_context("/", headers={"X-Forwarded-For": "9.9.9.9"},
                                      environ_base={"REMOTE_ADDR": "10.0.0.1"}):
            assert auth_mod.client_ip() == "10.0.0.1"
        # 配了可信代理：从右往左取第一个不可信跳，并忽略左侧伪造跳
        monkeypatch.setenv("EGO_TRUSTED_PROXIES", "127.0.0.1")
        with app.test_request_context("/", headers={"X-Forwarded-For": "9.9.9.9, 127.0.0.1"},
                                      environ_base={"REMOTE_ADDR": "127.0.0.1"}):
            assert auth_mod.client_ip() == "9.9.9.9"
        with app.test_request_context("/", headers={"X-Forwarded-For": "1.1.1.1, 9.9.9.9, 127.0.0.1"},
                                      environ_base={"REMOTE_ADDR": "127.0.0.1"}):
            assert auth_mod.client_ip() == "9.9.9.9"
        # 可信代理但没带 XFF：落回 remote_addr
        with app.test_request_context("/", environ_base={"REMOTE_ADDR": "127.0.0.1"}):
            assert auth_mod.client_ip() == "127.0.0.1"
        # CIDR 也支持
        monkeypatch.setenv("EGO_TRUSTED_PROXIES", "10.0.0.0/8")
        with app.test_request_context("/", headers={"X-Forwarded-For": "8.8.8.8"},
                                      environ_base={"REMOTE_ADDR": "10.1.2.3"}):
            assert auth_mod.client_ip() == "8.8.8.8"


class TestThrottleAndHardening:
    def test_password_change_throttled(self):
        admin = _admin_client()
        _make_op(admin)
        opc, r = _login(OP, OP_PW)
        assert r.status_code == 302
        codes = []
        for i in range(6):
            rr = opc.post("/api/users/me/password",
                          json={"old_password": "wrong-%d" % i, "password": "zzz-new-1"})
            codes.append(rr.status_code)
        assert codes[:5] == [403] * 5
        assert codes[5] == 429, "改口令必须纳入限流（原先是空函数）"
        hdr = opc.post("/api/users/me/password", json={"old_password": "x", "password": "zzz-new-1"})
        assert hdr.headers.get("Retry-After")

    def test_out_of_range_iterations_rejected(self):
        import auth_users
        bad = "pbkdf2_sha256$999999999$" + "ab" * 16 + "$" + "cd" * 32
        assert auth_users.verify_password("whatever", bad) is False
        low = "pbkdf2_sha256$1$" + "ab" * 16 + "$" + "cd" * 32
        assert auth_users.verify_password("whatever", low) is False

    def test_password_length_cap(self):
        admin = _admin_client()
        r = admin.post("/api/users", json={"username": "longy",
                                           "password": "x" * 300, "role": "viewer"})
        assert r.status_code == 400
        assert "too long" in json.loads(r.data)["error"]


class TestSMTPPartialSuccess:
    def _channel(self):
        import channel_loader
        mod = channel_loader.load_plugin("smtp_email.py")
        cfg = {"smtp_host": "127.0.0.1", "smtp_port": "2525", "username": "me@example.com",
               "password": "authcode", "from_addr": "", "cc_addrs": "", "encryption": "plain",
               "to_addrs": "a@example.com,b@example.com,c@example.com"}
        return mod.Channel(cfg)

    def test_partial_success_is_visible(self):
        import smtplib as _s
        ch = self._channel()

        class Fake:
            def __init__(self):
                self.n = 0

            def login(self, u, p):
                pass

            def send_message(self, msg, from_addr=None, to_addrs=None):
                self.n += 1
                if self.n == 1:
                    return
                raise _s.SMTPRecipientsRefused({to_addrs[0]: (550, b"refused")})

            def quit(self):
                pass

        calls = []
        ch._connect = lambda: (Fake(), "plain")
        ch._reconnect = lambda server, relogin=False: (calls.append(1), server)[1]
        ok, err = ch.send("t", "c")
        assert ok is True, err
        assert "部分成功 1/3" in err, err
        assert "失败 2" in err, err
        assert not calls, "收件人被拒（5xx）不该重连：重连失败会连累本来能投的人"
        assert "未投递" not in err, err

    def test_disconnected_with_failed_reconnect_skips_rest(self):
        # 连接真断了且重连失败：剩余收件人记为未投递，不再往死连接上投
        import smtplib as _s
        ch = self._channel()

        class Fake:
            def __init__(self):
                self.n = 0

            def login(self, u, p):
                pass

            def send_message(self, msg, from_addr=None, to_addrs=None):
                self.n += 1
                if self.n == 1:
                    return
                raise _s.SMTPServerDisconnected("connection unexpectedly closed")

            def quit(self):
                pass

        ch._connect = lambda: (Fake(), "plain")
        ch._reconnect = lambda server, relogin=False: server   # 重连失败
        ok, err = ch.send("t", "c")
        assert ok is True, err
        assert "未投递" in err, err

    def test_all_failed_is_failure(self):
        import smtplib as _s
        ch = self._channel()

        class Fake:
            def login(self, u, p):
                pass

            def send_message(self, msg, from_addr=None, to_addrs=None):
                raise _s.SMTPRecipientsRefused({to_addrs[0]: (550, b"refused")})

            def quit(self):
                pass

        ch._connect = lambda: (Fake(), "plain")
        ch._reconnect = lambda server, relogin=False: server
        ok, err = ch.send("t", "c")
        assert ok is False
        assert "全部收件人投递失败" in err


class TestReviewFollowUps:
    # 评审第二轮：旧 session 回退 / 账号维度 DoS / 渐进锁定 / 缓存不需人工干预

    def test_legacy_session_without_uid_is_rejected(self):
        admin = _admin_client()
        with admin.session_transaction() as s:
            s.clear()
            s["role"] = "admin"        # 升级前的旧 cookie：只有 role，没有 uid / auth_kind
            s["username"] = "ghost"
        r = admin.get("/api/users")
        assert r.status_code == 401, "无 uid 也无身份来源的旧 session 必须作废"
        with admin.session_transaction() as s:
            assert not s.get("role"), "session 应被清空，要求重新登录"

    def test_setup_mode_session_still_works(self):
        _wipe_users()
        c = _fresh_client()
        assert c.post("/login", data={"action": "enter"}).status_code == 302
        assert c.get("/api/sources").status_code == 200, "引导模式 session（auth_kind=setup）应仍可用"

    def test_setup_created_admin_session_has_uid(self):
        # 引导模式自助设口令建的 session 也必须带 uid，否则无法被撤销
        _wipe_users()
        c = _fresh_client()
        r = c.post("/login", data={"action": "setup", "username": "setup_uid", "password": "sup-pass-1"})
        assert r.status_code == 302
        with c.session_transaction() as s:
            assert s.get("uid"), "setup 建的会话要有账号 id"
            assert s.get("auth_kind") == "user"
        import auth_users
        u = auth_users.get_user("setup_uid")
        auth_users.set_password(u["id"], "rotated-2")
        assert c.get("/api/sources").status_code == 401, "改口令后该会话要失效（不靠人工清缓存）"

    def test_revocation_needs_no_manual_cache_clear(self):
        # 撤销必须即时生效：测试不调 invalidate_session_cache
        admin = _admin_client()
        op = _make_op(admin)
        opc, r = _login(OP, OP_PW)
        assert r.status_code == 302
        assert admin.put("/api/users/%d" % op["id"], json={"enabled": False}).status_code == 200
        assert opc.get("/api/sources").status_code == 401, "停用后旧会话要立即失效"

    def test_account_bucket_does_not_dos_legit_user(self):
        admin = _admin_client()
        _make_op(admin)
        for i in range(20):
            _login(OP, "wrong-%d" % i, remote="10.30.%d.%d" % (i // 10, i % 10), clear=False)
        c, r = _login(OP, OP_PW, remote="10.30.99.99", clear=False)
        assert r.status_code == 302, "错误凭据的惩罚不能把合法用户锁在门外（账号拒绝服务）"

    def test_account_bucket_penalizes_wrong_credentials(self):
        admin = _admin_client()
        _make_op(admin)
        import api.auth as auth_mod
        codes = []
        for i in range(auth_mod._ACCOUNT_MAX_FAILS + 1):
            _c, r = _login(OP, "bad-%d" % i, remote="10.31.%d.%d" % (i // 10, i % 10), clear=False)
            codes.append(r.status_code)
        assert codes[-1] == 429, "账号桶超阈值后，错误凭据要收到 429"
        _c, r = _login(OP, OP_PW, remote="10.31.77.77", clear=False)
        assert r.status_code == 302, "但正确口令必须仍能登录"

    def test_lockout_escalates_and_expires(self, monkeypatch):
        import time as _t
        import api.auth as auth_mod
        auth_mod.reset_throttle()
        monkeypatch.setattr(auth_mod, "_LOGIN_MAX_FAILS", 2)
        monkeypatch.setattr(auth_mod, "_LOGIN_BASE_LOCKOUT", 1)
        for _ in range(2):
            auth_mod.throttle_hit("ip:t-esc")
        assert auth_mod.throttle_blocked("ip:t-esc") is True
        assert 0 < auth_mod.throttle_retry_after("ip:t-esc") <= 1
        _t.sleep(1.2)
        assert auth_mod.throttle_blocked("ip:t-esc") is False, "锁定到期后不该因旧失败记录立刻再锁"
        for _ in range(2):
            auth_mod.throttle_hit("ip:t-esc")
        assert auth_mod.throttle_blocked("ip:t-esc") is True
        ra = auth_mod.throttle_retry_after("ip:t-esc")
        assert 1 < ra <= 2, "连续触发应把锁定时长翻倍，实际 %s" % ra
        auth_mod.reset_throttle()

class TestHealthExposesBackdoor:
    def test_health_reports_auth_disabled(self):
        os.environ["EGO_AUTH_DISABLED"] = "1"
        os.environ["EGO_AUTH_DISABLED_ACK"] = "risk"
        try:
            c = _fresh_client()
            data = json.loads(c.get("/api/health").data)
            assert data["checks"]["auth"]["auth_disabled"] is True
        finally:
            os.environ.pop("EGO_AUTH_DISABLED", None)
            os.environ.pop("EGO_AUTH_DISABLED_ACK", None)

    def test_health_reports_normal_mode(self):
        _admin_client()
        c = _fresh_client()
        data = json.loads(c.get("/api/health").data)
        assert data["checks"]["auth"]["auth_disabled"] is False
