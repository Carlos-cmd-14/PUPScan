from datetime import datetime, timezone
from flask_sqlalchemy import SQLAlchemy
from flask_login import UserMixin
from sqlalchemy import LargeBinary
from werkzeug.security import generate_password_hash, check_password_hash

db = SQLAlchemy()


class User(UserMixin, db.Model):
    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(80), unique=True, nullable=False)
    password_hash = db.Column(db.String(255), nullable=False)
    role = db.Column(db.String(20), nullable=False)
    # A student's name is kept as its parts, because the parts are what the
    # forms ask for and what a certificate prints. The single string below is
    # written from those parts (see set_name_parts) so registers, exports and
    # search keep reading one place. An Administrator account has no name of its
    # own and reads as its username.
    first_name = db.Column(db.String(80))
    middle_name = db.Column(db.String(80))
    last_name = db.Column(db.String(80))
    name = db.Column(db.String(120), nullable=False)
    email = db.Column(db.String(120), unique=True)
    active = db.Column(db.Boolean, default=True, nullable=False)
    student_id = db.Column(db.String(30), unique=True)
    # Kept separate so a class register can sort by surname. The full name
    # string stays the display name and the fallback when a split is unsure.
    surname = db.Column(db.String(80))
    given_name = db.Column(db.String(80))
    name_split_uncertain = db.Column(db.Boolean, default=False, nullable=False)
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))
    # Two-factor for Administrators only. The secret is stored encrypted (see
    # totp.py) and stays unconfirmed until a code has been proved once.
    totp_secret = db.Column(db.String(255))
    totp_confirmed_at = db.Column(db.DateTime)
    # The last time step a code was accepted in, so a code cannot be replayed.
    totp_last_step = db.Column(db.Integer)

    instructor_classes = db.relationship(
        "Class",
        back_populates="instructor",
        foreign_keys="Class.instructor_id",
    )
    profile = db.relationship(
        "UserProfile",
        back_populates="user",
        uselist=False,
        cascade="all, delete-orphan",
        # The profile also carries the id of the Administrator who reviewed the
        # certificate, so the join has to say which key belongs to the profile.
        foreign_keys="UserProfile.user_id",
    )

    def set_password(self, password):
        self.password_hash = generate_password_hash(password)

    def check_password(self, password):
        return check_password_hash(self.password_hash, password)


