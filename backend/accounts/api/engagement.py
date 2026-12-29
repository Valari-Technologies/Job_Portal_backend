"""
Recruiter and candidate working on the same application: chat, one message to
many applicants, interview slots the candidate picks from, and job templates.
"""
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from django.db import transaction
from django.utils import timezone
from django.utils.html import escape
from rest_framework import permissions, status
from rest_framework.response import Response
from rest_framework.views import APIView

from ..models import (
    Application, ApplicationMessage, ApplicationStatusHistory, Interview,
    InterviewSlot, JobTemplate, Notification,
)
from ..services.reply_fill import fill
from .email_utils import (
    _render_black_bold_html, _resolve_frontend_origin,
    send_application_lifecycle_email, send_platform_email,
)
from .permissions import IsSuperAdminRole, IsCandidateRole, IsHRRole
from .recruiter_applications import MAX_BULK, _ids
from .recruiter_settings import hr_wants
from .views import _recruiter_applications, notify_super_admins_and_moderators

IST = ZoneInfo('Asia/Kolkata')
MAX_MESSAGE = 2000
MAX_SLOTS = 5
MAX_TEMPLATES = 30
# An interview can only be offered before one has happened or a decision is made.
SLOT_STATUSES = ('APPLIED', 'UNDER_REVIEW', 'SHORTLISTED')
ACTIVE_INTERVIEW = (Interview.Status.SCHEDULED, Interview.Status.RESCHEDULED)


def _bad(detail, code=status.HTTP_400_BAD_REQUEST):
    return Response({"detail": detail}, status=code)


def _clean_message(raw):
    text = str(raw or '').strip()
    if not text:
        return None, "Type a message first."
    if len(text) > MAX_MESSAGE:
        return None, f"Keep the message under {MAX_MESSAGE} characters."
    return text, None


def _with_people(queryset):
    return queryset.select_related('job', 'job__hr', 'job__hr__user', 'candidate', 'candidate__user')


def _candidate_application(user, pk):
    return _with_people(Application.objects.filter(pk=pk, candidate__user=user)).first()


def _company(app):
    return (getattr(app.job.hr, 'company_name', None) or 'Employer').strip()


def _person(user):
    profile = getattr(user, 'candidate_profile', None)
    return (getattr(profile, 'full_name', None) or user.get_full_name() or user.username).strip()


def _preview(text):
    return text[:120] + ('...' if len(text) > 120 else '')


# ---------------------------------------------------------------- chat

def _thread(app, viewer):
    """Messages oldest first. Opening the thread marks the other side's as read."""
    candidate_id = app.candidate.user_id
    viewer_is_candidate = viewer.id == candidate_id
    unread = app.messages.filter(is_read=False)
    # Each side only clears what the other side wrote.
    unread = unread.exclude(sender_id=candidate_id) if viewer_is_candidate else unread.filter(sender_id=candidate_id)
    unread.update(is_read=True)
    return [
        {
            "id": m.id,
            "text": m.message,
            "from": 'CANDIDATE' if m.sender_id == candidate_id else 'RECRUITER',
            "mine": (m.sender_id == candidate_id) == viewer_is_candidate,
            "created_at": m.created_at.isoformat(),
        }
        for m in app.messages.order_by('created_at', 'id')
    ]


def _send_from_recruiter(app, sender, text, request):
    """Save a recruiter message. Email only when nothing of theirs is waiting to be read."""
    text = fill(text, name=_person(app.candidate.user), job=app.job.title, company=_company(app))
    already_waiting = app.messages.filter(is_read=False).exclude(sender_id=app.candidate.user_id).exists()
    message = ApplicationMessage.objects.create(application=app, sender=sender, message=text)
    Notification.objects.create(
        user=app.candidate.user,
        notification_type='APPLICATION_MESSAGE_RECEIVED',
        title=f"New Message from Employer: {app.job.title}",
        message=_preview(text),
        reference_type='ApplicationMessage',
        reference_id=message.id,
    )
    if not already_waiting:
        transaction.on_commit(lambda: send_application_lifecycle_email(
            app, 'MESSAGE_RECEIVED', extra={'message_text': text}, request=request,
        ))
    return message


