"""Recruiter notification preferences.

Only the alerts the platform really sends are listed here: the "new
application" email and the in-app "new applicant" alert. They are kept in
HRProfile.extra_data, so no migration is needed. Both default to ON.
"""
from rest_framework import permissions, status
from rest_framework.response import Response
from rest_framework.views import APIView

from ..models import HRProfile
from .permissions import IsHRRole

PREF_KEYS = ('new_applications_email', 'new_applications_in_app', 'interview_reminders_email', 'interview_reminders_in_app')


def hr_wants(hr, key):
    """True unless this HR switched the alert off."""
    prefs = (getattr(hr, 'extra_data', None) or {}).get('notification_prefs') or {}
    return prefs.get(key, True) is not False


def _prefs_payload(hr):
    return {key: hr_wants(hr, key) for key in PREF_KEYS}


class RecruiterNotificationPreferencesView(APIView):
    permission_classes = [permissions.IsAuthenticated, IsHRRole]

    def _hr(self, request):
        hr, _ = HRProfile.objects.get_or_create(user=request.user)
        return hr

    def get(self, request):
        return Response(_prefs_payload(self._hr(request)))

    def put(self, request):
        hr = self._hr(request)
        incoming = request.data if isinstance(request.data, dict) else {}
        extra = dict(hr.extra_data or {})
        prefs = dict(extra.get('notification_prefs') or {})
        for key in PREF_KEYS:
            if key in incoming:
                if not isinstance(incoming[key], bool):
                    return Response(
                        {'detail': f'{key} must be true or false.'},
                        status=status.HTTP_400_BAD_REQUEST,
                    )
                prefs[key] = incoming[key]
        extra['notification_prefs'] = prefs
        hr.extra_data = extra
        hr.save(update_fields=['extra_data', 'updated_at'])
        return Response(_prefs_payload(hr))
