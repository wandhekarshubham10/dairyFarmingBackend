from datetime import date, datetime, timedelta
from io import BytesIO
from typing import Any
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import StreamingResponse
from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill
from bson import ObjectId
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4, landscape
from reportlab.platypus import SimpleDocTemplate, Table, TableStyle

from app.authentication.dependencies import get_current_user
from app.database.mongo import aggregate_to_list, database

router = APIRouter(prefix="/reports", tags=["reports"])


REPORT_COLLECTIONS = {
    "cattle": ("cattle", ["cattle_id", "name", "ear_tag_number", "type", "breed", "gender", "status"]),
    "milk": ("milk_records", ["date", "cattle_id", "session", "quantity_litres", "fat_percentage", "snf_percentage", "sale_eligible"]),
    "breeding": ("breeding_records", ["cattle_id", "heat_detection_date", "insemination_date", "status", "expected_calving_date"]),
    "calving": ("calving_records", ["mother_cattle_id", "calf_name", "calving_date", "calf_gender", "birth_weight_kg"]),
    "health": ("health_records", ["cattle_id", "date", "record_type", "diagnosis", "treatment_end_date", "withdrawal_until"]),
    "medicines": ("medicines", ["name", "category", "batch_number", "quantity", "minimum_stock", "expiry_date"]),
    "feed": ("feed_items", ["name", "category", "quantity", "minimum_stock", "unit", "rate"]),
    "inventory": ("inventory", ["name", "category", "quantity", "minimum_stock", "unit", "expiry_date"]),
    "suppliers": ("suppliers", ["name", "mobile_number", "email", "address"]),
    "customers": ("customers", ["name", "mobile_number", "customer_type", "milk_rate"]),
    "sales": ("milk_sales", ["customer_id", "sale_date", "quantity_litres", "rate_per_litre", "total_amount", "amount_paid", "payment_date", "payment_due_date", "outstanding_amount"]),
    "income": ("income", ["date", "category", "amount", "description"]),
    "expenses": ("expenses", ["date", "category", "amount", "description"]),
    "staff": ("staff", ["name", "mobile_number", "joining_date", "salary", "job_role", "status"]),
    "attendance": ("attendance", ["staff_id", "date", "status"]),
    "purchases": ("cattle_purchases", ["cattle_id", "purchase_date", "purchase_price", "seller_name"]),
    "cattle-sales": ("cattle_sales", ["cattle_id", "sale_date", "sale_price", "buyer_name"]),
}
REPORT_DATE_FIELDS = {
    "cattle": "purchase_date",
    "milk": "date",
    "breeding": "heat_detection_date",
    "calving": "calving_date",
    "health": "date",
    "medicines": "purchase_date",
    "inventory": "expiry_date",
    "sales": "sale_date",
    "income": "date",
    "expenses": "date",
    "staff": "joining_date",
    "attendance": "date",
    "purchases": "purchase_date",
    "cattle-sales": "sale_date",
}


def _validate_date_range(start: str | None, end: str | None) -> tuple[str | None, str | None]:
    try:
        start_date = date.fromisoformat(start) if start else None
        end_date = date.fromisoformat(end) if end else None
    except ValueError as error:
        raise HTTPException(422, detail="Dates must use YYYY-MM-DD format") from error
    if start_date and end_date and start_date > end_date:
        raise HTTPException(422, detail="Start date must not be after end date")
    return start_date.isoformat() if start_date else None, end_date.isoformat() if end_date else None


