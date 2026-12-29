"""
Which jobs fit what a candidate picked during onboarding (industry + specializations).

  specialization -> the job is in one of the candidate's chosen specializations
  industry       -> the job is somewhere in the candidate's chosen industry
  None           -> everything else (still shown, just listed after)

Today a candidate picks one industry. The reader below also accepts a list under
"industries", so allowing several industries later needs no change here.
"""
from django.db.models import Case, IntegerField, Q, Value, When

SPECIALIZATION = 'specialization'
INDUSTRY = 'industry'


def _picks(items):
    """(ids, lower-case titles) from a list of {id, title} choices."""
    ids, titles = set(), set()
    for item in items or []:
        if not isinstance(item, dict):
            continue
        raw_id = item.get('id')
        if str(raw_id).isdigit():
            ids.add(int(raw_id))
        title = str(item.get('title') or '').strip().lower()
        if title:
            titles.add(title)
    return ids, titles


def get_interests(user):
    """The candidate's saved choices, or None when there are none."""
    profile = getattr(user, 'candidate_profile', None) if user and user.is_authenticated else None
    return interests_of(profile)


def interests_of(profile):
    """The same, read straight from a candidate profile."""
    onboarding = (getattr(profile, 'extra_data', None) or {}).get('onboarding')
    if not isinstance(onboarding, dict):
        return None

    industries = list(onboarding.get('industries') or [])
    if isinstance(onboarding.get('industry'), dict):
        industries.append(onboarding['industry'])
    specializations = list(onboarding.get('specializations') or [])
    if isinstance(onboarding.get('specialization'), dict):
        specializations.append(onboarding['specialization'])

    industry_ids, industry_titles = _picks(industries)
    spec_ids, spec_titles = _picks(specializations)
    if not (industry_ids or industry_titles or spec_ids or spec_titles):
        return None
    return {
        'industry_ids': industry_ids, 'industry_titles': industry_titles,
        'spec_ids': spec_ids, 'spec_titles': spec_titles,
    }


def _spec_q(i):
    q = Q(pk__in=[])
    if i['spec_ids']:
        q |= Q(category_id__in=i['spec_ids'])
    for title in i['spec_titles']:
        q |= Q(category__name__iexact=title)
    return q


def _industry_q(i):
    q = Q(pk__in=[])
    if i['industry_ids']:
        q |= Q(category_id__in=i['industry_ids']) | Q(category__parent_id__in=i['industry_ids'])
    for title in i['industry_titles']:
        q |= Q(category__name__iexact=title) | Q(category__parent__name__iexact=title)
    return q


def annotate_interest(queryset, interests):
    """Adds interest_rank to the jobs: 2 specialization, 1 industry, 0 other."""
    return queryset.annotate(interest_rank=Case(
        When(_spec_q(interests), then=Value(2)),
        When(_industry_q(interests), then=Value(1)),
        default=Value(0),
        output_field=IntegerField(),
    ))


def interest_match(job, interests):
    """The label for one job, for the card badge."""
    if not interests or job.category_id is None:
        return None
    category = job.category
    names = {str(category.name or '').strip().lower()}
    parent = category.parent
    parent_names = {str(parent.name or '').strip().lower()} if parent else set()
    if category.id in interests['spec_ids'] or names & interests['spec_titles']:
        return SPECIALIZATION
    parent_id = category.parent_id
    if (
        category.id in interests['industry_ids'] or parent_id in interests['industry_ids']
        or (names | parent_names) & interests['industry_titles']
    ):
        return INDUSTRY
    return None