class LegalConsent(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id", ondelete="CASCADE"), nullable=False)
    policy_version = db.Column(db.String(30), nullable=False)
    accepted_at = db.Column(
        db.DateTime,
        default=lambda: datetime.now(timezone.utc),
        nullable=False,
    )
    user = db.relationship("User")


class UserProfile(db.Model):
    user_id = db.Column(
        db.Integer,
        db.ForeignKey("user.id", ondelete="CASCADE"),
        primary_key=True,
    )
    photo_data = db.Column(LargeBinary)
    photo_mime = db.Column(db.String(30))
    cor_data = db.Column(LargeBinary)
    cor_mime = db.Column(db.String(30))
    cor_uploaded_at = db.Column(db.DateTime)
    # What the certificate itself said, once the student has confirmed it. The
    # extracted text is never stored, only these fields and the subject list.
    cor_name_printed = db.Column(db.String(120))
    cor_student_number = db.Column(db.String(30))
    cor_program = db.Column(db.String(160))
    cor_program_code = db.Column(db.String(30))
    cor_campus = db.Column(db.String(80))
    cor_program_campus = db.Column(db.String(80))
    cor_year_level = db.Column(db.String(30))
    cor_section = db.Column(db.String(30))
    cor_address = db.Column(db.String(200))
    cor_contact = db.Column(db.String(40))
    cor_subjects = db.Column(db.Text)
    cor_details_confirmed_at = db.Column(db.DateTime)
    # The decision a person made about the document, which is what "verified"
    # means. A file on its own is only "awaiting".
    cor_status = db.Column(db.String(20))
    cor_decided_by = db.Column(db.Integer, db.ForeignKey("user.id", ondelete="SET NULL"))
    cor_decided_at = db.Column(db.DateTime)
    cor_decision_note = db.Column(db.String(255))
    # The term the stored certificate is for, so a reviewer can see at a glance
    # whether it is the current one.
    cor_academic_year = db.Column(db.String(8))
    cor_term = db.Column(db.String(30))
    # The academic year the stored year level was true for. Without it, a
    # student who moves up a year would look wrong on every later certificate.
    cor_year_level_ay = db.Column(db.String(8))
    # The last upload that was refused, and why, in the student's own words. The
    # file itself is never kept when it is refused.
    # Set when a certificate was let through without the term being checked,
    # because no academic term covered today. Visible, never silent.
    cor_term_unchecked_at = db.Column(db.DateTime)
    cor_refusal = db.Column(db.String(255))
    cor_refused_at = db.Column(db.DateTime)
    # An Administrator can allow one certificate outside the current term for a
    # genuine edge case. Who allowed it, when and why are all kept.
    cor_override_by = db.Column(db.Integer, db.ForeignKey("user.id", ondelete="SET NULL"))
    cor_override_at = db.Column(db.DateTime)
    cor_override_reason = db.Column(db.String(255))
    user = db.relationship("User", back_populates="profile", foreign_keys=[user_id])


class Class(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    code = db.Column(db.String(40), nullable=False)
    name = db.Column(db.String(120), nullable=False)
    section = db.Column(db.String(40), nullable=False)
    year_level = db.Column(db.String(20))
    # The banner colour this class was given, as one of the presets in
    # app.BANNER_COLORS. Null means the default burgundy gradient, which is
    # what every class created before this column existed keeps.
    banner_color = db.Column(db.String(20))
    room = db.Column(db.String(60))
    schedule = db.Column(db.String(120))
    instructor_id = db.Column(db.Integer, db.ForeignKey("user.id", ondelete="SET NULL"))
    # A class that already holds attendance is archived, never erased: it leaves
    # every list and enrolment view, but its sessions and records stay readable.
    archived = db.Column(db.Boolean, default=False, nullable=False)
    archived_at = db.Column(db.DateTime)
    instructor = db.relationship(
        "User",
        back_populates="instructor_classes",
        foreign_keys=[instructor_id],
    )
    enrollments = db.relationship(
        "Enrollment",
        back_populates="class_",
        cascade="all, delete-orphan",
    )
    sessions = db.relationship(
        "AttendanceSession",
        back_populates="class_",
        cascade="all, delete-orphan",
    )


class Enrollment(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id", ondelete="CASCADE"), nullable=False)
    class_id = db.Column(db.Integer, db.ForeignKey("class.id", ondelete="CASCADE"), nullable=False)
    active = db.Column(db.Boolean, default=True, nullable=False)
    status = db.Column(db.String(20), default="approved", nullable=False)
    user = db.relationship("User")
    class_ = db.relationship("Class", back_populates="enrollments")
    __table_args__ = (db.UniqueConstraint("user_id", "class_id", name="uq_enrollment"),)


class AttendanceSession(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    class_id = db.Column(db.Integer, db.ForeignKey("class.id", ondelete="CASCADE"), nullable=False)
    instructor_id = db.Column(
        db.Integer,
        db.ForeignKey("user.id", ondelete="CASCADE"),
        nullable=False,
    )
    title = db.Column(db.String(160), nullable=False)
    session_date = db.Column(db.Date, nullable=False)
    start_time = db.Column(db.DateTime, nullable=False)
    end_time = db.Column(db.DateTime)
    duration_minutes = db.Column(db.Integer, default=60, nullable=False)
    late_threshold_minutes = db.Column(db.Integer, default=15, nullable=False)
    status = db.Column(db.String(20), default="draft", nullable=False)
    pulse_enabled = db.Column(db.Boolean, default=False, nullable=False)
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))
    class_ = db.relationship("Class", back_populates="sessions")
    instructor = db.relationship("User")
    records = db.relationship(
        "AttendanceRecord",
        back_populates="session",
        cascade="all, delete-orphan",
    )


class AttendanceRecord(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    session_id = db.Column(
        db.Integer,
        db.ForeignKey("attendance_session.id", ondelete="CASCADE"),
        nullable=False,
    )
    student_id = db.Column(
        db.Integer,
        db.ForeignKey("user.id", ondelete="CASCADE"),
        nullable=False,
    )
    status = db.Column(db.String(20), nullable=False)
    recorded_at = db.Column(
        db.DateTime,
        default=lambda: datetime.now(timezone.utc),
        nullable=False,
    )
    source = db.Column(db.String(20), default="qr", nullable=False)
    session = db.relationship("AttendanceSession", back_populates="records")
    student = db.relationship("User")
    location_check = db.relationship(
        "AttendanceLocationCheck", back_populates="record", uselist=False,
        cascade="all, delete-orphan"
    )
    pulse = db.relationship(
        "PulseVerification", uselist=False, cascade="all, delete-orphan",
        foreign_keys="PulseVerification.record_id",
    )
    __table_args__ = (
        db.UniqueConstraint("session_id", "student_id", name="uq_attendance_record"),
    )


class AttendanceLocationCheck(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    record_id = db.Column(db.Integer, db.ForeignKey("attendance_record.id", ondelete="CASCADE"),
                          unique=True, nullable=False)
    result = db.Column(db.String(20), nullable=False)
    distance_meters = db.Column(db.Float)
    accuracy_meters = db.Column(db.Float)
    instructor_decision = db.Column(db.String(10))
    reviewed_by = db.Column(db.Integer, db.ForeignKey("user.id", ondelete="SET NULL"))
    reviewed_at = db.Column(db.DateTime)
    checked_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc), nullable=False)
    record = db.relationship("AttendanceRecord", back_populates="location_check")


class AttendanceCorrection(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    record_id = db.Column(
        db.Integer,
        db.ForeignKey("attendance_record.id", ondelete="CASCADE"),
        nullable=False,
    )
    actor_id = db.Column(db.Integer, db.ForeignKey("user.id", ondelete="CASCADE"), nullable=False)
    old_status = db.Column(db.String(20), nullable=False)
    new_status = db.Column(db.String(20), nullable=False)
    details = db.Column(db.String(255))
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc), nullable=False)


class PulseChallenge(db.Model):
    """One flash rhythm, issued server side and shown only on the instructor's screen.

    The pattern is the secret: it is pushed to the authenticated instructor page
    and never to a student, so it can only be obtained by seeing the screen.
    """

    id = db.Column(db.Integer, primary_key=True)
    session_id = db.Column(
        db.Integer,
        db.ForeignKey("attendance_session.id", ondelete="CASCADE"),
        nullable=False,
    )
    pattern = db.Column(db.String(120), nullable=False)
    flash_ms = db.Column(db.Integer, default=350, nullable=False)
    tolerance_ms = db.Column(db.Integer, default=90, nullable=False)
    active = db.Column(db.Boolean, default=True, nullable=False)
    issued_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc), nullable=False)
    expires_at = db.Column(db.DateTime, nullable=False)
    issued_by = db.Column(db.Integer, db.ForeignKey("user.id", ondelete="SET NULL"))


