from functools import wraps
import base64
from datetime import datetime, timezone
import io
import re
from flask import Blueprint, current_app, jsonify, request
from flask_login import login_user, logout_user, login_required, current_user
import qrcode
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
from extensions import SHELL_LIMIT, forwarded_client_address, limits_off, limiter
from models import (apply_name_split, compose_name, display_name, set_name_parts,
                    split_full_name, db, User, AuditLog, LegalConsent, RecoveryCode)
import totp

auth_bp = Blueprint("auth", __name__)
LEGAL_POLICY_VERSION = "1.1"
EMAIL_PATTERN = re.compile(
    r"^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@"
    r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)+$"
)


def has_legal_consent(user):
    return LegalConsent.query.filter_by(
        user_id=user.id,
        policy_version=LEGAL_POLICY_VERSION,
    ).first() is not None


# Two-factor sign-in is two requests: the password is checked, then the code.
# The gap between them carries a short-lived signed ticket instead of a session,
# so a half-finished sign-in can never act as a signed-in user.
TWO_FACTOR_TICKET_MAX_AGE = 600


def _ticket_serializer():
    return URLSafeTimedSerializer(current_app.config["SECRET_KEY"], salt="pupscan-2fa")


def issue_two_factor_ticket(user_id, purpose):
    return _ticket_serializer().dumps({"uid": user_id, "purpose": purpose})


def read_two_factor_ticket(ticket, purpose):
    try:
        data = _ticket_serializer().loads(str(ticket or ""), max_age=TWO_FACTOR_TICKET_MAX_AGE)
    except (BadSignature, SignatureExpired):
        return None
    if not isinstance(data, dict) or data.get("purpose") != purpose:
        return None
    user = db.session.get(User, data.get("uid"))
    if not user or not user.active or user.role != "Administrator":
        return None
    return user


def _two_factor_key():
    return str(current_app.config["SECRET_KEY"]).encode()


def _user_payload(user):
    return {"id": user.id, "name": display_name(user), "role": user.role,
            "student_id": user.student_id}


def complete_login(user, action, details):
    login_user(user, remember=False)
    db.session.add(AuditLog(actor_id=user.id, action=action, details=details))
    db.session.commit()
    return jsonify(user=_user_payload(user), policy_accepted=has_legal_consent(user))


def _qr_data_uri(text):
    image = qrcode.make(text)
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return "data:image/png;base64," + base64.b64encode(buffer.getvalue()).decode()


def is_valid_email(email):
    return bool(email and len(email) <= 120 and EMAIL_PATTERN.fullmatch(email))


def roles_required(*roles):
    def decorator(fn):
        @wraps(fn)
        @login_required
        def wrapper(*args, **kwargs):
            if current_user.role not in roles:
                return jsonify(error="Forbidden"), 403
            return fn(*args, **kwargs)
        return wrapper
    return decorator


def login_rate_key():
    """Per address and per identifier.

    One account cannot be guessed at speed, and a shared campus network is not
    punished for somebody else's typos.
    """
    payload = request.get_json(silent=True) or {}
    identifier = str(payload.get("username", "")).strip().lower()[:80]
    return f"login|{forwarded_client_address()}|{identifier}"


@auth_bp.post("/api/login")
@limiter.limit("10 per minute", key_func=login_rate_key, exempt_when=limits_off)
def login():
    data = request.get_json(silent=True) or {}
    identifier = str(data.get("username", "")).strip()
    password = str(data.get("password", ""))
    if not identifier or not password:
        return jsonify(error="Username/student ID and password are required"), 400
    user = User.query.filter(
        (User.username == identifier) | (User.student_id == identifier)
    ).first()
    if not user or not user.active or not user.check_password(password):
        db.session.add(AuditLog(action="login_failed", details=f"Identifier: {identifier[:80]}"))
        db.session.commit()
        return jsonify(error="Invalid credentials"), 401
    # An Administrator does not get a session on a password alone. The password
    # is checked, then the second step is either the code or, the first time,
    # enrolment. Nothing is signed in until that step succeeds.
    if user.role == "Administrator" and current_app.config.get("TWO_FACTOR_ENABLED"):
        purpose = "verify" if user.totp_confirmed_at else "enrol"
        db.session.add(AuditLog(actor_id=user.id, action="login_two_factor_required", details=purpose))
        db.session.commit()
        return jsonify(
            two_factor=purpose,
            ticket=issue_two_factor_ticket(user.id, purpose),
            name=display_name(user),
        )
    return complete_login(user, "login", "Successful login")


