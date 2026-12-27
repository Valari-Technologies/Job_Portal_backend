import re
import json
import logging
from django.core.cache import cache
from django.utils import timezone
from django.db import transaction
from django.db.models import Q
from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework import permissions, status
from accounts.models import (
    CandidateProfile, Job, Application, ApplicationActivity, 
    ApplicationStatusHistory, Notification, Resume
)
from accounts.api.gemini_service import call_gemini, get_gemini_api_key
from accounts.api.offers import today as local_today
from accounts.api.views import notify_super_admins_and_moderators
from accounts.services import nexiv, nexiv_coach
from accounts.services.plan_perks import plan_rank
from accounts.services.screening import evaluate_answers, public_questions
from accounts.services.resume_score import resume_fit, resume_text
from accounts.services.job_match import open_jobs

logger = logging.getLogger(__name__)


class IsCandidateRole(permissions.BasePermission):
    """Allows access only to authenticated candidate users."""
    def has_permission(self, request, view):
        return (
            request.user 
            and request.user.is_authenticated 
            and request.user.role == 'CANDIDATE'
        )


def _get_candidate_profile(user):
    try:
        return user.candidate_profile
    except Exception:
        return None


def _ai_text(user, prompt, system_instruction):
    """An AI-written reply, or None when there is no key, the daily limit is used up, or the call fails."""
    if not get_gemini_api_key() or not nexiv.allow_ai(user, local_today()):
        return None
    try:
        # The host stops a web request after about 30 seconds.
        result = call_gemini(prompt, system_instruction=system_instruction, budget=20)
    except Exception as llm_err:
        logger.warning(f"Gemini conversational reply notice: {llm_err}")
        return None
    text = (result.get("text") or "").strip()
    return text if result.get("success") and text else None


def _ai_json(user, prompt, system_instruction):
    """An AI reply read as a JSON object, or None. Counts against the same daily limit."""
    if not get_gemini_api_key() or not nexiv.allow_ai(user, local_today()):
        return None
    try:
        result = call_gemini(prompt, system_instruction=system_instruction, json_mode=True, budget=20)
    except Exception as llm_err:
        logger.warning(f"Gemini json reply notice: {llm_err}")
        return None
    return nexiv_coach._json(result.get("text")) if result.get("success") else None


def _candidate_skill_names(candidate):
    return set(s.skill.name.lower() for s in candidate.candidate_skills.all())


def _job_card(job, candidate_skills, applied_job_ids):
    """One job as the chat window shows it."""
    job_skills = set(js.skill.name.lower() for js in job.job_skills.all())
    matched_skills = list(candidate_skills.intersection(job_skills))
    locations = [jl.location.name for jl in job.job_locations.all()]
    raw_app_type = str(job.application_type or 'PROFILE_RESUME').upper()
    return {
        "id": job.id,
        "title": job.title,
        "company": job.hr.company_name if job.hr else "Verified Employer",
        "location": ", ".join(locations) if locations else "Tamil Nadu",
        "salary": nexiv.salary_text(job),
        "work_mode": job.work_mode.name if job.work_mode else "",
        "experience": f"{job.experience_min or 0}-{job.experience_max or 2} Yrs",
        "matched_skills": matched_skills,
        "skills": [js.skill.name for js in job.job_skills.all()[:4]],
        "already_applied": job.id in applied_job_ids,
        "resume_required": not ('SIMPLE' in raw_app_type or 'LOCAL' in raw_app_type),
        "score": len(matched_skills) * 25,
    }


def get_recommended_jobs(candidate, query_text="", search=None):
    """
    Open jobs for a search.
    Returns: (exact_matches, profile_matches, specific_requested, search)
    """
    search = search or nexiv.read_search(query_text)
    # The same jobs the jobs page lists: not ones from a closed employer account.
    active_jobs = open_jobs().order_by('-published_at', '-created_at')
    applied_job_ids = set(
        Application.objects.filter(candidate=candidate).values_list('job_id', flat=True)
    )
    candidate_skills = _candidate_skill_names(candidate)
    words = search['keywords'].split()
    specific_requested = bool(words) or nexiv.has_filters(search)

    exact_matches = []
    profile_matches = []

    rank = {}
    for job in active_jobs:
        card = _job_card(job, candidate_skills, applied_job_ids)
        rank[job.id] = plan_rank(job.plan_id)
        profile_matches.append(card)

        # Every filter has to pass; any one search word is enough.
        if not specific_requested or not nexiv.matches_filters(job, search):
            continue
        query_score = 0
        if words:
            job_skills = [js.skill.name.lower() for js in job.job_skills.all()]
            if any(t in job.title.lower() for t in words):
                query_score += 50
            if any(t in s for t in words for s in job_skills):
                query_score += 40
            if job.hr and any(t in (job.hr.company_name or '').lower() for t in words):
                query_score += 30
            if not query_score:
                continue
        exact_matches.append({**card, "score": card["score"] + query_score})

    # Premium jobs first, then Professional, then Basic; then jobs not yet applied to, then the best fit.
    exact_matches.sort(key=lambda x: (rank[x["id"]], not x["already_applied"], x["score"]), reverse=True)
    profile_matches.sort(key=lambda x: (rank[x["id"]], not x["already_applied"], x["score"]), reverse=True)

    return exact_matches[:8], profile_matches[:8], specific_requested, search


