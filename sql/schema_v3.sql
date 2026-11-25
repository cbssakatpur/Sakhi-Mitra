CREATE EXTENSION IF NOT EXISTS pgcrypto;

-- ---------------------------------------------------------------------------
-- 1. CORE IDENTITY & COMPANION TABLES
-- ---------------------------------------------------------------------------
CREATE TABLE users (
    user_id              UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    phone_token          VARCHAR(128) UNIQUE NOT NULL, -- Salted HMAC/vault token; raw phone stored in PII vault
    age_assurance_status VARCHAR(24) NOT NULL DEFAULT 'UNVERIFIED'
                         CHECK (age_assurance_status IN ('UNVERIFIED', 'SELF_DECLARED_18_PLUS', 'VERIFIED_18_PLUS', 'REJECTED')),
    account_status       VARCHAR(20) NOT NULL DEFAULT 'ACTIVE'
                         CHECK (account_status IN ('ACTIVE', 'SUSPENDED', 'BANNED', 'DELETED')),
    consent_version      VARCHAR(32) NOT NULL,
    created_at           TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE companions (
    companion_id     UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    kyc_status       VARCHAR(20) NOT NULL DEFAULT 'PENDING'
                     CHECK (kyc_status IN ('PENDING', 'VERIFIED', 'REJECTED', 'REVOKED')),
    display_name     VARCHAR(60) NOT NULL,
    gender           VARCHAR(16) NOT NULL CHECK (gender IN ('SAKHI', 'MITRA')),
    languages        TEXT[] NOT NULL,
    dialects         TEXT[] NOT NULL DEFAULT '{}',
    bio              TEXT NOT NULL DEFAULT '',
    rate_paise_min   INT NOT NULL CHECK (rate_paise_min > 0), -- Integer paise per minute
    payout_share_bps INT NOT NULL DEFAULT 3500 CHECK (payout_share_bps BETWEEN 100 AND 9000), -- 3500 = 35.00%
    payout_profile   JSONB NOT NULL DEFAULT '{}'::jsonb,
    training_status  VARCHAR(20) NOT NULL DEFAULT 'PENDING'
                     CHECK (training_status IN ('PENDING', 'CERTIFIED', 'SUSPENDED')),
    created_at       TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE companion_availability (
    companion_id UUID PRIMARY KEY REFERENCES companions(companion_id),
    schedule     JSONB NOT NULL DEFAULT '{}'::jsonb,
    live_status  VARCHAR(20) NOT NULL DEFAULT 'OFFLINE'
                 CHECK (live_status IN ('ONLINE', 'BUSY', 'OFFLINE', 'PAUSED')),
    capacity     SMALLINT NOT NULL DEFAULT 1 CHECK (capacity >= 0),
    updated_at   TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE caller_preferences (
    user_id          UUID PRIMARY KEY REFERENCES users(user_id),
    preferred_gender VARCHAR(16) CHECK (preferred_gender IN ('SAKHI', 'MITRA', 'ANY')),
    languages        TEXT[] NOT NULL DEFAULT '{}',
    interests        TEXT[] NOT NULL DEFAULT '{}',
    blocked_ids      UUID[] NOT NULL DEFAULT '{}',
    favourite_ids    UUID[] NOT NULL DEFAULT '{}',
    updated_at       TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- ---------------------------------------------------------------------------
-- 2. MONEY AUTHORITY: WALLET ACCOUNTS & IMMUTABLE LEDGER
-- ---------------------------------------------------------------------------
CREATE TABLE wallet_accounts (
    account_id    UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    owner_type    VARCHAR(20) NOT NULL CHECK (owner_type IN ('CALLER', 'COMPANION', 'PLATFORM_REV', 'PLATFORM_GST')),
    owner_id      UUID, -- NULL for platform house accounts
    balance_paise BIGINT NOT NULL DEFAULT 0,
    held_paise    BIGINT NOT NULL DEFAULT 0 CHECK (held_paise >= 0),
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT chk_caller_non_negative CHECK (
        owner_type <> 'CALLER' OR (balance_paise >= 0 AND balance_paise >= held_paise)
    ),
    UNIQUE (owner_type, owner_id)
);

CREATE TABLE ledger_entries (
    entry_id        UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    account_id      UUID NOT NULL REFERENCES wallet_accounts(account_id),
    entry_type      VARCHAR(10) NOT NULL CHECK (entry_type IN ('DEBIT', 'CREDIT')),
    amount_paise    BIGINT NOT NULL CHECK (amount_paise > 0),
    reference_type  VARCHAR(32) NOT NULL, -- 'PAYMENT_RECHARGE', 'CALL_SETTLEMENT', 'REFUND', 'COMPANION_PAYOUT'
    reference_id    VARCHAR(128) NOT NULL,
    idempotency_key VARCHAR(160) UNIQUE NOT NULL,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- Enforce append-only immutability on ledger_entries
CREATE OR REPLACE FUNCTION prevent_ledger_mutation() RETURNS TRIGGER AS $$
BEGIN
    RAISE EXCEPTION 'ledger_entries is immutable; post a compensating entry instead';
END;
$$ LANGUAGE plpgsql;

CREATE TRIGGER trg_ledger_no_update_delete
BEFORE UPDATE OR DELETE ON ledger_entries
FOR EACH ROW EXECUTE FUNCTION prevent_ledger_mutation();

-- ---------------------------------------------------------------------------
-- 3. CALL LIFECYCLE & WEBHOOK IDEMPOTENCY
-- ---------------------------------------------------------------------------
CREATE TABLE call_sessions (
    call_id             UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    caller_id           UUID NOT NULL REFERENCES users(user_id),
    companion_id        UUID NOT NULL REFERENCES companions(companion_id),
    provider_call_id    VARCHAR(128) UNIQUE,
    state               VARCHAR(20) NOT NULL DEFAULT 'CREATED'
                        CHECK (state IN (
                            'CREATED', 'RINGING', 'CONNECTED', 'ENDING', 'SETTLED',
                            'FAILED', 'CANCELLED', 'REJECTED', 'TIMED_OUT', 'DISPUTED'
                        )),
    rate_snapshot       JSONB NOT NULL, -- {"rate_paise_min": 1500, "pulse_sec": 60, "gst_bps": 1800, "payout_share_bps": 3500}
    held_amount_paise   BIGINT NOT NULL DEFAULT 0 CHECK (held_amount_paise >= 0),
    recording_consented BOOLEAN NOT NULL DEFAULT FALSE, -- Explicit dual-party consent required; default FALSE
    started_at          TIMESTAMPTZ,
    ended_at            TIMESTAMPTZ,
    billable_seconds    INT NOT NULL DEFAULT 0 CHECK (billable_seconds >= 0),
    settled_paise       BIGINT NOT NULL DEFAULT 0 CHECK (settled_paise >= 0),
    created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- Final DB-level concurrency guarantee: a companion cannot have two active calls simultaneously
CREATE UNIQUE INDEX uq_companion_active_call
ON call_sessions (companion_id)
WHERE state IN ('CREATED', 'RINGING', 'CONNECTED', 'ENDING');

-- Unique provider webhook event logs for strict idempotency
CREATE TABLE telephony_events (
    provider_event_id   VARCHAR(128) PRIMARY KEY,
    provider_call_id    VARCHAR(128) NOT NULL,
    event_type          VARCHAR(32) NOT NULL,
    signature_validated BOOLEAN NOT NULL,
    payload_hash        VARCHAR(64) NOT NULL,
    processed_at        TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE payment_events (
    provider_event_id   VARCHAR(128) PRIMARY KEY,
    payment_id          VARCHAR(128) NOT NULL,
    user_id             UUID NOT NULL REFERENCES users(user_id),
    status              VARCHAR(32) NOT NULL,
    amount_paise        BIGINT NOT NULL CHECK (amount_paise > 0),
    signature_validated BOOLEAN NOT NULL,
    processed_at        TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- ---------------------------------------------------------------------------
-- 4. CONTINUITY, SAFETY, AUDIT & TRANSACTIONAL OUTBOX
-- ---------------------------------------------------------------------------
CREATE TABLE continuity_cards (
    card_id      UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id      UUID NOT NULL REFERENCES users(user_id),
    companion_id UUID NOT NULL REFERENCES companions(companion_id),
    content      JSONB NOT NULL DEFAULT '{}'::jsonb, -- User-visible & editable preferences/recap
    consent      BOOLEAN NOT NULL DEFAULT FALSE,
    expires_at   TIMESTAMPTZ NOT NULL,
    deleted_at   TIMESTAMPTZ,
    access_log   JSONB NOT NULL DEFAULT '[]'::jsonb, -- [{"actor_id": "...", "action": "READ", "at": "..."}]
    updated_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (user_id, companion_id)
);

CREATE TABLE safety_cases (
    case_id        UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    call_id        UUID REFERENCES call_sessions(call_id),
    reporter_id    UUID NOT NULL,
    reported_party UUID NOT NULL,
    category       VARCHAR(40) NOT NULL, -- 'HARASSMENT', 'SEXUAL_SOLICITATION', 'CRISIS_DISCLOSURE', 'OFF_PLATFORM_REQUEST'
    severity       VARCHAR(16) NOT NULL CHECK (severity IN ('LOW', 'MEDIUM', 'HIGH', 'CRITICAL')),
    status         VARCHAR(24) NOT NULL DEFAULT 'OPEN'
                   CHECK (status IN ('OPEN', 'TRIAGED', 'IN_REVIEW', 'RESOLVED', 'ESCALATED')),
    owner_id       UUID,
    resolution     TEXT,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at     TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE audit_events (
    audit_id   UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    actor      VARCHAR(128) NOT NULL,
    action     VARCHAR(64) NOT NULL,
    object     VARCHAR(128) NOT NULL,
    reason     TEXT,
    request_id VARCHAR(64) NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE outbox_events (
    outbox_id     UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    topic         VARCHAR(64) NOT NULL, -- 'NOTIFY_CALLER_RECEIPT', 'COMPANION_PAYOUT_SYNC', 'SAFETY_ALERT', 'RECONCILIATION_ALERT'
    aggregate_id  VARCHAR(128) NOT NULL,
    payload       JSONB NOT NULL,
    status        VARCHAR(20) NOT NULL DEFAULT 'PENDING' CHECK (status IN ('PENDING', 'DISPATCHED', 'FAILED')),
    retry_count   INT NOT NULL DEFAULT 0,
    available_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX idx_outbox_pending ON outbox_events (available_at) WHERE status = 'PENDING';
