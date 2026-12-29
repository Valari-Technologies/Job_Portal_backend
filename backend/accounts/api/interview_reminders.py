import hmac

from decouple import config
from rest_framework import permissions
from rest_framework.response import Response
from rest_framework.views import APIView

from ..services.interview_reminders import send_due_reminders
from ..services.job_alerts import send_job_alerts
from ..services.profile_nudges import send_profile_nudges
from .engagement import send_slot_reminders
from .offers import expire_overdue_offers


class InterviewReminderRunView(APIView):
    """
    For a scheduler (for example cron-job.org every 15 minutes). It is switched
    off until CRON_SECRET is set, and the caller must send the same value.
    """
    permission_classes = (permissions.AllowAny,)
    authentication_classes = ()

    def _run(self, request):
        secret = config('CRON_SECRET', default='')
        given = request.headers.get('X-Cron-Secret') or request.query_params.get('key') or ''
        if not secret or not hmac.compare_digest(secret.encode(), given.encode()):
            return Response({"detail": "Not found."}, status=404)
        return Response({
            "reminded": send_due_reminders(),
            "slot_reminders": send_slot_reminders(),
            "expired_offers": expire_overdue_offers(),
            "job_alerts": send_job_alerts(),
            "profile_nudges": send_profile_nudges(),
        })

    get = post = _run
