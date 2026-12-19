#!/usr/bin/python3
# -*- coding: UTF-8 -*-
"""SMTP 邮件通道

⚠️ 关于密码：**多数邮箱要的不是登录密码，而是「授权码」**。
QQ / 163 / 126 / 新浪 / Gmail 等都会拒绝登录密码。所以：
  - 字段标签写成「密码 / 授权码」，不写「密码」
  - desc 里说明要先去邮箱设置开启 SMTP 服务并生成授权码
  - 认证失败（535 等）时把错误信息直接引到授权码上

加密方式靠端口推断（auto），也可用 encryption 显式覆盖：
  25 / 其他 → 明文；587 → STARTTLS；465、994 → 隐式 TLS(SSL)
推断依据：IANA 注册 25=smtp（RFC5321）、587=submission（RFC4409，STARTTLS）、
465=submissions（RFC8314，隐式 TLS）；994 无 IANA 注册，是网易自定的 SMTP SSL 端口。
"""

import smtplib
import ssl

import markdown
from email.message import EmailMessage
from email.utils import formataddr

import log

# 已知隐式 TLS 端口（465 为 IANA submissions；994 为网易自定）
_IMPLICIT_TLS_PORTS = (465, 994)
_STARTTLS_PORTS = (587,)

# 常用邮箱服务商预设：选完服务商就不用记服务器和端口了
# (host, port)；port 用该家推荐的隐式 TLS / STARTTLS 端口
PROVIDERS = {
    "qq":         ("smtp.qq.com",        465),
    "163":        ("smtp.163.com",       465),
    "126":        ("smtp.126.com",       465),
    "yeah_net":   ("smtp.yeah.net",      465),
    "netease_qiye": ("smtp.qiye.163.com", 994),
    "aliyun_qiye":  ("smtp.mxhichina.com", 465),
    "gmail":      ("smtp.gmail.com",     465),
    "outlook":    ("smtp.office365.com", 587),
    "custom":     ("",                   465),
}

EGO_MIN_VERSION = "1.3"


