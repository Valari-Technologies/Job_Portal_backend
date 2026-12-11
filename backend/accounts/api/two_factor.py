"""
Turning two-factor authentication on and off for the signed-in user.
"""
from django.db import transaction
from django.utils import timezone
from rest_framework import permissions, status
from rest_framework.response import Response
from rest_framework.views import APIView

from ..models import TwoFactor
from ..services import two_factor
from ..services.audit_service import log_audit_event


def _error(message):
    return Response({"detail": message}, status=status.HTTP_400_BAD_REQUEST)


def _state(row):
    enabled = bool(row and row.enabled_at)
    return {
        "enabled": enabled,
        "enabled_at": row.enabled_at if enabled else None,
        "backup_codes_left": len(row.backup_codes) if enabled else 0,
    }


def _log(request, action, description):
    log_audit_event(
        actor=request.user, action=action, target_type='User', target_id=request.user.id,
        target_repr=request.user.email, outcome='SUCCESS', description=description, request=request,
    )


class TwoFactorView(APIView):
    permission_classes = (permissions.IsAuthenticated,)

    def get(self, request):
        return Response(_state(TwoFactor.objects.filter(user=request.user).first()))


class TwoFactorSetupView(APIView):
    """Create a new key. Nothing is switched on until a code from it is confirmed."""
    permission_classes = (permissions.IsAuthenticated,)

    def post(self, request):
        if not request.user.has_usable_password():
            return _error('Your account has no password yet. Set one with "Forgot password" first.')
        if not request.user.check_password(str(request.data.get('password') or '')):
            return _error('Current password is not correct.')
        row = TwoFactor.objects.filter(user=request.user).first()
        if row and row.enabled_at:
            return _error('Two-factor authentication is already on.')
        secret = two_factor.new_secret()
        TwoFactor.objects.update_or_create(user=request.user, defaults={'secret': secret})
        return Response({"secret": secret, "uri": two_factor.otpauth_uri(request.user, secret)})


class TwoFactorEnableView(APIView):
    permission_classes = (permissions.IsAuthenticated,)

    def post(self, request):
        with transaction.atomic():
            row = TwoFactor.objects.select_for_update().filter(user=request.user).first()
            if row is None or row.enabled_at:
                return _error('Start the setup again.')
            step = two_factor.matching_step(row.secret, two_factor.clean_code(request.data.get('code')))
            if step is None:
                return _error('That code is not correct. Check the time on your phone and try the newest code.')
            codes, row.backup_codes = two_factor.new_backup_codes()
            row.last_step = step
            row.failures, row.locked_until = 0, None
            row.enabled_at = timezone.now()
            row.save()
        _log(request, 'TWO_FACTOR_ENABLED', 'Two-factor authentication switched on')
        return Response({**_state(row), "backup_codes": codes})


class TwoFactorDisableView(APIView):
    permission_classes = (permissions.IsAuthenticated,)

    def post(self, request):
        if not request.user.check_password(str(request.data.get('password') or '')):
            return _error('Current password is not correct.')
        if not two_factor.is_enabled(request.user):
            return _error('Two-factor authentication is not on.')
        problem = two_factor.check_code(request.user, request.data.get('code'))
        if problem:
            return _error(problem)
        TwoFactor.objects.filter(user=request.user).delete()
        _log(request, 'TWO_FACTOR_DISABLED', 'Two-factor authentication switched off')
        return Response(_state(None))
