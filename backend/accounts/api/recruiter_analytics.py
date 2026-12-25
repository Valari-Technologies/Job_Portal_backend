"""Hiring analytics for a recruiter: views, funnel, time to hire and a trend.

Everything is counted from real rows (views, applications and their status
history). Nothing is estimated.
"""
from collections import defaultdict
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from django.db.models import Count, Min
from django.utils import timezone
from rest_framework import permissions, status
from rest_framework.response import Response
from rest_framework.views import APIView

from ..models import Application, ApplicationStatusHistory, HRProfile, Job, JobView
from .permissions import IsHRRole

IST = ZoneInfo('Asia/Kolkata')

RANGE_DAYS = {'7': 7, '30': 30, '90': 90, 'all': None}
WEEKLY_TREND_LIMIT_DAYS = 364

STAGES = [
    ('APPLIED', 'Applied'),
    ('UNDER_REVIEW', 'Under Review'),
    ('SHORTLISTED', 'Shortlisted'),
    ('INTERVIEW', 'Interview'),
    ('SELECTED', 'Selected'),
]
# How far along the hiring steps a status is. An accepted offer counts as selected.
STAGE_RANK = {'APPLIED': 0, 'UNDER_REVIEW': 1, 'SHORTLISTED': 2, 'INTERVIEW': 3, 'SELECTED': 4, 'ACCEPTED': 4}
HIRED_STATUSES = ('SELECTED', 'ACCEPTED')


def _percent(part, whole):
    return round(part * 100 / whole, 1) if whole else None


def _rate(applications, views):
    """Share of viewers who applied. Unknown when views were not counted yet."""
    if not views or applications > views:
        return None
    return _percent(applications, views)


