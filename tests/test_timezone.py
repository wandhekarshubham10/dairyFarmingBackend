import asyncio
from datetime import datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from app.resources import routes as resource_routes


def test_asia_kolkata_timezone_is_available():
    local_time = datetime(2026, 1, 1, tzinfo=ZoneInfo("Asia/Kolkata"))

    assert local_time.utcoffset() == timedelta(hours=5, minutes=30)


def test_dashboard_summary_runs_with_empty_collections(monkeypatch):
    class EmptyCursor:
        async def to_list(self, length):
            return []

    class EmptyCollection:
        async def aggregate(self, _pipeline):
            return EmptyCursor()

        async def count_documents(self, _query):
            return 0

    collections = {
        name: EmptyCollection()
        for name in (
            "cattle",
            "milk_records",
            "income",
            "expenses",
            "milk_sales",
            "breeding_records",
            "health_records",
            "medicines",
            "feed_items",
        )
    }
    monkeypatch.setattr(resource_routes, "database", SimpleNamespace(**collections))

    result = asyncio.run(resource_routes._dashboard_summary("test-farm"))

    assert result["total_cattle"] == 0
    assert result["today_milk_litres"] == 0
