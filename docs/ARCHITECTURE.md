# Alpha Radar Architecture

## Shape

Alpha Radar is a modular monolith with a separately running asynchronous worker. The API and worker
share one installable Python package so configuration, database access, logging, and future domain
modules do not diverge. This is an operational separation, not a microservice boundary.

```text
Browser -> Next.js web -> FastAPI API -> PostgreSQL/TimescaleDB + pgvector
                                      -> Redis
                           Celery worker <- Redis
                                      -> PostgreSQL/TimescaleDB + pgvector
```

## Applications

- `apps/web`: Next.js App Router, React, strict TypeScript, Tailwind CSS, and shadcn-compatible UI.
- `apps/api`: FastAPI transport plus the shared `alpha_radar` Python package.
- `apps/worker`: deployment entry-point documentation; the worker imports `alpha_radar.worker` from
  the same backend package.

Logical domain boundaries are implemented inside the shared backend package and may also be
represented by top-level `services/` documentation placeholders. They are added incrementally
without network boundaries.

## Product boundary

The web product exposes `/events`, `/analyst` and the opt-in `/event-contracts`. The root opens Events. Archived product routes go to active destinations and `/radar/sources` remains reachable for provenance.

Events reads canonical records and preserves SourceDocument evidence. Analyst rehydrates the canonical instrument and timeframe from market APIs and uses deterministic support, resistance and trend calculations to ground responses. LLM execution is opt-in and server-only with Redis-backed limits. Event Contracts has its own signal, paper ledger and reminder workflows.

See [Chart retirement](CHART_RETIREMENT.md) for the retired browser analysis and Bybit stream.

## Asset domain

`alpha_radar.assets` is the first domain module. HTTP routes validate transport concerns and call
the asset service; the service owns identifier-resolution rules and response composition; the
repository owns SQLAlchemy queries. Routes never query the database directly. The API and worker
continue to share the package, so future asynchronous asset work can reuse the same models and
services without an HTTP dependency.

Frontend asset contracts live in `packages/types`. The Next.js server-side API client consumes
those contracts and uses the private `API_URL`, allowing Compose to call `http://api:8000` without
exposing an internal hostname to browsers.

## Market-data domain

`alpha_radar.market_data` adds a provider-neutral boundary inside the modular monolith. A canonical
Asset may have multiple provider-addressable `MarketInstrument` records. Provider adapters emit
typed normalized DTOs; the ingestion service validates provenance and quality; repositories persist
observations. HTTP handlers only resolve assets and read PostgreSQL, so external provider latency or
availability never enters the request path.

Celery tasks reuse the existing worker and Redis broker. Beat schedules provide conservative quote
polling plus bounded closed-candle maintenance for all seven timeframes, while explicit initial
backfill pages backward to interval-specific retention horizons outside request handlers. External
ingestion is disabled unless explicitly configured.
The deterministic mock provider supports tests and integration verification without network access.
The Coinbase adapter remains an optional spot adapter. Provider payloads are normalized before reaching services or technical calculations.

## Event-contract research

`alpha_radar.event_contracts` is an opt-in research domain in the same monolith.
Existing Celery, Redis and PostgreSQL collect reviewed public Binance index minutes;
read-only APIs serve immutable fixed-horizon candidate evidence and separately
observed minute-open proxy outcomes. It does not call or modify the Chart engines
or place orders. See `EVENT_CONTRACT_RESEARCH.md` for identity, freshness, timing,
unvalidated settlement boundaries, migration and operational controls.

Event Signal V1 adds a worker-owned mean-reversion evaluator using confirmed,
volume-bearing Bybit candles and separate Binance index close proxy observations.
An opt-in flag selects its display. Frozen signal evidence and asynchronous
settlement live in a new additive table. See [Event Signal V1](EVENT_SIGNAL_V1.md).

The paper simulator is a second consumer of these frozen signals. The existing
Celery worker settles a separate PostgreSQL ledger and applies session-scoped risk
settings. Simulation reads are public and controls are operator-authorized. See
[Event Contract Simulator V1](EVENT_CONTRACT_SIMULATOR_V1.md).

