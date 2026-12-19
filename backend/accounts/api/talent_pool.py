"""
A recruiter's talent pool: candidates kept for later, filed in named folders.

Only people who are still visible to recruiters are listed or counted, so a
candidate who switches visibility off disappears from every pool.
"""
from django.db import IntegrityError
from django.db.models import Count, Q
from rest_framework import permissions, status
from rest_framework.response import Response
from rest_framework.views import APIView

from ..models import CandidateProfile, SavedCandidate, TalentFolder
from .candidate_search import search_block_reason
from .permissions import IsHRRole

MAX_FOLDERS = 20
MAX_SAVED = 500
VISIBLE = Q(candidate__visible_to_recruiters=True, candidate__user__is_active=True)


def _bad(detail, code=status.HTTP_400_BAD_REQUEST):
    return Response({"detail": detail}, status=code)


def _allowed(request):
    """The recruiter's profile, or an error response when search is closed to them."""
    hr = getattr(request.user, 'hr_profile', None)
    reason = search_block_reason(hr)
    return (None, _bad(reason, status.HTTP_403_FORBIDDEN)) if reason else (hr, None)


def pool_summary(hr):
    live = SavedCandidate.objects.filter(VISIBLE, hr=hr)
    counts = dict(live.exclude(folder=None).values_list('folder_id').annotate(n=Count('id')))
    return {
        "folders": [
            {"id": f.id, "name": f.name, "count": counts.get(f.id, 0)}
            for f in TalentFolder.objects.filter(hr=hr)
        ],
        "saved_total": live.count(),
        "unfiled": live.filter(folder=None).count(),
    }


def _folder_name(raw):
    name = ' '.join(str(raw or '').split())
    if not name:
        return None, "Give the folder a name."
    if len(name) > 60:
        return None, "Keep the folder name under 60 characters."
    return name, None


class TalentFolderListView(APIView):
    permission_classes = (permissions.IsAuthenticated, IsHRRole)

    def get(self, request):
        hr, error = _allowed(request)
        return error or Response(pool_summary(hr))

    def post(self, request):
        hr, error = _allowed(request)
        if error:
            return error
        name, problem = _folder_name(request.data.get('name'))
        if problem:
            return _bad(problem)
        folders = TalentFolder.objects.filter(hr=hr)
        if folders.count() >= MAX_FOLDERS:
            return _bad(f"You can keep up to {MAX_FOLDERS} folders.")
        if folders.filter(name__iexact=name).exists():
            return _bad("You already have a folder with this name.")
        folder = TalentFolder.objects.create(hr=hr, name=name)
        return Response({"id": folder.id, "name": folder.name, "count": 0}, status=status.HTTP_201_CREATED)


class TalentFolderDetailView(APIView):
    permission_classes = (permissions.IsAuthenticated, IsHRRole)

    def _folder(self, request, pk):
        hr, error = _allowed(request)
        if error:
            return None, None, error
        folder = TalentFolder.objects.filter(pk=pk, hr=hr).first()
        if folder is None:
            return None, None, _bad("Folder not found.", status.HTTP_404_NOT_FOUND)
        return hr, folder, None

    def patch(self, request, pk):
        hr, folder, error = self._folder(request, pk)
        if error:
            return error
        name, problem = _folder_name(request.data.get('name'))
        if problem:
            return _bad(problem)
        if TalentFolder.objects.filter(hr=hr, name__iexact=name).exclude(pk=folder.pk).exists():
            return _bad("You already have a folder with this name.")
        folder.name = name
        folder.save(update_fields=['name'])
        return Response({"id": folder.id, "name": folder.name})

    def delete(self, request, pk):
        hr, folder, error = self._folder(request, pk)
        if error:
            return error
        # The candidates stay saved; they just lose the folder.
        folder.delete()
        return Response(pool_summary(hr))


class SavedCandidateView(APIView):
    """PUT saves a candidate (or moves them to another folder); DELETE removes them."""
    permission_classes = (permissions.IsAuthenticated, IsHRRole)

    def put(self, request, pk):
        hr, error = _allowed(request)
        if error:
            return error
        profile = CandidateProfile.objects.filter(pk=pk, visible_to_recruiters=True, user__is_active=True).first()
        if profile is None:
            return _bad("Candidate not found.", status.HTTP_404_NOT_FOUND)
        folder = None
        raw = request.data.get('folder_id')
        if raw not in (None, ''):
            folder = TalentFolder.objects.filter(pk=raw, hr=hr).first() if str(raw).isdigit() else None
            if folder is None:
                return _bad("Folder not found.", status.HTTP_404_NOT_FOUND)
        existing = SavedCandidate.objects.filter(hr=hr, candidate=profile).first()
        if existing is None and SavedCandidate.objects.filter(hr=hr).count() >= MAX_SAVED:
            return _bad(f"You can save up to {MAX_SAVED} candidates.")
        try:
            if existing:
                existing.folder = folder
                existing.save(update_fields=['folder'])
            else:
                SavedCandidate.objects.create(hr=hr, candidate=profile, folder=folder)
        except IntegrityError:
            SavedCandidate.objects.filter(hr=hr, candidate=profile).update(folder=folder)
        return Response({"saved": True, "folder_id": folder.id if folder else None, **pool_summary(hr)})

    def delete(self, request, pk):
        hr = getattr(request.user, 'hr_profile', None)
        if hr is None:
            return _bad("Complete your company profile first.", status.HTTP_403_FORBIDDEN)
        SavedCandidate.objects.filter(hr=hr, candidate_id=pk).delete()
        return Response({"saved": False, "folder_id": None, **pool_summary(hr)})