def apply_job_for_candidate(candidate, job_id, user, note='', screening_answers=None):
    """
    Safely executes a job application for the candidate with atomic guarantees.
    Prevents duplicate submissions, enforces deadlines, and logs AI provenance.
    """
    try:
        job = Job.objects.select_related('hr', 'hr__user').get(pk=job_id)
    except Job.DoesNotExist:
        return {
            "success": False,
            "message": "Job listing not found or has been removed."
        }

    # 1. Enforce Job Status
    if job.status != Job.Status.PUBLISHED:
        return {
            "success": False,
            "message": f"This job is currently {job.get_status_display().lower()} and not accepting applications."
        }

    if job.hr and not job.hr.user.is_active:
        return {"success": False, "message": "This job is not accepting applications."}

    # 2. Check Application Deadline
    today = timezone.now().date()
    if job.application_deadline and job.application_deadline < today:
        return {
            "success": False,
            "message": f"The deadline for this job was {job.application_deadline.strftime('%b %d, %Y')}. Applications are closed."
        }

    # 3. Check for Duplicate Application
    existing = Application.objects.filter(candidate=candidate, job=job).first()
    if existing:
        return {
            "success": False,
            "message": f"You have already applied for '{job.title}' at {job.hr.company_name if job.hr else 'this employer'}. Current status: {existing.get_status_display()}."
        }

    # 4. Check Application Type & Resume Requirement
    raw_app_type = str(job.application_type or 'PROFILE_RESUME').upper()
    is_simple_local = 'SIMPLE' in raw_app_type or 'LOCAL' in raw_app_type
    effective_app_type = 'SIMPLE_LOCAL' if is_simple_local else 'PROFILE_RESUME'

    # Resolve candidate resume (Resume model uses is_default, not is_primary)
    resume_obj = Resume.objects.filter(candidate=candidate).order_by('-is_default', '-updated_at').first()

    # If the job requires a resume (Professional / Profile Resume) and candidate has none
    if not is_simple_local and not resume_obj:
        return {
            "success": False,
            "requires_resume": True,
            "job_id": job.id,
            "job_title": job.title,
            "company": job.hr.company_name if job.hr else "Company",
            "message": (
                f"📄 A resume is required for **'{job.title}'** at **{job.hr.company_name if job.hr else 'this company'}** (Professional Role).\n\n"
                f"You haven't uploaded a resume yet. Click **Upload Resume** below to upload your PDF/DOCX right here, then apply!"
            )
        }

    # The employer's questions are answered by the candidate themselves, never by Nexiv.
    screening_snapshot = []
    if job.screening_questions:
        if screening_answers is None:
            return {
                "success": False,
                "needs_screening": True,
                "job_id": job.id,
                "message": f"**'{job.title}'** asks a few screening questions. I need your answers before I can apply."
            }
        screening_snapshot, problem = evaluate_answers(job.screening_questions, screening_answers)
        if problem:
            return {
                "success": False,
                "needs_screening": True,
                "job_id": job.id,
                "message": f"'{job.title}': {problem} The employer may have changed the questions, so open the job page to apply."
            }

    # 5. Create Application in an atomic transaction
    with transaction.atomic():
        application = Application.objects.create(
            job=job,
            candidate=candidate,
            resume=resume_obj,
            application_type='AI_COPILOT',
            screening_answers=screening_snapshot,
            status=Application.Status.APPLIED,
            remarks=(note or '').strip()[:600] or 'Applied via Nexiv on candidate instruction'
        )

        ApplicationStatusHistory.objects.create(
            application=application,
            status='APPLIED',
            changed_by=user,
            notes='Application submitted automatically by Nexiv on candidate command'
        )

        # Notify Recruiter/Employer
        if job.hr and job.hr.user:
            try:
                Notification.objects.create(
                    user=job.hr.user,
                    notification_type='NEW_APPLICATION',
                    title='New Job Application Received',
                    message=f"{user.get_full_name() or user.username} applied for '{job.title}'.",
                    reference_type='Application',
                    reference_id=application.id
                )
                notify_super_admins_and_moderators(
                    notification_type='APPLICATION_SUBMITTED',
                    title=f"New Application for {job.title}",
                    message=f"Candidate '{user.get_full_name() or user.username}' applied for '{job.title}' at '{job.hr.company_name or job.hr.user.email}'.",
                    reference_type='Application',
                    reference_id=application.id,
                    hr_user=job.hr.user,
                )
            except Exception as notify_err:
                logger.warning("Could not send recruiter notification: %s", notify_err)

    try:
        from .email_utils import send_application_lifecycle_email
        send_application_lifecycle_email(application, 'APPLIED')
    except Exception as mail_err:
        logger.warning("Could not send application lifecycle email: %s", mail_err)

    resume_note = ""
    if is_simple_local and not resume_obj:
        resume_note = "\n\n💡 *Note: For this job, a resume is not required (Simple / Local role), so your application was submitted directly with your candidate profile.*"

    return {
        "success": True,
        "application_id": application.id,
        "job_title": job.title,
        "company": job.hr.company_name if job.hr else "Company",
        "applied_at": application.applied_at.isoformat(),
        "message": f"Successfully applied for '{job.title}' at {job.hr.company_name if job.hr else 'Employer'}!{resume_note}"
    }


def get_candidate_application_summary(candidate):
    """Returns candidate's recent applications and their statuses."""
    apps = Application.objects.filter(
        candidate=candidate
    ).select_related('job', 'job__hr').order_by('-applied_at')[:6]

    results = []
    for app in apps:
        results.append({
            "id": app.id,
            "job_id": app.job.id,
            "title": app.job.title,
            "company": app.job.hr.company_name if app.job.hr else "Employer",
            "status": app.get_status_display(),
            "applied_via": app.application_type or "MANUAL",
            "applied_at": app.applied_at.strftime("%b %d, %Y")
        })
    return results


