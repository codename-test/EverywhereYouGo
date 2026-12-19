#!/usr/bin/python3
# -*- coding: UTF-8 -*-
"""MQTT 发布通道（零依赖，自实现 MQTT 3.1.1）

刻意不用 paho-mqtt 等第三方库，只用标准库 socket/ssl 完成
CONNECT → CONNACK → PUBLISH(QoS 0) → DISCONNECT，
因此不引入任何外部网关或依赖，也不会与 EGo 的韧性层打架。

报文编码按 MQTT 3.1.1 规范（MQTT-3.1.1-2 / 4 / 5）：
  CONNECT   0x10 | 剩余长度 | "MQTT" 0x04 flags keepalive
  CONNACK   0x20 0x02 session_present return_code
  PUBLISH   0x30|qos<<1|retain | 剩余长度 | topic | [packet_id] | payload
  DISCONNECT 0xC0 0x00
"""

import ssl
import socket
import struct
import json
import log

EGO_MIN_VERSION = "1.3"

# MQTT 3.1.1 控制报文类型（高 4 位）
CONNECT = 0x10
CONNACK = 0x20
PUBLISH = 0x30
DISCONNECT = 0xC0

# CONNACK 返回码 → 可读原因（规范 3.2.2.3）
CONNACK_REASON = {
    0: " accepted",
    1: " unacceptable protocol version",
    2: " identifier rejected",
    3: " server unavailable",
    4: " bad user name or password",
    5: " not authorized",
}


def _remaining_length(n: int) -> bytes:
    """剩余长度是 7 位一组的变长编码（规范 2.2.3）。"""
    out = bytearray()
    while True:
        d = n % 128
        n //= 128
        if n:
            d |= 0x80
        out.append(d)
        if not n:
            return bytes(out)


def _mqtt_str(s: str) -> bytes:
    """MQTT 字符串 = 2 字节大端长度 + UTF-8 内容。"""
    b = (s or "").encode("utf-8")
    return struct.pack("!H", len(b)) + b


def _recv_exact(sock: socket.socket, n: int) -> bytes:
    """从 socket 精确读满 n 字节，对端提前关闭则抛异常。"""
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise ConnectionError("broker closed the connection early")
        buf += chunk
    return bytes(buf)


