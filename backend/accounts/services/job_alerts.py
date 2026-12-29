"""
Tells candidates about a newly published job that fits their interests, skills and place.

A job in the candidate's chosen specialization is announced at once (email + in-app).
Every other fit (their industry, or a shared skill) waits for one daily digest email.

Each job is announced once. A candidate gets at most a few alerts a day and can
switch email or in-app alerts off in their settings. During their quiet hours the
email waits; the in-app notification, which makes no noise, arrives at once.
"""
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.html import escape

IST = ZoneInfo('Asia/Kolkata')
# Older jobs are not announced, so switching alerts on never floods anyone.
FRESH = timedelta(hours=48)
MAX_PER_JOB = 200
MAX_PER_CANDIDATE_A_DAY = 3
# What the settings page shows until a candidate changes it.
DEFAULT_QUIET = {"enabled": True, "from": "22:00", "to": "08:00"}
HELD = 'job_alert_pending'
# Jobs waiting for the candidate's next daily digest, and the day the last digest went out.
DIGEST = 'job_digest_pending'
DIGEST_DAY = 'job_digest_day'
DIGEST_FROM_HOUR = 9      # Indian time
MAX_IN_DIGEST = 10
INSTANT = 'instant'
DIGEST_ONLY = 'digest'


def alert_prefs(profile):
    saved = (profile.extra_data or {}).get('job_alerts') or {}
    return {"email": saved.get('email', True) is not False, "in_app": saved.get('in_app', True) is not False}


def quiet_hours(profile):
    saved = (profile.extra_data or {}).get('quiet_hours') or {}
    return {key: saved.get(key, default) for key, default in DEFAULT_QUIET.items()}


def is_quiet(profile, now):
    """Whether this moment (Indian time) falls in the candidate's quiet hours."""
    quiet = quiet_hours(profile)
    if not quiet["enabled"]:
        return False
    try:
        start = datetime.strptime(quiet["from"], '%H:%M').time()
        end = datetime.strptime(quiet["to"], '%H:%M').time()
    except (TypeError, ValueError):
        return False
    clock = now.astimezone(IST).time()
    if start <= end:
        return start <= clock < end
    return clock >= start or clock < end   # the usual case: over midnight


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
    """
    Who should hear about this job, as (profile, kind, why) with kind "instant" or "digest".
    Instant: the job is in the candidate's chosen specialization.
    Digest: it is in their chosen industry, or shares a skill with them.
    Candidates who applied already, or who live too far away, are left out.
    """
    from ..models import CandidateProfile
    from .job_interest import SPECIALIZATION, INDUSTRY, interest_match, interests_of

    job_places = _words(*[jl.location.name for jl in job.job_locations.all()])
    base = (
        CandidateProfile.objects.filter(user__is_active=True, user__role='CANDIDATE')
        .exclude(applications__job=job)
        .select_related('user', 'location')
    )
    found = {}

    # Picked at onboarding: a stored choice, read per candidate.
    if job.category_id:
        for profile in base.filter(extra_data__has_key='onboarding').order_by('-updated_at', '-id'):
            fit = interest_match(job, interests_of(profile))
            if fit and _place_fits(profile, job, job_places):
                found[profile.pk] = (profile, INSTANT if fit == SPECIALIZATION else DIGEST_ONLY,
                                     'specialization' if fit == SPECIALIZATION else INDUSTRY)

    skills = [js.skill.name for js in job.job_skills.all()]
    if skills:
        wanted = Q()
        for name in skills:
            wanted |= Q(candidate_skills__skill__name__iexact=name)
        for profile in base.filter(wanted).distinct().order_by('-updated_at', '-id'):
            if profile.pk not in found and _place_fits(profile, job, job_places):
                found[profile.pk] = (profile, DIGEST_ONLY, 'skills')

    # Closest fits first, so a candidate's daily limit goes to the best matches.
    order = {'specialization': 0, 'industry': 1, 'skills': 2}
    return sorted(found.values(), key=lambda row: order[row[2]])


def _queue_for_digest(job, profile, now):
    """Adds the job to the candidate's next daily digest, once."""
    from ..models import CandidateProfile

    extra = dict(profile.extra_data or {})
    pending = list(extra.get(DIGEST, []))
    if any(item.get('id') == job.id for item in pending):
        return False
    extra[DIGEST] = [*pending, {'id': job.id, 'at': now.isoformat()}]
    CandidateProfile.objects.filter(pk=profile.pk).update(extra_data=extra)
    profile.extra_data = extra
    return True


