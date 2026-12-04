"""Disposable CI database only. No production invocation or production fixtures."""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import make_url, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import create_async_engine

from alpha_radar.config import Settings
from alpha_radar.event_signal_calibration.config import CONTINUOUS, EVIDENCE

from .observer import Observer
from .protocol import COLUMNS, NS, Clock, Stamp, timestamp, utc
from .source import Source
from .storage import Store

AT = timestamp("2040-01-01T00:00:00+00:00")


class TestClock(Clock):
    def __init__(self) -> None:
        super().__init__()
        self.at = AT + 10 * NS

    def read(self) -> Stamp:
        return Stamp(self.at, self.at - AT + 100 * NS, self.session)


def fixture(number: int, generated: int = AT) -> dict[str, Any]:
    confirmed = generated - NS
    return {
        "id": str(UUID(int=number)),
        "asset_id": str(UUID(int=1000)),
        "market_instrument_id": str(UUID(int=1001)),
        "reference_instrument_id": str(UUID(int=1002)),
        "symbol": "BTCUSDT",
        "horizon_minutes": 30,
        "version": "event-signal-v1",
        "settlement_version": "event-shadow-v1",
        "direction": "higher",
        "score": 85,
        "episode_at": utc(confirmed),
        "confirmed_at": utc(confirmed),
        "generated_at": utc(generated),
        "expires_at": utc(generated + 1800 * NS),
        "reference_price": 100,
        "reference_source": "synthetic_ci",
        "assessment": {
            "as_of": utc(confirmed),
            "state": "STRONG_HIGHER",
            "direction": "higher",
            "score": 85,
            "regime": "reversal",
            "evidence": dict.fromkeys(EVIDENCE, False),
            "features": dict.fromkeys(CONTINUOUS, 0.0),
        },
    }


