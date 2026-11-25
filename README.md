# Sakhi / Mitra V3 — Core Platform Backend

Reference implementation for the **Sakhi / Mitra V3** Pan-India Human Companionship Marketplace, engineered strictly around V3 Section 9.1–9.3 reliability, money-authority, concurrency, and security rules.

## Repository Structure

```text
sakhi-mitra-v3/
├── sql/
│   ├── schema_v3.sql            # Core 10 V3 entities + wallet_accounts, telephony_events, outbox_events
│   └── migration_v3_ops.sql     # Multi-worker outbox leasing + daily CDR reconciliation tables
├── redis/
│   └── locks.lua                # Owner-token lease renewal & compare-and-delete release scripts
├── app/
│   └── main_v3.py               # FastAPI call orchestration, ACID settlement, webhooks, SSRF-safe media
├── workers/
│   └── outbox_worker.py         # Horizontal-safe transactional outbox dispatcher (FOR UPDATE SKIP LOCKED)
├── jobs/
│   └── reconcile_cdr.py         # Daily IST provider CDR reconciliation & variance alerting job
├── requirements.txt
├── .env.example
└── .gitignore
```

## V3 Section 9.3 Engineering Guarantees

- **PostgreSQL Money Authority:** `wallet_accounts` (`balance_paise`, `held_paise`) and append-only `ledger_entries` handle all funds inside ACID transactions. Redis never stores wallet balances.
- **Zero Floating-Point Money:** All pricing, GST (1800 bps), and companion revenue-share (3500 bps) math uses integer paise and integer basis points.
- **Strict Webhook Idempotency & Out-of-Order Safety:** HMAC-SHA256 signature validation, unique `provider_event_id` gates (`telephony_events`, `payment_events`), deterministic `idempotency_key` ledger postings, and non-regressing terminal call states.
- **Distributed Lock Hygiene:** Redis companion locks use UUID owner tokens, lease renewal, and Lua compare-and-delete release, backed by PostgreSQL partial unique index `uq_companion_active_call`.
- **Transactional Outbox & Daily CDR Reconciliation:** Notifications and payout triggers commit atomically with settlement; `reconcile_cdr.py` audits carrier CDRs against `call_sessions` and `ledger_entries` daily.
- **SSRF & Privacy Guardrails:** Recording defaults to `FALSE`; external media fetch requires dual-party consent, HTTPS, allowlisted provider hosts, and disabled redirects.

## Quick Local Setup

```bash
# 1. Create virtualenv & install dependencies
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

# 2. Configure environment
cp .env.example .env

# 3. Apply PostgreSQL schemas
psql "$DATABASE_URL" -f sql/schema_v3.sql
psql "$DATABASE_URL" -f sql/migration_v3_ops.sql

# 4. Run API & Outbox Worker
uvicorn app.main_v3:app --reload --port 8000
python workers/outbox_worker.py

# 5. Run Daily CDR Reconciliation
python jobs/reconcile_cdr.py /path/to/provider_cdr.csv 2026-11-24
```

## Push to GitHub (`cbssakapur/sakhi-mitra-v3`)

```bash
git init -b main
git add .
git commit -m "Initial Sakhi/Mitra V3 backend, schemas, locks, outbox worker & CDR reconciliation"
gh repo create cbssakapur/sakhi-mitra-v3 --private --source=. --remote=origin --push
```
