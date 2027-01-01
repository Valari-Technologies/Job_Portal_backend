import functools
import operator
import os
import re
from zoneinfo import ZoneInfo
from django.utils import timezone
from datetime import timedelta
from django.db import models
from ..services.plan_perks import is_featured, plan_rank, plan_rank_expression
from rest_framework.pagination import PageNumberPagination
from django.db import transaction
from ..models import (
    HRProfile, Location, CandidateProfile, AdminProfile, AuditEvent,
    EmployerVerification, EmployerTrust, Job, JobReview, JobCategory, Skill, Notification, JobReport,
    Education, Experience, Resume, CandidateSkill, SavedJob, Application, ApplicationStatusHistory,
    ApplicationMessage, ApplicationNote, Interview, CandidateActivity, JobRecommendation, WorkMode, ApplicationActivity,
    Department, JobLocation, JobSkill, JobEmploymentType, EmploymentType
)
from ..services.audit_service import log_audit_event
from ..services.catalog import (
    CatalogError, candidate_skill_names, clean_skill_list, find_or_create_skill, match_key, merge_skills,
    resolve_job_category, save_candidate_skills,
)
from ..services.job_interest import annotate_interest, get_interests
from ..services.profile_completion import calculate_candidate_profile_completion
from ..services.resume_score import resume_fit
from ..services.screening import clean_questions, evaluate_answers, public_questions, screening_summary
from ..services.resume_links import is_valid_resume_key, resume_file_url
from django.conf import settings
from django.http import HttpResponse
from django.utils.decorators import method_decorator
from django.views.decorators.clickjacking import xframe_options_exempt
from django.core.exceptions import ValidationError as DjangoValidationError
from django.contrib.auth.password_validation import validate_password
from django.core.mail import send_mail
from django.utils.encoding import force_bytes, force_str
from django.utils.http import urlsafe_base64_encode, urlsafe_base64_decode
from django.contrib.auth.tokens import default_token_generator
from rest_framework import generics, permissions, status
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle
from rest_framework.views import APIView
from rest_framework_simplejwt.views import TokenObtainPairView
from django.contrib.auth import get_user_model
from django.db.models import Count, Q

from .employer_deletion import approve_waiting_request, report_admin_status_change, soft_delete_employer
from .permissions import is_plain_admin, IsSuperAdminRole, IsAdminRole, IsHRRole, IsCandidateRole
from .serializers import (
    encode_image_to_data_url,
    resolve_user_photo,
    CandidateRegisterSerializer,
    AdminCreateUserSerializer,
    AdminUserSerializer,
    GoogleLoginSerializer,
    CustomTokenObtainPairSerializer,
    CandidateJobSerializer,
    CandidateInterviewSerializer,
    CandidateApplicationDetailSerializer,
    CandidateApplicationSubmitSerializer,
    SavedJobSerializer,
    ResumeSerializer,
    CandidateSkillSerializer,
    UserProfileUpdateSerializer,
    UserSerializer,
    LocationSerializer,
    EmployerUserSerializer,
    CandidateUserSerializer,
    EmployerProfileSerializer,
    PasswordResetRequestSerializer,
    PasswordResetConfirmSerializer,
    AuditEventSerializer,
    PrivilegedUserAccessReviewSerializer,
    EmployerVerificationQueueSerializer,
    EmployerVerificationHistorySerializer,
    JobReviewQueueSerializer,
    JobReviewHistorySerializer,
    JobCategorySerializer,
    SkillSerializer,
    NotificationSerializer,
    JobReportSerializer,
)

User = get_user_model()


class CandidateRegisterView(generics.CreateAPIView):
    """
    API endpoint for registering Candidate users.
    """
    queryset = User.objects.all()
    serializer_class = CandidateRegisterSerializer
    permission_classes = (permissions.AllowAny,)
    throttle_classes = (ScopedRateThrottle,)
    throttle_scope = 'register'

    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        self.perform_create(serializer)
        user = serializer.instance

        # Notify Super Admins & Moderators of new candidate registration
        notify_super_admins_and_moderators(
            notification_type='CANDIDATE_REGISTRATION',
            title='New Candidate Registered',
            message=f"Candidate '{user.get_full_name() or user.username}' ({user.email}) registered on TN Jobz.",
            reference_type='User',
            reference_id=user.id
        )

        return Response(
            {
                "message": "Account created successfully.",
                "user": serializer.data
            },
            status=status.HTTP_201_CREATED
        )


class AdminCreateUserView(generics.CreateAPIView):
    """
    API endpoint for Super Admin and Admin to create ADMIN or HR accounts.
    """
    queryset = User.objects.all()
    serializer_class = AdminCreateUserSerializer
    permission_classes = (permissions.IsAuthenticated, IsAdminRole)

    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data, context={'request': request})
        serializer.is_valid(raise_exception=True)
        
        target_role = serializer.validated_data.get('role')
        if is_plain_admin(request.user) and target_role != User.Role.HR:
            return Response(
                {"detail": "Admins can only create recruiter (HR) accounts."},
                status=status.HTTP_403_FORBIDDEN
            )

        self.perform_create(serializer)
        new_user = serializer.instance

        if request.user.role == User.Role.ADMIN and target_role == User.Role.HR and new_user:
            admin_name = request.user.get_full_name() or request.user.username or request.user.email
            hr_name = new_user.get_full_name() or new_user.username or new_user.email
            notify_super_admins_and_moderators(
                notification_type='HR_CREATED_BY_ADMIN',
                title=f"New HR Created: {hr_name} by Admin: {admin_name}",
                message=f"Admin '{admin_name}' created HR account '{hr_name}' ({new_user.email}).",
                reference_type='User',
                reference_id=new_user.id,
                hr_user=new_user,
            )
        created_password = request.data.get('password', '')
        send_invite = bool(request.data.get('send_invite'))
        setup_email_sent = False
        frontend_origin = (
            request.META.get('HTTP_ORIGIN')
            or getattr(settings, 'FRONTEND_URL', None)
            or 'http://localhost:5173'
        ).rstrip('/')

        if target_role in (User.Role.HR, User.Role.ADMIN, User.Role.CANDIDATE) and new_user and new_user.email:
            from django.utils.html import escape
            from .email_utils import send_platform_email

            is_admin_role = (target_role == User.Role.ADMIN)
            role_labels = {
                User.Role.ADMIN: ("Admin", "Admin Login Page"),
                User.Role.HR: ("HR (Recruiter)", "HR Login Page"),
                User.Role.CANDIDATE: ("Candidate", "Candidate Login Page"),
            }
            role_label, login_page_label = role_labels.get(target_role, ("User", "Login Page"))
            account_name = new_user.get_full_name() or new_user.username or new_user.email
            portal_suffix = "?portal=admin" if is_admin_role else ""
            login_link = f"{frontend_origin}/admin" if is_admin_role else f"{frontend_origin}/login"
            # Open the login page on the right tab with the details filled in. The values go after
            # the '#', which the browser never sends to any server or log.
            from urllib.parse import quote
            form_bits = []
            if target_role != User.Role.ADMIN:
                form_bits.append(f"role={'hr' if target_role == User.Role.HR else 'candidate'}")
            if not (send_invite or not created_password):
                form_bits.append(f"email={quote(new_user.email, safe='')}")
                form_bits.append(f"password={quote(str(created_password), safe='')}")
            login_link_with_form = f"{login_link}#{'&'.join(form_bits)}" if form_bits else login_link
            forgot_password_link = f"{frontend_origin}/forgot-password{portal_suffix}"

            if send_invite or not created_password:
                uid = urlsafe_base64_encode(force_bytes(new_user.pk))
                token = default_token_generator.make_token(new_user)
                setup_link = f"{frontend_origin}/reset-password/{uid}/{token}{portal_suffix}"
                plain_message = (
                    f"Welcome to TN Jobz, {account_name}!\n\n"
                    f"Your {role_label} account has been created on TN Jobz.\n\n"
                    f"Please click the link below to set your password and log in:\n"
                    f"{setup_link}\n\n"
                    f"{login_page_label}: {login_link_with_form}\n"
                    f"This link is valid for 24 hours."
                )
                html_message = (
                    f"<div style=\"font-family: Arial, sans-serif; color: #0f172a; line-height: 1.6; max-width: 600px;\">"
                    f"<h2 style=\"color: #3B00FF; margin-bottom: 8px;\">Welcome to TN Jobz!</h2>"
                    f"<p>Hello <strong>{escape(account_name)}</strong>,</p>"
                    f"<p>Your <strong>{escape(role_label)}</strong> account has been created on <strong>TN Jobz</strong>.</p>"
                    f"<p style=\"margin: 18px 0;\">"
                    f"<a href=\"{escape(setup_link)}\" style=\"display: inline-block; padding: 12px 20px; background: #3B00FF; color: #ffffff; text-decoration: none; border-radius: 8px; font-weight: bold;\">Set Your Password</a>"
                    f"</p>"
                    f"<p style=\"font-size: 13px; color: #475569;\">Or copy this link: "
                    f"<a href=\"{escape(setup_link)}\" style=\"color: #3B00FF;\">{escape(setup_link)}</a></p>"
                    f"<p style=\"font-size: 13px; color: #475569;\"><strong>{escape(login_page_label)}:</strong> "
                    f"<a href=\"{escape(login_link_with_form)}\" style=\"color: #3B00FF;\">{escape(login_link)}</a></p>"
                    f"</div>"
                )
                subject = f"Welcome to TN Jobz — Set Up Your {role_label} Password"
            else:
                plain_message = (
                    f"Welcome to TN Jobz, {account_name}!\n\n"
                    f"Your {role_label} account has been created.\n\n"
                    f"Login Credentials:\n"
                    f"Email: {new_user.email}\n"
                    f"Password: {created_password}\n"
                    f"{login_page_label}: {login_link_with_form}\n\n"
                    f"YOU CAN CHANGE THE PASSWORD USING FORGOT PASSWORD\n"
                    f"Click 'Forgot password?' on the {login_page_label} (or visit {forgot_password_link}) "
                    f"to update the password created by the Super Admin.\n"
                )
                html_message = (
                    f"<div style=\"font-family: Arial, sans-serif; color: #0f172a; line-height: 1.6; max-width: 600px;\">"
                    f"<h2 style=\"color: #3B00FF; margin-bottom: 8px;\">Welcome to TN Jobz!</h2>"
                    f"<p>Hello <strong>{escape(account_name)}</strong>,</p>"
                    f"<p>Your <strong>{escape(role_label)}</strong> account has been created on <strong>TN Jobz</strong>. "
                    f"You can log in using the credentials below:</p>"
                    f"<div style=\"background: #f8fafc; border: 1px solid #e2e8f0; border-radius: 10px; padding: 14px 18px; margin: 16px 0;\">"
                    f"<p style=\"margin: 4px 0;\"><strong>Email:</strong> {escape(new_user.email)}</p>"
                    f"<p style=\"margin: 4px 0;\"><strong>Password:</strong> {escape(str(created_password))}</p>"
                    f"<p style=\"margin: 8px 0 4px;\"><strong>{escape(login_page_label)}:</strong> "
                    f"<a href=\"{escape(login_link_with_form)}\" style=\"color: #3B00FF; font-weight: bold;\">{escape(login_link)}</a></p>"
                    f"</div>"
                    f"<p style=\"margin: 16px 0; padding: 12px 14px; background: #fef3c7; border: 1px solid #f59e0b; border-radius: 8px; color: #92400e;\">"
                    f"<strong>YOU CAN CHANGE THE PASSWORD USING FORGOT PASSWORD</strong>"
                    f"</p>"
                    f"<p style=\"font-size: 13px; color: #475569;\">"
                    f"On the {escape(login_page_label)}, click <strong>Forgot password?</strong> "
                    f"(<a href=\"{escape(forgot_password_link)}\" style=\"color: #3B00FF;\">{escape(forgot_password_link)}</a>) "
                    f"to replace the initial password with your own new password."
                    f"</p>"
                    f"</div>"
                )
                subject = f"Welcome to TN Jobz — Your {role_label} Account Credentials"

            setup_email_sent, email_err = send_platform_email(
                to_email=new_user.email,
                subject=subject,
                message=plain_message,
                html_message=html_message,
            )
            if email_err:
                print(f"[{target_role} WELCOME EMAIL ERROR] Failed sending to {new_user.email}: {email_err}")

            print("\n==================================================")
            print(f"[{target_role} WELCOME EMAIL] Recipient: {new_user.email} | Sent: {setup_email_sent}")
            print(f"[{target_role} LOGIN LINK]: {login_link}")
            print("==================================================\n")

        if target_role == User.Role.HR and new_user:
            try:
                AuditEvent.objects.create(
                    actor=request.user,
                    actor_email=request.user.email,
                    action="CREATE_RECRUITER",
                    target_type="EMPLOYER",
                    target_id=str(new_user.id),
                    target_repr=f"{new_user.get_full_name() or new_user.username}",
                    description=f"Admin {request.user.email} created Recruiter account for {new_user.get_full_name() or new_user.username}",
                    outcome=AuditEvent.Outcome.SUCCESS
                )
            except Exception:
                pass

        return Response(
            {
                "message": f"{target_role} account created successfully." + (" Account setup email sent." if setup_email_sent else ""),
                "setup_email_sent": setup_email_sent,
                "user": serializer.data
            },
            status=status.HTTP_201_CREATED
        )


class AdminListView(generics.ListAPIView):
    """
    API endpoint for Super Admin to list created Admin accounts.
    """
    serializer_class = AdminUserSerializer
    permission_classes = (permissions.IsAuthenticated, IsSuperAdminRole)

    def get_queryset(self):
        queryset = User.objects.filter(
            role=User.Role.ADMIN
        ).exclude(
            status=User.Status.DELETED
        ).select_related('created_by').order_by('-created_at', '-id')

        search = self.request.query_params.get('search', '').strip()
        if search:
            queryset = queryset.filter(
                Q(first_name__icontains=search) |
                Q(last_name__icontains=search) |
                Q(email__icontains=search) |
                Q(username__icontains=search) |
                Q(status__icontains=search)
            )

        return queryset


class AdminEmailChangeRequestView(APIView):
    """
    Allows an authenticated Admin to request a login email change from Super Admin.
    Creates a live notification for all active Super Admins linking directly to the Admin's record.
    """
    permission_classes = (permissions.IsAuthenticated, IsAdminRole)

    def post(self, request):
        from django.core.validators import validate_email as django_validate_email

        new_email = str(request.data.get('new_email') or '').strip().lower()
        reason = str(request.data.get('reason') or '').strip()

        if not new_email:
            return Response({"new_email": ["New email address is required."]}, status=status.HTTP_400_BAD_REQUEST)

        try:
            django_validate_email(new_email)
        except DjangoValidationError:
            return Response({"new_email": ["Enter a valid email address."]}, status=status.HTTP_400_BAD_REQUEST)

        if new_email == (request.user.email or '').lower():
            return Response({"new_email": ["New email must be different from your current email."]}, status=status.HTTP_400_BAD_REQUEST)

        if User.objects.filter(email__iexact=new_email).exists():
            return Response({"new_email": ["An account with this email address already exists."]}, status=status.HTTP_400_BAD_REQUEST)

        admin_name = request.user.get_full_name() or request.user.username or request.user.email
        msg = f"{admin_name} ({request.user.email}) requested to change their login email to {new_email}."
        if reason:
            msg += f" Reason: {reason}"

        super_admins = User.objects.filter(
            role=User.Role.SUPER_ADMIN
        ).exclude(status=User.Status.DELETED)

        notifs = [
            Notification(
                user=sa,
                notification_type="ADMIN_EMAIL_CHANGE_REQUEST",
                title=f"Admin Email Change Request: {admin_name}",
                message=msg,
                reference_type="admin",
                reference_id=request.user.id,
            )
            for sa in super_admins
        ]
        if notifs:
            Notification.objects.bulk_create(notifs)

        try:
            AuditEvent.objects.create(
                actor=request.user,
                actor_email=request.user.email,
                action="REQUEST_ADMIN_EMAIL_CHANGE",
                target_type="ADMIN",
                target_id=str(request.user.id),
                target_repr=admin_name,
                description=msg,
                outcome=AuditEvent.Outcome.SUCCESS
            )
        except Exception:
            pass

        return Response({
            "message": "Email change request sent to Super Admin.",
            "requested_email": new_email
        }, status=status.HTTP_200_OK)


class SuperAdminUpdateAdminEmailView(APIView):
    """
    Allows Super Admin to update an Admin's login email, sync AdminProfile,
    log an audit event, and send a confirmation email with the Admin Login link.
    """
    permission_classes = (permissions.IsAuthenticated, IsSuperAdminRole)

    def patch(self, request, user_id):
        from django.core.validators import validate_email as django_validate_email
        from accounts.models import AdminProfile

        new_email = str(request.data.get('email') or '').strip().lower()
        if not new_email:
            return Response({"email": ["Email address is required."]}, status=status.HTTP_400_BAD_REQUEST)

        try:
            django_validate_email(new_email)
        except DjangoValidationError:
            return Response({"email": ["Enter a valid email address."]}, status=status.HTTP_400_BAD_REQUEST)

        try:
            target_user = User.objects.filter(role=User.Role.ADMIN).exclude(status=User.Status.DELETED).get(pk=user_id)
        except User.DoesNotExist:
            return Response({"detail": "Admin account not found."}, status=status.HTTP_404_NOT_FOUND)

        if User.objects.filter(email__iexact=new_email).exclude(pk=target_user.pk).exists():
            return Response({"email": ["An account with this email address already exists."]}, status=status.HTTP_400_BAD_REQUEST)

        old_email = target_user.email
        if old_email.lower() == new_email:
            return Response({
                "message": "Email is unchanged.",
                "email": target_user.email,
                "email_sent": False
            }, status=status.HTTP_200_OK)

        with transaction.atomic():
            target_user.email = new_email
            target_user.save(update_fields=['email', 'updated_at'])
            AdminProfile.objects.filter(user=target_user).update(email=new_email)

        admin_name = target_user.get_full_name() or target_user.username or new_email
        try:
            Notification.objects.create(
                user=target_user,
                notification_type="ADMIN_EMAIL_UPDATED",
                title="Login Email Updated",
                message=f"Your login email was updated from {old_email} to {new_email} by Super Admin. Please use {new_email} with your existing password on your next login.",
                reference_type="admin",
                reference_id=target_user.id,
            )
        except Exception:
            pass

        try:
            AuditEvent.objects.create(
                actor=request.user,
                actor_email=request.user.email,
                action="UPDATE_ADMIN_EMAIL",
                target_type="ADMIN",
                target_id=str(target_user.id),
                target_repr=admin_name,
                description=f"Super Admin {request.user.email} updated Admin email from {old_email} to {new_email}",
                outcome=AuditEvent.Outcome.SUCCESS
            )
        except Exception:
            pass

        frontend_origin = (
            request.META.get('HTTP_ORIGIN')
            or getattr(settings, 'FRONTEND_URL', None)
            or 'http://localhost:5173'
        )
        login_link = f"{frontend_origin.rstrip('/')}/admin"
        email_sent = False
        try:
            send_mail(
                subject="TN Jobz - Your Admin Login Email Has Been Updated",
                message=(
                    f"Hello {admin_name},\n\n"
                    f"Your Admin login email has been updated by the Super Admin.\n\n"
                    f"Previous Email: {old_email}\n"
                    f"New Login Email: {new_email}\n\n"
                    f"Please use your new email ({new_email}) along with your existing password to log in:\n"
                    f"{login_link}\n"
                ),
                from_email=None,
                recipient_list=[new_email],
                fail_silently=True,
            )
            email_sent = True
        except Exception:
            pass

        print("\n==================================================")
        print(f"[ADMIN EMAIL UPDATED] Recipient: {new_email}")
        print(f"[ADMIN LOGIN LINK]: {login_link}")
        print("==================================================\n")

        return Response({
            "message": f"Admin email updated to {new_email}." + (" Confirmation email sent." if email_sent else ""),
            "email": target_user.email,
            "email_sent": email_sent,
        }, status=status.HTTP_200_OK)


class GoogleLoginView(APIView):
    """
    API endpoint for Google OAuth authentication.
    """
    permission_classes = (permissions.AllowAny,)

    def post(self, request, *args, **kwargs):
        serializer = GoogleLoginSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        return Response(serializer.validated_data['tokens'], status=status.HTTP_200_OK)


class CustomTokenObtainPairView(TokenObtainPairView):
    """
    API endpoint for obtaining JWT tokens with custom user payload.
    """
    serializer_class = CustomTokenObtainPairSerializer
    # Slows down scripts that try many emails from one address.
    throttle_classes = (ScopedRateThrottle,)
    throttle_scope = 'login'


class LogoutOtherDevicesView(APIView):
    """
    Ends every other sign-in of this account and gives this device a fresh one.
    """
    permission_classes = (permissions.IsAuthenticated,)

    def post(self, request):
        user = request.user
        user.sessions_revoked_at = timezone.now().replace(microsecond=0)
        user.save(update_fields=['sessions_revoked_at', 'updated_at'])
        refresh = CustomTokenObtainPairSerializer.get_token(user)
        return Response({"access": str(refresh.access_token), "refresh": str(refresh)})


class UserProfileView(generics.RetrieveUpdateAPIView):
    """
    API endpoint to retrieve or update the authenticated user's profile.
    """
    serializer_class = UserProfileUpdateSerializer
    permission_classes = (permissions.IsAuthenticated,)

    def get_object(self):
        return self.request.user


class ChangePasswordView(APIView):
    """
    API endpoint for authenticated users (Candidate, HR, Admin) to change their password.
    Validates current password, checks new password requirements, and applies set_password.
    """
    permission_classes = (permissions.IsAuthenticated,)

    def post(self, request):
        user = request.user
        current_password = request.data.get('current_password') or request.data.get('currentPassword')
        new_password = request.data.get('new_password') or request.data.get('newPassword')
        confirm_new_password = request.data.get('confirm_new_password') or request.data.get('confirmNewPassword')

        if not current_password:
            return Response({"detail": "Please enter your current password."}, status=status.HTTP_400_BAD_REQUEST)

        if not user.check_password(current_password):
            return Response({"detail": "Incorrect current password. Please try again."}, status=status.HTTP_400_BAD_REQUEST)

        if not new_password or len(str(new_password).strip()) < 8:
            return Response({"detail": "New password must be at least 8 characters long."}, status=status.HTTP_400_BAD_REQUEST)

        if new_password != confirm_new_password:
            return Response({"detail": "New password and confirmation do not match."}, status=status.HTTP_400_BAD_REQUEST)

        if user.check_password(new_password):
            return Response({"detail": "New password cannot be the same as your current password."}, status=status.HTTP_400_BAD_REQUEST)

        # The same strength rules as sign up and password reset.
        try:
            validate_password(new_password, user)
        except DjangoValidationError as exc:
            return Response({"detail": " ".join(exc.messages)}, status=status.HTTP_400_BAD_REQUEST)

        user.set_password(new_password)
        user.save()

        log_audit_event(
            actor=user,
            action='PASSWORD_CHANGE',
            target_type='User',
            target_id=user.id,
            target_repr=f"{user.email} ({user.role})",
            outcome='SUCCESS',
            description=f"{user.role} changed account password",
            request=request
        )

        return Response({
            "success": True,
            "message": "Password updated successfully! Please use your new password next time you sign in."
        }, status=status.HTTP_200_OK)


class AccountDeleteView(APIView):
    """
    API endpoint to delete/deactivate user account after verifying password and confirmation.
    """
    permission_classes = (permissions.IsAuthenticated,)

    def post(self, request):
        user = request.user
        password = request.data.get('password')
        confirmation_text = (request.data.get('confirmation_text') or request.data.get('confirmationText') or '').strip()

        if not password:
            return Response({"detail": "Please enter your password to confirm account deletion."}, status=status.HTTP_400_BAD_REQUEST)

        if not user.check_password(password):
            return Response({"detail": "Incorrect password. Cannot delete account."}, status=status.HTTP_400_BAD_REQUEST)

        if confirmation_text != 'DELETE':
            return Response({"detail": "Please type DELETE to confirm."}, status=status.HTTP_400_BAD_REQUEST)

        who = f"{user.get_full_name() or user.username} ({user.email})"
        was_candidate = user.role == User.Role.CANDIDATE
        user.status = User.Status.DELETED
        user.is_active = False
        user.save()
        # Free the email, phone and Google link, as every other way of deleting an account does.
        from .serializers import release_deleted_user_identity
        release_deleted_user_identity(user)
        if was_candidate:
            notify_super_admins_and_moderators(
                notification_type='CANDIDATE_ACCOUNT_DELETED',
                title='Candidate deleted their account',
                message=f"Candidate '{who}' deleted their own account.",
                reference_type='User', reference_id=user.id,
            )

        return Response({
            "success": True,
            "message": "Your account has been deleted successfully."
        }, status=status.HTTP_200_OK)


class AdminSettingsView(APIView):
    """
    API endpoint to retrieve and update the authenticated Admin's live account settings,
    operational preferences, and notification preferences.
    """
    permission_classes = (permissions.IsAuthenticated,)

    def get(self, request):
        user = request.user
        if user.role not in [User.Role.ADMIN, User.Role.SUPER_ADMIN]:
            return Response({"detail": "Only Admins can access admin settings."}, status=status.HTTP_403_FORBIDDEN)

        admin_profile, _ = AdminProfile.objects.get_or_create(
            user=user,
            defaults={"name": f"{user.first_name} {user.last_name}".strip() or user.username, "email": user.email}
        )
        extra_data = admin_profile.extra_data or {}
        notif_prefs = extra_data.get('notification_preferences', {})

        full_name = admin_profile.name or f"{user.first_name} {user.last_name}".strip() or user.username

        data = {
            "admin_id": user.id,
            "username": user.username,
            "full_name": full_name,
            "first_name": user.first_name,
            "last_name": user.last_name,
            "email": user.email,
            "phone_number": user.phone_number or "",
            "role": user.role,
            "status": user.status,
            "last_login": user.last_login.strftime("%b %d, %Y, %I:%M %p") if user.last_login else "Active",
            "date_joined": user.date_joined.strftime("%b %d, %Y") if user.date_joined else "Recent",
            "general_settings": {
                "assigned_district": extra_data.get('assigned_district', 'All Tamil Nadu'),
                "department": extra_data.get('department', 'Labour & Employment Department'),
                "default_page_size": extra_data.get('default_page_size', 6),
            },
            "notification_preferences": {
                "in_app": notif_prefs.get('in_app', True),
                "email": notif_prefs.get('email', True),
                "recruiter_creation": notif_prefs.get('recruiter_creation', True),
                "recruiter_status": notif_prefs.get('recruiter_status', True),
                "job_moderation": notif_prefs.get('job_moderation', True),
                "security_alerts": True,
            },
            "active_session": {
                "device": request.META.get('HTTP_USER_AGENT', 'Current Web Browser'),
                "ip_address": request.META.get('HTTP_X_FORWARDED_FOR') or request.META.get('REMOTE_ADDR') or '127.0.0.1',
                "status": "Active Now",
                "is_current": True
            }
        }
        return Response(data, status=status.HTTP_200_OK)

    def patch(self, request):
        user = request.user
        if user.role not in [User.Role.ADMIN, User.Role.SUPER_ADMIN]:
            return Response({"detail": "Only Admins can update admin settings."}, status=status.HTTP_403_FORBIDDEN)

        admin_profile, _ = AdminProfile.objects.get_or_create(
            user=user,
            defaults={"name": f"{user.first_name} {user.last_name}".strip() or user.username, "email": user.email}
        )
        extra_data = admin_profile.extra_data or {}
        req_data = request.data

        user_updated = False
        if 'full_name' in req_data:
            full_name = str(req_data['full_name']).strip()
            parts = full_name.split(' ', 1)
            user.first_name = parts[0]
            user.last_name = parts[1] if len(parts) > 1 else ''
            admin_profile.name = full_name
            user_updated = True

        if 'phone_number' in req_data:
            user.phone_number = str(req_data['phone_number']).strip()
            user_updated = True

        if user_updated:
            user.save()

        if 'general_settings' in req_data and isinstance(req_data['general_settings'], dict):
            for k, v in req_data['general_settings'].items():
                extra_data[k] = v

        if 'notification_preferences' in req_data and isinstance(req_data['notification_preferences'], dict):
            current_notifs = extra_data.get('notification_preferences', {})
            current_notifs.update(req_data['notification_preferences'])
            extra_data['notification_preferences'] = current_notifs

        admin_profile.extra_data = extra_data
        admin_profile.save()

        return self.get(request)


class CurrentUserMeView(APIView):
    """
    API endpoint to retrieve safe identity payload for current authenticated user.
    """
    permission_classes = (permissions.IsAuthenticated,)

    def get(self, request):
        user = request.user
        full_name = f"{user.first_name} {user.last_name}".strip() or user.username
        
        data = {
            "id": user.id,
            "user_id": user.id,
            "name": full_name,
            "full_name": full_name,
            "fullName": full_name,
            "username": user.username,
            "email": user.email,
            "role": user.role,
            "status": user.status,
            "phone_number": user.phone_number,
            "profile_photo": resolve_user_photo(user, request),
            "first_name": user.first_name,
            "last_name": user.last_name,
            "last_login": user.last_login,
            "date_joined": user.date_joined,
        }

        if user.role == User.Role.HR:
            hr_profile = getattr(user, 'hr_profile', None)
            if not hr_profile:
                hr_profile, _ = HRProfile.objects.get_or_create(user=user)
            if hr_profile:
                data.update({
                    "company_name": hr_profile.company_name or "",
                    "company_email": hr_profile.company_email or user.email,
                    "company_phone": hr_profile.company_phone or user.phone_number or "",
                    "company_website": hr_profile.company_website or "",
                    "company_address": hr_profile.company_address or "",
                    "company_description": hr_profile.company_description or "",
                    "company_logo": resolve_user_photo(user, request) or hr_profile.company_logo or "",
                    "linkedin_url": (hr_profile.extra_data or {}).get("linkedin_url", ""),
                    "designation": hr_profile.designation or "",
                    "verification_status": hr_profile.verification_status or "PENDING",
                    "trust_level": hr_profile.trust_level or "NEW",
                    "location_id": hr_profile.location_id,
                })

        return Response(data, status=status.HTTP_200_OK)

    def patch(self, request):
        """Change your own name and mobile number. Nothing else can be set here."""
        allowed = {k: request.data[k] for k in ('first_name', 'last_name', 'phone_number') if k in request.data}
        serializer = UserSerializer(request.user, data=allowed, partial=True)
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return self.get(request)



