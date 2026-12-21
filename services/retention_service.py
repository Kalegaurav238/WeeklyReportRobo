import os
import re
import json
import logging
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Optional, Dict, Any, List, Tuple
from zoneinfo import ZoneInfo
from sqlalchemy.orm import Session
from sqlalchemy import text

from config import settings
from database import SessionLocal
from models import AttendanceLog, RawWebhookMessage, AuditLog

logger = logging.getLogger("retention_service")


class RetentionService:
    """
    Automatic rolling retention policy service for punch-in/punch-out attendance photos.
    - Retention window: Current week + Previous week (rolling 2-week window).
    - Photos from 3rd week back (or older) are deleted from physical storage.
    - Attendance records in database (trainer, date, timestamps, hours, status, remarks)
      are preserved PERMANENTLY.
    """

    def __init__(self, media_dir: Optional[str] = None):
        self.media_dir = Path(media_dir or settings.MEDIA_STORAGE_DIR).resolve()
        self.tz = ZoneInfo(settings.TIMEZONE)

    def calculate_retention_cutoff(self, ref_date: Optional[date] = None) -> Tuple[date, date, date]:
        """
        Calculates week boundaries consistent with ReportService:
        - Week starts on Monday (weekday 0).
        - Current week: [current_week_monday, current_week_monday + 6 days]
        - Previous week: [prev_week_monday, current_week_monday - 1 day]
        - Cutoff date: prev_week_monday.
          Any attendance record with date < cutoff_date belongs to the 3rd week back or older
          and its photos are eligible for cleanup.

        Returns: (cutoff_date, prev_week_monday, current_week_monday)
        """
        if ref_date is None:
            ref_date = datetime.now(self.tz).date()

        current_week_monday = ref_date - timedelta(days=ref_date.weekday())
        prev_week_monday = current_week_monday - timedelta(days=7)
        cutoff_date = prev_week_monday

        return cutoff_date, prev_week_monday, current_week_monday

    def ensure_schema(self, db: Session) -> None:
        """
        Ensures the `photo_deleted` column exists on the `attendance_logs` table (idempotent).
        """
        try:
            res = db.execute(text("PRAGMA table_info(attendance_logs);")).fetchall()
            col_names = [row[1] for row in res]
            if "photo_deleted" not in col_names:
                logger.info("Adding 'photo_deleted' column to attendance_logs...")
                db.execute(text("ALTER TABLE attendance_logs ADD COLUMN photo_deleted INTEGER DEFAULT 0;"))
                db.commit()
                logger.info("Successfully added 'photo_deleted' column.")
        except Exception as e:
            logger.warning(f"Could not verify/add photo_deleted column via PRAGMA: {e}")
            db.rollback()

    def resolve_photo_path(self, stored_path: Optional[str]) -> Optional[Path]:
        """
        Safely resolves a stored photo path against media_dir, guarding against path traversal.
        Handles Windows ('\\') and Unix ('/') separators, '/app/media_uploads/', etc.
        """
        if not stored_path or not str(stored_path).strip():
            return None

        clean_path = str(stored_path).replace("\\", "/").strip()
        idx = clean_path.find("media_uploads/")
        if idx != -1:
            clean_path = clean_path[idx + len("media_uploads/"):]
        elif clean_path.startswith("/"):
            clean_path = Path(clean_path).name

        candidate = (self.media_dir / clean_path).resolve()
        try:
            # Guard against directory traversal
            candidate.relative_to(self.media_dir)
            return candidate
        except (ValueError, Exception):
            logger.warning(f"File path traversal attempted or outside media_dir: {stored_path}")
            return None

    def cleanup_old_photos(
        self,
        db: Optional[Session] = None,
        ref_date: Optional[date] = None,
        dry_run: bool = False,
        clean_orphans: bool = True
    ) -> Dict[str, Any]:
        """
        Performs the rolling 2-week photo retention cleanup:
        1. Identifies records where attendance date < cutoff_date.
        2. Deletes physical photo files (punch-in & punch-out).
        3. Sets login_image_url = None, logout_image_url = None, photo_deleted = 1 in attendance_logs.
        4. Deletes associated media from raw_webhook_messages older than cutoff_date.
        5. Optionally cleans orphaned files older than cutoff_date in media_uploads.
        6. Logs execution details to audit_logs and application logs.
        """
        own_session = False
        if db is None:
            db = SessionLocal()
            own_session = True

        self.ensure_schema(db)
        cutoff_date, prev_week_mon, curr_week_mon = self.calculate_retention_cutoff(ref_date)
        now_ist = datetime.now(self.tz)

        logger.info(
            f"Starting photo retention cleanup [dry_run={dry_run}] "
            f"Current week start: {curr_week_mon}, Prev week start: {prev_week_mon}, Cutoff date: {cutoff_date}"
        )

        deleted_files: List[str] = []
        errors: List[str] = []
        total_bytes_freed = 0
        records_updated = 0
        attendance_photos_deleted = 0
        raw_photos_deleted = 0
        orphan_photos_deleted = 0
        deleted_details: List[Dict[str, Any]] = []

        try:
            # -------------------------------------------------------------
            # STEP 1: Process AttendanceLog records older than cutoff_date
            # -------------------------------------------------------------
            logs = db.query(AttendanceLog).filter(
                AttendanceLog.date < cutoff_date,
                (AttendanceLog.login_image_url.isnot(None)) | (AttendanceLog.logout_image_url.isnot(None))
            ).all()

            for log in logs:
                rec_detail = {
                    "attendance_id": log.id,
                    "trainer_id": log.trainer_id,
                    "date": str(log.date),
                    "login_image": log.login_image_url,
                    "logout_image": log.logout_image_url,
                    "files_deleted": []
                }
                modified = False

                for img_type, img_field in [("login", log.login_image_url), ("logout", log.logout_image_url)]:
                    if not img_field:
                        continue
                    file_path = self.resolve_photo_path(img_field)
                    if file_path and file_path.is_file():
                        try:
                            file_size = file_path.stat().st_size
                            if not dry_run:
                                file_path.unlink()
                            total_bytes_freed += file_size
                            attendance_photos_deleted += 1
                            deleted_files.append(str(file_path))
                            rec_detail["files_deleted"].append({
                                "type": img_type,
                                "path": str(file_path.name),
                                "size_bytes": file_size,
                                "status": "deleted" if not dry_run else "simulated"
                            })
                            modified = True
                        except Exception as e:
                            err_msg = f"Failed to delete file {file_path}: {e}"
                            logger.error(err_msg)
                            errors.append(err_msg)
                    else:
                        # File already removed or missing from disk; still clear pointer in DB
                        modified = True
                        rec_detail["files_deleted"].append({
                            "type": img_type,
                            "path": img_field,
                            "status": "already_missing"
                        })

                if modified:
                    if not dry_run:
                        log.login_image_url = None
                        log.logout_image_url = None
                        log.photo_deleted = True
                    records_updated += 1
                    deleted_details.append(rec_detail)

            if not dry_run and records_updated > 0:
                db.commit()

            # -------------------------------------------------------------
            # STEP 2: Process RawWebhookMessage older than cutoff_date
            # -------------------------------------------------------------
            cutoff_datetime = datetime.combine(cutoff_date, datetime.min.time())
            raw_msgs = db.query(RawWebhookMessage).filter(
                RawWebhookMessage.received_at < cutoff_datetime,
                RawWebhookMessage.media_path.isnot(None)
            ).all()

            for msg in raw_msgs:
                if not msg.media_path:
                    continue
                file_path = self.resolve_photo_path(msg.media_path)
                if file_path and file_path.is_file():
                    try:
                        file_size = file_path.stat().st_size
                        if not dry_run:
                            file_path.unlink()
                        total_bytes_freed += file_size
                        raw_photos_deleted += 1
                        deleted_files.append(str(file_path))
                    except Exception as e:
                        err_msg = f"Failed to delete raw webhook file {file_path}: {e}"
                        logger.error(err_msg)
                        errors.append(err_msg)

                if not dry_run:
                    msg.media_path = None

            if not dry_run and len(raw_msgs) > 0:
                db.commit()

            # -------------------------------------------------------------
            # STEP 3: Optionally clean unreferenced orphan files in media_uploads
            # -------------------------------------------------------------
            if clean_orphans and self.media_dir.exists():
                date_pattern = re.compile(r"_(\d{8})_")
                cutoff_compact = cutoff_date.strftime("%Y%m%d")

                for entry in self.media_dir.iterdir():
                    if not entry.is_file():
                        continue
                    fname = entry.name
                    # If filename has _YYYYMMDD_, check if date < cutoff
                    m = date_pattern.search(fname)
                    is_old = False
                    if m:
                        file_date_str = m.group(1)
                        if file_date_str < cutoff_compact:
                            is_old = True
                    else:
                        # For unparsed files (e.g. WhatsApp Image 2026-10-16...), check mtime or filename
                        m_date = re.search(r"(\d{4}-\d{2}-\d{2})", fname)
                        if m_date:
                            if m_date.group(1) < str(cutoff_date):
                                is_old = True
                        else:
                            # Fallback to file mtime
                            try:
                                mtime = datetime.fromtimestamp(entry.stat().st_mtime, tz=self.tz).date()
                                if mtime < cutoff_date:
                                    is_old = True
                            except Exception:
                                pass

                    if is_old:
                        try:
                            fsize = entry.stat().st_size
                            if not dry_run:
                                entry.unlink()
                            total_bytes_freed += fsize
                            orphan_photos_deleted += 1
                            deleted_files.append(str(entry))
                        except Exception as e:
                            err_msg = f"Failed to delete orphan file {entry}: {e}"
                            logger.error(err_msg)
                            errors.append(err_msg)

            # -------------------------------------------------------------
            # STEP 4: Write AuditLog entry
            # -------------------------------------------------------------
            total_files = attendance_photos_deleted + raw_photos_deleted + orphan_photos_deleted
            audit_details = {
                "dry_run": dry_run,
                "execution_time": now_ist.isoformat(),
                "cutoff_date": str(cutoff_date),
                "current_week_start": str(curr_week_mon),
                "prev_week_start": str(prev_week_mon),
                "attendance_records_updated": records_updated,
                "attendance_photos_deleted": attendance_photos_deleted,
                "raw_webhook_photos_deleted": raw_photos_deleted,
                "orphan_photos_deleted": orphan_photos_deleted,
                "total_files_deleted": total_files,
                "total_bytes_freed": total_bytes_freed,
                "errors_count": len(errors)
            }

            if not dry_run:
                try:
                    audit = AuditLog(
                        action="PHOTO_RETENTION_CLEANUP",
                        details=json.dumps(audit_details),
                        timestamp=datetime.utcnow()
                    )
                    db.add(audit)
                    db.commit()

                    # WAL checkpoint for SQLite
                    db.execute(text("PRAGMA wal_checkpoint(TRUNCATE);"))
                except Exception as audit_err:
                    logger.warning(f"Could not record audit log: {audit_err}")

            result = {
                "success": len(errors) == 0,
                "dry_run": dry_run,
                "execution_time_ist": now_ist.strftime("%Y-%m-%d %H:%M:%S IST"),
                "cutoff_date": str(cutoff_date),
                "current_week_start": str(curr_week_mon),
                "prev_week_start": str(prev_week_mon),
                "policy": "Keep current week + previous week. Delete 3rd week back and older.",
                "attendance_records_updated": records_updated,
                "attendance_photos_deleted": attendance_photos_deleted,
                "raw_webhook_photos_deleted": raw_photos_deleted,
                "orphan_photos_deleted": orphan_photos_deleted,
                "total_files_deleted": total_files,
                "total_bytes_freed": total_bytes_freed,
                "total_megabytes_freed": round(total_bytes_freed / (1024 * 1024), 2),
                "errors": errors,
                "deleted_details": deleted_details[:50]  # sample of updated records
            }

            logger.info(
                f"Photo retention cleanup finished [dry_run={dry_run}]: "
                f"{total_files} files deleted, {result['total_megabytes_freed']} MB freed, "
                f"{records_updated} attendance records updated."
            )
            return result

        except Exception as exc:
            if not dry_run:
                db.rollback()
            logger.error(f"Fatal error during photo retention cleanup: {exc}", exc_info=True)
            return {
                "success": False,
                "dry_run": dry_run,
                "error": str(exc),
                "cutoff_date": str(cutoff_date),
                "attendance_records_updated": records_updated,
                "total_files_deleted": len(deleted_files)
            }
        finally:
            if own_session:
                db.close()


# Singleton instance
retention_service = RetentionService()


if __name__ == "__main__":
    import argparse
    import sys

    # Force UTF-8 on Windows console output
    if sys.stdout.encoding != 'utf-8':
        try:
            sys.stdout.reconfigure(encoding='utf-8')
        except Exception:
            pass

    parser = argparse.ArgumentParser(description="Rolling 2-Week Attendance Photo Retention Cleanup")
    parser.add_argument("--dry-run", action="store_true", help="Simulate deletion without removing files or updating DB")
    parser.add_argument("--ref-date", type=str, default=None, help="Reference date (YYYY-MM-DD) for calculating weeks")
    parser.add_argument("--no-orphans", action="store_true", help="Skip deleting orphan files in media directory")
    args = parser.parse_args()

    ref = datetime.strptime(args.ref_date, "%Y-%m-%d").date() if args.ref_date else None
    res = retention_service.cleanup_old_photos(
        ref_date=ref,
        dry_run=args.dry_run,
        clean_orphans=not args.no_orphans
    )
    print(json.dumps(res, indent=2))
