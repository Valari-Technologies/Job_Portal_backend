"""
Links to resume files.

A resume is opened by an <iframe> or a plain link, neither of which can send a
login token. So the link carries a signed, expiring key, and links are only ever
handed out in API responses the caller is allowed to read.
"""
from django.core import signing

SALT = 'accounts.resume-file'
MAX_AGE_SECONDS = 6 * 60 * 60


def resume_file_url(resume, request=None):
    key = signing.dumps(resume.pk, salt=SALT)
    path = f"/accounts/candidate/resumes/{resume.pk}/file/?key={key}"
    return request.build_absolute_uri(path) if request else path


def is_valid_resume_key(key, resume_pk):
    try:
        return signing.loads(key or '', salt=SALT, max_age=MAX_AGE_SECONDS) == resume_pk
    except signing.BadSignature:
        return False
