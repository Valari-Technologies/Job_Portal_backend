"""
Job offers: a recruiter sends one to a candidate they want to hire, and the
candidate accepts or declines it. Accepting moves the application to Offer
Accepted; declining ends the candidate's application.
"""
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo

from django.db import transaction
from django.utils import timezone
from django.utils.html import escape
from rest_framework import permissions, status
from rest_framework.response import Response
from rest_framework.views import APIView

from ..models import Application, ApplicationActivity, ApplicationStatusHistory, Job, Notification, Offer
from ..services.job_closed import inform_waiting_applicants
from .email_utils import (
    _render_black_bold_html, _resolve_frontend_origin,
    send_application_lifecycle_email, send_platform_email,
)
from .permissions import IsSuperAdminRole, IsCandidateRole, IsHRRole
from .engagement import _bad, _company, _person, _with_people
from .views import _change_application_status, _recruiter_applications, notify_super_admins_and_moderators

IST = ZoneInfo('Asia/Kolkata')
# An offer can follow the stages where a hiring decision is made.
OFFER_FROM = ('SHORTLISTED', 'INTERVIEW', 'SELECTED')
PERIODS = {'PER_MONTH': 'per month', 'PER_YEAR': 'per year'}
MAX_SALARY = Decimal('1000000000')
MAX_NOTE = 1000
OPENINGS_LABEL = 'Number of Openings:'
MAX_OPENINGS = 10000


def today():
    return datetime.now(IST).date()


def effective_status(offer):
    """A pending offer past its last date counts as expired."""
    if offer.status == Offer.Status.PENDING and offer.expires_on and offer.expires_on < today():
        return Offer.Status.EXPIRED
    return offer.status


def _indian(amount):
    """Groups digits the Indian way: 1,25,000."""
    digits = f"{int(round(amount)):d}"
    if len(digits) <= 3:
        return digits
    head, tail = digits[:-3], digits[-3:]
    groups = []
    while len(head) > 2:
        groups.insert(0, head[-2:])
        head = head[:-2]
    if head:
        groups.insert(0, head)
    return ','.join(groups + [tail])


def money(offer):
    return f"₹{_indian(offer.salary)} {PERIODS.get(offer.salary_period, '')}".strip()


def offer_data(offer):
    return {
        "id": offer.id,
        "application_id": offer.application_id,
        "designation": offer.designation,
        "salary": float(offer.salary),
        "salary_period": offer.salary_period,
        "salary_text": money(offer),
        "joining_date": offer.joining_date.isoformat(),
        "expires_on": offer.expires_on.isoformat() if offer.expires_on else None,
        "note": offer.note,
        "status": effective_status(offer),
        "decline_reason": offer.decline_reason,
        "created_at": offer.created_at.isoformat(),
        "responded_at": offer.responded_at.isoformat() if offer.responded_at else None,
    }


def latest_offer(app):
    """The newest offer of an application, or None. Works with prefetched offers."""
    offers = list(app.offers.all())
    return max(offers, key=lambda o: o.id) if offers else None


def offer_summary(app):
    offer = latest_offer(app)
    return offer_data(offer) if offer else None


def job_openings(job):
    """How many people the job wants to hire. The job form keeps it as a line in the requirements."""
    for line in (job.requirements or '').splitlines():
        if line.startswith(OPENINGS_LABEL):
            raw = line[len(OPENINGS_LABEL):].strip()
            if raw.isdigit() and int(raw) >= 1:
                return min(int(raw), MAX_OPENINGS)
    return 1


def seat_counts(job):
    """Openings, offers accepted, offers still waiting for an answer, and openings left to offer."""
    accepted = waiting = 0
    for offer in Offer.objects.filter(application__job=job, status__in=(Offer.Status.ACCEPTED, Offer.Status.PENDING)):
        state = effective_status(offer)
        accepted += state == Offer.Status.ACCEPTED
        waiting += state == Offer.Status.PENDING
    total = job_openings(job)
    return {"total": total, "accepted": accepted, "waiting": waiting, "left": max(0, total - accepted - waiting)}


def _hr_email(app):
    hr = app.job.hr
    return (hr.company_email or hr.user.email or '').strip()


def _offer_block_reason(app):
    if app.status not in OFFER_FROM:
        return "An offer can be sent to shortlisted, interviewed or selected candidates."
    offers = list(app.offers.all())
    if any(o.status == Offer.Status.ACCEPTED for o in offers):
        return "This candidate has already accepted an offer."
    if any(effective_status(o) == Offer.Status.PENDING for o in offers):
        return "An offer is already waiting for the candidate's answer."
    seats = seat_counts(app.job)
    if seats["left"] == 0:
        return (
            f"All {seats['total']} opening(s) are taken: {seats['accepted']} accepted and {seats['waiting']} waiting for an answer. "
            "If a candidate declines or an offer expires or is withdrawn, you can offer the next candidate."
        )
    return None