class PulseVerification(db.Model):
    """What a student's camera reported, and what the server made of it."""

    id = db.Column(db.Integer, primary_key=True)
    record_id = db.Column(
        db.Integer,
        db.ForeignKey("attendance_record.id", ondelete="CASCADE"),
        unique=True,
        nullable=False,
    )
    session_id = db.Column(
        db.Integer,
        db.ForeignKey("attendance_session.id", ondelete="CASCADE"),
        nullable=False,
    )
    student_id = db.Column(db.Integer, db.ForeignKey("user.id", ondelete="CASCADE"), nullable=False)
    challenge_id = db.Column(db.Integer, db.ForeignKey("pulse_challenge.id", ondelete="SET NULL"))
    result = db.Column(db.String(20), nullable=False)
    reason = db.Column(db.String(80))
    intervals = db.Column(db.String(200))
    confidence = db.Column(db.Float)
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc), nullable=False)


class Feedback(db.Model):
    """One response, carrying nothing that points at the student who wrote it.

    The row holds the class, the session, the rating, the comment and when it
    arrived. It does not hold the student's id, their username, or any value that
    resolves to them. One response per student per session is enforced on
    submission_key: a one-way value derived from the student and the session with
    the server's own secret, compared on insert. Without that secret the key
    cannot be turned back into a person, and the key is never shown to anyone.
    """
    id = db.Column(db.Integer, primary_key=True)
    class_id = db.Column(db.Integer, db.ForeignKey("class.id", ondelete="CASCADE"), nullable=False)
    session_id = db.Column(
        db.Integer, db.ForeignKey("attendance_session.id", ondelete="SET NULL")
    )
    rating = db.Column(db.Integer, nullable=False)
    comment = db.Column(db.Text)
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc), nullable=False)
    submission_key = db.Column(db.String(64), unique=True)


