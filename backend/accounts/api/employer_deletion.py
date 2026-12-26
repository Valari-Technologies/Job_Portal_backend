"""Deleting a recruiter.

An Admin cannot delete a recruiter. They send a request for a recruiter they created
and the Super Admin approves or rejects it. The Super Admin can still delete directly.
"""
import re

from django.db import transaction
from django.utils import timezone
from rest_framework import permissions, status
from rest_framework.response import Response
from rest_framework.views import APIView

from ..models import EmployerDeletionRequest, Notification, User
from ..services.audit_service import log_audit_event
from .permissions import IsAdminRole, IsSuperAdminRole, is_plain_admin
from .serializers import release_deleted_user_identity

# A deleted account's email is archived as deleted_<id>_<time>_<email>.
_ARCHIVED = re.compile(r'^deleted_\d+_\d+_')


def _email(user):
    return _ARCHIVED.sub('', user.email or '')


def _person(user):
    return user.get_full_name() or _email(user)


def _company(employer):
    profile = getattr(employer, 'hr_profile', None)
    return (profile and profile.company_name) or _person(employer)


def _tell_super_admins(kind, title, message, reference_type, reference_id):
    Notification.objects.bulk_create([
        Notification(user=boss, notification_type=kind, title=title, message=message,
                     reference_type=reference_type, reference_id=reference_id)
        for boss in User.objects.filter(role=User.Role.SUPER_ADMIN, status=User.Status.ACTIVE)
    ])


def _audit(request, action, employer, description):
    log_audit_event(
        actor=request.user, action=action, target_type='User', target_id=employer.id,
        target_repr=f"{_email(employer)} (HR/Employer)", outcome='SUCCESS',
        description=description, request=request,
    )


def report_admin_status_change(request, employer, old_status):
    """An Admin may suspend or deactivate their recruiter; the Super Admin is told."""
    text = (f"Admin {_person(request.user)} changed recruiter '{_company(employer)}' "
            f"from {old_status} to {employer.status}.")
    _tell_super_admins('RECRUITER_STATUS_UPDATED', f"Recruiter Status Updated: {employer.status}", text, 'User', employer.id)
    _audit(request, 'USER_STATUS_CHANGE', employer, text)


def soft_delete_employer(employer, request, description):
    """Disable the account and free its email and phone; jobs and applications are kept."""
    _audit(request, 'USER_DELETED', employer, description)
    employer.status = User.Status.DELETED
    employer.is_active = False
    employer.save(update_fields=['status', 'is_active'])
    release_deleted_user_identity(employer)


def _close(item, new_status, by, note=''):
    item.status = new_status
    item.decided_by = by
    item.decision_note = note
    item.decided_at = timezone.now()
    item.save(update_fields=['status', 'decided_by', 'decision_note', 'decided_at'])


def _tell_requester(item, title, message):
    if item.requested_by.status == User.Status.ACTIVE:
        Notification.objects.create(
            user=item.requested_by, notification_type='HR_DELETE_DECISION', title=title,
            message=message, reference_type='User', reference_id=item.employer_id,
        )


def approve_waiting_request(employer, request):
    """Mark a waiting request approved. Call inside a transaction, before the account is deleted."""
    item = (EmployerDeletionRequest.objects.select_for_update()
            .filter(employer=employer, status=EmployerDeletionRequest.Status.PENDING).first())
    if not item:
        return None
    _close(item, EmployerDeletionRequest.Status.APPROVED, request.user)
    _tell_requester(item, "Delete request approved",
                    f"Super Admin approved your request. Recruiter '{_company(employer)}' was deleted.")
    return item


def request_data(item):
    employer = item.employer
    return {
        'id': item.id,
        'status': item.status,
        'reason': item.reason,
        'note': item.decision_note,
        'created_at': item.created_at,
        'decided_at': item.decided_at,
        'employer_id': employer.id,
        'employer_name': _person(employer),
        'employer_email': _email(employer),
        'company_name': _company(employer),
        'requested_by_name': _person(item.requested_by),
        'requested_by_email': _email(item.requested_by),
    }