def get_candidate_profile_summary(candidate):
    """
    Extracts structured summary of the candidate's real profile data.
    """
    skills = [s.skill.name for s in candidate.candidate_skills.all()] if hasattr(candidate, 'candidate_skills') else []
    profile_completion = getattr(candidate, 'profile_completion', 0) or 0
    experiences = list(candidate.experiences.all()) if hasattr(candidate, 'experiences') else []
    educations = list(candidate.educations.all()) if hasattr(candidate, 'educations') else []

    missing = []
    if not skills:
        missing.append("Skills & Tech Stack (Add programming languages & technologies)")
    if not experiences and (candidate.experience_total or 0) == 0:
        missing.append("Work Experience")
    if not educations and not candidate.college and not candidate.degree:
        missing.append("Education Details")
    if not candidate.user.first_name and not getattr(candidate, 'title', None):
        missing.append("Professional Headline")

    return {
        "skills": skills,
        "profile_completion": profile_completion,
        "experience_total": candidate.experience_total or 0,
        "has_skills": bool(skills),
        "is_complete": profile_completion >= 80,
        "missing_sections": missing,
        "college": candidate.college,
        "degree": candidate.degree,
        "full_name": candidate.user.get_full_name() or candidate.user.username
    }


class CandidateAICopilotChatView(APIView):
    """
    Intelligent AI Career Copilot endpoint for candidates.
    Understands commands, queries live database jobs, executes automated
    job applications upon user command, and provides application tracking.
    """
    permission_classes = [permissions.IsAuthenticated, IsCandidateRole]

    def post(self, request):
        user = request.user
        candidate = _get_candidate_profile(user)
        if not candidate:
            return Response(
                {"error": "Candidate profile not found."},
                status=status.HTTP_400_BAD_REQUEST
            )

        user_message = request.data.get('message', '').strip()
        command_action = request.data.get('action') # Explicit action: 'APPLY_JOB' | 'RECOMMEND_JOBS' | 'TRACK_APPLICATIONS'
        target_job_id = request.data.get('job_id')

        # 1. DIRECT ACTION EXECUTION: 'APPLY_JOB'
        if command_action == 'APPLY_JOB' and target_job_id:
            apply_res = apply_job_for_candidate(candidate, target_job_id, user)
            if apply_res.get("needs_screening"):
                # The employer's questions are the candidate's to answer: show them in a plan card.
                job = open_jobs().filter(pk=apply_res["job_id"]).first()
                if job:
                    card = _job_card(job, _candidate_skill_names(candidate), set())
                    return self._plan_card(candidate, user, [card], {job.pk: job})
            if apply_res["success"]:
                reply = (
                    f"🎉 Done! I have submitted your application for **{apply_res['job_title']}** at **{apply_res['company']}**.\n\n"
                    f"You can track its live progress anytime in your **Applications** tab."
                )
                suggested = ["Show my applications", "Find more jobs"]
            else:
                reply = f"⚠️ {apply_res['message']}"
                suggested = (
                    ["Upload Resume", "Show my applications", "Find more jobs"]
                    if apply_res.get("requires_resume")
                    else ["Show my applications", "Find more jobs"]
                )

            return Response({
                "reply": reply,
                "action_result": apply_res,
                "suggested_actions": suggested
            })

        history = nexiv.clean_history(request.data.get('history'))
        context = nexiv.clean_context(request.data.get('context'))
        # Tamil and Tanglish: the usual rules read an English copy; career answers still see the
        # candidate's own words so the AI can reply in the same style.
        original_message = user_message
        tamil = bool(not command_action and nexiv.is_tamil(user_message))
        if tamil:
            user_message = nexiv.normalize(user_message)
            if nexiv.needs_translation(original_message, user_message):
                english = _ai_text(user, nexiv.translate_prompt(original_message), nexiv.TRANSLATE_SYSTEM)
                if english:
                    user_message = english.splitlines()[0][:300]
        kind = None if command_action else nexiv.intent(user_message)

        # Answered straight from the candidate's records, so nothing can be made up.
        if kind == 'job_fit':
            return self._job_fit(candidate, user_message, context)
        if kind == 'mock':
            return self._mock(candidate, user_message, context, tamil)
        if kind == 'plan_apply':
            return self._plan_apply(candidate, user, user_message, tamil)
        if kind == 'interviews':
            return Response({
                "reply": nexiv.interviews_answer(candidate, local_today()),
                "suggested_actions": ["Open Interviews", "Track my applications"]
            })
        if kind == 'offers':
            return Response({
                "reply": nexiv.offers_answer(candidate),
                "suggested_actions": ["Open Applications", "Recommend jobs matching my skills"]
            })
        if kind == 'saved':
            return self._saved(candidate)

        # 2. DIRECT ACTION EXECUTION: 'TRACK_APPLICATIONS'
        if command_action == 'TRACK_APPLICATIONS' or (kind != 'career' and any(kw in user_message.lower() for kw in ['track', 'my applications', 'applied jobs', 'status of my'])):
            apps = get_candidate_application_summary(candidate)
            if not apps:
                reply = "You haven't submitted any job applications yet. Tell me what kind of job you're looking for, and I'll find matching openings for you!"
            else:
                ai_count = sum(1 for a in apps if a['applied_via'] == 'AI_COPILOT')
                reply = f"You have **{len(apps)} recent application(s)** on record"
                if ai_count > 0:
                    reply += f" ({ai_count} applied via Nexiv ✨)"
                reply += ". Here is your latest status:"

            return Response({
                "reply": reply,
                "applications": apps,
                "suggested_actions": ["Recommend jobs matching my skills", "Apply to a new job"]
            })

        # 3. DIRECT INTENT: 'PROFILE_OR_SKILLS_QUERY'
        lower_msg = user_message.lower()
        normalized_msg = re.sub(r'[^\w\s]', '', lower_msg).strip()

        # 2b. CONVERSATIONAL GREETINGS & SMALL-TALK INTENT
        greeting_phrases = {
            'hi', 'hii', 'hiii', 'hai', 'hello', 'helo', 'hey', 'heyy', 'hola',
            'howdy', 'yo', 'sup', 'namaste', 'vanakkam',
            'good morning', 'good afternoon', 'good evening', 'gm', 'ga', 'ge',
            'hi there', 'hello there', 'hey there', 'hi nexiv', 'hello nexiv', 'hey nexiv',
            'whats up', 'what is up', 'how are you', 'how r u', 'how do you do'
        }
        thanks_phrases = {
            'thanks', 'thank you', 'thank u', 'thx', 'ty', 'tq',
            'ok', 'okay', 'k', 'cool', 'great', 'nice', 'awesome', 'got it', 'fine'
        }
        bye_phrases = {'bye', 'goodbye', 'good bye', 'see you', 'cya', 'take care'}
        help_phrases = {'help', 'help me', 'who are you', 'what can you do', 'menu', 'options'}

        is_greeting = normalized_msg in greeting_phrases or bool(
            re.match(r'^(hi+|hai+|hello+|hey+|vanakkam|namaste)\b(\s+(there|nexiv|ai|bro|sir|mam|team))?$', normalized_msg)
        )
        is_thanks = normalized_msg in thanks_phrases
        is_bye = normalized_msg in bye_phrases
        is_help = normalized_msg in help_phrases

        if not command_action and (is_greeting or is_thanks or is_bye or is_help):
            prof_data = get_candidate_profile_summary(candidate)
            cand_name = prof_data["full_name"] or (user.first_name or user.username or "there")
            has_resume = Resume.objects.filter(candidate=candidate).exists()
            active_jobs_count = open_jobs().count()
            applications_count = Application.objects.filter(candidate=candidate).count()

            live_suggested = []
            if active_jobs_count > 0:
                live_suggested.append("Recommend jobs matching my skills")
            if not has_resume:
                live_suggested.append("Upload Resume")
            if applications_count > 0:
                live_suggested.append("Track my applications")
            if prof_data["profile_completion"] < 80:
                live_suggested.append("Complete Profile")
            if not live_suggested:
                live_suggested = ["Recommend jobs matching my skills", "Track my applications"]

            reply = _ai_text(
                user,
                (
                    f"Candidate Live Context:\n"
                    f"- Name: {cand_name}\n"
                    f"- Profile Completion: {prof_data['profile_completion']}%\n"
                    f"- Skills: {', '.join(prof_data['skills']) if prof_data['skills'] else 'None added yet'}\n"
                    f"- Resume Uploaded: {'Yes' if has_resume else 'No'}\n"
                    f"- Active Platform Jobs: {active_jobs_count}\n"
                    f"- Submitted Applications: {applications_count}\n\n"
                    f"User Message: \"{user_message}\"\n\n"
                    f"Reply naturally, warmly, and directly to the user's message in 1-2 short sentences as Nexiv (TN Jobz AI Career Copilot), "
                    f"using their real context above without making up any numbers or jobs."
                ),
                "You are Nexiv, the live AI Career Copilot for TN Jobz. Respond naturally to any greeting, thanks, goodbye, or help question using the candidate's live context."
            )

            if not reply:
                if is_thanks:
                    reply = f"You're welcome, **{cand_name}**! We currently have **{active_jobs_count}** active job(s) and **{applications_count}** application(s) on your record — let me know anytime you need help."
                elif is_bye:
                    reply = f"Goodbye, **{cand_name}**! Best of luck with your **{applications_count}** application(s) — I'm here whenever you come back."
                elif is_help:
                    reply = (
                        f"Hi **{cand_name}**! I'm **Nexiv**. Based on your live profile (**{prof_data['profile_completion']}%** complete, "
                        f"**{applications_count}** application(s), **{active_jobs_count}** active jobs on TN Jobz), "
                        f"I can match jobs to your skills, upload your resume right here, apply on command, and track your applications."
                    )
                else:
                    resume_hint = "" if has_resume else " You can also upload your resume right here anytime."
                    reply = (
                        f"Hi **{cand_name}**! 👋 There are currently **{active_jobs_count}** active job opening(s) on TN Jobz"
                        f"{' and your profile is ' + str(prof_data['profile_completion']) + '% complete' if prof_data['profile_completion'] else ''}.{resume_hint} How can I help you?"
                    )

            return Response({
                "reply": reply,
                "suggested_actions": live_suggested
            })

        is_profile_query = any(p in lower_msg for p in [
            'my skill', 'my skills', 'what are my skill', "what's my skill", "whats my skill",
            'what is my skill', 'list my skill', 'show my skill', 'tell my skill', 'check my skill',
            'my profile', 'profile status', 'profile strength', 'profile completion', 'finish my profile',
            'complete my profile', 'my experience', 'my education', 'about me', 'who am i', 'my details',
            'how is my profile', 'view my profile'
        ]) and not re.search(r'\bjobs?\b|\brecommend', lower_msg)

        if is_profile_query:
            prof_data = get_candidate_profile_summary(candidate)
            cand_name = prof_data["full_name"]

            if not prof_data["has_skills"]:
                missing_bullets = "\n".join([f"• {m}" for m in prof_data["missing_sections"]]) if prof_data["missing_sections"] else "• Skills & Technologies"
                reply = (
                    f"Hi **{cand_name}**, you haven't added any skills to your profile yet!\n\n"
                    f"📊 **Profile Strength:** {prof_data['profile_completion']}%\n\n"
                    f"Missing items to complete:\n{missing_bullets}\n\n"
                    f"To help me accurately match and recommend jobs for your career, please complete your profile by adding your skills, programming languages, and experience."
                )
                suggested = ["Complete Profile", "Recommend jobs matching my skills", "Track my applications"]
            else:
                skills_list_str = ", ".join(prof_data["skills"])
                reply = (
                    f"Hi **{cand_name}**, here are your recorded profile details:\n\n"
                    f"🎯 **Skills & Tech Stack:** {skills_list_str}\n"
                    f"📊 **Profile Strength:** {prof_data['profile_completion']}%\n"
                    f"💼 **Total Experience:** {prof_data['experience_total']} year(s)\n\n"
                    f"Would you like me to recommend active jobs matching these skills?"
                )
                suggested = ["Recommend jobs matching my skills", "Complete Profile", "Track my applications"]

            # Enhance with Gemini if available
            llm_prompt = (
                f"Candidate Name: {cand_name}\n"
                f"User asked: {user_message}\n"
                f"Candidate Profile Data:\n"
                f"- Profile Completion: {prof_data['profile_completion']}%\n"
                f"- Skills: {', '.join(prof_data['skills']) if prof_data['skills'] else 'No skills added yet'}\n"
                f"- Total Experience: {prof_data['experience_total']} years\n"
                f"- Missing sections: {', '.join(prof_data['missing_sections']) if prof_data['missing_sections'] else 'None'}\n\n"
                f"Answer the user's question directly, accurately, and politely (under 3 sentences). "
                f"If their profile is incomplete or has no skills, clearly explain that they need to complete their profile (mentioning their current completion %) to unlock accurate job matching."
            )
            reply = _ai_text(
                user, llm_prompt,
                "You are Nexiv, the intelligent AI Career Assistant for TN Jobz. Helpful, polite, and practical assistant for job candidates. You understand English and Tamil."
            ) or reply

            return Response({
                "reply": reply,
                "suggested_actions": suggested
            })

        if kind == 'career':
            return self._career(candidate, original_message, history)

        # 4. DIRECT ACTION EXECUTION: 'APPLY_JOB' by natural language
        if lower_msg.startswith("apply") or "apply to" in lower_msg or "apply for" in lower_msg:
            return self._offer_to_apply(candidate, user_message, context)

        # 5. Default: job search, remembering the last one for "only remote ones"
        asked = nexiv.read_search(user_message)
        search = nexiv.follow_up(user_message, asked, context['search'])
        if search is asked and nexiv.looks_like_question(user_message, asked):
            return self._career(candidate, original_message, history)

        exact_matches, profile_matches, specific_requested, search = get_recommended_jobs(candidate, search=search)
        prof_data = get_candidate_profile_summary(candidate)
        has_skills = prof_data["has_skills"]
        skills_str = ", ".join(prof_data["skills"][:4])
        candidate_name = prof_data["full_name"]

        if specific_requested and exact_matches:
            recommended = exact_matches
            label = nexiv.describe(search)
            unapplied = [j for j in recommended if not j['already_applied']]
            if unapplied:
                reply = (
                    nexiv.say(
                        tamil,
                        f"I found **{len(unapplied)}** open {label} for you.\n\n"
                        f"You can click **Apply with Nexiv** on a card below, or tell me *'Apply to {unapplied[0]['title']}'*.",
                        f"**{len(unapplied)}** open {label} kidaichirukku.\n\n"
                        f"Keela irukkara card-la **Apply with Nexiv** click pannunga, illa *'Apply to {unapplied[0]['title']}'* nu sollunga."
                    )
                )
            else:
                reply = nexiv.say(
                    tamil,
                    f"You have already applied to every open match for **{label}**.",
                    f"**{label}** ku irukkara ella open job-kum neenga already apply pannitinga."
                )
        elif specific_requested:
            recommended = profile_matches
            reply = nexiv.say(
                tamil,
                f"There are no open **{nexiv.describe(search)}** right now.",
                f"Ippo open **{nexiv.describe(search)}** illa."
            )
            if recommended:
                reply += nexiv.say(tamil, " Here are other openings you could look at:",
                                   " Vera openings keela irukku:")
        else:
            recommended = profile_matches
            unapplied_count = sum(1 for j in recommended if not j['already_applied'])
            if not recommended:
                reply = "There are no open jobs right now. Please check again later."
            elif not has_skills:
                reply = (
                    f"Hi **{candidate_name}**, you haven't added any skills to your profile yet (your profile completion is at **{prof_data['profile_completion']}%**)!\n\n"
                    f"To get accurate job recommendations, please add your skills in your **Profile**.\n\n"
                    f"In the meantime, here are the newest openings on the platform:"
                )
            else:
                reply = (
                    f"Based on your profile and your skills in **{skills_str}**, I found **{unapplied_count} job opening(s)** for you.\n\n"
                    f"You can click **Apply with Nexiv** on a card below, or ask *'Why does the first one suit me?'*"
                )

        suggested = ["Track my applications"] if has_skills else ["Complete Profile", "Track my applications"]
        if recommended:
            suggested = ["Why does the first one suit me?", "Only remote ones"] + suggested

        return Response({
            "reply": reply,
            "recommended_jobs": recommended,
            "search": search,
            "suggested_actions": suggested
        })

    def _career(self, candidate, message, history):
        facts = get_candidate_profile_summary(candidate)
        lines = (
            f"- Name: {facts['full_name']}\n"
            f"- Skills: {', '.join(facts['skills']) or 'none added'}\n"
            f"- Experience: {facts['experience_total']} year(s)\n"
            f"- Degree: {facts['degree'] or 'not added'}"
        )
        reply = _ai_text(candidate.user, nexiv.career_prompt(message, history, lines), nexiv.CAREER_SYSTEM)
        if not reply:
            reply = (
                "I can't answer that question right now. I can still find jobs, show your interviews, offers "
                "and saved jobs, or explain how your resume matches a job."
            )
        return Response({
            "reply": reply,
            "suggested_actions": ["Recommend jobs matching my skills", "When is my interview?"]
        })

    def _mock(self, candidate, message, context, tamil=False):
        """Starts a practice interview in the chat window, or asks which job."""
        job = nexiv.pick_job(candidate, message, context)
        applied = set(Application.objects.filter(candidate=candidate).values_list('job_id', flat=True))
        skills = _candidate_skill_names(candidate)
        if job:
            return Response({
                "reply": nexiv.say(
                    tamil,
                    f"Let's practise for **{job.title}** at **{nexiv.company_name(job)}**. "
                    f"I will ask {nexiv_coach.QUESTION_COUNT} questions, one by one. Type your answer to each.",
                    f"**{job.title}** ({nexiv.company_name(job)}) ku practice pannalam. "
                    f"{nexiv_coach.QUESTION_COUNT} question oru oru-a kekkuren. Ovvonnukkum answer type pannunga."
                ),
                "start_mock_interview": _job_card(job, skills, applied),
                "suggested_actions": []
            })
        jobs = get_recommended_jobs(candidate)[1][:4]
        return Response({
            "reply": nexiv.say(
                tamil,
                "Which job do you want to practise for? Tap **Practice interview** on a job below, "
                "or open a job and ask me again.",
                "Entha job ku practice pannanum? Keela oru job-la **Practice interview** click pannunga, "
                "illa oru job open panni ennai ketunga."
            ),
            "recommended_jobs": jobs,
            "suggested_actions": ["Track my applications"]
        })

    def _plan_apply(self, candidate, user, message, tamil=False):
        """
        Plans several applications and shows them. Nothing is sent here: the candidate reads,
        edits and approves in the chat window, which then applies one job at a time.
        """
        count, wanted, over = nexiv.plan_request(message)
        left = nexiv.PLAN_DAILY_LIMIT - cache.get(_plan_key(user), 0)
        if left <= 0:
            return Response({
                "reply": f"Nexiv has already applied to {nexiv.PLAN_DAILY_LIMIT} jobs for you today. "
                         "That is the daily limit, so please come back tomorrow.",
                "suggested_actions": ["Track my applications"]})
        count = min(count, left)

        search = nexiv.read_search(wanted)
        exact, profile, specific, search = get_recommended_jobs(candidate, search=search)
        cards = [c for c in (exact if specific else profile) if not c['already_applied']]
        jobs_by_id = {j.pk: j for j in open_jobs().filter(pk__in=[c['id'] for c in cards])}
        cards = [c for c in cards if c['id'] in jobs_by_id][:count]
        if specific is False and not _candidate_skill_names(candidate):
            return Response({
                "reply": "Add your skills to your profile first, so I can choose jobs that suit you. "
                         "Or tell me what to look for, for example *'Apply to 3 React jobs in Chennai'*.",
                "suggested_actions": ["Complete Profile"]})
        if not cards:
            label = nexiv.describe(search) if specific else 'jobs'
            return Response({
                "reply": nexiv.say(tamil, f"I found no open {label} that you have not applied to, "
                                          "and that I can apply to for you.",
                                   f"Neenga apply pannatha open {label} ethuvum kidaikala."),
                "suggested_actions": ["Recommend jobs matching my skills", "Track my applications"]})

        return self._plan_card(candidate, user, cards, jobs_by_id, tamil, over)

    def _plan_card(self, candidate, user, cards, jobs_by_id, tamil=False, over=False):
        """The plan the chat window shows for these jobs. Nothing is sent."""
        resume = nexiv_coach.pick_resume(candidate)
        if not resume and any(c['resume_required'] for c in cards):
            return Response({
                "reply": "These jobs need a resume, and you have not uploaded one yet. Upload it, then ask me again.",
                "suggested_actions": ["Upload Resume"]})

        jobs = [jobs_by_id[c['id']] for c in cards]
        notes = nexiv_coach.clean_plan_notes(
            _ai_json(user, nexiv_coach.plan_notes_prompt(candidate, jobs, resume), nexiv_coach.COACH_SYSTEM),
            [j.pk for j in jobs])
        plan_jobs = []
        for card, job in zip(cards, jobs):
            fit = resume_fit(job, candidate, resume)
            plan_jobs.append({**card, "match": fit['score'], "note": notes[job.pk],
                              "questions": public_questions(job.screening_questions or [])})
        extra = f" (I plan at most {nexiv.PLAN_MAX} at a time.)" if over else ''
        asking = sum(1 for j in plan_jobs if j["questions"])
        if asking:
            extra += (f" **{asking}** job(s) ask the employer's screening questions: answer them in the card "
                      f"yourself, I never answer them for you.")
        return Response({
            "reply": nexiv.say(
                tamil,
                f"I picked **{len(plan_jobs)}** job(s){extra}. Nothing is sent yet. Read each note, change or remove "
                f"anything, then approve.",
                f"**{len(plan_jobs)}** job(s) select panniruken{extra}. Innum edhuvum anuppala. Note-a padichu, "
                f"venumna maathi, approve pannunga."),
            "apply_plan": {
                "resume": resume.file_name if resume else '',
                "jobs": plan_jobs,
                "ai_notes": any(notes.values()),
            },
            "suggested_actions": []
        })

    def _job_fit(self, candidate, message, context):
        job = nexiv.pick_job(candidate, message, context)
        if not job:
            return Response({
                "reply": "Which job? Ask me to recommend jobs first, or open a job and ask again.",
                "suggested_actions": ["Recommend jobs matching my skills"]
            })
        reply, needs_resume = nexiv.job_fit_answer(candidate, job)
        applied = set(Application.objects.filter(candidate=candidate).values_list('job_id', flat=True))
        can_apply = job.id not in applied and open_jobs().filter(pk=job.pk).exists()
        suggested = ["Upload Resume"] if needs_resume else []
        if can_apply:
            suggested.append(f"Apply to {job.title}")
        suggested.append("Show other options" if can_apply else "Track my applications")
        return Response({
            "reply": reply,
            "recommended_jobs": [_job_card(job, _candidate_skill_names(candidate), applied)] if can_apply else None,
            "suggested_actions": suggested
        })

    def _saved(self, candidate):
        jobs, closed = nexiv.saved_jobs(candidate)
        applied = set(Application.objects.filter(candidate=candidate).values_list('job_id', flat=True))
        if jobs:
            reply = f"You have **{len(jobs)}** saved job(s) still open."
        else:
            reply = "You have no open saved jobs. Tap the bookmark on a job to save it."
        if closed:
            reply += f" {closed} saved job(s) no longer accept applications."
        skills = _candidate_skill_names(candidate)
        return Response({
            "reply": reply,
            "recommended_jobs": [_job_card(job, skills, applied) for job in jobs[:8]],
            "suggested_actions": ["Why does the first one suit me?"] if jobs else ["Recommend jobs matching my skills"]
        })

    def _offer_to_apply(self, candidate, message, context):
        """Finds the job the candidate means and asks before sending anything."""
        text = message.lower()
        refers = re.search(r'\b(this|that|it|first|second|third|fourth|fifth|1st|2nd|3rd|4th|5th|last)\b', text)
        job = nexiv.pick_job(candidate, message, context)
        named = bool(job and re.search(r'(?<![a-z0-9])' + re.escape(job.title.lower()) + r'(?![a-z0-9])', text))
        applied = set(Application.objects.filter(candidate=candidate).values_list('job_id', flat=True))

        if job and (named or refers):
            if job.id in applied:
                return Response({
                    "reply": f"You have already applied for **{job.title}** at **{nexiv.company_name(job)}**.",
                    "suggested_actions": ["Track my applications", "Show other options"]
                })
            card = _job_card(job, _candidate_skill_names(candidate), applied)
        else:
            words = re.sub(r'\b(apply|to|for|the|a|job|now|please|me)\b', ' ', text)
            exact, _, _, _ = get_recommended_jobs(candidate, query_text=words)
            unapplied = [j for j in exact if not j["already_applied"]]
            if not unapplied:
                recommended = get_recommended_jobs(candidate)[1][:4]
                return Response({
                    "reply": "I couldn't find an open job matching that. Here are current openings:",
                    "recommended_jobs": recommended,
                    "suggested_actions": ["Track my applications"]
                })
            card = unapplied[0]

        return Response({
            "reply": (
                f"I found **{card['title']}** at **{card['company']}** ({card['location']}).\n\n"
                f"Would you like me to submit your application now?"
            ),
            "confirmation_required": True,
            "target_job": card,
            "suggested_actions": ["Show other options"]
        })