@auth_bp.post("/api/login/totp/setup")
@limiter.limit("10 per minute")
def login_totp_setup():
    """Start enrolment: hand back a fresh secret, its URI and a QR image."""
    data = request.get_json(silent=True) or {}
    user = read_two_factor_ticket(data.get("ticket"), "enrol")
    if not user:
        return jsonify(error="This sign-in has expired. Enter your password again."), 401
    secret = totp.new_secret()
    user.totp_secret = totp.encrypt_secret(secret, _two_factor_key())
    user.totp_confirmed_at = None
    user.totp_last_step = None
    db.session.commit()
    uri = totp.provisioning_uri(secret, user.username or display_name(user))
    return jsonify(secret=secret, uri=uri, qr=_qr_data_uri(uri))


@auth_bp.post("/api/login/totp/confirm")
@limiter.limit("10 per minute")
def login_totp_confirm():
    """Prove the authenticator works, then arm the account and sign in."""
    data = request.get_json(silent=True) or {}
    user = read_two_factor_ticket(data.get("ticket"), "enrol")
    if not user or not user.totp_secret:
        return jsonify(error="This sign-in has expired. Enter your password again."), 401
    try:
        secret = totp.decrypt_secret(user.totp_secret, _two_factor_key())
    except ValueError:
        return jsonify(error="Enrolment could not be completed. Start again."), 409
    step = totp.verify_code(secret, data.get("code"))
    if step is None:
        db.session.add(AuditLog(actor_id=user.id, action="two_factor_enrol_failed",
                                details="Code did not match during enrolment"))
        db.session.commit()
        return jsonify(error="That code is not valid. Wait for the next one and try again."), 401
    user.totp_confirmed_at = datetime.now(timezone.utc)
    user.totp_last_step = step
    # Fresh recovery codes every time enrolment completes: the old set is dead.
    RecoveryCode.query.filter_by(user_id=user.id).delete()
    codes = totp.new_recovery_codes()
    for code in codes:
        db.session.add(RecoveryCode(user_id=user.id, code_hash=totp.hash_recovery_code(code)))
    db.session.add(AuditLog(actor_id=user.id, action="two_factor_enrolled",
                            details="Two-factor armed for this Administrator"))
    db.session.commit()
    response = complete_login(user, "login_two_factor_enrolled", "Signed in with a new authenticator")
    payload = response.get_json()
    payload["recovery_codes"] = codes
    return jsonify(payload)


@auth_bp.post("/api/login/totp")
@limiter.limit("10 per minute")
def login_totp():
    data = request.get_json(silent=True) or {}
    user = read_two_factor_ticket(data.get("ticket"), "verify")
    if not user or not user.totp_confirmed_at or not user.totp_secret:
        return jsonify(error="This sign-in has expired. Enter your password again."), 401
    try:
        secret = totp.decrypt_secret(user.totp_secret, _two_factor_key())
    except ValueError:
        return jsonify(error="Two-factor could not be checked. Use a recovery code."), 409
    step = totp.verify_code(secret, data.get("code"), user.totp_last_step)
    if step is None:
        db.session.add(AuditLog(actor_id=user.id, action="two_factor_failed",
                                details="Code did not match, or was reused"))
        db.session.commit()
        return jsonify(error="That code is not valid. Check your authenticator app and try again."), 401
    # Recording the step is what makes a code single-use inside its window.
    user.totp_last_step = step
    db.session.commit()
    return complete_login(user, "login_two_factor", "Signed in with a code")


@auth_bp.post("/api/login/recovery")
@limiter.limit("5 per hour")
def login_recovery():
    data = request.get_json(silent=True) or {}
    user = read_two_factor_ticket(data.get("ticket"), "verify")
    if not user:
        return jsonify(error="This sign-in has expired. Enter your password again."), 401
    code_hash = totp.hash_recovery_code(data.get("code"))
    record = RecoveryCode.query.filter_by(
        user_id=user.id, code_hash=code_hash, used_at=None
    ).first()
    if not record:
        db.session.add(AuditLog(actor_id=user.id, action="recovery_code_failed",
                                details="Recovery code did not match an unused code"))
        db.session.commit()
        return jsonify(error="That recovery code is not valid, or it has already been used."), 401
    record.used_at = datetime.now(timezone.utc)
    db.session.add(AuditLog(actor_id=user.id, action="recovery_code_used",
                            details="Signed in with a one-time recovery code"))
    db.session.commit()
    return complete_login(user, "login_recovery_code", "Signed in with a recovery code")


