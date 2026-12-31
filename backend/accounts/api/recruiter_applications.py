"""Recruiter actions on applicants: notes, bulk status change and Excel export."""
import threading

from django.db import connection, transaction
from django.http import HttpResponse
from django.utils import timezone
from rest_framework import permissions, status
from rest_framework.response import Response
from rest_framework.views import APIView

from ..models import Application, ApplicationNote
from ..services.application_rules import RECRUITER_MOVES
from ..services.applications_export import build_applications_workbook
from .email_utils import send_application_lifecycle_email
from .permissions import IsSuperAdminRole, IsHRRole
from .views import _change_application_status, _recruiter_applications, application_note_data

MAX_NOTE_LENGTH = 2000
MAX_BULK = 100

# Bulk action -> the statuses it may be applied to, taken from the same rules the board and
# the single-application change use. Anything else is skipped, so a bulk click cannot undo a
# selection or pull back a scheduled interview. Selecting and scheduling interviews need
# their own steps, so they are not bulk actions.
BULK_TARGETS = ('UNDER_REVIEW', 'SHORTLISTED', 'REJECTED')
BULK_ALLOWED_FROM = {
    target: {current for current, moves in RECRUITER_MOVES.items() if target in moves}
    for target in BULK_TARGETS
}


def _ids(values):
    ids = []
    for value in values:
        try:
            ids.append(int(value))
        except (TypeError, ValueError):
            pass
    return ids


class RecruiterApplicationNoteView(APIView):
    """Save a private note. The candidate is not told and cannot read it."""
    permission_classes = (permissions.IsAuthenticated, IsHRRole | IsSuperAdminRole)

    def post(self, request, pk):
        try:
            app = _recruiter_applications(request.user).get(pk=pk)
        except Application.DoesNotExist:
            return Response({"detail": "Application not found."}, status=status.HTTP_404_NOT_FOUND)

        text = str(request.data.get('text') or '').strip()
        if not text:
            return Response({"detail": "Write a note first."}, status=status.HTTP_400_BAD_REQUEST)
        if len(text) > MAX_NOTE_LENGTH:
            return Response(
                {"detail": f"A note can be at most {MAX_NOTE_LENGTH} characters."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        note = ApplicationNote.objects.create(application=app, author=request.user, text=text)
        return Response(application_note_data(note), status=status.HTTP_201_CREATED)


def _send_status_emails(apps, new_status, request):
    """
    Send the emails after replying: one webhook call per candidate is too slow
    to make a recruiter wait for when many are selected.
    """
    def send():
        try:
            for app in apps:
                send_application_lifecycle_email(
                    app, 'STATUS_UPDATED', extra={'status': new_status}, request=request,
                )
        finally:
            connection.close()

    threading.Thread(target=send).start()


class RecruiterApplicationBulkStatusView(APIView):
    """Move several applicants to Under Review, Shortlisted or Rejected at once."""
    permission_classes = (permissions.IsAuthenticated, IsHRRole | IsSuperAdminRole)

    def post(self, request):
        new_status = request.data.get('status')
        if new_status not in BULK_ALLOWED_FROM:
            return Response({"detail": "Status must be UNDER_REVIEW, SHORTLISTED or REJECTED."}, status=status.HTTP_400_BAD_REQUEST)

        raw_ids = request.data.get('ids')
        ids = _ids(raw_ids) if isinstance(raw_ids, list) else []
        if not ids:
            return Response({"detail": "Select at least one applicant."}, status=status.HTTP_400_BAD_REQUEST)
        if len(ids) > MAX_BULK:
            return Response(
                {"detail": f"Select at most {MAX_BULK} applicants at a time."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        apps = list(
            _recruiter_applications(request.user)
            .filter(id__in=ids)
            .select_related('job', 'job__hr', 'job__hr__user', 'candidate', 'candidate__user')
        )
        if not apps:
            return Response({"detail": "Application not found."}, status=status.HTTP_404_NOT_FOUND)

        changed = [app for app in apps if app.status in BULK_ALLOWED_FROM[new_status]]
        with transaction.atomic():
            for app in changed:
                _change_application_status(app, new_status, request.user)

        if changed:
            transaction.on_commit(lambda: _send_status_emails(changed, new_status, request))

        return Response({
            "status": new_status,
            "updated_ids": [str(app.id) for app in changed],
            "skipped_count": len(apps) - len(changed),
        }, status=status.HTTP_200_OK)


class RecruiterApplicationExportView(APIView):
    """
    Download applicants as Excel. Optional filters: status, job_id, and ids
    (comma separated) for just the ticked ones.
    """
    permission_classes = (permissions.IsAuthenticated, IsHRRole | IsSuperAdminRole)

    def get(self, request):
        queryset = _recruiter_applications(request.user)

        status_param = request.query_params.get('status', '').strip().upper()
        if status_param and status_param != 'ALL':
            queryset = queryset.filter(status=status_param)

        job_param = request.query_params.get('job_id', '').strip()
        if job_param and job_param != 'ALL':
            queryset = queryset.filter(job_id__in=_ids([job_param]))

        ids_param = request.query_params.get('ids', '').strip()
        if ids_param:
            queryset = queryset.filter(id__in=_ids(ids_param.split(',')))

        applications = list(
            queryset.select_related('job', 'job__work_mode', 'candidate', 'candidate__user', 'candidate__location')
            .prefetch_related(
                'recruiter_notes', 'candidate__candidate_skills__skill', 'candidate__experiences',
                'candidate__educations', 'job__job_skills__skill', 'job__job_locations__location',
            )
            .order_by('-applied_at')
        )
        if not applications:
            return Response({"detail": "No applicants to export."}, status=status.HTTP_404_NOT_FOUND)

        hr_profile = getattr(request.user, 'hr_profile', None)
        content = build_applications_workbook(
            applications, getattr(hr_profile, 'company_name', '') or '',
        )
        response = HttpResponse(
            content,
            content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        )
        filename = f"applicants_{timezone.now():%Y-%m-%d}.xlsx"
        response['Content-Disposition'] = f'attachment; filename="{filename}"'
        response['Cache-Control'] = 'no-store'
        return response
