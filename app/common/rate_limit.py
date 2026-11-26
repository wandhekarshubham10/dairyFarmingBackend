from datetime import datetime, timedelta, timezone
import hashlib

from fastapi import HTTPException, Request, status
from pymongo import ReturnDocument

from app.database.mongo import database

WINDOW_SECONDS = 15 * 60


async def enforce_auth_rate_limit(
    request: Request,
    identifier: str,
    identifier_limit: int,
    ip_limit: int,
) -> None:
    now = datetime.now(timezone.utc)
    window_start = int(now.timestamp()) // WINDOW_SECONDS
    client_ip = request.client.host if request.client else "unknown"
    dimensions = [
        (f"ip:{client_ip}", ip_limit),
        (f"identity:{client_ip}:{identifier.lower()}", identifier_limit),
    ]
    for dimension, limit in dimensions:
        key = hashlib.sha256(f"{dimension}:{window_start}".encode()).hexdigest()
        attempt = await database.rate_limits.find_one_and_update(
            {"_id": key},
            {
                "$inc": {"count": 1},
                "$setOnInsert": {"expires_at": now + timedelta(seconds=WINDOW_SECONDS + 60)},
            },
            upsert=True,
            return_document=ReturnDocument.AFTER,
        )
        if attempt["count"] > limit:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="Too many attempts. Please try again later.",
                headers={"Retry-After": str(WINDOW_SECONDS - int(now.timestamp()) % WINDOW_SECONDS)},
            )
