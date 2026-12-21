#!/usr/bin/env python3
"""
Migration: Add manual attendance columns to attendance_logs, create users and audit_logs tables.
Additive migration: ADD COLUMN only, idempotent, preserves existing data integrity.
"""
import sys
import sqlite3
import logging
from datetime import datetime

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("migration")

TARGET_COLUMNS = [
    ("source", "VARCHAR(20) DEFAULT 'WHATSAPP'"),
    ("login_source", "VARCHAR(20) DEFAULT 'WHATSAPP'"),
    ("logout_source", "VARCHAR(20) DEFAULT 'WHATSAPP'"),
    ("entered_by", "VARCHAR(100)"),
    ("entered_at", "DATETIME"),
    ("manual_reason", "VARCHAR(50)"),
    ("remark", "TEXT"),
    ("approved_by", "VARCHAR(100)"),
    ("voided", "INTEGER DEFAULT 0"),
    ("voided_by", "VARCHAR(100)"),
    ("voided_reason", "TEXT"),
    ("orig_work_hours", "FLOAT"),
    ("orig_status", "VARCHAR(50)")
]


def run_migration(db_path: str) -> bool:
    logger.info(f"Connecting to database: {db_path}")
    conn = sqlite3.connect(db_path)
    cur = conn.cursor()

    # Pre-migration validation
    sat_pre = cur.execute("SELECT round(sum(coalesce(work_hours, 0)), 2) FROM attendance_logs WHERE date='2026-10-24';").fetchone()[0] or 0.0
    week_pre = cur.execute("SELECT round(sum(coalesce(work_hours, 0)), 2) FROM attendance_logs WHERE date BETWEEN '2026-10-19' AND '2026-10-24';").fetchone()[0] or 0.0
    logger.info(f"PRE-MIGRATION SUMS -> Saturday: {sat_pre}, Week: {week_pre}")

    # 1. Inspect existing columns
    existing_cols = {r[1] for r in cur.execute("PRAGMA table_info(attendance_logs)").fetchall()}
    logger.info(f"Existing columns in attendance_logs: {len(existing_cols)}")

    # 2. Add columns if not present (Idempotent)
    added_count = 0
    for col_name, col_def in TARGET_COLUMNS:
        if col_name not in existing_cols:
            alter_sql = f"ALTER TABLE attendance_logs ADD COLUMN {col_name} {col_def};"
            logger.info(f"Executing: {alter_sql}")
            cur.execute(alter_sql)
            added_count += 1
        else:
            logger.info(f"Column '{col_name}' already exists. Skipping.")

    # 3. Ensure existing rows have source = 'WHATSAPP' and voided = 0
    cur.execute("UPDATE attendance_logs SET source = 'WHATSAPP' WHERE source IS NULL;")
    cur.execute("UPDATE attendance_logs SET voided = 0 WHERE voided IS NULL;")

    # 4. Create indexes on source and voided for fast filtering
    cur.execute("CREATE INDEX IF NOT EXISTS ix_att_source ON attendance_logs(source);")
    cur.execute("CREATE INDEX IF NOT EXISTS ix_att_voided ON attendance_logs(voided);")

    # 5. Ensure audit_logs table exists matching production schema (id, action, details, timestamp)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS audit_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            action VARCHAR(50) NOT NULL,
            details TEXT,
            timestamp DATETIME DEFAULT CURRENT_TIMESTAMP
        );
    """)

    # 6. Ensure users table exists for named HR/Admin logins with bcrypt
    cur.execute("""
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username VARCHAR(50) UNIQUE NOT NULL,
            password_hash VARCHAR(255) NOT NULL,
            full_name VARCHAR(100),
            role VARCHAR(20) NOT NULL DEFAULT 'viewer',
            is_active INTEGER DEFAULT 1,
            failed_login_attempts INTEGER DEFAULT 0,
            locked_until DATETIME,
            must_change_password INTEGER DEFAULT 1,
            created_at DATETIME DEFAULT CURRENT_TIMESTAMP
        );
    """)
    cur.execute("CREATE INDEX IF NOT EXISTS ix_users_username ON users(username);")

    # Add lockout and password change columns to users if table already existed without them
    existing_user_cols = {r[1] for r in cur.execute("PRAGMA table_info(users)").fetchall()}
    if "failed_login_attempts" not in existing_user_cols:
        cur.execute("ALTER TABLE users ADD COLUMN failed_login_attempts INTEGER DEFAULT 0;")
    if "locked_until" not in existing_user_cols:
        cur.execute("ALTER TABLE users ADD COLUMN locked_until DATETIME;")
    if "must_change_password" not in existing_user_cols:
        cur.execute("ALTER TABLE users ADD COLUMN must_change_password INTEGER DEFAULT 1;")

    conn.commit()

    # Post-migration validation
    integrity = cur.execute("PRAGMA integrity_check;").fetchall()
    sat_post = cur.execute("SELECT round(sum(coalesce(work_hours, 0)), 2) FROM attendance_logs WHERE date='2026-10-24';").fetchone()[0] or 0.0
    week_post = cur.execute("SELECT round(sum(coalesce(work_hours, 0)), 2) FROM attendance_logs WHERE date BETWEEN '2026-10-19' AND '2026-10-24';").fetchone()[0] or 0.0
    conn.close()

    logger.info(f"POST-MIGRATION SUMS -> Saturday: {sat_post}, Week: {week_post}")
    logger.info(f"INTEGRITY CHECK: {integrity}")

    if integrity != [('ok',)]:
        raise RuntimeError(f"Integrity check failed: {integrity}")

    assert sat_pre == sat_post, f"Saturday sum mismatch: pre={sat_pre}, post={sat_post}"
    assert week_pre == week_post, f"Week sum mismatch: pre={week_pre}, post={week_post}"

    logger.info(f"MIGRATION COMPLETED SUCCESSFULLY. Added {added_count} columns.")
    return True


if __name__ == "__main__":
    db = sys.argv[1] if len(sys.argv) > 1 else "attendance_staging.db"
    run_migration(db)
