"""Shared extension instances.

The limiter lives here rather than in the application module so the auth
blueprint can carry its own per-account limit without importing the app.
"""
from flask import current_app, has_request_context, request
from flask_login import current_user
from flask_limiter import Limiter


# The app shell is what a class hits before anyone signs in: one page, four
# assets and two small API calls per student, all arriving from one campus NAT
# address. The general default is per address for anonymous traffic, so it has
# to be generous enough for a hundred students opening the app at once. Tight
# limits stay where brute force lives: login and password.
SHELL_LIMIT = "3000 per minute"


def limits_off():
    """The test client fires far more requests than a browser ever would."""
    return bool(current_app.testing)


def forwarded_client_address():
    """The address the proxy accepted the connection from, not the proxy's own.

    Render appends the peer it saw to the end of X-Forwarded-For, so the last
    entry is the one the proxy wrote and the only one a client cannot forge.
    Earlier entries come from the client and are ignored on purpose.
    """
    forwarded = request.headers.get("X-Forwarded-For", "")
    candidates = [part.strip() for part in forwarded.split(",") if part.strip()]
    if candidates:
        return candidates[-1]
    real_ip = request.headers.get("X-Real-IP", "").strip()
    if real_ip:
        return real_ip
    return request.remote_addr or "unknown"


def rate_limit_key():
    """Who a limit is charged to.

    Flask-Limiter's default key is the socket address, and behind Render that
    is the proxy for every request: one bucket for the whole campus, so the
    first busy minute locks everyone out. Charge the signed-in user by id, and
    anonymous traffic to the client address the proxy forwarded. Do not
    replace this with get_remote_address.
    """
    if not has_request_context():
        return "anonymous"
    try:
        if current_user.is_authenticated:
            return f"user:{current_user.get_id()}"
    except Exception:  # no session machinery on this request; fall through to the address
        pass
    return f"ip:{forwarded_client_address()}"


limiter = Limiter(
    key_func=rate_limit_key,
    default_limits=["200 per minute"],
    default_limits_exempt_when=limits_off,
)