The notification worker reads committed Event Signal V1 rows, queues notifications
by signal UUID and retains the existing push subscriptions. Prior execution tables
are retained for archive and release rollback. See
[Signal-only Event Contracts](EVENT_CONTRACT_SIGNAL_ONLY.md).

模拟开仓的订阅协议、运行范围和部署核验见[信号广播 V1](SIGNAL_BROADCAST_V1.md)。

当前10m/30m入场规则见[分周期正式模拟V1](EVENT_HORIZON_PAPER_V1.md)。在既有API行情循环内使用闭合1m聚合，复用原模拟账户与JSON证据，没有新增服务或表结构。

## Sources domain

`alpha_radar.sources` is the first real-intelligence ingestion boundary. Typed adapters normalize
official SEC JSON and Federal Reserve RSS into SourceDocument DTOs. A policy-aware ingestion service
resolves identity, appends revisions and preserves time/provenance in PostgreSQL; API routes remain
read-only. Celery and Redis are reused for fetch tasks and distributed per-provider request gates.
This remains one modular monolith, not a source microservice. See `SOURCES.md`.

## Health semantics

`GET /api/v1/health` is a process liveness endpoint. `GET /api/v1/health/ready` checks PostgreSQL and
Redis and returns HTTP 503 while either dependency is unavailable. In production it additionally
fails closed when market ingestion is disabled, the provider is mock, or any supported timeframe is
stale. Operational metadata reports provider mode, per-timeframe latest history, Event sync status,
AI limiter status and streaming capability without exposing secrets. Docker uses liveness after
it has already sequenced API startup on healthy infrastructure; operators can use readiness for
traffic gating. The worker is sequenced directly on PostgreSQL and Redis and does not require the
HTTP API.

## Data and migrations

PostgreSQL is the system of record. The database image supplies TimescaleDB and pgvector; the init
script and the first Alembic migration idempotently enable both extensions. All future schema changes
must use Alembic. Redis is ephemeral coordination/cache infrastructure and the Celery broker/result
store, not a source of truth.

Market quotes and candles are Timescale hypertables partitioned on `observed_at` and `open_time`,
respectively. Quotes are append-only observations. Candles use provider/instrument/interval/open-time
identity with atomic upserts, allowing an open candle to be updated without duplicating history.
Financial values use fixed-precision NUMERIC/Decimal types. See `docs/MARKET_DATA.md` for timestamp,
quote-currency, freshness, quality, provider, and licensing semantics.

## Cross-cutting foundations

Settings are environment-driven and validated by Pydantic. Structlog emits JSON with UTC timestamps
and request correlation IDs. Expected, validation, and unexpected API failures share a typed error
envelope. Secrets are excluded from version control and must never be logged.

## Internationalization

English and Simplified Chinese localization is owned by the Next.js presentation layer. The backend
API, database schema, canonical asset fields, provider identifiers, enum values, UUIDs, and slugs
remain language-neutral. Frontend pages translate copy and enum presentation labels without changing
the API contract or route structure.

The web app keeps unprefixed product routes (`/events`, `/analyst`, `/event-contracts`); `/` and archived product
routes redirect without adding locale prefixes. Locale preference is stored in an unauthenticated cookie named
`alpha_radar_locale`, validated against the supported locale list, and read by server-rendered pages
so the first HTML response is already localized. After authentication is introduced, this cookie can
be synchronized with a user preference while continuing to provide a fallback for anonymous users.

Locale catalogs live under `apps/web/messages`, while centralized locale utilities, label helpers,
and `Intl`-based date, number, percent, and currency formatters live under `apps/web/src/lib/i18n`.
Future AI Analyst requests must receive the user's preferred locale so model output can match the UI
language, but AI integration remains deferred.

## Archived product shell and demo-intelligence boundary

The web application owns a presentation-only Intelligence Map shell. Language-neutral TypeScript
contracts for `RadarItem`, `AssetImpact`, source tier, direction, impact, horizon, order, confidence,
status, and priced-in state live in `packages/types`. Deterministic fixtures and pure filtering/view
derivations live under `apps/web/src/lib/intelligence`; they do not call the network and all fixture
records carry `isDemo: true`.

