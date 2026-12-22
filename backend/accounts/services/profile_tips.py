"""
Plain-words advice for a candidate's profile, read from what is really on it.
There is no score here: each item says what is done, or what to add and why it helps.
"""
from .job_alerts import alert_prefs
from .resume_score import default_resume, mentions, resume_text

MAX_NAMED_SKILLS = 6


def _item(key, section, title, detail, done):
    return {'id': key, 'section': section, 'title': title, 'detail': detail, 'done': done}


def _skill_names(profile):
    names = [cs.skill.name for cs in profile.candidate_skills.all()]
    if not names:
        extra = profile.extra_data or {}
        names = [str(n).strip() for n in (extra.get('programmingLanguages') or []) + (extra.get('technologies') or [])]
    seen, unique = set(), []
    for name in names:
        if name and name.lower() not in seen:
            seen.add(name.lower())
            unique.append(name)
    return unique


def _has_experience(profile):
    # The same rule the profile page uses, so the two never disagree.
    extra = profile.extra_data or {}
    return bool(profile.experiences.exists() or extra.get('experiences'))


def _resume_items(profile, skills):
    resume = default_resume(profile)
    if resume is None:
        return [_item(
            'resume', 'resume', "Upload your resume",
            "Employers judge how well you fit a job by reading your resume. "
            "Until you upload one, you also see no match for any job.", False,
        )]
    text = resume_text(resume)
    if not text:
        return [_item(
            'resume', 'resume', "Upload a resume that can be read",
            f"Nothing could be read from \"{resume.file_name}\". It may be a scanned picture. "
            "Upload it again as a text PDF or a Word file.", False,
        )]
    items = [_item('resume', 'resume', "Resume uploaded", f"Employers can read \"{resume.file_name}\".", True)]
    if skills:
        absent = [name for name in skills if not mentions(text, name)]
        if absent:
            shown = ', '.join(absent[:MAX_NAMED_SKILLS]) + (f" and {len(absent) - MAX_NAMED_SKILLS} more" if len(absent) > MAX_NAMED_SKILLS else '')
            items.append(_item(
                'resume_skills', 'resume', "Mention your skills in your resume",
                f"Your profile lists {shown}, but your resume does not. "
                "Employers score the words in your resume, so add them there.", False,
            ))
        else:
            items.append(_item('resume_skills', 'resume', "Your resume mentions your skills",
                               "Every skill on your profile also appears in your resume.", True))
    return items


def profile_tips(profile):
    """Everything worth checking, with what still needs doing listed first."""
    user = profile.user
    extra = profile.extra_data or {}
    skills = _skill_names(profile)

    items = _resume_items(profile, skills)
    items.append(
        _item('skills', 'skills', f"{len(skills)} skill{'s' if len(skills) != 1 else ''} added",
              "Job matches and job alerts are worked out from your skills.", True)
        if skills else
        _item('skills', 'skills', "Add your skills",
              "Job matches, job alerts and employer search all work from your skills.", False)
    )
    items.append(
        _item('experience', 'experience', "Work experience added",
              "Jobs ask for years of experience, and yours counts towards your match.", True)
        if _has_experience(profile) else
        _item('experience', 'experience', "Add your work experience",
              "Jobs ask for years of experience, and yours counts towards your match. Internships count too.", False)
    )
    items.append(
        _item('headline', 'personal', "Headline added", "It is the first line employers read about you.", True)
        if (profile.degree or '').strip() else
        _item('headline', 'personal', "Add a headline",
              "It is the first line employers read about you, for example \"Django Developer\".", False)
    )
    has_place = bool(profile.location_id or profile.city or profile.state or extra.get('district'))
    items.append(
        _item('location', 'personal', "Location added", "Jobs are matched to where you live.", True)
        if has_place else
        _item('location', 'personal', "Add where you live",
              "Jobs and employers are matched by place, so this decides which jobs suit you.", False)
    )
    items.append(
        _item('photo', 'photo', "Profile photo added", "Employers can see who you are.", True)
        if (user.profile_picture or profile.profile_photo) else
        _item('photo', 'photo', "Add a profile photo", "Employers like to see who they are talking to.", False)
    )
    items.append(
        _item('visibility', 'settings', "Employers can find you", "Your profile shows in employer search.", True)
        if profile.visible_to_recruiters else
        _item('visibility', 'settings', "Your profile is hidden from employer search",
              "If you want recruiters to find and contact you, turn this on in Settings. It is your choice.", False)
    )
    prefs = alert_prefs(profile)
    items.append(
        _item('alerts', 'settings', "Job alerts are on", "You hear about new jobs that match your skills.", True)
        if prefs['email'] or prefs['in_app'] else
        _item('alerts', 'settings', "Job alerts are off",
              "You will not hear about new jobs that match your skills. Turn them on in Settings.", False)
    )
    # What still needs doing comes first; the order inside each group is kept.
    return sorted(items, key=lambda item: item['done'])