def _announce(job, profile, now, origin, kind=INSTANT, why='skills'):
    from ..models import CandidateProfile, Notification

    prefs = alert_prefs(profile)
    if not prefs["email"] and not prefs["in_app"]:
        return False
    if kind == DIGEST_ONLY:
        # Digest mail only; someone who turned email off hears nothing here.
        return prefs["email"] and _queue_for_digest(job, profile, now)
    today = now.astimezone(IST).date().isoformat()
    extra = dict(profile.extra_data or {})
    log = extra.get('job_alert_log') or {}
    count = log.get('count', 0) if log.get('day') == today else 0
    if count >= MAX_PER_CANDIDATE_A_DAY:
        # Over today's limit: the job still reaches them, in the digest.
        return prefs["email"] and _queue_for_digest(job, profile, now)
    extra['job_alert_log'] = {'day': today, 'count': count + 1}
    hold = prefs["email"] and is_quiet(profile, now)
    if hold:
        extra[HELD] = [*extra.get(HELD, []), job.id]
    # update() leaves updated_at alone, which recruiter search sorts by.
    CandidateProfile.objects.filter(pk=profile.pk).update(extra_data=extra)
    profile.extra_data = extra

    company = (job.hr.company_name or 'An employer').strip()
    places = ', '.join(jl.location.name for jl in job.job_locations.all())
    if prefs["in_app"]:
        Notification.objects.create(
            user=profile.user, notification_type='JOB_ALERT',
            title=f"New job for you: {job.title}",
            message=f"{company} is hiring{' in ' + places if places else ''}. This is in your chosen interest.",
            reference_type='Job', reference_id=job.id,
        )
    if prefs["email"] and not hold:
        _email(job, profile, origin)
    return True


def _email(job, profile, origin):
    from ..api.email_utils import _render_black_bold_html, send_platform_email

    company = (job.hr.company_name or 'An employer').strip()
    places = ', '.join(jl.location.name for jl in job.job_locations.all())
    url = f"{origin}/candidate/jobs/{job.id}"
    name = profile.full_name or profile.user.get_full_name() or 'there'
    area = job.category.name if job.category_id else 'job'
    rows = [("Job Title", job.title), ("Company", company), ("Location", places),
            ("Work Mode", job.work_mode.name if job.work_mode else '')]
    headline = f"A new {area} job was posted, which is your interest."
    plain = (
        f"Hello {name},\n\n{headline}\n\n"
        + '\n'.join(f"{k}: {v}" for k, v in rows if v)
        + f"\n\nView and apply: {url}\n\nTo stop these emails, open your settings: {origin}/candidate/settings\n"
    )
    html = _render_black_bold_html(
        heading=f"A new {area} job for you",
        body_paragraphs_html=[
            f"Hello <strong>{escape(name)}</strong>,",
            escape(headline),
            f"<a href=\"{escape(origin)}/candidate/settings\" style=\"color:#000;\">Change your job alert settings</a>",
        ],
        details_rows=rows, cta_label="View and Apply", cta_url=url,
    )
    _sent, error = send_platform_email(profile.user.email, f"TN Jobz: New job - {job.title} at {company}",
                                       plain, html_message=html)
    if error:
        print(f"[JOB ALERT EMAIL ERROR] job {job.id}, candidate profile {profile.id}: {error}")


def _open_jobs(ids, profile, today):
    from ..models import Job

    return list(
        Job.objects.filter(pk__in=ids, status=Job.Status.PUBLISHED)
        .filter(Q(application_deadline__isnull=True) | Q(application_deadline__gte=today))
        .exclude(applications__candidate=profile)
        .select_related('hr', 'work_mode')
        .prefetch_related('job_locations__location')
        .order_by('-published_at', '-id')
    )


def _digest_email(jobs, profile, origin):
    from ..api.email_utils import _render_black_bold_html, send_platform_email

    name = profile.full_name or profile.user.get_full_name() or 'there'
    shown = jobs[:MAX_IN_DIGEST]
    rows = []
    for job in shown:
        company = (job.hr.company_name or 'An employer').strip()
        places = ', '.join(jl.location.name for jl in job.job_locations.all())
        rows.append((job.title, f"{company}{' - ' + places if places else ''}"))
    more = len(jobs) - len(shown)
    count = len(jobs)
    label = f"{count} new job{'s match' if count != 1 else ' matches'} your profile"
    url = f"{origin}/candidate/jobs"
    plain = (
        f"Hello {name},\n\n{label}:\n\n" + '\n'.join(f"- {t}: {d}" for t, d in rows)
        + (f"\n...and {more} more" if more else '')
        + f"\n\nSee them all: {url}\n\nTo stop these emails, open your settings: {origin}/candidate/settings\n"
    )
    html = _render_black_bold_html(
        heading=label[0].upper() + label[1:],
        body_paragraphs_html=[
            f"Hello <strong>{escape(name)}</strong>,",
            "These jobs were posted recently and fit your interests or skills."
            + (f" Plus {more} more on the site." if more else ''),
            f"<a href=\"{escape(origin)}/candidate/settings\" style=\"color:#000;\">Change your job alert settings</a>",
        ],
        details_rows=rows, cta_label="View Jobs", cta_url=url,
    )
    _sent, error = send_platform_email(profile.user.email, f"TN Jobz: {label}", plain, html_message=html)
    if error:
        print(f"[JOB DIGEST EMAIL ERROR] candidate profile {profile.id}: {error}")


