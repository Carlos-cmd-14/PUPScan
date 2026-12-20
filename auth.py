from functools import wraps
import re
from flask import Blueprint, jsonify, request
from flask_login import login_user, logout_user, login_required, current_user
from extensions import SHELL_LIMIT, forwarded_client_address, limits_off, limiter
from models import apply_name_split, db, User, AuditLog, LegalConsent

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
    login_user(user, remember=False)
    db.session.add(AuditLog(actor_id=user.id, action="login", details="Successful login"))
    db.session.commit()
    return jsonify(
        user={"id": user.id, "name": user.name, "role": user.role, "student_id": user.student_id},
        policy_accepted=has_legal_consent(user),
    )


@auth_bp.post("/api/signup")
def signup():
    if current_user.is_authenticated:
        return jsonify(error="Log out before creating another account"), 409

    data = request.get_json(silent=True) or {}
    if data.get("agree_to_policy") is not True:
        return jsonify(error="You must agree to the Data Policy and Terms and Conditions"), 400
    name = str(data.get("name", "")).strip()
    username = str(data.get("username", "")).strip()
    email = str(data.get("email", "")).strip().lower()
    password = str(data.get("password", ""))
    # Signup always creates a Student. The role is never taken from the request:
    # an instructor account is made by an administrator, so a stranger holding
    # the link cannot grant themselves a class and a roster.
    role = "Student"
    student_id = str(data.get("student_id", "")).strip() or None

    if not name or len(name) > 120:
        return jsonify(error="Name is required and must be 120 characters or fewer"), 400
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
    apply_name_split(user)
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
        "name": user.name,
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
        "id": current_user.id, "name": current_user.name, "role": current_user.role,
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