class Channel(BaseChannel):
    CHANNEL_TYPE = "smtp_email"
    CHANNEL_NAME = "邮件 (SMTP)"
    CHANNEL_VERSION = "1.0"
    CONFIG_FIELDS = [
        {
            "name": "provider", "type": "select",
            "label": "Email Provider", "label_zh": "邮箱服务商",
            "desc": "Pick your provider to auto-fill server & port",
            "desc_zh": "选服务商会自动填好服务器与端口；选「自定义」时自己填下面两项",
            "placeholder": "", "required": False, "default": "custom",
            "values": list(PROVIDERS.keys()),
            "value_labels": {
                "qq":           {"zh": "QQ 邮箱 (smtp.qq.com:465)",        "en": "QQ Mail (smtp.qq.com:465)"},
                "163":          {"zh": "网易 163 (smtp.163.com:465)",      "en": "NetEase 163 (smtp.163.com:465)"},
                "126":          {"zh": "网易 126 (smtp.126.com:465)",      "en": "NetEase 126 (smtp.126.com:465)"},
                "yeah_net":     {"zh": "网易 yeah (smtp.yeah.net:465)",    "en": "NetEase yeah (smtp.yeah.net:465)"},
                "netease_qiye": {"zh": "网易企业邮 (smtp.qiye.163.com:994)", "en": "NetEase Business Mail (smtp.qiye.163.com:994)"},
                "aliyun_qiye":  {"zh": "阿里企业邮 (smtp.mxhichina.com:465)", "en": "Aliyun Business Mail (smtp.mxhichina.com:465)"},
                "gmail":        {"zh": "Gmail (smtp.gmail.com:465)",       "en": "Gmail (smtp.gmail.com:465)"},
                "outlook":      {"zh": "Outlook/Office365 (smtp.office365.com:587)", "en": "Outlook/Office365 (smtp.office365.com:587)"},
                "custom":       {"zh": "自定义（手填服务器与端口）",         "en": "Custom (fill server & port)"},
            },
        },
        {
            "name": "smtp_host", "type": "text",
            "label": "SMTP Server", "label_zh": "SMTP 服务器",
            "desc": "Auto-filled by provider; only needed for 自定义",
            "desc_zh": "上面选了具体服务商时会自动填充；只有选「自定义」才需要填",
            "placeholder": "smtp.qq.com", "required": False, "default": ""
        },
        {
            "name": "smtp_port", "type": "text",
            "label": "Port", "label_zh": "端口",
            "desc": "465 = implicit TLS, 587 = STARTTLS, 25 = plain",
            "desc_zh": "465 = 隐式 TLS，587 = STARTTLS，25 = 明文（上面选服务商时自动填充）",
            "placeholder": "465", "required": False, "default": ""
        },
        {
            "name": "username", "type": "text",
            "label": "Username", "label_zh": "登录账号",
            "desc": "Usually the full email address",
            "desc_zh": "通常是完整邮箱地址",
            "placeholder": "you@example.com", "required": True, "default": ""
        },
        {
            "name": "password", "type": "password",
            "label": "Password / Auth Code", "label_zh": "密码 / 授权码",
            "desc": ("Most providers (QQ, 163, 126, Sina, Gmail…) reject your login password. "
                     "Enable SMTP in your mailbox settings and generate an authorization code "
                     "(Gmail calls it an App Password) — put THAT here."),
            "desc_zh": ("多数邮箱不接受登录密码。请先到邮箱设置里开启 SMTP 服务并生成"
                        "「授权码」（Gmail 叫「应用专用密码」），把授权码填在这里。"),
            "placeholder": "授权码 / App Password", "required": True, "default": ""
        },
        {
            "name": "from_addr", "type": "text",
            "label": "From", "label_zh": "发件人",
            "desc": "Empty = use username. Most providers require it to match the account.",
            "desc_zh": "留空则用登录账号；多数邮箱要求发件人与账号一致，不一致会被拒",
            "placeholder": "(留空 = 用登录账号)", "required": False, "default": ""
        },
        {
            "name": "to_addrs", "type": "textarea",
            "label": "To", "label_zh": "收件人",
            "desc": "One or more addresses, separated by comma / semicolon / newline",
            "desc_zh": "一个或多个地址，用逗号、分号或换行分隔",
            "placeholder": "a@example.com\nb@example.com", "required": True, "default": ""
        },
        {
            "name": "cc_addrs", "type": "textarea",
            "label": "Cc (optional)", "label_zh": "抄送（可选）",
            "desc": "Same separator rules as To",
            "desc_zh": "分隔方式同「收件人」",
            "placeholder": "", "required": False, "default": ""
        },
        {
            "name": "bcc_addrs", "type": "textarea",
            "label": "Bcc (optional)", "label_zh": "密送（可选）",
            "desc": "Recipients not shown in the header; each still gets its own copy",
            "desc_zh": "表头里不显示这些收件人；每个收件人各自收到一份，互相看不到别人",
            "placeholder": "", "required": False, "default": ""
        },
        {
            "name": "from_name", "type": "text",
            "label": "Sender Name", "label_zh": "发件人显示名",
            "desc": 'Display name in the收件人 client, e.g. "Emby 更新"',
            "desc_zh": "收件人邮件客户端里显示的名字，如「Emby 更新」；留空只显示地址",
            "placeholder": "Emby 更新", "required": False, "default": ""
        },
        {
            "name": "encryption", "type": "text",
            "label": "Encryption", "label_zh": "加密方式",
            "desc": "auto / ssl / starttls / none. Leave auto to infer from the port.",
            "desc_zh": "auto / ssl / starttls / none，留 auto 或留空 = 按端口自动判断",
            "placeholder": "auto", "required": False, "default": "auto"
        },
    ]

    def __init__(self, config: dict):
        super().__init__(config)
        self.provider = (config.get("provider") or "custom").strip().lower()
        self.username = (config.get("username") or "").strip()
        self.password = config.get("password") or ""
        self.from_addr = (config.get("from_addr") or "").strip()
        self.from_name = (config.get("from_name") or "").strip()
        self.encryption = (config.get("encryption") or "auto").strip().lower()

        # 服务商预设优先：非自定义时用预设的 host/port，自定义时才读用户填的
        preset_host, preset_port = PROVIDERS.get(self.provider, ("", 465))
        self.host = (preset_host or (config.get("smtp_host") or "")).strip()

        raw_port = str(config.get("smtp_port") or "").strip()
        if not raw_port and self.provider != "custom":
            raw_port = str(preset_port)
        try:
            self.port = int(raw_port)
        except ValueError:
            self.port = -1          # 交给 _validate 报错

    # ── 内部 ──

    def _addresses(self, key):
        raw = str(self.config.get(key) or "")
        for sep in (";", ",", "\n", "\r", " "):
            raw = raw.replace(sep, "\n")
        return [a.strip() for a in raw.split("\n") if a.strip()]

    def _validate(self):
        if not self.host:
            if self.provider != "custom":
                return f"服务商 {self.provider} 的服务器预设缺失，请改用「自定义」并填写 SMTP 服务器"
            return "SMTP 服务器不能为空（或先在「邮箱服务商」里选一家）"
        if self.port <= 0 or self.port > 65535:
            return "端口不合法，应为 1-65535 的整数"
        if not self.username:
            return "登录账号不能为空"
        if not self.password:
            return ("密码 / 授权码不能为空。多数邮箱不接受登录密码，"
                    "请到邮箱设置里开启 SMTP 服务并生成「授权码」")
        if not self._all_recipients():
            return "收件人不能为空"
        return None

    def _resolve_encryption(self):
        """auto 时按端口推断；显式值直接采用。"""
        if self.encryption in ("ssl", "starttls", "none"):
            return self.encryption
        if self.port in _IMPLICIT_TLS_PORTS:
            return "ssl"
        if self.port in _STARTTLS_PORTS:
            return "starttls"
        return "none"

    def _sender(self):
        addr = self.from_addr or self.username
        return formataddr((self.from_name or addr, addr))

    def _build_message(self, title, content, to_one=None):
        """构造一封邮件；to_one 不为空时表头只显示这一个收件人。"""
        msg = EmailMessage()
        msg["Subject"] = title
        msg["From"] = self._sender()
        if to_one:
            msg["To"] = to_one
        else:
            msg["To"] = ", ".join(self._addresses("to_addrs"))
            cc = self._addresses("cc_addrs")
            if cc:
                msg["Cc"] = ", ".join(cc)

        text = f"{title}\n\n{content}" if title else content
        msg.set_content(text)
        try:
            html_body = markdown.markdown(content or "")
            msg.add_alternative(
                f"<h3>{title}</h3>\n{html_body}" if title else html_body,
                subtype="html")
        except Exception:
            pass                    # HTML 版失败不影响纯文本版
        return msg

    def _all_recipients(self):
        """to + cc + bcc 去重后的投递列表（bcc 只进信封，不进表头）。"""
        seen, out = set(), []
        for key in ("to_addrs", "cc_addrs", "bcc_addrs"):
            for addr in self._addresses(key):
                low = addr.lower()
                if low not in seen:
                    seen.add(low)
                    out.append(addr)
        return out

    def _connect(self):
        mode = self._resolve_encryption()
        ctx = ssl.create_default_context()
        if mode == "ssl":
            server = smtplib.SMTP_SSL(self.host, self.port, timeout=20, context=ctx)
        else:
            server = smtplib.SMTP(self.host, self.port, timeout=20)
            server.ehlo()
            if mode == "starttls":
                server.starttls(context=ctx)
                server.ehlo()
        return server, mode

    @staticmethod
    def _auth_error_hint(e):
        code = getattr(e, "smtp_code", "")
        detail = getattr(e, "smtp_error", b"")
        if isinstance(detail, bytes):
            detail = detail.decode("utf-8", "replace")
        return ("SMTP 认证失败"
                + (f"（{code} {detail}）" if code or detail else "")
                + "。多数邮箱**不接受登录密码**，请在邮箱设置里开启 SMTP 服务并"
                  "生成「授权码」填到密码栏（Gmail 叫「应用专用密码」）；"
                  "同时确认登录账号是完整邮箱地址。")

    # ── 对外 ──

    def send(self, title: str, content: str) -> tuple:
        """逐收件人投递：每人一封（表头只写他自己），单个失败不影响其他人。

        这样 bcc 天然成立，也不会因为某一个人被拒就整批失败；
        失败地址逐个写日志，方便定位是哪个邮箱被拒。
        """
        err = self._validate()
        if err:
            return False, err

        recipients = self._all_recipients()
        delivered, failed, skipped = [], [], []
        server = None
        conn_dead = False
        try:
            server, _mode = self._connect()
            server.login(self.username, self.password)
            for addr in recipients:
                if conn_dead:
                    skipped.append(addr)      # 连接已不可用，不再往死连接上投
                    continue
                try:
                    msg = self._build_message(title, content, to_one=addr)
                    server.send_message(msg, from_addr=self._sender(), to_addrs=[addr])
                    delivered.append(addr)
                except smtplib.SMTPRecipientsRefused as e:
                    log.logger.warning(f"SMTP 收件人被拒 {addr}: {e.recipients}")
                    failed.append(f"{addr}: 被拒")
                    nxt = self._reconnect(server)   # 连接可能已断，重连后继续投其他人
                    if nxt is server:
                        conn_dead = True            # 区分「单收件人拒收」与「连接不可用」
                    else:
                        server = nxt
                except smtplib.SMTPServerDisconnected as e:
                    log.logger.warning(f"SMTP 连接断开（{addr}）: {e}")
                    failed.append(f"{addr}: 连接断开")
                    nxt = self._reconnect(server, relogin=True)
                    if nxt is server:
                        conn_dead = True
                    else:
                        server = nxt
                except smtplib.SMTPException as e:
                    log.logger.warning(f"SMTP 投递失败 {addr}: {e}")
                    failed.append(f"{addr}: {e}")
                except Exception as e:
                    log.logger.warning(f"SMTP 投递失败 {addr}: {type(e).__name__}: {e}")
                    failed.append(f"{addr}: {e}")
        except smtplib.SMTPAuthenticationError as e:
            log.logger.error(f"SMTP auth failed: {e}")
            return False, self._auth_error_hint(e)
        except smtplib.SMTPException as e:
            log.logger.error(f"SMTP connect failed: {e}")
            return False, f"SMTP 错误：{e}"
        except Exception as e:
            log.logger.error(f"SMTP connect failed: {e}")
            return False, f"{type(e).__name__}: {e}"
        finally:
            if server is not None:
                try:
                    server.quit()
                except Exception:
                    pass

        log.logger.info(
            f"SMTP via {self.host}:{self.port} → 成功 {len(delivered)}/{len(recipients)}"
            + (f"，失败: {failed}" if failed else "")
            + (f"，未投递: {skipped}" if skipped else "")
        )
        if not delivered:
            return False, "全部收件人投递失败：" + "; ".join(failed)[:300]
        if failed or skipped:
            # 部分成功：仍视为已投递（不整批重试，免得收到的人重复收信），
            # 但把缺口写进 error，让投递记录 / 日志页 / 外部核对接口都看得见。
            bits = []
            if failed:
                bits.append("失败 %d: %s" % (len(failed), "; ".join(failed)[:200]))
            if skipped:
                bits.append("未投递 %d: %s（SMTP 连接不可用）" % (len(skipped), ", ".join(skipped)[:200]))
            return True, "部分成功 %d/%d；%s" % (len(delivered), len(recipients), "；".join(bits))
        return True, ""

    def _reconnect(self, server, relogin=False):
        """连接断了就重建，失败时返回原对象让后续投递自然报错。"""
        try:
            try:
                server.quit()
            except Exception:
                pass
            new_server, _mode = self._connect()
            new_server.login(self.username, self.password)
            return new_server
        except Exception as e:
            log.logger.error(f"SMTP 重连失败: {e}")
            return server

    def test(self):
        """连通性 + 认证测试。返回 (ok, error)，便于把真实原因显示给用户。"""
        err = self._validate()
        if err:
            return False, err
        try:
            server, mode = self._connect()
            try:
                server.login(self.username, self.password)
                server.noop()
            finally:
                try:
                    server.quit()
                except Exception:
                    pass
            return True, ""
        except smtplib.SMTPAuthenticationError as e:
            return False, self._auth_error_hint(e)
        except Exception as e:
            return False, f"{type(e).__name__}: {e}"