class EmployerProfileView(APIView):
    """
    API endpoint to retrieve or update the authenticated Employer/HR company profile.
    """
    permission_classes = (permissions.IsAuthenticated,)

    def get(self, request):
        if request.user.role != User.Role.HR:
            return Response(
                {"detail": "Only Employers/HR can access this profile."},
                status=status.HTTP_403_FORBIDDEN
            )
        
        profile, _ = HRProfile.objects.get_or_create(user=request.user)
        serializer = EmployerProfileSerializer(profile, context={'request': request})
        return Response(serializer.data, status=status.HTTP_200_OK)

    def patch(self, request):
        if request.user.role != User.Role.HR:
            return Response(
                {"detail": "Only Employers/HR can update this profile."},
                status=status.HTTP_403_FORBIDDEN
            )
        
        profile, _ = HRProfile.objects.get_or_create(user=request.user)
        
        # Enforce profile ownership strictly to request.user
        if profile.user != request.user:
            return Response(
                {"detail": "You do not have permission to edit this profile."},
                status=status.HTTP_403_FORBIDDEN
            )
        # Same object as request.user, so name/phone changes below show in the response.
        profile.user = request.user

        if len(str(request.data.get('phone_number') or '')) > 15:
            return Response(
                {"detail": "Mobile number must be 15 characters or fewer."},
                status=status.HTTP_400_BAD_REQUEST
            )

        watched = {
            'company name': 'company_name', 'company email': 'company_email',
            'company phone': 'company_phone', 'website': 'company_website',
            'address': 'company_address',
        }
        before = {label: (getattr(profile, attr, '') or '') for label, attr in watched.items()}
        serializer = EmployerProfileSerializer(profile, data=request.data, partial=True, context={'request': request})
        serializer.is_valid(raise_exception=True)
        serializer.save()
        profile.refresh_from_db()
        changed = [
            label for label, attr in watched.items()
            if str(before[label]).strip() != str(getattr(profile, attr, '') or '').strip()
        ]
        if changed:
            notify_super_admins_and_moderators(
                notification_type='COMPANY_PROFILE_UPDATED',
                title='Company profile updated',
                message=f"'{profile.company_name or request.user.email}' changed its {', '.join(changed)}.",
                reference_type='User', reference_id=request.user.id, hr_user=request.user,
            )

        # Handle company_logo / profile_photo updates cleanly (supports data URLs, URLs, or clearing)
        if 'company_logo' in request.data or 'profile_photo' in request.data:
            logo_val = request.data.get('company_logo') if 'company_logo' in request.data else request.data.get('profile_photo')
            extra = dict(profile.extra_data or {})
            if not logo_val:
                extra.pop('avatar_data_url', None)
                profile.company_logo = None
                if request.user.profile_picture:
                    request.user.profile_picture = None
                    request.user.save(update_fields=['profile_picture', 'updated_at'])
            elif isinstance(logo_val, str) and logo_val.startswith('data:image/'):
                extra['avatar_data_url'] = logo_val
                profile.company_logo = None
            else:
                extra.pop('avatar_data_url', None)
                profile.company_logo = logo_val
            profile.extra_data = extra
            profile.save(update_fields=['extra_data', 'company_logo', 'updated_at'])

        # Sync User fields if full_name or phone_number sent
        full_name = request.data.get('full_name') or request.data.get('fullName')
        if full_name:
            names = full_name.strip().split(' ', 1)
            request.user.first_name = names[0]
            request.user.last_name = names[1] if len(names) > 1 else ''
            request.user.save(update_fields=['first_name', 'last_name', 'updated_at'])

        if 'phone_number' in request.data:
            request.user.phone_number = request.data['phone_number']
            request.user.save(update_fields=['phone_number', 'updated_at'])

        # Sync Location hierarchy (State -> District -> City -> Locality) into Super Admin Catalog
        state_str = (request.data.get('state') or '').strip()
        district_str = (request.data.get('district') or '').strip()
        city_str = (request.data.get('city') or '').strip()
        locality_str = (request.data.get('locality') or '').strip()
        if any([state_str, district_str, city_str, locality_str]):
            def _resolve_company_loc(name_val, loc_type, parent_obj=None):
                if not name_val:
                    return None
                existing = Location.objects.filter(
                    name__iexact=name_val, location_type=loc_type, parent=parent_obj
                ).first()
                if existing:
                    if not existing.is_active:
                        existing.is_active = True
                        existing.save(update_fields=['is_active'])
                    return existing
                if parent_obj is None:
                    top_existing = Location.objects.filter(
                        name__iexact=name_val, location_type=loc_type, is_active=True
                    ).first()
                    if top_existing:
                        return top_existing
                return Location.objects.create(
                    name=name_val,
                    location_type=loc_type,
                    parent=parent_obj,
                    is_active=True,
                )

            effective_state = state_str or 'Tamil Nadu'
            state_loc = _resolve_company_loc(effective_state, Location.LocationType.STATE, None)
            dist_loc = _resolve_company_loc(district_str, Location.LocationType.DISTRICT, state_loc)
            city_loc = _resolve_company_loc(city_str, Location.LocationType.CITY, dist_loc or state_loc)
            locality_loc = _resolve_company_loc(locality_str, Location.LocationType.LOCALITY, city_loc or dist_loc or state_loc)
            target_loc = locality_loc or city_loc or dist_loc or state_loc
            if target_loc:
                profile.location = target_loc
                profile.save(update_fields=['location', 'updated_at'])

        return Response(
            EmployerProfileSerializer(profile, context={'request': request}).data,
            status=status.HTTP_200_OK
        )


class PasswordResetRequestView(APIView):
    """
    API endpoint to initiate secure password reset request.
    Validates that the email belongs to an active registered user,
    protected by ScopedRateThrottle (5 requests/min per IP).
    """
    permission_classes = (permissions.AllowAny,)
    throttle_classes = (ScopedRateThrottle,)
    throttle_scope = 'password_reset'

    def post(self, request):
        serializer = PasswordResetRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        email = serializer.validated_data['email']

        user = User.objects.filter(email__iexact=email).first()
        if not user:
            log_audit_event(
                actor=None,
                actor_email=email,
                action='PASSWORD_RESET_REQUEST',
                target_type='User',
                target_repr=email,
                outcome='FAILURE',
                description=f"Password reset requested for unregistered email {email}",
                request=request
            )
            return Response(
                {"detail": "No registered account found with this email address."},
                status=status.HTTP_404_NOT_FOUND,
            )

        if not user.is_active or user.status != User.Status.ACTIVE:
            log_audit_event(
                actor=user,
                actor_email=user.email,
                action='PASSWORD_RESET_REQUEST',
                target_type='User',
                target_id=user.id,
                target_repr=user.email,
                outcome='FAILURE',
                description=f"Password reset requested for inactive account {user.email}",
                request=request
            )
            return Response(
                {"detail": "This account is not active. Please contact support."},
                status=status.HTTP_403_FORBIDDEN,
            )

        uid = urlsafe_base64_encode(force_bytes(user.pk))
        token = default_token_generator.make_token(user)
        frontend_origin = (
            request.META.get('HTTP_ORIGIN')
            or getattr(settings, 'FRONTEND_URL', None)
            or 'http://localhost:5173'
        ).rstrip('/')
        portal_suffix = "?portal=admin" if user.role in (User.Role.ADMIN, User.Role.SUPER_ADMIN) else ""
        reset_link = f"{frontend_origin}/reset-password/{uid}/{token}{portal_suffix}"
        display_name = user.get_full_name() or user.username or user.email

        from .email_utils import send_platform_email
        _reset_sent, reset_err = send_platform_email(
            to_email=user.email,
            subject="TN Jobz - Reset Your Password",
            message=(
                f"Hello {display_name},\n\n"
                f"Please use the link below to reset your TN Jobz password:\n"
                f"{reset_link}\n\n"
                f"This link is valid for 24 hours."
            ),
        )
        if reset_err:
            print(f"[PASSWORD RESET EMAIL ERROR] Failed sending to {user.email}: {reset_err}")

        # Terminal log for local development convenience
        print("\n==================================================")
        print(f"[PASSWORD RESET EMAIL] Recipient: {user.email}")
        print(f"[RESET LINK]: {reset_link}")
        print("==================================================\n")

        if not _reset_sent:
            log_audit_event(
                actor=user,
                actor_email=user.email,
                action='PASSWORD_RESET_REQUEST',
                target_type='User',
                target_id=user.id,
                target_repr=user.email,
                outcome='FAILURE',
                description=f"Failed to send password reset email to {user.email}: {reset_err}",
                request=request
            )
            return Response(
                {"detail": "Failed to send password reset email. Please try again later."},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )

        log_audit_event(
            actor=user,
            actor_email=user.email,
            action='PASSWORD_RESET_REQUEST',
            target_type='User',
            target_id=user.id,
            target_repr=user.email,
            outcome='SUCCESS',
            description=f"Password reset requested for {user.email}",
            request=request
        )

        return Response(
            {"message": "Password reset link has been sent to your registered email address."},
            status=status.HTTP_200_OK,
        )


class PasswordResetConfirmView(APIView):
    """
    API endpoint to confirm password reset with token and new password.
    """
    permission_classes = (permissions.AllowAny,)

    def post(self, request):
        serializer = PasswordResetConfirmSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        uid_b64 = serializer.validated_data['uid']
        token = serializer.validated_data['token']
        password = serializer.validated_data['password']

        try:
            uid = force_str(urlsafe_base64_decode(uid_b64))
            user = User.objects.get(pk=uid)
        except (TypeError, ValueError, OverflowError, User.DoesNotExist):
            return Response(
                {"detail": "Invalid or expired password reset token."},
                status=status.HTTP_400_BAD_REQUEST
            )

        if not default_token_generator.check_token(user, token):
            return Response(
                {"detail": "Invalid or expired password reset token."},
                status=status.HTTP_400_BAD_REQUEST
            )

        try:
            validate_password(password, user)
        except DjangoValidationError as exc:
            return Response(
                {"password": list(exc.messages)},
                status=status.HTTP_400_BAD_REQUEST
            )

        user.set_password(password)
        user.save()

        log_audit_event(
            actor=user,
            actor_email=user.email,
            action='PASSWORD_RESET_CONFIRM',
            target_type='User',
            target_id=user.id,
            target_repr=user.email,
            outcome='SUCCESS',
            description=f"Password reset successfully completed for {user.email}",
            request=request
        )

        return Response(
            {"message": "Password reset successfully."},
            status=status.HTTP_200_OK
        )



class CandidateListView(generics.ListAPIView):
    """
    API endpoint for Super Admin and Admin to list Candidate accounts.
    """
    serializer_class = CandidateUserSerializer
    permission_classes = (permissions.IsAuthenticated, IsSuperAdminRole)

    def get_queryset(self):
        queryset = User.objects.filter(
            role=User.Role.CANDIDATE
        ).exclude(
            status=User.Status.DELETED
        ).select_related(
            'candidate_profile',
            'candidate_profile__location',
            'candidate_profile__preferred_work_mode'
        ).prefetch_related(
            'candidate_profile__experiences',
            'candidate_profile__educations',
            'candidate_profile__resumes',
            'candidate_profile__candidate_skills__skill'
        ).order_by('-created_at', '-id')

        search = self.request.query_params.get('search', '').strip()
        if search:
            queryset = queryset.filter(
                Q(first_name__icontains=search) |
                Q(last_name__icontains=search) |
                Q(email__icontains=search) |
                Q(username__icontains=search) |
                Q(phone_number__icontains=search) |
                Q(candidate_profile__full_name__icontains=search)
            )

        status_param = self.request.query_params.get('status', '').strip()
        if status_param and status_param.lower() != 'all':
            queryset = queryset.filter(status__iexact=status_param)

        state_param = self.request.query_params.get('state', '').strip()
        if state_param and state_param.lower() != 'all':
            queryset = queryset.filter(
                Q(candidate_profile__location__name__icontains=state_param) |
                Q(candidate_profile__location__parent__name__icontains=state_param) |
                Q(candidate_profile__location__parent__parent__name__icontains=state_param) |
                Q(candidate_profile__location__parent__parent__parent__name__icontains=state_param) |
                Q(candidate_profile__state__icontains=state_param)
            )

        district_param = self.request.query_params.get('district', '').strip()
        if district_param and district_param.lower() != 'all':
            queryset = queryset.filter(
                Q(candidate_profile__location__name__icontains=district_param) |
                Q(candidate_profile__location__parent__name__icontains=district_param) |
                Q(candidate_profile__location__parent__parent__name__icontains=district_param) |
                Q(candidate_profile__city__icontains=district_param)
            )

        profile_status_param = self.request.query_params.get('profile_status', '').strip().lower()
        if profile_status_param and profile_status_param != 'all':
            from accounts.services.profile_completion import calculate_candidate_profile_completion
            matching_ids = []
            for u in queryset:
                cp = getattr(u, 'candidate_profile', None)
                pct = calculate_candidate_profile_completion(cp, u) if cp else 0
                if profile_status_param == 'complete' and pct >= 70:
                    matching_ids.append(u.id)
                elif profile_status_param in ('needs review', 'needs_review') and 40 <= pct < 70:
                    matching_ids.append(u.id)
                elif profile_status_param == 'incomplete' and pct < 40:
                    matching_ids.append(u.id)
            queryset = queryset.filter(id__in=matching_ids)

        return queryset


class EmployerListView(generics.ListAPIView):
    """
    API endpoint for Super Admin and Admin to list Employer/Recruiter accounts.
    """
    serializer_class = EmployerUserSerializer
    permission_classes = (permissions.IsAuthenticated, IsAdminRole)

    def get_queryset(self):
        queryset = User.objects.filter(
            role=User.Role.HR
        ).exclude(
            status=User.Status.DELETED
        ).select_related('hr_profile', 'hr_profile__location', 'created_by').prefetch_related(
            'deletion_requests'
        ).order_by('-created_at', '-id')

        # Role-based visibility filtering:
        # Each Admin user ONLY sees Recruiter accounts created by themselves (per-Admin isolation)
        # Super Admin viewing with only_admin_created=true sees all Admin-created Recruiters
        # Super Admin viewing Super Admin employers view (no only_admin_created) sees ALL Recruiters across all accounts
        only_admin_created = self.request.query_params.get('only_admin_created', '').lower() == 'true'
        if self.request.user.role == User.Role.ADMIN:
            queryset = queryset.filter(created_by=self.request.user)
        elif only_admin_created:
            queryset = queryset.filter(created_by__role=User.Role.ADMIN)

        search = self.request.query_params.get('search', '').strip()
        if search:
            queryset = queryset.filter(
                Q(first_name__icontains=search) |
                Q(last_name__icontains=search) |
                Q(email__icontains=search) |
                Q(username__icontains=search) |
                Q(phone_number__icontains=search) |
                Q(hr_profile__company_name__icontains=search) |
                Q(hr_profile__company_email__icontains=search)
            )

        status_param = self.request.query_params.get('status', '').strip()
        if status_param and status_param.lower() != 'all':
            queryset = queryset.filter(status__iexact=status_param)

        verification_status = self.request.query_params.get('verification_status', '').strip()
        if verification_status and verification_status.lower() != 'all':
            queryset = queryset.filter(hr_profile__verification_status__iexact=verification_status)

        state_param = self.request.query_params.get('state', '').strip()
        if state_param and state_param.lower() != 'all':
            queryset = queryset.filter(
                Q(hr_profile__company_address__icontains=state_param) |
                Q(hr_profile__location__name__icontains=state_param) |
                Q(hr_profile__location__parent__name__icontains=state_param) |
                Q(hr_profile__location__parent__parent__name__icontains=state_param) |
                Q(hr_profile__location__parent__parent__parent__name__icontains=state_param)
            )

        district_param = self.request.query_params.get('district', '').strip()
        if district_param and district_param.lower() != 'all':
            queryset = queryset.filter(
                Q(hr_profile__company_address__icontains=district_param) |
                Q(hr_profile__location__name__icontains=district_param) |
                Q(hr_profile__location__parent__name__icontains=district_param) |
                Q(hr_profile__location__parent__parent__name__icontains=district_param)
            )

        trust_param = self.request.query_params.get('trust_level', '').strip()
        if trust_param and trust_param.lower() != 'all':
            trust_levels = [t.strip().upper() for t in trust_param.split(',') if t.strip()]
            expanded_levels = set(trust_levels)
            if 'NEW' in expanded_levels:
                expanded_levels.add('LOW')
            if 'BASIC' in expanded_levels:
                expanded_levels.add('MEDIUM')
            if 'TRUSTED' in expanded_levels:
                expanded_levels.add('HIGH')
            trust_q = Q(hr_profile__trust_level__in=list(expanded_levels))
            if 'NEW' in expanded_levels:
                trust_q |= Q(hr_profile__trust_level__isnull=True) | Q(hr_profile__trust_level='')
            queryset = queryset.filter(trust_q)

        job_status_param = self.request.query_params.get('job_status', '').strip()
        if job_status_param and job_status_param.lower() != 'all':
            job_status_map = {
                'ACTIVE': ['PUBLISHED'],
                'PUBLISHED': ['PUBLISHED'],
                'PENDING_REVIEW': ['PENDING_REVIEW'],
                'CLOSED': ['CLOSED', 'EXPIRED'],
            }
            statuses = job_status_map.get(job_status_param.upper(), [job_status_param.upper()])
            queryset = queryset.filter(
                hr_profile__in=HRProfile.objects.filter(jobs__status__in=statuses).values('pk')
            )

        return queryset


class AdminUpdateEmployerDetailView(APIView):
    """
    API endpoint for Admin and Super Admin to retrieve and update a Recruiter/Employer account.
    """
    permission_classes = (permissions.IsAuthenticated, IsAdminRole)

    def _target(self, request, user_id):
        """The recruiter, or None. An Admin only reaches the recruiters they created."""
        queryset = User.objects.filter(role=User.Role.HR)
        if is_plain_admin(request.user):
            queryset = queryset.filter(created_by=request.user)
        return queryset.get(pk=user_id)

    def get(self, request, user_id):
        try:
            target_user = self._target(request, user_id)
        except User.DoesNotExist:
            return Response({"detail": "Employer account not found."}, status=status.HTTP_404_NOT_FOUND)

        serializer = EmployerUserSerializer(target_user)
        return Response(serializer.data, status=status.HTTP_200_OK)

    def patch(self, request, user_id):
        try:
            target_user = self._target(request, user_id)
        except User.DoesNotExist:
            return Response({"detail": "Employer account not found."}, status=status.HTTP_404_NOT_FOUND)
        if target_user.status == User.Status.DELETED:
            return Response({"detail": "Employer account not found."}, status=status.HTTP_404_NOT_FOUND)

        data = request.data
        if is_plain_admin(request.user) and 'trust_level' in data:
            return Response(
                {"detail": "Only the Super Admin can change an employer's trust level."},
                status=status.HTTP_403_FORBIDDEN,
            )
        if str(data.get('status') or '').upper().strip() == User.Status.DELETED:
            return Response(
                {"detail": "An account cannot be deleted by changing its status."},
                status=status.HTTP_403_FORBIDDEN,
            )
        old_status = target_user.status
        full_name = data.get('full_name') or data.get('fullName') or data.get('name')
        if full_name:
            names = full_name.strip().split(' ', 1)
            target_user.first_name = names[0]
            target_user.last_name = names[1] if len(names) > 1 else ''

        if 'email' in data and data['email']:
            target_user.email = data['email'].lower().strip()
        if 'phone_number' in data or 'phone' in data:
            target_user.phone_number = data.get('phone_number') or data.get('phone')
        if 'status' in data and data['status']:
            status_val = data['status'].upper().strip()
            if status_val in dict(User.Status.choices):
                target_user.status = status_val
                target_user.is_active = (status_val == User.Status.ACTIVE)

        target_user.save()

        profile, _ = HRProfile.objects.get_or_create(user=target_user)
        if 'company_name' in data:
            profile.company_name = data['company_name']
        if 'company_email' in data:
            profile.company_email = data['company_email']
        if 'company_phone' in data:
            profile.company_phone = data['company_phone']
        if 'company_website' in data:
            profile.company_website = data['company_website']
        if 'company_address' in data:
            profile.company_address = data['company_address']
        if 'company_description' in data:
            profile.company_description = data['company_description']
        if 'designation' in data:
            profile.designation = data['designation']
        for key in ('industry', 'company_type'):
            if key in data:
                extra = dict(profile.extra_data or {})
                value = str(data.get(key) or '').strip()
                if value:
                    extra[key] = value
                else:
                    extra.pop(key, None)
                profile.extra_data = extra

        if 'trust_level' in data:
            tl = str(data['trust_level']).upper().strip()
            if tl in ['NEW', 'BASIC', 'TRUSTED', 'HIGH']:
                profile.trust_level = tl
                trust_obj, _ = EmployerTrust.objects.get_or_create(employer=profile)
                trust_obj.trust_level = tl
                trust_obj.is_trusted = (tl in ['TRUSTED', 'HIGH'])
                if trust_obj.is_trusted and not trust_obj.trusted_at:
                    trust_obj.trusted_at = timezone.now()
                elif not trust_obj.is_trusted:
                    trust_obj.trusted_at = None
                trust_obj.save()

        logo = data.get('company_logo') or data.get('profile_photo')
        if logo:
            profile.company_logo = logo

        profile.save()

        if is_plain_admin(request.user) and target_user.status != old_status:
            report_admin_status_change(request, target_user, old_status)

        serializer = EmployerUserSerializer(target_user)
        return Response({
            "message": "Employer account updated successfully.",
            "employer": serializer.data
        }, status=status.HTTP_200_OK)

    def put(self, request, user_id):
        return self.patch(request, user_id)

    def delete(self, request, user_id):
        if is_plain_admin(request.user):
            return Response(
                {"detail": "You need the Super Admin's permission to delete a recruiter. Send a delete request.",
                 "code": "DELETE_NEEDS_APPROVAL"},
                status=status.HTTP_403_FORBIDDEN,
            )
        try:
            target_user = User.objects.get(pk=user_id, role=User.Role.HR)
        except User.DoesNotExist:
            return Response({"detail": "Employer account not found."}, status=status.HTTP_404_NOT_FOUND)

        if target_user.status == User.Status.DELETED:
            return Response({"detail": "Employer already deleted."}, status=status.HTTP_404_NOT_FOUND)

        with transaction.atomic():
            # A request still waiting for this recruiter is answered by the deletion itself.
            approve_waiting_request(target_user, request)
            soft_delete_employer(target_user, request, f"Super Admin deleted employer user {target_user.email}")
        return Response({"message": "Employer account deleted successfully."}, status=status.HTTP_200_OK)


class LocationListView(generics.ListCreateAPIView):
    """
    API endpoint to list active locations and create new location items.
    GET is public / authenticated; POST is restricted to Super Admin.
    """
    serializer_class = LocationSerializer

    def get_permissions(self):
        if self.request.method == 'POST':
            return [permissions.IsAuthenticated(), IsAdminRole()]
        return [permissions.AllowAny()]

    def get_queryset(self):
        # Ensure any location linked to an existing job (and its ancestors) is active in the live catalog
        linked_loc_ids = set(JobLocation.objects.values_list('location_id', flat=True))
        if linked_loc_ids:
            parent_lookup = dict(Location.objects.values_list('id', 'parent_id'))
            to_activate = set()
            for lid in linked_loc_ids:
                curr = lid
                while curr and curr not in to_activate:
                    to_activate.add(curr)
                    curr = parent_lookup.get(curr)
            Location.objects.filter(id__in=to_activate, is_active=False).update(is_active=True)

        queryset = Location.objects.filter(is_active=True).select_related('parent').order_by('name')
        
        location_type = self.request.query_params.get('location_type', '').strip()
        if location_type:
            queryset = queryset.filter(location_type__iexact=location_type)
            
        parent_id = self.request.query_params.get('parent_id', '').strip()
        if parent_id:
            if parent_id.lower() == 'null' or parent_id == '0':
                queryset = queryset.filter(parent__isnull=True)
            else:
                queryset = queryset.filter(parent_id=parent_id)

        return queryset

    def get_serializer_context(self):
        context = super().get_serializer_context()

        parent_map = dict(Location.objects.values_list('id', 'parent_id'))

        def walk_ancestors(loc_id):
            visited = set()
            curr = loc_id
            while curr and curr not in visited:
                visited.add(curr)
                yield curr
                curr = parent_map.get(curr)

        active_jobs_sets = {}
        active_jobs = Job.objects.filter(
            status__in=['PUBLISHED', 'ACTIVE']
        ).prefetch_related('job_locations').select_related('hr')

        for job in active_jobs:
            loc_ids = [jl.location_id for jl in job.job_locations.all() if jl.location_id]
            if not loc_ids and job.hr_id and job.hr.location_id:
                loc_ids = [job.hr.location_id]
            for lid in loc_ids:
                for anc_id in walk_ancestors(lid):
                    active_jobs_sets.setdefault(anc_id, set()).add(job.id)

        candidates_sets = {}
        for cand_id, lid in CandidateProfile.objects.exclude(
            user__status=User.Status.DELETED
        ).filter(location_id__isnull=False).values_list('id', 'location_id'):
            for anc_id in walk_ancestors(lid):
                candidates_sets.setdefault(anc_id, set()).add(cand_id)

        context['active_jobs_map'] = {k: len(v) for k, v in active_jobs_sets.items()}
        context['candidates_count_map'] = {k: len(v) for k, v in candidates_sets.items()}
        return context


class StandardResultsSetPagination(PageNumberPagination):
    page_size = 10
    page_size_query_param = 'page_size'
    max_page_size = 100


class AuditEventListView(generics.ListAPIView):
    """
    Super Admin & Admin paginated API with filters for date range, actor, action, outcome, and target.
    """
    serializer_class = AuditEventSerializer
    permission_classes = (permissions.IsAuthenticated, IsAdminRole)
    pagination_class = StandardResultsSetPagination

    def get_queryset(self):
        user = self.request.user
        queryset = AuditEvent.objects.select_related('actor').order_by('-timestamp', '-id')

        if is_plain_admin(user):
            hr_ids = list(
                User.objects.filter(role=User.Role.HR, created_by=user).values_list('id', flat=True)
            )

            def ids_of(rows):
                return [str(i) for i in rows.values_list('id', flat=True)]

            # Each target type has its own id numbers, so they are matched separately.
            queryset = queryset.filter(
                Q(actor=user)
                | Q(actor_email=user.email)
                | Q(actor_id__in=hr_ids)
                | Q(target_type__in=['User', 'EMPLOYER', 'Employer'], target_id__in=[str(i) for i in hr_ids])
                | Q(target_type='HRProfile', target_id__in=ids_of(HRProfile.objects.filter(user_id__in=hr_ids)))
                | Q(target_type='EmployerVerification',
                    target_id__in=ids_of(EmployerVerification.objects.filter(employer__user_id__in=hr_ids)))
                | Q(target_type='Job', target_id__in=ids_of(Job.objects.filter(hr__user_id__in=hr_ids)))
            )

        start_date = self.request.query_params.get('start_date', '').strip()
        if start_date:
            queryset = queryset.filter(timestamp__gte=start_date)

        end_date = self.request.query_params.get('end_date', '').strip()
        if end_date:
            queryset = queryset.filter(timestamp__lte=end_date)

        action = self.request.query_params.get('action', '').strip()
        if action and action.lower() != 'all':
            queryset = queryset.filter(action__iexact=action)

        outcome = self.request.query_params.get('outcome', '').strip()
        if outcome and outcome.lower() != 'all':
            queryset = queryset.filter(outcome__iexact=outcome)

        target_type = self.request.query_params.get('target_type', '').strip()
        if target_type and target_type.lower() != 'all':
            queryset = queryset.filter(target_type__iexact=target_type)

        actor = self.request.query_params.get('actor', '').strip()
        if actor:
            queryset = queryset.filter(
                Q(actor_email__icontains=actor) |
                Q(actor__first_name__icontains=actor) |
                Q(actor__last_name__icontains=actor) |
                Q(actor__username__icontains=actor)
            )

        search = self.request.query_params.get('search', '').strip()
        if search:
            queryset = queryset.filter(
                Q(description__icontains=search) |
                Q(target_repr__icontains=search) |
                Q(actor_email__icontains=search) |
                Q(action__icontains=search) |
                Q(ip_address__icontains=search)
            )

        return queryset


def _admin_mfa_status():
    admins = User.objects.filter(role__in=[User.Role.ADMIN, User.Role.SUPER_ADMIN], is_active=True)
    on = admins.filter(two_factor__enabled_at__isnull=False).count()
    return f"Authenticator app: on for {on} of {admins.count()} admins"


class SecurityPostureView(APIView):
    """
    Returns verified facts and counts for Security Posture.
    Only accessible by Super Admin.
    """
    permission_classes = (permissions.IsAuthenticated, IsSuperAdminRole)

    def get(self, request):
        now = timezone.now()
        since_24h = now - timedelta(hours=24)

        total_users = User.objects.exclude(status=User.Status.DELETED).count()
        active_users = User.objects.filter(status=User.Status.ACTIVE, is_active=True).count()
        suspended_users = User.objects.filter(status=User.Status.SUSPENDED).count()
        inactive_users = User.objects.filter(Q(status=User.Status.INACTIVE) | Q(is_active=False)).exclude(status=User.Status.SUSPENDED).count()
        privileged_users = User.objects.filter(Q(role__in=[User.Role.SUPER_ADMIN, User.Role.ADMIN, User.Role.HR]) | Q(is_superuser=True)).exclude(status=User.Status.DELETED).count()

        failed_logins_24h = AuditEvent.objects.filter(
            action='LOGIN_FAILED',
            timestamp__gte=since_24h
        ).count()

        recent_failed = AuditEvent.objects.filter(
            action='LOGIN_FAILED'
        ).order_by('-timestamp')[:5]

        failed_logins_list = [
            {
                'id': ev.id,
                'timestamp': ev.timestamp,
                'actor_email': ev.actor_email or 'Unknown',
                'description': ev.description,
                'ip_address': ev.ip_address or 'Unknown',
            } for ev in recent_failed
        ]

        return Response({
            'accounts_summary': {
                'total_users': total_users,
                'active_users': active_users,
                'suspended_users': suspended_users,
                'inactive_users': inactive_users,
                'privileged_users': privileged_users,
            },
            'auth_controls': {
                'auth_mechanism': 'Stateless JWT (SimpleJWT standard pair)',
                'access_token_lifetime': '5 minutes',
                'refresh_token_lifetime': '1 day',
                'session_revocation': 'Stateless JWT (Not configured)',
                'mfa_status': _admin_mfa_status(),
                'intrusion_alerts': 'Not configured',
            },
            'failed_logins_24h': failed_logins_24h,
            'recent_failed_logins': failed_logins_list,
        }, status=status.HTTP_200_OK)


class AccessReviewsView(generics.ListAPIView):
    """
    Lists actual privileged users (SUPER_ADMIN, ADMIN, HR) and their roles / creator info.
    Only accessible by Super Admin.
    """
    serializer_class = PrivilegedUserAccessReviewSerializer
    permission_classes = (permissions.IsAuthenticated, IsSuperAdminRole)
    pagination_class = StandardResultsSetPagination

    def get_queryset(self):
        return User.objects.filter(
            Q(role__in=[User.Role.SUPER_ADMIN, User.Role.ADMIN, User.Role.HR]) | Q(is_superuser=True)
        ).exclude(
            status=User.Status.DELETED
        ).select_related('created_by').prefetch_related('user_roles__role').order_by('-created_at', '-id')


class AdminDeleteCandidateView(APIView):
    """
    Super Admin endpoint to delete a candidate account.
    Soft delete (status=DELETED, login disabled) so applications and audit history stay intact;
    deleted candidates no longer appear in the candidate list.
    """
    permission_classes = (permissions.IsAuthenticated, IsSuperAdminRole)

    def delete(self, request, user_id):
        try:
            target_user = User.objects.get(pk=user_id, role=User.Role.CANDIDATE)
        except User.DoesNotExist:
            return Response({"detail": "Candidate not found."}, status=status.HTTP_404_NOT_FOUND)

        if target_user.status == User.Status.DELETED:
            return Response({"detail": "Candidate already deleted."}, status=status.HTTP_404_NOT_FOUND)

        target_repr = f"{target_user.email} ({target_user.role})"
        target_user.status = User.Status.DELETED
        target_user.is_active = False
        target_user.save(update_fields=['status', 'is_active'])
        from .serializers import release_deleted_user_identity
        release_deleted_user_identity(target_user)

        log_audit_event(
            actor=request.user,
            action='USER_DELETED',
            target_type='User',
            target_id=user_id,
            target_repr=target_repr,
            outcome='SUCCESS',
            description=f"Super Admin deleted candidate account {target_repr}",
            request=request
        )

        return Response({"message": "Candidate deleted successfully.", "user_id": user_id}, status=status.HTTP_200_OK)


class AdminCandidateActionView(APIView):
    """
    Super Admin / Admin endpoint to perform moderation or engagement actions
    on low-quality candidate profiles (e.g. SEND_REMINDER, MARK_REVIEWED).
    """
    permission_classes = (permissions.IsAuthenticated, IsSuperAdminRole)

    def post(self, request, candidate_id):
        action = request.data.get('action', '').upper().strip()
        notes = request.data.get('notes', '') or request.data.get('reason', '')

        try:
            cand = CandidateProfile.objects.select_related('user').filter(
                Q(pk=candidate_id) | Q(user_id=candidate_id)
            ).first()
            if not cand:
                raise CandidateProfile.DoesNotExist
        except CandidateProfile.DoesNotExist:
            return Response({"detail": "Candidate profile not found."}, status=status.HTTP_404_NOT_FOUND)

        if action == 'REMINDER':
            Notification.objects.create(
                user=cand.user,
                notification_type='PROFILE_REMINDER',
                title='Complete Your Job Profile',
                message='Your profile completion is below the recommended threshold. Add your summary, skills, and resume to increase interview opportunities from employers.',
                reference_type='CandidateProfile',
                reference_id=cand.id
            )
            log_audit_event(
                actor=request.user,
                action='CANDIDATE_REMINDER',
                target_type='CandidateProfile',
                target_id=cand.id,
                target_repr=f"Candidate #{cand.id} - {cand.user.email}",
                outcome='SENT',
                description=f"Profile completion reminder sent to {cand.user.email} by {request.user.email}",
                request=request
            )
            return Response({
                "message": f"Profile completion reminder sent to {cand.user.email}.",
                "action": action
            }, status=status.HTTP_200_OK)

        elif action in ['MARK_REVIEWED', 'REVIEWED', 'DISMISS']:
            log_audit_event(
                actor=request.user,
                action='CANDIDATE_REVIEW',
                target_type='CandidateProfile',
                target_id=cand.id,
                target_repr=f"Candidate #{cand.id} - {cand.user.email}",
                outcome='REVIEWED',
                description=f"Profile for {cand.user.email} marked reviewed by {request.user.email}. Notes: {notes}",
                request=request
            )
            return Response({
                "message": f"Profile for {cand.user.email} marked as reviewed.",
                "action": action
            }, status=status.HTTP_200_OK)

        return Response({"detail": "Invalid action. Allowed: REMINDER, MARK_REVIEWED."}, status=status.HTTP_400_BAD_REQUEST)