class Channel(BaseChannel):
    CHANNEL_TYPE = "mqtt"
    CHANNEL_NAME = "MQTT"
    CHANNEL_VERSION = "1.0"

    CONFIG_FIELDS = [
        {
            "name": "broker_host",
            "type": "text",
            "label": "Broker Host",
            "label_zh": "Broker 地址",
            "desc": "MQTT broker hostname or IP",
            "desc_zh": "Mosquitto / EMQX 等 broker 的地址",
            "placeholder": "192.168.1.10",
            "required": True,
            "default": "",
        },
        {
            "name": "broker_port",
            "type": "number",
            "label": "Broker Port",
            "label_zh": "Broker 端口",
            "desc": "1883 plain, 8883 TLS",
            "desc_zh": "明文通常 1883，TLS 通常 8883",
            "placeholder": "1883",
            "required": False,
            "default": 1883,
            "min": 1,
            "max": 65535,
        },
        {
            "name": "topic",
            "type": "text",
            "label": "Topic",
            "label_zh": "主题",
            "desc": "Publish topic",
            "desc_zh": "发布的主题，如 emby/notify（不能用通配符 +/#）",
            "placeholder": "emby/notify",
            "required": True,
            "default": "",
        },
        {
            "name": "username",
            "type": "text",
            "label": "Username",
            "label_zh": "用户名",
            "desc": "Broker username (optional)",
            "desc_zh": "broker 需要鉴权时填写，留空为匿名",
            "placeholder": "",
            "required": False,
            "default": "",
        },
        {
            "name": "password",
            "type": "password",
            "label": "Password",
            "label_zh": "密码",
            "desc": "Broker password (optional)",
            "desc_zh": "broker 需要鉴权时填写",
            "placeholder": "",
            "required": False,
            "default": "",
        },
        {
            "name": "client_id",
            "type": "text",
            "label": "Client ID",
            "label_zh": "客户端 ID",
            "desc": "Leave empty to use a random one",
            "desc_zh": "留空则每次随机生成；同名 ID 会互相踢下线",
            "placeholder": "",
            "required": False,
            "default": "",
        },
        {
            "name": "use_tls",
            "type": "checkbox",
            "label": "Use TLS",
            "label_zh": "使用 TLS",
            "desc": "Connect over TLS (usually port 8883)",
            "desc_zh": "勾选后走 TLS（通常 8883 端口）",
            "placeholder": "",
            "required": False,
            "default": False,
        },
        {
            "name": "verify_tls",
            "type": "checkbox",
            "label": "Verify TLS Certificate",
            "label_zh": "校验 TLS 证书",
            "desc": "Uncheck for self-signed certificates",
            "desc_zh": "自签证书时取消勾选，否则校验证书与主机名",
            "placeholder": "",
            "required": False,
            "default": True,
        },
        {
            "name": "retain",
            "type": "checkbox",
            "label": "Retain Message",
            "label_zh": "保留消息",
            "desc": "Broker keeps the last message for new subscribers",
            "desc_zh": "broker 保存最后一条消息，新订阅者立刻收到",
            "placeholder": "",
            "required": False,
            "default": False,
        },
        {
            "name": "payload_format",
            "type": "select",
            "label": "Payload Format",
            "label_zh": "消息格式",
            "desc": "Plain text or JSON",
            "desc_zh": "纯文本（标题+正文）或 JSON（便于自动化解析）",
            "placeholder": "",
            "required": False,
            "default": "text",
            "values": ["text", "json"],
            "value_labels": {
                "text": {"zh": "纯文本（标题 + 正文）", "en": "Plain text (title + body)"},
                "json": {"zh": "JSON（{\"title\",\"message\"}）", "en": "JSON ({\"title\",\"message\"})"},
            },
        },
    ]

    def __init__(self, config: dict):
        super().__init__(config)
        self.broker_host = config.get("broker_host", "")
        try:
            self.broker_port = int(config.get("broker_port", 1883) or 1883)
        except (TypeError, ValueError):
            self.broker_port = 1883
        self.topic = config.get("topic", "")
        self.username = config.get("username", "")
        self.password = config.get("password", "")
        self.client_id = config.get("client_id", "")
        self.use_tls = bool(config.get("use_tls", False))
        self.verify_tls = bool(config.get("verify_tls", True))
        self.retain = bool(config.get("retain", False))
        self.payload_format = config.get("payload_format", "text")

    def _payload(self, title: str, content: str) -> str:
        if self.payload_format == "json":
            return json.dumps({"title": title, "message": content}, ensure_ascii=False)
        return f"{title}\n{content}" if title else (content or "")

    def _connect(self) -> socket.socket:
        sock = socket.create_connection((self.broker_host, self.broker_port), timeout=10)
        if self.use_tls:
            ctx = ssl.create_default_context()
            if not self.verify_tls:
                ctx.check_hostname = False
                ctx.verify_mode = ssl.CERT_NONE
            sock = ctx.wrap_socket(sock, server_hostname=self.broker_host)
        return sock

    def _handshake(self, sock: socket.socket) -> None:
        """发 CONNECT 并等 CONNACK，返回码非 0 抛异常。"""
        import uuid
        client_id = self.client_id or f"ego-{uuid.uuid4().hex[:12]}"
        # flags: clean session(0x02) | username(0x80) | password(0x40)
        flags = 0x02
        if self.username:
            flags |= 0x80
        if self.password:
            flags |= 0x40
        var = _mqtt_str("MQTT") + bytes([0x04, flags]) + struct.pack("!H", 30)
        payload = _mqtt_str(client_id)
        if self.username:
            payload += _mqtt_str(self.username)
        if self.password:
            payload += _mqtt_str(self.password)
        body = var + payload
        sock.sendall(bytes([CONNECT]) + _remaining_length(len(body)) + body)

        hdr = _recv_exact(sock, 1)
        if hdr[0] & 0xF0 != CONNACK:
            raise ConnectionError(f"expected CONNACK, got 0x{hdr[0]:02x}")
        rl = _recv_exact(sock, 1)
        rest = _recv_exact(sock, rl[0])
        rc = rest[1] if len(rest) >= 2 else 1
        if rc != 0:
            reason = CONNACK_REASON.get(rc, f" error {rc}")
            raise ConnectionError(f"CONNACK rejected:{reason}")

    def _publish(self, sock: socket.socket, payload: str) -> None:
        """QoS 0 发布：发完即认为已投递（最多一次语义）。"""
        # 主题不能包含通配符或斜杠以外的非法字符（规范 4.7.3）
        if not self.topic or '+' in self.topic or '#' in self.topic:
            raise ValueError(f"invalid publish topic: {self.topic!r}")
        pkt = PUBLISH | (0 << 1) | (1 if self.retain else 0)
        body = _mqtt_str(self.topic) + payload.encode("utf-8")
        sock.sendall(bytes([pkt]) + _remaining_length(len(body)) + body)

    def send(self, title: str, content: str) -> tuple:
        if not self.broker_host:
            return False, "broker_host 未填写"
        # 发布主题不能含通配符（规范 4.7.3），先校验再连网，省一次无谓连接
        if not self.topic or '+' in self.topic or '#' in self.topic:
            return False, f"topic 不合法（发布不能用 +/# 通配符）: {self.topic!r}"
        sock = None
        try:
            sock = self._connect()
            self._handshake(sock)
            self._publish(sock, self._payload(title, content))
            try:
                sock.sendall(bytes([DISCONNECT, 0x00]))
            except OSError:
                pass  # DISCONNECT 发不出去不影响已投递的消息
            return True, ""
        except Exception as e:
            log.logger.error(f"MQTT 发送失败: {e}")
            return False, str(e)
        finally:
            if sock is not None:
                try:
                    sock.close()
                except OSError:
                    pass

    def test(self) -> bool:
        ok, _ = self.send("EGo 测试", "通道测试成功！")
        return ok
