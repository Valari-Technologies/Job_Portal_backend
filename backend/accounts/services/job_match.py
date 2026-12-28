"""
How well the signed-in candidate's resume fits a job, and jobs like a given job.

The score is the one a recruiter sees for the same resume and job
(services.resume_score.resume_fit), so both sides always agree.
"""
from django.db.models import Count, Exists, IntegerField, OuterRef, Q, Case, When, Value
from django.utils import timezone

from .plan_perks import plan_rank, plan_rank_expression
from .resume_score import default_resume, resume_fit

SIMILAR_LIMIT = 6
COMPANY_LIMIT = 5


def match_for(job, user, state, resume_id=None):
    """
    The fit of a candidate's resume to this job, or None when the viewer is not
    a candidate. It is the default resume unless `resume_id` names another of
    the candidate's own resumes. `state` lives for one request, so the resume is
    chosen once and each job is scored once.
    """
    if 'profile' not in state:
        profile = getattr(user, 'candidate_profile', None) if user is not None and user.is_authenticated else None
        state['profile'] = profile
        resume = None
        if profile and resume_id:
            resume = profile.resumes.filter(pk=resume_id).first()   # only the candidate's own resumes
        state['resume'] = resume or (default_resume(profile) if profile else None)
        state['scores'] = {}
    profile = state['profile']
    if profile is None:
        return None
    if job.pk not in state['scores']:
        fit = resume_fit(job, profile, state['resume'])
        resume = state['resume']
        state['scores'][job.pk] = {
            'score': fit['score'],
            'status': fit['status'],
            'matched_skills': fit['matched_skills'],
            'missing_skills': fit['missing_skills'],
            'resume_id': resume.pk if resume else None,
            'resume_name': (resume.file_name if resume else None),
        }
    return state['scores'][job.pk]


def open_jobs():
    """Jobs a candidate can still apply to."""
    from ..models import Job

    today = timezone.now().date()
    return Job.objects.filter(
        status=Job.Status.PUBLISHED, hr__user__is_active=True,
    ).filter(
        Q(application_deadline__isnull=True) | Q(application_deadline__gte=today)
    ).select_related('hr', 'category', 'work_mode').prefetch_related(
        'job_locations', 'job_locations__location', 'job_skills', 'job_skills__skill',
    )


def similar_jobs(job, applied_job_ids=()):
    """
    Open jobs that share skills, the same category or a place with this one.
    A shared skill counts most. Jobs with nothing in common are not listed.
    """
    from ..models import JobLocation

    skill_ids = list(job.job_skills.values_list('skill_id', flat=True))
    place_ids = list(job.job_locations.values_list('location_id', flat=True))
    jobs = open_jobs().exclude(pk=job.pk).exclude(pk__in=list(applied_job_ids))
    shared_skills = Count('job_skills', filter=Q(job_skills__skill_id__in=skill_ids), distinct=True) if skill_ids \
        else Value(0, output_field=IntegerField())
    same_category = Case(
        When(category_id=job.category_id, then=Value(1)),
        default=Value(0), output_field=IntegerField(),
    ) if job.category_id else Value(0, output_field=IntegerField())
    same_place = Exists(
        JobLocation.objects.filter(job=OuterRef('pk'), location_id__in=place_ids)
    ) if place_ids else Value(False)
    jobs = jobs.annotate(shared=shared_skills, same_category=same_category, same_place=same_place)
    jobs = jobs.filter(Q(shared__gt=0) | Q(same_category=1))
    ranked = sorted(
        jobs, key=lambda j: (-plan_rank(j.plan_id),
                             -(j.shared * 3 + j.same_category * 2 + int(bool(j.same_place))),
                             -(j.published_at or j.created_at).timestamp()),
    )
    return ranked[:SIMILAR_LIMIT]


def company_jobs(job):
    """The other open jobs of the same employer."""
    return list(open_jobs().filter(hr_id=job.hr_id).exclude(pk=job.pk)
                .annotate(plan_rank=plan_rank_expression())
                .order_by('-plan_rank', '-published_at', '-created_at')[:COMPANY_LIMIT])
