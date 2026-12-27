from django.contrib.auth.hashers import PBKDF2PasswordHasher


class FasterPBKDF2PasswordHasher(PBKDF2PasswordHasher):
    """PBKDF2-SHA256 with 600,000 rounds (OWASP minimum)."""
    iterations = 600000
