#!/usr/bin/python3
# -*- coding: UTF-8 -*-
"""PushDeer 推送（https://www.pushdeer.com/）

协议：POST {server}/message/push?pushkey=xxx，JSON text / desp / type。
官方服务 https://api2.pushdeer.com，也可自建实例。
⚠ 陷阱：失败时 HTTP 也可能是 200，成功与否要看 body 里的
success / pushok / status 字段，必须校验 body。
"""

import requests
import log

EGO_MIN_VERSION = "1.3"


class Channel(BaseChannel):
    CHANNEL_TYPE = "pushdeer"
    CHANNEL_NAME = "PushDeer"
    CHANNEL_VERSION = "1.0"
    MAX_TITLE = 100
    MAX_BODY = 5000

    CONFIG_FIELDS = [
        {
            "name": "push_key",
            "type": "password",
            "label": "PushKey",
            "label_zh": "PushKey",
            "desc": "PushDeer push key",
            "desc_zh": "PushDeer App 里生成的 PushKey（32 位十六进制）",
            "placeholder": "",
            "required": True,
            "default": "",
        },
        {
            "name": "server_url",
            "type": "text",
            "label": "Server",
            "label_zh": "服务器地址",
            "desc": "Official https://api2.pushdeer.com, or self-hosted",
            "desc_zh": "官方 https://api2.pushdeer.com；自建实例填自己的地址",
            "placeholder": "https://api2.pushdeer.com",
            "required": False,
            "default": "https://api2.pushdeer.com",
        },
    ]

    def __init__(self, config: dict):
        super().__init__(config)
        self.push_key = config.get("push_key", "")
        self.server_url = (config.get("server_url") or "https://api2.pushdeer.com").rstrip("/")

    def send(self, title: str, content: str) -> tuple:
        if not self.push_key:
            return False, "push_key 未填写"
        url = f"{self.server_url}/message/push"
        payload = {
            "text": (title or content or "EverywhereYouGo")[:self.MAX_TITLE],
            "desp": (content or "")[:self.MAX_BODY],
            "type": "markdown",
        }
        try:
            resp = requests.post(
                url, params={"pushkey": self.push_key}, json=payload, timeout=15
            )
            if resp.status_code != 200:
                log.logger.error(f"PushDeer 发送失败 HTTP {resp.status_code}: {resp.text[:200]}")
                return False, f"HTTP {resp.status_code}: {resp.text[:200]}"
            # 关键：HTTP 200 不代表成功，必须看 body
            try:
                body = resp.json()
            except ValueError:
                log.logger.error(f"PushDeer 响应不是 JSON: {resp.text[:200]}")
                return False, "响应格式异常（非 JSON）"
            if body.get("success") is False or body.get("pushok") is False:
                errmsg = body.get("error") or body.get("message") or body.get("reason") or "unknown error"
                log.logger.error(f"PushDeer 发送失败: {errmsg}")
                return False, str(errmsg)[:200]
            status = body.get("status")
            if status not in (None, "success", "true", True):
                errmsg = body.get("error") or body.get("message") or status
                log.logger.error(f"PushDeer 发送失败: {errmsg}")
                return False, str(errmsg)[:200]
            return True, ""
        except Exception as e:
            log.logger.error(f"PushDeer 发送失败: {e}")
            return False, str(e)

    def test(self) -> bool:
        ok, _ = self.send("EGo 测试", "通道测试成功！")
        return ok
