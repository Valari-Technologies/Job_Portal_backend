"""
Reminders for interviews that start within the next 24 hours.

Each interview is reminded once per date and time, so moving it to a new slot
sends a fresh reminder. Interview times are stored as Indian time.
"""
import threading
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from django.db import close_old_connections
from django.db.models import Q
from django.utils import timezone
from django.utils.html import escape

IST = ZoneInfo('Asia/Kolkata')
WINDOW = timedelta(hours=24)
# An interview booked or changed a moment ago already has a fresh email.
SETTLE = timedelta(minutes=60)
CHECK_EVERY = 600  # seconds, for the on-request trigger

_lock = threading.Lock()
_last_check = 0.0


def _start(interview):
    return datetime.combine(interview.scheduled_date, interview.scheduled_time).replace(tzinfo=IST)


def _when(start):
    return start.strftime('%d %b %Y at %I:%M %p IST')


def _details(interview):
    mode = str(interview.interview_type or '').replace('_', ' ').title()
    rows = [("Mode", mode)]
    if interview.meeting_link:
        rows.append(("Meeting Link", interview.meeting_link))
    if interview.location:
        rows.append(("Location", interview.location))
    if interview.phone_number:
        rows.append(("Phone", interview.phone_number))
    return rows


def _send(to, subject, heading, paragraphs, rows, label, url):
    from ..api.email_utils import _render_black_bold_html, send_platform_email
    if not to:
        return
    plain = '\n\n'.join(p for p in paragraphs_plain(paragraphs)) + '\n\n' + '\n'.join(f"{k}: {v}" for k, v in rows) + f"\n\n{label}: {url}\n"
    html = _render_black_bold_html(heading=heading, body_paragraphs_html=paragraphs, details_rows=rows, cta_label=label, cta_url=url)
    _, error = send_platform_email(to, subject, plain, html_message=html)
    if error:
        print(f"[INTERVIEW REMINDER EMAIL ERROR] {to}: {error}")


def paragraphs_plain(paragraphs):
    import re
    return [re.sub(r'<[^>]+>', '', p) for p in paragraphs]


def send_due_reminders(now=None):
    """Sends every reminder that is due and returns how many interviews were reminded."""
    from ..api.email_utils import _resolve_frontend_origin
    from ..api.recruiter_settings import hr_wants
    from ..models import Interview, Notification

    now = now or timezone.now()
    today = now.astimezone(IST).date()
    candidates = Interview.objects.filter(
        status__in=(Interview.Status.SCHEDULED, Interview.Status.RESCHEDULED),
        scheduled_date__gte=today, scheduled_date__lte=today + timedelta(days=2),
    ).exclude(application__status__in=('REJECTED', 'WITHDRAWN')).select_related(
        'application__candidate__user', 'job__hr__user',
    )
    origin = _resolve_frontend_origin()
    reminded = 0
    for interview in candidates:
        start = _start(interview)
        if not now < start <= now + WINDOW or interview.updated_at > now - SETTLE:
            continue
        # Claiming the interview first keeps two servers from both sending.
        claimed = Interview.objects.filter(pk=interview.pk).exclude(reminded_for=start).update(reminded_for=start)
        if not claimed:
            continue
        reminded += 1
        job, hr = interview.job, interview.job.hr
        candidate = interview.application.candidate
        name = candidate.full_name or candidate.user.get_full_name() or 'the candidate'
        company = (hr.company_name or 'the company').strip()
        when, rows = _when(start), _details(interview)

        Notification.objects.create(
            user=candidate.user, notification_type='INTERVIEW_REMINDER',
            title=f"Interview reminder: {job.title}",
            message=f"Your interview with {company} is on {when}.",
            reference_type='Interview', reference_id=interview.id,
        )
        _send(
            candidate.user.email, f"Reminder: your interview for {job.title} is on {when}",
            "Your interview is coming up",
            [f"Hello <strong>{escape(name)}</strong>,",
             f"This is a reminder that your interview for <strong>{escape(job.title)}</strong> at "
             f"<strong>{escape(company)}</strong> is on <strong>{escape(when)}</strong>."],
            [("Job Title", job.title), ("Company", company), ("When", when)] + rows,
            "Open My Interviews", f"{origin}/candidate/interviews",
        )
        if hr_wants(hr, 'interview_reminders_in_app'):
            Notification.objects.create(
                user=hr.user, notification_type='INTERVIEW_REMINDER',
                title=f"Interview reminder: {job.title}",
                message=f"Interview with {name} is on {when}.",
                reference_type='Interview', reference_id=interview.id,
            )
        if hr_wants(hr, 'interview_reminders_email'):
            _send(
                (hr.company_email or hr.user.email or '').strip(), f"Reminder: interview with {name} is on {when}",
                "You have an interview coming up",
                [f"You have an interview with <strong>{escape(name)}</strong> for "
                 f"<strong>{escape(job.title)}</strong> on <strong>{escape(when)}</strong>."],
                [("Candidate", name), ("Job Title", job.title), ("When", when)] + rows,
                "Open Interviews", f"{origin}/recruiter/interviews",
            )
    remind_missing_links(now)
    return reminded


