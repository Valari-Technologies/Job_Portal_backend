"""
Recruiters searching candidates who chose to be visible.

Contact details and the resume stay hidden until the recruiter sends a message.
"""
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.html import escape
from rest_framework import permissions, status
from rest_framework.response import Response
from rest_framework.views import APIView

from ..services.catalog import candidate_skill_names
from ..services.reply_fill import fill, uses
from ..models import CandidateContact, CandidateProfile, HRProfile, Job, Notification, SavedCandidate
from ..services.experience import total_years
from ..services.resume_score import resume_fit
from ..services.resume_links import resume_file_url
from .email_utils import _render_black_bold_html, _resolve_frontend_origin, send_platform_email
from .permissions import IsCandidateRole, IsHRRole

PAGE_SIZE = 12
DAILY_CONTACTS = 30
MAX_MESSAGE = 1000
SUGGESTIONS = 10


def _bad(detail, code=status.HTTP_400_BAD_REQUEST):
    return Response({"detail": detail}, status=code)


def search_block_reason(hr):
    """
    Only employers an admin has vetted may browse people: approved, trusted, or
    with at least one job that passed review.
    """
    if hr is None:
        return "Complete your company profile first."
    state = str(hr.verification_status or '').upper()
    if state in ('SUSPENDED', 'REJECTED'):
        return "Your employer account cannot search candidates."
    if state == 'APPROVED' or hr.trust_level in ('TRUSTED', 'HIGH'):
        return None
    if Job.objects.filter(hr=hr, published_at__isnull=False).exists():
        return None
    return "Candidate search opens once your company is verified or your first job is approved."


def _visible():
    return (
        CandidateProfile.objects.filter(visible_to_recruiters=True, user__is_active=True)
        .select_related('user', 'location', 'preferred_work_mode')
        .prefetch_related('candidate_skills__skill', 'experiences', 'educations', 'resumes')
    )


def _place(profile):
    extra = profile.extra_data or {}
    seen = []
    for part in (profile.city, extra.get('district'), profile.state):
        if part and part not in seen:
            seen.append(part)
    return ', '.join(seen)


def _card(profile, contact, request, saved=None):
    user = profile.user
    experiences = sorted(profile.experiences.all(), key=lambda e: (not e.is_current, -e.id))
    latest = experiences[0] if experiences else None
    educations = sorted(profile.educations.all(), key=lambda e: -(e.graduation_year or 0))
    education = educations[0] if educations else None
    data = {
        "id": profile.id,
        "name": profile.full_name or user.get_full_name() or "Candidate",
        "headline": profile.degree or '',
        "location": _place(profile),
        "experience_years": total_years(profile),
        "latest_role": ' at '.join(p for p in (latest.designation, latest.company) if p) if latest else '',
        "education": ', '.join(p for p in (education.degree, education.college) if p) if education else '',
        "skills": candidate_skill_names(profile),
        "expected_salary_min": float(profile.expected_salary_min) if profile.expected_salary_min else None,
        "contacted_at": contact.created_at.isoformat() if contact else None,
        "saved": saved is not None,
        "folder_id": saved.folder_id if saved else None,
        "contact": None,
    }
    if contact:
        resumes = list(profile.resumes.all())
        resume = next((r for r in resumes if r.is_default), resumes[0] if resumes else None)
        data["contact"] = {
            "email": user.email,
            "phone": profile.phone or user.phone_number or '',
            "resume_url": resume_file_url(resume, request) if resume else '',
        }
    return data


def _number(params, name):
    raw = str(params.get(name) or '').strip()
    if not raw:
        return None
    value = float(raw)
    if not 0 <= value <= 10 ** 9:
        raise ValueError
    return value


