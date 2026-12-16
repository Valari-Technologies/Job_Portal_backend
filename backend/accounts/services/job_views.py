"""Counts how many different people looked at a job."""
import hashlib
from zoneinfo import ZoneInfo

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from ..models import Job, JobView

IST = ZoneInfo('Asia/Kolkata')
BOT_WORDS = ('bot', 'crawl', 'spider', 'slurp', 'preview', 'facebookexternalhit', 'headless', 'curl', 'python-requests')


def _client_ip(request):
    forwarded = request.META.get('HTTP_X_FORWARDED_FOR', '')
    return forwarded.split(',')[0].strip() or request.META.get('REMOTE_ADDR', '')


def viewer_key(request):
    user = request.user
    if user.is_authenticated:
        return f"u{user.pk}"
    # Visitors are told apart by a one-way hash, so no address is stored.
    raw = f"{_client_ip(request)}|{request.META.get('HTTP_USER_AGENT', '')}|{settings.SECRET_KEY}"
    return "a" + hashlib.sha256(raw.encode()).hexdigest()[:40]


def record_job_view(request, job):
    """Count one view per person per job per day. Never raises; True if a new view was counted."""
    try:
        user = request.user
        # Recruiters and admins looking at jobs are not candidates.
        if user.is_authenticated and getattr(user, 'role', '') != 'CANDIDATE':
            return False
        if job.status != Job.Status.PUBLISHED:
            return False
        agent = request.META.get('HTTP_USER_AGENT', '').lower()
        if not agent or any(word in agent for word in BOT_WORDS):
            return False
        with transaction.atomic():
            _, created = JobView.objects.get_or_create(
                job=job,
                viewer_key=viewer_key(request),
                day=timezone.now().astimezone(IST).date(),
            )
        return created
    except Exception:
        # Counting must never break the job page.
        return False
