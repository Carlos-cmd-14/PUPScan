import csv
import io
import json
import os
import secrets
import hashlib
import hmac
import math
import re
from datetime import datetime, timezone, timedelta, date

from flask import Flask, render_template, jsonify, request, Response, send_from_directory, abort, redirect, url_for, has_request_context
from flask_login import LoginManager, login_required, current_user
from flask_wtf.csrf import CSRFProtect, generate_csrf
from sqlalchemy import func, inspect, or_, text
from werkzeug.exceptions import RequestEntityTooLarge
import qrcode
import base64
import cor_parser
from PIL import Image, ImageOps, UnidentifiedImageError

from models import (
    db, User, Class, Enrollment, AttendanceSession, AttendanceRecord,
    split_full_name, apply_name_split,
    compose_name, display_name, has_name_parts, set_name_parts,
    AttendanceLocationCheck, AttendanceCorrection, Feedback,
    Notification, AuditLog, AuditLogScope, UserProfile, PulseChallenge, PulseVerification,
    AcademicTerm,
)
from auth import auth_bp, has_legal_consent, is_valid_email, roles_required
from extensions import SHELL_LIMIT, forwarded_client_address, limits_off, limiter

YEAR_LEVELS = ("1st Year", "2nd Year", "3rd Year", "4th Year", "5th Year", "Other")

# The university's own calendar, from its published University Calendar. Seeded
# as rows in AcademicTerm rather than read from here at runtime: this is only
# what a fresh database starts with, and an Administrator can correct a term
# without anyone touching the code. A.Y. "2627" is 2026-2027.
PUP_ACADEMIC_TERMS = (
    # academic_year, label, teaching_start, teaching_end, accept_from, accept_until
    ("2627", "First Semester", date(2026, 8, 17), date(2026, 12, 22), date(2026, 7, 1), date(2027, 1, 31)),
    ("2627", "Second Semester", date(2027, 1, 20), date(2027, 5, 30), date(2027, 1, 4), date(2027, 6, 30)),
    ("2627", "Summer Term", date(2027, 6, 7), date(2027, 7, 18), date(2027, 6, 1), date(2027, 7, 31)),
)

TERM_LABELS = ("First Semester", "Second Semester", "Summer Term")


def seed_academic_terms():
    """Give a fresh database the calendar it needs, once.

    Existing rows are never touched: a corrected date must survive a restart.
    """
    if AcademicTerm.query.first():
        return
    for academic_year, label, starts, ends, accept_from, accept_until in PUP_ACADEMIC_TERMS:
        db.session.add(AcademicTerm(
            academic_year=academic_year, label=label,
            teaching_start=starts, teaching_end=ends,
            accept_from=accept_from, accept_until=accept_until,
        ))
    db.session.commit()


def academic_year_start(academic_year):
    """'2627' -> 2026. The university prints an academic year as its two-digit
    start and end years run together."""
    text = str(academic_year or "").strip()
    if len(text) == 4 and text.isdigit():
        return 2000 + int(text[:2])
    return None


def academic_year_label(academic_year):
    """'2627' -> 'A.Y. 2026-2027', the way a student reads it."""
    start = academic_year_start(academic_year)
    if start is None:
        return str(academic_year or "")
    return f"A.Y. {start}-{start + 1}"


def terms_accepting(today):
    """The terms whose certificate is the current one today.

    More than one can be open at once, during enrolment and the vacation either
    side of it, and that is deliberate: a student registering in January may
    hand in either the semester that just ended or the one starting.
    """
    return (AcademicTerm.query
            .filter(AcademicTerm.accept_from <= today, AcademicTerm.accept_until >= today)
            .order_by(AcademicTerm.accept_from)
            .all())


def term_matches(term, printed_term):
    return (term.label or "").strip().casefold() == (printed_term or "").strip().casefold()


YEAR_LEVEL_WORDS = {
    "first": 1, "1st": 1, "second": 2, "2nd": 2, "third": 3, "3rd": 3,
    "fourth": 4, "4th": 4, "fifth": 5, "5th": 5,
}


def year_level_number(label):
    """'Third Year' and '3rd Year' both mean 3. None when it cannot be read."""
    words = str(label or "").strip().lower().replace("-", " ").split()
    for word in words:
        if word in YEAR_LEVEL_WORDS:
            return YEAR_LEVEL_WORDS[word]
    return None


def expected_year_level(profile, current_terms):
    """What year the student should be in now, from what the account last said.

    A stored year level is true for the academic year it was recorded in, so it
    is advanced by however many academic years have passed. That is what stops a
    correct certificate being refused every year simply because nobody edits the
    account: the register advances with the calendar, not by hand.
    """
    stored = year_level_number(profile.cor_year_level if profile else None)
    if stored is None or not current_terms:
        return None, None
    stored_start = academic_year_start(profile.cor_year_level_ay)
    current_start = academic_year_start(current_terms[0].academic_year)
    if stored_start is None or current_start is None:
        return None, None
    advanced = stored + max(0, current_start - stored_start)
    advanced = min(advanced, 5)
    return advanced, current_terms[0].academic_year


def certificate_problems(fields, user, profile, today):
    """Every way the certificate does not match the account, in plain words.

    Only what the certificate actually prints is checked. A field the document
    does not carry, or one the account does not hold, is skipped rather than
    guessed at.
    """
    fields = fields or {}
    problems = []
    open_terms = terms_accepting(today)

    printed_ay = str(fields.get("academic_year") or "").strip()
    printed_term = str(fields.get("term") or "").strip()
    if open_terms and printed_term:
        if not any(term.academic_year == printed_ay and term_matches(term, printed_term)
                   for term in open_terms):
            problems.append({
                "field": "term",
                "message": "This certificate is for a different term.",
                "certificate": f"{printed_term}, {academic_year_label(printed_ay)}",
                "expected": " or ".join(
                    f"{term.label}, {academic_year_label(term.academic_year)}" for term in open_terms
                ),
            })

    printed_year = str(fields.get("year_level") or "").strip()
    expected, expected_ay = expected_year_level(profile, open_terms)
    if printed_year and expected is not None:
        if year_level_number(printed_year) != expected:
            problems.append({
                "field": "year_level",
                "message": "This certificate is for a different year level.",
                "certificate": printed_year,
                "expected": f"{YEAR_LEVELS[expected - 1]} ({academic_year_label(expected_ay)})",
            })

    printed_number = str(fields.get("student_number") or "").strip()
    account_number = str(user.student_id or "").strip()
    if printed_number and account_number and printed_number != account_number:
        problems.append({
            "field": "student_number",
            "message": "This certificate carries a different student number.",
            "certificate": printed_number,
            "expected": account_number,
        })

    return problems
# Banner colours a class can carry. A fixed set, not a free colour picker: each
# one is paired with a text tone on the client, so a class banner can never come
# out unreadable. The order is the order of the swatch row.
BANNER_COLORS = (
    "#8B1538", "#70102D", "#B03A54", "#D2697E",
    "#1F4E79", "#2C6FA8", "#0F6B5C", "#2E7D4F",
    "#7A4B12", "#9A6800", "#4A3C8C", "#5B4B57",
)


def class_banner_color(value):
    """A banner colour from the preset list, or None for the default gradient."""
    colour = str(value or "").strip().upper()
    return colour if colour in BANNER_COLORS else None
MAX_PROFILE_UPLOAD_SIZE = 5 * 1024 * 1024
MAX_IMAGE_PIXELS = 20_000_000
MAX_BATCH_REVIEW_RECORDS = 100
ABSENT_WINDOW_DAYS = 7
SEEN_NOTIFICATION_PREFIX = "seen:"
AUTO_CLOSE_GRACE_MINUTES = 5
AUTO_CLOSE_DEFAULT_DURATION_MINUTES = 60
FEEDBACK_PAGE_SIZE = 50


def utcnow():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def utc_isoformat(value):
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    else:
        value = value.astimezone(timezone.utc)
    return value.isoformat()


def infer_year_level(section):
    match = re.search(r"\b([1-5])\s*-\s*\d+\b", section or "")
    if not match:
        match = re.search(r"\b([1-5])(?:st|nd|rd|th)?\s+year\b", section or "", re.I)
    if not match:
        return "Other"
    return YEAR_LEVELS[int(match.group(1)) - 1]


def class_year_level(class_):
    return class_.year_level or infer_year_level(class_.section)


def name_sort_key(user):
    """Sort by the surname, falling back to the full name string."""
    if user.last_name:
        return user.last_name.casefold()
    if user.name_split_uncertain or not user.surname:
        return (" ".join(str(user.name or "").split())).casefold()
    return user.surname.casefold()


def ensure_user_name_columns():
    if not inspect(db.engine).has_table("user"):
        return
    columns = {column["name"] for column in inspect(db.engine).get_columns("user")}
    table_name = db.engine.dialect.identifier_preparer.quote("user")
    statements = []
    if "surname" not in columns:
        statements.append("ADD COLUMN surname VARCHAR(80)")
    if "given_name" not in columns:
        statements.append("ADD COLUMN given_name VARCHAR(80)")
    if "name_split_uncertain" not in columns:
        statements.append("ADD COLUMN name_split_uncertain BOOLEAN NOT NULL DEFAULT false")
    # A student's name is held as its parts from here on. A single column of
    # text could not be corrected one part at a time, and the certificate
    # prints the parts separately.
    for column in ("first_name", "middle_name", "last_name"):
        if column not in columns:
            statements.append(f"ADD COLUMN {column} VARCHAR(80)")
    if not statements:
        return
    with db.engine.begin() as connection:
        for statement in statements:
            connection.execute(text(f"ALTER TABLE {table_name} {statement}"))


def split_student_names_into_parts():
    """Move a student's single name string into first, middle and last.

    Runs once per row: a student that already holds parts is left exactly as it
    is, so a correction made in the app is never overwritten. An Administrator
    keeps no name fields, and an Instructor keeps the single name, so neither
    is touched.
    """
    rows = User.query.filter(
        User.role == "Student",
        User.first_name.is_(None),
        User.last_name.is_(None),
        User.name.isnot(None),
    ).all()
    for user in rows:
        surname, given, _ = split_full_name(user.name)
        if not surname and not given:
            continue
        words = given.split(" ")
        first = words[0] if words else ""
        middle = " ".join(words[1:]) if len(words) > 1 else ""
        set_name_parts(user, first, middle, surname)
    if rows:
        db.session.commit()


def backfill_user_names():
    """Fill surname and given name once, and report what was uncertain."""
    rows = User.query.filter(
        or_(User.surname.is_(None), User.surname == "", User.given_name.is_(None))
    ).all()
    flagged = []
    for user in rows:
        surname, given, uncertain = split_full_name(user.name)
        user.surname = surname
        user.given_name = given
        user.name_split_uncertain = uncertain
        if uncertain:
            flagged.append({"id": user.id, "name": user.name,
                            "surname": surname, "given_name": given})
    if rows:
        db.session.commit()
    return {"backfilled": len(rows), "flagged": len(flagged), "samples": flagged[:40]}


DEAD_TABLES = ("qr_token", "pulse_session", "pulse_event")


def dead_table_drop_order(inspector, tables=DEAD_TABLES):
    """Children before parents, read from the foreign keys the database has.

    A guessed order is what broke startup once: pulse_event points at
    pulse_session, so dropping the parent first is refused. The order comes from
    the actual constraints instead of from a list somebody typed.
    """
    present = [table for table in tables if inspector.has_table(table)]
    references = {}
    for table in present:
        try:
            keys = inspector.get_foreign_keys(table)
        except Exception:
            keys = []
        references[table] = {
            key.get("referred_table") for key in keys
            if key.get("referred_table") in present and key.get("referred_table") != table
        }
    # A table can go once nothing that is still standing points at it.
    dependents = {
        table: {
            other for other in present
            if other != table and table in references[other]
        }
        for table in present
    }
    order = []
    remaining = list(present)
    while remaining:
        ready = [table for table in remaining if not (dependents[table] & set(remaining))]
        if not ready:
            # A cycle among the dead tables themselves: fall back to the
            # declared order for the rest rather than looping forever.
            ready = [table for table in remaining if table in tables]
        for table in ready:
            order.append(table)
            remaining.remove(table)
    return order


def _drop_table(table):
    with db.engine.begin() as connection:
        connection.execute(text(f"DROP TABLE {table}"))


def drop_dead_tables():
    """Drop tables nothing writes to any more, and report what they held.

    The rotating code is derived and the socket light-sync display was removed,
    so these three have no writer left. Their row counts are reported before the
    drop, so emptiness is a fact rather than an assumption.

    Housekeeping must never stop the service from starting: every step is
    guarded, a table that will not drop is logged and left alone, and the run
    still reports what it managed to do.
    """
    report = {table: None for table in DEAD_TABLES}
    failures = []
    try:
        inspector = inspect(db.engine)
        order = dead_table_drop_order(inspector, DEAD_TABLES)
        for table in order:
            try:
                with db.engine.connect() as connection:
                    report[table] = connection.execute(
                        text(f"SELECT COUNT(*) FROM {table}")
                    ).scalar()
            except Exception as exc:  # counting is best effort
                app.logger.warning("Could not count dead table %s: %s", table, exc)
            try:
                _drop_table(table)
            except Exception as exc:
                failures.append(f"{table} ({exc.__class__.__name__})")
                app.logger.error(
                    "Dead table %s could not be dropped and was left in place: %s",
                    table, exc,
                )
    except Exception as exc:  # inspection itself must not stop startup
        app.logger.error("Dead table housekeeping could not run: %s", exc)
    dropped = {table: count for table, count in report.items() if count is not None}
    if dropped or failures:
        details = ", ".join(f"{table}={count}" for table, count in dropped.items())
        if failures:
            details = f"{details}; failed: {', '.join(failures)}".lstrip("; ")
        try:
            record_audit(None, "dead_tables_dropped", details)
            db.session.commit()
        except Exception as exc:
            db.session.rollback()
            app.logger.error("Could not record the dead table audit entry: %s", exc)
    return report


def ensure_class_year_level_column():
    if not inspect(db.engine).has_table("class"):
        return
    columns = {column["name"] for column in inspect(db.engine).get_columns("class")}
    if "year_level" in columns:
        return
    table_name = db.engine.dialect.identifier_preparer.quote("class")
    with db.engine.begin() as connection:
        connection.execute(text(
            f"ALTER TABLE {table_name} ADD COLUMN year_level VARCHAR(20)"
        ))


def ensure_cor_columns():
    """Add the certificate-of-registration detail columns to an existing profile."""
    if not inspect(db.engine).has_table("user_profile"):
        return
    columns = {column["name"] for column in inspect(db.engine).get_columns("user_profile")}
    additions = {
        "cor_name_printed": "VARCHAR(120)",
        "cor_student_number": "VARCHAR(30)",
        "cor_program": "VARCHAR(160)",
        "cor_program_code": "VARCHAR(30)",
        "cor_campus": "VARCHAR(80)",
        "cor_program_campus": "VARCHAR(80)",
        "cor_year_level": "VARCHAR(30)",
        "cor_section": "VARCHAR(30)",
        "cor_address": "VARCHAR(200)",
        "cor_contact": "VARCHAR(40)",
        "cor_subjects": "TEXT",
        "cor_details_confirmed_at": "TIMESTAMP",
    }
    missing = {name: kind for name, kind in additions.items() if name not in columns}
    if not missing:
        return
    table_name = db.engine.dialect.identifier_preparer.quote("user_profile")
    with db.engine.begin() as connection:
        for name, kind in missing.items():
            connection.execute(text(f"ALTER TABLE {table_name} ADD COLUMN {name} {kind}"))


def ensure_cor_status_columns():
    """Add the certificate review columns to an existing profile table."""
    if not inspect(db.engine).has_table("user_profile"):
        return
    columns = {column["name"] for column in inspect(db.engine).get_columns("user_profile")}
    additions = {
        "cor_status": "VARCHAR(20)",
        "cor_decided_by": "INTEGER",
        "cor_decided_at": "TIMESTAMP",
        "cor_decision_note": "VARCHAR(255)",
    }
    missing = {name: kind for name, kind in additions.items() if name not in columns}
    if not missing:
        return
    table_name = db.engine.dialect.identifier_preparer.quote("user_profile")
    with db.engine.begin() as connection:
        for name, kind in missing.items():
            connection.execute(text(f"ALTER TABLE {table_name} ADD COLUMN {name} {kind}"))


def ensure_cor_term_columns():
    """Add the term-check columns to an existing profile table."""
    if not inspect(db.engine).has_table("user_profile"):
        return
    columns = {column["name"] for column in inspect(db.engine).get_columns("user_profile")}
    additions = {
        "cor_academic_year": "VARCHAR(8)",
        "cor_term": "VARCHAR(30)",
        "cor_year_level_ay": "VARCHAR(8)",
        "cor_term_unchecked_at": "TIMESTAMP",
        "cor_refusal": "VARCHAR(255)",
        "cor_refused_at": "TIMESTAMP",
        "cor_override_by": "INTEGER",
        "cor_override_at": "TIMESTAMP",
        "cor_override_reason": "VARCHAR(255)",
    }
    missing = {name: kind for name, kind in additions.items() if name not in columns}
    if not missing:
        return
    table_name = db.engine.dialect.identifier_preparer.quote("user_profile")
    with db.engine.begin() as connection:
        for name, kind in missing.items():
            connection.execute(text(f"ALTER TABLE {table_name} ADD COLUMN {name} {kind}"))