class EmployerDeletionRequestView(APIView):
    """An Admin sends (POST) or withdraws (DELETE) a request for a recruiter they created."""
    permission_classes = (permissions.IsAuthenticated, IsAdminRole)

    def _employer(self, request, user_id):
        return (User.objects.select_for_update()
                .filter(pk=user_id, role=User.Role.HR, created_by=request.user)
                .exclude(status=User.Status.DELETED).first())

    def post(self, request, user_id):
        if not is_plain_admin(request.user):
            return Response({"detail": "A Super Admin can delete the recruiter directly."},
                            status=status.HTTP_400_BAD_REQUEST)
        reason = str(request.data.get('reason') or '').strip()
        if not reason:
            return Response({"detail": "Please say why this recruiter should be deleted."},
                            status=status.HTTP_400_BAD_REQUEST)
        if len(reason) > 500:
            return Response({"detail": "The reason can be at most 500 characters."},
                            status=status.HTTP_400_BAD_REQUEST)

        with transaction.atomic():
            employer = self._employer(request, user_id)
            if not employer:
                return Response({"detail": "Employer account not found."}, status=status.HTTP_404_NOT_FOUND)
            if employer.deletion_requests.filter(status=EmployerDeletionRequest.Status.PENDING).exists():
                return Response({"detail": "A delete request for this recruiter is already waiting."},
                                status=status.HTTP_400_BAD_REQUEST)
            item = EmployerDeletionRequest.objects.create(
                employer=employer, requested_by=request.user, reason=reason)
            text = (f"Admin {_person(request.user)} asks to delete recruiter '{_company(employer)}' "
                    f"({_email(employer)}). Reason: {reason}")
            _tell_super_admins('HR_DELETE_REQUEST', "Recruiter delete request", text, 'DeletionRequest', item.id)
            _audit(request, 'HR_DELETE_REQUESTED', employer, text)
        return Response(request_data(item), status=status.HTTP_201_CREATED)

    def delete(self, request, user_id):
        with transaction.atomic():
            employer = self._employer(request, user_id)
            item = employer and employer.deletion_requests.filter(
                status=EmployerDeletionRequest.Status.PENDING).first()
            if not item:
                return Response({"detail": "There is no waiting delete request for this recruiter."},
                                status=status.HTTP_404_NOT_FOUND)
            _close(item, EmployerDeletionRequest.Status.CANCELLED, request.user)
            text = f"Admin {_person(request.user)} cancelled the delete request for '{_company(employer)}'."
            _tell_super_admins('HR_DELETE_CANCELLED', "Delete request cancelled", text, 'DeletionRequest', item.id)
            _audit(request, 'HR_DELETE_CANCELLED', employer, text)
        return Response({"message": "Delete request cancelled."}, status=status.HTTP_200_OK)


class EmployerDeletionRequestListView(APIView):
    """Super Admin sees every request, an Admin sees their own. ?status=PENDING narrows it."""
    permission_classes = (permissions.IsAuthenticated, IsAdminRole)

    def get(self, request):
        items = EmployerDeletionRequest.objects.select_related('employer__hr_profile', 'requested_by')
        if is_plain_admin(request.user):
            items = items.filter(requested_by=request.user)
        wanted = str(request.query_params.get('status') or '').upper().strip()
        if wanted:
            items = items.filter(status=wanted)
        if wanted == EmployerDeletionRequest.Status.PENDING:
            # A recruiter who deleted their own account leaves nothing to decide.
            items = items.exclude(employer__status=User.Status.DELETED)
        return Response({"results": [request_data(item) for item in items[:200]]})


class EmployerDeletionDecisionView(APIView):
    """Super Admin approves or rejects a waiting request."""
    permission_classes = (permissions.IsAuthenticated, IsSuperAdminRole)

    def post(self, request, pk):
        decision = str(request.data.get('decision') or '').upper().strip()
        note = str(request.data.get('note') or '').strip()[:500]
        if decision not in ('APPROVED', 'REJECTED'):
            return Response({"detail": "Decision must be APPROVED or REJECTED."}, status=status.HTTP_400_BAD_REQUEST)

        with transaction.atomic():
            item = EmployerDeletionRequest.objects.select_for_update().filter(pk=pk).first()
            if not item:
                return Response({"detail": "Delete request not found."}, status=status.HTTP_404_NOT_FOUND)
            if item.status != EmployerDeletionRequest.Status.PENDING:
                return Response({"detail": "This request has already been answered or cancelled."},
                                status=status.HTTP_409_CONFLICT)
            employer = item.employer
            if employer.status == User.Status.DELETED:
                return Response({"detail": "This recruiter is already deleted."}, status=status.HTTP_409_CONFLICT)

            company = _company(employer)
            if decision == 'APPROVED':
                approve_waiting_request(employer, request)
                soft_delete_employer(
                    employer, request,
                    f"Super Admin approved the delete request and deleted employer user {_email(employer)}")
            else:
                _close(item, EmployerDeletionRequest.Status.REJECTED, request.user, note)
                text = f"Super Admin rejected your request to delete '{company}'." + (f" Note: {note}" if note else "")
                _tell_requester(item, "Delete request rejected", text)
                _audit(request, 'HR_DELETE_REJECTED', employer, text)
            item.refresh_from_db()
        return Response(request_data(item), status=status.HTTP_200_OK)