def _job_for_candidate(candidate, job_id, allow_applied=False):
    """The open job the candidate means, or None. For practice, a job already applied for counts too."""
    try:
        job_id = int(job_id)
    except (TypeError, ValueError):
        return None
    jobs = open_jobs().filter(pk=job_id)
    job = jobs.select_related('hr').first()
    if not job and allow_applied and Application.objects.filter(candidate=candidate, job_id=job_id).exists():
        job = Job.objects.select_related('hr').filter(pk=job_id).first()
    return job


class CandidateFitNoteDraftView(APIView):
    """A draft of "Why are you a good fit for this role?". Nothing is saved; the candidate edits and sends it."""
    permission_classes = [permissions.IsAuthenticated, IsCandidateRole]

    def post(self, request):
        candidate = _get_candidate_profile(request.user)
        if not candidate:
            return Response({"detail": "Candidate profile not found."}, status=status.HTTP_400_BAD_REQUEST)
        job = _job_for_candidate(candidate, request.data.get('job_id'))
        if not job:
            return Response({"detail": "This job is no longer open."}, status=status.HTTP_404_NOT_FOUND)

        resume = nexiv_coach.pick_resume(candidate, request.data.get('resume_id'))
        has_text = bool(resume and resume_text(resume))
        if not has_text and not _candidate_skill_names(candidate):
            return Response(
                {"detail": "Upload a text-based resume or add skills to your profile first, so I have facts to write from."},
                status=status.HTTP_400_BAD_REQUEST)

        text = _ai_text(request.user, nexiv_coach.fit_note_prompt(candidate, job, resume), nexiv_coach.COACH_SYSTEM)
        note = nexiv_coach.clean_note(text)
        if not note:
            return Response(
                {"detail": "I can't write a draft right now. Please write your note yourself or try again later."},
                status=status.HTTP_503_SERVICE_UNAVAILABLE)
        return Response({"note": note, "used_resume": has_text})


