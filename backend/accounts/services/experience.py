"""Turns the free-text period a candidate types ("Jan 2022 - Present") into dates."""
import re
from datetime import date

MONTHS = {m: i for i, m in enumerate(
    ('jan', 'feb', 'mar', 'apr', 'may', 'jun', 'jul', 'aug', 'sep', 'oct', 'nov', 'dec'), 1)}
POINT = re.compile(r'(?:\b([a-z]{3})[a-z]*\.?\s*,?\s*)?\b((?:19|20)\d{2})\b|\b(present|current|now|till date)\b')


def parse_period(text):
    """(start_date, end_date, is_current). Anything that cannot be read is None."""
    points = []
    for month, year, present in POINT.findall(str(text or '').lower()):
        points.append('now' if present else date(int(year), MONTHS.get(month, 1), 1))
    if not points or points[0] == 'now':
        return None, None, False
    end = points[1] if len(points) > 1 else None
    if end == 'now':
        return points[0], None, True
    if end and end < points[0]:
        end = None
    return points[0], end, False


def total_years(profile):
    """
    Years of work experience. Overlapping jobs are counted once. A job with a
    start but no end counts only when it is marked as the current one.
    Returns None when nothing is known.
    """
    if profile.experience_total:
        return float(profile.experience_total)
    today = date.today()
    spans = []
    for exp in profile.experiences.all():
        end = today if exp.is_current else exp.end_date
        if exp.start_date and end and end > exp.start_date:
            spans.append((exp.start_date, min(end, today)))
    if not spans:
        return None
    days, reached = 0, date.min
    for start, end in sorted(spans):
        if end > reached:
            days += (end - max(start, reached)).days
            reached = end
    return round(days / 365, 1)
