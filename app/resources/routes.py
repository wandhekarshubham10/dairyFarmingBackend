from datetime import date, datetime, timedelta, timezone
import ast
import re
from typing import Any, Literal
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

from bson import ObjectId
from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, ConfigDict, Field, field_validator
from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError

from app.authentication.dependencies import get_current_user, require_admin
from app.database.mongo import aggregate_to_list, client, database

router = APIRouter(prefix="/resources", tags=["farm modules"])


class ResourceInput(BaseModel):
    model_config = ConfigDict(extra="allow")


class BulkMilkRecord(BaseModel):
    model_config = ConfigDict(extra="forbid")

    cattle_id: str = Field(min_length=1, max_length=100)
    quantity_litres: float = Field(gt=0, allow_inf_nan=False)
    fat_percentage: float | None = Field(default=None, ge=0, le=100, allow_inf_nan=False)
    snf_percentage: float | None = Field(default=None, ge=0, le=100, allow_inf_nan=False)
    notes: str = Field(default="", max_length=500)

    @field_validator("quantity_litres", mode="before")
    @classmethod
    def quantity_must_not_be_boolean(cls, value):
        if isinstance(value, bool):
            raise ValueError("quantity_litres must be a number, not a boolean")
        return value


class MedicineUsageInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    medicine_id: str = Field(min_length=1)
    cattle_id: str = Field(min_length=1)
    date: str
    quantity_used: float = Field(gt=0, allow_inf_nan=False)
    dosage: str = Field(default="", max_length=300)
    notes: str = Field(default="", max_length=500)


class MilkPaymentInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    amount: float = Field(gt=0, allow_inf_nan=False)
    payment_date: str
    payment_mode: str = Field(min_length=1, max_length=50)
    notes: str = Field(default="", max_length=500)


class BreedingLifecycleInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["confirm_pregnancy", "mark_failed", "record_dry_off", "record_actual_calving"]
    date: str
    veterinary_notes: str = Field(default="", max_length=1000)


class BulkMilkInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    date: str
    session: Literal["morning", "afternoon", "evening"]
    records: list[BulkMilkRecord] = Field(min_length=1, max_length=100)

    @field_validator("date")
    @classmethod
    def date_must_be_iso_format(cls, value):
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
            raise ValueError("date must use YYYY-MM-DD format")
        try:
            date.fromisoformat(value)
        except ValueError as error:
            raise ValueError("date must be a valid calendar date") from error
        return value


MODULES: dict[str, dict[str, Any]] = {
    "cattle": {
        "collection": "cattle",
        "required": ("cattle_id", "name", "type", "gender", "status"),
        "fields": {
            "cattle_id", "name", "ear_tag_number", "type", "breed", "gender",
            "date_of_birth", "color", "weight_kg", "purchase_date", "purchase_price",
            "seller_details", "mother_id", "father_id", "insurance_expiry_date",
            "status", "notes", "custom_fields",
        },
        "search": ("cattle_id", "name", "ear_tag_number", "breed"),
    },
    "milk": {
        "collection": "milk_records",
        "required": ("cattle_id", "date", "session", "quantity_litres"),
        "fields": {
            "cattle_id", "date", "session", "quantity_litres", "fat_percentage",
            "snf_percentage", "wastage_litres", "calf_consumed_litres", "correction_reason", "notes", "custom_fields",
        },
        "search": ("cattle_id", "date", "session"),
    },
    "breeding": {
        "collection": "breeding_records",
        "required": ("cattle_id", "heat_detection_date", "breeding_method", "status"),
        "fields": {
            "cattle_id", "heat_detection_date", "insemination_date", "breeding_method",
            "bull_semen_details", "pregnancy_confirmation_date", "status",
            "expected_calving_date", "actual_calving_date", "veterinary_notes",
            "custom_fields",
        },
        "search": ("cattle_id", "breeding_method", "status"),
    },
    "calving": {
        "collection": "calving_records",
        "required": ("mother_cattle_id", "calving_date", "calf_gender"),
        "fields": {
            "mother_cattle_id", "father_cattle_id", "calving_date", "calf_name",
            "calf_gender", "calf_breed", "birth_weight_kg", "calving_type",
            "health_condition", "notes", "custom_fields",
        },
        "search": ("mother_cattle_id", "calf_name", "calving_date"),
    },
    "health": {
        "collection": "health_records",
        "required": ("cattle_id", "date", "record_type"),
        "fields": {
            "cattle_id", "date", "record_type", "symptoms", "diagnosis", "medicine",
            "dosage", "treatment_start_date", "treatment_end_date",
            "withdrawal_until", "veterinary_name", "follow_up_date", "next_due_date", "notes",
            "custom_fields",
        },
        "search": ("cattle_id", "record_type", "diagnosis"),
    },
    "medicines": {
        "collection": "medicines",
        "required": ("name", "quantity", "unit"),
        "fields": {
            "name", "manufacturer", "category", "batch_number", "purchase_date",
            "expiry_date", "quantity", "minimum_stock", "unit", "purchase_price",
            "supplier_id", "storage_instructions", "custom_fields",
        },
        "search": ("name", "category", "batch_number"),
    },
    "feed": {
        "collection": "feed_items",
        "required": ("name", "category", "unit", "quantity"),
        "fields": {
            "name", "category", "unit", "rate", "quantity", "minimum_stock",
            "supplier_id", "custom_fields",
        },
        "search": ("name", "category"),
    },
    "feed-records": {
        "collection": "feed_records",
        "required": ("date", "feed_item_id", "quantity"),
        "fields": {
            "date", "feed_item_id", "cattle_id", "group_name", "quantity", "unit",
            "cost", "notes", "custom_fields",
        },
        "search": ("date", "feed_item_id", "cattle_id", "group_name"),
    },
    "inventory": {
        "collection": "inventory",
        "required": ("name", "category", "unit", "quantity"),
        "fields": {
            "name", "category", "unit", "quantity", "minimum_stock", "rate",
            "supplier_id", "expiry_date", "notes", "custom_fields",
        },
        "search": ("name", "category"),
    },
    "suppliers": {
        "collection": "suppliers",
        "required": ("name",),
        "fields": {"name", "mobile_number", "email", "address", "notes", "custom_fields"},
        "search": ("name", "mobile_number", "email"),
    },
    "customers": {
        "collection": "customers",
        "required": ("name",),
        "fields": {
            "name", "mobile_number", "address", "customer_type", "milk_rate",
            "notes", "custom_fields",
        },
        "search": ("name", "mobile_number"),
    },
    "sales": {
        "collection": "milk_sales",
        "required": ("customer_id", "sale_date", "quantity_litres", "rate_per_litre"),
        "fields": {
            "customer_id", "sale_date", "quantity_litres", "rate_per_litre",
            "amount_paid", "payment_mode", "payment_date", "payment_due_date", "notes", "custom_fields",
        },
        "search": ("customer_id", "sale_date", "payment_mode"),
    },
    "income": {
        "collection": "income",
        "required": ("date", "category", "amount"),
        "fields": {"date", "category", "amount", "description", "reference_id", "custom_fields"},
        "search": ("date", "category", "description"),
    },
    "expenses": {
        "collection": "expenses",
        "required": ("date", "category", "amount"),
        "fields": {"date", "category", "amount", "description", "reference_id", "custom_fields"},
        "search": ("date", "category", "description"),
    },
    "staff": {
        "collection": "staff",
        "required": ("name", "mobile_number", "joining_date", "status"),
        "fields": {
            "name", "mobile_number", "address", "joining_date", "salary",
            "job_role", "status", "notes", "custom_fields",
        },
        "search": ("name", "mobile_number", "job_role", "status"),
    },
    "attendance": {
        "collection": "attendance",
        "required": ("staff_id", "date", "status"),
        "fields": {"staff_id", "date", "status", "notes"},
        "search": ("staff_id", "date", "status"),
    },
    "salary": {
        "collection": "salary_records",
        "required": ("staff_id", "period", "gross_salary", "net_salary"),
        "fields": {"staff_id", "period", "period_start", "period_end", "gross_salary", "allowances", "deductions", "advance_recovery", "net_salary", "payment_date", "payment_mode", "notes", "custom_fields"},
        "search": ("staff_id", "period", "payment_mode"),
    },
    "salary-advances": {
        "collection": "salary_advances",
        "required": ("staff_id", "advance_date", "amount"),
        "fields": {"staff_id", "advance_date", "amount", "recovery_month", "recovered_amount", "payment_mode", "notes", "custom_fields"},
        "search": ("staff_id", "recovery_month", "payment_mode"),
    },
    "purchases": {
        "collection": "cattle_purchases",
        "required": ("cattle_id", "purchase_date", "purchase_price"),
        "fields": {
            "cattle_id", "purchase_date", "purchase_price", "seller_name",
            "seller_contact", "notes", "custom_fields",
        },
        "search": ("cattle_id", "seller_name"),
    },
    "cattle-sales": {
        "collection": "cattle_sales",
        "required": ("cattle_id", "sale_date", "sale_price"),
        "fields": {
            "cattle_id", "sale_date", "sale_price", "buyer_name",
            "buyer_contact", "notes", "custom_fields",
        },
        "search": ("cattle_id", "buyer_name"),
    },
    "custom-fields": {
        "collection": "custom_field_definitions",
        "required": ("module", "key", "label", "field_type"),
        "fields": {
            "module", "key", "label", "field_type", "required", "default_value",
            "placeholder", "help_text", "options", "minimum", "maximum",
            "minimum_length", "maximum_length", "decimal_precision", "searchable",
            "filterable", "show_in_table", "sortable", "exportable", "visible",
            "editable", "display_order", "field_group", "active",
            "formula_expression", "relation_module", "relation_field",
        },
        "search": ("module", "key", "label", "field_type"),
    },
    "notifications": {
        "collection": "notifications",
        "required": ("title", "message", "due_date", "category"),
        "fields": {"title", "message", "due_date", "category", "read_at", "reference_id"},
        "search": ("title", "message", "category"),
    },
}

