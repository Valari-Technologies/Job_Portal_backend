from django.urls import path
from rest_framework_simplejwt.views import TokenRefreshView
from .candidate_ai_copilot import CandidateAICopilotChatView, CandidateFitNoteDraftView, CandidateMockInterviewView, CandidateApplyPlanRunView
from .candidate_ai_resume import CandidateAIResumeAnalyzeView, CandidateAIResumeSaveTailoredView
from .views import (
    CandidateRegisterView,
    AdminCreateUserView,
    AdminListView,
    AdminEmailChangeRequestView,
    SuperAdminUpdateAdminEmailView,
    GoogleLoginView,
    CustomTokenObtainPairView,
    UserProfileView,
    ChangePasswordView,
    LogoutOtherDevicesView,
    AccountDeleteView,
    AdminSettingsView,
    CurrentUserMeView,
    EmployerProfileView,
    PasswordResetRequestView,
    PasswordResetConfirmView,
    LocationListView,
    EmployerListView,
    AdminUpdateEmployerDetailView,
    CandidateListView,
    AuditEventListView,
    SecurityPostureView,
    AccessReviewsView,
    UserStatusUpdateView,
    EmployerVerificationDecisionView,
    EmployerVerificationQueueView,
    EmployerSubmitVerificationView,
    JobReviewDecisionView,
    JobReviewQueueView,
    EmployerJobSubmitView,
    JobCategoryAdminListView,
    JobCategoryAdminDetailView,
    JobCategoryStatusUpdateView,
    SkillAdminListView,
    SkillAdminDetailView,
    SkillStatusUpdateView,
    SkillMergeView,
    EmployerVerificationActivityView,
    JobReviewActivityView,
    JobCategoryPublicListView,
    SkillPublicListView,
    NotificationListView,
    NotificationMarkReadView,
    NotificationMarkAllReadView,
    NotificationUnreadCountView,
    AdminBroadcastNotificationView,
    NotificationDeleteView,
    NotificationClearAllView,
    JobReportCreateView,
    JobReportAdminListView,
    JobReportDecisionView,
    CandidateProfileDetailView,
    CandidateProfilePhotoUploadView,
    CandidateResumeListView,
    CandidateResumeSetDefaultView,
    CandidateResumeDeleteView,
    CandidateResumeFileView,
    CandidateJobListView,
    CandidateJobDetailView,
    CandidateToggleSavedJobView,
    CandidateSavedJobListView,
    CandidateApplicationListView,
    CandidateApplicationSummaryView,
    CandidateApplicationDetailView,
    CandidateApplicationWithdrawView,
    CandidateInterviewListView,
    CandidateInterviewSummaryView,
    CandidateInterviewRescheduleView,
    CandidateDashboardView,
    PublicCompanyListView,
    RecruiterApplicationListView,
    RecruiterApplicationStatusUpdateView,
    RecruiterApplicationScheduleInterviewView,
    RecruiterApplicationSendMessageView,
    RecruiterInterviewListView,
    RecruiterInterviewDetailUpdateView,
    RecruiterInterviewBulkActionView,
    RecruiterJobListView,
    RecruiterDashboardView,
    RecruiterCommerceSummaryView,
    AdminAnalyticsView,
    AdminDeleteCandidateView,
    AdminCandidateActionView,
    AdminGlobalSearchView,
    AdminDashboardView,
)

from .payments import (
    RazorpayCreateOrderView,
    RazorpayVerifyPaymentView,
    RazorpayWebhookView,
    RecruiterInvoiceDownloadView,
    PostingPlansView,
)

from .recruiter_jobs import RecruiterJobCloseView, RecruiterJobDetailView
from .recruiter_applications import (
    RecruiterApplicationBulkStatusView, RecruiterApplicationExportView, RecruiterApplicationNoteView,
)
from .recruiter_settings import RecruiterNotificationPreferencesView
from .recruiter_analytics import RecruiterAnalyticsView
from .two_factor import (
    TwoFactorDisableView, TwoFactorEnableView, TwoFactorSetupView, TwoFactorView,
)

