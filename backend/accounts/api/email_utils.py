import json
import urllib.request
from django.conf import settings
from django.core.mail import EmailMultiAlternatives
from django.utils.html import escape


def send_platform_email(to_email, subject, message, html_message=None, reply_to=None):
    """
    Send email via HTTPS webhook (for hosts like Render Free Tier that block SMTP)
    or fall back to Django SMTP EmailMultiAlternatives when EMAIL_WEBHOOK_URL is not set.
    Supports optional reply_to header.
    Returns (sent: bool, error: str | None).
    """
    if not to_email:
        return False, "Recipient email is empty."

    clean_reply_to = str(reply_to).strip() if reply_to else ""
    webhook_url = str(getattr(settings, 'EMAIL_WEBHOOK_URL', '') or '').strip()
    if webhook_url:
        payload_dict = {
            "to": to_email,
            "subject": subject,
            "body": message,
            "htmlBody": html_message or "",
            "senderName": "TN Jobz",
            "secret": str(getattr(settings, 'EMAIL_WEBHOOK_SECRET', '') or ''),
        }
        if clean_reply_to:
            payload_dict["replyTo"] = clean_reply_to

        payload = json.dumps(payload_dict).encode('utf-8')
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
        email = EmailMultiAlternatives(
            subject=subject,
            body=message,
            from_email=None,
            to=[to_email],
            reply_to=[clean_reply_to] if clean_reply_to else None,
        )
        if html_message:
            email.attach_alternative(html_message, "text/html")
        email.send(fail_silently=False)

        is_smtp = 'smtp' in str(getattr(settings, 'EMAIL_BACKEND', '')).lower()
        if not is_smtp:
            return False, f"EMAIL_BACKEND is {settings.EMAIL_BACKEND} (no SMTP or EMAIL_WEBHOOK_URL configured)."
        return True, None
    except Exception as exc:
        return False, str(exc)


def _resolve_frontend_origin(request=None):
    origin = None
    if request is not None:
        origin = request.META.get('HTTP_ORIGIN')
    return (
        origin
        or getattr(settings, 'FRONTEND_URL', None)
        or 'http://localhost:5173'
    ).rstrip('/')


def _render_black_bold_html(heading, body_paragraphs_html, details_rows=None, cta_label=None, cta_url=None):
    """
    Render clean Indeed-style black-text HTML email with bold important values.
    """
    rows_html = ""
    if details_rows:
        items_html = "".join(
            f"<p style=\"margin: 4px 0; color: #000000;\"><strong>{escape(k)}:</strong> <strong>{escape(str(v))}</strong></p>"
            for k, v in details_rows if v
        )
        if items_html:
            rows_html = (
                "<div style=\"background: #f8fafc; border: 1px solid #e2e8f0; border-radius: 8px; padding: 14px 16px; margin: 16px 0;\">"
                f"{items_html}"
                "</div>"
            )

    cta_html = ""
    if cta_label and cta_url:
        cta_html = (
            f"<p style=\"margin: 18px 0 8px;\">"
            f"<a href=\"{escape(cta_url)}\" style=\"color: #000000; font-weight: bold; text-decoration: underline;\">{escape(cta_label)}</a>"
            f"</p>"
        )

    paragraphs_html = "".join(
        f"<p style=\"margin: 0 0 12px; color: #000000;\">{p}</p>"
        for p in body_paragraphs_html
    )

    return (
        "<div style=\"font-family: Arial, sans-serif; color: #000000; line-height: 1.6; max-width: 600px;\">"
        f"<h2 style=\"color: #000000; font-weight: bold; margin: 0 0 12px;\">{escape(heading)}</h2>"
        f"{paragraphs_html}"
        f"{rows_html}"
        f"{cta_html}"
        "<p style=\"margin-top: 18px; font-size: 12px; color: #000000;\">Best regards,<br/><strong>TN Jobz</strong></p>"
        "</div>"
    )


