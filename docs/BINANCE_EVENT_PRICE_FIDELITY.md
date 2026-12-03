# Binance 事件合约价格与证据

核查日期为 2026 年 12 月 4 日，马来西亚时间。公开资料及实际账户验证是两项独立证据。

| 资料 | 能支持的结论 | 当前限制 |
| --- | --- | --- |
| [币安事件合约 FAQ](https://www.binance.com/en-IN/support/faq/detail/172247f1c4b8401ab106fb63900f3825) | 用户需求所列下一秒开仓为本次核验假设 | 从本机请求超时，当前页面版本、更新时间及该账户实际适用规则尚未完成复核 |
| [币安事件合约条款入口](https://www.binance.com/en/about-legal/terms-event-contracts) | 核对产品条款与适用范围的入口 | 适用主体、地区可用性、开仓、到期、平局和实际赔付仍需与脱敏订单对照 |
| [币安官方 USDⓈ-M REST 实现](https://github.com/binance/binance-futures-connector-python/blob/main/binance/um_futures/market.py) | 明确区分 `/fapi/v1/indexPriceKlines` 和标记价格、成交价格端点 | 本机直连 REST 超时，未取得秒级历史响应 |
| [币安 Mark Price Stream 文档](https://developers.binance.com/docs/derivatives/usds-margined-futures/websocket-market-streams/Mark-Price-Stream) | 文档定义标记价 `p`、指数价 `i`、消息事件时间 `E`，支持 1000ms 或 3000ms 更新 | 两标的共享 WebSocket 实测连接超时。推送周期与事件时间不能证明指数真实定价时点 |
| [币安官方公共档案](https://github.com/binance/binance-public-data) | 可逐份校验已收盘原生 K 线的 SHA-256 | BTC、ETH 的 USDⓈ-M 月度和每日 1s 指数档案前缀未发现对象 |

## 时间与结算分级

- A 级需真实平台订单、精确开仓及到期时点、价格、损益和赔付。当前没有可核验的脱敏实际订单，A 级结果未知。
- B 级需确定正确的指数源、定价时间对应精确目标时点、观察时点不早于定价时点。当前缺少符合这些条件的观测。
- C 级历史研究使用请求后的下一整分钟指数开盘与到期对应分钟指数开盘。观察结果在到期分钟收盘时释放。两分钟价格须精确匹配键值，临近分钟无法替补。
- D 级无法验证时无有效胜负。平局规则按精确 Decimal 相等退回本金的研究假设处理，研究数据缺失单独标记。

离线核验工具可按下一秒假设将请求 UTC 毫秒向上推进到严格下一秒，再加期限得到目标到期时点。公开指数观测必须匹配实际订单时点和标的。二者的时间误差、开仓及到期绝对与相对价格误差、方向结果一致率独立输出。同一标的、方向、时点及开仓价格的拆分订单只计一个预测机会。总赔付字段需使用包含退回本金的用户核验数值。

```bash
python -m alpha_radar.event_trend.reconcile orders.json observations.json
```

两个输入均为 JSON 数组。订单字段为 `symbol`、`direction`（`higher` / `lower`）、`horizon`、可选的 `requested_at`、`opened_at`、`settled_at`、`entry_index`、`settlement_index`、`stake`、`total_payout`、`outcome`（`win` / `loss` / `tie`）。观测字段为 `symbol`、`index_at`、`observed_at`、`price`、`source`（`binance-usdm-index`）。时点使用 UTC 毫秒整数，价格及金额使用字符串保留小数精度。观测 `index_at` 必须来自独立可验证的定价证据。源自 WebSocket 消息的 `E` 无法满足该要求。工具只处理本地文件。

5、15、30、60 秒入场延迟，以及历史实际平台赔付和手机投递延迟，均未取得可验证数据。
