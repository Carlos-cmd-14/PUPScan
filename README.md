# PUPScan

PUPScan is a local attendance prototype. It runs on a Windows computer and can
be opened in a browser on that computer or on a phone connected to the same
Wi-Fi network.

## Deploy to Render (recommended for light-pulse sync)

Render runs the Flask-SocketIO server as a long-lived service. The included
`render.yaml` selects Singapore, uses one threaded Gunicorn worker for
Socket.IO, and generates a session secret. Use a managed PostgreSQL database
because the service's local filesystem is temporary.

1. Create a PostgreSQL database with a provider such as Neon. Choose the
   Singapore region (`aws-ap-southeast-1`) and copy its pooled connection
   string. Keep this value private.
2. Push this repository to GitHub, then create a **Blueprint** in Render from
   that repository. Render reads `render.yaml` and prompts for `DATABASE_URL`;
   provide the database connection string. The Blueprint generates
   `PUPSCAN_SECRET_KEY` and enables secure cookies.
3. Deploy the Blueprint. The app creates its tables when it starts; do not run
   `init_db.py` against the public database because it creates demo accounts
   with published default passwords.
4. Create an Instructor account, create a class, and create Student accounts.
   Test sign-in, QR attendance, live pulse synchronization, and refreshes on
   phones using the HTTPS Render URL. Confirm records and profile uploads
   remain after refresh.

The free Render service can sleep after 15 minutes without inbound traffic;
waking it takes about a minute. Open the site and warm it before the survey.
Free services are intended for prototypes, not production data. The rate
limiter also uses in-memory storage, so this is not a production-hardened
service.

## Vercel alternative (QR workflow only)

The Flask app can also run on Vercel with a managed PostgreSQL database in
Singapore (`aws-ap-southeast-1`); its function is pinned to Singapore (`sin1`)
in `vercel.json`. Set `DATABASE_URL` and `PUPSCAN_SECRET_KEY` in Vercel before
deploying. The QR attendance workflow and API live monitor work there, but
light-pulse synchronization uses Flask-SocketIO and is not supported by this
serverless setup.

This prototype handles names, account details, attendance records, and
location-derived checks. Before collecting research data, explain what is
collected to participants, obtain the required consent/approvals, restrict
access to the database, and avoid using real student data unless your study
has authorization.

The app's **Data Policy** and **Terms and Conditions** are available from the
sign-in and account pages. Agreement is required during public sign-up; users
whose accounts were created earlier or by an administrator must accept once
before first use. The agreement is recorded with its policy version and time,
but it does not replace separate research consent or ethics approval. Student
records are intended to be retained while the student is enrolled; the
prototype does not automatically delete records when enrollment ends.
Fields marked with an asterisk are required. Class room, schedule, and student
feedback comments are optional; administrators must assign an instructor when
creating a class.

The profile page lets users change their username and password and upload a
profile picture. Students can also upload a PDF, JPEG, or PNG certificate of
registration (up to 5 MB). Uploaded files are stored in the database so they
persist across Render restarts. A student is marked **Verified** when a COR
file is present; this is only an upload-based prototype indicator, not an
administrator review. Administrators can download student COR uploads from
the student list. Version 1.1 of the Data Policy adds these uploads, so
existing users will be asked to accept the updated policy once after deploy.

## Run PUPScan

1. Install Python 3.11 or newer. Make sure the Python Launcher is installed.
2. Open PowerShell in the copied `PUPScan` folder. In File Explorer, you can
   open the folder, right-click an empty area, then choose **Open in Terminal**.
3. Create a Python environment and install the app's packages:

   ```powershell
   py -m venv .venv
   .\.venv\Scripts\python.exe -m pip install -r requirements.txt
   ```

4. Prepare the database:

   ```powershell
   .\.venv\Scripts\python.exe init_db.py
   ```

   This does not erase existing data. If the database is new and has no admin
   account, it creates the demo accounts and a sample class.
5. Start PUPScan:

   ```powershell
   .\.venv\Scripts\python.exe app.py
   ```

6. On the computer running PUPScan, open `http://127.0.0.1:5000`.
7. Leave the PowerShell window open while using the app. Press `Ctrl+C` there
   when you want to stop PUPScan.

The default database location is `instance\pupscan.db`. Copy this file to keep
the same accounts and records on the new computer. Without it, `init_db.py`
creates a fresh demo database.

## Demo accounts

These accounts are for local testing only:

| Role | Username | Password | Extra information |
| --- | --- | --- | --- |
| Administrator | `admin` | `Admin123!` | |
| Instructor | `instructor` | `Instructor123!` | Display name: Professor Miggy |
| Student | `student` | `Student123!` | Student ID: `2024-00124` |