LINK_NUDGES = ((1, WINDOW), (2, timedelta(hours=1)))


def remind_missing_links(now=None):
    """Tells the recruiter when an online interview still has no meeting link, a day and an hour before."""
    from ..api.email_utils import _resolve_frontend_origin
    from ..api.recruiter_settings import hr_wants
    from ..models import Interview, Notification

    now = now or timezone.now()
    today = now.astimezone(IST).date()
    pending = Interview.objects.filter(
        status__in=(Interview.Status.SCHEDULED, Interview.Status.RESCHEDULED),
        interview_type=Interview.InterviewType.ONLINE,
        scheduled_date__gte=today, scheduled_date__lte=today + timedelta(days=2),
        link_reminder_stage__lt=2,
    ).filter(Q(meeting_link__isnull=True) | Q(meeting_link='')).exclude(
        application__status__in=('REJECTED', 'WITHDRAWN'),
    ).select_related('application__candidate__user', 'job__hr__user')
    origin = _resolve_frontend_origin()
    sent = 0
    for interview in pending:
        start = _start(interview)
        if start <= now:
            continue
        stage = max((n for n, window in LINK_NUDGES if start <= now + window), default=0)
        if stage <= interview.link_reminder_stage:
            continue
        # Claim the stage first so two servers do not both send it.
        claimed = Interview.objects.filter(pk=interview.pk, link_reminder_stage__lt=stage).update(link_reminder_stage=stage)
        if not claimed:
            continue
        sent += 1
        hr, job = interview.job.hr, interview.job
        candidate = interview.application.candidate
        name = candidate.full_name or candidate.user.get_full_name() or 'the candidate'
        when = _when(start)
        soon = 'in less than an hour' if stage == 2 else 'within 24 hours'
        text = f"The interview with {name} for {job.title} is {soon} ({when}) and has no meeting link yet. Add one so the candidate can join."
        if hr_wants(hr, 'interview_reminders_in_app'):
            Notification.objects.create(
                user=hr.user, notification_type='INTERVIEW_LINK_MISSING',
                title=f"Add a meeting link: {job.title}", message=text,
                reference_type='Interview', reference_id=interview.id,
            )
        if hr_wants(hr, 'interview_reminders_email'):
            _send(
                (hr.company_email or hr.user.email or '').strip(), f"Add a meeting link for your interview with {name}",
                "This interview has no meeting link",
                [escape(text)], [("Candidate", name), ("Job Title", job.title), ("When", when)],
                "Add the link", f"{origin}/recruiter/interviews",
            )
    return sent


def _run_in_background():
    try:
        send_due_reminders()
        from ..api.engagement import send_slot_reminders
        send_slot_reminders()
        from ..api.offers import expire_overdue_offers
        expire_overdue_offers()
        from .job_alerts import send_job_alerts
        send_job_alerts()
        from .profile_nudges import send_profile_nudges
        send_profile_nudges()
    except Exception as exc:  # never let a reminder problem reach a request
        print(f"[INTERVIEW REMINDER ERROR] {exc}")
    finally:
        close_old_connections()


def check_soon():
    """Starts a reminder check in the background, at most once every ten minutes."""
    global _last_check
    with _lock:
        if time.monotonic() - _last_check < CHECK_EVERY:
            return
        _last_check = time.monotonic()
    threading.Thread(target=_run_in_background, daemon=True).start()
