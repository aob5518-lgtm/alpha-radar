# 模拟信号广播 V1

客户端使用服务端签发的 Bearer 凭据连接 `/api/v1/signal-broadcast/stream`。Mac 的局域网端口 18000 经 SSH 转发到云端 API。本机测试 API 独立使用回环端口和本机账本。

V1 发布 BTC、ETH 的 10m 和 30m 正式模拟开仓。放量策略通过原有账户风控、取得目标秒的公开指数价，并成功提交正式模拟订单后，才向现有订阅者广播一次。消息使用账本信号 ID、请求时间、开仓指数价和账本评分 `0`（该策略没有数值评分）。观察、影子、缺价、结算及历史订单均不触发开仓推送。

旧模拟器使用原有的并行提交和发布流程。两个入口共用 V1 协议和订阅凭据，有效期取确认后 90 秒与合约到期两者的较早值。接收方按 ID 去重。连接只接收握手后产生且仍有效的信号。API 通过 Redis 转发，使用有界队列和标准 Ping/Pong。验证订阅、网络写出和接收方业务确认应分别记录。

`data.doublingMultiplier` 是订单冻结的倍投配置倍数，使用 JSON 数字。配置 2 倍、1.5 倍或 3 倍时，分别发送 `2`、`1.5` 或 `3`。关闭倍投时发送 `1`。旧消息缺少此字段时，解析默认值为 `1`。使用严格字段校验的接收端需允许此新增字段。

广播默认关闭。部署时可用 `SIGNAL_BROADCAST_ENV_FILE` 指定权限为 0600 的独立配置文件，向 API 和 worker 提供 `SIGNAL_BROADCAST_ENABLED`、`SIGNAL_BROADCAST_PROVIDER_ID` 和 `SIGNAL_BROADCAST_SUBSCRIBERS`。每个接收方分别配置 id 和 token。启用时同步打开原信号和模拟器配置，沿用已签发的接收方凭据。Mac 本地实例使用独立配置。

在隔离环境运行 `pytest tests/test_signal_broadcast*.py`。通过 `SIGNAL_BROADCAST_TEST_REDIS_URL` 指定一次性 Redis 实例可验证真实扇出与重连。生产验收检查原客户端重新握手、双向心跳、扫描与账户健康，再等待自然符合条件的发布。测试夹具只能在一次性账本运行。