@router.get("/overview")
async def overview(
    current_user: dict = Depends(get_current_user),
    days: int = Query(30, ge=7, le=365),
):
    farm_id = current_user["farm_id"]
    end = datetime.now(ZoneInfo("Asia/Kolkata")).date()
    start = end - timedelta(days=days - 1)
    start_iso, end_iso = start.isoformat(), end.isoformat()
    daily_milk = await aggregate_to_list(database.milk_records, [
        {"$match": {"farm_id": farm_id, "date": {"$gte": start_iso, "$lte": end_iso}}},
        {"$group": {"_id": "$date", "litres": {"$sum": "$quantity_litres"}}},
        {"$sort": {"_id": 1}},
    ], length=days)
    distribution = await aggregate_to_list(database.cattle, [
        {"$match": {"farm_id": farm_id, "is_archived": {"$ne": True}, "status": {"$nin": ["sold", "deceased"]}}},
        {"$group": {"_id": "$type", "count": {"$sum": 1}}},
        {"$sort": {"_id": 1}},
    ], length=10)
    monthly_finance = await aggregate_to_list(database.income, [
        {"$match": {"farm_id": farm_id, "date": {"$gte": start_iso, "$lte": end_iso}}},
        {"$group": {"_id": {"$substr": ["$date", 0, 7]}, "income": {"$sum": "$amount"}}},
        {"$sort": {"_id": 1}},
    ], length=400)
    expense_rows = await aggregate_to_list(database.expenses, [
        {"$match": {"farm_id": farm_id, "date": {"$gte": start_iso, "$lte": end_iso}}},
        {"$group": {"_id": {"$substr": ["$date", 0, 7]}, "expenses": {"$sum": "$amount"}}},
    ], length=400)
    sales_rows = await aggregate_to_list(database.milk_sales, [
        {"$match": {"farm_id": farm_id, "sale_date": {"$gte": start_iso, "$lte": end_iso}}},
        {"$group": {
            "_id": {"$substr": ["$sale_date", 0, 7]},
            "sales": {"$sum": "$total_amount"},
            "received": {"$sum": "$amount_paid"},
            "outstanding": {"$sum": "$outstanding_amount"},
        }},
    ], length=400)
    expenses_by_month = {row["_id"]: row["expenses"] for row in expense_rows}
    income_by_month = {row["_id"]: row["income"] for row in monthly_finance}
    sales_by_month = {row["_id"]: row for row in sales_rows}
    finance_months = sorted(set(income_by_month) | set(expenses_by_month) | set(sales_by_month))
    return {
        "period": {"from": start_iso, "to": end_iso},
        "daily_milk": [{"date": row["_id"], "litres": round(row["litres"], 2)} for row in daily_milk],
        "cattle_distribution": [{"type": row["_id"] or "other", "count": row["count"]} for row in distribution],
        "monthly_finance": [
            {
                "month": month,
                "income_inr": round(income_by_month.get(month, 0), 2),
                "expenses_inr": round(expenses_by_month.get(month, 0), 2),
                "milk_sales_inr": round(sales_by_month.get(month, {}).get("sales", 0), 2),
                "milk_sales_received_inr": round(sales_by_month.get(month, {}).get("received", 0), 2),
                "customer_outstanding_inr": round(sales_by_month.get(month, {}).get("outstanding", 0), 2),
            }
            for month in finance_months
        ],
    }


