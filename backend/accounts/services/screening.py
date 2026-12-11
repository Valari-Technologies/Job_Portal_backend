"""
Screening questions an employer asks on a job.

A question is {id, text, type, expected}. "expected" is the answer the employer
wants (for NUMBER, the minimum) and is never shown to the candidate. A wrong
answer does not reject anyone; it is only shown to the recruiter.
"""

MAX_QUESTIONS = 5
MAX_QUESTION_LENGTH = 200
MAX_ANSWER_LENGTH = 500

TYPES = ('YES_NO', 'NUMBER', 'TEXT')


def _number(value):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    # Rules out "nan" and "inf", which float() accepts.
    return number if abs(number) < 1e12 else None


def clean_questions(raw):
    """Return (questions, error) for what the employer submitted."""
    if raw in (None, ''):
        return [], None
    if not isinstance(raw, list):
        return [], 'Screening questions are not valid.'

    questions = []
    for item in raw:
        if not isinstance(item, dict):
            return [], 'Screening questions are not valid.'
        text = str(item.get('text') or '').strip()
        if not text:
            continue
        if len(text) > MAX_QUESTION_LENGTH:
            return [], f'A screening question can be at most {MAX_QUESTION_LENGTH} characters.'

        kind = str(item.get('type') or 'YES_NO').upper()
        if kind not in TYPES:
            return [], 'Unknown screening question type.'

        expected = str(item.get('expected') if item.get('expected') is not None else '').strip()
        if kind == 'YES_NO':
            expected = expected.upper()
            if expected not in ('', 'YES', 'NO'):
                return [], 'The wanted answer must be Yes or No.'
        elif kind == 'NUMBER':
            if expected and _number(expected) is None:
                return [], 'The wanted minimum must be a number.'
        else:
            expected = ''

        questions.append({'id': f'q{len(questions) + 1}', 'text': text, 'type': kind, 'expected': expected})

    if len(questions) > MAX_QUESTIONS:
        return [], f'Add at most {MAX_QUESTIONS} screening questions.'
    return questions, None


def public_questions(questions):
    """The questions as the candidate sees them."""
    return [{'id': q['id'], 'text': q['text'], 'type': q['type']} for q in questions]


def evaluate_answers(questions, answers):
    """
    Return (snapshot, error). Every question must be answered. The snapshot keeps
    the question text, so later edits to the job do not change what was answered.
    """
    answers = answers if isinstance(answers, dict) else {}
    snapshot = []
    for q in questions:
        answer = str(answers.get(q['id']) if answers.get(q['id']) is not None else '').strip()
        if not answer:
            return [], 'Please answer all the questions.'

        expected = q.get('expected', '')
        matched = None
        if q['type'] == 'YES_NO':
            answer = answer.upper()
            if answer not in ('YES', 'NO'):
                return [], 'Please answer Yes or No.'
            if expected:
                matched = answer == expected
        elif q['type'] == 'NUMBER':
            value = _number(answer)
            if value is None or value < 0:
                return [], 'Please enter a valid number.'
            if expected:
                matched = value >= float(expected)

        snapshot.append({
            'id': q['id'], 'question': q['text'], 'type': q['type'],
            'answer': answer[:MAX_ANSWER_LENGTH], 'expected': expected, 'matched': matched,
        })
    return snapshot, None


def screening_summary(snapshot):
    """{matched, total} over the questions that had a wanted answer, else None."""
    checked = [item for item in snapshot or [] if item.get('matched') is not None]
    if not checked:
        return None
    return {'matched': sum(1 for item in checked if item['matched']), 'total': len(checked)}
