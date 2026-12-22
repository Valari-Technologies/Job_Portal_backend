from types import SimpleNamespace

from rest_framework import permissions, status
from rest_framework.response import Response
from rest_framework.views import APIView

from ..models import CandidateProfile, HRProfile
from ..services.job_match import open_jobs
from ..services.profile_tips import profile_tips
from .permissions import IsCandidateRole
from .serializers import CandidateJobSerializer

MAX_JOBS = 50


class CandidateCompanyView(APIView):
    """A company's public page: who they are and every job they are hiring for."""
    permission_classes = (permissions.AllowAny,)

    def get(self, request, pk):
        hr = HRProfile.objects.filter(pk=pk, user__is_active=True).select_related('user', 'location').first()
        if hr is None:
            return Response({"detail": "Company not found."}, status=status.HTTP_404_NOT_FOUND)

        context = {'request': request, 'with_match': True}
        serializer = CandidateJobSerializer(context=context)
        # The same company details a job page shows, so the two never disagree.
        company = serializer.get_company_profile(SimpleNamespace(hr=hr))
        jobs = list(open_jobs().filter(hr=hr).order_by('-published_at', '-created_at'))
        return Response({
            'company': company,
            'open_jobs_count': len(jobs),
            'jobs': CandidateJobSerializer(jobs[:MAX_JOBS], many=True, context=context).data,
        })


class CandidateProfileTipsView(APIView):
    """What to add or fix on the signed-in candidate's profile, in words and with no score."""
    permission_classes = (permissions.IsAuthenticated, IsCandidateRole)

    def get(self, request):
        profile, _ = CandidateProfile.objects.get_or_create(user=request.user)
        return Response({'tips': profile_tips(profile)})
