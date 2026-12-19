import csv
import io
import os
import secrets
import hashlib
import hmac
import math
import re
from datetime import datetime, timezone, timedelta, date

from flask import Flask, render_template, jsonify, request, Response, send_from_directory
from flask_login import LoginManager, login_required, current_user
from flask_socketio import SocketIO, join_room, leave_room, emit
from flask_wtf.csrf import CSRFProtect, generate_csrf
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
from sqlalchemy import inspect, or_, text
from werkzeug.exceptions import RequestEntityTooLarge
import qrcode
import base64
from PIL import Image, ImageOps, UnidentifiedImageError

from models import (
    db, User, Class, Enrollment, AttendanceSession, QRToken, AttendanceRecord,
    AttendanceLocationCheck, AttendanceCorrection, PulseSession, PulseEvent, Feedback,
    Notification, AuditLog, AuditLogScope, UserProfile, PulseChallenge, PulseVerification
)
from auth import auth_bp, has_legal_consent, is_valid_email, roles_required

YEAR_LEVELS = ("1st Year", "2nd Year", "3rd Year", "4th Year", "5th Year", "Other")
MAX_PROFILE_UPLOAD_SIZE = 5 * 1024 * 1024
MAX_IMAGE_PIXELS = 20_000_000
MAX_BATCH_REVIEW_RECORDS = 100
ABSENT_WINDOW_DAYS = 7
SEEN_NOTIFICATION_PREFIX = "seen:"
AUTO_CLOSE_GRACE_MINUTES = 5
AUTO_CLOSE_DEFAULT_DURATION_MINUTES = 60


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


PULSE_SHORT_GAPS = (600, 1000, 1400, 1800)
PULSE_LONG_GAPS = (2400, 2800, 3200, 3600)


def pulse_pattern_for_challenge():
    """A fresh rhythm per challenge: short, long, short.

    Three intervals is what a phone reliably catches from a looping screen; the
    pattern space (4 x 4 x 4) plus the attempt cap keeps guessing impractical.
    """
    return [
        secrets.choice(PULSE_SHORT_GAPS),
        secrets.choice(PULSE_LONG_GAPS),
        secrets.choice(PULSE_SHORT_GAPS),
    ]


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


def match_pulse_pattern(observed, pattern, tolerance_ms):
    """Finds the challenge pattern anywhere inside what the camera reported.

    Returns None when there is no run of intervals close enough. Tolerance is
    generous on purpose: a near miss belongs in review, not in a rejection.
    """
    if not pattern or not observed or len(observed) < len(pattern):
        return None
    best = None
    for offset in range(len(observed) - len(pattern) + 1):
        worst = 0
        for index, expected in enumerate(pattern):
            worst = max(worst, abs(observed[offset + index] - expected))
        if best is None or worst < best["error_ms"]:
            best = {"error_ms": worst, "offset": offset}
    if best and best["error_ms"] <= tolerance_ms:
        return best
    return None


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


def parse_pulse_settings(data):
    try:
        frequency = float(data.get("frequency", 1))
        flash_duration = int(data.get("flash_duration", 200))
        pulse_count = int(data.get("pulse_count", 3))
    except (TypeError, ValueError) as error:
        raise ValueError("Invalid light synchronization settings") from error
    if (
        not math.isfinite(frequency) or not 0.2 <= frequency <= 2
        or not 50 <= flash_duration <= 400
        or not 1 <= pulse_count <= 20
    ):
        raise ValueError("Use 0.2-2 Hz, 50-400 ms, and 1-20 pulses")
    return frequency, flash_duration, pulse_count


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


