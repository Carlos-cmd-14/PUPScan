"""Shared extension instances.

The limiter lives here rather than in the application module so the auth
blueprint can carry its own per-account limit without importing the app.
"""
from flask import current_app
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address


def limits_off():
    """The test client fires far more requests than a browser ever would."""
    return bool(current_app.testing)


limiter = Limiter(
    key_func=get_remote_address,
    default_limits=["200 per minute"],
    default_limits_exempt_when=limits_off,
)