NUMERIC_FIELDS = {
    "weight_kg", "purchase_price", "quantity_litres", "fat_percentage",
    "snf_percentage", "wastage_litres", "calf_consumed_litres", "birth_weight_kg", "quantity", "minimum_stock", "rate",
    "purchase_price", "milk_rate", "rate_per_litre", "amount_paid", "amount",
    "salary", "sale_price", "gross_salary", "allowances", "deductions",
    "advance_recovery", "net_salary", "advance_date", "recovered_amount", "amount",
}
DATE_FIELDS = {
    "date", "date_of_birth", "purchase_date", "heat_detection_date",
    "insemination_date", "pregnancy_confirmation_date", "expected_calving_date",
    "actual_calving_date", "calving_date", "treatment_start_date",
    "treatment_end_date", "withdrawal_until", "follow_up_date", "expiry_date",
    "sale_date", "joining_date", "due_date",
    "payment_date", "payment_due_date", "next_due_date", "insurance_expiry_date",
    "period_start", "period_end", "advance_date",
}


def _validate_payload(module: str, values: dict[str, Any], is_update: bool = False) -> dict[str, Any]:
    config = MODULES[module]
    unknown = set(values) - config["fields"]
    if unknown:
        raise HTTPException(422, detail=f"Unsupported fields: {', '.join(sorted(unknown))}")
    if not is_update:
        missing = [field for field in config["required"] if values.get(field) is None]
        if missing:
            raise HTTPException(422, detail=f"Missing required fields: {', '.join(missing)}")
    for key, value in values.items():
        if key in NUMERIC_FIELDS and value is not None:
            if isinstance(value, bool) or not isinstance(value, (float, int)) or value < 0:
                raise HTTPException(422, detail=f"{key} must be a non-negative number")
        if key in DATE_FIELDS and value is not None:
            try:
                date.fromisoformat(value[:10])
            except (TypeError, ValueError):
                raise HTTPException(422, detail=f"{key} must use YYYY-MM-DD format")
    if module == "milk" and values.get("session") is not None:
        if values.get("session") not in {"morning", "afternoon", "evening"}:
            raise HTTPException(422, detail="session must be morning, afternoon, or evening")
    if module == "sales" and values.get("payment_mode") not in {None, "", "cash", "upi", "bank_transfer", "cheque", "other"}:
        raise HTTPException(422, detail="Unsupported payment mode")
    if module == "cattle":
        if values.get("type") not in {"cow", "buffalo", "goat", "sheep", "other"}:
            raise HTTPException(422, detail="Unsupported animal type")
        if values.get("gender") not in {"male", "female"}:
            raise HTTPException(422, detail="gender must be male or female")
        if values.get("status") not in {"active", "pregnant", "lactating", "dry", "under_treatment", "sold", "deceased"}:
            raise HTTPException(422, detail="Unsupported cattle status")
    if module == "custom-fields":
        if not re.fullmatch(r"[a-z][a-z0-9_]{1,63}", values["key"]):
            raise HTTPException(422, detail="key must be a stable snake_case identifier")
        if values["module"] not in MODULES or values["module"] == "custom-fields":
            raise HTTPException(422, detail="Unsupported custom-field module")
        valid_types = {
            "text", "long_text", "integer", "decimal", "currency", "percentage",
            "date", "date_time", "dropdown", "multi_select", "checkbox", "radio",
            "email", "phone", "url", "image", "file", "formula", "relationship",
        }
        if values["field_type"] not in valid_types:
            raise HTTPException(422, detail="Unsupported custom field type")
    return values


async def _check_cattle(farm_id: str, cattle_id: str) -> dict[str, Any]:
    if not ObjectId.is_valid(cattle_id):
        raise HTTPException(422, detail="Invalid cattle_id")
    animal = await database.cattle.find_one({
        "_id": ObjectId(cattle_id),
        "farm_id": farm_id,
        "is_archived": {"$ne": True},
    })
    if not animal:
        raise HTTPException(404, detail="Cattle not found")
    return animal


