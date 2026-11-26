from datetime import datetime, timezone
import logging
from pathlib import Path
from urllib.parse import quote

from bson import ObjectId
from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from fastapi.responses import StreamingResponse
from gridfs.asynchronous import AsyncGridFSBucket

from app.authentication.dependencies import get_current_user, require_admin
from app.database.mongo import database

router = APIRouter(prefix="/files", tags=["files"])
logger = logging.getLogger(__name__)
gridfs_bucket = AsyncGridFSBucket(database, bucket_name="farm_files")

MAX_FILE_SIZE = 10 * 1024 * 1024
ALLOWED_TYPES = {
    "image/jpeg": {b"\xff\xd8\xff"},
    "image/png": {b"\x89PNG\r\n\x1a\n"},
    "image/webp": {b"RIFF"},
    "application/pdf": {b"%PDF-"},
}
FILE_CATEGORIES = {
    "cattle_photo", "purchase_document", "insurance", "vaccination_certificate",
    "veterinary_prescription", "laboratory_report", "treatment_document", "other",
}


def _matches_signature(content_type: str, prefix: bytes) -> bool:
    if content_type not in ALLOWED_TYPES:
        return False
    if content_type == "image/webp":
        return prefix.startswith(b"RIFF") and prefix[8:12] == b"WEBP"
    return any(prefix.startswith(signature) for signature in ALLOWED_TYPES[content_type])


def _safe_name(filename: str | None) -> str:
    name = Path(filename or "upload").name.replace("\r", "").replace("\n", "").strip()
    return name[:180] or "upload"


@router.post("/cattle/{cattle_id}", status_code=201)
async def upload_cattle_file(
    cattle_id: str,
    file: UploadFile = File(...),
    category: str = Form("other"),
    description: str = Form(""),
    current_user: dict = Depends(get_current_user),
):
    require_admin(current_user)
    if not ObjectId.is_valid(cattle_id):
        raise HTTPException(404, detail="Cattle not found")
    animal = await database.cattle.find_one({"_id": ObjectId(cattle_id), "farm_id": current_user["farm_id"]})
    if not animal:
        raise HTTPException(404, detail="Cattle not found")
    if category not in FILE_CATEGORIES:
        raise HTTPException(422, detail="Unsupported file category")
    content_type = file.content_type or ""
    if content_type not in ALLOWED_TYPES:
        raise HTTPException(415, detail="Only JPEG, PNG, WebP images, and PDF documents are allowed")

    filename = _safe_name(file.filename)
    first_chunk = await file.read(16)
    if not _matches_signature(content_type, first_chunk):
        raise HTTPException(415, detail="The file content does not match its declared file type")
    stream = gridfs_bucket.open_upload_stream(
        filename,
        metadata={
            "farm_id": current_user["farm_id"],
            "cattle_id": cattle_id,
            "content_type": content_type,
        },
    )
    size = 0
    try:
        chunk = first_chunk
        while chunk:
            size += len(chunk)
            if size > MAX_FILE_SIZE:
                raise HTTPException(413, detail="File exceeds the 10 MB limit")
            await stream.write(chunk)
            chunk = await file.read(64 * 1024)
        await stream.close()
        is_primary = content_type.startswith("image/") and not await database.cattle_files.find_one({
            "farm_id": current_user["farm_id"],
            "cattle_id": cattle_id,
            "is_primary": True,
        })
        metadata = {
            "farm_id": current_user["farm_id"],
            "cattle_id": cattle_id,
            "gridfs_file_id": stream._id,
            "file_name": filename,
            "content_type": content_type,
            "file_size": size,
            "category": category,
            "description": description[:500],
            "is_primary": is_primary,
            "uploaded_by": current_user["id"],
            "uploaded_at": datetime.now(timezone.utc),
        }
        result = await database.cattle_files.insert_one(metadata)
    except Exception as error:
        if not stream.closed:
            await stream.abort()
        else:
            await gridfs_bucket.delete(stream._id)
        if isinstance(error, HTTPException):
            raise
        logger.exception("Cattle file upload failed")
        raise HTTPException(500, detail="File upload failed") from error
    return {"id": str(result.inserted_id), "file_name": filename, "content_type": content_type, "file_size": size, "category": category, "is_primary": is_primary}


