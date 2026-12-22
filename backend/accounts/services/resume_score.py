"""
Scores read from the text of a resume file. The same file and job always give
the same number, and every point can be explained.

resume fit (what a recruiter sees): how well this resume fits this job.
ATS score (what a candidate sees): how well the resume is put together.

Neither reads the candidate's mind: a skill counts when the resume names it.
"""
import io
import logging
import re
import zipfile
from html import unescape

from .match_score import _candidate_years, _clean, _location_fit

logger = logging.getLogger(__name__)

SKILLS_POINTS, EXPERIENCE_POINTS, TITLE_POINTS = 70, 20, 10
# Less text than this is a scanned picture or an empty file.
MIN_READABLE = 100

# Different ways of writing the same skill.
SPELLINGS = [
    {'react', 'react.js', 'reactjs'}, {'node', 'node.js', 'nodejs'}, {'vue', 'vue.js', 'vuejs'},
    {'angular', 'angularjs', 'angular.js'}, {'next.js', 'nextjs'}, {'express', 'express.js', 'expressjs'},
    {'javascript', 'js', 'es6'}, {'typescript', 'ts'}, {'postgresql', 'postgres'}, {'mongodb', 'mongo'},
    {'html', 'html5'}, {'css', 'css3'}, {'rest api', 'rest apis', 'restful api', 'restful apis'},
    {'django rest framework', 'drf'}, {'amazon web services', 'aws'}, {'machine learning', 'ml'},
    {'ms excel', 'microsoft excel', 'excel'}, {'spring boot', 'springboot'}, {'c#', 'c sharp'},
    {'golang', 'go lang'}, {'kubernetes', 'k8s'},
]
TITLE_NOISE = {'the', 'and', 'for', 'senior', 'junior', 'lead', 'trainee', 'intern', 'fresher', 'with'}
ACTION_VERBS = (
    'achieved', 'analysed', 'analyzed', 'automated', 'built', 'collaborated', 'configured', 'contributed',
    'created', 'delivered', 'deployed', 'designed', 'developed', 'engineered', 'implemented', 'improved',
    'increased', 'integrated', 'launched', 'led', 'maintained', 'managed', 'migrated', 'optimised',
    'optimized', 'reduced', 'resolved', 'supported', 'tested', 'trained', 'wrote', 'worked',
)


def _docx_text(data):
    with zipfile.ZipFile(io.BytesIO(data)) as document:
        xml = document.read('word/document.xml').decode('utf-8', 'ignore')
    xml = xml.replace('</w:p>', '\n').replace('<w:tab/>', ' ')
    return unescape(re.sub(r'<[^>]+>', '', xml))


def _pdf_text(data):
    from pypdf import PdfReader

    return '\n'.join((page.extract_text() or '') for page in PdfReader(io.BytesIO(data)).pages[:10])


def extract_text(data):
    """The words in a PDF or Word file, or '' when they cannot be read."""
    try:
        if data[:5] == b'%PDF-':
            text = _pdf_text(data)
        elif data[:2] == b'PK':
            text = _docx_text(data)
        else:
            return ''
    except Exception as error:   # a damaged or locked file must not break a page
        logger.warning("Could not read a resume: %s", error)
        return ''
    text = text.replace('\x00', '')
    return text.strip() if len(text.strip()) >= MIN_READABLE else ''


def resume_text(resume):
    """Read once and kept on the resume, as an uploaded file never changes."""
    from ..models import Resume

    if resume.extracted_text is not None:
        return resume.extracted_text
    data = bytes(resume.file_data) if resume.file_data else b''
    if not data and resume.file_path:
        try:
            with resume.file_path.open('rb') as handle:
                data = handle.read()
        except (OSError, ValueError):
            return ''   # the file may be back later, so nothing is remembered
    resume.extracted_text = extract_text(data)
    # update() leaves updated_at alone.
    Resume.objects.filter(pk=resume.pk).update(extracted_text=resume.extracted_text)
    return resume.extracted_text


def default_resume(profile):
    resumes = list(profile.resumes.all())
    return next((r for r in resumes if r.is_default), resumes[0] if resumes else None)


def mentions(text, skill):
    """Whether the text names the skill as a word of its own: Java is not JavaScript, C is not C++."""
    name = _clean(skill)
    names = next((group for group in SPELLINGS if name in group), {name})
    lowered = text.lower()
    return any(
        re.search(r'(?<![a-z0-9+#.])' + r'\s+'.join(map(re.escape, spelling.split())) + r'(?![a-z0-9+#])', lowered)
        for spelling in names if spelling
    )


