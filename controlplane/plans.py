"""The locked subscription plans (BILLING-01) as seed data.

Pricing locked 2026-07-30: Starter $500 / Freelancer $1,500 / Agency $3,000 per
month at 2 credits/$ (1,000 / 3,000 / 6,000 credits). Annual = 10× monthly (two
months free). All features on all tiers; all allow credit top-ups.
"""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy.orm import Session

from controlplane.models import Plan

_ANNUAL_MONTHS = 10  # annual billing = 10× monthly (2 months free)


@dataclass(frozen=True)
class PlanSpec:
    id: str
    name: str
    price_usd_month: int
    monthly_credit_allowance: int

    @property
    def annual_price_usd(self) -> int:
        return self.price_usd_month * _ANNUAL_MONTHS


PLANS: tuple[PlanSpec, ...] = (
    PlanSpec("starter", "Starter", 500, 1_000),
    PlanSpec("freelancer", "Freelancer", 1_500, 3_000),
    PlanSpec("agency", "Agency", 3_000, 6_000),
)


def seed_plans(session: Session) -> None:
    """Idempotently upsert the canonical plans into the registry."""
    for spec in PLANS:
        plan = session.get(Plan, spec.id)
        if plan is None:
            session.add(
                Plan(
                    id=spec.id,
                    name=spec.name,
                    price_usd_month=spec.price_usd_month,
                    monthly_credit_allowance=spec.monthly_credit_allowance,
                    annual_price_usd=spec.annual_price_usd,
                    allows_credit_topup=True,
                )
            )
        else:
            plan.name = spec.name
            plan.price_usd_month = spec.price_usd_month
            plan.monthly_credit_allowance = spec.monthly_credit_allowance
            plan.annual_price_usd = spec.annual_price_usd
            plan.allows_credit_topup = True
    session.commit()