def ensure_feedback_anonymity():
    """Take the student out of the feedback table, and add the dedupe key.

    An existing row cannot be made anonymous by editing it, so the student column
    is dropped outright. Feedback rows are the student's words about a class;
    there is no reason for the database to hold who said them.
    """
    if not inspect(db.engine).has_table("feedback"):
        return
    columns = {column["name"] for column in inspect(db.engine).get_columns("feedback")}
    table_name = db.engine.dialect.identifier_preparer.quote("feedback")
    with db.engine.begin() as connection:
        if "student_id" in columns:
            try:
                connection.execute(text(f"ALTER TABLE {table_name} DROP COLUMN student_id"))
            except Exception:
                # SQLite before 3.35 cannot drop a column. The column stays but is
                # never written again, so no new row carries a student.
                pass
        for name, kind in (("session_id", "INTEGER"), ("submission_key", "VARCHAR(64)")):
            if name not in columns:
                connection.execute(text(f"ALTER TABLE {table_name} ADD COLUMN {name} {kind}"))
        try:
            connection.execute(text(
                f"CREATE UNIQUE INDEX IF NOT EXISTS ix_feedback_submission_key "
                f"ON {table_name} (submission_key)"
            ))
        except Exception:
            pass


def feedback_submission_key(user_id, session_id):
    """A one-way value standing in for 'this student, this session'.

    It is the only thing on the row that knows a student was involved, and it can
    only be recomputed by someone holding the server's secret. It is never sent to
    a client and never displayed.
    """
    message = f"feedback-v1:{int(user_id)}:{int(session_id)}".encode()
    return hmac.new(str(app.config["SECRET_KEY"]).encode(), message, hashlib.sha256).hexdigest()


def ensure_totp_columns():
    """Add the two-factor columns to an existing user table."""
    if not inspect(db.engine).has_table("user"):
        return
    columns = {column["name"] for column in inspect(db.engine).get_columns("user")}
    additions = {
        "totp_secret": "VARCHAR(255)",
        "totp_confirmed_at": "TIMESTAMP",
        "totp_last_step": "INTEGER",
    }
    missing = {name: kind for name, kind in additions.items() if name not in columns}
    if not missing:
        return
    table_name = db.engine.dialect.identifier_preparer.quote("user")
    with db.engine.begin() as connection:
        for name, kind in missing.items():
            connection.execute(text(f"ALTER TABLE {table_name} ADD COLUMN {name} {kind}"))


def ensure_enrollment_status_column():
    if not inspect(db.engine).has_table("enrollment"):
        return
    columns = {column["name"] for column in inspect(db.engine).get_columns("enrollment")}
    if "status" in columns:
        return
    table_name = db.engine.dialect.identifier_preparer.quote("enrollment")
    with db.engine.begin() as connection:
        connection.execute(text(
            f"ALTER TABLE {table_name} ADD COLUMN status VARCHAR(20) NOT NULL DEFAULT 'approved'"
        ))


def ensure_class_archive_column():
    if not inspect(db.engine).has_table("class"):
        return
    columns = {column["name"] for column in inspect(db.engine).get_columns("class")}
    if "archived" in columns:
        return
    table_name = db.engine.dialect.identifier_preparer.quote("class")
    with db.engine.begin() as connection:
        connection.execute(text(
            f"ALTER TABLE {table_name} ADD COLUMN archived BOOLEAN NOT NULL DEFAULT false"
        ))
        connection.execute(text(f"ALTER TABLE {table_name} ADD COLUMN archived_at TIMESTAMP"))


def ensure_class_banner_color_column():
    if not inspect(db.engine).has_table("class"):
        return
    columns = {column["name"] for column in inspect(db.engine).get_columns("class")}
    if "banner_color" in columns:
        return
    table_name = db.engine.dialect.identifier_preparer.quote("class")
    with db.engine.begin() as connection:
        connection.execute(text(
            f"ALTER TABLE {table_name} ADD COLUMN banner_color VARCHAR(20)"
        ))


def ensure_session_pulse_column():
    if not inspect(db.engine).has_table("attendance_session"):
        return
    columns = {column["name"] for column in inspect(db.engine).get_columns("attendance_session")}
    if "pulse_enabled" in columns:
        return
    table_name = db.engine.dialect.identifier_preparer.quote("attendance_session")
    with db.engine.begin() as connection:
        connection.execute(text(
            f"ALTER TABLE {table_name} ADD COLUMN pulse_enabled BOOLEAN NOT NULL DEFAULT false"
        ))


def pulse_rate_key():
    """Per student, per session: one script cannot spend another's attempts."""
    payload = request.get_json(silent=True) or {}
    identity = current_user.get_id() if current_user.is_authenticated else forwarded_client_address()
    raw = str(payload.get("ticket") or payload.get("token") or "")
    return f"pulse|{identity}|{raw.split('.', 1)[0][:24]}"


def record_audit(actor_id, action, details=None, *, class_id=None, session_id=None,
                 subject_user_id=None):
    event = AuditLog(actor_id=actor_id, action=action, details=details)
    db.session.add(event)
    if class_id is not None or session_id is not None or subject_user_id is not None:
        db.session.flush()
        db.session.add(AuditLogScope(
            audit_log_id=event.id, class_id=class_id,
            session_id=session_id, subject_user_id=subject_user_id,
        ))
    return event


def public_base_url():
    configured = app.config.get("PUBLIC_BASE_URL")
    if configured:
        return configured
    return request.url_root.rstrip("/")


# The QR code rotates on a fixed time window. Tokens are derived, not stored:
# a token is an HMAC of the session and the window it belongs to, so every
# server instance agrees on which codes are live without sharing state, and a
# scan is checked against the current window plus the one before it.
_QR_IMAGE_CACHE = {}


def qr_secret():
    return str(app.config["SECRET_KEY"]).encode()


