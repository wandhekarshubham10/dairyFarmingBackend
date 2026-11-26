from datetime import date, datetime, timedelta, timezone
from inspect import isawaitable
import re
from zoneinfo import ZoneInfo

from bson import ObjectId
from fastapi import APIRouter, Depends, HTTPException

from app.authentication.dependencies import get_current_user, require_admin
from app.database.mongo import database

router = APIRouter(prefix="/notifications", tags=["notifications"])

NOTIFICATION_CATEGORIES = (
    "calving",
    "veterinary_follow_up",
    "vaccination_due",
    "deworming_due",
    "medicine_expiry",
    "low_medicine_stock",
    "low_feed_stock",
    "insurance_expiry",
    "customer_payment_due",
)
DATE_REMINDER_CATEGORIES = (
    "calving",
    "veterinary_follow_up",
    "vaccination_due",
    "deworming_due",
    "medicine_expiry",
    "insurance_expiry",
    "customer_payment_due",
)
DEFAULT_REMINDER_DAYS = 30
MAX_REMINDER_DAYS = 365
OBJECT_ID_PATTERN = re.compile(r"\b[a-fA-F0-9]{24}\b")


def _default_days_before() -> dict[str, int]:
    return {category: DEFAULT_REMINDER_DAYS for category in DATE_REMINDER_CATEGORIES}


def _validated_days_before(values: object) -> dict[str, int]:
    if not isinstance(values, dict):
        raise HTTPException(422, detail="days_before must be an object of category day values")
    invalid = set(values) - set(DATE_REMINDER_CATEGORIES)
    if invalid:
        raise HTTPException(422, detail=f"Unknown date reminder categories: {', '.join(sorted(invalid))}")
    result = _default_days_before()
    for category, days in values.items():
        if isinstance(days, bool) or not isinstance(days, int) or not 0 <= days <= MAX_REMINDER_DAYS:
            raise HTTPException(422, detail=f"{category} days_before must be a whole number from 0 to {MAX_REMINDER_DAYS}")
        result[category] = days
    return result


def _reminder_date_window(today: date, days_before: int) -> dict[str, str]:
    return {
        "$gte": today.isoformat(),
        "$lte": (today + timedelta(days=days_before)).isoformat(),
    }


async def _cattle_message(record: dict, resolve_name, prefix: str) -> str:
    return f"{prefix} for {await resolve_name(record)}."


async def _payment_due_message(record: dict, resolve_name) -> str:
    return f"Payment due for {await resolve_name(record)}; outstanding balance is ₹{record.get('outstanding_amount', 0)}."


async def _lookup_name(collection_name: str, farm_id: str, record_id: object, fallback: str) -> str:
    record_id = str(record_id or "")
    if ObjectId.is_valid(record_id):
        record = await database[collection_name].find_one({
            "_id": ObjectId(record_id),
            "farm_id": farm_id,
        })
        if record and record.get("name"):
            return record["name"]
    return fallback


async def _legacy_notification_message(item: dict, farm_id: str) -> str:
    message = str(item.get("message", ""))
    if not OBJECT_ID_PATTERN.search(message):
        return message

    category = item.get("category")
    source_collections = {
        "calving": "breeding_records",
        "veterinary_follow_up": "health_records",
        "vaccination_due": "health_records",
        "deworming_due": "health_records",
        "customer_payment_due": "milk_sales",
        "insurance_expiry": "cattle",
    }
    source_collection = source_collections.get(category)
    if not source_collection or not ObjectId.is_valid(str(item.get("reference_id", ""))):
        return OBJECT_ID_PATTERN.sub("related record", message)

    source = await database[source_collection].find_one({
        "_id": ObjectId(item["reference_id"]),
        "farm_id": farm_id,
    })
    if not source:
        return OBJECT_ID_PATTERN.sub("related record", message)

    if category == "customer_payment_due":
        name = await _lookup_name("customers", farm_id, source.get("customer_id"), "customer")
        return f"Payment due for {name}; outstanding balance is ₹{source.get('outstanding_amount', 0)}."

    if category == "insurance_expiry":
        return f"Insurance for {source.get('name') or 'cattle'} expires on {source.get('insurance_expiry_date')}."

    cattle_id = source.get("cattle_id")
    name = await _lookup_name("cattle", farm_id, cattle_id, "cattle")
    prefixes = {
        "calving": "Expected calving",
        "veterinary_follow_up": "Follow-up is due",
        "vaccination_due": "Vaccination is due",
        "deworming_due": "Deworming is due",
    }
    return f"{prefixes[category]} for {name}."


