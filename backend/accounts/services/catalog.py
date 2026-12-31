"""
Shared rules for the three catalogs that people extend by typing: industries, job
categories (specializations) and skills.

A new name typed by an employer is saved straight away and becomes available to everyone,
the same way locations work. These helpers keep that list clean:

* the same name written differently ("java", "Java ", "Node.js", "NodeJS") is one entry;
* junk (sentences, symbols only, huge text) is refused with a clear message.
"""
import re

from django.db import transaction

from ..models import JobCategory, Skill

SKILL_MAX_LENGTH = 40
SKILL_MAX_WORDS = 4
LABEL_MAX_LENGTH = 60
MAX_SKILLS_PER_LIST = 30

# Letters, digits, spaces and the few symbols real skills use (C++, C#, Node.js, UI/UX, R&D).
_SKILL_ALLOWED = re.compile(r"^[\w .+#/&()'\-]+$", re.UNICODE)
_ONE_LETTER_SKILLS = {'c', 'r'}


class CatalogError(ValueError):
    """A typed name cannot be used. The message is meant for the person who typed it."""


def squash(text):
    return re.sub(r'\s+', ' ', str(text or '')).strip()


def match_key(name):
    """Two names with the same key are the same thing (case, spaces, dots, dashes ignored)."""
    return re.sub(r'[\s.\-_/]+', '', squash(name).lower())


def clean_skill_name(raw):
    name = squash(raw)
    if not name:
        raise CatalogError('A skill cannot be empty.')
    if len(name) > SKILL_MAX_LENGTH:
        raise CatalogError(f'"{name[:20]}…" is too long. A skill should be a short name (up to {SKILL_MAX_LENGTH} characters).')
    if not re.search(r'[^\W\d_]', name, re.UNICODE):
        raise CatalogError(f'"{name}" is not a valid skill. It must contain letters.')
    if len(name) == 1 and name.lower() not in _ONE_LETTER_SKILLS:
        raise CatalogError(f'"{name}" is too short to be a skill.')
    if not _SKILL_ALLOWED.match(name):
        raise CatalogError(f'"{name}" has characters that a skill name cannot contain.')
    if len(name.split(' ')) > SKILL_MAX_WORDS:
        raise CatalogError(f'"{name}" looks like a sentence. Add one skill at a time, as a short name.')
    return name


def clean_skill_list(raw_list):
    """Cleans a list typed by a person. Returns the names without repeats (case ignored)."""
    if raw_list is None:
        return []
    if not isinstance(raw_list, (list, tuple)):
        raise CatalogError('Skills must be a list.')
    if len(raw_list) > MAX_SKILLS_PER_LIST * 2:
        raise CatalogError(f'Please add at most {MAX_SKILLS_PER_LIST} skills.')
    cleaned, seen = [], set()
    for item in raw_list:
        if not squash(item):
            continue
        name = clean_skill_name(item)
        key = match_key(name)
        if key not in seen:
            seen.add(key)
            cleaned.append(name)
    if len(cleaned) > MAX_SKILLS_PER_LIST:
        raise CatalogError(f'Please add at most {MAX_SKILLS_PER_LIST} skills.')
    return cleaned


def clean_label(raw, what):
    name = squash(raw)
    if not name:
        return ''
    if len(name) > LABEL_MAX_LENGTH:
        raise CatalogError(f'The {what} name is too long (up to {LABEL_MAX_LENGTH} characters).')
    if not re.search(r'[^\W\d_]', name, re.UNICODE) or re.search(r'[<>{}\[\]\\|^~`$%*=@]', name):
        raise CatalogError(f'"{name}" is not a valid {what} name.')
    return name


def find_skill(name):
    """The existing skill that `name` refers to, or None."""
    skill = Skill.objects.filter(name__iexact=name).first()
    if skill:
        return skill
    key = match_key(name)
    for candidate in Skill.objects.only('id', 'name'):
        if match_key(candidate.name) == key:
            return candidate
    return None


@transaction.atomic
def find_or_create_skill(name, category=None):
    """
    Returns the catalog skill for a typed name, creating it (active) when it is new.
    A skill the Super Admin has switched off is reused as it is, not switched back on.
    """
    name = clean_skill_name(name)
    skill = find_skill(name)
    if skill:
        if category is not None and skill.category_id is None:
            skill.category = category
            skill.save(update_fields=['category', 'updated_at'])
        return skill
    return Skill.objects.create(name=name, category=category, is_active=True)