def _parse(data, app):
    """Returns (clean fields, error)."""
    try:
        salary = Decimal(str(data.get('salary')).strip())
        if not 0 < salary <= MAX_SALARY:
            raise InvalidOperation
    except (InvalidOperation, ValueError, TypeError):
        return None, "Enter the offered salary as a number."
    period = str(data.get('salary_period') or 'PER_MONTH').upper()
    if period not in PERIODS:
        return None, "Choose whether the salary is per month or per year."

    def day(name, label, required):
        raw = str(data.get(name) or '').strip()
        if not raw:
            return (None, f"Choose the {label}.") if required else (None, None)
        try:
            return datetime.strptime(raw, '%Y-%m-%d').date(), None
        except ValueError:
            return None, f"The {label} is not a valid date."

    joining, error = day('joining_date', 'joining date', True)
    if error:
        return None, error
    if joining < today():
        return None, "The joining date cannot be in the past."
    expires, error = day('expires_on', 'offer expiry date', False)
    if error:
        return None, error
    if expires and (expires < today() or expires > joining):
        return None, "The offer must expire between today and the joining date."
    note = str(data.get('note') or '').strip()
    if len(note) > MAX_NOTE:
        return None, f"Keep the note under {MAX_NOTE} characters."
    designation = str(data.get('designation') or '').strip() or app.job.title
    if len(designation) > 150:
        return None, "Keep the designation under 150 characters."
    return {
        "designation": designation, "salary": salary, "salary_period": period,
        "joining_date": joining, "expires_on": expires, "note": note,
    }, None


def _email_offer(app, offer, request):
    name, company = _person(app.candidate.user), _company(app)
    url = f"{_resolve_frontend_origin(request)}/candidate/applications"
    rows = [
        ("Job Title", offer.designation), ("Company", company), ("Salary", money(offer)),
        ("Joining Date", f"{offer.joining_date:%d %b %Y}"),
        ("Reply Before", f"{offer.expires_on:%d %b %Y}" if offer.expires_on else ''),
    ]
    plain = (
        f"Hello {name},\n\nCongratulations! {company} is offering you the position of {offer.designation}.\n\n"
        + '\n'.join(f"{k}: {v}" for k, v in rows if v)
        + (f"\n\nMessage from the recruiter: {offer.note}" if offer.note else '')
        + f"\n\nAccept or decline the offer: {url}\n\nBest regards,\nTN Jobz\n"
    )
    paragraphs = [
        f"Hello <strong>{escape(name)}</strong>,",
        f"Congratulations! <strong>{escape(company)}</strong> is offering you the position of "
        f"<strong>{escape(offer.designation)}</strong>.",
    ]
    if offer.note:
        paragraphs.append(f"<strong>Message from the recruiter:</strong> {escape(offer.note)}")
    html = _render_black_bold_html(
        heading="You have a job offer", body_paragraphs_html=paragraphs, details_rows=rows,
        cta_label="Review and Respond", cta_url=url,
    )
    _sent, error = send_platform_email(
        app.candidate.user.email, f"TN Jobz: Job offer from {company} for {offer.designation}",
        plain, html_message=html, reply_to=_hr_email(app) or None,
    )
    if error:
        print(f"[OFFER EMAIL ERROR] application {app.id}: {error}")


def _email_recruiter(app, subject, heading, line, rows, request):
    to = _hr_email(app)
    if not to:
        return
    url = f"{_resolve_frontend_origin(request)}/recruiter/applications"
    plain = f"{line}\n\n" + '\n'.join(f"{k}: {v}" for k, v in rows if v) + f"\n\nOpen applications: {url}\n"
    html = _render_black_bold_html(
        heading=heading, body_paragraphs_html=[escape(line)], details_rows=rows,
        cta_label="Open Applications", cta_url=url,
    )
    _sent, error = send_platform_email(to, subject, plain, html_message=html)
    if error:
        print(f"[OFFER EMAIL ERROR] recruiter of application {app.id}: {error}")


