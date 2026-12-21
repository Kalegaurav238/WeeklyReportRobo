#!/usr/bin/env python3
"""
Rollback script: Removes manual attendance columns from attendance_logs.
Idempotent and safe. Validates database integrity before and after.
"""
import os
import sys
import json
import csv
import sqlite3
import logging

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("rollback")

TARGET_COLUMNS = [
    "orig_status",
    "orig_work_hours",
    "voided_reason",
    "voided_by",
    "voided",
    "approved_by",
    "remark",
    "manual_reason",
    "entered_at",
    "entered_by",
    "logout_source",
    "login_source",
    "source"
]

TARGET_INDEXES = [
    "ix_att_source",
    "ix_att_voided"
]


def export_manual_rows_backup(conn: sqlite3.Connection, backup_prefix: str = "manual_attendance_rollback_backup") -> int:
    """Exports all manual attendance entries to JSON and CSV before column deletion."""
    cur = conn.cursor()
    existing_cols = [r[1] for r in cur.execute("PRAGMA table_info(attendance_logs)").fetchall()]
    if "source" not in existing_cols:
        logger.info("Source column not present. No manual rows to export.")
        return 0

    cur.execute("SELECT * FROM attendance_logs WHERE source = 'MANUAL'")
    rows = cur.fetchall()
    if not rows:
        logger.info("No manual rows found in database to backup.")
        return 0

    dict_rows = [dict(zip(existing_cols, r)) for r in rows]

    json_path = f"{backup_prefix}.json"
    with open(json_path, "w", encoding="utf-8") as f:
        json.dump(dict_rows, f, indent=2, default=str)
    logger.info(f"Exported {len(rows)} manual attendance rows to JSON: {json_path}")

    csv_path = f"{backup_prefix}.csv"
    with open(csv_path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=existing_cols)
        writer.writeheader()
        writer.writerows(dict_rows)
    logger.info(f"Exported {len(rows)} manual attendance rows to CSV: {csv_path}")

    return len(rows)


def run_rollback(db_path: str) -> bool:
    logger.info(f"Connecting to database for rollback: {db_path}")
    conn = sqlite3.connect(db_path)
    cur = conn.cursor()

    sat_pre = cur.execute("SELECT round(sum(coalesce(work_hours, 0)), 2) FROM attendance_logs WHERE date='2026-10-24';").fetchone()[0] or 0.0
    week_pre = cur.execute("SELECT round(sum(coalesce(work_hours, 0)), 2) FROM attendance_logs WHERE date BETWEEN '2026-10-19' AND '2026-10-24';").fetchone()[0] or 0.0
    logger.info(f"PRE-ROLLBACK SUMS -> Saturday: {sat_pre}, Week: {week_pre}")

    # 1. Export manual rows to CSV/JSON before any destructive DROP COLUMN
    exported_count = export_manual_rows_backup(conn)
    logger.info(f"Backed up {exported_count} manual attendance records.")

    # 2. DROP INDEXES FIRST (SQLite DROP COLUMN fails if an index references the column)
    for idx in TARGET_INDEXES:
        logger.info(f"Dropping index if exists: {idx}")
        cur.execute(f"DROP INDEX IF EXISTS {idx};")

    # 3. DROP target columns
    existing_cols = {r[1] for r in cur.execute("PRAGMA table_info(attendance_logs)").fetchall()}
    dropped = 0
    for col in TARGET_COLUMNS:
        if col in existing_cols:
            logger.info(f"Dropping column: {col}")
            cur.execute(f"ALTER TABLE attendance_logs DROP COLUMN {col};")
            dropped += 1

    conn.commit()

    integrity = cur.execute("PRAGMA integrity_check;").fetchall()
    sat_post = cur.execute("SELECT round(sum(coalesce(work_hours, 0)), 2) FROM attendance_logs WHERE date='2026-10-24';").fetchone()[0] or 0.0
    week_post = cur.execute("SELECT round(sum(coalesce(work_hours, 0)), 2) FROM attendance_logs WHERE date BETWEEN '2026-10-19' AND '2026-10-24';").fetchone()[0] or 0.0
    conn.close()

    logger.info(f"POST-ROLLBACK SUMS -> Saturday: {sat_post}, Week: {week_post}")
    logger.info(f"INTEGRITY CHECK: {integrity}")

    if integrity != [('ok',)]:
        raise RuntimeError(f"Integrity check failed: {integrity}")

    assert sat_pre == sat_post, f"Saturday sum mismatch: pre={sat_pre}, post={sat_post}"
    assert week_pre == week_post, f"Week sum mismatch: pre={week_pre}, post={week_post}"

    logger.info(f"ROLLBACK COMPLETED SUCCESSFULLY. Dropped {dropped} columns.")
    return True


if __name__ == "__main__":
    db = sys.argv[1] if len(sys.argv) > 1 else "attendance_staging.db"
    run_rollback(db)
