"""Which status moves a recruiter may make on an application.

Kept in one place so the API enforces the same rules as the applicants board.
Selected, Offer Accepted and Withdrawn are final: the candidate decides the
last two, and a selection is not undone from the pipeline.
"""

RECRUITER_MOVES = {
    'APPLIED': {'UNDER_REVIEW', 'SHORTLISTED', 'INTERVIEW', 'SELECTED', 'REJECTED'},
    'UNDER_REVIEW': {'SHORTLISTED', 'INTERVIEW', 'SELECTED', 'REJECTED'},
    'SHORTLISTED': {'UNDER_REVIEW', 'INTERVIEW', 'SELECTED', 'REJECTED'},
    'INTERVIEW': {'SELECTED', 'REJECTED'},
    'REJECTED': {'UNDER_REVIEW', 'SHORTLISTED'},
    'SELECTED': set(),
    'ACCEPTED': set(),
    'WITHDRAWN': set(),
}

LABELS = {
    'APPLIED': 'Applied', 'UNDER_REVIEW': 'Under Review', 'SHORTLISTED': 'Shortlisted',
    'INTERVIEW': 'Interview', 'SELECTED': 'Selected', 'ACCEPTED': 'Offer Accepted',
    'REJECTED': 'Rejected', 'WITHDRAWN': 'Withdrawn',
}


def move_problem(current, target):
    """Return why the move is not allowed, or None when it is."""
    if target in RECRUITER_MOVES.get(current, set()):
        return None
    return f"An application that is {LABELS.get(current, current)} cannot be moved to {LABELS.get(target, target)}."