class RecruiterThreadView(APIView):
    permission_classes = (permissions.IsAuthenticated, IsHRRole | IsSuperAdminRole)

    def _app(self, request, pk):
        return _with_people(_recruiter_applications(request.user).filter(pk=pk)).first()

    def get(self, request, pk):
        app = self._app(request, pk)
        if app is None:
            return _bad("Application not found.", status.HTTP_404_NOT_FOUND)
        return Response({"messages": _thread(app, request.user)})

    def post(self, request, pk):
        app = self._app(request, pk)
        if app is None:
            return _bad("Application not found.", status.HTTP_404_NOT_FOUND)
        if app.status == 'WITHDRAWN':
            return _bad("The candidate withdrew this application.")
        text, problem = _clean_message(request.data.get('message'))
        if problem:
            return _bad(problem)
        with transaction.atomic():
            _send_from_recruiter(app, request.user, text, request)
        return Response({"messages": _thread(app, request.user)}, status=status.HTTP_201_CREATED)


class CandidateThreadView(APIView):
    permission_classes = (permissions.IsAuthenticated, IsCandidateRole)

    def get(self, request, pk):
        app = _candidate_application(request.user, pk)
        if app is None:
            return _bad("Application not found.", status.HTTP_404_NOT_FOUND)
        return Response({"messages": _thread(app, request.user)})

    def post(self, request, pk):
        app = _candidate_application(request.user, pk)
        if app is None:
            return _bad("Application not found.", status.HTTP_404_NOT_FOUND)
        if app.status == 'WITHDRAWN':
            return _bad("You withdrew this application.")
        text, problem = _clean_message(request.data.get('message'))
        if problem:
            return _bad(problem)
        ApplicationMessage.objects.create(application=app, sender=request.user, message=text)
        hr = app.job.hr
        if hr_wants(hr, 'new_applications_in_app'):
            Notification.objects.create(
                user=hr.user,
                notification_type='APPLICATION_MESSAGE_RECEIVED',
                title=f"Reply from {_person(request.user)}: {app.job.title}",
                message=_preview(text),
                reference_type='Application',
                reference_id=app.id,
            )
        return Response({"messages": _thread(app, request.user)}, status=status.HTTP_201_CREATED)


class RecruiterUnreadMessagesView(APIView):
    permission_classes = (permissions.IsAuthenticated, IsHRRole)

    def get(self, request):
        unread = {}
        rows = ApplicationMessage.objects.filter(
            application__job__hr__user=request.user, is_read=False, sender__role='CANDIDATE',
        ).values_list('application_id', flat=True)
        for app_id in rows:
            unread[str(app_id)] = unread.get(str(app_id), 0) + 1
        return Response({"unread": unread})


class RecruiterBulkMessageView(APIView):
    """The same message to several applicants; each gets it in their own thread."""
    permission_classes = (permissions.IsAuthenticated, IsHRRole | IsSuperAdminRole)

    def post(self, request):
        text, problem = _clean_message(request.data.get('message'))
        if problem:
            return _bad(problem)
        raw = request.data.get('ids')
        ids = _ids(raw) if isinstance(raw, list) else []
        if not ids:
            return _bad("Select at least one applicant.")
        if len(ids) > MAX_BULK:
            return _bad(f"Select at most {MAX_BULK} applicants at a time.")
        apps = list(_with_people(_recruiter_applications(request.user).filter(id__in=ids)))
        if not apps:
            return _bad("Application not found.", status.HTTP_404_NOT_FOUND)
        targets = [app for app in apps if app.status != 'WITHDRAWN']
        with transaction.atomic():
            for app in targets:
                _send_from_recruiter(app, request.user, text, request)
        return Response({"sent_count": len(targets), "skipped_count": len(apps) - len(targets)})


# ---------------------------------------------------------------- interview slots

