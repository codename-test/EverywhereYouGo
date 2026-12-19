#!/usr/bin/python3
# -*- coding: UTF-8 -*-
"""ntfy 推送（https://docs.ntfy.sh/publish/）

协议：POST {server}/{topic}，正文放请求体，标题/优先级/标签走 HTTP 头。
错误一律用 HTTP 状态码返回（4xx/5xx + JSON），所以只看状态码即可。
"""

import requests
import log

# 所属 EGo 版本系列（metadata，由 plugin_paths.read_source_meta 读取；随 1.3.3 发布）
EGO_MIN_VERSION = "1.3"


class Channel(BaseChannel):
    CHANNEL_TYPE = "ntfy"
    CHANNEL_NAME = "ntfy"
    CHANNEL_VERSION = "1.0"
    # ntfy 默认单条消息上限 4KB，超出会被服务端拒绝
    MAX_BODY = 4000

    CONFIG_FIELDS = [
        {
            "name": "server_url",
            "type": "text",
            "label": "Server",
            "label_zh": "服务器地址",
            "desc": "ntfy server address",
            "desc_zh": "官方 https://ntfy.sh，或自建实例（含端口）",
            "placeholder": "https://ntfy.sh",
            "required": False,
            "default": "https://ntfy.sh",
        },
        {
            "name": "topic",
            "type": "text",
            "label": "Topic",
            "label_zh": "主题",
            "desc": "Topic name to publish",
            "desc_zh": "订阅端订阅的主题名（区分大小写）",
            "placeholder": "emby-notify",
            "required": True,
            "default": "",
        },
        {
            "name": "access_token",
            "type": "password",
            "label": "Access Token",
            "label_zh": "访问令牌",
            "desc": "Bearer token (optional)",
            "desc_zh": "自建实例需要鉴权时填（只读/写令牌），留空为匿名发布",
            "placeholder": "",
            "required": False,
            "default": "",
        },
        {
            "name": "priority",
            "type": "number",
            "label": "Priority",
            "label_zh": "优先级",
            "desc": "1=min, 3=default, 5=max (>=4 keeps screen on, 5 bypasses silent)",
            "desc_zh": "1=最低 3=默认 4=保持屏幕常亮 5=不受静音影响",
            "placeholder": "3",
            "required": False,
            "default": 3,
            "min": 1,
            "max": 5,
        },
        {
            "name": "tags",
            "type": "text",
            "label": "Tags",
            "label_zh": "表情标签",
            "desc": "Emoji tags, comma separated",
            "desc_zh": "通知上的 emoji 图标，逗号分隔，如 warning,house",
            "placeholder": "movie_camera",
            "required": False,
            "default": "",
        },
    ]

    def __init__(self, config: dict):
        super().__init__(config)
        self.server_url = (config.get("server_url") or "https://ntfy.sh").rstrip("/")
        self.topic = config.get("topic", "")
        self.access_token = config.get("access_token", "")
        self.tags = config.get("tags", "")
        try:
            self.priority = int(config.get("priority", 3) or 3)
        except (TypeError, ValueError):
            self.priority = 3
        self.priority = min(5, max(1, self.priority))

    def send(self, title: str, content: str) -> tuple:
        if not self.topic:
            return False, "topic is empty"
        url = f"{self.server_url}/{self.topic}"
        headers = {"User-Agent": "EverywhereYouGo"}
        if self.access_token:
            headers["Authorization"] = f"Bearer {self.access_token}"
        if title:
            headers["X-Title"] = title[:256]
        headers["X-Priority"] = str(self.priority)
        if self.tags:
            headers["X-Tags"] = self.tags
        try:
            resp = requests.post(
                url,
                headers=headers,
                data=(content or "")[:self.MAX_BODY].encode("utf-8"),
                timeout=15,
            )
            if not (200 <= resp.status_code < 300):
                log.logger.error(f"ntfy 发送失败 HTTP {resp.status_code}: {resp.text[:200]}")
                return False, f"HTTP {resp.status_code}: {resp.text[:200]}"
            return True, ""
        except Exception as e:
            log.logger.error(f"ntfy 发送失败: {e}")
            return False, str(e)

    def test(self) -> bool:
        ok, _ = self.send("EGo 测试", "通道测试成功！")
        return ok
