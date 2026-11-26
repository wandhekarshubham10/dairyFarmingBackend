from datetime import datetime, timedelta, timezone
import asyncio
import hashlib
import logging
import smtplib
from email.message import EmailMessage

from bson import ObjectId
from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from pymongo.errors import DuplicateKeyError

from app.authentication.dependencies import get_current_user
from app.authentication.schemas import ForgotPasswordRequest, LoginRequest, RegisterRequest, ResetPasswordRequest
from app.authentication.security import create_reset_token, create_session_token, hash_password, verify_password
from app.common.rate_limit import enforce_auth_rate_limit
from app.config import settings
from app.database.mongo import database

router = APIRouter(prefix='/auth', tags=['authentication'])
logger = logging.getLogger(__name__)


def set_session_cookie(response: Response, token: str) -> None:
    response.set_cookie(
        'session',
        token,
        httponly=True,
        samesite=settings.cookie_samesite.lower(),
        secure=settings.environment == 'production' or settings.cookie_samesite.lower() == 'none',
        max_age=28800,
        path='/',
    )


def _send_reset_email(recipient: str, token: str) -> None:
    if not settings.smtp_host or not settings.email_from:
        raise RuntimeError('Password reset email is not configured')
    message = EmailMessage()
    message['Subject'] = 'Reset your Dairy Farm Management password'
    message['From'] = settings.email_from
    message['To'] = recipient
    message.set_content(
        'Use this link within 30 minutes to reset your password:\n'
        f'{settings.frontend_url}/reset-password?token={token}'
    )
    with smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=15) as smtp:
        smtp.starttls()
        if settings.smtp_username:
            smtp.login(settings.smtp_username, settings.smtp_password or '')
        smtp.send_message(message)


@router.post('/register', status_code=status.HTTP_201_CREATED)
async def register(payload: RegisterRequest, response: Response):
    existing = await database.users.find_one({'email': str(payload.email).lower()})
    if existing:
        raise HTTPException(status_code=409, detail='An account with this email already exists')

    farm_result = await database.farms.insert_one({
        'name': payload.farm_name,
        'manager_name': payload.manager_name,
        'mobile_number': payload.mobile_number,
        'created_at': datetime.now(timezone.utc),
        'settings': {'language': 'en', 'timezone': 'Asia/Kolkata', 'currency': 'INR', 'viewer_exports_enabled': False},
    })
    user_doc = {
        'farm_id': str(farm_result.inserted_id),
        'name': payload.manager_name,
        'email': str(payload.email).lower(),
        'mobile_number': payload.mobile_number,
        'password_hash': hash_password(payload.password),
        'role': 'admin',
        'is_active': True,
        'created_at': datetime.now(timezone.utc),
    }
    try:
        user_result = await database.users.insert_one(user_doc)
    except DuplicateKeyError:
        await database.farms.delete_one({'_id': farm_result.inserted_id})
        raise HTTPException(status_code=409, detail='An account with this email already exists')

    token = create_session_token(str(user_result.inserted_id), str(farm_result.inserted_id), 'admin')
    set_session_cookie(response, token)
    return {'id': str(user_result.inserted_id), 'farm_id': str(farm_result.inserted_id), 'name': payload.manager_name, 'email': str(payload.email).lower(), 'role': 'admin'}


@router.post('/login')
async def login(payload: LoginRequest, request: Request, response: Response):
    await enforce_auth_rate_limit(request, str(payload.email), identifier_limit=5, ip_limit=30)
    user = await database.users.find_one({'email': str(payload.email).lower(), 'is_active': True})
    if not user or not verify_password(payload.password, user.get('password_hash', '')):
        raise HTTPException(status_code=401, detail='Invalid email or password')

    token = create_session_token(str(user['_id']), str(user['farm_id']), user['role'])
    set_session_cookie(response, token)
    return {'id': str(user['_id']), 'farm_id': str(user['farm_id']), 'name': user['name'], 'email': user['email'], 'role': user['role']}


@router.post('/logout')
async def logout(response: Response):
    response.delete_cookie(
        'session',
        path='/',
        secure=settings.environment == 'production' or settings.cookie_samesite.lower() == 'none',
        httponly=True,
        samesite=settings.cookie_samesite.lower(),
    )
    return {'message': 'Logged out'}


@router.get('/me')
async def me(current_user: dict = Depends(get_current_user)):
    user = await database.users.find_one({'_id': ObjectId(current_user['id'])})
    if not user:
        raise HTTPException(status_code=401, detail='Session expired')
    return {'id': str(user['_id']), 'farm_id': str(user['farm_id']), 'name': user['name'], 'email': user['email'], 'role': user['role']}


@router.post('/forgot-password')
async def forgot_password(payload: ForgotPasswordRequest, request: Request):
    await enforce_auth_rate_limit(request, str(payload.email), identifier_limit=3, ip_limit=10)
    if not settings.smtp_host or not settings.email_from:
        logger.error('Password reset requested but SMTP settings are missing')
        raise HTTPException(status_code=503, detail='Password reset delivery is temporarily unavailable')
    user = await database.users.find_one({'email': str(payload.email).lower()})
    if user:
        token, token_hash = create_reset_token()
        token_result = await database.password_reset_tokens.insert_one({
            'user_id': str(user['_id']),
            'token_hash': token_hash,
            'expires_at': datetime.now(timezone.utc) + timedelta(minutes=30),
        })
        try:
            await asyncio.to_thread(_send_reset_email, user['email'], token)
        except Exception as error:
            await database.password_reset_tokens.delete_one({'_id': token_result.inserted_id})
            logger.exception('Could not send password reset email')
            raise HTTPException(status_code=503, detail='Password reset delivery is temporarily unavailable') from error
    return {'message': 'If the account exists, password reset instructions have been sent'}


@router.post('/reset-password')
async def reset_password(payload: ResetPasswordRequest, request: Request):
    await enforce_auth_rate_limit(
        request,
        hashlib.sha256(payload.token.encode()).hexdigest(),
        identifier_limit=5,
        ip_limit=20,
    )
    token_hash = hashlib.sha256(payload.token.encode()).hexdigest()
    reset = await database.password_reset_tokens.find_one({'token_hash': token_hash, 'expires_at': {'$gt': datetime.now(timezone.utc)}})
    if not reset:
        raise HTTPException(status_code=400, detail='Reset token is invalid or expired')

    consumed = await database.password_reset_tokens.delete_one({
        '_id': reset['_id'],
        'expires_at': {'$gt': datetime.now(timezone.utc)},
    })
    if consumed.deleted_count != 1:
        raise HTTPException(status_code=400, detail='Reset token is invalid or expired')
    result = await database.users.update_one(
        {'_id': ObjectId(reset['user_id'])},
        {'$set': {'password_hash': hash_password(payload.password)}},
    )
    if result.matched_count != 1:
        raise HTTPException(status_code=400, detail='Reset token is invalid')
    return {'message': 'Password reset successful'}
