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
    name = db.Column(db.String(120), nullable=False)
    email = db.Column(db.String(120), unique=True)
    active = db.Column(db.Boolean, default=True, nullable=False)
    student_id = db.Column(db.String(30), unique=True)
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))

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
    user = db.relationship("User", back_populates="profile")


class Class(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    code = db.Column(db.String(40), nullable=False)
    name = db.Column(db.String(120), nullable=False)
    section = db.Column(db.String(40), nullable=False)
    year_level = db.Column(db.String(20))
    room = db.Column(db.String(60))
    schedule = db.Column(db.String(120))
    instructor_id = db.Column(db.Integer, db.ForeignKey("user.id", ondelete="SET NULL"))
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
    qr_tokens = db.relationship(
        "QRToken",
        back_populates="session",
        cascade="all, delete-orphan",
    )


class QRToken(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    session_id = db.Column(
        db.Integer,
        db.ForeignKey("attendance_session.id", ondelete="CASCADE"),
        nullable=False,
    )
    token_hash = db.Column(db.String(64), unique=True, nullable=False)
    expires_at = db.Column(db.DateTime, nullable=False)
    active = db.Column(db.Boolean, default=True, nullable=False)
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc))
    session = db.relationship("AttendanceSession", back_populates="qr_tokens")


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


class PulseSession(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    attendance_session_id = db.Column(
        db.Integer,
        db.ForeignKey("attendance_session.id", ondelete="CASCADE"),
        nullable=False,
    )
    active = db.Column(db.Boolean, default=False, nullable=False)
    pattern = db.Column(db.String(30), default="single", nullable=False)
    frequency = db.Column(db.Float, default=1.0, nullable=False)
    flash_duration = db.Column(db.Integer, default=200, nullable=False)
    pulse_count = db.Column(db.Integer, default=3, nullable=False)
    started_at = db.Column(db.DateTime)
    ended_at = db.Column(db.DateTime)


class PulseEvent(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    pulse_session_id = db.Column(
        db.Integer,
        db.ForeignKey("pulse_session.id", ondelete="CASCADE"),
        nullable=False,
    )
    sequence = db.Column(db.Integer, nullable=False)
    scheduled_at = db.Column(db.DateTime, nullable=False)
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
    id = db.Column(db.Integer, primary_key=True)
    student_id = db.Column(
        db.Integer,
        db.ForeignKey("user.id", ondelete="CASCADE"),
        nullable=False,
    )
    class_id = db.Column(db.Integer, db.ForeignKey("class.id", ondelete="CASCADE"), nullable=False)
    rating = db.Column(db.Integer, nullable=False)
    comment = db.Column(db.Text)
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc), nullable=False)


class Notification(db.Model):
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("user.id", ondelete="CASCADE"), nullable=False)
    title = db.Column(db.String(160), nullable=False)
    message = db.Column(db.String(255), nullable=False)
    read = db.Column(db.Boolean, default=False, nullable=False)
    created_at = db.Column(db.DateTime, default=lambda: datetime.now(timezone.utc), nullable=False)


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
