from datetime import datetime, timedelta, timezone
import hashlib
import secrets

import jwt
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError

from app.config import settings

password_hasher = PasswordHasher()


def hash_password(password: str) -> str:
    return password_hasher.hash(password)


def verify_password(password: str, password_hash: str) -> bool:
    try:
        return password_hasher.verify(password_hash, password)
    except (InvalidHashError, VerificationError, VerifyMismatchError):
        return False


def create_session_token(user_id: str, farm_id: str, role: str) -> str:
    payload = {
        'sub': user_id,
        'farm_id': farm_id,
        'role': role,
        'exp': datetime.now(timezone.utc) + timedelta(hours=8),
        'iat': datetime.now(timezone.utc),
    }
    return jwt.encode(payload, settings.jwt_secret, algorithm='HS256')


def decode_session_token(token: str) -> dict:
    return jwt.decode(token, settings.jwt_secret, algorithms=['HS256'])


def create_reset_token() -> tuple[str, str]:
    token = secrets.token_urlsafe(32)
    return token, hashlib.sha256(token.encode()).hexdigest()
