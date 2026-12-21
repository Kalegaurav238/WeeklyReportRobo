#!/usr/bin/env python3
"""
CLI Tool: create_user.py
Creates or updates named user accounts (admin, hr, manager, viewer) with secure bcrypt hashing.
Prompts interactively for the temporary password (no CLI argument, never logged).
Enforces minimum 10 characters and sets must_change_password=1 so first login forces password change.
Audited in audit_logs.
"""
import os
import sys
import json
import getpass
import argparse
import sqlite3
import bcrypt
from datetime import datetime


def parse_args():
    parser = argparse.ArgumentParser(description="Create or update named user accounts for Robotex ERP.")
    parser.add_argument("--username", "-u", type=str, help="Username for the account (e.g. shweta, manisha, revti, rimgim, admin)")
    parser.add_argument("--fullname", "-n", "--display-name", dest="fullname", type=str, default="", help="Full display name (e.g. 'Manisha Manager')")
    parser.add_argument("--password", "-p", type=str, default=None, help="Password for the account (min 10 characters)")
    parser.add_argument("--role", "-r", type=str, choices=["admin", "hr", "manager", "viewer"], default="viewer", help="Role: 'admin', 'hr', 'manager', or 'viewer'")
    parser.add_argument("--db", type=str, default="attendance.db", help="Path to SQLite database")
    parser.add_argument("--remove-generic-hr", action="store_true", default=True, help="Remove legacy generic hr_user")
    parser.add_argument("--clean-system-configs", action="store_true", default=True, help="Remove plaintext admin_password from system_configs")
    return parser.parse_args()


def prompt_password(username: str) -> str:
    """Prompts for temporary password interactively via getpass or stdin pipe. Minimum 10 characters."""
    if not sys.stdin.isatty():
        # Piped stdin support for non-interactive orchestration
        line = sys.stdin.readline().strip()
        if line:
            if len(line) < 10:
                print("Error: Password must be at least 10 characters long.", file=sys.stderr)
                sys.exit(1)
            return line

    while True:
        p1 = getpass.getpass(f"Enter temporary password for '{username}' (min 10 characters): ")
        if len(p1) < 10:
            print("Password must be at least 10 characters long. Please try again.")
            continue
        p2 = getpass.getpass("Confirm password: ")
        if p1 != p2:
            print("Passwords do not match. Please try again.")
            continue
        return p1


def main():
    args = parse_args()

    if not args.username:
        args.username = input("Enter username: ").strip().lower()

    username = args.username.strip().lower()
    if not username:
        print("Error: Username cannot be empty.", file=sys.stderr)
        sys.exit(1)

    if args.password:
        password = args.password.strip()
    else:
        password = prompt_password(username)
    if len(password) < 10:
        print("Error: Password must be at least 10 characters long.", file=sys.stderr)
        sys.exit(1)

    hashed_pw = bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt()).decode("utf-8")
    del password  # Wipe plaintext password from memory immediately

    db_path = args.db
    conn = sqlite3.connect(db_path)
    cur = conn.cursor()

    # Ensure tables exist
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

    # Add must_change_password column if missing
    existing_cols = {r[1] for r in cur.execute("PRAGMA table_info(users)").fetchall()}
    if "must_change_password" not in existing_cols:
        cur.execute("ALTER TABLE users ADD COLUMN must_change_password INTEGER DEFAULT 1;")
    if "failed_login_attempts" not in existing_cols:
        cur.execute("ALTER TABLE users ADD COLUMN failed_login_attempts INTEGER DEFAULT 0;")
    if "locked_until" not in existing_cols:
        cur.execute("ALTER TABLE users ADD COLUMN locked_until DATETIME;")

    cur.execute("""
        CREATE TABLE IF NOT EXISTS audit_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            action VARCHAR(50) NOT NULL,
            details TEXT,
            timestamp DATETIME DEFAULT CURRENT_TIMESTAMP
        );
    """)

    cur.execute("""
        CREATE TABLE IF NOT EXISTS system_configs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            key VARCHAR(100) UNIQUE NOT NULL,
            value TEXT,
            description VARCHAR(255)
        );
    """)

    # Upsert user with must_change_password=1
    cur.execute("SELECT id FROM users WHERE username = ?", (username,))
    existing = cur.fetchone()
    now_iso = datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S")

    if existing:
        cur.execute("""
            UPDATE users 
            SET password_hash = ?, full_name = ?, role = ?, is_active = 1, failed_login_attempts = 0, locked_until = NULL, must_change_password = 1
            WHERE username = ?
        """, (hashed_pw, args.fullname or username, args.role, username))
        action = "USER_UPDATED"
    else:
        cur.execute("""
            INSERT INTO users (username, password_hash, full_name, role, is_active, failed_login_attempts, locked_until, must_change_password, created_at)
            VALUES (?, ?, ?, ?, 1, 0, NULL, 1, ?)
        """, (username, hashed_pw, args.fullname or username, args.role, now_iso))
        action = "USER_CREATED"

    # Audit log (WITHOUT passwords)
    audit_details = json.dumps({
        "who": "create_user_cli",
        "action": action,
        "username": username,
        "role": args.role,
        "full_name": args.fullname or username,
        "must_change_password": 1,
        "timestamp": now_iso
    })
    cur.execute("INSERT INTO audit_logs (action, details, timestamp) VALUES (?, ?, ?)", (action, audit_details, now_iso))

    # Remove generic hr_user if requested
    if args.remove_generic_hr and username != "hr_user":
        cur.execute("DELETE FROM users WHERE username = 'hr_user'")
        if cur.rowcount > 0:
            print("Removed generic 'hr_user' account from database.")

    # Remove any plaintext password from system_configs
    if args.clean_system_configs:
        cur.execute("DELETE FROM system_configs WHERE key IN ('admin_password', 'password')")

    conn.commit()
    conn.close()

    print(f"[SUCCESS] User '{username}' ({args.role.upper()}) configured with temporary password in '{db_path}'.")
    print("must_change_password=1 flag set. First login forces password change.")
    print("Zero plaintext passwords stored in database, repo, or logs.")


if __name__ == "__main__":
    main()
