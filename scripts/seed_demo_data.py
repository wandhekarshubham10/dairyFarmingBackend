import asyncio
import argparse
import gzip
import hashlib
import os
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from bson import ObjectId, json_util

from app.authentication.security import hash_password
from app.database.mongo import client, database, ensure_indexes
from app.resources.routes import MODULES


DEMO_EMAIL = "demo@gmail.com"
RECORDS_PER_MODULE = 10
NOW = datetime.now(timezone.utc)
TODAY = date.today()
PRESERVED_COLLECTIONS = {"users", "notification_preferences"}
GRIDFS_FILES = "farm_files.files"
GRIDFS_CHUNKS = "farm_files.chunks"


def stamped(farm_id: str, user_id: str, values: dict) -> dict:
    return {
        **values,
        "farm_id": farm_id,
        "created_by": user_id,
        "data_classification": "fictional_sample",
        "created_at": NOW,
        "updated_at": NOW,
    }


async def backup_farm_data(farm_id: str) -> tuple[dict, Path, str]:
    collections = {}
    for collection_name in sorted(await database.list_collection_names()):
        if collection_name in PRESERVED_COLLECTIONS or collection_name == "farms":
            continue
        records = await database[collection_name].find({"farm_id": farm_id}).to_list(length=None)
        if records:
            collections[collection_name] = records

    gridfs_files = await database[GRIDFS_FILES].find({
        "metadata.farm_id": farm_id,
    }).to_list(length=None)
    if gridfs_files:
        file_ids = [record["_id"] for record in gridfs_files]
        collections[GRIDFS_FILES] = gridfs_files
        collections[GRIDFS_CHUNKS] = await database[GRIDFS_CHUNKS].find({
            "files_id": {"$in": file_ids},
        }).to_list(length=None)

    snapshot = {
        "database": database.name,
        "farm_id": farm_id,
        "farm_profile": await database.farms.find_one({"_id": ObjectId(farm_id)}),
        "user_profile": await database.users.find_one(
            {"email": DEMO_EMAIL},
            {"_id": 1, "farm_id": 1, "name": 1, "mobile_number": 1},
        ),
        "created_at": datetime.now(timezone.utc),
        "collections": collections,
    }
    backup_dir = Path(__file__).resolve().parents[1] / "backups"
    backup_dir.mkdir(parents=True, exist_ok=True)
    backup_path = backup_dir / f"farm-records-{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}-{ObjectId()}.json.gz"
    serialized = json_util.dumps(snapshot, separators=(",", ":")).encode("utf-8")
    with gzip.open(backup_path, "xb") as backup_file:
        backup_file.write(serialized)

    digest = hashlib.sha256(backup_path.read_bytes()).hexdigest()
    with gzip.open(backup_path, "rt", encoding="utf-8") as backup_file:
        verified_snapshot = json_util.loads(backup_file.read())
    expected_counts = {name: len(records) for name, records in collections.items()}
    verified_counts = {
        name: len(records)
        for name, records in verified_snapshot["collections"].items()
    }
    if verified_counts != expected_counts or verified_snapshot["farm_id"] != farm_id:
        raise RuntimeError("Farm backup verification failed; no records were changed.")
    return snapshot, backup_path, digest


async def clear_farm_data(farm_id: str) -> None:
    for collection_name in await database.list_collection_names():
        if collection_name in PRESERVED_COLLECTIONS or collection_name == "farms":
            continue
        await database[collection_name].delete_many({"farm_id": farm_id})

    file_records = await database[GRIDFS_FILES].find(
        {"metadata.farm_id": farm_id},
        {"_id": 1},
    ).to_list(length=None)
    file_ids = [record["_id"] for record in file_records]
    if file_ids:
        await database[GRIDFS_CHUNKS].delete_many({"files_id": {"$in": file_ids}})
        await database[GRIDFS_FILES].delete_many({"_id": {"$in": file_ids}})


