from datetime import datetime, timezone

from bson import ObjectId
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field, field_validator
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from app.authentication.dependencies import get_current_user, require_admin
from app.database.mongo import database

router = APIRouter(prefix="/farms", tags=["farms"])


class FarmUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=2, max_length=120)
    manager_name: str | None = Field(default=None, min_length=2, max_length=120)
    mobile_number: str | None = Field(default=None, min_length=10, max_length=15)
    language: str | None = Field(default=None, pattern="^(en|mr)$")
    timezone: str | None = Field(default=None, max_length=50)
    currency: str | None = Field(default=None, pattern="^INR$")
    viewer_exports_enabled: bool | None = None

    @field_validator("timezone")
    @classmethod
    def valid_timezone(cls, value: str | None) -> str | None:
        if value is not None:
            try:
                ZoneInfo(value)
            except ZoneInfoNotFoundError as error:
                raise ValueError("Unknown time zone") from error
        return value


def _farm_id(current_user: dict) -> ObjectId:
    if not ObjectId.is_valid(current_user["farm_id"]):
        raise HTTPException(401, detail="Invalid farm session")
    return ObjectId(current_user["farm_id"])


@router.get("/me")
async def get_farm(current_user: dict = Depends(get_current_user)):
    farm = await database.farms.find_one({"_id": _farm_id(current_user)})
    if not farm:
        raise HTTPException(404, detail="Farm not found")
    settings = farm.get("settings", {})
    return {
        "id": str(farm["_id"]),
        "name": farm.get("name", ""),
        "manager_name": farm.get("manager_name", ""),
        "mobile_number": farm.get("mobile_number", ""),
        "language": settings.get("language", "en"),
        "timezone": settings.get("timezone", "Asia/Kolkata"),
        "currency": settings.get("currency", "INR"),
        "viewer_exports_enabled": settings.get("viewer_exports_enabled", False),
    }


@router.patch("/me")
async def update_farm(payload: FarmUpdate, current_user: dict = Depends(get_current_user)):
    require_admin(current_user)
    updates = payload.model_dump(exclude_unset=True, exclude_none=True)
    direct = {key: updates.pop(key) for key in ("name", "manager_name", "mobile_number") if key in updates}
    for key, value in updates.items():
        direct[f"settings.{key}"] = value
    if not direct:
        raise HTTPException(422, detail="No farm settings were provided")
    direct["updated_at"] = datetime.now(timezone.utc)
    result = await database.farms.update_one({"_id": _farm_id(current_user)}, {"$set": direct})
    if result.matched_count != 1:
        raise HTTPException(404, detail="Farm not found")
    return await get_farm(current_user)
