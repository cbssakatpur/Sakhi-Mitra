"""Sakhi/Mitra concierge pilot: public website + operator console.

Scope follows Blueprint V3 Phases 0-1: real paid calls, manual matching
and scheduling, gateway payment links, and the metrics the go/no-go gate
needs. The V3 core platform (app/main_v3.py) takes over in Phase 2.
"""
import csv
import hmac
import hashlib
import io
import os
import re
import secrets
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote, urlparse

from fastapi import Depends, FastAPI, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from . import db, economics, metrics

BASE = Path(__file__).parent
CONSENT_VERSION = "2026-11-v1"
DEFAULT_LANGUAGES = ["English", "Hindi", "Tamil", "Telugu", "Kannada", "Malayalam",
                     "Bengali", "Marathi", "Gujarati", "Punjabi", "Odia"]
WINDOWS = ["Morning (8-12)", "Afternoon (12-4)", "Evening (4-8)", "Night (8-11)"]
PHONE_RE = re.compile(r"^(?:\+?91)?[6-9]\d{9}$")
REPORT_CATEGORIES = ["Harassment or abuse", "Sexual or inappropriate request",
                     "Asked to move off the platform", "Billing problem",
                     "Someone may be at risk", "Other"]

app = FastAPI(title="Sakhi/Mitra Pilot", docs_url=None, redoc_url=None, openapi_url=None)
app.mount("/static", StaticFiles(directory=BASE / "static"), name="static")
templates = Jinja2Templates(directory=BASE / "templates")
templates.env.globals.update(brand="Sakhi/Mitra", support_email=os.environ.get("SUPPORT_EMAIL", "support@example.in"))
security = HTTPBasic()


def rupees(paise: int | None) -> str:
    if paise is None:
        return "—"
    return f"₹{paise // 100:,}" + (f".{paise % 100:02d}" if paise % 100 else "")


def pct(x: float | None) -> str:
    return "—" if x is None else f"{x * 100:.0f}%"


templates.env.filters.update(rupees=rupees, pct=pct)


@app.on_event("startup")
def _startup() -> None:
    db.init_db()
    db.purge_conversation_notes()


@app.middleware("http")
async def security_headers(request: Request, call_next):
    resp = await call_next(request)
    resp.headers["X-Frame-Options"] = "DENY"
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["Referrer-Policy"] = "same-origin"
    resp.headers["Content-Security-Policy"] = (
        "default-src 'self'; img-src 'self' data:; style-src 'self'; form-action 'self'; frame-ancestors 'none'"
    )
    if request.url.path.startswith(("/admin", "/b/", "/f/")):
        resp.headers["Cache-Control"] = "no-store"
    return resp


def render(request: Request, name: str, status_code: int = 200, **ctx) -> HTMLResponse:
    return templates.TemplateResponse(request, name, ctx, status_code=status_code)


def active_companions(conn, service: str = "", language: str = ""):
    sql = "SELECT * FROM companions WHERE active = 1 AND kyc_verified = 1"
    args: list = []
    if service in ("SAKHI", "MITRA"):
        sql += " AND service = ?"
        args.append(service)
    rows = conn.execute(sql + " ORDER BY display_name", args).fetchall()
    if language:
        rows = [r for r in rows if language.lower() in r["languages"].lower()]
    return rows


def offered_languages(conn) -> list[str]:
    langs: set[str] = set()
    for r in conn.execute("SELECT languages FROM companions WHERE active = 1 AND kyc_verified = 1"):
        langs.update(x.strip() for x in r["languages"].split(",") if x.strip())
    return sorted(langs) or DEFAULT_LANGUAGES


def default_rate() -> int:
    return int(os.environ.get("DEFAULT_RATE_PAISE_MIN", "1500"))


# ---------------------------------------------------------------------------
# Public website
# ---------------------------------------------------------------------------
@app.get("/", response_class=HTMLResponse)
def home(request: Request):
    with db.connect() as conn:
        comps = active_companions(conn)[:6]
    return render(request, "home.html", companions=comps, rate=default_rate())


@app.get("/companions", response_class=HTMLResponse)
def companions(request: Request, service: str = "", language: str = ""):
    with db.connect() as conn:
        comps = active_companions(conn, service, language)
        langs = offered_languages(conn)
    return render(request, "companions.html", companions=comps, languages=langs,
                  service=service, language=language)