def qr_window(now=None):
    now = now or utcnow()
    return int(now.timestamp() // app.config["QR_ROTATION_SECONDS"])


def qr_window_start(window):
    return datetime.fromtimestamp(
        window * app.config["QR_ROTATION_SECONDS"], tz=timezone.utc
    ).replace(tzinfo=None)


def qr_mac(session_id, window):
    digest = hmac.new(
        qr_secret(), f"qr:{session_id}:{window}".encode(), hashlib.sha256
    ).digest()
    return base64.urlsafe_b64encode(digest).decode().rstrip("=")[:22]


def qr_token_for(session_id, window):
    return f"{session_id}.{qr_mac(session_id, window)}"


def qr_seconds_left(now=None):
    now = now or utcnow()
    rotation = app.config["QR_ROTATION_SECONDS"]
    return max(1, math.ceil((qr_window(now) + 1) * rotation - now.timestamp()))


def qr_image_data_uri(raw):
    window_key = (public_base_url(), raw)
    cached = _QR_IMAGE_CACHE.get(window_key)
    if cached:
        return cached
    image = qrcode.make(public_base_url() + "/scan.html?token=" + raw)
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    data_uri = "data:image/png;base64," + base64.b64encode(buffer.getvalue()).decode()
    if len(_QR_IMAGE_CACHE) > 40:
        _QR_IMAGE_CACHE.clear()
    _QR_IMAGE_CACHE[window_key] = data_uri
    return data_uri


def session_qr_payload(session, now=None):
    now = now or utcnow()
    window = qr_window(now)
    raw = qr_token_for(session.id, window)
    return {
        "token": raw,
        "qr": qr_image_data_uri(raw),
        "window": window,
        "rotates_at": utc_isoformat(qr_window_start(window + 1)),
        "seconds_left": qr_seconds_left(now),
        "rotation_seconds": app.config["QR_ROTATION_SECONDS"],
    }


def create_session_qr(session):
    return session_qr_payload(session)


def resolve_qr_token(raw, now=None):
    """Return (session, window_offset, problem) for a scanned code.

    offset 0 is the live window and offset 1 the window just before it, so a
    scan that lands either side of a rotation still works. A token from a
    window further back is reported as rotated rather than invalid, so the
    student is told the code changed instead of being told they typed it wrong.
    """
    now = now or utcnow()
    if "." not in raw:
        return None, None, "token_invalid"
    session_part, mac = raw.split(".", 1)
    if not session_part.isdigit() or not mac:
        return None, None, "token_invalid"
    session = db.session.get(AttendanceSession, int(session_part))
    if session is None:
        return None, None, "token_invalid"
    window = qr_window(now)
    # A pulse session makes the student watch a 30 second rhythm with the code
    # turning over underneath them, so it gets one more window of grace than a
    # plain session does.
    accepted = app.config["QR_ACCEPTED_WINDOWS"] + (1 if session.pulse_enabled else 0)
    for offset in range(accepted):
        if hmac.compare_digest(qr_mac(session.id, window - offset), mac):
            return session, offset, None
    for offset in range(accepted, accepted + 60):
        if hmac.compare_digest(qr_mac(session.id, window - offset), mac):
            return session, offset, "code_rotated"
    return session, None, "token_invalid"


def checkin_ticket_mac(session_id, user_id, expires_ts):
    return hmac.new(
        qr_secret(), f"ticket:{session_id}:{user_id}:{int(expires_ts)}".encode(),
        hashlib.sha256,
    ).digest().hex()[:32]


def issue_checkin_ticket(session_id, user_id, now=None):
    """A short-lived proof that this student scanned a live code.

    A phone can be slow, or spend a while on the camera, and the code will have
    rotated by the time the check-in is submitted. The ticket carries the scan
    past that point without keeping the code itself alive.
    """
    now = now or utcnow()
    expires_ts = int((now + timedelta(seconds=app.config["CHECKIN_TICKET_TTL_SECONDS"])).timestamp())
    return f"{session_id}.{expires_ts}.{checkin_ticket_mac(session_id, user_id, expires_ts)}"


def resolve_checkin_ticket(raw, user_id, now=None):
    now = now or utcnow()
    parts = (raw or "").split(".")
    if len(parts) != 3 or not parts[0].isdigit() or not parts[1].isdigit():
        return None
    session_id, expires_ts, mac = int(parts[0]), int(parts[1]), parts[2]
    if expires_ts < int(now.timestamp()):
        return None
    expected = checkin_ticket_mac(session_id, user_id, expires_ts)
    if not hmac.compare_digest(expected, mac):
        return None
    return db.session.get(AttendanceSession, session_id)


def expected_session_end(session):
    duration = session.duration_minutes or AUTO_CLOSE_DEFAULT_DURATION_MINUTES
    return (session.start_time or utcnow()) + timedelta(minutes=duration)


def session_counts(session):
    present = sum(1 for r in session.records if r.status == "Present")
    late = sum(1 for r in session.records if r.status == "Late")
    review = sum(1 for r in session.records if r.status == "Pending review")
    absent = sum(1 for r in session.records if r.status == "Absent")
    return {"present": present, "late": late, "review": review, "absent": absent}


def session_summary(session):
    counts = session_counts(session)
    return {
        "session_id": session.id,
        "title": session.title,
        "class": session.class_.name if session.class_ else "",
        "section": session.class_.section if session.class_ else "",
        "ended_at": utc_isoformat(session.end_time) if session.end_time else None,
        "present": counts["present"] + counts["late"],
        "absent": counts["absent"],
        "review": counts["review"],
    }


def auto_close_due_sessions(instructor_id=None):
    """Close sessions that have run past their scheduled length.

    There is no background worker, so this runs on the requests that already
    touch sessions. A session closes at its start plus its duration plus a
    short grace, and the students with no record are marked absent then.
    """
    now = utcnow()
    query = AttendanceSession.query.filter(AttendanceSession.status == "active")
    if instructor_id is not None:
        query = query.filter(AttendanceSession.instructor_id == instructor_id)
    closed = []
    for session in query.all():
        if not session.start_time:
            continue
        due = expected_session_end(session) + timedelta(minutes=AUTO_CLOSE_GRACE_MINUTES)
        if now < due:
            continue
        session.status = "ended"
        session.end_time = expected_session_end(session)
        absent = mark_missing_students_absent(session)
        record_audit(session.instructor_id, "session_auto_closed",
                     f"Session {session.id}: {absent} marked absent",
                     class_id=session.class_id, session_id=session.id)
        closed.append(session)
    if closed:
        db.session.commit()
    return [session_summary(session) for session in closed]


def attendance_status_for(session, now=None):
    now = now or utcnow()
    elapsed = max(0, int((now - session.start_time).total_seconds() // 60))
    return "Late" if elapsed >= session.late_threshold_minutes else "Present"


def enrolled_student_ids(class_id):
    return [
        enrollment.user_id
        for enrollment in Enrollment.query.filter_by(class_id=class_id, active=True).all()
    ]


def mark_missing_students_absent(session):
    recorded = {
        record.student_id
        for record in AttendanceRecord.query.filter_by(session_id=session.id).all()
    }
    created = 0
    for student_id in enrolled_student_ids(session.class_id):
        if student_id in recorded:
            continue
        db.session.add(AttendanceRecord(
            session_id=session.id,
            student_id=student_id,
            status="Absent",
            source="session_close",
        ))
        created += 1
    return created


# Gaps are 300 ms apart inside each band, comfortably wider than the 180 ms
# tolerance, so no two rhythms in the space can be mistaken for each other.
PULSE_SHORT_GAPS = (600, 900, 1200, 1500, 1800)
PULSE_LONG_GAPS = (2400, 2700, 3000, 3300, 3600)


def pulse_pattern_for_challenge(previous_pattern=None):
    """A fresh rhythm per challenge: short, long, short.

    Three intervals is what a phone reliably catches from a looping screen. The
    space is 5 x 5 x 5, and the previous rhythm is excluded outright, so a
    replaced rhythm can never be the one that was just on screen and still
    verifies.
    """
    space = [
        [short, long_gap, short_2]
        for short in PULSE_SHORT_GAPS
        for long_gap in PULSE_LONG_GAPS
        for short_2 in PULSE_SHORT_GAPS
    ]
    previous = list(previous_pattern or [])
    if previous:
        space = [pattern for pattern in space if pattern != previous] or space
    return secrets.choice(space)


def previous_pulse_pattern(session_id):
    previous = (
        PulseChallenge.query.filter_by(session_id=session_id)
        .order_by(PulseChallenge.issued_at.desc(), PulseChallenge.id.desc())
        .first()
    )
    if previous is None:
        return None
    return [int(value) for value in previous.pattern.split(",") if value]


def serialize_pulse_challenge(challenge):
    return {
        "pattern": [int(value) for value in challenge.pattern.split(",") if value],
        "flash_ms": challenge.flash_ms,
        "tolerance_ms": challenge.tolerance_ms,
        "expires_at": utc_isoformat(challenge.expires_at),
    }


def active_pulse_challenge(session):
    now = utcnow()
    return PulseChallenge.query.filter(
        PulseChallenge.session_id == session.id,
        PulseChallenge.active.is_(True),
        PulseChallenge.expires_at > now,
    ).order_by(PulseChallenge.id.desc()).first()


def pulse_intervals_match(observed, pattern, tolerance_ms):
    """Compares the measured rhythm with the challenge, position by position.

    Exactly one interval per gap, in the order they happened. Nothing is
    searched for inside a longer list: a list of candidates is an oracle, and
    the whole point of the rhythm is that the phone has to have seen it.
    Tolerance is generous on purpose: a near miss belongs in review, not in a
    rejection.
    """
    if not pattern or not observed or len(observed) != len(pattern):
        return False
    return all(
        abs(int(measured) - int(expected)) <= tolerance_ms
        for measured, expected in zip(observed, pattern)
    )


def record_pulse_verification(record, result, reason, intervals=None, confidence=None,
                              challenge=None):
    verification = PulseVerification.query.filter_by(record_id=record.id).first()
    if verification is None:
        verification = PulseVerification(
            record_id=record.id,
            session_id=record.session_id,
            student_id=record.student_id,
        )
        db.session.add(verification)
    verification.result = result
    verification.reason = reason
    verification.confidence = confidence
    verification.challenge_id = challenge.id if challenge is not None else None
    if intervals is not None:
        verification.intervals = ",".join(str(int(value)) for value in intervals)[:200]
    return verification


def checkin_measurements(record):
    """The numbers a student is shown after a check-in.

    Only what the system actually stored: a distance that was never captured
    stays None, and the interface says so instead of printing a zero.
    """
    check = record.location_check
    session = record.session
    return {
        "distance_meters": round(check.distance_meters, 1)
        if check is not None and check.distance_meters is not None else None,
        "accuracy_meters": round(check.accuracy_meters, 1)
        if check is not None and check.accuracy_meters is not None else None,
        "location_result": check.result if check is not None else None,
        "recorded_at": utc_isoformat(record.recorded_at),
        "session": {
            "title": session.title,
            "class": session.class_.name,
            "section": session.class_.section,
        } if session is not None else None,
    }


def apply_location_review(record, decision, actor_id):
    old_status = record.status
    if decision == "allow":
        elapsed = max(
            0,
            int((record.recorded_at - record.session.start_time).total_seconds() // 60),
        )
        record.status = (
            "Late" if elapsed >= record.session.late_threshold_minutes else "Present"
        )
    else:
        record.status = "Absent"
    check = record.location_check
    check.instructor_decision = decision
    check.reviewed_by = actor_id
    check.reviewed_at = utcnow()
    db.session.add(AttendanceCorrection(
        record_id=record.id,
        actor_id=actor_id,
        old_status=old_status,
        new_status=record.status,
        details=f"Location review: {decision}",
    ))
    record_audit(
        actor_id,
        "attendance_location_reviewed",
        f"Record {record.id}: {decision} as {record.status}",
        class_id=record.session.class_id,
        session_id=record.session_id,
        subject_user_id=record.student_id,
    )
    return record.status


def distance_meters(latitude, longitude, center_latitude, center_longitude):
    earth_radius_meters = 6_371_000
    lat1, lat2 = math.radians(latitude), math.radians(center_latitude)
    delta_lat = lat2 - lat1
    delta_lon = math.radians(center_longitude - longitude)
    haversine = (
        math.sin(delta_lat / 2) ** 2
        + math.cos(lat1) * math.cos(lat2) * math.sin(delta_lon / 2) ** 2
    )
    return 2 * earth_radius_meters * math.asin(math.sqrt(min(1, haversine)))


def classify_location(latitude, longitude, accuracy, center_latitude, center_longitude, radius):
    distance = distance_meters(latitude, longitude, center_latitude, center_longitude)
    if distance + accuracy <= radius:
        result = "verified"
    elif distance - accuracy > radius:
        result = "outside"
    else:
        result = "uncertain"
    return result, distance


def normalize_database_url(database_url):
    if database_url.startswith("postgres://"):
        return "postgresql://" + database_url[len("postgres://"):]
    if database_url.startswith("postgresql+psycopg://"):
        return "postgresql+psycopg2://" + database_url[len("postgresql+psycopg://"):]
    return database_url



def normalize_uploaded_image(data, allowed_formats, output_format):
    try:
        with Image.open(io.BytesIO(data)) as image:
            source_format = image.format
            if source_format not in allowed_formats:
                raise ValueError("Choose a valid JPEG or PNG image")
            if image.width * image.height > MAX_IMAGE_PIXELS:
                raise ValueError("Image dimensions are too large")
            image.verify()
        with Image.open(io.BytesIO(data)) as image:
            image = ImageOps.exif_transpose(image)
            image.load()
            target_format = source_format if output_format == "PRESERVE" else output_format
            if target_format == "JPEG":
                if "A" in image.getbands():
                    rgba = image.convert("RGBA")
                    background = Image.new("RGB", rgba.size, "white")
                    background.paste(rgba, mask=rgba.getchannel("A"))
                    image = background
                else:
                    image = image.convert("RGB")
            elif "A" in image.getbands():
                image = image.convert("RGBA")
            else:
                image = image.convert("RGB")
            output = io.BytesIO()
            save_options = {"optimize": True}
            if target_format == "JPEG":
                save_options["quality"] = 88
            image.save(output, format=target_format, **save_options)
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError) as error:
        raise ValueError("The uploaded image could not be read") from error
    result = output.getvalue()
    if len(result) > MAX_PROFILE_UPLOAD_SIZE:
        raise ValueError("The processed image must be 5 MB or smaller")
    mime = "image/jpeg" if target_format == "JPEG" else "image/png"
    return result, mime


def _student_sort_key(user):
    """Surname, then given name, then student number: the same order the app
    uses everywhere else."""
    surname = (user.last_name or user.surname or "").strip()
    given = (compose_name(user.first_name, user.middle_name) or user.given_name or "").strip()
    parts = (user.name or "").strip().split()
    if not surname and parts:
        surname = parts[-1]
    if not given and len(parts) > 1:
        given = " ".join(parts[:-1])
    return (surname.casefold(), given.casefold(), (user.student_id or "").casefold())


def _report_roster(selected_class, records):
    """Every student who belongs on the sheet: the subject's active roster plus
    anyone holding a record in the range. The union is what keeps the sheet
    honest, because the totals then always add up to the records the report
    preview counted, even for legacy records whose student is no longer enrolled.
    """
    roster = []
    if selected_class:
        roster = User.query.join(Enrollment, Enrollment.user_id == User.id).filter(
            Enrollment.class_id == selected_class.id,
            Enrollment.active.is_(True),
        ).all()
    seen = {student.id for student in roster}
    for record in records:
        if record.student_id in seen:
            continue
        student = record.student
        if student is None:
            continue
        seen.add(student.id)
        roster.append(student)
    return roster


def _per_student_totals(records, students):
    """One row per student, counted from the records already filtered by the
    report's own filters. Attendance % uses recorded Present, Late and Absent
    only, the same rule the dashboard uses, and is None when nothing was
    recorded, so the caller prints a dash instead of NaN or a fake 0%."""
    by_student = {}
    for record in records:
        entry = by_student.setdefault(record.student_id, {
            "Present": 0, "Late": 0, "Absent": 0, "Pending review": 0,
        })
        if record.status in entry:
            entry[record.status] += 1
    out = []
    for student in sorted(students, key=_student_sort_key):
        counts = by_student.get(student.id, {
            "Present": 0, "Late": 0, "Absent": 0, "Pending review": 0,
        })
        settled = counts["Present"] + counts["Late"] + counts["Absent"]
        percentage = round((counts["Present"] + counts["Late"]) * 100 / settled, 1) if settled else None
        parts = (student.name or "").strip().split()
        surname = (student.last_name or student.surname or "").strip() or (parts[-1] if parts else "")
        given = (compose_name(student.first_name, student.middle_name)
                 or (student.given_name or "").strip()
                 or (" ".join(parts[:-1]) if len(parts) > 1 else ""))
        out.append({
            "student_id": student.student_id or "",
            "surname": surname,
            "given_name": given,
            "present": counts["Present"],
            "late": counts["Late"],
            "absent": counts["Absent"],
            "pending": counts["Pending review"],
            "percentage": percentage,
            "settled": settled,
        })
    return out


def create_app():
    # A hosted deployment is a different animal from a laptop: its filesystem is
    # thrown away on every deploy, so a key that changes and a database that
    # lives in a file both look healthy until the day they lose everything. The
    # guards below refuse to start rather than pretend.
    is_production = bool(
        os.environ.get("RENDER")
        or os.environ.get("RENDER_SERVICE_ID")
        or os.environ.get("PUPSCAN_ENV") == "production"
        or os.environ.get("FLASK_ENV") == "production"
    )
    app = Flask(
        __name__,
        static_folder="public/static",
        static_url_path="/static",
    )
    tls_cert = os.environ.get("PUPSCAN_TLS_CERT", "").strip()
    tls_key = os.environ.get("PUPSCAN_TLS_KEY", "").strip()
    if bool(tls_cert) != bool(tls_key):
        raise ValueError("Set both PUPSCAN_TLS_CERT and PUPSCAN_TLS_KEY to enable HTTPS")
    if tls_cert and not os.path.isfile(tls_cert):
        raise ValueError("PUPSCAN_TLS_CERT must point to an existing certificate file")
    if tls_key and not os.path.isfile(tls_key):
        raise ValueError("PUPSCAN_TLS_KEY must point to an existing private key file")
    secret_key = os.environ.get("PUPSCAN_SECRET_KEY", "").strip()
    if is_production and not secret_key:
        raise ValueError(
            "PUPSCAN_SECRET_KEY is not set. On a host the key has to be fixed: a "
            "generated one changes on every restart, which silently signs everyone "
            "out and invalidates every form token."
        )
    if is_production and not os.environ.get("DATABASE_URL", "").strip():
        raise ValueError(
            "DATABASE_URL is not set. This deployment would fall back to a local "
            "sqlite file that is wiped on every deploy, so every record would be "
            "lost. Set DATABASE_URL to the persistent PostgreSQL connection string."
        )
    database_url = normalize_database_url(
        os.environ.get("DATABASE_URL", "sqlite:///pupscan.db")
    )
    if is_production and database_url.startswith("sqlite:"):
        raise ValueError(
            "DATABASE_URL points at a sqlite file. On a host that file is wiped on "
            "every deploy, so set DATABASE_URL to the persistent PostgreSQL "
            "connection string."
        )
    app.config.update(
        SECRET_KEY=secret_key or secrets.token_hex(32),
        # Two-factor is built but switched off until it is turned on for the
        # site, so a deploy cannot lock an Administrator out mid-term.
        TWO_FACTOR_ENABLED=os.environ.get("PUPSCAN_TWO_FACTOR", "").strip() == "1",
        SQLALCHEMY_DATABASE_URI=database_url,
        SQLALCHEMY_TRACK_MODIFICATIONS=False,
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=(
            bool(tls_cert)
            or is_production
            or os.environ.get("PUPSCAN_COOKIE_SECURE", "").lower() in ("1", "true", "yes")
        ),
        MAX_CONTENT_LENGTH=MAX_PROFILE_UPLOAD_SIZE + 1024 * 1024,
        TLS_CERT_FILE=tls_cert or None,
        TLS_KEY_FILE=tls_key or None,
        PERMANENT_SESSION_LIFETIME=timedelta(hours=8),
        CAMPUS_LATITUDE=float(os.environ.get("PUPSCAN_CAMPUS_LATITUDE", "14.699749")),
        CAMPUS_LONGITUDE=float(os.environ.get("PUPSCAN_CAMPUS_LONGITUDE", "121.0821838")),
        GEOFENCE_RADIUS_METERS=float(os.environ.get("PUPSCAN_GEOFENCE_RADIUS_METERS", "100")),
        QR_ROTATION_SECONDS=int(os.environ.get("PUPSCAN_QR_ROTATION_SECONDS", "20")),
        QR_ACCEPTED_WINDOWS=int(os.environ.get("PUPSCAN_QR_ACCEPTED_WINDOWS", "2")),
        CHECKIN_TICKET_TTL_SECONDS=int(os.environ.get("PUPSCAN_CHECKIN_TICKET_TTL_SECONDS", "900")),
        PULSE_CHALLENGE_TTL_SECONDS=int(os.environ.get("PUPSCAN_PULSE_CHALLENGE_TTL_SECONDS", "180")),
        PULSE_FLASH_MS=int(os.environ.get("PUPSCAN_PULSE_FLASH_MS", "350")),
        PULSE_TOLERANCE_MS=int(os.environ.get("PUPSCAN_PULSE_TOLERANCE_MS", "180")),
        PULSE_MIN_INTERVALS=int(os.environ.get("PUPSCAN_PULSE_MIN_INTERVALS", "3")),
        PULSE_MAX_ATTEMPTS=int(os.environ.get("PUPSCAN_PULSE_MAX_ATTEMPTS", "5")),
        PUBLIC_BASE_URL=os.environ.get("PUPSCAN_PUBLIC_BASE_URL", "").strip().rstrip("/"),
    )
    if not 5 <= app.config["QR_ROTATION_SECONDS"] <= 3600:
        raise ValueError("PUPSCAN_QR_ROTATION_SECONDS must be between 5 and 3600")
    if not 1 <= app.config["QR_ACCEPTED_WINDOWS"] <= 6:
        raise ValueError("PUPSCAN_QR_ACCEPTED_WINDOWS must be between 1 and 6")
    if not -90 <= app.config["CAMPUS_LATITUDE"] <= 90:
        raise ValueError("PUPSCAN_CAMPUS_LATITUDE must be between -90 and 90")
    if not -180 <= app.config["CAMPUS_LONGITUDE"] <= 180:
        raise ValueError("PUPSCAN_CAMPUS_LONGITUDE must be between -180 and 180")
    if not 1 <= app.config["GEOFENCE_RADIUS_METERS"] <= 100_000:
        raise ValueError("PUPSCAN_GEOFENCE_RADIUS_METERS must be between 1 and 100000")
    db.init_app(app)
    login_manager = LoginManager(app)
    login_manager.session_protection = "strong"

    @login_manager.user_loader
    def load_user(user_id):
        return db.session.get(User, int(user_id))

    @login_manager.unauthorized_handler
    def unauthorized():
        if request.path.startswith("/api/"):
            return jsonify(error="Authentication required"), 401
        return render_template("index.html")

    csrf = CSRFProtect(app)
    limiter.init_app(app)
    # The shell: the page, its assets, and the two calls the first paint makes.
    # A route limit replaces the default for that route, so these are the only
    # places where a shared campus address escapes the general ceiling.
    app.view_functions["static"] = limiter.limit(SHELL_LIMIT)(app.view_functions["static"])
    app.register_blueprint(auth_bp)

    @app.before_request
    def require_legal_consent():
        consent_exempt_paths = {
            "/api/csrf", "/api/session", "/api/login",
            "/api/logout", "/api/legal-consent",
        }
        if (
            current_user.is_authenticated
            and request.path.startswith("/api/")
            and request.path not in consent_exempt_paths
            and not has_legal_consent(current_user)
        ):
            return jsonify(
                error="Accept the Data Policy and Terms and Conditions before continuing"
            ), 403

    @app.errorhandler(RequestEntityTooLarge)
    def request_entity_too_large(error):
        return jsonify(error="Uploads are limited to 5 MB per file"), 413

    # Every response carries the same policy, set in one place so a route added
    # later cannot quietly miss it. The pages load nothing from anywhere else.
    @app.after_request
    def add_security_headers(response):
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "same-origin")
        response.headers.setdefault(
            "Permissions-Policy", "geolocation=(self), camera=(self), microphone=()"
        )
        response.headers.setdefault(
            "Content-Security-Policy",
            "default-src 'self'; img-src 'self' data: blob:; "
            "style-src 'self' 'unsafe-inline'; "
            "script-src 'self' 'unsafe-inline'; "
            "connect-src 'self'; worker-src 'self' blob:; media-src 'self' blob:; "
            "object-src 'none'; base-uri 'self'; form-action 'self'; "
            "frame-ancestors 'none'",
        )
        if is_production or request.is_secure:
            response.headers.setdefault(
                "Strict-Transport-Security", "max-age=31536000; includeSubDomains"
            )
        return response

    # The link preview's canonical is whatever address was actually fetched. A
    # fixed one made every variant of the link collapse onto the single entry
    # the crawler had already given up on, so a changed card could never show.
    def preview_url():
        base = (app.config.get("PUBLIC_BASE_URL") or request.host_url.rstrip("/")).rstrip("/")
        url = base + request.path
        query = request.query_string.decode("utf-8", "ignore")
        return f"{url}?{query}" if query else url

    @app.context_processor
    def inject_preview_url():
        return {"og_url": preview_url() if has_request_context() else app.config.get("PUBLIC_BASE_URL", "")}

    @app.get("/")
    @limiter.limit(SHELL_LIMIT)
    def index():
        return render_template("index.html")

    # A one-time claim, because production may have no Administrator at all and
    # Render's free tier offers no shell to run make_admin.py. While no account
    # holds the Administrator role, a signed-in account can claim it. The moment
    # one exists the claim is refused, so it cannot be used against the owner
    # later. Nothing about it is a secret, and every claim is audited.
    @app.get("/api/admin-claim")
    @login_required
    def admin_claim_status():
        exists = User.query.filter_by(role="Administrator").count() > 0
        return jsonify(claimable=not exists, role=current_user.role)

    @app.post("/api/admin-claim")
    @login_required
    @limiter.limit("5 per hour")
    def claim_administrator():
        if User.query.filter_by(role="Administrator").count() > 0:
            return jsonify(error="An Administrator already exists"), 409
        if current_user.role == "Administrator":
            return jsonify(claimed=False, role=current_user.role)
        current_user.role = "Administrator"
        record_audit(
            current_user.id,
            "administrator_claimed",
            current_user.username,
            subject_user_id=current_user.id,
        )
        db.session.commit()
        return jsonify(claimed=True, role="Administrator")

    # The Admin page has its own address so a typed URL or a reload lands on it.
    # It is refused for everyone else exactly the way the admin-only APIs are:
    # a signed-out visitor gets the shell (and the sign-in form), a signed-in
    # non-Administrator gets 403, never the page.
    @app.get("/admin")
    @limiter.limit(SHELL_LIMIT)
    def admin_page():
        if not current_user.is_authenticated:
            return render_template("index.html")
        if current_user.role != "Administrator":
            abort(403)
        return render_template("index.html")

    # A second address for the same landing page, so there is a URL the crawler
    # has genuinely never seen. The page is identical; only the canonical differs.
    @app.get("/share")
    def share():
        return render_template("index.html")

    @app.get("/data-policy")
    def data_policy():
        return render_template("data_policy.html")

    @app.get("/terms")
    def terms_and_conditions():
        return render_template("terms.html")

    @app.get("/api/csrf")
    @limiter.limit(SHELL_LIMIT)
    def csrf_token():
        return jsonify(token=generate_csrf())

    @app.get("/image.png")
    def logo():
        return send_from_directory(os.path.join(app.root_path, "public"), "image.png")

    @app.get("/favicon.ico")
    def favicon():
        return send_from_directory(os.path.join(app.root_path, "public"), "favicon.ico",
                                   mimetype="image/vnd.microsoft.icon")

    @app.get("/api/profile")
    @login_required
    def get_profile():
        profile = db.session.get(UserProfile, current_user.id)
        cor_uploaded = bool(
            profile and current_user.role == "Student" and profile.cor_data
        )
        return jsonify(
            id=current_user.id,
            name=display_name(current_user),
            first_name=current_user.first_name,
            middle_name=current_user.middle_name,
            last_name=current_user.last_name,
            surname=current_user.surname,
            given_name=current_user.given_name,
            name_split_uncertain=bool(current_user.name_split_uncertain),
            username=current_user.username,
            role=current_user.role,
            profile_picture_url="/api/profile/photo" if profile and profile.photo_data else None,
            cor_uploaded=cor_uploaded,
            cor_uploaded_at=(
                utc_isoformat(profile.cor_uploaded_at)
                if cor_uploaded and profile.cor_uploaded_at else None
            ),
            cor_status=(profile.cor_status or "awaiting")
            if cor_uploaded else None,
            cor_decision_note=(profile.cor_decision_note if cor_uploaded else None),
            cor_term=(profile.cor_term if profile and cor_uploaded else None),
            cor_academic_year=(profile.cor_academic_year if profile and cor_uploaded else None),
            cor_refusal=(profile.cor_refusal if profile else None),
            cor_refused_at=(
                utc_isoformat(profile.cor_refused_at)
                if profile and profile.cor_refused_at else None
            ),
            cor_override_at=(
                utc_isoformat(profile.cor_override_at)
                if profile and profile.cor_override_at else None
            ),
            cor_override_reason=(profile.cor_override_reason if profile else None),
            verification_label=(
                {"approved": "Verified", "flagged": "Flagged", "awaiting": "Awaiting review"}
                .get(profile.cor_status or "awaiting", "Awaiting review")
                if cor_uploaded else "No certificate yet"
            ) if current_user.role == "Student" else None,
        )

    @app.put("/api/profile")
    @login_required
    def update_profile():
        data = request.get_json(silent=True) or {}
        username = str(data.get("username", current_user.username)).strip()
        new_password = str(data.get("new_password", ""))
        username_changed = username != current_user.username
        if not username_changed and not new_password:
            return jsonify(error="Enter a new username or password to save changes"), 400
        if username_changed and not 3 <= len(username) <= 80:
            return jsonify(error="Username must be between 3 and 80 characters"), 400
        if new_password and not 8 <= len(new_password) <= 128:
            return jsonify(error="New password must be between 8 and 128 characters"), 400
        if not current_user.check_password(str(data.get("current_password", ""))):
            return jsonify(error="Current password is incorrect"), 403
        if username_changed:
            duplicate = User.query.filter(
                User.username == username,
                User.id != current_user.id,
            ).first()
            if duplicate:
                return jsonify(error="That username is already in use"), 409
            current_user.username = username
        if new_password:
            current_user.set_password(new_password)
        record_audit(
            current_user.id,
            "profile_updated",
            "Username or password changed",
            subject_user_id=current_user.id,
        )
        db.session.commit()
        return jsonify(ok=True, username=current_user.username)

    @app.get("/api/users/name-split-report")
    @roles_required("Administrator")
    def name_split_report():
        return jsonify(backfill_user_names())

    @app.get("/api/profile/photo")
    @login_required
    def get_profile_photo():
        profile = db.session.get(UserProfile, current_user.id)
        if not profile or not profile.photo_data:
            return jsonify(error="Profile picture not found"), 404
        response = Response(profile.photo_data, mimetype=profile.photo_mime)
        response.headers["Content-Disposition"] = "inline; filename=profile-picture.jpg"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Cache-Control"] = "private, no-store"
        return response

    @app.post("/api/profile/photo")
    @login_required
    def upload_profile_photo():
        uploaded = request.files.get("file")
        if not uploaded:
            return jsonify(error="Choose a JPEG or PNG profile picture"), 400
        raw_data = uploaded.read(MAX_PROFILE_UPLOAD_SIZE + 1)
        if not raw_data or len(raw_data) > MAX_PROFILE_UPLOAD_SIZE:
            return jsonify(error="Profile pictures must be 5 MB or smaller"), 400
        try:
            image_data, image_mime = normalize_uploaded_image(
                raw_data, {"JPEG", "PNG"}, "JPEG"
            )
        except ValueError as error:
            return jsonify(error=str(error)), 400
        profile = db.session.get(UserProfile, current_user.id)
        if not profile:
            profile = UserProfile(user_id=current_user.id)
            db.session.add(profile)
        profile.photo_data = image_data
        profile.photo_mime = image_mime
        record_audit(
            current_user.id,
            "profile_picture_updated",
            "Profile picture uploaded",
            subject_user_id=current_user.id,
        )
        db.session.commit()
        return jsonify(ok=True, profile_picture_url="/api/profile/photo")

    @app.post("/api/profile/cor")
    @login_required
    def upload_certificate_of_registration():
        if current_user.role != "Student":
            return jsonify(error="Only students can upload a certificate of registration"), 403
        uploaded = request.files.get("file")
        if not uploaded:
            return jsonify(error="Choose a PDF, JPEG, or PNG certificate"), 400
        raw_data = uploaded.read(MAX_PROFILE_UPLOAD_SIZE + 1)
        if not raw_data or len(raw_data) > MAX_PROFILE_UPLOAD_SIZE:
            return jsonify(error="Certificates must be 5 MB or smaller"), 400
        # PDF only: the school generates these itself, and a PDF is the only
        # form whose text can be read back without OCR.
        if not raw_data.startswith(b"%PDF-"):
            return jsonify(error="Upload the certificate as a PDF"), 400
        # Read the document before storing any of it. A certificate is only
        # proof of enrolment for the term it prints, so a certificate for another
        # term, another year level, or another student number is refused here
        # rather than queued for review: a wrong document sitting in the queue is
        # a wrong document waiting to be approved by mistake.
        fields, subjects = cor_parser.read_pdf(raw_data)
        profile = db.session.get(UserProfile, current_user.id)
        today = utcnow().date()
        term_checked = bool(terms_accepting(today))
        problems = certificate_problems(fields, current_user, profile, today)
        override_used = False
        if problems and profile is not None and profile.cor_override_at:
            # An Administrator has allowed this student one certificate outside
            # the current term. That is the only check the override waives; the
            # year level and the student number are still checked.
            remaining = [p for p in problems if p["field"] != "term"]
            override_used = len(remaining) != len(problems)
            problems = remaining
        if problems:
            if profile is None:
                profile = UserProfile(user_id=current_user.id)
                db.session.add(profile)
            # What was refused, and why, so the student and the Administrator can
            # both see it. The file itself is not kept.
            profile.cor_refusal = " ".join(p["message"] for p in problems)[:255]
            profile.cor_refused_at = utcnow()
            record_audit(
                current_user.id,
                "certificate_of_registration_refused",
                "Certificate refused: " + ", ".join(p["field"] for p in problems),
                subject_user_id=current_user.id,
            )
            db.session.commit()
            return jsonify(error=problems[0]["message"], problems=problems), 422

        document_data, document_mime = raw_data, "application/pdf"
        if profile is None:
            profile = UserProfile(user_id=current_user.id)
            db.session.add(profile)
        profile.cor_data = document_data
        profile.cor_mime = document_mime
        profile.cor_uploaded_at = utcnow()
        profile.cor_academic_year = (fields or {}).get("academic_year")
        profile.cor_term = (fields or {}).get("term")
        profile.cor_refusal = None
        profile.cor_refused_at = None
        # A calendar with no term covering today must not block anyone, but it
        # must not pass for a check either. The account is marked so the
        # Administrator can see the term was not verified, and the log says so.
        profile.cor_term_unchecked_at = None if term_checked else utcnow()
        if not term_checked:
            record_audit(
                current_user.id,
                "certificate_term_check_skipped",
                "No academic term covers today, so the certificate's term was not checked",
                subject_user_id=current_user.id,
            )
        # A new document starts the review again: an approval belongs to the
        # file that was approved, not to the student for ever.
        profile.cor_status = "awaiting"
        profile.cor_decided_by = None
        profile.cor_decided_at = None
        profile.cor_decision_note = None
        if override_used:
            record_audit(
                current_user.id,
                "certificate_override_used",
                f"Certificate outside the current term accepted under an override granted by {profile.cor_override_by or 'an Administrator'}",
                subject_user_id=current_user.id,
            )
            profile.cor_override_at = None
            profile.cor_override_by = None
            profile.cor_override_reason = None
        record_audit(
            current_user.id,
            "certificate_of_registration_uploaded",
            "Certificate of registration uploaded",
            subject_user_id=current_user.id,
        )
        db.session.commit()
        # The student sees what was read and confirms it before anything reaches
        # their profile. A certificate that cannot be read is still a certificate,
        # so parsing never fails the upload. The text itself stays in memory and
        # is never logged.
        return jsonify(
            ok=True,
            verified=True,
            verified_at=utc_isoformat(profile.cor_uploaded_at),
            parsed=bool(fields),
            fields=fields or {},
            subjects=subjects,
        )

    @app.post("/api/profile/cor/confirm")
    @login_required
    def confirm_certificate_details():
        """Save what the student confirmed. Nothing here comes from the document
        directly; it comes from the form the student submitted."""
        if current_user.role != "Student":
            return jsonify(error="Only students have a certificate of registration"), 403
        profile = db.session.get(UserProfile, current_user.id)
        if not profile or not profile.cor_data:
            return jsonify(error="Upload a certificate first"), 409
        d = request.get_json(silent=True) or {}
        notes = []

        # The name comes back as three parts. A client that still sends one
        # string is split rather than refused, so nothing is lost on the way.
        if any(key in d for key in ("first_name", "middle_name", "last_name")):
            first_name = " ".join(str(d.get("first_name", "")).split())
            middle_name = " ".join(str(d.get("middle_name", "")).split())
            last_name = " ".join(str(d.get("last_name", "")).split())
        else:
            surname, given, _ = split_full_name(str(d.get("name", "")).strip())
            words = given.split(" ")
            first_name = words[0] if words else ""
            middle_name = " ".join(words[1:]) if len(words) > 1 else ""
            last_name = surname
        confirmed_name = compose_name(first_name, middle_name, last_name)
        if confirmed_name and confirmed_name != display_name(current_user):
            if len(confirmed_name) > 120:
                return jsonify(error="That name is too long"), 400
            if profile.cor_details_confirmed_at:
                notes.append("Your name was already set from a certificate, so it was left unchanged.")
            else:
                set_name_parts(current_user, first_name, middle_name, last_name)

        student_number = str(d.get("student_number", "")).strip()
        if student_number and student_number != (current_user.student_id or ""):
            if len(student_number) > 30:
                return jsonify(error="That student number is too long"), 400
            taken = User.query.filter(
                User.student_id == student_number, User.id != current_user.id
            ).first()
            if taken:
                notes.append("The student number on the certificate belongs to another account.")
            else:
                current_user.student_id = student_number

        def field(key, column, limit):
            value = str(d.get(key, "")).strip()
            if len(value) > limit:
                value = value[:limit]
            setattr(profile, column, value or None)

        field("program", "cor_program", 160)
        field("program_code", "cor_program_code", 30)
        field("campus", "cor_campus", 80)
        field("program_campus", "cor_program_campus", 80)
        field("year_level", "cor_year_level", 30)
        # The year level the student confirms is true for the certificate's
        # academic year, which is what lets it advance with the calendar later.
        profile.cor_year_level_ay = profile.cor_academic_year or (
            terms_accepting(utcnow().date())[0].academic_year
            if terms_accepting(utcnow().date()) else None
        )
        field("section", "cor_section", 30)
        field("address", "cor_address", 200)
        field("contact_number", "cor_contact", 40)

        subjects = d.get("subjects")
        if isinstance(subjects, list):
            cleaned = []
            for subject in subjects[:40]:
                if not isinstance(subject, dict):
                    continue
                cleaned.append({
                    "code": str(subject.get("code", ""))[:40],
                    "title": str(subject.get("title", ""))[:160],
                    "section": str(subject.get("section", ""))[:40],
                    "units": str(subject.get("units", ""))[:10],
                    "credited_units": str(subject.get("credited_units", ""))[:10],
                    "schedule": str(subject.get("schedule", ""))[:120],
                })
            profile.cor_subjects = json.dumps(cleaned)

        profile.cor_details_confirmed_at = utcnow()
        # The audit entry records that details were confirmed, never what they
        # were: the certificate is full of personal data.
        record_audit(
            current_user.id,
            "certificate_details_confirmed",
            "Student confirmed the details read from their certificate",
            subject_user_id=current_user.id,
        )
        db.session.commit()
        return jsonify(ok=True, notes=notes)

    @app.get("/api/dashboard")
    @login_required
    def dashboard():
        if current_user.role == "Administrator":
            return jsonify(
                students=User.query.filter_by(role="Student", active=True).count(),
                instructors=User.query.filter_by(role="Instructor", active=True).count(),
                cor_uploaded_students=UserProfile.query.join(
                    User, UserProfile.user_id == User.id
                ).filter(
                    User.role == "Student",
                    User.active.is_(True),
                    UserProfile.cor_data.isnot(None),
                ).count(),
                classes=Class.query.count(),
                sessions=AttendanceSession.query.count(),
                activity=[{"action": x.action, "details": x.details or "", "time": utc_isoformat(x.created_at)}
                          for x in AuditLog.query.order_by(AuditLog.created_at.desc()).limit(8).all()]
            )
        if current_user.role == "Instructor":
            classes = Class.query.filter_by(instructor_id=current_user.id, archived=False).all()
            ids = [c.id for c in classes]
            active = AttendanceSession.query.filter(
                AttendanceSession.class_id.in_(ids), AttendanceSession.status == "active"
            ).count() if ids else 0
            records = AttendanceRecord.query.join(AttendanceSession).filter(
                AttendanceSession.class_id.in_(ids)
            ).order_by(AttendanceRecord.recorded_at.desc()).limit(10).all() if ids else []
            return jsonify(
                classes=[{"id": c.id, "code": c.code, "name": c.name, "section": c.section,
                          "year_level": class_year_level(c),
                          "schedule": c.schedule or "Schedule not set",
                          "students": Enrollment.query.filter_by(class_id=c.id, active=True).count()}
                         for c in classes],
                active_sessions=active,
                recent=[{"student": display_name(r.student), "status": r.status,
                         "class": r.session.class_.name, "time": utc_isoformat(r.recorded_at)} for r in records]
            )
        enrolled = Enrollment.query.filter_by(user_id=current_user.id, active=True).all()
        records = AttendanceRecord.query.filter_by(student_id=current_user.id).all()
        present = sum(r.status == "Present" for r in records)
        late = sum(r.status == "Late" for r in records)
        absent = sum(r.status == "Absent" for r in records)
        total = present + late + absent
        profile = db.session.get(UserProfile, current_user.id)
        cor_uploaded = bool(profile and profile.cor_data)
        return jsonify(
            percentage=round((present + late) / total * 100, 1) if total else 0,
            present=present, late=late, absent=absent,
            cor_uploaded=cor_uploaded,
            cor_status=(profile.cor_status or "awaiting") if cor_uploaded else None,
            cor_decision_note=(profile.cor_decision_note if cor_uploaded else None),
            classes=[{"id": e.class_.id, "code": e.class_.code, "name": e.class_.name,
                      "section": e.class_.section, "year_level": class_year_level(e.class_),
                      "schedule": e.class_.schedule or "Schedule not set",
                      "instructor": display_name(e.class_.instructor) if e.class_.instructor else "Unassigned"}
                     for e in enrolled],
            records=[{"class": r.session.class_.name, "status": r.status, "time": utc_isoformat(r.recorded_at)}
                     for r in sorted(records, key=lambda r: r.recorded_at, reverse=True)[:20]],
            notifications=[{"id": n.id, "title": n.title, "message": n.message, "read": n.read}
                           for n in Notification.query.filter_by(user_id=current_user.id)
                           .order_by(Notification.created_at.desc()).limit(20).all()]
        )

    # Instructor notifications. Everything here is derived from records the
    # instructor already owns, so there is no second source of truth to drift.
    def seen_notification_keys(user_id):
        rows = Notification.query.filter(
            Notification.user_id == user_id,
            Notification.title.startswith(SEEN_NOTIFICATION_PREFIX),
        ).all()
        return {row.title[len(SEEN_NOTIFICATION_PREFIX):] for row in rows}

    def instructor_notification_items(user):
        now = utcnow()
        items = []
        sessions = AttendanceSession.query.filter_by(instructor_id=user.id).all()
        for s in sessions:
            course = s.class_
            class_label = f"{course.name} · {course.section}" if course else "Class"
            if (s.status == "ended" and s.end_time
                    and s.end_time >= now - timedelta(days=ABSENT_WINDOW_DAYS)):
                absent = sum(1 for r in s.records if r.status == "Absent")
                if absent:
                    items.append({
                        "key": f"absent:session:{s.id}",
                        "kind": "absent",
                        "title": f"{absent} student{'s' if absent != 1 else ''} marked absent",
                        "detail": f"{s.title} · {class_label}",
                        "time": utc_isoformat(s.end_time),
                        "session_id": s.id,
                        "class_id": s.class_id,
                        "session_date": s.session_date.isoformat(),
                    })
            for r in s.records:
                if r.status == "Pending review":
                    items.append({
                        "key": f"review:record:{r.id}",
                        "kind": "review",
                        "title": "Check-in needs review",
                        "detail": f"{display_name(r.student)} · {class_label}",
                        "time": utc_isoformat(r.recorded_at),
                        "session_id": s.id,
                        "record_id": r.id,
                    })
        items.sort(key=lambda item: item["time"], reverse=True)
        seen = seen_notification_keys(user.id)
        for item in items:
            item["read"] = item["key"] in seen
        return items

    @app.get("/api/notifications")
    @roles_required("Instructor")
    def notification_feed():
        items = instructor_notification_items(current_user)
        return jsonify(items=items, unread=sum(1 for item in items if not item["read"]))

    @app.post("/api/notifications/seen")
    @roles_required("Instructor")
    def notification_mark_seen():
        payload = request.get_json(silent=True) or {}
        keys = payload.get("keys")
        if not isinstance(keys, list):
            return jsonify(error="A list of notification keys is required"), 400
        if len(keys) > 200:
            return jsonify(error="Too many notification keys"), 400
        clean = [key.strip()[:150] for key in keys if isinstance(key, str) and key.strip()]
        existing = seen_notification_keys(current_user.id)
        added = 0
        for key in dict.fromkeys(clean):
            if key in existing:
                continue
            db.session.add(Notification(
                user_id=current_user.id,
                title=SEEN_NOTIFICATION_PREFIX + key,
                message="Read marker",
                read=True,
            ))
            added += 1
        if added:
            db.session.commit()
        return jsonify(ok=True, marked=added)

    @app.get("/api/activity")
    @login_required
    def activity_log():
        try:
            page_number = int(request.args.get("page", "1"))
        except ValueError:
            return jsonify(error="Page must be a positive integer"), 400
        if page_number < 1:
            return jsonify(error="Page must be a positive integer"), 400

        query = AuditLog.query.outerjoin(AuditLogScope)
        if current_user.role == "Administrator":
            pass
        elif current_user.role == "Instructor":
            class_ids = [c.id for c in Class.query.filter_by(instructor_id=current_user.id, archived=False).all()]
            visible_events = [
                AuditLog.actor_id == current_user.id,
                AuditLogScope.subject_user_id == current_user.id,
            ]
            if class_ids:
                visible_events.append(AuditLogScope.class_id.in_(class_ids))
            query = query.filter(or_(*visible_events))
        elif current_user.role == "Student":
            query = query.filter(or_(
                AuditLog.actor_id == current_user.id,
                AuditLogScope.subject_user_id == current_user.id,
            ))
        else:
            return jsonify(error="Forbidden"), 403

        page_size = 50
        total = query.count()
        events = query.order_by(AuditLog.created_at.desc(), AuditLog.id.desc()).limit(
            page_size
        ).offset((page_number - 1) * page_size).all()
        return jsonify(
            items=[{
                "id": event.id,
                "actor": display_name(event.actor) if event.actor else "System",
                "actor_role": event.actor.role if event.actor else "System",
                "action": event.action,
                "details": event.details or "",
                "time": utc_isoformat(event.created_at),
            } for event in events],
            page=page_number,
            page_size=page_size,
            total=total,
            has_more=page_number * page_size < total,
        )

    @app.get("/api/admin/monitor")
    @roles_required("Administrator")
    def admin_monitor():
        classes = Class.query.order_by(Class.name, Class.section).all()
        sessions = AttendanceSession.query.order_by(AttendanceSession.created_at.desc()).all()
        records = AttendanceRecord.query.join(AttendanceSession).order_by(
            AttendanceRecord.recorded_at.desc()
        ).limit(100).all()
        return jsonify(
            classes=[{
                "id": c.id, "code": c.code, "name": c.name, "section": c.section,
                "instructor": display_name(c.instructor) if c.instructor else "Unassigned",
                "students": Enrollment.query.filter_by(class_id=c.id, active=True).count()
            } for c in classes],
            sessions=[serialize_session(s) for s in sessions],
            attendance=[{
                "student": display_name(r.student), "student_id": r.student.student_id,
                "class": r.session.class_.name, "section": r.session.class_.section,
                "session": r.session.title, "status": r.status,
                "recorded_at": utc_isoformat(r.recorded_at)
            } for r in records]
        )

    # Administrator management
    @app.get("/api/users")
    @roles_required("Administrator")
    def users():
        role = request.args.get("role")
        search = request.args.get("search", "").lower()
        if role == "all":
            query = User.query
        elif role in ("Student", "Instructor", "Administrator"):
            query = User.query.filter_by(role=role)
        else:
            query = User.query.filter(User.role.in_(["Student", "Instructor"]))
        users = query.order_by(User.name).all()
        if search:
            users = [u for u in users
                     if search in display_name(u).lower() or search in (u.username or "").lower()
                     or search in (u.student_id or "").lower()]
        user_ids = [u.id for u in users]
        classes_by_user = {}
        if user_ids:
            for enrollment, course in (
                db.session.query(Enrollment, Class)
                .join(Class, Class.id == Enrollment.class_id)
                .filter(Enrollment.user_id.in_(user_ids), Enrollment.active.is_(True))
                .all()
            ):
                classes_by_user.setdefault(enrollment.user_id, []).append(
                    f"{course.name} {course.code} {course.section}"
                )
        profiles = {
            profile.user_id: profile
            for profile in UserProfile.query.filter(
                UserProfile.user_id.in_(user_ids)
            ).all()
        } if user_ids else {}
        return jsonify([{"id": u.id, "name": display_name(u), "username": u.username, "email": u.email,
                         "role": u.role, "student_id": u.student_id, "active": u.active,
                         "first_name": u.first_name, "middle_name": u.middle_name,
                         "last_name": u.last_name,
                         "surname": u.surname, "given_name": u.given_name,
                         "classes": classes_by_user.get(u.id, []),
                         "cor_uploaded": bool(
                             u.role == "Student"
                             and profiles.get(u.id)
                             and profiles[u.id].cor_data
                         ),
                         "cor_status": (
                             profiles[u.id].cor_status or "awaiting"
                             if u.role == "Student" and profiles.get(u.id)
                             and profiles[u.id].cor_data else None
                         ),
                         "cor_decided_at": (
                             utc_isoformat(profiles[u.id].cor_decided_at)
                             if u.role == "Student" and profiles.get(u.id)
                             and profiles[u.id].cor_decided_at else None
                         ),
                         "cor_decision_note": (
                             profiles[u.id].cor_decision_note
                             if u.role == "Student" and profiles.get(u.id) else None
                         ),
                         "cor_term": (
                             profiles[u.id].cor_term
                             if u.role == "Student" and profiles.get(u.id) else None
                         ),
                         "cor_academic_year": (
                             profiles[u.id].cor_academic_year
                             if u.role == "Student" and profiles.get(u.id) else None
                         ),
                         "cor_refusal": (
                             profiles[u.id].cor_refusal
                             if u.role == "Student" and profiles.get(u.id) else None
                         ),
                         "cor_override_at": (
                             utc_isoformat(profiles[u.id].cor_override_at)
                             if u.role == "Student" and profiles.get(u.id)
                             and profiles[u.id].cor_override_at else None
                         ),
                         "cor_override_reason": (
                             profiles[u.id].cor_override_reason
                             if u.role == "Student" and profiles.get(u.id) else None
                         ),
                         "cor_term_unchecked_at": (
                             utc_isoformat(profiles[u.id].cor_term_unchecked_at)
                             if u.role == "Student" and profiles.get(u.id)
                             and profiles[u.id].cor_term_unchecked_at else None
                         ),
                         "cor_campus_mismatch": bool(
                             u.role == "Student" and profiles.get(u.id)
                             and profiles[u.id].cor_campus
                             and profiles[u.id].cor_program_campus
                             and profiles[u.id].cor_campus.strip().lower()
                             != profiles[u.id].cor_program_campus.strip().lower()
                         )} for u in users])

    @app.get("/api/users/<int:user_id>/cor")
    @roles_required("Administrator")
    def download_student_cor(user_id):
        student = db.session.get(User, user_id)
        profile = db.session.get(UserProfile, user_id)
        if (
            not student or student.role != "Student"
            or not profile or not profile.cor_data or not profile.cor_mime
        ):
            return jsonify(error="Certificate of registration not found"), 404
        extension = {
            "application/pdf": "pdf",
            "image/jpeg": "jpg",
            "image/png": "png",
        }.get(profile.cor_mime)
        if not extension:
            return jsonify(error="Unsupported certificate format"), 415
        record_audit(
            current_user.id,
            "student_cor_viewed",
            f"Student account {student.id}",
            subject_user_id=student.id,
        )
        db.session.commit()
        response = Response(profile.cor_data, mimetype=profile.cor_mime)
        response.headers["Content-Disposition"] = (
            f"attachment; filename=certificate-of-registration.{extension}"
        )
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Cache-Control"] = "private, no-store"
        return response

    @app.put("/api/users/<int:user_id>/cor-status")
    @roles_required("Administrator")
    def set_cor_status(user_id):
        """The Administrator's decision about a student's certificate."""
        student = db.session.get(User, user_id)
        if not student or student.role != "Student":
            return jsonify(error="Student not found"), 404
        profile = db.session.get(UserProfile, user_id)
        if not profile or not profile.cor_data:
            return jsonify(error="That student has no certificate on file"), 409
        d = request.get_json(silent=True) or {}
        status = str(d.get("status", "")).strip()
        if status not in ("approved", "flagged"):
            return jsonify(error="Choose approved or flagged"), 400
        note = str(d.get("note", "")).strip()[:255]
        if status == "flagged" and not note:
            return jsonify(error="Say why it is flagged, so the student knows what to fix"), 400
        profile.cor_status = status
        profile.cor_decided_by = current_user.id
        profile.cor_decided_at = utcnow()
        profile.cor_decision_note = note or None
        # The audit records the decision, never the document or its contents.
        record_audit(
            current_user.id,
            f"cor_{status}",
            f"Certificate of registration {status}",
            subject_user_id=student.id,
        )
        db.session.commit()
        return jsonify(ok=True, status=status, decided_at=utc_isoformat(profile.cor_decided_at))

    @app.put("/api/users/<int:user_id>/cor-override")
    @roles_required("Administrator")
    def grant_cor_override(user_id):
        """Allow one certificate outside the current term.

        A late enrollee or a transferee can legitimately hold a certificate for a
        term the calendar does not call current. The Administrator says why, and
        that reason is what makes it an exception rather than a hole in the check.
        """
        u = db.session.get(User, user_id)
        if not u or u.role != "Student":
            return jsonify(error="Student not found"), 404
        d = request.get_json(silent=True) or {}
        reason = " ".join(str(d.get("reason", "")).split())
        if not reason:
            return jsonify(error="Say why this certificate is being allowed"), 400
        if len(reason) > 255:
            return jsonify(error="Keep the reason to 255 characters or fewer"), 400
        profile = db.session.get(UserProfile, u.id)
        if not profile:
            profile = UserProfile(user_id=u.id)
            db.session.add(profile)
        profile.cor_override_by = current_user.id
        profile.cor_override_at = utcnow()
        profile.cor_override_reason = reason
        # The reason is the Administrator's own words, never anything read out of
        # a certificate.
        record_audit(current_user.id, "certificate_override_granted", reason,
                     subject_user_id=u.id)
        db.session.commit()
        return jsonify(ok=True, reason=reason)

    @app.delete("/api/users/<int:user_id>/cor-override")
    @roles_required("Administrator")
    def clear_cor_override(user_id):
        u = db.session.get(User, user_id)
        if not u or u.role != "Student":
            return jsonify(error="Student not found"), 404
        profile = db.session.get(UserProfile, u.id)
        if not profile or not profile.cor_override_at:
            return jsonify(error="That student has no override to clear"), 409
        profile.cor_override_by = None
        profile.cor_override_at = None
        profile.cor_override_reason = None
        record_audit(current_user.id, "certificate_override_cleared",
                     "Override withdrawn", subject_user_id=u.id)
        db.session.commit()
        return jsonify(ok=True)

    @app.post("/api/users")
    @roles_required("Administrator")
    def create_user():
        d = request.get_json(silent=True) or {}
        role = d.get("role")
        if role not in ("Student", "Instructor", "Administrator"):
            return jsonify(error="Role must be Student, Instructor, or Administrator"), 400
        username = str(d.get("username", "")).strip()
        email = str(d.get("email", "")).strip().lower()
        password = str(d.get("password", ""))
        name = " ".join(str(d.get("name", "")).split())
        first_name = " ".join(str(d.get("first_name", "")).split())
        middle_name = " ".join(str(d.get("middle_name", "")).split())
        last_name = " ".join(str(d.get("last_name", "")).split())
        student_id = str(d.get("student_id", "")).strip() or None
        if role != "Student":
            student_id = None
        # A student's name is entered as its parts, and only the middle name is
        # optional. An Administrator account has no name fields at all: the
        # username identifies it. An Instructor keeps the single name field.
        if role == "Student" and not (first_name and last_name) and name:
            # An older form still sends one string. Split it rather than refuse
            # a request that carries the name it has.
            surname, given, _ = split_full_name(name)
            words = given.split(" ")
            first_name = first_name or (words[0] if words else "")
            middle_name = middle_name or (" ".join(words[1:]) if len(words) > 1 else "")
            last_name = last_name or surname
        if role == "Student":
            if not first_name or not last_name:
                return jsonify(error="Enter the student's first and last name"), 400
            if any(len(part) > 80 for part in (first_name, middle_name, last_name)):
                return jsonify(error="Each part of the name must be 80 characters or fewer"), 400
            if len(compose_name(first_name, middle_name, last_name)) > 120:
                return jsonify(error="That name is too long"), 400
        elif role == "Instructor":
            if not name or len(name) > 120:
                return jsonify(error="Name is required and must be 120 characters or fewer"), 400
        if len(username) < 3 or len(password) < 8:
            return jsonify(error="Username is required and password must be at least 8 characters"), 400
        if not is_valid_email(email):
            return jsonify(error="Enter a valid email address, such as name@example.com"), 400
        if role == "Student" and not student_id:
            return jsonify(error="Student ID is required for student accounts"), 400
        if student_id and len(student_id) > 30:
            return jsonify(error="Student ID must be 30 characters or fewer"), 400
        duplicate_conditions = [User.username == username, User.email == email]
        if student_id:
            duplicate_conditions.append(User.student_id == student_id)
        if User.query.filter(or_(*duplicate_conditions)).first():
            return jsonify(error="Username, email, or Student ID already exists"), 409
        u = User(username=username, role=role,
                 name=username if role == "Administrator" else name,
                 email=email, student_id=student_id if role == "Student" else None)
        u.set_password(password)
        if role == "Student":
            set_name_parts(u, first_name, middle_name, last_name)
        elif role == "Instructor":
            apply_name_split(u)
        db.session.add(u)
        db.session.flush()
        record_audit(current_user.id, "user_created", f"{role}: {display_name(u)}",
                     subject_user_id=u.id)
        db.session.commit()
        return jsonify(id=u.id), 201

    @app.put("/api/users/<int:user_id>")
    @roles_required("Administrator")
    def update_user(user_id):
        u = db.session.get(User, user_id)
        if not u:
            return jsonify(error="User not found"), 404
        d = request.get_json(silent=True) or {}
        if "email" in d:
            email = str(d["email"]).strip().lower()
            if not is_valid_email(email):
                return jsonify(error="Enter a valid email address, such as name@example.com"), 400
            duplicate = User.query.filter(User.email == email, User.id != u.id).first()
            if duplicate:
                return jsonify(error="That email is already in use"), 409
            u.email = email
        if u.role == "Student" and any(
            part in d for part in ("first_name", "middle_name", "last_name")
        ):
            first_name = " ".join(str(d.get("first_name", u.first_name or "")).split())
            middle_name = " ".join(str(d.get("middle_name", u.middle_name or "")).split())
            last_name = " ".join(str(d.get("last_name", u.last_name or "")).split())
            if not first_name or not last_name:
                return jsonify(error="Enter the student's first and last name"), 400
            if any(len(part) > 80 for part in (first_name, middle_name, last_name)):
                return jsonify(error="Each part of the name must be 80 characters or fewer"), 400
            if len(compose_name(first_name, middle_name, last_name)) > 120:
                return jsonify(error="That name is too long"), 400
            # The register's surname sort and the single name string are written
            # from the parts here, in one place.
            set_name_parts(u, first_name, middle_name, last_name)
        elif "name" in d:
            if u.role == "Administrator":
                return jsonify(error="Administrator accounts are identified by username, not by a name"), 400
            u.name = " ".join(str(d["name"]).split()) or None
            # Keep the register's surname sort in step with a corrected name.
            apply_name_split(u)
        if "student_id" in d:
            u.student_id = str(d["student_id"]).strip() or None
        if "active" in d:
            u.active = bool(d["active"])
        if d.get("password"):
            if len(d["password"]) < 8:
                return jsonify(error="Password must be at least 8 characters"), 400
            u.set_password(d["password"])
        record_audit(current_user.id, "user_updated", u.username, subject_user_id=u.id)
        db.session.commit()
        return jsonify(ok=True)

    @app.delete("/api/users/<int:user_id>")
    @roles_required("Administrator")
    def delete_user(user_id):
        u = db.session.get(User, user_id)
        if not u:
            return jsonify(error="User not found"), 404
        if u.id == current_user.id:
            return jsonify(error="You cannot remove your own account"), 409
        if u.role == "Administrator" and User.query.filter_by(role="Administrator").count() <= 1:
            return jsonify(error="At least one Administrator must remain"), 409
        has_records = AttendanceRecord.query.filter_by(student_id=u.id).count() > 0
        has_enrolments = Enrollment.query.filter_by(user_id=u.id).count() > 0
        if not has_records and not has_enrolments:
            # Nothing depends on this account, so it goes for good.
            username = u.username
            db.session.delete(u)
            record_audit(current_user.id, "user_deleted", username)
            db.session.commit()
            return jsonify(deleted=True, deactivated=False)
        u.active = False
        record_audit(current_user.id, "user_deactivated", u.username, subject_user_id=u.id)
        db.session.commit()
        return jsonify(deleted=False, deactivated=True)

    @app.route("/api/classes", methods=["GET", "POST"])
    @login_required
    def classes():
        if request.method == "POST":
            if current_user.role not in ("Administrator", "Instructor"):
                return jsonify(error="Forbidden"), 403
            d = request.get_json(silent=True) or {}
            code = str(d.get("code", "")).strip()
            name = str(d.get("name", "")).strip()
            section = str(d.get("section", "")).strip()
            year_level = str(d.get("year_level", "")).strip()
            if not code or not name or not section:
                return jsonify(error="Course code, subject name, and section are required"), 400
            if year_level not in YEAR_LEVELS:
                return jsonify(error="Select a valid year level"), 400
            raw_banner = str(d.get("banner_color") or "").strip()
            if raw_banner and class_banner_color(raw_banner) is None:
                return jsonify(error="Select one of the banner colours"), 400
            if current_user.role == "Instructor":
                instructor_id = current_user.id
            else:
                raw_instructor_id = str(d.get("instructor_id", "")).strip()
                if not raw_instructor_id.isdecimal():
                    return jsonify(error="Select an active instructor account"), 400
                instructor_id = int(raw_instructor_id)
            instructor = db.session.get(User, instructor_id)
            if not instructor or instructor.role != "Instructor" or not instructor.active:
                return jsonify(error="Select an active instructor account"), 400
            c = Class(code=code, name=name, section=section, year_level=year_level,
                      banner_color=class_banner_color(raw_banner),
                      room=str(d.get("room", "")).strip(), schedule=str(d.get("schedule", "")).strip(),
                      instructor_id=instructor_id)
            db.session.add(c)
            db.session.flush()
            record_audit(current_user.id, "class_created", c.name, class_id=c.id)
            db.session.commit()
            return jsonify(id=c.id), 201
        # The report subject picker asks for archived classes too, so an
        # archived subject's records stay reachable; every other list does not.
        include_archived = (
            request.args.get("include_archived") == "1"
            and current_user.role in ("Administrator", "Instructor")
        )
        if current_user.role == "Administrator":
            rows = Class.query.all() if include_archived else Class.query.filter_by(archived=False).all()
        elif current_user.role == "Instructor":
            query = Class.query.filter_by(instructor_id=current_user.id)
            rows = query.all() if include_archived else query.filter_by(archived=False).all()
        else:
            rows = [e.class_ for e in Enrollment.query.filter_by(user_id=current_user.id, active=True).all()
                    if not e.class_.archived]
        return jsonify([{"id": c.id, "code": c.code, "name": c.name, "section": c.section,
                         "archived": bool(c.archived),
                         "year_level": class_year_level(c),
                         "banner_color": c.banner_color,
                         "room": c.room, "schedule": c.schedule,
                         "instructor_id": c.instructor_id,
                         "instructor": display_name(c.instructor) if c.instructor else None,
                         "students": Enrollment.query.filter_by(class_id=c.id, active=True).count(),
                         "pending_requests": Enrollment.query.filter_by(
                             class_id=c.id, status="pending"
                         ).count() if current_user.role != "Student" else 0}
                        for c in rows])

    @app.delete("/api/classes/<int:class_id>")
    @login_required
    def delete_class(class_id):
        if current_user.role not in ("Instructor", "Administrator"):
            return jsonify(error="Forbidden"), 403
        c = db.session.get(Class, class_id)
        if not c:
            return jsonify(error="Class not found"), 404
        if current_user.role == "Instructor" and c.instructor_id != current_user.id:
            return jsonify(error="Forbidden"), 403
        sessions = AttendanceSession.query.filter_by(class_id=c.id).count()
        records = AttendanceRecord.query.join(
            AttendanceSession, AttendanceSession.id == AttendanceRecord.session_id
        ).filter(AttendanceSession.class_id == c.id).count()
        if sessions or records:
            # Attendance lives under this class. Archive it so the records stay
            # readable, and take it out of every list and enrolment view.
            c.archived = True
            c.archived_at = utcnow()
            record_audit(current_user.id, "class_archived", c.name, class_id=c.id)
            db.session.commit()
            return jsonify(archived=True, deleted=False, sessions=sessions, records=records)
        name = c.name
        db.session.delete(c)
        record_audit(current_user.id, "class_deleted", name)
        db.session.commit()
        return jsonify(archived=False, deleted=True)

    @app.get("/api/classes/catalog")
    @roles_required("Student")
    def class_catalog():
        enrollments = {
            e.class_id: e for e in Enrollment.query.filter_by(
                user_id=current_user.id
            ).all()
        }
        rows = Class.query.join(User, Class.instructor_id == User.id).filter(
            User.role == "Instructor", User.active.is_(True), Class.archived.is_(False)
        ).order_by(Class.name, Class.section).all()
        return jsonify([{
            "id": c.id, "code": c.code, "name": c.name, "section": c.section,
            "year_level": class_year_level(c),
            "banner_color": c.banner_color,
            "room": c.room, "schedule": c.schedule,
            "instructor": display_name(c.instructor) if c.instructor else "Unassigned",
            "enrolled": bool(enrollments.get(c.id) and enrollments[c.id].active),
            "enrollment_status": (
                enrollments[c.id].status
                if enrollments.get(c.id) and enrollments[c.id].status in ("pending", "rejected")
                else "approved" if enrollments.get(c.id) and enrollments[c.id].active
                else "none"
            )
        } for c in rows])

    @app.post("/api/classes/<int:class_id>/join")
    @roles_required("Student")
    def join_class(class_id):
        c = db.session.get(Class, class_id)
        if c is not None and c.archived:
            return jsonify(error="This class is no longer open"), 409
        if not current_user.active:
            return jsonify(error="Your account is inactive and cannot enroll"), 403
        if not c or not c.instructor or c.instructor.role != "Instructor" or not c.instructor.active:
            return jsonify(error="This class is not currently open for enrollment"), 404
        enrollment = Enrollment.query.filter_by(class_id=c.id, user_id=current_user.id).first()
        if enrollment and (enrollment.active or enrollment.status == "pending"):
            if enrollment.status == "pending":
                return jsonify(error="Your enrollment request is awaiting instructor approval"), 409
            return jsonify(error="You are already enrolled in this class"), 409
        if enrollment:
            enrollment.active = False
            enrollment.status = "pending"
        else:
            db.session.add(Enrollment(
                class_id=c.id, user_id=current_user.id, active=False, status="pending",
            ))
        record_audit(current_user.id, "enrollment_requested",
                     f"{current_user.username} requested {c.code} {c.section}",
                     class_id=c.id, subject_user_id=current_user.id)
        db.session.commit()
        return jsonify(ok=True, status="pending"), 202

    @app.put("/api/classes/<int:class_id>")
    @roles_required("Administrator", "Instructor")
    def update_class(class_id):
        c = db.session.get(Class, class_id)
        if not c:
            return jsonify(error="Class not found"), 404
        if current_user.role == "Instructor" and c.instructor_id != current_user.id:
            return jsonify(error="You can only edit classes assigned to you"), 403
        d = request.get_json(silent=True) or {}
        if "banner_color" in d:
            raw_banner = str(d["banner_color"] or "").strip()
            if raw_banner and class_banner_color(raw_banner) is None:
                return jsonify(error="Select one of the banner colours"), 400
            c.banner_color = class_banner_color(raw_banner)
        if "year_level" in d:
            year_level = str(d["year_level"] or "").strip()
            if year_level not in YEAR_LEVELS:
                return jsonify(error="Select a valid year level"), 400
            c.year_level = year_level
        fields = ("code", "name", "section", "room", "schedule")
        for field in fields:
            if field in d:
                setattr(c, field, d[field] or None)
        if current_user.role == "Administrator" and "instructor_id" in d:
            raw_instructor_id = str(d["instructor_id"] or "").strip()
            if not raw_instructor_id.isdecimal():
                return jsonify(error="Select an active instructor account"), 400
            instructor_id = int(raw_instructor_id)
            instructor = db.session.get(User, instructor_id)
            if not instructor or instructor.role != "Instructor" or not instructor.active:
                return jsonify(error="Select an active instructor account"), 400
            c.instructor_id = instructor_id
        elif current_user.role == "Instructor":
            c.instructor_id = current_user.id
        record_audit(current_user.id, "class_updated", c.name, class_id=c.id)
        db.session.commit()
        return jsonify(ok=True)

    @app.post("/api/classes/<int:class_id>/enroll")
    @roles_required("Administrator")
    def enroll_student(class_id):
        d = request.get_json(silent=True) or {}
        student_id = str(d.get("student_id", "")).strip()
        if not student_id or len(student_id) > 30:
            return jsonify(error="Student ID is required and must be 30 characters or fewer"), 400
        c = db.session.get(Class, class_id)
        if not c or not c.instructor or c.instructor.role != "Instructor" or not c.instructor.active:
            return jsonify(error="This class is not currently open for enrollment"), 404
        u = User.query.filter_by(student_id=student_id, role="Student").first()
        if not u or not u.active:
            return jsonify(error="No active student was found with that Student ID"), 404
        existing = Enrollment.query.filter_by(class_id=class_id, user_id=u.id).first()
        if existing:
            if existing.active and existing.status == "approved":
                return jsonify(error="This student is already enrolled in the class"), 409
            existing.active = True
            existing.status = "approved"
        else:
            db.session.add(Enrollment(
                class_id=class_id, user_id=u.id, active=True, status="approved",
            ))
        record_audit(current_user.id, "student_enrolled",
                     f"{u.username} enrolled in {c.code} {c.section}",
                     class_id=c.id, subject_user_id=u.id)
        db.session.commit()
        return jsonify(ok=True)

    @app.get("/api/classes/<int:class_id>/enrollment-requests")
    @roles_required("Administrator", "Instructor")
    def enrollment_requests(class_id):
        c = db.session.get(Class, class_id)
        if not c:
            return jsonify(error="Class not found"), 404
        if current_user.role == "Instructor" and c.instructor_id != current_user.id:
            return jsonify(error="You can only review requests for your assigned classes"), 403
        rows = Enrollment.query.filter_by(class_id=c.id, status="pending").join(User).order_by(User.name).all()
        return jsonify([{
            "id": enrollment.id,
            "name": enrollment.user.name,
            "student_id": enrollment.user.student_id,
            "username": enrollment.user.username,
        } for enrollment in rows])

    @app.put("/api/classes/<int:class_id>/enrollment-requests/<int:enrollment_id>")
    @roles_required("Administrator", "Instructor")
    def review_enrollment_request(class_id, enrollment_id):
        c = db.session.get(Class, class_id)
        if not c:
            return jsonify(error="Class not found"), 404
        if current_user.role == "Instructor" and c.instructor_id != current_user.id:
            return jsonify(error="You can only review requests for your assigned classes"), 403
        enrollment = db.session.get(Enrollment, enrollment_id)
        if not enrollment or enrollment.class_id != c.id:
            return jsonify(error="Enrollment request not found"), 404
        if enrollment.status != "pending":
            return jsonify(error="This request has already been reviewed"), 409
        decision = (request.get_json(silent=True) or {}).get("decision")
        if decision not in ("approve", "reject"):
            return jsonify(error="Choose approve or reject"), 400
        enrollment.status = "approved" if decision == "approve" else "rejected"
        enrollment.active = decision == "approve"
        action = "enrollment_approved" if decision == "approve" else "enrollment_rejected"
        record_audit(current_user.id, action, enrollment.user.username,
                     class_id=c.id, subject_user_id=enrollment.user_id)
        db.session.commit()
        return jsonify(ok=True, status=enrollment.status)

    @app.get("/api/classes/<int:class_id>/students")
    @login_required
    def class_students(class_id):
        c = db.session.get(Class, class_id)
        if not c:
            return jsonify(error="Class not found"), 404
        if current_user.role == "Instructor" and c.instructor_id != current_user.id:
            return jsonify(error="Forbidden"), 403
        if current_user.role == "Student":
            enrolled = Enrollment.query.filter_by(class_id=class_id, user_id=current_user.id, active=True).first()
            if not enrolled:
                return jsonify(error="Forbidden"), 403
        rows = Enrollment.query.filter_by(class_id=class_id, active=True).all()
        people = sorted((e.user for e in rows), key=name_sort_key)
        return jsonify([{"id": person.id, "name": person.name,
                         "student_id": person.student_id, "username": person.username,
                         "surname": person.surname, "given_name": person.given_name,
                         "name_split_uncertain": bool(person.name_split_uncertain)}
                        for person in people])

    # Attendance sessions
    @app.route("/api/sessions", methods=["GET", "POST"])
    @login_required
    def sessions():
        if request.method == "POST":
            if current_user.role != "Instructor":
                return jsonify(error="Forbidden"), 403
            d = request.get_json(silent=True) or {}
            c = db.session.get(Class, d.get("class_id"))
            if not c or c.instructor_id != current_user.id:
                return jsonify(error="Class is not assigned to you"), 403
            if c.archived:
                return jsonify(error="This class has been archived"), 409
            try:
                sd = date.fromisoformat(d["session_date"])
                late_threshold = int(d.get("late_threshold_minutes", 15))
                duration_minutes = int(d.get("duration_minutes", AUTO_CLOSE_DEFAULT_DURATION_MINUTES))
            except (KeyError, TypeError, ValueError):
                return jsonify(error="A valid session date and late threshold are required"), 400
            title = str(d.get("title", "")).strip()
            if not title or len(title) > 160:
                return jsonify(error="Session title is required and must be 160 characters or fewer"), 400
            if not 0 <= late_threshold <= 240:
                return jsonify(error="Late threshold must be between 0 and 240 minutes"), 400
            if not 15 <= duration_minutes <= 480:
                return jsonify(error="Session length must be between 15 and 480 minutes"), 400
            s = AttendanceSession(class_id=c.id, instructor_id=current_user.id,
                                  title=title, session_date=sd, start_time=utcnow(),
                                  late_threshold_minutes=late_threshold,
                                  duration_minutes=duration_minutes,
                                  status="draft",
                                  pulse_enabled=d.get("pulse_enabled") is True)
            db.session.add(s)
            db.session.flush()
            record_audit(current_user.id, "session_created", f"Session {s.id}: {s.title}",
                         class_id=c.id, session_id=s.id)
            db.session.commit()
            return jsonify(id=s.id), 201
        auto_close_due_sessions(
            current_user.id if current_user.role == "Instructor" else None
        )
        if current_user.role == "Administrator":
            rows = AttendanceSession.query.order_by(AttendanceSession.created_at.desc()).all()
        elif current_user.role == "Instructor":
            rows = AttendanceSession.query.filter_by(instructor_id=current_user.id).order_by(
                AttendanceSession.created_at.desc()).all()
        else:
            class_ids = [e.class_id for e in Enrollment.query.filter_by(user_id=current_user.id, active=True).all()]
            rows = AttendanceSession.query.filter(AttendanceSession.class_id.in_(class_ids)).order_by(
                AttendanceSession.created_at.desc()).all() if class_ids else []
        return jsonify([serialize_session(s) for s in rows])

    def serialize_session(s):
        can_review_locations = current_user.role in ("Instructor", "Administrator")
        challenge = None
        if can_review_locations and s.pulse_enabled:
            challenge = active_pulse_challenge(s)
        pulse_state = {
            "enabled": bool(s.pulse_enabled),
            "challenge_active": challenge is not None,
            "expires_at": utc_isoformat(challenge.expires_at) if challenge else None,
        }
        records = [{
            "id": r.id, "student": display_name(r.student), "user_id": r.student_id,
            "student_id": r.student.student_id,
            "status": r.status, "recorded_at": utc_isoformat(r.recorded_at),
            "location": ({
                "result": r.location_check.result,
                "distance_meters": round(r.location_check.distance_meters, 1)
                if r.location_check.distance_meters is not None else None,
                "accuracy_meters": round(r.location_check.accuracy_meters, 1)
                if r.location_check.accuracy_meters is not None else None,
                "decision": r.location_check.instructor_decision,
            } if can_review_locations and r.location_check else None),
            "pulse": ({
                "result": r.pulse.result if r.pulse else "awaiting",
                "reason": r.pulse.reason if r.pulse else None,
            } if can_review_locations and s.pulse_enabled else None),
        } for r in s.records]
        return {"id": s.id, "title": s.title, "class_id": s.class_id, "class": s.class_.name,
                "section": s.class_.section, "status": s.status, "session_date": s.session_date.isoformat(),
                "duration_minutes": s.duration_minutes,
                "expected_end": (utc_isoformat(expected_session_end(s)) if s.start_time else None),
                "end_time": utc_isoformat(s.end_time) if s.end_time else None,
                "late_threshold_minutes": s.late_threshold_minutes,
                "pulse": pulse_state,
                "records": records}

    @app.put("/api/sessions/<int:session_id>")
    @roles_required("Instructor")
    def update_session(session_id):
        s = db.session.get(AttendanceSession, session_id)
        if not s or s.instructor_id != current_user.id:
            return jsonify(error="Forbidden"), 403
        if s.status != "draft":
            return jsonify(error="Only draft sessions can be edited"), 409
        d = request.get_json(silent=True) or {}
        for field in ("title", "late_threshold_minutes"):
            if field in d:
                setattr(s, field, d[field])
        if d.get("session_date"):
            s.session_date = date.fromisoformat(d["session_date"])
        record_audit(current_user.id, "session_updated", f"Session {s.id}: {s.title}",
                     class_id=s.class_id, session_id=s.id)
        db.session.commit()
        return jsonify(ok=True)

    @app.get("/api/sessions/summary")
    @roles_required("Instructor")
    def session_close_summaries():
        return jsonify(auto_close_due_sessions(current_user.id))

    @app.post("/api/sessions/<int:session_id>/reopen")
    @roles_required("Instructor")
    def reopen_session(session_id):
        session = db.session.get(AttendanceSession, session_id)
        if not session or session.instructor_id != current_user.id:
            return jsonify(error="Forbidden"), 403
        if session.status != "ended":
            return jsonify(error="Only a closed session can be reopened"), 409
        removed = AttendanceRecord.query.filter_by(
            session_id=session.id, status="Absent", source="session_close",
        ).delete()
        session.status = "active"
        session.end_time = None
        session.start_time = utcnow()
        record_audit(current_user.id, "session_reopened",
                     f"Session {session.id}: reopened, {removed} automatic absences cleared",
                     class_id=session.class_id, session_id=session.id)
        db.session.commit()
        return jsonify(ok=True, cleared_absences=removed)

    @app.post("/api/sessions/<int:session_id>/start")
    @roles_required("Instructor")
    def start_session(session_id):
        s = db.session.get(AttendanceSession, session_id)
        if not s or s.instructor_id != current_user.id:
            return jsonify(error="Forbidden"), 403
        if s.class_.archived:
            return jsonify(error="This class has been archived, so its sessions cannot start"), 409
        if s.status != "draft":
            return jsonify(error="Session is not in draft status"), 409
        s.status = "active"
        s.start_time = utcnow()
        s.end_time = None
        record_audit(current_user.id, "session_started", f"Session {s.id}",
                     class_id=s.class_id, session_id=s.id)
        qr_data = create_session_qr(s)
        db.session.commit()
        return jsonify(qr_data)

    @app.delete("/api/sessions/<int:session_id>")
    @roles_required("Instructor")
    def delete_session(session_id):
        s = db.session.get(AttendanceSession, session_id)
        if not s or s.instructor_id != current_user.id:
            return jsonify(error="Forbidden"), 403
        if s.status == "active":
            return jsonify(error="End the session before removing it"), 409
        records = AttendanceRecord.query.filter_by(session_id=s.id).count()
        if records:
            return jsonify(error="This session has attendance records, so it cannot be deleted"), 409
        title = s.title
        db.session.delete(s)
        record_audit(current_user.id, "session_deleted", title, class_id=s.class_id)
        db.session.commit()
        return jsonify(deleted=True)

    @app.get("/api/sessions/<int:session_id>/qr")
    @roles_required("Instructor")
    def session_qr_state(session_id):
        s = db.session.get(AttendanceSession, session_id)
        if not s or s.instructor_id != current_user.id:
            return jsonify(error="Forbidden"), 403
        if s.status != "active":
            return jsonify(error="QR codes are available only for active sessions",
                           reason="session_inactive"), 409
        return jsonify(session_qr_payload(s))

    @app.post("/api/sessions/<int:session_id>/qr")
    @roles_required("Instructor")
    def refresh_session_qr(session_id):
        s = db.session.get(AttendanceSession, session_id)
        if not s or s.instructor_id != current_user.id:
            return jsonify(error="Forbidden"), 403
        if s.status != "active":
            return jsonify(error="QR codes are available only for active sessions"), 409
        return jsonify(session_qr_payload(s))

    @app.post("/api/sessions/<int:session_id>/pulse/start")
    @roles_required("Instructor")
    def start_pulse_challenge(session_id):
        s = db.session.get(AttendanceSession, session_id)
        if not s or s.instructor_id != current_user.id:
            return jsonify(error="Forbidden"), 403
        if not s.pulse_enabled:
            return jsonify(error="This session does not use pulse confirmation"), 409
        if s.status != "active":
            return jsonify(error="Pulse confirmation runs only while the session is active"), 409
        PulseChallenge.query.filter_by(session_id=s.id, active=True).update({"active": False})
        challenge = PulseChallenge(
            session_id=s.id,
            pattern=",".join(str(value) for value in pulse_pattern_for_challenge(
                previous_pulse_pattern(session_id))),
            flash_ms=app.config["PULSE_FLASH_MS"],
            tolerance_ms=app.config["PULSE_TOLERANCE_MS"],
            expires_at=utcnow() + timedelta(seconds=app.config["PULSE_CHALLENGE_TTL_SECONDS"]),
            issued_by=current_user.id,
        )
        db.session.add(challenge)
        record_audit(current_user.id, "pulse_challenge_issued", f"Session {s.id}",
                     class_id=s.class_id, session_id=s.id)
        db.session.commit()
        return jsonify(serialize_pulse_challenge(challenge))

    @app.post("/api/sessions/<int:session_id>/pulse/stop")
    @roles_required("Instructor")
    def stop_pulse_challenge(session_id):
        s = db.session.get(AttendanceSession, session_id)
        if not s or s.instructor_id != current_user.id:
            return jsonify(error="Forbidden"), 403
        PulseChallenge.query.filter_by(session_id=s.id, active=True).update({"active": False})
        record_audit(current_user.id, "pulse_challenge_stopped", f"Session {s.id}",
                     class_id=s.class_id, session_id=s.id)
        db.session.commit()
        return jsonify(ok=True)

    @app.post("/api/attendance/pulse")
    @roles_required("Student")
    @limiter.limit("5 per minute", key_func=pulse_rate_key, exempt_when=limits_off)
    def submit_pulse_report():
        d = request.get_json(silent=True) or {}
        raw = str(d.get("token", "")).strip()
        ticket = str(d.get("ticket", "")).strip()
        if not raw and not ticket:
            return jsonify(error="QR token is required", reason="token_missing"), 400
        s = resolve_checkin_ticket(ticket, current_user.id) if ticket else None
        if s is None:
            if not raw:
                return jsonify(error="This check-in code is not valid", reason="token_invalid"), 410
            s, window_offset, problem = resolve_qr_token(raw)
            if s is None or problem:
                return jsonify(error="This check-in code is not valid", reason="token_invalid"), 410
        record = AttendanceRecord.query.filter_by(
            session_id=s.id, student_id=current_user.id,
        ).first()
        if record is None:
            return jsonify(error="Check in first, then confirm with the camera",
                           reason="not_checked_in"), 409
        if not s.pulse_enabled:
            return jsonify(error="This session does not use pulse confirmation",
                           reason="pulse_not_enabled"), 409
        if record.pulse is not None and record.pulse.result == "verified":
            # A repeat attempt on a record that already matched. The gaps come
            # from what was stored, not from a fresh assumption.
            stored_challenge = (
                db.session.get(PulseChallenge, record.pulse.challenge_id)
                if record.pulse.challenge_id else None
            )
            matched = expected = None
            if stored_challenge is not None and record.pulse.intervals:
                stored_pattern = [int(value) for value in stored_challenge.pattern.split(",") if value]
                stored_intervals = [int(value) for value in record.pulse.intervals.split(",") if value]
                expected = len(stored_pattern)
                if len(stored_intervals) == len(stored_pattern):
                    matched = sum(
                        1 for measured, want in zip(stored_intervals, stored_pattern)
                        if abs(measured - want) <= stored_challenge.tolerance_ms
                    )
            return jsonify(result="verified", reason=record.pulse.reason,
                           status=record.status, gaps_matched=matched,
                           gaps_expected=expected,
                           **checkin_measurements(record)), 200
        attempts = db.session.query(AuditLog).join(
            AuditLogScope, AuditLogScope.audit_log_id == AuditLog.id
        ).filter(
            AuditLog.action == "attendance_pulse_reported",
            AuditLogScope.session_id == s.id,
            AuditLogScope.subject_user_id == current_user.id,
        ).count()
        if attempts >= app.config["PULSE_MAX_ATTEMPTS"]:
            return jsonify(error="Too many camera attempts for this check-in. Your instructor will review it.",
                           reason="too-many-attempts"), 429

        reported = d.get("intervals")
        intervals = []
        if isinstance(reported, list):
            for value in reported[:20]:
                try:
                    number = int(round(float(value)))
                except (TypeError, ValueError):
                    continue
                if 100 <= number <= 10000:
                    intervals.append(number)
        confidence = d.get("confidence")
        try:
            confidence = float(confidence)
        except (TypeError, ValueError):
            confidence = None
        client_reason = str(d.get("reason", "")).strip()[:60] or None

        gaps_matched = None
        gaps_expected = None
        challenge = active_pulse_challenge(s)
        if challenge is None:
            reason = client_reason or "no-active-challenge"
            record_pulse_verification(record, "unverified", reason, intervals, confidence)
            record.status = "Pending review"
            result = "unverified"
        else:
            pattern = [int(value) for value in challenge.pattern.split(",") if value]
            gaps_expected = len(pattern)
            if not intervals:
                # The camera measured nothing. That is not an attempt at the
                # rhythm, so the challenge stays live and the student can try
                # again without asking the instructor for a fresh one.
                result, reason = "unverified", client_reason or "not-enough-flashes"
            else:
                # One attempt per rhythm, spent whether it matches or not. A
                # wrong guess costs a trip back to the screen instead of
                # another roll of the dice.
                challenge.active = False
                if len(intervals) == len(pattern):
                    gaps_matched = sum(
                        1 for measured, expected in zip(intervals, pattern)
                        if abs(int(measured) - int(expected)) <= challenge.tolerance_ms
                    )
                if len(intervals) != len(pattern):
                    result, reason = "unverified", client_reason or "wrong-interval-count"
                elif pulse_intervals_match(intervals, pattern, challenge.tolerance_ms):
                    result, reason = "verified", "pattern-matched"
                else:
                    result, reason = "unverified", "pattern-mismatch"
            record_pulse_verification(record, result, reason, intervals, confidence, challenge)
            location_ok = record.location_check is not None \
                and record.location_check.result == "verified"
            if result == "verified" and location_ok:
                record.status = attendance_status_for(s)
            else:
                record.status = "Pending review"
        record_audit(current_user.id, "attendance_pulse_reported",
                     f"Session {s.id}: {result} ({reason})",
                     class_id=s.class_id, session_id=s.id, subject_user_id=current_user.id)
        db.session.commit()
        db.session.refresh(record)
        return jsonify(result=result, reason=reason, status=record.status,
                       gaps_matched=gaps_matched, gaps_expected=gaps_expected,
                       **checkin_measurements(record)), 200

    @app.post("/api/sessions/<int:session_id>/end")
    @roles_required("Instructor")
    def end_session(session_id):
        s = db.session.get(AttendanceSession, session_id)
        if not s or s.instructor_id != current_user.id:
            return jsonify(error="Forbidden"), 403
        was_running = s.status == "active"
        s.status = "ended"
        s.end_time = utcnow()
        absent_count = mark_missing_students_absent(s) if was_running else 0
        record_audit(current_user.id, "session_ended",
                     f"Session {s.id}: {absent_count} marked absent",
                     class_id=s.class_id, session_id=s.id)
        db.session.commit()
        return jsonify(ok=True, absent_recorded=absent_count)

    @app.get("/api/attendance/check-in")
    @roles_required("Student")
    def attendance_check_in_status():
        raw = request.args.get("token", "").strip()
        ticket = request.args.get("ticket", "").strip()
        if not raw and not ticket:
            return jsonify(error="QR token is required", reason="token_missing"), 400
        problem = None
        s = resolve_checkin_ticket(ticket, current_user.id) if ticket else None
        if s is None:
            s, window_offset, problem = resolve_qr_token(raw)
        if s is None:
            return jsonify(state="token_invalid")
        auto_close_due_sessions(s.instructor_id)
        db.session.refresh(s)
        now = utcnow()
        enrolled = Enrollment.query.filter_by(
            class_id=s.class_id, user_id=current_user.id, active=True
        ).first() is not None
        payload = {"state": "open", "rotation_seconds": app.config["QR_ROTATION_SECONDS"]}
        if enrolled:
            payload["session"] = {
                "id": s.id, "title": s.title, "class": s.class_.name,
                "section": s.class_.section, "status": s.status,
            }
            record = AttendanceRecord.query.filter_by(
                session_id=s.id, student_id=current_user.id
            ).first()
            challenge = active_pulse_challenge(s) if s.pulse_enabled else None
            payload["pulse"] = {
                "enabled": bool(s.pulse_enabled),
                "challenge_active": challenge is not None,
                "flash_ms": app.config["PULSE_FLASH_MS"],
                "result": (record.pulse.result if record is not None and record.pulse else None),
                "challenge_expires_at": (
                    utc_isoformat(challenge.expires_at) if challenge is not None else None
                ),
            }
        if s.status == "ended" or (s.end_time is not None and s.end_time <= now):
            payload["state"] = "session_ended"
        elif s.status != "active":
            payload["state"] = "session_not_started"
        elif problem == "code_rotated":
            payload["state"] = "code_rotated"
        elif not enrolled:
            payload["state"] = "not_enrolled"
        else:
            payload["ticket"] = issue_checkin_ticket(s.id, current_user.id)
            existing = AttendanceRecord.query.filter_by(
                session_id=s.id, student_id=current_user.id
            ).first()
            if existing:
                payload["state"] = "already_recorded"
                payload["record_status"] = existing.status
        return jsonify(payload)

    @app.post("/api/attendance/scan")
    @roles_required("Student")
    def scan_attendance():
        d = request.get_json(silent=True) or {}
        raw = str(d.get("token", "")).strip()
        ticket_raw = str(d.get("ticket", "")).strip()
        if not raw and not ticket_raw:
            return jsonify(error="QR token is required", reason="token_missing"), 400
        location = d.get("location")
        location_result = "unavailable"
        distance = accuracy = None
        if location is not None:
            if not isinstance(location, dict):
                return jsonify(error="Location must include latitude, longitude, and accuracy"), 400
            try:
                coordinates = [location[key] for key in ("latitude", "longitude", "accuracy")]
                if any(isinstance(value, bool) for value in coordinates):
                    raise ValueError
                latitude, longitude, accuracy = (float(value) for value in coordinates)
            except (KeyError, TypeError, ValueError):
                return jsonify(error="Location must include valid latitude, longitude, and accuracy"), 400
            if (
                not all(math.isfinite(value) for value in (latitude, longitude, accuracy))
                or not -90 <= latitude <= 90
                or not -180 <= longitude <= 180
                or not 0 <= accuracy <= 100_000
            ):
                return jsonify(error="Location coordinates or accuracy are out of range"), 400
            location_result, distance = classify_location(
                latitude, longitude, accuracy,
                app.config["CAMPUS_LATITUDE"], app.config["CAMPUS_LONGITUDE"],
                app.config["GEOFENCE_RADIUS_METERS"],
            )
        s = resolve_checkin_ticket(ticket_raw, current_user.id) if ticket_raw else None
        if s is None:
            s, window_offset, problem = resolve_qr_token(raw)
            if s is None:
                return jsonify(error="This QR code is not valid. Scan the code on your instructor's screen.",
                               reason="token_invalid"), 410
            if problem == "code_rotated":
                return jsonify(error="That code just changed. Scan the new code on your instructor's screen.",
                               reason="code_rotated"), 410
            if problem:
                return jsonify(error="This QR code is not valid. Scan the code on your instructor's screen.",
                               reason="token_invalid"), 410
        now = utcnow()
        if s.status != "active" or (s.end_time is not None and s.end_time <= now):
            reason = (
                "session_ended"
                if s.status == "ended" or (s.end_time is not None and s.end_time <= now)
                else "session_not_started"
            )
            return jsonify(error="This attendance session is inactive or expired",
                           reason=reason), 410
        if s.class_ is not None and s.class_.archived:
            # An archived class takes no new attendance; its existing records stay.
            return jsonify(error="This class has been archived", reason="class_archived"), 409
        enrollment = Enrollment.query.filter_by(class_id=s.class_id, user_id=current_user.id, active=True).first()
        if not enrollment:
            return jsonify(error="You are not enrolled in this class",
                           reason="not_enrolled"), 403
        existing = AttendanceRecord.query.filter_by(session_id=s.id, student_id=current_user.id).first()
        if existing:
            return jsonify(error="Attendance has already been recorded for this session",
                           reason="already_recorded", status=existing.status), 409
        if s.pulse_enabled:
            status = "Pending review"
        elif location_result == "verified":
            status = attendance_status_for(s, now)
        else:
            status = "Pending review"
        record = AttendanceRecord(session_id=s.id, student_id=current_user.id, status=status)
        db.session.add(record)
        db.session.flush()
        db.session.add(AttendanceLocationCheck(
            record_id=record.id,
            result=location_result,
            distance_meters=distance,
            accuracy_meters=accuracy,
        ))
        if s.pulse_enabled:
            record_pulse_verification(
                record, "awaiting",
                "awaiting-pulse" if location_result == "verified" else "location-and-pulse-pending",
                challenge=active_pulse_challenge(s),
            )
        record_audit(current_user.id, "attendance_recorded",
                     f"Session {s.id}: {status} ({location_result})",
                     class_id=s.class_id, session_id=s.id, subject_user_id=current_user.id)
        db.session.commit()
        db.session.refresh(record)
        return jsonify(ok=True, status=status,
                       pulse_required=bool(s.pulse_enabled),
                       radius_meters=app.config["GEOFENCE_RADIUS_METERS"],
                       **checkin_measurements(record))

    @app.post("/api/sessions/<int:session_id>/attendance")
    @roles_required("Instructor")
    def record_attendance_manually(session_id):
        s = db.session.get(AttendanceSession, session_id)
        if not s or s.instructor_id != current_user.id:
            return jsonify(error="Forbidden"), 403
        d = request.get_json(silent=True) or {}
        student = None
        if str(d.get("user_id", "")).strip():
            try:
                student = db.session.get(User, int(d["user_id"]))
            except (TypeError, ValueError):
                return jsonify(error="Select a student from this class"), 400
        elif str(d.get("student_id", "")).strip():
            student = User.query.filter_by(
                student_id=str(d["student_id"]).strip(), role="Student"
            ).first()
        if not student or student.role != "Student" or not student.active:
            return jsonify(error="No active student was found with that Student ID"), 404
        if s.status != "active":
            return jsonify(error="Attendance can only be recorded while the session is active"), 409
        if not Enrollment.query.filter_by(
            class_id=s.class_id, user_id=student.id, active=True
        ).first():
            return jsonify(error="That student is not enrolled in this class"), 403
        existing = AttendanceRecord.query.filter_by(
            session_id=s.id, student_id=student.id
        ).first()
        if existing:
            return jsonify(error="Attendance has already been recorded for this student",
                           status=existing.status), 409
        status = attendance_status_for(s)
        record = AttendanceRecord(
            session_id=s.id, student_id=student.id, status=status, source="manual",
        )
        db.session.add(record)
        db.session.flush()
        record_audit(current_user.id, "attendance_recorded_manually",
                     f"Session {s.id}: {status} for {student.username}",
                     class_id=s.class_id, session_id=s.id, subject_user_id=student.id)
        db.session.commit()
        return jsonify(ok=True, record={
            "id": record.id, "student": display_name(student),
            "student_id": student.student_id, "status": status,
        }), 201

    @app.put("/api/attendance/<int:record_id>")
    @login_required
    def correct_attendance(record_id):
        r = db.session.get(AttendanceRecord, record_id)
        if not r:
            return jsonify(error="Record not found"), 404
        if current_user.role != "Instructor" or r.session.instructor_id != current_user.id:
            if current_user.role != "Administrator":
                return jsonify(error="Forbidden"), 403
        d = request.get_json(silent=True) or {}
        new_status = d.get("status")
        if new_status not in ("Present", "Late", "Absent"):
            return jsonify(error="Invalid status"), 400
        old = r.status
        r.status = new_status
        db.session.add(AttendanceCorrection(record_id=r.id, actor_id=current_user.id,
                                            old_status=old, new_status=new_status,
                                            details=str(d.get("details", "")).strip()))
        record_audit(current_user.id, "attendance_corrected",
                     f"Record {r.id}: {old} to {new_status}",
                     class_id=r.session.class_id, session_id=r.session_id,
                     subject_user_id=r.student_id)
        db.session.commit()
        return jsonify(ok=True)

    @app.post("/api/attendance/<int:record_id>/review")
    @login_required
    def review_attendance_location(record_id):
        record = db.session.get(AttendanceRecord, record_id)
        if not record:
            return jsonify(error="Record not found"), 404
        if current_user.role != "Administrator" and (
            current_user.role != "Instructor" or record.session.instructor_id != current_user.id
        ):
            return jsonify(error="Forbidden"), 403
        if record.status != "Pending review" or not record.location_check:
            return jsonify(error="This attendance record does not need location review"), 409
        decision = (request.get_json(silent=True) or {}).get("decision")
        if decision not in ("allow", "deny"):
            return jsonify(error="Decision must be allow or deny"), 400

        status = apply_location_review(record, decision, current_user.id)
        db.session.commit()
        return jsonify(ok=True, status=status)

    @app.post("/api/attendance/review-batch")
    @roles_required("Administrator", "Instructor")
    def review_attendance_location_batch():
        record_ids = (request.get_json(silent=True) or {}).get("record_ids")
        if (
            not isinstance(record_ids, list)
            or not 1 <= len(record_ids) <= MAX_BATCH_REVIEW_RECORDS
            or any(
                not isinstance(record_id, int)
                or isinstance(record_id, bool)
                or record_id < 1
                for record_id in record_ids
            )
            or len(set(record_ids)) != len(record_ids)
        ):
            return jsonify(
                error=f"Select between 1 and {MAX_BATCH_REVIEW_RECORDS} distinct attendance records"
            ), 400
        records = AttendanceRecord.query.filter(
            AttendanceRecord.id.in_(record_ids)
        ).all()
        if len(records) != len(record_ids):
            return jsonify(error="One or more attendance records were not found"), 404
        if current_user.role == "Instructor" and any(
            record.session.instructor_id != current_user.id for record in records
        ):
            return jsonify(error="You can only review records from your own sessions"), 403
        if any(
            record.status != "Pending review" or not record.location_check
            for record in records
        ):
            return jsonify(error="All selected records must be pending location review"), 409
        reviewed = [
            {"id": record.id, "status": apply_location_review(
                record, "allow", current_user.id
            )}
            for record in records
        ]
        db.session.commit()
        return jsonify(ok=True, updated=len(reviewed), records=reviewed)

    @app.get("/reports/master-list")
    @login_required
    def master_list():
        """The printable master list: a document, not a screen. Same filters and
        the same counting rule as the CSV, rendered on its own page with no app
        chrome so it can go straight into an appendix."""
        raw_class = request.args.get("class_id", "")
        try:
            class_id = int(raw_class)
        except (TypeError, ValueError):
            return redirect(url_for("index"))
        selected_class = db.session.get(Class, class_id)
        if not selected_class:
            abort(404)
        if current_user.role == "Instructor" and selected_class.instructor_id != current_user.id:
            abort(403)
        if current_user.role == "Student" and not Enrollment.query.filter_by(
            class_id=selected_class.id, user_id=current_user.id, active=True
        ).first():
            abort(403)

        range_start = range_end = None
        for key in ("from", "to"):
            raw = str(request.args.get(key, "")).strip()
            if not raw:
                continue
            try:
                parsed = date.fromisoformat(raw)
            except ValueError:
                parsed = None
            if parsed:
                if key == "from":
                    range_start = parsed
                else:
                    range_end = parsed

        status = str(request.args.get("status", "")).strip()
        allowed = {"Present", "Late", "Absent", "Pending review"}
        if status not in allowed:
            status = ""

        query = AttendanceRecord.query.join(AttendanceSession).filter(
            AttendanceSession.class_id == selected_class.id
        )
        if range_start:
            query = query.filter(AttendanceSession.session_date >= range_start)
        if range_end:
            query = query.filter(AttendanceSession.session_date <= range_end)
        if status:
            query = query.filter(AttendanceRecord.status == status)
        records = query.all()

        roster = _report_roster(selected_class, records)
        rows = _per_student_totals(records, roster)
        totals = {
            "present": sum(r["present"] for r in rows),
            "late": sum(r["late"] for r in rows),
            "absent": sum(r["absent"] for r in rows),
            "pending": sum(r["pending"] for r in rows),
        }
        if range_start and range_end:
            range_label = f"{range_start.isoformat()} to {range_end.isoformat()}"
        elif range_start:
            range_label = f"From {range_start.isoformat()}"
        elif range_end:
            range_label = f"Up to {range_end.isoformat()}"
        else:
            range_label = "All dates"
        return render_template(
            "master_list.html",
            subject=selected_class,
            instructor=selected_class.instructor,
            rows=rows,
            totals=totals,
            range_label=range_label,
            status=status,
            generated=datetime.now(),
        )

    @app.route("/api/reports/csv", methods=["GET", "POST"])
    @login_required
    def report_csv():
        filters = request.args
        if request.method == "POST":
            filters = request.get_json(silent=True)
            if not isinstance(filters, dict):
                return jsonify(error="Provide report details as JSON"), 400
            if not filters.get("class_id"):
                return jsonify(error="Subject is required for a filtered report"), 400
        class_id = None
        if filters.get("class_id") not in (None, ""):
            try:
                class_id = int(filters["class_id"])
            except (TypeError, ValueError):
                return jsonify(error="Select a valid subject"), 400
            if class_id < 1:
                return jsonify(error="Select a valid subject"), 400
        selected_class = db.session.get(Class, class_id) if class_id else None
        if class_id and not selected_class:
            return jsonify(error="Subject not found"), 404
        if selected_class and current_user.role == "Instructor" and (
            selected_class.instructor_id != current_user.id
        ):
            return jsonify(error="You can only report on your assigned classes"), 403
        if selected_class and current_user.role == "Student" and not Enrollment.query.filter_by(
            class_id=selected_class.id,
            user_id=current_user.id,
            active=True,
        ).first():
            return jsonify(error="You can only report on your enrolled classes"), 403
        date_value = str(filters.get("date", "")).strip()
        try:
            report_date = date.fromisoformat(date_value) if date_value else None
        except ValueError:
            return jsonify(error="Enter a valid attendance date"), 400
        range_start = range_end = None
        for key, edge in (("from", "start"), ("to", "end")):
            raw = str(filters.get(key, "")).strip()
            if not raw:
                continue
            try:
                parsed = date.fromisoformat(raw)
            except ValueError:
                return jsonify(error="Enter a valid date range"), 400
            if edge == "start":
                range_start = parsed
            else:
                range_end = parsed
        if range_start and range_end and range_start > range_end:
            return jsonify(error="The start date must be on or before the end date"), 400
        # One status is a string, several are a list; "All" means no filter.
        statuses = []
        raw_status = filters.get("status")
        if isinstance(raw_status, str):
            raw_status = [part for part in raw_status.split(",") if part.strip()]
        if isinstance(raw_status, list):
            allowed_statuses = {"Present", "Late", "Absent", "Pending review"}
            for value in raw_status:
                label = str(value).strip()
                if not label or label.lower() == "all":
                    continue
                if label not in allowed_statuses:
                    return jsonify(error="Select a valid attendance status"), 400
                statuses.append(label)
        overview = str(filters.get("overview", "")).strip()
        if len(overview) > 500:
            return jsonify(error="Overview must be 500 characters or fewer"), 400

        query = AttendanceRecord.query.join(AttendanceSession)
        if current_user.role == "Instructor":
            query = query.filter(AttendanceSession.instructor_id == current_user.id)
        elif current_user.role == "Administrator":
            pass
        else:
            query = query.filter(AttendanceRecord.student_id == current_user.id)
        if selected_class:
            query = query.filter(AttendanceSession.class_id == selected_class.id)
        if report_date:
            query = query.filter(AttendanceSession.session_date == report_date)
        if range_start:
            query = query.filter(AttendanceSession.session_date >= range_start)
        if range_end:
            query = query.filter(AttendanceSession.session_date <= range_end)
        if statuses:
            query = query.filter(AttendanceRecord.status.in_(statuses))
        rows = query.order_by(
            AttendanceSession.session_date, AttendanceRecord.recorded_at
        ).all()
        out = io.StringIO()
        writer = csv.writer(out)
        writer.writerow(["Subject", selected_class.name if selected_class else "All subjects"])
        if report_date:
            date_label = report_date.isoformat()
        elif range_start or range_end:
            first = range_start.isoformat() if range_start else "earliest"
            last = range_end.isoformat() if range_end else "latest"
            date_label = f"{first} to {last}"
        else:
            date_label = "All dates"
        writer.writerow(["Date", date_label])
        if statuses:
            writer.writerow(["Statuses", ", ".join(statuses)])
        if overview:
            writer.writerow(["Overview", overview])
        # One row per student, not one per scan: a master list reads by person.
        roster = _report_roster(selected_class, rows)
        writer.writerow(["Note", "Attendance % counts recorded Present, Late and Absent only. "
                         "An empty percentage means nothing was recorded for that student in this range."])
        writer.writerow([])
        writer.writerow([
            "Student No.", "Surname", "Given Name", "Present", "Late", "Absent",
            "Pending Review", "Attendance %",
        ])
        for row in _per_student_totals(rows, roster):
            writer.writerow([
                row["student_id"], row["surname"], row["given_name"],
                row["present"], row["late"], row["absent"], row["pending"],
                "" if row["percentage"] is None else str(row["percentage"]) + "%",
            ])
        return Response(out.getvalue(), mimetype="text/csv",
                        headers={
                            "Content-Disposition": "attachment; filename=pupscan-report.csv",
                            "Cache-Control": "private, no-store",
                        })

    @app.get("/api/feedback")
    @roles_required("Instructor")
    def feedback_overview():
        """The read side of feedback: what the students said about an instructor.

        Feedback is about teaching, so it belongs to the instructor who teaches
        the class. An Administrator has no classes and no business reading it,
        and the refusal here is what makes that true rather than a hidden menu
        item. Counts and averages come from the same rows the list draws from, so
        the summary and the submissions cannot disagree.
        """
        classes = Class.query.filter_by(instructor_id=current_user.id).order_by(
            Class.name, Class.section
        ).all()

        selected = None
        raw_class = str(request.args.get("class_id", "")).strip()
        if raw_class:
            try:
                class_id = int(raw_class)
            except ValueError:
                return jsonify(error="Select a valid class"), 400
            selected = next((c for c in classes if c.id == class_id), None)
            if selected is None:
                # A class that exists but is not theirs is a different answer from
                # a class that does not exist at all.
                if db.session.get(Class, class_id):
                    return jsonify(error="You can only read feedback for your own classes"), 403
                return jsonify(error="Class not found"), 404

        try:
            page_number = int(request.args.get("page", "1"))
        except ValueError:
            return jsonify(error="Page must be a positive integer"), 400
        if page_number < 1:
            return jsonify(error="Page must be a positive integer"), 400

        visible_ids = [c.id for c in classes]
        counts = {}
        averages = {}
        rating_totals = {}
        if visible_ids:
            for class_id, responses, average, rating_total in db.session.query(
                Feedback.class_id, func.count(Feedback.id), func.avg(Feedback.rating),
                func.sum(Feedback.rating),
            ).filter(Feedback.class_id.in_(visible_ids)).group_by(Feedback.class_id).all():
                counts[class_id] = responses
                averages[class_id] = float(average) if average is not None else None
                rating_totals[class_id] = int(rating_total or 0)

        summaries = [{
            "id": c.id,
            "code": c.code,
            "name": c.name,
            "section": c.section,
            "instructor": display_name(c.instructor) if c.instructor else None,
            "responses": counts.get(c.id, 0),
            "average": round(averages[c.id], 2) if averages.get(c.id) is not None else None,
        } for c in classes]

        scope = [s for s in summaries if selected is None or s["id"] == selected.id]
        scope_ids = [s["id"] for s in scope]
        # One average for the scope, weighted by responses: a class with a single
        # response must not count as much as a class with thirty.
        scope_responses = sum(s["responses"] for s in scope)
        scope_rating_total = sum(rating_totals.get(s["id"], 0) for s in scope)
        pooled = round(scope_rating_total / scope_responses, 2) if scope_responses else None

        items_query = Feedback.query.filter(Feedback.class_id.in_(scope_ids)) if scope_ids \
            else Feedback.query.filter(Feedback.id.is_(None))
        total = items_query.count()
        rows = items_query.order_by(Feedback.created_at.desc(), Feedback.id.desc()).limit(
            FEEDBACK_PAGE_SIZE
        ).offset((page_number - 1) * FEEDBACK_PAGE_SIZE).all()
        classes_by_id = {c.id: c for c in classes}
        session_ids = {row.session_id for row in rows if row.session_id}
        sessions_by_id = {
            s.id: s for s in AttendanceSession.query.filter(
                AttendanceSession.id.in_(session_ids)
            ).all()
        } if session_ids else {}
        # How many students attended each session a response came from. In a
        # session with one attendee the instructor knows who was there, so naming
        # the session or the exact minute would name the author. Those rows carry
        # the class and the date only; the decision is made here, not in a
        # template that could be read past.
        session_attendance = {}
        if session_ids:
            for session_id, attendees in db.session.query(
                AttendanceRecord.session_id, func.count(AttendanceRecord.id)
            ).filter(
                AttendanceRecord.session_id.in_(session_ids)
            ).group_by(AttendanceRecord.session_id).all():
                session_attendance[session_id] = attendees
        items = []
        for row in rows:
            class_ = classes_by_id.get(row.class_id)
            session = sessions_by_id.get(row.session_id)
            attendees = session_attendance.get(row.session_id, 0) if row.session_id else 0
            identifiable = attendees <= 1
            # No student field of any kind: a response has no author here.
            items.append({
                "id": row.id,
                "rating": row.rating,
                "comment": row.comment or "",
                "class": class_.name if class_ else "Removed class",
                "code": class_.code if class_ else "",
                "section": class_.section if class_ else "",
                "session": "" if identifiable else (session.title if session else ""),
                "session_date": (
                    session.session_date.isoformat()
                    if session and session.session_date and not identifiable else None
                ),
                "time": (
                    row.created_at.date().isoformat()
                    if identifiable and row.created_at else utc_isoformat(row.created_at)
                ),
                "time_precision": "date" if identifiable else "datetime",
            })

        return jsonify(
            scope=current_user.role,
            selected_class_id=selected.id if selected else None,
            classes=summaries,
            totals={
                "responses": scope_responses,
                "average": pooled,
                "classes": len(classes),
                "classes_with_feedback": sum(1 for s in summaries if s["responses"]),
            },
            items=items,
            page=page_number,
            page_size=FEEDBACK_PAGE_SIZE,
            total=total,
            has_more=page_number * FEEDBACK_PAGE_SIZE < total,
        )

    @app.get("/api/feedback/sessions")
    @roles_required("Student")
    def feedback_sessions():
        """The sessions this student may comment on: the ones they attended.

        A session, not a class, because that is the occasion they sat through and
        the unit the one-response rule counts.
        """
        rows = (db.session.query(AttendanceSession, Class)
                .join(Class, Class.id == AttendanceSession.class_id)
                .join(AttendanceRecord, AttendanceRecord.session_id == AttendanceSession.id)
                .filter(AttendanceRecord.student_id == current_user.id)
                .order_by(AttendanceSession.session_date.desc(), AttendanceSession.id.desc())
                .all())
        return jsonify([{
            "id": session.id,
            "class_id": course.id,
            "code": course.code,
            "name": course.name,
            "section": course.section,
            "date": session.session_date.isoformat() if session.session_date else None,
            "title": session.title,
        } for session, course in rows])

    @app.post("/api/feedback")
    @roles_required("Student")
    def submit_feedback():
        """Take one response and store nothing that says who wrote it.

        The response is tied to a session the student actually attended. The
        one-per-session rule is enforced on a key only this server can recompute,
        so two rows can never come from one student and one session, and the row
        itself carries no student.
        """
        d = request.get_json(silent=True) or {}
        try:
            session_id = int(d.get("session_id"))
            rating = int(d.get("rating", 0))
        except (TypeError, ValueError):
            return jsonify(error="Select a session and a rating"), 400
        if rating < 1 or rating > 5:
            return jsonify(error="Rating must be from 1 to 5"), 400
        session = db.session.get(AttendanceSession, session_id)
        attended = session is not None and AttendanceRecord.query.filter_by(
            student_id=current_user.id, session_id=session.id
        ).first()
        if not attended:
            return jsonify(error="You can only leave feedback for a session you attended"), 403
        key = feedback_submission_key(current_user.id, session.id)
        if Feedback.query.filter_by(submission_key=key).first():
            return jsonify(error="You have already given feedback for that session"), 409
        comment = str(d.get("comment", "")).strip()[:1000]
        db.session.add(Feedback(
            class_id=session.class_id,
            session_id=session.id,
            rating=rating,
            comment=comment or None,
            submission_key=key,
        ))
        # The log records the class, never the response or the responder.
        record_audit(current_user.id, "feedback_submitted",
                     f"{session.class_.code} {session.class_.section}"
                     if session.class_ else "Class feedback",
                     class_id=session.class_id)
        db.session.commit()
        return jsonify(ok=True)

    @app.get("/scan.html")
    def scan_page():
        return render_template("index.html")

    app.csrf = csrf

    with app.app_context():
        db.create_all()
        ensure_class_year_level_column()
        ensure_enrollment_status_column()
        ensure_session_pulse_column()
        ensure_class_archive_column()
        ensure_class_banner_color_column()
        ensure_totp_columns()
        ensure_cor_columns()
        ensure_cor_status_columns()
        ensure_cor_term_columns()
        ensure_feedback_anonymity()
        seed_academic_terms()
        ensure_user_name_columns()
        backfill_user_names()
        split_student_names_into_parts()
        drop_dead_tables()
    return app


app = create_app()

if __name__ == "__main__":
    ssl_context = (
        (app.config["TLS_CERT_FILE"], app.config["TLS_KEY_FILE"])
        if app.config["TLS_CERT_FILE"] else None
    )
    app.run(host="0.0.0.0", port=5000,
            debug=os.environ.get("PUPSCAN_DEBUG", "").lower() in ("1", "true", "yes"),
            ssl_context=ssl_context)
