"""Administrator two-factor: secrets at rest, code checks, recovery codes.

The TOTP secret has to be recoverable to check a code, so it is encrypted, not
hashed. The key is derived from the app's own secret key, and every stored value
carries an HMAC tag, so a secret that is edited in the database is refused
rather than silently accepted. Recovery codes are the opposite: they are only
ever compared, so they are stored as hashes and cannot be read back.

Nothing in this module logs a secret, a code or a recovery code.
"""

import base64
import hashlib
import hmac
import os
import secrets
from datetime import datetime, timezone

import pyotp

ISSUER = "PUPScan"
STEP_SECONDS = 30
RECOVERY_CODE_COUNT = 10


def _key(secret_key):
    return hashlib.sha256(b"pupscan-totp-v1|" + secret_key).digest()


def _keystream(key, nonce, length):
    out = b""
    counter = 0
    while len(out) < length:
        out += hmac.new(key, nonce + counter.to_bytes(4, "big"), hashlib.sha256).digest()
        counter += 1
    return out[:length]


def encrypt_secret(plain, secret_key):
    """Encrypt a base32 TOTP secret. Returns a URL-safe token."""
    nonce = os.urandom(16)
    data = plain.encode("utf-8")
    stream = _keystream(_key(secret_key), nonce, len(data))
    body = bytes(a ^ b for a, b in zip(data, stream))
    tag = hmac.new(_key(secret_key), b"tag" + nonce + body, hashlib.sha256).digest()[:16]
    return base64.urlsafe_b64encode(nonce + tag + body).decode("ascii")


def decrypt_secret(token, secret_key):
    """Reverse encrypt_secret. Raises ValueError if the token was altered."""
    raw = base64.urlsafe_b64decode(str(token).encode("ascii"))
    if len(raw) < 33:
        raise ValueError("stored two-factor secret is malformed")
    nonce, tag, body = raw[:16], raw[16:32], raw[32:]
    expected = hmac.new(_key(secret_key), b"tag" + nonce + body, hashlib.sha256).digest()[:16]
    if not hmac.compare_digest(tag, expected):
        raise ValueError("stored two-factor secret failed its integrity check")
    stream = _keystream(_key(secret_key), nonce, len(body))
    return bytes(a ^ b for a, b in zip(body, stream)).decode("utf-8")


def new_secret():
    return pyotp.random_base32()


def provisioning_uri(secret, account_name):
    return pyotp.TOTP(secret).provisioning_uri(name=account_name, issuer_name=ISSUER)


def current_step(now=None):
    now = now or datetime.now(timezone.utc)
    return int(now.timestamp()) // STEP_SECONDS


def verify_code(secret, code, last_step=None, now=None):
    """Return the matched time step, or None.

    One step of drift either way is accepted. A step at or below the last one
    accepted is refused, so the same six digits cannot be used twice inside
    their own window.
    """
    code = str(code or "").strip().replace(" ", "")
    if len(code) != 6 or not code.isdigit():
        return None
    totp = pyotp.TOTP(secret)
    step = current_step(now)
    for offset in (0, -1, 1):
        candidate = step + offset
        if last_step is not None and candidate <= last_step:
            continue
        if hmac.compare_digest(totp.at(candidate * STEP_SECONDS), code):
            return candidate
    return None


def new_recovery_codes(count=RECOVERY_CODE_COUNT):
    codes = []
    for _ in range(count):
        raw = secrets.token_hex(5).upper()
        codes.append(f"{raw[:5]}-{raw[5:]}")
    return codes


def hash_recovery_code(code):
    normalised = str(code or "").strip().replace("-", "").replace(" ", "").upper()
    return hashlib.sha256(b"pupscan-recovery-v1|" + normalised.encode("utf-8")).hexdigest()
