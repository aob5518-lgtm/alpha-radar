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
| Active limit | 4 |

Fixed amount and fixed percentage use Decimal and round down to cents. Both
are capped at 2%. The full stake is reserved while a bet is active. An entry
requires enough available balance and enough daily loss budget to cover the new
stake plus all active stakes. Realized losses reduce this budget. Realized gains
can restore the budget up to its initial cap. The first tick on a new UTC day
uses the then-current realized balance as the new baseline. Pending positions
remain reserved across midnight. Outstanding bets continue to settle during
automatic shadow phases. Historical sessions retain their original risk snapshots.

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
