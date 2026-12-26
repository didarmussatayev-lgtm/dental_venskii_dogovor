"""Postgres copy of the reminders that wait for an answer, so that a restart doesn't lose them.

The bot works from memory and reads this table only at startup. If the database is
unavailable the bot keeps working, it just won't remember after a restart.
"""
from __future__ import annotations

import asyncio
import json
import logging

import asyncpg

from .config import settings

logger = logging.getLogger(__name__)

LOAD_ATTEMPTS = 3
_CREATE_TABLE = """
    CREATE TABLE IF NOT EXISTS pending_confirmations (
        phone text NOT NULL,
        visit_id text NOT NULL,
        data jsonb NOT NULL,
        PRIMARY KEY (phone, visit_id)
    )
"""
# Keeps writes in the order they were made, so a late save can't bring back a deleted row.
_write_lock = asyncio.Lock()


async def _run(query: str, *args) -> list:
    # There are a few dozen queries a day, so a pool isn't worth it.
    connection = await asyncpg.connect(settings.database_url, timeout=5, command_timeout=5)
    try:
        return await connection.fetch(query, *args)
    finally:
        await connection.close(timeout=5)


async def _write(query: str, *args) -> None:
    if not settings.database_url:
        return
    async with _write_lock:
        try:
            await _run(query, *args)
        except Exception:
            logger.exception("Pending confirmation not saved to the database, kept in memory only")


async def load() -> list[tuple[str, dict]]:
    """All saved (phone, pending) pairs, creating the table on first use."""
    if not settings.database_url:
        logger.warning("DATABASE_URL is not set: a restart will lose pending confirmations")
        return []
    for attempt in range(1, LOAD_ATTEMPTS + 1):
        try:
            await _run(_CREATE_TABLE)
            rows = await _run("SELECT phone, data FROM pending_confirmations")
            return [(row["phone"], json.loads(row["data"])) for row in rows]
        except Exception:
            logger.exception("Database is unavailable, attempt %d of %d", attempt, LOAD_ATTEMPTS)
            if attempt < LOAD_ATTEMPTS:
                await asyncio.sleep(2)
    return []


async def save(phone: str, pending: dict) -> None:
    await _write(
        "INSERT INTO pending_confirmations (phone, visit_id, data) VALUES ($1, $2, $3::jsonb) "
        "ON CONFLICT (phone, visit_id) DO UPDATE SET data = EXCLUDED.data",
        phone, str(pending["visit_id"]), json.dumps(pending),
    )


async def delete(phone: str, pending: dict) -> None:
    await _write(
        "DELETE FROM pending_confirmations WHERE phone = $1 AND visit_id = $2",
        phone, str(pending["visit_id"]),
    )