async def _check_references(module: str, values: dict[str, Any], farm_id: str) -> None:
    references = {
        "cattle": {
            "mother_id": "cattle",
            "father_id": "cattle",
        },
        "calving": {
            "mother_cattle_id": "cattle",
            "father_cattle_id": "cattle",
        },
        "feed-records": {
            "feed_item_id": "feed_items",
            "cattle_id": "cattle",
        },
        "attendance": {"staff_id": "staff"},
        "salary": {"staff_id": "staff"},
        "salary-advances": {"staff_id": "staff"},
        "sales": {"customer_id": "customers"},
        "medicines": {"supplier_id": "suppliers"},
        "feed": {"supplier_id": "suppliers"},
        "inventory": {"supplier_id": "suppliers"},
    }.get(module, {})
    for field, collection_name in references.items():
        related_id = values.get(field)
        if related_id in (None, ""):
            continue
        if not isinstance(related_id, str) or not ObjectId.is_valid(related_id):
            raise HTTPException(422, detail=f"{field} must reference a valid farm record")
        related = await database[collection_name].find_one({
            "_id": ObjectId(related_id),
            "farm_id": farm_id,
            **({"is_archived": {"$ne": True}} if collection_name == "cattle" else {}),
        })
        if not related:
            raise HTTPException(404, detail=f"Referenced {field} was not found in this farm")


async def _write_audit(user: dict, action: str, module: str, record_id: str, summary: str) -> None:
    await database.audit_logs.insert_one({
        "farm_id": user["farm_id"],
        "user_id": user["id"],
        "action": action,
        "module": module,
        "record_id": record_id,
        "timestamp": datetime.now(timezone.utc),
        "summary": summary[:500],
    })


async def _check_custom_values(farm_id: str, module: str, values: Any) -> None:
    if values is None:
        values = {}
    if not isinstance(values, dict):
        raise HTTPException(422, detail="custom_fields must be an object")
    definitions = await database.custom_field_definitions.find({
        "farm_id": farm_id,
        "module": module,
        "active": {"$ne": False},
    }).to_list(length=500)
    definitions_by_key = {item["key"]: item for item in definitions}
    for key, definition in definitions_by_key.items():
        if definition.get("required") and values.get(key) in (None, ""):
            raise HTTPException(422, detail=f"{definition['label']} is required")
    for key, value in values.items():
        definition = definitions_by_key.get(key)
        if not definition:
            raise HTTPException(422, detail=f"Unknown custom field: {key}")
        field_type = definition["field_type"]
        options = definition.get("options") or []
        if options and value not in options and not (isinstance(value, list) and all(v in options for v in value)):
            raise HTTPException(422, detail=f"Invalid value for {definition['label']}")
        if value in (None, ""):
            continue
        if field_type in {"integer", "decimal", "currency", "percentage"}:
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise HTTPException(422, detail=f"{definition['label']} must be numeric")
            if field_type == "integer" and not isinstance(value, int):
                raise HTTPException(422, detail=f"{definition['label']} must be a whole number")
        elif field_type == "checkbox" and not isinstance(value, bool):
            raise HTTPException(422, detail=f"{definition['label']} must be true or false")
        elif field_type == "multi_select" and (not isinstance(value, list) or not all(isinstance(item, str) for item in value)):
            raise HTTPException(422, detail=f"{definition['label']} must be a list of selections")
        elif field_type in {"text", "long_text", "dropdown", "radio", "email", "phone", "url", "date", "date_time", "relationship", "image", "file"} and not isinstance(value, str):
            raise HTTPException(422, detail=f"{definition['label']} must be text")
        if isinstance(value, (int, float)):
            if definition.get("minimum") is not None and value < definition["minimum"]:
                raise HTTPException(422, detail=f"{definition['label']} is below its minimum")
            if definition.get("maximum") is not None and value > definition["maximum"]:
                raise HTTPException(422, detail=f"{definition['label']} exceeds its maximum")
        if isinstance(value, str):
            if definition.get("minimum_length") is not None and len(value) < definition["minimum_length"]:
                raise HTTPException(422, detail=f"{definition['label']} is shorter than allowed")
            if definition.get("maximum_length") is not None and len(value) > definition["maximum_length"]:
                raise HTTPException(422, detail=f"{definition['label']} is longer than allowed")
            if field_type == "email" and not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", value):
                raise HTTPException(422, detail=f"{definition['label']} must be a valid email address")
            if field_type == "phone" and not re.fullmatch(r"\+?[0-9 ()-]{7,20}", value):
                raise HTTPException(422, detail=f"{definition['label']} must be a valid phone number")
            if field_type == "url" and urlparse(value).scheme not in {"http", "https"}:
                raise HTTPException(422, detail=f"{definition['label']} must be a valid HTTP(S) URL")
            if field_type in {"date", "date_time"}:
                try:
                    date.fromisoformat(value[:10])
                except ValueError:
                    raise HTTPException(422, detail=f"{definition['label']} must use a valid date")
            if field_type == "relationship":
                relation_module = definition.get("relation_module")
                relation_collection = MODULES.get(relation_module or "", {}).get("collection")
                if not relation_collection or not ObjectId.is_valid(value):
                    raise HTTPException(422, detail=f"{definition['label']} must reference a valid record")
                related = await database[relation_collection].find_one({"_id": ObjectId(value), "farm_id": farm_id})
                if not related:
                    raise HTTPException(404, detail=f"Referenced record for {definition['label']} was not found")
    for key, definition in definitions_by_key.items():
        if definition["field_type"] != "formula":
            continue
        expression = definition.get("formula_expression", "")
        if not expression:
            continue
        try:
            tree = ast.parse(expression, mode="eval")
            allowed_nodes = (ast.Expression, ast.BinOp, ast.Add, ast.Sub, ast.Mult, ast.Div, ast.Name, ast.Load, ast.Constant, ast.UnaryOp, ast.UAdd, ast.USub)
            if any(not isinstance(node, allowed_nodes) for node in ast.walk(tree)):
                raise ValueError("unsafe expression")
            names = {node.id for node in ast.walk(tree) if isinstance(node, ast.Name)}
            context = {name: float(values[name]) for name in names if isinstance(values.get(name), (int, float))}
            if set(names) - set(context):
                raise ValueError("formula references a missing or non-numeric field")
            result = float(eval(compile(tree, "<formula>", "eval"), {"__builtins__": {}}, context))
            if result != result:
                raise ValueError("invalid result")
            values[key] = round(result, definition.get("decimal_precision") or 6)
        except (SyntaxError, ZeroDivisionError, TypeError, ValueError) as error:
            raise HTTPException(422, detail=f"Invalid formula for {definition['label']}: {error}") from error


def _serialize(record: dict[str, Any]) -> dict[str, Any]:
    record["id"] = str(record.pop("_id"))
    record.pop("farm_id", None)
    if record.get("date_of_birth"):
        try:
            birth = date.fromisoformat(str(record["date_of_birth"][:10]))
            today = date.today()
            months = (today.year - birth.year) * 12 + today.month - birth.month
            if today.day < birth.day:
                months -= 1
            record["age_months"] = max(0, months)
            record["age_display"] = f"{months // 12} yr {months % 12} mo" if months >= 12 else f"{months} mo"
        except (TypeError, ValueError):
            pass
    return record


async def _milk_sale_eligibility(farm_id: str, cattle_id: str, record_date: str) -> bool:
    try:
        day = date.fromisoformat(record_date[:10])
    except (TypeError, ValueError):
        raise HTTPException(422, detail="date must use YYYY-MM-DD format")
    blocked = await database.health_records.find_one({
        "farm_id": farm_id,
        "cattle_id": cattle_id,
        "withdrawal_until": {"$gte": day.isoformat()},
    })
    return blocked is None


