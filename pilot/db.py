"""SQLite storage for the concierge pilot (Blueprint V3, Phases 0-1).

The pilot runs on one small server, so SQLite keeps operations simple.
Money is stored as integer paise. Nothing here moves money: payments are
taken through gateway payment links and recorded by an operator.
"""
import hashlib
import hmac
import os
import secrets
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

SCHEMA = """
CREATE TABLE IF NOT EXISTS companions (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    display_name    TEXT NOT NULL,
    service         TEXT NOT NULL CHECK (service IN ('SAKHI', 'MITRA')),
    languages       TEXT NOT NULL,              -- comma separated
    bio             TEXT NOT NULL DEFAULT '',
    interests       TEXT NOT NULL DEFAULT '',
    availability    TEXT NOT NULL DEFAULT '',   -- human-readable windows
    rate_paise_min  INTEGER NOT NULL CHECK (rate_paise_min > 0),
    payout_share_bps INTEGER NOT NULL DEFAULT 3500 CHECK (payout_share_bps BETWEEN 0 AND 9000),
    kyc_verified    INTEGER NOT NULL DEFAULT 0,
    active          INTEGER NOT NULL DEFAULT 0,
    created_at      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS bookings (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    token           TEXT UNIQUE NOT NULL,       -- unguessable public reference
    ref             TEXT UNIQUE NOT NULL,       -- short human reference
    customer_name   TEXT NOT NULL,
    phone           TEXT NOT NULL,              -- ops contact only; never shown publicly
    phone_hash      TEXT NOT NULL,              -- stable customer key for repeat analytics
    service_pref    TEXT NOT NULL CHECK (service_pref IN ('SAKHI', 'MITRA', 'ANY')),
    companion_id    INTEGER REFERENCES companions(id),
    requested_companion_id INTEGER REFERENCES companions(id),
    language        TEXT NOT NULL,
    preferred_date  TEXT NOT NULL,
    preferred_window TEXT NOT NULL,
    duration_min    INTEGER NOT NULL CHECK (duration_min IN (15, 30, 45)),
    conversation_hint TEXT NOT NULL DEFAULT '',
    rate_paise_min  INTEGER NOT NULL,           -- price snapshot shown to the customer
    status          TEXT NOT NULL DEFAULT 'REQUESTED',
    payment_link    TEXT NOT NULL DEFAULT '',
    paid_paise      INTEGER NOT NULL DEFAULT 0 CHECK (paid_paise >= 0),
    refunded_paise  INTEGER NOT NULL DEFAULT 0 CHECK (refunded_paise >= 0),
    billed_minutes  INTEGER NOT NULL DEFAULT 0 CHECK (billed_minutes >= 0),
    source          TEXT NOT NULL DEFAULT '',   -- acquisition channel (utm_source)
    consent_version TEXT NOT NULL,
    ops_notes       TEXT NOT NULL DEFAULT '',
    created_at      TEXT NOT NULL,
    paid_at         TEXT,
    completed_at    TEXT,
    updated_at      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_bookings_phone ON bookings(phone_hash);
CREATE INDEX IF NOT EXISTS idx_bookings_status ON bookings(status);

CREATE TABLE IF NOT EXISTS feedback (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    booking_id      INTEGER UNIQUE NOT NULL REFERENCES bookings(id),
    rating          INTEGER NOT NULL CHECK (rating BETWEEN 1 AND 5),
    felt_heard      TEXT NOT NULL CHECK (felt_heard IN ('YES', 'SOMEWHAT', 'NO')),
    same_again      TEXT NOT NULL CHECK (same_again IN ('YES', 'MAYBE', 'NO')),
    would_pay_again TEXT NOT NULL CHECK (would_pay_again IN ('YES', 'MAYBE', 'NO')),
    comment         TEXT NOT NULL DEFAULT '',
    created_at      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS applications (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    name            TEXT NOT NULL,
    phone           TEXT NOT NULL,
    city            TEXT NOT NULL,
    service         TEXT NOT NULL CHECK (service IN ('SAKHI', 'MITRA')),
    languages       TEXT NOT NULL,
    hours_per_week  INTEGER NOT NULL,
    why             TEXT NOT NULL,
    status          TEXT NOT NULL DEFAULT 'NEW',
    created_at      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS safety_reports (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    booking_ref     TEXT NOT NULL DEFAULT '',
    reporter_role   TEXT NOT NULL CHECK (reporter_role IN ('CUSTOMER', 'COMPANION', 'OTHER')),
    category        TEXT NOT NULL,
    details         TEXT NOT NULL,
    contact         TEXT NOT NULL DEFAULT '',
    status          TEXT NOT NULL DEFAULT 'OPEN',
    created_at      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS audit_events (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    actor           TEXT NOT NULL,
    action          TEXT NOT NULL,
    object          TEXT NOT NULL,
    detail          TEXT NOT NULL DEFAULT '',
    created_at      TEXT NOT NULL
);
"""

STATUSES = (
    "REQUESTED", "CONFIRMED", "PAYMENT_SENT", "PAID",
    "COMPLETED", "NO_SHOW", "CANCELLED", "REFUNDED",
)
PAID_STATUSES = ("PAID", "COMPLETED", "NO_SHOW")


def now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def db_path() -> str:
    return os.environ.get("PILOT_DB_PATH", "pilot.sqlite3")


@contextmanager
def connect():
    conn = sqlite3.connect(db_path())
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db() -> None:
    with connect() as conn:
        conn.executescript(SCHEMA)


def purge_conversation_notes(days: int = 90) -> int:
    """Privacy notice promise: delete free-text conversation notes 90 days after the booking."""
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).replace(microsecond=0).isoformat()
    with connect() as conn:
        cur = conn.execute(
            "UPDATE bookings SET conversation_hint = '' WHERE conversation_hint != '' "
            "AND COALESCE(completed_at, created_at) < ?",
            (cutoff,),
        )
        return cur.rowcount


def phone_hash(phone: str) -> str:
    """Keyed hash so repeat customers can be counted without exposing numbers."""
    key = os.environ.get("PILOT_SECRET", "dev-only-secret").encode()
    digits = "".join(ch for ch in phone if ch.isdigit())[-10:]
    return hmac.new(key, digits.encode(), hashlib.sha256).hexdigest()


def new_token() -> str:
    return secrets.token_urlsafe(18)


def new_ref() -> str:
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    return "SM-" + "".join(secrets.choice(alphabet) for _ in range(6))


def audit(conn, actor: str, action: str, obj: str, detail: str = "") -> None:
    conn.execute(
        "INSERT INTO audit_events (actor, action, object, detail, created_at) VALUES (?, ?, ?, ?, ?)",
        (actor, action, obj, detail[:500], now_iso()),
    )
