"""A recruiter's saved messages. Each recruiter sees and changes only their own."""
from rest_framework import permissions, status
from rest_framework.response import Response
from rest_framework.views import APIView

from ..models import SavedReply
from .permissions import IsHRRole

MAX_REPLIES = 30
MAX_TITLE = 60
MAX_TEXT = 2000


def _bad(detail, code=status.HTTP_400_BAD_REQUEST):
    return Response({"detail": detail}, status=code)


def _data(reply):
    return {"id": reply.id, "title": reply.title, "text": reply.text}


def _clean(data, hr, current=None):
    """The title and text to store, or a message saying what is wrong."""
    title = ' '.join(str(data.get('title', current.title if current else '') or '').split())
    text = str(data.get('text', current.text if current else '') or '').strip()
    if not title:
        return None, None, "Give the reply a name."
    if len(title) > MAX_TITLE:
        return None, None, f"Keep the name under {MAX_TITLE} characters."
    if not text:
        return None, None, "Type the message you want to save."
    if len(text) > MAX_TEXT:
        return None, None, f"Keep the message under {MAX_TEXT} characters."
    others = SavedReply.objects.filter(hr=hr, title__iexact=title)
    if current:
        others = others.exclude(pk=current.pk)
    if others.exists():
        return None, None, "You already have a reply with this name."
    return title, text, None


class SavedReplyListView(APIView):
    permission_classes = (permissions.IsAuthenticated, IsHRRole)

    def get(self, request):
        hr = getattr(request.user, 'hr_profile', None)
        replies = SavedReply.objects.filter(hr=hr) if hr else []
        return Response({"replies": [_data(r) for r in replies]})

    def post(self, request):
        hr = getattr(request.user, 'hr_profile', None)
        if hr is None:
            return _bad("Complete your company profile first.", status.HTTP_403_FORBIDDEN)
        if SavedReply.objects.filter(hr=hr).count() >= MAX_REPLIES:
            return _bad(f"You can save up to {MAX_REPLIES} replies.")
        title, text, problem = _clean(request.data, hr)
        if problem:
            return _bad(problem)
        reply = SavedReply.objects.create(hr=hr, title=title, text=text)
        return Response(_data(reply), status=status.HTTP_201_CREATED)


class SavedReplyDetailView(APIView):
    permission_classes = (permissions.IsAuthenticated, IsHRRole)

    def _reply(self, request, pk):
        hr = getattr(request.user, 'hr_profile', None)
        return SavedReply.objects.filter(pk=pk, hr=hr).first() if hr else None

    def patch(self, request, pk):
        reply = self._reply(request, pk)
        if reply is None:
            return _bad("Saved reply not found.", status.HTTP_404_NOT_FOUND)
        title, text, problem = _clean(request.data, reply.hr, reply)
        if problem:
            return _bad(problem)
        reply.title, reply.text = title, text
        reply.save(update_fields=['title', 'text'])
        return Response(_data(reply))

    def delete(self, request, pk):
        reply = self._reply(request, pk)
        if reply is None:
            return _bad("Saved reply not found.", status.HTTP_404_NOT_FOUND)
        reply.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)
