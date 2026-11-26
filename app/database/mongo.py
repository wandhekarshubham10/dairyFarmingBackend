from pymongo import AsyncMongoClient
from pymongo import ASCENDING

from app.config import settings

client = AsyncMongoClient(settings.mongodb_uri)
database = client[settings.mongodb_database]


async def aggregate_to_list(collection, pipeline: list[dict], length: int) -> list[dict]:
    cursor = await collection.aggregate(pipeline)
    return await cursor.to_list(length=length)


async def ensure_indexes() -> None:
    await database.users.create_index([("email", ASCENDING)], unique=True)
    await database.users.create_index([("farm_id", ASCENDING)])
    await database.farms.create_index([("name", ASCENDING)])
    await database.password_reset_tokens.create_index([("expires_at", ASCENDING)], expireAfterSeconds=0)
    await database.password_reset_tokens.create_index([("token_hash", ASCENDING)], unique=True)
    await database.rate_limits.create_index([("expires_at", ASCENDING)], expireAfterSeconds=0)
    await database.cattle.create_index(
        [("farm_id", ASCENDING), ("ear_tag_number", ASCENDING)],
        unique=True,
        partialFilterExpression={"ear_tag_number": {"$type": "string"}},
    )
    await database.cattle.create_index([("farm_id", ASCENDING), ("cattle_id", ASCENDING)], unique=True)
    await database.cattle.create_index([("farm_id", ASCENDING), ("insurance_expiry_date", ASCENDING)])
    await database.milk_records.create_index(
        [("farm_id", ASCENDING), ("cattle_id", ASCENDING), ("date", ASCENDING), ("session", ASCENDING)],
        unique=True,
    )
    await database.milk_records.create_index([("farm_id", ASCENDING), ("date", ASCENDING)])
    await database.breeding_records.create_index([("farm_id", ASCENDING), ("expected_calving_date", ASCENDING)])
    await database.health_records.create_index([("farm_id", ASCENDING), ("follow_up_date", ASCENDING)])
    await database.health_records.create_index([("farm_id", ASCENDING), ("withdrawal_until", ASCENDING)])
    await database.health_records.create_index([("farm_id", ASCENDING), ("record_type", ASCENDING), ("next_due_date", ASCENDING)])
    await database.medicines.create_index([("farm_id", ASCENDING), ("expiry_date", ASCENDING)])
    await database.income.create_index([("farm_id", ASCENDING), ("date", ASCENDING)])
    await database.expenses.create_index([("farm_id", ASCENDING), ("date", ASCENDING)])
    await database.milk_sales.create_index([("farm_id", ASCENDING), ("sale_date", ASCENDING)])
    await database.milk_sales.create_index([("farm_id", ASCENDING), ("payment_due_date", ASCENDING), ("outstanding_amount", ASCENDING)])
    await database.notifications.create_index([("farm_id", ASCENDING), ("user_id", ASCENDING), ("read_at", ASCENDING), ("due_date", ASCENDING)])
    for collection in (
        "breeding_records", "calving_records", "health_records", "medicines",
        "salary_records", "salary_advances",
        "medicine_transactions", "feed_items", "feed_records", "inventory",
        "suppliers", "customers", "milk_sales", "payments", "income", "expenses",
        "staff", "attendance", "cattle_purchases", "cattle_sales", "notifications",
        "custom_field_definitions", "audit_logs", "cattle_files", "stock_transactions",
    ):
        await database[collection].create_index([("farm_id", ASCENDING)])
    await database.custom_field_definitions.create_index(
        [("farm_id", ASCENDING), ("module", ASCENDING), ("key", ASCENDING)],
        unique=True,
    )
    await database.notifications.create_index(
        [
            ("farm_id", ASCENDING),
            ("user_id", ASCENDING),
            ("category", ASCENDING),
            ("reference_id", ASCENDING),
            ("due_date", ASCENDING),
        ],
        unique=True,
        partialFilterExpression={"reference_id": {"$type": "string"}},
    )
