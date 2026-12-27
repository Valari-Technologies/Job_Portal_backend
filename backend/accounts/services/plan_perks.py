"""
What each posting plan gives a job posted on it.

Keep listing_days in step with the plan features in accounts/api/payments.py.
"""
from datetime import timedelta

from django.utils import timezone

PERKS = {
    "basic": {"listing_days": 7, "search_rank": 0, "featured": False},
    "professional": {"listing_days": 30, "search_rank": 1, "featured": True},
    "premium": {"listing_days": 60, "search_rank": 2, "featured": True},
}


def plan_rank(plan_id):
    """Premium 2, Professional 1, Basic or no plan 0. Every list of jobs a candidate sees uses this order first."""
    return PERKS.get(plan_id, {}).get("search_rank", 0)


def plan_rank_expression():
    """The same rank for a database query: annotate(plan_rank=plan_rank_expression())."""
    from django.db.models import Case, IntegerField, Value, When

    return Case(
        *[When(plan_id=plan_id, then=Value(perks["search_rank"])) for plan_id, perks in PERKS.items()],
        default=Value(0), output_field=IntegerField(),
    )


def is_featured(plan_id):
    return PERKS.get(plan_id, {}).get("featured", False)


def apply_listing_window(job):
    """
    Keep a published job inside the listing days of its plan. The window starts
    the first time the job is published, so editing or re-approval does not extend it.
    Returns the names of the fields changed.
    """
    perks = PERKS.get(job.plan_id)
    if perks is None or job.status != "PUBLISHED":
        return []
    changed = []
    if job.listing_ends_on is None:
        job.listing_ends_on = timezone.now().date() + timedelta(days=perks["listing_days"])
        changed.append("listing_ends_on")
    if job.application_deadline is None or job.application_deadline > job.listing_ends_on:
        job.application_deadline = job.listing_ends_on
        changed.append("application_deadline")
    return changed