def _slot_data(slot):
    return {
        "id": slot.id,
        "date": slot.scheduled_date.isoformat(),
        "time": slot.scheduled_time.strftime('%I:%M %p'),
        "interview_type": slot.interview_type,
        "location": slot.location,
    }


def _is_future(day, clock):
    return datetime.combine(day, clock, tzinfo=IST) > datetime.now(IST)


def _when(day, clock):
    return f"{day:%d %b %Y}, {clock:%I:%M %p}"


def _has_active_interview(app):
    return Interview.objects.filter(application=app, status__in=ACTIVE_INTERVIEW).exists()


def open_slots(app):
    """Slots the candidate can still take. Empty once an interview exists or a decision is made."""
    if app.status not in SLOT_STATUSES:
        return []
    slots = [
        slot for slot in app.interview_slots.all()
        if slot.status == InterviewSlot.Status.OPEN and _is_future(slot.scheduled_date, slot.scheduled_time)
    ]
    return [] if not slots or _has_active_interview(app) else slots


def _email_slots(app, slots, request):
    url = f"{_resolve_frontend_origin(request)}/candidate/applications"
    name = _person(app.candidate.user)
    company, title = _company(app), app.job.title
    times = [f"{s.scheduled_date:%d %b %Y}, {s.scheduled_time:%I:%M %p}" for s in slots]
    plain = (
        f"Hello {name},\n\n{company} would like to interview you for {title}. "
        "Pick the time that suits you:\n\n" + "\n".join(f"- {t}" for t in times)
        + f"\n\nChoose your slot: {url}\n\nBest regards,\nTN Jobz\n"
    )
    html = _render_black_bold_html(
        heading="Choose your interview time",
        body_paragraphs_html=[
            f"Hello <strong>{escape(name)}</strong>,",
            f"<strong>{escape(company)}</strong> would like to interview you for "
            f"<strong>{escape(title)}</strong>. Pick the time that suits you.",
        ],
        details_rows=[(f"Option {i}", t) for i, t in enumerate(times, 1)],
        cta_label="Choose Your Slot",
        cta_url=url,
    )
    hr_email = (app.job.hr.company_email or app.job.hr.user.email or '').strip()
    _sent, error = send_platform_email(
        app.candidate.user.email, f"TN Jobz: Choose your interview time for {title}",
        plain, html_message=html, reply_to=hr_email or None,
    )
    if error:
        print(f"[SLOT EMAIL ERROR] application {app.id}: {error}")


SLOT_REMINDER_AFTER = timedelta(days=3)
SLOT_REMINDER_GAP = timedelta(hours=24)


def _waiting_data(app):
    """The slots still waiting for the candidate, when they were sent and when the last reminder went."""
    slots = open_slots(app)
    return {
        "slots": [_slot_data(s) for s in slots],
        "offered_at": min((s.created_at for s in slots), default=None),
        "reminded_at": max((s.reminded_at for s in slots if s.reminded_at), default=None),
    }


def remind_about_slots(app, request=None):
    """Reminds the candidate to pick a time. Returns how many open times they still have to choose from."""
    slots = open_slots(app)
    if not slots:
        return 0
    InterviewSlot.objects.filter(pk__in=[s.pk for s in slots]).update(reminded_at=timezone.now())
    name = _person(app.candidate.user)
    company, title = _company(app), app.job.title
    Notification.objects.create(
        user=app.candidate.user,
        notification_type='INTERVIEW_SLOTS_REMINDER',
        title=f"Reminder: choose your interview time for {title}",
        message=f"{company} is waiting for you to pick an interview time. Open My Applications to choose one.",
        reference_type='Application',
        reference_id=app.id,
    )
    url = f"{_resolve_frontend_origin(request)}/candidate/applications"
    times = [f"{s.scheduled_date:%d %b %Y}, {s.scheduled_time:%I:%M %p}" for s in slots]
    plain = (
        f"Hello {name},\n\n{company} is still waiting for you to pick an interview time for {title}:\n\n"
        + "\n".join(f"- {t}" for t in times) + f"\n\nChoose your slot: {url}\n\nBest regards,\nTN Jobz\n"
    )
    html = _render_black_bold_html(
        heading="Reminder: choose your interview time",
        body_paragraphs_html=[
            f"Hello <strong>{escape(name)}</strong>,",
            f"<strong>{escape(company)}</strong> is still waiting for you to pick an interview time for "
            f"<strong>{escape(title)}</strong>.",
        ],
        details_rows=[(f"Option {i}", t) for i, t in enumerate(times, 1)],
        cta_label="Choose Your Slot",
        cta_url=url,
    )
    hr_email = (app.job.hr.company_email or app.job.hr.user.email or '').strip()
    _sent, error = send_platform_email(
        app.candidate.user.email, f"Reminder: choose your interview time for {title}",
        plain, html_message=html, reply_to=hr_email or None,
    )
    if error:
        print(f"[SLOT REMINDER EMAIL ERROR] application {app.id}: {error}")
    return len(slots)