from .engagement import (
    RecruiterThreadView, CandidateThreadView, RecruiterUnreadMessagesView, RecruiterBulkMessageView,
    RecruiterInterviewSlotsView, RecruiterInterviewSlotsRemindView, CandidateEngagementView, CandidateBookSlotView,
    JobTemplateListView, JobTemplateDetailView,
)
from .resume_score import CandidateResumeScoreView
from .candidate_search import CandidateSearchView, CandidateContactView, CandidateVisibilityView, JobSuggestionsView
from .talent_pool import TalentFolderListView, TalentFolderDetailView, SavedCandidateView
from .interview_reminders import InterviewReminderRunView
from .offers import RecruiterOfferView, CandidateOfferRespondView
from .feedback import RecruiterFeedbackView, RecruiterFeedbackDeleteView
from .job_alerts import CandidateJobAlertView
from .candidate_job_extras import CandidateSimilarJobsView
from .candidate_company import CandidateCompanyView, CandidateProfileTipsView
from .saved_replies import SavedReplyListView, SavedReplyDetailView
from .job_ai import RecruiterJobDraftAIView

from .employer_deletion import (
    EmployerDeletionDecisionView,
    EmployerDeletionRequestListView,
    EmployerDeletionRequestView,
)

urlpatterns = [
    path('admin/analytics/', AdminAnalyticsView.as_view(), name='admin_analytics'),
    path('companies/public/', PublicCompanyListView.as_view(), name='public_company_list'),
    path(
        'register/candidate/',
        CandidateRegisterView.as_view(),
        name='register_candidate'
    ),
    path(
        'admin/create-user/',
        AdminCreateUserView.as_view(),
        name='admin_create_user'
    ),
    path(
        'admins/',
        AdminListView.as_view(),
        name='admin_list'
    ),
    path(
        'google/',
        GoogleLoginView.as_view(),
        name='google_login'
    ),
    path(
        'login/',
        CustomTokenObtainPairView.as_view(),
        name='token_obtain_pair'
    ),
    path(
        'token/refresh/',
        TokenRefreshView.as_view(),
        name='token_refresh'
    ),
    path(
        'profile/',
        UserProfileView.as_view(),
        name='user_profile'
    ),
    path(
        'me/',
        CurrentUserMeView.as_view(),
        name='current_user_me'
    ),
    path(
        'employer/profile/',
        EmployerProfileView.as_view(),
        name='employer_profile'
    ),
    path(
        'employer/notification-preferences/',
        RecruiterNotificationPreferencesView.as_view(),
        name='employer_notification_preferences'
    ),
    path(
        'logout-other-devices/',
        LogoutOtherDevicesView.as_view(),
        name='logout_other_devices'
    ),
    path(
        'change-password/',
        ChangePasswordView.as_view(),
        name='change_password'
    ),
    path(
        'delete-account/',
        AccountDeleteView.as_view(),
        name='delete_account'
    ),
    path(
        'admin/settings/',
        AdminSettingsView.as_view(),
        name='admin_settings'
    ),
    path(
        'password-reset/',
        PasswordResetRequestView.as_view(),
        name='password_reset_request'
    ),
    path(
        'password-reset/confirm/',
        PasswordResetConfirmView.as_view(),
        name='password_reset_confirm'
    ),
    path(
        'candidates/',
        CandidateListView.as_view(),
        name='candidate_list'
    ),
    path(
        'employers/',
        EmployerListView.as_view(),
        name='employer_list'
    ),
    path(
        'admin/employers/<int:user_id>/',
        AdminUpdateEmployerDetailView.as_view(),
        name='admin_employer_detail_update'
    ),
    path(
        'admin/request-email-change/',
        AdminEmailChangeRequestView.as_view(),
        name='admin_request_email_change'
    ),
    path(
        'super-admin/admins/<int:user_id>/email/',
        SuperAdminUpdateAdminEmailView.as_view(),
        name='super_admin_update_admin_email'
    ),
    path(
        'locations/',
        LocationListView.as_view(),
        name='location_list'
    ),
    path(
        'admin/audit-events/',
        AuditEventListView.as_view(),
        name='admin_audit_events'
    ),
    path(
        'admin/security-posture/',
        SecurityPostureView.as_view(),
        name='admin_security_posture'
    ),
    path(
        'admin/access-reviews/',
        AccessReviewsView.as_view(),
        name='admin_access_reviews'
    ),
    path(
        'admin/candidates/<int:user_id>/',
        AdminDeleteCandidateView.as_view(),
        name='admin_candidate_delete'
    ),
    path(
        'admin/candidates/<int:candidate_id>/action/',
        AdminCandidateActionView.as_view(),
        name='admin_candidate_action'
    ),
    path(
        'admin/search/',
        AdminGlobalSearchView.as_view(),
        name='admin_global_search'
    ),
    path(
        'admin/users/<int:user_id>/status/',
        UserStatusUpdateView.as_view(),
        name='admin_user_status_update'
    ),
    path(
        'admin/employer-verifications/activity/',
        EmployerVerificationActivityView.as_view(),
        name='admin_employer_verification_activity'
    ),
    path(
        'admin/job-reviews/activity/',
        JobReviewActivityView.as_view(),
        name='admin_job_review_activity'
    ),
    path(
        'admin/employer-verifications/',
        EmployerVerificationQueueView.as_view(),
        name='admin_employer_verification_queue'
    ),
    path(
        'admin/employers/verification-queue/',
        EmployerVerificationQueueView.as_view(),
        name='admin_employer_verification_queue_alias'
    ),
    path(
        'admin/employers/<int:employer_id>/verify/',
        EmployerVerificationDecisionView.as_view(),
        name='admin_employer_verify_decision'
    ),
    path(
        'employer/submit-verification/',
        EmployerSubmitVerificationView.as_view(),
        name='employer_submit_verification'
    ),
    path(
        'admin/job-reviews/',
        JobReviewQueueView.as_view(),
        name='admin_job_review_queue'
    ),
    path(
        'admin/jobs/review-queue/',
        JobReviewQueueView.as_view(),
        name='admin_job_review_queue_alias'
    ),
    path(
        'admin/jobs/<int:job_id>/review/',
        JobReviewDecisionView.as_view(),
        name='admin_job_review_decision'
    ),
    path(
        'employer/jobs/<int:job_id>/submit/',
        EmployerJobSubmitView.as_view(),
        name='employer_job_submit'
    ),
    path(
        'admin/categories/',
        JobCategoryAdminListView.as_view(),
        name='admin_categories_list'
    ),
    path(
        'admin/categories/<int:pk>/',
        JobCategoryAdminDetailView.as_view(),
        name='admin_categories_detail'
    ),
    path(
        'admin/categories/<int:pk>/status/',
        JobCategoryStatusUpdateView.as_view(),
        name='admin_categories_status'
    ),
    path(
        'admin/skills/',
        SkillAdminListView.as_view(),
        name='admin_skills_list'
    ),
    path(
        'admin/skills/<int:pk>/',
        SkillAdminDetailView.as_view(),
        name='admin_skills_detail'
    ),
    path(
        'admin/skills/<int:pk>/merge/',
        SkillMergeView.as_view(),
        name='admin_skills_merge'
    ),
    path(
        'admin/skills/<int:pk>/status/',
        SkillStatusUpdateView.as_view(),
        name='admin_skills_status'
    ),
    path(
        'job-categories/',
        JobCategoryPublicListView.as_view(),
        name='public_categories_list'
    ),
    path(
        'skills/',
        SkillPublicListView.as_view(),
        name='public_skills_list'
    ),

    # Notifications
    path(
        'notifications/',
        NotificationListView.as_view(),
        name='notification_list'
    ),
    path(
        'notifications/<int:pk>/mark-read/',
        NotificationMarkReadView.as_view(),
        name='notification_mark_read'
    ),
    path(
        'notifications/mark-all-read/',
        NotificationMarkAllReadView.as_view(),
        name='notification_mark_all_read'
    ),
    path(
        'notifications/unread-count/',
        NotificationUnreadCountView.as_view(),
        name='notification_unread_count'
    ),
    path(
        'admin/notifications/',
        NotificationListView.as_view(),
        name='admin_notifications_list'
    ),
    path(
        'admin/notifications/broadcast/',
        AdminBroadcastNotificationView.as_view(),
        name='admin_notifications_broadcast'
    ),
    path(
        'notifications/<int:pk>/delete/',
        NotificationDeleteView.as_view(),
        name='notification_delete'
    ),
    path(
        'notifications/clear-all/',
        NotificationClearAllView.as_view(),
        name='notification_clear_all'
    ),

    # Job Reports
    path(
        'job-reports/',
        JobReportCreateView.as_view(),
        name='job_report_create'
    ),
    path(
        'admin/reports/',
        JobReportAdminListView.as_view(),
        name='admin_reports_list'
    ),
    path(
        'admin/reports/<int:report_id>/decision/',
        JobReportDecisionView.as_view(),
        name='admin_report_decision'
    ),

    # Candidate Portal API Endpoints
    path('candidate/profile/', CandidateProfileDetailView.as_view(), name='candidate_profile_detail'),
    path('candidate/profile/photo/', CandidateProfilePhotoUploadView.as_view(), name='candidate_profile_photo'),
    path('candidate/resumes/', CandidateResumeListView.as_view(), name='candidate_resume_list'),
    path('candidate/resumes/score/', CandidateResumeScoreView.as_view(), name='candidate_resume_score'),
    path('candidate/resumes/<int:pk>/set-default/', CandidateResumeSetDefaultView.as_view(), name='candidate_resume_set_default'),
    path('candidate/resumes/<int:pk>/file/', CandidateResumeFileView.as_view(), name='candidate_resume_file'),
    path('candidate/resumes/<int:pk>/', CandidateResumeDeleteView.as_view(), name='candidate_resume_delete'),
    path('candidate/jobs/', CandidateJobListView.as_view(), name='candidate_job_list'),
    path('candidate/jobs/<int:pk>/', CandidateJobDetailView.as_view(), name='candidate_job_detail'),
    path('candidate/jobs/<int:pk>/similar/', CandidateSimilarJobsView.as_view(), name='candidate_job_similar'),
    path('candidate/jobs/<int:pk>/save/', CandidateToggleSavedJobView.as_view(), name='candidate_job_save_toggle'),
    path('candidate/saved-jobs/', CandidateSavedJobListView.as_view(), name='candidate_saved_job_list'),
    path('candidate/applications/', CandidateApplicationListView.as_view(), name='candidate_application_list'),
    path('candidate/applications/submit/', CandidateApplicationListView.as_view(), name='candidate_application_submit'),
    path('candidate/applications/summary/', CandidateApplicationSummaryView.as_view(), name='candidate_application_summary'),
    path('candidate/applications/<int:pk>/', CandidateApplicationDetailView.as_view(), name='candidate_application_detail'),
    path('candidate/applications/<int:pk>/withdraw/', CandidateApplicationWithdrawView.as_view(), name='candidate_application_withdraw'),
    path('candidate/interviews/', CandidateInterviewListView.as_view(), name='candidate_interview_list'),
    path('candidate/interviews/summary/', CandidateInterviewSummaryView.as_view(), name='candidate_interview_summary'),
    path('candidate/interviews/<int:pk>/reschedule/', CandidateInterviewRescheduleView.as_view(), name='candidate_interview_reschedule'),
    path('candidate/dashboard/', CandidateDashboardView.as_view(), name='candidate_dashboard'),
    path('candidate/ai-copilot/chat/', CandidateAICopilotChatView.as_view(), name='candidate_ai_copilot_chat'),
    path('candidate/ai-copilot/fit-note/', CandidateFitNoteDraftView.as_view(), name='candidate_fit_note_draft'),
    path('candidate/ai-copilot/apply-plan/run/', CandidateApplyPlanRunView.as_view(), name='candidate_apply_plan_run'),
    path('candidate/ai-copilot/mock-interview/', CandidateMockInterviewView.as_view(), name='candidate_mock_interview'),
    path('candidate/ai-resume/analyze/', CandidateAIResumeAnalyzeView.as_view(), name='candidate_ai_resume_analyze'),
    path('candidate/ai-resume/save-tailored/', CandidateAIResumeSaveTailoredView.as_view(), name='candidate_ai_resume_save_tailored'),

    # Recruiter Applications Endpoints
    path('recruiter/applications/', RecruiterApplicationListView.as_view(), name='recruiter_applications_list'),
    path('recruiter/applications/export/', RecruiterApplicationExportView.as_view(), name='recruiter_application_export'),
    path('recruiter/applications/bulk-status/', RecruiterApplicationBulkStatusView.as_view(), name='recruiter_application_bulk_status'),
    path('recruiter/applications/<int:pk>/notes/', RecruiterApplicationNoteView.as_view(), name='recruiter_application_notes'),
    path('recruiter/applications/<int:pk>/status/', RecruiterApplicationStatusUpdateView.as_view(), name='recruiter_application_status_update'),
    path('recruiter/applications/<int:pk>/interview/', RecruiterApplicationScheduleInterviewView.as_view(), name='recruiter_application_schedule_interview'),
    path('recruiter/applications/<int:pk>/message/', RecruiterApplicationSendMessageView.as_view(), name='recruiter_application_send_message'),
    path('recruiter/interviews/', RecruiterInterviewListView.as_view(), name='recruiter_interviews_list'),
    path('recruiter/interviews/bulk-action/', RecruiterInterviewBulkActionView.as_view(), name='recruiter_interviews_bulk_action'),
    path('recruiter/interviews/<int:pk>/', RecruiterInterviewDetailUpdateView.as_view(), name='recruiter_interview_detail_update'),
    path('recruiter/jobs/', RecruiterJobListView.as_view(), name='recruiter_jobs_list_create'),
    path('recruiter/jobs/<int:pk>/', RecruiterJobDetailView.as_view(), name='recruiter_job_detail'),
    path('recruiter/jobs/<int:pk>/close/', RecruiterJobCloseView.as_view(), name='recruiter_job_close'),
    path('recruiter/jobs/<int:pk>/suggestions/', JobSuggestionsView.as_view(), name='job_suggestions'),
    path('recruiter/dashboard/', RecruiterDashboardView.as_view(), name='recruiter_dashboard'),
    path('recruiter/analytics/', RecruiterAnalyticsView.as_view(), name='recruiter_analytics'),
    path('recruiter/applications/<int:pk>/messages/', RecruiterThreadView.as_view(), name='recruiter_thread'),
    path('recruiter/applications/<int:pk>/slots/', RecruiterInterviewSlotsView.as_view(), name='recruiter_slots'),
    path('recruiter/applications/<int:pk>/slots/remind/', RecruiterInterviewSlotsRemindView.as_view(), name='recruiter_slots_remind'),
    path('recruiter/applications/bulk-message/', RecruiterBulkMessageView.as_view(), name='recruiter_bulk_message'),
    path('recruiter/messages/unread/', RecruiterUnreadMessagesView.as_view(), name='recruiter_unread_messages'),
    path('recruiter/candidate-search/', CandidateSearchView.as_view(), name='candidate_search'),
    path('recruiter/candidate-search/<int:pk>/contact/', CandidateContactView.as_view(), name='candidate_contact'),
    path('recruiter/applications/<int:pk>/offer/', RecruiterOfferView.as_view(), name='recruiter_offer'),
    path('candidate/offers/<int:pk>/respond/', CandidateOfferRespondView.as_view(), name='candidate_offer_respond'),
    path('recruiter/applications/<int:pk>/feedback/', RecruiterFeedbackView.as_view(), name='recruiter_feedback'),
    path('recruiter/feedback/<int:pk>/', RecruiterFeedbackDeleteView.as_view(), name='recruiter_feedback_delete'),
    path('recruiter/jobs/ai-draft/', RecruiterJobDraftAIView.as_view(), name='recruiter_job_ai_draft'),
    path('candidate/job-alerts/', CandidateJobAlertView.as_view(), name='candidate_job_alerts'),
    path('recruiter/talent-folders/', TalentFolderListView.as_view(), name='talent_folders'),
    path('recruiter/talent-folders/<int:pk>/', TalentFolderDetailView.as_view(), name='talent_folder_detail'),
    path('recruiter/saved-candidates/<int:pk>/', SavedCandidateView.as_view(), name='saved_candidate'),
    path('internal/interview-reminders/', InterviewReminderRunView.as_view(), name='interview_reminders_run'),
    path('recruiter/saved-replies/', SavedReplyListView.as_view(), name='saved_replies'),
    path('recruiter/saved-replies/<int:pk>/', SavedReplyDetailView.as_view(), name='saved_reply_detail'),
    path('recruiter/job-templates/', JobTemplateListView.as_view(), name='job_templates'),
    path('recruiter/job-templates/<int:pk>/', JobTemplateDetailView.as_view(), name='job_template_detail'),
    path('candidate/applications/<int:pk>/messages/', CandidateThreadView.as_view(), name='candidate_thread'),
    path('candidate/engagement/', CandidateEngagementView.as_view(), name='candidate_engagement'),
    path('candidate/interview-slots/<int:pk>/book/', CandidateBookSlotView.as_view(), name='candidate_book_slot'),
    path('candidate/visibility/', CandidateVisibilityView.as_view(), name='candidate_visibility'),
    path('candidate/companies/<int:pk>/', CandidateCompanyView.as_view(), name='candidate_company'),
    path('candidate/profile-tips/', CandidateProfileTipsView.as_view(), name='candidate_profile_tips'),
    path('recruiter/commerce/plans/', PostingPlansView.as_view(), name='posting_plans'),
    path('2fa/', TwoFactorView.as_view(), name='two_factor'),
    path('2fa/setup/', TwoFactorSetupView.as_view(), name='two_factor_setup'),
    path('2fa/enable/', TwoFactorEnableView.as_view(), name='two_factor_enable'),
    path('2fa/disable/', TwoFactorDisableView.as_view(), name='two_factor_disable'),
    path('admin/dashboard/', AdminDashboardView.as_view(), name='admin_dashboard'),
    path('recruiter/commerce-summary/', RecruiterCommerceSummaryView.as_view(), name='recruiter_commerce_summary'),
    path('recruiter/commerce/razorpay/order/', RazorpayCreateOrderView.as_view(), name='razorpay_create_order'),
    path('recruiter/commerce/razorpay/verify/', RazorpayVerifyPaymentView.as_view(), name='razorpay_verify_payment'),
    path('recruiter/commerce/razorpay/webhook/', RazorpayWebhookView.as_view(), name='razorpay_webhook'),
    path('recruiter/commerce/invoices/<int:pk>/', RecruiterInvoiceDownloadView.as_view(), name='recruiter_invoice_download'),

    # An Admin asks, the Super Admin decides.
    path('admin/employers/<int:user_id>/delete-request/', EmployerDeletionRequestView.as_view(), name='employer_delete_request'),
    path('admin/deletion-requests/', EmployerDeletionRequestListView.as_view(), name='deletion_requests'),
    path('admin/deletion-requests/<int:pk>/decision/', EmployerDeletionDecisionView.as_view(), name='deletion_request_decision'),
]
