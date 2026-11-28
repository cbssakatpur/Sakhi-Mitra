import hashlib
import hmac
import json
import os
import uuid
from datetime import datetime, timezone
from urllib.parse import urlparse

import asyncpg
import httpx
from fastapi import FastAPI, Header, HTTPException, Request
from pydantic import BaseModel
from redis.asyncio import Redis

app = FastAPI(title="Sakhi/Mitra V3 Core Orchestration")

redis: Redis = None
db_pool: asyncpg.Pool = None
LOCK_RENEW_SHA: str = ""
LOCK_RELEASE_SHA: str = ""

# Secrets loaded from environment / secrets manager (never hardcoded)
TELEPHONY_WEBHOOK_SECRET = os.environ["TELEPHONY_WEBHOOK_SECRET"].encode()
RAZORPAY_WEBHOOK_SECRET = os.environ["RAZORPAY_WEBHOOK_SECRET"].encode()
PLATFORM_REV_ACCOUNT_ID = uuid.UUID(os.environ["PLATFORM_REV_ACCOUNT_ID"])
PLATFORM_GST_ACCOUNT_ID = uuid.UUID(os.environ["PLATFORM_GST_ACCOUNT_ID"])
ALLOWED_MEDIA_HOSTS = frozenset({"recordings.exotel.com", "media.provider-allowlist.in"})

TERMINAL_STATES = frozenset({"SETTLED", "FAILED", "CANCELLED", "REJECTED", "TIMED_OUT"})

RENEW_LOCK_LUA = """
if redis.call("GET", KEYS[1]) == ARGV[1] then
    return redis.call("PEXPIRE", KEYS[1], ARGV[2])
else
    return 0
end
"""

RELEASE_LOCK_LUA = """
if redis.call("GET", KEYS[1]) == ARGV[1] then
    return redis.call("DEL", KEYS[1])
else
    return 0
end
"""


@app.on_event("startup")
async def startup():
    global redis, db_pool, LOCK_RENEW_SHA, LOCK_RELEASE_SHA
    redis = Redis.from_url(os.environ["REDIS_URL"], decode_responses=True)
    db_pool = await asyncpg.create_pool(os.environ["DATABASE_URL"], min_size=5, max_size=25)
    LOCK_RENEW_SHA = await redis.script_load(RENEW_LOCK_LUA)
    LOCK_RELEASE_SHA = await redis.script_load(RELEASE_LOCK_LUA)


# ---------------------------------------------------------------------------
# HELPERS: SIGNATURES, INTEGER MATH & DISTRIBUTED LOCKS
# ---------------------------------------------------------------------------
def verify_hmac_sha256(raw_body: bytes, signature_header: str, secret: bytes) -> None:
    if not signature_header:
        raise HTTPException(status_code=401, detail="Missing webhook signature")
    expected = hmac.new(secret, raw_body, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, signature_header.strip()):
        raise HTTPException(status_code=401, detail="Invalid webhook signature")