def find_active_skill(name):
    """Catalog skill for a name, only when it is switched on. Never creates anything."""
    try:
        name = clean_skill_name(name)
    except CatalogError:
        return None
    skill = find_skill(name)
    return skill if skill and skill.is_active else None


def _find_category(name, parent):
    queryset = JobCategory.objects.filter(parent=parent) if parent else JobCategory.objects.filter(parent__isnull=True)
    exact = queryset.filter(name__iexact=name).first()
    if exact:
        return exact
    key = match_key(name)
    for candidate in queryset.only('id', 'name'):
        if match_key(candidate.name) == key:
            return candidate
    return None


@transaction.atomic
def find_or_create_industry(name):
    name = clean_label(name, 'industry')
    if not name:
        return None
    return _find_category(name, None) or JobCategory.objects.create(name=name, parent=None, is_active=True)


@transaction.atomic
def find_or_create_specialization(industry, name):
    name = clean_label(name, 'job category')
    if not name:
        return None
    if industry is None:
        return _find_category(name, None) or JobCategory.objects.create(name=name, parent=None, is_active=True)
    return _find_category(name, industry) or JobCategory.objects.create(name=name, parent=industry, is_active=True)


def resolve_job_category(industry_name, category_name):
    """
    The category a job is saved under. With an industry, the category sits below it and both
    are created when new. Without one (older drafts) an existing category of that name is used.
    """
    category_name = squash(category_name)
    if not category_name:
        return None
    if squash(industry_name):
        return find_or_create_specialization(find_or_create_industry(industry_name), category_name)
    clean_label(category_name, 'job category')
    for candidate in JobCategory.objects.filter(parent__isnull=False):
        if match_key(candidate.name) == match_key(category_name):
            return candidate
    return find_or_create_specialization(None, category_name)


@transaction.atomic
def merge_skills(source, target):
    """Moves everything that uses `source` onto `target`, then removes `source`."""
    from ..models import CandidateSkill, JobSkill

    if source.pk == target.pk:
        raise CatalogError('Choose a different skill to merge into.')
    for row in JobSkill.objects.filter(skill=source):
        if JobSkill.objects.filter(job=row.job, skill=target).exists():
            row.delete()
        else:
            row.skill = target
            row.save(update_fields=['skill'])
    for row in CandidateSkill.objects.filter(skill=source):
        if CandidateSkill.objects.filter(candidate=row.candidate, skill=target).exists():
            row.delete()
        else:
            row.skill = target
            row.save(update_fields=['skill'])
    if target.category_id is None and source.category_id:
        target.category = source.category
        target.save(update_fields=['category', 'updated_at'])
    source.delete()
    return target


def candidate_skill_names(profile):
    """
    Every skill on a candidate's profile, in the order they added them.
    Skills the Super Admin has in the catalog and skills the candidate typed themselves are
    kept together here; older profiles stored them as two lists, which are still read.
    """
    extra = profile.extra_data or {}
    if isinstance(extra.get('skills'), list):
        names = list(extra['skills'])
    else:
        names = [cs.skill.name for cs in profile.candidate_skills.all() if cs.skill]
        names += list(extra.get('programmingLanguages') or []) + list(extra.get('technologies') or [])
    unique, seen = [], set()
    for name in names:
        name = squash(name)
        key = match_key(name)
        if name and key not in seen:
            seen.add(key)
            unique.append(name)
    return unique


def save_candidate_skills(profile, extra, raw_list):
    """
    Saves the candidate's skills. A skill that is already in the Super Admin catalog is linked
    to it; a skill the candidate typed that is not there stays on their own profile only and
    is never added to the catalog. Returns the cleaned list.
    """
    from ..models import CandidateSkill

    names = clean_skill_list(raw_list)
    linked_ids = set()
    final = []
    for name in names:
        skill = find_active_skill(name)
        if skill:
            name = skill.name  # the catalog spelling
            linked_ids.add(skill.id)
            CandidateSkill.objects.get_or_create(
                candidate=profile, skill=skill,
                defaults={'proficiency_level': CandidateSkill.Proficiency.INTERMEDIATE},
            )
        final.append(name)
    CandidateSkill.objects.filter(candidate=profile).exclude(skill_id__in=linked_ids).delete()
    extra['skills'] = final
    extra.pop('programmingLanguages', None)
    extra.pop('technologies', None)
    return final
