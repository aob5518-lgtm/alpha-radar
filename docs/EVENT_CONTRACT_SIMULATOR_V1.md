# Event Contract Simulator V1

The bilingual `/event-contracts` page runs a paper-only simulation for BTCUSDT and
ETHUSDT at 10 and 30 minutes. It uses virtual USDT. There is no real execution.
The simulator uses the frozen Event Signal V1 records.

## Session and worker

Enable `EVENT_SIGNAL_SHADOW_ENABLED` and `EVENT_SIMULATOR_ENABLED` on the existing
API, Web and Celery Worker. The shared installation has a public read-only view.
On HTTPS, simulator controls reuse the browser session issued by Event Alerts.
Existing server-side clients can authenticate with `EVENT_SIMULATOR_ADMIN_TOKEN`
on the API. Keep that credential server-side.

`GET /api/v1/event-simulator` returns the current session, four live cards, active
bets, performance and the first page of history. It accepts `session_id`, `before`
and `sessions_before` UUID cursors. `POST` opens a new session with a complete
settings snapshot, and `PATCH` starts or pauses the named current session.
Mutations reject a stale session identity. New sessions archive their predecessor.
Pausing blocks entries, and completing or archiving a session preserves pending
settlements and the original ledger.

Every ten seconds Celery scans committed, undecided `event-signal-v1` rows for the
current session. A candidate must belong to its exact UUID and horizon, be within
the existing 90-second confirmation freshness window, have the exact confirmed
Bybit trigger candle, and be confirmed at or after the session start or last
resume. A PostgreSQL transaction-level advisory lock serializes worker and control
transactions. A partial unique index permits one current session. The session
and signal unique keys enforce one final decision and at most one bet per pair.
A partial unique index also enforces one active bet per canonical instrument,
horizon and session. History and recent decision codes are accessible on the page.
Migration `20261128_0010` adds the three tables. Rolling the application back can
retain the new tables for a later reactivation.

## Settings and risk

| Setting | Default |
| --- | --- |
| Starting virtual balance | 10,000 USDT |
| Markets and horizons | BTCUSDT and ETHUSDT, 10m and 30m |
| Eligibility | Strong directions, evidence ≥85 |
| Stake | 1% of realized bankroll |
| Per-bet cap | 2% of realized bankroll |
| Total payout assumption | 1.80× for both horizons |
| Daily loss budget | 5% of UTC day-opening bankroll |
| Automatic shadow orders | On after 2 consecutive losses, recover after 1 consecutive shadow win |
| Active limit | 1 across markets and horizons |

Fixed amount and fixed percentage use Decimal and round down to cents. Both
are capped at 2%. The full stake is reserved while a bet is active. An entry
requires enough available balance and enough daily loss budget to cover the new
stake plus all active stakes. Realized losses reduce this budget. Realized gains
can restore the budget up to its initial cap. The first tick on a new UTC day
uses the then-current realized balance as the new baseline. Pending positions
remain reserved across midnight. Outstanding bets continue to settle during
automatic shadow phases. Historical sessions retain their original risk snapshots.

The current account accepts one pending or active order across BTC and ETH, including
shadow orders. A signal confirmed during a position cannot be opened after that
position settles. Multiple positions already open when this rule is introduced
continue to settle normally.

The current account's stake settings can be saved without starting a new session.
Optional stake progression starts at a configurable fixed amount and multiplies it
after each funded paper loss, up to six increases. A win or a loss at the final step
returns the next paper stake to the starting amount. Shadow results and voids leave
the stake step in place. The existing shadow recovery rules decide when the account
can open its next funded paper order. The progression amount uses the daily loss
budget and available balance as admission checks. The ordinary 2% stake cap applies
to fixed and balance-percentage sizing when progression is off. An order retains
the amount and settings accepted at reservation. Changing the progression settings
starts a new progression at its starting amount.

## Settlement and performance

Both entry and expiry prices use the Binance Index minute-close research proxy
selected by `event-shadow-v1`. The frozen reference, evidence, expiry, payout
and settings are immutable. The simulator waits for the shadow result at the
exact expiry. HIGHER wins strictly above the reference and LOWER wins strictly
below it. Under the existing proxy rule, an equal price is a loss. A shadow
observation that ends with a missing expiry price voids the paper bet and
releases its stake.

- Win gross return is stake × multiplier, rounded to cents half up. Net P&L is gross return less stake.
- Loss gross return is zero. Net P&L is the negative stake.
- Void gross return equals the stake. Net P&L is zero.
- Break-even hit rate is 1 ÷ multiplier, or 55.56% at the default 1.80× assumption.

Settlement records before and after balances in a single ordered ledger. Drawdown
uses the realized peak-to-trough percentage. Profit factor is positive P&L
divided by absolute negative P&L and is undefined without any loss. Win rate
uses only settled wins and losses. Voids do not change the loss streak.
Performance is grouped by market and horizon, score band and direction.
Return contribution uses the session starting bankroll as its denominator.
The equity curve samples the ordered ledger and retains its starting
and latest values.

