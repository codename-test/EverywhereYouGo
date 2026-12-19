#!/usr/bin/python3
# -*- coding: UTF-8 -*-
"""Discord Webhook 推送（https://discord.com/developers/docs/resources/webhook）

协议：POST https://discord.com/api/webhooks/{id}/{token}，JSON content。
成功返回 200/204；失败用 HTTP 状态码 + JSON {"message": ...} 表达。
单条 content 上限 2000 字符。
"""

import requests
import log

EGO_MIN_VERSION = "1.3"


class Channel(BaseChannel):
    CHANNEL_TYPE = "discord"
    CHANNEL_NAME = "Discord"
    CHANNEL_VERSION = "1.0"
    MAX_BODY = 2000

    CONFIG_FIELDS = [
        {
            "name": "webhook_url",
            "type": "password",
            "label": "Webhook URL",
            "label_zh": "Webhook 地址",
            "desc": "Channel Settings → Integrations → Webhooks",
            "desc_zh": "频道设置 → 集成 → Webhook → 复制的完整 URL（含令牌，故按密码存储）",
            "placeholder": "https://discord.com/api/webhooks/xxx/yyy",
            "required": True,
            "default": "",
        },
        {
            "name": "username",
            "type": "text",
            "label": "Username",
            "label_zh": "显示昵称",
            "desc": "Override webhook username (optional)",
            "desc_zh": "覆盖 Webhook 的显示昵称，留空用 Webhook 默认名",
            "placeholder": "Emby 通知",
            "required": False,
            "default": "",
        },
        {
            "name": "avatar_url",
            "type": "text",
            "label": "Avatar URL",
            "label_zh": "头像地址",
            "desc": "Override webhook avatar (optional)",
            "desc_zh": "覆盖 Webhook 头像的图片 URL，留空用默认",
            "placeholder": "",
            "required": False,
            "default": "",
        },
    ]

    def __init__(self, config: dict):
        super().__init__(config)
        self.webhook_url = config.get("webhook_url", "")
        self.username = config.get("username", "")
        self.avatar_url = config.get("avatar_url", "")

    def send(self, title: str, content: str) -> tuple:
        if not self.webhook_url:
            return False, "webhook_url 未填写"
        text = f"**{(title or '').strip()}**\n{content}" if title else (content or "")
        payload = {"content": text[:self.MAX_BODY]}
        if self.username:
            payload["username"] = self.username[:32]
        if self.avatar_url:
            payload["avatar_url"] = self.avatar_url
        try:
            resp = requests.post(self.webhook_url, json=payload, timeout=15)
            if resp.status_code not in (200, 204):
                # Discord 的错误详情在 body 的 message 里（含 429 的 retry_after）
                try:
                    detail = resp.json().get("message", resp.text[:200])
                except ValueError:
                    detail = resp.text[:200]
                log.logger.error(f"Discord 发送失败 HTTP {resp.status_code}: {detail}")
                return False, f"HTTP {resp.status_code}: {detail}"
            return True, ""
        except Exception as e:
            log.logger.error(f"Discord 发送失败: {e}")
            return False, str(e)

    def test(self) -> bool:
        ok, _ = self.send("EGo 测试", "通道测试成功！")
        return ok
