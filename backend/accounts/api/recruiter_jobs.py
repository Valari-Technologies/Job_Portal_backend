"""
A recruiter reading, editing and closing one of their own jobs.

Submitting a draft or rejected job is EmployerJobSubmitView in views.py.
Reposting is an ordinary new job post, prefilled by the frontend from the GET here.
"""
from datetime import date

from django.db import transaction
from django.utils import timezone
from rest_framework import permissions, status
from rest_framework.response import Response
from rest_framework.views import APIView

from ..models import Department, EmploymentType, Job, WorkMode
from ..services.audit_service import log_audit_event
from ..services.job_closed import inform_waiting_applicants, waiting_applications
from ..services.screening import clean_questions
from .permissions import IsHRRole
from ..services.catalog import CatalogError, clean_skill_list, resolve_job_category
from .views import (
    employer_can_publish_instantly, latest_rejection_reason,
    _set_job_employment_type, _set_job_location, _set_job_skills,
    notify_super_admins_and_moderators,
)

EDITABLE = (Job.Status.DRAFT, Job.Status.PENDING_REVIEW, Job.Status.PUBLISHED, Job.Status.REJECTED)
CLOSABLE = (Job.Status.PENDING_REVIEW, Job.Status.PUBLISHED)
BENEFITS_HEADING = 'Benefits & Perks:'
OPENINGS_LABEL = 'Number of Openings:'


def _error(message, code=status.HTTP_400_BAD_REQUEST):
    return Response({"detail": message}, status=code)


def _own_job(user, pk, lock=False):
    jobs = Job.objects.select_for_update() if lock else Job.objects
    return jobs.filter(pk=pk, hr__user=user).first()


def _is_generated_requirements(text):
    """True when the text was built from the form's benefits and openings."""
    return not text or text.startswith(BENEFITS_HEADING) or text.startswith(OPENINGS_LABEL)


def _bullets(text):
    return [line.lstrip('• ').strip() for line in (text or '').splitlines() if line.strip()]


def _form_data(job):
    """The job in the shape of the frontend's job form."""
    places = {}
    job_location = job.job_locations.select_related('location').first()
    place = job_location.location if job_location else None
    while place and place.location_type.lower() not in places:
        places[place.location_type.lower()] = place.name
        place = place.parent

    benefits, openings = [], '1'
    if _is_generated_requirements(job.requirements):
        for line in (job.requirements or '').splitlines():
            if line.startswith('•'):
                benefits.append(line.lstrip('• ').strip())
            elif line.startswith(OPENINGS_LABEL):
                openings = line[len(OPENINGS_LABEL):].strip()

    education, _, degree = (job.education_requirement or '').partition(' - ')
    category = job.category
    parent = category.parent if category else None
    period = (job.salary_period or '').lower()

    def number(value):
        return '' if value is None else str(int(value))

    return {
        "title": job.title,
        "industry": parent.name if parent else '',
        "department": job.department.name if job.department else '',
        "category": category.name if category else '',
        "workMode": job.work_mode.name if job.work_mode else '',
        "state": places.get('state') or places.get('state_district') or '',
        "district": places.get('district') or places.get('state_district') or '',
        "city": places.get('city', ''),
        "locality": places.get('locality', ''),
        "employmentType": job.employment_type or '',
        "minExperience": number(job.experience_min),
        "maxExperience": number(job.experience_max),
        "numberOfOpenings": openings,
        "applicationType": 'Simple Apply' if job.application_type == 'SIMPLE_LOCAL' else 'Profile/Resume Application',
        "minSalary": number(job.salary_min),
        "maxSalary": number(job.salary_max),
        "salaryType": 'PER_YEAR' if 'year' in period else 'PER_HOUR' if 'hour' in period else 'PER_MONTH',
        "currency": 'INR',
        "hideSalary": bool(job.hide_salary),
        "description": job.description,
        "responsibilities": _bullets(job.responsibilities) or [''],
        "skills": [js.skill.name for js in job.job_skills.select_related('skill')],
        "education": education,
        "degree": degree,
        "benefits": benefits,
        "deadline": job.application_deadline.isoformat() if job.application_deadline else '',
        "screeningQuestions": job.screening_questions or [],
    }


def _by_name(model, name, **defaults):
    if not name:
        return None
    return model.objects.filter(name__iexact=name).first() or model.objects.create(name=name, **defaults)


