from typing import Annotated

from fastapi import Cookie, HTTPException, status
from bson import ObjectId
from jwt import InvalidTokenError

from app.authentication.security import decode_session_token
from app.database.mongo import database


async def get_current_user(session: Annotated[str | None, Cookie()] = None) -> dict:
    if not session:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail='Not authenticated')
    try:
        payload = decode_session_token(session)
    except (InvalidTokenError, KeyError, TypeError):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail='Session expired')
    if not ObjectId.is_valid(payload.get('sub', '')):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail='Session expired')
    user = await database.users.find_one(
        {'_id': ObjectId(payload['sub']), 'is_active': True},
        {'password_hash': 0},
    )
    if not user:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail='Session expired')
    role = user.get('role')
    if role not in {'admin', 'viewer'}:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail='Invalid user role')
    return {'id': str(user['_id']), 'farm_id': user['farm_id'], 'role': role}


def require_admin(user: dict) -> dict:
    if user['role'] != 'admin':
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail='Admin access required')
    return user
