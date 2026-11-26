import asyncio
from types import SimpleNamespace

import pytest
from bson import ObjectId
from fastapi import HTTPException

from app.notifications import routes as notification_routes


def test_saved_preferences_can_be_read_and_updated_again(monkeypatch):
    farm_id = "farm-notifications-test"
    user_id = "user-notifications-test"

    class FakePreferences:
        def __init__(self):
            self.document = {
                "_id": "preference-id",
                "farm_id": farm_id,
                "user_id": user_id,
                "calving": False,
                "updated_at": "2026-11-24T00:00:00Z",
            }

        async def find_one(self, query):
            assert query == {"farm_id": farm_id, "user_id": user_id}
            return self.document.copy()

        async def update_one(self, query, update, upsert):
            assert query == {"farm_id": farm_id, "user_id": user_id}
            assert upsert is True
            self.document.update(update["$set"])

    preferences = FakePreferences()
    monkeypatch.setattr(
        notification_routes,
        "database",
        SimpleNamespace(notification_preferences=preferences),
    )
    current_user = {"farm_id": farm_id, "id": user_id}

    result = asyncio.run(notification_routes.get_notification_preferences(current_user))
    assert result["calving"] is False
    assert "updated_at" not in result
    assert set(result) == {*notification_routes.NOTIFICATION_CATEGORIES, "days_before"}
    assert result["days_before"]["calving"] == 30

    result["calving"] = True
    result["days_before"]["calving"] = 14
    updated = asyncio.run(
        notification_routes.update_notification_preferences(result, current_user)
    )
    assert updated["calving"] is True
    assert updated["days_before"]["calving"] == 14
    assert set(updated) == {*notification_routes.NOTIFICATION_CATEGORIES, "days_before"}
    assert preferences.document["updated_at"]

    partial_update = asyncio.run(
        notification_routes.update_notification_preferences(
            {"days_before": {"medicine_expiry": 7}},
            current_user,
        )
    )
    assert partial_update["days_before"]["calving"] == 14
    assert partial_update["days_before"]["medicine_expiry"] == 7


@pytest.mark.parametrize("value", [366, -1, True, 1.5, "14"])
def test_reminder_lead_time_rejects_invalid_values(value):
    with pytest.raises(HTTPException) as error:
        notification_routes._validated_days_before({"calving": value})
    assert error.value.status_code == 422


def test_reminder_date_window_uses_configured_days():
    today = notification_routes.date(2026, 11, 24)

    assert notification_routes._reminder_date_window(today, 14) == {
        "$gte": "2026-11-24",
        "$lte": "2026-12-08",
    }
    assert notification_routes._reminder_date_window(today, 0) == {
        "$gte": "2026-11-24",
        "$lte": "2026-11-24",
    }


def test_related_reminder_messages_use_names():
    async def resolve_name(_record):
        return "Lakshmi"

    cattle_message = asyncio.run(
        notification_routes._cattle_message({}, resolve_name, "Vaccination is due")
    )
    payment_message = asyncio.run(
        notification_routes._payment_due_message(
            {"outstanding_amount": 120},
            resolve_name,
        )
    )

    assert cattle_message == "Vaccination is due for Lakshmi."
    assert payment_message == "Payment due for Lakshmi; outstanding balance is ₹120."


def test_inbox_replaces_legacy_cattle_ids_with_names(monkeypatch):
    farm_id = "farm-notifications-test"
    user_id = "user-notifications-test"
    notification_id = ObjectId()
    health_id = ObjectId()
    cattle_id = ObjectId()
    notification = {
        "_id": notification_id,
        "reference_id": str(health_id),
        "farm_id": farm_id,
        "user_id": user_id,
        "category": "vaccination_due",
        "title": "Vaccination due",
        "message": f"Vaccination is due for cattle {cattle_id}.",
        "due_date": "2026-11-26",
    }

    class FakeCursor:
        def sort(self, _fields):
            return self

        def limit(self, _count):
            return self

        async def to_list(self, length):
            assert length == 100
            return [notification]

    class FakeNotifications:
        def find(self, query):
            assert query == {"farm_id": farm_id, "user_id": user_id}
            return FakeCursor()

        async def update_one(self, query, update):
            assert query == {
                "_id": notification_id,
                "farm_id": farm_id,
                "user_id": user_id,
            }
            notification.update(update["$set"])

    class FakeCollection:
        def __init__(self, record_id, record):
            self.record_id = record_id
            self.record = record

        async def find_one(self, query):
            assert query["farm_id"] == farm_id
            return self.record if query["_id"] == self.record_id else None

    class FakeDatabase:
        notifications = FakeNotifications()

        def __getitem__(self, collection_name):
            records = {
                "health_records": FakeCollection(
                    health_id,
                    {"_id": health_id, "farm_id": farm_id, "cattle_id": str(cattle_id)},
                ),
                "cattle": FakeCollection(
                    cattle_id,
                    {"_id": cattle_id, "farm_id": farm_id, "name": "Lakshmi"},
                ),
            }
            return records[collection_name]

    monkeypatch.setattr(notification_routes, "database", FakeDatabase())
    inbox = asyncio.run(notification_routes.list_notifications({
        "farm_id": farm_id,
        "id": user_id,
    }))

    assert inbox[0]["message"] == "Vaccination is due for Lakshmi."
    assert notification["message"] == inbox[0]["message"]


def test_legacy_payment_reminder_uses_customer_name(monkeypatch):
    farm_id = "farm-notifications-test"
    sale_id = ObjectId()
    customer_id = ObjectId()

    class FakeCollection:
        def __init__(self, record_id, record):
            self.record_id = record_id
            self.record = record

        async def find_one(self, query):
            assert query["farm_id"] == farm_id
            return self.record if query["_id"] == self.record_id else None

    class FakeDatabase:
        def __getitem__(self, collection_name):
            records = {
                "milk_sales": FakeCollection(
                    sale_id,
                    {
                        "_id": sale_id,
                        "farm_id": farm_id,
                        "customer_id": str(customer_id),
                        "outstanding_amount": 32,
                    },
                ),
                "customers": FakeCollection(
                    customer_id,
                    {"_id": customer_id, "farm_id": farm_id, "name": "Ramesh"},
                ),
            }
            return records[collection_name]

    monkeypatch.setattr(notification_routes, "database", FakeDatabase())
    message = asyncio.run(notification_routes._legacy_notification_message({
        "category": "customer_payment_due",
        "reference_id": str(sale_id),
        "message": f"Milk sale {sale_id} has an outstanding balance of ₹32.",
    }, farm_id))

    assert message == "Payment due for Ramesh; outstanding balance is ₹32."