@router.get("/{module}")
async def list_records(
    module: str,
    current_user: dict = Depends(get_current_user),
    page: int = Query(1, ge=1),
    page_size: int = Query(25, ge=1, le=100),
    q: str | None = None,
    cattle_type: str | None = Query(None, alias="type"),
    breed: str | None = None,
    status: str | None = None,
):
    config = MODULES.get(module)
    if not config:
        raise HTTPException(404, detail="Unknown module")
    query: dict[str, Any] = {"farm_id": current_user["farm_id"]}
    if module == "notifications":
        query["$or"] = [
            {"user_id": current_user["id"]},
            {"user_id": {"$exists": False}},
        ]
    if q:
        query["$and"] = [{
            "$or": [{field: {"$regex": re.escape(q[:100]), "$options": "i"}} for field in config["search"]]
        }]
    if module == "cattle":
        query["is_archived"] = {"$ne": True}
        if cattle_type:
            query["type"] = cattle_type
        if breed:
            query["breed"] = {"$regex": re.escape(breed[:100]), "$options": "i"}
        if status:
            query["status"] = status
    collection = database[config["collection"]]
    total = await collection.count_documents(query)
    cursor = collection.find(query).sort("created_at", -1).skip((page - 1) * page_size).limit(page_size)
    records = [_serialize(item) for item in await cursor.to_list(length=page_size)]
    return {"items": records, "page": page, "page_size": page_size, "total": total}


@router.post("/calving/{record_id}/convert-calf", status_code=status.HTTP_201_CREATED)
async def convert_calf_to_cattle(
    record_id: str,
    payload: ResourceInput,
    current_user: dict = Depends(get_current_user),
):
    require_admin(current_user)
    if not ObjectId.is_valid(record_id):
        raise HTTPException(404, detail="Calving record not found")
    values = payload.model_dump()
    cattle_id = values.get("cattle_id")
    if not isinstance(cattle_id, str) or not cattle_id.strip():
        raise HTTPException(422, detail="cattle_id is required")
    farm_id = current_user["farm_id"]
    calving_query = {"_id": ObjectId(record_id), "farm_id": farm_id}
    calving = await database.calving_records.find_one(calving_query)
    if not calving:
        raise HTTPException(404, detail="Calving record not found")
    if calving.get("calf_cattle_id"):
        existing_calf = await database.cattle.find_one({
            "_id": ObjectId(calving["calf_cattle_id"]),
            "farm_id": farm_id,
        })
        if existing_calf:
            return _serialize(existing_calf)
        raise HTTPException(409, detail="The linked calf profile is missing; reconcile the calving record")
    mother = await _check_cattle(farm_id, calving["mother_cattle_id"])
    calf_values = _validate_payload("cattle", {
        "cattle_id": cattle_id.strip(),
        "name": calving.get("calf_name") or cattle_id.strip(),
        "type": mother.get("type", "other"),
        "gender": calving["calf_gender"],
        "date_of_birth": str(calving["calving_date"])[:10],
        "breed": calving.get("calf_breed") or mother.get("breed"),
        "weight_kg": calving.get("birth_weight_kg"),
        "status": "active",
        "mother_id": calving["mother_cattle_id"],
        "father_id": calving.get("father_cattle_id"),
        "notes": f"Created from calving record {record_id}",
    })
    await _check_references("cattle", calf_values, farm_id)
    calf_doc = {
        **calf_values,
        "farm_id": farm_id,
        "created_by": current_user["id"],
        "created_at": datetime.now(timezone.utc),
        "updated_at": datetime.now(timezone.utc),
        "source_calving_id": record_id,
    }
    try:
        async with client.start_session() as session:
            async with await session.start_transaction():
                result = await database.cattle.insert_one(calf_doc, session=session)
                linked = await database.calving_records.update_one(
                    {**calving_query, "calf_cattle_id": {"$exists": False}},
                    {"$set": {"calf_cattle_id": str(result.inserted_id)}},
                    session=session,
                )
                if linked.matched_count != 1:
                    raise HTTPException(409, detail="This calf was converted by another request")
    except DuplicateKeyError as error:
        raise HTTPException(409, detail="That cattle ID or ear tag is already in use") from error
    await _write_audit(current_user, "convert_calf", "calving", record_id, f"Created cattle profile {cattle_id} from calving record")
    calf_doc["_id"] = result.inserted_id
    return _serialize(calf_doc)


@router.get("/cattle/{cattle_id}/history")
async def cattle_history(
    cattle_id: str,
    current_user: dict = Depends(get_current_user),
):
    animal = await _check_cattle(current_user["farm_id"], cattle_id)
    farm_id = current_user["farm_id"]
    history_queries = {
        "milk": ("milk_records", {"cattle_id": cattle_id}),
        "breeding": ("breeding_records", {"cattle_id": cattle_id}),
        "calving": ("calving_records", {
            "$or": [{"mother_cattle_id": cattle_id}, {"father_cattle_id": cattle_id}],
        }),
        "health": ("health_records", {"cattle_id": cattle_id}),
        "feed": ("feed_records", {"cattle_id": cattle_id}),
        "purchases": ("cattle_purchases", {"cattle_id": cattle_id}),
        "sales": ("cattle_sales", {"cattle_id": cattle_id}),
    }
    history: dict[str, list[dict[str, Any]]] = {}
    for key, (collection_name, filters) in history_queries.items():
        cursor = database[collection_name].find({
            "farm_id": farm_id,
            **filters,
        }).sort("created_at", -1).limit(100)
        history[key] = [
            _serialize(record)
            for record in await cursor.to_list(length=100)
        ]
    return {
        "animal": _serialize(animal),
        "history": history,
    }


@router.get("/{module}/fields")
async def list_module_fields(
    module: str,
    current_user: dict = Depends(get_current_user),
):
    if module not in MODULES or module == "custom-fields":
        raise HTTPException(404, detail="Unknown module")
    definitions = await database.custom_field_definitions.find({
        "farm_id": current_user["farm_id"],
        "module": module,
        "active": {"$ne": False},
        "visible": {"$ne": False},
    }).sort("display_order", 1).to_list(length=500)
    return [{
        "key": item["key"],
        "label": item["label"],
        "field_type": item["field_type"],
        "required": item.get("required", False),
        "default_value": item.get("default_value"),
        "placeholder": item.get("placeholder", ""),
        "help_text": item.get("help_text", ""),
        "options": item.get("options", []),
        "minimum": item.get("minimum"),
        "maximum": item.get("maximum"),
        "minimum_length": item.get("minimum_length"),
        "maximum_length": item.get("maximum_length"),
        "editable": item.get("editable", True),
        "display_order": item.get("display_order", 0),
        "show_in_table": item.get("show_in_table", False),
    } for item in definitions]


