#!/usr/bin/python3
# -*- coding: UTF-8 -*-
"""Slack Incoming Webhook 推送（https://api.slack.com/messaging/webhooks）

协议：POST {webhook_url}，JSON text。
⚠ 陷阱：失败时 HTTP 也可能是 200，Slack 用 body 文本表达结果——
只有 body 为 "ok" 才算成功，其余（invalid_payload / channel_not_found …）都是错误。
"""

import requests
import log

EGO_MIN_VERSION = "1.3"


class Channel(BaseChannel):
    CHANNEL_TYPE = "slack"
    CHANNEL_NAME = "Slack"
    CHANNEL_VERSION = "1.0"
    MAX_BODY = 3500

    CONFIG_FIELDS = [
        {
            "name": "webhook_url",
            "type": "password",
            "label": "Webhook URL",
            "label_zh": "Webhook 地址",
            "desc": "Slack app incoming webhook URL",
            "desc_zh": "Slack App → Incoming Webhooks 生成的 URL（含令牌，故按密码存储）",
            "placeholder": "https://hooks.slack.com/services/T00000/B00000/XXXX",
            "required": True,
            "default": "",
        },
        {
            "name": "username",
            "type": "text",
            "label": "Username",
            "label_zh": "显示昵称",
            "desc": "Override bot username (optional)",
            "desc_zh": "覆盖显示昵称，留空用 Webhook 默认名",
            "placeholder": "Emby 通知",
            "required": False,
            "default": "",
        },
        {
            "name": "icon_emoji",
            "type": "text",
            "label": "Icon Emoji",
            "label_zh": "图标表情",
            "desc": "e.g. :movie_camera: (optional)",
            "desc_zh": "机器人头像用的 emoji，如 :movie_camera:，留空用默认",
            "placeholder": ":movie_camera:",
            "required": False,
            "default": "",
        },
    ]

    def __init__(self, config: dict):
        super().__init__(config)
        self.webhook_url = config.get("webhook_url", "")
        self.username = config.get("username", "")
        self.icon_emoji = config.get("icon_emoji", "")

    def send(self, title: str, content: str) -> tuple:
        if not self.webhook_url:
            return False, "webhook_url 未填写"
        text = f"*{title}*\n{content}" if title else (content or "")
        payload = {"text": text[:self.MAX_BODY]}
        if self.username:
            payload["username"] = self.username
        if self.icon_emoji:
            payload["icon_emoji"] = self.icon_emoji
        try:
            resp = requests.post(self.webhook_url, json=payload, timeout=15)
            if resp.status_code != 200:
                log.logger.error(f"Slack 发送失败 HTTP {resp.status_code}: {resp.text[:200]}")
                return False, f"HTTP {resp.status_code}: {resp.text[:200]}"
            # 关键：Slack webhook 用 body 文本表达成败，"ok" 才是成功
            body = (resp.text or "").strip()
            if body != "ok":
                log.logger.error(f"Slack 发送失败: {body[:200]}")
                return False, body[:200] or "响应为空"
            return True, ""
        except Exception as e:
            log.logger.error(f"Slack 发送失败: {e}")
            return False, str(e)

    def test(self) -> bool:
        ok, _ = self.send("EGo 测试", "通道测试成功！")
        return ok
