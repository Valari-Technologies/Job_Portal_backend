from django.core.management.base import BaseCommand

from accounts.api.offers import expire_overdue_offers
from accounts.services.interview_reminders import send_due_reminders
from accounts.services.job_alerts import send_job_alerts


class Command(BaseCommand):
    help = "Send reminders for interviews starting within 24 hours."

    def handle(self, *args, **options):
        self.stdout.write(f"Reminded {send_due_reminders()} interview(s).")
        self.stdout.write(f"Expired {expire_overdue_offers()} offer(s).")
        self.stdout.write(f"Sent {send_job_alerts()} job alert(s).")