class RecruiterOfferView(APIView):
    """GET the offers of an application, POST to send one, DELETE to withdraw the waiting one."""
    permission_classes = (permissions.IsAuthenticated, IsHRRole | IsSuperAdminRole)

    def _app(self, request, pk):
        return _with_people(_recruiter_applications(request.user).filter(pk=pk)).prefetch_related('offers').first()

    def get(self, request, pk):
        app = self._app(request, pk)
        if app is None:
            return _bad("Application not found.", status.HTTP_404_NOT_FOUND)
        reason = _offer_block_reason(app)
        job = app.job
        return Response({
            "offers": [offer_data(o) for o in app.offers.all()],
            "can_offer": reason is None,
            "reason": reason or '',
            "openings": seat_counts(job),
            "job": {
                "title": job.title,
                "salary_min": float(job.salary_min) if job.salary_min else None,
                "salary_max": float(job.salary_max) if job.salary_max else None,
                "salary_period": job.salary_period or 'PER_MONTH',
            },
        })

    def post(self, request, pk):
        with transaction.atomic():
            # Lock the job first, then the application: offers for different candidates
            # of one job must not both take the last opening.
            visible = _recruiter_applications(request.user).filter(pk=pk).first()
            if visible is None:
                return _bad("Application not found.", status.HTTP_404_NOT_FOUND)
            Job.objects.select_for_update().filter(pk=visible.job_id).first()
            Application.objects.select_for_update().filter(pk=pk).first()
            app = self._app(request, pk)
            reason = _offer_block_reason(app)
            if reason:
                return _bad(reason)
            fields, error = _parse(request.data, app)
            if error:
                return _bad(error)
            # An unanswered offer past its date is closed for good before the new one starts.
            app.offers.filter(status=Offer.Status.PENDING).update(status=Offer.Status.EXPIRED)
            offer = Offer.objects.create(application=app, created_by=request.user, **fields)
            if app.status != 'SELECTED':
                _change_application_status(app, 'SELECTED', request.user)
            company = _company(app)
            Notification.objects.create(
                user=app.candidate.user, notification_type='OFFER_RECEIVED',
                title=f"Job offer: {offer.designation}",
                message=f"{company} sent you a job offer. Open My Applications to accept or decline.",
                reference_type='Application', reference_id=app.id,
            )
            notify_super_admins_and_moderators(
                notification_type='OFFER_SENT', title=f"Offer sent: {offer.designation}",
                message=f"{company} sent a job offer to {_person(app.candidate.user)} for '{app.job.title}'.",
                reference_type='Application', reference_id=app.id, hr_user=app.job.hr.user,
            )
            transaction.on_commit(lambda: _email_offer(app, offer, request))
        return Response({"offer": offer_data(offer), "status": app.status}, status=status.HTTP_201_CREATED)

    def delete(self, request, pk):
        with transaction.atomic():
            app = self._app(request, pk)
            if app is None:
                return _bad("Application not found.", status.HTTP_404_NOT_FOUND)
            offer = next((o for o in app.offers.all() if effective_status(o) == Offer.Status.PENDING), None)
            if offer is None:
                return _bad("There is no offer waiting for an answer.")
            offer.status = Offer.Status.WITHDRAWN
            offer.save(update_fields=['status'])
            Notification.objects.create(
                user=app.candidate.user, notification_type='OFFER_WITHDRAWN',
                title=f"Offer withdrawn: {offer.designation}",
                message=f"{_company(app)} withdrew the job offer.",
                reference_type='Application', reference_id=app.id,
            )
        return Response({"offer": offer_data(offer)})


