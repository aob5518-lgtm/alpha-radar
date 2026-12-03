# Binance 事件合约价格与证据

核查日期为 2026 年 12 月 4 日（马来西亚时间）。独立审核已访问币安英文 FAQ，报告该页面显示更新于 2026-10-30 09:58。本机直连该 FAQ 超时。

## 已核实的产品规则

- 标的为 BTCUSDT、ETHUSDT。期限为 10 分钟、30 分钟、1 小时及 1 天，4 小时 K 线用于研究分析。
- 币安正逐步采用下单后下一秒为开仓时点，并取该秒指数价。到期取相关标的指数价。逐步上线期间的单笔适用方式以该订单记录为准。
- 命中按下单时固定的金额结算，未命中没有返还，到期指数与开仓指数相等时退还本金。订单持有至到期，交易入口为 iOS 和 Android App，适用地区以币安为准。

来源为[币安官方事件合约 FAQ](https://www.binance.com/en-IN/support/faq/detail/172247f1c4b8401ab106fb63900f3825)。公开行情与平台内部定价和时间戳的对应关系仍待实测。

## 公开行情采样

| 资料 | 能支持的结论 | 当前限制 |
| --- | --- | --- |
| [币安 USDⓈ-M REST 市场数据文档](https://developers.binance.com/en/docs/catalog/core-trading-derivatives-trading-usd-s-m-futures/api/rest-api/market-data) | `/fapi/v1/indexPriceKlines` 提供指数 K 线，`/fapi/v1/time` 提供服务器时间 | 本机连接 `/fapi/v1/time` 超时，响应状态和服务器时间未知 |
| [币安 USDⓈ-M WebSocket 市场数据文档](https://developers.binance.com/en/docs/catalog/core-trading-derivatives-trading-usd-s-m-futures/api/ws-streams/market) | `p` 为标记价格，`i` 为指数价格，`E` 为事件时间，`T` 为下次资金费率时点。单标的流支持 1000ms 或 3000ms 更新 | 本机连接 BTC、ETH 合并 `@markPrice@1s` 流超时，收到 0 条消息。文档响应缺少独立的指数定价时间 |
| [币安官方公共档案](https://github.com/binance/binance-public-data) | 可逐份校验已收盘原生 K 线的 SHA-256 | BTC、ETH 的 USDⓈ-M 月度和每日 1s 指数档案前缀未发现对象 |

本轮无法测量实际消息频率、缺口、重复率、接收时间差或两端时钟偏差。下一次有限采样在有正常访问权限的研究环境中进行。使用单条合并连接采样 60 秒，按标的记录原始 `i`、`p`、`E`、本地 UTC 接收时刻和单调时钟。报告相邻事件时间差、接收间隔、乱序、相同时间戳和相同价格，区分重复消息与连续同价。超过预期间隔的时间段记为观测缺口，消息缺少序号时仅报告观测结果。采样前后各请求三次 `/fapi/v1/time`，保存 RTT 和服务器时间相对请求往返中点的偏差估计，并报告对称网络时延假设。指数定价时间继续要求独立来源。

## 时间与结算分级

- A 级需真实平台订单、精确开仓及到期时点、价格、损益和赔付。当前没有可核验的脱敏实际订单，A 级结果未知。
- B 级需确定正确的指数源、定价时间对应精确目标时点、观察时点不早于定价时点。当前缺少符合这些条件的观测。
- C 级历史研究使用请求后的下一整分钟指数开盘与到期对应分钟指数开盘。观察结果在到期分钟收盘时释放。两分钟价格须精确匹配键值，临近分钟无法替补。
- D 级无法验证时无有效胜负。平局规则按精确 Decimal 相等退回本金的研究假设处理，研究数据缺失单独标记。

离线核验工具把请求时间推进到下一秒，并加上期限，以对照采用下一秒规则的订单。公开指数观测按实际订单时点和标的匹配。工具先检查平台价格差与方向是否支持报告结果，再检查本金及返还。命中总返还须高于本金，未命中返还须为零，平局应退还全部本金。若提供合同报价，命中金额按合同总赔付倍数与本金核对。金额差异原样标记，包括可能由平台舍入造成的差异。拆分订单可逐笔保留，但同一市场机会只计一次。结算价、期限或结果冲突的分组和内部不一致的订单组从方向一致率分母剔除，分别输出逐笔原因和异常组数。

```bash
python -m alpha_radar.event_trend.reconcile orders.json observations.json
```

两个输入均为 JSON 数组。订单字段为 `symbol`、`direction`（`higher` / `lower`）、`horizon`、可选的 `requested_at`、`opened_at`、`settled_at`、`entry_index`、`settlement_index`、`stake`、`total_payout`、`outcome`（`win` / `loss` / `tie`）和可选的 `contract_payout_multiplier`。其中 `total_payout` 是实际总返还金额，包含实际退回的本金。合同报价已知时用包含本金的总倍数，未知时省略该字段。输出中的 `actual_return_multiplier` 等于实际总返还除以本金，未命中为零。合同报价使用单独的字段。

观测字段为 `symbol`、`index_at`、`observed_at`、`price`、`source`（`binance-usdm-index`）。时点使用 UTC 毫秒整数，价格、金额和报价倍数使用十进制字符串。只有独立可验证的指数定价时刻才能填入 `index_at`。WebSocket 的 `E` 只表明消息事件时间。工具只处理本地脱敏文件。

5、15、30、60 秒入场延迟，以及历史实际平台赔付和手机投递延迟，均未取得可验证数据。
