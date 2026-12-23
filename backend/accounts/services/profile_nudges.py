"""
One reminder email to a candidate whose profile is still missing the basics
(a readable resume or skills) two days after they joined.

Each candidate is reminded once, ever. Accounts older than two weeks are left
alone, so switching this on never mails people who joined long ago.
"""
from datetime import timedelta

from django.utils import timezone
from django.utils.html import escape

AFTER = timedelta(days=2)
NOT_OLDER_THAN = timedelta(days=14)
MAX_PER_RUN = 40
# Without these two a candidate gets no match score and no job alerts.
BASICS = ('resume', 'skills')
# Choices, not gaps: never worth an email.
CHOICES = ('visibility', 'alerts')
MAX_LISTED = 3
SENT_KEY = 'profile_nudge_sent_at'


def _gaps(profile):
    from .profile_tips import profile_tips

    open_tips = [t for t in profile_tips(profile) if not t['done'] and t['id'] not in CHOICES]
    return open_tips if any(t['id'] in BASICS for t in open_tips) else []


def _email(user, profile, gaps, origin):
    from ..api.email_utils import _render_black_bold_html, send_platform_email

    name = profile.full_name or user.get_full_name() or 'there'
    url = f"{origin}/candidate/profile"
    rows = [(tip['title'], tip['detail']) for tip in gaps[:MAX_LISTED]]
    plain = (
        f"Hello {name},\n\nYour TN Jobz profile is almost ready. A few details are still missing, "
        "and they decide which jobs we can match you with:\n\n"
        + '\n'.join(f"- {title}: {detail}" for title, detail in rows)
        + f"\n\nFinish your profile: {url}\n\nThis is a one-time reminder.\n\nBest regards,\nTN Jobz\n"
    )
    html = _render_black_bold_html(
        heading="Finish your profile in two minutes",
        body_paragraphs_html=[
            f"Hello <strong>{escape(name)}</strong>,",
            "Your profile is almost ready. These details decide which jobs we can match you with:",
            "This is a one-time reminder.",
        ],
        details_rows=rows, cta_label="Finish My Profile", cta_url=url,
    )
    _sent, error = send_platform_email(user.email, "TN Jobz: finish your profile to see jobs that match you",
                                       plain, html_message=html)
    if error:
        print(f"[PROFILE NUDGE EMAIL ERROR] user {user.id}: {error}")


def send_profile_nudges(now=None):
    """Sends the reminder to every candidate who is due one and returns how many were sent."""
    from ..api.email_utils import _resolve_frontend_origin
    from ..models import CandidateProfile, User

    now = now or timezone.now()
    users = (
        User.objects.filter(
            role=User.Role.CANDIDATE, is_active=True,
            date_joined__lte=now - AFTER, date_joined__gte=now - NOT_OLDER_THAN,
        ).exclude(email='').order_by('date_joined')
    )
    origin = _resolve_frontend_origin()
    sent = 0
    for user in users:
        if sent >= MAX_PER_RUN:
            break
        profile, _ = CandidateProfile.objects.get_or_create(user=user)
        extra = profile.extra_data or {}
        if extra.get(SENT_KEY):
            continue
        gaps = _gaps(profile)
        if not gaps:
            continue
        # Marked before sending, so a slow or repeated run can never mail the same person twice.
        # update() leaves updated_at alone, which recruiter search sorts by.
        CandidateProfile.objects.filter(pk=profile.pk).update(extra_data={**extra, SENT_KEY: now.isoformat()})
        _email(user, profile, gaps, origin)
        sent += 1
    return sent