class CandidateMockInterviewView(APIView):
    """
    A practice interview, one question at a time. The chat window keeps the questions and
    answers; nothing is stored, so there is no record the candidate or a recruiter can see.
    action 'start' -> questions, 'feedback' -> feedback on one answer, 'summary' -> the end report.
    """
    permission_classes = [permissions.IsAuthenticated, IsCandidateRole]

    def post(self, request):
        candidate = _get_candidate_profile(request.user)
        if not candidate:
            return Response({"detail": "Candidate profile not found."}, status=status.HTTP_400_BAD_REQUEST)
        job = _job_for_candidate(candidate, request.data.get('job_id'), allow_applied=True)
        if not job:
            return Response({"detail": "This job is not available for practice."}, status=status.HTTP_404_NOT_FOUND)
        action = request.data.get('action')
        if action == 'start':
            return self._start(request.user, candidate, job)
        if action == 'feedback':
            return self._feedback(request.user, candidate, job, request.data)
        if action == 'summary':
            return self._summary(request.user, job, request.data)
        return Response({"detail": "Unknown action."}, status=status.HTTP_400_BAD_REQUEST)

    def _start(self, user, candidate, job):
        key = f'nexiv-mock:{user.pk}:{local_today().isoformat()}'
        used = cache.get(key, 0)
        if used >= nexiv_coach.INTERVIEWS_PER_DAY:
            return Response(
                {"detail": f"You have practised {used} interviews today. Please come back tomorrow."},
                status=status.HTTP_429_TOO_MANY_REQUESTS)
        cache.set(key, used + 1, 60 * 60 * 24)
        data = _ai_json(user, nexiv_coach.question_prompt(candidate, job, get_candidate_profile_summary(candidate)),
                        nexiv_coach.COACH_SYSTEM)
        questions = nexiv_coach.clean_questions(data, job)
        ai = bool(questions)
        return Response({
            "job": {"id": job.id, "title": job.title, "company": nexiv.company_name(job)},
            "questions": questions or nexiv_coach.fallback_questions(job),
            # False when the questions are the fixed ones, so the window can say feedback may be limited.
            "ai": ai,
        })

    def _feedback(self, user, candidate, job, data):
        question = str(data.get('question') or '').strip()[:300]
        answer = str(data.get('answer') or '').strip()[:nexiv_coach.ANSWER_LIMIT]
        if not question:
            return Response({"detail": "Question is missing."}, status=status.HTTP_400_BAD_REQUEST)
        if len(answer) < 3:
            return Response({"detail": "Please type your answer first."}, status=status.HTTP_400_BAD_REQUEST)
        parsed = nexiv_coach.clean_feedback(
            _ai_json(user, nexiv_coach.feedback_prompt(candidate, job, question, answer), nexiv_coach.COACH_SYSTEM))
        if not parsed:
            return Response(
                {"detail": "I couldn't review that answer right now. You can try again or skip this question."},
                status=status.HTTP_503_SERVICE_UNAVAILABLE)
        score, good, improve = parsed
        return Response({"score": score, "good": good, "improve": improve})

    def _summary(self, user, job, data):
        rounds = nexiv_coach.clean_rounds(data.get('rounds'))
        if not rounds:
            return Response({"detail": "Nothing to summarise."}, status=status.HTTP_400_BAD_REQUEST)
        parsed = None
        if any(not r['skipped'] and r['answer'] for r in rounds):
            parsed = _ai_json(user, nexiv_coach.summary_prompt(job, rounds), nexiv_coach.COACH_SYSTEM)
        return Response({
            "summary": nexiv_coach.summary_text(job, rounds, parsed),
            "average": nexiv_coach.average(rounds),
        })