def _apply_form(job, data):
    """Copy the submitted form onto the job. Returns an error message, or None."""
    def text(key):
        return str(data.get(key) or '').strip()

    def number(key):
        return int(float(text(key))) if text(key) else None

    is_draft = job.status == Job.Status.DRAFT
    if not text('title'):
        return 'Job title is required.'
    if not is_draft and not (text('description') and text('category') and text('workMode')):
        return 'Description, category and work mode are required.'
    try:
        experience = number('minExperience'), number('maxExperience')
        salary = number('minSalary'), number('maxSalary')
        deadline = date.fromisoformat(text('deadline')[:10]) if text('deadline') else None
    except (ValueError, OverflowError):
        return 'Experience, salary or deadline is not valid.'
    for low, high in (experience, salary):
        if (low or 0) < 0 or (high or 0) < 0 or (low is not None and high is not None and low > high):
            return 'Minimum cannot be negative or more than the maximum.'
    if deadline and deadline < timezone.now().date() and not is_draft:
        return 'Deadline cannot be before today.'

    # Left alone when the client does not send them.
    if 'screeningQuestions' in data:
        questions, problem = clean_questions(data.get('screeningQuestions'))
        if problem:
            return problem
        job.screening_questions = questions

    job.title = text('title')
    job.description = text('description')
    job.department = _by_name(Department, text('department'))
    try:
        clean_skill_list(data.get('skills'))
        job.category = resolve_job_category(data.get('industry'), text('category'))
    except CatalogError as exc:
        return str(exc)
    job.work_mode = _by_name(WorkMode, text('workMode'), is_active=True)
    job.employment_type = text('employmentType') or None
    job.experience_min, job.experience_max = experience
    job.experience_required = experience[0] or 0
    job.salary_min, job.salary_max = salary
    job.salary_period = {'PER_YEAR': 'year', 'PER_HOUR': 'hour'}.get(text('salaryType'), 'month')
    job.application_type = 'SIMPLE_LOCAL' if 'SIMPLE' in text('applicationType').upper() else 'PROFILE_RESUME'
    job.application_deadline = deadline
    if 'hideSalary' in data:
        job.hide_salary = bool(data.get('hideSalary'))
    job.education_requirement = f"{text('education')} - {text('degree')}".strip(' -') or None
    job.responsibilities = "\n".join(
        f"• {item}" for item in data.get('responsibilities') or [] if str(item).strip()
    )
    # Requirements written some other way are left as they are.
    if _is_generated_requirements(job.requirements):
        blocks = []
        if data.get('benefits'):
            blocks.append(BENEFITS_HEADING + "\n" + "\n".join(f"• {b}" for b in data['benefits']))
        if text('numberOfOpenings'):
            blocks.append(f"{OPENINGS_LABEL} {text('numberOfOpenings')}")
        job.requirements = "\n\n".join(blocks)
    return None


def _edit_needs_review(job):
    """True when saving a change to this live job sends it back for admin approval."""
    return job.status == Job.Status.PUBLISHED and not employer_can_publish_instantly(job.hr)


class RecruiterJobDetailView(APIView):
    permission_classes = (permissions.IsAuthenticated, IsHRRole)

    def get(self, request, pk):
        job = _own_job(request.user, pk)
        if job is None:
            return _error('Job not found.', status.HTTP_404_NOT_FOUND)
        return Response({
            "id": str(job.id),
            "status": job.status,
            "form": _form_data(job),
            "edit_needs_review": _edit_needs_review(job),
            "rejection_reason": latest_rejection_reason(job),
        })

    def patch(self, request, pk):
        with transaction.atomic():
            job = _own_job(request.user, pk, lock=True)
            if job is None:
                return _error('Job not found.', status.HTTP_404_NOT_FOUND)
            if job.status not in EDITABLE:
                return _error('A closed or expired job cannot be edited. Use Repost.')

            problem = _apply_form(job, request.data)
            if problem:
                transaction.set_rollback(True)
                return _error(problem)

            # A live job that changes is reviewed again, unless the employer is trusted.
            needs_review = _edit_needs_review(job)
            if needs_review:
                job.status = Job.Status.PENDING_REVIEW
            job.save()

            job.job_locations.all().delete()
            _set_job_location(job, request.data)
            job.job_skills.all().delete()
            _set_job_skills(job, request.data.get('skills'))
            job.job_employment_types.all().delete()
            _set_job_employment_type(job, job.employment_type)

            if needs_review:
                notify_super_admins_and_moderators(
                    notification_type='JOB_PENDING_APPROVAL',
                    title=f"Edited Job Needs Approval: {job.title}",
                    message=f"'{job.hr.company_name or request.user.email}' edited job '{job.title}' (ID: #{job.id}).",
                    reference_type='Job',
                    reference_id=job.id,
                    hr_user=request.user,
                )
            else:
                notify_super_admins_and_moderators(
                    notification_type='JOB_UPDATED',
                    title=f"Job Updated: {job.title}",
                    message=f"'{job.hr.company_name or request.user.email}' updated job '{job.title}' (ID: #{job.id}).",
                    reference_type='Job',
                    reference_id=job.id,
                    hr_user=request.user,
                )
            log_audit_event(
                actor=request.user, action='JOB_EDIT', target_type='Job', target_id=job.id,
                target_repr=f"Job #{job.id} - {job.title}", outcome='SUCCESS',
                description=f"Employer edited job #{job.id}", request=request,
            )

        return Response({"id": str(job.id), "status": job.status, "sent_for_review": needs_review})


class RecruiterJobCloseView(APIView):
    permission_classes = (permissions.IsAuthenticated, IsHRRole)

    def get(self, request, pk):
        """How many applicants would be told, so the recruiter knows before closing."""
        job = _own_job(request.user, pk)
        if job is None:
            return _error('Job not found.', status.HTTP_404_NOT_FOUND)
        return Response({"waiting": waiting_applications(job).count()})

    def post(self, request, pk):
        with transaction.atomic():
            job = _own_job(request.user, pk, lock=True)
            if job is None:
                return _error('Job not found.', status.HTTP_404_NOT_FOUND)
            if job.status not in CLOSABLE:
                return _error('Only a published or pending job can be closed.')
            job.status = Job.Status.CLOSED
            job.closed_at = timezone.now()
            job.save(update_fields=['status', 'closed_at', 'updated_at'])
            informed = inform_waiting_applicants(job, request)
            notify_super_admins_and_moderators(
                notification_type='JOB_CLOSED',
                title=f"Job Closed: {job.title}",
                message=f"'{job.hr.company_name or request.user.email}' closed job '{job.title}' (ID: #{job.id}).",
                reference_type='Job',
                reference_id=job.id,
                hr_user=request.user,
            )
            log_audit_event(
                actor=request.user, action='JOB_CLOSE', target_type='Job', target_id=job.id,
                target_repr=f"Job #{job.id} - {job.title}", outcome='SUCCESS',
                description=f"Employer closed job #{job.id}", request=request,
            )
        return Response({"id": str(job.id), "status": job.status, "informed": informed})
