# tests/test_native_channels.py
"""原生推送 / MQTT / SMTP 增强通道。

覆盖三类真实坑：
  1. 「HTTP 200 但 body 里是错误」的判活陷阱（Server酱 / PushDeer / Slack）
     —— 只看状态码会把失败当成功，进而污染熔断计数
  2. 错误详情只在 body 的服务（Pushover errors / Discord message）
  3. MQTT 自实现报文：CONNECT/CONNACK/PUBLISH/DISCONNECT 必须逐字节正确，
     认证被拒（CONNACK rc≠0）必须报错，不能静默"成功"
"""
import json
import os
import socket
import struct
import sys
import threading

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import channel_loader

STEMS = ["ntfy", "pushover", "serverchan", "pushdeer", "gotify",
         "discord", "slack", "mqtt"]
MODS = {s: channel_loader.load_plugin(f"{s}.py") for s in STEMS}
MODS["smtp_email"] = channel_loader.load_plugin("smtp_email.py")


def _cfg(stem, **over):
    """按 CONFIG_FIELDS 的 default 造配置，再覆盖指定项。"""
    fields = MODS[stem].Channel.CONFIG_FIELDS
    cfg = {f["name"]: f.get("default", "") for f in fields}
    cfg.update(over)
    return cfg


class FakeResp:
    def __init__(self, status=200, payload=None, text=None):
        self.status_code = status
        self._payload = payload
        self.text = text if text is not None else (
            json.dumps(payload) if payload is not None else "")

    def json(self):
        if self._payload is None:
            raise ValueError("not json")
        return self._payload


def _patch_post(monkeypatch, stem, resp=None, exc=None, capture=None):
    """替换通道模块里的 requests.post，返回它收到的调用参数。"""
    import types

    def fake_post(url, **kw):
        if capture is not None:
            capture.update({"url": url, **kw})
        if exc:
            raise exc
        return resp if resp is not None else FakeResp()

    mod = MODS[stem]
    for name in dir(mod):
        obj = getattr(mod, name)
        if isinstance(obj, types.ModuleType) and obj.__name__ == "requests":
            monkeypatch.setattr(obj, "post", fake_post)
            return capture
    # requests 没被 import 说明通道不该用它
    raise AssertionError(f"{stem} 没有 import requests")


# ──────────────── 契约 ────────────────

def test_all_eight_plugins_load():
    for stem in STEMS:
        assert MODS[stem].Channel is not None, f"{stem} 加载失败"
        assert MODS[stem].Channel.CHANNEL_TYPE == stem


def test_each_declares_min_version():
    """新通道声明所属的 EGo 版本系列（本仓库里 EGO_MIN_VERSION 是 metadata，
    由 plugin_paths.read_source_meta 正则读取，格式按约定是主版本如 "1.3"）。
    这些通道随 1.3.3 发布，故声明 "1.3"。"""
    for stem in STEMS:
        ver = getattr(MODS[stem], "EGO_MIN_VERSION", None)
        assert ver == "1.3", f"{stem} 的 EGO_MIN_VERSION 应为 '1.3'，实际 {ver!r}"


def test_fields_have_chinese_and_types():
    for stem in STEMS:
        for f in MODS[stem].Channel.CONFIG_FIELDS:
            assert f.get("label_zh"), f"{stem}.{f['name']} 缺 label_zh"
            assert f.get("desc_zh"), f"{stem}.{f['name']} 缺 desc_zh"
            assert f["type"] in ("text", "textarea", "password", "number",
                                 "checkbox", "select"), f"{stem}.{f['name']} 类型非法"


def test_secret_fields_are_password_type():
    """密钥类字段必须是 password，前端才会打码、备份才会脱敏。"""
    secret_names = {"access_token", "api_token", "user_key", "send_key",
                    "push_key", "app_token", "webhook_url", "password"}
    for stem in STEMS:
        for f in MODS[stem].Channel.CONFIG_FIELDS:
            if f["name"] in secret_names:
                assert f["type"] == "password", f"{stem}.{f['name']} 应为 password"


