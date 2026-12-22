from rest_framework import permissions, status
from rest_framework.response import Response
from rest_framework.views import APIView

from ..models import Application, Job
from ..services.job_match import company_jobs, similar_jobs
from .serializers import CandidateJobSerializer


class CandidateSimilarJobsView(APIView):
    """Jobs like this one, and the employer's other open jobs, for the job page."""
    permission_classes = (permissions.AllowAny,)

    def get(self, request, pk):
        job = Job.objects.filter(pk=pk).select_related('hr').first()
        if job is None:
            return Response({"detail": "Job not found."}, status=status.HTTP_404_NOT_FOUND)

        profile = getattr(request.user, 'candidate_profile', None) if request.user.is_authenticated else None
        applied = set(
            Application.objects.filter(candidate=profile).values_list('job_id', flat=True)
        ) if profile else set()
        context = {'request': request, 'with_match': True}
        return Response({
            'similar': CandidateJobSerializer(similar_jobs(job, applied), many=True, context=context).data,
            'company_jobs': CandidateJobSerializer(
                [j for j in company_jobs(job) if j.pk not in applied], many=True, context=context,
            ).data,
        })