def send_slot_reminders(now=None):
    """Reminds every candidate who has not picked a time 3 days after the times were offered (once)."""
    now = now or timezone.now()
    ids = InterviewSlot.objects.filter(
        status=InterviewSlot.Status.OPEN, reminded_at__isnull=True,
        created_at__lte=now - SLOT_REMINDER_AFTER,
    ).values_list('application_id', flat=True).distinct()
    sent = 0
    for app in _with_people(Application.objects.filter(id__in=list(ids))):
        if remind_about_slots(app):
            sent += 1
    return sent


class RecruiterInterviewSlotsRemindView(APIView):
    permission_classes = (permissions.IsAuthenticated, IsHRRole | IsSuperAdminRole)

    def post(self, request, pk):
        app = _with_people(_recruiter_applications(request.user).filter(pk=pk)).first()
        if app is None:
            return _bad("Application not found.", status.HTTP_404_NOT_FOUND)
        waiting = _waiting_data(app)
        if not waiting["slots"]:
            return _bad("There are no offered times waiting for this candidate.")
        last = waiting["reminded_at"]
        if last and timezone.now() - last < SLOT_REMINDER_GAP:
            return _bad("The candidate was reminded in the last 24 hours. Please wait before sending another reminder.")
        remind_about_slots(app, request)
        return Response(_waiting_data(app))


