"""Read the fields out of a PUP certificate of registration (PDF).

The school generates these with dompdf, so the text layer is clean and the
labels are stable. Everything here is best effort: a field that cannot be found
comes back as None, and nothing is ever invented. A COR that will not parse is
still a valid COR, it simply pre-fills nothing.

The extracted text is personal data. Nothing in this module logs it, and callers
must not write it to logs or audit entries either.
"""

import re

STUDENT_NUMBER = re.compile(r"\b(\d{4}-\d{5}-[A-Z]{2}-\d)\b")
ACADEMIC_YEAR = re.compile(r"A\.Y\.:\s*(\d{4})")
TERM = re.compile(r"TERM:\s*([A-Za-z][A-Za-z ]*?)\s*(?:PROGRAM CODE|PROGRAM DESCRIPTION|$)")
PROGRAM = re.compile(r"PROGRAM DESCRIPTION:\s*(.+?)\s*PROGRAM CODE:\s*([A-Z0-9-]+)")
CAMPUS = re.compile(r"Campus:\s*(.+?)\s+YEAR LEVEL:\s*(.+?)\s+SECTION:\s*(\S+)")
ADDRESS = re.compile(r"ADDRESS:\s*(.+?)\s+CONTACT NO:\s*([0-9+() -]{7,})")
NAME_LINE = re.compile(r"^[A-ZÑÑ.,'\- ]{8,}$")
NAME_SUFFIXES = ("jr", "sr", "ii", "iii", "iv")

# A subject row: code, title, section code, units, credited units, schedule.
SUBJECT_ROW = re.compile(
    r"^(?P<code>[A-Z]{2,6}(?:[ -][A-Z0-9-]{1,8})?)\s+"
    r"(?P<title>.+?)\s+"
    r"(?P<section>[A-Z]{2,6}(?:-[A-Z]{2})? \d+-\d+)\s+"
    r"(?P<units>\d+(?:\.\d+)?)\s+"
    r"(?P<credited>\d+(?:\.\d+)?)\s+"
    r"(?P<schedule>.*)$"
)
SUBJECT_STOP = re.compile(r"nothing follows|^x - x", re.I)


def _clean(value):
    return " ".join(value.split()) if value else None


def split_printed_name(printed):
    """Split a printed name line into (first, middle, last).

    A PUP certificate prints "SURNAME, GIVEN MIDDLE" and puts no separator
    between the given names and the middle name, so the split after the comma
    cannot be read off the page. The last word is taken as the middle name,
    which is how a Philippine record prints the mother's maiden surname, and
    the words before it as the given names. This is a reading, not a certainty:
    the student sees the three boxes pre-filled and corrects them before
    anything is saved. A line with no comma is split by position instead.
    """
    name = _clean(printed)
    if not name:
        return None, None, None
    if "," in name:
        last, _, rest = name.partition(",")
        last = _clean(last)
        words = _clean(rest).split(" ") if _clean(rest) else []
        if not words:
            return None, None, last
        if len(words) == 1:
            return words[0], None, last
        if words[-1].lower().strip(".") in NAME_SUFFIXES:
            # A suffix belongs to the given name, not in the middle box.
            return " ".join(words), None, last
        return " ".join(words[:-1]), words[-1], last
    # No comma to read from: the last word is the surname and no middle name is
    # claimed, rather than guessing at one.
    words = name.split(" ")
    if len(words) == 1:
        return words[0], None, None
    return " ".join(words[:-1]), None, words[-1]


def extract_fields(text):
    """Pull the profile fields out of a COR's text layer."""
    lines = [line.strip() for line in (text or "").splitlines() if line.strip()]
    joined = " ".join(lines)

    name = None
    for line in lines:
        if "," in line and NAME_LINE.match(line) and len(line.split()) >= 2:
            name = _clean(line)
            break

    student_number = STUDENT_NUMBER.search(joined)
    academic_year = ACADEMIC_YEAR.search(joined)
    term = TERM.search(joined)
    program = PROGRAM.search(joined)
    campus = CAMPUS.search(joined)
    address = ADDRESS.search(joined)

    # The programme line names the campus the programme belongs to; the Campus
    # field names the campus on the enrolment record. They are kept apart on
    # purpose, because they can legitimately differ.
    program_description = _clean(program.group(1)) if program else None
    program_campus = None
    if program_description:
        inside = re.search(r"\(([^)]*CAMPUS)\)", program_description, re.I)
        if inside:
            program_campus = _clean(inside.group(1))

    first_name, middle_name, last_name = split_printed_name(name)

    return {
        "name": name,
        "first_name": first_name,
        "middle_name": middle_name,
        "last_name": last_name,
        "student_number": student_number.group(1) if student_number else None,
        "academic_year": academic_year.group(1) if academic_year else None,
        "term": _clean(term.group(1)) if term else None,
        "program": program_description,
        "program_code": _clean(program.group(2)) if program else None,
        "program_campus": program_campus,
        "campus": _clean(campus.group(1)) if campus else None,
        "year_level": _clean(campus.group(2)) if campus else None,
        "section": _clean(campus.group(3)) if campus else None,
        "address": _clean(address.group(1)) if address else None,
        "contact_number": _clean(address.group(2)) if address else None,
    }


def extract_subjects(text):
    """Pull the subject table out of a COR's text layer."""
    subjects = []
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line or SUBJECT_STOP.search(line):
            if SUBJECT_STOP.search(line):
                break
            continue
        match = SUBJECT_ROW.match(line)
        if not match:
            continue
        subjects.append({
            "code": _clean(match.group("code")),
            "title": _clean(match.group("title")),
            "section": _clean(match.group("section")),
            "units": match.group("units"),
            "credited_units": match.group("credited"),
            "schedule": _clean(match.group("schedule")),
        })
    return subjects


def read_pdf(data):
    """Return (fields, subjects) for a COR's bytes, or (None, []) if unreadable."""
    try:
        from pypdf import PdfReader
        import io

        reader = PdfReader(io.BytesIO(data))
        text = "\n".join(page.extract_text() or "" for page in reader.pages)
    except Exception:
        return None, []
    if not text.strip():
        return None, []
    return extract_fields(text), extract_subjects(text)