Direction match rate and simulated P&L are shown separately. The evidence score
is ordinal. The payout multiplier is a scenario input and the actual exchange
settlement convention is unverified. V1's prior 90-day shadow audit measured
45.99% and 45.22% proxy match rates for BTC and ETH 30m respectively, across
all emitted V1 directions. Those are historical shadow observations from a
different eligible sample. Both horizons remain enabled in the new live session.
The new session begins at activation without importing prior signals.

See [Signal V1](EVENT_SIGNAL_V1.md) and [historical audit](EVENT_SIGNAL_V1_AUDIT.md).
## 正式模拟信号准入

启用 `EVENT_ORDINARY_SIGNALS_ENABLED` 后，符合冻结信号资格的普通信号（75–84 分）和强信号（85–100 分）进入当前正式会话，使用同一余额、资金预留、日亏损额度和 Shadow Recovery。每笔新模拟单保存实际生效的准入设置，旧订单和会话快照原样保存。

独立普通实验会话归档，未到期订单继续在原账本结算。正式账户统计只使用正式会话的订单，实验历史可从会话选择器查看。已经在实验账本开单的信号不会再在正式账户参与。

## 正式模拟手动控制

三个按钮复用事件提醒的浏览器授权。暂停后停止接收新单，已有正式单和影子单继续结算。开启影子单后，只检查该次开启之后的 75–100 分有效信号。沿用每会话最多一笔待结算影子单的限制，影子胜负和假设盈亏计入影子账本。

手动暂停和手动影子状态写入当前 PostgreSQL 会话。恢复模拟只解除手动状态，恢复前确认的信号不会补单，原有自动连亏保护及日亏损额度仍然适用。暂停期间要新建正式会话，须先恢复当前会话。

## 自动影子设置

当前会话的「保存设置」通过 `PUT /api/v1/event-simulator/recovery-settings` 写入 PostgreSQL。两项阈值接受 1–10 的整数，默认连亏 2 单触发、影子连胜 1 单恢复。保存使用与 Worker 相同的事务锁，并校验当前会话身份。

数字可先编辑。若「保存设置」提示此浏览器尚未授权，请在同一个浏览器中打开[事件提醒的一次性授权链接](EVENT_CONTRACT_SIGNAL_ONLY.md#browser-access)，然后回到设置页保存。

下次风险判断读取新设置。关闭开关会阻止新的自动影子阶段，已经启动的阶段继续按保存后的恢复条件验证。自动影子结算命中时检查连胜目标，未命中时清零，作废保持原计数。手动影子单单独结算。保存保留会话、手动状态、自动阶段、余额和订单快照。

## 新增模拟期限与 AI 模型设置

当前会话的「预测期限与模拟赔付」按期限保存选择。30 分钟、1 小时和 1 天勾选时按正式模拟风控接单，取消时将合格信号写入独立标记的期限影子历史。10 分钟沿用原开关。正式与影子单沿用开单时冻结的赔率。全局手动暂停阻断所有新单，已有单继续结算。期限影子单只记录假设盈亏，自动恢复只取恢复阶段的影子单。

60m 以两根完整、连续且 UTC 对齐的 15m K 线合成 30m 环境，使用 5m 确认。1 天使用 4h 环境和 1h 确认，允许最多五分钟的数据到达时间。新增期限复用 30m 评分参数，单独记录策略与结算版本。

10 分钟新自然信号在原始 assessment.hour_path 中保存 hour-path-v1 的观测时间、末端时间、13 个指数收盘价、效率比与分组。取确认前至少一分钟的 UTC 五分钟整点，要求前 61 根指数分钟线完整且在本次评估前已入库。效率比低于 0.30 为往返、0.30 至不足 0.55 为中间、其余为单向。缺失时记 unknown。分组用于前瞻核对，所有组均遵循现有准入条件。

两个新增期限共用一个额外持仓名额，继续共用账户余额、日亏损额度和 Shadow Recovery。新增期限使用币安分钟指数收盘代理，同价返还虚拟本金，缺价继续按研究作废处理。币安实际合约规则及价格精度见 [价格与证据说明](BINANCE_EVENT_PRICE_FIDELITY.md)。

复盘区的「AI模型设置」复用事件提醒浏览器授权。测试连接发送一条简短的结构化请求。保存后，三个复盘周期共同使用新设置。已生成报告继续直接读取原记录。关闭自动复盘后仍可手动生成。自定义服务须提供公开 HTTPS 上的 OpenAI 兼容 Chat Completions 接口。密钥经 AES-256-GCM 加密后写入 PostgreSQL。部署及恢复时应保留同一复盘内部令牌，否则已有配置需要重新录入。

迁移 `20261207_0023` 为新增期限扩展记录约束。首次发布保留现有会话的期限选择。启用新增期限后，业务回退先关闭对应开关并让待结算订单按原快照走完，账本继续保留。
