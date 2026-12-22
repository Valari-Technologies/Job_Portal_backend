"""Fills {name}, {job} and {company} in a recruiter's message for one candidate."""
import re

PLACEHOLDER = re.compile(r'\{(name|job|company)\}', re.IGNORECASE)


def uses(text, key):
    return any(found.lower() == key for found in PLACEHOLDER.findall(text))


def fill(text, **values):
    # One pass, so a value that itself contains braces is left as it is.
    return PLACEHOLDER.sub(lambda m: values.get(m.group(1).lower()) or m.group(0), text)
