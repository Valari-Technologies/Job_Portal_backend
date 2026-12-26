"""
What Nexiv understands, and what it answers from the candidate's own records.

Interviews, offers, saved jobs and job fit are read straight from the database,
so they are never made up. The AI model is only used for open career questions.
"""
import re

from django.core.cache import cache

from ..models import Application, Interview, Job, Location, Offer, SavedJob
from .job_match import open_jobs
from .resume_score import resume_fit

HISTORY_LIMIT = 6
TEXT_LIMIT = 500
# AI-written replies per candidate per day. After this Nexiv still answers from the database.
AI_DAILY_LIMIT = 60

WORK_MODES = {
    'remote': r'\b(remote|work from home|wfh)\b',
    'hybrid': r'\bhybrid\b',
    'onsite': r'\b(on[\s-]?site|work from office|in[\s-]office)\b',
}
JOB_TYPES = {
    'full time': r'\bfull[\s-]?time\b',
    'part time': r'\bpart[\s-]?time\b',
    'intern': r'\bintern(ship)?s?\b',
    'contract': r'\bcontract\b',
}
FRESHER = r'\b(freshers?|entry[\s-]level|no experience)\b'

FILLER_WORDS = {
    'job', 'jobs', 'in', 'at', 'for', 'the', 'a', 'an', 'me', 'show', 'find', 'recommend', 'matching', 'my',
    'skills', 'skill', 'openings', 'opening', 'vacancies', 'vacancy', 'please', 'all', 'give', 'look', 'available',
    'what', 'whats', 'who', 'whos', 'where', 'how', 'why', 'when', 'is', 'are', 'am', 'was', 'were', 'do', 'does',
    'did', 'can', 'could', 'tell', 'want', 'search', 'portal', 'list', 'profile', 'status', 'strength',
    'completion', 'detail', 'details', 'about', 'mine', 'to', 'only', 'just', 'ones', 'one', 'some', 'any', 'new',
    'latest', 'also', 'and', 'or', 'other', 'more', 'options', 'work', 'near', 'looking', 'need', 'i', 'im',
    'interested', 'there', 'have', 'you', 'of', 'with', 'on', 'from', 'them', 'those', 'these', 'role', 'roles',
}

ORDINALS = {'first': 0, '1st': 0, 'second': 1, '2nd': 1, 'third': 2, '3rd': 2, 'fourth': 3, '4th': 3,
            'fifth': 4, '5th': 4, 'last': -1}

CAREER = (r'\b(how (do|to|can|should|would)|tips?|advice|advise|prepare|preparation|what should|'
          r'what (is|are) (a|an)\b|explain|difference between|improve|negotiat\w*|'
          r'career (path|change|advice|guidance)|should i|help me (write|answer|with)|'
          r'interview questions?|cover letter)')
JOB_FIT = (r'(\bwhy\b.*\b(suit|match|fit|recommend)\w*|'
           r'\b(am i|do i)\b.*\b(fit|match|eligible|suitable|qualif\w*)\b|'
           r'\bam i missing\b|\bmissing skills?\b|\bskills? (am i|do i) (missing|lack|need)\b|'
           r'\b(does|is) (this|that|it)( job| one)? (suit|match|fit|right|good)\w*)')


# ---------------------------------------------------------------- input

def clean_history(raw):
    """The last few turns the chat window sent, trimmed. Anything else is dropped."""
    turns = []
    for item in raw if isinstance(raw, list) else []:
        if isinstance(item, dict) and item.get('role') in ('user', 'ai') and isinstance(item.get('text'), str):
            turns.append({'role': item['role'], 'text': item['text'][:TEXT_LIMIT]})
    return turns[-HISTORY_LIMIT:]


def _int(value):
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return number if 0 < number < 2 ** 31 else None


def clean_context(raw):
    """What the chat window remembers: the last search, the jobs shown, and the job page open."""
    raw = raw if isinstance(raw, dict) else {}
    search = raw.get('search') if isinstance(raw.get('search'), dict) else None
    if search:
        search = {
            'keywords': str(search.get('keywords') or '')[:100],
            'location': str(search.get('location') or '')[:100],
            'work_mode': search.get('work_mode') if search.get('work_mode') in WORK_MODES else '',
            'job_type': search.get('job_type') if search.get('job_type') in JOB_TYPES else '',
            'fresher': bool(search.get('fresher')),
        }
    ids = raw.get('job_ids') if isinstance(raw.get('job_ids'), list) else []
    return {
        'search': search,
        'job_ids': [i for i in (_int(v) for v in ids[:10]) if i],
        'page_job_id': _int(raw.get('page_job_id')),
    }