def create_app():
    is_vercel = bool(os.environ.get("VERCEL"))
    app = Flask(
        __name__,
        static_folder=None if is_vercel else "public/static",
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
    if is_vercel and not secret_key:
        raise ValueError("PUPSCAN_SECRET_KEY must be set on Vercel")
    # Production is a hosted environment. Locally the sqlite fallback is
    # convenient; on a host it means a silent, total loss of records on the
    # next deploy, so refuse to start instead of looking healthy.
    is_production = bool(
        os.environ.get("RENDER")
        or os.environ.get("RENDER_SERVICE_ID")
        or os.environ.get("PUPSCAN_ENV") == "production"
        or os.environ.get("FLASK_ENV") == "production"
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
    if is_vercel and database_url.startswith("sqlite:"):
        raise ValueError("Set DATABASE_URL to a persistent PostgreSQL database on Vercel")
    app.config.update(
        SECRET_KEY=secret_key or secrets.token_hex(32),
        SQLALCHEMY_DATABASE_URI=database_url,
        SQLALCHEMY_TRACK_MODIFICATIONS=False,
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=(
            bool(tls_cert)
            or is_vercel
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
    Limiter(key_func=get_remote_address, app=app, default_limits=["200 per minute"])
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

    @app.get("/")
    def index():
        return render_template("index.html")

    @app.get("/data-policy")
    def data_policy():
        return render_template("data_policy.html")

    @app.get("/terms")
    def terms_and_conditions():
        return render_template("terms.html")

    @app.get("/api/csrf")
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
            name=current_user.name,
            username=current_user.username,
            role=current_user.role,
            profile_picture_url="/api/profile/photo" if profile and profile.photo_data else None,
            cor_uploaded=cor_uploaded,
            cor_uploaded_at=(
                utc_isoformat(profile.cor_uploaded_at)
                if cor_uploaded and profile.cor_uploaded_at else None
            ),
            verification_label=(
                "Verified (COR uploaded)" if cor_uploaded else "Not verified"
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
        if raw_data.startswith(b"%PDF-"):
            document_data, document_mime = raw_data, "application/pdf"
        else:
            try:
                document_data, document_mime = normalize_uploaded_image(
                    raw_data, {"JPEG", "PNG"}, "PRESERVE"
                )
            except ValueError as error:
                return jsonify(error="Upload a valid PDF, JPEG, or PNG certificate"), 400
        profile = db.session.get(UserProfile, current_user.id)
        if not profile:
            profile = UserProfile(user_id=current_user.id)
            db.session.add(profile)
        profile.cor_data = document_data
        profile.cor_mime = document_mime
        profile.cor_uploaded_at = utcnow()
        record_audit(
            current_user.id,
            "certificate_of_registration_uploaded",
            "Certificate of registration uploaded",
            subject_user_id=current_user.id,
        )
        db.session.commit()
        return jsonify(
            ok=True,
            verified=True,
            verified_at=utc_isoformat(profile.cor_uploaded_at),
        )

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
            classes = Class.query.filter_by(instructor_id=current_user.id).all()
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
                recent=[{"student": r.student.name, "status": r.status,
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
            classes=[{"id": e.class_.id, "code": e.class_.code, "name": e.class_.name,
                      "section": e.class_.section, "year_level": class_year_level(e.class_),
                      "schedule": e.class_.schedule or "Schedule not set",
                      "instructor": e.class_.instructor.name if e.class_.instructor else "Unassigned"}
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
                        "detail": f"{r.student.name} · {class_label}",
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
            class_ids = [c.id for c in Class.query.filter_by(instructor_id=current_user.id).all()]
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
                "actor": event.actor.name if event.actor else "System",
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
                "instructor": c.instructor.name if c.instructor else "Unassigned",
                "students": Enrollment.query.filter_by(class_id=c.id, active=True).count()
            } for c in classes],
            sessions=[serialize_session(s) for s in sessions],
            attendance=[{
                "student": r.student.name, "student_id": r.student.student_id,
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
        query = User.query.filter(User.role.in_(["Student", "Instructor"]))
        if role:
            query = query.filter_by(role=role)
        users = query.order_by(User.name).all()
        if search:
            users = [u for u in users if search in u.name.lower() or search in (u.username or "").lower()
                     or search in (u.student_id or "").lower()]
        user_ids = [u.id for u in users]
        profiles = {
            profile.user_id: profile
            for profile in UserProfile.query.filter(
                UserProfile.user_id.in_(user_ids)
            ).all()
        } if user_ids else {}
        return jsonify([{"id": u.id, "name": u.name, "username": u.username, "email": u.email,
                         "role": u.role, "student_id": u.student_id, "active": u.active,
                         "cor_uploaded": bool(
                             u.role == "Student"
                             and profiles.get(u.id)
                             and profiles[u.id].cor_data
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

    @app.post("/api/users")
    @roles_required("Administrator")
    def create_user():
        d = request.get_json(silent=True) or {}
        role = d.get("role")
        if role not in ("Student", "Instructor"):
            return jsonify(error="Role must be Student or Instructor"), 400
        username = str(d.get("username", "")).strip()
        email = str(d.get("email", "")).strip().lower()
        password = str(d.get("password", ""))
        name = str(d.get("name", "")).strip()
        student_id = str(d.get("student_id", "")).strip() or None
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
        u = User(username=username, role=role, name=name, email=email,
                 student_id=student_id if role == "Student" else None)
        u.set_password(password)
        db.session.add(u)
        db.session.flush()
        record_audit(current_user.id, "user_created", f"{role}: {u.name}",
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
        for field in ("name", "student_id"):
            if field in d:
                setattr(u, field, str(d[field]).strip() or None)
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
        u.active = False
        record_audit(current_user.id, "user_deactivated", u.username, subject_user_id=u.id)
        db.session.commit()
        return jsonify(ok=True)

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
                      room=str(d.get("room", "")).strip(), schedule=str(d.get("schedule", "")).strip(),
                      instructor_id=instructor_id)
            db.session.add(c)
            db.session.flush()
            record_audit(current_user.id, "class_created", c.name, class_id=c.id)
            db.session.commit()
            return jsonify(id=c.id), 201
        if current_user.role == "Administrator":
            rows = Class.query.all()
        elif current_user.role == "Instructor":
            rows = Class.query.filter_by(instructor_id=current_user.id).all()
        else:
            rows = [e.class_ for e in Enrollment.query.filter_by(user_id=current_user.id, active=True).all()]
        return jsonify([{"id": c.id, "code": c.code, "name": c.name, "section": c.section,
                         "year_level": class_year_level(c),
                         "room": c.room, "schedule": c.schedule,
                         "instructor_id": c.instructor_id,
                         "instructor": c.instructor.name if c.instructor else None,
                         "students": Enrollment.query.filter_by(class_id=c.id, active=True).count(),
                         "pending_requests": Enrollment.query.filter_by(
                             class_id=c.id, status="pending"
                         ).count() if current_user.role != "Student" else 0}
                        for c in rows])

    @app.get("/api/classes/catalog")
    @roles_required("Student")
    def class_catalog():
        enrollments = {
            e.class_id: e for e in Enrollment.query.filter_by(
                user_id=current_user.id
            ).all()
        }
        rows = Class.query.join(User, Class.instructor_id == User.id).filter(
            User.role == "Instructor", User.active.is_(True)
        ).order_by(Class.name, Class.section).all()
        return jsonify([{
            "id": c.id, "code": c.code, "name": c.name, "section": c.section,
            "year_level": class_year_level(c),
            "room": c.room, "schedule": c.schedule,
            "instructor": c.instructor.name if c.instructor else "Unassigned",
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
        return jsonify([{"id": e.user.id, "name": e.user.name, "student_id": e.user.student_id,
                         "username": e.user.username} for e in rows])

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
            try:
                sd = date.fromisoformat(d["session_date"])
                late_threshold = int(d.get("late_threshold_minutes", 15))
            except (KeyError, TypeError, ValueError):
                return jsonify(error="A valid session date and late threshold are required"), 400
            title = str(d.get("title", "")).strip()
            if not title or len(title) > 160:
                return jsonify(error="Session title is required and must be 160 characters or fewer"), 400
            if not 0 <= late_threshold <= 240:
                return jsonify(error="Late threshold must be between 0 and 240 minutes"), 400
            s = AttendanceSession(class_id=c.id, instructor_id=current_user.id,
                                  title=title, session_date=sd, start_time=utcnow(),
                                  late_threshold_minutes=late_threshold,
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
            "id": r.id, "student": r.student.name, "student_id": r.student.student_id,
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
            pattern=",".join(str(value) for value in pulse_pattern_for_challenge()),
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
            return jsonify(result="verified", reason=record.pulse.reason,
                           status=record.status), 200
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

        challenge = active_pulse_challenge(s)
        if challenge is None:
            reason = client_reason or "no-active-challenge"
            record_pulse_verification(record, "unverified", reason, intervals, confidence)
            record.status = "Pending review"
            result = "unverified"
        else:
            pattern = [int(value) for value in challenge.pattern.split(",") if value]
            if len(intervals) < app.config["PULSE_MIN_INTERVALS"]:
                result, reason = "unverified", client_reason or "not-enough-flashes"
            else:
                matched = match_pulse_pattern(intervals, pattern, challenge.tolerance_ms)
                if matched:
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
        return jsonify(result=result, reason=reason, status=record.status), 200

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
                "challenge_issued_at": (
                    utc_isoformat(challenge.issued_at) if challenge is not None else None
                ),
                "rhythm_ms": (
                    sum(int(value) for value in challenge.pattern.split(",") if value)
                    if challenge is not None else None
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
        return jsonify(ok=True, status=status, location_result=location_result,
                       pulse_required=bool(s.pulse_enabled),
                       distance_meters=round(distance, 1) if distance is not None else None)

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
            "id": record.id, "student": student.name,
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

    @app.route("/api/reports/csv", methods=["GET", "POST"])
    @login_required
    def report_csv():
        filters = request.args
        if request.method == "POST":
            filters = request.get_json(silent=True)
            if not isinstance(filters, dict):
                return jsonify(error="Provide report details as JSON"), 400
            if not filters.get("class_id") or not filters.get("date"):
                return jsonify(error="Subject and date are required for a filtered report"), 400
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
        rows = query.order_by(
            AttendanceSession.session_date, AttendanceRecord.recorded_at
        ).all()
        out = io.StringIO()
        writer = csv.writer(out)
        writer.writerow(["Subject", selected_class.name if selected_class else "All subjects"])
        writer.writerow(["Date", report_date.isoformat() if report_date else "All dates"])
        if overview:
            writer.writerow(["Overview", overview])
        writer.writerow([])
        writer.writerow([
            "Student", "Student ID", "Class", "Section", "Session Date",
            "Status", "Recorded At",
        ])
        for r in rows:
            writer.writerow([r.student.name, r.student.student_id or "", r.session.class_.name,
                             r.session.class_.section, r.session.session_date.isoformat(),
                             r.status, utc_isoformat(r.recorded_at)])
        return Response(out.getvalue(), mimetype="text/csv",
                        headers={
                            "Content-Disposition": "attachment; filename=pupscan-report.csv",
                            "Cache-Control": "private, no-store",
                        })

    @app.get("/api/feedback/classes")
    @roles_required("Student")
    def feedback_classes():
        rows = Class.query.join(
            AttendanceSession, AttendanceSession.class_id == Class.id
        ).join(
            AttendanceRecord, AttendanceRecord.session_id == AttendanceSession.id
        ).filter(
            AttendanceRecord.student_id == current_user.id
        ).distinct().order_by(Class.name, Class.section).all()
        return jsonify([{
            "id": c.id,
            "code": c.code,
            "name": c.name,
            "section": c.section,
        } for c in rows])

    @app.post("/api/feedback")
    @roles_required("Student")
    def submit_feedback():
        d = request.get_json(silent=True) or {}
        try:
            class_id = int(d.get("class_id"))
            rating = int(d.get("rating", 0))
        except (TypeError, ValueError):
            return jsonify(error="Select a class and rating"), 400
        c = db.session.get(Class, class_id)
        attended = c and AttendanceRecord.query.join(
            AttendanceSession, AttendanceRecord.session_id == AttendanceSession.id
        ).filter(
            AttendanceRecord.student_id == current_user.id,
            AttendanceSession.class_id == c.id,
        ).first()
        if not attended:
            return jsonify(error="You can only leave feedback for a class you have attended"), 403
        if rating < 1 or rating > 5:
            return jsonify(error="Rating must be from 1 to 5"), 400
        db.session.add(Feedback(student_id=current_user.id, class_id=c.id, rating=rating,
                                comment=str(d.get("comment", "")).strip()))
        record_audit(current_user.id, "feedback_submitted", f"{c.code} {c.section}",
                     class_id=c.id, subject_user_id=current_user.id)
        db.session.commit()
        return jsonify(ok=True)

    @app.get("/scan.html")
    def scan_page():
        return render_template("index.html")

    socketio = SocketIO(app, cors_allowed_origins="*", async_mode="threading")

    @socketio.on("connect")
    def socket_connect(auth):
        if not current_user.is_authenticated:
            return False
        return True

    @socketio.on("join_pulse")
    def join_pulse(data):
        session_id = int(data.get("session_id", 0))
        s = db.session.get(AttendanceSession, session_id)
        if not s or s.status != "active":
            emit("pulse_error", {"message": "Session is not active"})
            return
        authorized = (
            current_user.role == "Instructor" and s.instructor_id == current_user.id
        ) or (
            current_user.role == "Student" and Enrollment.query.filter_by(
                class_id=s.class_id, user_id=current_user.id, active=True).first() is not None
        )
        if not authorized:
            emit("pulse_error", {"message": "You are not authorized for this session"})
            return
        join_room(f"pulse-{session_id}")
        emit("pulse_status", {"connected": True, "session_id": session_id})

    @socketio.on("pulse_control")
    def pulse_control(data):
        session_id = int(data.get("session_id", 0))
        s = db.session.get(AttendanceSession, session_id)
        if not s or current_user.role != "Instructor" or s.instructor_id != current_user.id:
            emit("pulse_error", {"message": "Only the instructor timing authority may control pulse"})
            return
        action = data.get("action")
        pulse = PulseSession.query.filter_by(attendance_session_id=session_id).first()
        if not pulse:
            pulse = PulseSession(attendance_session_id=session_id)
            db.session.add(pulse)
        if action == "start":
            if s.status != "active":
                emit("pulse_error", {"message": "Attendance session is not active"})
                return
            try:
                frequency, flash_duration, pulse_count = parse_pulse_settings(data)
            except ValueError as error:
                emit("pulse_error", {"message": str(error)})
                return
            pulse.active = True
            pulse.pattern = str(data.get("pattern", "single"))
            pulse.frequency = frequency
            pulse.flash_duration = flash_duration
            pulse.pulse_count = pulse_count
            pulse.started_at = utcnow()
            db.session.flush()
            scheduled = utcnow() + timedelta(milliseconds=300)
            db.session.commit()
            emit("pulse_started", {
                "scheduled_at": utc_isoformat(scheduled), "pattern": pulse.pattern,
                "frequency": pulse.frequency, "flash_duration": pulse.flash_duration,
                "pulse_count": pulse.pulse_count
            }, to=f"pulse-{session_id}")
            for seq in range(pulse.pulse_count):
                ev = PulseEvent(pulse_session_id=pulse.id, sequence=seq,
                                scheduled_at=scheduled + timedelta(seconds=seq / pulse.frequency))
                db.session.add(ev)
            db.session.commit()
        elif action == "stop":
            pulse.active = False
            pulse.ended_at = utcnow()
            db.session.commit()
            emit("pulse_stopped", {"message": "Pulse synchronization stopped"}, to=f"pulse-{session_id}")

    app.socketio = socketio
    app.csrf = csrf

    with app.app_context():
        db.create_all()
        ensure_class_year_level_column()
        ensure_enrollment_status_column()
        ensure_session_pulse_column()
    return app


app = create_app()

if __name__ == "__main__":
    ssl_context = (
        (app.config["TLS_CERT_FILE"], app.config["TLS_KEY_FILE"])
        if app.config["TLS_CERT_FILE"] else None
    )
    app.socketio.run(app, host="0.0.0.0", port=5000, debug=True, ssl_context=ssl_context)
import csv
import io
import os
import secrets
import hashlib
import hmac
import math
import re
from datetime import datetime, timezone, timedelta, date

from flask import Flask, render_template, jsonify, request, Response, send_from_directory
from flask_login import LoginManager, login_required, current_user
from flask_socketio import SocketIO, join_room, leave_room, emit
from flask_wtf.csrf import CSRFProtect, generate_csrf
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
from sqlalchemy import inspect, or_, text
from werkzeug.exceptions import RequestEntityTooLarge
import qrcode
import base64
from PIL import Image, ImageOps, UnidentifiedImageError

from models import (
    db, User, Class, Enrollment, AttendanceSession, QRToken, AttendanceRecord,
    AttendanceLocationCheck, AttendanceCorrection, PulseSession, PulseEvent, Feedback,
    Notification, AuditLog, AuditLogScope, UserProfile, PulseChallenge, PulseVerification
)
from auth import auth_bp, has_legal_consent, is_valid_email, roles_required

YEAR_LEVELS = ("1st Year", "2nd Year", "3rd Year", "4th Year", "5th Year", "Other")
MAX_PROFILE_UPLOAD_SIZE = 5 * 1024 * 1024
MAX_IMAGE_PIXELS = 20_000_000
MAX_BATCH_REVIEW_RECORDS = 100
ABSENT_WINDOW_DAYS = 7
SEEN_NOTIFICATION_PREFIX = "seen:"
AUTO_CLOSE_GRACE_MINUTES = 5
AUTO_CLOSE_DEFAULT_DURATION_MINUTES = 60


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


PULSE_SHORT_GAPS = (600, 1000, 1400, 1800)
PULSE_LONG_GAPS = (2400, 2800, 3200, 3600)


def pulse_pattern_for_challenge():
    """A fresh rhythm per challenge: short, long, short.

    Three intervals is what a phone reliably catches from a looping screen; the
    pattern space (4 x 4 x 4) plus the attempt cap keeps guessing impractical.
    """
    return [
        secrets.choice(PULSE_SHORT_GAPS),
        secrets.choice(PULSE_LONG_GAPS),
        secrets.choice(PULSE_SHORT_GAPS),
    ]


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


def match_pulse_pattern(observed, pattern, tolerance_ms):
    """Finds the challenge pattern anywhere inside what the camera reported.

    Returns None when there is no run of intervals close enough. Tolerance is
    generous on purpose: a near miss belongs in review, not in a rejection.
    """
    if not pattern or not observed or len(observed) < len(pattern):
        return None
    best = None
    for offset in range(len(observed) - len(pattern) + 1):
        worst = 0
        for index, expected in enumerate(pattern):
            worst = max(worst, abs(observed[offset + index] - expected))
        if best is None or worst < best["error_ms"]:
            best = {"error_ms": worst, "offset": offset}
    if best and best["error_ms"] <= tolerance_ms:
        return best
    return None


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


def parse_pulse_settings(data):
    try:
        frequency = float(data.get("frequency", 1))
        flash_duration = int(data.get("flash_duration", 200))
        pulse_count = int(data.get("pulse_count", 3))
    except (TypeError, ValueError) as error:
        raise ValueError("Invalid light synchronization settings") from error
    if (
        not math.isfinite(frequency) or not 0.2 <= frequency <= 2
        or not 50 <= flash_duration <= 400
        or not 1 <= pulse_count <= 20
    ):
        raise ValueError("Use 0.2-2 Hz, 50-400 ms, and 1-20 pulses")
    return frequency, flash_duration, pulse_count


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


def create_app():
    is_vercel = bool(os.environ.get("VERCEL"))
    app = Flask(
        __name__,
        static_folder=None if is_vercel else "public/static",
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
    if is_vercel and not secret_key:
        raise ValueError("PUPSCAN_SECRET_KEY must be set on Vercel")
    # Production is a hosted environment. Locally the sqlite fallback is
    # convenient; on a host it means a silent, total loss of records on the
    # next deploy, so refuse to start instead of looking healthy.
    is_production = bool(
        os.environ.get("RENDER")
        or os.environ.get("RENDER_SERVICE_ID")
        or os.environ.get("PUPSCAN_ENV") == "production"
        or os.environ.get("FLASK_ENV") == "production"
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
    if is_vercel and database_url.startswith("sqlite:"):
        raise ValueError("Set DATABASE_URL to a persistent PostgreSQL database on Vercel")
    app.config.update(
        SECRET_KEY=secret_key or secrets.token_hex(32),
        SQLALCHEMY_DATABASE_URI=database_url,
        SQLALCHEMY_TRACK_MODIFICATIONS=False,
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=(
            bool(tls_cert)
            or is_vercel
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
    Limiter(key_func=get_remote_address, app=app, default_limits=["200 per minute"])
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

    @app.get("/")
    def index():
        return render_template("index.html")

    @app.get("/data-policy")
    def data_policy():
        return render_template("data_policy.html")

    @app.get("/terms")
    def terms_and_conditions():
        return render_template("terms.html")

    @app.get("/api/csrf")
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
            name=current_user.name,
            username=current_user.username,
            role=current_user.role,
            profile_picture_url="/api/profile/photo" if profile and profile.photo_data else None,
            cor_uploaded=cor_uploaded,
            cor_uploaded_at=(
                utc_isoformat(profile.cor_uploaded_at)
                if cor_uploaded and profile.cor_uploaded_at else None
            ),
            verification_label=(
                "Verified (COR uploaded)" if cor_uploaded else "Not verified"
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
        if raw_data.startswith(b"%PDF-"):
            document_data, document_mime = raw_data, "application/pdf"
        else:
            try:
                document_data, document_mime = normalize_uploaded_image(
                    raw_data, {"JPEG", "PNG"}, "PRESERVE"
                )
            except ValueError as error:
                return jsonify(error="Upload a valid PDF, JPEG, or PNG certificate"), 400
        profile = db.session.get(UserProfile, current_user.id)
        if not profile:
            profile = UserProfile(user_id=current_user.id)
            db.session.add(profile)
        profile.cor_data = document_data
        profile.cor_mime = document_mime
        profile.cor_uploaded_at = utcnow()
        record_audit(
            current_user.id,
            "certificate_of_registration_uploaded",
            "Certificate of registration uploaded",
            subject_user_id=current_user.id,
        )
        db.session.commit()
        return jsonify(
            ok=True,
            verified=True,
            verified_at=utc_isoformat(profile.cor_uploaded_at),
        )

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
            classes = Class.query.filter_by(instructor_id=current_user.id).all()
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
                recent=[{"student": r.student.name, "status": r.status,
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
            classes=[{"id": e.class_.id, "code": e.class_.code, "name": e.class_.name,
                      "section": e.class_.section, "year_level": class_year_level(e.class_),
                      "schedule": e.class_.schedule or "Schedule not set",
                      "instructor": e.class_.instructor.name if e.class_.instructor else "Unassigned"}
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
                        "detail": f"{r.student.name} · {class_label}",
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
            class_ids = [c.id for c in Class.query.filter_by(instructor_id=current_user.id).all()]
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
                "actor": event.actor.name if event.actor else "System",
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
                "instructor": c.instructor.name if c.instructor else "Unassigned",
                "students": Enrollment.query.filter_by(class_id=c.id, active=True).count()
            } for c in classes],
            sessions=[serialize_session(s) for s in sessions],
            attendance=[{
                "student": r.student.name, "student_id": r.student.student_id,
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
        query = User.query.filter(User.role.in_(["Student", "Instructor"]))
        if role:
            query = query.filter_by(role=role)
        users = query.order_by(User.name).all()
        if search:
            users = [u for u in users if search in u.name.lower() or search in (u.username or "").lower()
                     or search in (u.student_id or "").lower()]
        user_ids = [u.id for u in users]
        profiles = {
            profile.user_id: profile
            for profile in UserProfile.query.filter(
                UserProfile.user_id.in_(user_ids)
            ).all()
        } if user_ids else {}
        return jsonify([{"id": u.id, "name": u.name, "username": u.username, "email": u.email,
                         "role": u.role, "student_id": u.student_id, "active": u.active,
                         "cor_uploaded": bool(
                             u.role == "Student"
                             and profiles.get(u.id)
                             and profiles[u.id].cor_data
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

    @app.post("/api/users")
    @roles_required("Administrator")
    def create_user():
        d = request.get_json(silent=True) or {}
        role = d.get("role")
        if role not in ("Student", "Instructor"):
            return jsonify(error="Role must be Student or Instructor"), 400
        username = str(d.get("username", "")).strip()
        email = str(d.get("email", "")).strip().lower()
        password = str(d.get("password", ""))
        name = str(d.get("name", "")).strip()
        student_id = str(d.get("student_id", "")).strip() or None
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
        u = User(username=username, role=role, name=name, email=email,
                 student_id=student_id if role == "Student" else None)
        u.set_password(password)
        db.session.add(u)
        db.session.flush()
        record_audit(current_user.id, "user_created", f"{role}: {u.name}",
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
        for field in ("name", "student_id"):
            if field in d:
                setattr(u, field, str(d[field]).strip() or None)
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
        u.active = False
        record_audit(current_user.id, "user_deactivated", u.username, subject_user_id=u.id)
        db.session.commit()
        return jsonify(ok=True)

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
                      room=str(d.get("room", "")).strip(), schedule=str(d.get("schedule", "")).strip(),
                      instructor_id=instructor_id)
            db.session.add(c)
            db.session.flush()
            record_audit(current_user.id, "class_created", c.name, class_id=c.id)
            db.session.commit()
            return jsonify(id=c.id), 201
        if current_user.role == "Administrator":
            rows = Class.query.all()
        elif current_user.role == "Instructor":
            rows = Class.query.filter_by(instructor_id=current_user.id).all()
        else:
            rows = [e.class_ for e in Enrollment.query.filter_by(user_id=current_user.id, active=True).all()]
        return jsonify([{"id": c.id, "code": c.code, "name": c.name, "section": c.section,
                         "year_level": class_year_level(c),
                         "room": c.room, "schedule": c.schedule,
                         "instructor_id": c.instructor_id,
                         "instructor": c.instructor.name if c.instructor else None,
                         "students": Enrollment.query.filter_by(class_id=c.id, active=True).count(),
                         "pending_requests": Enrollment.query.filter_by(
                             class_id=c.id, status="pending"
                         ).count() if current_user.role != "Student" else 0}
                        for c in rows])

    @app.get("/api/classes/catalog")
    @roles_required("Student")
    def class_catalog():
        enrollments = {
            e.class_id: e for e in Enrollment.query.filter_by(
                user_id=current_user.id
            ).all()
        }
        rows = Class.query.join(User, Class.instructor_id == User.id).filter(
            User.role == "Instructor", User.active.is_(True)
        ).order_by(Class.name, Class.section).all()
        return jsonify([{
            "id": c.id, "code": c.code, "name": c.name, "section": c.section,
            "year_level": class_year_level(c),
            "room": c.room, "schedule": c.schedule,
            "instructor": c.instructor.name if c.instructor else "Unassigned",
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
        return jsonify([{"id": e.user.id, "name": e.user.name, "student_id": e.user.student_id,
                         "username": e.user.username} for e in rows])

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
            try:
                sd = date.fromisoformat(d["session_date"])
                late_threshold = int(d.get("late_threshold_minutes", 15))
            except (KeyError, TypeError, ValueError):
                return jsonify(error="A valid session date and late threshold are required"), 400
            title = str(d.get("title", "")).strip()
            if not title or len(title) > 160:
                return jsonify(error="Session title is required and must be 160 characters or fewer"), 400
            if not 0 <= late_threshold <= 240:
                return jsonify(error="Late threshold must be between 0 and 240 minutes"), 400
            s = AttendanceSession(class_id=c.id, instructor_id=current_user.id,
                                  title=title, session_date=sd, start_time=utcnow(),
                                  late_threshold_minutes=late_threshold,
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
            "id": r.id, "student": r.student.name, "student_id": r.student.student_id,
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
            pattern=",".join(str(value) for value in pulse_pattern_for_challenge()),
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
            return jsonify(result="verified", reason=record.pulse.reason,
                           status=record.status), 200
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

        challenge = active_pulse_challenge(s)
        if challenge is None:
            reason = client_reason or "no-active-challenge"
            record_pulse_verification(record, "unverified", reason, intervals, confidence)
            record.status = "Pending review"
            result = "unverified"
        else:
            pattern = [int(value) for value in challenge.pattern.split(",") if value]
            if len(intervals) < app.config["PULSE_MIN_INTERVALS"]:
                result, reason = "unverified", client_reason or "not-enough-flashes"
            else:
                matched = match_pulse_pattern(intervals, pattern, challenge.tolerance_ms)
                if matched:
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
        return jsonify(result=result, reason=reason, status=record.status), 200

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
                "challenge_issued_at": (
                    utc_isoformat(challenge.issued_at) if challenge is not None else None
                ),
                "rhythm_ms": (
                    sum(int(value) for value in challenge.pattern.split(",") if value)
                    if challenge is not None else None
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
        return jsonify(ok=True, status=status, location_result=location_result,
                       pulse_required=bool(s.pulse_enabled),
                       distance_meters=round(distance, 1) if distance is not None else None)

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
            "id": record.id, "student": student.name,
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

    @app.route("/api/reports/csv", methods=["GET", "POST"])
    @login_required
    def report_csv():
        filters = request.args
        if request.method == "POST":
            filters = request.get_json(silent=True)
            if not isinstance(filters, dict):
                return jsonify(error="Provide report details as JSON"), 400
            if not filters.get("class_id") or not filters.get("date"):
                return jsonify(error="Subject and date are required for a filtered report"), 400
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
        rows = query.order_by(
            AttendanceSession.session_date, AttendanceRecord.recorded_at
        ).all()
        out = io.StringIO()
        writer = csv.writer(out)
        writer.writerow(["Subject", selected_class.name if selected_class else "All subjects"])
        writer.writerow(["Date", report_date.isoformat() if report_date else "All dates"])
        if overview:
            writer.writerow(["Overview", overview])
        writer.writerow([])
        writer.writerow([
            "Student", "Student ID", "Class", "Section", "Session Date",
            "Status", "Recorded At",
        ])
        for r in rows:
            writer.writerow([r.student.name, r.student.student_id or "", r.session.class_.name,
                             r.session.class_.section, r.session.session_date.isoformat(),
                             r.status, utc_isoformat(r.recorded_at)])
        return Response(out.getvalue(), mimetype="text/csv",
                        headers={
                            "Content-Disposition": "attachment; filename=pupscan-report.csv",
                            "Cache-Control": "private, no-store",
                        })

    @app.get("/api/feedback/classes")
    @roles_required("Student")
    def feedback_classes():
        rows = Class.query.join(
            AttendanceSession, AttendanceSession.class_id == Class.id
        ).join(
            AttendanceRecord, AttendanceRecord.session_id == AttendanceSession.id
        ).filter(
            AttendanceRecord.student_id == current_user.id
        ).distinct().order_by(Class.name, Class.section).all()
        return jsonify([{
            "id": c.id,
            "code": c.code,
            "name": c.name,
            "section": c.section,
        } for c in rows])

    @app.post("/api/feedback")
    @roles_required("Student")
    def submit_feedback():
        d = request.get_json(silent=True) or {}
        try:
            class_id = int(d.get("class_id"))
            rating = int(d.get("rating", 0))
        except (TypeError, ValueError):
            return jsonify(error="Select a class and rating"), 400
        c = db.session.get(Class, class_id)
        attended = c and AttendanceRecord.query.join(
            AttendanceSession, AttendanceRecord.session_id == AttendanceSession.id
        ).filter(
            AttendanceRecord.student_id == current_user.id,
            AttendanceSession.class_id == c.id,
        ).first()
        if not attended:
            return jsonify(error="You can only leave feedback for a class you have attended"), 403
        if rating < 1 or rating > 5:
            return jsonify(error="Rating must be from 1 to 5"), 400
        db.session.add(Feedback(student_id=current_user.id, class_id=c.id, rating=rating,
                                comment=str(d.get("comment", "")).strip()))
        record_audit(current_user.id, "feedback_submitted", f"{c.code} {c.section}",
                     class_id=c.id, subject_user_id=current_user.id)
        db.session.commit()
        return jsonify(ok=True)

    @app.get("/scan.html")
    def scan_page():
        return render_template("index.html")

    socketio = SocketIO(app, cors_allowed_origins="*", async_mode="threading")

    @socketio.on("connect")
    def socket_connect(auth):
        if not current_user.is_authenticated:
            return False
        return True

    @socketio.on("join_pulse")
    def join_pulse(data):
        session_id = int(data.get("session_id", 0))
        s = db.session.get(AttendanceSession, session_id)
        if not s or s.status != "active":
            emit("pulse_error", {"message": "Session is not active"})
            return
        authorized = (
            current_user.role == "Instructor" and s.instructor_id == current_user.id
        ) or (
            current_user.role == "Student" and Enrollment.query.filter_by(
                class_id=s.class_id, user_id=current_user.id, active=True).first() is not None
        )
        if not authorized:
            emit("pulse_error", {"message": "You are not authorized for this session"})
            return
        join_room(f"pulse-{session_id}")
        emit("pulse_status", {"connected": True, "session_id": session_id})

    @socketio.on("pulse_control")
    def pulse_control(data):
        session_id = int(data.get("session_id", 0))
        s = db.session.get(AttendanceSession, session_id)
        if not s or current_user.role != "Instructor" or s.instructor_id != current_user.id:
            emit("pulse_error", {"message": "Only the instructor timing authority may control pulse"})
            return
        action = data.get("action")
        pulse = PulseSession.query.filter_by(attendance_session_id=session_id).first()
        if not pulse:
            pulse = PulseSession(attendance_session_id=session_id)
            db.session.add(pulse)
        if action == "start":
            if s.status != "active":
                emit("pulse_error", {"message": "Attendance session is not active"})
                return
            try:
                frequency, flash_duration, pulse_count = parse_pulse_settings(data)
            except ValueError as error:
                emit("pulse_error", {"message": str(error)})
                return
            pulse.active = True
            pulse.pattern = str(data.get("pattern", "single"))
            pulse.frequency = frequency
            pulse.flash_duration = flash_duration
            pulse.pulse_count = pulse_count
            pulse.started_at = utcnow()
            db.session.flush()
            scheduled = utcnow() + timedelta(milliseconds=300)
            db.session.commit()
            emit("pulse_started", {
                "scheduled_at": utc_isoformat(scheduled), "pattern": pulse.pattern,
                "frequency": pulse.frequency, "flash_duration": pulse.flash_duration,
                "pulse_count": pulse.pulse_count
            }, to=f"pulse-{session_id}")
            for seq in range(pulse.pulse_count):
                ev = PulseEvent(pulse_session_id=pulse.id, sequence=seq,
                                scheduled_at=scheduled + timedelta(seconds=seq / pulse.frequency))
                db.session.add(ev)
            db.session.commit()
        elif action == "stop":
            pulse.active = False
            pulse.ended_at = utcnow()
            db.session.commit()
            emit("pulse_stopped", {"message": "Pulse synchronization stopped"}, to=f"pulse-{session_id}")

    app.socketio = socketio
    app.csrf = csrf

    with app.app_context():
        db.create_all()
        ensure_class_year_level_column()
        ensure_enrollment_status_column()
        ensure_session_pulse_column()
    return app


app = create_app()

if __name__ == "__main__":
    ssl_context = (
        (app.config["TLS_CERT_FILE"], app.config["TLS_KEY_FILE"])
        if app.config["TLS_CERT_FILE"] else None
    )
    app.socketio.run(app, host="0.0.0.0", port=5000, debug=True, ssl_context=ssl_context)
import csv
import io
import os
import secrets
import hashlib
import hmac
import math
import re
from datetime import datetime, timezone, timedelta, date

from flask import Flask, render_template, jsonify, request, Response, send_from_directory
from flask_login import LoginManager, login_required, current_user
from flask_socketio import SocketIO, join_room, leave_room, emit
from flask_wtf.csrf import CSRFProtect, generate_csrf
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
from sqlalchemy import inspect, or_, text
from werkzeug.exceptions import RequestEntityTooLarge
import qrcode
import base64
from PIL import Image, ImageOps, UnidentifiedImageError

from models import (
    db, User, Class, Enrollment, AttendanceSession, QRToken, AttendanceRecord,
    AttendanceLocationCheck, AttendanceCorrection, PulseSession, PulseEvent, Feedback,
    Notification, AuditLog, AuditLogScope, UserProfile, PulseChallenge, PulseVerification
)
from auth import auth_bp, has_legal_consent, is_valid_email, roles_required

YEAR_LEVELS = ("1st Year", "2nd Year", "3rd Year", "4th Year", "5th Year", "Other")
MAX_PROFILE_UPLOAD_SIZE = 5 * 1024 * 1024
MAX_IMAGE_PIXELS = 20_000_000
MAX_BATCH_REVIEW_RECORDS = 100
OVERDUE_GRACE_MINUTES = 5
ABSENT_WINDOW_DAYS = 7
SEEN_NOTIFICATION_PREFIX = "seen:"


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


PULSE_SHORT_GAPS = (600, 1000, 1400, 1800)
PULSE_LONG_GAPS = (2400, 2800, 3200, 3600)


def pulse_pattern_for_challenge():
    """A fresh rhythm per challenge: short, long, short.

    Three intervals is what a phone reliably catches from a looping screen; the
    pattern space (4 x 4 x 4) plus the attempt cap keeps guessing impractical.
    """
    return [
        secrets.choice(PULSE_SHORT_GAPS),
        secrets.choice(PULSE_LONG_GAPS),
        secrets.choice(PULSE_SHORT_GAPS),
    ]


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


def match_pulse_pattern(observed, pattern, tolerance_ms):
    """Finds the challenge pattern anywhere inside what the camera reported.

    Returns None when there is no run of intervals close enough. Tolerance is
    generous on purpose: a near miss belongs in review, not in a rejection.
    """
    if not pattern or not observed or len(observed) < len(pattern):
        return None
    best = None
    for offset in range(len(observed) - len(pattern) + 1):
        worst = 0
        for index, expected in enumerate(pattern):
            worst = max(worst, abs(observed[offset + index] - expected))
        if best is None or worst < best["error_ms"]:
            best = {"error_ms": worst, "offset": offset}
    if best and best["error_ms"] <= tolerance_ms:
        return best
    return None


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


def parse_pulse_settings(data):
    try:
        frequency = float(data.get("frequency", 1))
        flash_duration = int(data.get("flash_duration", 200))
        pulse_count = int(data.get("pulse_count", 3))
    except (TypeError, ValueError) as error:
        raise ValueError("Invalid light synchronization settings") from error
    if (
        not math.isfinite(frequency) or not 0.2 <= frequency <= 2
        or not 50 <= flash_duration <= 400
        or not 1 <= pulse_count <= 20
    ):
        raise ValueError("Use 0.2-2 Hz, 50-400 ms, and 1-20 pulses")
    return frequency, flash_duration, pulse_count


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


def create_app():
    is_vercel = bool(os.environ.get("VERCEL"))
    app = Flask(
        __name__,
        static_folder=None if is_vercel else "public/static",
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
    if is_vercel and not secret_key:
        raise ValueError("PUPSCAN_SECRET_KEY must be set on Vercel")
    database_url = normalize_database_url(
        os.environ.get("DATABASE_URL", "sqlite:///pupscan.db")
    )
    if is_vercel and database_url.startswith("sqlite:"):
        raise ValueError("Set DATABASE_URL to a persistent PostgreSQL database on Vercel")
    app.config.update(
        SECRET_KEY=secret_key or secrets.token_hex(32),
        SQLALCHEMY_DATABASE_URI=database_url,
        SQLALCHEMY_TRACK_MODIFICATIONS=False,
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=(
            bool(tls_cert)
            or is_vercel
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
    Limiter(key_func=get_remote_address, app=app, default_limits=["200 per minute"])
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

    @app.get("/")
    def index():
        return render_template("index.html")

    @app.get("/data-policy")
    def data_policy():
        return render_template("data_policy.html")

    @app.get("/terms")
    def terms_and_conditions():
        return render_template("terms.html")

    @app.get("/api/csrf")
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
            name=current_user.name,
            username=current_user.username,
            role=current_user.role,
            profile_picture_url="/api/profile/photo" if profile and profile.photo_data else None,
            cor_uploaded=cor_uploaded,
            cor_uploaded_at=(
                utc_isoformat(profile.cor_uploaded_at)
                if cor_uploaded and profile.cor_uploaded_at else None
            ),
            verification_label=(
                "Verified (COR uploaded)" if cor_uploaded else "Not verified"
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
        if raw_data.startswith(b"%PDF-"):
            document_data, document_mime = raw_data, "application/pdf"
        else:
            try:
                document_data, document_mime = normalize_uploaded_image(
                    raw_data, {"JPEG", "PNG"}, "PRESERVE"
                )
            except ValueError as error:
                return jsonify(error="Upload a valid PDF, JPEG, or PNG certificate"), 400
        profile = db.session.get(UserProfile, current_user.id)
        if not profile:
            profile = UserProfile(user_id=current_user.id)
            db.session.add(profile)
        profile.cor_data = document_data
        profile.cor_mime = document_mime
        profile.cor_uploaded_at = utcnow()
        record_audit(
            current_user.id,
            "certificate_of_registration_uploaded",
            "Certificate of registration uploaded",
            subject_user_id=current_user.id,
        )
        db.session.commit()
        return jsonify(
            ok=True,
            verified=True,
            verified_at=utc_isoformat(profile.cor_uploaded_at),
        )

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
            classes = Class.query.filter_by(instructor_id=current_user.id).all()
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
                recent=[{"student": r.student.name, "status": r.status,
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
            classes=[{"id": e.class_.id, "code": e.class_.code, "name": e.class_.name,
                      "section": e.class_.section, "year_level": class_year_level(e.class_),
                      "schedule": e.class_.schedule or "Schedule not set",
                      "instructor": e.class_.instructor.name if e.class_.instructor else "Unassigned"}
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
            if s.status == "active" and s.start_time:
                expected_end = s.start_time + timedelta(minutes=s.duration_minutes or 60)
                if now > expected_end + timedelta(minutes=OVERDUE_GRACE_MINUTES):
                    items.append({
                        "key": f"overdue:session:{s.id}",
                        "kind": "overdue",
                        "title": "Session is still running",
                        "detail": f"{s.title} · {class_label}",
                        "time": utc_isoformat(expected_end),
                        "session_id": s.id,
                    })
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
                        "detail": f"{r.student.name} · {class_label}",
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
            class_ids = [c.id for c in Class.query.filter_by(instructor_id=current_user.id).all()]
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
                "actor": event.actor.name if event.actor else "System",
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
                "instructor": c.instructor.name if c.instructor else "Unassigned",
                "students": Enrollment.query.filter_by(class_id=c.id, active=True).count()
            } for c in classes],
            sessions=[serialize_session(s) for s in sessions],
            attendance=[{
                "student": r.student.name, "student_id": r.student.student_id,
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
        query = User.query.filter(User.role.in_(["Student", "Instructor"]))
        if role:
            query = query.filter_by(role=role)
        users = query.order_by(User.name).all()
        if search:
            users = [u for u in users if search in u.name.lower() or search in (u.username or "").lower()
                     or search in (u.student_id or "").lower()]
        user_ids = [u.id for u in users]
        profiles = {
            profile.user_id: profile
            for profile in UserProfile.query.filter(
                UserProfile.user_id.in_(user_ids)
            ).all()
        } if user_ids else {}
        return jsonify([{"id": u.id, "name": u.name, "username": u.username, "email": u.email,
                         "role": u.role, "student_id": u.student_id, "active": u.active,
                         "cor_uploaded": bool(
                             u.role == "Student"
                             and profiles.get(u.id)
                             and profiles[u.id].cor_data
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

    @app.post("/api/users")
    @roles_required("Administrator")
    def create_user():
        d = request.get_json(silent=True) or {}
        role = d.get("role")
        if role not in ("Student", "Instructor"):
            return jsonify(error="Role must be Student or Instructor"), 400
        username = str(d.get("username", "")).strip()
        email = str(d.get("email", "")).strip().lower()
        password = str(d.get("password", ""))
        name = str(d.get("name", "")).strip()
        student_id = str(d.get("student_id", "")).strip() or None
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
        u = User(username=username, role=role, name=name, email=email,
                 student_id=student_id if role == "Student" else None)
        u.set_password(password)
        db.session.add(u)
        db.session.flush()
        record_audit(current_user.id, "user_created", f"{role}: {u.name}",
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
        for field in ("name", "student_id"):
            if field in d:
                setattr(u, field, str(d[field]).strip() or None)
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
        u.active = False
        record_audit(current_user.id, "user_deactivated", u.username, subject_user_id=u.id)
        db.session.commit()
        return jsonify(ok=True)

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
                      room=str(d.get("room", "")).strip(), schedule=str(d.get("schedule", "")).strip(),
                      instructor_id=instructor_id)
            db.session.add(c)
            db.session.flush()
            record_audit(current_user.id, "class_created", c.name, class_id=c.id)
            db.session.commit()
            return jsonify(id=c.id), 201
        if current_user.role == "Administrator":
            rows = Class.query.all()
        elif current_user.role == "Instructor":
            rows = Class.query.filter_by(instructor_id=current_user.id).all()
        else:
            rows = [e.class_ for e in Enrollment.query.filter_by(user_id=current_user.id, active=True).all()]
        return jsonify([{"id": c.id, "code": c.code, "name": c.name, "section": c.section,
                         "year_level": class_year_level(c),
                         "room": c.room, "schedule": c.schedule,
                         "instructor_id": c.instructor_id,
                         "instructor": c.instructor.name if c.instructor else None,
                         "students": Enrollment.query.filter_by(class_id=c.id, active=True).count(),
                         "pending_requests": Enrollment.query.filter_by(
                             class_id=c.id, status="pending"
                         ).count() if current_user.role != "Student" else 0}
                        for c in rows])

    @app.get("/api/classes/catalog")
    @roles_required("Student")
    def class_catalog():
        enrollments = {
            e.class_id: e for e in Enrollment.query.filter_by(
                user_id=current_user.id
            ).all()
        }
        rows = Class.query.join(User, Class.instructor_id == User.id).filter(
            User.role == "Instructor", User.active.is_(True)
        ).order_by(Class.name, Class.section).all()
        return jsonify([{
            "id": c.id, "code": c.code, "name": c.name, "section": c.section,
            "year_level": class_year_level(c),
            "room": c.room, "schedule": c.schedule,
            "instructor": c.instructor.name if c.instructor else "Unassigned",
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
        return jsonify([{"id": e.user.id, "name": e.user.name, "student_id": e.user.student_id,
                         "username": e.user.username} for e in rows])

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
            try:
                sd = date.fromisoformat(d["session_date"])
                late_threshold = int(d.get("late_threshold_minutes", 15))
            except (KeyError, TypeError, ValueError):
                return jsonify(error="A valid session date and late threshold are required"), 400
            title = str(d.get("title", "")).strip()
            if not title or len(title) > 160:
                return jsonify(error="Session title is required and must be 160 characters or fewer"), 400
            if not 0 <= late_threshold <= 240:
                return jsonify(error="Late threshold must be between 0 and 240 minutes"), 400
            s = AttendanceSession(class_id=c.id, instructor_id=current_user.id,
                                  title=title, session_date=sd, start_time=utcnow(),
                                  late_threshold_minutes=late_threshold,
                                  status="draft",
                                  pulse_enabled=d.get("pulse_enabled") is True)
            db.session.add(s)
            db.session.flush()
            record_audit(current_user.id, "session_created", f"Session {s.id}: {s.title}",
                         class_id=c.id, session_id=s.id)
            db.session.commit()
            return jsonify(id=s.id), 201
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
            "id": r.id, "student": r.student.name, "student_id": r.student.student_id,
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

    @app.post("/api/sessions/<int:session_id>/start")
    @roles_required("Instructor")
    def start_session(session_id):
        s = db.session.get(AttendanceSession, session_id)
        if not s or s.instructor_id != current_user.id:
            return jsonify(error="Forbidden"), 403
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
            pattern=",".join(str(value) for value in pulse_pattern_for_challenge()),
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
            return jsonify(result="verified", reason=record.pulse.reason,
                           status=record.status), 200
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

        challenge = active_pulse_challenge(s)
        if challenge is None:
            reason = client_reason or "no-active-challenge"
            record_pulse_verification(record, "unverified", reason, intervals, confidence)
            record.status = "Pending review"
            result = "unverified"
        else:
            pattern = [int(value) for value in challenge.pattern.split(",") if value]
            if len(intervals) < app.config["PULSE_MIN_INTERVALS"]:
                result, reason = "unverified", client_reason or "not-enough-flashes"
            else:
                matched = match_pulse_pattern(intervals, pattern, challenge.tolerance_ms)
                if matched:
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
        return jsonify(result=result, reason=reason, status=record.status), 200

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
                "challenge_issued_at": (
                    utc_isoformat(challenge.issued_at) if challenge is not None else None
                ),
                "rhythm_ms": (
                    sum(int(value) for value in challenge.pattern.split(",") if value)
                    if challenge is not None else None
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
        return jsonify(ok=True, status=status, location_result=location_result,
                       pulse_required=bool(s.pulse_enabled),
                       distance_meters=round(distance, 1) if distance is not None else None)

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
            "id": record.id, "student": student.name,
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

    @app.route("/api/reports/csv", methods=["GET", "POST"])
    @login_required
    def report_csv():
        filters = request.args
        if request.method == "POST":
            filters = request.get_json(silent=True)
            if not isinstance(filters, dict):
                return jsonify(error="Provide report details as JSON"), 400
            if not filters.get("class_id") or not filters.get("date"):
                return jsonify(error="Subject and date are required for a filtered report"), 400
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
        rows = query.order_by(
            AttendanceSession.session_date, AttendanceRecord.recorded_at
        ).all()
        out = io.StringIO()
        writer = csv.writer(out)
        writer.writerow(["Subject", selected_class.name if selected_class else "All subjects"])
        writer.writerow(["Date", report_date.isoformat() if report_date else "All dates"])
        if overview:
            writer.writerow(["Overview", overview])
        writer.writerow([])
        writer.writerow([
            "Student", "Student ID", "Class", "Section", "Session Date",
            "Status", "Recorded At",
        ])
        for r in rows:
            writer.writerow([r.student.name, r.student.student_id or "", r.session.class_.name,
                             r.session.class_.section, r.session.session_date.isoformat(),
                             r.status, utc_isoformat(r.recorded_at)])
        return Response(out.getvalue(), mimetype="text/csv",
                        headers={
                            "Content-Disposition": "attachment; filename=pupscan-report.csv",
                            "Cache-Control": "private, no-store",
                        })

    @app.get("/api/feedback/classes")
    @roles_required("Student")
    def feedback_classes():
        rows = Class.query.join(
            AttendanceSession, AttendanceSession.class_id == Class.id
        ).join(
            AttendanceRecord, AttendanceRecord.session_id == AttendanceSession.id
        ).filter(
            AttendanceRecord.student_id == current_user.id
        ).distinct().order_by(Class.name, Class.section).all()
        return jsonify([{
            "id": c.id,
            "code": c.code,
            "name": c.name,
            "section": c.section,
        } for c in rows])

    @app.post("/api/feedback")
    @roles_required("Student")
    def submit_feedback():
        d = request.get_json(silent=True) or {}
        try:
            class_id = int(d.get("class_id"))
            rating = int(d.get("rating", 0))
        except (TypeError, ValueError):
            return jsonify(error="Select a class and rating"), 400
        c = db.session.get(Class, class_id)
        attended = c and AttendanceRecord.query.join(
            AttendanceSession, AttendanceRecord.session_id == AttendanceSession.id
        ).filter(
            AttendanceRecord.student_id == current_user.id,
            AttendanceSession.class_id == c.id,
        ).first()
        if not attended:
            return jsonify(error="You can only leave feedback for a class you have attended"), 403
        if rating < 1 or rating > 5:
            return jsonify(error="Rating must be from 1 to 5"), 400
        db.session.add(Feedback(student_id=current_user.id, class_id=c.id, rating=rating,
                                comment=str(d.get("comment", "")).strip()))
        record_audit(current_user.id, "feedback_submitted", f"{c.code} {c.section}",
                     class_id=c.id, subject_user_id=current_user.id)
        db.session.commit()
        return jsonify(ok=True)

    @app.get("/scan.html")
    def scan_page():
        return render_template("index.html")

    socketio = SocketIO(app, cors_allowed_origins="*", async_mode="threading")

    @socketio.on("connect")
    def socket_connect(auth):
        if not current_user.is_authenticated:
            return False
        return True

    @socketio.on("join_pulse")
    def join_pulse(data):
        session_id = int(data.get("session_id", 0))
        s = db.session.get(AttendanceSession, session_id)
        if not s or s.status != "active":
            emit("pulse_error", {"message": "Session is not active"})
            return
        authorized = (
            current_user.role == "Instructor" and s.instructor_id == current_user.id
        ) or (
            current_user.role == "Student" and Enrollment.query.filter_by(
                class_id=s.class_id, user_id=current_user.id, active=True).first() is not None
        )
        if not authorized:
            emit("pulse_error", {"message": "You are not authorized for this session"})
            return
        join_room(f"pulse-{session_id}")
        emit("pulse_status", {"connected": True, "session_id": session_id})

    @socketio.on("pulse_control")
    def pulse_control(data):
        session_id = int(data.get("session_id", 0))
        s = db.session.get(AttendanceSession, session_id)
        if not s or current_user.role != "Instructor" or s.instructor_id != current_user.id:
            emit("pulse_error", {"message": "Only the instructor timing authority may control pulse"})
            return
        action = data.get("action")
        pulse = PulseSession.query.filter_by(attendance_session_id=session_id).first()
        if not pulse:
            pulse = PulseSession(attendance_session_id=session_id)
            db.session.add(pulse)
        if action == "start":
            if s.status != "active":
                emit("pulse_error", {"message": "Attendance session is not active"})
                return
            try:
                frequency, flash_duration, pulse_count = parse_pulse_settings(data)
            except ValueError as error:
                emit("pulse_error", {"message": str(error)})
                return
            pulse.active = True
            pulse.pattern = str(data.get("pattern", "single"))
            pulse.frequency = frequency
            pulse.flash_duration = flash_duration
            pulse.pulse_count = pulse_count
            pulse.started_at = utcnow()
            db.session.flush()
            scheduled = utcnow() + timedelta(milliseconds=300)
            db.session.commit()
            emit("pulse_started", {
                "scheduled_at": utc_isoformat(scheduled), "pattern": pulse.pattern,
                "frequency": pulse.frequency, "flash_duration": pulse.flash_duration,
                "pulse_count": pulse.pulse_count
            }, to=f"pulse-{session_id}")
            for seq in range(pulse.pulse_count):
                ev = PulseEvent(pulse_session_id=pulse.id, sequence=seq,
                                scheduled_at=scheduled + timedelta(seconds=seq / pulse.frequency))
                db.session.add(ev)
            db.session.commit()
        elif action == "stop":
            pulse.active = False
            pulse.ended_at = utcnow()
            db.session.commit()
            emit("pulse_stopped", {"message": "Pulse synchronization stopped"}, to=f"pulse-{session_id}")

    app.socketio = socketio
    app.csrf = csrf

    with app.app_context():
        db.create_all()
        ensure_class_year_level_column()
        ensure_enrollment_status_column()
        ensure_session_pulse_column()
    return app


app = create_app()

if __name__ == "__main__":
    ssl_context = (
        (app.config["TLS_CERT_FILE"], app.config["TLS_KEY_FILE"])
        if app.config["TLS_CERT_FILE"] else None
    )
    app.socketio.run(app, host="0.0.0.0", port=5000, debug=True, ssl_context=ssl_context)