@app.get("/companions/{cid}", response_class=HTMLResponse)
def companion(request: Request, cid: int):
    with db.connect() as conn:
        c = conn.execute("SELECT * FROM companions WHERE id = ? AND active = 1 AND kyc_verified = 1", (cid,)).fetchone()
    if not c:
        raise HTTPException(404)
    return render(request, "companion.html", c=c)


def _book_form(request: Request, conn, errors=None, form=None, status_code=200):
    form = form or {}
    selected = None
    if form.get("companion_id"):
        selected = conn.execute(
            "SELECT * FROM companions WHERE id = ? AND active = 1 AND kyc_verified = 1",
            (int(form["companion_id"]),),
        ).fetchone()
    today = date.today()
    return render(request, "book.html", status_code=status_code, errors=errors or [], form=form,
                  selected=selected, companions=active_companions(conn), languages=offered_languages(conn),
                  windows=WINDOWS, min_date=today.isoformat(),
                  max_date=(today + timedelta(days=30)).isoformat(),
                  rate=selected["rate_paise_min"] if selected else default_rate())


@app.get("/book", response_class=HTMLResponse)
def book_get(request: Request, companion: str = "", utm_source: str = ""):
    with db.connect() as conn:
        form = {"companion_id": companion if companion.isdigit() else "", "source": utm_source[:40]}
        return _book_form(request, conn, form=form)