@router.get("/sales/{sale_id}/receipt")
async def sales_receipt(sale_id: str, current_user: dict = Depends(get_current_user)):
    if not ObjectId.is_valid(sale_id):
        raise HTTPException(404, detail="Sale not found")
    sale = await database.milk_sales.find_one({"_id": ObjectId(sale_id), "farm_id": current_user["farm_id"]})
    if not sale:
        raise HTTPException(404, detail="Sale not found")
    customer = await database.customers.find_one({"_id": ObjectId(sale["customer_id"]), "farm_id": current_user["farm_id"]}) if ObjectId.is_valid(sale.get("customer_id", "")) else None
    output = BytesIO()
    doc = SimpleDocTemplate(output, pagesize=A4)
    rows = [["Milk Sale Receipt"], ["Sale ID", sale_id], ["Customer", customer.get("name", "Unknown") if customer else "Unknown"], ["Date", sale["sale_date"]], ["Quantity", f'{sale["quantity_litres"]} litres'], ["Rate", f'₹{sale["rate_per_litre"]:.2f}'], ["Total", f'₹{sale["total_amount"]:.2f}'], ["Amount paid", f'₹{sale.get("amount_paid", 0):.2f}'], ["Outstanding", f'₹{sale["outstanding_amount"]:.2f}']]
    table = Table(rows, colWidths=[140, 300])
    table.setStyle(TableStyle([("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#2e7d32")), ("TEXTCOLOR", (0, 0), (-1, 0), colors.white), ("SPAN", (0, 0), (-1, 0)), ("ALIGN", (0, 0), (-1, 0), "CENTER"), ("GRID", (0, 0), (-1, -1), 0.5, colors.grey), ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold")]))
    doc.build([table])
    output.seek(0)
    return StreamingResponse(output, media_type="application/pdf", headers={"Content-Disposition": f'inline; filename="sale-{sale_id}-receipt.pdf"'})


@router.get("/financial-summary")
async def financial_summary(current_user: dict = Depends(get_current_user), start: str | None = None, end: str | None = None):
    from_date, to_date = _validate_date_range(start, end)
    income_query = {"farm_id": current_user["farm_id"]}
    expense_query = {"farm_id": current_user["farm_id"]}
    sales_query = {"farm_id": current_user["farm_id"]}
    milk_query = {"farm_id": current_user["farm_id"]}
    if from_date or to_date:
        income_query["date"] = {}
        expense_query["date"] = {}
        sales_query["sale_date"] = {}
        milk_query["date"] = {}
        if from_date:
            income_query["date"]["$gte"] = from_date
            expense_query["date"]["$gte"] = from_date
            sales_query["sale_date"]["$gte"] = from_date
            milk_query["date"]["$gte"] = from_date
        if to_date:
            income_query["date"]["$lte"] = to_date
            expense_query["date"]["$lte"] = to_date
            sales_query["sale_date"]["$lte"] = to_date
            milk_query["date"]["$lte"] = to_date
    income = await aggregate_to_list(database.income, [{"$match": income_query}, {"$group": {"_id": "$category", "amount": {"$sum": "$amount"}}}], 100)
    expenses = await aggregate_to_list(database.expenses, [{"$match": expense_query}, {"$group": {"_id": "$category", "amount": {"$sum": "$amount"}}}], 100)
    sales = await aggregate_to_list(database.milk_sales, [{"$match": sales_query}, {"$group": {"_id": None, "sales": {"$sum": "$total_amount"}, "outstanding": {"$sum": "$outstanding_amount"}, "litres": {"$sum": "$quantity_litres"}}}], 1)
    milk = await aggregate_to_list(database.milk_records, [{"$match": milk_query}, {"$group": {"_id": None, "litres": {"$sum": "$quantity_litres"}}}], 1)
    income_total = sum(row["amount"] for row in income)
    expense_total = sum(row["amount"] for row in expenses)
    sales_row = sales[0] if sales else {"sales": 0, "outstanding": 0, "litres": 0}
    milk_litres = milk[0]["litres"] if milk else 0
    return {
        "period": {"from": from_date, "to": to_date},
        "income_by_category": {row["_id"] or "other": round(row["amount"], 2) for row in income},
        "expenses_by_category": {row["_id"] or "other": round(row["amount"], 2) for row in expenses},
        "income_total": round(income_total, 2),
        "expense_total": round(expense_total, 2),
        "profit_loss": round(income_total - expense_total, 2),
        "milk_sales": round(sales_row["sales"], 2),
        "customer_outstanding": round(sales_row["outstanding"], 2),
        "sold_milk_litres": round(sales_row["litres"], 2),
        "produced_milk_litres": round(milk_litres, 2),
        "cost_per_litre": round(expense_total / milk_litres, 2) if milk_litres else 0,
    }


@router.get("/{module}/export")
async def export_report(
    module: str,
    current_user: dict = Depends(get_current_user),
    file_format: str = Query("xlsx", alias="format", pattern="^(xlsx|pdf)$"),
    from_date: str | None = None,
    to_date: str | None = None,
):
    if current_user["role"] == "viewer":
        if not ObjectId.is_valid(current_user["farm_id"]):
            raise HTTPException(401, detail="Invalid farm session")
        farm = await database.farms.find_one({"_id": ObjectId(current_user["farm_id"])}, {"settings.viewer_exports_enabled": 1})
        if not farm or not farm.get("settings", {}).get("viewer_exports_enabled", False):
            raise HTTPException(403, detail="Report exports are disabled by farm settings")
    config = REPORT_COLLECTIONS.get(module)
    if not config:
        raise HTTPException(404, detail="Unknown report")
    start, end = _validate_date_range(from_date, to_date)
    collection_name, columns = config
    query: dict[str, Any] = {"farm_id": current_user["farm_id"]}
    if start or end:
        date_field = REPORT_DATE_FIELDS.get(module)
        if not date_field:
            raise HTTPException(422, detail="Date filtering is not available for this report")
        query[date_field] = {}
        if start:
            query[date_field]["$gte"] = start
        if end:
            query[date_field]["$lte"] = end
    date_field = REPORT_DATE_FIELDS.get(module)
    cursor = database[collection_name].find(query, {column: 1 for column in columns})
    if date_field:
        cursor = cursor.sort(date_field, -1)
    rows = await cursor.limit(10000).to_list(length=10000)
    values = [[column.replace("_", " ").title() for column in columns]]
    for row in rows:
        values.append([str(row.get(column, "")) for column in columns])

    output = BytesIO()
    if file_format == "xlsx":
        workbook = Workbook()
        sheet = workbook.active
        sheet.title = module[:31]
        for row in values:
            sheet.append(row)
        for cell in sheet[1]:
            cell.font = Font(bold=True, color="FFFFFF")
            cell.fill = PatternFill("solid", fgColor="176B45")
        sheet.freeze_panes = "A2"
        sheet.auto_filter.ref = sheet.dimensions
        for column_cells in sheet.columns:
            width = min(max(len(str(cell.value or "")) for cell in column_cells) + 2, 36)
            sheet.column_dimensions[column_cells[0].column_letter].width = width
        workbook.save(output)
        content_type = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        suffix = "xlsx"
    else:
        document = SimpleDocTemplate(output, pagesize=landscape(A4), title=f"{module.title()} report")
        table = Table(values, repeatRows=1)
        table.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#176B45")),
            ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
            ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
            ("GRID", (0, 0), (-1, -1), 0.25, colors.HexColor("#D7E2DC")),
            ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#F4F7F5")]),
            ("FONTSIZE", (0, 0), (-1, -1), 8),
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ]))
        document.build([table])
        content_type = "application/pdf"
        suffix = "pdf"
    output.seek(0)
    return StreamingResponse(
        output,
        media_type=content_type,
        headers={"Content-Disposition": f'attachment; filename="{module}-report.{suffix}"'},
    )