def resume_fit(job, profile, resume=None):
    """
    How well a resume fits a job. 'score' is None, with the reason in 'status',
    when there is nothing fair to compare.
    """
    resume = resume or default_resume(profile)
    required = {}
    for job_skill in job.job_skills.all():
        required.setdefault(_clean(job_skill.skill.name), job_skill.skill.name.strip())
    text = resume_text(resume) if resume else ''
    status = 'NO_RESUME' if resume is None else 'UNREADABLE' if not text else 'NO_JOB_SKILLS' if not required else 'OK'
    if status != 'OK':
        return {'score': None, 'status': status, 'matched_skills': [], 'missing_skills': []}

    matched = sorted((n for n in required.values() if mentions(text, n)), key=str.lower)
    missing = sorted((n for n in required.values() if n not in matched), key=str.lower)

    minimum = float(job.experience_min or job.experience_required or 0)
    years = float(_candidate_years(profile))
    experience = min(1, years / minimum) if minimum else 1

    words = [w for w in re.findall(r'[a-z0-9+#]+', job.title.lower()) if len(w) > 2 and w not in TITLE_NOISE]
    lowered = text.lower()
    # A title word counts at the start of a word, so "dev" finds "developer".
    title = sum(bool(re.search(r'(?<![a-z0-9])' + re.escape(w), lowered)) for w in words) / len(words) if words else 1

    skills_points = round(SKILLS_POINTS * len(matched) / len(required))
    experience_points = round(EXPERIENCE_POINTS * experience)
    title_points = round(TITLE_POINTS * title)
    fit = _location_fit(job, profile)
    return {
        'score': skills_points + experience_points + title_points,
        'status': status,
        'matched_skills': matched,
        'missing_skills': missing,
        'required_years': minimum,
        'candidate_years': round(years, 1),
        'location_fit': None if fit is None else {1: 'MATCH', 0.5: 'SAME_STATE', 0: 'DIFFERENT'}[fit],
        'points': {'skills': skills_points, 'experience': experience_points, 'title': title_points},
    }


def ats_report(text):
    """A score out of 100 for how complete and clear a resume is, with what would raise it."""
    lowered = text.lower()
    lines = [line.strip() for line in lowered.splitlines() if line.strip()]
    words = len(re.findall(r'\S+', text))

    def heading(*names):
        return any(len(line) <= 45 and any(name in line for name in names) for line in lines)

    checks = []

    def check(label, points, earned, tip):
        checks.append({'label': label, 'points': earned, 'max': points, 'tip': '' if earned == points else tip})

    check('Email address', 5, 5 if re.search(r'[\w.+-]+@[\w-]+\.\w+', text) else 0, 'Add your email address.')
    check('Phone number', 5, 5 if re.search(r'(\+?\d[\s()-]?){10,}', text) else 0, 'Add your phone number.')
    check('LinkedIn, GitHub or portfolio', 5, 5 if re.search(r'linkedin|github|portfolio|behance', lowered) else 0,
          'Add a LinkedIn, GitHub or portfolio link.')
    check('Summary', 10, 10 if heading('summary', 'objective', 'about me', 'profile') else 0,
          'Add a short summary at the top.')
    check('Education', 10, 10 if heading('education', 'academic', 'qualification') else 0,
          'Add an Education section.')
    check('Skills section', 10, 10 if heading('skill', 'technologies', 'competenc') else 0,
          'Add a Skills section.')
    check('Experience or projects', 15, 15 if heading('experience', 'project', 'internship', 'employment') else 0,
          'Add your work experience or projects.')
    # Numbers that describe results: percentages, or counts of something.
    results = len(re.findall(
        r'\d+(?:\.\d+)?\s*%|\b\d+\+|\b\d{1,6}\s+(?:users|customers|clients|projects|members|orders|requests|pages|apis|hours|days)\b',
        lowered))
    check('Measurable results', 15, min(15, results * 5),
          'Show results in numbers, such as "cut page load time by 30%".')
    verbs = sum(bool(re.search(rf'\b{verb}\b', lowered)) for verb in ACTION_VERBS)
    check('Action words', 10, min(10, verbs * 2), 'Start points with words like Built, Designed or Improved.')
    check('Length', 15, 15 if 250 <= words <= 900 else 8 if 150 <= words <= 1200 else 0,
          'Aim for 250 to 900 words.')

    return {'score': sum(c['points'] for c in checks), 'checks': checks, 'words': words}