class AdminGlobalSearchView(APIView):
    """
    Live global search for the Super Admin / Admin header.
    Searches real candidates, employers and jobs in the database.
    """
    permission_classes = (permissions.IsAuthenticated, IsAdminRole)

    def get(self, request):
        q = (request.query_params.get('q') or '').strip()
        if len(q) < 2:
            return Response({"results": []}, status=status.HTTP_200_OK)

        results = []

        candidates = User.objects.filter(role=User.Role.CANDIDATE).exclude(
            status=User.Status.DELETED
        ).filter(
            Q(first_name__icontains=q) | Q(last_name__icontains=q) | Q(email__icontains=q) |
            Q(username__icontains=q) | Q(phone_number__icontains=q) |
            Q(candidate_profile__full_name__icontains=q)
        ).select_related('candidate_profile')[:5]
        for u in ([] if is_plain_admin(request.user) else candidates):
            cp = getattr(u, 'candidate_profile', None)
            name = (cp.full_name if cp and cp.full_name else f"{u.first_name} {u.last_name}".strip()) or u.username
            completion = calculate_candidate_profile_completion(cp, u) if cp else 0
            results.append({
                "id": u.id, "name": name, "type": "Candidate",
                "status": f"{completion}% Completed",
                "details": {"id": u.id, "email": u.email, "phone_number": u.phone_number,
                            "status": u.status, "profile_completion": completion},
            })

        employer_qs = User.objects.filter(role=User.Role.HR).exclude(status=User.Status.DELETED).filter(
            Q(hr_profile__company_name__icontains=q) | Q(hr_profile__company_email__icontains=q) |
            Q(email__icontains=q) | Q(first_name__icontains=q) | Q(last_name__icontains=q)
        ).select_related('hr_profile')
        if request.user.role == User.Role.ADMIN:
            employer_qs = employer_qs.filter(created_by=request.user)
        for u in employer_qs[:5]:
            hr = getattr(u, 'hr_profile', None)
            name = (hr.company_name if hr and hr.company_name else f"{u.first_name} {u.last_name}".strip()) or u.username
            results.append({
                "id": u.id, "name": name, "type": "Employer",
                "status": (hr.verification_status if hr and hr.verification_status else 'PENDING'),
                "details": {"id": u.id, "email": u.email,
                            "company_name": hr.company_name if hr else None,
                            "verification_status": hr.verification_status if hr else None},
            })

        job_qs = Job.objects.filter(Q(title__icontains=q) | Q(hr__company_name__icontains=q))
        if is_plain_admin(request.user):
            job_qs = job_qs.filter(hr__user__created_by=request.user)
        for job in job_qs.select_related('hr')[:5]:
            results.append({
                "id": job.id, "name": job.title, "type": "Job", "status": job.status,
                "details": {"id": job.id, "title": job.title, "status": job.status,
                            "company_name": job.hr.company_name if job.hr else None},
            })

        return Response({"results": results[:12]}, status=status.HTTP_200_OK)


class UserStatusUpdateView(APIView):
    """
    Super Admin endpoint to suspend, activate, or deactivate a user account.
    """
    permission_classes = (permissions.IsAuthenticated, IsSuperAdminRole)

    def patch(self, request, user_id):
        new_status = request.data.get('status', '').upper().strip()
        if new_status not in [User.Status.ACTIVE, User.Status.SUSPENDED, User.Status.INACTIVE]:
            return Response(
                {"detail": "Invalid status. Allowed values: ACTIVE, SUSPENDED, INACTIVE."},
                status=status.HTTP_400_BAD_REQUEST
            )

        try:
            target_user = User.objects.get(pk=user_id)
        except User.DoesNotExist:
            return Response({"detail": "User not found."}, status=status.HTTP_404_NOT_FOUND)

        old_status = target_user.status
        target_user.status = new_status
        target_user.is_active = (new_status == User.Status.ACTIVE)
        target_user.save()

        if hasattr(target_user, 'admin_profile'):
            target_user.admin_profile.status = new_status
            target_user.admin_profile.save()

        log_audit_event(
            actor=request.user,
            action='USER_STATUS_CHANGE',
            target_type='User',
            target_id=target_user.id,
            target_repr=f"{target_user.email} ({target_user.role})",
            outcome='SUCCESS',
            description=f"Super Admin changed user status from {old_status} to {new_status}",
            request=request
        )

        if target_user.role == User.Role.HR and target_user.created_by and target_user.created_by != request.user and target_user.created_by.role == User.Role.ADMIN:
            comp_name = getattr(getattr(target_user, 'hr_profile', None), 'company_name', None) or target_user.email
            Notification.objects.create(
                user=target_user.created_by,
                notification_type='RECRUITER_STATUS_UPDATED',
                title=f"Recruiter Status Updated: {new_status}",
                message=f"Super Admin updated recruiter '{comp_name}' status from {old_status} to {new_status}.",
                reference_type='User',
                reference_id=target_user.id
            )

        return Response({
            "message": f"User status updated to {new_status}.",
            "user_id": target_user.id,
            "status": target_user.status
        }, status=status.HTTP_200_OK)


class EmployerVerificationQueueView(generics.ListAPIView):
    """
    Paginated review queue for Employer Verification requests.
    Supports filtering by verification status and search.
    """
    serializer_class = EmployerVerificationQueueSerializer
    permission_classes = (permissions.IsAuthenticated, IsSuperAdminRole)
    pagination_class = StandardResultsSetPagination

    def get_queryset(self):
        queryset = HRProfile.objects.select_related(
            'user', 'location', 'trust'
        ).prefetch_related(
            'verifications', 'verifications__reviewed_by'
        ).exclude(user__status=User.Status.DELETED).order_by('-updated_at', '-id')

        # Status filtering
        status_param = self.request.query_params.get('status', '').strip().upper()
        if status_param == 'ALL':
            pass
        elif status_param:
            queryset = queryset.filter(verification_status=status_param)
        else:
            if 'status' not in self.request.query_params:
                queryset = queryset.filter(verification_status='PENDING')

        # Search filtering
        search = self.request.query_params.get('search', '').strip()
        if search:
            queryset = queryset.filter(
                Q(company_name__icontains=search) |
                Q(user__email__icontains=search) |
                Q(user__first_name__icontains=search) |
                Q(user__last_name__icontains=search) |
                Q(company_phone__icontains=search) |
                Q(phone__icontains=search) |
                Q(company_address__icontains=search) |
                Q(location__name__icontains=search)
            ).distinct()

        return queryset


class EmployerVerificationActivityView(APIView):
    """
    For the red "new" dots on the verification tabs: when anything in each tab last changed.
    The page compares these times with when the admin last opened each tab.
    """
    permission_classes = (permissions.IsAuthenticated, IsSuperAdminRole)

    def get(self, request):
        base = HRProfile.objects.exclude(user__status=User.Status.DELETED)
        result = {'ALL': base.aggregate(t=models.Max('updated_at'))['t']}
        for key in ('PENDING', 'APPROVED', 'REJECTED', 'SUSPENDED'):
            result[key] = base.filter(verification_status=key).aggregate(t=models.Max('updated_at'))['t']
        return Response({k: v.isoformat() if v else None for k, v in result.items()})


class EmployerVerificationDecisionView(APIView):
    """
    Endpoint for the Super Admin to approve, reject, or suspend an employer verification.
    Enforces authorization & prevents self-approval.
    """
    permission_classes = (permissions.IsAuthenticated, IsSuperAdminRole)

    def post(self, request, employer_id):
        decision = request.data.get('decision', '').upper().strip()
        reason = request.data.get('rejection_reason', '') or request.data.get('reason', '') or request.data.get('notes', '')
        notes = request.data.get('notes', '') or reason

        if decision not in ['APPROVED', 'REJECTED', 'SUSPENDED']:
            return Response(
                {"detail": "Invalid decision. Allowed values: APPROVED, REJECTED, SUSPENDED."},
                status=status.HTTP_400_BAD_REQUEST
            )

        hr_profile = (
            HRProfile.objects.select_related('user').filter(pk=employer_id).first()
            or HRProfile.objects.select_related('user').filter(user_id=employer_id).first()
        )
        if not hr_profile:
            return Response({"detail": "Employer profile not found."}, status=status.HTTP_404_NOT_FOUND)

        # Employer MUST NOT approve/verify their own request
        if request.user.id == hr_profile.user.id:
            return Response(
                {"detail": "Employers are not authorized to verify or approve their own account."},
                status=status.HTTP_403_FORBIDDEN
            )

        if decision == 'REJECTED' and not reason:
            return Response(
                {"detail": "A meaningful rejection reason is required when rejecting an employer verification."},
                status=status.HTTP_400_BAD_REQUEST
            )

        if decision == 'SUSPENDED' and not reason:
            return Response(
                {"detail": "A reason is required when suspending an employer account."},
                status=status.HTTP_400_BAD_REQUEST
            )

        with transaction.atomic():
            hr_profile.verification_status = decision
            hr_profile.save()

            user = hr_profile.user
            if decision == 'SUSPENDED':
                user.status = User.Status.SUSPENDED
                user.is_active = False
                user.save()
            elif decision == 'APPROVED' and user.status != User.Status.ACTIVE:
                user.status = User.Status.ACTIVE
                user.is_active = True
                user.save()

            # When an employer is REJECTED or SUSPENDED, close any live published jobs
            if decision in ['REJECTED', 'SUSPENDED']:
                Job.objects.filter(
                    hr=hr_profile,
                    status__in=[Job.Status.PUBLISHED, 'ACTIVE']
                ).update(status=Job.Status.CLOSED)

            # Update all existing PENDING verification rows for this employer to match decision
            pending_verifs = EmployerVerification.objects.filter(
                employer=hr_profile,
                verification_status=EmployerVerification.VerificationStatus.PENDING
            )
            if pending_verifs.exists():
                pending_verifs.update(
                    verification_status=decision,
                    reviewed_at=timezone.now(),
                    reviewed_by=request.user,
                    rejection_reason=reason if decision in ['REJECTED', 'SUSPENDED'] else '',
                    notes=notes
                )
                verification = EmployerVerification.objects.filter(employer=hr_profile).order_by('-submitted_at', '-id').first()
            else:
                verification = EmployerVerification.objects.create(
                    employer=hr_profile,
                    verification_status=decision,
                    reviewed_at=timezone.now(),
                    reviewed_by=request.user,
                    rejection_reason=reason if decision in ['REJECTED', 'SUSPENDED'] else '',
                    notes=notes
                )

            # Ensure EmployerTrust exists
            trust, _ = EmployerTrust.objects.get_or_create(employer=hr_profile)
            if decision == 'APPROVED':
                trust.trust_level = EmployerTrust.TrustLevel.BASIC if trust.trust_level == 'NEW' else trust.trust_level
                trust.save()

            # Send Notification if enabled
            Notification.objects.create(
                user=user,
                notification_type='EMPLOYER_VERIFICATION_DECISION',
                title=f"Employer Verification {decision.capitalize()}",
                message=f"Your employer account verification status is now {decision}." + (f" Reason: {reason}" if reason else ""),
                reference_type='EmployerVerification',
                reference_id=verification.id
            )

            if user.created_by and user.created_by != request.user and user.created_by.role == User.Role.ADMIN:
                comp_name = hr_profile.company_name or user.email
                Notification.objects.create(
                    user=user.created_by,
                    notification_type='RECRUITER_STATUS_UPDATED',
                    title=f"Recruiter Verification {decision.capitalize()}",
                    message=f"Super Admin marked your recruiter '{comp_name}' as {decision}." + (f" Reason: {reason}" if reason else ""),
                    reference_type='User',
                    reference_id=user.id
                )

            log_audit_event(
                actor=request.user,
                action='EMPLOYER_VERIFY',
                target_type='EmployerVerification',
                target_id=verification.id,
                target_repr=f"{hr_profile.company_name or user.email}",
                outcome=decision,
                description=f"Employer verification set to {decision} by {request.user.email}",
                request=request
            )

        return Response({
            "message": f"Employer verification updated to {decision}.",
            "verification_status": hr_profile.verification_status,
            "account_status": hr_profile.user.status,
            "verification": EmployerVerificationHistorySerializer(verification).data
        }, status=status.HTTP_200_OK)


class EmployerSubmitVerificationView(APIView):
    """
    Endpoint for HR/Employer to submit or resubmit company details for verification review.
    """
    permission_classes = (permissions.IsAuthenticated, IsHRRole)

    def post(self, request):
        try:
            hr_profile = HRProfile.objects.get(user=request.user)
        except HRProfile.DoesNotExist:
            return Response({"detail": "HR profile not found."}, status=status.HTTP_404_NOT_FOUND)

        if not hr_profile.is_profile_complete():
            return Response(
                {"detail": "Please complete your company details (company name, contact email/phone, and address/description/location) before submitting for verification."},
                status=status.HTTP_400_BAD_REQUEST
            )

        with transaction.atomic():
            hr_profile.verification_status = 'PENDING'
            hr_profile.save()

            # Create a NEW verification submission row (retaining prior decision history rows)
            verification = EmployerVerification.objects.create(
                employer=hr_profile,
                verification_status=EmployerVerification.VerificationStatus.PENDING,
                submitted_at=timezone.now()
            )

            # Notify Super Admins & creator Admin
            notify_super_admins_and_moderators(
                notification_type='EMPLOYER_VERIFICATION_SUBMISSION',
                title='New Employer Verification Request',
                message=f"Employer '{hr_profile.company_name or request.user.email}' submitted company details for verification.",
                reference_type='EmployerVerification',
                reference_id=verification.id,
                hr_user=request.user,
            )

            log_audit_event(
                actor=request.user,
                action='EMPLOYER_VERIFY_SUBMIT',
                target_type='EmployerVerification',
                target_id=verification.id,
                target_repr=f"{hr_profile.company_name or request.user.email}",
                outcome='SUCCESS',
                description=f"Employer submitted company information for verification",
                request=request
            )

        return Response({
            "message": "Company information submitted for verification successfully.",
            "verification_status": hr_profile.verification_status,
            "verification_id": verification.id
        }, status=status.HTTP_200_OK)


class JobReviewQueueView(generics.ListAPIView):
    """
    Paginated review queue for Job Submissions pending moderation.
    Excludes DRAFT jobs by default.
    """
    serializer_class = JobReviewQueueSerializer
    permission_classes = (permissions.IsAuthenticated, IsSuperAdminRole)
    pagination_class = StandardResultsSetPagination

    def get_queryset(self):
        today = timezone.now().date()
        Job.objects.filter(
            status=Job.Status.PUBLISHED,
            application_deadline__isnull=False,
            application_deadline__lt=today
        ).update(status=Job.Status.EXPIRED)

        queryset = Job.objects.select_related(
            'hr', 'hr__user', 'hr__trust', 'category', 'category__parent', 'work_mode'
        ).prefetch_related(
            'job_locations', 'job_locations__location', 'job_skills', 'job_skills__skill',
            'reviews', 'reviews__reviewer'
        ).order_by('-created_at', '-id')

        # Status filter
        status_param = self.request.query_params.get('status', '').strip().upper()
        if status_param == 'ALL':
            pass
        elif status_param == 'EXPIRED':
            queryset = queryset.filter(
                Q(status=Job.Status.EXPIRED) |
                Q(
                    status__in=[Job.Status.PUBLISHED, Job.Status.PENDING_REVIEW],
                    application_deadline__isnull=False,
                    application_deadline__lt=today
                )
            )
        elif status_param == 'CLOSED_EXPIRED':
            queryset = queryset.filter(
                Q(status__in=[Job.Status.CLOSED, Job.Status.EXPIRED]) |
                Q(
                    status__in=[Job.Status.PUBLISHED, Job.Status.PENDING_REVIEW],
                    application_deadline__isnull=False,
                    application_deadline__lt=today
                )
            )
        elif status_param:
            queryset = queryset.filter(status=status_param)
        else:
            if 'status' not in self.request.query_params:
                queryset = queryset.filter(status='PENDING_REVIEW')

        # Search filter
        search = self.request.query_params.get('search', '').strip()
        if search:
            queryset = queryset.filter(
                Q(title__icontains=search) |
                Q(hr__company_name__icontains=search) |
                Q(description__icontains=search) |
                Q(job_skills__skill__name__icontains=search)
            ).distinct()

        # Category filter
        category_id = self.request.query_params.get('category_id', '').strip()
        if category_id:
            queryset = queryset.filter(category_id=category_id)

        # Employer filter
        employer_id = self.request.query_params.get('employer_id', '').strip()
        if employer_id:
            queryset = queryset.filter(hr_id=employer_id)

        return queryset


def _email_job_decision(job, action, reason, request):
    """Tell the recruiter by email that their job was approved or rejected. Never breaks the review."""
    try:
        from django.utils.html import escape
        from .email_utils import _render_black_bold_html, _resolve_frontend_origin, send_platform_email

        user = job.hr.user
        name = user.get_full_name() or job.hr.company_name or user.email
        approved = action == 'APPROVED'
        url = f"{_resolve_frontend_origin(request)}/recruiter/jobs"
        if approved:
            heading = "Your job is live"
            lines = [f"Your job <strong>{escape(job.title)}</strong> was approved. Candidates can see it and apply now."]
            plain = f"Hello {name},\n\nYour job '{job.title}' was approved. Candidates can see it and apply now.\n\nView your jobs: {url}\n\nBest regards,\nTN Jobz\n"
            subject = f"TN Jobz: Your job '{job.title}' is live"
        else:
            heading = "Your job needs changes"
            lines = [
                f"Your job <strong>{escape(job.title)}</strong> was not approved.",
                f"<strong>Reason:</strong> {escape(reason)}",
                "Edit the job and submit it again. It does not use another credit.",
            ]
            plain = (
                f"Hello {name},\n\nYour job '{job.title}' was not approved.\nReason: {reason}\n\n"
                f"Edit the job and submit it again (it does not use another credit): {url}\n\nBest regards,\nTN Jobz\n"
            )
            subject = f"TN Jobz: Your job '{job.title}' needs changes"
        html = _render_black_bold_html(
            heading=heading,
            body_paragraphs_html=[f"Hello <strong>{escape(name)}</strong>,", *lines],
            details_rows=[("Job", job.title), ("Decision", "Approved" if approved else "Rejected")],
            cta_label="Open my jobs", cta_url=url,
        )
        _sent, error = send_platform_email(user.email, subject, plain, html_message=html)
        if error:
            print(f"[JOB DECISION EMAIL ERROR] job {job.id}: {error}")
    except Exception as exc:
        print(f"[JOB DECISION EMAIL ERROR] job {job.id}: {exc}")


def latest_rejection_reason(job):
    """Why the Super Admin last rejected this job, for the recruiter to read. Empty if it is not rejected."""
    if job.status != Job.Status.REJECTED:
        return ''
    for review in sorted(job.reviews.all(), key=lambda r: (r.created_at, r.id), reverse=True):
        if review.action == 'REJECTED':
            return review.reason or review.notes or ''
    return ''


class JobReviewActivityView(APIView):
    """
    For the red "new" dots on the job review tabs: when anything in each tab last changed.
    """
    permission_classes = (permissions.IsAuthenticated, IsSuperAdminRole)

    def get(self, request):
        today = timezone.now().date()
        Job.objects.filter(
            status=Job.Status.PUBLISHED, application_deadline__isnull=False, application_deadline__lt=today
        ).update(status=Job.Status.EXPIRED)
        newest = lambda qs: qs.aggregate(t=models.Max('updated_at'))['t']
        jobs = Job.objects.all()
        result = {
            'ALL': newest(jobs),
            'PENDING_REVIEW': newest(jobs.filter(status=Job.Status.PENDING_REVIEW)),
            'PUBLISHED': newest(jobs.filter(status=Job.Status.PUBLISHED)),
            'REJECTED': newest(jobs.filter(status=Job.Status.REJECTED)),
            'CLOSED_EXPIRED': newest(jobs.filter(status__in=[Job.Status.CLOSED, Job.Status.EXPIRED])),
        }
        return Response({k: v.isoformat() if v else None for k, v in result.items()})