def test_new_secret_names_are_redacted_in_export():
    """新通道的密钥名必须落进备份 Export 的脱敏规则，否则明文泄露。"""
    from api.backup import _SENSITIVE_KEYS, _mask_config
    cfg = {"user_key": "u" * 28, "send_key": "SCTxxx", "push_key": "k" * 32,
           "app_token": "Atok", "webhook_url": "https://hooks.slack.com/x",
           "topic": "emby"}
    masked = _mask_config(cfg)
    for k in ("user_key", "send_key", "push_key", "app_token", "webhook_url"):
        assert masked[k] == "***", f"{k} 未被脱敏（规则：{list(_SENSITIVE_KEYS)}）"
    assert masked["topic"] == "emby", "非敏感字段不该被脱敏"


def test_select_fields_have_labels_for_every_value():
    """select 的每个候选都要有人性化标签，且与 values 一致。"""
    for stem in STEMS + ["smtp_email"]:
        for f in MODS[stem].Channel.CONFIG_FIELDS:
            if f["type"] != "select":
                continue
            assert f.get("values"), f"{stem}.{f['name']} select 缺 values"
            labels = f.get("value_labels") or {}
            for v in f["values"]:
                assert v in labels, f"{stem}.{f['name']} 候选 {v} 缺标签"
                assert labels[v].get("zh") and labels[v].get("en")


def test_checkbox_defaults_are_bool():
    for stem in STEMS:
        for f in MODS[stem].Channel.CONFIG_FIELDS:
            if f["type"] == "checkbox":
                assert isinstance(f.get("default"), bool), \
                    f"{stem}.{f['name']} checkbox 默认值应是布尔"


# ──────────────── 判活陷阱：HTTP 200 + body 报错 ────────────────

def test_serverchan_http200_body_error_fails(monkeypatch):
    ch = MODS["serverchan"].Channel(_cfg("serverchan", send_key="SCTxxx"))
    _patch_post(monkeypatch, "serverchan",
                FakeResp(200, {"code": 10002, "message": "触发上限"}))
    ok, err = ch.send("t", "b")
    assert ok is False, "Server酱 200 + code≠0 必须判失败"
    assert "10002" in err and "触发上限" in err


def test_serverchan_success(monkeypatch):
    ch = MODS["serverchan"].Channel(_cfg("serverchan", send_key="SCTxxx"))
    cap = {}
    _patch_post(monkeypatch, "serverchan", FakeResp(200, {"code": 0}), capture=cap)
    ok, err = ch.send("标题", "正文")
    assert ok is True, err
    assert cap["data"]["desp"] == "正文"
    assert "SCTxxx.send" in cap["url"]


def test_pushdeer_http200_failure_fails(monkeypatch):
    ch = MODS["pushdeer"].Channel(_cfg("pushdeer", push_key="k" * 32))
    _patch_post(monkeypatch, "pushdeer",
                FakeResp(200, {"success": False, "error": "invalid pushkey"}))
    ok, err = ch.send("t", "b")
    assert ok is False, "PushDeer 200 + success=false 必须判失败"
    assert "invalid pushkey" in err


def test_pushdeer_success(monkeypatch):
    ch = MODS["pushdeer"].Channel(_cfg("pushdeer", push_key="k" * 32))
    _patch_post(monkeypatch, "pushdeer",
                FakeResp(200, {"success": True, "pushok": True}))
    assert ch.send("t", "b")[0] is True


def test_slack_http200_non_ok_body_fails(monkeypatch):
    ch = MODS["slack"].Channel(_cfg("slack", webhook_url="https://hooks.slack.com/x"))
    _patch_post(monkeypatch, "slack", FakeResp(200, text="invalid_payload"))
    ok, err = ch.send("t", "b")
    assert ok is False, "Slack 只有 body 为 ok 才算成功"
    assert "invalid_payload" in err