def compute_settlement_paise(billable_seconds: int, rate_snapshot: dict) -> dict[str, int]:
    """Pure integer arithmetic (paise + basis points). Zero floats."""
    if billable_seconds <= 0:
        return {"gross": 0, "gst": 0, "net": 0, "companion": 0, "platform": 0}

    pulse_sec = int(rate_snapshot["pulse_sec"])
    rate_per_min = int(rate_snapshot["rate_paise_min"])
    gst_bps = int(rate_snapshot["gst_bps"])              # 1800 = 18.00%
    share_bps = int(rate_snapshot["payout_share_bps"])   # 3500 = 35.00%

    billed_pulses = (billable_seconds + pulse_sec - 1) // pulse_sec
    gross = billed_pulses * rate_per_min
    denom = 10000 + gst_bps
    net = (gross * 10000 + (denom // 2)) // denom
    gst = gross - net
    companion = (net * share_bps + 5000) // 10000
    platform = net - companion
    return {"gross": gross, "gst": gst, "net": net, "companion": companion, "platform": platform}


async def acquire_companion_lock(companion_id: str, ttl_ms: int = 90000) -> str | None:
    owner_token = str(uuid.uuid4())
    acquired = await redis.set(f"lock:companion:{companion_id}", owner_token, nx=True, px=ttl_ms)
    return owner_token if acquired else None


async def renew_companion_lock(companion_id: str, owner_token: str, ttl_ms: int = 90000) -> bool:
    return bool(await redis.evalsha(LOCK_RENEW_SHA, 1, f"lock:companion:{companion_id}", owner_token, ttl_ms))


async def release_companion_lock(companion_id: str, owner_token: str) -> bool:
    return bool(await redis.evalsha(LOCK_RELEASE_SHA, 1, f"lock:companion:{companion_id}", owner_token))


# ---------------------------------------------------------------------------
# 1. CALL INITIATION (DB HOLD + RATE SNAPSHOT + EPHEMERAL LOCK)
# ---------------------------------------------------------------------------
class InitiateCallRequest(BaseModel):
    caller_id: uuid.UUID
    companion_id: uuid.UUID
    max_hold_minutes: int = 10


@app.post("/api/v3/calls/initiate")
async def initiate_call(req: InitiateCallRequest, x_request_id: str = Header(default_factory=lambda: str(uuid.uuid4()))):
    owner_token = await acquire_companion_lock(str(req.companion_id), ttl_ms=90000)
    if not owner_token:
        raise HTTPException(status_code=409, detail="Companion is currently busy")

    try:
        async with db_pool.acquire() as conn:
            async with conn.transaction():
                caller = await conn.fetchrow(
                    """
                    SELECT u.account_status, u.age_assurance_status, COALESCE(cp.blocked_ids, '{}') AS blocked_ids
                    FROM users u
                    LEFT JOIN caller_preferences cp ON cp.user_id = u.user_id
                    WHERE u.user_id = $1
                    """,
                    req.caller_id,
                )
                if not caller or caller["account_status"] != "ACTIVE":
                    raise HTTPException(status_code=403, detail="Caller account is not active")
                if caller["age_assurance_status"] not in ("SELF_DECLARED_18_PLUS", "VERIFIED_18_PLUS"):
                    raise HTTPException(status_code=403, detail="18+ age assurance required")
                if req.companion_id in caller["blocked_ids"]:
                    raise HTTPException(status_code=403, detail="Blocked companion")

                comp = await conn.fetchrow(
                    """
                    SELECT c.rate_paise_min, c.payout_share_bps, c.kyc_status, c.training_status, ca.live_status
                    FROM companions c
                    JOIN companion_availability ca ON ca.companion_id = c.companion_id
                    WHERE c.companion_id = $1
                    FOR UPDATE OF ca
                    """,
                    req.companion_id,
                )
                if not comp or comp["kyc_status"] != "VERIFIED" or comp["training_status"] != "CERTIFIED":
                    raise HTTPException(status_code=403, detail="Companion not eligible")
                if comp["live_status"] != "ONLINE":
                    raise HTTPException(status_code=409, detail="Companion is not online")

                wallet = await conn.fetchrow(
                    """
                    SELECT account_id, balance_paise, held_paise
                    FROM wallet_accounts
                    WHERE owner_type = 'CALLER' AND owner_id = $1
                    FOR UPDATE
                    """,
                    req.caller_id,
                )
                if not wallet:
                    raise HTTPException(status_code=402, detail="Wallet not found")

                available_paise = wallet["balance_paise"] - wallet["held_paise"]
                rate_paise = comp["rate_paise_min"]
                if available_paise < rate_paise:
                    raise HTTPException(status_code=402, detail="Insufficient balance for minimum 1 minute")

                max_affordable_mins = available_paise // rate_paise
                hold_mins = min(max_affordable_mins, req.max_hold_minutes)
                hold_paise = hold_mins * rate_paise
                max_allowed_seconds = hold_mins * 60

                rate_snapshot = {
                    "rate_paise_min": rate_paise,
                    "pulse_sec": 60,
                    "gst_bps": 1800,
                    "payout_share_bps": comp["payout_share_bps"],
                }

                call_id = await conn.fetchval(
                    """
                    INSERT INTO call_sessions (
                        caller_id, companion_id, state, rate_snapshot, held_amount_paise
                    ) VALUES ($1, $2, 'CREATED', $3::jsonb, $4)
                    RETURNING call_id
                    """,
                    req.caller_id, req.companion_id, json.dumps(rate_snapshot), hold_paise,
                )

                await conn.execute(
                    "UPDATE wallet_accounts SET held_paise = held_paise + $2, updated_at = NOW() WHERE account_id = $1",
                    wallet["account_id"], hold_paise,
                )
                await conn.execute(
                    "UPDATE companion_availability SET live_status = 'BUSY', updated_at = NOW() WHERE companion_id = $1",
                    req.companion_id,
                )
                await conn.execute(
                    """
                    INSERT INTO audit_events (actor, action, object, reason, request_id)
                    VALUES ($1, 'CALL_INITIATED', $2, 'Caller initiated session', $3)
                    """,
                    str(req.caller_id), f"call:{call_id}", x_request_id,
                )
                await redis.hset(f"call_meta:{call_id}", mapping={
                    "companion_id": str(req.companion_id),
                    "lock_token": owner_token,
                })
                await redis.expire(f"call_meta:{call_id}", 7200)
                await redis.publish(
                    f"companion_events:{req.companion_id}",
                    json.dumps({"event": "INCOMING_CALL", "call_id": str(call_id), "max_seconds": max_allowed_seconds}),
                )

        return {
            "call_id": str(call_id),
            "state": "CREATED",
            "rate_snapshot": rate_snapshot,
            "held_paise": hold_paise,
            "max_allowed_seconds": max_allowed_seconds,
        }
    except Exception:
        await release_companion_lock(str(req.companion_id), owner_token)
        raise


# ---------------------------------------------------------------------------
# 2. TELEPHONY WEBHOOK (SIGNED, IDEMPOTENT, OUT-OF-ORDER SAFE, ACID SETTLEMENT)
# ---------------------------------------------------------------------------
@app.post("/api/v3/webhooks/telephony")
async def telephony_webhook(
    request: Request,
    x_provider_signature: str = Header(default=""),
):
    raw_body = await request.body()
    verify_hmac_sha256(raw_body, x_provider_signature, TELEPHONY_WEBHOOK_SECRET)
    payload = json.loads(raw_body)

    event_id = str(payload["event_id"])
    call_id = uuid.UUID(payload["call_id"])
    provider_call_id = str(payload["provider_call_id"])
    event_type = str(payload["event_type"]).upper()
    billable_seconds = int(payload.get("billable_seconds", 0))
    payload_hash = hashlib.sha256(raw_body).hexdigest()
    final_state = None  # set only when this event settles the call

    async with db_pool.acquire() as conn:
        async with conn.transaction():
            inserted = await conn.fetchval(
                """
                INSERT INTO telephony_events (provider_event_id, provider_call_id, event_type, signature_validated, payload_hash)
                VALUES ($1, $2, $3, TRUE, $4)
                ON CONFLICT (provider_event_id) DO NOTHING
                RETURNING provider_event_id
                """,
                event_id, provider_call_id, event_type, payload_hash,
            )
            if not inserted:
                return {"status": "duplicate_ignored"}

            session = await conn.fetchrow(
                "SELECT * FROM call_sessions WHERE call_id = $1 FOR UPDATE", call_id
            )
            if not session:
                raise HTTPException(status_code=404, detail="Call session not found")

            current_state = session["state"]
            if current_state in TERMINAL_STATES:
                return {"status": "already_terminal", "state": current_state}

            now = datetime.now(timezone.utc)

            if event_type == "RINGING" and current_state == "CREATED":
                await conn.execute(
                    "UPDATE call_sessions SET state = 'RINGING', provider_call_id = $2, updated_at = $3 WHERE call_id = $1",
                    call_id, provider_call_id, now,
                )
                return {"status": "ok", "state": "RINGING"}

            if event_type == "CONNECTED" and current_state in ("CREATED", "RINGING"):
                await conn.execute(
                    "UPDATE call_sessions SET state = 'CONNECTED', provider_call_id = $2, started_at = COALESCE(started_at, $3), updated_at = $3 WHERE call_id = $1",
                    call_id, provider_call_id, now,
                )
                meta = await redis.hgetall(f"call_meta:{call_id}")
                if meta:
                    await renew_companion_lock(meta["companion_id"], meta["lock_token"], ttl_ms=3600000)
                return {"status": "ok", "state": "CONNECTED"}

            if event_type in ("ENDED", "FAILED", "CANCELLED", "REJECTED", "TIMED_OUT"):
                rate_snapshot = (
                    session["rate_snapshot"]
                    if isinstance(session["rate_snapshot"], dict)
                    else json.loads(session["rate_snapshot"])
                )
                effective_seconds = billable_seconds if event_type == "ENDED" else 0
                split = compute_settlement_paise(effective_seconds, rate_snapshot)

                caller_acct = await conn.fetchval(
                    "SELECT account_id FROM wallet_accounts WHERE owner_type = 'CALLER' AND owner_id = $1",
                    session["caller_id"],
                )
                comp_acct = await conn.fetchval(
                    "SELECT account_id FROM wallet_accounts WHERE owner_type = 'COMPANION' AND owner_id = $1",
                    session["companion_id"],
                )
                acct_ids = sorted([caller_acct, comp_acct, PLATFORM_REV_ACCOUNT_ID, PLATFORM_GST_ACCOUNT_ID])
                locked = await conn.fetch(
                    "SELECT account_id, balance_paise, held_paise FROM wallet_accounts WHERE account_id = ANY($1::uuid[]) ORDER BY account_id FOR UPDATE",
                    acct_ids,
                )
                acct_map = {r["account_id"]: r for r in locked}

                caller_row = acct_map[caller_acct]
                actual_gross = min(split["gross"], caller_row["balance_paise"])
                if actual_gross != split["gross"]:
                    denom = 10000 + int(rate_snapshot["gst_bps"])
                    net = (actual_gross * 10000 + (denom // 2)) // denom
                    gst = actual_gross - net
                    comp_pay = (net * int(rate_snapshot["payout_share_bps"]) + 5000) // 10000
                    split = {"gross": actual_gross, "gst": gst, "net": net, "companion": comp_pay, "platform": net - comp_pay}

                await conn.execute(
                    """
                    UPDATE wallet_accounts
                    SET held_paise = GREATEST(0, held_paise - $2),
                        balance_paise = balance_paise - $3,
                        updated_at = NOW()
                    WHERE account_id = $1
                    """,
                    caller_acct, session["held_amount_paise"], split["gross"],
                )

                if split["gross"] > 0:
                    await conn.execute(
                        "UPDATE wallet_accounts SET balance_paise = balance_paise + $2, updated_at = NOW() WHERE account_id = $1",
                        comp_acct, split["companion"],
                    )
                    await conn.execute(
                        "UPDATE wallet_accounts SET balance_paise = balance_paise + $2, updated_at = NOW() WHERE account_id = $1",
                        PLATFORM_REV_ACCOUNT_ID, split["platform"],
                    )
                    await conn.execute(
                        "UPDATE wallet_accounts SET balance_paise = balance_paise + $2, updated_at = NOW() WHERE account_id = $1",
                        PLATFORM_GST_ACCOUNT_ID, split["gst"],
                    )

                    entries = [
                        (caller_acct, "DEBIT", split["gross"], f"call:{call_id}:caller_debit"),
                        (comp_acct, "CREDIT", split["companion"], f"call:{call_id}:companion_credit"),
                        (PLATFORM_REV_ACCOUNT_ID, "CREDIT", split["platform"], f"call:{call_id}:platform_rev"),
                        (PLATFORM_GST_ACCOUNT_ID, "CREDIT", split["gst"], f"call:{call_id}:platform_gst"),
                    ]
                    for acc_id, etype, amt, idem_key in entries:
                        if amt > 0:
                            await conn.execute(
                                """
                                INSERT INTO ledger_entries (account_id, entry_type, amount_paise, reference_type, reference_id, idempotency_key)
                                VALUES ($1, $2, $3, 'CALL_SETTLEMENT', $4, $5)
                                ON CONFLICT (idempotency_key) DO NOTHING
                                """,
                                acc_id, etype, amt, str(call_id), idem_key,
                            )

                final_state = "SETTLED" if event_type == "ENDED" else event_type
                await conn.execute(
                    """
                    UPDATE call_sessions
                    SET state = $2, provider_call_id = COALESCE(provider_call_id, $3),
                        ended_at = $4, billable_seconds = $5, settled_paise = $6, updated_at = $4
                    WHERE call_id = $1
                    """,
                    call_id, final_state, provider_call_id, now, effective_seconds, split["gross"],
                )
                await conn.execute(
                    "UPDATE companion_availability SET live_status = 'ONLINE', updated_at = $2 WHERE companion_id = $1",
                    session["companion_id"], now,
                )
                await conn.execute(
                    """
                    INSERT INTO outbox_events (topic, aggregate_id, payload)
                    VALUES ('NOTIFY_CALLER_RECEIPT', $1, $2::jsonb)
                    """,
                    str(call_id),
                    json.dumps({
                        "caller_id": str(session["caller_id"]),
                        "billable_seconds": effective_seconds,
                        "charged_paise": split["gross"],
                    }),
                )

    if final_state is None:
        # Late or out-of-order event (e.g. RINGING after CONNECTED). It is logged in
        # telephony_events, but must not touch the call or release the companion lock.
        return {"status": "ignored_out_of_order", "event_type": event_type}

    meta = await redis.hgetall(f"call_meta:{call_id}")
    if meta:
        await release_companion_lock(meta["companion_id"], meta["lock_token"])
        await redis.delete(f"call_meta:{call_id}")

    return {"status": "settled", "final_state": final_state, "settled_paise": split["gross"]}


# ---------------------------------------------------------------------------
# 3. PAYMENT WEBHOOK (SIGNED, IDEMPOTENT RECHARGE INTO POSTGRESQL LEDGER)
# ---------------------------------------------------------------------------
@app.post("/api/v3/webhooks/payments")
async def payment_webhook(
    request: Request,
    x_razorpay_signature: str = Header(default=""),
):
    raw_body = await request.body()
    verify_hmac_sha256(raw_body, x_razorpay_signature, RAZORPAY_WEBHOOK_SECRET)
    payload = json.loads(raw_body)

    event_id = str(payload["event_id"])
    payment_id = str(payload["payment_id"])
    user_id = uuid.UUID(payload["user_id"])
    amount_paise = int(payload["amount_paise"])
    status = str(payload["status"]).upper()

    if status != "CAPTURED" or amount_paise <= 0:
        return {"status": "ignored"}

    async with db_pool.acquire() as conn:
        async with conn.transaction():
            inserted = await conn.fetchval(
                """
                INSERT INTO payment_events (provider_event_id, payment_id, user_id, status, amount_paise, signature_validated)
                VALUES ($1, $2, $3, $4, $5, TRUE)
                ON CONFLICT (provider_event_id) DO NOTHING
                RETURNING provider_event_id
                """,
                event_id, payment_id, user_id, status, amount_paise,
            )
            if not inserted:
                return {"status": "duplicate_ignored"}

            acct_id = await conn.fetchval(
                """
                INSERT INTO wallet_accounts (owner_type, owner_id, balance_paise)
                VALUES ('CALLER', $1, 0)
                ON CONFLICT (owner_type, owner_id) DO UPDATE SET updated_at = NOW()
                RETURNING account_id
                """,
                user_id,
            )
            await conn.execute(
                "UPDATE wallet_accounts SET balance_paise = balance_paise + $2, updated_at = NOW() WHERE account_id = $1",
                acct_id, amount_paise,
            )
            await conn.execute(
                """
                INSERT INTO ledger_entries (account_id, entry_type, amount_paise, reference_type, reference_id, idempotency_key)
                VALUES ($1, 'CREDIT', $2, 'PAYMENT_RECHARGE', $3, $4)
                ON CONFLICT (idempotency_key) DO NOTHING
                """,
                acct_id, amount_paise, payment_id, f"pay:{event_id}:caller_credit",
            )

    return {"status": "credited", "amount_paise": amount_paise}


# ---------------------------------------------------------------------------
# 4. SSRF-SAFE MEDIA FETCHER (CONSENT-GATED & ALLOWLISTED)
# ---------------------------------------------------------------------------
async def fetch_provider_media_safely(call_id: uuid.UUID, media_url: str) -> bytes:
    """Enforces V3 Section 9.3: no default recording, explicit consent, allowlisted HTTPS hosts only."""
    async with db_pool.acquire() as conn:
        consented = await conn.fetchval(
            "SELECT recording_consented FROM call_sessions WHERE call_id = $1", call_id
        )
    if not consented:
        raise PermissionError("Recording/media access denied: explicit dual-party consent not recorded")

    parsed = urlparse(media_url)
    if parsed.scheme != "https" or parsed.hostname not in ALLOWED_MEDIA_HOSTS:
        raise ValueError(f"Blocked untrusted media host: {parsed.hostname}")

    async with httpx.AsyncClient(timeout=10.0, follow_redirects=False) as client:
        resp = await client.get(media_url)
        resp.raise_for_status()
        return resp.content