class Notification(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id", ondelete="CASCADE"), nullable=False)
    title = db.Column(db.String(160), nullable=False)
    message = db.Column(db.String(255), nullable=False)
    read = db.Column(db.Boolean, default=False, nullable=False)
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc), nullable=False)


class RecoveryCode(db.Model):
    """A one-time two-factor recovery code. Only its hash is stored."""

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(
        db.Integer, db.ForeignKey("user.id", ondelete="CASCADE"), nullable=False, index=True
    )
    code_hash = db.Column(db.String(64), nullable=False, index=True)
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc), nullable=False)
    used_at = db.Column(db.DateTime)
    user = db.relationship("User")


class AuditLog(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    actor_id = db.Column(db.Integer, db.ForeignKey("user.id", ondelete="SET NULL"))
    action = db.Column(db.String(80), nullable=False)
    details = db.Column(db.String(255))
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc), nullable=False)
    actor = db.relationship("User")
    scope = db.relationship(
        "AuditLogScope", back_populates="audit_log", uselist=False,
        cascade="all, delete-orphan"
    )


class AuditLogScope(db.Model):
    audit_log_id = db.Column(db.Integer, db.ForeignKey("audit_log.id", ondelete="CASCADE"),
                             primary_key=True)
    class_id = db.Column(db.Integer, db.ForeignKey("class.id", ondelete="SET NULL"))
    session_id = db.Column(db.Integer, db.ForeignKey("attendance_session.id", ondelete="SET NULL"))
    subject_user_id = db.Column(db.Integer, db.ForeignKey("user.id", ondelete="SET NULL"))
    audit_log = db.relationship("AuditLog", back_populates="scope")






class AcademicTerm(db.Model):
    """One teaching term of the university's calendar.

    The dates are rows, not code, so a calendar that shifts is a correction to
    the data rather than a deploy. accept_from and accept_until are wider than
    the teaching weeks on purpose: a certificate is issued and accepted during
    enrolment, and stays the current one until that term's grades are in, which
    is how a first-semester certificate can still be the right one in January.
    """
    id = db.Column(db.Integer, primary_key=True)
    academic_year = db.Column(db.String(8), nullable=False)   # "2627"
    label = db.Column(db.String(30), nullable=False)          # "First Semester"
    teaching_start = db.Column(db.Date)
    teaching_end = db.Column(db.Date)
    accept_from = db.Column(db.Date, nullable=False)
    accept_until = db.Column(db.Date, nullable=False)

    __table_args__ = (
        db.UniqueConstraint("academic_year", "label", name="uq_academic_term"),
    )


