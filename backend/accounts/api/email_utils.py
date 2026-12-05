import json
import urllib.request
from django.conf import settings
from django.core.mail import send_mail


def send_platform_email(to_email, subject, message, html_message=None):
    """
    Send email via HTTPS webhook (for hosts like Render Free Tier that block SMTP)
    or fall back to Django SMTP send_mail when EMAIL_WEBHOOK_URL is not set.
    Returns (sent: bool, error: str | None).
    """
    if not to_email:
        return False, "Recipient email is empty."

    webhook_url = str(getattr(settings, 'EMAIL_WEBHOOK_URL', '') or '').strip()
    if webhook_url:
        payload = json.dumps({
            "to": to_email,
            "subject": subject,
            "body": message,
            "htmlBody": html_message or "",
            "senderName": "TN Jobz",
            "secret": str(getattr(settings, 'EMAIL_WEBHOOK_SECRET', '') or ''),
        }).encode('utf-8')

        req = urllib.request.Request(
            webhook_url,
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            timeout = int(getattr(settings, 'EMAIL_TIMEOUT', 15) or 15)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw_body = resp.read().decode('utf-8', errors='replace')
                if 200 <= resp.status < 300:
                    try:
                        parsed = json.loads(raw_body)
                        if isinstance(parsed, dict) and parsed.get("ok") is False:
                            return False, parsed.get("error") or "Webhook returned ok=false"
                    except Exception:
                        pass
                    return True, None
                return False, f"Webhook HTTP {resp.status}: {raw_body[:200]}"
        except Exception as exc:
            return False, str(exc)

    try:
        send_mail(
            subject=subject,
            message=message,
            from_email=None,
            recipient_list=[to_email],
            html_message=html_message,
            fail_silently=False,
        )
        is_smtp = 'smtp' in str(getattr(settings, 'EMAIL_BACKEND', '')).lower()
        if not is_smtp:
            return False, f"EMAIL_BACKEND is {settings.EMAIL_BACKEND} (no SMTP or EMAIL_WEBHOOK_URL configured)."
        return True, None
    except Exception as exc:
        return False, str(exc)