@app.post("/book")
def book_post(
    request: Request,
    customer_name: str = Form(""), phone: str = Form(""), service_pref: str = Form("ANY"),
    companion_id: str = Form(""), language: str = Form(""), preferred_date: str = Form(""),
    preferred_window: str = Form(""), duration_min: str = Form("15"), conversation_hint: str = Form(""),
    age_confirm: str = Form(""), terms_accept: str = Form(""), source: str = Form(""),
    website: str = Form(""),  # honeypot: humans never fill this
):
    form = dict(customer_name=customer_name.strip()[:60], phone=phone.strip(), service_pref=service_pref,
                companion_id=companion_id if companion_id.isdigit() else "", language=language,
                preferred_date=preferred_date, preferred_window=preferred_window, duration_min=duration_min,
                conversation_hint=conversation_hint.strip()[:280], source=source[:40])
    if website:
        return RedirectResponse("/", status_code=303)
    errors = []
    if not form["customer_name"]:
        errors.append("Please tell us what to call you.")
    normalised_phone = re.sub(r"[\s\-()]", "", form["phone"])
    if not PHONE_RE.match(normalised_phone):
        errors.append("Please enter a valid 10-digit Indian mobile number.")
    if service_pref not in ("SAKHI", "MITRA", "ANY"):
        errors.append("Please choose Sakhi, Mitra or either.")
    if preferred_window not in WINDOWS:
        errors.append("Please choose a time window.")
    if duration_min not in ("15", "30", "45"):
        errors.append("Please choose a call length.")
    try:
        d = date.fromisoformat(preferred_date)
        if not (date.today() <= d <= date.today() + timedelta(days=30)):
            errors.append("Please choose a date within the next 30 days.")
    except ValueError:
        errors.append("Please choose a date.")
    if age_confirm != "yes":
        errors.append("This service is only for adults aged 18 or over.")
    if terms_accept != "yes":
        errors.append("Please accept the terms and safety rules to continue.")

    with db.connect() as conn:
        if not language or language not in offered_languages(conn):
            errors.append("Please choose a language.")
        comp = None
        if form["companion_id"]:
            comp = conn.execute(
                "SELECT * FROM companions WHERE id = ? AND active = 1 AND kyc_verified = 1",
                (int(form["companion_id"]),),
            ).fetchone()
            if not comp:
                errors.append("That companion is not available right now. Please choose another or leave it to us.")
        if errors:
            return _book_form(request, conn, errors=errors, form=form, status_code=422)

        rate = comp["rate_paise_min"] if comp else default_rate()
        token, ref, ts = db.new_token(), db.new_ref(), db.now_iso()
        conn.execute(
            """INSERT INTO bookings (token, ref, customer_name, phone, phone_hash, service_pref,
                   companion_id, requested_companion_id, language, preferred_date, preferred_window,
                   duration_min, conversation_hint, rate_paise_min, source, consent_version,
                   created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (token, ref, form["customer_name"], normalised_phone[-10:], db.phone_hash(normalised_phone),
             comp["service"] if comp else service_pref, comp["id"] if comp else None,
             comp["id"] if comp else None, language, preferred_date, preferred_window, int(duration_min),
             form["conversation_hint"], rate, form["source"], CONSENT_VERSION, ts, ts),
        )
        db.audit(conn, "customer", "BOOKING_REQUESTED", f"booking:{ref}")
    return RedirectResponse(f"/b/{token}", status_code=303)


def _booking_by_token(conn, token: str):
    b = conn.execute(
        """SELECT b.*, c.display_name AS companion_name FROM bookings b
           LEFT JOIN companions c ON c.id = b.companion_id WHERE b.token = ?""",
        (token,),
    ).fetchone()
    if not b:
        raise HTTPException(404)
    return b


@app.get("/b/{token}", response_class=HTMLResponse)
def booking_status(request: Request, token: str):
    with db.connect() as conn:
        b = _booking_by_token(conn, token)
        has_feedback = conn.execute("SELECT 1 FROM feedback WHERE booking_id = ?", (b["id"],)).fetchone()
    return render(request, "booking_status.html", b=b, has_feedback=bool(has_feedback),
                  estimate=b["rate_paise_min"] * b["duration_min"])


@app.get("/f/{token}", response_class=HTMLResponse)
def feedback_get(request: Request, token: str):
    with db.connect() as conn:
        b = _booking_by_token(conn, token)
        done = conn.execute("SELECT 1 FROM feedback WHERE booking_id = ?", (b["id"],)).fetchone()
    return render(request, "feedback.html", b=b, done=bool(done), errors=[])


@app.post("/f/{token}")
def feedback_post(request: Request, token: str, rating: str = Form(""), felt_heard: str = Form(""),
                  same_again: str = Form(""), would_pay_again: str = Form(""), comment: str = Form("")):
    with db.connect() as conn:
        b = _booking_by_token(conn, token)
        errors = []
        if b["status"] != "COMPLETED":
            errors.append("Feedback opens after your call is completed.")
        if rating not in ("1", "2", "3", "4", "5"):
            errors.append("Please choose a rating.")
        if felt_heard not in ("YES", "SOMEWHAT", "NO") or same_again not in ("YES", "MAYBE", "NO") \
                or would_pay_again not in ("YES", "MAYBE", "NO"):
            errors.append("Please answer each question.")
        if conn.execute("SELECT 1 FROM feedback WHERE booking_id = ?", (b["id"],)).fetchone():
            errors.append("Thanks, we already have your feedback for this call.")
        if errors:
            return render(request, "feedback.html", status_code=422, b=b, done=False, errors=errors)
        conn.execute(
            """INSERT INTO feedback (booking_id, rating, felt_heard, same_again, would_pay_again, comment, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (b["id"], int(rating), felt_heard, same_again, would_pay_again, comment.strip()[:1000], db.now_iso()),
        )
    return RedirectResponse(f"/b/{token}?thanks=1", status_code=303)


@app.get("/join", response_class=HTMLResponse)
def join_get(request: Request):
    return render(request, "join.html", errors=[], form={}, languages=DEFAULT_LANGUAGES, sent=False)


@app.post("/join")
def join_post(request: Request, name: str = Form(""), phone: str = Form(""), city: str = Form(""),
              service: str = Form(""), languages: list[str] = Form([]), hours_per_week: str = Form(""),
              why: str = Form(""), age_confirm: str = Form(""), website: str = Form("")):
    form = dict(name=name.strip()[:60], phone=phone.strip(), city=city.strip()[:60], service=service,
                languages=languages, hours_per_week=hours_per_week, why=why.strip()[:1500])
    if website:
        return RedirectResponse("/", status_code=303)
    errors = []
    phone_n = re.sub(r"[\s\-()]", "", form["phone"])
    if not form["name"] or not form["city"]:
        errors.append("Please add your name and city.")
    if not PHONE_RE.match(phone_n):
        errors.append("Please enter a valid 10-digit Indian mobile number.")
    if service not in ("SAKHI", "MITRA"):
        errors.append("Please choose Sakhi or Mitra.")
    langs = [l for l in languages if l in DEFAULT_LANGUAGES]
    if not langs:
        errors.append("Please choose at least one language you speak fluently.")
    if not hours_per_week.isdigit() or not 2 <= int(hours_per_week) <= 60:
        errors.append("Please give weekly hours between 2 and 60.")
    if len(form["why"]) < 30:
        errors.append("Please tell us a little more about why you want to do this (30+ characters).")
    if age_confirm != "yes":
        errors.append("Companions must be 18 or over.")
    if errors:
        return render(request, "join.html", status_code=422, errors=errors, form=form,
                      languages=DEFAULT_LANGUAGES, sent=False)
    with db.connect() as conn:
        conn.execute(
            """INSERT INTO applications (name, phone, city, service, languages, hours_per_week, why, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (form["name"], phone_n[-10:], form["city"], service, ", ".join(langs), int(hours_per_week),
             form["why"], db.now_iso()),
        )
    return render(request, "join.html", errors=[], form={}, languages=DEFAULT_LANGUAGES, sent=True)


@app.get("/report", response_class=HTMLResponse)
def report_get(request: Request, ref: str = ""):
    return render(request, "report.html", errors=[], form={"booking_ref": ref[:12]},
                  categories=REPORT_CATEGORIES, sent=False)


@app.post("/report")
def report_post(request: Request, booking_ref: str = Form(""), reporter_role: str = Form(""),
                category: str = Form(""), details: str = Form(""), contact: str = Form(""),
                website: str = Form("")):
    form = dict(booking_ref=booking_ref.strip()[:12], reporter_role=reporter_role, category=category,
                details=details.strip()[:2000], contact=contact.strip()[:80])
    if website:
        return RedirectResponse("/", status_code=303)
    errors = []
    if reporter_role not in ("CUSTOMER", "COMPANION", "OTHER"):
        errors.append("Please tell us who you are.")
    if category not in REPORT_CATEGORIES:
        errors.append("Please choose what happened.")
    if len(form["details"]) < 10:
        errors.append("Please describe what happened.")
    if errors:
        return render(request, "report.html", status_code=422, errors=errors, form=form,
                      categories=REPORT_CATEGORIES, sent=False)
    with db.connect() as conn:
        conn.execute(
            """INSERT INTO safety_reports (booking_ref, reporter_role, category, details, contact, created_at)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (form["booking_ref"], reporter_role, category, form["details"], form["contact"], db.now_iso()),
        )
    return render(request, "report.html", errors=[], form={}, categories=REPORT_CATEGORIES, sent=True)


# ---------------------------------------------------------------------------
# Operator console (HTTP Basic auth, CSRF token on every POST)
# ---------------------------------------------------------------------------
def admin_user(creds: HTTPBasicCredentials = Depends(security)) -> str:
    user, pw = os.environ.get("ADMIN_USER"), os.environ.get("ADMIN_PASSWORD")
    if not user or not pw or len(pw) < 12:
        raise HTTPException(503, "Admin is disabled until ADMIN_USER and a 12+ character ADMIN_PASSWORD are set")
    ok = secrets.compare_digest(creds.username.encode(), user.encode()) & \
        secrets.compare_digest(creds.password.encode(), pw.encode())
    if not ok:
        raise HTTPException(401, headers={"WWW-Authenticate": 'Basic realm="sakhi-mitra-admin"'})
    return creds.username


def csrf_token(user: str) -> str:
    key = os.environ.get("PILOT_SECRET", "dev-only-secret").encode()
    return hmac.new(key, f"csrf:{user}".encode(), hashlib.sha256).hexdigest()


def check_csrf(user: str, token: str) -> None:
    if not secrets.compare_digest(token, csrf_token(user)):
        raise HTTPException(403, "Invalid form token")


def admin_render(request: Request, user: str, name: str, status_code: int = 200, **ctx):
    return render(request, name, status_code=status_code, csrf=csrf_token(user), admin=user, **ctx)


def payment_link_ok(url: str) -> bool:
    if not url:
        return True
    hosts = {h.strip() for h in os.environ.get(
        "PAYMENT_LINK_HOSTS", "rzp.io,razorpay.me,pages.razorpay.com").split(",") if h.strip()}
    p = urlparse(url)
    return p.scheme == "https" and p.hostname in hosts


def paise_from_rupees(value: str) -> int:
    value = value.strip().replace(",", "").replace("₹", "")
    if not value:
        return 0
    if not re.fullmatch(r"\d{1,7}(\.\d{1,2})?", value):
        raise ValueError("Enter an amount in rupees, e.g. 225 or 225.50")
    rupees_part, _, paise_part = value.partition(".")
    return int(rupees_part) * 100 + int((paise_part + "00")[:2])


@app.get("/admin", response_class=HTMLResponse)
def admin_bookings(request: Request, status: str = "", user: str = Depends(admin_user)):
    db.purge_conversation_notes()
    with db.connect() as conn:
        sql = """SELECT b.*, c.display_name AS companion_name FROM bookings b
                 LEFT JOIN companions c ON c.id = b.companion_id"""
        args = []
        if status in db.STATUSES:
            sql += " WHERE b.status = ?"
            args.append(status)
        rows = conn.execute(sql + " ORDER BY b.created_at DESC LIMIT 500", args).fetchall()
        counts = dict(conn.execute("SELECT status, COUNT(*) FROM bookings GROUP BY status").fetchall())
        open_reports = conn.execute("SELECT COUNT(*) FROM safety_reports WHERE status = 'OPEN'").fetchone()[0]
    return admin_render(request, user, "admin_bookings.html", rows=rows, counts=counts,
                        statuses=db.STATUSES, status=status, open_reports=open_reports)


@app.get("/admin/bookings/{bid}", response_class=HTMLResponse)
def admin_booking(request: Request, bid: int, user: str = Depends(admin_user), error: str = ""):
    with db.connect() as conn:
        b = conn.execute("SELECT * FROM bookings WHERE id = ?", (bid,)).fetchone()
        if not b:
            raise HTTPException(404)
        comps = conn.execute("SELECT * FROM companions WHERE kyc_verified = 1 ORDER BY display_name").fetchall()
        history = conn.execute(
            """SELECT b.ref, b.status, b.created_at, c.display_name AS companion_name, b.billed_minutes
               FROM bookings b LEFT JOIN companions c ON c.id = b.companion_id
               WHERE b.phone_hash = ? AND b.id != ? ORDER BY b.created_at DESC""",
            (b["phone_hash"], bid),
        ).fetchall()
        fb = conn.execute("SELECT * FROM feedback WHERE booking_id = ?", (bid,)).fetchone()
    base_url = str(request.base_url).rstrip("/")
    return admin_render(request, user, "admin_booking.html", b=b, companions=comps, history=history, fb=fb,
                        statuses=db.STATUSES, error=error, status_url=f"{base_url}/b/{b['token']}",
                        feedback_url=f"{base_url}/f/{b['token']}")


@app.post("/admin/bookings/{bid}")
def admin_booking_update(
    request: Request, bid: int, user: str = Depends(admin_user), csrf: str = Form(""),
    status: str = Form(...), companion_id: str = Form(""), payment_link: str = Form(""),
    paid_rupees: str = Form(""), refunded_rupees: str = Form(""), billed_minutes: str = Form("0"),
    ops_notes: str = Form(""),
):
    check_csrf(user, csrf)

    def back(msg: str):
        return RedirectResponse(f"/admin/bookings/{bid}?error={quote(msg)}", status_code=303)

    if status not in db.STATUSES:
        return back("Unknown status")
    if not payment_link_ok(payment_link.strip()):
        return back("Payment link must be an https link from an approved payment host")
    try:
        paid = paise_from_rupees(paid_rupees)
        refunded = paise_from_rupees(refunded_rupees)
    except ValueError as exc:
        return back(str(exc))
    if not billed_minutes.isdigit() or int(billed_minutes) > 240:
        return back("Billed minutes must be a whole number up to 240")
    minutes = int(billed_minutes)
    if refunded > paid:
        return back("Refund can't exceed the amount paid")
    if status in db.PAID_STATUSES and paid == 0:
        return back("Record the amount paid before marking this booking paid")
    if status == "COMPLETED" and minutes == 0:
        return back("Record billed minutes before marking the call completed")
    if status == "PAYMENT_SENT" and not payment_link.strip():
        return back("Add the payment link before marking it sent")

    with db.connect() as conn:
        b = conn.execute("SELECT * FROM bookings WHERE id = ?", (bid,)).fetchone()
        if not b:
            raise HTTPException(404)
        comp = None
        if companion_id.isdigit():
            comp = conn.execute("SELECT * FROM companions WHERE id = ? AND kyc_verified = 1",
                                (int(companion_id),)).fetchone()
            if not comp:
                return back("Companion must be KYC-verified")
        if status in ("CONFIRMED", "PAYMENT_SENT", "PAID", "COMPLETED") and not comp:
            return back("Assign a companion first")
        if minutes and comp and paid and minutes * b["rate_paise_min"] > paid:
            return back("Billed minutes cost more than the amount paid; check the figures")
        ts = db.now_iso()
        paid_at = b["paid_at"] or (ts if status in db.PAID_STATUSES else None)
        completed_at = b["completed_at"] or (ts if status == "COMPLETED" else None)
        conn.execute(
            """UPDATE bookings SET status = ?, companion_id = ?, payment_link = ?, paid_paise = ?,
                   refunded_paise = ?, billed_minutes = ?, ops_notes = ?, paid_at = ?, completed_at = ?,
                   updated_at = ? WHERE id = ?""",
            (status, comp["id"] if comp else None, payment_link.strip(), paid, refunded, minutes,
             ops_notes.strip()[:2000], paid_at, completed_at, ts, bid),
        )
        db.audit(conn, f"admin:{user}", "BOOKING_UPDATED", f"booking:{b['ref']}",
                 f"{b['status']}->{status} paid={paid} refunded={refunded} minutes={minutes}")
    return RedirectResponse(f"/admin/bookings/{bid}", status_code=303)


@app.get("/admin/companions", response_class=HTMLResponse)
def admin_companions(request: Request, user: str = Depends(admin_user), error: str = ""):
    with db.connect() as conn:
        rows = conn.execute("SELECT * FROM companions ORDER BY active DESC, display_name").fetchall()
    return admin_render(request, user, "admin_companions.html", rows=rows, error=error,
                        languages=DEFAULT_LANGUAGES, rate=default_rate())


@app.post("/admin/companions")
def admin_companion_save(
    request: Request, user: str = Depends(admin_user), csrf: str = Form(""), cid: str = Form(""),
    display_name: str = Form(""), service: str = Form(""), languages: list[str] = Form([]),
    bio: str = Form(""), interests: str = Form(""), availability: str = Form(""),
    rate_rupees: str = Form(""), payout_share_pct: str = Form("35"), kyc_verified: str = Form(""),
    active: str = Form(""),
):
    check_csrf(user, csrf)

    def back(msg: str):
        return RedirectResponse(f"/admin/companions?error={quote(msg)}", status_code=303)

    langs = [l for l in languages if l in DEFAULT_LANGUAGES]
    if not display_name.strip() or service not in ("SAKHI", "MITRA") or not langs:
        return back("Name, service and at least one language are required")
    try:
        rate = paise_from_rupees(rate_rupees)
    except ValueError as exc:
        return back(str(exc))
    if not 100 <= rate <= 10000:
        return back("Rate must be between ₹1 and ₹100 per minute")
    if not payout_share_pct.isdigit() or not 0 <= int(payout_share_pct) <= 90:
        return back("Payout share must be 0-90%")
    is_active = 1 if active == "yes" else 0
    is_kyc = 1 if kyc_verified == "yes" else 0
    if is_active and not is_kyc:
        return back("A companion can only go live after KYC is verified")
    values = (display_name.strip()[:40], service, ", ".join(langs), bio.strip()[:600],
              interests.strip()[:200], availability.strip()[:200], rate, int(payout_share_pct) * 100,
              is_kyc, is_active)
    with db.connect() as conn:
        if cid.isdigit():
            conn.execute(
                """UPDATE companions SET display_name=?, service=?, languages=?, bio=?, interests=?,
                       availability=?, rate_paise_min=?, payout_share_bps=?, kyc_verified=?, active=?
                   WHERE id=?""", values + (int(cid),))
            action = "COMPANION_UPDATED"
        else:
            conn.execute(
                """INSERT INTO companions (display_name, service, languages, bio, interests, availability,
                       rate_paise_min, payout_share_bps, kyc_verified, active, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""", values + (db.now_iso(),))
            action = "COMPANION_CREATED"
        db.audit(conn, f"admin:{user}", action, f"companion:{display_name.strip()[:40]}",
                 f"kyc={is_kyc} active={is_active} rate={rate}")
    return RedirectResponse("/admin/companions", status_code=303)


@app.get("/admin/applications", response_class=HTMLResponse)
def admin_applications(request: Request, user: str = Depends(admin_user)):
    with db.connect() as conn:
        rows = conn.execute("SELECT * FROM applications ORDER BY created_at DESC").fetchall()
    return admin_render(request, user, "admin_applications.html", rows=rows)


@app.post("/admin/applications/{aid}")
def admin_application_update(aid: int, user: str = Depends(admin_user), csrf: str = Form(""),
                             status: str = Form("")):
    check_csrf(user, csrf)
    if status not in ("NEW", "INTERVIEW", "TRAINING", "ONBOARDED", "DECLINED"):
        raise HTTPException(400)
    with db.connect() as conn:
        conn.execute("UPDATE applications SET status = ? WHERE id = ?", (status, aid))
        db.audit(conn, f"admin:{user}", "APPLICATION_UPDATED", f"application:{aid}", status)
    return RedirectResponse("/admin/applications", status_code=303)


@app.get("/admin/reports", response_class=HTMLResponse)
def admin_reports(request: Request, user: str = Depends(admin_user)):
    with db.connect() as conn:
        rows = conn.execute(
            "SELECT * FROM safety_reports ORDER BY status = 'OPEN' DESC, created_at DESC").fetchall()
    return admin_render(request, user, "admin_reports.html", rows=rows)


@app.post("/admin/reports/{rid}")
def admin_report_update(rid: int, user: str = Depends(admin_user), csrf: str = Form(""),
                        status: str = Form("")):
    check_csrf(user, csrf)
    if status not in ("OPEN", "IN_REVIEW", "ESCALATED", "RESOLVED"):
        raise HTTPException(400)
    with db.connect() as conn:
        conn.execute("UPDATE safety_reports SET status = ? WHERE id = ?", (status, rid))
        db.audit(conn, f"admin:{user}", "REPORT_UPDATED", f"report:{rid}", status)
    return RedirectResponse("/admin/reports", status_code=303)


@app.get("/admin/metrics", response_class=HTMLResponse)
def admin_metrics(request: Request, user: str = Depends(admin_user), cac_rupees: int = 450,
                  rate_rupees: int = 0, payout_pct: int = 35, telephony_paise: int = 150):
    rate = rate_rupees * 100 if rate_rupees > 0 else default_rate()
    cac_rupees = max(0, min(cac_rupees, 100000))
    costs = economics.CostAssumptions(telephony_paise_min=max(0, min(telephony_paise, 2000)))
    with db.connect() as conn:
        m = metrics.compute(conn, datetime.now(timezone.utc))
    g = economics.gate(
        rate_paise_min=rate, payout_share_bps=max(0, min(payout_pct, 90)) * 100,
        cac_paise=cac_rupees * 100, paid_minutes_per_payer_annualised=m["minutes_per_payer_annualised"],
        repeat_30d_rate=m["repeat_30d"], same_companion_rate=m["same_companion_rate"],
        cohort_payers=m["repeat_30d_eligible"], costs=costs,
    )
    return admin_render(request, user, "admin_metrics.html", m=m, g=g, cac_rupees=cac_rupees,
                        rate=rate, payout_pct=payout_pct, telephony_paise=costs.telephony_paise_min)


@app.get("/admin/export.csv")
def admin_export(user: str = Depends(admin_user)):
    buf = io.StringIO()
    w = csv.writer(buf)
    cols = ["ref", "created_at", "status", "service_pref", "companion_id", "requested_companion_id",
            "language", "duration_min", "rate_paise_min", "paid_paise", "refunded_paise", "billed_minutes",
            "source", "paid_at", "completed_at", "phone_hash"]
    w.writerow(cols)
    with db.connect() as conn:
        for r in conn.execute(f"SELECT {', '.join(cols)} FROM bookings ORDER BY created_at"):
            w.writerow([r[c] for c in cols])
        db.audit(conn, f"admin:{user}", "EXPORT", "bookings.csv")
    return Response(buf.getvalue(), media_type="text/csv",
                    headers={"Content-Disposition": "attachment; filename=sakhi-mitra-bookings.csv"})


@app.get("/healthz", response_class=PlainTextResponse)
def healthz():
    with db.connect() as conn:
        conn.execute("SELECT 1")
    return "ok"


# Catch-all for static pages: must stay last so it doesn't shadow other routes.
@app.get("/{page}", response_class=HTMLResponse)
def static_page(request: Request, page: str):
    if page not in ("terms", "privacy", "safety", "how-it-works"):
        raise HTTPException(404)
    return render(request, f"page_{page.replace('-', '_')}.html", rate=default_rate(),
                  consent_version=CONSENT_VERSION)
