"""Pause the current paper session for rollback or reconcile its settlement checkpoint."""

import argparse
import asyncio
from uuid import UUID

from alpha_radar.db.session import async_session_factory, engine
from alpha_radar.event_simulator.recovery import rollback


async def main(session_id: UUID, *, reconcile: bool) -> None:
    try:
        async with async_session_factory() as db:
            await rollback(db, session_id, reconcile=reconcile)
        print(session_id, "paused after reconciliation" if reconcile else "paused for rollback")
    finally:
        await engine.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("prepare", "reconcile"))
    parser.add_argument("session_id", type=UUID)
    args = parser.parse_args()
    asyncio.run(main(args.session_id, reconcile=args.action == "reconcile"))
