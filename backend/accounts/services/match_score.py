"""
How well a candidate's profile fits a job, as a percentage.

Skills count for 60, experience for 25 and location for 15. A part with nothing
to compare is left out and the others are re-weighted. Without skills on both
sides there is no score at all: experience and location alone say too little.
"""
from datetime import date

SKILL_WEIGHT = 60
EXPERIENCE_WEIGHT = 25
LOCATION_WEIGHT = 15

STATE_LEVEL = ('STATE', 'STATE_DISTRICT')


def _clean(value):
    return str(value or '').strip().lower()


def _candidate_skills(profile):
    names = {_clean(cs.skill.name) for cs in profile.candidate_skills.all()}
    if not names:
        extra = profile.extra_data or {}
        names = {
            _clean(name)
            for name in (extra.get('programmingLanguages') or []) + (extra.get('technologies') or [])
        }
    names.discard('')
    return names


def _candidate_years(profile):
    if profile.experience_total:
        return profile.experience_total
    days = sum(
        max(0, ((exp.end_date or date.today()) - exp.start_date).days)
        for exp in profile.experiences.all() if exp.start_date
    )
    return days / 365


def _chain(location):
    seen = set()
    while location and location.id not in seen:
        seen.add(location.id)
        yield location
        location = location.parent


def _location_fit(job, profile):
    """1 for the same district or town, 0.5 for the same state only, None if unknown."""
    if job.work_mode and 'remote' in _clean(job.work_mode.name):
        return 1

    job_places, job_states = set(), set()
    for job_location in job.job_locations.all():
        for place in _chain(job_location.location):
            target = job_states if place.location_type in STATE_LEVEL else job_places
            target.add(_clean(place.name))

    places, states = {_clean(profile.city)}, {_clean(profile.state)}
    for place in _chain(profile.location):
        target = states if place.location_type in STATE_LEVEL else places
        target.add(_clean(place.name))
    places.discard('')
    states.discard('')

    if not (job_places or job_states) or not (places or states):
        return None
    if job_places & places:
        return 1
    if job_states & states:
        # A job posted for a whole state is a full match anywhere inside it.
        return 0.5 if job_places else 1
    return 0


def match_details(job, profile):
    """Why the score is what it is, or None when there is no score."""
    required = {}
    for job_skill in job.job_skills.all():
        required.setdefault(_clean(job_skill.skill.name), job_skill.skill.name.strip())
    offered = _candidate_skills(profile)
    if not required or not offered:
        return None

    fit = _location_fit(job, profile)
    return {
        'matched_skills': sorted((name for key, name in required.items() if key in offered), key=str.lower),
        'missing_skills': sorted((name for key, name in required.items() if key not in offered), key=str.lower),
        'required_years': float(job.experience_min or job.experience_required or 0),
        'candidate_years': round(float(_candidate_years(profile)), 1),
        'location_fit': None if fit is None else {1: 'MATCH', 0.5: 'SAME_STATE', 0: 'DIFFERENT'}[fit],
    }


def calculate_match_score(job, profile):
    """Return 0-100, or None when there is not enough data to compare."""
    required = {_clean(js.skill.name) for js in job.job_skills.all()}
    offered = _candidate_skills(profile)
    if not required or not offered:
        return None

    parts = [(SKILL_WEIGHT, len(required & offered) / len(required))]

    minimum = job.experience_min or job.experience_required or 0
    years = _candidate_years(profile)
    parts.append((EXPERIENCE_WEIGHT, min(1, years / minimum) if minimum else 1))

    location = _location_fit(job, profile)
    if location is not None:
        parts.append((LOCATION_WEIGHT, location))

    return round(100 * sum(w * fit for w, fit in parts) / sum(w for w, _ in parts))
