import io
import csv
import re
import logging
from typing import Dict, Any, List, Optional
import httpx
from sqlalchemy.orm import Session

from config import settings
from models import Trainer, AttendanceLog
from services.whatsapp_service import clean_phone_number

logger = logging.getLogger(__name__)

DEFAULT_SHEET_CSV_URL = ""


class SheetSyncService:
    @staticmethod
    def normalize_indian_phone(phone_raw: str) -> str:
        """
        Normalizes any Indian mobile number variation into international format '91XXXXXXXXXX'.
        e.g., '8623835043' -> '918623835043'
              '+91 86238 35043' -> '918623835043'
              '08623835043' -> '918623835043'
        """
        digits = re.sub(r"\D", "", str(phone_raw or ""))
        if len(digits) == 10:
            return f"91{digits}"
        elif len(digits) == 11 and digits.startswith("0"):
            return f"91{digits[1:]}"
        elif len(digits) == 12 and digits.startswith("91"):
            return digits
        return clean_phone_number(digits)

    async def sync_trainers_from_google_sheet(self, db: Session, sheet_url: Optional[str] = None) -> Dict[str, Any]:
        """
        Pulls live responses from the Google Sheet and maps official trainer names permanently.
        """
        url = sheet_url or getattr(settings, "TRAINERS_SHEET_URL", DEFAULT_SHEET_CSV_URL) or DEFAULT_SHEET_CSV_URL
        logger.info(f"Syncing trainer official directory from Google Sheet: {url}")

        try:
            async with httpx.AsyncClient(timeout=20.0, follow_redirects=True) as client:
                resp = await client.get(url)
                if resp.status_code != 200:
                    logger.error(f"Google Sheet CSV export failed with status {resp.status_code}")
                    return {"status": "error", "message": f"HTTP {resp.status_code} from Google Sheet", "count": 0}

                csv_text = resp.text

            reader = csv.DictReader(io.StringIO(csv_text))
            rows = list(reader)

            new_count = 0
            updated_count = 0
            unchanged_count = 0

            for row in rows:
                full_name = None
                phone_raw = None

                # Look up columns case-insensitively
                for k, v in row.items():
                    k_lower = (k or "").lower().strip()
                    if "full name" in k_lower or "name" in k_lower:
                        full_name = (v or "").strip()
                    elif "whatsapp" in k_lower or "mobile" in k_lower or "phone" in k_lower:
                        phone_raw = (v or "").strip()

                if not full_name or not phone_raw:
                    continue

                phone = self.normalize_indian_phone(phone_raw)
                if not phone or len(phone) < 10:
                    continue

                # Query trainer in DB
                trainer = db.query(Trainer).filter(Trainer.phone_number == phone).first()

                if not trainer:
                    trainer = Trainer(
                        name=full_name,
                        phone_number=phone,
                        default_location="Field",
                        role="Official Trainer",
                        is_active=True
                    )
                    db.add(trainer)
                    new_count += 1
                    logger.info(f"Registered new trainer from Google Sheet: {full_name} ({phone})")
                else:
                    if trainer.name != full_name:
                        old_name = trainer.name
                        trainer.name = full_name
                        trainer.role = "Official Trainer"
                        updated_count += 1
                        logger.info(f"Updated trainer to official name: '{old_name}' -> '{full_name}' ({phone})")
                    else:
                        unchanged_count += 1

            db.commit()
            return {
                "status": "success",
                "total_rows": len(rows),
                "new_trainers": new_count,
                "updated_trainers": updated_count,
                "unchanged_trainers": unchanged_count
            }

        except Exception as e:
            logger.error(f"Error syncing Google Sheet: {e}", exc_info=True)
            db.rollback()
            return {"status": "error", "message": str(e), "count": 0}


sheet_sync_service = SheetSyncService()