def allow_ai(user, day):
    """Counts an AI reply against today's limit; False once it is used up."""
    key = f'nexiv-ai:{user.pk}:{day.isoformat()}'
    used = cache.get(key, 0)
    if used >= AI_DAILY_LIMIT:
        return False
    cache.set(key, used + 1, 60 * 60 * 24)
    return True


# ---------------------------------------------------------------- understanding

def intent(message):
    """'job_fit', 'interviews', 'offers', 'saved', 'career', or None for everything else."""
    text = message.lower()
    career = re.search(CAREER, text)
    if re.search(JOB_FIT, text) and 'profile' not in text:
        return 'job_fit'
    if re.search(r'\binterviews?\b', text) and not career and re.search(
            r'\b(my|when|any|next|upcoming|schedul\w*|show|eppo|have|time|date|link|where)\b', text):
        return 'interviews'
    if re.search(r'\boffers?\b', text) and not career and re.search(
            r'\b(my|any|got|have|show|pending|received|status)\b', text):
        return 'offers'
    if re.search(r'\bsaved\b|\bbookmark', text) and re.search(r'\b(my|jobs?|show|list)\b', text) and not career:
        return 'saved'
    if career:
        return 'career'
    return None


def read_search(message):
    """The filters and search words in one message."""
    text = ' ' + message.lower() + ' '
    search = {'keywords': '', 'location': '', 'work_mode': '', 'job_type': '', 'fresher': False}
    for field, patterns in (('work_mode', WORK_MODES), ('job_type', JOB_TYPES)):
        for value, pattern in patterns.items():
            if re.search(pattern, text):
                search[field] = value
                text = re.sub(pattern, ' ', text)
    if re.search(FRESHER, text):
        search['fresher'] = True
        text = re.sub(FRESHER, ' ', text)
    # Longest names first, so "Tamil Nadu" is not read as a shorter place inside it.
    for name in sorted(set(Location.objects.values_list('name', flat=True)), key=len, reverse=True):
        pattern = r'(?<![a-z0-9])' + re.escape(name.lower()) + r'(?![a-z0-9])'
        if name and re.search(pattern, text):
            search['location'] = name
            text = re.sub(pattern, ' ', text)
            break
    words = [re.sub(r'[^a-z0-9+#]', '', w) for w in text.split()]
    search['keywords'] = ' '.join(w for w in words if len(w) > 1 and w not in FILLER_WORDS)
    return search


def has_filters(search):
    return bool(search['location'] or search['work_mode'] or search['job_type'] or search['fresher'])


def follow_up(message, search, previous):
    """
    "Only remote ones" after a search narrows that search. Returns the combined
    search, or the new one unchanged when this is a fresh request.
    """
    if not previous:
        return search
    text = re.sub(r'[^a-z0-9 ]', ' ', message.lower()).strip()
    refers_back = bool(re.match(r'(only|just|also|what about|how about|and|in|now)\b', text)
                       or re.search(r'\b(only|ones|one)$', text))
    bare_filter = has_filters(search) and not search['keywords'] and not re.search(r'\b(all|jobs?)\b', text)
    if not (refers_back or bare_filter):
        return search
    merged = dict(previous)
    for field, value in search.items():
        if value:
            merged[field] = value
    return merged


def looks_like_question(message, search):
    """A question that is not about finding jobs, so it goes to the career answer."""
    text = message.lower().strip()
    asks = text.endswith('?') or re.match(r'(how|what|why|can|should|is|are|do|does|which|when|will)\b', text)
    about_jobs = re.search(r'\b(jobs?|vacanc\w*|openings?|hiring|apply|velai)\b', text)
    return bool(asks and not about_jobs and not has_filters(search))