class CandidateSearchView(APIView):
    permission_classes = (permissions.IsAuthenticated, IsHRRole)

    def get(self, request):
        hr = getattr(request.user, 'hr_profile', None)
        reason = search_block_reason(hr)
        if reason:
            return _bad(reason, status.HTTP_403_FORBIDDEN)
        params = request.query_params
        try:
            min_exp, max_exp = _number(params, 'min_exp'), _number(params, 'max_exp')
            max_salary = _number(params, 'max_salary')
            page = max(1, int(params.get('page') or 1))
        except (ValueError, OverflowError):
            return _bad("Experience, salary and page must be numbers.")

        queryset = _visible()
        for word in str(params.get('q') or '').split()[:6]:
            queryset = queryset.filter(
                Q(full_name__icontains=word) | Q(degree__icontains=word)
                | Q(candidate_skills__skill__name__icontains=word) | Q(extra_data__skills__icontains=word)
                | Q(experiences__designation__icontains=word) | Q(experiences__company__icontains=word)
                | Q(educations__degree__icontains=word)
            )
        # Every listed skill must be present.
        for skill in [s.strip() for s in str(params.get('skills') or '').split(',') if s.strip()][:8]:
            queryset = queryset.filter(Q(candidate_skills__skill__name__iexact=skill) | Q(extra_data__skills__icontains=skill))
        location = str(params.get('location') or '').strip()
        if location:
            queryset = queryset.filter(
                Q(city__icontains=location) | Q(state__icontains=location) | Q(location__name__icontains=location)
            )
        contacts = {c.candidate_id: c for c in CandidateContact.objects.filter(hr=hr)}
        saved = {s.candidate_id: s for s in SavedCandidate.objects.filter(hr=hr)}
        folder = str(params.get('folder') or '').strip()
        if folder == 'unfiled':
            queryset = queryset.filter(id__in=[cid for cid, s in saved.items() if s.folder_id is None])
        elif folder:
            if not folder.isdigit():
                return _bad("Folder must be a number.")
            queryset = queryset.filter(id__in=[cid for cid, s in saved.items() if s.folder_id == int(folder)])
        elif params.get('saved') == '1':
            queryset = queryset.filter(id__in=list(saved))
        if params.get('contacted') == '1':
            queryset = queryset.filter(id__in=list(contacts))
        if max_salary is not None:
            queryset = queryset.filter(
                Q(expected_salary_min__isnull=True) | Q(expected_salary_min__lte=max_salary)
            )
        profiles = list(queryset.distinct().order_by('-updated_at', '-id'))
        if min_exp is not None or max_exp is not None:
            def fits(profile):
                years = total_years(profile)
                if years is None:
                    return False
                return (min_exp is None or years >= min_exp) and (max_exp is None or years <= max_exp)
            profiles = [p for p in profiles if fits(p)]

        start = (page - 1) * PAGE_SIZE
        used = CandidateContact.objects.filter(hr=hr, created_at__date=timezone.now().date()).count()
        return Response({
            "results": [_card(p, contacts.get(p.id), request, saved.get(p.id)) for p in profiles[start:start + PAGE_SIZE]],
            "total": len(profiles),
            "page": page,
            "page_size": PAGE_SIZE,
            "contacts_left_today": max(0, DAILY_CONTACTS - used),
        })


class JobSuggestionsView(APIView):
    """
    The visible candidates who fit one of the recruiter's live jobs best and
    have not applied to it. Each shares at least one of the job's skills.
    """
    permission_classes = (permissions.IsAuthenticated, IsHRRole)

    def get(self, request, pk):
        hr = getattr(request.user, 'hr_profile', None)
        reason = search_block_reason(hr)
        if reason:
            return _bad(reason, status.HTTP_403_FORBIDDEN)
        job = (
            Job.objects.filter(pk=pk, hr=hr).select_related('work_mode')
            .prefetch_related('job_skills__skill', 'job_locations__location__parent__parent')
            .first()
        )
        if job is None:
            return _bad("Job not found.", status.HTTP_404_NOT_FOUND)
        if job.status != Job.Status.PUBLISHED:
            return _bad("Suggestions are shown for live jobs only.")

        matches = []
        has_skills = bool(job.job_skills.all())
        if has_skills:
            for profile in _visible().exclude(applications__job=job).order_by('-updated_at', '-id'):
                # Only candidates whose resume names at least one of the job's skills.
                fit = resume_fit(job, profile)
                if fit['matched_skills']:
                    matches.append((fit['score'], fit['matched_skills'], profile))
        # The sort is stable, so equal scores keep the most recently updated first.
        matches.sort(key=lambda match: -match[0])
        matches = matches[:SUGGESTIONS]

        ids = [profile.id for _score, _skills, profile in matches]
        contacts = {c.candidate_id: c for c in CandidateContact.objects.filter(hr=hr, candidate_id__in=ids)}
        saved = {s.candidate_id: s for s in SavedCandidate.objects.filter(hr=hr, candidate_id__in=ids)}
        used = CandidateContact.objects.filter(hr=hr, created_at__date=timezone.now().date()).count()
        return Response({
            "job": {"id": job.id, "title": job.title, "has_skills": has_skills},
            "results": [
                {**_card(p, contacts.get(p.id), request, saved.get(p.id)), "match_score": score, "matched_skills": skills}
                for score, skills, p in matches
            ],
            "contacts_left_today": max(0, DAILY_CONTACTS - used),
        })


