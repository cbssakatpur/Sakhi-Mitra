-- 1. Extend outbox_events for multi-worker leasing and error diagnostics
ALTER TABLE outbox_events
    DROP CONSTRAINT outbox_events_status_check,
    ADD CONSTRAINT outbox_events_status_check
        CHECK (status IN ('PENDING', 'PROCESSING', 'DISPATCHED', 'FAILED')),
    ADD COLUMN IF NOT EXISTS locked_at  TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS last_error TEXT;

CREATE INDEX IF NOT EXISTS idx_outbox_stale_processing
    ON outbox_events (locked_at) WHERE status = 'PROCESSING';

-- 2. Daily CDR Reconciliation Runs & Variance Log
CREATE TABLE IF NOT EXISTS reconciliation_runs (
    run_id                 UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    run_date_ist           DATE UNIQUE NOT NULL,
    provider_cdr_count     INT NOT NULL,
    platform_session_count INT NOT NULL,
    variance_count         INT NOT NULL,
    total_variance_paise   BIGINT NOT NULL DEFAULT 0,
    status                 VARCHAR(20) NOT NULL CHECK (status IN ('CLEAN', 'VARIANCE_FOUND')),
    completed_at           TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS reconciliation_variances (
    variance_id          UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    run_id               UUID NOT NULL REFERENCES reconciliation_runs(run_id),
    call_id              UUID,
    provider_call_id     VARCHAR(128),
    variance_type        VARCHAR(40) NOT NULL,
    expected_paise       BIGINT NOT NULL DEFAULT 0,
    actual_paise         BIGINT NOT NULL DEFAULT 0,
    delta_paise          BIGINT NOT NULL DEFAULT 0,
    details              JSONB NOT NULL DEFAULT '{}'::jsonb,
    resolution_status    VARCHAR(20) NOT NULL DEFAULT 'OPEN'
                         CHECK (resolution_status IN ('OPEN', 'INVESTIGATING', 'RESOLVED')),
    created_at           TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_recon_open_variances
    ON reconciliation_variances (resolution_status) WHERE resolution_status = 'OPEN';