def test_slack_ok_body_succeeds(monkeypatch):
    ch = MODS["slack"].Channel(_cfg("slack", webhook_url="https://hooks.slack.com/x"))
    _patch_post(monkeypatch, "slack", FakeResp(200, text="ok"))
    assert ch.send("t", "b")[0] is True


def test_pushover_error_detail_from_body(monkeypatch):
    ch = MODS["pushover"].Channel(_cfg("pushover", api_token="a" * 30,
                                       user_key="u" * 28))
    _patch_post(monkeypatch, "pushover",
                FakeResp(400, {"errors": ["could not verify the user/key pair"]}))
    ok, err = ch.send("t", "b")
    assert ok is False
    assert "could not verify" in err, "Pushover 的 400 语义全在 body errors 里"


def test_discord_error_message_from_body(monkeypatch):
    ch = MODS["discord"].Channel(_cfg("discord", webhook_url="https://discord.com/api/webhooks/a/b"))
    _patch_post(monkeypatch, "discord",
                FakeResp(429, {"message": "You are being rate limited."}))
    ok, err = ch.send("t", "b")
    assert ok is False and "rate limited" in err


def test_discord_204_is_success(monkeypatch):
    ch = MODS["discord"].Channel(_cfg("discord", webhook_url="https://discord.com/api/webhooks/a/b"))
    _patch_post(monkeypatch, "discord", FakeResp(204, text=""))
    assert ch.send("t", "b")[0] is True


def test_ntfy_success_and_headers(monkeypatch):
    ch = MODS["ntfy"].Channel(_cfg("ntfy", topic="emby", priority=5, tags="warning"))
    cap = {}
    _patch_post(monkeypatch, "ntfy", FakeResp(200, {"id": "abc"}), capture=cap)
    assert ch.send("标题", "正文")[0] is True
    assert cap["url"].endswith("/emby")
    assert cap["headers"]["X-Priority"] == "5"
    assert cap["headers"]["X-Tags"] == "warning"


def test_ntfy_401_fails(monkeypatch):
    ch = MODS["ntfy"].Channel(_cfg("ntfy", topic="emby"))
    _patch_post(monkeypatch, "ntfy", FakeResp(401, {"code": 401, "message": "unauthorized"}))
    ok, err = ch.send("t", "b")
    assert ok is False and "401" in err


def test_gotify_posts_token_and_priority(monkeypatch):
    ch = MODS["gotify"].Channel(_cfg("gotify", server_url="http://h:8080",
                                     app_token="Atok", priority=9))
    cap = {}
    _patch_post(monkeypatch, "gotify", FakeResp(200, {"id": 1}), capture=cap)
    assert ch.send("标题", "正文")[0] is True
    assert cap["params"]["token"] == "Atok"
    assert cap["json"]["priority"] == 9


# ──────────────── MQTT：自实现 3.1.1 报文 ────────────────

def _read_varint(sock):
    mult, val = 1, 0
    while True:
        b = sock.recv(1)
        if not b:
            raise ConnectionError("closed")
        val += (b[0] & 0x7F) * mult
        if not b[0] & 0x80:
            return val
        mult *= 128