class CandidateContactView(APIView):
    permission_classes = (permissions.IsAuthenticated, IsHRRole)

    def post(self, request, pk):
        hr = getattr(request.user, 'hr_profile', None)
        reason = search_block_reason(hr)
        if reason:
            return _bad(reason, status.HTTP_403_FORBIDDEN)
        profile = _visible().filter(pk=pk).first()
        if profile is None:
            return _bad("Candidate not found.", status.HTTP_404_NOT_FOUND)
        message = str(request.data.get('message') or '').strip()
        if not message:
            return _bad("Write a short message to the candidate.")
        if len(message) > MAX_MESSAGE:
            return _bad(f"Keep the message under {MAX_MESSAGE} characters.")
        job = None
        job_id = str(request.data.get('job_id') or '').strip()
        if job_id:
            job = Job.objects.filter(pk=job_id, hr=hr, status=Job.Status.PUBLISHED).first() if job_id.isdigit() else None
            if job is None:
                return _bad("Choose one of your live jobs.")
        if job is None and uses(message, 'job'):
            return _bad("Choose a job above, or remove {job} from your message.")
        company = (hr.company_name or 'An employer').strip()
        message = fill(
            message, job=job.title if job else '', company=company,
            name=(profile.full_name or profile.user.get_full_name() or profile.user.username).strip(),
        )

        try:
            with transaction.atomic():
                # Locking the profile keeps the daily limit honest under parallel clicks.
                HRProfile.objects.select_for_update().get(pk=hr.pk)
                if CandidateContact.objects.filter(hr=hr, candidate=profile).exists():
                    return _bad("You have already contacted this candidate.")
                if CandidateContact.objects.filter(hr=hr, created_at__date=timezone.now().date()).count() >= DAILY_CONTACTS:
                    return _bad(f"You can contact up to {DAILY_CONTACTS} new candidates a day.",
                                status.HTTP_429_TOO_MANY_REQUESTS)
                contact = CandidateContact.objects.create(hr=hr, candidate=profile, job=job, message=message)
                Notification.objects.create(
                    user=profile.user,
                    notification_type='RECRUITER_CONTACT',
                    title=f"{company} wants to connect with you",
                    message=message[:200],
                    reference_type='Job' if job else None,
                    reference_id=job.id if job else None,
                )
        except IntegrityError:
            return _bad("You have already contacted this candidate.")

        url = f"{_resolve_frontend_origin(request)}/candidate/jobs" + (f"/{job.id}" if job else '')
        hr_email = (hr.company_email or request.user.email or '').strip()
        about = f" about the role {job.title}" if job else ''
        plain = (
            f"Hello,\n\n{company} found your profile and sent you a message{about}:\n\n{message}\n\n"
            f"Reply to this email to answer them.\n{url}\n\nBest regards,\nTN Jobz\n"
        )
        html = _render_black_bold_html(
            heading=f"{company} wants to connect with you",
            body_paragraphs_html=[
                f"<strong>{escape(company)}</strong> found your profile and sent you a message{escape(about)}:",
                escape(message).replace('\n', '<br/>'),
                "Reply to this email to answer them.",
            ],
            cta_label="View the Job" if job else "Browse Jobs",
            cta_url=url,
        )
        sent, error = send_platform_email(
            profile.user.email, f"TN Jobz: {company} wants to connect with you",
            plain, html_message=html, reply_to=hr_email or None,
        )
        if error:
            print(f"[CONTACT EMAIL ERROR] candidate profile {profile.id}: {error}")
        return Response(
            {"candidate": _card(profile, contact, request, SavedCandidate.objects.filter(hr=hr, candidate=profile).first()),
             "email_sent": bool(sent)},
            status=status.HTTP_201_CREATED,
        )


class CandidateVisibilityView(APIView):
    permission_classes = (permissions.IsAuthenticated, IsCandidateRole)

    def get(self, request):
        profile, _ = CandidateProfile.objects.get_or_create(user=request.user)
        companies = [
            (c.hr.company_name or 'Employer')
            for c in profile.recruiter_contacts.select_related('hr').order_by('-created_at')[:10]
        ]
        return Response({"visible": profile.visible_to_recruiters, "contacted_by": companies})

    def put(self, request):
        visible = request.data.get('visible')
        if not isinstance(visible, bool):
            return _bad("visible must be true or false.")
        profile, _ = CandidateProfile.objects.get_or_create(user=request.user)
        profile.visible_to_recruiters = visible
        profile.save(update_fields=['visible_to_recruiters', 'updated_at'])
        return Response({"visible": visible})