@router.post("/{module}", status_code=status.HTTP_201_CREATED)
async def create_record(
    module: str,
    payload: ResourceInput,
    current_user: dict = Depends(get_current_user),
):
    require_admin(current_user)
    config = MODULES.get(module)
    if not config:
        raise HTTPException(404, detail="Unknown module")
    values = _validate_payload(module, payload.model_dump(exclude_unset=True))
    await _check_custom_values(current_user["farm_id"], module, values.get("custom_fields"))
    await _check_references(module, values, current_user["farm_id"])
    if module == "milk":
        for field in ("wastage_litres", "calf_consumed_litres"):
            if field in values:
                if values[field] < 0:
                    raise HTTPException(422, detail=f"{field} cannot be negative")
                values[field] = round(float(values[field]), 2)
    if module in {"milk", "breeding", "health", "purchases", "cattle-sales"}:
        animal = await _check_cattle(current_user["farm_id"], values["cattle_id"])
        if animal.get("status") in {"sold", "deceased"}:
            raise HTTPException(409, detail="Cannot add an operational record for sold or deceased cattle")
    if module == "calving":
        await _check_cattle(current_user["farm_id"], values["mother_cattle_id"])
    if module in {"milk", "breeding", "health"}:
        if module == "milk":
            duplicate = await database.milk_records.find_one({
                "farm_id": current_user["farm_id"],
                "cattle_id": values["cattle_id"],
                "date": values["date"],
                "session": values["session"],
            })
            if duplicate:
                raise HTTPException(409, detail="A milk record already exists for this animal, date, and session")
            values["sale_eligible"] = await _milk_sale_eligibility(current_user["farm_id"], values["cattle_id"], values["date"])
        if module == "breeding" and values.get("insemination_date") and not values.get("expected_calving_date"):
            # Estimates are only calendar estimates and can be corrected by the farm manager.
            species_days = {"cow": 283, "buffalo": 310, "goat": 150, "sheep": 147}
            animal = await _check_cattle(current_user["farm_id"], values["cattle_id"])
            days = species_days.get(animal.get("type"), 283)
            expected = date.fromisoformat(values["insemination_date"][:10]) + timedelta(days=days)
            values["expected_calving_date"] = expected.isoformat()
            values["estimate_note"] = "Estimated date only; not a medical prediction."
    if module == "sales":
        customer_id = values["customer_id"]
        total_amount = round(values["quantity_litres"] * values["rate_per_litre"], 2)
        paid = values.get("amount_paid", 0)
        if paid > 0 and not values.get("payment_date"):
            raise HTTPException(422, detail="payment_date is required when recording an amount paid")
        if paid > total_amount:
            raise HTTPException(422, detail="amount_paid cannot exceed the sale total")
        eligible = await aggregate_to_list(database.milk_records, [
            {"$match": {
                "farm_id": current_user["farm_id"],
                "date": values["sale_date"],
                "sale_eligible": True,
            }},
            {"$group": {"_id": None, "litres": {"$sum": "$quantity_litres"}}},
        ], length=1)
        already_sold = await aggregate_to_list(database.milk_sales, [
            {"$match": {"farm_id": current_user["farm_id"], "sale_date": values["sale_date"]}},
            {"$group": {"_id": None, "litres": {"$sum": "$quantity_litres"}}},
        ], length=1)
        available_litres = eligible[0]["litres"] if eligible else 0
        sold_litres = already_sold[0]["litres"] if already_sold else 0
        if values["quantity_litres"] > available_litres - sold_litres:
            raise HTTPException(409, detail="Sale quantity exceeds the remaining eligible milk for this date")
        values.update(total_amount=total_amount, outstanding_amount=round(total_amount - paid, 2))
    if module == "feed-records":
        feed_item_id = ObjectId(values["feed_item_id"])
        stock_result = await database.feed_items.update_one(
            {
                "_id": feed_item_id,
                "farm_id": current_user["farm_id"],
                "quantity": {"$gte": values["quantity"]},
            },
            {"$inc": {"quantity": -values["quantity"]}, "$set": {"updated_at": datetime.now(timezone.utc)}},
        )
        if stock_result.matched_count != 1:
            raise HTTPException(409, detail="Insufficient feed stock")
    if module == "cattle-sales":
        values["previous_status"] = (await _check_cattle(current_user["farm_id"], values["cattle_id"])).get("status")
    document = {
        **values,
        "farm_id": current_user["farm_id"],
        "created_by": current_user["id"],
        "created_at": datetime.now(timezone.utc),
        "updated_at": datetime.now(timezone.utc),
    }
    if module == "notifications":
        document["user_id"] = current_user["id"]
    try:
        result = await database[config["collection"]].insert_one(document)
    except DuplicateKeyError:
        if module == "feed-records":
            await database.feed_items.update_one(
                {"_id": ObjectId(values["feed_item_id"]), "farm_id": current_user["farm_id"]},
                {"$inc": {"quantity": values["quantity"]}},
            )
        raise HTTPException(409, detail="A record with the same unique key already exists")
    if module == "cattle-sales":
        await database.cattle.update_one(
            {"_id": ObjectId(values["cattle_id"]), "farm_id": current_user["farm_id"]},
            {"$set": {"status": "sold", "updated_at": datetime.now(timezone.utc)}},
        )
    record = await database[config["collection"]].find_one({"_id": result.inserted_id})
    if module == "feed-records":
        await database.stock_transactions.insert_one({
            "farm_id": current_user["farm_id"],
            "item_module": "feed",
            "item_id": values["feed_item_id"],
            "quantity_delta": -values["quantity"],
            "reason": "Feed consumption",
            "reference_id": str(result.inserted_id),
            "created_by": current_user["id"],
            "created_at": datetime.now(timezone.utc),
        })
    await _write_audit(current_user, "create", module, str(result.inserted_id), f"Created {module} record")
    return _serialize(record)


@router.post("/milk/bulk", status_code=status.HTTP_201_CREATED)
async def create_bulk_milk_records(
    payload: BulkMilkInput,
    current_user: dict = Depends(get_current_user),
):
    require_admin(current_user)
    farm_id = current_user["farm_id"]
    cattle_ids = [record.cattle_id for record in payload.records]
    if len(cattle_ids) != len(set(cattle_ids)):
        raise HTTPException(422, detail="A cattle animal can only appear once per bulk session")
    existing = await database.milk_records.find_one({
        "farm_id": farm_id,
        "date": payload.date,
        "session": payload.session,
        "cattle_id": {"$in": cattle_ids},
    })
    if existing:
        raise HTTPException(409, detail="A milk record already exists for one of these animals in this session")
    now = datetime.now(timezone.utc)
    documents = []
    for record in payload.records:
        values = record.model_dump(exclude_none=True)
        values.update(date=payload.date, session=payload.session)
        animal = await _check_cattle(farm_id, record.cattle_id)
        if animal.get("status") in {"sold", "deceased"}:
            raise HTTPException(409, detail="Cannot record milk for sold or deceased cattle")
        values["sale_eligible"] = await _milk_sale_eligibility(farm_id, record.cattle_id, payload.date)
        documents.append({
            **values,
            "farm_id": farm_id,
            "created_by": current_user["id"],
            "created_at": now,
            "updated_at": now,
        })
    try:
        async with client.start_session() as session:
            async with await session.start_transaction():
                result = await database.milk_records.insert_many(documents, ordered=True, session=session)
                await database.audit_logs.insert_many([
                    {
                        "farm_id": farm_id,
                        "user_id": current_user["id"],
                        "action": "create",
                        "module": "milk",
                        "record_id": str(record_id),
                        "timestamp": now,
                        "summary": f"Created bulk milk record for cattle {doc['cattle_id']}",
                    }
                    for record_id, doc in zip(result.inserted_ids, documents)
                ], ordered=True, session=session)
    except DuplicateKeyError as error:
        raise HTTPException(409, detail="A milk record already exists for one of these animals in this session") from error
    records = await database.milk_records.find({"_id": {"$in": result.inserted_ids}, "farm_id": farm_id}).to_list(length=100)
    return {"count": len(records), "items": [_serialize(record) for record in records]}