The fixed sample snapshot is intentionally independent from wall-clock time so UI behavior and tests
remain reproducible. Demo assets reference the existing canonical Asset UUIDs, allowing Asset pages
to link into filtered Radar views without using ticker symbols as business identifiers. Tickers are
used only as human-readable route query conveniences.

`RadarItem` keeps `eventTime`, `publishedAt`, `detectedAt`, and optional `updatedAt` separate. The
Timeline sorts by event time with a detected-time fallback; time-range filters intentionally select
by detected time relative to the fixed snapshot. Source count means the number of sample source
references, not independent confirmations. Localized title/summary blocks are presentation data;
canonical enums and UUID relationships remain language-neutral.

The hardened shell derives breaking state from `status === "breaking"` and source-reference count
from `sources.length`; neither is separately stored. `impacts` is the canonical event-to-asset
relationship list, while `assets` is derived display metadata resolved from those canonical IDs.
`RadarAsset.assetType` reuses the canonical `AssetType`. Event importance uses `ImportanceLevel`,
separate from the `ImpactLevel` describing asset effect magnitude, even though both initially use
low/medium/high presentation bands. The existing `impact` query filter selects event importance.

Categorical confidence is demo/presentation-only, not the permanent Event Engine contract. A future
real engine must use a numeric, calibrated confidence score and derive display bands separately.
`LocalizedText` likewise belongs to demo/presentation copy, not canonical backend Event storage.
Future events must retain language-neutral structured facts and source/original-language provenance,
with localization as a separate concern. Neither backend calibration nor backend localization is
implemented here.

Radar filters, selected event, and map view are backed by query parameters. Validated parameters
survive reload and browser history navigation; asset symbol/slug conveniences resolve to canonical
UUIDs, and UI updates serialize UUIDs into shareable URLs. Unknown enum values fall back safely.
Asset pages retain persisted Market quote/history, provider provenance, and freshness independently
from explicitly labeled sample Radar intelligence; neither surface substitutes for the other.

`AssetImpact` describes one event-to-canonical-asset relationship: bullish/bearish/mixed/neutral
direction, low/medium/high magnitude, confidence, intraday/short/medium/long horizon, and
first/second/third-order transmission. These ordinal sample labels are not calculated financial
scores. The Impact Map projects those relationships as labeled event-to-asset edges. The Heatmap
projects the same relationships into event rows and asset columns, with both direction and magnitude
written in each populated cell so meaning never depends on color alone.

The shell does not add backend models, migrations, provider adapters, queues, or Graph infrastructure.
The Impact Map is a frontend projection of the fixture's typed relationships rather than a graph
database. Its future source of truth remains the evidence-preserving pipeline:

```text
Article -> Story Cluster -> Event -> Asset Mapping -> Impact
```

Until those domains ship, sample source names never imply retrieval and every intelligence surface
must display the localized demo disclosure. Real Event APIs should replace the fixture adapter at the
presentation boundary rather than reuse demo records as domain entities.

## Archived strategy presentation boundary

Strategy & Opportunity extends the existing demo adapter, not the backend modular monolith.
`packages/types/strategy` holds explicit DemoObject-based contracts; deterministic fixtures and pure
filters/link builders live in `apps/web/src/lib/strategy`. Shared SSR-compatible cards reuse the
existing locale catalogs and Radar presentation vocabulary. A typed independent reference adapter
connects demo Radar IDs to themes/opportunities/catalysts without changing canonical Events.
Asset relations retain canonical UUIDs; persisted Market observations remain the sole price source.
No providers, API endpoints, database tables, migrations or dependencies are added.
See `STRATEGY_ENGINE.md` for routes, nullable unobserved Outcomes, and scoring/execution non-goals.

## Deferred decisions

Authentication, production market-data entitlements, equities providers, broad Event extraction,
task routing, cloud deployment, telemetry vendors, and larger-scale fan-out policies belong to
later sprints. Current WebSocket streaming uses Redis leases for per-client/global caps and cleanup;
it deliberately does not introduce Kafka, Kubernetes, a pub/sub platform, or an independent service.
