"""
Database Seeder Script
Directly seeds Robotex India field trainers and sample weekly attendance records into the database.
No external Excel file dependencies or file locks.
"""
from datetime import date, time, timedelta
from database import SessionLocal, init_db
from models import Trainer, AttendanceLog
from services.whatsapp_service import clean_phone_number

# Sample trainer records for local development / testing
ROBOTEX_TRAINERS = [
    {"name": "Sample Trainer 01", "phone_number": "919000000001", "role": "Trainer"},
    {"name": "Sample Trainer 02", "phone_number": "919000000002", "role": "Senior Trainer"},
    {"name": "Sample Trainer 03", "phone_number": "919000000003", "role": "Trainer"},
    {"name": "Sample Trainer 04", "phone_number": "919000000004", "role": "Lead / Management"},
    {"name": "Sample Trainer 05", "phone_number": "919000000005", "role": "HR"},
]


def seed_database():
    """Initializes tables and seeds trainers directly into database."""
    init_db()
    db = SessionLocal()

    added = 0
    updated = 0

    try:
        print("Syncing Robotex India trainers directly into database...")
        for item in ROBOTEX_TRAINERS:
            phone = clean_phone_number(item["phone_number"])
            existing = db.query(Trainer).filter(Trainer.phone_number == phone).first()
            if existing:
                existing.name = item["name"]
                existing.role = item.get("role", "Trainer")
                existing.is_active = True
                updated += 1
            else:
                trainer = Trainer(
                    name=item["name"],
                    phone_number=phone,
                    role=item.get("role", "Trainer"),
                    is_active=True
                )
                db.add(trainer)
                added += 1

        db.commit()
        print(f"Database Synced: {added} new trainers added, {updated} trainers verified.")
        print("Trainer master list is fully synced. No dummy attendance records created.")

    except Exception as e:
        db.rollback()
        print(f"Error seeding database: {e}")
    finally:
        db.close()


if __name__ == "__main__":
    seed_database()
