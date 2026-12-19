#!/usr/bin/python3
# -*- coding: UTF-8 -*-
"""Gotify 自托管推送（https://www.gotify.net/）

协议：POST {server}/message?token=<应用token>，JSON title / message / priority。
错误用 HTTP 状态码 + JSON error 返回，只看状态码即可。
"""

import requests
import log

EGO_MIN_VERSION = "1.3"


class Channel(BaseChannel):
    CHANNEL_TYPE = "gotify"
    CHANNEL_NAME = "Gotify"
    CHANNEL_VERSION = "1.0"
    MAX_TITLE = 256
    MAX_BODY = 4096

    CONFIG_FIELDS = [
        {
            "name": "server_url",
            "type": "text",
            "label": "Server",
            "label_zh": "服务器地址",
            "desc": "Gotify server address",
            "desc_zh": "Gotify 服务器地址（含端口），如 http://192.168.1.10:8080",
            "placeholder": "http://192.168.1.10:8080",
            "required": True,
            "default": "",
        },
        {
            "name": "app_token",
            "type": "password",
            "label": "Application Token",
            "label_zh": "应用令牌",
            "desc": "Gotify application token",
            "desc_zh": "在 Gotify Web UI 的 Applications 里创建的 App Token（形如 Atxxxxx）",
            "placeholder": "",
            "required": True,
            "default": "",
        },
        {
            "name": "priority",
            "type": "number",
            "label": "Priority",
            "label_zh": "优先级",
            "desc": "0-23, higher = more important",
            "desc_zh": "0~23，越高越重要（客户端可按优先级过滤消息）",
            "placeholder": "5",
            "required": False,
            "default": 5,
            "min": 0,
            "max": 23,
        },
    ]

    def __init__(self, config: dict):
        super().__init__(config)
        self.server_url = (config.get("server_url") or "").rstrip("/")
        self.app_token = config.get("app_token", "")
        try:
            self.priority = int(config.get("priority", 5) or 0)
        except (TypeError, ValueError):
            self.priority = 5
        self.priority = min(23, max(0, self.priority))

    def send(self, title: str, content: str) -> tuple:
        if not self.server_url:
            return False, "server_url 未填写"
        if not self.app_token:
            return False, "app_token 未填写"
        url = f"{self.server_url}/message"
        payload = {
            "title": (title or "")[:self.MAX_TITLE],
            "message": (content or "")[:self.MAX_BODY],
            "priority": self.priority,
        }
        try:
            resp = requests.post(
                url, params={"token": self.app_token}, json=payload, timeout=15
            )
            if resp.status_code not in (200, 201):
                log.logger.error(f"Gotify 发送失败 HTTP {resp.status_code}: {resp.text[:200]}")
                return False, f"HTTP {resp.status_code}: {resp.text[:200]}"
            return True, ""
        except Exception as e:
            log.logger.error(f"Gotify 发送失败: {e}")
            return False, str(e)

    def test(self) -> bool:
        ok, _ = self.send("EGo 测试", "通道测试成功！")
        return ok