def describe(search):
    """'Python remote jobs in Chennai'."""
    words = [search['keywords'].title() if search['keywords'] else '',
             'fresher' if search['fresher'] else '',
             {'remote': 'remote', 'hybrid': 'hybrid', 'onsite': 'on-site'}.get(search['work_mode'], ''),
             {'full time': 'full-time', 'part time': 'part-time', 'intern': 'internship',
              'contract': 'contract'}.get(search['job_type'], ''),
             'jobs']
    label = ' '.join(w for w in words if w)
    return f"{label} in {search['location']}" if search['location'] else label


def matches_filters(job, search):
    """Whether the job passes every filter the candidate asked for."""
    mode = (job.work_mode.name if job.work_mode else '').lower().replace('-', '').replace(' ', '')
    wanted = search['work_mode']
    if wanted == 'remote' and 'remote' not in mode and 'home' not in mode:
        return False
    if wanted == 'hybrid' and 'hybrid' not in mode:
        return False
    if wanted == 'onsite' and 'site' not in mode and 'office' not in mode:
        return False
    if search['job_type']:
        kind = (job.employment_type or '').lower().replace('-', ' ').replace('_', ' ')
        if search['job_type'] not in kind:
            return False
    if search['fresher'] and (job.experience_min or job.experience_required or 0) > 0:
        return False
    if search['location']:
        places = set()
        for job_location in job.job_locations.all():
            place = job_location.location
            while place:
                places.add(place.name.lower())
                place = place.parent
        if search['location'].lower() not in places:
            return False
    return True


def salary_text(job):
    """What the employer entered, never a made-up figure."""
    low, high = job.salary_min, job.salary_max
    if not (low or high):
        return 'Salary not disclosed'
    amount = ' - '.join(f'₹{int(v):,}' for v in (low, high) if v)
    if low and not high:
        amount = f'From {amount}'
    period = (job.salary_period or '').lower()
    suffix = 'per year' if 'year' in period or 'annum' in period else 'per month' if 'month' in period else ''
    return f'{amount} {suffix}'.strip()


def pick_job(candidate, message, context):
    """The job a question is about: named, "the second one", the page open, or the last one shown."""
    visible = {j.pk: j for j in open_jobs()}
    for application in Application.objects.filter(candidate=candidate).select_related('job', 'job__hr'):
        visible.setdefault(application.job_id, application.job)
    text = message.lower()
    shown = [visible[i] for i in context['job_ids'] if i in visible]

    named = [j for j in visible.values()
             if j.title and re.search(r'(?<![a-z0-9])' + re.escape(j.title.lower()) + r'(?![a-z0-9])', text)]
    if named:
        named.sort(key=lambda j: (j not in shown, -len(j.title)))
        return named[0]
    for word, index in ORDINALS.items():
        if re.search(rf'\b{word}\b', text) and shown and index < len(shown):
            return shown[index]
    if context['page_job_id'] in visible:
        return visible[context['page_job_id']]
    return shown[0] if shown else None


# ---------------------------------------------------------------- answers

def company_name(job):
    return (job.hr.company_name if job.hr else '') or 'the employer'


def job_fit_answer(candidate, job):
    """(reply, needs_resume) explaining the same resume match the job cards show."""
    fit = resume_fit(job, candidate)
    heading = f'**{job.title}** at {company_name(job)}'
    if fit['status'] == 'NO_RESUME':
        return (f'Upload a resume and I can compare it with {heading}.', True)
    if fit['status'] == 'UNREADABLE':
        return (f"I couldn't read the text in your resume, so I can't compare it with {heading}. "
                'Try uploading a text-based PDF or DOCX.', True)
    if fit['status'] == 'NO_JOB_SKILLS':
        return (f"{heading} doesn't list any skills, so there is no match score for it. "
                'Open the job to read what the employer asks for.', False)

    lines = [f"Your resume matches **{fit['score']}%** of {heading}.", '']
    if fit['matched_skills']:
        lines.append(f"✅ **In your resume:** {', '.join(fit['matched_skills'])}")
    if fit['missing_skills']:
        lines.append(f"❌ **Not found in your resume:** {', '.join(fit['missing_skills'])}")
    if fit['required_years']:
        lines.append(f"💼 **Experience:** asks for {fit['required_years']:g} year(s), "
                     f"your profile shows {fit['candidate_years']:g}")
    location = {'MATCH': 'matches your location', 'SAME_STATE': 'same state as you',
                'DIFFERENT': 'different from your location'}.get(fit['location_fit'])
    if location:
        lines.append(f'📍 **Location:** {location}')
    if fit['missing_skills']:
        lines += ['', 'If you do have any of the missing skills, add them to your resume.']
    return ('\n'.join(lines), False)