@router.get("/inbox")
async def list_notifications(current_user: dict = Depends(get_current_user)):
    cursor = database.notifications.find({
        "farm_id": current_user["farm_id"],
        "user_id": current_user["id"],
    }).sort([("read_at", 1), ("due_date", 1)]).limit(100)
    notifications = []
    for item in await cursor.to_list(length=100):
        message = await _legacy_notification_message(item, current_user["farm_id"])
        if message != item.get("message"):
            await database.notifications.update_one(
                {
                    "_id": item["_id"],
                    "farm_id": current_user["farm_id"],
                    "user_id": current_user["id"],
                },
                {"$set": {"message": message}},
            )
        notifications.append({
            "id": str(item["_id"]),
            "title": item["title"],
            "message": message,
            "category": item["category"],
            "due_date": item["due_date"],
            "read_at": item.get("read_at"),
        })
    return notifications


@router.post("/generate")
async def generate_reminders(current_user: dict = Depends(get_current_user)):
    require_admin(current_user)
    farm_id = current_user["farm_id"]
    today = datetime.now(ZoneInfo("Asia/Kolkata")).date()
    generated: list[dict] = []
    preferences = await database.notification_preferences.find_one({"farm_id": farm_id, "user_id": current_user["id"]})
    preferences = preferences or {}
    days_before = _validated_days_before(preferences.get("days_before", {}))

    def date_window(category: str) -> dict:
        return _reminder_date_window(today, days_before[category])

    async def cattle_name(record: dict) -> str:
        cattle_id = str(record.get("cattle_id", ""))
        if ObjectId.is_valid(cattle_id):
            cattle = await database.cattle.find_one({"_id": ObjectId(cattle_id), "farm_id": farm_id})
            if cattle and cattle.get("name"):
                return cattle["name"]
        return "cattle"

    async def customer_name(record: dict) -> str:
        customer_id = str(record.get("customer_id", ""))
        if ObjectId.is_valid(customer_id):
            customer = await database.customers.find_one({"_id": ObjectId(customer_id), "farm_id": farm_id})
            if customer and customer.get("name"):
                return customer["name"]
        return "customer"

    async def collect(collection_name: str, query: dict, category: str, title: str, message: str, due_field: str):
        if preferences.get(category, True) is False:
            return
        cursor = database[collection_name].find({"farm_id": farm_id, **query}).limit(1000)
        async for record in cursor:
            due_date = str(record.get(due_field, ""))[:10]
            reference = str(record["_id"])
            rendered_message = message(record) if callable(message) else message
            if isawaitable(rendered_message):
                rendered_message = await rendered_message
            notification = {
                "farm_id": farm_id,
                "user_id": current_user["id"],
                "category": category,
                "reference_id": reference,
                "due_date": due_date,
                "title": title,
                "message": rendered_message,
                "created_at": datetime.now(timezone.utc),
            }
            await database.notifications.update_one(
                {
                    "farm_id": farm_id,
                    "user_id": current_user["id"],
                    "category": category,
                    "reference_id": reference,
                    "due_date": due_date,
                },
                {
                    "$set": {"title": title, "message": rendered_message},
                    "$setOnInsert": {"created_at": notification["created_at"]},
                },
                upsert=True,
            )
            generated.append(notification)

    await collect(
        "breeding_records",
        {"status": "pregnant", "expected_calving_date": date_window("calving")},
        "calving",
        "Expected calving",
        lambda record: _cattle_message(record, cattle_name, "Expected calving"),
        "expected_calving_date",
    )
    await collect(
        "health_records",
        {"follow_up_date": date_window("veterinary_follow_up")},
        "veterinary_follow_up",
        "Veterinary follow-up",
        lambda record: _cattle_message(record, cattle_name, "Follow-up is due"),
        "follow_up_date",
    )
    await collect(
        "health_records",
        {
            "record_type": "vaccination",
            "next_due_date": date_window("vaccination_due"),
        },
        "vaccination_due",
        "Vaccination due",
        lambda record: _cattle_message(record, cattle_name, "Vaccination is due"),
        "next_due_date",
    )
    await collect(
        "health_records",
        {
            "record_type": "deworming",
            "next_due_date": date_window("deworming_due"),
        },
        "deworming_due",
        "Deworming due",
        lambda record: _cattle_message(record, cattle_name, "Deworming is due"),
        "next_due_date",
    )
    await collect(
        "medicines",
        {"expiry_date": date_window("medicine_expiry")},
        "medicine_expiry",
        "Medicine expiry",
        lambda record: f"{record.get('name', 'Medicine')} expires on {record.get('expiry_date')}.",
        "expiry_date",
    )
    await collect(
        "feed_items",
        {"$expr": {"$lte": ["$quantity", "$minimum_stock"]}},
        "low_feed_stock",
        "Low feed stock",
        lambda record: f"{record.get('name', 'Feed')} stock is at or below its configured minimum.",
        "updated_at",
    )
    await collect(
        "medicines",
        {"$expr": {"$lte": ["$quantity", "$minimum_stock"]}},
        "low_medicine_stock",
        "Low medicine stock",
        lambda record: f"{record.get('name', 'Medicine')} stock is at or below its configured minimum.",
        "updated_at",
    )
    await collect(
        "cattle",
        {"insurance_expiry_date": date_window("insurance_expiry")},
        "insurance_expiry",
        "Insurance expiry",
        lambda record: f"Insurance for {record.get('name') or record.get('cattle_id', 'cattle')} expires on {record.get('insurance_expiry_date')}.",
        "insurance_expiry_date",
    )
    await collect(
        "milk_sales",
        {
            "payment_due_date": date_window("customer_payment_due"),
            "outstanding_amount": {"$gt": 0},
        },
        "customer_payment_due",
        "Customer payment due",
        lambda record: _payment_due_message(record, customer_name),
        "payment_due_date",
    )
    return {"generated_or_existing": len(generated)}


