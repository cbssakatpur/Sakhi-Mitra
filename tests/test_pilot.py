import os
import re
import sqlite3
from datetime import date, datetime, timedelta, timezone

import pytest

os.environ.setdefault("PILOT_SECRET", "test-secret")
os.environ["ADMIN_USER"] = "ops"
os.environ["ADMIN_PASSWORD"] = "correct-horse-battery"

from fastapi.testclient import TestClient  # noqa: E402

from pilot import app as pilot_app, db, economics, metrics  # noqa: E402

AUTH = ("ops", "correct-horse-battery")


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("PILOT_DB_PATH", str(tmp_path / "test.sqlite3"))
    with TestClient(pilot_app.app) as c:
        yield c


def csrf():
    return pilot_app.csrf_token("ops")


def add_companion(client, name="Meera", service="SAKHI", kyc=True, active=True, rate="15"):
    data = {"csrf": csrf(), "display_name": name, "service": service, "languages": ["Tamil", "English"],
            "rate_rupees": rate, "payout_share_pct": "35", "interests": "music", "availability": "evenings"}
    if kyc:
        data["kyc_verified"] = "yes"
    if active:
        data["active"] = "yes"
    return client.post("/admin/companions", data=data, auth=AUTH, follow_redirects=False)


def booking_form(**over):
    form = {"customer_name": "Kavya", "phone": "98765 43210", "service_pref": "ANY", "companion_id": "",
            "language": "Tamil", "preferred_date": (date.today() + timedelta(days=1)).isoformat(),
            "preferred_window": pilot_app.WINDOWS[2], "duration_min": "15", "age_confirm": "yes",
            "terms_accept": "yes", "source": "instagram"}
    form.update(over)
    return form


def make_booking(client, **over):
    r = client.post("/book", data=booking_form(**over), follow_redirects=False)
    assert r.status_code == 303, r.text
    token = r.headers["location"].rsplit("/", 1)[-1]
    with db.connect() as conn:
        return conn.execute("SELECT * FROM bookings WHERE token = ?", (token,)).fetchone()


def admin_update(client, bid, **fields):
    data = {"csrf": csrf(), "status": "REQUESTED", "companion_id": "", "payment_link": "",
            "paid_rupees": "", "refunded_rupees": "", "billed_minutes": "0", "ops_notes": ""}
    data.update(fields)
    return client.post(f"/admin/bookings/{bid}", data=data, auth=AUTH, follow_redirects=False)


# --- Public site ---------------------------------------------------------

def test_public_pages_render(client):
    for path in ["/", "/companions", "/book", "/join", "/report", "/terms", "/privacy", "/safety", "/how-it-works"]:
        r = client.get(path)
        assert r.status_code == 200, path
        assert "112" in r.text  # emergency note on every page
    assert client.get("/nope").status_code == 404
    assert client.get("/healthz").text == "ok"


def test_security_headers(client):
    r = client.get("/")
    assert r.headers["X-Frame-Options"] == "DENY"
    assert "default-src 'self'" in r.headers["Content-Security-Policy"]


def test_only_verified_active_companions_are_public(client):
    add_companion(client, "Meera")
    add_companion(client, "Hidden", kyc=True, active=False)
    r = client.get("/companions")
    assert "Meera" in r.text and "Hidden" not in r.text
    r = add_companion(client, "NoKyc", kyc=False, active=True)
    assert "KYC" in r.headers["location"] or "only%20go%20live" in r.headers["location"]


def test_booking_validation(client):
    r = client.post("/book", data=booking_form(age_confirm="", phone="12345"))
    assert r.status_code == 422
    assert "18 or over" in r.text and "valid 10-digit" in r.text
    past = (date.today() - timedelta(days=1)).isoformat()
    assert client.post("/book", data=booking_form(preferred_date=past)).status_code == 422


def test_honeypot_creates_nothing(client):
    client.post("/book", data=booking_form(website="spam.example"), follow_redirects=False)
    with db.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM bookings").fetchone()[0] == 0


def test_booking_status_page_hides_phone(client):
    b = make_booking(client)
    r = client.get(f"/b/{b['token']}")
    assert b["ref"] in r.text
    assert "9876543210" not in r.text and "98765" not in r.text
    assert b["phone"] == "9876543210"
    assert b["consent_version"] == pilot_app.CONSENT_VERSION
    assert client.get("/b/not-a-token").status_code == 404


def test_requested_companion_price_snapshot(client):
    add_companion(client, "Meera", rate="20")
    with db.connect() as conn:
        cid = conn.execute("SELECT id FROM companions").fetchone()[0]
    b = make_booking(client, companion_id=str(cid))
    assert b["rate_paise_min"] == 2000 and b["companion_id"] == cid and b["service_pref"] == "SAKHI"


