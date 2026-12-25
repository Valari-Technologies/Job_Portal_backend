from rest_framework_simplejwt.authentication import JWTAuthentication
from rest_framework_simplejwt.exceptions import InvalidToken


def is_token_revoked(user, token):
    """True when the token was issued before the user logged out all other devices."""
    revoked_at = getattr(user, 'sessions_revoked_at', None)
    return bool(revoked_at) and token.get('iat', 0) < int(revoked_at.timestamp())


class SessionJWTAuthentication(JWTAuthentication):
    def get_user(self, validated_token):
        user = super().get_user(validated_token)
        if is_token_revoked(user, validated_token):
            raise InvalidToken('This session was logged out. Please sign in again.')
        return user
