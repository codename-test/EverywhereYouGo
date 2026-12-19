你要为 EGo（EverywhereYouGo，自建消息转发服务）写一个**外部集成客户端**。

必须遵守的鉴权规范（服务端已实现，勿改）：

1. 服务端已签发 `key_id` + `secret` 一对凭据。
2. 每个请求带 4 个头：`X-EGo-Key-Id`、`X-EGo-Timestamp`（unix 秒）、`X-EGo-Nonce`（随机、窗口内不可重复）、`X-EGo-Signature`。
3. `X-EGo-Signature = hex(hmac_sha256(secret, StringToSign))`，其中 StringToSign 用 `\n` 连接 6 段、**末尾不加换行**：
   `key_id`、`timestamp`、`nonce`、`METHOD`（大写）、`path?query`（有 query 时必须一起签名）、`sha256_hex(body)`（无 body 用空字节串摘要）。
4. 时间窗 ±120 秒；body 必须按**实际发送的字节**计算摘要（不要先解析再重新序列化）。

可用端点与所需 scope：
- `GET /api/config`（read:components）：返回 sources / parsers / templates / channels（channels 不含凭据）
- `GET /api/delivery/<trace_id>`（read:delivery）：投递结果，脱敏
- `POST /api/sources/full`（source:create）：一次建好数据源 + 绑定，body 至少含 `name`、`parser_id`、`bindings[{channel_id,template_id}]`
- `PUT /api/sources/<id>`（source:update）、`DELETE /api/sources/<id>`（source:delete）
- `POST /api/templates`（template:create）、`PUT /api/templates/<id>`（template:update）

禁止事项：不要尝试上传解析器或通道插件（集成密钥无权限，属 WebUI 专属），不要尝试用集成密钥登录换取 WebUI 会话。
错误语义：401 鉴权失败（细节只在服务端日志）、403 端点未开放或缺 scope、409 slug/名称冲突。

请只使用语言标准库实现（Python 用 hmac/hashlib/urllib），并实现：请求签名、nonce 生成、401 时不重试、403 时提示缺哪个 scope。