@router.patch("/{module}/{record_id}")
async def update_record(
    module: str,
    record_id: str,
    payload: ResourceInput,
    current_user: dict = Depends(get_current_user),
):
    require_admin(current_user)
    config = MODULES.get(module)
    if not config:
        raise HTTPException(404, detail="Unknown module")
    if not ObjectId.is_valid(record_id):
        raise HTTPException(404, detail="Record not found")
    collection = database[config["collection"]]
    query: dict[str, Any] = {"_id": ObjectId(record_id), "farm_id": current_user["farm_id"]}
    existing = await collection.find_one(query)
    if not existing:
        raise HTTPException(404, detail="Record not found")
    values = _validate_payload(module, payload.model_dump(exclude_unset=True), is_update=True)
    merged = {**existing, **values}
    if module in {"medicines", "feed", "inventory"} and "quantity" in values:
        raise HTTPException(422, detail="Use the stock adjustment endpoint to change quantity")
    if module == "feed-records" and any(
        values.get(field, existing.get(field)) != existing.get(field)
        for field in ("feed_item_id", "quantity")
    ):
        raise HTTPException(422, detail="Delete and re-enter this feed record to correct its stock quantity")
    await _check_references(module, merged, current_user["farm_id"])
    await _check_custom_values(current_user["farm_id"], module, merged.get("custom_fields"))
    if module in {"milk", "breeding", "health", "purchases", "cattle-sales"}:
        await _check_cattle(current_user["farm_id"], merged["cattle_id"])
    if module == "calving":
        await _check_cattle(current_user["farm_id"], merged["mother_cattle_id"])
    if module == "milk":
        corrected_fields = {"quantity_litres", "date", "session", "fat_percentage", "snf_percentage"}
        if any(field in values and values[field] != existing.get(field) for field in corrected_fields) and not values.get("correction_reason"):
            raise HTTPException(422, detail="correction_reason is required when correcting a milk record")
        for field in ("wastage_litres", "calf_consumed_litres"):
            if field in values:
                if values[field] < 0:
                    raise HTTPException(422, detail=f"{field} cannot be negative")
                values[field] = round(float(values[field]), 2)
        duplicate = await collection.find_one({
            "farm_id": current_user["farm_id"],
            "cattle_id": merged["cattle_id"],
            "date": merged["date"],
            "session": merged["session"],
            "_id": {"$ne": ObjectId(record_id)},
        })
        if duplicate:
            raise HTTPException(409, detail="A milk record already exists for this animal, date, and session")
        values["sale_eligible"] = await _milk_sale_eligibility(current_user["farm_id"], merged["cattle_id"], merged["date"])
    if module == "sales":
        total = round(merged["quantity_litres"] * merged["rate_per_litre"], 2)
        paid = merged.get("amount_paid", 0)
        if paid > 0 and not merged.get("payment_date"):
            raise HTTPException(422, detail="payment_date is required when recording an amount paid")
        if paid > total:
            raise HTTPException(422, detail="amount_paid cannot exceed the sale total")
        eligible = await aggregate_to_list(database.milk_records, [
            {"$match": {
                "farm_id": current_user["farm_id"],
                "date": merged["sale_date"],
                "sale_eligible": True,
            }},
            {"$group": {"_id": None, "litres": {"$sum": "$quantity_litres"}}},
        ], length=1)
        already_sold = await aggregate_to_list(database.milk_sales, [
            {"$match": {
                "farm_id": current_user["farm_id"],
                "sale_date": merged["sale_date"],
                "_id": {"$ne": ObjectId(record_id)},
            }},
            {"$group": {"_id": None, "litres": {"$sum": "$quantity_litres"}}},
        ], length=1)
        available_litres = eligible[0]["litres"] if eligible else 0
        sold_litres = already_sold[0]["litres"] if already_sold else 0
        if merged["quantity_litres"] > available_litres - sold_litres:
            raise HTTPException(409, detail="Sale quantity exceeds the remaining eligible milk for this date")
        values.update(total_amount=total, outstanding_amount=round(total - paid, 2))
    if module == "custom-fields" and "key" in values and values["key"] != existing["key"]:
        raise HTTPException(422, detail="A custom field key cannot be changed after creation")
    values["updated_at"] = datetime.now(timezone.utc)
    record = await collection.find_one_and_update(query, {"$set": values}, return_document=ReturnDocument.AFTER)
    await _write_audit(current_user, "update", module, record_id, f"Updated {module} record")
    return _serialize(record)


@router.delete("/{module}/{record_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_record(
    module: str,
    record_id: str,
    current_user: dict = Depends(get_current_user),
):
    require_admin(current_user)
    config = MODULES.get(module)
    if not config or not ObjectId.is_valid(record_id):
        raise HTTPException(404, detail="Record not found")
    query = {"_id": ObjectId(record_id), "farm_id": current_user["farm_id"]}
    existing = await database[config["collection"]].find_one(query) if module in {"cattle-sales", "feed-records"} else None
    if module == "custom-fields":
        result = await database[config["collection"]].update_one(query, {"$set": {"active": False, "updated_at": datetime.now(timezone.utc)}})
        action = "deactivate"
    elif module == "cattle":
        result = await database[config["collection"]].update_one(query, {"$set": {"is_archived": True, "updated_at": datetime.now(timezone.utc)}})
        action = "archive"
    else:
        if module == "feed" and await database.feed_records.find_one({
            "farm_id": current_user["farm_id"],
            "feed_item_id": record_id,
        }):
            raise HTTPException(409, detail="This feed item has usage history and cannot be deleted")
        result = await database[config["collection"]].delete_one(query)
        action = "delete"
    affected = getattr(result, "deleted_count", getattr(result, "modified_count", 0))
    if affected != 1:
        raise HTTPException(404, detail="Record not found")
    if module == "cattle-sales" and existing:
        await database.cattle.update_one(
            {"_id": ObjectId(existing["cattle_id"]), "farm_id": current_user["farm_id"]},
            {"$set": {"status": existing.get("previous_status", "active"), "updated_at": datetime.now(timezone.utc)}},
        )
    if module == "feed-records" and existing:
        stock_result = await database.feed_items.update_one(
            {"_id": ObjectId(existing["feed_item_id"]), "farm_id": current_user["farm_id"]},
            {"$inc": {"quantity": existing["quantity"]}, "$set": {"updated_at": datetime.now(timezone.utc)}},
        )
        if stock_result.matched_count != 1:
            raise HTTPException(409, detail="Feed usage was removed but its stock item is missing; reconcile stock")
        await database.stock_transactions.insert_one({
            "farm_id": current_user["farm_id"],
            "item_module": "feed",
            "item_id": existing["feed_item_id"],
            "quantity_delta": existing["quantity"],
            "reason": "Feed record deleted",
            "reference_id": record_id,
            "created_by": current_user["id"],
            "created_at": datetime.now(timezone.utc),
        })
    await _write_audit(current_user, action, module, record_id, f"{action.title()} {module} record")


