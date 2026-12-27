"""
Nexiv's two writing helpers: the "good fit" note draft and the mock interview.

Every prompt is built only from the candidate's own records and the job, and the
AI is told not to invent anything. Nothing here is saved or sent: the candidate
reads the draft, edits it and submits it themselves.
"""
import json
import re

from .resume_score import default_resume, resume_text

NOTE_LIMIT = 600          # characters kept from a draft; the box is short on purpose
QUESTION_COUNT = 5
ANSWER_LIMIT = 1500
INTERVIEWS_PER_DAY = 5

COACH_SYSTEM = ('You are Nexiv, the career assistant inside the TN Jobz job portal. '
                'You only use facts you are given. You never invent experience, employers, '
                'numbers, degrees or certificates.')


def _profile_lines(candidate):
    skills = ', '.join(s.skill.name for s in candidate.candidate_skills.all()) or 'none added'
    return (f"- Skills: {skills}\n"
            f"- Degree: {candidate.degree or 'not added'}\n"
            f"- College: {candidate.college or 'not added'}")


def _job_lines(job):
    skills = ', '.join(js.skill.name for js in job.job_skills.all()) or 'none listed'
    company = (job.hr.company_name if job.hr else '') or 'the employer'
    return (f"- Title: {job.title}\n"
            f"- Company: {company}\n"
            f"- Skills asked: {skills}\n"
            f"- Description: {(job.description or '')[:1200]}\n"
            f"- Requirements: {(getattr(job, 'requirements', '') or '')[:800]}")


def _json(text):
    """The JSON object in an AI reply, or None."""
    text = (text or '').strip()
    text = re.sub(r'^```(?:json)?|```$', '', text, flags=re.I | re.M).strip()
    try:
        data = json.loads(text)
    except ValueError:
        found = re.search(r'\{.*\}', text, re.S)
        if not found:
            return None
        try:
            data = json.loads(found.group(0))
        except ValueError:
            return None
    return data if isinstance(data, dict) else None


# ---------------------------------------------------------------- fit note

def pick_resume(candidate, resume_id=None):
    """The resume the candidate chose, else their default one."""
    resumes = list(candidate.resumes.all())
    if resume_id:
        chosen = next((r for r in resumes if str(r.pk) == str(resume_id)), None)
        if chosen:
            return chosen
    return default_resume(candidate)


def fit_note_prompt(candidate, job, resume):
    text = resume_text(resume)[:6000] if resume else ''
    return (
        f'Candidate profile:\n{_profile_lines(candidate)}\n\n'
        f'Resume text:\n{text or "(no readable resume)"}\n\n'
        f'Job:\n{_job_lines(job)}\n\n'
        'Write the short note this candidate will put in the box "Why are you a good fit for this role?" '
        'on the application form.\n'
        'Rules:\n'
        '- 3 or 4 sentences, at most 80 words, first person, plain text, no greeting, no headings, no bullets.\n'
        '- Use only skills, studies and experience that appear in the profile or the resume above.\n'
        '- Mention the job skills the candidate really has. Do not claim a skill that is missing.\n'
        '- Do not invent employers, projects, years, numbers or certificates.\n'
        '- If the candidate is a fresher or has little experience, say they are keen to learn instead of '
        'pretending to have experience.\n'
        '- Write in simple, natural English.'
    )


def clean_note(text):
    text = re.sub(r'\s+', ' ', (text or '').replace('**', '')).strip().strip('"').strip()
    if len(text) <= NOTE_LIMIT:
        return text
    cut = text[:NOTE_LIMIT]
    end = max(cut.rfind('. '), cut.rfind('.'))
    return cut[:end + 1] if end > 200 else cut.rstrip()


# ---------------------------------------------------------------- mock interview

def question_prompt(candidate, job, facts):
    return (
        f'Candidate profile:\n{_profile_lines(candidate)}\n- Experience: {facts["experience_total"]} year(s)\n\n'
        f'Job:\n{_job_lines(job)}\n\n'
        f'Write {QUESTION_COUNT} interview questions a recruiter could ask for this job, easiest first. '
        'Mix: one about the candidate themselves, three about the job skills and duties, one situation question. '
        'Each question is one short sentence a fresher can understand. '
        'Reply as JSON only: {"questions": ["...", "..."]}'
    )


def fallback_questions(job):
    """Fixed questions built from the job's own skills, used when the AI is not available."""
    skills = [js.skill.name for js in job.job_skills.all()][:3]
    questions = ['Tell me about yourself and why you want this role.']
    for skill in skills:
        questions.append(f'What have you done with {skill}? Give one example.')
    questions.append(f'What do you expect to do daily as a {job.title}?')
    questions.append('Tell me about a problem you solved and how you did it.')
    return questions[:QUESTION_COUNT]


def clean_questions(data, job):
    items = data.get('questions') if data else None
    questions = [str(q).strip()[:300] for q in items if str(q).strip()] if isinstance(items, list) else []
    questions = questions[:QUESTION_COUNT]
    return questions if len(questions) == QUESTION_COUNT else None