class RecruiterAnalyticsView(APIView):
    permission_classes = (permissions.IsAuthenticated, IsHRRole)

    def get(self, request):
        range_key = str(request.query_params.get('range', '30')).lower()
        if range_key not in RANGE_DAYS:
            return Response({'detail': 'range must be 7, 30, 90 or all.'}, status=status.HTTP_400_BAD_REQUEST)
        days = RANGE_DAYS[range_key]

        hr, _ = HRProfile.objects.get_or_create(user=request.user)
        jobs = list(Job.objects.filter(hr=hr).exclude(status=Job.Status.DRAFT).order_by('-created_at'))
        job_ids = [job.id for job in jobs]

        focus_id = request.query_params.get('job_id')
        if focus_id not in (None, '', 'ALL'):
            if not str(focus_id).isdigit() or int(focus_id) not in job_ids:
                return Response({'detail': 'Job not found.'}, status=status.HTTP_404_NOT_FOUND)
            focus_id = int(focus_id)
        else:
            focus_id = None

        today = timezone.now().astimezone(IST).date()
        start_date = today - timedelta(days=days - 1) if days else None
        start_dt = datetime.combine(start_date, time.min, tzinfo=IST) if start_date else None

        # ---- applications in range, with how far each one got
        apps_qs = Application.objects.filter(job_id__in=job_ids)
        if start_dt:
            apps_qs = apps_qs.filter(applied_at__gte=start_dt)
        apps = list(apps_qs.values('id', 'job_id', 'status', 'applied_at'))

        history = defaultdict(list)
        for row in ApplicationStatusHistory.objects.filter(
            application_id__in=[a['id'] for a in apps]
        ).values('application_id', 'status', 'created_at'):
            history[row['application_id']].append(row)

        per_job = defaultdict(lambda: {'applications': 0, 'shortlisted': 0, 'selected': 0})
        funnel_counts = [0] * len(STAGES)
        rejected = withdrawn = hired = 0
        hire_days = []
        trend_apps = defaultdict(int)

        for app in apps:
            rows = history.get(app['id'], [])
            # Furthest step it ever reached: rejected or withdrawn ones keep the step they got to.
            statuses_seen = [app['status']] + [r['status'] for r in rows]
            reached = max([0] + [STAGE_RANK[st] for st in statuses_seen if st in STAGE_RANK])
            job_row = per_job[app['job_id']]
            job_row['applications'] += 1
            job_row['shortlisted'] += reached >= 2
            job_row['selected'] += reached >= 4

            in_focus = focus_id is None or app['job_id'] == focus_id
            if not in_focus:
                continue
            for index in range(reached + 1):
                funnel_counts[index] += 1
            rejected += app['status'] == 'REJECTED'
            withdrawn += app['status'] == 'WITHDRAWN'
            trend_apps[app['applied_at'].astimezone(IST).date()] += 1

            # Counted on where they are now: a declined or withdrawn offer is not a hire.
            if app['status'] in HIRED_STATUSES:
                hired += 1
                hired_at = min((r['created_at'] for r in rows if r['status'] in HIRED_STATUSES), default=None)
                if hired_at:
                    hire_days.append(max(0.0, (hired_at - app['applied_at']).total_seconds() / 86400))

        # ---- views in range
        views_qs = JobView.objects.filter(job_id__in=job_ids)
        if start_date:
            views_qs = views_qs.filter(day__gte=start_date)
        views_by_job = dict(views_qs.values_list('job_id').annotate(total=Count('id')))
        trend_views = defaultdict(int)
        for day, total in views_qs.filter(
            **({'job_id': focus_id} if focus_id else {})
        ).values_list('day').annotate(total=Count('id')):
            trend_views[day] += total
        total_views = sum(count for job_id, count in views_by_job.items() if focus_id in (None, job_id))

        # ---- funnel
        applied_total = funnel_counts[0]
        funnel = []
        for index, (key, label) in enumerate(STAGES):
            previous = funnel_counts[index - 1] if index else None
            funnel.append({
                'key': key,
                'label': label,
                'count': funnel_counts[index],
                'percent_of_applied': _percent(funnel_counts[index], applied_total),
                'dropped_from_previous': (previous - funnel_counts[index]) if previous is not None else None,
            })

        # ---- trend (daily for short ranges, weekly for long ones)
        weekly = range_key in ('90', 'all')
        if range_key == 'all':
            trend_start = today - timedelta(days=WEEKLY_TREND_LIMIT_DAYS)
        else:
            trend_start = start_date

        def bucket(day):
            return day - timedelta(days=day.weekday()) if weekly else day

        first_bucket = bucket(trend_start)
        trend_map = defaultdict(lambda: {'views': 0, 'applications': 0})
        for day, count in trend_views.items():
            if bucket(day) >= first_bucket:
                trend_map[bucket(day)]['views'] += count
        for day, count in trend_apps.items():
            if bucket(day) >= first_bucket:
                trend_map[bucket(day)]['applications'] += count
        trend = []
        cursor = first_bucket
        step = timedelta(days=7 if weekly else 1)
        while cursor <= today:
            trend.append({'date': cursor.isoformat(), **trend_map.get(cursor, {'views': 0, 'applications': 0})})
            cursor += step

        # ---- job-by-job comparison (always every job, so they can be compared)
        job_rows = []
        for job in jobs:
            counts = per_job.get(job.id) or {'applications': 0, 'shortlisted': 0, 'selected': 0}
            views = views_by_job.get(job.id, 0)
            job_rows.append({
                'id': job.id,
                'title': job.title,
                'status': job.status,
                'views': views,
                'applications': counts['applications'],
                'shortlisted': counts['shortlisted'],
                'selected': counts['selected'],
                'view_to_apply_rate': _rate(counts['applications'], views),
            })
        job_rows.sort(key=lambda row: (-row['applications'], -row['views'], row['title'].lower()))

        tracking_since = JobView.objects.aggregate(first=Min('created_at'))['first']

        return Response({
            'range': range_key,
            'job_id': focus_id,
            'summary': {
                'views': total_views,
                'applications': applied_total,
                'shortlisted': funnel_counts[2],
                'hired': hired,
                'view_to_apply_rate': _rate(applied_total, total_views),
                'average_days_to_hire': round(sum(hire_days) / len(hire_days), 1) if hire_days else None,
                'hires_measured': len(hire_days),
            },
            'funnel': funnel,
            'rejected': rejected,
            'withdrawn': withdrawn,
            'trend': trend,
            'trend_granularity': 'week' if weekly else 'day',
            'jobs': job_rows,
            'views_tracked_since': tracking_since.astimezone(IST).date().isoformat() if tracking_since else None,
        })
