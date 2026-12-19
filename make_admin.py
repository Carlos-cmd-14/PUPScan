"""Give an existing account the administrator role.

Run it from a shell where the environment is already loaded, so no credentials
are ever typed on a command line:

    python make_admin.py <username>             # show what would change
    python make_admin.py <username> --confirm   # apply it

It never creates an account and never prints a password, a token or the
connection string: only the database host. Running it twice is harmless.
"""
import argparse
import os
import sys
from urllib.parse import urlparse


def database_host(url):
    """The host only: a connection string carries the credentials."""
    try:
        host = urlparse(url).hostname
    except ValueError:
        host = None
    return host or "local database"


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Give an existing PUPScan account the administrator role.")
    parser.add_argument("username", help="the account to promote")
    parser.add_argument("--confirm", action="store_true",
                        help="write the change; without it nothing is modified")
    args = parser.parse_args(argv)

    database_url = os.environ.get("DATABASE_URL", "").strip()
    if not database_url:
        print("DATABASE_URL is not set. Load the environment first, then run this again.")
        return 2
    print(f"Database host: {database_host(database_url)}")

    # Imported here so the check above happens before anything touches the app.
    from app import create_app
    from models import db, User

    app = create_app()
    with app.app_context():
        user = User.query.filter_by(username=args.username).first()
        if user is None:
            print(f"No account with the username {args.username!r}. Nothing was changed.")
            print("Accounts are created by signing up in the app, not by this script.")
            return 1
        print(f"Username: {user.username}")
        print(f"Current role: {user.role}")
        if user.role == "Administrator":
            print("This account is already an administrator. Nothing to do.")
            return 0
        print("Role after the change: Administrator")
        if not args.confirm:
            print("Nothing was changed. Run again with --confirm to apply it.")
            return 0
        user.role = "Administrator"
        db.session.commit()
        print(f"Done. {user.username} is now {user.role}.")
        return 0


if __name__ == "__main__":
    sys.exit(main())
