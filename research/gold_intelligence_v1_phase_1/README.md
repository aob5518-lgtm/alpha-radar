# Gold Intelligence V1 Phase 1 — offline reproduction

Preregistered before the first strategy run in commit
`440520e999d65077b2306ce66685fea53a7d5a51`; frozen JSON SHA256:
`63ddbd78feb443f3d5be5e1fae797395426156827aa25c560f3ce35088c872d6`.
The implementation hard-codes this digest and refuses a different configuration.
There is no parameter search CLI, network trading client, credential or production import.

Before any strategy backtest, the official February 2 fee notice was rechecked and the
February 4–March 31 earlier promotion was found to be omitted. The immutable original
configuration is supplemented by `frozen_cost_erratum.json` (hash in its `.sha256` file).
Only B/C fees and BNB cost eligibility start change. No signal, risk, exit or A/D economics
changed. Both hashes are in every ledger row and the run manifest.

Python 3.12+ and standard library only for research. Development checks use pinned
ruff 0.12.11, pytest 8.4.1 and pyright 1.1.404, as in the dedicated workflow.

From the repository root:

```sh
python research/gold_intelligence_v1_phase_1/data.py
python research/gold_intelligence_v1_phase_1/verify.py --data-only
pytest -q research/gold_intelligence_v1 research/gold_intelligence_v1_phase_1
python research/gold_intelligence_v1_phase_1/study.py
python research/gold_intelligence_v1_phase_1/verify.py
python research/gold_intelligence_v1_phase_1/reproduce.py
```

`data.py --offline` replays immutable cached bytes, including recorded failures, without
network access. New machines must first download official public archives with `data.py`.
The raw manifest has URLs, download timestamps and hashes. Raw ZIP/CSV files stay ignored;
normalized CSV SHA256s must match the published audit before reproducing the study.
An exchange archive correction is a new data vintage: preserve the old cache and results
separately; do not silently overwrite the published evidence. Source updates can cause a
fresh download to differ. Funding API failures remain unknown, not zero.

`verify.py --data-only` independently scans the cached ZIPs with a separate SQL duplicate
accumulator and recomputes funding sums. Its temporary SQLite file is local, disposable
stdlib audit storage, not an application database or architecture dependency.
`verify.py --ledgers-only` replays committed compressed ledgers without raw downloads.

## Interpretation decisions recorded before the first backtest

- Protective stops/cap barriers take conservative priority over a scheduled minute-open exit
  when the same OHLC minute could imply a worse exit. This is an explicitly pessimistic
  ambiguity convention; it is not a recovered intraminute order path.
- Intrabar stop/target/cap records store the minute start plus `exit_minute_end` and
  `exit_time_precision=minute_path_unknown`. Precise milliseconds and queue paths are unknown.
  Incumbent funding in a minute is charged before that minute's uncertain protective exit.
- A zero-volume stop remains pending. Upon recovery its reference is the worse of the active
  stop and the next positive-volume open. Data-gap exits are separately flagged.
- Closed entry-minute extremes can update an ATR trail for the following minute only.
- The 95% nominal buffer and cap barrier are research safeguards; an intrabar gap or funding
  shock may overshoot. They are not margin tiers or liquidation simulation.
- Exit taker capacity is unverified and flagged when larger than 0.1% of prior-minute volume.
  The entry cap does not establish actual order-book depth or an attainable fill guarantee.
- Random times preserve the source count and side counts by month before session and cost
  filtering; realized random sample sizes and holding distributions need not match signals.
- Seven-day circular bootstrap draws `ceil(days/7)` complete blocks (at most six extra days),
  uses the same indices for signal and control and retains days with no trade.
  USDT expectation uses the same entry-day blocks as R. The frozen 2000 draws cannot resolve
  Bonferroni 144-cell tails; adjusted intervals are descriptive, never promotion evidence.
- January 1–5 remain fully audited but are excluded from strategy evaluation because the
  public availability announcement does not establish the January 5 opening clock.
- Fee A, quantity filters and spread/slippage remain documented research assumptions.
  Macro features, maker rebates, holiday hindsight filters and leveraged liquidation are absent.

Phase 0 evidence is unchanged. The only Phase 0 code modification converts timezone-aware
timestamps with `astimezone(UTC)` rather than overwriting the offset; synthetic regression
tests are in this directory. New audit findings and raw caches live only under Phase 1.
