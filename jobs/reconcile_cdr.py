import asyncio
import csv
import json
import logging
import os
import sys
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

import asyncpg

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("reconcile_cdr")

DATABASE_URL = os.environ["DATABASE_URL"]
IST = ZoneInfo("Asia/Kolkata")
DURATION_TOLERANCE_SEC = 2


@dataclass(frozen=True)
class ProviderCDR:
    provider_call_id: str
    status: str
    billable_seconds: int
    ended_at: str


def expected_gross_paise(billable_seconds: int, rate_snapshot: dict) -> int:
    if billable_seconds <= 0:
        return 0
    pulse_sec = int(rate_snapshot["pulse_sec"])
    rate_per_min = int(rate_snapshot["rate_paise_min"])
    billed_pulses = (billable_seconds + pulse_sec - 1) // pulse_sec
    return billed_pulses * rate_per_min


def load_provider_cdr_csv(csv_path: str) -> dict[str, ProviderCDR]:
    cdrs: dict[str, ProviderCDR] = {}
    with open(csv_path, newline="", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            pid = row["provider_call_id"].strip()
            cdrs[pid] = ProviderCDR(
                provider_call_id=pid,
                status=row["status"].strip().upper(),
                billable_seconds=int(row["billable_seconds"]),
                ended_at=row["ended_at"].strip(),
            )
    return cdrs


async def reconcile_day(run_date_ist: date, cdr_csv_path: str) -> None:
    window_start_utc = datetime.combine(run_date_ist, time.min, tzinfo=IST).astimezone(timezone.utc)
    window_end_utc = datetime.combine(run_date_ist + timedelta(days=1), time.min, tzinfo=IST).astimezone(timezone.utc)

    cdrs = load_provider_cdr_csv(cdr_csv_path)
    variances: list[dict] = []

    pool = await asyncpg.create_pool(DATABASE_URL, min_size=1, max_size=5)
    try:
        async with pool.acquire() as conn:
            sessions = await conn.fetch(
                """
                SELECT call_id, provider_call_id, state, rate_snapshot,
                       billable_seconds, settled_paise, created_at
                FROM call_sessions
                WHERE COALESCE(ended_at, created_at) >= $1
                  AND COALESCE(ended_at, created_at) <  $2
                """,
                window_start_utc, window_end_utc,
            )

            call_ids_str = [str(s["call_id"]) for s in sessions]
            ledger_rows = await conn.fetch(
                """
                SELECT reference_id,
                       COALESCE(SUM(amount_paise) FILTER (WHERE entry_type = 'DEBIT'), 0)  AS total_debit,
                       COALESCE(SUM(amount_paise) FILTER (WHERE entry_type = 'CREDIT'), 0) AS total_credit,
                       COUNT(*) AS entry_count
                FROM ledger_entries
                WHERE reference_type = 'CALL_SETTLEMENT'
                  AND reference_id = ANY($1::text[])
                GROUP BY reference_id
                """,
                call_ids_str,
            )
            ledger_by_call = {r["reference_id"]: r for r in ledger_rows}
            seen_provider_ids: set[str] = set()

            for s in sessions:
                cid = str(s["call_id"])
                pid = s["provider_call_id"]
                state = s["state"]
                settled = int(s["settled_paise"])
                rate_snap = s["rate_snapshot"] if isinstance(s["rate_snapshot"], dict) else json.loads(s["rate_snapshot"])

                if pid:
                    seen_provider_ids.add(pid)

                if state in ("CREATED", "RINGING", "CONNECTED", "ENDING"):
                    variances.append({
                        "call_id": s["call_id"],
                        "provider_call_id": pid,
                        "variance_type": "STUCK_NON_TERMINAL_CALL",
                        "expected_paise": 0,
                        "actual_paise": settled,
                        "delta_paise": 0,
                        "details": {"state": state, "created_at": s["created_at"].isoformat()},
                    })

                led = ledger_by_call.get(cid)
                debit = int(led["total_debit"]) if led else 0
                credit = int(led["total_credit"]) if led else 0

                if debit != credit:
                    variances.append({
                        "call_id": s["call_id"],
                        "provider_call_id": pid,
                        "variance_type": "LEDGER_UNBALANCED",
                        "expected_paise": debit,
                        "actual_paise": credit,
                        "delta_paise": debit - credit,
                        "details": {"total_debit": debit, "total_credit": credit},
                    })

                if debit != settled:
                    variances.append({
                        "call_id": s["call_id"],
                        "provider_call_id": pid,
                        "variance_type": "SESSION_LEDGER_MISMATCH",
                        "expected_paise": settled,
                        "actual_paise": debit,
                        "delta_paise": settled - debit,
                        "details": {"state": state, "settled_paise": settled, "ledger_debit_paise": debit},
                    })

                cdr = cdrs.get(pid) if pid else None
                if state == "SETTLED" and settled > 0 and not cdr:
                    variances.append({
                        "call_id": s["call_id"],
                        "provider_call_id": pid,
                        "variance_type": "MISSING_IN_PROVIDER_CDR",
                        "expected_paise": 0,
                        "actual_paise": settled,
                        "delta_paise": settled,
                        "details": {"platform_seconds": s["billable_seconds"]},
                    })
                elif cdr:
                    cdr_expected_paise = expected_gross_paise(cdr.billable_seconds, rate_snap)
                    sec_diff = abs(cdr.billable_seconds - int(s["billable_seconds"]))
                    if cdr_expected_paise != settled or sec_diff > DURATION_TOLERANCE_SEC:
                        variances.append({
                            "call_id": s["call_id"],
                            "provider_call_id": pid,
                            "variance_type": "CDR_BILLING_VARIANCE",
                            "expected_paise": cdr_expected_paise,
                            "actual_paise": settled,
                            "delta_paise": cdr_expected_paise - settled,
                            "details": {
                                "cdr_seconds": cdr.billable_seconds,
                                "platform_seconds": int(s["billable_seconds"]),
                                "cdr_status": cdr.status,
                                "platform_state": state,
                            },
                        })

            for pid, cdr in cdrs.items():
                if pid not in seen_provider_ids and cdr.billable_seconds > 0:
                    variances.append({
                        "call_id": None,
                        "provider_call_id": pid,
                        "variance_type": "MISSING_IN_PLATFORM_DB",
                        "expected_paise": 0,
                        "actual_paise": 0,
                        "delta_paise": 0,
                        "details": {"cdr_seconds": cdr.billable_seconds, "cdr_status": cdr.status},
                    })

            total_abs_delta = sum(abs(v["delta_paise"]) for v in variances)
            run_status = "CLEAN" if not variances else "VARIANCE_FOUND"

            async with conn.transaction():
                run_id = await conn.fetchval(
                    """
                    INSERT INTO reconciliation_runs (
                        run_date_ist, provider_cdr_count, platform_session_count,
                        variance_count, total_variance_paise, status
                    ) VALUES ($1, $2, $3, $4, $5, $6)
                    ON CONFLICT (run_date_ist) DO UPDATE
                    SET provider_cdr_count = EXCLUDED.provider_cdr_count,
                        platform_session_count = EXCLUDED.platform_session_count,
                        variance_count = EXCLUDED.variance_count,
                        total_variance_paise = EXCLUDED.total_variance_paise,
                        status = EXCLUDED.status,
                        completed_at = NOW()
                    RETURNING run_id
                    """,
                    run_date_ist, len(cdrs), len(sessions), len(variances), total_abs_delta, run_status,
                )

                await conn.execute(
                    "DELETE FROM reconciliation_variances WHERE run_id = $1 AND resolution_status = 'OPEN'",
                    run_id,
                )

                for v in variances:
                    await conn.execute(
                        """
                        INSERT INTO reconciliation_variances (
                            run_id, call_id, provider_call_id, variance_type,
                            expected_paise, actual_paise, delta_paise, details
                        ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8::jsonb)
                        """,
                        run_id, v["call_id"], v["provider_call_id"], v["variance_type"],
                        v["expected_paise"], v["actual_paise"], v["delta_paise"], json.dumps(v["details"]),
                    )

                if variances:
                    await conn.execute(
                        """
                        INSERT INTO outbox_events (topic, aggregate_id, payload)
                        VALUES ('RECONCILIATION_ALERT', $1, $2::jsonb)
                        """,
                        str(run_id),
                        json.dumps({
                            "run_date_ist": run_date_ist.isoformat(),
                            "variance_count": len(variances),
                            "total_variance_paise": total_abs_delta,
                        }),
                    )

        log.info(
            "Reconciliation %s for %s: CDRs=%d, Sessions=%d, Variances=%d, AbsDeltaPaise=%d",
            run_status, run_date_ist.isoformat(), len(cdrs), len(sessions), len(variances), total_abs_delta,
        )
    finally:
        await pool.close()


if __name__ == "__main__":
    csv_file = sys.argv[1]
    target_date = (
        date.fromisoformat(sys.argv[2])
        if len(sys.argv) > 2
        else (datetime.now(IST).date() - timedelta(days=1))
    )
    asyncio.run(reconcile_day(target_date, csv_file))
