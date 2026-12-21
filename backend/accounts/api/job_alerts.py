from rest_framework import permissions, status
from rest_framework.response import Response
from rest_framework.views import APIView

from ..models import CandidateProfile
from ..services.job_alerts import alert_prefs
from .permissions import IsCandidateRole


class CandidateJobAlertView(APIView):
    """A candidate's choice about being told of new matching jobs."""
    permission_classes = (permissions.IsAuthenticated, IsCandidateRole)

    def _profile(self, request):
        profile, _ = CandidateProfile.objects.get_or_create(user=request.user)
        return profile

    def get(self, request):
        return Response(alert_prefs(self._profile(request)))

    def put(self, request):
        profile = self._profile(request)
        incoming = request.data if isinstance(request.data, dict) else {}
        prefs = alert_prefs(profile)
        for key in ('email', 'in_app'):
            if key in incoming:
                if not isinstance(incoming[key], bool):
                    return Response({"detail": f"{key} must be true or false."}, status=status.HTTP_400_BAD_REQUEST)
                prefs[key] = incoming[key]
        profile.extra_data = {**(profile.extra_data or {}), 'job_alerts': prefs}
        profile.save(update_fields=['extra_data', 'updated_at'])
        return Response(prefs)
