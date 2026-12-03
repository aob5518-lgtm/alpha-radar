"""Explicit, one-way simulator risk-version switch for the current session."""

import argparse
import asyncio
from uuid import UUID

from alpha_radar.db.session import async_session_factory, engine
from alpha_radar.event_simulator.recovery import activate


async def main(session_id: UUID) -> None:
    try:
        async with async_session_factory() as db:
            switch = await activate(db, session_id)
            print(switch.simulation_session_id, switch.version, switch.activated_at.isoformat())
    finally:
        await engine.dispose()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("session_id", type=UUID)
    asyncio.run(main(parser.parse_args().session_id))
