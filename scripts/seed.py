"""Seed demo data into the configured database.

Usage: uv run python scripts/seed.py [--force]
On a database that already has the demo hospitals it tops up every doctor's mock slots so
there is availability from today, and clears the Redis slot cache.
Refuses to run outside ENV=dev|test unless --force is given (demo patients are fake).
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.config import get_settings
from app.db import dispose_engine, get_session_factory
from app.redis import close_redis, get_redis
from app.seed import seed_demo_data


async def main(force: bool) -> int:
    settings = get_settings()
    if settings.is_deployed and not force:
        print(f"Refusing to seed demo data with ENV={settings.env}. Pass --force to override.")
        return 2
    async with get_session_factory()() as session:
        summary = await seed_demo_data(session)
    await dispose_engine()
    # Cached slot days (TTL 10 min) may say "no slots" for days that now have some.
    redis = get_redis()
    cleared = 0
    async for key in redis.scan_iter("slots:*"):
        cleared += int(await redis.delete(key))
    await close_redis()
    if summary.skipped:
        print(
            f"Demo data already exists: added {summary.slots} mock slots so every doctor has "
            f"availability from today; cleared {cleared} cached slot days."
        )
        return 0
    print(
        f"Seeded {summary.hospitals} hospitals, {summary.doctors} doctors, "
        f"{summary.slots} mock slots, {summary.patients} patients."
    )
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--force", action="store_true", help="seed even when ENV is staging/prod")
    args = parser.parse_args()
    raise SystemExit(asyncio.run(main(args.force)))