def _plan_key(user):
    return f'nexiv-plan:{user.pk}:{local_today().isoformat()}'


class CandidateApplyPlanRunView(APIView):
    """
    Sends ONE application the candidate approved in a plan. The chat window calls this once per
    job, so the candidate can press Stop between jobs. The job is checked again here, and
    Nexiv sends at most PLAN_DAILY_LIMIT applications a day.
    """
    permission_classes = [permissions.IsAuthenticated, IsCandidateRole]

    def post(self, request):
        candidate = _get_candidate_profile(request.user)
        if not candidate:
            return Response({"detail": "Candidate profile not found."}, status=status.HTTP_400_BAD_REQUEST)
        try:
            job_id = int(request.data.get('job_id'))
        except (TypeError, ValueError):
            return Response({"detail": "Job is missing."}, status=status.HTTP_400_BAD_REQUEST)
        key = _plan_key(request.user)
        used = cache.get(key, 0)
        if used >= nexiv.PLAN_DAILY_LIMIT:
            return Response({"status": "SKIPPED", "message": "Daily limit reached."})
        note = nexiv_coach.clean_note(str(request.data.get('note') or ''))
        answers = request.data.get('screening_answers')
        result = apply_job_for_candidate(
            candidate, job_id, request.user, note=note,
            screening_answers=answers if isinstance(answers, dict) else None)
        if result.get("success"):
            cache.set(key, used + 1, 60 * 60 * 24)
        message = re.sub(r'[*_]|\n.*', '', result.get("message") or '').strip()
        return Response({
            "status": "APPLIED" if result.get("success") else "SKIPPED",
            "message": message,
            "title": result.get("job_title", ''),
            "company": result.get("company", ''),
        })
