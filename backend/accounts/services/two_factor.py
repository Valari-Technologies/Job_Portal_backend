"""
Authenticator-app codes (TOTP, RFC 6238) and one-time backup codes.
"""
import base64
import hmac
import secrets
import struct
import time
from datetime import timedelta
from hashlib import sha1
from urllib.parse import quote

from django.db import transaction
from django.utils import timezone
from django.utils.crypto import salted_hmac

from ..models import TwoFactor

ISSUER = "TN Jobz"
STEP_SECONDS = 30
MAX_FAILURES = 5
LOCK_MINUTES = 5


def new_secret():
    return base64.b32encode(secrets.token_bytes(20)).decode()


def otpauth_uri(user, secret):
    return f"otpauth://totp/{quote(ISSUER)}:{quote(user.email)}?secret={secret}&issuer={quote(ISSUER)}"


def code_at(secret, step):
    digest = hmac.new(base64.b32decode(secret), struct.pack(">Q", step), sha1).digest()
    offset = digest[-1] & 0x0F
    number = struct.unpack(">I", digest[offset:offset + 4])[0] & 0x7FFFFFFF
    return f"{number % 1_000_000:06d}"


def matching_step(secret, code, after=0):
    """The time step the code belongs to, allowing 30 seconds of clock drift, or None."""
    now = int(time.time() // STEP_SECONDS)
    for step in (now - 1, now, now + 1):
        if step > after and hmac.compare_digest(code_at(secret, step), code):
            return step
    return None


def _hash(code):
    return salted_hmac("accounts.two_factor.backup", code, algorithm="sha256").hexdigest()


def clean_code(code):
    return "".join(str(code or "").split()).replace("-", "").lower()


def new_backup_codes():
    """Returns the codes to show once, and the hashes to store."""
    codes = [secrets.token_hex(5) for _ in range(8)]
    return [f"{c[:5]}-{c[5:]}" for c in codes], [_hash(c) for c in codes]


def is_enabled(user):
    return TwoFactor.objects.filter(user=user, enabled_at__isnull=False).exists()


def check_code(user, code):
    """
    Check a sign-in code for a user with 2FA on. Each code works once.
    Returns None if accepted, otherwise the message to show.
    """
    code = clean_code(code)
    with transaction.atomic():
        row = TwoFactor.objects.select_for_update().get(user=user)
        now = timezone.now()
        if row.locked_until and row.locked_until > now:
            return f"Too many wrong codes. Try again in {LOCK_MINUTES} minutes."

        step = matching_step(row.secret, code, after=row.last_step) if len(code) == 6 else None
        if step is not None:
            row.last_step = step
        elif _hash(code) in row.backup_codes:
            row.backup_codes = [h for h in row.backup_codes if h != _hash(code)]
        else:
            row.failures += 1
            if row.failures >= MAX_FAILURES:
                row.failures = 0
                row.locked_until = now + timedelta(minutes=LOCK_MINUTES)
            row.save()
            return "That code is not correct."

        row.failures = 0
        row.locked_until = None
        row.save()
    return None
