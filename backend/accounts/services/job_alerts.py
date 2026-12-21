"""
Tells candidates about a newly published job that fits their skills and place.

Each job is announced once. A candidate gets at most a few alerts a day and can
switch email or in-app alerts off in their settings.
"""
from datetime import timedelta
from zoneinfo import ZoneInfo

from django.db.models import Q
from django.utils import timezone
from django.utils.html import escape

IST = ZoneInfo('Asia/Kolkata')
# Older jobs are not announced, so switching alerts on never floods anyone.
FRESH = timedelta(hours=48)
MAX_PER_JOB = 200
MAX_PER_CANDIDATE_A_DAY = 3


def alert_prefs(profile):
    saved = (profile.extra_data or {}).get('job_alerts') or {}
    return {"email": saved.get('email', True) is not False, "in_app": saved.get('in_app', True) is not False}


def _words(*values):
    return {str(v).strip().lower() for v in values if v and str(v).strip()}


def _place_fits(profile, job, job_places):
    mode = (job.work_mode.name if job.work_mode else '').lower()
    if 'remote' in mode or 'home' in mode or not job_places:
        return True
    extra = profile.extra_data or {}
    mine = _words(profile.city, profile.state, extra.get('district'), profile.location.name if profile.location else None)
    # Someone who has not said where they are is matched on skills alone.
    return not mine or bool(mine & job_places)


def matching_candidates(job):
    """Candidates who share a skill with the job, can work where it is and have not applied."""
    from ..models import CandidateProfile

    skills = [js.skill.name for js in job.job_skills.all()]
    if not skills:
        return []
    wanted = Q()
    for name in skills:
        wanted |= Q(candidate_skills__skill__name__iexact=name)
    profiles = (
        CandidateProfile.objects.filter(wanted, user__is_active=True, user__role='CANDIDATE')
        .exclude(applications__job=job)
        .select_related('user', 'location')
        .distinct()
        .order_by('-updated_at', '-id')
    )
    job_places = _words(*[jl.location.name for jl in job.job_locations.all()])
    return [p for p in profiles if _place_fits(p, job, job_places)]


def _announce(job, profile, today, origin):
    from ..api.email_utils import _render_black_bold_html, send_platform_email
    from ..models import CandidateProfile, Notification

    prefs = alert_prefs(profile)
    if not prefs["email"] and not prefs["in_app"]:
        return False
    extra = dict(profile.extra_data or {})
    log = extra.get('job_alert_log') or {}
    count = log.get('count', 0) if log.get('day') == today else 0
    if count >= MAX_PER_CANDIDATE_A_DAY:
        return False
    extra['job_alert_log'] = {'day': today, 'count': count + 1}
    # update() leaves updated_at alone, which recruiter search sorts by.
    CandidateProfile.objects.filter(pk=profile.pk).update(extra_data=extra)

    company = (job.hr.company_name or 'An employer').strip()
    places = ', '.join(jl.location.name for jl in job.job_locations.all())
    url = f"{origin}/candidate/jobs/{job.id}"
    if prefs["in_app"]:
        Notification.objects.create(
            user=profile.user, notification_type='JOB_ALERT',
            title=f"New job for you: {job.title}",
            message=f"{company} is hiring{' in ' + places if places else ''}. Your skills match this role.",
            reference_type='Job', reference_id=job.id,
        )
    if prefs["email"]:
        name = profile.full_name or profile.user.get_full_name() or 'there'
        rows = [("Job Title", job.title), ("Company", company), ("Location", places),
                ("Work Mode", job.work_mode.name if job.work_mode else '')]
        plain = (
            f"Hello {name},\n\nA new job matches your skills.\n\n"
            + '\n'.join(f"{k}: {v}" for k, v in rows if v)
            + f"\n\nView and apply: {url}\n\nTo stop these emails, open your settings: {origin}/candidate/settings\n"
        )
        html = _render_black_bold_html(
            heading="A new job matches your skills",
            body_paragraphs_html=[
                f"Hello <strong>{escape(name)}</strong>,",
                "A job was just posted that fits your profile.",
                f"<a href=\"{escape(origin)}/candidate/settings\" style=\"color:#000;\">Change your job alert settings</a>",
            ],
            details_rows=rows, cta_label="View and Apply", cta_url=url,
        )
        _sent, error = send_platform_email(profile.user.email, f"TN Jobz: New job - {job.title} at {company}",
                                           plain, html_message=html)
        if error:
            print(f"[JOB ALERT EMAIL ERROR] job {job.id}, candidate profile {profile.id}: {error}")
    return True


def send_job_alerts(now=None):
    """Announces every newly published job and returns how many candidates were told."""
    from ..api.email_utils import _resolve_frontend_origin
    from ..models import Job

    now = now or timezone.now()
    today = now.astimezone(IST).date()
    since = now - FRESH
    jobs = (
        Job.objects.filter(status=Job.Status.PUBLISHED, alerts_sent_at__isnull=True)
        .filter(Q(published_at__gte=since) | Q(published_at__isnull=True, created_at__gte=since))
        .filter(Q(application_deadline__isnull=True) | Q(application_deadline__gte=today))
        .select_related('hr', 'work_mode')
        .prefetch_related('job_skills__skill', 'job_locations__location')
    )
    origin = _resolve_frontend_origin()
    told = 0
    for job in jobs:
        # Claiming the job first keeps two servers from both announcing it.
        if not Job.objects.filter(pk=job.pk, alerts_sent_at__isnull=True).update(alerts_sent_at=now):
            continue
        sent_for_job = 0
        for profile in matching_candidates(job):
            if sent_for_job >= MAX_PER_JOB:
                break
            sent_for_job += _announce(job, profile, today.isoformat(), origin)
        told += sent_for_job
    return told
