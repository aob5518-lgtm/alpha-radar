import asyncio
from datetime import datetime

import structlog
from sqlalchemy.dialects.postgresql import insert

from alpha_radar.db.session import async_session_factory
from alpha_radar.event_alerts.early_warning import Warning
from alpha_radar.event_contracts.shadow_rules import VERSION
from alpha_radar.event_reviews.models import WarningFact

log = structlog.get_logger()


async def record_warning_facts(observations: list[tuple[Warning, datetime]]) -> None:
    if not observations:
        return
    try:
        async with asyncio.timeout(0.5), async_session_factory() as db:
            rows = [
                {
                    **item.model_dump(exclude={"id", "reason", "dedup_until"}),
                    "warning_id": item.id,
                    "first_observed_at": observed_at,
                    "strategy_version": VERSION,
                }
                for item, observed_at in observations
            ]
            await db.execute(insert(WarningFact).values(rows).on_conflict_do_nothing())
            await db.commit()
    except Exception as error:
        log.warning("event_warning_fact_write_failed", error_type=type(error).__name__)