Change these passwords and replace the demo data before any real use. Admin
accounts cannot be created from the sign-up page. Students and instructors can
select **Create an account** on the sign-in page.

## Open PUPScan on a phone

Camera and location access require HTTPS when opening PUPScan from another
device. This setup is for local testing on the same Wi-Fi network. Do not
publish or port-forward this development server to the public internet.

Generate a new certificate on the computer that will run PUPScan:

1. Install [mkcert](https://github.com/FiloSottile/mkcert) from PowerShell:

   ```powershell
   winget install --id FiloSottile.mkcert --source winget
   ```

2. Close and reopen PowerShell. Open PowerShell as Administrator, run this
   command to install the local certificate authority, then close that window:

   ```powershell
   mkcert -install
   ```

3. Open a regular PowerShell window in the copied `PUPScan` folder. Find the
   new computer's Wi-Fi IPv4 address by running:

   ```powershell
   ipconfig
   ```

   Use the IPv4 address under the active Wi-Fi adapter. In the commands below,
   replace `192.168.1.25` with that address.
4. Create a certificate for that address:

   ```powershell
   mkcert -cert-file "$env:USERPROFILE\pupscan-cert.pem" -key-file "$env:USERPROFILE\pupscan-key.pem" 192.168.1.25 localhost 127.0.0.1
   ```

5. In the same PowerShell window, set the certificate paths and start PUPScan:

   ```powershell
   $env:PUPSCAN_TLS_CERT = "$env:USERPROFILE\pupscan-cert.pem"
   $env:PUPSCAN_TLS_KEY = "$env:USERPROFILE\pupscan-key.pem"
   .\.venv\Scripts\python.exe app.py
   ```

6. Allow Python through Windows Firewall on private networks if Windows asks.
   Connect the phone to the same Wi-Fi and open
   `https://192.168.1.25:5000`, using the actual IPv4 address.
7. To avoid a browser certificate warning, install the public `rootCA.pem` on
   the phone. Run `mkcert -CAROOT` on the new computer to find the folder
   containing it. On Android, install it as a CA certificate in the phone's
   security settings. Settings names vary by Android version.

Never copy or share `rootCA-key.pem`. The certificate is specific to the new
computer's IP address. If that address changes, create a new certificate and
install that computer's public root certificate on the phone. QR scanning and
light-pulse synchronization also need internet access to download their
libraries when those features are used.

## Test workflow

1. Sign in as Professor Miggy and create a class.
2. Sign in as the student and enroll in that class.
3. Sign back in as the instructor. Create and start an attendance session.
   The session starts when the instructor chooses **Review & start** and stays
   active until the instructor ends it. Attendance records show their recorded
   times; there is no scheduled start time or automatic duration.
4. Open **Scan Attendance** on the student's phone and scan the session QR code.
5. Review any attendance marked **Pending review** from the instructor's live
   session monitor. Instructors can allow pending records individually or
   select multiple records and allow them together. Duplicate scans are rejected.
6. End the attendance session when finished.

The Reports section can export attendance by subject and session date, with an
optional overview note included in the CSV.

## Location, time, and activity logs

- At each scan, PUPScan requests the student's location and checks it against
  the campus geofence. The default center is `14.699749, 121.0821838`, with a
  100-meter radius. Set `PUPSCAN_CAMPUS_LATITUDE`,
  `PUPSCAN_CAMPUS_LONGITUDE`, and `PUPSCAN_GEOFENCE_RADIUS_METERS` before
  starting the app to change it.
- Only the calculated distance, reported accuracy, and check result are stored.
  Raw coordinates are not retained. If location is unavailable, outside the
  fence, or too imprecise, the attendance is marked **Pending review**.
- Attendance and activity timestamps are stored as UTC and displayed in the
  browser's local time zone. Keep the computer and phone clocks and time zones
  correct.
- The **Activity Log** is available to all roles. Administrators see all events,
  instructors see activity for their assigned classes, and students see their
  own activity and events involving their attendance.

Geolocation is a helpful validation signal, not tamper-proof proof of physical
presence. Keep an instructor review process for exceptions and disputes.

## Light-pulse synchronization

Light sync flashes the student's screen during an active session. The student
must be signed in and have **Scan Attendance** open. It does not record
attendance or replace the QR scan. Flashes are limited to 2 Hz and 400 ms.
Avoid using this feature if sensitive to flashing lights.

## Tests

Run the automated tests from the project folder:

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```
