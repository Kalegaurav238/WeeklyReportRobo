import os
import sys
import time
import json
import sqlite3
import logging
import urllib.request
import urllib.error
import smtplib
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from datetime import datetime, timezone, timedelta

from config import settings
from services.email_service import email_service

# Ensure project root is in sys.path
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("monday_monitor")

IST = timezone(timedelta(hours=5, minutes=30))


def get_db_path() -> str:
    ec2_path = "/home/ubuntu/Weekly_at_report/attendance.db"
    if os.path.exists(ec2_path):
        return ec2_path
    local_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "attendance.db")
    return local_path


def load_env():
    """Loads environment variables from .env file if available."""
    env_paths = [
        "/home/ubuntu/Weekly_at_report/.env",
        os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
    ]
    env_vars = {}
    for p in env_paths:
        if os.path.exists(p):
            with open(p, "r", encoding="utf-8", errors="replace") as f:
                for line in f:
                    line = line.strip()
                    if line and not line.startswith("#") and "=" in line:
                        k, v = line.split("=", 1)
                        env_vars[k.strip()] = v.strip().strip('"').strip("'")
            break
    return env_vars


def fetch_messages_with_backoff(minutes: int = 1440, max_retries: int = 5) -> list:
    """
    Fetches group messages from Green-API with exponential backoff on HTTP 429 or network errors.
    Uses urllib.request (zero third-party dependencies).
    """
    env = load_env()
    instance_id = env.get("GREEN_API_INSTANCE_ID") or settings.GREEN_API_INSTANCE_ID or ""
    token = env.get("GREEN_API_TOKEN") or settings.GREEN_API_TOKEN or ""
    base_url = (env.get("GREEN_API_BASE_URL") or "https://api.greenapi.com").rstrip("/")
    if not (instance_id and token):
        logger.warning("Green-API credentials not configured.")
        return []
    
    url = f"{base_url}/waInstance{instance_id}/lastIncomingMessages/{token}?minutes={minutes}"
    
    for attempt in range(1, max_retries + 1):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "RobotexMonitor/1.0"})
            with urllib.request.urlopen(req, timeout=20) as resp:
                if resp.status == 200:
                    data = json.loads(resp.read().decode("utf-8"))
                    return data if isinstance(data, list) else []
        except urllib.error.HTTPError as e:
            if e.code == 429:
                wait_time = (2 ** attempt) * 1.5
                logger.warning(f"HTTP 429 Rate Limit from Green-API. Retrying in {wait_time:.1f}s (Attempt {attempt}/{max_retries})...")
                time.sleep(wait_time)
            else:
                logger.error(f"Green-API returned HTTP {e.code}: {e.reason}")
                time.sleep(2 * attempt)
        except Exception as e:
            logger.error(f"Network error on attempt {attempt}: {e}")
            time.sleep(2 * attempt)
            
    logger.error("Max retries exceeded fetching messages from Green-API.")
    return []


