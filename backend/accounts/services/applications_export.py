"""Build the styled Excel file of a recruiter's applicants."""
from io import BytesIO
from zoneinfo import ZoneInfo

from django.utils import timezone
from openpyxl import Workbook
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

from .match_score import calculate_match_score, match_details
from .screening import screening_summary

IST = ZoneInfo('Asia/Kolkata')

BRAND = '3B00FF'

# (header, column width)
COLUMNS = (
    ('S.No', 7),
    ('Candidate Name', 24),
    ('Email', 30),
    ('Phone', 16),
    ('Location', 22),
    ('Applied Role', 28),
    ('Status', 20),
    ('Match %', 10),
    ('Matched Skills', 30),
    ('Missing Skills', 30),
    ('All Skills', 36),
    ('Experience (Yrs)', 17),
    ('Education', 34),
    ('Applied On', 15),
    ('Current CTC', 15),
    ('Notice Period', 15),
    ('Screening Match', 17),
    ('Screening Answers', 46),
    ('Candidate Remarks', 34),
    ('Internal Notes', 44),
)

# status -> (background, text)
STATUS_COLOURS = {
    'APPLIED': ('E0F2FE', '075985'),
    'UNDER_REVIEW': ('FEF3C7', '92400E'),
    'SHORTLISTED': ('E0E7FF', '3730A3'),
    'INTERVIEW': ('F3E8FF', '6B21A8'),
    'ACCEPTED': ('D1FAE5', '065F46'),
    'SELECTED': ('D1FAE5', '065F46'),
    'REJECTED': ('FEE2E2', '991B1B'),
    'WITHDRAWN': ('F1F5F9', '475569'),
}


def _fill(colour):
    return PatternFill('solid', start_color=colour, end_color=colour)


def _put(sheet, row, column, value):
    """
    Write a cell. Text is always stored as text, so a name or remark starting
    with "=" cannot run as a formula when the recruiter opens the file.
    """
    if isinstance(value, str):
        value = ILLEGAL_CHARACTERS_RE.sub('', value)[:32000]
    cell = sheet.cell(row=row, column=column, value=value)
    if isinstance(value, str):
        cell.data_type = 's'
    return cell


def _skills(profile):
    names = [cs.skill.name for cs in profile.candidate_skills.all()]
    if not names:
        extra = profile.extra_data or {}
        names = (extra.get('programmingLanguages') or []) + (extra.get('technologies') or [])
    return ', '.join(str(name) for name in names if name)


def _experience_years(profile):
    if profile.experience_total:
        return round(float(profile.experience_total), 1)
    today = timezone.now().date()
    days = sum(
        max(0, ((exp.end_date or today) - exp.start_date).days)
        for exp in profile.experiences.all() if exp.start_date
    )
    return round(days / 365, 1)


def _education(profile):
    lines = []
    for edu in profile.educations.all():
        parts = [edu.degree, edu.institution or edu.college, str(edu.graduation_year or '')]
        lines.append(', '.join(part for part in parts if part))
    return '\n'.join(line for line in lines if line)


def _row(number, app):
    profile = app.candidate
    user = profile.user
    details = match_details(app.job, profile) or {}
    score = calculate_match_score(app.job, profile)
    notes = '\n'.join(
        f"{note.created_at.astimezone(IST):%d %b %Y}: {note.text}"
        for note in app.recruiter_notes.all()
    )
    summary = screening_summary(app.screening_answers)
    return (
        number,
        profile.full_name or user.get_full_name() or user.username,
        user.email,
        profile.phone or user.phone_number or '',
        ', '.join(part for part in (profile.city, profile.state) if part),
        app.job.title,
        app.get_status_display(),
        '-' if score is None else score,
        ', '.join(details.get('matched_skills', [])),
        ', '.join(details.get('missing_skills', [])),
        _skills(profile),
        _experience_years(profile),
        _education(profile),
        app.applied_at.astimezone(IST).strftime('%d %b %Y'),
        app.current_ctc or '-',
        app.notice_period or '-',
        f"{summary['matched']} of {summary['total']}" if summary else '-',
        '\n'.join(f"{item['question']}: {item['answer'].title() if item['type'] == 'YES_NO' else item['answer']}"
                  for item in app.screening_answers or []),
        app.remarks or '',
        notes,
    )


def build_applications_workbook(applications, company_name=''):
    """Return the .xlsx file as bytes."""
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = 'Applicants'
    last = get_column_letter(len(COLUMNS))

    title = f'{company_name} - Applicant List' if company_name else 'Applicant List'
    generated = timezone.now().astimezone(IST).strftime('%d %b %Y, %I:%M %p')
    for row, value, font, height in (
        (1, title, Font(size=16, bold=True, color=BRAND), 28),
        (2, f'TN Jobz  |  Exported on {generated} IST  |  {len(applications)} applicant(s)',
         Font(size=10, italic=True, color='64748B'), 18),
    ):
        cell = _put(sheet, row, 1, value)
        cell.font = font
        cell.alignment = Alignment(vertical='center')
        sheet.merge_cells(f'A{row}:{last}{row}')
        sheet.row_dimensions[row].height = height

    header_row = 4
    line = Side(style='thin', color='E2E8F0')
    border = Border(left=line, right=line, top=line, bottom=line)

    for index, (header, width) in enumerate(COLUMNS, start=1):
        cell = _put(sheet, header_row, index, header)
        cell.font = Font(bold=True, color='FFFFFF', size=11)
        cell.fill = _fill(BRAND)
        cell.border = border
        cell.alignment = Alignment(horizontal='center', vertical='center', wrap_text=True)
        sheet.column_dimensions[get_column_letter(index)].width = width
    sheet.row_dimensions[header_row].height = 26

    centred = {'S.No', 'Status', 'Match %', 'Experience (Yrs)', 'Applied On', 'Screening Match'}
    for number, app in enumerate(applications, start=1):
        row = header_row + number
        for index, value in enumerate(_row(number, app), start=1):
            header = COLUMNS[index - 1][0]
            cell = _put(sheet, row, index, value)
            cell.border = border
            cell.alignment = Alignment(
                horizontal='center' if header in centred else 'left',
                vertical='top',
                wrap_text=True,
            )
            if number % 2 == 0:
                cell.fill = _fill('F8FAFC')
            if header == 'Candidate Name':
                cell.font = Font(bold=True, color='0F172A')
            if header == 'Status' and app.status in STATUS_COLOURS:
                background, text = STATUS_COLOURS[app.status]
                cell.fill = _fill(background)
                cell.font = Font(bold=True, color=text)

    # Keep the headers and the candidate's name in view while scrolling.
    sheet.freeze_panes = f'C{header_row + 1}'
    sheet.auto_filter.ref = f'A{header_row}:{last}{header_row + max(len(applications), 1)}'

    sheet.page_setup.orientation = 'landscape'
    sheet.page_setup.fitToWidth = 1
    sheet.page_setup.fitToHeight = 0
    sheet.sheet_properties.pageSetUpPr.fitToPage = True
    sheet.print_title_rows = f'{header_row}:{header_row}'

    output = BytesIO()
    workbook.save(output)
    return output.getvalue()
