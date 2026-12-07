from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, create_async_engine
from sqlalchemy.pool import NullPool

from .protocol import COLUMNS, MAX_PAGE_BYTES, Clock, utc

SELECT_COLUMNS = ", ".join(COLUMNS)
# Server-side byte bound. The first oversize record is returned only as a size, never skipped.
PAGE_SQL = f"""
WITH candidates AS (
 SELECT {SELECT_COLUMNS} FROM public.event_shadow_signals
 WHERE generated_at >= CAST(:lower AS timestamptz)
 AND generated_at < CAST(:upper AS timestamptz)
 AND version = 'event-signal-v1'
 AND (CAST(:cursor_time AS timestamptz) IS NULL OR (generated_at,id) >
      (CAST(:cursor_time AS timestamptz),CAST(:cursor_id AS uuid)))
 ORDER BY generated_at,id LIMIT 100
), sized AS (
 SELECT generated_at,id,row_to_json(candidates)::text AS payload,
 octet_length(row_to_json(candidates)::text) AS bytes FROM candidates
), bounded AS (
 SELECT *,sum(bytes) OVER (ORDER BY generated_at,id) AS cumulative FROM sized
)
SELECT CASE WHEN bytes <= :budget THEN payload ELSE NULL END AS payload,bytes
FROM bounded WHERE cumulative <= :budget OR cumulative = bytes ORDER BY generated_at,id
"""
CENSUS_SQL = """
SELECT to_char(generated_at AT TIME ZONE 'UTC','YYYY-MM-DD') AS day,
symbol,horizon_minutes,version,assessment->>'state' AS state,count(*) AS count,
count(DISTINCT id) AS unique_count FROM public.event_shadow_signals
WHERE generated_at >= CAST(:lower AS timestamptz) AND generated_at < CAST(:upper AS timestamptz)
AND version = 'event-signal-v1'
GROUP BY 1,2,3,4,5 ORDER BY 1,2,3,4,5
"""
PERMISSION_SQL = """
SELECT current_user AS role,
EXISTS(SELECT 1 FROM pg_roles r WHERE pg_has_role(current_user,r.oid,'MEMBER')
 AND (r.rolsuper OR r.rolcreaterole OR r.rolcreatedb OR r.rolbypassrls
 OR r.rolreplication OR r.rolname IN
 ('pg_read_all_data','pg_write_all_data','pg_read_server_files','pg_write_server_files',
  'pg_execute_server_program','pg_signal_backend'))) AS dangerous_role,
EXISTS(SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
 WHERE n.nspname NOT IN ('pg_catalog','information_schema') AND n.nspname NOT LIKE 'pg_toast%'
 AND c.relkind IN ('r','p','v','m','f') AND
 (has_table_privilege(c.oid,'INSERT,UPDATE,DELETE,TRUNCATE,TRIGGER') OR EXISTS(
 SELECT 1 FROM pg_attribute a WHERE a.attrelid=c.oid AND a.attnum>0 AND NOT a.attisdropped
 AND (has_column_privilege(c.oid,a.attnum,'INSERT,UPDATE') OR
 (has_column_privilege(c.oid,a.attnum,'SELECT') AND NOT
 (n.nspname='public' AND c.relname='event_shadow_signals' AND a.attname=ANY(:columns)))))))
 AS forbidden_access,
NOT EXISTS(SELECT 1 FROM unnest(CAST(:columns AS text[])) a
 WHERE NOT has_column_privilege('public.event_shadow_signals',a,'SELECT')) AS approved_columns,
EXISTS(SELECT 1 FROM pg_class c WHERE c.oid='public.event_shadow_signals'::regclass
 AND (c.relrowsecurity OR pg_has_role(current_user,c.relowner,'MEMBER'))) AS owner_or_rls
"""


def require_permissions(row: dict[str, Any]) -> None:
    if (
        row["dangerous_role"]
        or row["forbidden_access"]
        or row["owner_or_rls"]
        or not row["approved_columns"]
    ):
        denied = [
            name for name in ("dangerous_role", "forbidden_access", "owner_or_rls") if row[name]
        ]
        if not row["approved_columns"]:
            denied.append("missing_approved_columns")
        raise PermissionError("restricted_column_only_reader_required:" + ",".join(denied))


def window_parameters(lower: int, upper: int) -> dict[str, datetime]:
    # asyncpg binds timestamptz as aware datetime, not an ISO text string.
    return {
        "lower": datetime.fromisoformat(utc(lower)),
        "upper": datetime.fromisoformat(utc(upper)),
    }


class Source:
    def __init__(self, dsn: str, clock: Clock) -> None:
        if not dsn.startswith("postgresql+asyncpg://"):
            raise ValueError("explicit_asyncpg_readonly_dsn_required")
        self.engine: AsyncEngine = create_async_engine(
            dsn,
            poolclass=NullPool,
            echo=False,
            connect_args={
                "timeout": 5,
                "command_timeout": 2,
                "server_settings": {"application_name": "evidence-observer-v1"},
            },
        )
        self.connection: AsyncConnection | None = None
        self.clock = clock

    async def connect(self) -> dict[str, Any]:
        if self.connection is not None:
            await self.close()
        self.connection = await self.engine.connect()
        async with self.snapshot():
            result = await self.connection.execute(text(PERMISSION_SQL), {"columns": list(COLUMNS)})
            permissions = dict(result.mappings().one())
            require_permissions(permissions)
        return permissions

    @asynccontextmanager
    async def snapshot(self) -> AsyncIterator[AsyncConnection]:
        if self.connection is None:
            raise RuntimeError("source_disconnected")
        async with self.connection.begin():
            await self.connection.execute(
                text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            )
            await self.connection.execute(text("SET LOCAL statement_timeout='500ms'"))
            await self.connection.execute(text("SET LOCAL lock_timeout='100ms'"))
            yield self.connection

    async def pages(
        self, conn: AsyncConnection, lower: int, upper: int
    ) -> AsyncIterator[dict[str, Any]]:
        cursor: tuple[datetime, UUID] | None = None
        while True:
            started = self.clock.read()
            result = await conn.execute(
                text(PAGE_SQL),
                {
                    **window_parameters(lower, upper),
                    "cursor_time": cursor[0] if cursor else None,
                    "cursor_id": cursor[1] if cursor else None,
                    "budget": MAX_PAGE_BYTES,
                },
            )
            values = result.mappings().all()
            completed = self.clock.read()
            if any(row["payload"] is None or row["bytes"] > MAX_PAGE_BYTES for row in values):
                raise ValueError("oversize_source_record_no_cursor_advance")
            rows: list[dict[str, Any]] = [json.loads(row["payload"]) for row in values]
            yield {
                "rows": rows,
                "read_started": started.record(),
                "read_completed": completed.record(),
            }
            if not rows:
                break
            cursor = datetime.fromisoformat(rows[-1]["generated_at"]), UUID(rows[-1]["id"])

    async def close(self) -> None:
        if self.connection is not None:
            connection = self.connection
            self.connection = None
            try:
                async with asyncio.timeout(3):
                    await connection.close()
            except TimeoutError:
                if not connection.closed:
                    await connection.invalidate()
        await self.engine.dispose()