@router.get("/cattle/{cattle_id}")
async def list_cattle_files(cattle_id: str, current_user: dict = Depends(get_current_user)):
    if not ObjectId.is_valid(cattle_id):
        raise HTTPException(404, detail="Cattle not found")
    if not await database.cattle.find_one({"_id": ObjectId(cattle_id), "farm_id": current_user["farm_id"]}):
        raise HTTPException(404, detail="Cattle not found")
    files = await database.cattle_files.find({"farm_id": current_user["farm_id"], "cattle_id": cattle_id}).sort("uploaded_at", -1).to_list(length=200)
    return [{
        "id": str(item["_id"]),
        "file_name": item["file_name"],
        "content_type": item["content_type"],
        "file_size": item["file_size"],
        "category": item["category"],
        "description": item.get("description", ""),
        "is_primary": item.get("is_primary", False),
        "uploaded_by": item["uploaded_by"],
        "uploaded_at": item["uploaded_at"],
    } for item in files]


@router.get("/{file_id}")
async def download_file(file_id: str, current_user: dict = Depends(get_current_user)):
    if not ObjectId.is_valid(file_id):
        raise HTTPException(404, detail="File not found")
    metadata = await database.cattle_files.find_one({
        "_id": ObjectId(file_id),
        "farm_id": current_user["farm_id"],
    })
    if not metadata:
        raise HTTPException(404, detail="File not found")
    stream = await gridfs_bucket.open_download_stream(metadata["gridfs_file_id"])

    async def content():
        while True:
            chunk = await stream.readchunk()
            if not chunk:
                break
            yield chunk

    safe_filename = quote(metadata["file_name"], safe="")
    disposition = f"inline; filename*=UTF-8''{safe_filename}"
    return StreamingResponse(
        content(),
        media_type=metadata["content_type"],
        headers={
            "Content-Disposition": disposition,
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "private, no-store",
        },
    )


@router.put("/{file_id}/primary")
async def set_primary_file(file_id: str, current_user: dict = Depends(get_current_user)):
    require_admin(current_user)
    if not ObjectId.is_valid(file_id):
        raise HTTPException(404, detail="File not found")
    metadata = await database.cattle_files.find_one({
        "_id": ObjectId(file_id),
        "farm_id": current_user["farm_id"],
        "content_type": {"$regex": "^image/"},
    })
    if not metadata:
        raise HTTPException(404, detail="Image not found")
    await database.cattle_files.update_many({
        "farm_id": current_user["farm_id"],
        "cattle_id": metadata["cattle_id"],
    }, {"$set": {"is_primary": False}})
    await database.cattle_files.update_one(
        {"_id": metadata["_id"], "farm_id": current_user["farm_id"]},
        {"$set": {"is_primary": True}},
    )
    return {"id": file_id, "is_primary": True}


@router.delete("/{file_id}", status_code=204)
async def delete_file(file_id: str, current_user: dict = Depends(get_current_user)):
    require_admin(current_user)
    if not ObjectId.is_valid(file_id):
        raise HTTPException(404, detail="File not found")
    metadata = await database.cattle_files.find_one({
        "_id": ObjectId(file_id),
        "farm_id": current_user["farm_id"],
    })
    if not metadata:
        raise HTTPException(404, detail="File not found")
    await gridfs_bucket.delete(metadata["gridfs_file_id"])
    await database.cattle_files.delete_one({"_id": metadata["_id"], "farm_id": current_user["farm_id"]})
    if metadata.get("is_primary"):
        replacement = await database.cattle_files.find_one({
            "farm_id": current_user["farm_id"],
            "cattle_id": metadata["cattle_id"],
            "content_type": {"$regex": "^image/"},
        })
        if replacement:
            await database.cattle_files.update_one({"_id": replacement["_id"]}, {"$set": {"is_primary": True}})
