# PUPScan

A role-based university attendance system built with Flask, SQLite, Flask-SocketIO, and a responsive vanilla JavaScript frontend.

## Run locally

```powershell
cd C:\path\to\PUPScan
py -m venv .venv
.venv\Scripts\Activate.ps1
py -m pip install -r requirements.txt
py init_db.py
py app.py
```

Open `http://localhost:5000`.

Students and instructors can create accounts from the sign-in page. Administrator
accounts cannot self-register and must be created by an existing administrator.
Choose **Create an account** on the sign-in screen; student registration requires a
student ID.

## Demo accounts

These demo accounts are for local testing only:

- Administrator: `admin` / `Admin123!`
- Instructor: `instructor` / `Instructor123!`
- Student: `student` / `Student123!` (student ID `2024-00124`)

Remove or replace demo accounts before production use.

See [CHANGES.txt](./CHANGES.txt) for a summary of the project changes.

## Test workflow

1. Sign in as the instructor and create a subject class with its course code, section, and schedule.
2. Sign in as the student and open My Classes to enroll in that class.
3. Sign back in as the instructor, create a draft attendance session for the class, review it, and start it.
4. Sign in as the student in another browser/session and scan the generated QR code.
5. Verify duplicate scans are rejected and inactive tokens expire or stop working.
6. Use Light Pulse Synchronization only as a screen-illumination aid; it does not mark attendance.
7. End the session. Administrators can review classes, sessions, and attendance from Monitoring.

Camera scanning requires a camera-capable browser and camera permission. Use `http://127.0.0.1:5000` on the same computer, or HTTPS when accessing the app from another device; browsers block camera access on ordinary HTTP LAN addresses.

Run a basic application smoke test with:

```powershell
py -m compileall -q .
```