class CandidateOfferRespondView(APIView):
    permission_classes = (permissions.IsAuthenticated, IsCandidateRole)

    def post(self, request, pk):
        action = str(request.data.get('action') or '').lower()
        if action not in ('accept', 'decline'):
            return _bad("Choose accept or decline.")
        reason = str(request.data.get('reason') or '').strip()
        if len(reason) > MAX_NOTE:
            return _bad(f"Keep the reason under {MAX_NOTE} characters.")
        with transaction.atomic():
            mine = Offer.objects.filter(pk=pk, application__candidate__user=request.user).select_related('application').first()
            if mine is None:
                return _bad("Offer not found.", status.HTTP_404_NOT_FOUND)
            Job.objects.select_for_update().filter(pk=mine.application.job_id).first()
            Offer.objects.select_for_update().filter(pk=pk).first()
            offer = Offer.objects.select_related(
                'application__job__hr__user', 'application__candidate__user',
            ).get(pk=pk)
            app = offer.application
            current = effective_status(offer)
            if current == Offer.Status.EXPIRED:
                return _bad("This offer has expired. Ask the recruiter to send a new one.")
            if current != Offer.Status.PENDING or app.status == 'WITHDRAWN':
                return _bad("This offer is no longer open.")

            name, company = _person(request.user), _company(app)
            offer.responded_at = timezone.now()
            if action == 'accept':
                offer.status, new_status = Offer.Status.ACCEPTED, 'ACCEPTED'
                note = "Candidate accepted the job offer."
                title, text = f"Offer accepted: {app.job.title}", f"{name} accepted your offer."
                kind = 'OFFER_ACCEPTED'
            else:
                offer.status, new_status = Offer.Status.DECLINED, 'WITHDRAWN'
                offer.decline_reason = reason
                note = "Candidate declined the job offer." + (f" Reason: {reason}" if reason else '')
                title, text = f"Offer declined: {app.job.title}", f"{name} declined your offer."
                kind = 'OFFER_DECLINED'
            offer.save(update_fields=['status', 'decline_reason', 'responded_at'])

            app.status = new_status
            app.save(update_fields=['status', 'updated_at'])
            ApplicationStatusHistory.objects.create(
                application=app, status=new_status, changed_by=request.user, notes=note,
            )
            if action == 'accept':
                ApplicationActivity.objects.create(
                    application=app, performed_by=request.user,
                    action=ApplicationActivity.Action.ACCEPTED, remarks=note,
                )
            job = app.job
            filled = False
            extra_line = ''
            if action == 'accept':
                seats = seat_counts(job)
                if seats["accepted"] >= seats["total"]:
                    filled = True
                    extra_line = f" All {seats['total']} opening(s) are filled, so the job was closed."
                    if job.status in (Job.Status.PUBLISHED, Job.Status.PENDING_REVIEW):
                        job.status = Job.Status.CLOSED
                        job.closed_at = timezone.now()
                        job.save(update_fields=['status', 'closed_at', 'updated_at'])
                        inform_waiting_applicants(job, request)
                else:
                    extra_line = f" {seats['left']} opening(s) left to offer."
            else:
                extra_line = " That opening is free again, so you can offer the next candidate."
            Notification.objects.create(
                user=job.hr.user, notification_type=kind, title=title,
                message=text + (f" Reason: {reason}." if reason and action == 'decline' else '') + extra_line,
                reference_type='Application', reference_id=app.id,
            )
            notify_super_admins_and_moderators(
                notification_type=kind, title=title,
                message=f"{text} ({job.hr.company_name or job.hr.user.email})",
                reference_type='Application', reference_id=app.id, hr_user=job.hr.user,
            )
            if filled:
                Notification.objects.create(
                    user=job.hr.user, notification_type='JOB_FILLED', title=f"All openings filled: {job.title}",
                    message=f"Every opening of {job.title} has an accepted offer. The job was closed.",
                    reference_type='Job', reference_id=job.id,
                )

            def emails():
                rows = [("Candidate", name), ("Job Title", offer.designation), ("Salary", money(offer)),
                        ("Joining Date", f"{offer.joining_date:%d %b %Y}"),
                        ("Reason", reason if action == 'decline' else '')]
                _email_recruiter(app, f"TN Jobz: {title}", title, (text + extra_line).strip(), rows, request)
                if action == 'accept':
                    send_application_lifecycle_email(app, 'STATUS_UPDATED', extra={'status': 'ACCEPTED'}, request=request)
            transaction.on_commit(emails)
        return Response({"offer": offer_data(offer), "status": new_status})


def expire_overdue_offers():
    """
    Closes offers whose reply date has passed and tells both sides. Run by the
    background check, so the opening becomes free for the next candidate.
    Returns how many offers were expired.
    """
    expired = 0
    overdue = Offer.objects.filter(status=Offer.Status.PENDING, expires_on__lt=today()).select_related(
        'application__job__hr__user', 'application__candidate__user',
    )
    for offer in overdue:
        # Claiming the offer first keeps two servers from both announcing it.
        if not Offer.objects.filter(pk=offer.pk, status=Offer.Status.PENDING).update(status=Offer.Status.EXPIRED):
            continue
        expired += 1
        app, job = offer.application, offer.application.job
        name, company = _person(app.candidate.user), _company(app)
        Notification.objects.create(
            user=job.hr.user, notification_type='OFFER_EXPIRED',
            title=f"Offer expired: {job.title}",
            message=f"{name} did not answer the offer in time. That opening is free again, so you can offer the next candidate.",
            reference_type='Application', reference_id=app.id,
        )
        Notification.objects.create(
            user=app.candidate.user, notification_type='OFFER_EXPIRED',
            title=f"Offer expired: {offer.designation}",
            message=f"The job offer from {company} expired because it was not answered in time.",
            reference_type='Application', reference_id=app.id,
        )
        _email_recruiter(
            app, f"TN Jobz: Offer to {name} expired", "An offer expired",
            f"{name} did not answer the offer for {job.title} in time. That opening is free again.",
            [("Candidate", name), ("Job Title", job.title), ("Salary", money(offer))], None,
        )
    return expired