def send_application_lifecycle_email(application, event_type, extra=None, request=None):
    """
    Send live candidate (and optional HR) email notifications for application lifecycle events:
    - APPLIED
    - STATUS_UPDATED
    - INTERVIEW_SCHEDULED
    - INTERVIEW_UPDATED
    - MESSAGE_RECEIVED
    """
    if not application or not application.job:
        return

    extra = extra or {}
    job = application.job
    hr = getattr(job, 'hr', None)
    hr_user = getattr(hr, 'user', None) if hr else None
    cand = getattr(application, 'candidate', None)
    cand_user = getattr(cand, 'user', None) if cand else None

    if not cand_user or not cand_user.email:
        return

    cand_email = cand_user.email.strip()
    cand_name = cand_user.get_full_name() or cand_user.username or cand_email
    company_name = (getattr(hr, 'company_name', None) or 'Employer').strip()
    hr_email = ((getattr(hr, 'company_email', None) or '').strip() or (getattr(hr_user, 'email', '') or '').strip())
    job_title = (getattr(job, 'title', None) or 'Job Opening').strip()
    origin = _resolve_frontend_origin(request)
    apps_url = f"{origin}/candidate/applications"
    interviews_url = f"{origin}/candidate/interviews"

    if event_type == 'APPLIED':
        subject = f"TN Jobz Application: {job_title}"
        plain = (
            f"Application submitted\n\n"
            f"Hello {cand_name},\n\n"
            f"Your application for {job_title} at {company_name} has been submitted.\n\n"
            f"Job Title: {job_title}\n"
            f"Company: {company_name}\n"
            f"Status: Applied\n\n"
            f"Track your application: {apps_url}\n"
        )
        html = _render_black_bold_html(
            heading="Application submitted",
            body_paragraphs_html=[
                f"Hello <strong>{escape(cand_name)}</strong>,",
                f"Your application for <strong>{escape(job_title)}</strong> at <strong>{escape(company_name)}</strong> has been submitted. Good luck!",
            ],
            details_rows=[
                ("Job Title", job_title),
                ("Company", company_name),
                ("Status", "Applied"),
            ],
            cta_label="Track Your Application",
            cta_url=apps_url,
        )
        sent, err = send_platform_email(cand_email, subject, plain, html_message=html, reply_to=hr_email or None)
        if err:
            print(f"[APPLICATION EMAIL ERROR] Candidate {cand_email}: {err}")

        # Also notify HR for that job
        from .recruiter_settings import hr_wants
        if hr_email and hr_wants(hr, 'new_applications_email'):
            hr_apps_url = f"{origin}/recruiter/applications"
            hr_subject = f"TN Jobz: New Application for {job_title}"
            hr_plain = (
                f"New Application Received\n\n"
                f"{cand_name} ({cand_email}) applied for {job_title} at {company_name}.\n\n"
                f"Review application: {hr_apps_url}\n"
            )
            hr_html = _render_black_bold_html(
                heading="New Application Received",
                body_paragraphs_html=[
                    f"<strong>{escape(cand_name)}</strong> applied for <strong>{escape(job_title)}</strong> at <strong>{escape(company_name)}</strong>.",
                ],
                details_rows=[
                    ("Candidate", cand_name),
                    ("Candidate Email", cand_email),
                    ("Job Title", job_title),
                ],
                cta_label="Review in Applications Pipeline",
                cta_url=hr_apps_url,
            )
            _hr_sent, hr_err = send_platform_email(hr_email, hr_subject, hr_plain, html_message=hr_html, reply_to=cand_email)
            if hr_err:
                print(f"[APPLICATION HR EMAIL ERROR] HR {hr_email}: {hr_err}")
        return

    if event_type == 'STATUS_UPDATED':
        raw_status = str(extra.get('status') or application.status or '').strip()
        status_label = raw_status.replace('_', ' ').title()
        note = str(extra.get('note') or '').strip()
        subject = f"TN Jobz Application Update: {job_title} — {status_label}"
        plain = (
            f"Application Status Updated\n\n"
            f"Hello {cand_name},\n\n"
            f"Your application for {job_title} at {company_name} has been updated.\n\n"
            f"Job Title: {job_title}\n"
            f"Company: {company_name}\n"
            f"Updated Status: {status_label}\n"
            + (f"HR Note: {note}\n" if note else "")
            + f"\nView details: {apps_url}\n"
        )
        body_paras = [
            f"Hello <strong>{escape(cand_name)}</strong>,",
            f"Your application for <strong>{escape(job_title)}</strong> at <strong>{escape(company_name)}</strong> has been updated to <strong>{escape(status_label)}</strong>.",
        ]
        if note:
            body_paras.append(f"<strong>Message from HR:</strong> {escape(note)}")
        html = _render_black_bold_html(
            heading="Application Status Updated",
            body_paragraphs_html=body_paras,
            details_rows=[
                ("Job Title", job_title),
                ("Company", company_name),
                ("Updated Status", status_label),
            ],
            cta_label="View Application Status",
            cta_url=apps_url,
        )
        sent, err = send_platform_email(cand_email, subject, plain, html_message=html, reply_to=hr_email or None)
        if err:
            print(f"[STATUS EMAIL ERROR] Candidate {cand_email}: {err}")
        return

    if event_type in ('INTERVIEW_SCHEDULED', 'INTERVIEW_UPDATED'):
        inv = extra.get('interview')
        if not inv:
            return
        inv_status = str(getattr(inv, 'status', '') or 'SCHEDULED').replace('_', ' ').title()
        inv_date = str(getattr(inv, 'scheduled_date', '') or '')
        inv_time = ''
        raw_time = getattr(inv, 'scheduled_time', None)
        if raw_time:
            try:
                inv_time = raw_time.strftime("%I:%M %p")
            except Exception:
                inv_time = str(raw_time)
        inv_mode = str(getattr(inv, 'interview_type', '') or 'ONLINE').replace('_', ' ').title()
        meeting_link = str(getattr(inv, 'meeting_link', '') or '').strip()
        location = str(getattr(inv, 'location', '') or '').strip()
        notes = str(getattr(inv, 'notes', '') or '').strip()
        action_word = "Scheduled" if event_type == 'INTERVIEW_SCHEDULED' else f"Updated ({inv_status})"

        subject = f"TN Jobz Interview {action_word}: {job_title} at {company_name}"
        plain = (
            f"Interview {action_word}\n\n"
            f"Hello {cand_name},\n\n"
            f"Your interview for {job_title} at {company_name} is {action_word.lower()}.\n\n"
            f"Job Title: {job_title}\n"
            f"Company: {company_name}\n"
            f"Status: {inv_status}\n"
            f"Date: {inv_date}\n"
            f"Time: {inv_time}\n"
            f"Mode: {inv_mode}\n"
            + (f"Meeting Link: {meeting_link}\n" if meeting_link else "")
            + (f"Location: {location}\n" if location else "")
            + (f"Notes: {notes}\n" if notes else "")
            + f"\nView interviews: {interviews_url}\n"
        )
        body_paras = [
            f"Hello <strong>{escape(cand_name)}</strong>,",
            f"Your interview for <strong>{escape(job_title)}</strong> at <strong>{escape(company_name)}</strong> has been <strong>{escape(action_word)}</strong>.",
        ]
        if notes:
            body_paras.append(f"<strong>Interview Notes:</strong> {escape(notes)}")
        html = _render_black_bold_html(
            heading=f"Interview {action_word}",
            body_paragraphs_html=body_paras,
            details_rows=[
                ("Job Title", job_title),
                ("Company", company_name),
                ("Status", inv_status),
                ("Date", inv_date),
                ("Time", inv_time),
                ("Mode", inv_mode),
                ("Meeting Link", meeting_link),
                ("Location", location),
            ],
            cta_label="Open My Interviews",
            cta_url=interviews_url,
        )
        sent, err = send_platform_email(cand_email, subject, plain, html_message=html, reply_to=hr_email or None)
        if err:
            print(f"[INTERVIEW EMAIL ERROR] Candidate {cand_email}: {err}")
        return

    if event_type == 'MESSAGE_RECEIVED':
        msg_text = str(extra.get('message_text') or '').strip()
        if not msg_text:
            return
        subject = f"New Message from {company_name}: {job_title}"
        plain = (
            f"New Message from {company_name}\n\n"
            f"Hello {cand_name},\n\n"
            f"You received a message regarding your application for {job_title} at {company_name}:\n\n"
            f"{msg_text}\n\n"
            f"View in My Applications: {apps_url}\n"
        )
        html = _render_black_bold_html(
            heading=f"New Message from {company_name}",
            body_paragraphs_html=[
                f"Hello <strong>{escape(cand_name)}</strong>,",
                f"You received a new message regarding your application for <strong>{escape(job_title)}</strong> at <strong>{escape(company_name)}</strong>:",
                f"<strong>\"{escape(msg_text)}\"</strong>",
            ],
            details_rows=[
                ("Job Title", job_title),
                ("Company", company_name),
            ],
            cta_label="View Application & Reply",
            cta_url=apps_url,
        )
        sent, err = send_platform_email(cand_email, subject, plain, html_message=html, reply_to=hr_email or None)
        if err:
            print(f"[MESSAGE EMAIL ERROR] Candidate {cand_email}: {err}")
