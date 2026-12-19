from .services.interview_reminders import check_soon


class InterviewReminderMiddleware:
    """
    Sends due interview reminders without a separate scheduler: any request
    nudges a throttled background check. A real cron hitting
    /accounts/internal/interview-reminders/ makes it exact.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        check_soon()
        return self.get_response(request)
