"""
Telling applicants who are still waiting that a job has closed.

Used when the recruiter closes a job and when its last opening is filled. A
deadline passing says nothing, as the recruiter may still be reviewing.
"""
import threading

from django.db import connection, transaction
from django.utils.html import escape

NOTIFICATION = 'APPLICATION_JOB_CLOSED'
# Selected, hired, rejected and withdrawn people have already had their answer.
WAITING = ('APPLIED', 'UNDER_REVIEW', 'SHORTLISTED', 'INTERVIEW')


def waiting_applications(job):
    from ..models import Application, Offer

    return (
        Application.objects.filter(job=job, status__in=WAITING, candidate__user__is_active=True)
        .exclude(offers__status__in=[Offer.Status.PENDING, Offer.Status.ACCEPTED])
        .select_related('candidate', 'candidate__user')
    )


def inform_waiting_applicants(job, request=None):
    """Notifies and emails each waiting applicant once. Returns how many."""
    from ..api.email_utils import _resolve_frontend_origin
    from ..models import Notification

    applications = list(waiting_applications(job))
    told = set(Notification.objects.filter(
        notification_type=NOTIFICATION, reference_id__in=[a.id for a in applications],
    ).values_list('reference_id', flat=True))
    applications = [a for a in applications if a.id not in told]
    if not applications:
        return 0

    company = (job.hr.company_name or 'The employer').strip()
    Notification.objects.bulk_create([
        Notification(
            user=app.candidate.user, notification_type=NOTIFICATION,
            title=f"Job closed: {job.title}",
            message=f"{job.title} at {company} is now closed. Thank you for applying.",
            reference_type='Application', reference_id=app.id,
        )
        for app in applications
    ])
    origin = _resolve_frontend_origin(request)
    people = [
        (a.candidate.user.email, a.candidate.full_name or a.candidate.user.get_full_name() or 'there')
        for a in applications
    ]
    title = job.title
    # Sent after replying: one call per candidate is too slow to make a recruiter wait for.
    transaction.on_commit(
        lambda: threading.Thread(target=_send_emails, args=(people, title, company, origin)).start()
    )
    return len(applications)


def _send_emails(people, title, company, origin):
    from ..api.email_utils import _render_black_bold_html, send_platform_email

    url = f"{origin}/candidate/jobs"
    try:
        for email, name in people:
            plain = (
                f"Hello {name},\n\n{title} at {company} is now closed. Thank you for applying.\n\n"
                f"Find other jobs: {url}\n\nBest regards,\nTN Jobz\n"
            )
            html = _render_black_bold_html(
                heading="This job is now closed",
                body_paragraphs_html=[
                    f"Hello <strong>{escape(name)}</strong>,",
                    f"<strong>{escape(title)}</strong> at <strong>{escape(company)}</strong> is now closed. "
                    "Thank you for applying.",
                ],
                cta_label="Find Other Jobs", cta_url=url,
            )
            _sent, error = send_platform_email(
                email, f"TN Jobz: {title} at {company} is now closed", plain, html_message=html,
            )
            if error:
                print(f"[JOB CLOSED EMAIL ERROR] {title}: {error}")
    finally:
        connection.close()