# --- Operator console --------------------------------------------------

def test_admin_auth(client, monkeypatch):
    assert client.get("/admin").status_code == 401
    assert client.get("/admin", auth=("ops", "wrong-password-x")).status_code == 401
    assert client.get("/admin", auth=AUTH).status_code == 200
    monkeypatch.setenv("ADMIN_PASSWORD", "short")
    assert client.get("/admin", auth=("ops", "short")).status_code == 503


def test_admin_csrf_required(client):
    b = make_booking(client)
    r = client.post(f"/admin/bookings/{b['id']}", data={"csrf": "bad", "status": "CANCELLED"}, auth=AUTH)
    assert r.status_code == 403


def test_admin_escapes_user_input(client):
    b = make_booking(client, customer_name="<script>alert(1)</script>")
    r = client.get(f"/admin/bookings/{b['id']}", auth=AUTH)
    assert "<script>alert(1)</script>" not in r.text
    assert "&lt;script&gt;" in r.text


def test_booking_lifecycle_rules(client):
    add_companion(client)
    with db.connect() as conn:
        cid = str(conn.execute("SELECT id FROM companions").fetchone()[0])
    b = make_booking(client)
    bid = b["id"]

    def err(r):
        return r.headers["location"].split("error=")[-1] if "error=" in r.headers["location"] else ""

    assert "Assign" in err(admin_update(client, bid, status="CONFIRMED"))
    assert "approved" in err(admin_update(client, bid, status="PAYMENT_SENT", companion_id=cid,
                                          payment_link="https://evil.example/pay"))
    assert not err(admin_update(client, bid, status="PAYMENT_SENT", companion_id=cid,
                                payment_link="https://rzp.io/l/abc123"))
    assert "amount%20paid" in err(admin_update(client, bid, status="PAID", companion_id=cid))
    assert not err(admin_update(client, bid, status="PAID", companion_id=cid, paid_rupees="225",
                                payment_link="https://rzp.io/l/abc123"))
    assert "billed%20minutes" in err(admin_update(client, bid, status="COMPLETED", companion_id=cid,
                                                  paid_rupees="225"))
    assert "cost%20more" in err(admin_update(client, bid, status="COMPLETED", companion_id=cid,
                                             paid_rupees="225", billed_minutes="16"))
    assert "exceed" in err(admin_update(client, bid, status="COMPLETED", companion_id=cid,
                                        paid_rupees="225", refunded_rupees="300", billed_minutes="12"))
    assert not err(admin_update(client, bid, status="COMPLETED", companion_id=cid, paid_rupees="225",
                                refunded_rupees="45", billed_minutes="12"))
    with db.connect() as conn:
        row = conn.execute("SELECT * FROM bookings WHERE id = ?", (bid,)).fetchone()
        assert (row["paid_paise"], row["refunded_paise"], row["billed_minutes"]) == (22500, 4500, 12)
        assert row["paid_at"] and row["completed_at"]
        assert conn.execute("SELECT COUNT(*) FROM audit_events WHERE action = 'BOOKING_UPDATED'").fetchone()[0] >= 3


def test_payment_link_shown_only_when_sent(client):
    add_companion(client)
    with db.connect() as conn:
        cid = str(conn.execute("SELECT id FROM companions").fetchone()[0])
    b = make_booking(client)
    admin_update(client, b["id"], status="PAYMENT_SENT", companion_id=cid, payment_link="https://rzp.io/l/x1")
    assert "https://rzp.io/l/x1" in client.get(f"/b/{b['token']}").text


def test_feedback_only_after_completion_and_once(client):
    add_companion(client)
    with db.connect() as conn:
        cid = str(conn.execute("SELECT id FROM companions").fetchone()[0])
    b = make_booking(client)
    fb = {"rating": "5", "felt_heard": "YES", "same_again": "YES", "would_pay_again": "YES"}
    assert client.post(f"/f/{b['token']}", data=fb).status_code == 422
    admin_update(client, b["id"], status="COMPLETED", companion_id=cid, paid_rupees="225", billed_minutes="15")
    assert client.post(f"/f/{b['token']}", data=fb, follow_redirects=False).status_code == 303
    assert client.post(f"/f/{b['token']}", data=fb).status_code == 422


def test_join_and_report(client):
    r = client.post("/join", data={"name": "Asha", "phone": "9123456780", "city": "Madurai", "service": "SAKHI",
                                   "languages": ["Tamil"], "hours_per_week": "10",
                                   "why": "I have volunteered on a helpline and enjoy listening to people.",
                                   "age_confirm": "yes"})
    assert "received your application" in r.text
    r = client.post("/report", data={"reporter_role": "COMPANION", "category": pilot_app.REPORT_CATEGORIES[0],
                                     "details": "Caller was abusive and asked for my number."})
    assert "reviews every report" in r.text
    assert "1 open safety report" in client.get("/admin", auth=AUTH).text


