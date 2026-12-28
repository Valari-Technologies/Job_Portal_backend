"""
Razorpay payments for recruiter posting plans: order, verification, webhook, receipt.

Credits are added only after the payment is confirmed with a Razorpay signature,
and each order adds them once, however many times it is confirmed.
"""
import base64
import hashlib
import hmac
import json
import logging
import urllib.error
import urllib.request
from datetime import timedelta, timezone as dt_timezone

from django.conf import settings
from django.db import transaction
from django.http import HttpResponse
from django.utils import timezone
from rest_framework import permissions, status
from rest_framework.response import Response
from rest_framework.views import APIView

from ..models import HRProfile, PaymentOrder
from ..services.plan_perks import PERKS
from .views import _compute_recruiter_commerce_state, notify_super_admins_and_moderators

logger = logging.getLogger(__name__)

RAZORPAY_API = "https://api.razorpay.com/v1"
INDIA_TIME = dt_timezone(timedelta(hours=5, minutes=30))

# The only list of plans: the frontend reads it from PostingPlansView.
PLANS = {
    "basic": {
        "name": "Basic", "price": 1, "duration_days": 30,
        "credits": 8, "credits_per_job": 4,
        "features": ["8 Job Posting Credits included", "4 credits per job posting",
                     "7 days active listing per job", "Standard search visibility",
                     "Candidate Profile & Resume access"],
    },
    "professional": {
        "name": "Professional", "price": 2, "duration_days": 30,
        "credits": 8, "credits_per_job": 2, "recommended": True,
        "features": ["8 Job Posting Credits included", "2 credits per job posting",
                     "30 days active listing per job", "Listed above Basic jobs",
                     "Priority candidate search placement", "Social network sharing"],
    },
    "premium": {
        "name": "Premium", "price": 3, "duration_days": 60,
        "credits": 10, "credits_per_job": 2,
        "features": ["10 Job Posting Credits included", "2 credits per job posting",
                     "60 days active listing per job", "Top of search placement"],
    },
}


METHODS = {
    "upi": ("UPI", "UPI Payment"),
    "card": ("CARD", "Credit / Debit Card"),
    "netbanking": ("NET_BANKING", "Net Banking"),
    "wallet": ("WALLET", "Wallet"),
}


class RazorpayError(Exception):
    pass


