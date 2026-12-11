# Phase 1 source additions and validity

Reviewed local date: 2026-12-06, Asia/Kuala_Lumpur. The unchanged Phase 0
[`SOURCES.md`](../gold_intelligence_v1/SOURCES.md) and legal manifests remain the rule baseline.
This register distinguishes official retrospective facts from modeling assumptions.

| Source | Published / updated | Effective interval | Use / limitation |
| --- | --- | --- | --- |
| [Official archive README](https://github.com/binance/binance-public-data) | Mutable repository | Archive format and SHA256 `.CHECKSUM` | Each selected ZIP checked; source revision changes require a new evidence vintage. |
| [Official archive](https://data.binance.vision/) | Each cached response has fetched_at and SHA256 | Exact key dates in `results/data_quality.json` | Price series are XAUUSDT USD-M futures only; no XAUTUSDT or spot XAUUSD. |
| [February fee notice](https://www.binance.com/en/support/announcement/detail/48edba3e6d0d465faaf9576067270514) | Page displays February 2 2026 06:00; updated March 30 05:39, zone unspecified | February 4 02:00 to March 31 02:00 UTC after extensions | Ordinary VIP0–3 taker 0.025%, eligible BNB 0.0225%; account/country qualification unverified. Historical omission corrected before first strategy run. March2/March10 extension notes are retrospective evidence, not historical tradable features. |
| [November fee notice requested by user](https://www.binance.com/en-AE/support/announcement/detail/e3424d3a781841eb8b507bc694c0ca3a) | Page displays November4 2026 06:00, zone unspecified | March31 02:00 UTC until further notice | Ordinary taker 0.04%, eligible BNB 0.036%; cancelled November5 VIP reduction is not applied as a regime. Dynamic notice is not a personal fee confirmation. |
| [TradFi FAQ](https://www.binance.com/en/support/faq/detail/fe7dcdf24f1943d98b368f5f9f744398) | Phase0 captured mutable FAQ | May8 21:00, July16 08:00, December3 03:30 UTC | Rule strata use documented effective times. No claim that today's page was available at historical trade time. |
| [Funding rate endpoint](https://developers.binance.com/docs/derivatives/usds-margined-futures/market-data/rest-api/Get-Funding-Rate-History) | Mutable API documentation | Actual fundingTime / fundingRate | Public unauthenticated recovery attempted for June24 and December1–4; local timeout evidence retained. No zero fill or alternate access workaround. |

A's 0.05% taker fee is the frozen conservative fallback assumption, not a verified account fee.
The 0.2 bp per side BNB conversion/inventory allocation, 1 bp half-spread, 2 bp base slippage,
30 bp stress slippage, 50 bp extra stress stop gap and 10 bp adverse funding floor are scenarios.
No historical bid/ask/depth evidence is fabricated. Spread/slippage are applied once to fills;
fees and BNB costs are separate ledger debits. Stress funding replaces the actual signed cost
with the larger adverse floor, rather than adding the full actual rate a second time.

All maker rebates are zero; no maker strategy is tested, enrolled or inferred. No account
configuration, BNB purchase, private endpoint, key, macro feed or production host was used.