def test_conversation_notes_purged_after_90_days(client):
    b = make_booking(client, conversation_hint="talk about cricket")
    old = (datetime.now(timezone.utc) - timedelta(days=91)).isoformat()
    with db.connect() as conn:
        conn.execute("UPDATE bookings SET created_at = ? WHERE id = ?", (old, b["id"]))
    assert db.purge_conversation_notes() == 1
    with db.connect() as conn:
        assert conn.execute("SELECT conversation_hint FROM bookings WHERE id = ?", (b["id"],)).fetchone()[0] == ""


def test_export_csv_has_no_phone_numbers(client):
    make_booking(client)
    r = client.get("/admin/export.csv", auth=AUTH)
    assert r.status_code == 200 and "9876543210" not in r.text and "ref,created_at" in r.text


# --- Economics and metrics ----------------------------------------------

def test_unit_economics_match_viability_review():
    assert economics.net_of_gst(1500) == 1271
    assert economics.contribution_paise_min(1500, 3500) == 438
    assert economics.contribution_paise_min(1500, 3500, cost_stress_bps=2000) == 272
    voip = economics.CostAssumptions(telephony_paise_min=25)
    assert economics.contribution_paise_min(1500, 3500, voip) == 563
    # ₹450 CAC at stressed ₹2.72/min needs ~207 minutes a year for 1.25x payback
    assert economics.minutes_needed_per_payer(45000, 272) == 207
    assert economics.minutes_needed_per_payer(45000, 0) is None


def test_gate_verdict():
    g = economics.gate(rate_paise_min=1500, payout_share_bps=3500, cac_paise=45000,
                       paid_minutes_per_payer_annualised=60, repeat_30d_rate=0.3, same_companion_rate=0.5)
    assert g["verdict"] == "NOT YET" and not g["checks"]["ltv_beats_cac_with_margin"]
    g = economics.gate(rate_paise_min=1500, payout_share_bps=3500, cac_paise=45000,
                       paid_minutes_per_payer_annualised=250, repeat_30d_rate=0.3, same_companion_rate=0.5,
                       cohort_payers=12)
    assert g["verdict"] == "NOT YET" and not g["checks"]["cohort_at_least_50_payers"]
    g = economics.gate(rate_paise_min=1500, payout_share_bps=3500, cac_paise=45000,
                       paid_minutes_per_payer_annualised=250, repeat_30d_rate=0.3, same_companion_rate=0.5,
                       cohort_payers=60)
    assert g["verdict"] == "GO"


def test_repeat_and_same_companion_metrics(client):
    add_companion(client, "Meera")
    add_companion(client, "Ravi", service="MITRA")
    with db.connect() as conn:
        ids = [str(r[0]) for r in conn.execute("SELECT id FROM companions ORDER BY id")]
    now = datetime.now(timezone.utc)

    def paid_call(phone, cid, days_ago, minutes=15):
        b = make_booking(client, phone=phone)
        admin_update(client, b["id"], status="COMPLETED", companion_id=cid, paid_rupees="225",
                     billed_minutes=str(minutes))
        ts = (now - timedelta(days=days_ago)).isoformat()
        with db.connect() as conn:
            conn.execute("UPDATE bookings SET paid_at = ?, created_at = ? WHERE id = ?", (ts, ts, b["id"]))

    paid_call("9000000001", ids[0], 40)   # customer A: repeats with same companion within 30 days
    paid_call("9000000001", ids[0], 30)
    paid_call("9000000002", ids[0], 35)   # customer B: repeats with a different companion after 30 days
    paid_call("9000000002", ids[1], 2)
    paid_call("9000000003", ids[1], 3)    # customer C: too new for the 30-day cohort
    make_booking(client, phone="9000000004")  # unpaid request

    with db.connect() as conn:
        m = metrics.compute(conn, now)
    assert m["requests"] == 6 and m["paid_bookings"] == 5 and m["payers"] == 3
    assert m["repeat_30d_eligible"] == 2 and m["repeat_30d"] == 0.5
    assert m["repeat_bookings"] == 2 and m["same_companion_rate"] == 0.5
    assert m["billed_minutes"] == 75
    assert m["channels"]["instagram"] == [6, 5]
    r = client.get("/admin/metrics", auth=AUTH)
    # Every other check passes, but 2 cohort payers is far too few to call it.
    assert r.status_code == 200 and "Gate: NOT YET" in r.text and "30-day cohort: 2" in r.text
