"""Interview scorecards. Only the employer of the job can read or write them."""
from rest_framework import permissions, status
from rest_framework.response import Response
from rest_framework.views import APIView

from ..models import InterviewFeedback
from .permissions import IsSuperAdminRole, IsHRRole
from .engagement import _bad
from .views import _recruiter_applications

# Stages at which the candidate can have been interviewed.
INTERVIEWED = ('INTERVIEW', 'SELECTED', 'ACCEPTED')
SCORES = ('technical', 'communication', 'attitude')
MAX_ENTRIES = 20
MAX_NOTES = 2000


def _average(entry):
    return round(sum(getattr(entry, key) for key in SCORES) / len(SCORES), 1)


def feedback_data(entry):
    return {
        "id": entry.id,
        "interviewer_name": entry.interviewer_name,
        "technical": entry.technical,
        "communication": entry.communication,
        "attitude": entry.attitude,
        "average": _average(entry),
        "recommendation": entry.recommendation,
        "notes": entry.notes,
        "created_at": entry.created_at.isoformat(),
    }


def feedback_summary(app):
    """{average, count} across an application's scorecards, else None. Works with prefetched rows."""
    entries = list(app.feedback.all())
    if not entries:
        return None
    return {"average": round(sum(_average(e) for e in entries) / len(entries), 1), "count": len(entries)}


def _can_add(app):
    return app.status in INTERVIEWED or app.interviews.exclude(status='CANCELLED').exists()


def _payload(app):
    return {
        "feedback": [feedback_data(e) for e in app.feedback.all()],
        "summary": feedback_summary(app),
        "can_add": _can_add(app),
    }


class RecruiterFeedbackView(APIView):
    permission_classes = (permissions.IsAuthenticated, IsHRRole | IsSuperAdminRole)

    def _app(self, request, pk):
        return _recruiter_applications(request.user).filter(pk=pk).first()

    def get(self, request, pk):
        app = self._app(request, pk)
        if app is None:
            return _bad("Application not found.", status.HTTP_404_NOT_FOUND)
        return Response(_payload(app))

    def post(self, request, pk):
        app = self._app(request, pk)
        if app is None:
            return _bad("Application not found.", status.HTTP_404_NOT_FOUND)
        if not _can_add(app):
            return _bad("Feedback can be added once an interview is scheduled.")
        if app.feedback.count() >= MAX_ENTRIES:
            return _bad(f"An application can have up to {MAX_ENTRIES} feedback entries.")
        data = request.data
        fields = {}
        for key in SCORES:
            raw = str(data.get(key) or '')
            if raw not in ('1', '2', '3', '4', '5'):
                return _bad("Rate every area from 1 to 5.")
            fields[key] = int(raw)
        recommendation = str(data.get('recommendation') or '').upper()
        if recommendation not in InterviewFeedback.Recommendation.values:
            return _bad("Choose Recommended, Maybe or Not recommended.")
        notes = str(data.get('notes') or '').strip()
        if len(notes) > MAX_NOTES:
            return _bad(f"Keep the notes under {MAX_NOTES} characters.")
        user = request.user
        name = str(data.get('interviewer_name') or '').strip() or user.get_full_name() or user.email
        if len(name) > 80:
            return _bad("Keep the interviewer name under 80 characters.")
        InterviewFeedback.objects.create(
            application=app, created_by=user, interviewer_name=name,
            recommendation=recommendation, notes=notes, **fields,
        )
        return Response(_payload(app), status=status.HTTP_201_CREATED)


class RecruiterFeedbackDeleteView(APIView):
    permission_classes = (permissions.IsAuthenticated, IsHRRole | IsSuperAdminRole)

    def delete(self, request, pk):
        entry = InterviewFeedback.objects.filter(
            pk=pk, application__in=_recruiter_applications(request.user),
        ).select_related('application').first()
        if entry is None:
            return _bad("Feedback not found.", status.HTTP_404_NOT_FOUND)
        app = entry.application
        entry.delete()
        return Response(_payload(app))