async def verify() -> None:
    if os.environ.get("EVIDENCE_OBSERVER_DISPOSABLE_TEST") != "1":
        raise RuntimeError("explicit_disposable_CI_only")
    original = make_url(Settings().database_url)
    if original.host != "postgres":
        raise RuntimeError("disposable_compose_host_required")
    suffix = uuid4().hex[:12]
    db, role = f"observer_ci_{suffix}", f"observer_reader_{suffix}"
    password = uuid4().hex  # Ephemeral CI-only password; never printed or persisted.
    admin = create_async_engine(original, isolation_level="AUTOCOMMIT")
    test_engine = create_async_engine(original.set(database=db))
    reader: Source | None = None
    created_db = created_role = False
    try:
        async with admin.connect() as conn:
            # template0 keeps this fixture independent of image-added extension grants.
            await conn.execute(text(f'CREATE DATABASE "{db}" TEMPLATE template0'))
            created_db = True
            await conn.execute(text(f"CREATE ROLE {role} LOGIN PASSWORD '{password}'"))
            created_role = True
        async with test_engine.begin() as conn:
            types = {name: "text" for name in COLUMNS}
            for name in ("id", "asset_id", "market_instrument_id", "reference_instrument_id"):
                types[name] = "uuid"
            for name in ("episode_at", "confirmed_at", "generated_at", "expires_at"):
                types[name] = "timestamptz"
            types.update(
                {
                    "horizon_minutes": "integer",
                    "score": "integer",
                    "reference_price": "numeric",
                    "assessment": "jsonb",
                }
            )
            definition = ",".join(f"{name} {kind}" for name, kind in types.items())
            await conn.execute(
                text(
                    f"CREATE TABLE event_shadow_signals ({definition},"
                    "result text,settled_at timestamptz,settled_price numeric)"
                )
            )
            await conn.execute(text("CREATE TABLE unrelated_secret (value text)"))
            await conn.execute(text(f"GRANT CONNECT ON DATABASE {db} TO {role}"))
            await conn.execute(text(f"GRANT USAGE ON SCHEMA public TO {role}"))
            await conn.execute(
                text(f"GRANT SELECT ({','.join(COLUMNS)}) ON event_shadow_signals TO {role}")
            )

        async def insert(rows: list[dict[str, Any]]) -> None:
            async with test_engine.begin() as conn:
                await conn.execute(
                    text("""INSERT INTO event_shadow_signals
                    SELECT (x).* FROM jsonb_populate_recordset(
                        NULL::event_shadow_signals,CAST(:rows AS jsonb)) x"""),
                    {"rows": json.dumps(rows)},
                )

        await insert([fixture(i) for i in range(1, 206)])
        clock = TestClock()
        reader = Source(
            original.set(database=db, username=role, password=password).render_as_string(
                hide_password=False
            ),
            clock,
        )
        try:
            permissions = await reader.connect()
        except PermissionError:
            async with reader.snapshot() as conn:
                from .source import PERMISSION_SQL

                flags = (
                    (await conn.execute(text(PERMISSION_SQL), {"columns": list(COLUMNS)}))
                    .mappings()
                    .one()
                )
                print(json.dumps(dict(flags)))
                relations = (
                    (
                        await conn.execute(
                            text("""
                    SELECT n.nspname,c.relname
                    FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
                    WHERE n.nspname NOT IN ('pg_catalog','information_schema')
                    AND n.nspname NOT LIKE 'pg_toast%' AND c.relkind IN ('r','p','v','m','f')
                    AND (has_table_privilege(c.oid,'INSERT,UPDATE,DELETE,TRUNCATE,TRIGGER')
                    OR EXISTS(SELECT 1 FROM pg_attribute a WHERE a.attrelid=c.oid
                      AND a.attnum>0 AND NOT a.attisdropped
                      AND (has_column_privilege(c.oid,a.attnum,'INSERT,UPDATE')
                      OR (has_column_privilege(c.oid,a.attnum,'SELECT')
                        AND NOT (n.nspname='public' AND c.relname='event_shadow_signals'
                          AND a.attname=ANY(CAST(:columns AS text[])))))))
                    LIMIT 20
                """),
                            {"columns": list(COLUMNS)},
                        )
                    )
                    .mappings()
                    .all()
                )
                print(json.dumps([dict(row) for row in relations]))
            raise
        assert not permissions["forbidden_access"]
        with tempfile.TemporaryDirectory(prefix="observer-ci-") as directory:
            store = Store(Path(directory))
            observer = Observer(store, clock, AT - 2 * NS, AT + 86400 * NS)
            await observer.scan(reader)
            assert len(store.entries) == 205  # Three pages with identical generated_at.
            assert sum(r["type"] == "decision" for _, r in store.records("signals")) == 205
            await observer.scan(reader)
            assert len(store.entries) == 205
            clock.at += 1200 * NS
            await observer.scan(reader)  # Advance fast-path overlap beyond the late record.
            await insert([fixture(206, AT + 5 * NS)])
            await observer.scan(reader)
            assert len(store.entries) == 205
            observer.last_full = 0  # The same full reconciliation is mandatory after restart/6h.
            await observer.scan(reader)
            assert len(store.entries) == 206
            assert list(store.records("signals"))[-1][1]["reason"] == "unavailable_or_expired"
            # A row committed after a snapshot cannot appear midway through that snapshot.
            async with reader.snapshot() as conn:
                pages = reader.pages(conn, AT - 2 * NS, clock.at)
                first = await anext(pages)
                assert len(first["rows"]) == 100
                await insert([fixture(207, AT + 6 * NS)])
                total = 100
                async for page in pages:
                    total += len(page["rows"])
                assert total == 206
            observer.last_full = 0
            await observer.scan(reader)
            assert len(store.entries) == 207
            # Forbidden columns/table cannot be read, even using direct SQL in the test.
            for sql in (
                "SELECT result FROM event_shadow_signals",
                "SELECT value FROM unrelated_secret",
                "UPDATE event_shadow_signals SET score=90",
            ):
                try:
                    async with reader.snapshot() as conn:
                        await conn.execute(text(sql))
                except DBAPIError:
                    pass
                else:
                    raise AssertionError("forbidden_SQL_succeeded")
            # Full reconciliation detects deletions without erasing original evidence.
            async with test_engine.begin() as conn:
                await conn.execute(
                    text("DELETE FROM event_shadow_signals WHERE id=CAST(:id AS uuid)"),
                    {"id": str(UUID(int=207))},
                )
            observer.last_full = 0
            try:
                await observer.scan(reader)
            except ValueError as exc:
                assert str(exc) == "source_record_disappeared"
            else:
                raise AssertionError("source_deletion_not_detected")
            assert len(store.entries) == 207
            store.close()
        # Privilege drift must prevent reconnecting, not silently broaden scope.
        await reader.close()
        async with test_engine.begin() as conn:
            await conn.execute(text(f"GRANT SELECT (result) ON event_shadow_signals TO {role}"))
        try:
            await reader.connect()
        except PermissionError:
            pass
        else:
            raise AssertionError("expanded_permissions_accepted")
        print("观察器一次性 PostgreSQL：复合游标、跨页、快照、延迟提交、去重、源删除及只读权限通过")
    finally:
        if reader:
            await reader.close()
        await test_engine.dispose()
        async with admin.connect() as conn:
            if created_db:
                await conn.execute(text(f'DROP DATABASE "{db}"'))
            if created_role:
                await conn.execute(text(f'DROP ROLE "{role}"'))
        await admin.dispose()


if __name__ == "__main__":
    asyncio.run(verify())
