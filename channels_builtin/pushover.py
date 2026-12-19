#!/usr/bin/python3
# -*- coding: UTF-8 -*-
"""Pushover 推送（https://pushover.net/api）

协议：POST https://api.pushover.net/1/messages.json（表单），
token=应用 API Token，user=用户 Key。
失败时 HTTP 400 + JSON {"errors": [...]}，错误详情只在 body 里，必须读 body。
"""

import requests
import log

EGO_MIN_VERSION = "1.3"


class Channel(BaseChannel):
    CHANNEL_TYPE = "pushover"
    CHANNEL_NAME = "Pushover"
    CHANNEL_VERSION = "1.0"
    # Pushover 限制：message 1024 / title 256
    MAX_BODY = 1024
    MAX_TITLE = 256

    CONFIG_FIELDS = [
        {
            "name": "api_token",
            "type": "password",
            "label": "API Token",
            "label_zh": "应用 Token",
            "desc": "Pushover application API token",
            "desc_zh": "在 pushover.net 创建 Application 后获得的 API Token（30 位）",
            "placeholder": "",
            "required": True,
            "default": "",
        },
        {
            "name": "user_key",
            "type": "password",
            "label": "User Key",
            "label_zh": "用户 Key",
            "desc": "Pushover user key",
            "desc_zh": "登录 pushover.net 后首页显示的用户 Key（28 位）",
            "placeholder": "",
            "required": True,
            "default": "",
        },
        {
            "name": "device",
            "type": "text",
            "label": "Device",
            "label_zh": "指定设备",
            "desc": "Only notify this device (optional)",
            "desc_zh": "只推给某一台设备，留空推给全部设备",
            "placeholder": "",
            "required": False,
            "default": "",
        },
        {
            "name": "priority",
            "type": "number",
            "label": "Priority",
            "label_zh": "优先级",
            "desc": "-2=lowest -1=low 0=normal 1=high",
            "desc_zh": "-2 最低 / -1 低 / 0 普通 / 1 高（高优先级会绕过静音）",
            "placeholder": "0",
            "required": False,
            "default": 0,
            "min": -2,
            "max": 1,
        },
        {
            "name": "sound",
            "type": "text",
            "label": "Sound",
            "label_zh": "提示音",
            "desc": "Sound name, e.g. pushover, gamelan, none",
            "desc_zh": "提示音名称，如 pushover / gamelan / incoming；填 none 为静音",
            "placeholder": "pushover",
            "required": False,
            "default": "",
        },
    ]

    def __init__(self, config: dict):
        super().__init__(config)
        self.api_token = config.get("api_token", "")
        self.user_key = config.get("user_key", "")
        self.device = config.get("device", "")
        self.sound = config.get("sound", "")
        try:
            self.priority = int(config.get("priority", 0) or 0)
        except (TypeError, ValueError):
            self.priority = 0
        self.priority = min(1, max(-2, self.priority))

    def _payload(self, title: str, content: str) -> dict:
        data = {
            "token": self.api_token,
            "user": self.user_key,
            "title": (title or "")[:self.MAX_TITLE],
            "message": (content or "")[:self.MAX_BODY],
            "priority": str(self.priority),
        }
        if self.device:
            data["device"] = self.device
        if self.sound:
            data["sound"] = self.sound
        return data

    def send(self, title: str, content: str) -> tuple:
        if not self.api_token or not self.user_key:
            return False, "api_token / user_key 未填写"
        try:
            resp = requests.post(
                "https://api.pushover.net/1/messages.json",
                data=self._payload(title, content),
                timeout=15,
            )
            if resp.status_code != 200:
                # 错误详情在 body 的 errors 数组里，HTTP 状态码本身没有语义
                try:
                    errs = resp.json().get("errors") or []
                except ValueError:
                    errs = [resp.text[:200]]
                detail = "; ".join(str(x) for x in errs)[:200] or resp.text[:200]
                log.logger.error(f"Pushover 发送失败 HTTP {resp.status_code}: {detail}")
                return False, f"HTTP {resp.status_code}: {detail}"
            return True, ""
        except Exception as e:
            log.logger.error(f"Pushover 发送失败: {e}")
            return False, str(e)

    def test(self) -> bool:
        ok, _ = self.send("EGo 测试", "通道测试成功！")
        return ok
