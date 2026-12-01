# Event Signal Early Warning V1

实时信号页显示 BTCUSDT 和 ETHUSDT 的 10m、30m 收盘证据评分。评分来自 Redis 中已有的
Event Signal V1 评估。未知值显示为 `— / 100`。证据评分衡量条件支持程度，胜率需要独立验证。

## 展示与有效期

- **等待信号**。显示当前策略评估和原因。
- **信号酝酿**。65–74 分，具备真实 RSI 极端、至少一种额外偏离、方向和可追踪的 episode，
  并通过阻断检查。
- **重点观察**。至少 75 分且正式强信号尚未确认。冻结的普通信号显示「普通信号」。
  原策略已占用该 episode，因此普通信号不触发准备提醒。
- **强信号确认**。已提交的正式提醒记录和冻结 STRONG 均通过当前有效期检查。
- **条件受限**。显示真实阻断原因，包括数据异常、宏观门控、趋势冲突、加速或重复 episode。

潜在方向优先使用策略评估的方向。评估缺少方向时，使用已有的极端 RSI 证据，超买对应潜在下跌，
超卖对应潜在上涨。候选有效期取快照有效期与收盘时间加 90 秒中的较早者。浏览器用服务端时钟
清理失效评分和预警。推送在 Service Worker 显示前再检查当前监控数据。

## 提醒

现有 Celery 提醒任务先处理正式提醒，再检查 `no_rejection` 和 `observation_only` 的候选。
缺少必需证据时跳过准备提醒。Redis、浏览器和 Service Worker 按标的 UUID、期限、方向和策略 episode
做独立去重，直到该 episode 离开原策略的回溯窗口。预警去重键和正式信号键彼此独立。

已授权且解锁声音的浏览器可以在实时信号页播放约 1 秒的轻提示音。用户可以在现有设置中单独关闭。
每个设备的提前预警推送默认关闭，锁屏详情沿用设备选项。迁移 20261201_0016 为订阅增加布尔字段。
既有订阅和 VAPID 密钥继续使用。正式提醒继续走原有弹窗、声音、震动及推送流程。

## 回放

在只读数据库连接中执行 [导出 SQL](../scripts/event-early-warning-replay.sql)，通过 `psql -XqAt`
传入 ISO UTC 的 `start`、`end`，并将标准输出保存为 gzip。运行以下命令。

```sh
PYTHONPATH=apps/api/src python scripts/event-early-warning-replay.py input.jsonl.gz \
  --start 2026-11-23T00:00:00+00:00 --end 2026-11-30T00:00:00+00:00
```

在触发柱收盘 30 秒后调用冻结的策略和预警判断。行情窗口仅包含当时已收盘的数据。
参考价须来自同一收盘时间的 Binance 指数记录，报价须在评估时已入库且新鲜。使用最终存档 K 线和指数，
因此无法还原历史入库抖动。宏观门控仅使用在当时已经可见的存档版本，无法还原已被覆盖的版本。
按相同标的、期限、方向和 episode 匹配。未走完整个 episode 的候选单列。未形成强信号只表示
后续确认结果。

自然数据上线后，Worker 的 `event_early_warning_observed` 日志记录首次 `observed_at`、`as_of`、
标的 UUID、期限、方向和 episode。按同一身份连接 `event_signal_alerts` 和 `event_shadow_signals`，
用 `generated_at` 和 `queued_at` 分别测量到形成和提醒入队的提前量。推送服务接受和手机实际显示
分别验收。
