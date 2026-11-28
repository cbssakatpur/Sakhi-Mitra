"""Pilot metrics from Blueprint V3 Section 12, computed from the bookings table."""
from collections import defaultdict
from datetime import datetime, timedelta

from .db import PAID_STATUSES


def _ts(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value else None


def compute(conn, now: datetime) -> dict:
    rows = conn.execute(
        "SELECT * FROM bookings ORDER BY created_at, id"
    ).fetchall()
    fb = conn.execute("SELECT * FROM feedback").fetchall()

    requests = len(rows)
    paid = [r for r in rows if r["status"] in PAID_STATUSES or r["paid_paise"] > 0]
    completed = [r for r in rows if r["status"] == "COMPLETED"]

    by_customer: dict[str, list] = defaultdict(list)
    for r in paid:
        by_customer[r["phone_hash"]].append(r)
    for lst in by_customer.values():
        lst.sort(key=lambda r: r["paid_at"] or r["created_at"])

    def repeat_rate(days: int):
        eligible = repeated = 0
        for lst in by_customer.values():
            first = _ts(lst[0]["paid_at"] or lst[0]["created_at"])
            if first is None or now - first < timedelta(days=days):
                continue
            eligible += 1
            if any(
                timedelta(0) < _ts(b["paid_at"] or b["created_at"]) - first <= timedelta(days=days)
                for b in lst[1:]
            ):
                repeated += 1
        return (repeated / eligible if eligible else None), eligible

    repeat7, elig7 = repeat_rate(7)
    repeat30, elig30 = repeat_rate(30)

    repeat_bookings = same_companion = 0
    for lst in by_customer.values():
        for prev, cur in zip(lst, lst[1:]):
            repeat_bookings += 1
            if cur["companion_id"] and cur["companion_id"] == prev["companion_id"]:
                same_companion += 1
    same_rate = same_companion / repeat_bookings if repeat_bookings else None

    minutes = sum(r["billed_minutes"] for r in completed)
    collected = sum(r["paid_paise"] - r["refunded_paise"] for r in paid)
    payers = len(by_customer)

    # Annualise minutes per payer by each payer's tenure (minimum 30 days so
    # a one-week-old customer is not extrapolated 52x).
    annualised = None
    if payers:
        total = 0.0
        for lst in by_customer.values():
            first = _ts(lst[0]["paid_at"] or lst[0]["created_at"])
            tenure_days = max(30, (now - first).days) if first else 30
            mins = sum(b["billed_minutes"] for b in lst if b["status"] == "COMPLETED")
            total += mins * 365 / tenure_days
        annualised = total / payers

    ratings = [f["rating"] for f in fb]
    paid_ids = {r["id"] for r in paid}
    channels: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    for r in rows:
        key = r["source"] or "direct"
        channels[key][0] += 1
        if r["id"] in paid_ids:
            channels[key][1] += 1

    return {
        "requests": requests,
        "paid_bookings": len(paid),
        "paid_conversion": (len(paid) / requests) if requests else None,
        "payers": payers,
        "completed_calls": len(completed),
        "no_shows": sum(1 for r in rows if r["status"] == "NO_SHOW"),
        "billed_minutes": minutes,
        "avg_call_minutes": (minutes / len(completed)) if completed else None,
        "net_collected_paise": collected,
        "repeat_7d": repeat7, "repeat_7d_eligible": elig7,
        "repeat_30d": repeat30, "repeat_30d_eligible": elig30,
        "same_companion_rate": same_rate, "repeat_bookings": repeat_bookings,
        "minutes_per_payer_annualised": annualised,
        "avg_rating": (sum(ratings) / len(ratings)) if ratings else None,
        "feedback_count": len(ratings),
        "would_pay_again_yes": sum(1 for f in fb if f["would_pay_again"] == "YES"),
        "channels": dict(channels),
    }