def send_daily_digests(now, origin):
    """
    One email a day per candidate, from 9 AM Indian time and outside quiet hours.
    It holds the jobs queued before 9 AM today; later ones go in tomorrow's.
    """
    from ..models import CandidateProfile, Notification

    ist_now = now.astimezone(IST)
    if ist_now.hour < DIGEST_FROM_HOUR:
        return 0
    today = ist_now.date()
    cutoff = datetime.combine(today, datetime.min.time().replace(hour=DIGEST_FROM_HOUR), tzinfo=IST)
    sent = 0
    waiting = CandidateProfile.objects.filter(extra_data__has_key=DIGEST, user__is_active=True).values_list('pk', flat=True)
    for pk in list(waiting):
        with transaction.atomic():
            # Taking the list under a lock keeps two servers from both sending it.
            profile = CandidateProfile.objects.select_for_update().get(pk=pk)
            extra = dict(profile.extra_data or {})
            if extra.get(DIGEST_DAY) == today.isoformat() or is_quiet(profile, now):
                continue
            due, later = [], []
            for item in extra.get(DIGEST, []):
                try:
                    queued = datetime.fromisoformat(item['at'])
                except (KeyError, TypeError, ValueError):
                    queued = cutoff - timedelta(days=1)
                (due if queued < cutoff else later).append(item)
            if not due:
                continue
            if later:
                extra[DIGEST] = later
            else:
                extra.pop(DIGEST, None)
            extra[DIGEST_DAY] = today.isoformat()
            CandidateProfile.objects.filter(pk=pk).update(extra_data=extra)
        prefs = alert_prefs(profile)
        if not prefs["email"]:
            continue
        jobs = _open_jobs([item['id'] for item in due], profile, today)
        if not jobs:
            continue
        _digest_email(jobs, profile, origin)
        if prefs["in_app"]:
            Notification.objects.create(
                user=profile.user, notification_type='JOB_ALERT',
                title=f"{len(jobs)} new job{'s match' if len(jobs) != 1 else ' matches'} your profile",
                message="Open Jobs to see them.", reference_type='Jobs',
            )
        sent += 1
    return sent


def send_held_alerts(now, origin):
    """Emails the alerts that waited for quiet hours to end, skipping jobs no longer open."""
    from ..models import CandidateProfile, Job

    today = now.astimezone(IST).date()
    waiting = CandidateProfile.objects.filter(extra_data__has_key=HELD, user__is_active=True).values_list('pk', flat=True)
    for pk in list(waiting):
        with transaction.atomic():
            # Taking the list under a lock keeps two servers from both sending it.
            profile = CandidateProfile.objects.select_for_update().get(pk=pk)
            if is_quiet(profile, now):
                continue
            extra = dict(profile.extra_data or {})
            ids = extra.pop(HELD, [])
            CandidateProfile.objects.filter(pk=pk).update(extra_data=extra)
        if not ids or not alert_prefs(profile)["email"]:
            continue
        jobs = (
            Job.objects.filter(pk__in=ids, status=Job.Status.PUBLISHED)
            .filter(Q(application_deadline__isnull=True) | Q(application_deadline__gte=today))
            .exclude(applications__candidate=profile)
            .select_related('hr', 'work_mode')
            .prefetch_related('job_locations__location')
        )
        for job in jobs:
            _email(job, profile, origin)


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
    send_held_alerts(now, origin)
    told = 0
    for job in jobs:
        # Claiming the job first keeps two servers from both announcing it.
        if not Job.objects.filter(pk=job.pk, alerts_sent_at__isnull=True).update(alerts_sent_at=now):
            continue
        sent_for_job = 0
        for profile, kind, why in matching_candidates(job):
            if sent_for_job >= MAX_PER_JOB:
                break
            sent_for_job += bool(_announce(job, profile, now, origin, kind, why))
        told += sent_for_job
    send_daily_digests(now, origin)
    return told