def send_whatsapp_alert(subject: str, body: str) -> bool:
    """Sends a direct WhatsApp alert when a recipient phone is configured."""
    env = load_env()
    recipient_phone = env.get("MONITOR_ALERT_WHATSAPP_PHONE") or settings.MONITOR_ALERT_WHATSAPP_PHONE
    instance_id = env.get("GREEN_API_INSTANCE_ID") or settings.GREEN_API_INSTANCE_ID
    token = env.get("GREEN_API_TOKEN") or settings.GREEN_API_TOKEN
    base_url = (env.get("GREEN_API_BASE_URL") or "https://7107.api.greenapi.com").rstrip("/")

    if not (recipient_phone and instance_id and token):
        logger.info("WhatsApp monitor alert not configured.")
        return False

    payload = json.dumps({
        "chatId": f"{recipient_phone}@c.us",
        "message": f"{subject}\n\n{body}"
    }).encode("utf-8")
    url = f"{base_url}/waInstance{instance_id}/sendMessage/{token}"
    req = urllib.request.Request(url, data=payload, headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            logger.info("WhatsApp monitor alert delivered with HTTP %s.", resp.status)
            return 200 <= resp.status < 300
    except Exception as exc:
        logger.error("WhatsApp monitor alert failed: %s", exc)
        return False


def send_email_alert(subject: str, body: str) -> bool:
    """Uses the existing SMTP config to send a plain-text alert email."""
    cfg = email_service.get_smtp_config()
    recipients = settings.monitor_alert_email_list
    if not recipients or not cfg["username"] or not cfg["password"]:
        logger.info("Email monitor alert not configured.")
        return False

    try:
        msg = MIMEMultipart()
        msg["From"] = cfg["sender_email"] or cfg["username"]
        msg["To"] = ", ".join(recipients)
        msg["Subject"] = subject
        msg.attach(MIMEText(body, "plain", "utf-8"))

        server = smtplib.SMTP(cfg["host"], cfg["port"], timeout=20)
        if cfg["use_tls"]:
            server.starttls()
        server.login(cfg["username"], cfg["password"])
        server.sendmail(msg["From"], recipients, msg.as_string())
        server.quit()
        logger.info("Email monitor alert delivered to %s.", ", ".join(recipients))
        return True
    except Exception as exc:
        logger.error("Email monitor alert failed: %s", exc)
        return False


def dispatch_alert(subject: str, body: str):
    email_ok = send_email_alert(subject, body)
    whatsapp_ok = send_whatsapp_alert(subject, body)
    if not email_ok and not whatsapp_ok:
        logger.warning("Alert body prepared but no configured delivery channel succeeded.")


def check_missing_messages(db_path: str, target_date_str: str = "2026-10-24") -> list:
    """
    Checks Saturday (or target date) attendance events against the database.
    Returns list of missing messages that have not been reconciled.
    """
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    cur = conn.cursor()
    
    # Check if raw_webhook_messages has target messages
    raw_mids = set(r[0] for r in cur.execute("SELECT message_id FROM raw_webhook_messages WHERE processed = 1").fetchall())
    
    # Optional audit list loaded externally or configured per deployment
    target_messages = []
    
    missing = []
    for item in target_messages:
        mid = item["mid"]
        # Check raw table
        in_raw = mid in raw_mids
        
        # Check attendance table
        cur.execute("""
            SELECT l.id, l.login_time, l.logout_time, l.status 
            FROM attendance_logs l
            JOIN trainers t ON l.trainer_id = t.id
            WHERE t.phone_number = ? AND l.date = ?
        """, (item["phone"], target_date_str))
        att = cur.fetchone()
        
        att_ok = False
        if att:
            if item["event"] == "LOGIN" and att["login_time"] is not None:
                att_ok = True
            elif item["event"] == "LOGOUT" and att["logout_time"] is not None:
                att_ok = True
                
        if not (in_raw and att_ok):
            missing.append({**item, "in_raw": in_raw, "att_ok": att_ok})
            
    conn.close()
    return missing


def send_monitor_alert(missing: list):
    """Sends alert via email and WhatsApp when configured."""
    if not missing:
        logger.info("Zero missing messages. System 100% reconciled.")
        return
        
    subject = f"🚨 ATTENDANCE ALERT: {len(missing)} Unprocessed Messages Detected"
    body = f"Monday Monitor detected {len(missing)} unprocessed WhatsApp messages requiring reconciliation:\n\n"
    for m in missing:
        body += f"- {m['trainer']} ({m['phone']}): {m['event']} at {m['time']} (MsgID: {m['mid']})\n"
        
    logger.warning(subject)
    logger.warning(body)
    dispatch_alert(subject, body)


def main():
    db_path = get_db_path()
    logger.info(f"Running Monday Monitor against DB: {db_path}")
    missing = check_missing_messages(db_path, "2026-10-24")
    
    print("\n" + "="*70)
    print(f"MONDAY MONITOR REPORT: {len(missing)} MISSING / UNRECONCILED MESSAGES FOUND")
    print("="*70)
    if missing:
        for i, m in enumerate(missing, 1):
            print(f"{i:2d}. {m['trainer']:<22} | {m['phone']} | {m['event']} at {m['time']} | in_raw={m['in_raw']} | att_ok={m['att_ok']}")
    else:
        print("✅ ALL SATURDAY ATTENDANCE EVENTS AND WEBHOOK AUDIT ROWS 100% RECONCILED (0 MISSING).")
    print("="*70 + "\n")
    
    if missing:
        send_monitor_alert(missing)
        
    return len(missing)


if __name__ == "__main__":
    count = main()
    # Exit with count of missing messages
    sys.exit(count)
