# Official rules, fees and research-source register

Reviewed 2026-12-06 Asia/Kuala_Lumpur (local downloads 2026-12-05 UTC).
Dates below distinguish publication from effective time. Website display timestamps without an
explicit zone are not silently converted to UTC. Search snippets and Binance Square author posts
are not equivalent to exchange notices. Dynamic pages may change after this review.

| ID | Primary source | What it establishes / limit |
| --- | --- | --- |
| B01 | [Binance public-data repository](https://github.com/binance/binance-public-data) | Archive formats, SHA256 CHECKSUM, daily/monthly publication, archive corrections; repository MIT license is not blanket third-party market-data redistribution permission. |
| B02 | [Official archive](https://data.binance.vision/) | Exact keys, byte sizes, LastModified, fetched_at and SHA256 are in `evidence/audit.json`; all measured prices derive from these downloads. |
| B03 | [Gold contract specifications](https://www.binance.com/en/about-legal/contractspecs-goldperpetual) | Current and historical PDFs. `evidence/legal_manifest.json` records three downloads and hashes; current publication is October 30, 2026. Pages 2–3 visually checked. |
| B04 | [TradFi perpetual FAQ](https://www.binance.com/en/support/faq/detail/fe7dcdf24f1943d98b368f5f9f744398) | Published December 11, 2025 06:13; updated December 4, 2026 06:37 (page display times). Mutable FAQ with dated May 8, July 16 and December 3 changes; not proof of historical information availability. |
| B05 | [January 30 funding notice](https://www.binance.com/en/support/announcement/detail/db04567123a44a89b112b9ae403a9c7d) | 12:15 UTC switch to eight hours and cap ±0.05%; superseded later that day by B11. Actual settlement records separately audited. |
| B06 | [Official launch announcement](https://www.binance.com/en/support/announcement/detail/ecf7318c0d434c339e80878588e700d0) | Published January 8, 2026; all eligible markets opened January 5, 2026. Exact initial launch clock time and launch leverage are not established by this notice. Archive predates broad availability. |
| B07 | [Requested November 4 fee notice](https://www.binance.com/en-AE/support/announcement/detail/e3424d3a781841eb8b507bc694c0ca3a) | Cancels planned November 5 VIP discount reduction; promotion ends only on further notice. Account/location eligibility remains conditional. |
| B08 | [Futures fee table](https://www.binance.com/en/fee/futureFee) | Dynamic account/tier baseline; a signed account rate was deliberately not requested. Scenario A is an explicit fallback assumption, not a verified personal fee. |
| B09 | [Trading rules / margin tiers](https://www.binance.com/en/futures/trading-rules/perpetual/leverage-margin) | Current symbol tier table could not be captured. Historical tier schedules, liquidation fee and current maximum leverage remain unresolved. |
| B10 | [USD-M REST market data](https://developers.binance.com/docs/derivatives/usds-margined-futures/market-data/rest-api/Exchange-Information) | exchangeInfo filters are authoritative for stepSize/tickSize; pricePrecision is not a substitute. Nearby official endpoint docs describe market data retention. Five local public FAPI requests timed out; no access workaround used. |
| B11 | [January 30 second funding notice](https://www.binance.com/en/support/announcement/detail/55bd3594394a46daa910df5746355ff4) | Effective 18:15 UTC: 8h→4h, cap ±0.05%→±0.50%, first listed settlement 20:00 UTC. |
| B12 | [Liquidity provider notice](https://www.binance.com/en-AE/support/announcement/detail/cde392fe431a4045a951d40d7498abbc) | Dated qualification thresholds and weekly tier review; page retains a February 2, 2026 payout-period end alongside an extension note; it cannot establish a December personal rebate tier. |
| B13 | [Taker program notice](https://www.binance.com/en-AE/support/announcement/detail/bec831262e4b4a49b021e6f4030921be) | Separate institutional eligibility; account qualification not checked. |
| M01 | [Federal Reserve January 28 statement](https://www.federalreserve.gov/newsevents/pressreleases/monetary20260128a.htm) | Actual release January 28, 2026 14:00 EST = 19:00 UTC; used only as one descriptive event-window anchor. |
| M02 | [FRED/ALFRED real-time periods](https://fred.stlouisfed.org/docs/api/fred/realtime_period.html) | Vintage-time controls. Today's revised series must not be joined to historical trading timestamps. API onboarding requires a key; none created. |
| M03 | [ICE US Dollar Index](https://www.ice.com/fx/indices) | DXY is ICE's index; vendor history/licensing/latency require audit. FRED broad trade-weighted USD indexes are different instruments, not interchangeable DXY. No series downloaded. |
| M04 | [US Treasury interest-rate data](https://home.treasury.gov/resource-center-data-chart-center/interest-rates) | Public daily yield curves; daily observation date does not establish intraday availability or a tradable yield tick. Actual release/revision timestamps need separate evidence. |
| M05 | [BLS release calendar](https://www.bls.gov/schedule/) | Schedule is mutable; retain archived calendar, actual release time and later revisions separately. No consensus forecasts or surprise labels sourced. |
| E01 | [Entropy institute public lead profile](https://www.binance.com/en/copy-trading/lead-details/5265368524822067200) | Public display name 熵增研究院, private portfolio. Description and displayed metrics are self-reported/platform-display evidence, not independently audited strategy evidence. |

The user supplied `chatgpt://url-citation?citation-number=0`, which is not a public source URL.
E01 was independently located by exact-name public search; matching display name is not verified
legal ownership or confirmation that this is the user's intended organization. No private portfolio,
orders, account permissions, enrollment, settings or credentials were accessed.

## Rule timeline (UTC where an exact time is confirmed)

| Effective / observed time | Evidence | Consequence and uncertainty |
| --- | --- | --- |
| 2025-12-11 00:00 | B02 first index minute | Archive observation, not public launch. |
| 2025-12-11 06:08 | B02 first mark/premium minute | Predates first downloaded trade; no execution inference. |
| 2025-12-11 08:05:20.838 | B02 first trade / aggTrade | Early availability phase; exclude from default public-access strategy evaluation. |
| 2026-01-05 (clock time unresolved) | B06 | Broad eligible-market availability. Earliest limited release/onboardDate and launch leverage remain unverified. |
| 2026-01-29 publication | B03 historical PDF | Minimum 0.001 XAU, tick 0.01 USDT, min notional 5 USDT; maximum market/limit size 60/600 XAU. Publication is not proof of original activation time. |
| 2026-01-30 12:15 / 18:15 | B05/B11 | Funding interval 4→8→4 hours; cap ±0.375%→±0.05%→±0.50%. Archive labels 16:00 as 8h and 20:00 as 4h; clock gaps are separately reported. |
| 2026-03-31 02:00 | B07 retrospective promotion text | Start of continuing TradFi fee promotion; do not apply it before this timestamp. |
| 2026-05-08 21:00 | B04 | Commodity off-hours index switches from Fixed mode to Orderbook EWMA. |
| 2026-06-24 04:00 candidate gap | B02 | No funding record between 00:00 and 08:00; surrounding records declare 4h. A missing record is not evidence of a rule change. |
| 2026-07-16 08:00 | B04 | USDT/USD conversion applied to US equity and commodity TradFi perps. |
| 2026-10-30 publication | B03 current/historical PDF | Maximum market/limit size now 1000/10000 XAU. Exact earlier activation and intermediate changes unresolved. |
| 2026-11-04 06:00 page display | B07 | Cancels planned November 5 08:00 UTC VIP 4–9 fee reduction. Cancelled plan must not become a historical effective regime. Publication display timezone unspecified. |
| 2026-12-03 03:30 | B04 | Off-hours Premium Index data points multiplied by 0.5 before averaging; this is not the Mark Price multiplier. |

This is a verified partial timeline, not a claim that all changes were found. Historical constituent
weights, risk brackets, holidays, outage notices and exact publication vintages are incomplete.
The October PDF shows PAXGUSDT 1%, dxFeed/Massive/Pyth 33% each; current FAQ describes the May
after-hours mechanism. Store both with validity and observation times; do not backfill today's
mechanism into earlier timestamps. The unchanged PDF constituent table does not by itself explain
the time-varying after-hours algorithm.
