# PUPScan: setup notes

The authoritative documentation for this project is the Google Doc, not this
file. This file only carries the one setup step that is not in the app itself.

## Making an account an administrator

Administrator is a role on an account, not a separate login page: sign in
normally and the administrator pages appear. Self-signup cannot create one, so
promote an existing account from a shell where the environment is already
loaded:

    python make_admin.py <username>             # show what would change
    python make_admin.py <username> --confirm   # apply it

It never creates an account, and it never prints a password, a token or the
connection string: only the database host. Running it twice is harmless.
