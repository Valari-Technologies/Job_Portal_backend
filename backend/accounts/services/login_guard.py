"""Brute-force protection for sign-in.

Failed sign-ins are already written to the audit log, so the lock reads from there. That
works the same on every server and survives restarts. An account locks for a while after
too many failures in a row; a good sign-in clears the count.
"""
from datetime import timedelta

from django.utils import timezone

from ..models import AuditEvent

MAX_FAILURES = 5
WINDOW = timedelta(minutes=15)


def minutes_locked(email):
    """Whole minutes left on the lock for this email, or 0 when it is free to try."""
    now = timezone.now()
    since = now - WINDOW
    last_ok = (
        AuditEvent.objects.filter(action='LOGIN_SUCCESS', actor_email__iexact=email, timestamp__gte=since)
        .order_by('-timestamp').values_list('timestamp', flat=True).first()
    )
    if last_ok:
        since = last_ok
    stamps = list(
        AuditEvent.objects.filter(action='LOGIN_FAILED', actor_email__iexact=email, timestamp__gt=since)
        .exclude(description__contains='Role mismatch')  # picking the wrong tab is not a guess
        .order_by('-timestamp').values_list('timestamp', flat=True)[:MAX_FAILURES]
    )
    if len(stamps) < MAX_FAILURES:
        return 0
    left = stamps[-1] + WINDOW - now  # the window slides as the oldest failure ages out
    if left.total_seconds() <= 0:
        return 0
    return int(left.total_seconds() // 60) + 1