@auth_bp.post("/api/signup")
def signup():
    if current_user.is_authenticated:
        return jsonify(error="Log out before creating another account"), 409

    data = request.get_json(silent=True) or {}
    if data.get("agree_to_policy") is not True:
        return jsonify(error="You must agree to the Data Policy and Terms and Conditions"), 400
    # A student's name is entered as its parts; only the middle name is
    # optional. A client that still sends one string is split rather than
    # refused.
    if any(key in data for key in ("first_name", "middle_name", "last_name")):
        first_name = " ".join(str(data.get("first_name", "")).split())
        middle_name = " ".join(str(data.get("middle_name", "")).split())
        last_name = " ".join(str(data.get("last_name", "")).split())
    else:
        surname, given, _ = split_full_name(str(data.get("name", "")).strip())
        words = given.split(" ")
        first_name = words[0] if words else ""
        middle_name = " ".join(words[1:]) if len(words) > 1 else ""
        last_name = surname
    name = compose_name(first_name, middle_name, last_name)
    username = str(data.get("username", "")).strip()
    email = str(data.get("email", "")).strip().lower()
    password = str(data.get("password", ""))
    # Signup always creates a Student. The role is never taken from the request:
    # an instructor account is made by an administrator, so a stranger holding
    # the link cannot grant themselves a class and a roster.
    role = "Student"
    student_id = str(data.get("student_id", "")).strip() or None

    if not first_name or not last_name:
        return jsonify(error="Enter your first and last name"), 400
    if any(len(part) > 80 for part in (first_name, middle_name, last_name)):
        return jsonify(error="Each part of your name must be 80 characters or fewer"), 400
    if len(name) > 120:
        return jsonify(error="That name is too long"), 400
    if len(username) < 3 or len(username) > 80:
        return jsonify(error="Username must be between 3 and 80 characters"), 400
    if len(password) < 8 or len(password) > 128:
        return jsonify(error="Password must be between 8 and 128 characters"), 400
    if role == "Student" and not student_id:
        return jsonify(error="Student ID is required for student accounts"), 400
    if student_id and len(student_id) > 30:
        return jsonify(error="Student ID must be 30 characters or fewer"), 400
    if not is_valid_email(email):
        return jsonify(error="Enter a valid email address, such as name@example.com"), 400

    if User.query.filter_by(username=username).first():
        return jsonify(error="That username is already registered"), 409
    if User.query.filter_by(email=email).first():
        return jsonify(error="That email is already registered"), 409
    if student_id and User.query.filter_by(student_id=student_id).first():
        return jsonify(error="That student ID is already registered"), 409

    user = User(
        username=username,
        role=role,
        name=name,
        email=email,
        student_id=student_id if role == "Student" else None,
    )
    user.set_password(password)
    set_name_parts(user, first_name, middle_name, last_name)
    db.session.add(user)
    db.session.flush()
    db.session.add(LegalConsent(
        user_id=user.id,
        policy_version=LEGAL_POLICY_VERSION,
    ))
    db.session.add(AuditLog(actor_id=user.id, action="account_self_registered", details=role))
    db.session.commit()
    login_user(user, remember=False)
    return jsonify(user={
        "id": user.id,
        "name": display_name(user),
        "role": user.role,
        "student_id": user.student_id,
    }, policy_accepted=True), 201


@auth_bp.post("/api/logout")
@login_required
def logout():
    db.session.add(AuditLog(actor_id=current_user.id, action="logout"))
    db.session.commit()
    logout_user()
    return jsonify(ok=True)


@auth_bp.get("/api/session")
@limiter.limit(SHELL_LIMIT)
def session_info():
    if not current_user.is_authenticated:
        return jsonify(authenticated=False), 200
    return jsonify(authenticated=True, user={
        "id": current_user.id, "name": display_name(current_user), "role": current_user.role,
        "student_id": current_user.student_id,
    }, policy_accepted=has_legal_consent(current_user))


@auth_bp.post("/api/legal-consent")
@login_required
def accept_legal_policy():
    if (request.get_json(silent=True) or {}).get("agree_to_policy") is not True:
        return jsonify(error="Agreement to the Data Policy and Terms and Conditions is required"), 400
    if not has_legal_consent(current_user):
        db.session.add(LegalConsent(
            user_id=current_user.id,
            policy_version=LEGAL_POLICY_VERSION,
        ))
        db.session.add(AuditLog(
            actor_id=current_user.id,
            action="legal_policy_accepted",
            details=f"Version {LEGAL_POLICY_VERSION}",
        ))
        db.session.commit()
    return jsonify(ok=True)