def feedback_prompt(candidate, job, question, answer):
    return (
        f'Job:\n{_job_lines(job)}\n\n'
        f'Candidate profile:\n{_profile_lines(candidate)}\n\n'
        f'Interview question: {question}\n'
        f'Candidate answer: {answer}\n\n'
        'You are a kind but honest interview coach. Judge only this answer for this job.\n'
        'Reply as JSON only: {"score": 1-5, "good": "what was good, one sentence", '
        '"improve": "what to add or fix, one or two sentences"}\n'
        'Rules: score 1 means off topic or empty, 3 means acceptable, 5 means strong with a clear example. '
        'Do not invent facts about the candidate. Reply in the same language style as the answer '
        '(English, Tamil or Tanglish).'
    )


def clean_feedback(data):
    """(score, good, improve) or None when the reply cannot be used."""
    if not data:
        return None
    try:
        score = int(round(float(data.get('score'))))
    except (TypeError, ValueError):
        return None
    score = min(5, max(1, score))
    good = str(data.get('good') or '').strip()[:400]
    improve = str(data.get('improve') or '').strip()[:500]
    if not (good or improve):
        return None
    return score, good, improve


def clean_rounds(raw):
    """The answered questions the chat window sends back for the summary."""
    rounds = []
    for item in raw[:QUESTION_COUNT] if isinstance(raw, list) else []:
        if not isinstance(item, dict):
            continue
        try:
            score = min(5, max(1, int(item.get('score'))))
        except (TypeError, ValueError):
            score = None
        rounds.append({
            'question': str(item.get('question') or '')[:300],
            'answer': str(item.get('answer') or '')[:ANSWER_LIMIT],
            'score': score,
            'skipped': bool(item.get('skipped')),
        })
    return rounds


def average(rounds):
    scores = [r['score'] for r in rounds if r['score'] and not r['skipped']]
    return round(sum(scores) / len(scores), 1) if scores else None


def summary_prompt(job, rounds):
    talk = '\n\n'.join(
        f"Q{i}: {r['question']}\nAnswer: {'(skipped)' if r['skipped'] else r['answer']}\nScore: {r['score'] or 'none'}/5"
        for i, r in enumerate(rounds, 1))
    return (
        f'Job: {job.title}\n\nPractice interview:\n{talk}\n\n'
        'Write the end-of-practice summary for the candidate. Reply as JSON only: '
        '{"summary": "two sentences on how it went", "strengths": ["..", ".."], "improve": ["..", ".."]}\n'
        'Rules: at most 2 strengths and 3 improvements, each under 15 words, based only on the answers above. '
        'Reply in the same language style as the answers.'
    )


def summary_text(job, rounds, data):
    """The summary the chat shows. The score is the plain average, never made up by the AI."""
    avg = average(rounds)
    lines = [f'**Practice interview finished: {job.title}**']
    answered = sum(1 for r in rounds if not r['skipped'])
    lines.append(f'Answered {answered} of {len(rounds)} question(s)'
                 + (f' · Average score **{avg}/5**' if avg else ''))
    if data and str(data.get('summary') or '').strip():
        lines += ['', str(data['summary']).strip()[:400]]
    for title, key, mark in (('Strengths', 'strengths', '✅'), ('To improve', 'improve', '📌')):
        items = data.get(key) if data else None
        items = [str(i).strip()[:160] for i in items if str(i).strip()] if isinstance(items, list) else []
        if items:
            lines += ['', f'**{title}**'] + [f'{mark} {i}' for i in items[:3]]
    lines += ['', 'This is practice only. A real interview can go differently.']
    return '\n'.join(lines)


# ---------------------------------------------------------------- apply plan

def plan_notes_prompt(candidate, jobs, resume):
    """One AI call that drafts the fit note for every job in a plan."""
    text = resume_text(resume)[:4000] if resume else ''
    listing = '\n\n'.join(
        f"Job id {job.pk}:\n{_job_lines(job)[:900]}" for job in jobs)
    return (
        f'Candidate profile:\n{_profile_lines(candidate)}\n\n'
        f'Resume text:\n{text or "(no readable resume)"}\n\n'
        f'Jobs:\n{listing}\n\n'
        'For each job write the short note the candidate will send with the application, answering '
        '"Why are you a good fit for this role?". Each note: 2 or 3 sentences, at most 60 words, first person, '
        'plain text. Use only skills, studies and experience in the profile or resume above; never invent '
        'employers, projects, years, numbers or certificates, and never claim a skill the candidate does not have. '
        'If the candidate is a fresher, say they are keen to learn.\n'
        'Reply as JSON only: {"notes": {"<job id>": "note", ...}}'
    )


def clean_plan_notes(data, job_ids):
    """{job id: note} for the jobs asked about; a job without a usable note gets ''."""
    raw = data.get('notes') if data else None
    raw = raw if isinstance(raw, dict) else {}
    return {jid: clean_note(raw.get(str(jid)) or raw.get(jid) or '') for jid in job_ids}