@router.post("/{module}/{record_id}/stock")
async def adjust_stock(
    module: str,
    record_id: str,
    payload: ResourceInput,
    current_user: dict = Depends(get_current_user),
):
    require_admin(current_user)
    if module not in {"medicines", "feed", "inventory"} or not ObjectId.is_valid(record_id):
        raise HTTPException(404, detail="Stock item not found")
    quantity_delta = payload.model_dump().get("quantity_delta")
    reason = payload.model_dump().get("reason", "")
    if isinstance(quantity_delta, bool) or not isinstance(quantity_delta, (int, float)) or quantity_delta == 0:
        raise HTTPException(422, detail="quantity_delta must be a non-zero number")
    collection_name = MODULES[module]["collection"]
    result = await database[collection_name].update_one(
        {
            "_id": ObjectId(record_id),
            "farm_id": current_user["farm_id"],
            "quantity": {"$gte": max(0, -quantity_delta)},
        },
        {"$inc": {"quantity": quantity_delta}, "$set": {"updated_at": datetime.now(timezone.utc)}},
    )
    if result.matched_count != 1:
        raise HTTPException(409, detail="Stock item not found or adjustment would result in negative stock")
    transaction = {
        "farm_id": current_user["farm_id"],
        "item_module": module,
        "item_id": record_id,
        "quantity_delta": quantity_delta,
        "reason": str(reason)[:300],
        "created_by": current_user["id"],
        "created_at": datetime.now(timezone.utc),
    }
    await database.stock_transactions.insert_one(transaction)
    await _write_audit(current_user, "stock_adjustment", module, record_id, f"Stock adjusted by {quantity_delta}")
    updated = await database[collection_name].find_one({"_id": ObjectId(record_id), "farm_id": current_user["farm_id"]})
    return {"id": record_id, "quantity": updated["quantity"]}


@router.post("/medicines/usage", status_code=status.HTTP_201_CREATED)
async def record_medicine_usage(payload: MedicineUsageInput, current_user: dict = Depends(get_current_user)):
    require_admin(current_user)
    try:
        usage_date = date.fromisoformat(payload.date).isoformat()
    except ValueError as error:
        raise HTTPException(422, detail="date must use YYYY-MM-DD format") from error
    if not ObjectId.is_valid(payload.medicine_id):
        raise HTTPException(422, detail="medicine_id must be valid")
    medicine = await database.medicines.find_one({"_id": ObjectId(payload.medicine_id), "farm_id": current_user["farm_id"]})
    if not medicine:
        raise HTTPException(404, detail="Medicine not found")
    await _check_cattle(current_user["farm_id"], payload.cattle_id)
    if medicine.get("quantity", 0) < payload.quantity_used:
        raise HTTPException(409, detail="Usage quantity exceeds available medicine stock")
    now = datetime.now(timezone.utc)
    transaction = {
        "farm_id": current_user["farm_id"], "item_module": "medicines", "item_id": payload.medicine_id,
        "quantity_delta": -payload.quantity_used, "reason": "Treatment usage", "cattle_id": payload.cattle_id,
        "dosage": payload.dosage, "usage_date": usage_date, "notes": payload.notes,
        "created_by": current_user["id"], "created_at": now,
    }
    async with client.start_session() as session:
        async with await session.start_transaction():
            result = await database.medicines.update_one(
                {"_id": ObjectId(payload.medicine_id), "farm_id": current_user["farm_id"], "quantity": {"$gte": payload.quantity_used}},
                {"$inc": {"quantity": -payload.quantity_used}, "$set": {"updated_at": now}}, session=session,
            )
            if result.matched_count != 1:
                raise HTTPException(409, detail="Medicine stock changed concurrently")
            usage_result = await database.medicine_transactions.insert_one(transaction, session=session)
    await _write_audit(current_user, "usage", "medicines", payload.medicine_id, f"Used {payload.quantity_used} {medicine.get('unit', 'unit')} for cattle {payload.cattle_id}")
    transaction["id"] = str(usage_result.inserted_id)
    return transaction


@router.get("/cattle/{cattle_id}/profit")
async def cattle_profit(cattle_id: str, current_user: dict = Depends(get_current_user)):
    animal = await _check_cattle(current_user["farm_id"], cattle_id)
    identifier = animal["cattle_id"]
    purchase = await database.cattle_purchases.find({"farm_id": current_user["farm_id"], "cattle_id": identifier}).sort("purchase_date", -1).limit(100).to_list(length=100)
    sale = await database.cattle_sales.find({"farm_id": current_user["farm_id"], "cattle_id": identifier}).sort("sale_date", -1).limit(100).to_list(length=100)
    purchase_cost = sum(float(row.get("purchase_price", 0)) for row in purchase)
    sale_total = sum(float(row.get("sale_price", 0)) for row in sale)
    expenses = await aggregate_to_list(database.expenses, [{"$match": {"farm_id": current_user["farm_id"], "reference_id": identifier}}, {"$group": {"_id": None, "amount": {"$sum": "$amount"}}}], 1)
    expense_total = expenses[0]["amount"] if expenses else 0
    return {"cattle_id": identifier, "purchase_cost": round(purchase_cost, 2), "sale_revenue": round(sale_total, 2), "linked_expenses": round(expense_total, 2), "profit_loss": round(sale_total - purchase_cost - expense_total, 2), "purchase_count": len(purchase), "sale_count": len(sale)}


@router.get("/{module}/{record_id}/stock-history")
async def stock_history(module: str, record_id: str, current_user: dict = Depends(get_current_user)):
    if module not in {"medicines", "feed", "inventory"}:
        raise HTTPException(404, detail="Stock history not found")
    cursor = database.stock_transactions.find({
        "farm_id": current_user["farm_id"],
        "item_module": module,
        "item_id": record_id,
    }).sort("created_at", -1).limit(200)
    rows = await cursor.to_list(length=200)
    return [{"id": str(row.pop("_id")), **row} for row in rows]


@router.get("/sales/{record_id}/payments")
async def list_sale_payments(record_id: str, current_user: dict = Depends(get_current_user)):
    if not ObjectId.is_valid(record_id):
        raise HTTPException(404, detail="Sale not found")
    sale = await database.milk_sales.find_one({"_id": ObjectId(record_id), "farm_id": current_user["farm_id"]})
    if not sale:
        raise HTTPException(404, detail="Sale not found")
    cursor = database.payments.find({"farm_id": current_user["farm_id"], "sale_id": record_id}).sort("payment_date", -1)
    payments = await cursor.to_list(length=500)
    return {"sale_id": record_id, "total_amount": sale["total_amount"], "amount_paid": sale.get("amount_paid", 0), "outstanding_amount": sale["outstanding_amount"], "items": [{"id": str(row.pop("_id")), **row} for row in payments]}


