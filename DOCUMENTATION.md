# PUPScan documentation

## Making an account an administrator

Administrator is a role on an account, not a separate login page: sign in
normally and the administrator pages appear. Self-signup cannot create one, so
promote an existing account from a shell where the environment is already
loaded, which is how it is done on the deployment:

    python make_admin.py <username>             # show what would change
    python make_admin.py <username> --confirm   # apply it

It never creates an account, and it never prints a password, a token or the
connection string: only the database host. Running it twice is harmless.