def interviews_answer(candidate, today):
    """The candidate's coming interviews. The recruiter's private notes are never included."""
    upcoming = list(
        Interview.objects.filter(
            application__candidate=candidate, scheduled_date__gte=today,
            status__in=(Interview.Status.SCHEDULED, Interview.Status.RESCHEDULED),
        ).select_related('job', 'job__hr').order_by('scheduled_date', 'scheduled_time')
    )
    if not upcoming:
        return 'You have no upcoming interviews.'
    blocks = [f'You have **{len(upcoming)}** upcoming interview(s):']
    for item in upcoming[:3]:
        lines = [f'**{item.job.title}** at {company_name(item.job)}',
                 f"📅 {item.scheduled_date.strftime('%a, %d %b %Y')} at {item.scheduled_time.strftime('%I:%M %p')}"]
        if item.round_title:
            lines.append(f'🎯 {item.round_title}')
        if item.interview_type == Interview.InterviewType.PHONE:
            lines.append(f'📞 Phone call on {item.phone_number}' if item.phone_number else '📞 Phone interview')
        elif item.interview_type == Interview.InterviewType.IN_PERSON:
            lines.append(f'📍 {item.location}' if item.location else '📍 In-person interview')
        else:
            lines.append(f'🔗 {item.meeting_link}' if item.meeting_link else '🔗 Online interview')
        if item.notes:
            lines.append(f'📝 {item.notes}')
        if item.reschedule_request:
            lines.append('⏳ You asked to reschedule. Waiting for the employer.')
        blocks.append('\n'.join(lines))
    return '\n\n'.join(blocks)


def offers_answer(candidate):
    from ..api.offers import effective_status, money

    latest = {}
    offers = Offer.objects.filter(application__candidate=candidate).select_related(
        'application__job', 'application__job__hr').order_by('id')
    for offer in offers:
        latest[offer.application_id] = offer
    if not latest:
        return "You don't have any job offers yet."
    ordered = sorted(latest.values(), key=lambda o: (effective_status(o) != Offer.Status.PENDING, -o.id))
    blocks = [f'You have **{len(ordered)}** offer(s):']
    for offer in ordered[:4]:
        state = effective_status(offer)
        lines = [f'**{offer.designation}** at {company_name(offer.application.job)}',
                 f'💰 {money(offer)}',
                 f"🗓️ Joining {offer.joining_date.strftime('%d %b %Y')}",
                 f'📌 {Offer.Status(state).label}']
        if state == Offer.Status.PENDING and offer.expires_on:
            lines.append(f"⏰ Answer by {offer.expires_on.strftime('%d %b %Y')}")
        blocks.append('\n'.join(lines))
    return '\n\n'.join(blocks)


def saved_jobs(candidate):
    """(jobs still open, how many saved ones have closed)."""
    ids = list(SavedJob.objects.filter(candidate=candidate).order_by('-created_at').values_list('job_id', flat=True))
    still_open = {j.pk: j for j in open_jobs().filter(pk__in=ids)}
    return [still_open[i] for i in ids if i in still_open], len(ids) - len(still_open)


def career_prompt(message, history, facts):
    talk = '\n'.join(f"{'Candidate' if t['role'] == 'user' else 'Nexiv'}: {t['text']}" for t in history)
    return (
        f'Candidate facts:\n{facts}\n\n'
        f'Conversation so far:\n{talk or "(new conversation)"}\n\n'
        f'Candidate: {message}\n\n'
        'Answer this question about jobs or careers in at most 120 words. Plain text; "•" bullets are fine, '
        'no headings or tables. Reply in the language and style the candidate used. Use only the facts above '
        'about the candidate. Do not invent jobs, companies, salaries or numbers, and do not say you have done '
        'anything. If the question is not about jobs or careers, say you can only help with those.'
    )


CAREER_SYSTEM = ('You are Nexiv, the career assistant inside the TN Jobz job portal. '
                 'Be practical, honest and brief.')