class FakeBroker(threading.Thread):
    """极简 MQTT broker：验证报文结构并按设定返回 CONNACK 返回码。"""

    def __init__(self, connack_rc=0, require_auth=None):
        super().__init__(daemon=True)
        self.connack_rc = connack_rc
        self.require_auth = require_auth        # (user, password) 或 None
        self.srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.srv.bind(("127.0.0.1", 0))
        self.srv.listen(1)
        self.port = self.srv.getsockname()[1]
        self.packets = []
        self.publish_topic = None
        self.publish_payload = None
        self.publish_retain = None
        self.publish_qos = None
        self.connect_flags = None

    def run(self):
        try:
            conn, _ = self.srv.accept()
        except OSError:
            return
        try:
            while True:
                hdr = conn.recv(1)
                if not hdr:
                    break
                ctrl = hdr[0]
                rl = _read_varint(conn)
                body = b""
                while len(body) < rl:
                    chunk = conn.recv(rl - len(body))
                    if not chunk:
                        break
                    body += chunk
                self.packets.append(ctrl & 0xF0)

                if ctrl & 0xF0 == 0x10:          # CONNECT
                    # 变量头：名称(6) + level(1) + flags(1) + keepalive(2) → flags 在 [7]
                    self.connect_flags = body[7]
                    if self.require_auth:
                        # 变量头 10 字节（"MQTT"+level+flags+keepalive），
                        # payload 依次是 client_id、[username]、[password]
                        strs = self._strings(body, 10)
                        user = strs[1] if len(strs) > 1 else ""
                        pwd = strs[2] if len(strs) > 2 else ""
                        if (user, pwd) != self.require_auth:
                            conn.sendall(b"\x20\x02\x00\x04")   # rc=4 认证失败
                            return
                    conn.sendall(b"\x20\x02\x00\x00")           # rc=0 接受
                elif ctrl & 0xF0 == 0x30:        # PUBLISH
                    self.publish_qos = (ctrl >> 1) & 3
                    self.publish_retain = ctrl & 1
                    tlen = struct.unpack("!H", body[:2])[0]
                    self.publish_topic = body[2:2 + tlen].decode()
                    rest = body[2 + tlen:]
                    if self.publish_qos:         # QoS>0 才有 packet id
                        rest = rest[2:]
                    self.publish_payload = rest.decode()
                elif ctrl & 0xF0 == 0xC0:        # DISCONNECT
                    break
        finally:
            conn.close()
            self.srv.close()

    @staticmethod
    def _strings(body, off):
        """按 MQTT 字符串规则（2 字节长度 + UTF-8）依次取值。"""
        out = []
        while off + 2 <= len(body):
            ln = struct.unpack("!H", body[off:off + 2])[0]
            chunk = body[off + 2:off + 2 + ln]
            out.append(chunk.decode("utf-8", "replace"))
            off += 2 + ln
        return out

    def _stop(self):
        try:
            self.srv.close()
        except OSError:
            pass


def _mqtt_ch(broker, **over):
    cfg = _cfg("mqtt", broker_host="127.0.0.1", broker_port=broker.port,
               topic="emby/notify", **over)
    return MODS["mqtt"].Channel(cfg)


def test_mqtt_connect_publish_disconnect_flow():
    broker = FakeBroker()
    broker.start()
    ch = _mqtt_ch(broker, client_id="ego-test")
    ok, err = ch.send("标题", "正文")
    broker.join(timeout=5)
    assert ok is True, err
    # CONNECT(0x10) → PUBLISH(0x30) → DISCONNECT(0xC0)
    assert broker.packets == [0x10, 0x30, 0xC0], broker.packets
    assert broker.publish_topic == "emby/notify"
    assert broker.publish_qos == 0
    assert "标题" in broker.publish_payload and "正文" in broker.publish_payload


def test_mqtt_json_payload_and_retain():
    broker = FakeBroker()
    broker.start()
    ch = _mqtt_ch(broker, payload_format="json", retain=True)
    assert ch.send("标题", "正文")[0] is True
    broker.join(timeout=5)
    assert broker.publish_retain == 1
    parsed = json.loads(broker.publish_payload)
    assert parsed == {"title": "标题", "message": "正文"}


def test_mqtt_auth_rejected_reports_reason():
    broker = FakeBroker(require_auth=("bob", "s3cret"))
    broker.start()
    ch = _mqtt_ch(broker, username="bob", password="wrong")
    ok, err = ch.send("t", "b")
    broker.join(timeout=5)
    assert ok is False, "CONNACK rc≠0 必须失败，不能静默成功"
    assert "bad user name or password" in err


