"""Expire lab instances whose TTL has elapsed.

Run once (cron):

    python -m app.jobs.expire_instances

The API process also loops this on LAB_TTL_SWEEP_SECONDS (default 1800, 30 min).
"""

from __future__ import annotations

import asyncio
import logging

from app.config import settings
from app.db import connect as connect_db
from app.db import is_connected
from app.services.container_manager import container_manager

logger = logging.getLogger(__name__)


def run_once() -> int:
    if not is_connected():
        connect_db()
    return container_manager.expire_due_instances()


async def run_loop() -> None:
    interval = max(5, int(settings.lab_ttl_sweep_seconds or 1800))
    logger.info("TTL sweeper started (every %ss)", interval)
    while True:
        try:
            await asyncio.to_thread(run_once)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("TTL sweeper iteration failed")
        await asyncio.sleep(interval)


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    count = run_once()
    print(f"expired {count} instance(s)")


if __name__ == "__main__":
    main()