def _razorpay_request(method, path, payload=None):
    credentials = f"{settings.RAZORPAY_KEY_ID}:{settings.RAZORPAY_KEY_SECRET}".encode()
    request = urllib.request.Request(
        f"{RAZORPAY_API}{path}",
        data=json.dumps(payload).encode() if payload is not None else None,
        method=method,
        headers={
            "Authorization": f"Basic {base64.b64encode(credentials).decode()}",
            "Content-Type": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            return json.load(response)
    except (urllib.error.URLError, TimeoutError, ValueError) as exc:
        logger.warning("Razorpay %s %s failed: %s", method, path, exc)
        raise RazorpayError(str(exc)) from exc


def _signature_matches(secret, message, signature):
    expected = hmac.new(secret.encode(), message, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected.encode(), str(signature or "").encode())


def _hr_profile(user):
    if user.role != "HR":
        return None
    return getattr(user, "hr_profile", None)


def _hr_required():
    return Response({"detail": "HR Profile required"}, status=status.HTTP_403_FORBIDDEN)


def _today(moment):
    return moment.astimezone(INDIA_TIME).strftime("%b %d, %Y")


def _save_transaction(commerce, order, state):
    """Add or replace this order's row in the recruiter's transaction history."""
    paid = state == "SUCCESS"
    rupees = order.amount_paise // 100
    row = {
        "id": order.invoice_number,
        "date": _today(order.paid_at or timezone.now()),
        "description": f"{order.plan_name} - {order.credits} Credits",
        "amount": rupees,
        "formatted_amount": f"₹ {rupees}",
        "status": state,
        "invoice_url": f"/accounts/recruiter/commerce/invoices/{order.pk}/"
        if paid or state == "REFUNDED" else None,
    }
    others = [t for t in commerce.get("transactions", []) if t.get("id") != row["id"]]
    commerce["transactions"] = [row] + others


def _save_commerce(hr, commerce):
    extra = dict(hr.extra_data or {})
    extra["commerce"] = commerce
    hr.extra_data = extra
    hr.save(update_fields=["extra_data"])


def _lock(order_id):
    """Lock an order and its recruiter. Call inside a transaction."""
    order = PaymentOrder.objects.select_for_update().filter(razorpay_order_id=order_id).first()
    if order is None:
        return None, None
    return order, HRProfile.objects.select_for_update().get(pk=order.hr_id)


def _tell_super_admins_paid(hr, order, rupees):
    """Tell the Super Admin a recruiter paid. Never lets a notification problem touch the payment."""
    try:
        notify_super_admins_and_moderators(
            notification_type='PAYMENT_RECEIVED',
            title=f"Payment received: {order.plan_name}",
            message=f"'{hr.company_name or hr.user.email}' paid \u20b9{rupees} for the {order.plan_name} plan.",
            reference_type='PaymentOrder', reference_id=order.pk, hr_user=hr.user,
        )
    except Exception:
        logger.exception("Could not notify Super Admins about payment %s", order.pk)


def _activate_plan(order_id, payment_id, method):
    """Give the recruiter the plan they paid for. Safe to call more than once."""
    with transaction.atomic():
        order, hr = _lock(order_id)
        if order is None or order.status in (PaymentOrder.Status.PAID, PaymentOrder.Status.REFUNDED):
            return order

        now = timezone.now()
        order.status = PaymentOrder.Status.PAID
        order.razorpay_payment_id = payment_id
        order.payment_method = method
        order.paid_at = now
        order.save(update_fields=["status", "razorpay_payment_id", "payment_method", "paid_at"])

        state = _compute_recruiter_commerce_state(hr)
        commerce = dict(state["commerce"] or {})

        # Remember what jobs posted on the outgoing plan cost, for the usage history.
        if state["plan_data"]:
            current = max(0, state["jobs_posted_count"] - int(commerce.get("plan_start_jobs_count", 0)))
            history = dict(commerce.get("job_history", {}))
            balance = state["available_credits"]
            for job in state["jobs_qs"].order_by("-created_at", "-id")[:current]:
                history[str(job.id)] = {"used": state["credits_per_job"], "balance": balance}
                balance += state["credits_per_job"]
            commerce["job_history"] = history

        # Unused credits on a plan that has not expired are kept.
        carried = 0 if state["is_expired"] else state["available_credits"]
        plan = PLANS[order.plan_id]
        valid_until = now + timedelta(days=plan["duration_days"])
        rupees = order.amount_paise // 100

        commerce.update({
            "allowance": order.credits,
            "purchased_credits": carried,
            "credits_per_job": order.credits_per_job,
            "plan_start_jobs_count": state["jobs_posted_count"],
            "order_id": order.pk,
            "plan": {
                "id": order.plan_id,
                "name": order.plan_name,
                "price": rupees,
                "formatted_price": f"₹ {rupees}",
                "duration_days": plan["duration_days"],
                "valid_until": _today(valid_until),
                "valid_until_iso": valid_until.isoformat(),
                "is_free": False,
                "credits_per_job": order.credits_per_job,
                "features": plan["features"],
            },
        })
        method_type, label = METHODS.get(method, ("ONLINE", "Online Payment"))
        commerce["last_payment_method"] = {"type": method_type, "label": label, "used_at": _today(now)}
        _save_transaction(commerce, order, "SUCCESS")
        _save_commerce(hr, commerce)
        transaction.on_commit(lambda: _tell_super_admins_paid(hr, order, rupees))
        return order


def _mark_failed(order_id):
    with transaction.atomic():
        order, hr = _lock(order_id)
        if order is None or order.status != PaymentOrder.Status.CREATED:
            return
        order.status = PaymentOrder.Status.FAILED
        order.save(update_fields=["status"])
        commerce = dict((hr.extra_data or {}).get("commerce") or {})
        _save_transaction(commerce, order, "FAILED")
        _save_commerce(hr, commerce)


def _mark_refunded(order_id):
    """Fully refunded: take back whatever is unused from this order."""
    with transaction.atomic():
        order, hr = _lock(order_id)
        if order is None or order.status == PaymentOrder.Status.REFUNDED:
            return
        order.status = PaymentOrder.Status.REFUNDED
        order.save(update_fields=["status"])

        state = _compute_recruiter_commerce_state(hr)
        commerce = dict(state["commerce"] or {})
        if commerce.get("order_id") == order.pk:
            commerce["allowance"] = max(state["used_credits"], state["total_allowance"] - order.credits)
            commerce["purchased_credits"] = 0
        _save_transaction(commerce, order, "REFUNDED")
        _save_commerce(hr, commerce)


def _payment_matches(order, payment):
    return (
        payment.get("order_id") == order.razorpay_order_id
        and payment.get("amount") == order.amount_paise
        and payment.get("currency") == "INR"
    )


class PostingPlansView(APIView):
    permission_classes = (permissions.IsAuthenticated,)

    def get(self, request):
        return Response([
            {"id": plan_id, "formatted_price": f"₹ {plan['price']}", "is_free": False,
             "recommended": False, "listing_days": PERKS[plan_id]["listing_days"], **plan}
            for plan_id, plan in PLANS.items()
        ])


class RazorpayCreateOrderView(APIView):
    permission_classes = (permissions.IsAuthenticated,)

    def post(self, request):
        hr = _hr_profile(request.user)
        if hr is None:
            return _hr_required()

        plan_id = str(request.data.get("plan_id", "")).lower()
        plan = PLANS.get(plan_id)
        if plan is None:
            return Response({"detail": "Invalid plan selected."}, status=status.HTTP_400_BAD_REQUEST)

        state = _compute_recruiter_commerce_state(hr)
        current = state["plan_data"]
        if current and not state["is_expired"] and state["available_credits"] >= state["credits_per_job"]:
            return Response(
                {"detail": (
                    f"Your {current.get('name', 'current plan')} is still active with "
                    f"{state['available_credits']} credit(s) remaining. "
                    "You can purchase a new plan after finishing your current plan."
                )},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if not (settings.RAZORPAY_KEY_ID and settings.RAZORPAY_KEY_SECRET):
            return Response({"detail": "Payments are not configured yet."},
                            status=status.HTTP_503_SERVICE_UNAVAILABLE)

        amount = plan["price"] * 100
        try:
            created = _razorpay_request("POST", "/orders", {
                "amount": amount,
                "currency": "INR",
                "receipt": f"hr{hr.pk}-{int(timezone.now().timestamp())}",
                "notes": {"hr_id": str(hr.pk), "plan_id": plan_id},
            })
        except RazorpayError:
            return Response({"detail": "Could not reach Razorpay. Please try again."},
                            status=status.HTTP_502_BAD_GATEWAY)

        PaymentOrder.objects.create(
            hr=hr,
            plan_id=plan_id,
            plan_name=plan["name"],
            credits=plan["credits"],
            credits_per_job=plan["credits_per_job"],
            amount_paise=amount,
            razorpay_order_id=created["id"],
        )
        user = request.user
        return Response({
            "key_id": settings.RAZORPAY_KEY_ID,
            "order_id": created["id"],
            "amount": amount,
            "currency": "INR",
            "plan_name": plan["name"],
            "prefill": {
                "name": user.get_full_name() or user.username,
                "email": user.email,
                "contact": hr.phone or user.phone_number or "",
            },
        }, status=status.HTTP_201_CREATED)


class RazorpayVerifyPaymentView(APIView):
    permission_classes = (permissions.IsAuthenticated,)

    def post(self, request):
        hr = _hr_profile(request.user)
        if hr is None:
            return _hr_required()

        order_id = str(request.data.get("razorpay_order_id", ""))
        payment_id = str(request.data.get("razorpay_payment_id", ""))
        order = PaymentOrder.objects.filter(hr=hr, razorpay_order_id=order_id).first()
        if order is None or not settings.RAZORPAY_KEY_SECRET or not _signature_matches(
            settings.RAZORPAY_KEY_SECRET,
            f"{order_id}|{payment_id}".encode(),
            request.data.get("razorpay_signature"),
        ):
            return Response({"detail": "Payment verification failed."}, status=status.HTTP_400_BAD_REQUEST)

        pending = Response(
            {"detail": "Payment received and awaiting confirmation. Check Payments in a few minutes."},
            status=status.HTTP_202_ACCEPTED,
        )
        try:
            payment = _razorpay_request("GET", f"/payments/{payment_id}")
            if not _payment_matches(order, payment):
                return Response({"detail": "Payment does not match this order."},
                                status=status.HTTP_400_BAD_REQUEST)
            if payment.get("status") == "authorized":
                payment = _razorpay_request(
                    "POST", f"/payments/{payment_id}/capture",
                    {"amount": order.amount_paise, "currency": "INR"},
                )
        except RazorpayError:
            return pending
        if payment.get("status") != "captured":
            return pending

        order = _activate_plan(order_id, payment_id, payment.get("method") or "")
        if order.status != PaymentOrder.Status.PAID:
            return Response({"detail": "This payment has been refunded."}, status=status.HTTP_400_BAD_REQUEST)
        return Response({
            "success": True,
            "message": f"Successfully activated {order.plan_name}! {order.credits} job credits added.",
        })


class RazorpayWebhookView(APIView):
    """Called by Razorpay. Trusted only through the signature on the raw body."""
    authentication_classes = ()
    permission_classes = (permissions.AllowAny,)

    def post(self, request):
        body = request.body
        secret = settings.RAZORPAY_WEBHOOK_SECRET
        if not secret:
            return Response(status=status.HTTP_503_SERVICE_UNAVAILABLE)
        if not _signature_matches(secret, body, request.headers.get("X-Razorpay-Signature")):
            return Response({"detail": "Invalid signature."}, status=status.HTTP_400_BAD_REQUEST)

        try:
            data = json.loads(body)
            event = data["event"]
            payment = data["payload"]["payment"]["entity"]
        except (ValueError, KeyError, TypeError):
            return Response({"status": "ignored"})

        # Other products on the same Razorpay account send orders we do not know.
        order = PaymentOrder.objects.filter(razorpay_order_id=payment.get("order_id")).first()
        if order is None:
            return Response({"status": "ignored"})

        if event in ("payment.captured", "order.paid") and _payment_matches(order, payment):
            _activate_plan(order.razorpay_order_id, payment.get("id", ""), payment.get("method") or "")
        elif event == "payment.failed":
            _mark_failed(order.razorpay_order_id)
        elif event == "refund.processed" and (payment.get("amount_refunded") or 0) >= order.amount_paise:
            _mark_refunded(order.razorpay_order_id)
        return Response({"status": "ok"})


def _pdf(lines):
    """A one-page PDF of (font size, text) lines using the built-in Helvetica font."""
    content, y = [], 790
    for size, text in lines:
        safe = text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
        content.append(f"BT /F1 {size} Tf 50 {y} Td ({safe}) Tj ET")
        y -= size + 10
    stream = "\n".join(content).encode("cp1252", "replace")

    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] "
        b"/Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>",
        b"<< /Length %d >>\nstream\n%s\nendstream" % (len(stream), stream),
    ]
    out, offsets = bytearray(b"%PDF-1.4\n"), []
    for number, body in enumerate(objects, 1):
        offsets.append(len(out))
        out += b"%d 0 obj\n%s\nendobj\n" % (number, body)
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    out += b"".join(b"%010d 00000 n \n" % offset for offset in offsets)
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objects) + 1, xref)
    return bytes(out)