@router.post("/sales/{record_id}/payments", status_code=status.HTTP_201_CREATED)
async def add_sale_payment(record_id: str, payload: MilkPaymentInput, current_user: dict = Depends(get_current_user)):
    require_admin(current_user)
    if not ObjectId.is_valid(record_id):
        raise HTTPException(404, detail="Sale not found")
    try:
        payment_date = date.fromisoformat(payload.payment_date).isoformat()
    except ValueError as error:
        raise HTTPException(422, detail="payment_date must use YYYY-MM-DD format") from error
    sale = await database.milk_sales.find_one({"_id": ObjectId(record_id), "farm_id": current_user["farm_id"]})
    if not sale:
        raise HTTPException(404, detail="Sale not found")
    amount_paid = round(sale.get("amount_paid", 0) + payload.amount, 2)
    total = sale["total_amount"]
    if amount_paid > total:
        raise HTTPException(422, detail="Payment exceeds the sale outstanding balance")
    now = datetime.now(timezone.utc)
    payment = {
        "farm_id": current_user["farm_id"], "sale_id": record_id,
        "amount": round(payload.amount, 2), "payment_date": payment_date,
        "payment_mode": payload.payment_mode.strip(), "notes": payload.notes.strip(),
        "created_by": current_user["id"], "created_at": now,
    }
    async with client.start_session() as session:
        async with await session.start_transaction():
            result = await database.payments.insert_one(payment, session=session)
            await database.milk_sales.update_one(
                {"_id": ObjectId(record_id), "farm_id": current_user["farm_id"]},
                {"$set": {"amount_paid": amount_paid, "outstanding_amount": round(total - amount_paid, 2), "payment_date": payment_date, "payment_mode": payload.payment_mode.strip(), "updated_at": now}},
                session=session,
            )
    await _write_audit(current_user, "payment", "sales", record_id, f"Recorded payment of ₹{payload.amount}")
    payment["id"] = str(result.inserted_id)
    return payment


@router.patch("/breeding/{record_id}/lifecycle")
async def breeding_lifecycle(record_id: str, payload: BreedingLifecycleInput, current_user: dict = Depends(get_current_user)):
    require_admin(current_user)
    if not ObjectId.is_valid(record_id):
        raise HTTPException(404, detail="Breeding record not found")
    try:
        action_date = date.fromisoformat(payload.date).isoformat()
    except ValueError as error:
        raise HTTPException(422, detail="date must use YYYY-MM-DD format") from error
    existing = await database.breeding_records.find_one({"_id": ObjectId(record_id), "farm_id": current_user["farm_id"]})
    if not existing:
        raise HTTPException(404, detail="Breeding record not found")
    updates: dict[str, Any] = {"veterinary_notes": payload.veterinary_notes or existing.get("veterinary_notes", ""), "updated_at": datetime.now(timezone.utc)}
    if payload.action == "confirm_pregnancy":
        updates["status"] = "pregnant"
        updates["pregnancy_confirmation_date"] = action_date
    elif payload.action == "mark_failed":
        updates["status"] = "failed"
        updates["failed_date"] = action_date
    elif payload.action == "record_dry_off":
        updates["dry_off_date"] = action_date
    else:
        updates["actual_calving_date"] = action_date
        updates["status"] = "calved"
    result = await database.breeding_records.find_one_and_update(
        {"_id": ObjectId(record_id), "farm_id": current_user["farm_id"]},
        {"$set": updates},
        return_document=ReturnDocument.AFTER,
    )
    await _write_audit(current_user, payload.action, "breeding", record_id, f"Applied breeding lifecycle action: {payload.action}")
    return _serialize(result)


async def _dashboard_summary(farm_id: str) -> dict[str, Any]:
    now = datetime.now(ZoneInfo("Asia/Kolkata"))
    today = now.date().isoformat()
    month_start = now.date().replace(day=1).isoformat()
    cattle = database.cattle
    milk = database.milk_records
    type_counts = await aggregate_to_list(cattle, [
        {"$match": {"farm_id": farm_id, "status": {"$nin": ["sold", "deceased"]}}},
        {"$group": {"_id": "$type", "count": {"$sum": 1}}},
    ], length=10)
    today_sessions = await aggregate_to_list(milk, [
        {"$match": {"farm_id": farm_id, "date": today}},
        {"$group": {"_id": "$session", "litres": {"$sum": "$quantity_litres"}}},
    ], length=5)
    monthly_milk = await aggregate_to_list(milk, [
        {"$match": {"farm_id": farm_id, "date": {"$gte": month_start, "$lte": today}}},
        {"$group": {"_id": None, "litres": {"$sum": "$quantity_litres"}}},
    ], length=1)
    income = await aggregate_to_list(database.income, [
        {"$match": {"farm_id": farm_id, "date": {"$gte": month_start, "$lte": today}}},
        {"$group": {"_id": None, "amount": {"$sum": "$amount"}}},
    ], length=1)
    expenses = await aggregate_to_list(database.expenses, [
        {"$match": {"farm_id": farm_id, "date": {"$gte": month_start, "$lte": today}}},
        {"$group": {"_id": None, "amount": {"$sum": "$amount"}}},
    ], length=1)
    today_sales = await aggregate_to_list(database.milk_sales, [
        {"$match": {"farm_id": farm_id, "sale_date": today}},
        {"$group": {"_id": None, "amount": {"$sum": "$total_amount"}}},
    ], length=1)
    return {
        "generated_at": now.isoformat(),
        "total_cattle": await cattle.count_documents({"farm_id": farm_id, "is_archived": {"$ne": True}, "status": {"$nin": ["sold", "deceased"]}}),
        "cattle_by_type": {row["_id"] or "other": row["count"] for row in type_counts},
        "pregnant_cattle": await cattle.count_documents({"farm_id": farm_id, "is_archived": {"$ne": True}, "status": "pregnant"}),
        "today_milk_litres": round(sum(row["litres"] for row in today_sessions), 2),
        "today_sales_inr": round(today_sales[0]["amount"], 2) if today_sales else 0,
        "today_by_session": {row["_id"]: round(row["litres"], 2) for row in today_sessions},
        "monthly_milk_litres": round(monthly_milk[0]["litres"], 2) if monthly_milk else 0,
        "monthly_income_inr": round(income[0]["amount"], 2) if income else 0,
        "monthly_expenses_inr": round(expenses[0]["amount"], 2) if expenses else 0,
        "monthly_profit_inr": round((income[0]["amount"] if income else 0) - (expenses[0]["amount"] if expenses else 0), 2),
        "upcoming_calving": await database.breeding_records.count_documents({
            "farm_id": farm_id,
            "status": "pregnant",
            "expected_calving_date": {"$gte": today, "$lte": (now.date() + timedelta(days=30)).isoformat()},
        }),
        "upcoming_vaccinations": await database.health_records.count_documents({
            "farm_id": farm_id,
            "record_type": "vaccination",
            "next_due_date": {"$gte": today, "$lte": (now.date() + timedelta(days=30)).isoformat()},
        }),
        "animals_under_treatment": await database.health_records.count_documents({
            "farm_id": farm_id,
            "treatment_end_date": {"$gte": today},
        }),
        "low_medicine_stock": await database.medicines.count_documents({
            "farm_id": farm_id,
            "$expr": {"$lte": ["$quantity", "$minimum_stock"]},
        }),
        "low_feed_stock": await database.feed_items.count_documents({
            "farm_id": farm_id,
            "$expr": {"$lte": ["$quantity", "$minimum_stock"]},
        }),
    }


dashboard_router = APIRouter(prefix="/dashboard", tags=["dashboard"])


@dashboard_router.get("/summary")
async def get_dashboard_summary(current_user: dict = Depends(get_current_user)):
    return await _dashboard_summary(current_user["farm_id"])
