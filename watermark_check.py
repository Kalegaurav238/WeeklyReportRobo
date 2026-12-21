import asyncio
import json
import logging
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Callable, Dict, List, Optional

from services.ocr_service import ocr_service

logger = logging.getLogger(__name__)


def _normalize_local_media_path(db_value: Optional[str]) -> Optional[str]:
    if not db_value:
        return None
    candidate = Path(str(db_value).replace("\\", "/"))
    if candidate.exists():
        return str(candidate)
    if candidate.parts and candidate.parts[0] == "media_uploads":
        alt = Path(*candidate.parts)
        if alt.exists():
            return str(alt)
    return None


def _load_ocr_json(raw_value: Optional[str]) -> Optional[Dict]:
    if not raw_value:
        return None
    try:
        return json.loads(raw_value)
    except Exception:
        logger.warning("Could not parse extracted_data JSON.")
        return None


def _fetch_expected_rows(conn: sqlite3.Connection) -> List[sqlite3.Row]:
    conn.row_factory = sqlite3.Row
    return conn.execute(
        """
        SELECT
            raw.id AS raw_id,
            raw.message_id,
            raw.sender_phone,
            raw.caption,
            raw.received_at,
            raw.event_type,
            raw.media_path,
            raw.extracted_data,
            t.name AS trainer_name,
            log.id AS attendance_id,
            log.date AS attendance_date,
            log.login_time,
            log.logout_time
        FROM raw_webhook_messages raw
        LEFT JOIN trainers t
            ON t.phone_number = raw.sender_phone
        LEFT JOIN attendance_logs log
            ON log.trainer_id = t.id
           AND log.date = COALESCE(
                date(json_extract(raw.extracted_data, '$.date_str')),
                date(raw.received_at)
           )
        WHERE raw.processed = 1
        ORDER BY raw.id
        """
    ).fetchall()


async def _extract_if_needed(
    row: sqlite3.Row,
    extractor: Optional[Callable[[str, str, datetime], object]],
    reocr_missing: bool
) -> Optional[Dict]:
    extracted = _load_ocr_json(row["extracted_data"])
    if extracted and extracted.get("ocr_verified") and extracted.get("time_str"):
        return extracted

    if not reocr_missing or not extractor:
        return extracted

    media_path = _normalize_local_media_path(row["media_path"])
    if not media_path:
        return extracted

    received_at = datetime.fromisoformat(str(row["received_at"]))
    result = await extractor(media_path, row["caption"] or "", received_at)
    if hasattr(result, "model_dump"):
        return result.model_dump()
    return result


async def find_watermark_mismatches_async(
    db_path: str = "attendance.db",
    reocr_missing: bool = False,
    extractor: Optional[Callable[[str, str, datetime], object]] = None
) -> List[Dict]:
    extractor = extractor or ocr_service.extract_attendance_data
    conn = sqlite3.connect(db_path)
    try:
        mismatches: List[Dict] = []
        for row in _fetch_expected_rows(conn):
            extracted = await _extract_if_needed(row, extractor, reocr_missing)
            if not extracted:
                continue

            expected_time = extracted.get("time_str")
            event_type = (extracted.get("event_type") or row["event_type"] or "").upper()
            if not expected_time or event_type not in {"LOGIN", "LOGOUT"}:
                continue

            stored_time = row["login_time"] if event_type == "LOGIN" else row["logout_time"]
            stored_time_norm = str(stored_time).split(".")[0] if stored_time else None
            if stored_time_norm != expected_time:
                mismatches.append(
                    {
                        "raw_id": row["raw_id"],
                        "message_id": row["message_id"],
                        "trainer_name": row["trainer_name"],
                        "sender_phone": row["sender_phone"],
                        "attendance_id": row["attendance_id"],
                        "attendance_date": row["attendance_date"],
                        "event_type": event_type,
                        "expected_watermark_time": expected_time,
                        "stored_time": stored_time_norm,
                        "received_at": row["received_at"],
                        "media_path": row["media_path"],
                    }
                )
        return mismatches
    finally:
        conn.close()


def find_watermark_mismatches(
    db_path: str = "attendance.db",
    reocr_missing: bool = False,
    extractor: Optional[Callable[[str, str, datetime], object]] = None
) -> List[Dict]:
    return asyncio.run(
        find_watermark_mismatches_async(
            db_path=db_path,
            reocr_missing=reocr_missing,
            extractor=extractor,
        )
    )


def main() -> int:
    mismatches = find_watermark_mismatches(reocr_missing=True)
    if mismatches:
        print(json.dumps(mismatches, indent=2))
    else:
        print("[]")
    return len(mismatches)


if __name__ == "__main__":
    raise SystemExit(main())