class RecruiterInvoiceDownloadView(APIView):
    """Payment receipt, generated on request so nothing is stored on disk."""
    permission_classes = (permissions.IsAuthenticated,)

    def get(self, request, pk):
        hr = _hr_profile(request.user)
        if hr is None:
            return _hr_required()
        order = PaymentOrder.objects.filter(
            pk=pk, hr=hr,
            status__in=(PaymentOrder.Status.PAID, PaymentOrder.Status.REFUNDED),
        ).first()
        if order is None:
            return Response({"detail": "Receipt not found."}, status=status.HTTP_404_NOT_FOUND)

        address = " ".join((hr.company_address or "").split())
        paid_on = _today(order.paid_at or order.created_at)
        lines = [
            (20, "TN Jobz"),
            (14, "Payment Receipt"),
            (11, f"Receipt No: {order.invoice_number}"),
            (11, f"Date: {paid_on}"),
            (14, "Billed To"),
            (11, hr.company_name or "-"),
            *[(11, address[i:i + 80]) for i in range(0, len(address), 80)],
            (11, request.user.get_full_name() or request.user.username),
            (11, request.user.email),
            (14, "Details"),
            (11, f"Plan: {order.plan_name}"),
            (11, f"Job credits: {order.credits} ({order.credits_per_job} per job)"),
            (11, f"Amount: INR {order.amount_paise / 100:.2f}"),
            (11, f"Status: {order.get_status_display()}"),
            (11, f"Payment method: {METHODS.get(order.payment_method, ('', 'Online Payment'))[1]}"),
            (11, f"Razorpay payment ID: {order.razorpay_payment_id or '-'}"),
            (11, f"Razorpay order ID: {order.razorpay_order_id}"),
            (9, "This is a computer generated receipt."),
        ]
        response = HttpResponse(_pdf(lines), content_type="application/pdf")
        response["Content-Disposition"] = f'attachment; filename="{order.invoice_number}.pdf"'
        return response
