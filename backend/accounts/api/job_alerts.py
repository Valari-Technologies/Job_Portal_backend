import re

from rest_framework import permissions, status
from rest_framework.response import Response
from rest_framework.views import APIView

from ..models import CandidateProfile
from ..services.job_alerts import alert_prefs, quiet_hours
from .permissions import IsCandidateRole


CLOCK = re.compile(r'([01]\d|2[0-3]):[0-5]\d')


def _payload(profile):
    return {**alert_prefs(profile), "quiet_hours": quiet_hours(profile)}


def _bad(detail):
    return Response({"detail": detail}, status=status.HTTP_400_BAD_REQUEST)


class CandidateJobAlertView(APIView):
    """A candidate's choice about being told of new matching jobs, and their quiet hours."""
    permission_classes = (permissions.IsAuthenticated, IsCandidateRole)

    def _profile(self, request):
        profile, _ = CandidateProfile.objects.get_or_create(user=request.user)
        return profile

    def get(self, request):
        return Response(_payload(self._profile(request)))

    def put(self, request):
        profile = self._profile(request)
        incoming = request.data if isinstance(request.data, dict) else {}
        prefs = alert_prefs(profile)
        for key in ('email', 'in_app'):
            if key in incoming:
                if not isinstance(incoming[key], bool):
                    return _bad(f"{key} must be true or false.")
                prefs[key] = incoming[key]
        extra = {**(profile.extra_data or {}), 'job_alerts': prefs}
        if 'quiet_hours' in incoming:
            change = incoming['quiet_hours']
            if not isinstance(change, dict):
                return _bad("Quiet hours are not valid.")
            quiet = quiet_hours(profile)
            if 'enabled' in change:
                if not isinstance(change['enabled'], bool):
                    return _bad("Quiet hours must be switched on or off.")
                quiet['enabled'] = change['enabled']
            for key in ('from', 'to'):
                if key in change:
                    if not isinstance(change[key], str) or not CLOCK.fullmatch(change[key]):
                        return _bad("Enter quiet hours as a time of day.")
                    quiet[key] = change[key]
            extra['quiet_hours'] = quiet
        profile.extra_data = extra
        profile.save(update_fields=['extra_data', 'updated_at'])
        return Response(_payload(profile))
