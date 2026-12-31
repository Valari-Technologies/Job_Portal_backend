"""A candidate's ATS score for one of their resumes, and how it fits a target job or role."""
from rest_framework import permissions, status
from rest_framework.response import Response
from rest_framework.views import APIView

from ..models import CandidateProfile, Job
from ..services.catalog import candidate_skill_names
from ..services.resume_score import ats_report, default_resume, mentions, resume_fit, resume_text, role_fit
from .permissions import IsCandidateRole

# The share of the final score that comes from the target job, when there is one.
TARGET_WEIGHT = 0.4


class CandidateResumeScoreView(APIView):
    permission_classes = (permissions.IsAuthenticated, IsCandidateRole)

    def _target(self, request, text, profile, resume):
        """How the resume fits the job (job_id) or the role typed in (role), or None."""
        job_id = str(request.query_params.get('job_id') or '')
        role = str(request.query_params.get('role') or '').strip()[:120]
        if job_id.isdigit():
            job = Job.objects.filter(pk=int(job_id), status__in=(Job.Status.PUBLISHED, Job.Status.EXPIRED)).first()
            if job:
                fit = resume_fit(job, profile, resume)
                if fit['score'] is not None:
                    return {'kind': 'job', 'title': job.title, **{k: fit[k] for k in ('score', 'matched_skills', 'missing_skills')}}
                role = role or job.title   # the job lists no skills, so compare its title
        fit = role_fit(text, role) if role else None
        return {'kind': 'role', 'title': role, **fit} if fit else None

    def get(self, request):
        profile, _ = CandidateProfile.objects.get_or_create(user=request.user)
        wanted = str(request.query_params.get('resume_id') or '')
        if wanted:
            resume = profile.resumes.filter(pk=wanted).first() if wanted.isdigit() else None
            if resume is None:
                return Response({"detail": "Resume not found."}, status=status.HTTP_404_NOT_FOUND)
        else:
            resume = default_resume(profile)
        if resume is None:
            return Response({"resume_id": None, "readable": False, "score": None, "checks": [], "skills": []})
        text = resume_text(resume)
        if not text:
            return Response({"resume_id": resume.id, "readable": False, "score": None, "checks": [], "skills": []})
        names = candidate_skill_names(profile)
        report = ats_report(text, names)
        target = self._target(request, text, profile, resume)
        quality = report['score']
        # With a target, the score is how well the resume is built and how well it fits that target.
        overall = round(quality * (1 - TARGET_WEIGHT) + target['score'] * TARGET_WEIGHT) if target else quality
        return Response({
            "resume_id": resume.id,
            "readable": True,
            **report,
            "score": overall,
            "quality_score": quality,
            "job_match": target,
            "skills": [name for name in names if mentions(text, name)],
        })
