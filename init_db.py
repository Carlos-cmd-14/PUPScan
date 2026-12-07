from app import create_app
from models import db, User, Class, Enrollment


def init_demo():
    app = create_app()
    with app.app_context():
        db.create_all()
        if not User.query.filter_by(username="admin").first():
            admin = User(
                username="admin",
                role="Administrator",
                name="Campus Administrator",
                email="admin@pup.edu.ph",
            )
            admin.set_password("Admin123!")
            db.session.add(admin)

            instructor = User(
                username="instructor",
                role="Instructor",
                name="Professor Miggy",
                email="instructor@pup.edu.ph",
            )
            instructor.set_password("Instructor123!")
            db.session.add(instructor)
            db.session.flush()

            student = User(
                username="student",
                role="Student",
                name="Demo Student",
                email="student@pup.edu.ph",
                student_id="2024-00124",
            )
            student.set_password("Student123!")
            db.session.add(student)
            db.session.flush()

            cls = Class(
                code="IT 203",
                name="Web Development",
                section="BSIT 3-1",
                year_level="3rd Year",
                room="Room 204",
                schedule="Mon & Wed · 10:00 AM",
                instructor_id=instructor.id,
            )
            db.session.add(cls)
            db.session.flush()
            db.session.add(Enrollment(user_id=student.id, class_id=cls.id))
            db.session.commit()
            print("Demo accounts and clearly-labeled demo records created.")
        print("Database is ready.")


if __name__ == "__main__":
    init_demo()