class RecruiterInterviewSlotsView(APIView):
    permission_classes = (permissions.IsAuthenticated, IsHRRole | IsSuperAdminRole)

    def _app(self, request, pk):
        return _with_people(_recruiter_applications(request.user).filter(pk=pk)).first()

    def get(self, request, pk):
        app = self._app(request, pk)
        if app is None:
            return _bad("Application not found.", status.HTTP_404_NOT_FOUND)
        return Response(_waiting_data(app))

    def post(self, request, pk):
        app = self._app(request, pk)
        if app is None:
            return _bad("Application not found.", status.HTTP_404_NOT_FOUND)
        if app.status not in SLOT_STATUSES:
            return _bad("Interview times can be offered only to applied, under review or shortlisted candidates.")
        if _has_active_interview(app):
            return _bad("An interview is already scheduled for this application.")

        data = request.data
        kind = str(data.get('interview_type') or 'ONLINE').upper()
        if kind not in Interview.InterviewType.values:
            return _bad("Choose Online, Phone or In Person.")
        rows = data.get('slots')
        if not isinstance(rows, list) or not 1 <= len(rows) <= MAX_SLOTS:
            return _bad(f"Offer between 1 and {MAX_SLOTS} time slots.")
        times = []
        for number, row in enumerate(rows, 1):
            try:
                day = datetime.strptime(str(row.get('date')), '%Y-%m-%d').date()
                clock = datetime.strptime(str(row.get('time')), '%H:%M').time()
            except (ValueError, AttributeError):
                return _bad(f"Time slot {number} needs both a date and a time.")
            if not _is_future(day, clock):
                return _bad(
                    f"Time slot {number} ({_when(day, clock)}) has already passed. "
                    "Choose a later date or time (Indian time)."
                )
            if (day, clock) in times:
                return _bad(f"Time slot {number} is the same as time slot {times.index((day, clock)) + 1}. Choose a different time.")
            times.append((day, clock))

        extra = {
            'location': str(data.get('location') or '').strip()[:255],
            'meeting_link': str(data.get('meeting_link') or '').strip()[:255],
            'phone_number': str(data.get('phone_number') or '').strip()[:20],
            'notes': str(data.get('notes') or '').strip()[:1000],
        }
        if extra['meeting_link'] and not extra['meeting_link'].lower().startswith(('http://', 'https://')):
            return _bad("The meeting link must start with http:// or https://.")
        with transaction.atomic():
            app.interview_slots.filter(status=InterviewSlot.Status.OPEN).update(status=InterviewSlot.Status.CANCELLED)
            slots = [
                InterviewSlot.objects.create(
                    application=app, created_by=request.user, scheduled_date=day,
                    scheduled_time=clock, interview_type=kind, **extra,
                )
                for day, clock in sorted(times)
            ]
            Notification.objects.create(
                user=app.candidate.user,
                notification_type='INTERVIEW_SLOTS_OFFERED',
                title=f"Choose your interview time: {app.job.title}",
                message=f"{_company(app)} offered {len(slots)} interview time(s). Open My Applications to pick one.",
                reference_type='Application',
                reference_id=app.id,
            )
            transaction.on_commit(lambda: _email_slots(app, slots, request))
        return Response(_waiting_data(app), status=status.HTTP_201_CREATED)

    def delete(self, request, pk):
        app = self._app(request, pk)
        if app is None:
            return _bad("Application not found.", status.HTTP_404_NOT_FOUND)
        app.interview_slots.filter(status=InterviewSlot.Status.OPEN).update(status=InterviewSlot.Status.CANCELLED)
        return Response({"slots": []})


class CandidateEngagementView(APIView):
    """Per application: unread recruiter messages and the slots waiting for a choice."""
    permission_classes = (permissions.IsAuthenticated, IsCandidateRole)

    def get(self, request):
        apps = Application.objects.filter(candidate__user=request.user).prefetch_related('messages', 'interview_slots', 'offers')
        return Response({"applications": {
            str(app.id): {
                "unread": sum(1 for m in app.messages.all() if not m.is_read and m.sender_id != request.user.id),
                "slots": [_slot_data(s) for s in open_slots(app)],
                "offer": _latest_offer_data(app),
            }
            for app in apps
        }})


def _latest_offer_data(app):
    from .offers import offer_summary
    return offer_summary(app)


