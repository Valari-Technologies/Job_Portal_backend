"""A candidate's ATS score for one of their resumes."""
from rest_framework import permissions, status
from rest_framework.response import Response
from rest_framework.views import APIView

from ..models import CandidateProfile
from ..services.resume_score import ats_report, default_resume, mentions, resume_text
from .permissions import IsCandidateRole


class CandidateResumeScoreView(APIView):
    permission_classes = (permissions.IsAuthenticated, IsCandidateRole)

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
        names = [cs.skill.name for cs in profile.candidate_skills.select_related('skill')]
        return Response({
            "resume_id": resume.id,
            "readable": True,
            **ats_report(text),
            "skills": [name for name in names if mentions(text, name)],
        })