def test_mqtt_sends_credentials_flags():
    broker = FakeBroker(require_auth=("bob", "s3cret"))
    broker.start()
    ch = _mqtt_ch(broker, username="bob", password="s3cret")
    assert ch.send("t", "b")[0] is True
    broker.join(timeout=5)
    # flags: clean session 0x02 | username 0x80 | password 0x40
    assert broker.connect_flags == 0x02 | 0x80 | 0x40


def test_mqtt_connection_refused():
    ch = MODS["mqtt"].Channel(_cfg("mqtt", broker_host="127.0.0.1",
                                   broker_port=1, topic="x"))
    ok, err = ch.send("t", "b")
    assert ok is False and err


def test_mqtt_rejects_wildcard_topic():
    ch = MODS["mqtt"].Channel(_cfg("mqtt", broker_host="127.0.0.1",
                                   broker_port=1883, topic="emby/#"))
    ok, err = ch.send("t", "b")
    assert ok is False and "topic" in err


# ──────────────── SMTP 增强 ────────────────

SMTP = channel_loader.load_plugin("smtp_email.py")
EmailChannel = SMTP.Channel


def _smtp_cfg(**over):
    base = {"provider": "custom", "smtp_host": "smtp.example.com",
            "smtp_port": "465", "username": "me@example.com",
            "password": "code", "to_addrs": "a@x.com"}
    base.update(over)
    return base


def test_provider_preset_fills_host_and_port():
    ch = EmailChannel(_smtp_cfg(provider="qq", smtp_host="", smtp_port=""))
    assert ch.host == "smtp.qq.com"
    assert ch.port == 465
    assert ch._resolve_encryption() == "ssl"


def test_provider_outlook_uses_starttls_port():
    ch = EmailChannel(_smtp_cfg(provider="outlook", smtp_host="", smtp_port=""))
    assert (ch.host, ch.port) == ("smtp.office365.com", 587)
    assert ch._resolve_encryption() == "starttls"


def test_custom_provider_keeps_user_values():
    ch = EmailChannel(_smtp_cfg(provider="custom", smtp_host="mail.x.com",
                                smtp_port="2525"))
    assert (ch.host, ch.port) == ("mail.x.com", 2525)


def test_legacy_config_without_provider_still_works():
    """老配置（没有 provider 键）必须照旧工作。"""
    ch = EmailChannel({"smtp_host": "smtp.qq.com", "smtp_port": "465",
                       "username": "me@qq.com", "password": "c",
                       "to_addrs": "a@x.com"})
    assert (ch.host, ch.port) == ("smtp.qq.com", 465)
    assert ch._validate() is None


def test_bcc_counted_as_recipient():
    ch = EmailChannel(_smtp_cfg(to_addrs="a@x.com", bcc_addrs="b@x.com, c@x.com"))
    assert ch._all_recipients() == ["a@x.com", "b@x.com", "c@x.com"]


def test_recipients_deduped_case_insensitive():
    ch = EmailChannel(_smtp_cfg(to_addrs="A@x.com", cc_addrs="a@x.com",
                                bcc_addrs="b@x.com"))
    assert ch._all_recipients() == ["A@x.com", "b@x.com"]


def test_from_name_in_header():
    ch = EmailChannel(_smtp_cfg(from_name="Emby 更新"))
    msg = ch._build_message("t", "b", to_one="a@x.com")
    assert "Emby" in str(msg["From"])


def test_per_recipient_header_only_shows_self():
    ch = EmailChannel(_smtp_cfg(to_addrs="a@x.com,b@x.com"))
    msg = ch._build_message("t", "b", to_one="b@x.com")
    assert msg["To"] == "b@x.com", "逐收件人投递时表头不能暴露其他人"
