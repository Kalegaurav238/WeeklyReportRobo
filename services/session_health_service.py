import os
import smtplib
import logging
import time
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from datetime import datetime
from zoneinfo import ZoneInfo
from typing import Optional, Dict, Any, Tuple
import httpx

from config import settings

logger = logging.getLogger("session_health")
IST = ZoneInfo("Asia/Kolkata")

# Keys stored in SystemConfig table
DB_KEY_STATE = "greenapi_session_state"
DB_KEY_ALERT_SENT = "greenapi_session_alert_sent"
DB_KEY_LAST_CHECKED = "greenapi_session_last_checked_at"
DB_KEY_LAST_DOWN = "greenapi_session_last_down_at"
DB_KEY_LAST_RECOVERED = "greenapi_session_last_recovered_at"
DB_KEY_ALERT_EMAIL = "greenapi_session_alert_email"


class SessionHealthService:
    """
    Isolated session-health monitor for Green-API WhatsApp instance.
    Detects disconnections/logouts via:
      1. Primary: Real-time webhook (stateInstanceChanged / statusInstanceChanged)
      2. Fallback: 5-minute periodic polling (getStateInstance)
    Sends immediate alert email on logout and follow-up on recovery.
    Includes deduplication so only one alert is sent per downtime incident.
    """

    def __init__(self):
        self.default_admin_email = getattr(settings, "SESSION_ALERT_EMAIL", "") or ""

    def get_green_api_host(self) -> str:
        inst_id = str(settings.GREEN_API_INSTANCE_ID or "").strip()
        if len(inst_id) >= 4 and inst_id[:4].isdigit():
            return f"https://{inst_id[:4]}.api.greenapi.com"
        return "https://api.greenapi.com"

    def get_admin_recipient(self, db: Optional[Any] = None) -> str:
        """
        Determines the recipient email for session health alerts.
        Priority:
          1. DB SystemConfig 'greenapi_session_alert_email'
          2. settings.SESSION_ALERT_EMAIL (from .env)
          3. Default fallback from settings
        """
        if db:
            try:
                from models import SystemConfig
                cfg = db.query(SystemConfig).filter(SystemConfig.key == DB_KEY_ALERT_EMAIL).first()
                if cfg and cfg.value and cfg.value.strip():
                    return cfg.value.strip()
            except Exception as e:
                logger.warning(f"Error reading {DB_KEY_ALERT_EMAIL} from DB: {e}")

        env_val = getattr(settings, "SESSION_ALERT_EMAIL", None)
        if env_val and env_val.strip():
            return env_val.strip()

        return self.default_admin_email

    def _get_db_session(self, db: Optional[Any] = None):
        if db is not None:
            return db, False
        from database import SessionLocal
        return SessionLocal(), True

    def get_persisted_state(self, db: Optional[Any] = None) -> Dict[str, str]:
        """
        Reads session health state tracking from system_configs table.
        """
        session, should_close = self._get_db_session(db)
        state_data = {
            "state": "authorized",
            "alert_sent": "0",
            "last_checked_at": "",
            "last_down_at": "",
            "last_recovered_at": ""
        }
        try:
            from models import SystemConfig
            rows = session.query(SystemConfig).filter(
                SystemConfig.key.in_([
                    DB_KEY_STATE,
                    DB_KEY_ALERT_SENT,
                    DB_KEY_LAST_CHECKED,
                    DB_KEY_LAST_DOWN,
                    DB_KEY_LAST_RECOVERED
                ])
            ).all()
            for r in rows:
                if r.key == DB_KEY_STATE and r.value:
                    state_data["state"] = r.value
                elif r.key == DB_KEY_ALERT_SENT and r.value:
                    state_data["alert_sent"] = r.value
                elif r.key == DB_KEY_LAST_CHECKED and r.value:
                    state_data["last_checked_at"] = r.value
                elif r.key == DB_KEY_LAST_DOWN and r.value:
                    state_data["last_down_at"] = r.value
                elif r.key == DB_KEY_LAST_RECOVERED and r.value:
                    state_data["last_recovered_at"] = r.value
        except Exception as e:
            logger.error(f"Error reading session health state from DB: {e}")
        finally:
            if should_close:
                session.close()

        return state_data

    def set_persisted_state(self, updates: Dict[str, str], db: Optional[Any] = None):
        """
        Updates session health state tracking in system_configs table.
        """
        session, should_close = self._get_db_session(db)
        try:
            from models import SystemConfig
            key_map = {
                "state": DB_KEY_STATE,
                "alert_sent": DB_KEY_ALERT_SENT,
                "last_checked_at": DB_KEY_LAST_CHECKED,
                "last_down_at": DB_KEY_LAST_DOWN,
                "last_recovered_at": DB_KEY_LAST_RECOVERED
            }
            for field, val in updates.items():
                db_key = key_map.get(field, field)
                item = session.query(SystemConfig).filter(SystemConfig.key == db_key).first()
                if item:
                    item.value = str(val)
                else:
                    item = SystemConfig(key=db_key, value=str(val), description="WhatsApp session health monitor state")
                    session.add(item)
            session.commit()
        except Exception as e:
            logger.error(f"Error persisting session health state to DB: {e}")
            session.rollback()
        finally:
            if should_close:
                session.close()

    def send_email_with_retry(
        self,
        subject: str,
        text_body: str,
        html_body: str,
        recipient: str,
        db: Optional[Any] = None,
        max_attempts: int = 2
    ) -> bool:
        """
        Dispatches email via existing SMTP configuration with automatic retry (max 2 attempts).
        """
        from services.email_service import email_service
        cfg = email_service.get_smtp_config(db)

        if not cfg.get("username") or not cfg.get("password"):
            logger.error("SMTP credentials not configured in environment or DB. Cannot send session health alert.")
            return False

        sender = cfg.get("sender_email") or cfg.get("username")

        for attempt in range(1, max_attempts + 1):
            try:
                msg = MIMEMultipart("alternative")
                msg["From"] = sender
                msg["To"] = recipient
                msg["Subject"] = subject

                # Attach plain text and HTML bodies
                msg.attach(MIMEText(text_body, "plain", "utf-8"))
                msg.attach(MIMEText(html_body, "html", "utf-8"))

                server = smtplib.SMTP(cfg["host"], cfg["port"], timeout=20)
                if cfg.get("use_tls", True):
                    server.starttls()
                server.login(cfg["username"], cfg["password"])
                server.sendmail(sender, [recipient], msg.as_string())
                server.quit()

                logger.info(f"Session health alert email successfully sent to {recipient} (attempt {attempt}/{max_attempts}) - Subject: '{subject}'")
                return True
            except Exception as e:
                logger.warning(f"Attempt {attempt}/{max_attempts} failed to send email to {recipient}: {e}")
                if attempt < max_attempts:
                    time.sleep(2)  # Pause before retry

        logger.error(f"Exhausted all {max_attempts} attempts to send session health alert email to {recipient}.")
        return False

    def build_logout_email(self, state: str, detected_at_str: str, source: str) -> Tuple[str, str, str]:
        """
        Builds subject, plain text body, and styled HTML body for session logout event.
        """
        subject = "⚠️ WhatsApp session logged out — attendance capture stopped"
        inst_id = settings.GREEN_API_INSTANCE_ID or "not-configured"

        text_body = f"""CRITICAL ALERT: WhatsApp Attendance Session Logged Out

The Green-API WhatsApp instance for Robotex India Trainers has disconnected or logged out.

Details:
- Current State: {state}
- Detection Time: {detected_at_str} (Asia/Kolkata)
- Detection Source: {source}
- Instance ID: {inst_id}

Impact:
Attendance capture has STOPPED. Field trainers' login and logout attendance photos submitted to the WhatsApp group cannot be received or processed until the session is restored.

Action Required:
1. Open the Green-API Console: https://console.green-api.com
2. Select Instance {inst_id}.
3. Re-scan the QR code using the official attendance phone to log back in.

This is an automated critical monitor alert.
"""

        html_body = f"""<!DOCTYPE html>
<html>
<head>
    <meta charset="utf-8">
</head>
<body style="font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif; line-height: 1.6; color: #1E293B; background-color: #F8FAFC; padding: 20px; margin: 0;">
    <div style="max-width: 620px; margin: 0 auto; background: #FFFFFF; border-radius: 8px; border: 1px solid #E2E8F0; overflow: hidden; box-shadow: 0 4px 6px -1px rgba(0, 0, 0, 0.1);">
        
        <!-- Header -->
        <div style="background-color: #DC2626; color: #FFFFFF; padding: 20px 24px;">
            <h1 style="margin: 0; font-size: 19px; font-weight: 700;">⚠️ WhatsApp Session Logged Out</h1>
            <p style="margin: 4px 0 0 0; font-size: 13px; color: #FECACA;">Critical: Attendance capture has stopped</p>
        </div>

        <!-- Content -->
        <div style="padding: 24px;">
            <p style="font-size: 15px; margin-top: 0;">Hello Admin,</p>
            <p style="font-size: 14px; color: #334155;">
                The <strong>Green-API WhatsApp session</strong> for the <em>Robotex India Trainers</em> attendance bot has disconnected or logged out.
            </p>

            <!-- Incident Card -->
            <div style="background-color: #FEF2F2; border-left: 4px solid #DC2626; border-radius: 4px; padding: 14px 18px; margin: 20px 0;">
                <p style="margin: 0 0 6px 0; font-size: 13px;"><strong>Instance State:</strong> <span style="color: #991B1B; font-weight: 700; text-transform: uppercase;">{state}</span></p>
                <p style="margin: 0 0 6px 0; font-size: 13px;"><strong>Detected At:</strong> {detected_at_str} (IST)</p>
                <p style="margin: 0 0 6px 0; font-size: 13px;"><strong>Detection Method:</strong> {source}</p>
                <p style="margin: 0; font-size: 13px;"><strong>Instance ID:</strong> {inst_id}</p>
            </div>

            <div style="background-color: #FFFBEB; border: 1px solid #FDE68A; border-radius: 6px; padding: 12px 16px; margin: 18px 0;">
                <p style="margin: 0; color: #92400E; font-size: 13px; font-weight: 600;">
                    🚨 Immediate Action Needed: Incoming trainer login and logout attendance photos will NOT be captured until this session is re-authorized.
                </p>
            </div>

            <h3 style="font-size: 14px; text-transform: uppercase; letter-spacing: 0.5px; color: #475569; margin: 24px 0 10px 0;">How to Reconnect:</h3>
            <ol style="font-size: 14px; color: #334155; padding-left: 20px; margin: 0 0 20px 0;">
                <li style="margin-bottom: 6px;">Open the Green-API console: <a href="https://console.green-api.com" style="color: #2563EB; text-decoration: underline;" target="_blank">console.green-api.com</a></li>
                <li style="margin-bottom: 6px;">Navigate to Instance <strong>{inst_id}</strong>.</li>
                <li style="margin-bottom: 6px;">Scan the QR code from the attendance WhatsApp phone to restore authorization.</li>
            </ol>

            <p style="font-size: 13px; color: #64748B; margin-top: 24px;">
                Once re-authorized, you will receive an automatic recovery confirmation email and attendance capture will resume immediately.
            </p>
        </div>

        <!-- Footer -->
        <div style="background-color: #F1F5F9; padding: 12px 24px; font-size: 12px; color: #64748B; border-top: 1px solid #E2E8F0; text-align: center;">
            Robotex Attendance & Work Hours Automated Health Monitoring
        </div>
    </div>
</body>
</html>
"""
        return subject, text_body, html_body

    def build_recovery_email(self, detected_at_str: str, source: str) -> Tuple[str, str, str]:
        """
        Builds subject, plain text body, and styled HTML body for session recovery event.
        """
        subject = "✅ WhatsApp session reconnected — attendance capture resumed"
        inst_id = settings.GREEN_API_INSTANCE_ID or "not-configured"

        text_body = f"""RECOVERY CONFIRMATION: WhatsApp Attendance Session Reconnected

The Green-API WhatsApp instance for Robotex India Trainers has successfully reconnected and is authorized.

Details:
- Current State: authorized
- Reconnected Time: {detected_at_str} (Asia/Kolkata)
- Source: {source}
- Instance ID: {inst_id}

Status:
Automated attendance capture and reconciliation have resumed. Incoming field trainer login and logout photos will be captured normally.

Robotex Attendance Automated Health Monitoring
"""

        html_body = f"""<!DOCTYPE html>
<html>
<head>
    <meta charset="utf-8">
</head>
<body style="font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif; line-height: 1.6; color: #1E293B; background-color: #F8FAFC; padding: 20px; margin: 0;">
    <div style="max-width: 620px; margin: 0 auto; background: #FFFFFF; border-radius: 8px; border: 1px solid #E2E8F0; overflow: hidden; box-shadow: 0 4px 6px -1px rgba(0, 0, 0, 0.1);">
        
        <!-- Header -->
        <div style="background-color: #16A34A; color: #FFFFFF; padding: 20px 24px;">
            <h1 style="margin: 0; font-size: 19px; font-weight: 700;">✅ WhatsApp Session Reconnected</h1>
            <p style="margin: 4px 0 0 0; font-size: 13px; color: #DCFCE7;">Attendance capture has resumed normally</p>
        </div>

        <!-- Content -->
        <div style="padding: 24px;">
            <p style="font-size: 15px; margin-top: 0;">Hello Admin,</p>
            <p style="font-size: 14px; color: #334155;">
                The <strong>Green-API WhatsApp session</strong> for the <em>Robotex India Trainers</em> attendance bot has successfully reconnected and is now in <strong>authorized</strong> state.
            </p>

            <div style="background-color: #F0FDF4; border-left: 4px solid #16A34A; border-radius: 4px; padding: 14px 18px; margin: 20px 0;">
                <p style="margin: 0 0 6px 0; font-size: 13px;"><strong>Instance State:</strong> <span style="color: #15803D; font-weight: 700; text-transform: uppercase;">AUTHORIZED</span></p>
                <p style="margin: 0 0 6px 0; font-size: 13px;"><strong>Reconnected At:</strong> {detected_at_str} (IST)</p>
                <p style="margin: 0 0 6px 0; font-size: 13px;"><strong>Detection Source:</strong> {source}</p>
                <p style="margin: 0; font-size: 13px;"><strong>Instance ID:</strong> {inst_id}</p>
            </div>

            <p style="font-size: 14px; color: #166534; font-weight: 600;">
                ✅ The attendance ingestion pipeline is active. No further action is required.
            </p>
        </div>

        <!-- Footer -->
        <div style="background-color: #F1F5F9; padding: 12px 24px; font-size: 12px; color: #64748B; border-top: 1px solid #E2E8F0; text-align: center;">
            Robotex Attendance & Work Hours Automated Health Monitoring
        </div>
    </div>
</body>
</html>
"""
        return subject, text_body, html_body

    def process_state(
        self,
        current_state: str,
        source: str,
        raw_payload: Optional[Dict[str, Any]] = None,
        db: Optional[Any] = None
    ) -> Dict[str, Any]:
        """
        Core state transition processor with strict deduplication.
        Executes for both Webhook arrivals and 5-minute Polling events.
        """
        now_dt = datetime.now(IST)
        now_str = now_dt.strftime("%Y-%m-%d %H:%M:%S")

        raw_state = (current_state or "").strip()
        is_authorized = (raw_state.lower() == "authorized")

        persisted = self.get_persisted_state(db)
        prev_state = persisted.get("state", "authorized")
        alert_sent = persisted.get("alert_sent", "0") == "1"

        # Log every state check (timestamp + result + source)
        logger.info(
            f"[SessionHealth] Check: timestamp='{now_str}', source='{source}', "
            f"state='{raw_state}', is_authorized={is_authorized}, prev_state='{prev_state}', alert_sent={alert_sent}"
        )

        recipient = self.get_admin_recipient(db)
        action_taken = "none"

        if not is_authorized:
            # Session is DOWN / LOGGED OUT
            if not alert_sent:
                # TRANSITION: First detection of logout -> send alert immediately
                logger.warning(f"[SessionHealth] Transition detected: '{prev_state}' -> '{raw_state}'. Dispatching logout alert email to {recipient}...")
                subj, txt, html = self.build_logout_email(raw_state, now_str, source)
                email_ok = self.send_email_with_retry(subj, txt, html, recipient, db=db, max_attempts=2)
                
                self.set_persisted_state({
                    "state": raw_state,
                    "alert_sent": "1",
                    "last_checked_at": now_str,
                    "last_down_at": now_str
                }, db=db)
                action_taken = "logout_alert_sent" if email_ok else "logout_alert_failed"
            else:
                # DEDUPLICATION: Still down, alert already sent
                logger.info(f"[SessionHealth] Deduplicated: WhatsApp session remains down ('{raw_state}'). Alert already dispatched at {persisted.get('last_down_at')}.")
                self.set_persisted_state({
                    "state": raw_state,
                    "last_checked_at": now_str
                }, db=db)
                action_taken = "deduplicated_down"
        else:
            # Session is UP / AUTHORIZED
            if alert_sent:
                # TRANSITION: Recovered from down state -> send recovery confirmation
                logger.info(f"[SessionHealth] Recovery detected! State transitioned from down to '{raw_state}'. Sending recovery confirmation email to {recipient}...")
                subj, txt, html = self.build_recovery_email(now_str, source)
                email_ok = self.send_email_with_retry(subj, txt, html, recipient, db=db, max_attempts=2)
                
                self.set_persisted_state({
                    "state": "authorized",
                    "alert_sent": "0",
                    "last_checked_at": now_str,
                    "last_recovered_at": now_str
                }, db=db)
                action_taken = "recovery_alert_sent" if email_ok else "recovery_alert_failed"
            else:
                # Healthy steady-state
                self.set_persisted_state({
                    "state": "authorized",
                    "last_checked_at": now_str
                }, db=db)
                action_taken = "steady_authorized"

        return {
            "status": "success",
            "current_state": raw_state,
            "is_authorized": is_authorized,
            "prev_state": prev_state,
            "action_taken": action_taken,
            "timestamp": now_str,
            "source": source,
            "recipient": recipient
        }

    def check_state_via_polling(self, db: Optional[Any] = None) -> Dict[str, Any]:
        """
        FALLBACK: 5-minute periodic health check calling Green-API getStateInstance.
        """
        inst_id = settings.GREEN_API_INSTANCE_ID
        token = settings.GREEN_API_TOKEN

        if not inst_id or not token:
            logger.warning("[SessionHealth] Green-API credentials not configured. Skipping poll.")
            return {"status": "skipped", "reason": "credentials_missing"}

        host = self.get_green_api_host()
        url = f"{host}/waInstance{inst_id}/getStateInstance/{token}"

        try:
            with httpx.Client(timeout=15.0) as client:
                resp = client.get(url)
                if resp.status_code == 200:
                    data = resp.json()
                    state = data.get("stateInstance") or data.get("statusInstance") or "unknown"
                    return self.process_state(state, source="polling (5-min fallback)", raw_payload=data, db=db)
                else:
                    logger.error(f"[SessionHealth] getStateInstance returned HTTP {resp.status_code}: {resp.text}")
                    # If server returns 401 or 403 or error, treat as notAuthorized
                    return self.process_state(f"http_error_{resp.status_code}", source="polling_http_error", db=db)
        except Exception as e:
            logger.error(f"[SessionHealth] Exception during getStateInstance polling: {e}")
            # Network failure to reach Green-API
            return {"status": "error", "error": str(e), "timestamp": datetime.now(IST).strftime("%Y-%m-%d %H:%M:%S")}

    def handle_webhook_payload(self, payload: Dict[str, Any], db: Optional[Any] = None) -> Dict[str, Any]:
        """
        PRIMARY: Real-time webhook handler for stateInstanceChanged / statusInstanceChanged events.
        """
        type_webhook = payload.get("typeWebhook") or ""

        # Extract state from various potential vendor attributes
        state = (
            payload.get("stateInstance") or
            payload.get("statusInstance") or
            payload.get("authorizationStatus") or
            payload.get("state") or
            payload.get("status") or
            "unknown"
        )

        logger.info(f"[SessionHealth] Webhook received: typeWebhook='{type_webhook}', state='{state}'")
        return self.process_state(state, source=f"webhook ({type_webhook})", raw_payload=payload, db=db)


session_health_service = SessionHealthService()