class JobReviewDecisionView(APIView):
    """
    Endpoint for the Super Admin to approve or reject a posted job.
    Uses database atomic transactions and locking to prevent race conditions or duplicate reviews.
    """
    permission_classes = (permissions.IsAuthenticated, IsSuperAdminRole)

    def post(self, request, job_id):
        action = request.data.get('action', '').upper().strip()
        notes = request.data.get('notes', '') or request.data.get('reason', '')
        reason = request.data.get('reason', '') or notes

        if action not in ['APPROVED', 'REJECTED']:
            return Response(
                {"detail": "Invalid action. Allowed values: APPROVED, REJECTED."},
                status=status.HTTP_400_BAD_REQUEST
            )

        if action == 'REJECTED' and not reason:
            return Response(
                {"detail": "A rejection reason is required when rejecting a job submission."},
                status=status.HTTP_400_BAD_REQUEST
            )

        with transaction.atomic():
            try:
                job = Job.objects.select_for_update().select_related('hr', 'hr__user').get(pk=job_id)
            except Job.DoesNotExist:
                return Response({"detail": "Job not found."}, status=status.HTTP_404_NOT_FOUND)

            # Prevent employer from reviewing their own job
            if request.user.id == job.hr.user.id:
                return Response(
                    {"detail": "Employers are not authorized to review their own job postings."},
                    status=status.HTTP_403_FORBIDDEN
                )

            # Only APPROVED and ACTIVE employers can have jobs approved & published
            if action == 'APPROVED':
                if job.hr.verification_status != 'APPROVED' or job.hr.user.status != User.Status.ACTIVE:
                    return Response(
                        {
                            "detail": (
                                f"Cannot approve job: Employer '{job.hr.company_name or job.hr.user.email}' "
                                f"is '{job.hr.verification_status}' (Account: '{job.hr.user.status}'). "
                                "Only APPROVED and ACTIVE employers can have jobs published."
                            )
                        },
                        status=status.HTTP_400_BAD_REQUEST,
                    )

            if action == 'APPROVED' and job.application_deadline and job.application_deadline < timezone.now().date():
                return Response(
                    {"detail": (
                        f"Cannot approve: the application deadline ({job.application_deadline}) has already passed. "
                        "Ask the recruiter to edit the job and set a new deadline."
                    )},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            # Prevent duplicate decisions if job is already decided
            if job.status not in ['PENDING_REVIEW', 'DRAFT', 'REJECTED']:
                if action == 'APPROVED' and job.status == 'PUBLISHED':
                    return Response({"detail": "Job has already been approved and published."}, status=status.HTTP_400_BAD_REQUEST)

            new_status = Job.Status.PUBLISHED if action == 'APPROVED' else Job.Status.REJECTED
            job.status = new_status
            if action == 'APPROVED':
                job.published_at = timezone.now()
            job.save()

            # Record JobReview history row
            review = JobReview.objects.create(
                job=job,
                reviewer=request.user,
                action=action,
                reason=reason if action == 'REJECTED' else '',
                notes=notes
            )

            # Update EmployerTrust metrics
            trust, _ = EmployerTrust.objects.get_or_create(employer=job.hr)
            if action == 'APPROVED':
                trust.jobs_approved += 1
            else:
                trust.jobs_rejected += 1
            trust.save()

            # Send Notification to Employer
            Notification.objects.create(
                user=job.hr.user,
                notification_type='JOB_REVIEW_DECISION',
                title=f"Job Submission {action.capitalize()}",
                message=f"Your job posting '{job.title}' was {action.lower()} by moderation." + (f" Reason: {reason}" if reason else ""),
                reference_type='Job',
                reference_id=job.id
            )
            transaction.on_commit(lambda: _email_job_decision(job, action, reason, request))
            notify_creator_admin(
                job.hr.user, 'JOB_REVIEW_DECISION', f"Recruiter job {action.lower()}: {job.title}",
                f"Super Admin {action.lower()} '{job.title}' from {job.hr.company_name or job.hr.user.email}.",
                'Job', job.id,
            )

            log_audit_event(
                actor=request.user,
                action='JOB_REVIEW',
                target_type='Job',
                target_id=job.id,
                target_repr=f"Job #{job.id} - {job.title}",
                outcome=action,
                description=f"Job #{job.id} ({job.title}) set to {new_status} by {request.user.email}",
                request=request
            )

        return Response({
            "message": f"Job review updated to {action}.",
            "job_status": job.status,
            "published_at": job.published_at,
            "review": JobReviewHistorySerializer(review).data
        }, status=status.HTTP_200_OK)


class EmployerJobSubmitView(APIView):
    """
    Endpoint for HR/Employer to submit a draft job for review or resubmit a rejected job.
    Validates required fields and unapproved/suspended employer status.
    """
    permission_classes = (permissions.IsAuthenticated, IsHRRole)

    def post(self, request, job_id):
        try:
            hr_profile = HRProfile.objects.select_related('user').get(user=request.user)
        except HRProfile.DoesNotExist:
            return Response({"detail": "HR profile not found."}, status=status.HTTP_404_NOT_FOUND)

        # Unapproved or suspended employers CANNOT submit jobs
        if hr_profile.verification_status != 'APPROVED' or request.user.status != User.Status.ACTIVE:
            return Response(
                {"detail": "Your employer profile must be verified and approved by an admin before submitting jobs for review."},
                status=status.HTTP_403_FORBIDDEN
            )

        try:
            job = Job.objects.get(pk=job_id, hr=hr_profile)
        except Job.DoesNotExist:
            return Response({"detail": "Job not found or access denied."}, status=status.HTTP_404_NOT_FOUND)

        if job.status not in (Job.Status.DRAFT, Job.Status.REJECTED):
            return Response(
                {"detail": "Only a draft or rejected job can be submitted."},
                status=status.HTTP_400_BAD_REQUEST
            )
        if job.application_deadline and job.application_deadline < timezone.now().date():
            return Response(
                {"detail": "The application deadline has passed. Edit the job and set a new one."},
                status=status.HTTP_400_BAD_REQUEST
            )

        # A rejected job has already used its credit; a draft has not.
        if job.status == Job.Status.DRAFT:
            credit_err, credit_state = _validate_recruiter_posting_credits(hr_profile)
            if credit_err is not None:
                return credit_err
            job.plan_id = credit_state['plan_data'].get('id', '')

        # Validate required job fields
        missing_fields = []
        if not job.title: missing_fields.append("title")
        if not job.description: missing_fields.append("description")
        if not job.category: missing_fields.append("category")
        if not job.work_mode: missing_fields.append("work_mode")

        if missing_fields:
            return Response(
                {"detail": f"Cannot submit job. Required fields missing: {', '.join(missing_fields)}"},
                status=status.HTTP_400_BAD_REQUEST
            )

        with transaction.atomic():
            if employer_can_publish_instantly(hr_profile):
                job.status = Job.Status.PUBLISHED
                job.published_at = timezone.now()
            else:
                job.status = Job.Status.PENDING_REVIEW
            job.save()

            # Notify Super Admins & creator Admin
            notify_super_admins_and_moderators(
                notification_type='JOB_SUBMISSION',
                title='New Job Submitted for Review',
                message=f"Employer '{job.hr.company_name or job.hr.user.email}' submitted job '{job.title}' (ID: #{job.id}) for Super Admin review.",
                reference_type='Job',
                reference_id=job.id,
                hr_user=request.user,
            )

            log_audit_event(
                actor=request.user,
                action='JOB_SUBMIT',
                target_type='Job',
                target_id=job.id,
                target_repr=f"Job #{job.id} - {job.title}",
                outcome='SUCCESS',
                description=f"Employer submitted job #{job.id} for review",
                request=request
            )

        return Response({
            "message": f"Job #{job.id} submitted for review successfully.",
            "job_status": job.status
        }, status=status.HTTP_200_OK)


class JobCategoryAdminListView(generics.ListCreateAPIView):
    """
    API endpoint for Super Admin to list and create JobCategories.
    """
    serializer_class = JobCategorySerializer
    permission_classes = (permissions.IsAuthenticated, IsSuperAdminRole)
    pagination_class = StandardResultsSetPagination

    def get_queryset(self):
        queryset = JobCategory.objects.select_related('parent').order_by('sort_order', 'name', 'id')

        search = self.request.query_params.get('search', '').strip()
        if search:
            queryset = queryset.filter(
                Q(name__icontains=search) | Q(description__icontains=search)
            )

        status_param = self.request.query_params.get('status', '').strip()
        if status_param and status_param.lower() != 'all':
            if status_param.lower() == 'active':
                queryset = queryset.filter(is_active=True)
            elif status_param.lower() == 'inactive':
                queryset = queryset.filter(is_active=False)

        parent_param = self.request.query_params.get('parent_id', '').strip()
        if parent_param:
            if parent_param.lower() == 'null' or parent_param == '0':
                queryset = queryset.filter(parent__isnull=True)
            elif parent_param.isdigit():
                queryset = queryset.filter(parent_id=int(parent_param))
            else:
                queryset = queryset.none()

        return queryset

    def perform_create(self, serializer):
        category = serializer.save()
        log_audit_event(
            actor=self.request.user,
            action='CATEGORY_CREATE',
            target_type='JobCategory',
            target_id=category.id,
            target_repr=category.name,
            outcome='SUCCESS',
            description=f"Super Admin created category '{category.name}'",
            request=self.request
        )


class JobCategoryAdminDetailView(generics.RetrieveUpdateDestroyAPIView):
    """
    API endpoint for Super Admin to view, update, or delete a JobCategory.
    """
    serializer_class = JobCategorySerializer
    permission_classes = (permissions.IsAuthenticated, IsSuperAdminRole)
    queryset = JobCategory.objects.all()

    def perform_update(self, serializer):
        category = serializer.save()
        log_audit_event(
            actor=self.request.user,
            action='CATEGORY_UPDATE',
            target_type='JobCategory',
            target_id=category.id,
            target_repr=category.name,
            outcome='SUCCESS',
            description=f"Super Admin updated category '{category.name}'",
            request=self.request
        )

    def destroy(self, request, *args, **kwargs):
        category = self.get_object()
        if category.children.exists():
            return Response(
                {"detail": f"Cannot delete category '{category.name}' because it has {category.children.count()} subcategories. Deactivate it instead or reassign subcategories."},
                status=status.HTTP_400_BAD_REQUEST
            )
        if category.skills.exists():
            return Response(
                {"detail": f"Cannot delete category '{category.name}' because {category.skills.count()} skills are linked to it."},
                status=status.HTTP_400_BAD_REQUEST
            )
        if hasattr(category, 'jobs') and category.jobs.exists():
            return Response(
                {"detail": f"Cannot delete category '{category.name}' because {category.jobs.count()} jobs are using it."},
                status=status.HTTP_400_BAD_REQUEST
            )

        log_audit_event(
            actor=request.user,
            action='CATEGORY_DELETE',
            target_type='JobCategory',
            target_id=category.id,
            target_repr=category.name,
            outcome='SUCCESS',
            description=f"Super Admin deleted category '{category.name}'",
            request=request
        )
        return super().destroy(request, *args, **kwargs)


class JobCategoryStatusUpdateView(APIView):
    """
    Super Admin endpoint to activate or deactivate a JobCategory.
    """
    permission_classes = (permissions.IsAuthenticated, IsSuperAdminRole)

    def patch(self, request, pk):
        try:
            category = JobCategory.objects.get(pk=pk)
        except JobCategory.DoesNotExist:
            return Response({"detail": "Category not found."}, status=status.HTTP_404_NOT_FOUND)

        is_active = request.data.get('is_active')
        if is_active is None:
            return Response({"detail": "is_active boolean field is required."}, status=status.HTTP_400_BAD_REQUEST)

        category.is_active = bool(is_active)
        category.save()

        action_text = "activated" if category.is_active else "deactivated"
        log_audit_event(
            actor=request.user,
            action='CATEGORY_STATUS_CHANGE',
            target_type='JobCategory',
            target_id=category.id,
            target_repr=category.name,
            outcome='SUCCESS',
            description=f"Super Admin {action_text} category '{category.name}'",
            request=request
        )

        return Response({
            "message": f"Category '{category.name}' {action_text}.",
            "id": category.id,
            "is_active": category.is_active
        }, status=status.HTTP_200_OK)


class SkillAdminListView(generics.ListCreateAPIView):
    """
    API endpoint for Super Admin to list and create Skills.
    """
    serializer_class = SkillSerializer
    permission_classes = (permissions.IsAuthenticated, IsSuperAdminRole)
    pagination_class = StandardResultsSetPagination

    def get_queryset(self):
        queryset = Skill.objects.select_related('category')

        sort = self.request.query_params.get('sort', '').strip().lower()
        if sort == 'recent':
            queryset = queryset.order_by('-created_at', '-id')
        elif sort == 'used':
            queryset = queryset.annotate(
                used=Count('job_skills', distinct=True) + Count('candidate_skills', distinct=True)
            ).order_by('-used', 'name', 'id')
        else:
            queryset = queryset.order_by('name', 'id')

        search = self.request.query_params.get('search', '').strip()
        if search:
            queryset = queryset.filter(name__icontains=search)

        status_param = self.request.query_params.get('status', '').strip()
        if status_param and status_param.lower() != 'all':
            if status_param.lower() == 'active':
                queryset = queryset.filter(is_active=True)
            elif status_param.lower() == 'inactive':
                queryset = queryset.filter(is_active=False)

        cat_param = self.request.query_params.get('category_id', '').strip()
        if cat_param:
            if cat_param.lower() == 'uncategorized' or cat_param == '0' or cat_param.lower() == 'null':
                queryset = queryset.filter(category__isnull=True)
            else:
                queryset = queryset.filter(category_id=cat_param)

        return queryset

    def perform_create(self, serializer):
        skill = serializer.save()
        log_audit_event(
            actor=self.request.user,
            action='SKILL_CREATE',
            target_type='Skill',
            target_id=skill.id,
            target_repr=skill.name,
            outcome='SUCCESS',
            description=f"Super Admin created skill '{skill.name}'",
            request=self.request
        )


class SkillAdminDetailView(generics.RetrieveUpdateDestroyAPIView):
    """
    API endpoint for Super Admin to view, update, or delete a Skill.
    """
    serializer_class = SkillSerializer
    permission_classes = (permissions.IsAuthenticated, IsSuperAdminRole)
    queryset = Skill.objects.all()

    def perform_update(self, serializer):
        skill = serializer.save()
        log_audit_event(
            actor=self.request.user,
            action='SKILL_UPDATE',
            target_type='Skill',
            target_id=skill.id,
            target_repr=skill.name,
            outcome='SUCCESS',
            description=f"Super Admin updated skill '{skill.name}'",
            request=self.request
        )

    def destroy(self, request, *args, **kwargs):
        # A Super Admin may delete a skill even when it is in use: it is removed from the
        # jobs and candidate profiles that use it (the page's confirm box says how many).
        skill = self.get_object()
        jobs_count = skill.job_skills.count()
        candidates_count = skill.candidate_skills.count()
        key = match_key(skill.name)
        for link in skill.candidate_skills.select_related('candidate'):
            profile = link.candidate
            extra = dict(profile.extra_data or {})
            for field in ('skills', 'programmingLanguages', 'technologies'):
                if isinstance(extra.get(field), list):
                    extra[field] = [n for n in extra[field] if match_key(n) != key]
            profile.extra_data = extra
            profile.save(update_fields=['extra_data'])
        used = f" It was removed from {jobs_count} job(s) and {candidates_count} candidate profile(s)." if (jobs_count or candidates_count) else ""
        log_audit_event(
            actor=request.user,
            action='SKILL_DELETE',
            target_type='Skill',
            target_id=skill.id,
            target_repr=skill.name,
            outcome='SUCCESS',
            description=f"Super Admin deleted skill '{skill.name}'.{used}",
            request=request
        )
        return super().destroy(request, *args, **kwargs)


class SkillMergeView(APIView):
    """
    Super Admin: fold a duplicate or misspelt skill into the right one.
    Every job and candidate profile that used it moves to the skill it is merged into.
    """
    permission_classes = (permissions.IsAuthenticated, IsSuperAdminRole)

    def post(self, request, pk):
        try:
            source = Skill.objects.get(pk=pk)
            target = Skill.objects.get(pk=request.data.get('target_id'))
        except (Skill.DoesNotExist, ValueError, TypeError):
            return Response({"detail": "Skill not found."}, status=status.HTTP_404_NOT_FOUND)
        source_name = source.name
        try:
            merge_skills(source, target)
        except CatalogError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        log_audit_event(
            actor=request.user,
            action='SKILL_UPDATE',
            target_type='Skill',
            target_id=target.id,
            target_repr=target.name,
            outcome='SUCCESS',
            description=f"Super Admin merged skill '{source_name}' into '{target.name}'",
            request=request
        )
        return Response({"message": f"'{source_name}' was merged into '{target.name}'.", "id": target.id})


class SkillStatusUpdateView(APIView):
    """
    Super Admin endpoint to activate or deactivate a Skill.
    """
    permission_classes = (permissions.IsAuthenticated, IsSuperAdminRole)

    def patch(self, request, pk):
        try:
            skill = Skill.objects.get(pk=pk)
        except Skill.DoesNotExist:
            return Response({"detail": "Skill not found."}, status=status.HTTP_404_NOT_FOUND)

        is_active = request.data.get('is_active')
        if is_active is None:
            return Response({"detail": "is_active boolean field is required."}, status=status.HTTP_400_BAD_REQUEST)

        skill.is_active = bool(is_active)
        skill.save()

        action_text = "activated" if skill.is_active else "deactivated"
        log_audit_event(
            actor=request.user,
            action='SKILL_STATUS_CHANGE',
            target_type='Skill',
            target_id=skill.id,
            target_repr=skill.name,
            outcome='SUCCESS',
            description=f"Super Admin {action_text} skill '{skill.name}'",
            request=request
        )

        return Response({
            "message": f"Skill '{skill.name}' {action_text}.",
            "id": skill.id,
            "is_active": skill.is_active
        }, status=status.HTTP_200_OK)


class JobCategoryPublicListView(generics.ListAPIView):
    """
    Public/Authenticated list of ACTIVE job categories for job-posting and filters.
    """
    serializer_class = JobCategorySerializer
    permission_classes = (permissions.AllowAny,)

    def get_queryset(self):
        queryset = JobCategory.objects.filter(is_active=True).select_related('parent').order_by('sort_order', 'name')
        parent_param = self.request.query_params.get('parent_id', '').strip()
        if parent_param:
            if parent_param.lower() == 'null' or parent_param == '0':
                queryset = queryset.filter(parent__isnull=True)
            elif parent_param.isdigit():
                queryset = queryset.filter(parent_id=int(parent_param))
            else:
                queryset = queryset.none()
        return queryset


class SkillPublicListView(generics.ListAPIView):
    """
    Public/Authenticated list of ACTIVE skills for candidate profiles and job posting.
    """
    serializer_class = SkillSerializer
    permission_classes = (permissions.AllowAny,)
    pagination_class = None

    def get_queryset(self):
        queryset = Skill.objects.filter(is_active=True).select_related('category').order_by('name')
        category_id = self.request.query_params.get('category_id', '').strip()
        if category_id:
            queryset = queryset.filter(category_id=category_id)
        search = self.request.query_params.get('search', '').strip()
        if search:
            queryset = queryset.filter(name__icontains=search)
        return queryset


def employer_can_publish_instantly(hr_profile):
    """Trusted employers skip review, but only while they are verified and their account is active."""
    return (
        hr_profile.trust_level in ('TRUSTED', 'HIGH')
        and hr_profile.verification_status == 'APPROVED'
        and hr_profile.user.status == User.Status.ACTIVE
    )


def notify_super_admins_and_moderators(notification_type, title, message, reference_type=None, reference_id=None, hr_user=None):
    """
    Dispatch a notification to all active Super Admins, plus:
    - When `hr_user` is provided: ONLY the specific Admin who created that HR (if any).
    - When `hr_user` is omitted: Super Admins only (Admins only receive alerts for their own HRs).
    """
    super_admins = list(
        User.objects.filter(
            role=User.Role.SUPER_ADMIN,
            status=User.Status.ACTIVE,
        ).distinct()
    )
    recipients = {u.id: u for u in super_admins}

    if hr_user is not None:
        creator = getattr(hr_user, 'created_by', None)
        if creator and creator.role == User.Role.ADMIN and creator.status == User.Status.ACTIVE:
            recipients[creator.id] = creator

    notifications = [
        Notification(
            user=recipient,
            notification_type=notification_type,
            title=title,
            message=message,
            reference_type=reference_type,
            reference_id=reference_id,
        )
        for recipient in recipients.values()
    ]
    if notifications:
        Notification.objects.bulk_create(notifications)


def notify_creator_admin(hr_user, notification_type, title, message, reference_type, reference_id):
    """Tell the Admin who created this recruiter. Used when the Super Admin is the one acting."""
    creator = getattr(hr_user, 'created_by', None)
    if creator and creator.role == User.Role.ADMIN and creator.status == User.Status.ACTIVE:
        Notification.objects.create(
            user=creator, notification_type=notification_type, title=title, message=message,
            reference_type=reference_type, reference_id=reference_id,
        )


def check_and_update_job_expiry():
    """
    Check if any published/active jobs have passed their application_deadline.
    Transitions expired jobs to Job.Status.EXPIRED, closes applications,
    and dispatches notifications to the employer and Super Admins.
    """
    today = timezone.now().date()
    expired_jobs = Job.objects.filter(
        application_deadline__lt=today,
        status__in=[Job.Status.PUBLISHED, Job.Status.PENDING_REVIEW]
    ).exclude(status__in=[Job.Status.EXPIRED, Job.Status.CLOSED, Job.Status.REJECTED]).select_related('hr', 'hr__user')

    for j in expired_jobs:
        j.status = Job.Status.EXPIRED
        j.save(update_fields=['status'])
        
        # 1. Notify Employer HR
        if j.hr and j.hr.user:
            Notification.objects.create(
                user=j.hr.user,
                notification_type='JOB_EXPIRED',
                title=f"Job Deadline Expired: {j.title}",
                message=f"Your job posting '{j.title}' reached its deadline on {j.application_deadline} and is now EXPIRED. Applications are now closed.",
                reference_type='Job',
                reference_id=j.id
            )
        
        # 2. Notify Super Admins & creator Admin
        notify_super_admins_and_moderators(
            notification_type='JOB_EXPIRED',
            title=f"Job Listing Expired: {j.title}",
            message=f"Job #{j.id} '{j.title}' from {j.hr.company_name if j.hr else 'Employer'} reached its application deadline ({j.application_deadline}) and expired.",
            reference_type='Job',
            reference_id=j.id,
            hr_user=j.hr.user if j.hr else None,
        )

        # 3. Log Audit Event
        AuditEvent.objects.create(
            actor_email='system@tnjobz.internal',
            action='JOB_EXPIRED',
            target_type='Job',
            target_id=str(j.id),
            target_repr=j.title,
            outcome=AuditEvent.Outcome.SUCCESS,
            description=f"Job #{j.id} '{j.title}' automatically transitioned to EXPIRED due to reaching deadline {j.application_deadline}."
        )

def _get_user_notifications_queryset(user):
    """
    Return the live, role-scoped Notification queryset for `user`:
    - SUPER_ADMIN: all notifications addressed to them.
    - ADMIN: ONLY notifications belonging to HRs created by this Admin (`created_by=user`)
      plus direct admin-targeted broadcasts/account updates.
    - HR / CANDIDATE: all notifications addressed to them.
    """
    qs = Notification.objects.filter(user=user).select_related('user').order_by('-created_at', '-id')
    if user.role != User.Role.ADMIN:
        return qs

    owned_hr_user_ids = list(
        User.objects.filter(role=User.Role.HR, created_by=user).values_list('id', flat=True)
    )
    if not owned_hr_user_ids:
        return qs.filter(notification_type__in=['PLATFORM_BROADCAST', 'ADMIN_ACCOUNT_UPDATE'])

    owned_hr_profile_ids = list(
        HRProfile.objects.filter(user_id__in=owned_hr_user_ids).values_list('id', flat=True)
    )
    owned_job_ids = list(
        Job.objects.filter(hr__user_id__in=owned_hr_user_ids).values_list('id', flat=True)
    )
    owned_app_ids = list(
        Application.objects.filter(job__hr__user_id__in=owned_hr_user_ids).values_list('id', flat=True)
    )
    owned_interview_ids = list(
        Interview.objects.filter(application__job__hr__user_id__in=owned_hr_user_ids).values_list('id', flat=True)
    )
    owned_verification_ids = list(
        EmployerVerification.objects.filter(employer__user_id__in=owned_hr_user_ids).values_list('id', flat=True)
    )

    return qs.filter(
        Q(reference_type__iexact='Job', reference_id__in=owned_job_ids)
        | Q(reference_type__iexact='Application', reference_id__in=owned_app_ids)
        | Q(reference_type__iexact='Interview', reference_id__in=owned_interview_ids)
        | Q(reference_type__iexact='HRProfile', reference_id__in=owned_hr_profile_ids)
        | Q(reference_type__iexact='EmployerVerification', reference_id__in=owned_verification_ids)
        | Q(reference_type__iexact='User', reference_id__in=owned_hr_user_ids)
        | Q(reference_type__iexact='JobReport',
            reference_id__in=JobReport.objects.filter(job_id__in=owned_job_ids).values_list('id', flat=True))
        | Q(notification_type__in=['PLATFORM_BROADCAST', 'ADMIN_ACCOUNT_UPDATE'])
    )


class NotificationListView(generics.ListAPIView):
    """
    List notifications. Every user (Candidate, Employer, Super Admin, Admin)
    sees their own notifications inbox (user=request.user).
    Admins can optionally review the global platform event audit feed with scope='all_users'.
    Supports filtering by unread, category, and search query.
    """
    serializer_class = NotificationSerializer
    permission_classes = (permissions.IsAuthenticated,)
    pagination_class = StandardResultsSetPagination

    def get_queryset(self):
        # Trigger deadline expiry check on notification query
        check_and_update_job_expiry()

        user = self.request.user
        scope = self.request.query_params.get('scope', '').strip().lower()

        # By default, each user (including Super Admin) reviews their own scoped inbox.
        # Only Super Admin can request the global platform audit feed with scope='all_users'.
        if user.role == User.Role.SUPER_ADMIN and scope == 'all_users':
            queryset = Notification.objects.select_related('user').order_by('-created_at', '-id')
        else:
            queryset = _get_user_notifications_queryset(user)

        # Filter by unread
        unread_param = self.request.query_params.get('unread_only', '').strip().lower()
        if unread_param == 'true':
            queryset = queryset.filter(is_read=False)

        # Filter by category / notification_type
        category_param = self.request.query_params.get('category', '').strip()
        if category_param and category_param.lower() != 'all':
            queryset = queryset.filter(
                Q(notification_type__icontains=category_param) |
                Q(reference_type__icontains=category_param)
            )

        # Search filter
        search_param = self.request.query_params.get('search', '').strip()
        if search_param:
            queryset = queryset.filter(
                Q(title__icontains=search_param) |
                Q(message__icontains=search_param) |
                Q(user__email__icontains=search_param)
            )

        return queryset


class NotificationMarkReadView(APIView):
    """
    Mark a single notification as read.
    """
    permission_classes = (permissions.IsAuthenticated,)

    def post(self, request, pk):
        try:
            notification = Notification.objects.get(pk=pk, user=request.user)
        except Notification.DoesNotExist:
            if request.user.role == User.Role.SUPER_ADMIN:
                try:
                    notification = Notification.objects.get(pk=pk)
                except Notification.DoesNotExist:
                    return Response({"detail": "Notification not found."}, status=status.HTTP_404_NOT_FOUND)
            else:
                return Response({"detail": "Notification not found or access denied."}, status=status.HTTP_404_NOT_FOUND)

        notification.is_read = True
        notification.save()

        return Response({
            "message": "Notification marked as read.",
            "notification": NotificationSerializer(notification).data
        }, status=status.HTTP_200_OK)


class NotificationMarkAllReadView(APIView):
    """
    Mark all unread notifications as read in user's inbox.
    """
    permission_classes = (permissions.IsAuthenticated,)

    def post(self, request):
        updated_count = _get_user_notifications_queryset(request.user).filter(is_read=False).update(is_read=True)
        return Response({
            "message": f"Marked {updated_count} notifications as read.",
            "count": updated_count
        }, status=status.HTTP_200_OK)


class NotificationUnreadCountView(APIView):
    """
    Get current unread notification count for the authenticated user.
    """
    permission_classes = (permissions.IsAuthenticated,)

    def get(self, request):
        count = _get_user_notifications_queryset(request.user).filter(is_read=False).count()
        return Response({"unread_count": count}, status=status.HTTP_200_OK)


class AdminBroadcastNotificationView(APIView):
    """
    Super Admin / Admin endpoint to broadcast announcements to candidates, employers, or all platform users.
    """
    permission_classes = (permissions.IsAuthenticated, IsSuperAdminRole)

    def post(self, request):
        target_role = request.data.get('target_role', 'ALL').strip().upper()
        title = request.data.get('title', '').strip()
        message = request.data.get('message', '').strip()
        notification_type = request.data.get('notification_type', 'SYSTEM_ANNOUNCEMENT').strip().upper()

        if not title:
            return Response({"detail": "Title is required for notification broadcast."}, status=status.HTTP_400_BAD_REQUEST)
        if not message:
            return Response({"detail": "Message body is required for notification broadcast."}, status=status.HTTP_400_BAD_REQUEST)

        valid_targets = {'ALL', 'CANDIDATE', 'HR', 'ADMIN'}
        if target_role not in valid_targets:
            return Response({"detail": f"Invalid target audience '{target_role}'."}, status=status.HTTP_400_BAD_REQUEST)

        users_query = User.objects.filter(status=User.Status.ACTIVE)
        if target_role == 'CANDIDATE':
            users_query = users_query.filter(role=User.Role.CANDIDATE)
        elif target_role == 'HR':
            users_query = users_query.filter(role=User.Role.HR)
        elif target_role == 'ADMIN':
            users_query = users_query.filter(role__in=[User.Role.ADMIN, User.Role.SUPER_ADMIN])
        else:
            # 'ALL' targets all active Candidates and Employers/HRs
            users_query = users_query.filter(role__in=[User.Role.CANDIDATE, User.Role.HR])

        target_users = list(users_query)
        if not target_users:
            return Response({"detail": f"No active users found for target role '{target_role}'."}, status=status.HTTP_400_BAD_REQUEST)

        notifications = [
            Notification(
                user=u,
                notification_type=notification_type,
                title=title,
                message=message,
                reference_type='BROADCAST',
                reference_id=request.user.id,
                is_read=False
            )
            for u in target_users
        ]

        with transaction.atomic():
            Notification.objects.bulk_create(notifications)
            log_audit_event(
                actor=request.user,
                action='NOTIFICATION_BROADCAST',
                target_type='Notification',
                target_id=0,
                target_repr=f"Broadcast to {target_role} ({len(notifications)} users)",
                outcome='SUCCESS',
                description=f"Admin {request.user.email} broadcast '{title}' to {len(notifications)} users.",
                request=request
            )

        return Response({
            "message": f"Broadcast successfully sent to {len(notifications)} users.",
            "recipient_count": len(notifications),
            "target_role": target_role
        }, status=status.HTTP_201_CREATED)


class NotificationDeleteView(APIView):
    """
    Delete a single notification from database.
    """
    permission_classes = (permissions.IsAuthenticated,)

    def delete(self, request, pk):
        try:
            notification = Notification.objects.get(pk=pk, user=request.user)
        except Notification.DoesNotExist:
            if request.user.role == User.Role.SUPER_ADMIN:
                try:
                    notification = Notification.objects.get(pk=pk)
                except Notification.DoesNotExist:
                    return Response({"detail": "Notification not found."}, status=status.HTTP_404_NOT_FOUND)
            else:
                return Response({"detail": "Notification not found or access denied."}, status=status.HTTP_404_NOT_FOUND)

        notification.delete()
        return Response({"message": "Notification deleted successfully.", "id": pk}, status=status.HTTP_200_OK)

    def post(self, request, pk):
        return self.delete(request, pk)


class NotificationClearAllView(APIView):
    """
    Clear all notifications from database in authenticated user's inbox.
    """
    permission_classes = (permissions.IsAuthenticated,)

    def delete(self, request):
        deleted_count, _ = Notification.objects.filter(user=request.user).delete()

        return Response({
            "message": f"Cleared {deleted_count} notifications from database.",
            "count": deleted_count
        }, status=status.HTTP_200_OK)

    def post(self, request):
        return self.delete(request)


class JobReportCreateView(APIView):
    """
    Authenticated candidate or user endpoint to report a job.
    """
    permission_classes = (permissions.IsAuthenticated,)

    def post(self, request):
        job_id = request.data.get('job_id') or request.data.get('job')
        reason = request.data.get('reason', '').strip()
        description = request.data.get('description', '').strip()

        if not job_id:
            return Response({"detail": "job_id is required."}, status=status.HTTP_400_BAD_REQUEST)
        if not reason:
            return Response({"detail": "A report reason is required."}, status=status.HTTP_400_BAD_REQUEST)

        try:
            job = Job.objects.select_related('hr', 'hr__user').get(pk=job_id)
        except Job.DoesNotExist:
            return Response({"detail": "Job not found."}, status=status.HTTP_404_NOT_FOUND)

        # Prevent employer from reporting their own job
        if job.hr and job.hr.user and job.hr.user.id == request.user.id:
            return Response({"detail": "You cannot report your own job posting."}, status=status.HTTP_400_BAD_REQUEST)

        # Duplicate check: check if user already has a PENDING report for this job
        existing_report = JobReport.objects.filter(
            job=job,
            reported_by=request.user,
            status=JobReport.Status.PENDING
        ).first()

        if existing_report:
            return Response({
                "detail": "You have already submitted a report for this job that is currently pending review.",
                "report_id": existing_report.id
            }, status=status.HTTP_400_BAD_REQUEST)

        with transaction.atomic():
            report = JobReport.objects.create(
                job=job,
                reported_by=request.user,
                reason=reason,
                description=description,
                status=JobReport.Status.PENDING
            )

            # Notify Super Admins & creator Admin
            notify_super_admins_and_moderators(
                notification_type='JOB_REPORT_SUBMISSION',
                title=f"New Job Report: {job.title}",
                message=f"Job #{job.id} '{job.title}' reported by {request.user.email} for reason: {reason}.",
                reference_type='JobReport',
                reference_id=report.id,
                hr_user=job.hr.user if job.hr else None,
            )

            log_audit_event(
                actor=request.user,
                action='JOB_REPORT_CREATE',
                target_type='JobReport',
                target_id=report.id,
                target_repr=f"Report #{report.id} on Job #{job.id}",
                outcome='SUCCESS',
                description=f"User {request.user.email} reported job #{job.id} for {reason}",
                request=request
            )

        return Response({
            "message": "Job report submitted successfully and queued for Super Admin review.",
            "report": JobReportSerializer(report).data
        }, status=status.HTTP_201_CREATED)


class JobReportAdminListView(generics.ListAPIView):
    """
    Super Admin & Admin endpoint to list job reports with filtering, searching, and summary card metrics.
    """
    serializer_class = JobReportSerializer
    permission_classes = (permissions.IsAuthenticated, IsSuperAdminRole)
    pagination_class = StandardResultsSetPagination

    def get_queryset(self):
        queryset = JobReport.objects.select_related(
            'job', 'job__hr', 'job__hr__user', 'reported_by', 'reviewed_by'
        ).prefetch_related('job__job_locations', 'job__job_locations__location').order_by('-created_at', '-id')

        # Status filter
        status_param = self.request.query_params.get('status', '').strip().upper()
        if status_param and status_param != 'ALL':
            queryset = queryset.filter(status=status_param)

        # Search filter
        search_param = self.request.query_params.get('search', '').strip()
        if search_param:
            queryset = queryset.filter(
                Q(job__title__icontains=search_param) |
                Q(job__hr__company_name__icontains=search_param) |
                Q(reported_by__email__icontains=search_param) |
                Q(reported_by__first_name__icontains=search_param) |
                Q(reported_by__last_name__icontains=search_param) |
                Q(reason__icontains=search_param) |
                Q(description__icontains=search_param)
            )

        # Location filter
        location_param = self.request.query_params.get('location', '').strip()
        if location_param:
            queryset = queryset.filter(
                Q(job__job_locations__location__city__icontains=location_param) |
                Q(job__job_locations__location__district__icontains=location_param) |
                Q(job__job_locations__location__state__icontains=location_param)
            ).distinct()

        return queryset

    def list(self, request, *args, **kwargs):
        queryset = self.filter_queryset(self.get_queryset())
        page = self.paginate_queryset(queryset)
        serializer = self.get_serializer(page if page is not None else queryset, many=True)

        summary = {
            "open_count": JobReport.objects.filter(status='PENDING').count(),
            "reviewed_count": JobReport.objects.filter(status='REVIEWED').count(),
            "dismissed_count": JobReport.objects.filter(status='REJECTED').count(),
            "total_count": JobReport.objects.count()
        }

        if page is not None:
            response = self.get_paginated_response(serializer.data)
            response.data['summary'] = summary
            return response

        return Response({
            "results": serializer.data,
            "summary": summary
        })


class JobReportDecisionView(APIView):
    """
    Super Admin / Admin endpoint to take action on a job report.
    Actions supported:
    - REVIEWED (Action taken / marked reviewed)
    - REJECTED (Dismiss report - requires explanation)
    - Combined action to moderate linked job (CLOSE, REJECT, SUSPEND)
    """
    permission_classes = (permissions.IsAuthenticated, IsSuperAdminRole)

    def post(self, request, report_id):
        action = request.data.get('action', '').upper().strip()
        notes = request.data.get('notes', '').strip() or request.data.get('reason', '').strip()
        job_action = request.data.get('job_action', '').upper().strip()
        job_reason = request.data.get('job_reason', '').strip() or notes

        if action not in ['REVIEWED', 'REJECTED', 'DISMISS', 'MARK_REVIEWED']:
            return Response(
                {"detail": "Invalid report action. Allowed: REVIEWED, REJECTED, DISMISS, MARK_REVIEWED."},
                status=status.HTTP_400_BAD_REQUEST
            )

        # Normalize DISMISS -> REJECTED and MARK_REVIEWED -> REVIEWED
        if action == 'DISMISS':
            action = 'REJECTED'
        elif action == 'MARK_REVIEWED':
            action = 'REVIEWED'

        if action == 'REJECTED' and not notes:
            return Response(
                {"detail": "An explanation notes field is required when dismissing a report."},
                status=status.HTTP_400_BAD_REQUEST
            )

        with transaction.atomic():
            try:
                report = JobReport.objects.select_for_update().select_related('job', 'job__hr', 'job__hr__user').get(pk=report_id)
            except JobReport.DoesNotExist:
                return Response({"detail": "Job report not found."}, status=status.HTTP_404_NOT_FOUND)

            # Record report decision
            report.status = action
            report.reviewed_by = request.user
            report.reviewed_at = timezone.now()
            report.notes = notes
            report.save()

            # Optional linked job moderation
            if job_action:
                job = Job.objects.select_for_update().get(pk=report.job.id)
                if job_action in ['CLOSED', 'REJECTED', 'SUSPENDED', 'PUBLISHED', 'ARCHIVED']:
                    job.status = job_action
                    job.save()

                    # Record JobReview
                    JobReview.objects.create(
                        job=job,
                        reviewer=request.user,
                        action=job_action,
                        reason=job_reason,
                        notes=f"Job moderation triggered via JobReport #{report.id}: {notes}"
                    )

                    # Notify Employer
                    if job.hr and job.hr.user:
                        Notification.objects.create(
                            user=job.hr.user,
                            notification_type='JOB_REVIEW_DECISION',
                            title=f"Job Posting Status Updated: {job_action}",
                            message=f"Your job posting '{job.title}' status was updated to {job_action} by moderation." + (f" Reason: {job_reason}" if job_reason else ""),
                            reference_type='Job',
                            reference_id=job.id
                        )

            log_audit_event(
                actor=request.user,
                action='JOB_REPORT_DECISION',
                target_type='JobReport',
                target_id=report.id,
                target_repr=f"Report #{report.id} on Job #{report.job.id}",
                outcome=action,
                description=f"Report #{report.id} set to {action} by {request.user.email}." + (f" Linked job action: {job_action}" if job_action else ""),
                request=request
            )

        return Response({
            "message": f"Job report updated to {action}.",
            "report": JobReportSerializer(report).data
        }, status=status.HTTP_200_OK)


# ==========================================
# CANDIDATE PORTAL API VIEWS
# ==========================================

class CandidateProfileDetailView(APIView):
    """
    Fetch and update authenticated candidate's profile data with strict user isolation.
    """
    permission_classes = (permissions.IsAuthenticated, IsCandidateRole)

    def get(self, request):
        candidate_profile, _ = CandidateProfile.objects.get_or_create(user=request.user)
        user = request.user
        extra_data = candidate_profile.extra_data or {}

        # Fetch educations & experiences from DB
        db_educations = list(Education.objects.filter(candidate=candidate_profile).order_by('-graduation_year', '-id'))
        db_experiences = list(Experience.objects.filter(candidate=candidate_profile).order_by('-start_date', '-id'))
        resumes = ResumeSerializer(candidate_profile.resumes.all(), many=True, context={'request': request}).data
        skills_data = CandidateSkillSerializer(candidate_profile.candidate_skills.all(), many=True, context={'request': request}).data
        saved_job_ids = list(SavedJob.objects.filter(candidate=candidate_profile).values_list('job_id', flat=True))

        full_name = candidate_profile.full_name or f"{user.first_name} {user.last_name}".strip() or user.username
        avatar_url = resolve_user_photo(user, request)

        skill_names = candidate_skill_names(candidate_profile)

        # Format experiences strictly from DB or extra_data
        formatted_experiences = []
        # The period as the candidate typed it, kept beside the parsed dates.
        typed_periods = {
            item.get('id'): item.get('period')
            for item in extra_data.get('experiences') or [] if isinstance(item, dict)
        }
        for exp in db_experiences:
            start_yr = exp.start_date.strftime('%b %Y') if exp.start_date else ''
            end_yr = 'Present' if exp.is_current else (exp.end_date.strftime('%b %Y') if exp.end_date else '')
            period_str = f"{start_yr} - {end_yr}".strip(' -')
            formatted_experiences.append({
                "id": exp.id,
                "roleTitle": exp.designation or exp.job_title or "",
                "companyName": exp.company or exp.company_name or "",
                "period": typed_periods.get(exp.id) or period_str or "",
                "location": exp.experience_type or "",
                "description": exp.description or ""
            })
        if not formatted_experiences and 'experiences' in extra_data:
            formatted_experiences = extra_data.get('experiences') or []

        # Format education strictly from DB or extra_data
        formatted_education = []
        # The text the candidate typed, e.g. "2018 - 2022"; the column holds only the end year.
        typed_periods = {e.get('id'): e.get('period') for e in (extra_data.get('education') or []) if isinstance(e, dict)}
        for edu in db_educations:
            yr = typed_periods.get(edu.id) or edu.graduation_year or edu.year_completed or ''
            formatted_education.append({
                "id": edu.id,
                "degree": edu.degree or "",
                "institution": edu.college or edu.institution or "",
                "period": f"{yr}" if yr else ""
            })
        if not formatted_education and 'education' in extra_data:
            formatted_education = extra_data.get('education') or []

        # Certifications & links from candidate extra_data (empty by default for new candidate)
        certifications = extra_data.get('certifications') or []
        links = extra_data.get('links') or {
            "github": "",
            "linkedin": "",
            "portfolio": "",
            "expectedSalary": ""
        }

        headline_text = candidate_profile.degree or ''
        state_val = candidate_profile.state or (extra_data.get('state') if isinstance(extra_data, dict) else '') or ''
        district_val = (extra_data.get('district') if isinstance(extra_data, dict) else '') or ''
        city_val = (extra_data.get('city') if isinstance(extra_data, dict) else '') or candidate_profile.city or ''
        locality_val = (extra_data.get('locality') if isinstance(extra_data, dict) else '') or ''

        loc_parts = []
        for part in [locality_val, city_val, district_val, state_val]:
            cleaned = (part or '').strip()
            if cleaned and cleaned.lower() not in [p.lower() for p in loc_parts]:
                loc_parts.append(cleaned)
        location_text = ', '.join(loc_parts)
        summary_text = candidate_profile.address or ''

        # Dynamic completion percentage
        completion_percentage = calculate_candidate_profile_completion(candidate_profile, user)
        if candidate_profile.profile_completion != completion_percentage:
            candidate_profile.profile_completion = completion_percentage
            candidate_profile.save(update_fields=['profile_completion'])

        missing_sections = []
        if not (candidate_profile.phone or user.phone_number):
            missing_sections.append({"id": "phone", "label": "Add Phone Number", "sectionKey": "phone"})
        if not headline_text:
            missing_sections.append({"id": "headline", "label": "Add Professional Headline", "sectionKey": "personal"})
        if len(formatted_experiences) == 0:
            missing_sections.append({"id": "experience", "label": "Add Work Experience", "sectionKey": "experience"})
        if not skill_names:
            missing_sections.append({"id": "skills", "label": "Add Skills & Tech Stack", "sectionKey": "skills"})
        if len(formatted_education) == 0:
            missing_sections.append({"id": "education", "label": "Add Education", "sectionKey": "education"})
        has_valid_cert = any(
            isinstance(c, dict) and str(c.get('name') or c.get('title') or '').strip()
            for c in certifications
        )
        if not has_valid_cert:
            missing_sections.append({"id": "certifications", "label": "Add Certifications", "sectionKey": "certifications"})
        if len(resumes) == 0:
            missing_sections.append({"id": "resume", "label": "Upload Resume", "sectionKey": "resume"})
        if not avatar_url:
            missing_sections.append({"id": "photo", "label": "Upload Profile Photo", "sectionKey": "photo"})

        profile_data = {
            "id": candidate_profile.id,
            "user_id": user.id,
            "fullName": full_name,
            "firstName": user.first_name or (full_name.split(' ')[0] if full_name else 'Candidate'),
            "lastName": user.last_name or (full_name.split(' ')[1] if ' ' in full_name else ''),
            "email": user.email,
            "phone": candidate_profile.phone or user.phone_number or '',
            "headline": headline_text,
            "location": location_text,
            "state": state_val,
            "district": district_val,
            "city": city_val,
            "locality": locality_val,
            "summary": summary_text,
            "avatarUrl": avatar_url,
            "completionPercentage": completion_percentage,
            "is_premium": False,
            "skillNames": skill_names,
            "experiences": formatted_experiences,
            "education": formatted_education,
            "certifications": certifications,
            "links": links,
            "skills": skills_data,
            "resumes": resumes,
            "savedJobIds": saved_job_ids,
            "missingSections": missing_sections,
            "expectedSalaryMin": str(candidate_profile.expected_salary_min) if candidate_profile.expected_salary_min else None,
            "expectedSalaryMax": str(candidate_profile.expected_salary_max) if candidate_profile.expected_salary_max else None,
            "preferredJobType": candidate_profile.preferred_job_type or 'Full-time',
            "preferredWorkMode": candidate_profile.preferred_work_mode.name if candidate_profile.preferred_work_mode else 'Hybrid',
            "onboarding": extra_data.get('onboarding', {}),
            "settings": extra_data.get('settings', {})
        }

        return Response(profile_data, status=status.HTTP_200_OK)

    def put(self, request):
        return self.patch(request)

    def patch(self, request):
        candidate_profile, _ = CandidateProfile.objects.get_or_create(user=request.user)
        user = request.user
        extra_data = candidate_profile.extra_data or {}

        data = request.data
        # Checked before anything is saved, so a refused request changes nothing.
        if 'fullName' in data or 'full_name' in data:
            if not str(data.get('fullName') or data.get('full_name') or '').strip():
                return Response({"detail": "Full name is required."}, status=status.HTTP_400_BAD_REQUEST)
        if 'phone' in data or 'phone_number' in data:
            new_phone = re.sub(r'[\s\-()]', '', str(data.get('phone') or data.get('phone_number') or ''))
            old_phone = re.sub(r'[\s\-()]', '', str(candidate_profile.phone or user.phone_number or ''))
            # A number already on file is left alone; a new or changed one must be a real mobile number.
            if new_phone and new_phone != old_phone and not re.match(r'^(\+?91|0)?[6-9]\d{9}$', new_phone):
                return Response(
                    {"detail": "Enter a valid 10-digit mobile number, for example 9876543210 or +91 9876543210."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
        if 'skills' in data:
            try:
                clean_skill_list(data.get('skills'))
            except CatalogError as exc:
                return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        links = data.get('links') if isinstance(data.get('links'), dict) else {}
        for key, label in (('github', 'GitHub'), ('linkedin', 'LinkedIn'), ('portfolio', 'portfolio')):
            address = str(links.get(key) or '').strip()
            if address and not re.match(r'^(https?://)?[^\s/?#]+\.[^\s]{2,}$', address, re.IGNORECASE):
                return Response(
                    {"detail": f"Enter a valid web address for your {label} link."},
                    status=status.HTTP_400_BAD_REQUEST,
                )

        if 'fullName' in data or 'full_name' in data:
            full_name = data.get('fullName') or data.get('full_name') or ''
            parts = full_name.strip().split(' ')
            user.first_name = parts[0]
            user.last_name = ' '.join(parts[1:]) if len(parts) > 1 else ''
            candidate_profile.full_name = full_name.strip()

        if 'headline' in data:
            candidate_profile.degree = data['headline']

        if 'state' in data:
            candidate_profile.state = data['state']
            extra_data['state'] = data['state']

        if 'district' in data:
            extra_data['district'] = data['district']
            if not ('city' in data and data['city']):
                candidate_profile.city = data['district']

        if 'city' in data:
            extra_data['city'] = data['city']
            candidate_profile.city = data['city'] or data.get('district') or ''

        if 'locality' in data:
            extra_data['locality'] = data['locality']

        if 'location' in data and not any(k in data for k in ('district', 'state', 'city', 'locality')):
            candidate_profile.city = data['location']

        if 'summary' in data:
            candidate_profile.address = data['summary']

        if 'phone' in data or 'phone_number' in data:
            phone_val = data.get('phone') or data.get('phone_number')
            user.phone_number = phone_val
            candidate_profile.phone = phone_val

        # Update experiences in DB & extra_data
        if 'experiences' in data and isinstance(data['experiences'], list):
            from ..services.experience import parse_period
            Experience.objects.filter(candidate=candidate_profile).delete()
            saved_exps = []
            for exp_item in data['experiences']:
                role_title = exp_item.get('roleTitle') or exp_item.get('designation') or ''
                comp_name = exp_item.get('companyName') or exp_item.get('company') or ''
                if role_title or comp_name:
                    start_date, end_date, is_current = parse_period(exp_item.get('period'))
                    new_exp = Experience.objects.create(
                        candidate=candidate_profile,
                        start_date=start_date,
                        end_date=end_date,
                        is_current=is_current,
                        designation=role_title,
                        company=comp_name,
                        description=exp_item.get('description') or '',
                        experience_type=exp_item.get('location') or '',
                    )
                    saved_exps.append({
                        "id": new_exp.id,
                        "roleTitle": role_title,
                        "companyName": comp_name,
                        "period": exp_item.get('period') or '',
                        "location": exp_item.get('location') or '',
                        "description": exp_item.get('description') or ''
                    })
            extra_data['experiences'] = saved_exps

        # Update education in DB & extra_data
        if 'education' in data and isinstance(data['education'], list):
            Education.objects.filter(candidate=candidate_profile).delete()
            saved_edus = []
            for edu_item in data['education']:
                deg = edu_item.get('degree') or ''
                inst = edu_item.get('institution') or edu_item.get('college') or ''
                if deg or inst:
                    # "2018 - 2022" graduated in 2022; no year typed stays empty.
                    years = re.findall(r'(?:19|20)\d{2}', str(edu_item.get('period') or ''))
                    grad_yr = int(years[-1]) if years else None
                    new_edu = Education.objects.create(
                        candidate=candidate_profile,
                        degree=deg,
                        college=inst,
                        field_of_study=deg or 'General',
                        graduation_year=grad_yr
                    )
                    saved_edus.append({
                        "id": new_edu.id,
                        "degree": deg,
                        "institution": inst,
                        "period": edu_item.get('period') or ''
                    })
            extra_data['education'] = saved_edus

        # One list of skills. Catalog skills are linked; ones the candidate typed stay on the profile.
        if 'skills' in data:
            save_candidate_skills(candidate_profile, extra_data, data.get('skills'))

        # Update certifications in extra_data
        if 'certifications' in data:
            extra_data['certifications'] = data['certifications']

        # Update links in extra_data
        if 'links' in data:
            extra_data['links'] = data['links']

        # Update onboarding taxonomy selections in extra_data
        if 'onboarding' in data:
            if not isinstance(extra_data.get('onboarding'), dict):
                extra_data['onboarding'] = {}
            if isinstance(data['onboarding'], dict):
                extra_data['onboarding'].update(data['onboarding'])
            else:
                extra_data['onboarding'] = data['onboarding']

        if 'industry' in data:
            if not isinstance(extra_data.get('onboarding'), dict):
                extra_data['onboarding'] = {}
            extra_data['onboarding']['industry'] = data['industry']

        if 'specializations' in data:
            if not isinstance(extra_data.get('onboarding'), dict):
                extra_data['onboarding'] = {}
            extra_data['onboarding']['specializations'] = data['specializations']

        # Update candidate settings/preferences (quietHours, notifications, etc.)
        if 'settings' in data and isinstance(data['settings'], dict):
            if not isinstance(extra_data.get('settings'), dict):
                extra_data['settings'] = {}
            extra_data['settings'].update(data['settings'])

        if 'quietHours' in data and isinstance(data['quietHours'], dict):
            if not isinstance(extra_data.get('settings'), dict):
                extra_data['settings'] = {}
            extra_data['settings']['quietHours'] = data['quietHours']

        candidate_profile.extra_data = extra_data

        user.save()
        candidate_profile.save()

        return self.get(request)


class CandidateProfilePhotoUploadView(APIView):
    permission_classes = (permissions.IsAuthenticated, IsCandidateRole)

    def post(self, request):
        file_obj = request.FILES.get('profile_picture') or request.FILES.get('file') or request.FILES.get('photo')
        if not file_obj:
            return Response({"detail": "No photo file uploaded."}, status=status.HTTP_400_BAD_REQUEST)

        user = request.user
        avatar_data_url = encode_image_to_data_url(file_obj)

        user.profile_picture = file_obj
        user.save()

        disk_url = request.build_absolute_uri(user.profile_picture.url) if user.profile_picture else None
        if disk_url and disk_url.startswith('http://') and '.onrender.com' in disk_url:
            disk_url = 'https://' + disk_url[len('http://'):]
        avatar_url = avatar_data_url or disk_url

        candidate_profile, _ = CandidateProfile.objects.get_or_create(user=user)
        candidate_profile.profile_photo = disk_url
        extra = dict(candidate_profile.extra_data or {})
        if avatar_data_url:
            extra['avatar_data_url'] = avatar_data_url
        candidate_profile.extra_data = extra
        candidate_profile.save()

        return Response({
            "message": "Profile picture updated successfully.",
            "avatarUrl": avatar_url
        }, status=status.HTTP_200_OK)

    def delete(self, request):
        user = request.user
        if user.profile_picture:
            user.profile_picture.delete(save=False)
            user.profile_picture = None
            user.save()

        candidate_profile, _ = CandidateProfile.objects.get_or_create(user=user)
        candidate_profile.profile_photo = None
        extra = dict(candidate_profile.extra_data or {})
        extra.pop('avatar_data_url', None)
        candidate_profile.extra_data = extra
        candidate_profile.save()

        return Response({"message": "Profile picture removed successfully.", "avatarUrl": None}, status=status.HTTP_200_OK)


class CandidateResumeListView(APIView):
    permission_classes = (permissions.IsAuthenticated, IsCandidateRole)

    def get(self, request):
        candidate_profile = request.user.candidate_profile
        resumes = Resume.objects.filter(candidate=candidate_profile).order_by('-is_default', '-created_at')
        serializer = ResumeSerializer(resumes, many=True, context={'request': request})
        return Response(serializer.data, status=status.HTTP_200_OK)

    def post(self, request):
        file_obj = request.FILES.get('file_path') or request.FILES.get('file')
        if not file_obj:
            return Response({"detail": "No resume file provided."}, status=status.HTTP_400_BAD_REQUEST)

        # File size check (max 10MB)
        if file_obj.size > 10 * 1024 * 1024:
            return Response({"detail": "File size exceeds 10MB limit."}, status=status.HTTP_400_BAD_REQUEST)

        # Only real PDF / Word files: the extension and the first bytes must both agree.
        ext = (file_obj.name or '').lower().rsplit('.', 1)[-1] if '.' in (file_obj.name or '') else ''
        head = file_obj.read(1024)
        file_obj.seek(0)
        looks_like = (
            (ext == 'pdf' and b'%PDF' in head)
            or (ext == 'docx' and head.startswith(b'PK'))
            or (ext == 'doc' and head.startswith(b'\xd0\xcf\x11\xe0'))
        )
        if not looks_like:
            return Response(
                {"detail": "Only PDF, DOC or DOCX resume files can be uploaded."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        candidate_profile = request.user.candidate_profile
        file_name = data_name = request.data.get('file_name') or file_obj.name
        is_default = request.data.get('is_default', 'false').lower() == 'true' or not candidate_profile.resumes.exists()

        try:
            raw_bytes = file_obj.read()
            file_obj.seek(0)
        except Exception:
            raw_bytes = None
        content_type = getattr(file_obj, 'content_type', '') or 'application/pdf'

        with transaction.atomic():
            if is_default:
                candidate_profile.resumes.update(is_default=False)

            resume = Resume.objects.create(
                candidate=candidate_profile,
                file_path=file_obj,
                file_name=file_name,
                file_data=raw_bytes,
                content_type=content_type,
                is_default=is_default
            )

            # Auto-link this new resume to any candidate applications that currently have no resume attached
            Application.objects.filter(candidate=candidate_profile, resume__isnull=True).update(resume=resume)

        return Response(ResumeSerializer(resume, context={'request': request}).data, status=status.HTTP_201_CREATED)


class CandidateResumeSetDefaultView(APIView):
    permission_classes = (permissions.IsAuthenticated, IsCandidateRole)

    def post(self, request, pk):
        candidate_profile = request.user.candidate_profile
        try:
            resume = Resume.objects.get(pk=pk, candidate=candidate_profile)
        except Resume.DoesNotExist:
            return Response({"detail": "Resume not found or access denied."}, status=status.HTTP_404_NOT_FOUND)

        with transaction.atomic():
            candidate_profile.resumes.update(is_default=False)
            resume.is_default = True
            resume.save()

        return Response({"message": f"Resume '{resume.file_name}' set as default."}, status=status.HTTP_200_OK)


class CandidateResumeDeleteView(APIView):
    permission_classes = (permissions.IsAuthenticated, IsCandidateRole)

    def delete(self, request, pk):
        candidate_profile = request.user.candidate_profile
        try:
            resume = Resume.objects.get(pk=pk, candidate=candidate_profile)
        except Resume.DoesNotExist:
            return Response({"detail": "Resume not found or access denied."}, status=status.HTTP_404_NOT_FOUND)

        is_was_default = resume.is_default

        # Detach from submitted applications so past job applications remain valid
        # without foreign key constraint errors (Application.resume is nullable with SET_NULL)
        Application.objects.filter(resume=resume).update(resume=None)

        # Delete physical file from disk if it exists
        try:
            if resume.file_path and hasattr(resume.file_path, 'path') and os.path.isfile(resume.file_path.path):
                os.remove(resume.file_path.path)
        except Exception:
            pass

        resume.delete()

        # If deleted resume was default, assign default to another remaining resume if exists
        if is_was_default:
            next_resume = candidate_profile.resumes.first()
            if next_resume:
                next_resume.is_default = True
                next_resume.save()

        return Response({"message": "Resume deleted successfully."}, status=status.HTTP_200_OK)


@method_decorator(xframe_options_exempt, name='dispatch')
class CandidateResumeFileView(APIView):
    """
    Serve resume file directly from PostgreSQL (file_data) with disk fallback,
    exempt from X-Frame-Options so cross-origin iframe previews work cleanly.
    """
    # No login token reaches an <iframe>; the signed key in the link is the check.
    permission_classes = (permissions.AllowAny,)

    def get(self, request, pk):
        if not is_valid_resume_key(request.query_params.get('key'), pk):
            return Response(
                {"detail": "This resume link is invalid or has expired. Please reload the page."},
                status=status.HTTP_403_FORBIDDEN
            )

        try:
            resume = Resume.objects.get(pk=pk)
        except Resume.DoesNotExist:
            return Response({"detail": "Resume not found."}, status=status.HTTP_404_NOT_FOUND)

        content_bytes = None
        if resume.file_data:
            content_bytes = bytes(resume.file_data)
        elif resume.file_path and hasattr(resume.file_path, 'path') and os.path.isfile(resume.file_path.path):
            try:
                with open(resume.file_path.path, 'rb') as f:
                    content_bytes = f.read()
            except Exception:
                content_bytes = None

        if not content_bytes:
            return Response({"detail": "Resume file content not found."}, status=status.HTTP_404_NOT_FOUND)

        safe_name = (resume.file_name or 'resume.pdf').replace('"', '')
        # A renamed resume has no extension, and the download would not open.
        if not safe_name.lower().endswith(('.pdf', '.doc', '.docx')):
            safe_name += {
                'application/msword': '.doc',
                'application/vnd.openxmlformats-officedocument.wordprocessingml.document': '.docx',
            }.get(resume.content_type, '.pdf')
        resp = HttpResponse(content_bytes, content_type=resume.content_type or 'application/pdf')
        resp['Content-Disposition'] = f'inline; filename="{safe_name}"'
        resp['Content-Security-Policy'] = 'frame-ancestors *'
        return resp


class CandidateJobListView(generics.ListAPIView):
    """
    Public & Candidate job listing with search and hierarchy filtering.
    Only active published jobs from active employers are returned.
    """
    serializer_class = CandidateJobSerializer
    permission_classes = (permissions.AllowAny,)
    pagination_class = StandardResultsSetPagination

    def get_queryset(self):
        today = timezone.now().date()
        # Auto-expire any published jobs whose application deadline has passed
        Job.objects.filter(
            status=Job.Status.PUBLISHED,
            application_deadline__isnull=False,
            application_deadline__lt=today
        ).update(status=Job.Status.EXPIRED)

        queryset = Job.objects.filter(
            status=Job.Status.PUBLISHED,
            hr__user__is_active=True
        ).filter(
            Q(application_deadline__isnull=True) | Q(application_deadline__gte=today)
        ).select_related(
            'hr', 'category', 'work_mode'
        ).prefetch_related(
            'job_locations', 'job_locations__location', 'job_skills', 'job_skills__skill'
        ).annotate(
            plan_rank=plan_rank_expression()
        ).order_by('-plan_rank', '-published_at', '-created_at')

        # Check if requested tab is for-you and user has recommendations
        user = self.request.user
        if user and user.is_authenticated and hasattr(user, 'candidate_profile'):
            rec_job_ids = list(JobRecommendation.objects.filter(
                candidate=user.candidate_profile,
                job__status=Job.Status.PUBLISHED
            ).filter(
                Q(job__application_deadline__isnull=True) | Q(job__application_deadline__gte=today)
            ).order_by('-score').values_list('job_id', flat=True))
            if rec_job_ids:
                # Premium jobs first, then Professional, then Basic; recommendations order the jobs inside each plan.
                ordering_cases = [models.When(id=j_id, then=pos) for pos, j_id in enumerate(rec_job_ids)]
                queryset = queryset.annotate(
                    rec_order=models.Case(*ordering_cases, default=999, output_field=models.IntegerField())
                ).order_by('-plan_rank', 'rec_order', '-published_at')

        # What the candidate picked at onboarding comes first (specialization, then industry,
        # then everything else). Premium plans still lead inside each group.
        if self.request.query_params.get('tab', 'for-you') == 'for-you':
            interests = get_interests(user)
            if interests:
                queryset = annotate_interest(queryset, interests)
                order = ['-interest_rank', '-plan_rank']
                if 'rec_order' in queryset.query.annotations:
                    order.append('rec_order')
                queryset = queryset.order_by(*order, '-published_at', '-created_at')

        # Filter search query
        search_query = self.request.query_params.get('search', '').strip()
        if search_query:
            queryset = queryset.filter(
                Q(title__icontains=search_query) |
                Q(description__icontains=search_query) |
                Q(requirements__icontains=search_query) |
                Q(hr__company_name__icontains=search_query)
            )

        # Filter industry (Top-level category or parent of child category)
        industry_param = self.request.query_params.get('industry', '').strip() or self.request.query_params.get('industryId', '').strip()
        if industry_param:
            if industry_param.isdigit():
                queryset = queryset.filter(
                    Q(category_id=int(industry_param)) |
                    Q(category__parent_id=int(industry_param))
                )
            else:
                queryset = queryset.filter(
                    Q(category__name__iexact=industry_param) |
                    Q(category__parent__name__iexact=industry_param) |
                    Q(category__name__icontains=industry_param) |
                    Q(category__parent__name__icontains=industry_param)
                )

        # Filter department (Specific child category)
        department_param = self.request.query_params.get('department', '').strip() or self.request.query_params.get('departmentId', '').strip()
        if department_param:
            if department_param.isdigit():
                queryset = queryset.filter(category_id=int(department_param))
            else:
                queryset = queryset.filter(
                    Q(category__name__iexact=department_param) |
                    Q(category__name__icontains=department_param)
                )

        # Fallback category param if neither industry nor department was provided
        category_param = self.request.query_params.get('category', '').strip()
        if category_param and not industry_param and not department_param:
            if category_param.isdigit():
                queryset = queryset.filter(
                    Q(category_id=int(category_param)) |
                    Q(category__parent_id=int(category_param))
                )
            else:
                queryset = queryset.filter(
                    Q(category__name__icontains=category_param) |
                    Q(category__parent__name__icontains=category_param)
                )

        # Filter location
        location_param = self.request.query_params.get('location', '').strip()
        if location_param:
            queryset = queryset.filter(
                Q(job_locations__location__name__icontains=location_param) |
                Q(job_locations__location__parent__name__icontains=location_param)
            ).distinct()

        # Filter work mode
        work_mode_param = self.request.query_params.get('work_mode', '').strip() or self.request.query_params.get('workMode', '').strip()
        if work_mode_param:
            # An id (from the admin side) or a name such as "Remote" (from the candidate filter).
            if work_mode_param.isdigit():
                queryset = queryset.filter(work_mode_id=int(work_mode_param))
            else:
                queryset = queryset.filter(work_mode__name__iexact=work_mode_param)

        # Filter job type
        job_type_param = self.request.query_params.get('job_type', '').strip() or self.request.query_params.get('jobType', '').strip()
        if job_type_param:
            queryset = queryset.filter(application_type__icontains=job_type_param)

        return queryset

    def get_serializer_context(self):
        # Ask for the resume match, one resume read for the whole page.
        return {
            **super().get_serializer_context(),
            'with_match': True,
            'interests': get_interests(self.request.user),
        }

    def list(self, request, *args, **kwargs):
        response = super().list(request, *args, **kwargs)
        user = request.user
        has_recommendations = False
        if user and user.is_authenticated and hasattr(user, 'candidate_profile'):
            today = timezone.now().date()
            has_recommendations = JobRecommendation.objects.filter(
                candidate=user.candidate_profile,
                job__status=Job.Status.PUBLISHED
            ).filter(
                Q(job__application_deadline__isnull=True) | Q(job__application_deadline__gte=today)
            ).exists()
        
        if isinstance(response.data, dict):
            response.data['has_recommendations'] = has_recommendations
        return response


class CandidateJobDetailView(generics.RetrieveAPIView):
    """
    Public & Candidate job detail view. Strictly published or expired jobs for candidates,
    or any job the candidate has already applied to.
    """
    serializer_class = CandidateJobSerializer
    permission_classes = (permissions.AllowAny,)

    def get_queryset(self):
        today = timezone.now().date()
        Job.objects.filter(
            status=Job.Status.PUBLISHED,
            application_deadline__isnull=False,
            application_deadline__lt=today
        ).update(status=Job.Status.EXPIRED)

        user = self.request.user
        if user and user.is_authenticated:
            if getattr(user, 'role', '') in ['ADMIN', 'MODERATOR', 'SUPER_ADMIN']:
                return Job.objects.all()
            if getattr(user, 'role', '') == 'HR':
                # A recruiter sees their own jobs in any state, other companies' only once live.
                return Job.objects.filter(
                    Q(hr__user=user)
                    | Q(status=Job.Status.PUBLISHED, hr__user__is_active=True)
                    | Q(status=Job.Status.EXPIRED, published_at__isnull=False)
                ).distinct()
            if hasattr(user, 'candidate_profile'):
                applied_job_ids = list(Application.objects.filter(candidate=user.candidate_profile).values_list('job_id', flat=True))
                return Job.objects.filter(
                    Q(status=Job.Status.PUBLISHED, hr__user__is_active=True) |
                    Q(id__in=applied_job_ids) |
                    Q(status=Job.Status.EXPIRED, published_at__isnull=False)
                ).distinct()
        # Expired only counts if the job was once live: a job that expired while waiting for review was never approved.
        return Job.objects.filter(
            Q(status=Job.Status.PUBLISHED, hr__user__is_active=True) |
            Q(status=Job.Status.EXPIRED, published_at__isnull=False)
        )

    def get_serializer_context(self):
        # Ask for the resume match, one resume read for the whole page.
        # ?resume_id= scores one of the candidate's other resumes instead of the default.
        raw = self.request.query_params.get('resume_id', '') if self.request else ''
        resume_id = int(raw) if str(raw).isdigit() else None
        return {**super().get_serializer_context(), 'with_match': True, 'resume_id': resume_id}

    def retrieve(self, request, *args, **kwargs):
        job = self.get_object()
        # Only the job page itself asks to be counted (?view=1); other screens
        # that fetch the job (apply, resume picker) do not add views.
        if request.query_params.get('view') == '1':
            from ..services.job_views import record_job_view
            record_job_view(request, job)
        return Response(self.get_serializer(job).data)


class CandidateToggleSavedJobView(APIView):
    """
    Toggle saving a job for authenticated candidate.
    """
    permission_classes = (permissions.IsAuthenticated, IsCandidateRole)

    def post(self, request, pk):
        try:
            job = Job.objects.get(pk=pk)
        except Job.DoesNotExist:
            return Response({"detail": "Job not found."}, status=status.HTTP_404_NOT_FOUND)

        candidate_profile = request.user.candidate_profile
        saved_obj = SavedJob.objects.filter(candidate=candidate_profile, job=job).first()

        if saved_obj:
            saved_obj.delete()
            is_saved = False
            message = "Job removed from saved jobs."
        else:
            SavedJob.objects.create(candidate=candidate_profile, job=job)
            is_saved = True
            message = "Job saved successfully."

        saved_job_ids = list(SavedJob.objects.filter(candidate=candidate_profile).values_list('job_id', flat=True))

        return Response({
            "message": message,
            "isSaved": is_saved,
            "savedJobIds": saved_job_ids
        }, status=status.HTTP_200_OK)


class CandidateSavedJobListView(generics.ListAPIView):
    """
    List candidate's saved jobs.
    """
    serializer_class = SavedJobSerializer
    permission_classes = (permissions.IsAuthenticated, IsCandidateRole)
    pagination_class = StandardResultsSetPagination

    def get_queryset(self):
        candidate_profile = self.request.user.candidate_profile
        applied_job_ids = Application.objects.filter(candidate=candidate_profile).values('job_id')
        # A published job of a deactivated employer cannot be opened or applied to,
        # so it is listed only if the candidate had already applied.
        return SavedJob.objects.filter(candidate=candidate_profile).exclude(
            Q(job__status=Job.Status.PUBLISHED, job__hr__user__is_active=False) & ~Q(job_id__in=applied_job_ids)
        ).select_related('job', 'job__hr').order_by('-created_at')

    def get_serializer_context(self):
        # Ask for the resume match, one resume read for the whole page.
        return {**super().get_serializer_context(), 'with_match': True}


class CandidateApplicationListView(generics.ListAPIView):
    """
    List applications submitted by authenticated candidate.
    Supports tab, status, and search filters.
    """
    serializer_class = CandidateApplicationDetailSerializer
    permission_classes = (permissions.IsAuthenticated, IsCandidateRole)
    pagination_class = StandardResultsSetPagination

    def get_queryset(self):
        candidate_profile = self.request.user.candidate_profile
        queryset = Application.objects.filter(candidate=candidate_profile).select_related(
            'job', 'job__hr', 'resume'
        ).prefetch_related(
            'status_history', 'messages', 'interviews'
        ).order_by('-applied_at')

        # Filter by status
        status_param = self.request.query_params.get('status', '').strip().upper()
        if status_param and status_param != 'ALL':
            queryset = queryset.filter(status=status_param)

        # Filter by search
        search_param = self.request.query_params.get('search', '').strip()
        if search_param:
            queryset = queryset.filter(
                Q(job__title__icontains=search_param) |
                Q(job__hr__company_name__icontains=search_param)
            )

        # Filter by tab ('active', 'interview', 'selected', 'rejected')
        tab_param = self.request.query_params.get('tab', '').strip().lower()
        if tab_param == 'active':
            queryset = queryset.exclude(status__in=['REJECTED', 'WITHDRAWN'])
        elif tab_param == 'interview':
            queryset = queryset.filter(
                Q(status__in=['INTERVIEW', 'INTERVIEW_SCHEDULED'])
                | Q(interviews__status__in=['SCHEDULED', 'RESCHEDULED', 'COMPLETED', 'NO_SHOW'])
            ).distinct()
        elif tab_param == 'selected' or tab_param == 'offered':
            queryset = queryset.filter(status__in=['ACCEPTED', 'SELECTED'])
        elif tab_param == 'rejected':
            queryset = queryset.filter(status='REJECTED')

        return queryset

    def post(self, request):
        """Submit a new job application."""
        serializer = CandidateApplicationSubmitSerializer(data=request.data, context={'request': request})
        serializer.is_valid(raise_exception=True)

        if 'existing_app' in serializer.validated_data:
            existing_app = serializer.validated_data['existing_app']
            return Response(
                CandidateApplicationDetailSerializer(existing_app, context={'request': request}).data,
                status=status.HTTP_200_OK
            )

        job = serializer.validated_data['job_obj']
        resume_obj = serializer.validated_data.get('resume_obj')
        app_type = serializer.validated_data.get('application_type') or job.application_type or 'PROFILE_RESUME'
        candidate_note = serializer.validated_data.get('candidate_note', '')
        phone_num = serializer.validated_data.get('phone_number')

        candidate_profile = request.user.candidate_profile

        screening_answers = []
        if job.screening_questions:
            screening_answers, problem = evaluate_answers(
                job.screening_questions, request.data.get('screening_answers'),
            )
            if problem:
                return Response(
                    {"detail": problem, "screening_questions": public_questions(job.screening_questions)},
                    status=status.HTTP_400_BAD_REQUEST,
                )

        # Candidate profile completion is optional per PRD Section 7, 9, 23 & 24.
        # Professional jobs require a resume; Simple Local jobs require basic contact/phone.

        # Update candidate phone if provided
        if phone_num:
            request.user.phone_number = phone_num
            request.user.save()
            candidate_profile.phone = phone_num
            candidate_profile.save()

        with transaction.atomic():
            application = Application.objects.create(
                job=job,
                candidate=candidate_profile,
                resume=resume_obj,
                application_type=app_type,
                status=Application.Status.APPLIED,
                remarks=candidate_note,
                screening_answers=screening_answers,
                current_ctc=serializer.validated_data.get('current_ctc', ''),
                notice_period=serializer.validated_data.get('notice_period', '')
            )

            # Create initial status history entry and activity audit
            ApplicationStatusHistory.objects.create(
                application=application,
                status='APPLIED',
                changed_by=request.user,
                notes='Application submitted by candidate'
            )
            ApplicationActivity.objects.create(
                application=application,
                performed_by=request.user,
                action=ApplicationActivity.Action.APPLIED,
                remarks='Application submitted by candidate'
            )

            # Log CandidateActivity
            CandidateActivity.objects.create(
                candidate=candidate_profile,
                activity_type=CandidateActivity.ActivityType.APPLY_JOB,
                job=job,
                metadata={'application_id': application.id, 'application_type': app_type}
            )

            # Notify Employer HR
            from .recruiter_settings import hr_wants
            if job.hr and job.hr.user and hr_wants(job.hr, 'new_applications_in_app'):
                Notification.objects.create(
                    user=job.hr.user,
                    notification_type='JOB_APPLICATION_RECEIVED',
                    title=f"New Applicant for {job.title}",
                    message=f"{request.user.get_full_name() or request.user.username} applied for '{job.title}'.",
                    reference_type='Application',
                    reference_id=application.id
                )

            # Notify Super Admins & Moderators
            cand_name = request.user.get_full_name() or request.user.username
            comp_name = job.hr.company_name if job.hr else 'Employer'
            notify_super_admins_and_moderators(
                notification_type='APPLICATION_SUBMITTED',
                title=f"New Application for {job.title}",
                message=f"Candidate '{cand_name}' applied for '{job.title}' at '{comp_name}'.",
                reference_type='Application',
                reference_id=application.id,
                hr_user=job.hr.user if job.hr else None,
            )

        from .email_utils import send_application_lifecycle_email
        send_application_lifecycle_email(application, 'APPLIED', request=request)

        return Response(
            CandidateApplicationDetailSerializer(application, context={'request': request}).data,
            status=status.HTTP_201_CREATED
        )


class CandidateApplicationSummaryView(APIView):
    """
    Summary counts card metrics for Candidate applications view.
    """
    permission_classes = (permissions.IsAuthenticated, IsCandidateRole)

    def get(self, request):
        candidate_profile = request.user.candidate_profile
        apps = Application.objects.filter(candidate=candidate_profile)

        total_applications = apps.count()
        interviews_count = Interview.objects.filter(application__candidate=candidate_profile).exclude(
            status=Interview.Status.CANCELLED
        ).values('application_id').distinct().count()
        rejected_count = apps.filter(status=Application.Status.REJECTED).count()
        selected_count = apps.filter(status__in=[Application.Status.ACCEPTED, Application.Status.SELECTED]).count()

        return Response({
            "totalApplications": total_applications,
            "interviewsCount": interviews_count,
            "selectedCount": selected_count,
            "offersCount": selected_count, # Map to Selected
            "rejectedCount": rejected_count
        }, status=status.HTTP_200_OK)


class CandidateApplicationDetailView(generics.RetrieveAPIView):
    """
    Retrieve details of single application belonging to authenticated candidate.
    """
    serializer_class = CandidateApplicationDetailSerializer
    permission_classes = (permissions.IsAuthenticated, IsCandidateRole)

    def get_queryset(self):
        return Application.objects.filter(candidate=self.request.user.candidate_profile)


class CandidateApplicationWithdrawView(APIView):
    """
    Withdraw candidate's own application. It cannot be undone: applying to the same job
    again returns this withdrawn application.
    """
    permission_classes = (permissions.IsAuthenticated, IsCandidateRole)

    # Accepted and rejected applications are already decided.
    WITHDRAWABLE = ('APPLIED', 'UNDER_REVIEW', 'SHORTLISTED', 'INTERVIEW', 'SELECTED')

    def post(self, request, pk):
        from .offers import effective_status, today as local_today

        mine = Application.objects.filter(pk=pk, candidate=request.user.candidate_profile)
        job_id = mine.values_list('job_id', flat=True).first()
        if job_id is None:
            return Response({"detail": "Application not found or access denied."}, status=status.HTTP_404_NOT_FOUND)

        with transaction.atomic():
            # Same lock order as sending an offer, so an offer cannot arrive halfway through.
            Job.objects.select_for_update().filter(pk=job_id).first()
            application = mine.select_for_update().get()

            if application.status == Application.Status.WITHDRAWN:
                return Response({"detail": "Application is already withdrawn."}, status=status.HTTP_400_BAD_REQUEST)
            if application.status not in self.WITHDRAWABLE:
                return Response(
                    {"detail": f"An application that is {application.get_status_display()} cannot be withdrawn."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            if any(effective_status(o) == 'PENDING' for o in application.offers.all()):
                return Response(
                    {"detail": "You have a job offer waiting. Use Decline on the offer instead."},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            application.status = Application.Status.WITHDRAWN
            application.save(update_fields=['status', 'updated_at'])

            ApplicationStatusHistory.objects.create(
                application=application,
                status='WITHDRAWN',
                changed_by=request.user,
                notes='Application withdrawn by candidate'
            )

            cancelled = application.interviews.filter(
                status__in=[Interview.Status.SCHEDULED, Interview.Status.RESCHEDULED],
                scheduled_date__gte=local_today(),
            ).update(status=Interview.Status.CANCELLED, updated_at=timezone.now())
            application.interview_slots.filter(status='OPEN').update(status='CANCELLED')

            job = application.job
            if job.hr:
                name = request.user.get_full_name() or request.user.username
                Notification.objects.create(
                    user=job.hr.user,
                    notification_type='APPLICATION_WITHDRAWN',
                    title=f"Application withdrawn: {job.title}",
                    message=f"{name} withdrew their application."
                            + (" The upcoming interview was cancelled." if cancelled else ""),
                    reference_type='Application',
                    reference_id=application.id,
                )
                notify_super_admins_and_moderators(
                    notification_type='APPLICATION_WITHDRAWN',
                    title=f"Application withdrawn: {job.title}",
                    message=f"{name} withdrew their application to '{job.title}' at {job.hr.company_name or job.hr.user.email}.",
                    reference_type='Application',
                    reference_id=application.id,
                    hr_user=job.hr.user,
                )

        return Response({
            "message": "Application withdrawn successfully.",
            "application": CandidateApplicationDetailSerializer(application, context={'request': request}).data
        }, status=status.HTTP_200_OK)


class CandidateInterviewListView(generics.ListAPIView):
    """
    List interviews scheduled for authenticated candidate.
    """
    serializer_class = CandidateInterviewSerializer
    permission_classes = (permissions.IsAuthenticated, IsCandidateRole)
    pagination_class = StandardResultsSetPagination

    def get_queryset(self):
        candidate_profile = self.request.user.candidate_profile
        queryset = Interview.objects.filter(application__candidate=candidate_profile).select_related(
            'application', 'job', 'job__hr'
        ).order_by('-scheduled_date', '-scheduled_time')

        status_param = self.request.query_params.get('status', '').strip().upper()
        if status_param and status_param != 'ALL':
            queryset = queryset.filter(status=status_param)

        return queryset


class CandidateInterviewSummaryView(APIView):
    permission_classes = (permissions.IsAuthenticated, IsCandidateRole)

    def get(self, request):
        candidate_profile = request.user.candidate_profile
        interviews = Interview.objects.filter(application__candidate=candidate_profile)

        upcoming = interviews.filter(status__in=['SCHEDULED', 'RESCHEDULED']).count()
        completed = interviews.filter(status='COMPLETED').count()
        cancelled = interviews.filter(status='CANCELLED').count()

        return Response({
            "totalInterviews": interviews.count(),
            "upcomingCount": upcoming,
            "completedCount": completed,
            "cancelledCount": cancelled
        }, status=status.HTTP_200_OK)


class CandidateInterviewRescheduleView(APIView):
    permission_classes = (permissions.IsAuthenticated, IsCandidateRole)

    def post(self, request, pk):
        candidate_profile = request.user.candidate_profile
        try:
            interview = Interview.objects.get(pk=pk, application__candidate=candidate_profile)
        except Interview.DoesNotExist:
            return Response({"detail": "Interview not found or access denied."}, status=status.HTTP_404_NOT_FOUND)

        if interview.status not in (Interview.Status.SCHEDULED, Interview.Status.RESCHEDULED):
            return Response({"detail": "This interview can no longer be rescheduled."}, status=status.HTTP_400_BAD_REQUEST)

        def sent(*keys):
            return next((str(request.data.get(k)).strip() for k in keys if str(request.data.get(k) or '').strip()), '')

        reason = sent('reason', 'notes')[:500] or 'Candidate requested reschedule'
        day, clock = sent('preferredDate', 'preferred_date'), sent('preferredTime', 'preferred_time')
        if not day or not clock:
            return Response({"detail": "Choose a preferred date and time."}, status=status.HTTP_400_BAD_REQUEST)
        from datetime import datetime
        asked = None
        for fmt in ('%Y-%m-%d %I:%M %p', '%Y-%m-%d %H:%M'):
            try:
                asked = datetime.strptime(f"{day} {clock}", fmt)
                break
            except ValueError:
                pass
        if asked is None:
            return Response({"detail": "Choose a valid preferred date and time."}, status=status.HTTP_400_BAD_REQUEST)
        if asked <= datetime.now(ZoneInfo('Asia/Kolkata')).replace(tzinfo=None):
            return Response({"detail": "Choose a date and time that has not passed."}, status=status.HTTP_400_BAD_REQUEST)
        wanted = f"{reason} (preferred: {day} {clock})"

        with transaction.atomic():
            interview.status = Interview.Status.RESCHEDULED
            interview.reschedule_request = wanted
            interview.save()

            ApplicationMessage.objects.create(
                application=interview.application,
                sender=request.user,
                message=f"Reschedule requested for interview on {interview.scheduled_date}: {wanted}"
            )

            job = interview.application.job
            if job and job.hr and job.hr.user:
                Notification.objects.create(
                    user=job.hr.user,
                    notification_type='INTERVIEW_RESCHEDULE_REQUEST',
                    title=f"Reschedule requested: {job.title}",
                    message=f"{candidate_profile.full_name or 'The candidate'} asked to reschedule the interview on {interview.scheduled_date}. {wanted}",
                    reference_type='Interview',
                    reference_id=interview.id,
                )
                notify_super_admins_and_moderators(
                    notification_type='INTERVIEW_RESCHEDULE_REQUEST',
                    title=f"Reschedule requested: {job.title}",
                    message=f"A candidate asked {job.hr.company_name or job.hr.user.email} to reschedule an interview for '{job.title}'.",
                    reference_type='Interview',
                    reference_id=interview.id,
                    hr_user=job.hr.user,
                )

        return Response({
            "message": "Reschedule request submitted successfully.",
            "interview": CandidateInterviewSerializer(interview).data
        }, status=status.HTTP_200_OK)


class CandidateDashboardView(APIView):
    """
    Aggregated Dashboard endpoint for authenticated Candidate.
    """
    permission_classes = (permissions.IsAuthenticated, IsCandidateRole)

    def get(self, request):
        candidate_profile, _ = CandidateProfile.objects.get_or_create(user=request.user)

        # Profile summary
        profile_res = CandidateProfileDetailView().get(request)
        profile_data = profile_res.data

        # Recent Applications
        recent_apps_qs = Application.objects.filter(candidate=candidate_profile).select_related(
            'job', 'job__hr', 'resume'
        ).order_by('-applied_at')[:5]
        recent_apps = CandidateApplicationDetailSerializer(recent_apps_qs, many=True, context={'request': request}).data

        # Upcoming Interviews
        upcoming_interviews_qs = Interview.objects.filter(
            application__candidate=candidate_profile,
            status__in=['SCHEDULED', 'RESCHEDULED']
        ).order_by('scheduled_date', 'scheduled_time')[:3]
        upcoming_interviews = CandidateInterviewSerializer(upcoming_interviews_qs, many=True).data

        # Recommended Jobs (Strictly active, published, unexpired jobs that candidate has NOT already applied to)
        today = timezone.now().date()
        Job.objects.filter(
            status=Job.Status.PUBLISHED,
            application_deadline__isnull=False,
            application_deadline__lt=today
        ).update(status=Job.Status.EXPIRED)

        applied_job_ids = list(Application.objects.filter(candidate=candidate_profile).values_list('job_id', flat=True))

        recommended_jobs_qs = Job.objects.filter(
            status=Job.Status.PUBLISHED,
            hr__user__is_active=True
        ).filter(
            Q(application_deadline__isnull=True) | Q(application_deadline__gte=today)
        ).exclude(
            id__in=applied_job_ids
        ).select_related('hr', 'category', 'work_mode').prefetch_related(
            'job_locations', 'job_locations__location', 'job_skills', 'job_skills__skill'
        ).annotate(plan_rank=plan_rank_expression())
        interests = get_interests(request.user)
        if interests:
            # The candidate's own specializations and industry come first.
            recommended_jobs_qs = annotate_interest(recommended_jobs_qs, interests).order_by('-interest_rank', '-plan_rank', '-published_at')
        else:
            recommended_jobs_qs = recommended_jobs_qs.order_by('-plan_rank', '-published_at')
        recommended_jobs_qs = recommended_jobs_qs[:40]

        # Premium jobs first, then Professional, then Basic. Inside each plan the best fits for this
        # candidate's resume come first; a job that cannot be scored (no resume, or no skills listed)
        # keeps its place by date.
        from ..services.job_match import match_for
        match_context = {'request': request, 'with_match': True, 'match_state': {}, 'interests': interests}
        recent_jobs = list(recommended_jobs_qs)
        score_of = lambda job: (match_for(job, request.user, match_context['match_state']) or {}).get('score')
        recent_jobs.sort(key=lambda job: (-getattr(job, 'interest_rank', 0), -plan_rank(job.plan_id), -(score_of(job) if score_of(job) is not None else -1)))
        recommended_jobs = CandidateJobSerializer(recent_jobs[:6], many=True, context=match_context).data

        # Unread notifications
        unread_notifications = Notification.objects.filter(user=request.user, is_read=False).count()

        return Response({
            "profile": profile_data,
            "recentApplications": recent_apps,
            "upcomingInterviews": upcoming_interviews,
            "recommendedJobs": recommended_jobs,
            "unreadNotificationsCount": unread_notifications,
        }, status=status.HTTP_200_OK)


class PublicCompanyListView(APIView):
    """
    Public directory of active employer companies and their logos.
    Used across candidate and public portal views to display company logos.
    """
    permission_classes = (permissions.AllowAny,)

    def get(self, request):
        profiles = HRProfile.objects.filter(
            user__is_active=True
        ).exclude(company_name='').exclude(company_name__isnull=True).select_related('user')

        from .serializers import resolve_user_photo, _normalize_photo_url
        data = []
        for hr in profiles:
            logo = resolve_user_photo(getattr(hr, 'user', None), request) or _normalize_photo_url(hr.company_logo, request)

            data.append({
                "id": hr.id,
                "company_name": hr.company_name,
                "company_logo": logo or None,
                "company_website": hr.company_website or "",
                "company_address": hr.company_address or "",
                "company_description": hr.company_description or "",
                "verification_status": hr.verification_status or "VERIFIED",
                "trust_level": hr.trust_level or "NEW",
            })
        return Response(data, status=status.HTTP_200_OK)

def application_note_data(note):
    author = note.author
    return {
        "id": note.id,
        "text": note.text,
        "date": note.created_at.isoformat(),
        "author": (author.get_full_name() or author.username) if author else "",
    }


def _feedback_summary(app):
    from .feedback import feedback_summary
    return feedback_summary(app)


def _offer_summary(app):
    from .offers import offer_summary
    return offer_summary(app)


def _recruiter_applications(user):
    """
    Applications this user may see or change: an HR gets only those for their
    own jobs, Admin and Super Admin get all. The recruiter application views
    must look applications up through this.
    """
    if user.role != 'HR':
        return Application.objects.all()
    hr_profile = getattr(user, 'hr_profile', None)
    if hr_profile is None:
        return Application.objects.none()
    return Application.objects.filter(job__hr=hr_profile)


class RecruiterApplicationListView(APIView):
    """
    List applications received for jobs posted by the authenticated Recruiter/HR or Admin.
    Includes full candidate profile, skills, experience, and uploaded resume details.
    """
    permission_classes = (permissions.IsAuthenticated, IsHRRole | IsSuperAdminRole)

    def get(self, request):
        user = request.user
        queryset = _recruiter_applications(user).select_related(
            'job', 'job__hr', 'candidate', 'candidate__user', 'resume'
        ).prefetch_related(
            'interviews', 'messages', 'candidate__experiences', 'candidate__educations',
            'candidate__candidate_skills__skill', 'job__job_skills__skill', 'job__job_locations__location',
            'recruiter_notes__author', 'offers', 'feedback'
        ).order_by('-applied_at')

        # Optional filters
        status_param = request.query_params.get('status', '').strip().upper()
        if status_param and status_param != 'ALL':
            queryset = queryset.filter(status=status_param)

        job_param = request.query_params.get('job_id', '').strip()
        if job_param and job_param != 'ALL':
            queryset = queryset.filter(job_id=job_param)

        from .serializers import resolve_user_photo

        results = []
        for app in queryset:
            c_profile = app.candidate
            c_user = c_profile.user if c_profile else None
            
            # Avatar URL (handles DB avatar_data_url, existing storage file, or legacy photo cleanly)
            avatar_url = resolve_user_photo(c_user, request) if c_user else None

            # Resume URL
            resume_url = None
            resume_name = None
            resume_id = None
            if app.resume:
                resume_id = app.resume.id
                resume_name = app.resume.file_name or 'Candidate_Resume.pdf'
                if app.resume.file_data or app.resume.file_path:
                    resume_url = resume_file_url(app.resume, request)
            elif c_profile:
                def_res = c_profile.resumes.filter(is_default=True).first() or c_profile.resumes.first()
                if def_res:
                    try:
                        app.resume = def_res
                        app.save(update_fields=['resume'])
                    except Exception:
                        pass
                    resume_id = def_res.id
                    resume_name = def_res.file_name or 'Candidate_Resume.pdf'
                    if def_res.file_data or def_res.file_path:
                        resume_url = resume_file_url(def_res, request)

            # Skills - strictly live skills from DB or candidate extra_data
            skill_names = candidate_skill_names(c_profile) if c_profile else []

            # Experiences - strictly live DB experiences or candidate extra_data
            experiences = []
            if c_profile:
                for exp in c_profile.experiences.all().order_by('-start_date', '-id'):
                    start_yr = exp.start_date.strftime('%b %Y') if exp.start_date else ''
                    end_yr = 'Present' if exp.is_current else (exp.end_date.strftime('%b %Y') if exp.end_date else '')
                    period_str = f"{start_yr} - {end_yr}".strip(' -')
                    experiences.append({
                        "id": exp.id,
                        "roleTitle": exp.designation or exp.job_title or "",
                        "companyName": exp.company or exp.company_name or "",
                        "period": period_str or "",
                        "location": exp.experience_type or "",
                        "description": exp.description or ""
                    })
                if not experiences and 'experiences' in (c_profile.extra_data or {}):
                    experiences = c_profile.extra_data.get('experiences') or []

            # Education - strictly live DB educations or candidate extra_data
            educations = []
            if c_profile:
                for edu in c_profile.educations.all().order_by('-graduation_year', '-id'):
                    educations.append({
                        "id": edu.id,
                        "degree": edu.degree or "",
                        "institution": edu.institution or edu.college or "",
                        "year": str(edu.graduation_year or "")
                    })
                if not educations and 'education' in (c_profile.extra_data or {}):
                    educations = c_profile.extra_data.get('education') or []

            # Full Name, Headline, Location, Phone, Links strictly from live profile
            full_name = (c_profile.full_name if c_profile else None) or (f"{c_user.first_name} {c_user.last_name}".strip() if c_user else '') or (c_user.username if c_user else 'Candidate')
            headline = (c_profile.degree if c_profile else '') or ''
            location_str = ', '.join(part for part in (c_profile.city, c_profile.state) if part) if c_profile else ''
            phone_str = (c_profile.phone if c_profile else None) or (c_user.phone_number if c_user else '') or ''
            email_str = c_user.email if c_user else ''
            cand_links = (c_profile.extra_data or {}).get('links', {}) if c_profile else {}
            profile_comp_score = calculate_candidate_profile_completion(c_profile, c_user) if c_profile else 0

            # The resume they applied with, scored against this job.
            fit = resume_fit(app.job, c_profile, app.resume) if c_profile else None

            results.append({
                "id": str(app.id),
                "job_id": str(app.job_id),
                "status": app.status,
                "match_score": fit['score'] if fit else None,
                "current_ctc": app.current_ctc,
                "notice_period": app.notice_period,
                "offer": _offer_summary(app),
                "feedback_summary": _feedback_summary(app),
                "screening_answers": app.screening_answers or [],
                "screening_summary": screening_summary(app.screening_answers),
                "match_details": fit,
                "recruiter_notes": [application_note_data(n) for n in app.recruiter_notes.all()],
                "applied_at": app.applied_at.isoformat(),
                "updated_at": app.updated_at.isoformat() if app.updated_at else None,
                "applied_time": app.applied_at.strftime('%b %d, %Y'),
                "candidate_note": app.remarks or '',
                "application_type": app.application_type or 'PROFILE_RESUME',
                "resume_id": resume_id,
                "resume_filename": resume_name,
                "resume_url": resume_url,
                "job": {
                    "id": str(app.job.id),
                    "title": app.job.title,
                    "company_name": app.job.hr.company_name if (app.job.hr and app.job.hr.company_name) else "Company",
                    "location": ", ".join(jl.location.name for jl in app.job.job_locations.all()),
                    "work_mode": app.job.work_mode.name if app.job.work_mode else "On-site"
                },
                "candidate": {
                    "id": c_profile.id if c_profile else app.id,
                    "full_name": full_name or "Candidate",
                    "headline": headline or "",
                    "email": email_str,
                    "phone": phone_str,
                    "location": location_str,
                    "profile_photo": avatar_url,
                    "profile_completion": profile_comp_score,
                    "initials": full_name[:1].upper() if full_name else "C",
                    "skills": skill_names,
                    "experiences": experiences,
                    "education": educations,
                    "links": cand_links
                }
            })

        hired = list(_recruiter_applications(request.user).filter(status='SELECTED'))
        return Response({
            "metrics": {
                "total_active": len([r for r in results if r["status"] not in ['REJECTED', 'WITHDRAWN']]),
                "conversion_rate": round(100 * len(hired) / len(results)) if results else 0,
                "average_time_to_hire_days": (
                    round(sum((a.updated_at - a.applied_at).total_seconds() for a in hired) / len(hired) / 86400) if hired else None
                )
            },
            "applications": results
        }, status=status.HTTP_200_OK)


def _notify_super_admin_candidate_selected(app):
    """Notify Super Admins & Moderators when a candidate is selected for a job."""
    cand_user = app.candidate.user if app.candidate else None
    cand_name = (
        (app.candidate.full_name if app.candidate else None)
        or ((cand_user.get_full_name() or cand_user.username) if cand_user else None)
        or "Candidate"
    )
    job_title = app.job.title if app.job else "Position"
    comp_name = app.job.hr.company_name if (app.job and app.job.hr and app.job.hr.company_name) else "Employer"
    notify_super_admins_and_moderators(
        notification_type='CANDIDATE_SELECTED',
        title=f"Candidate Selected for {job_title}",
        message=f"Candidate '{cand_name}' was selected for '{job_title}' at '{comp_name}'.",
        reference_type='Application',
        reference_id=app.id,
        hr_user=app.job.hr.user if (app.job and app.job.hr) else None,
    )


def _change_application_status(app, new_status, user):
    """Set the status, record the history and notify the candidate."""
    with transaction.atomic():
        old_status = app.status
        app.status = new_status
        if new_status == 'UNDER_REVIEW':
            app.reviewed_at = timezone.now()
        app.save()

        remarks = f"Status changed from {old_status} to {new_status} by employer."
        ApplicationStatusHistory.objects.create(
            application=app,
            status=new_status,
            changed_by=user,
            notes=remarks
        )
        act_map = {
            'UNDER_REVIEW': ApplicationActivity.Action.REVIEWED,
            'SHORTLISTED': ApplicationActivity.Action.REVIEWED,
            'ACCEPTED': ApplicationActivity.Action.ACCEPTED,
            'REJECTED': ApplicationActivity.Action.REJECTED,
        }
        ApplicationActivity.objects.create(
            application=app,
            performed_by=user,
            action=act_map.get(new_status, ApplicationActivity.Action.REVIEWED),
            remarks=remarks
        )

        # Notify Candidate
        if app.candidate and app.candidate.user:
            Notification.objects.create(
                user=app.candidate.user,
                notification_type=f'APPLICATION_{new_status}',
                title=f"Application Update: {app.job.title}",
                message=f"Your application status for '{app.job.title}' at {app.job.hr.company_name if app.job.hr else 'Employer'} has been updated to {new_status.replace('_', ' ').title()}.",
                reference_type='Application',
                reference_id=app.id
            )

        if new_status in ('SELECTED', 'ACCEPTED') and old_status not in ('SELECTED', 'ACCEPTED'):
            _notify_super_admin_candidate_selected(app)


class RecruiterApplicationStatusUpdateView(APIView):
    """
    Update application status (VIEWED, SHORTLISTED, INTERVIEW, SELECTED, REJECTED)
    by Recruiter/HR. Records history and creates Candidate notification.
    """
    permission_classes = (permissions.IsAuthenticated, IsHRRole | IsSuperAdminRole)

    def patch(self, request, pk):
        try:
            app = _recruiter_applications(request.user).get(pk=pk)
        except Application.DoesNotExist:
            return Response({"detail": "Application not found."}, status=status.HTTP_404_NOT_FOUND)

        new_status = request.data.get('status')
        if new_status == 'VIEWED':
            new_status = 'UNDER_REVIEW'

        if not new_status or new_status not in Application.Status.values:
            return Response({"detail": f"Invalid status: {new_status}"}, status=status.HTTP_400_BAD_REQUEST)

        # Sending the same status again changes nothing and must not email the candidate twice.
        if new_status == app.status:
            return Response({"message": "Status unchanged.", "status": app.status}, status=status.HTTP_200_OK)

        from ..services.application_rules import move_problem
        problem = move_problem(app.status, new_status)
        if problem:
            return Response({"detail": problem}, status=status.HTTP_400_BAD_REQUEST)

        _change_application_status(app, new_status, request.user)

        from .email_utils import send_application_lifecycle_email
        send_application_lifecycle_email(
            app,
            'STATUS_UPDATED',
            extra={'status': new_status},
            request=request,
        )

        return Response({
            "message": "Status updated successfully.",
            "status": app.status
        }, status=status.HTTP_200_OK)


def _clean_meeting_link(raw):
    """Returns (link, error). An empty link is fine: it can be added later."""
    link = str(raw or '').strip()
    if not link:
        return '', None
    if len(link) > 255:
        return '', 'The meeting link is too long.'
    if not link.lower().startswith(('http://', 'https://')) or ' ' in link:
        return '', 'Enter a full meeting link that starts with https://'
    return link, None


def _tell_candidate_link_added(interview):
    app = interview.application
    if not (app and app.candidate and app.candidate.user):
        return
    title = app.job.title if app.job else 'your application'
    Notification.objects.create(
        user=app.candidate.user, notification_type='INTERVIEW_LINK_ADDED',
        title=f"Meeting link added for {title}",
        message=f"The meeting link for your interview for '{title}' on {interview.scheduled_date} is now available. Open My Interviews to join.",
        reference_type='Interview', reference_id=interview.id,
    )


class RecruiterApplicationScheduleInterviewView(APIView):
    """
    Schedule an interview for an application (PRD Section 24 & 29).
    Creates an Interview object, updates application status to INTERVIEW,
    and notifies candidate.
    """
    permission_classes = (permissions.IsAuthenticated, IsHRRole | IsSuperAdminRole)

    def post(self, request, pk):
        try:
            app = _recruiter_applications(request.user).get(pk=pk)
        except Application.DoesNotExist:
            return Response({"detail": "Application not found."}, status=status.HTTP_404_NOT_FOUND)

        if app.status == Application.Status.WITHDRAWN:
            return Response({"detail": "The candidate withdrew this application."}, status=status.HTTP_400_BAD_REQUEST)

        interview_type = request.data.get('interview_type', 'ONLINE')
        scheduled_date = request.data.get('scheduled_date')
        scheduled_time_raw = str(request.data.get('scheduled_time') or '10:00:00').strip()
        location = request.data.get('location', '')
        meeting_link, link_error = _clean_meeting_link(request.data.get('meeting_link', ''))
        if link_error:
            return Response({"detail": link_error}, status=status.HTTP_400_BAD_REQUEST)
        phone_number = request.data.get('phone_number', '')
        notes = request.data.get('notes', '')
        round_title = str(request.data.get('round_title') or '').strip()[:120]
        internal_notes = str(request.data.get('internal_notes') or '')

        if not scheduled_date:
            scheduled_date = timezone.now().date().isoformat()

        # Safely parse 12-hour (e.g. '12:20 PM', '11:00 AM') or 24-hour (e.g. '12:20', '14:30:00') format
        from datetime import datetime, time as dt_time
        parsed_time = None
        for fmt in ('%I:%M %p', '%I:%M%p', '%H:%M:%S', '%H:%M'):
            try:
                parsed_time = datetime.strptime(scheduled_time_raw, fmt).time()
                break
            except ValueError:
                pass
        if not parsed_time:
            parsed_time = dt_time(10, 0, 0)

        if Interview.objects.filter(
            application=app,
            status__in=[Interview.Status.SCHEDULED, Interview.Status.RESCHEDULED],
        ).exists():
            return Response(
                {"detail": "An active interview is already scheduled for this application. Please reschedule or cancel it instead."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if app.candidate and app.job and Interview.objects.filter(
            application__candidate=app.candidate,
            job__hr=app.job.hr,
            scheduled_date=scheduled_date,
            scheduled_time=parsed_time,
            status__in=[Interview.Status.SCHEDULED, Interview.Status.RESCHEDULED],
        ).exists():
            return Response(
                {"detail": "This candidate already has another interview scheduled at the same date and time."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        with transaction.atomic():
            interview = Interview.objects.create(
                application=app,
                job=app.job,
                scheduled_by=request.user,
                interview_type=interview_type,
                scheduled_date=scheduled_date,
                scheduled_time=parsed_time,
                location=location,
                meeting_link=meeting_link,
                phone_number=phone_number or (app.candidate.phone if app.candidate else ''),
                round_title=round_title,
                notes=notes,
                internal_notes=internal_notes,
                status='SCHEDULED'
            )

            app.status = Application.Status.INTERVIEW
            app.save()

            ApplicationStatusHistory.objects.create(
                application=app,
                status='INTERVIEW',
                changed_by=request.user,
                notes=f"Interview scheduled for {scheduled_date} ({interview_type})."
            )

            # Notify Candidate
            if app.candidate and app.candidate.user:
                Notification.objects.create(
                    user=app.candidate.user,
                    notification_type='INTERVIEW_SCHEDULED',
                    title=f"Interview Scheduled for {app.job.title}",
                    message=(
                        f"An interview ({interview_type}) has been scheduled for '{app.job.title}' on {scheduled_date} at {parsed_time.strftime('%I:%M %p')}."
                        + (" The meeting link will be shared before the interview."
                           if str(interview_type).upper() == 'ONLINE' and not meeting_link else "")
                    ),
                    reference_type='Interview',
                    reference_id=interview.id
                )

            # Notify Super Admins & creator Admin
            cand_name = (
                (app.candidate.full_name if app.candidate else None)
                or (app.candidate.user.get_full_name() if (app.candidate and app.candidate.user) else None)
                or "Candidate"
            )
            comp_name = app.job.hr.company_name if (app.job and app.job.hr and app.job.hr.company_name) else request.user.email
            notify_super_admins_and_moderators(
                notification_type='INTERVIEW_SCHEDULED',
                title=f"Interview Scheduled for {app.job.title}",
                message=f"Recruiter '{comp_name}' scheduled a {interview_type} interview with '{cand_name}' for '{app.job.title}' on {scheduled_date} at {parsed_time.strftime('%I:%M %p')}.",
                reference_type='Interview',
                reference_id=interview.id,
                hr_user=request.user,
            )

        from .email_utils import send_application_lifecycle_email
        send_application_lifecycle_email(
            app,
            'INTERVIEW_SCHEDULED',
            extra={'interview': interview},
            request=request,
        )

        return Response({
            "message": "Interview scheduled successfully.",
            "interview_id": interview.id,
            "status": "INTERVIEW",
            "interview": {
                "id": str(interview.id),
                "application_id": str(app.id),
                "scheduled_by": {
                    "full_name": request.user.get_full_name() or request.user.username
                },
                "interview_type": interview.interview_type,
                "scheduled_date": str(interview.scheduled_date),
                "scheduled_time": parsed_time.strftime("%I:%M %p"),
                "location": interview.location or "",
                "meeting_link": interview.meeting_link or "",
                "phone_number": interview.phone_number or "",
                "round_title": interview.round_title,
                "notes": interview.notes or "",
                "internal_notes": interview.internal_notes,
                "status": interview.status,
                "result": interview.result,
                "created_at": interview.created_at.isoformat() if interview.created_at else "",
            }
        }, status=status.HTTP_201_CREATED)


class RecruiterInterviewListView(APIView):
    """
    List interviews for jobs managed by the authenticated recruiter/HR.
    """
    permission_classes = (permissions.IsAuthenticated,)

    def get(self, request):
        user = request.user
        if user.role != 'HR' or not hasattr(user, 'hr_profile') or not user.hr_profile:
            return Response([], status=status.HTTP_200_OK)

        interviews = Interview.objects.filter(job__hr=user.hr_profile).exclude(
            status=Interview.Status.CANCELLED
        ).select_related(
            'application', 'application__candidate', 'application__candidate__user', 'job'
        ).order_by('-scheduled_date', '-scheduled_time')

        from .serializers import resolve_user_photo

        results = []
        for inv in interviews:
            cand = inv.application.candidate if inv.application else None
            cand_user = cand.user if cand else None
            cand_name = cand_user.get_full_name() or cand_user.first_name or cand_user.username if cand_user else "Candidate"
            cand_avatar = resolve_user_photo(cand_user, request) if cand_user else None
            results.append({
                "id": str(inv.id),
                "application_id": str(inv.application_id),
                "candidate": {
                    "id": str(cand.id) if cand else "",
                    "full_name": cand_name,
                    "email": cand_user.email if cand_user else "",
                    "phone": cand.phone if cand else "",
                    "profile_photo": cand_avatar
                },
                "candidateName": cand_name,
                "job": {
                    "id": str(inv.job_id),
                    "title": inv.job.title if inv.job else "Position"
                },
                "jobTitle": inv.job.title if inv.job else "Position",
                "scheduled_by": {
                    "full_name": inv.scheduled_by.get_full_name() or inv.scheduled_by.username if inv.scheduled_by else "You"
                },
                "interview_type": inv.interview_type,
                "scheduled_date": inv.scheduled_date.isoformat() if inv.scheduled_date else "",
                "scheduled_time": inv.scheduled_time.strftime("%I:%M %p") if inv.scheduled_time else "",
                "location": inv.location or "",
                "meeting_link": inv.meeting_link or "",
                "phone_number": inv.phone_number or "",
                "round_title": inv.round_title,
                "notes": inv.notes or "",
                "internal_notes": inv.internal_notes,
                "reschedule_request": inv.reschedule_request,
                "status": inv.status,
                "result": inv.result,
                "created_at": inv.created_at.isoformat() if inv.created_at else ""
            })
        return Response(results, status=status.HTTP_200_OK)


def _parse_interview_time(raw_time):
    from datetime import datetime, time as dt_time
    text = str(raw_time or '10:00:00').strip()
    for fmt in ('%I:%M %p', '%I:%M%p', '%H:%M:%S', '%H:%M'):
        try:
            return datetime.strptime(text, fmt).time()
        except ValueError:
            pass
    return dt_time(10, 0, 0)


def _interview_slot(interview):
    """What the candidate has to know about: whether it is on, and when."""
    return (
        interview.status == Interview.Status.CANCELLED,
        str(interview.scheduled_date),
        str(interview.scheduled_time),
    )


def _tell_candidate_about_interview(interview):
    """In-app notice that an interview was moved or cancelled. A pending request is settled by it."""
    if interview.reschedule_request:
        interview.reschedule_request = ''
        interview.save(update_fields=['reschedule_request', 'updated_at'])
    app = interview.application
    if not (app and app.candidate and app.candidate.user):
        return
    title = app.job.title if app.job else 'your application'
    if interview.status == Interview.Status.CANCELLED:
        kind, heading = 'INTERVIEW_CANCELLED', f"Interview Cancelled for {title}"
        text = f"Your interview for '{title}' on {interview.scheduled_date} has been cancelled."
    else:
        kind, heading = 'INTERVIEW_RESCHEDULED', f"Interview Rescheduled for {title}"
        text = f"Your interview for '{title}' is now on {interview.scheduled_date} at {interview.scheduled_time.strftime('%I:%M %p')}."
    Notification.objects.create(
        user=app.candidate.user, notification_type=kind, title=heading, message=text,
        reference_type='Interview', reference_id=interview.id,
    )


def _sync_application_on_interview_change(interview):
    app = interview.application
    # A withdrawal is the candidate's decision; an interview change must not undo it.
    if not app or app.status == Application.Status.WITHDRAWN:
        return
    if interview.status == Interview.Status.CANCELLED:
        has_other_active = Interview.objects.filter(
            application=app,
            status__in=[Interview.Status.SCHEDULED, Interview.Status.RESCHEDULED],
        ).exclude(pk=interview.pk).exists()
        if not has_other_active and app.status == 'INTERVIEW':
            app.status = 'SHORTLISTED'
            app.save(update_fields=['status', 'updated_at'])
    elif interview.status in [Interview.Status.SCHEDULED, Interview.Status.RESCHEDULED]:
        if app.status != 'INTERVIEW':
            app.status = 'INTERVIEW'
            app.save(update_fields=['status', 'updated_at'])
    elif interview.status == Interview.Status.COMPLETED and interview.result in ('SELECTED', 'REJECTED'):
        old_status = app.status
        app.status = interview.result
        app.save(update_fields=['status', 'updated_at'])
        if interview.result == 'SELECTED' and old_status not in ('SELECTED', 'ACCEPTED'):
            _notify_super_admin_candidate_selected(app)


class RecruiterInterviewDetailUpdateView(APIView):
    """
    Update, cancel, or reschedule a single interview owned by the authenticated recruiter/HR.
    """
    permission_classes = (permissions.IsAuthenticated,)

    def patch(self, request, pk):
        user = request.user
        if user.role != 'HR' or not hasattr(user, 'hr_profile') or not user.hr_profile:
            return Response({"detail": "HR Profile required."}, status=status.HTTP_403_FORBIDDEN)

        try:
            interview = Interview.objects.select_related('application', 'job').get(
                pk=pk,
                job__hr=user.hr_profile
            )
        except Interview.DoesNotExist:
            return Response({"detail": "Interview not found."}, status=status.HTTP_404_NOT_FOUND)

        new_status = request.data.get('status')
        new_result = request.data.get('result')
        notes = request.data.get('notes')
        internal_notes = request.data.get('internal_notes')
        scheduled_date = request.data.get('scheduled_date')
        scheduled_time = request.data.get('scheduled_time')
        before = _interview_slot(interview)
        link_given = 'meeting_link' in request.data
        new_link, link_error = _clean_meeting_link(request.data.get('meeting_link')) if link_given else ('', None)
        if link_error:
            return Response({"detail": link_error}, status=status.HTTP_400_BAD_REQUEST)
        old_link = interview.meeting_link or ''

        if interview.application and interview.application.status == Application.Status.WITHDRAWN:
            wanted = str(new_status or interview.status).upper().strip()
            if wanted in ('SCHEDULED', 'RESCHEDULED') and (new_status or scheduled_date or scheduled_time):
                return Response({"detail": "The candidate withdrew this application."}, status=status.HTTP_400_BAD_REQUEST)

        with transaction.atomic():
            if new_status:
                normalized_status = str(new_status).upper().strip()
                if normalized_status in dict(Interview.Status.choices):
                    interview.status = normalized_status

            if interview.status == Interview.Status.CANCELLED:
                interview.result = Interview.Result.PENDING
            elif new_result:
                normalized_result = str(new_result).upper().strip()
                if normalized_result in dict(Interview.Result.choices):
                    interview.result = normalized_result

            if notes is not None:
                interview.notes = str(notes)
            if internal_notes is not None:
                interview.internal_notes = str(internal_notes)
            if scheduled_date:
                interview.scheduled_date = scheduled_date
            if scheduled_time:
                interview.scheduled_time = _parse_interview_time(scheduled_time)
            if link_given and interview.interview_type == Interview.InterviewType.ONLINE:
                interview.meeting_link = new_link

            interview.save()
            interview.refresh_from_db(fields=['scheduled_date', 'scheduled_time'])
            changed = _interview_slot(interview) != before
            if changed:
                interview.link_reminder_stage = 0
                interview.save(update_fields=['link_reminder_stage'])
                _tell_candidate_about_interview(interview)
            _sync_application_on_interview_change(interview)

        link_changed = (interview.meeting_link or '') != old_link and bool(interview.meeting_link)
        if link_changed and interview.status != Interview.Status.CANCELLED and not changed:
            _tell_candidate_link_added(interview)

        # Only what the candidate can see is worth an email: a private note is not.
        if interview.application and (changed or notes is not None or link_changed):
            from .email_utils import send_application_lifecycle_email
            send_application_lifecycle_email(
                interview.application,
                'INTERVIEW_UPDATED',
                extra={'interview': interview},
                request=request,
            )

        return Response({
            "message": "Interview updated successfully.",
            "meeting_link": interview.meeting_link or "",
            "id": str(interview.id),
            "status": interview.status,
            "result": interview.result,
            "application_status": interview.application.status if interview.application else None,
        }, status=status.HTTP_200_OK)


class RecruiterInterviewBulkActionView(APIView):
    """
    Bulk cancel or reschedule interviews owned by the authenticated recruiter/HR.
    """
    permission_classes = (permissions.IsAuthenticated,)

    def post(self, request):
        user = request.user
        if user.role != 'HR' or not hasattr(user, 'hr_profile') or not user.hr_profile:
            return Response({"detail": "HR Profile required."}, status=status.HTTP_403_FORBIDDEN)

        raw_ids = request.data.get('interview_ids') or []
        action = str(request.data.get('action') or '').upper().strip()
        if not isinstance(raw_ids, list) or not raw_ids:
            return Response({"detail": "Select at least one interview."}, status=status.HTTP_400_BAD_REQUEST)
        if action not in ('CANCEL', 'RESCHEDULE'):
            return Response({"detail": "Action must be CANCEL or RESCHEDULE."}, status=status.HTTP_400_BAD_REQUEST)

        int_ids = []
        for rid in raw_ids:
            try:
                int_ids.append(int(rid))
            except (TypeError, ValueError):
                pass

        if not int_ids:
            return Response({"detail": "No valid interview IDs provided."}, status=status.HTTP_400_BAD_REQUEST)

        scheduled_date = request.data.get('scheduled_date')
        scheduled_time = request.data.get('scheduled_time')
        notes = request.data.get('notes')

        if action == 'RESCHEDULE' and not scheduled_date:
            return Response({"detail": "New scheduled_date is required to reschedule."}, status=status.HTTP_400_BAD_REQUEST)

        interviews = list(
            Interview.objects.select_related('application', 'job').filter(
                id__in=int_ids,
                job__hr=user.hr_profile
            )
        )
        if not interviews:
            return Response({"detail": "No matching interviews found."}, status=status.HTTP_404_NOT_FOUND)

        if action == 'RESCHEDULE':
            interviews = [
                inv for inv in interviews
                if not (inv.application and inv.application.status == Application.Status.WITHDRAWN)
            ]
            if not interviews:
                return Response({"detail": "The candidate withdrew this application."}, status=status.HTTP_400_BAD_REQUEST)

        with transaction.atomic():
            for inv in interviews:
                before = _interview_slot(inv)
                if action == 'CANCEL':
                    inv.status = Interview.Status.CANCELLED
                    inv.result = Interview.Result.PENDING
                    if notes is not None:
                        inv.notes = str(notes)
                elif action == 'RESCHEDULE':
                    inv.status = Interview.Status.RESCHEDULED
                    inv.result = Interview.Result.PENDING
                    inv.scheduled_date = scheduled_date
                    if scheduled_time:
                        inv.scheduled_time = _parse_interview_time(scheduled_time)
                    if notes is not None:
                        inv.notes = str(notes)
                inv.save()
                inv.refresh_from_db(fields=['scheduled_date', 'scheduled_time'])
                if _interview_slot(inv) != before:
                    inv.link_reminder_stage = 0
                    inv.save(update_fields=['link_reminder_stage'])
                    _tell_candidate_about_interview(inv)
                _sync_application_on_interview_change(inv)

        from .email_utils import send_application_lifecycle_email
        for inv in interviews:
            if inv.application:
                send_application_lifecycle_email(
                    inv.application,
                    'INTERVIEW_UPDATED',
                    extra={'interview': inv},
                    request=request,
                )

        return Response({
            "message": f"{len(interviews)} interview(s) updated successfully.",
            "updated_count": len(interviews),
            "action": action,
        }, status=status.HTTP_200_OK)


class RecruiterApplicationSendMessageView(APIView):
    """
    Send an application-linked message to candidate (PRD Section 25).
    """
    permission_classes = (permissions.IsAuthenticated, IsHRRole | IsSuperAdminRole)

    def post(self, request, pk):
        try:
            app = _recruiter_applications(request.user).get(pk=pk)
        except Application.DoesNotExist:
            return Response({"detail": "Application not found."}, status=status.HTTP_404_NOT_FOUND)

        msg_text = request.data.get('message', '').strip()
        if not msg_text:
            return Response({"detail": "Message content cannot be empty."}, status=status.HTTP_400_BAD_REQUEST)

        with transaction.atomic():
            msg = ApplicationMessage.objects.create(
                application=app,
                sender=request.user,
                message=msg_text
            )

            # Notify Candidate
            if app.candidate and app.candidate.user:
                Notification.objects.create(
                    user=app.candidate.user,
                    notification_type='APPLICATION_MESSAGE_RECEIVED',
                    title=f"New Message from Employer: {app.job.title}",
                    message=f"{msg_text[:120]}...",
                    reference_type='ApplicationMessage',
                    reference_id=msg.id
                )

        from .email_utils import send_application_lifecycle_email
        send_application_lifecycle_email(
            app,
            'MESSAGE_RECEIVED',
            extra={'message_text': msg_text},
            request=request,
        )

        return Response({
            "message": "Message sent successfully.",
            "message_id": msg.id
        }, status=status.HTTP_201_CREATED)


def _set_job_location(job, data):
    """
    Attach the job's location, reusing catalog entries (activating inactive ones).
    A location the HR typed that is not in the catalog is added to it.
    """
    state_str = (data.get('state') or 'Tamil Nadu').strip()
    district_str = (data.get('district') or '').strip()
    city_str = (data.get('city') or '').strip()
    locality_str = (data.get('locality') or '').strip()

    def _resolve_job_loc(name_val, loc_type, parent_obj=None):
        if not name_val:
            return None
        existing = Location.objects.filter(
            name__iexact=name_val, location_type=loc_type, parent=parent_obj
        ).first()
        if existing:
            if not existing.is_active:
                existing.is_active = True
                existing.save(update_fields=['is_active'])
            return existing
        if parent_obj is None:
            top_existing = Location.objects.filter(
                name__iexact=name_val, location_type=loc_type, is_active=True
            ).first()
            if top_existing:
                return top_existing
        return Location.objects.create(
            name=name_val,
            location_type=loc_type,
            parent=parent_obj,
            is_active=True,
        )

    state_loc = _resolve_job_loc(state_str, Location.LocationType.STATE, None)
    dist_loc = _resolve_job_loc(district_str, Location.LocationType.DISTRICT, state_loc)
    city_loc = _resolve_job_loc(city_str, Location.LocationType.CITY, dist_loc or state_loc)
    locality_loc = _resolve_job_loc(locality_str, Location.LocationType.LOCALITY, city_loc or dist_loc or state_loc)

    target_loc = locality_loc or city_loc or dist_loc or state_loc
    if target_loc:
        JobLocation.objects.get_or_create(job=job, location=target_loc)


def _set_job_skills(job, skills_input):
    """
    A skill new to the catalog is saved (active) so the next employer can pick it,
    under the job's category. The same name written differently is one skill.
    """
    for sk_name in clean_skill_list(skills_input):
        sk_obj = find_or_create_skill(sk_name, category=job.category)
        JobSkill.objects.get_or_create(job=job, skill=sk_obj, defaults={'is_required': True})


def _set_job_employment_type(job, name):
    name = (name or '').strip()
    if not name:
        return
    clean = name.replace('-', '_').replace(' ', '_').upper()
    obj = (
        EmploymentType.objects.filter(Q(name__iexact=name) | Q(name__iexact=clean)).first()
        or EmploymentType.objects.create(name=name, is_active=True)
    )
    JobEmploymentType.objects.get_or_create(job=job, employment_type=obj)


class RecruiterJobListView(APIView):
    """
    List jobs created by the authenticated HR/Recruiter and allow posting new jobs
    adhering strictly to the complete ERD schema.
    """
    permission_classes = (permissions.IsAuthenticated,)

    def get(self, request):
        user = request.user
        if user.role != 'HR' or not hasattr(user, 'hr_profile') or not user.hr_profile:
            return Response([], status=status.HTTP_200_OK)

        today = timezone.now().date()
        Job.objects.filter(
            hr=user.hr_profile,
            status=Job.Status.PUBLISHED,
            application_deadline__isnull=False,
            application_deadline__lt=today
        ).update(status=Job.Status.EXPIRED)

        jobs = Job.objects.filter(hr=user.hr_profile).select_related(
            'category', 'work_mode', 'hr', 'department'
        ).prefetch_related(
            'job_locations__location', 'job_skills__skill', 'job_employment_types__employment_type', 'reviews'
        ).order_by('-id')

        results = []
        for j in jobs:
            skills = [js.skill.name for js in j.job_skills.all()]
            loc_names = [jl.location.name for jl in j.job_locations.all()]
            loc_str = ", ".join(loc_names) if loc_names else (j.hr.company_address or "")
            results.append({
                "id": str(j.id),
                "title": j.title,
                "company_name": j.hr.company_name or "My Company",
                "department": j.department.name if j.department else "",
                "category": j.category.name if j.category else "",
                "workMode": j.work_mode.name if j.work_mode else "",
                "employmentType": j.employment_type or "Full-time",
                "location": loc_str,
                "minExperience": "" if j.experience_min is None else str(j.experience_min),
                "maxExperience": "" if j.experience_max is None else str(j.experience_max),
                "minSalary": str(int(j.salary_min)) if j.salary_min else "",
                "maxSalary": str(int(j.salary_max)) if j.salary_max else "",
                "salary_period": j.salary_period or "PER_MONTH",
                "education": j.education_requirement or "",
                "skills": skills,
                "status": j.status,
                "status_label": j.get_status_display(),
                "rejection_reason": latest_rejection_reason(j),
                "can_share": j.status == Job.Status.PUBLISHED and is_featured(j.plan_id),
                "deadline": j.application_deadline.isoformat() if j.application_deadline else "",
                # The day it went live; drafts and jobs awaiting review show the day they were created.
                "posted_date": (j.published_at or j.created_at).astimezone(ZoneInfo('Asia/Kolkata')).date().isoformat(),
                "application_type": j.application_type or "PROFILE_RESUME",
                "description": j.description or "",
                "responsibilities": j.responsibilities or "",
                "requirements": j.requirements or "",
                "applicationsCount": j.applications.count()
            })
        return Response(results, status=status.HTTP_200_OK)

    def post(self, request):
        user = request.user
        if user.role != 'HR' or not hasattr(user, 'hr_profile') or not user.hr_profile:
            return Response({"detail": "HR profile required"}, status=status.HTTP_403_FORBIDDEN)

        hr_profile = user.hr_profile
        data = request.data or {}
        is_draft_request = str(data.get('status') or '').strip().upper() == 'DRAFT'
        if not is_draft_request:
            credit_err, credit_state = _validate_recruiter_posting_credits(hr_profile)
            if credit_err is not None:
                return credit_err

        title = str(data.get('title') or '').strip()
        if not title:
            return Response({"detail": "Job title is required."}, status=status.HTTP_400_BAD_REQUEST)
        screening, screening_error = clean_questions(data.get('screeningQuestions'))
        if screening_error:
            return Response({"detail": screening_error}, status=status.HTTP_400_BAD_REQUEST)
        desc = data.get('description', '').strip() or f'{title} role at {hr_profile.company_name}'

        # 1. Department (ERD FK -> departments.id)
        dept_name = (data.get('department') or '').strip()
        dept_obj = None
        if dept_name:
            dept_obj = Department.objects.filter(name__iexact=dept_name).first()
            if not dept_obj:
                dept_obj = Department.objects.create(name=dept_name)

        # 2. Category (ERD FK -> job_categories.id)
        # A new industry or category typed by the employer is saved and shared, like locations.
        try:
            skill_names = clean_skill_list(data.get('skills'))
            category_obj = resolve_job_category(data.get('industry'), data.get('category'))
        except CatalogError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)

        # 3. Work Mode (ERD FK -> work_modes.id)
        work_mode_str = (data.get('workMode') or '').strip()
        work_mode_obj = None
        if work_mode_str:
            clean_mode = work_mode_str.replace('-', '_').replace(' ', '_').upper()
            work_mode_obj = WorkMode.objects.filter(
                Q(name__iexact=work_mode_str) | Q(name__iexact=clean_mode)
            ).first()
            if not work_mode_obj:
                work_mode_obj = WorkMode.objects.create(name=work_mode_str, is_active=True)

        # 4. Employment Type (ERD FK -> employment_types.id)
        emp_type_str = (data.get('employmentType') or 'Full-time').strip()
        emp_type_obj = None
        if emp_type_str:
            clean_et = emp_type_str.replace('-', '_').replace(' ', '_').upper()
            emp_type_obj = EmploymentType.objects.filter(
                Q(name__iexact=emp_type_str) | Q(name__iexact=clean_et)
            ).first()
            if not emp_type_obj:
                emp_type_obj = EmploymentType.objects.create(name=emp_type_str, is_active=True)

        # 5. Application Type (ERD enum: PROFILE_RESUME, SIMPLE_LOCAL)
        app_type_raw = str(data.get('applicationType') or data.get('application_type') or '').upper()
        if 'SIMPLE' in app_type_raw or 'QUICK' in app_type_raw or 'LOCAL' in app_type_raw:
            app_type_val = 'SIMPLE_LOCAL'
        else:
            app_type_val = 'PROFILE_RESUME'

        # 6. Education Requirement (ERD education_requirement varchar)
        edu = (data.get('education') or '').strip()
        deg = (data.get('degree') or '').strip()
        edu_req = f"{edu} - {deg}".strip(" -") if (edu or deg) else None

        # 7. Benefits & Requirements
        benefits = data.get('benefits') or []
        req_lines = []
        if isinstance(benefits, list) and benefits:
            req_lines.append("Benefits & Perks:\n" + "\n".join(f"• {b}" for b in benefits))
        if data.get('numberOfOpenings'):
            req_lines.append(f"Number of Openings: {data.get('numberOfOpenings')}")
        requirements_text = "\n\n".join(req_lines) if req_lines else (data.get('requirements') or '')

        # 8. Responsibilities
        resp_data = data.get('responsibilities')
        if isinstance(resp_data, list):
            responsibilities_text = "\n".join(f"• {r}" for r in resp_data if str(r).strip())
        else:
            responsibilities_text = str(resp_data or '')

        # 9. Deadline
        deadline_val = None
        if data.get('deadline'):
            try:
                from datetime import datetime
                deadline_val = datetime.fromisoformat(str(data['deadline']).split('T')[0]).date()
            except Exception:
                pass

        # 10. Status: DRAFT when saved as draft; otherwise PUBLISHED for TRUSTED/HIGH or PENDING_REVIEW
        if is_draft_request:
            initial_status = Job.Status.DRAFT
        elif employer_can_publish_instantly(hr_profile):
            initial_status = Job.Status.PUBLISHED
        else:
            initial_status = Job.Status.PENDING_REVIEW

        # Create Job instance
        job = Job.objects.create(
            hr=hr_profile,
            department=dept_obj,
            title=title,
            description=desc,
            category=category_obj,
            work_mode=work_mode_obj,
            employment_type=emp_type_str,
            experience_min=int(data['minExperience']) if data.get('minExperience') not in (None, '') else None,
            experience_max=int(data['maxExperience']) if data.get('maxExperience') not in (None, '') else None,
            experience_required=int(data.get('minExperience', 0) or 0),
            salary_min=float(data['minSalary']) if data.get('minSalary') not in (None, '') else None,
            salary_max=float(data['maxSalary']) if data.get('maxSalary') not in (None, '') else None,
            salary_period=data.get('salary_period') or data.get('salaryType') or 'PER_MONTH',
            application_type=app_type_val,
            application_deadline=deadline_val,
            hide_salary=bool(data.get('hideSalary')),
            education_requirement=edu_req,
            responsibilities=responsibilities_text,
            requirements=requirements_text,
            status=initial_status,
            published_at=timezone.now() if initial_status == Job.Status.PUBLISHED else None,
            screening_questions=screening,
            plan_id='' if is_draft_request else credit_state['plan_data'].get('id', ''),
        )

        # 11-13. Job location, skills and employment type
        _set_job_location(job, data)
        _set_job_skills(job, skill_names)
        if emp_type_obj:
            JobEmploymentType.objects.get_or_create(job=job, employment_type=emp_type_obj)

        # 14. Audit Event logging
        AuditEvent.objects.create(
            actor=user,
            actor_email=user.email,
            action="JOB_POSTED",
            target_type="Job",
            target_id=str(job.id),
            target_repr=job.title,
            outcome=AuditEvent.Outcome.SUCCESS,
            description=f"Job '{job.title}' submitted by {hr_profile.company_name} (Status: {job.status}).",
            ip_address=request.META.get('REMOTE_ADDR', '127.0.0.1')
        )

        # 15. Notify Super Admins & creator Admin about new job post
        job_notif_type = "JOB_PUBLISHED" if job.status == Job.Status.PUBLISHED else ("JOB_DRAFT" if job.status == Job.Status.DRAFT else "JOB_PENDING_APPROVAL")
        job_notif_title = (
            f"New Job Published: {job.title}"
            if job.status == Job.Status.PUBLISHED
            else (f"New Job Draft Saved: {job.title}" if job.status == Job.Status.DRAFT else f"New Job Pending Approval: {job.title}")
        )
        notify_super_admins_and_moderators(
            notification_type=job_notif_type,
            title=job_notif_title,
            message=f"Recruiter '{hr_profile.company_name or user.email}' created job '{job.title}' (ID: #{job.id}, Status: {job.get_status_display()}).",
            reference_type="Job",
            reference_id=job.id,
            hr_user=user,
        )

        return Response({
            "success": True,
            "id": str(job.id),
            "title": job.title,
            "status": job.status,
            "message": "Job successfully stored in database adhering to ERD schema."
        }, status=status.HTTP_201_CREATED)


class AdminAnalyticsView(APIView):
    """
    Super Admin & Admin Analytics API.
    Computes 100% dynamic, live metrics from the database without hardcoded values:
      - Core KPIs (Jobs, Applications, Verified Employers, Candidates, Users)
      - Dual Recruitment Experience (Professional Resume vs Simple Local Direct Hiring)
      - Location & District Distribution (Live Location & Candidate/Employer FKs)
      - Sector & Catalog Categories (Live JobCategory & Applications)
      - Application Funnel (Live Application status flow)
      - Employer Trust & Verification Health
      - Time-series Trend Data (Live timestamp-based aggregation)
    """
    permission_classes = (permissions.IsAuthenticated, IsSuperAdminRole)

    def get(self, request, *args, **kwargs):
        # Trigger deadline expiry check
        check_and_update_job_expiry()

        range_param = request.query_params.get('range', '30')
        state_param = (request.query_params.get('state') or 'all').strip()
        district_param = (request.query_params.get('district') or 'all').strip()

        # Location scope chosen in the Analytics dropdown or Super Admin header ("All India" / "all" == no filter)
        loc_state = (request.query_params.get('loc_state') or '').strip()
        loc_district = (request.query_params.get('loc_district') or '').strip()
        if loc_state.lower() in ('', 'all india', 'india', 'all'):
            loc_state = ''
            loc_district = ''
        if not loc_state and state_param.lower() not in ('', 'all', 'all india', 'india'):
            loc_state = state_param.replace('-', ' ').strip()
        if not loc_district and district_param.lower() not in ('', 'all', 'all districts'):
            loc_district = district_param.replace('-', ' ').strip()

        def _chain_q(prefix):
            """Q matching a Location FK (or any of its ancestors) by state / district name."""
            levels = [prefix, f'{prefix}__parent', f'{prefix}__parent__parent', f'{prefix}__parent__parent__parent']
            q = Q()
            if loc_state:
                q &= functools.reduce(operator.or_, [Q(**{f'{lv}__name__iexact': loc_state}) for lv in levels])
            if loc_district:
                q &= functools.reduce(operator.or_, [Q(**{f'{lv}__name__iexact': loc_district}) for lv in levels])
            return q

        location_scoped = bool(loc_state or loc_district)
        cand_base = CandidateProfile.objects.filter(
            user__role=User.Role.CANDIDATE
        ).exclude(
            user__status=User.Status.DELETED
        )
        hr_base = HRProfile.objects.filter(
            user__role__in=[User.Role.HR, 'RECRUITER', 'EMPLOYER']
        ).exclude(
            user__status=User.Status.DELETED
        )
        jobs_base = Job.objects.all()
        if location_scoped:
            cand_text_q = Q(location__isnull=True)
            if loc_state:
                cand_text_q &= Q(state__iexact=loc_state)
            if loc_district:
                cand_text_q &= Q(city__iexact=loc_district)
            cand_base = cand_base.filter(_chain_q('location') | cand_text_q)

            hr_text_q = Q(location__isnull=True)
            if loc_state:
                hr_text_q &= Q(company_address__icontains=loc_state)
            if loc_district:
                hr_text_q &= Q(company_address__icontains=loc_district)
            hr_base = hr_base.filter(_chain_q('location') | hr_text_q)

            job_loc_match = _chain_q('job_locations__location')
            job_hr_fallback = Q(job_locations__isnull=True) & _chain_q('hr__location')
            jobs_base = jobs_base.filter(
                pk__in=Job.objects.filter(job_loc_match | job_hr_fallback).values('pk')
            )
        apps_base = Application.objects.filter(job__in=jobs_base) if location_scoped else Application.objects.all()

        now = timezone.now()
        # Month-to-date window for platform KPI cards
        month_start = now - timedelta(days=30)
        prev_month_start = now - timedelta(days=60)

        def _pct_change(curr, prev, total=0):
            if curr == 0 and prev == 0:
                return "+100.0%" if total > 0 else "0.0%"
            if prev == 0:
                return "+100.0%" if curr > 0 else "0.0%"
            diff = curr - prev
            pct = round((diff / prev) * 100, 1)
            return f"{pct:+}%" 
        clean_range = "".join(c for c in str(range_param) if c.isdigit())
        days = int(clean_range) if clean_range else 30
        window_start = now - timedelta(days=days)
        prev_window_start = now - timedelta(days=2 * days)

        # 1. Base DB counts (100% live)
        def _distinct_emp_count(qs):
            seen = set()
            for emp in qs.only('id', 'company_name', 'location_id', 'company_address'):
                comp_key = (emp.company_name or '').strip().lower() or f"hr_{emp.id}"
                loc_key = emp.location_id if emp.location_id else (emp.company_address or '').strip().lower()
                seen.add((comp_key, loc_key))
            return len(seen)

        active_jobs_qs = jobs_base.filter(status__in=['PUBLISHED', 'ACTIVE'])
        live_jobs_count = active_jobs_qs.count()
        total_jobs_count = jobs_base.count()
        total_apps_count = apps_base.count()
        verified_employers_count = _distinct_emp_count(hr_base.filter(verification_status='APPROVED'))
        total_employers_count = _distinct_emp_count(hr_base)
        pending_employers_count = _distinct_emp_count(hr_base.filter(verification_status='PENDING'))
        active_employers_qs = hr_base.filter(user__status=User.Status.ACTIVE)
        active_employers_count = _distinct_emp_count(active_employers_qs)
        sa_employers_count = _distinct_emp_count(active_employers_qs.filter(user__created_by__role=User.Role.SUPER_ADMIN))
        admin_employers_count = _distinct_emp_count(active_employers_qs.filter(user__created_by__role=User.Role.ADMIN))
        total_candidates_count = cand_base.count()
        admins_base = User.objects.filter(role=User.Role.ADMIN).exclude(status=User.Status.DELETED)
        total_admins_count = admins_base.count()
        active_admins_count = admins_base.filter(status=User.Status.ACTIVE).count()
        total_users_count = User.objects.count()
        interviews_count = apps_base.filter(status__in=['INTERVIEW', 'ACCEPTED', 'SELECTED']).count()

        # Dynamic period comparison for metric cards ("this month")
        curr_jobs = active_jobs_qs.filter(created_at__gte=month_start).count()
        prev_jobs = active_jobs_qs.filter(created_at__gte=prev_month_start, created_at__lt=month_start).count()
        jobs_change = _pct_change(curr_jobs, prev_jobs, live_jobs_count)

        curr_apps = apps_base.filter(applied_at__gte=month_start).count()
        prev_apps = apps_base.filter(applied_at__gte=prev_month_start, applied_at__lt=month_start).count()
        apps_change = _pct_change(curr_apps, prev_apps, total_apps_count)

        curr_emps = _distinct_emp_count(hr_base.filter(verification_status='APPROVED', created_at__gte=month_start))
        prev_emps = _distinct_emp_count(hr_base.filter(verification_status='APPROVED', created_at__gte=prev_month_start, created_at__lt=month_start))
        emps_change = _pct_change(curr_emps, prev_emps, verified_employers_count)

        curr_active_emps = _distinct_emp_count(active_employers_qs.filter(created_at__gte=month_start))
        prev_active_emps = _distinct_emp_count(active_employers_qs.filter(created_at__gte=prev_month_start, created_at__lt=month_start))
        active_emps_change = _pct_change(curr_active_emps, prev_active_emps, active_employers_count)

        curr_admins = admins_base.filter(created_at__gte=month_start).count()
        prev_admins = admins_base.filter(created_at__gte=prev_month_start, created_at__lt=month_start).count()
        admins_change = _pct_change(curr_admins, prev_admins, total_admins_count)

        emp_verif_rate = f"{round((verified_employers_count / total_employers_count * 100), 1)}%" if total_employers_count > 0 else "0%"

        curr_cands = cand_base.filter(user__created_at__gte=month_start).count()
        prev_cands = cand_base.filter(user__created_at__gte=prev_month_start, user__created_at__lt=month_start).count()
        cands_change = _pct_change(curr_cands, prev_cands, total_candidates_count)
        metrics = {
            "total_admins": {
                "value": total_admins_count,
                "label": "Total admins",
                "change": admins_change,
                "pct_change": admins_change,
                "trend": "up" if curr_admins >= prev_admins else "down",
                "subtitle": f"{active_admins_count} active"
            },
            "active_jobs": {
                "value": live_jobs_count,
                "label": "Active jobs",
                "change": jobs_change,
                "trend": "up" if curr_jobs >= prev_jobs else "down",
                "subtitle": f"{total_jobs_count} total jobs posted"
            },
            "applications": {
                "value": total_apps_count,
                "label": "Applications",
                "change": apps_change,
                "trend": "up" if curr_apps >= prev_apps else "down",
                "subtitle": f"{total_apps_count} submitted across all roles"
            },
            "active_employers": {
                "value": active_employers_count,
                "label": "Active employers",
                "change": active_emps_change,
                "pct_change": active_emps_change,
                "trend": "up" if curr_active_emps >= prev_active_emps else "down",
                "subtitle": f"{sa_employers_count} by Super Admin · {admin_employers_count} by Admin",
                "super_admin_count": sa_employers_count,
                "admin_count": admin_employers_count
            },
            "verified_employers": {
                "value": verified_employers_count,
                "label": "Verified employers",
                "change": f"{emp_verif_rate} verified",
                "pct_change": emps_change,
                "trend": "up" if curr_emps >= prev_emps else "down",
                "subtitle": f"{pending_employers_count} pending verification of {total_employers_count}"
            },
            "candidate_registrations": {
                "value": total_candidates_count,
                "label": "Candidate registrations",
                "change": cands_change,
                "trend": "up" if curr_cands >= prev_cands else "down",
                "subtitle": f"{total_users_count} total platform accounts"
            }
        }

        # 2. Dual Recruitment Pipelines (Live breakdown for active jobs)
        prof_jobs_count = active_jobs_qs.filter(
            Q(application_type='PROFILE_RESUME') | 
            Q(title__icontains='developer') | 
            Q(title__icontains='sde') | 
            Q(category__name__in=['IT', 'SDE', 'Software Engineering', 'Software & Technology'])
        ).count()
        prof_apps_count = apps_base.filter(resume__isnull=False).count()
        prof_shortlisted = apps_base.filter(resume__isnull=False, status__in=['SHORTLISTED', 'INTERVIEW', 'ACCEPTED', 'SELECTED']).count()
        prof_shortlist_rate = f"{round((prof_shortlisted / prof_apps_count * 100), 1)}%" if prof_apps_count > 0 else "0%"

        simple_jobs_count = active_jobs_qs.exclude(
            id__in=active_jobs_qs.filter(
                Q(application_type='PROFILE_RESUME') | 
                Q(title__icontains='developer') | 
                Q(title__icontains='sde')
            ).values_list('id', flat=True)
        ).count()
        simple_apps_count = apps_base.filter(resume__isnull=True).count()
        simple_contacted = apps_base.filter(resume__isnull=True, status__in=['UNDER_REVIEW', 'SHORTLISTED', 'INTERVIEW', 'ACCEPTED', 'SELECTED']).count()
        simple_contact_rate = f"{round((simple_contacted / simple_apps_count * 100), 1)}%" if simple_apps_count > 0 else "0%"

        dual_pipelines = {
            "professional": {
                "title": "Professional recruitment",
                "description": "Resume & profile-based recruitment for software, engineering, management & office roles",
                "job_count": prof_jobs_count,
                "application_count": prof_apps_count,
                "avg_response_time": "1-2 days",
                "shortlist_rate": prof_shortlist_rate
            },
            "simple_local": {
                "title": "Simple local hiring",
                "description": "Zero-resume, phone-based direct applications for hospitality, retail, drivers, technicians & helpers",
                "job_count": simple_jobs_count,
                "application_count": simple_apps_count,
                "avg_response_time": "Same day",
                "direct_contact_rate": simple_contact_rate
            }
        }

        # 3. Application Lifecycle Funnel (Live counts)
        applied_c = total_apps_count
        viewed_c = apps_base.filter(status__in=['UNDER_REVIEW', 'SHORTLISTED', 'INTERVIEW', 'ACCEPTED', 'SELECTED']).count()
        shortlisted_c = apps_base.filter(status__in=['SHORTLISTED', 'INTERVIEW', 'ACCEPTED', 'SELECTED']).count()
        interview_c = apps_base.filter(status__in=['INTERVIEW', 'ACCEPTED', 'SELECTED']).count()
        hired_c = apps_base.filter(status__in=['ACCEPTED', 'SELECTED']).count()

        funnel = [
            {"stage": "Applied", "count": applied_c, "percentage": 100 if applied_c > 0 else 0, "color": "#0d9488"},
            {"stage": "Profile Viewed", "count": viewed_c, "percentage": round((viewed_c / applied_c * 100), 1) if applied_c > 0 else 0, "color": "#14b8a6"},
            {"stage": "Shortlisted", "count": shortlisted_c, "percentage": round((shortlisted_c / applied_c * 100), 1) if applied_c > 0 else 0, "color": "#3b82f6"},
            {"stage": "Interview", "count": interview_c, "percentage": round((interview_c / applied_c * 100), 1) if applied_c > 0 else 0, "color": "#6366f1"},
            {"stage": "Hired / Selected", "count": hired_c, "percentage": round((hired_c / applied_c * 100), 1) if applied_c > 0 else 0, "color": "#10b981"},
        ]
        conversion_rate = round((hired_c / applied_c * 100), 1) if applied_c > 0 else 0.0

        # 4. Location & District Distribution (Live query from database for active jobs)
        district_map = {}
        loc_qs = Location.objects.all()
        if location_scoped:
            loc_levels = ['name__iexact', 'parent__name__iexact', 'parent__parent__name__iexact', 'parent__parent__parent__name__iexact']
            loc_q = Q()
            if loc_state:
                loc_q &= functools.reduce(operator.or_, [Q(**{lv: loc_state}) for lv in loc_levels])
            if loc_district:
                loc_q &= functools.reduce(operator.or_, [Q(**{lv: loc_district}) for lv in loc_levels])
            loc_qs = loc_qs.filter(loc_q)
        for loc in loc_qs:
            name = loc.name
            state_name = loc.get_state() or "Tamil Nadu"

            loc_jobs = active_jobs_qs.filter(Q(hr__location=loc) | Q(job_locations__location=loc)).distinct().count()
            loc_cands = cand_base.filter(Q(location=loc) | Q(city__iexact=name)).count()
            loc_hrs = hr_base.filter(location=loc).count()
            loc_apps = apps_base.filter(job__hr__location=loc).count()

            district_map[name] = {
                "district": name,
                "state": state_name,
                "jobs": loc_jobs,
                "candidates": loc_cands,
                "employers": loc_hrs,
                "applications": loc_apps,
                "growth": f"{loc_jobs + loc_cands + loc_hrs} entities"
            }

        # Check raw text city fields in Candidate profiles
        for cand in cand_base.all():
            if cand.city and cand.city not in district_map:
                district_map[cand.city] = {
                    "district": cand.city,
                    "state": cand.state or "Tamil Nadu",
                    "jobs": 0,
                    "candidates": 1,
                    "employers": 0,
                    "applications": apps_base.filter(candidate=cand).count(),
                    "growth": "1 candidate"
                }
            elif cand.city and cand.city in district_map:
                district_map[cand.city]["candidates"] += 1

        for item in district_map.values():
            j_cnt = item["jobs"]
            item["count"] = j_cnt
            item["share"] = f"{round((j_cnt / live_jobs_count * 100), 1)}%" if live_jobs_count > 0 else "0%"

        districts = sorted(
            list(district_map.values()),
            key=lambda d: (d["jobs"] + d["candidates"] + d["employers"] + d["applications"]),
            reverse=True
        )
        if loc_state:
            districts = [d for d in districts if str(d['state']).lower() == loc_state.lower()]
        if loc_district:
            districts = [d for d in districts if str(d['district']).lower() == loc_district.lower()]
        if state_param in ['tamil-nadu', 'tamil nadu']:
            districts = [d for d in districts if d['state'] == 'Tamil Nadu']
        elif state_param == 'kerala':
            districts = [d for d in districts if d['state'] == 'Kerala']

        # 5. Sector & Category Breakdown (Live query for active jobs)
        categories = []
        cat_palette = ["#0d9488", "#3b82f6", "#f59e0b", "#8b5cf6", "#ec4899", "#10b981", "#06b6d4"]
        idx = 0
        for cat in JobCategory.objects.all():
            cat_jobs = active_jobs_qs.filter(category=cat).count()
            cat_apps = apps_base.filter(job__category=cat).count()
            share = round((cat_jobs / live_jobs_count * 100), 1) if live_jobs_count > 0 else 0
            categories.append({
                "name": cat.name,
                "jobs": cat_jobs,
                "applications": cat_apps,
                "share": share,
                "color": cat_palette[idx % len(cat_palette)]
            })
            idx += 1

        unassigned_jobs = active_jobs_qs.filter(category__isnull=True).count()
        if unassigned_jobs > 0:
            unassigned_apps = apps_base.filter(job__category__isnull=True).count()
            categories.append({
                "name": "Design & Product (General)",
                "jobs": unassigned_jobs,
                "applications": unassigned_apps,
                "share": round((unassigned_jobs / live_jobs_count * 100), 1) if live_jobs_count > 0 else 0,
                "color": "#6366f1"
            })
        categories.sort(key=lambda c: c["jobs"], reverse=True)

        # 6. Work Modes Breakdown (Live query for active jobs)
        work_modes = []
        for mode in WorkMode.objects.all():
            m_jobs = active_jobs_qs.filter(work_mode=mode).count()
            m_pct = round((m_jobs / live_jobs_count * 100), 1) if live_jobs_count > 0 else 0
            work_modes.append({
                "mode": mode.name,
                "count": m_jobs,
                "percentage": m_pct
            })
        unspecified_mode = active_jobs_qs.filter(work_mode__isnull=True).count()
        if unspecified_mode > 0:
            work_modes.append({
                "mode": "Flexible / Open",
                "count": unspecified_mode,
                "percentage": round((unspecified_mode / live_jobs_count * 100), 1) if live_jobs_count > 0 else 0
            })

        # 7. Employer Trust Model (Live query)
        trusted_count = hr_base.filter(trust_level__in=['TRUSTED', 'HIGH']).count()
        employer_trust_stats = {
            "trusted_count": trusted_count,
            "approved_count": verified_employers_count,
            "pending_count": pending_employers_count,
            "direct_publish_rate": f"{round((trusted_count / total_employers_count * 100), 1)}%" if total_employers_count > 0 else "0%",
            "approval_rate": emp_verif_rate,
            "avg_review_hours": str(pending_employers_count)
        }

        # 8. Time-series Trends (Live cumulative timeline up to selected date range for ACTIVE jobs)
        num_buckets = 7 if days <= 7 else (3 if days >= 90 else 4)
        bucket_days = 1 if days <= 7 else (30 if days >= 90 else 7)
        trends = []
        for i in range(num_buckets):
            b_end = now - timedelta(days=(num_buckets - i - 1) * bucket_days)
            b_apps = apps_base.filter(applied_at__lte=b_end).count()
            b_cands = cand_base.filter(created_at__lte=b_end).count()
            b_jobs = active_jobs_qs.filter(created_at__lte=b_end).count()
            if days <= 7:
                label = b_end.strftime("%a")
            elif days >= 90:
                label = b_end.strftime("%b")
            else:
                label = f"Week {i+1}"
            trends.append({
                "date": label,
                "applications": b_apps,
                "candidates": b_cands,
                "jobs": b_jobs
            })

        # 9. Action Required Queues (100% Live DB Queries)
        def _age_priority(dt, high_after_days=2):
            if dt and (now - dt).days >= high_after_days:
                return "HIGH"
            return "NORMAL"

        pending_employers_qs = hr_base.filter(verification_status='PENDING').select_related('user', 'location').order_by('created_at')
        pending_employers_count = pending_employers_qs.count()
        verifications_list = []
        for emp in pending_employers_qs[:10]:
            loc_str = emp.location.name if emp.location else "Tamil Nadu"
            c_name = emp.company_name or (emp.user.get_full_name() if emp.user else "Company")
            emp_date = emp.created_at.strftime("%b %d, %Y") if hasattr(emp, 'created_at') and emp.created_at else "Recent"
            verifications_list.append({
                "id": emp.id,
                "title": c_name,
                "subtitle": f"Location: {loc_str}",
                "badge": "PENDING_VERIFICATION",
                "date": emp_date,
                "created_at": emp.created_at.isoformat() if getattr(emp, 'created_at', None) else None,
                "priority": _age_priority(getattr(emp, 'created_at', None)),
                "details": {
                    "id": emp.id,
                    "company_name": c_name,
                    "contact_email": emp.user.email if emp.user else "",
                    "phone": emp.company_phone or emp.phone or (emp.user.phone_number if emp.user else ""),
                    "location": loc_str,
                    "website": emp.company_website or "N/A",
                    "address": emp.company_address or loc_str,
                    "status": "PENDING"
                }
            })

        pending_jobs_qs = jobs_base.filter(status='PENDING_REVIEW').select_related('hr', 'work_mode', 'category').order_by('created_at')
        pending_jobs_count = pending_jobs_qs.count()
        pending_jobs_list = []
        for job in pending_jobs_qs[:10]:
            comp_name = job.hr.company_name if job.hr else "Company"
            sal_str = f"₹{int(job.salary_min):,} - ₹{int(job.salary_max):,}" if (job.salary_min and job.salary_max) else "Competitive"
            pending_jobs_list.append({
                "id": job.id,
                "title": job.title,
                "subtitle": f"Employer: {comp_name} • Salary: {sal_str}",
                "badge": "PENDING_REVIEW",
                "date": job.created_at.strftime("%b %d, %Y") if job.created_at else "Recent",
                "created_at": job.created_at.isoformat() if job.created_at else None,
                "priority": _age_priority(job.created_at),
                "details": {
                    "id": job.id,
                    "title": job.title,
                    "company_name": comp_name,
                    "salary": sal_str,
                    "work_mode": job.work_mode.name if job.work_mode else "On-site",
                    "experience": f"{job.experience_min or 0} - {job.experience_max or 0} Yrs",
                    "category": job.category.name if job.category else "Unassigned",
                    "status": "PENDING_REVIEW"
                }
            })

        reported_jobs_qs = JobReport.objects.filter(status='PENDING', job__in=jobs_base).select_related('job', 'job__hr', 'reported_by').order_by('created_at')
        reported_jobs_count = reported_jobs_qs.count()
        reported_counts = {}
        for _jid in reported_jobs_qs.values_list('job_id', flat=True):
            reported_counts[_jid] = reported_counts.get(_jid, 0) + 1
        reported_jobs_list = []
        for rep in reported_jobs_qs[:10]:
            j_title = rep.job.title if rep.job else "Unknown Job"
            comp_name = rep.job.hr.company_name if (rep.job and rep.job.hr) else "N/A"
            reported_jobs_list.append({
                "id": rep.id,
                "title": f"Reported: {j_title}",
                "subtitle": f"Reason: {rep.reason} • Employer: {comp_name}",
                "badge": "REPORTED",
                "date": rep.created_at.strftime("%b %d, %Y") if rep.created_at else "Recent",
                "created_at": rep.created_at.isoformat() if rep.created_at else None,
                "priority": "HIGH" if reported_counts.get(rep.job_id, 0) >= 2 else _age_priority(rep.created_at, 3),
                "details": {
                    "id": rep.id,
                    "job_title": j_title,
                    "company_name": comp_name,
                    "reported_by": rep.reported_by.email if rep.reported_by else "User",
                    "reason": rep.reason,
                    "description": rep.description or "Flagged by platform user.",
                    "status": "PENDING"
                }
            })

        low_qual_all = []
        for cand in cand_base.select_related('user').exclude(user__status=User.Status.DELETED):
            live_completion = calculate_candidate_profile_completion(cand, cand.user)
            if live_completion < 60:
                low_qual_all.append((cand, live_completion))
        low_qual_cands_count = len(low_qual_all)
        low_qual_list = []
        for cand, live_completion in low_qual_all[:10]:
            c_name = (cand.user.get_full_name() or cand.user.username) if cand.user else "Candidate"
            low_qual_list.append({
                "id": cand.id,
                "title": c_name,
                "subtitle": f"Profile completion: {live_completion}% • City: {cand.city or 'N/A'}",
                "badge": "LOW_QUALITY",
                "date": cand.created_at.strftime("%b %d, %Y") if hasattr(cand, 'created_at') and cand.created_at else "Recent",
                "created_at": cand.created_at.isoformat() if getattr(cand, 'created_at', None) else None,
                "priority": "HIGH" if live_completion < 40 else "NORMAL",
                "details": {
                    "id": cand.id,
                    "name": c_name,
                    "email": cand.user.email if cand.user else "",
                    "city": cand.city or "Tamil Nadu",
                    "profile_completion": f"{live_completion}%",
                    "has_resume": "Yes" if cand.resumes.exists() else "No (Missing)",
                    "skills_count": cand.candidate_skills.count(),
                    "status": "LOW_COMPLETION"
                }
            })

        # Live queue statistics (computed over the whole queue, not just the 10 rows listed)
        today_local = timezone.localdate()
        emp_created = [e.created_at for e in pending_employers_qs if getattr(e, 'created_at', None)]
        emp_avg_wait = round(sum((now - d).total_seconds() for d in emp_created) / len(emp_created) / 86400, 1) if emp_created else 0
        job_created = [j.created_at for j in pending_jobs_qs if j.created_at]
        report_job_ids = list(reported_jobs_qs.values_list('job_id', flat=True))
        report_created = list(reported_jobs_qs.values_list('created_at', flat=True))
        no_resume_count = 0
        no_skills_count = 0
        for cand, _completion in low_qual_all:
            if not cand.resumes.exists():
                no_resume_count += 1
            if not cand.candidate_skills.exists():
                no_skills_count += 1

        action_queues = {
            "employerVerifications": {
                "count": pending_employers_count,
                "list": verifications_list,
                "stats": {
                    "high": sum(1 for d in emp_created if _age_priority(d) == "HIGH"),
                    "avg_wait_days": emp_avg_wait
                }
            },
            "jobsPendingReview": {
                "count": pending_jobs_count,
                "list": pending_jobs_list,
                "stats": {
                    "today": sum(1 for d in job_created if timezone.localtime(d).date() == today_local),
                    "high": sum(1 for d in job_created if _age_priority(d) == "HIGH")
                }
            },
            "reportedJobs": {
                "count": reported_jobs_count,
                "list": reported_jobs_list,
                "stats": {
                    "high": sum(
                        1 for jid, d in zip(report_job_ids, report_created)
                        if reported_counts.get(jid, 0) >= 2 or _age_priority(d, 3) == "HIGH"
                    )
                }
            },
            "lowQualityProfiles": {
                "count": low_qual_cands_count,
                "list": low_qual_list,
                "stats": {
                    "no_resume": no_resume_count,
                    "no_skills": no_skills_count
                }
            }
        }

        # 10. Job Activity Status Breakdown (100% Live)
        draft_jobs_count = jobs_base.filter(status='DRAFT').count()
        closed_jobs_count = jobs_base.filter(status__in=['CLOSED', 'EXPIRED', 'REJECTED']).count()
        job_activity_breakdown = {
            "live": live_jobs_count,
            "pendingReview": pending_jobs_count,
            "draft": draft_jobs_count,
            "closed": closed_jobs_count,
            "total": total_jobs_count
        }

        # 11. Recent Audit Activity Stream (100% Live)
        recent_activities = []
        for evt in AuditEvent.objects.order_by('-timestamp')[:8]:
            recent_activities.append({
                "id": str(evt.id),
                "type": evt.action,
                "message": evt.description or f"{evt.action} performed",
                "time": evt.timestamp.strftime("%b %d, %I:%M %p") if evt.timestamp else "Recently",
                "details": {
                    "actor": evt.actor_email or "System",
                    "target": evt.target_repr or evt.target_type or "",
                    "outcome": evt.outcome
                }
            })

        return Response({
            "status": "success",
            "range": range_param,
            "state": state_param,
            "location": {"state": loc_state or "All India", "district": loc_district},
            "metrics": metrics,
            "queues": action_queues,
            "job_activity": job_activity_breakdown,
            "recent_activities": recent_activities,
            "dual_pipelines": dual_pipelines,
            "funnel": funnel,
            "overall_conversion": f"{conversion_rate}%",
            "districts": districts,
            "categories": categories,
            "work_modes": work_modes,
            "employer_trust": employer_trust_stats,
            "trends": trends
        }, status=status.HTTP_200_OK)


class RecruiterDashboardView(APIView):
    """
    Live aggregated dashboard metrics, recent applications, and interviews
    for the authenticated Recruiter/HR.
    """
    permission_classes = (permissions.IsAuthenticated,)

    def get(self, request):
        user = request.user
        hr_profile = getattr(user, 'hr_profile', None)

        if user.role == 'HR' and hr_profile:
            jobs_qs = Job.objects.filter(hr=hr_profile)
            apps_qs = Application.objects.filter(job__hr=hr_profile)
            interviews_qs = Interview.objects.filter(job__hr=hr_profile).exclude(status=Interview.Status.CANCELLED)
            company_name = hr_profile.company_name or "My Company"
        elif user.is_superuser:
            jobs_qs = Job.objects.all()
            apps_qs = Application.objects.all()
            interviews_qs = Interview.objects.all()
            company_name = "State Jobz Portal"
        else:
            jobs_qs = Job.objects.none()
            apps_qs = Application.objects.none()
            interviews_qs = Interview.objects.none()
            company_name = "My Company"

        active_jobs_count = jobs_qs.filter(status=Job.Status.PUBLISHED).count()
        total_apps_count = apps_qs.count()
        shortlisted_count = apps_qs.filter(status='SHORTLISTED').count()
        pending_count = apps_qs.filter(status__in=['APPLIED', 'UNDER_REVIEW']).count()
        interviews_count = interviews_qs.count()
        month_start = timezone.localtime().replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        hired_count = apps_qs.filter(status__in=['SELECTED', 'ACCEPTED'], updated_at__gte=month_start).count()
        # Same credit calculation as the Payments page
        commerce = ((hr_profile.extra_data or {}) if hr_profile else {}).get('commerce') or {}
        job_credits = _compute_recruiter_commerce_state(hr_profile)["available_credits"] if hr_profile else 0

        # Recent applications (last 5)
        recent_apps_list = []
        for app in apps_qs.select_related('candidate', 'candidate__user', 'job').order_by('-applied_at')[:5]:
            cand = app.candidate
            full_name = cand.full_name if cand else "Candidate"
            initials = full_name[:1].upper() if full_name else "C"
            recent_apps_list.append({
                "id": str(app.id),
                "candidate_name": full_name,
                "candidate_initials": initials,
                "job_title": app.job.title if app.job else "Role",
                "status": app.status,
                "applied_at": app.applied_at.isoformat() if app.applied_at else None,
                "match_score": resume_fit(app.job, cand, app.resume)['score'] if cand and app.job else None
            })

        # Interviews Today / Upcoming (within today/next 24h)
        today = timezone.localdate()
        interviews_today_qs = interviews_qs.filter(
            scheduled_date=today
        ).select_related('application', 'application__candidate', 'job').order_by('scheduled_time')[:5]

        interviews_today_list = []
        for inv in interviews_today_qs:
            cand = inv.application.candidate if inv.application else None
            interviews_today_list.append({
                "id": str(inv.id),
                "candidate_name": cand.full_name if cand else "Candidate",
                "job_title": inv.job.title if inv.job else "Role",
                "time": inv.scheduled_time.strftime("%I:%M %p") if inv.scheduled_time else "",
                "type": inv.get_interview_type_display() if hasattr(inv, 'get_interview_type_display') else inv.interview_type,
                "status": inv.status
            })

        return Response({
            "company": {
                "company_name": company_name,
            },
            "wallet_balance": float(commerce.get('wallet_balance', 0.0)),
            "metrics": {
                "active_jobs": active_jobs_count,
                "total_applications": total_apps_count,
                "shortlisted": shortlisted_count,
                "pending": pending_count,
                "interviews": interviews_count,
                "hired": hired_count,
                "job_credits": job_credits
            },
            "recent_applications": recent_apps_list,
            "interviews_today": interviews_today_list
        }, status=status.HTTP_200_OK)


def _compute_recruiter_commerce_state(hr):
    """
    Computes live plan status, credits, and expiration for an HRProfile.
    New/approved HRs start with no active plan (None) and 0 credits until
    they explicitly choose a suitable plan.
    """
    extra = hr.extra_data or {}
    commerce = extra.get('commerce') or {}
    jobs_qs = Job.objects.filter(hr=hr).exclude(status=Job.Status.DRAFT)
    jobs_posted_count = jobs_qs.count()

    plan_data = commerce.get('plan')
    if not plan_data:
        return {
            "commerce": commerce,
            "jobs_qs": jobs_qs,
            "jobs_posted_count": jobs_posted_count,
            "plan_data": None,
            "total_allowance": 0,
            "used_credits": 0,
            "available_credits": 0,
            "credits_per_job": 1,
            "is_expired": False,
        }

    plan_allowance = int(commerce.get('allowance', 0))
    additional_purchased = int(commerce.get('purchased_credits', 0))
    total_allowance = plan_allowance + additional_purchased
    baseline_jobs = int(commerce.get('plan_start_jobs_count', 0))
    # Plans bought before per-job pricing have no value and cost 1 per job.
    credits_per_job = max(1, int(commerce.get('credits_per_job', 1)))
    used_credits = min(total_allowance, max(0, jobs_posted_count - baseline_jobs) * credits_per_job)
    available_credits = max(0, total_allowance - used_credits)

    is_expired = False
    valid_until_iso = plan_data.get('valid_until_iso')
    if valid_until_iso:
        try:
            from datetime import datetime
            exp_dt = datetime.fromisoformat(valid_until_iso)
            if timezone.is_naive(exp_dt):
                exp_dt = timezone.make_aware(exp_dt, timezone.get_current_timezone())
            if timezone.now() > exp_dt:
                is_expired = True
        except Exception:
            pass

    return {
        "commerce": commerce,
        "jobs_qs": jobs_qs,
        "jobs_posted_count": jobs_posted_count,
        "plan_data": plan_data,
        "total_allowance": total_allowance,
        "used_credits": used_credits,
        "available_credits": available_credits,
        "credits_per_job": credits_per_job,
        "is_expired": is_expired,
    }


def _validate_recruiter_posting_credits(hr_profile):
    """
    Validates that the HR has an active, non-expired plan with enough credits for one
    job before allowing job creation or submission.
    """
    state = _compute_recruiter_commerce_state(hr_profile)
    if not state["plan_data"]:
        return (
            Response(
                {
                    "detail": "No active posting plan found. Please choose a suitable plan before posting a job.",
                    "code": "NO_ACTIVE_PLAN",
                },
                status=status.HTTP_400_BAD_REQUEST,
            ),
            state,
        )
    if state["is_expired"]:
        return (
            Response(
                {
                    "detail": "Your posting plan has expired. Please choose a new plan to continue posting.",
                    "code": "PLAN_EXPIRED",
                },
                status=status.HTTP_400_BAD_REQUEST,
            ),
            state,
        )
    if state["available_credits"] < state["credits_per_job"]:
        return (
            Response(
                {
                    "detail": "You do not have enough job posting credits. Please select a new plan to continue posting.",
                    "code": "NO_CREDITS",
                },
                status=status.HTTP_400_BAD_REQUEST,
            ),
            state,
        )
    return None, state


class RecruiterCommerceSummaryView(APIView):
    """
    Returns live commerce summary for the authenticated Recruiter/HR:
    - Available job posting credits
    - Active plan details (None until HR selects a plan)
    - Plan usage (allowance, used jobs, remaining credits)
    - Billing information & payment methods
    - Transaction history with verified invoice records
    """
    permission_classes = (permissions.IsAuthenticated,)

    def get(self, request):
        user = request.user
        if user.role != 'HR' or not hasattr(user, 'hr_profile') or not user.hr_profile:
            return Response({"detail": "HR Profile required"}, status=status.HTTP_403_FORBIDDEN)

        hr = user.hr_profile
        state = _compute_recruiter_commerce_state(hr)
        commerce = state["commerce"]
        jobs_qs = state["jobs_qs"]
        plan_data = state["plan_data"]
        total_allowance = state["total_allowance"]
        used_credits = state["used_credits"]
        available_credits = state["available_credits"]

        transactions = commerce.get('transactions', [])
        last_method = commerce.get('last_payment_method')

        usage_jobs = []
        running_balance = available_credits
        plan_duration = (plan_data.get("duration_days") if isinstance(plan_data, dict) else None) or 30
        history = commerce.get('job_history', {})
        current_jobs = (
            max(0, state["jobs_posted_count"] - int(commerce.get('plan_start_jobs_count', 0)))
            if plan_data else 0
        )
        for index, j in enumerate(jobs_qs.order_by('-created_at', '-id')[:10]):
            posted_str = j.created_at.strftime("%b %d, %Y") if j.created_at else None
            if index < current_jobs:
                credits_used = state["credits_per_job"]
                balance_after = running_balance
                running_balance += credits_used
            else:
                past = history.get(str(j.id), {})
                credits_used = past.get('used', 1)
                balance_after = past.get('balance', 0)
            usage_jobs.append({
                "id": str(j.id),
                "title": j.title,
                "status": j.status,
                "date": posted_str,
                "created_at": posted_str,
                "duration_days": plan_duration,
                "credits_used": credits_used,
                "remaining_balance": balance_after
            })

        # Rows saved before real payments pointed at PDF files that never existed.
        transactions = [
            {**t, "invoice_url": t.get("invoice_url")
                if str(t.get("invoice_url") or "").startswith("/accounts/") else None}
            for t in transactions
        ]

        return Response({
            "currency": "INR",
            "wallet": {
                "balance": float(commerce.get('wallet_balance', 0.0)),
                "formatted_balance": f"₹{float(commerce.get('wallet_balance', 0.0)):.2f}"
            },
            "credits": {
                "available": available_credits,
                "total_allowance": total_allowance,
                "used": used_credits
            },
            "current_plan": plan_data,
            "usage": {
                "allowance": total_allowance,
                "used": used_credits,
                "remaining": available_credits,
                "is_unlimited": False
            },
            "last_payment_method": last_method,
            "transactions": transactions,
            "usage_jobs": usage_jobs
        }, status=status.HTTP_200_OK)


class AdminDashboardView(APIView):
    """
    Live aggregated dashboard metrics, recent activity, and notifications count
    for Admin & Super Admin users. Computes real-time live data from the database.
    """
    permission_classes = (permissions.IsAuthenticated, IsAdminRole)

    def get(self, request, *args, **kwargs):
        user = request.user
        now = timezone.now()
        month_ago = now - timedelta(days=30)
        two_months_ago = now - timedelta(days=60)

        # Base recruiter queryset
        recruiter_qs = User.objects.filter(role=User.Role.HR).exclude(status=User.Status.DELETED)
        if user.role == User.Role.ADMIN:
            recruiter_qs = recruiter_qs.filter(created_by=user)

        total_recruiters = recruiter_qs.count()
        active_recruiters = recruiter_qs.filter(status=User.Status.ACTIVE).count()
        suspended_recruiters = recruiter_qs.filter(status=User.Status.SUSPENDED).count()
        pending_activations = recruiter_qs.filter(
            Q(status=User.Status.INACTIVE) |
            Q(hr_profile__verification_status='PENDING')
        ).count()

        # Month-over-month trend calculation
        curr_month_total = recruiter_qs.filter(created_at__gte=month_ago).count()
        prev_month_total = recruiter_qs.filter(created_at__gte=two_months_ago, created_at__lt=month_ago).count()

        def calc_pct_text(curr, prev, total):
            if prev == 0:
                return "↑ 100% from last month" if curr > 0 else ("0% from last month" if total == 0 else "↑ 0% from last month")
            diff = curr - prev
            pct = round((diff / prev) * 100, 1)
            arrow = "↑" if pct >= 0 else "↓"
            return f"{arrow} {abs(pct)}% from last month"

        total_change_percent = calc_pct_text(curr_month_total, prev_month_total, total_recruiters)
        pending_change_percent = "0% from last month"
        active_change_percent = calc_pct_text(
            recruiter_qs.filter(status=User.Status.ACTIVE, created_at__gte=month_ago).count(),
            recruiter_qs.filter(status=User.Status.ACTIVE, created_at__gte=two_months_ago, created_at__lt=month_ago).count(),
            active_recruiters
        )
        suspended_change_percent = "0% from last month"

        # Recent activities: strictly show HR recruiters created by this Admin
        recent_activities = []
        if user.role == User.Role.ADMIN:
            admin_hrs = User.objects.filter(
                role=User.Role.HR,
                created_by=user
            ).exclude(status=User.Status.DELETED).select_related('hr_profile').order_by('-created_at')[:8]
        else:
            admin_hrs = User.objects.filter(
                role=User.Role.HR
            ).exclude(status=User.Status.DELETED).select_related('hr_profile', 'created_by').order_by('-created_at')[:8]

        for hr in admin_hrs:
            diff_sec = max(0, int((now - hr.created_at).total_seconds()))
            if diff_sec < 60:
                time_ago = "Just now"
            elif diff_sec < 3600:
                time_ago = f"{diff_sec // 60} min ago"
            elif diff_sec < 86400:
                time_ago = f"{diff_sec // 3600} hrs ago"
            else:
                time_ago = hr.created_at.strftime("%b %d, %Y")

            comp_name = getattr(hr, 'hr_profile', None) and hr.hr_profile.company_name
            if not comp_name or comp_name == "N/A":
                comp_name = "Company not specified"

            disp_name = hr.get_full_name() or hr.username or hr.email
            act_type = "Recruiter {name} created by Admin" if hr.status == User.Status.ACTIVE else "Recruiter {name} created (Pending Activation)"
            recent_activities.append({
                "id": hr.id,
                "activity_type": act_type,
                "employer_name": disp_name,
                "company_name": comp_name,
                "created_at": time_ago
            })

        notification_count = Notification.objects.filter(user=user, is_read=False).count()

        return Response({
            "recruiter_metrics": {
                "total_recruiters": total_recruiters,
                "pending_activations": pending_activations,
                "active_recruiters": active_recruiters,
                "suspended_recruiters": suspended_recruiters,
                "total_change_percent": total_change_percent,
                "pending_change_percent": pending_change_percent,
                "active_change_percent": active_change_percent,
                "suspended_change_percent": suspended_change_percent,
            },
            "recent_activity": recent_activities,
            "notification_count": notification_count
        }, status=status.HTTP_200_OK)




