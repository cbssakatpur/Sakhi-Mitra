# Sakhi/Mitra concierge pilot

The website and operator console for **Blueprint V3 Phases 0–1**: real paid calls with about 10–30 hand-picked companions, manual matching, gateway payment links, and the metrics that decide whether to build the full marketplace.

The Phase 2 core platform (`app/main_v3.py`: wallets, automated call orchestration, CDR reconciliation) is kept for later and isn't needed to run the pilot.

## Why a concierge pilot first

The viability review (28 Nov 2026) found that per-minute contribution survives a 20% cost stress (₹4.38 → ₹2.72/min at ₹15/min with masked calling), but **lifetime value vs acquisition cost is unproven**. At ₹450 CAC, each paying customer needs about **207 paid minutes a year** (about 14 calls of 15 minutes) for LTV ≥ 1.25 × CAC. The pilot measures exactly that, cheaply, before money goes into the full app.

## What's included

**Public site**
- Home, companion directory with Sakhi/Mitra and language filters, companion profiles with the price shown up front
- Booking request: companion or "match me", language, date, time window, 15/30/45 min, 18+ and terms consent (versioned)
- Private booking status page per booking (unguessable link) showing progress, the payment link, then feedback
- Post-call feedback: rating, felt heard, same companion again, would pay again
- Companion application form, safety report form, terms, privacy, safety rules, how it works
- Emergency and Tele-MANAS note on every page; honeypot spam protection; strict security headers

**Operator console** (`/admin`, HTTP Basic auth + CSRF tokens)
- Bookings pipeline: Requested → Confirmed → Payment sent → Paid → Completed (plus No-show, Cancelled, Refunded)
- Guard rails: no "paid" without an amount, no "completed" without billed minutes, billed minutes can't cost more than was paid, payment links only from approved hosts (`rzp.io`, `razorpay.me`, `pages.razorpay.com`)
- Customer history on each booking (repeat customers recognised by a keyed phone hash)
- Companion management (a companion can go live only after KYC), applications pipeline, safety report queue
- **Metrics and go/no-go gate**: paid conversion, 7- and 30-day repeat, same-companion rate, annualised minutes per payer, contribution per minute (base and +20% stressed), conversion by `utm_source`, adjustable CAC, price, payout and telephony cost. The gate never says GO with fewer than 50 payers in the 30-day cohort.
- CSV export without phone numbers; audit log of every operator change
- Conversation notes are deleted automatically 90 days after a booking, as the privacy notice promises

## Run it

```bash
pip install -r requirements.txt
cp .env.example .env            # set PILOT_SECRET, ADMIN_USER, ADMIN_PASSWORD (12+ chars), SUPPORT_EMAIL
export $(grep -v '^#' .env | xargs)
uvicorn pilot.app:app --port 8000
```

Preview with fictional companions (never in production):

```bash
PILOT_DB_PATH=demo.sqlite3 python -m pilot.seed_demo
PILOT_DB_PATH=demo.sqlite3 uvicorn pilot.app:app --port 8000
```

Tests: `pytest -q`

## Deploy on Render

`render.yaml` at the repo root sets everything up: a Starter web service in Singapore, a 1 GB persistent disk for the SQLite database, health checks and an auto-generated `PILOT_SECRET`.

1. Merge the pilot PR into `main`.
2. In Render: **New → Blueprint**, connect GitHub and pick `cbssakatpur/Sakhi-Mitra`.
3. When prompted, set `ADMIN_PASSWORD` (12+ characters) and `SUPPORT_EMAIL`, then **Apply**.
4. After the first deploy, open `https://<service>.onrender.com/healthz` (should say `ok`), then `/admin`.
5. Custom domain: **Settings → Custom Domains** in the service, add the domain and create the DNS record Render shows. HTTPS is automatic.

Cost: the Starter instance plus the disk is roughly US$7–8 a month. Don't use the free plan: its filesystem is wiped on every restart, so bookings would be lost. Render snapshots the disk daily; also download `/admin/export.csv` weekly.

## Running the pilot day to day

1. **Recruit**: share `/join`, interview, verify ID and bank details, train, then add the companion in `/admin/companions` and tick KYC + Live.
2. **New request**: confirm a companion with the customer by SMS/WhatsApp, create a Razorpay Payment Link for duration × rate, paste it into the booking and set **Payment sent**. The customer sees a Pay button on their status page.
3. **Paid**: record the amount and set **Paid**. Schedule the call through your masked-calling provider (keep recording **off**).
4. **After the call**: enter billed minutes from the provider's call record, refund any unused amount, set **Completed** and send the customer their feedback link.
5. **Weekly**: review `/admin/metrics` and `/admin/reports`. Tag every campaign link, e.g. `/book?utm_source=instagram_reel_1`.

## Before taking real money

- Have an Indian advocate review the terms, privacy notice and companion agreement; have a CA confirm GST treatment (GST on advance payments, and whether you act as principal or agent).
- Confirm your payment gateway account is approved for this business category in writing. Some gateways list "companionship" services as prohibited, so describe the service accurately and get approval before launch.
- Turn recording off at the calling provider, and give companions a masked number they call from.
- Deploy behind HTTPS (e.g. Render, Railway or a small VPS with Caddy). Back up the SQLite file daily.