@router.get("/preferences")
async def get_notification_preferences(current_user: dict = Depends(get_current_user)):
    preferences = await database.notification_preferences.find_one({
        "farm_id": current_user["farm_id"],
        "user_id": current_user["id"],
    })
    result = {category: True for category in NOTIFICATION_CATEGORIES}
    days_before = _default_days_before()
    if preferences:
        result.update({
            category: preferences[category]
            for category in NOTIFICATION_CATEGORIES
            if isinstance(preferences.get(category), bool)
        })
        stored_days = preferences.get("days_before", {})
        if isinstance(stored_days, dict):
            for category in DATE_REMINDER_CATEGORIES:
                days = stored_days.get(category)
                if isinstance(days, int) and not isinstance(days, bool) and 0 <= days <= MAX_REMINDER_DAYS:
                    days_before[category] = days
    return {**result, "days_before": days_before}


@router.put("/preferences")
async def update_notification_preferences(payload: dict, current_user: dict = Depends(get_current_user)):
    allowed = set(NOTIFICATION_CATEGORIES)
    invalid = set(payload) - allowed - {"days_before"}
    if invalid:
        raise HTTPException(422, detail=f"Unknown notification categories: {', '.join(sorted(invalid))}")
    category_values = {key: value for key, value in payload.items() if key in allowed}
    if any(not isinstance(value, bool) for value in category_values.values()):
        raise HTTPException(422, detail="Preferences must contain boolean category values")
    if not category_values and "days_before" not in payload:
        raise HTTPException(422, detail="At least one notification preference must be provided")
    query = {"farm_id": current_user["farm_id"], "user_id": current_user["id"]}
    existing = await database.notification_preferences.find_one(query) or {}
    preferences = {category: True for category in allowed}
    preferences.update({
        category: existing[category]
        for category in allowed
        if isinstance(existing.get(category), bool)
    })
    preferences.update(category_values)
    days_before = _validated_days_before(existing.get("days_before", {}))
    if "days_before" in payload:
        requested_days = payload["days_before"]
        validated_days = _validated_days_before(requested_days)
        days_before.update({category: validated_days[category] for category in requested_days})
    preferences["days_before"] = days_before
    await database.notification_preferences.update_one(
        query,
        {"$set": {**preferences, "updated_at": datetime.now(timezone.utc)}},
        upsert=True,
    )
    return preferences


@router.patch("/{notification_id}/read")
async def mark_read(notification_id: str, current_user: dict = Depends(get_current_user)):
    if not ObjectId.is_valid(notification_id):
        raise HTTPException(404, detail="Notification not found")
    result = await database.notifications.update_one(
        {
            "_id": ObjectId(notification_id),
            "farm_id": current_user["farm_id"],
            "user_id": current_user["id"],
        },
        {"$set": {"read_at": datetime.now(timezone.utc)}},
    )
    if result.matched_count != 1:
        raise HTTPException(404, detail="Notification not found")
    return {"id": notification_id, "read": True}
