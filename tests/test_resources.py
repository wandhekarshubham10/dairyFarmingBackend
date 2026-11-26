import asyncio
import pytest
from bson import ObjectId
from fastapi import HTTPException
from types import SimpleNamespace

from app.resources import routes as resource_routes
from app.resources.routes import BulkMilkInput, _check_cattle, _validate_payload, cattle_history
from app.reports.routes import _validate_date_range
from pydantic import ValidationError


def test_cattle_payload_validates_required_enum_fields():
    values = {
        "cattle_id": "C-001",
        "name": "Lakshmi",
        "type": "cow",
        "gender": "female",
        "status": "lactating",
    }
    assert _validate_payload("cattle", values) == values


def test_milk_rejects_negative_quantity_and_invalid_session():
    with pytest.raises(HTTPException) as negative:
        _validate_payload("milk", {
            "cattle_id": "000000000000000000000001",
            "date": "2026-11-22",
            "session": "morning",
            "quantity_litres": -1,
        })
    assert negative.value.status_code == 422

    with pytest.raises(HTTPException) as invalid_session:
        _validate_payload("milk", {
            "cattle_id": "000000000000000000000001",
            "date": "2026-11-22",
            "session": "overnight",
            "quantity_litres": 4,
        })
    assert "session" in invalid_session.value.detail


def test_bulk_milk_payload_validates_calendar_date_and_positive_quantities():
    valid = BulkMilkInput(
        date="2026-11-22",
        session="morning",
        records=[{"cattle_id": "cattle-one", "quantity_litres": 4.5}],
    )
    assert len(valid.records) == 1
    with pytest.raises(ValidationError):
        BulkMilkInput(
            date="2026-02-31",
            session="morning",
            records=[{"cattle_id": "cattle-one", "quantity_litres": 4.5}],
        )
    with pytest.raises(ValidationError):
        BulkMilkInput(
            date="2026-11-22",
            session="morning",
            records=[{"cattle_id": "cattle-one", "quantity_litres": 0}],
        )


def test_resource_rejects_unknown_fields():
    with pytest.raises(HTTPException) as invalid_field:
        _validate_payload("cattle", {
            "cattle_id": "C-001",
            "name": "Lakshmi",
            "type": "cow",
            "gender": "female",
            "status": "active",
            "farm_id": "attacker-controlled",
        })
    assert "Unsupported fields" in invalid_field.value.detail


def test_report_date_range_validation():
    assert _validate_date_range("2026-11-01", "2026-11-22") == ("2026-11-01", "2026-11-22")
    with pytest.raises(HTTPException) as invalid_range:
        _validate_date_range("2026-11-23", "2026-11-22")
    assert "Start date" in invalid_range.value.detail


def test_cattle_lookup_is_farm_scoped(monkeypatch):
    animal_id = ObjectId()
    animal = {"_id": animal_id, "farm_id": "farm-one", "name": "Lakshmi"}

    class FakeCattle:
        async def find_one(self, query):
            return animal if query.get("_id") == animal_id and query.get("farm_id") == animal["farm_id"] else None

    monkeypatch.setattr(resource_routes, "database", SimpleNamespace(cattle=FakeCattle()))
    assert asyncio.run(_check_cattle("farm-one", str(animal_id)))["name"] == "Lakshmi"
    with pytest.raises(HTTPException) as cross_farm:
        asyncio.run(_check_cattle("farm-two", str(animal_id)))
    assert cross_farm.value.status_code == 404


def test_cattle_history_scopes_every_collection_to_farm(monkeypatch):
    animal_id = ObjectId()
    farm_id = "farm-history-test"
    seen_queries = []

    class FakeCursor:
        def sort(self, *_args):
            return self

        def limit(self, *_args):
            return self

        async def to_list(self, length):
            assert length == 100
            return []

    class FakeCollection:
        async def find_one(self, query, *_args):
            seen_queries.append(("cattle", query))
            return {"_id": animal_id, "farm_id": farm_id, "name": "Lakshmi"}

        def find(self, query):
            seen_queries.append(("history", query))
            return FakeCursor()

    class FakeDatabase:
        cattle = FakeCollection()

        def __getitem__(self, _name):
            return FakeCollection()

    monkeypatch.setattr(resource_routes, "database", FakeDatabase())
    result = asyncio.run(cattle_history(str(animal_id), {
        "id": "test-user",
        "farm_id": farm_id,
        "role": "viewer",
    }))
    assert result["animal"]["name"] == "Lakshmi"
    assert set(result["history"]) == {"milk", "breeding", "calving", "health", "feed", "purchases", "sales"}
    assert seen_queries
    assert all(query["farm_id"] == farm_id for _, query in seen_queries)
