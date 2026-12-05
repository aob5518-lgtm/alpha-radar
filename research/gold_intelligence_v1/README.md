# Gold Phase 0 reproducibility

This is an isolated, read-only research CLI. It imports no Alpha Radar application code, has no
database connection, signing/key support, order submission, worker schedule or production settings.
Use Python 3.12+, with IANA timezone data installed (standard Ubuntu/macOS distributions provide it).

## Evidence

`evidence/audit.json` contains exact object keys, monthly/daily listings, actual sample quality,
descriptive statistics, public API failures, retrieval times and SHA256 hashes. All times in normalized
results are UTC. `LastModified` is archive modification time, not original market publication time.
`fetched_at` is local receipt context; it is not `event_time`, `published_at` or historical availability.
Event time comes from the provider's row. No missing prices are interpolated.

`availability.csv` is an inventory summary; `sample_quality.csv` preserves each sample's separate
denominator. Empty CSV metrics mean unknown/not applicable, never zero. File coverage and row
coverage differ. A full candle grid inside a downloaded first/last sample says nothing about the
undownloaded middle, and a coarse candle's opening bucket can precede the first trade.

Trade identity is trade/aggregate ID; depth identity is timestamp+percentage; candle, funding and
metric identity is timestamp. BookDepth has multiple rows per snapshot. No artificial grid is imposed
on event-driven trades or depth. ID gaps are diagnostic, not proven missing economic trades.
Metrics require all numeric fields: the first-day two invalid rows have missing ratio fields while
their OI values exist. They are excluded as complete records, not relabeled as absent OI values.

## Run and replay

From repository root, create a disposable local environment; dependencies match existing tooling:

```sh
python3.12 -m venv /tmp/gold-phase0-venv
/tmp/gold-phase0-venv/bin/python -m pip install ruff==0.12.11 pytest==8.4.1 pyright==1.1.404

# Verify the exact published samples, including original hashes, quality and market statistics.
# On a clean checkout this fetches only the pinned sample objects and their checksums.
# Does not replace audit.json or relist mutable directory contents.
/tmp/gold-phase0-venv/bin/python research/gold_intelligence_v1/audit.py --verify-snapshot

# Repeat with the ignored raw cache and zero network calls.
/tmp/gold-phase0-venv/bin/python research/gold_intelligence_v1/audit.py --verify-snapshot --offline

# Generate the two CSV tables again without network access.
/tmp/gold-phase0-venv/bin/python research/gold_intelligence_v1/audit.py --tables-only

# Optional NEW audit. Use a separate output directory to preserve the review snapshot.
# It inventories current archive contents and samples boundaries; results can change over time.
/tmp/gold-phase0-venv/bin/python research/gold_intelligence_v1/audit.py --output /tmp/gold-new-audit

# Full deterministic recalculation from an existing complete raw cache, including funding summary.
/tmp/gold-phase0-venv/bin/python research/gold_intelligence_v1/audit.py --output /tmp/gold-new-audit --offline
```

The last command needs listing/API cache as well as sample files; `--verify-snapshot` intentionally
does not fetch mutable listing responses. Original local `evidence/raw/` has all responses and can
replay the complete original run. This ignored cache is not shipped in the PR. New network audits
produce a new snapshot, not an assertion that the past directory has stayed unchanged.
Official archive objects can be corrected: a published SHA mismatch must stop verification and be
investigated; do not silently accept new bytes under the old research result.

Every ZIP must match its official CHECKSUM and the pinned snapshot hash during verification.
The code rejects unexpected ZIP shape/expanded size, timestamp units, invalid OHLC, nonfinite
numeric fields, impossible taker volume and wrong symbols in metrics. Negative Premium Index values
are valid. Raw failures are cached; preserve the original snapshot and use a fresh output directory
to retry inaccessible endpoints. No proxy, alternate regional route or access-control bypass is used.

Limits: 180 new requests and 100 MB per run, 10-second timeout per request, serial requests with
small pacing delay. First audit read ~45 MB; maximum RSS was ~1.42 GB because row/identity arrays are
materialized. Use a local machine with at least 2 GB free memory; stream/partition before expanding
trade downloads. Archive download charges were zero; bandwidth/hardware and vendor rights still matter.

## Statistical definitions

- Return: `10,000 * log(close/open)` per minute; excludes between-bar gaps; no annualization.
- Volatility: sample standard deviation of those returns. Liquidity proxy: quote volume in USDT.
- Quantiles: sorted empirical index `floor((N-1)*p)`; no fitted distribution.
- Lag-one correlation: only consecutive minutes in each group; no across-gap pairs. Sign-conditioned
  groups intentionally omit persistence estimates because selecting signs would bias them.
- Sessions: Tokyo 09–17, London 08–16, New York 08–17 local time, DST-aware. They overlap and include
  weekends. Weekend flag is UTC Saturday/Sunday; it is not a fully validated underlying holiday calendar.
- FOMC anchor: January 28, 2026 19:00 UTC, official actual release. Pre [-60m,0), post [0,30m).
  No event-window optimization or surprise labels. The statement and press-conference windows differ.
- Funding: rates per actual settlement, no assumption of eight-hour cadence. Zero rates are retained.
  The mixed distribution includes pre-broad-launch records, requiring later regime-specific validation.

## Checks

```sh
/tmp/gold-phase0-venv/bin/ruff check --config apps/api/pyproject.toml research/gold_intelligence_v1
/tmp/gold-phase0-venv/bin/ruff format --check --config apps/api/pyproject.toml research/gold_intelligence_v1
/tmp/gold-phase0-venv/bin/pyright --pythonpath /tmp/gold-phase0-venv/bin/python -p research/gold_intelligence_v1
/tmp/gold-phase0-venv/bin/pytest -q research/gold_intelligence_v1
/tmp/gold-phase0-venv/bin/python -m compileall -q research/gold_intelligence_v1
git diff --check
git diff 3d62d62461c0ca277cc6ed6ef6846c1d7b80fff3 -- apps packages infra compose.yaml .github/workflows/ci.yml docs/MASTER_SPEC.md docs/ROADMAP.md
```

The final diff command must be empty. Unit tests use clearly synthetic fixtures and make no network
calls; none of their values enter market statistics. CI runs these checks in a new research workflow
and retains the repository's original CI unchanged. Do not deploy or continue into Phase 1 after review.
