# 模拟信号广播 V1

客户端使用服务端签发的 Bearer 凭据连接 `/api/v1/signal-broadcast/stream`。Mac 的局域网端口 18000 经 SSH 转发到云端 API。本机测试 API 独立使用回环端口和本机账本。

本次将云端镜像内已有的广播代码纳入 Git。V1 的发布入口是旧模拟器 `event_simulator.service.process_tick` 的正式开仓分支，支持 BTC、ETH 的 10m 和 30m。启用放量策略时，该循环跳过旧策略的新候选，放量策略另由 `shock_shadow.formal.mark` 记账。该流程目前没有 V1 发布调用。

消息沿用原信号 ID、方向、参考价和评分。有效期取确认后 90 秒与合约到期两者的较早值。发布与模拟事务提交并行，接收方需按 ID 去重。连接只接收握手后产生且仍有效的信号。API 通过 Redis 转发，使用有界队列和标准 Ping/Pong。验证订阅、网络写出和接收方业务确认应分别记录。

广播默认关闭。部署时可用 `SIGNAL_BROADCAST_ENV_FILE` 指定权限为 0600 的独立配置文件，向 API 和 worker 提供 `SIGNAL_BROADCAST_ENABLED`、`SIGNAL_BROADCAST_PROVIDER_ID` 和 `SIGNAL_BROADCAST_SUBSCRIBERS`。每个接收方分别配置 id 和 token。启用时同步打开原信号和模拟器配置，沿用已签发的接收方凭据。Mac 本地实例使用独立配置。

在隔离环境运行 `pytest tests/test_signal_broadcast*.py`。通过 `SIGNAL_BROADCAST_TEST_REDIS_URL` 指定一次性 Redis 实例可验证真实扇出与重连。生产验收检查原客户端重新握手、双向心跳、扫描与账户健康，再等待自然符合条件的发布。测试夹具只能在一次性账本运行。
