"""Unit economics and the go/no-go gate, with a built-in 20% margin of safety.

All inputs are integers (paise, basis points) so results are reproducible.
Assumptions are deliberately visible: replace them with pilot actuals as
soon as invoices from the telephony and payment providers arrive.
"""
from dataclasses import dataclass

GST_BPS = 1800
MARGIN_OF_SAFETY_BPS = 2000          # 20%: costs stressed up, LTV must beat CAC by 1.25x
MIN_COHORT_PAYERS = 50               # below this, results are directional only: never a GO


@dataclass(frozen=True)
class CostAssumptions:
    telephony_paise_min: int = 150   # masked PSTN bridge; in-app VoIP is ~25
    payment_fee_bps: int = 236       # 2% gateway + 18% GST on the fee, of gross
    refunds_bps: int = 800           # refunds, failed calls, goodwill, of net
    support_paise_min: int = 40      # moderation and support, variable part
    promo_bps: int = 500             # discounts and free first minutes, of net


def net_of_gst(gross_paise: int) -> int:
    denom = 10000 + GST_BPS
    return (gross_paise * 10000 + denom // 2) // denom


def contribution_paise_min(
    rate_paise_min: int,
    payout_share_bps: int,
    costs: CostAssumptions = CostAssumptions(),
    cost_stress_bps: int = 0,
) -> int:
    """Net revenue per minute minus direct variable costs (before CAC and fixed costs)."""
    net = net_of_gst(rate_paise_min)
    variable = (
        costs.telephony_paise_min
        + rate_paise_min * costs.payment_fee_bps // 10000
        + net * payout_share_bps // 10000
        + net * costs.refunds_bps // 10000
        + costs.support_paise_min
        + net * costs.promo_bps // 10000
    )
    stressed = variable * (10000 + cost_stress_bps) // 10000
    return net - stressed


def minutes_needed_per_payer(cac_paise: int, contribution_min_paise: int) -> int | None:
    """Annual paid minutes a customer needs so LTV >= (1 + MoS) x CAC."""
    if contribution_min_paise <= 0:
        return None
    target = cac_paise * (10000 + MARGIN_OF_SAFETY_BPS + 500) // 10000  # 1.25x
    return -(-target // contribution_min_paise)


def gate(
    *,
    rate_paise_min: int,
    payout_share_bps: int,
    cac_paise: int,
    paid_minutes_per_payer_annualised: float | None,
    repeat_30d_rate: float | None,
    same_companion_rate: float | None,
    cohort_payers: int = 0,
    costs: CostAssumptions = CostAssumptions(),
) -> dict:
    base = contribution_paise_min(rate_paise_min, payout_share_bps, costs)
    stressed = contribution_paise_min(rate_paise_min, payout_share_bps, costs, MARGIN_OF_SAFETY_BPS)
    needed = minutes_needed_per_payer(cac_paise, stressed)
    checks = {
        "contribution_positive_after_stress": stressed > 0,
        "ltv_beats_cac_with_margin": (
            needed is not None
            and paid_minutes_per_payer_annualised is not None
            and paid_minutes_per_payer_annualised >= needed
        ),
        "repeat_30d_at_least_25pct": repeat_30d_rate is not None and repeat_30d_rate >= 0.25,
        "same_companion_at_least_40pct": same_companion_rate is not None and same_companion_rate >= 0.40,
        "cohort_at_least_50_payers": cohort_payers >= MIN_COHORT_PAYERS,
    }
    return {
        "contribution_base_paise_min": base,
        "contribution_stressed_paise_min": stressed,
        "minutes_needed_per_payer": needed,
        "checks": checks,
        "verdict": "GO" if all(checks.values()) else "NOT YET",
    }
