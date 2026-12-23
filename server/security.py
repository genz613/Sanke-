"""Password hashing and signed access tokens."""

import secrets
from datetime import datetime, timedelta, timezone

import jwt
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerifyMismatchError

_hasher = PasswordHasher()
# Verified against when the e-mail is unknown, so response time does not reveal which addresses exist.
_DUMMY_HASH = _hasher.hash("not-a-real-password")

MIN_PASSWORD = 10


def hash_password(password):
    return _hasher.hash(password)


def temporary_password():
    return secrets.token_urlsafe(12)


def verify_password(password, stored):
    try:
        return _hasher.verify(stored, password)
    except (VerifyMismatchError, InvalidHashError):
        return False


def burn_verify(password):
    verify_password(password, _DUMMY_HASH)


def make_token(secret, *, user_id, role, device_id, token_version, audience, ttl_minutes):
    now = datetime.now(timezone.utc)
    return jwt.encode(
        {"sub": str(user_id), "role": role, "dev": device_id, "tv": token_version, "aud": audience,
         "iat": now, "exp": now + timedelta(minutes=ttl_minutes)},
        secret, algorithm="HS256")


def read_token(secret, token, audience):
    """Return the claims, or raise jwt.PyJWTError."""
    return jwt.decode(token, secret, algorithms=["HS256"], audience=audience)
