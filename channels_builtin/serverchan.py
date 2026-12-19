#!/usr/bin/python3
# -*- coding: UTF-8 -*-
"""Server酱（ServerChanTurbo）推送（https://sct.ftqq.com/）

协议：POST https://sctapi.ftqq.com/{SENDKEY}.send，表单 title / desp。
⚠ 陷阱：业务失败时 HTTP 仍是 200，错误只在 body 的 code / message 里，
必须校验 body 的 code == 0，否则会把失败当成功。
desp 支持 Markdown，微信端会渲染。
"""

import requests
import log

EGO_MIN_VERSION = "1.3"


class Channel(BaseChannel):
    CHANNEL_TYPE = "serverchan"
    CHANNEL_NAME = "Server酱"
    CHANNEL_VERSION = "1.0"
    MAX_TITLE = 32
    MAX_BODY = 15000

    CONFIG_FIELDS = [
        {
            "name": "send_key",
            "type": "password",
            "label": "SendKey",
            "label_zh": "SendKey",
            "desc": "Send key from sct.ftqq.com",
            "desc_zh": "在 sct.ftqq.com 登录后复制的 SendKey（形如 SCT…）",
            "placeholder": "SCT***************",
            "required": True,
            "default": "",
        },
        {
            "name": "channel_url",
            "type": "text",
            "label": "Channel URL",
            "label_zh": "第三方通道 URL",
            "desc": "ServerChan channel param (optional)",
            "desc_zh": "Server酱「微信通道」设置里生成的通道 URL，用于发到企业微信等通道；留空走默认",
            "placeholder": "",
            "required": False,
            "default": "",
        },
    ]

    def __init__(self, config: dict):
        super().__init__(config)
        self.send_key = config.get("send_key", "")
        self.channel_url = config.get("channel_url", "")

    def send(self, title: str, content: str) -> tuple:
        if not self.send_key:
            return False, "send_key 未填写"
        url = f"https://sctapi.ftqq.com/{self.send_key}.send"
        data = {
            "title": (title or content or "EverywhereYouGo")[:self.MAX_TITLE],
            "desp": (content or "")[:self.MAX_BODY],
        }
        if self.channel_url:
            data["channel"] = self.channel_url
        try:
            resp = requests.post(url, data=data, timeout=15)
            if resp.status_code != 200:
                log.logger.error(f"Server酱 发送失败 HTTP {resp.status_code}: {resp.text[:200]}")
                return False, f"HTTP {resp.status_code}: {resp.text[:200]}"
            # 关键：HTTP 200 不代表成功，必须看 body 的 code
            try:
                body = resp.json()
            except ValueError:
                log.logger.error(f"Server酱 响应不是 JSON: {resp.text[:200]}")
                return False, "响应格式异常（非 JSON）"
            if body.get("code") in (0, "0"):
                return True, ""
            errmsg = f"code={body.get('code')} {body.get('message', '')}".strip()
            log.logger.error(f"Server酱 发送失败: {errmsg}")
            return False, errmsg
        except Exception as e:
            log.logger.error(f"Server酱 发送失败: {e}")
            return False, str(e)

    def test(self) -> bool:
        ok, _ = self.send("EGo 测试", "通道测试成功！")
        return ok
