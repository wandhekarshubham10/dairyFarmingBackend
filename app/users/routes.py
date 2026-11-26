from datetime import datetime, timezone

from bson import ObjectId
from fastapi import APIRouter, Depends, HTTPException
from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError

from app.authentication.dependencies import get_current_user, require_admin
from app.authentication.schemas import CreateUserRequest
from app.authentication.security import hash_password
from app.database.mongo import database

router = APIRouter(prefix='/users', tags=['users'])


@router.get('/')
async def list_users(current_user: dict = Depends(get_current_user)):
    cursor = database.users.find({'farm_id': current_user['farm_id']}, {'password_hash': 0}).sort('created_at', -1)
    users = await cursor.to_list(length=100)
    return [{'id': str(user['_id']), 'name': user['name'], 'email': user['email'], 'role': user['role'], 'is_active': user.get('is_active', True)} for user in users]


@router.post('/', status_code=201)
async def create_user(payload: CreateUserRequest, current_user: dict = Depends(get_current_user)):
    require_admin(current_user)
    if await database.users.find_one({'email': str(payload.email).lower()}):
        raise HTTPException(status_code=409, detail='An account with this email already exists')
    try:
        result = await database.users.insert_one({
            'farm_id': current_user['farm_id'],
            'name': payload.name,
            'email': str(payload.email).lower(),
            'mobile_number': payload.mobile_number,
            'password_hash': hash_password(payload.password),
            'role': payload.role,
            'is_active': True,
            'created_at': datetime.now(timezone.utc),
        })
    except DuplicateKeyError as error:
        raise HTTPException(status_code=409, detail='An account with this email already exists') from error
    return {'id': str(result.inserted_id), 'name': payload.name, 'email': str(payload.email).lower(), 'role': payload.role}


@router.patch('/{user_id}/lifecycle')
async def update_user_lifecycle(user_id: str, payload: dict, current_user: dict = Depends(get_current_user)):
    require_admin(current_user)
    if not ObjectId.is_valid(user_id):
        raise HTTPException(status_code=404, detail='User not found')
    if str(user_id) == current_user['id']:
        raise HTTPException(status_code=409, detail='An account cannot change its own lifecycle or role')
    allowed = {'is_active', 'role'}
    unknown = set(payload) - allowed
    if unknown:
        raise HTTPException(status_code=422, detail=f"Unsupported fields: {', '.join(sorted(unknown))}")
    updates = {}
    if 'is_active' in payload:
        if not isinstance(payload['is_active'], bool):
            raise HTTPException(status_code=422, detail='is_active must be a boolean')
        updates['is_active'] = payload['is_active']
    if 'role' in payload:
        if payload['role'] not in {'admin', 'viewer'}:
            raise HTTPException(status_code=422, detail='role must be admin or viewer')
        updates['role'] = payload['role']
    if not updates:
        raise HTTPException(status_code=422, detail='No lifecycle change supplied')
    updates['updated_at'] = datetime.now(timezone.utc)
    result = await database.users.find_one_and_update(
        {'_id': ObjectId(user_id), 'farm_id': current_user['farm_id']},
        {'$set': updates},
        return_document=ReturnDocument.AFTER,
    )
    if not result:
        raise HTTPException(status_code=404, detail='User not found')
    return {'id': str(result['_id']), 'name': result['name'], 'email': result['email'], 'role': result['role'], 'is_active': result.get('is_active', True)}