class CandidateBookSlotView(APIView):
    permission_classes = (permissions.IsAuthenticated, IsCandidateRole)

    def post(self, request, pk):
        with transaction.atomic():
            slot = InterviewSlot.objects.filter(pk=pk, application__candidate__user=request.user).first()
            if slot is None:
                return _bad("Slot not found.", status.HTTP_404_NOT_FOUND)
            # Lock the application so two clicks cannot book two interviews.
            Application.objects.select_for_update().get(pk=slot.application_id)
            app = _candidate_application(request.user, slot.application_id)
            slot.refresh_from_db()
            if slot.id not in [s.id for s in open_slots(app)]:
                return _bad("This time is no longer available.", status.HTTP_409_CONFLICT)
            hr = app.job.hr
            if Interview.objects.filter(
                job__hr=hr, scheduled_date=slot.scheduled_date,
                scheduled_time=slot.scheduled_time, status__in=ACTIVE_INTERVIEW,
            ).exists():
                slot.status = InterviewSlot.Status.CANCELLED
                slot.save(update_fields=['status'])
                return _bad("That time was just taken. Please pick another one.", status.HTTP_409_CONFLICT)

            interview = Interview.objects.create(
                application=app, job=app.job, scheduled_by=slot.created_by,
                interview_type=slot.interview_type, scheduled_date=slot.scheduled_date,
                scheduled_time=slot.scheduled_time, location=slot.location,
                meeting_link=slot.meeting_link,
                phone_number=slot.phone_number or (app.candidate.phone or ''),
                notes=slot.notes,
            )
            app.status = Application.Status.INTERVIEW
            app.save(update_fields=['status', 'updated_at'])
            slot.status = InterviewSlot.Status.BOOKED
            slot.save(update_fields=['status'])
            InterviewSlot.objects.filter(application=app, status=InterviewSlot.Status.OPEN).update(
                status=InterviewSlot.Status.CANCELLED)
            when = f"{slot.scheduled_date:%d %b %Y} at {slot.scheduled_time:%I:%M %p}"
            ApplicationStatusHistory.objects.create(
                application=app, status='INTERVIEW', changed_by=request.user,
                notes=f"Candidate chose the interview time {when}.",
            )
            name = _person(request.user)
            if hr_wants(hr, 'new_applications_in_app'):
                Notification.objects.create(
                    user=hr.user, notification_type='INTERVIEW_SCHEDULED',
                    title=f"Interview time chosen: {app.job.title}",
                    message=f"{name} chose {when}.",
                    reference_type='Interview', reference_id=interview.id,
                )
            notify_super_admins_and_moderators(
                notification_type='INTERVIEW_SCHEDULED',
                title=f"Interview Scheduled for {app.job.title}",
                message=f"{name} booked an interview with '{_company(app)}' on {when}.",
                reference_type='Interview', reference_id=interview.id, hr_user=hr.user,
            )

            def emails():
                send_application_lifecycle_email(app, 'INTERVIEW_SCHEDULED', extra={'interview': interview}, request=request)
                to = (hr.company_email or hr.user.email or '').strip()
                if to:
                    text = f"{name} chose {when} for the {app.job.title} interview."
                    send_platform_email(
                        to, f"TN Jobz: Interview time chosen for {app.job.title}", text,
                        html_message=_render_black_bold_html(
                            heading="Interview time chosen", body_paragraphs_html=[escape(text)],
                        ),
                    )

            transaction.on_commit(emails)
        return Response({"interview_id": interview.id, "status": "INTERVIEW"}, status=status.HTTP_201_CREATED)


# ---------------------------------------------------------------- job templates

class JobTemplateListView(APIView):
    permission_classes = (permissions.IsAuthenticated, IsHRRole)

    def get(self, request):
        rows = JobTemplate.objects.filter(hr__user=request.user)
        return Response({"templates": [{"id": t.id, "name": t.name, "form": t.form} for t in rows]})

    def post(self, request):
        hr = getattr(request.user, 'hr_profile', None)
        if hr is None:
            return _bad("HR profile required.", status.HTTP_403_FORBIDDEN)
        name = str(request.data.get('name') or '').strip()[:80]
        form = request.data.get('form')
        if not name:
            return _bad("Give the template a name.")
        if not isinstance(form, dict) or not str(form.get('title') or '').strip():
            return _bad("The job needs a title before it can be saved as a template.")
        if len(str(form)) > 30000:
            return _bad("This job is too large to save as a template.")
        if JobTemplate.objects.filter(hr=hr, name__iexact=name).exists():
            return _bad("You already have a template with this name.")
        if JobTemplate.objects.filter(hr=hr).count() >= MAX_TEMPLATES:
            return _bad(f"You can keep up to {MAX_TEMPLATES} templates. Delete one first.")
        # A deadline belongs to one posting, not to the template.
        template = JobTemplate.objects.create(hr=hr, name=name, form={**form, 'deadline': ''})
        return Response({"id": template.id, "name": template.name}, status=status.HTTP_201_CREATED)


class JobTemplateDetailView(APIView):
    permission_classes = (permissions.IsAuthenticated, IsHRRole)

    def delete(self, request, pk):
        deleted, _ = JobTemplate.objects.filter(pk=pk, hr__user=request.user).delete()
        if not deleted:
            return _bad("Template not found.", status.HTTP_404_NOT_FOUND)
        return Response(status=status.HTTP_204_NO_CONTENT)