# Provisional list of surname particles, written from how Filipino and Spanish
# names are built rather than from the live roster, which could not be read.
# One constant on purpose: extend it when the real class list arrives.
SURNAME_PARTICLES = (
    "de", "del", "dela", "de la", "de las", "de los", "delas", "delos",
    "san", "santa", "sta", "sta.", "santo", "van", "von", "da", "das", "dos",
    "la", "las", "los", "mc", "mac", "dizon",
)
NAME_SUFFIXES = ("jr", "jr.", "sr", "sr.", "ii", "iii", "iv", "v")


def split_full_name(full_name):
    """Return (surname, given_name, uncertain) for a single stored name string.

    Uncertain means the split was a guess rather than a reading: a one-word
    name, a surname-first listing, a leading particle, or an unusually long
    run of names. Those rows keep the full string as their sort key so a
    compound surname can never be filed under its first letter.
    """
    name = " ".join(str(full_name or "").split())
    if not name:
        return "", "", True
    if "," in name:
        surname, _, given = name.partition(",")
        surname = surname.strip()
        given = " ".join(given.split())
        if surname and given:
            return surname, given, False
        return name, "", True
    tokens = name.split(" ")
    uncertain = False
    while tokens and tokens[-1].lower().strip(",") in NAME_SUFFIXES:
        # A suffix does not change which word is the surname, so dropping it
        # is not a guess and must not flag the row.
        tokens.pop()
    if not tokens:
        return name, "", True
    if len(tokens) == 1:
        return tokens[0], "", True
    particles = {particle.lower() for particle in SURNAME_PARTICLES}
    if tokens[0].lower() in particles:
        # Surname-first listing, common on class sheets: "Dela Cruz Maria".
        end = 1
        while end < len(tokens) - 1 and tokens[end].lower() in particles:
            end += 1
        return " ".join(tokens[:end + 1]), " ".join(tokens[end + 1:]), True
    end = len(tokens) - 1
    while end > 1 and tokens[end - 1].lower() in particles:
        end -= 1
    surname = " ".join(tokens[end:])
    given = " ".join(tokens[:end])
    if not given:
        return surname, "", True
    if len(tokens) > 4:
        uncertain = True
    if len(surname.split(" ")) > 3:
        uncertain = True
    return surname, given, uncertain


def apply_name_split(user):
    """Fill the structured name fields from the single display name."""
    surname, given, uncertain = split_full_name(user.name)
    user.surname = surname
    user.given_name = given
    user.name_split_uncertain = uncertain
    return user


def _clean_name_part(value):
    return " ".join(str(value or "").split())


def compose_name(first_name="", middle_name="", last_name=""):
    """First, middle, last in that order, with an absent middle name skipped
    rather than left as a gap."""
    return " ".join(
        part for part in (
            _clean_name_part(first_name),
            _clean_name_part(middle_name),
            _clean_name_part(last_name),
        ) if part
    )


def has_name_parts(user):
    return bool(_clean_name_part(user.first_name) or _clean_name_part(user.last_name))


def set_name_parts(user, first_name="", middle_name="", last_name=""):
    """Write a person's name as its three parts.

    The single name string, surname and given name are written from the parts in
    the same step, because the register sort, the reports and the search read
    them. Nothing else writes them for a student, so they cannot drift.
    """
    user.first_name = _clean_name_part(first_name) or None
    user.middle_name = _clean_name_part(middle_name) or None
    user.last_name = _clean_name_part(last_name) or None
    composed = compose_name(user.first_name, user.middle_name, user.last_name)
    if composed:
        user.name = composed
    user.surname = user.last_name
    user.given_name = compose_name(user.first_name, user.middle_name) or None
    user.name_split_uncertain = False
    return user


def display_name(user):
    """The one place a person's name is put together for display.

    An Administrator account keeps no name fields, so it reads as its username.
    A student reads as their parts. Anyone still holding only the single name
    string, such as an Instructor or a row not yet split, reads as that.
    """
    if getattr(user, "role", None) == "Administrator":
        return user.username or ""
    if has_name_parts(user):
        return compose_name(user.first_name, user.middle_name, user.last_name)
    return _clean_name_part(user.name) or user.username or ""
