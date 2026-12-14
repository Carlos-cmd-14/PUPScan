import csv
import io
import os
import secrets
import hashlib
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
import qrcode
import base64

from models import (
    db, User, Class, Enrollment, AttendanceSession, QRToken, AttendanceRecord,
    AttendanceLocationCheck, AttendanceCorrection, PulseSession, PulseEvent, Feedback,
    Notification, AuditLog, AuditLogScope
)
from auth import auth_bp, is_valid_email, roles_required

YEAR_LEVELS = ("1st Year", "2nd Year", "3rd Year", "4th Year", "5th Year", "Other")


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
        TLS_CERT_FILE=tls_cert or None,
        TLS_KEY_FILE=tls_key or None,
        PERMANENT_SESSION_LIFETIME=timedelta(hours=8),
        CAMPUS_LATITUDE=float(os.environ.get("PUPSCAN_CAMPUS_LATITUDE", "14.699749")),
        CAMPUS_LONGITUDE=float(os.environ.get("PUPSCAN_CAMPUS_LONGITUDE", "121.0821838")),
        GEOFENCE_RADIUS_METERS=float(os.environ.get("PUPSCAN_GEOFENCE_RADIUS_METERS", "100")),
    )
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

    @app.get("/")
    def index():
        return render_template("index.html")

    @app.get("/api/csrf")
    def csrf_token():
        return jsonify(token=generate_csrf())

    @app.get("/image.png")
    def logo():
        return send_from_directory(os.path.join(app.root_path, "public"), "image.png")

    @app.get("/api/dashboard")
    @login_required
    def dashboard():
        if current_user.role == "Administrator":
            return jsonify(
                students=User.query.filter_by(role="Student", active=True).count(),
                instructors=User.query.filter_by(role="Instructor", active=True).count(),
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
        return jsonify(
            percentage=round((present + late) / total * 100, 1) if total else 0,
            present=present, late=late, absent=absent,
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
        return jsonify([{"id": u.id, "name": u.name, "username": u.username, "email": u.email,
                         "role": u.role, "student_id": u.student_id, "active": u.active} for u in users])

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
        if len(username) < 3 or len(password) < 8:
            return jsonify(error="Username is required and password must be at least 8 characters"), 400
        if not is_valid_email(email):
            return jsonify(error="Enter a valid email address, such as name@example.com"), 400
        if User.query.filter((User.username == username) | (User.email == email)).first():
            return jsonify(error="Username or email already exists"), 409
        u = User(username=username, role=role, name=str(d.get("name", "")).strip(),
                 email=email,
                 student_id=str(d.get("student_id", "")).strip() or None)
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
            instructor_id = current_user.id if current_user.role == "Instructor" else d.get("instructor_id") or None
            if instructor_id:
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
        if current_user.role == "Administrator":
            fields += ("instructor_id",)
        for field in fields:
            if field in d:
                setattr(c, field, d[field] or None)
        if current_user.role == "Instructor":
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
                st = datetime.fromisoformat(d["start_time"])
            except (KeyError, ValueError):
                return jsonify(error="Valid date and start time are required"), 400
            s = AttendanceSession(class_id=c.id, instructor_id=current_user.id,
                                  title=d["title"].strip(), session_date=sd, start_time=st,
                                  duration_minutes=int(d.get("duration_minutes", 60)),
                                  late_threshold_minutes=int(d.get("late_threshold_minutes", 15)),
                                  status="draft")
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
        } for r in s.records]
        return {"id": s.id, "title": s.title, "class_id": s.class_id, "class": s.class_.name,
                "section": s.class_.section, "status": s.status, "session_date": s.session_date.isoformat(),
                "start_time": s.start_time.isoformat() if s.status == "draft" else utc_isoformat(s.start_time),
                "end_time": utc_isoformat(s.end_time) if s.end_time else None,
                "duration_minutes": s.duration_minutes, "late_threshold_minutes": s.late_threshold_minutes,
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
        for field in ("title", "duration_minutes", "late_threshold_minutes"):
            if field in d:
                setattr(s, field, d[field])
        if d.get("session_date"):
            s.session_date = date.fromisoformat(d["session_date"])
        if d.get("start_time"):
            s.start_time = datetime.fromisoformat(d["start_time"])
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
        s.end_time = s.start_time + timedelta(minutes=s.duration_minutes)
        raw = secrets.token_urlsafe(24)
        token_hash = hashlib.sha256(raw.encode()).hexdigest()
        QRToken.query.filter_by(session_id=s.id, active=True).update({"active": False})
        qr = QRToken(session_id=s.id, token_hash=token_hash,
                     expires_at=s.end_time, active=True)
        db.session.add(qr)
        record_audit(current_user.id, "session_started", f"Session {s.id}",
                     class_id=s.class_id, session_id=s.id)
        db.session.commit()
        img = qrcode.make(request.url_root.rstrip("/") + "/scan.html?token=" + raw)
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        data_uri = "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()
        return jsonify(token=raw, qr=data_uri, expires_at=utc_isoformat(s.end_time))

    @app.post("/api/sessions/<int:session_id>/end")
    @roles_required("Instructor")
    def end_session(session_id):
        s = db.session.get(AttendanceSession, session_id)
        if not s or s.instructor_id != current_user.id:
            return jsonify(error="Forbidden"), 403
        s.status = "ended"
        s.end_time = utcnow()
        QRToken.query.filter_by(session_id=s.id, active=True).update({"active": False})
        record_audit(current_user.id, "session_ended", f"Session {s.id}",
                     class_id=s.class_id, session_id=s.id)
        db.session.commit()
        return jsonify(ok=True)

    @app.post("/api/attendance/scan")
    @roles_required("Student")
    def scan_attendance():
        d = request.get_json(silent=True) or {}
        raw = str(d.get("token", "")).strip()
        if not raw:
            return jsonify(error="QR token is required"), 400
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
        token_hash = hashlib.sha256(raw.encode()).hexdigest()
        qr = QRToken.query.filter_by(token_hash=token_hash, active=True).first()
        if not qr:
            return jsonify(error="This QR code is invalid or has been ended"), 410
        s = qr.session
        now = utcnow()
        if s.status != "active" or qr.expires_at <= now or s.end_time <= now:
            qr.active = False
            db.session.commit()
            return jsonify(error="This attendance session is inactive or expired"), 410
        enrollment = Enrollment.query.filter_by(class_id=s.class_id, user_id=current_user.id, active=True).first()
        if not enrollment:
            return jsonify(error="You are not enrolled in this class"), 403
        existing = AttendanceRecord.query.filter_by(session_id=s.id, student_id=current_user.id).first()
        if existing:
            return jsonify(error="Attendance has already been recorded for this session",
                           status=existing.status), 409
        elapsed = max(0, int((now - s.start_time).total_seconds() // 60))
        if location_result == "verified":
            status = "Late" if elapsed >= s.late_threshold_minutes else "Present"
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
        record_audit(current_user.id, "attendance_recorded",
                     f"Session {s.id}: {status} ({location_result})",
                     class_id=s.class_id, session_id=s.id, subject_user_id=current_user.id)
        db.session.commit()
        return jsonify(ok=True, status=status, location_result=location_result,
                       distance_meters=round(distance, 1) if distance is not None else None)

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

        old_status = record.status
        if decision == "allow":
            elapsed = max(0, int((record.recorded_at - record.session.start_time).total_seconds() // 60))
            record.status = "Late" if elapsed >= record.session.late_threshold_minutes else "Present"
        else:
            record.status = "Absent"
        check = record.location_check
        check.instructor_decision = decision
        check.reviewed_by = current_user.id
        check.reviewed_at = utcnow()
        db.session.add(AttendanceCorrection(
            record_id=record.id, actor_id=current_user.id,
            old_status=old_status, new_status=record.status,
            details=f"Location review: {decision}",
        ))
        record_audit(current_user.id, "attendance_location_reviewed",
                     f"Record {record.id}: {decision} as {record.status}",
                     class_id=record.session.class_id, session_id=record.session_id,
                     subject_user_id=record.student_id)
        db.session.commit()
        return jsonify(ok=True, status=record.status)

    @app.get("/api/reports/csv")
    @login_required
    def report_csv():
        if current_user.role == "Instructor":
            rows = AttendanceRecord.query.join(AttendanceSession).filter(
                AttendanceSession.instructor_id == current_user.id).all()
        elif current_user.role == "Administrator":
            rows = AttendanceRecord.query.all()
        else:
            rows = AttendanceRecord.query.filter_by(student_id=current_user.id).all()
        out = io.StringIO()
        writer = csv.writer(out)
        writer.writerow(["Student", "Student ID", "Class", "Section", "Status", "Recorded At"])
        for r in rows:
            writer.writerow([r.student.name, r.student.student_id or "", r.session.class_.name,
                             r.session.class_.section, r.status, utc_isoformat(r.recorded_at)])
        return Response(out.getvalue(), mimetype="text/csv",
                        headers={"Content-Disposition": "attachment; filename=pupscan-attendance.csv"})

    @app.post("/api/feedback")
    @roles_required("Student")
    def submit_feedback():
        d = request.get_json(silent=True) or {}
        c = db.session.get(Class, d.get("class_id"))
        rating = int(d.get("rating", 0))
        if not c or not Enrollment.query.filter_by(class_id=c.id, user_id=current_user.id, active=True).first():
            return jsonify(error="You are not enrolled in this class"), 403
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
    return app


app = create_app()

if __name__ == "__main__":
    ssl_context = (
        (app.config["TLS_CERT_FILE"], app.config["TLS_KEY_FILE"])
        if app.config["TLS_CERT_FILE"] else None
    )
    app.socketio.run(app, host="0.0.0.0", port=5000, debug=True, ssl_context=ssl_context)
