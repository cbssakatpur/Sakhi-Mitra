import asyncio
import json
import logging
import os
import random
import signal
from datetime import datetime, timedelta, timezone

import asyncpg
import httpx

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("outbox_worker")

DATABASE_URL = os.environ["DATABASE_URL"]
NOTIFY_API_URL = os.environ["NOTIFY_API_URL"]
PAYOUT_API_URL = os.environ["PAYOUT_API_URL"]
ALERT_WEBHOOK_URL = os.environ["ALERT_WEBHOOK_URL"]
INTERNAL_API_TOKEN = os.environ["INTERNAL_API_TOKEN"]

BATCH_SIZE = 25
POLL_INTERVAL_SEC = 2.0
STALE_LOCK_MINUTES = 5
MAX_RETRIES = 5
BASE_BACKOFF_SEC = 15

shutdown_event = asyncio.Event()


async def reclaim_stale_locks(conn: asyncpg.Connection) -> int:
    res = await conn.execute(
        """
        UPDATE outbox_events
        SET status = 'PENDING', locked_at = NULL, last_error = 'Reclaimed after stale lock timeout'
        WHERE status = 'PROCESSING'
          AND locked_at < NOW() - ($1::int * INTERVAL '1 minute')
        """,
        STALE_LOCK_MINUTES,
    )
    return int(res.split()[-1])


async def claim_batch(conn: asyncpg.Connection) -> list[asyncpg.Record]:
    return await conn.fetch(
        """
        WITH due AS (
            SELECT outbox_id
            FROM outbox_events
            WHERE status = 'PENDING' AND available_at <= NOW()
            ORDER BY available_at ASC
            LIMIT $1
            FOR UPDATE SKIP LOCKED
        )
        UPDATE outbox_events o
        SET status = 'PROCESSING', locked_at = NOW()
        FROM due
        WHERE o.outbox_id = due.outbox_id
        RETURNING o.outbox_id, o.topic, o.aggregate_id, o.payload, o.retry_count
        """,
        BATCH_SIZE,
    )


async def dispatch_event(client: httpx.AsyncClient, row: asyncpg.Record) -> None:
    topic = row["topic"]
    outbox_id = str(row["outbox_id"])
    payload = row["payload"] if isinstance(row["payload"], dict) else json.loads(row["payload"])

    headers = {
        "Authorization": f"Bearer {INTERNAL_API_TOKEN}",
        "Idempotency-Key": outbox_id,
        "Content-Type": "application/json",
    }

    if topic == "NOTIFY_CALLER_RECEIPT":
        resp = await client.post(f"{NOTIFY_API_URL}/receipts", json=payload, headers=headers)
    elif topic == "COMPANION_PAYOUT_SYNC":
        resp = await client.post(f"{PAYOUT_API_URL}/transfers", json=payload, headers=headers)
    elif topic in ("SAFETY_ALERT", "RECONCILIATION_ALERT"):
        resp = await client.post(ALERT_WEBHOOK_URL, json={"topic": topic, "data": payload}, headers=headers)
    else:
        raise ValueError(f"Unsupported outbox topic: {topic}")

    if resp.status_code == 409:
        return
    resp.raise_for_status()


async def mark_dispatched(pool: asyncpg.Pool, outbox_id) -> None:
    async with pool.acquire() as conn:
        await conn.execute(
            "UPDATE outbox_events SET status = 'DISPATCHED', locked_at = NULL, last_error = NULL WHERE outbox_id = $1",
            outbox_id,
        )


async def mark_retry_or_fail(pool: asyncpg.Pool, row: asyncpg.Record, error_msg: str) -> None:
    next_retry = row["retry_count"] + 1
    outbox_id = row["outbox_id"]

    async with pool.acquire() as conn:
        async with conn.transaction():
            if next_retry >= MAX_RETRIES:
                await conn.execute(
                    """
                    UPDATE outbox_events
                    SET status = 'FAILED', retry_count = $2, locked_at = NULL, last_error = $3
                    WHERE outbox_id = $1
                    """,
                    outbox_id, next_retry, error_msg[:1000],
                )
                await conn.execute(
                    """
                    INSERT INTO audit_events (actor, action, object, reason, request_id)
                    VALUES ('system:outbox_worker', 'OUTBOX_DEAD_LETTER', $1, $2, $3)
                    """,
                    f"outbox:{outbox_id}",
                    f"Topic {row['topic']} exhausted {MAX_RETRIES} retries: {error_msg[:300]}",
                    str(outbox_id),
                )
                log.error("Dead-lettered outbox_id=%s topic=%s after %d retries", outbox_id, row["topic"], next_retry)
            else:
                delay = BASE_BACKOFF_SEC * (2 ** (next_retry - 1))
                jittered = delay * random.uniform(0.8, 1.2)
                next_at = datetime.now(timezone.utc) + timedelta(seconds=jittered)
                await conn.execute(
                    """
                    UPDATE outbox_events
                    SET status = 'PENDING', retry_count = $2, available_at = $3, locked_at = NULL, last_error = $4
                    WHERE outbox_id = $1
                    """,
                    outbox_id, next_retry, next_at, error_msg[:1000],
                )
                log.warning("Scheduled retry %d/%d for outbox_id=%s in %.1fs", next_retry, MAX_RETRIES, outbox_id, jittered)


async def run_worker() -> None:
    pool = await asyncpg.create_pool(DATABASE_URL, min_size=2, max_size=10)
    async with httpx.AsyncClient(timeout=10.0) as client:
        reclaim_counter = 0
        while not shutdown_event.is_set():
            try:
                async with pool.acquire() as conn:
                    reclaim_counter += 1
                    if reclaim_counter % 15 == 0:
                        reclaimed = await reclaim_stale_locks(conn)
                        if reclaimed:
                            log.warning("Reclaimed %d stale PROCESSING outbox rows", reclaimed)
                    batch = await claim_batch(conn)

                if not batch:
                    await asyncio.sleep(POLL_INTERVAL_SEC)
                    continue

                for row in batch:
                    try:
                        await dispatch_event(client, row)
                        await mark_dispatched(pool, row["outbox_id"])
                    except Exception as exc:
                        await mark_retry_or_fail(pool, row, str(exc))
            except Exception as exc:
                log.exception("Outbox loop error: %s", exc)
                await asyncio.sleep(POLL_INTERVAL_SEC)
    await pool.close()


if __name__ == "__main__":
    loop = asyncio.new_event_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, shutdown_event.set)
    loop.run_until_complete(run_worker())
