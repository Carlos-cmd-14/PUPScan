import csv
import io
import os
import secrets
import hashlib
from datetime import datetime, timezone, timedelta, date

from flask import Flask, render_template, jsonify, request, Response, send_from_directory
from flask_login import LoginManager, login_required, current_user
from flask_socketio import SocketIO, join_room, leave_room, emit
from flask_wtf.csrf import CSRFProtect, generate_csrf
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
import qrcode
import base64

from models import (
    db, User, Class, Enrollment, AttendanceSession, QRToken, AttendanceRecord,
    AttendanceCorrection, PulseSession, PulseEvent, Feedback, Notification, AuditLog
)
from auth import auth_bp, roles_required


def utcnow():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def create_app():
    app = Flask(__name__)
    app.config.update(
        SECRET_KEY=os.environ.get("PUPSCAN_SECRET_KEY", secrets.token_hex(32)),
        SQLALCHEMY_DATABASE_URI=os.environ.get("DATABASE_URL", "sqlite:///pupscan.db"),
        SQLALCHEMY_TRACK_MODIFICATIONS=False,
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=False,
        PERMANENT_SESSION_LIFETIME=timedelta(hours=8),
    )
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
        return send_from_directory(app.root_path, "image.png")

    @app.get("/api/dashboard")
    @login_required
    def dashboard():
        if current_user.role == "Administrator":
            return jsonify(
                students=User.query.filter_by(role="Student", active=True).count(),
                instructors=User.query.filter_by(role="Instructor", active=True).count(),
                classes=Class.query.count(),
                sessions=AttendanceSession.query.count(),
                activity=[{"action": x.action, "details": x.details or "", "time": x.created_at.isoformat()}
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
                          "schedule": c.schedule or "Schedule not set",
                          "students": Enrollment.query.filter_by(class_id=c.id, active=True).count()}
                         for c in classes],
                active_sessions=active,
                recent=[{"student": r.student.name, "status": r.status,
                         "class": r.session.class_.name, "time": r.recorded_at.isoformat()} for r in records]
            )
        enrolled = Enrollment.query.filter_by(user_id=current_user.id, active=True).all()
        records = AttendanceRecord.query.filter_by(student_id=current_user.id).all()
        total = len(records)
        present = sum(r.status == "Present" for r in records)
        late = sum(r.status == "Late" for r in records)
        absent = sum(r.status == "Absent" for r in records)
        return jsonify(
            percentage=round((present + late) / total * 100, 1) if total else 0,
            present=present, late=late, absent=absent,
            classes=[{"id": e.class_.id, "code": e.class_.code, "name": e.class_.name,
                      "section": e.class_.section, "schedule": e.class_.schedule or "Schedule not set",
                      "instructor": e.class_.instructor.name if e.class_.instructor else "Unassigned"}
                     for e in enrolled],
            records=[{"class": r.session.class_.name, "status": r.status, "time": r.recorded_at.isoformat()}
                     for r in sorted(records, key=lambda r: r.recorded_at, reverse=True)[:20]],
            notifications=[{"id": n.id, "title": n.title, "message": n.message, "read": n.read}
                           for n in Notification.query.filter_by(user_id=current_user.id)
                           .order_by(Notification.created_at.desc()).limit(20).all()]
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
                "recorded_at": r.recorded_at.isoformat()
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
        password = str(d.get("password", ""))
        if len(username) < 3 or len(password) < 8:
            return jsonify(error="Username is required and password must be at least 8 characters"), 400
        if User.query.filter((User.username == username) | (User.email == d.get("email"))).first():
            return jsonify(error="Username or email already exists"), 409
        u = User(username=username, role=role, name=str(d.get("name", "")).strip(),
                 email=str(d.get("email", "")).strip() or None,
                 student_id=str(d.get("student_id", "")).strip() or None)
        u.set_password(password)
        db.session.add(u)
        db.session.flush()
        db.session.add(AuditLog(actor_id=current_user.id, action="user_created",
                                details=f"{role}: {u.name}"))
        db.session.commit()
        return jsonify(id=u.id), 201

    @app.put("/api/users/<int:user_id>")
    @roles_required("Administrator")
    def update_user(user_id):
        u = db.session.get(User, user_id)
        if not u:
            return jsonify(error="User not found"), 404
        d = request.get_json(silent=True) or {}
        for field in ("name", "email", "student_id"):
            if field in d:
                setattr(u, field, str(d[field]).strip() or None)
        if "active" in d:
            u.active = bool(d["active"])
        if d.get("password"):
            if len(d["password"]) < 8:
                return jsonify(error="Password must be at least 8 characters"), 400
            u.set_password(d["password"])
        db.session.add(AuditLog(actor_id=current_user.id, action="user_updated", details=u.username))
        db.session.commit()
        return jsonify(ok=True)

    @app.delete("/api/users/<int:user_id>")
    @roles_required("Administrator")
    def delete_user(user_id):
        u = db.session.get(User, user_id)
        if not u:
            return jsonify(error="User not found"), 404
        u.active = False
        db.session.add(AuditLog(actor_id=current_user.id, action="user_deactivated", details=u.username))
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
            if not code or not name or not section:
                return jsonify(error="Course code, subject name, and section are required"), 400
            instructor_id = current_user.id if current_user.role == "Instructor" else d.get("instructor_id") or None
            if instructor_id:
                instructor = db.session.get(User, instructor_id)
                if not instructor or instructor.role != "Instructor" or not instructor.active:
                    return jsonify(error="Select an active instructor account"), 400
            c = Class(code=code, name=name, section=section,
                      room=str(d.get("room", "")).strip(), schedule=str(d.get("schedule", "")).strip(),
                      instructor_id=instructor_id)
            db.session.add(c)
            db.session.flush()
            db.session.add(AuditLog(actor_id=current_user.id, action="class_created", details=c.name))
            db.session.commit()
            return jsonify(id=c.id), 201
        if current_user.role == "Administrator":
            rows = Class.query.all()
        elif current_user.role == "Instructor":
            rows = Class.query.filter_by(instructor_id=current_user.id).all()
        else:
            rows = [e.class_ for e in Enrollment.query.filter_by(user_id=current_user.id, active=True).all()]
        return jsonify([{"id": c.id, "code": c.code, "name": c.name, "section": c.section,
                         "room": c.room, "schedule": c.schedule,
                         "instructor_id": c.instructor_id,
                         "instructor": c.instructor.name if c.instructor else None,
                         "students": Enrollment.query.filter_by(class_id=c.id, active=True).count()}
                        for c in rows])

    @app.get("/api/classes/catalog")
    @roles_required("Student")
    def class_catalog():
        enrollments = {
            e.class_id: e for e in Enrollment.query.filter_by(
                user_id=current_user.id
            ).all()
        }
        rows = Class.query.filter(
            Class.instructor_id.is_not(None)
        ).order_by(Class.name, Class.section).all()
        return jsonify([{
            "id": c.id, "code": c.code, "name": c.name, "section": c.section,
            "room": c.room, "schedule": c.schedule,
            "instructor": c.instructor.name if c.instructor else "Unassigned",
            "enrolled": bool(enrollments.get(c.id) and enrollments[c.id].active)
        } for c in rows])

    @app.post("/api/classes/<int:class_id>/join")
    @roles_required("Student")
    def join_class(class_id):
        c = db.session.get(Class, class_id)
        if not c or not c.instructor_id:
            return jsonify(error="This class is not currently open for enrollment"), 404
        enrollment = Enrollment.query.filter_by(class_id=c.id, user_id=current_user.id).first()
        if enrollment and enrollment.active:
            return jsonify(error="You are already enrolled in this class"), 409
        if enrollment:
            enrollment.active = True
        else:
            db.session.add(Enrollment(class_id=c.id, user_id=current_user.id))
        db.session.add(AuditLog(actor_id=current_user.id, action="student_enrolled",
                                details=f"{current_user.username} joined {c.code} {c.section}"))
        db.session.commit()
        return jsonify(ok=True)

    @app.put("/api/classes/<int:class_id>")
    @roles_required("Administrator", "Instructor")
    def update_class(class_id):
        c = db.session.get(Class, class_id)
        if not c:
            return jsonify(error="Class not found"), 404
        if current_user.role == "Instructor" and c.instructor_id != current_user.id:
            return jsonify(error="You can only edit classes assigned to you"), 403
        d = request.get_json(silent=True) or {}
        fields = ("code", "name", "section", "room", "schedule")
        if current_user.role == "Administrator":
            fields += ("instructor_id",)
        for field in fields:
            if field in d:
                setattr(c, field, d[field] or None)
        if current_user.role == "Instructor":
            c.instructor_id = current_user.id
        db.session.commit()
        return jsonify(ok=True)

    @app.post("/api/classes/<int:class_id>/enroll")
    @roles_required("Administrator")
    def enroll_student(class_id):
        d = request.get_json(silent=True) or {}
        c = db.session.get(Class, class_id)
        u = db.session.get(User, d.get("student_id"))
        if not c or not u or u.role != "Student":
            return jsonify(error="Valid class and student are required"), 400
        existing = Enrollment.query.filter_by(class_id=class_id, user_id=u.id).first()
        if existing:
            existing.active = True
        else:
            db.session.add(Enrollment(class_id=class_id, user_id=u.id))
        db.session.commit()
        return jsonify(ok=True)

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
            db.session.add(AuditLog(actor_id=current_user.id, action="session_created",
                                    details=f"Session {s.id}: {s.title}"))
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
        records = [{"id": r.id, "student": r.student.name, "student_id": r.student.student_id,
                    "status": r.status, "recorded_at": r.recorded_at.isoformat()} for r in s.records]
        return {"id": s.id, "title": s.title, "class_id": s.class_id, "class": s.class_.name,
                "section": s.class_.section, "status": s.status, "session_date": s.session_date.isoformat(),
                "start_time": s.start_time.isoformat(), "end_time": s.end_time.isoformat() if s.end_time else None,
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
        db.session.add(AuditLog(actor_id=current_user.id, action="session_started", details=f"Session {s.id}"))
        db.session.commit()
        img = qrcode.make(request.url_root.rstrip("/") + "/scan.html?token=" + raw)
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        data_uri = "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()
        return jsonify(token=raw, qr=data_uri, expires_at=s.end_time.isoformat())

    @app.post("/api/sessions/<int:session_id>/end")
    @roles_required("Instructor")
    def end_session(session_id):
        s = db.session.get(AttendanceSession, session_id)
        if not s or s.instructor_id != current_user.id:
            return jsonify(error="Forbidden"), 403
        s.status = "ended"
        s.end_time = utcnow()
        QRToken.query.filter_by(session_id=s.id, active=True).update({"active": False})
        db.session.add(AuditLog(actor_id=current_user.id, action="session_ended", details=f"Session {s.id}"))
        db.session.commit()
        return jsonify(ok=True)

    @app.post("/api/attendance/scan")
    @roles_required("Student")
    def scan_attendance():
        d = request.get_json(silent=True) or {}
        raw = str(d.get("token", "")).strip()
        if not raw:
            return jsonify(error="QR token is required"), 400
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
        status = "Late" if elapsed >= s.late_threshold_minutes else "Present"
        record = AttendanceRecord(session_id=s.id, student_id=current_user.id, status=status)
        db.session.add(record)
        db.session.add(AuditLog(actor_id=current_user.id, action="attendance_recorded",
                                details=f"Session {s.id}: {status}"))
        db.session.commit()
        return jsonify(ok=True, status=status)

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
        db.session.add(AuditLog(actor_id=current_user.id, action="attendance_corrected",
                                details=f"Record {r.id}: {old} to {new_status}"))
        db.session.commit()
        return jsonify(ok=True)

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
                             r.session.class_.section, r.status, r.recorded_at.isoformat()])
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
            pulse.active = True
            pulse.pattern = str(data.get("pattern", "single"))
            pulse.frequency = float(data.get("frequency", 1))
            pulse.flash_duration = int(data.get("flash_duration", 200))
            pulse.pulse_count = int(data.get("pulse_count", 3))
            pulse.started_at = utcnow()
            db.session.flush()
            scheduled = utcnow() + timedelta(milliseconds=300)
            db.session.commit()
            emit("pulse_started", {
                "scheduled_at": scheduled.isoformat(), "pattern": pulse.pattern,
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
    return app


app = create_app()

if __name__ == "__main__":
    app.socketio.run(app, host="0.0.0.0", port=5000, debug=True)