async def restore_farm_data(farm_id: str, snapshot: dict) -> None:
    await clear_farm_data(farm_id)
    for collection_name, records in snapshot["collections"].items():
        if records:
            await database[collection_name].insert_many(records, ordered=True)
    if snapshot.get("farm_profile"):
        await database.farms.replace_one(
            {"_id": snapshot["farm_profile"]["_id"]},
            snapshot["farm_profile"],
            upsert=True,
        )
    if snapshot.get("user_profile"):
        await database.users.update_one(
            {"_id": snapshot["user_profile"]["_id"], "farm_id": farm_id},
            {"$set": {
                key: value
                for key, value in snapshot["user_profile"].items()
                if key not in {"_id", "farm_id"}
            }},
        )


async def seed(replace_existing: bool = False) -> None:
    await ensure_indexes()
    existing_user = await database.users.find_one({"email": DEMO_EMAIL}) if replace_existing else None
    snapshot = None
    backup_path = None
    backup_digest = None
    if replace_existing:
        if not existing_user:
            raise RuntimeError(f"No existing account was found for {DEMO_EMAIL}.")
        farm_id = existing_user["farm_id"]
        if not ObjectId.is_valid(farm_id) or not await database.farms.find_one({"_id": ObjectId(farm_id)}):
            raise RuntimeError("The existing account's farm profile could not be verified.")
        user_id = existing_user["_id"]
        snapshot, backup_path, backup_digest = await backup_farm_data(farm_id)
    else:
        password = os.environ.get("DEMO_USER_PASSWORD")
        if not password:
            raise RuntimeError("Set DEMO_USER_PASSWORD in the process environment before running.")
        if not 8 <= len(password) <= 128:
            raise RuntimeError("DEMO_USER_PASSWORD must be between 8 and 128 characters.")
        if await database.users.find_one({"email": DEMO_EMAIL}, {"_id": 1}):
            raise RuntimeError("The demo email already exists; refusing to alter an existing account.")

        farm_id = str(ObjectId())
        user_id = ObjectId()
        farm_object_id = ObjectId(farm_id)
        farm = {
            "_id": farm_object_id,
            "name": "Sahyadri Dairy Farm",
            "manager_name": "Anand Patil",
            "mobile_number": "9000000000",
            "data_classification": "fictional_sample",
            "created_at": NOW,
            "settings": {
                "language": "en",
                "timezone": "Asia/Kolkata",
                "currency": "INR",
                "viewer_exports_enabled": True,
            },
        }
        user = {
            "_id": user_id,
            "farm_id": farm_id,
            "name": "Anand Patil",
            "email": DEMO_EMAIL,
            "mobile_number": "9000000000",
            "password_hash": hash_password(password),
            "role": "admin",
            "is_active": True,
            "created_at": NOW,
        }

    async def insert_many(collection_name: str, documents: list[dict]) -> list[ObjectId]:
        if not documents:
            return []
        result = await database[collection_name].insert_many(documents, ordered=True)
        return result.inserted_ids

    try:
        if replace_existing:
            await clear_farm_data(farm_id)
            await database.farms.update_one(
                {"_id": ObjectId(farm_id)},
                {"$set": {
                    "name": "Sahyadri Dairy Farm",
                    "manager_name": "Anand Patil",
                    "data_classification": "fictional_sample",
                    "updated_at": NOW,
                }},
            )
            await database.users.update_one(
                {"_id": user_id, "farm_id": farm_id},
                {"$set": {"name": "Anand Patil"}},
            )
        else:
            await database.farms.insert_one(farm)
            await database.users.insert_one(user)

        cattle_docs = []
        cattle_names = [
            "Gauri", "Laxmi", "Kaveri", "Sona", "Chandni",
            "Meera", "Radha", "Moti", "Savita", "Kamdhenu",
            "Nandi", "Shankar", "Mohan", "Raja", "Bheem",
            "Kanha", "Madhav", "Balram", "Kesari", "Arjun",
        ]
        for index in range(1, 21):
            number = f"{index:03d}"
            gender = "female" if index <= 10 else "male"
            status = (
                ["lactating", "pregnant", "active", "under_treatment", "dry"][index % 5]
                if gender == "female"
                else "active"
            )
            cattle_docs.append(stamped(farm_id, str(user_id), {
                "cattle_id": f"SF-{number}",
                "name": cattle_names[index - 1],
                "ear_tag_number": f"MH-AN-{number}",
                "type": ["cow", "buffalo"][index % 2],
                "breed": ["Gir", "Sahiwal", "Murrah"][index % 3],
                "gender": gender,
                "date_of_birth": (TODAY - timedelta(days=365 * (2 + index % 6))).isoformat(),
                "color": "Brown and white",
                "weight_kg": 350 + index * 8,
                "purchase_date": (TODAY - timedelta(days=120 + index)).isoformat(),
                "purchase_price": 40000 + index * 1500,
                "mother_id": None,
                "father_id": None,
                "status": status,
                "notes": "Routine herd record.",
            }))
        cattle_ids = await insert_many("cattle", cattle_docs)
        cattle_id_strings = [str(value) for value in cattle_ids]

        supplier_names = [
            "Sahyadri Feed and Farm Supplies", "Shree Ganesh Veterinary Stores",
            "Krishna Agro Traders", "Sai Animal Nutrition", "Ahmednagar Dairy Inputs",
            "Mahalaxmi Farm Services", "Green Valley Fodder Supply", "Kisan Agro Centre",
            "Shivneri Veterinary Supply", "Godavari Farm Products",
        ]
        suppliers = await insert_many("suppliers", [
            stamped(farm_id, str(user_id), {
                "name": supplier_names[index - 1],
                "mobile_number": f"+91 00000 {index:05d}",
                "email": f"supplier{index:02d}@example.com",
                "address": ["Rahuri", "Shrirampur", "Sangamner", "Newasa", "Pathardi"][index % 5] + ", Ahmednagar",
                "notes": "Supplier contact details are fictional sample data.",
            })
            for index in range(1, RECORDS_PER_MODULE + 1)
        ])
        customer_names = [
            "Asha Pawar", "Vijay Shinde", "Sunita Jadhav", "Ramesh Kale", "Meena Gaikwad",
            "Suresh More", "Kavita Shelke", "Prakash Bhosale", "Anita Wagh", "Dinesh Chavan",
        ]
        customers = await insert_many("customers", [
            stamped(farm_id, str(user_id), {
                "name": customer_names[index - 1],
                "mobile_number": f"+91 00000 {index + 100:05d}",
                "address": ["Rahuri", "Shrirampur", "Sangamner", "Newasa", "Pathardi"][index % 5] + ", Ahmednagar",
                "customer_type": "retail",
                "milk_rate": 60 + (index % 4) * 2,
                "notes": "Customer contact details are fictional sample data.",
            })
            for index in range(1, RECORDS_PER_MODULE + 1)
        ])
        staff_names = [
            "Anil Pawar", "Sanjay Shinde", "Raju Jadhav", "Mahesh Kale", "Ganesh Gaikwad",
            "Vikas More", "Suresh Shelke", "Kiran Bhosale", "Rahul Wagh", "Pravin Chavan",
        ]
        staff_ids = await insert_many("staff", [
            stamped(farm_id, str(user_id), {
                "name": staff_names[index - 1],
                "mobile_number": f"+91 00000 {index + 200:05d}",
                "address": "Rahuri, Ahmednagar",
                "joining_date": (TODAY - timedelta(days=400 + index)).isoformat(),
                "salary": 18000 + (index % 5) * 1000,
                "job_role": ["Milking", "Feeding", "Farm operations"][index % 3],
                "status": "active",
                "notes": "Employee details are fictional sample data.",
            })
            for index in range(1, RECORDS_PER_MODULE + 1)
        ])

        feed_names = [
            "Alfalfa hay", "Maize silage", "Green fodder", "Dry fodder",
            "Dairy cattle concentrate", "Cottonseed cake", "Wheat bran",
            "Mineral mixture", "Lucerne hay", "Napier grass",
        ]
        feed_ids = await insert_many("feed_items", [
            stamped(farm_id, str(user_id), {
                "name": feed_names[index - 1],
                "category": ["green_fodder", "dry_fodder", "silage", "cattle_feed"][index % 4],
                "unit": "kg",
                "rate": 18 + (index % 5) * 3,
                "quantity": 500 if index % 3 == 0 else 250,
                "minimum_stock": 40,
                "supplier_id": str(suppliers[(index - 1) % len(suppliers)]),
            })
            for index in range(1, RECORDS_PER_MODULE + 1)
        ])
        medicine_names = [
            "Calcium mineral supplement", "Electrolyte powder", "Vitamin supplement",
            "Deworming product", "Wound care antiseptic", "Mastitis test reagent",
            "Oral rehydration salts", "Topical antiseptic", "Mineral bolus",
            "Veterinary vaccine",
        ]
        medicine_ids = await insert_many("medicines", [
            stamped(farm_id, str(user_id), {
                "name": medicine_names[index - 1],
                "manufacturer": "Generic veterinary product",
                "category": "veterinary",
                "batch_number": f"LOT-26-{index:04d}",
                "purchase_date": (TODAY - timedelta(days=30)).isoformat(),
                "expiry_date": (TODAY + timedelta(days=180 + index)).isoformat(),
                "quantity": 40,
                "minimum_stock": 8,
                "unit": "dose",
                "purchase_price": 180 + (index % 5) * 25,
                "supplier_id": str(suppliers[(index - 1) % len(suppliers)]),
                "storage_instructions": "Follow product label and veterinarian instructions.",
            })
            for index in range(1, RECORDS_PER_MODULE + 1)
        ])
        inventory_names = [
            "Milking pail", "Water trough", "Feed bucket", "Cattle brush",
            "Calf feeding bottle", "Rubber mat", "Halter rope", "Milk filter",
            "Protective gloves", "Cleaning brush",
        ]
        await insert_many("inventory", [
            stamped(farm_id, str(user_id), {
                "name": inventory_names[index - 1],
                "category": ["equipment", "farm_supply"][index % 2],
                "unit": "piece",
                "quantity": 12 + index,
                "minimum_stock": 4,
                "rate": 100 + (index % 5) * 50,
                "supplier_id": str(suppliers[(index - 1) % len(suppliers)]),
                "notes": "Sample inventory item.",
            })
            for index in range(1, RECORDS_PER_MODULE + 1)
        ])

        dates = [(TODAY - timedelta(days=index - 1)).isoformat() for index in range(1, 11)]
        milk_docs = [
            stamped(farm_id, str(user_id), {
                "cattle_id": cattle_id_strings[index - 1],
                "date": dates[index - 1],
                "session": "morning",
                "quantity_litres": 12 + index,
                "fat_percentage": 3.5 + (index % 5) / 10,
                "snf_percentage": 8.2 + (index % 3) / 10,
                "wastage_litres": 0,
                "calf_consumed_litres": 0.5,
                "sale_eligible": True,
                "notes": "Daily collection record.",
            })
            for index in range(1, 11)
        ]
        await insert_many("milk_records", milk_docs)

        breeding_statuses = ["pending", "pregnant", "failed", "pregnant", "pending"]
        await insert_many("breeding_records", [
            stamped(farm_id, str(user_id), {
                "cattle_id": cattle_id_strings[index - 1],
                "heat_detection_date": (TODAY - timedelta(days=40 + index)).isoformat(),
                "insemination_date": (TODAY - timedelta(days=35 + index)).isoformat(),
                "breeding_method": "artificial_insemination",
                "bull_semen_details": "Sample breeding record; verify actual sire details.",
                "pregnancy_confirmation_date": (TODAY - timedelta(days=5)).isoformat() if breeding_statuses[(index - 1) % 5] == "pregnant" else None,
                "status": breeding_statuses[(index - 1) % 5],
                "expected_calving_date": (TODAY + timedelta(days=100 + index)).isoformat() if breeding_statuses[(index - 1) % 5] == "pregnant" else None,
                "veterinary_notes": "Fictional example only; confirm all breeding details with the farm veterinarian.",
            })
            for index in range(1, 11)
        ])
        await insert_many("calving_records", [
            stamped(farm_id, str(user_id), {
                "mother_cattle_id": cattle_id_strings[index - 1],
                "father_cattle_id": cattle_id_strings[10 + (index - 1)],
                "calving_date": (TODAY - timedelta(days=60 + index)).isoformat(),
                "calf_name": ["Tara", "Mohan", "Pihu", "Raju", "Gauri", "Keshav", "Radha", "Shyam", "Chiku", "Mira"][index - 1],
                "calf_gender": "female" if index % 2 else "male",
                "calf_breed": "Gir",
                "birth_weight_kg": 28 + index,
                "calving_type": "normal",
                "health_condition": "healthy",
                "notes": "Calving details are fictional sample data.",
            })
            for index in range(1, 11)
        ])
        await insert_many("health_records", [
            stamped(farm_id, str(user_id), {
                "cattle_id": cattle_id_strings[index - 1],
                "date": (TODAY - timedelta(days=index)).isoformat(),
                "record_type": ["vaccination", "treatment", "deworming"][index % 3],
                "symptoms": "Scheduled preventive care",
                "diagnosis": "Routine herd health record",
                "medicine": medicine_names[index - 1],
                "dosage": "Refer to the veterinarian's actual prescription.",
                "treatment_start_date": (TODAY - timedelta(days=index)).isoformat(),
                "treatment_end_date": (
                    TODAY + timedelta(days=2) if index == 1 else TODAY - timedelta(days=1)
                ).isoformat(),
                "withdrawal_until": (TODAY + timedelta(days=2)).isoformat() if index == 1 else None,
                "veterinary_name": "Sample Veterinary Clinic",
                "follow_up_date": (TODAY + timedelta(days=7 + index)).isoformat(),
                "next_due_date": (TODAY + timedelta(days=30 + index)).isoformat(),
                "notes": "Fictional health record; do not use for treatment decisions. Confirm care and withdrawal periods with a veterinarian.",
            })
            for index in range(1, 11)
        ])

        await insert_many("feed_records", [
            stamped(farm_id, str(user_id), {
                "date": dates[index - 1],
                "feed_item_id": str(feed_ids[index - 1]),
                "cattle_id": cattle_id_strings[index - 1],
                "quantity": 2,
                "unit": "kg",
                "cost": 40 + index,
                "notes": "Daily feed allocation record.",
            })
            for index in range(1, 11)
        ])
        await database.feed_items.update_many(
            {"_id": {"$in": feed_ids}, "farm_id": farm_id},
            {"$inc": {"quantity": -2}},
        )

        sales = []
        for index in range(1, 11):
            rate = 60 + index
            quantity = 2
            total = rate * quantity
            sales.append(stamped(farm_id, str(user_id), {
                "customer_id": str(customers[index - 1]),
                "sale_date": dates[index - 1],
                "quantity_litres": quantity,
                "rate_per_litre": rate,
                "total_amount": total,
                "amount_paid": rate,
                "outstanding_amount": rate,
                "payment_mode": "cash",
                "payment_date": dates[index - 1],
                "payment_due_date": (TODAY + timedelta(days=10 + index)).isoformat(),
                "notes": "Fictional milk sale sample.",
            }))
        await insert_many("milk_sales", sales)

        await insert_many("income", [
            stamped(farm_id, str(user_id), {
                "date": dates[index - 1],
                "category": ["manure_sales", "other_income"][index % 2],
                "amount": 800 + index * 50,
                "description": ["Manure sales", "Farm by-product sale"][index % 2],
                "reference_id": f"INC-{TODAY:%y%m}-{index:03d}",
            })
            for index in range(1, 11)
        ])
        await insert_many("expenses", [
            stamped(farm_id, str(user_id), {
                "date": dates[index - 1],
                "category": ["feed", "veterinary", "transportation"][index % 3],
                "amount": 500 + index * 35,
                "description": ["Feed purchase", "Veterinary supplies", "Local transport"][index % 3],
                "reference_id": f"EXP-{TODAY:%y%m}-{index:03d}",
            })
            for index in range(1, 11)
        ])

        attendance_statuses = ["present", "present", "leave", "absent"]
        await insert_many("attendance", [
            stamped(farm_id, str(user_id), {
                "staff_id": str(staff_ids[index - 1]),
                "date": dates[index - 1],
                "status": attendance_statuses[(index - 1) % len(attendance_statuses)],
                "notes": "Sample attendance record.",
            })
            for index in range(1, 11)
        ])
        await insert_many("salary_records", [
            stamped(farm_id, str(user_id), {
                "staff_id": str(staff_ids[index - 1]),
                "period": f"{TODAY.year}-{TODAY.month:02d}",
                "period_start": TODAY.replace(day=1).isoformat(),
                "period_end": TODAY.isoformat(),
                "gross_salary": 18000 + index * 500,
                "allowances": 500,
                "deductions": 0,
                "advance_recovery": 250,
                "net_salary": 18250 + index * 500,
                "payment_date": (TODAY - timedelta(days=1)).isoformat(),
                "payment_mode": "bank",
                "notes": "Fictional payroll sample; confirm actual salary figures.",
            })
            for index in range(1, 11)
        ])
        await insert_many("salary_advances", [
            stamped(farm_id, str(user_id), {
                "staff_id": str(staff_ids[index - 1]),
                "advance_date": (TODAY - timedelta(days=10 + index)).isoformat(),
                "amount": 1000 + index * 100,
                "recovery_month": f"{TODAY.year}-{TODAY.month:02d}",
                "recovered_amount": 250,
                "payment_mode": "cash",
                "notes": "Fictional salary advance sample.",
            })
            for index in range(1, 11)
        ])

        await insert_many("cattle_purchases", [
            stamped(farm_id, str(user_id), {
                "cattle_id": cattle_id_strings[index - 1],
                "purchase_date": (TODAY - timedelta(days=120 + index)).isoformat(),
                "purchase_price": 40000 + index * 1500,
                "seller_name": supplier_names[(index - 1) % len(supplier_names)],
                "seller_contact": f"+91 00000 {index + 300:05d}",
                "notes": "Fictional cattle purchase sample.",
            })
            for index in range(1, 11)
        ])
        await insert_many("cattle_sales", [
            stamped(farm_id, str(user_id), {
                "cattle_id": cattle_id_strings[10 + index - 1],
                "sale_date": dates[index - 1],
                "sale_price": 52000 + index * 1200,
                "buyer_name": customer_names[(index - 1) % len(customer_names)],
                "buyer_contact": f"+91 00000 {index + 400:05d}",
                "previous_status": "active",
                "notes": "Fictional cattle sale sample.",
            })
            for index in range(1, 11)
        ])
        await database.cattle.update_many(
            {"_id": {"$in": cattle_ids[10:]}, "farm_id": farm_id},
            {"$set": {"status": "sold", "updated_at": NOW}},
        )

        custom_field_modules = [
            "cattle", "milk", "breeding", "health", "medicines",
            "feed", "inventory", "suppliers", "customers", "sales",
        ]
        await insert_many("custom_field_definitions", [
            stamped(farm_id, str(user_id), {
                "module": module,
                "key": "farm_reference",
                "label": "Farm reference",
                "field_type": "text",
                "required": False,
                "placeholder": "Enter a farm-specific reference",
                "options": [],
                "editable": True,
                "display_order": 100,
                "show_in_table": False,
                "active": True,
            })
            for module in custom_field_modules
        ])
        await insert_many("notifications", [
            {
                **stamped(farm_id, str(user_id), {
                    "user_id": str(user_id),
                    "category": ["vaccination_due", "veterinary_follow_up", "customer_payment_due"][index % 3],
                    "reference_id": f"sample-reminder-{index:02d}",
                    "due_date": (TODAY + timedelta(days=index)).isoformat(),
                    "title": ["Vaccination due", "Veterinary follow-up", "Customer balance due"][index % 3],
                    "message": "Fictional sample reminder. Verify details before acting.",
                    "read_at": None,
                }),
            }
            for index in range(1, 11)
        ])
        await insert_many("medicine_transactions", [
            stamped(farm_id, str(user_id), {
                "item_module": "medicines",
                "item_id": str(medicine_ids[index - 1]),
                "quantity_delta": -1,
                "reason": "Recorded veterinary supply usage",
                "cattle_id": cattle_id_strings[index - 1],
                "usage_date": dates[index - 1],
                "dosage": "Refer to the veterinarian's actual prescription.",
                "notes": "Sample stock transaction; verify actual usage.",
            })
            for index in range(1, 11)
        ])
        await database.medicines.update_many(
            {"_id": {"$in": medicine_ids}, "farm_id": farm_id},
            {"$inc": {"quantity": -1}},
        )
        await insert_many("stock_transactions", [
            stamped(farm_id, str(user_id), {
                "item_module": module,
                "item_id": str(item_id),
                "quantity_delta": -quantity,
                "reason": reason,
                "cattle_id": cattle_id_strings[index - 1] if module == "medicines" else None,
            })
            for index in range(1, 11)
            for module, item_id, quantity, reason in [
                ("feed", feed_ids[index - 1], 2, "Feed allocation"),
                ("medicines", medicine_ids[index - 1], 1, "Veterinary supply usage"),
            ]
        ])
        await insert_many("audit_logs", [
            {
                **stamped(farm_id, str(user_id), {
                    "user_id": str(user_id),
                    "action": "sample_data_refresh" if replace_existing else "sample_data_seed",
                    "module": module,
                    "record_id": f"SF-{module}-{index:03d}",
                    "timestamp": NOW,
                    "summary": "Created fictional sample data for application demonstration.",
                })
            }
            for index in range(1, 11)
            for module in list(MODULES)[:2]
        ])

        count_summary = {}
        for module, config in MODULES.items():
            count_summary[module] = await database[config["collection"]].count_documents({"farm_id": farm_id})
        if replace_existing:
            preserved_user = await database.users.find_one(
                {"_id": user_id, "farm_id": farm_id},
                {"email": 1, "password_hash": 1, "role": 1},
            )
            if (
                not preserved_user
                or preserved_user["email"] != existing_user["email"]
                or preserved_user["password_hash"] != existing_user["password_hash"]
                or preserved_user["role"] != existing_user["role"]
            ):
                raise RuntimeError("Account credentials changed unexpectedly during sample refresh.")
        print(f"Sample account: {DEMO_EMAIL}")
        print(f"Records per module: {count_summary}")
        print(f"Total module records: {sum(count_summary.values())}")
        if replace_existing:
            print(f"Verified backup: {backup_path}")
            print(f"Backup SHA-256: {backup_digest}")
    except Exception:
        if replace_existing and snapshot is not None:
            try:
                await restore_farm_data(farm_id, snapshot)
            except Exception as restore_error:
                raise RuntimeError(
                    f"Refresh failed and automatic restore also failed. "
                    f"Use the verified backup at {backup_path} to recover."
                ) from restore_error
        else:
            for collection_name in await database.list_collection_names():
                if collection_name in PRESERVED_COLLECTIONS or collection_name == "farms":
                    continue
                await database[collection_name].delete_many({"farm_id": farm_id})
            await database.users.delete_one({"_id": user_id, "farm_id": farm_id})
            await database.farms.delete_one({"_id": farm_object_id})
        raise
    finally:
        await client.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Create or refresh fictional dairy farm sample data.")
    parser.add_argument(
        "--replace-existing",
        action="store_true",
        help=f"Back up and replace farm records for the existing {DEMO_EMAIL} account.",
    )
    arguments = parser.parse_args()
    asyncio.run(seed(replace_existing=arguments.replace_existing))
