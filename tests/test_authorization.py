import asyncio
from types import SimpleNamespace

from bson import ObjectId
from fastapi import HTTPException

from app.authentication import dependencies
from app.authentication.security import create_session_token


def test_current_user_uses_database_role_and_farm(monkeypatch):
    user_id = ObjectId()
    user = {
        "_id": user_id,
        "farm_id": str(ObjectId()),
        "role": "viewer",
        "is_active": True,
    }

    class FakeUsers:
        async def find_one(self, query, projection):
            return user if query.get("_id") == user_id and query.get("is_active") is True else None

    monkeypatch.setattr(dependencies, "database", SimpleNamespace(users=FakeUsers()))
    token = create_session_token(str(user_id), "untrusted-farm", "admin")
    current_user = asyncio.run(dependencies.get_current_user(token))
    assert current_user["farm_id"] == user["farm_id"]
    assert current_user["role"] == "viewer"


def test_inactive_user_session_is_rejected(monkeypatch):
    user_id = ObjectId()

    class FakeUsers:
        async def find_one(self, query, projection):
            return None

    monkeypatch.setattr(dependencies, "database", SimpleNamespace(users=FakeUsers()))
    token = create_session_token(str(user_id), str(ObjectId()), "admin")
    try:
        asyncio.run(dependencies.get_current_user(token))
    except HTTPException as error:
        assert error.status_code == 401
    else:
        raise AssertionError("Inactive user session was accepted")


def test_viewer_role_cannot_pass_admin_guard():
    try:
        dependencies.require_admin({"id": "viewer", "farm_id": str(ObjectId()), "role": "viewer"})
    except HTTPException as error:
        assert error.status_code == 403
    else:
        raise AssertionError("Viewer passed the admin authorization guard")
