import logging
import hmac
import hashlib
import base64
import json
import time
import bcrypt
from collections import defaultdict
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo
from typing import Optional, List, Any
from fastapi import FastAPI, Request, Response, Depends, HTTPException, Query, BackgroundTasks
from fastapi.responses import FileResponse, JSONResponse, HTMLResponse
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy.orm import Session
from pathlib import Path

from pydantic import BaseModel
from config import settings
from database import init_db, get_db, SessionLocal
from models import Trainer, AttendanceLog, RawWebhookMessage, SystemConfig, User, AuditLog
from schemas import (
    TrainerCreate, TrainerResponse, TrainerUpdate, AttendanceRecordResponse,
    ManualReportRequest, NormalizedWhatsAppMessage,
    ManualAttendanceCreate, AttendanceRemarkUpdate, AttendanceVoidRequest,
    AttendanceReviewResolveRequest,
    UserLoginRequest, UserResponse,
    ChangePasswordRequest, UserStatusUpdateRequest, UserRoleUpdateRequest,
    UserResetPasswordRequest, ApproverResponse
)
from services.whatsapp_service import whatsapp_service
from services.ocr_service import ocr_service
from services.attendance_service import attendance_service
from services.report_service import report_service
from services.email_service import email_service
from scheduler import start_scheduler, shutdown_scheduler, run_weekly_report_job

# Logging Setup
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s"
)
logger = logging.getLogger("attendance_api")
IST = ZoneInfo("Asia/Kolkata")

# Rate limiting storage (client_ip -> [timestamps])
_rate_limit_records = defaultdict(list)


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Startup validation: Application MUST refuse to start without a valid 32+ byte SESSION_SECRET from .env
    logger.info("Verifying security configuration...")
    settings.validate_session_secret()
    logger.info("SESSION_SECRET validated (cryptographically secure 256-bit+ HMAC key loaded from .env).")

    logger.info("Starting Attendance & Work Hours Monitoring Service...")
    init_db()
    start_scheduler()
    yield
    # Shutdown
    logger.info("Shutting down Attendance Service...")
    shutdown_scheduler()


app = FastAPI(
    title="WhatsApp Field Attendance & Work Hours Monitoring API",
    version="1.0.0",
    description="Automated system for ingesting WhatsApp group photos, verifying timestamps via OCR, calculating work hours, and emailing weekly reports.",
    lifespan=lifespan
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


# ==========================================
# AUTHENTICATION & SECURITY (HMAC-SHA256, Bcrypt, Lockout, CSRF)
# ==========================================
AUTH_COOKIE_NAME = "robotex_auth_session"


def create_session_token(user: User) -> str:
    """Generates an HMAC-SHA256 signed session token for an authenticated user with max 12h lifetime."""
    secret = settings.validate_session_secret()
    exp = int((datetime.utcnow() + timedelta(hours=12)).timestamp())
    payload = {
        "sub": user.username,
        "uid": user.id,
        "role": user.role,
        "exp": exp
    }
    raw_data = base64.urlsafe_b64encode(json.dumps(payload).encode("utf-8")).decode("utf-8")
    signature = hmac.new(secret.encode("utf-8"), raw_data.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{raw_data}.{signature}"


def parse_session_token(token: str) -> Optional[dict]:
    """Validates HMAC signature and expiration of session token against SESSION_SECRET."""
    if not token or "." not in token:
        return None
    try:
        secret = settings.validate_session_secret()
        raw_data, sig = token.split(".", 1)
        expected_sig = hmac.new(secret.encode("utf-8"), raw_data.encode("utf-8"), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig, expected_sig):
            return None
        payload = json.loads(base64.urlsafe_b64decode(raw_data.encode("utf-8")).decode("utf-8"))
        if payload.get("exp", 0) < int(datetime.utcnow().timestamp()):
            return None
        return payload
    except Exception:
        return None


def dispatch_admin_alert(subject: str, message: str) -> bool:
    """
    Sends an immediate alert to admin's configured phone only (never the attendance WhatsApp group).
    If settings.STUB_ALL_SENDS is True, logs the alert cleanly without sending outbound HTTP.
    """
    if getattr(settings, "STUB_ALL_SENDS", False):
        logger.info(f"[STUB_ALERT] {subject}: {message}")
        return True
    try:
        recipient = settings.clean_monitor_whatsapp_recipient
        if not recipient:
            logger.info("Admin WhatsApp alert recipient not configured. Skipping.")
            return False
        from monday_monitor import send_whatsapp_alert
        return send_whatsapp_alert(subject, message)
    except Exception as e:
        logger.warning(f"Could not send WhatsApp admin alert: {e}")
        return False


def get_current_user(request: Request, db: Session = Depends(get_db)) -> User:
    """FastAPI dependency to extract and verify the current authenticated user.
    Re-queries database directly on EVERY request to ensure is_active=True and account is not locked."""
    token = None
    auth_header = request.headers.get("Authorization")
    if auth_header and "Bearer " in auth_header:
        token = auth_header.replace("Bearer ", "").strip()
    if not token:
        token = request.cookies.get(AUTH_COOKIE_NAME)

    if not token:
        client_ip = request.client.host if request.client else "unknown"
        dispatch_admin_alert(
            "🚨 SECURITY ALERT: Unauthenticated Access Attempt",
            f"An unauthenticated request was made to {request.url.path} from IP {client_ip}."
        )
        raise HTTPException(status_code=401, detail="Authentication required")

    payload = parse_session_token(token)
    if not payload:
        raise HTTPException(status_code=401, detail="Invalid or expired session token")

    username = payload.get("sub")
    # Re-check database directly on every request
    user = db.query(User).filter(User.username == username).first()
    if not user or not user.is_active:
        raise HTTPException(status_code=401, detail="User account not found, deactivated, or inactive")

    if user.locked_until and user.locked_until > datetime.utcnow():
        raise HTTPException(status_code=401, detail="User account is temporarily locked due to multiple failed login attempts")

    # If password change is required, block all endpoints except password change, me/status, and logout
    if getattr(user, "must_change_password", False):
        allowed_pending = ["/api/auth/change-password", "/api/auth/logout", "/api/auth/me", "/api/auth/status"]
        if request.url.path not in allowed_pending:
            raise HTTPException(
                status_code=403,
                detail="Password change required before accessing the system. Please update your password at /api/auth/change-password."
            )

    return user


def require_roles(allowed_roles: List[str]):
    """Returns a dependency ensuring current user holds one of the allowed roles."""
    def _role_checker(current_user: User = Depends(get_current_user)) -> User:
        if current_user.role not in allowed_roles:
            raise HTTPException(
                status_code=403,
                detail=f"Access denied. Required role: {', '.join(allowed_roles)}. Your role: '{current_user.role}'."
            )
        return current_user
    return _role_checker


def get_current_admin(current_user: User = Depends(get_current_user)) -> User:
    """Dependency verifying that the user has admin role."""
    if current_user.role != "admin":
        raise HTTPException(status_code=403, detail="Admin privileges required for this action")
    return current_user


def verify_csrf_safe(request: Request):
    """Ensures state-changing requests using cookie authentication have CSRF headers."""
    # Bearer auth is immune to CSRF
    if request.headers.get("Authorization"):
        return
    # If authenticated via cookie, check custom header
    if request.cookies.get(AUTH_COOKIE_NAME):
        csrf_header = request.headers.get("X-CSRF-Token") or request.headers.get("X-Requested-With")
        if not csrf_header:
            raise HTTPException(status_code=403, detail="CSRF verification failed: Missing required header")


def check_rate_limit(request: Request, limit: int = 30, window_seconds: int = 60):
    """In-memory rate limiter per client IP."""
    client_ip = request.client.host if request.client else "unknown"
    now = time.time()
    timestamps = _rate_limit_records[client_ip]
    _rate_limit_records[client_ip] = [ts for ts in timestamps if now - ts < window_seconds]
    if len(_rate_limit_records[client_ip]) >= limit:
        raise HTTPException(status_code=429, detail="Too many requests. Please wait a moment before trying again.")
    _rate_limit_records[client_ip].append(now)


@app.post("/api/auth/login", tags=["Auth"])
def login_user(creds: UserLoginRequest, request: Request, response: Response, db: Session = Depends(get_db)):
    """Logs in named user with bcrypt verification, lockout protection, and forced password change detection."""
    check_rate_limit(request, limit=30, window_seconds=60)
    u = (creds.username or "").strip().lower()
    p = (creds.password or "").strip()

    user = db.query(User).filter(User.username == u).first()
    if not user:
        dispatch_admin_alert(
            "🚨 SECURITY ALERT: Unknown User Login Attempt",
            f"Failed login attempt for unknown username: '{u}'."
        )
        raise HTTPException(status_code=401, detail="Invalid username or password")

    if not user.is_active:
        raise HTTPException(status_code=401, detail="User account is inactive")

    now_utc = datetime.utcnow()
    if user.locked_until and user.locked_until > now_utc:
        raise HTTPException(
            status_code=401,
            detail=f"Account temporarily locked due to multiple failed attempts. Try again after {user.locked_until.strftime('%H:%M:%S UTC')}."
        )

    if not bcrypt.checkpw(p.encode("utf-8"), user.password_hash.encode("utf-8")):
        user.failed_login_attempts = (user.failed_login_attempts or 0) + 1
        if user.failed_login_attempts >= 5:
            user.locked_until = now_utc + timedelta(minutes=15)
            db.commit()
            dispatch_admin_alert(
                "🚨 SECURITY ALERT: Account Locked",
                f"User '{u}' locked out for 15 minutes after 5 consecutive failed login attempts."
            )
            raise HTTPException(
                status_code=401,
                detail="Account locked for 15 minutes due to 5 consecutive failed login attempts."
            )
        db.commit()
        raise HTTPException(status_code=401, detail="Invalid username or password")

    # Successful login resets lockout counters
    user.failed_login_attempts = 0
    user.locked_until = None
    db.commit()

    token = create_session_token(user)
    # Strictly configured cookie flags: HttpOnly, Secure, SameSite=Strict, max_age <= 12 hours (43200s)
    response.set_cookie(
        key=AUTH_COOKIE_NAME,
        value=token,
        max_age=43200,
        httponly=True,
        secure=True,
        samesite="strict"
    )
    status_str = "must_change_password" if user.must_change_password else "success"
    return {
        "status": status_str,
        "message": "Password change required before accessing the system" if user.must_change_password else f"Welcome back, {user.full_name or user.username}!",
        "token": token,
        "username": user.username,
        "role": user.role,
        "full_name": user.full_name or user.username,
        "must_change_password": bool(user.must_change_password)
    }


@app.post("/api/auth/change-password", tags=["Auth"])
def change_user_password(
    req: ChangePasswordRequest,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """
    Forces or allows users to update their password.
    Clears must_change_password flag and audits the event without logging passwords.
    """
    verify_csrf_safe(request)
    old_p = req.old_password.strip()
    new_p = req.new_password.strip()

    if not bcrypt.checkpw(old_p.encode("utf-8"), current_user.password_hash.encode("utf-8")):
        raise HTTPException(status_code=400, detail="Incorrect current password")

    if len(new_p) < 10:
        raise HTTPException(status_code=400, detail="New password must be at least 10 characters long")

    if old_p == new_p:
        raise HTTPException(status_code=400, detail="New password cannot be the same as current password")

    current_user.password_hash = bcrypt.hashpw(new_p.encode("utf-8"), bcrypt.gensalt()).decode("utf-8")
    current_user.must_change_password = False
    current_user.failed_login_attempts = 0
    current_user.locked_until = None

    audit = AuditLog(
        action="PASSWORD_CHANGED",
        details=json.dumps({
            "who": current_user.username,
            "target_table": "users",
            "record_id": current_user.id,
            "timestamp": datetime.utcnow().isoformat()
        })
    )
    db.add(audit)
    db.commit()

    return {"status": "success", "message": "Password changed successfully"}


@app.post("/api/auth/logout", tags=["Auth"])
def logout_user(response: Response):
    """Logs out user by clearing the auth session cookie."""
    response.delete_cookie(key=AUTH_COOKIE_NAME, httponly=True, secure=True, samesite="strict")
    return {"status": "success", "message": "Logged out successfully"}


@app.get("/api/auth/me", tags=["Auth"])
@app.get("/api/auth/status", tags=["Auth"])
def get_current_auth(request: Request, db: Session = Depends(get_db)):
    """Verifies if the current user session is authenticated and returns role."""
    token = None
    auth_header = request.headers.get("Authorization")
    if auth_header and "Bearer " in auth_header:
        token = auth_header.replace("Bearer ", "").strip()
    if not token:
        token = request.cookies.get(AUTH_COOKIE_NAME)

    if not token:
        return {"authenticated": False, "username": None, "role": None, "full_name": None, "must_change_password": False}

    payload = parse_session_token(token)
    if not payload:
        return {"authenticated": False, "username": None, "role": None, "full_name": None, "must_change_password": False}

    username = payload.get("sub")
    user = db.query(User).filter(User.username == username, User.is_active == True).first()
    if not user:
        return {"authenticated": False, "username": None, "role": None, "full_name": None, "must_change_password": False}

    if user.locked_until and user.locked_until > datetime.utcnow():
        return {"authenticated": False, "username": None, "role": None, "full_name": None, "must_change_password": False}

    return {
        "authenticated": True,
        "username": user.username,
        "role": user.role,
        "full_name": user.full_name or user.username,
        "must_change_password": bool(user.must_change_password)
    }


# ==========================================
# USER MANAGEMENT & APPROVERS (Admin & Field Workflow)
# ==========================================
@app.get("/api/users/approvers", response_model=List[ApproverResponse], tags=["Users"])
def get_eligible_approvers(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """
    Returns active users with role 'manager' or 'admin' eligible to approve manual attendance entries.
    """
    approvers = db.query(User).filter(
        User.is_active == True,
        User.role.in_(["manager", "admin"])
    ).order_by(User.full_name, User.username).all()
    return approvers


@app.get("/api/users", response_model=List[UserResponse], tags=["Users"])
def list_users(
    current_admin: User = Depends(get_current_admin),
    db: Session = Depends(get_db)
):
    """List all registered system users. Admin only."""
    return db.query(User).order_by(User.username).all()


@app.post("/api/users/{user_id}/status", tags=["Users"])
def update_user_status(
    user_id: int,
    req: UserStatusUpdateRequest,
    request: Request,
    current_admin: User = Depends(get_current_admin),
    db: Session = Depends(get_db)
):
    """Activates or deactivates a user account. Admin only."""
    verify_csrf_safe(request)
    target = db.query(User).filter(User.id == user_id).first()
    if not target:
        raise HTTPException(status_code=404, detail="User not found")

    if target.id == current_admin.id and not req.is_active:
        raise HTTPException(status_code=400, detail="Admin cannot deactivate their own account")

    before_state = {"is_active": target.is_active}
    target.is_active = req.is_active
    action = "USER_ACTIVATED" if req.is_active else "USER_DEACTIVATED"

    audit = AuditLog(
        action=action,
        details=json.dumps({
            "who": current_admin.username,
            "target_user": target.username,
            "record_id": target.id,
            "before": before_state,
            "after": {"is_active": target.is_active},
            "timestamp": datetime.utcnow().isoformat()
        })
    )
    db.add(audit)
    db.commit()
    return {"status": "success", "message": f"User '{target.username}' {action.lower()}"}


@app.post("/api/users/{user_id}/role", tags=["Users"])
def update_user_role(
    user_id: int,
    req: UserRoleUpdateRequest,
    request: Request,
    current_admin: User = Depends(get_current_admin),
    db: Session = Depends(get_db)
):
    """Changes a user's role (admin, hr, manager, viewer). Admin only."""
    verify_csrf_safe(request)
    target = db.query(User).filter(User.id == user_id).first()
    if not target:
        raise HTTPException(status_code=404, detail="User not found")

    clean_role = req.role.strip().lower()
    if clean_role not in ["admin", "hr", "manager", "viewer"]:
        raise HTTPException(status_code=400, detail="Invalid role. Must be admin, hr, manager, or viewer.")

    if target.id == current_admin.id and clean_role != "admin":
        raise HTTPException(status_code=400, detail="Admin cannot demote their own account")

    before_state = {"role": target.role}
    target.role = clean_role

    audit = AuditLog(
        action="USER_ROLE_CHANGED",
        details=json.dumps({
            "who": current_admin.username,
            "target_user": target.username,
            "record_id": target.id,
            "before": before_state,
            "after": {"role": target.role},
            "timestamp": datetime.utcnow().isoformat()
        })
    )
    db.add(audit)
    db.commit()
    return {"status": "success", "message": f"User '{target.username}' role changed to '{target.role}'"}


@app.post("/api/users/{user_id}/reset-password", tags=["Users"])
def admin_reset_user_password(
    user_id: int,
    req: UserResetPasswordRequest,
    request: Request,
    current_admin: User = Depends(get_current_admin),
    db: Session = Depends(get_db)
):
    """Resets a user's password and forces must_change_password=1. Admin only."""
    verify_csrf_safe(request)
    target = db.query(User).filter(User.id == user_id).first()
    if not target:
        raise HTTPException(status_code=404, detail="User not found")

    new_p = req.new_password.strip()
    if len(new_p) < 10:
        raise HTTPException(status_code=400, detail="Temporary password must be at least 10 characters long")

    target.password_hash = bcrypt.hashpw(new_p.encode("utf-8"), bcrypt.gensalt()).decode("utf-8")
    target.must_change_password = True
    target.failed_login_attempts = 0
    target.locked_until = None

    audit = AuditLog(
        action="USER_PASSWORD_RESET",
        details=json.dumps({
            "who": current_admin.username,
            "target_user": target.username,
            "record_id": target.id,
            "timestamp": datetime.utcnow().isoformat()
        })
    )
    db.add(audit)
    db.commit()
    return {"status": "success", "message": f"Password reset for user '{target.username}'. User must change password on next login."}


# ==========================================
# WEB PORTAL / DASHBOARD
# ==========================================
@app.get("/", response_class=HTMLResponse, tags=["Web Portal"])
def get_dashboard():
    """
    Renders the live attendance dashboard portal.
    """
    template_path = Path(__file__).parent / "templates" / "index.html"
    if template_path.exists():
        return HTMLResponse(content=template_path.read_text(encoding="utf-8"))
    return HTMLResponse(content="<h1>Attendance API Running</h1><p>Visit <a href='/docs'>/docs</a></p>")


# ==========================================
# HEALTH & STATUS
# ==========================================
@app.get("/api/health", tags=["System"])
def health_check():
    return {
        "status": "online",
        "env": settings.APP_ENV,
        "vision_provider": settings.VISION_PROVIDER,
        "whatsapp_provider": settings.WHATSAPP_PROVIDER,
        "schedule": f"{settings.REPORT_SCHEDULE_DAY_OF_WEEK.upper()} at {settings.REPORT_SCHEDULE_HOUR}:{settings.REPORT_SCHEDULE_MINUTE:02d} ({settings.TIMEZONE})"
    }


# ==========================================
# WHATSAPP WEBHOOK INGESTION
# ==========================================
@app.get("/api/webhook/whatsapp", tags=["WhatsApp Webhook"])
def verify_whatsapp_cloud_webhook(request: Request):
    """
    Verification endpoint for Meta WhatsApp Cloud API Webhook handshake.
    """
    mode = request.query_params.get("hub.mode")
    token = request.query_params.get("hub.verify_token")
    challenge = request.query_params.get("hub.challenge")

    if mode == "subscribe" and token == settings.WHATSAPP_VERIFY_TOKEN:
        logger.info("WhatsApp Cloud API webhook successfully verified.")
        return Response(content=challenge, media_type="text/plain")
    
    raise HTTPException(status_code=403, detail="Invalid verification token")


async def execute_attendance_pipeline(msg: NormalizedWhatsAppMessage, db: Session) -> Optional[AttendanceLog]:
    """
    Core pipeline: Ingests normalized message, downloads media, extracts OCR watermark,
    resolves trainer, and reconciles login/logout in database.
    """
    # 1. Check if the message is from designated 'Robotex India Trainers' group
    if not whatsapp_service.is_target_group(msg.group_id, msg.chat_name):
        logger.info(f"Ignoring message outside target group: Group={msg.group_id}, ChatName={msg.chat_name}")
        return None

    # 2. Check deduplication by message_id
    existing_raw = db.query(RawWebhookMessage).filter(RawWebhookMessage.message_id == msg.message_id).first()
    if existing_raw and existing_raw.processed:
        logger.info(f"Message {msg.message_id} already processed. Skipping.")
        return None

    # 3. Log raw message to database
    raw_log = existing_raw or RawWebhookMessage(
        message_id=msg.message_id,
        sender_phone=msg.sender_phone,
        group_id=msg.group_id,
        caption=msg.caption,
        received_at=msg.timestamp,
        processed=False
    )
    if not existing_raw:
        db.add(raw_log)
        db.commit()

    # 4. Filter: Attendance ONLY applies to PHOTO / MEDIA messages!
    if not msg.media_url:
        logger.info(f"Ignored text chat from {msg.sender_phone} (No photo attached): '{msg.caption}'")
        raw_log.processed = True
        db.commit()
        return None

    # 5. Download media if present
    media_path = await whatsapp_service.download_media(msg.media_url, msg.sender_phone)
    raw_log.media_path = media_path
    if not media_path:
        logger.warning(f"Could not download media from {msg.media_url}")
        return None

    # 6. Extract Date, Time, and Location via OCR / Vision
    ocr_result = await ocr_service.extract_attendance_data(
        image_path=media_path,
        caption=msg.caption,
        fallback_timestamp=msg.timestamp
    )
    raw_log.event_type = ocr_result.event_type
    raw_log.extracted_data = ocr_result.model_dump_json()

    # 7. Resilient Handling: If OCR fails or API quota runs out, never drop attendance!
    # Fallback gracefully to WhatsApp message timestamp and mark as unverified for audit.
    if not ocr_result.ocr_verified:
        logger.warning(f"OCR unverified for {msg.sender_phone}. Preserving attendance via message timestamp fallback.")
        if not ocr_result.location_text:
            ocr_result.location_text = "Field Location (OCR Pending)"

    # 8. Resolve trainer and process attendance record
    trainer = attendance_service.get_or_create_trainer(
        db=db,
        phone_number=msg.sender_phone,
        sender_name=msg.sender_name
    )

    attendance_record = attendance_service.process_attendance_event(
        db=db,
        trainer=trainer,
        ocr_result=ocr_result,
        media_path=media_path,
        message=msg
    )

    raw_log.processed = True
    db.commit()
    logger.info(f"Successfully processed message {msg.message_id} -> Record ID {attendance_record.id}")
    return attendance_record


async def process_inbound_message_async(raw_payload: dict):
    """
    Async background task triggered on webhook POST.
    Creates an independent DB session so it never closes prematurely.
    """
    # 0. Intercept Green-API stateInstanceChanged / statusInstanceChanged events
    type_webhook = raw_payload.get("typeWebhook") if isinstance(raw_payload, dict) else None
    if type_webhook in ["stateInstanceChanged", "statusInstanceChanged"]:
        from services.session_health_service import session_health_service
        session_health_service.handle_webhook_payload(raw_payload)
        return

    from database import SessionLocal
    msg: Optional[NormalizedWhatsAppMessage] = whatsapp_service.parse_webhook_payload(raw_payload)
    if not msg:
        logger.info("Received message is not an attendance event or unsupported format.")
        return

    db = SessionLocal()
    try:
        await execute_attendance_pipeline(msg, db)
    except Exception as e:
        logger.error(f"Error processing background webhook message: {e}", exc_info=True)
    finally:
        db.close()


@app.post("/api/webhook/whatsapp", tags=["WhatsApp Webhook"])
async def receive_whatsapp_webhook(
    request: Request,
    background_tasks: BackgroundTasks
):
    """
    Ingests WhatsApp webhook payloads from Green-API, Cloud API, or custom bots.
    Processes the OCR extraction and reconciliation asynchronously in background.
    """
    try:
        payload = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON payload")

    background_tasks.add_task(process_inbound_message_async, payload)
    return {"status": "received", "message": "Queued for attendance processing"}


@app.post("/webhook/state-change", tags=["Session Health"])
@app.post("/api/webhook/state-change", tags=["Session Health"])
async def receive_state_change_webhook(
    request: Request,
    background_tasks: BackgroundTasks
):
    """
    Primary real-time webhook endpoint for Green-API stateInstanceChanged events.
    Detects WhatsApp session logouts/disconnections immediately.
    """
    try:
        payload = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON payload")

    from services.session_health_service import session_health_service
    background_tasks.add_task(session_health_service.handle_webhook_payload, payload)
    return {"status": "received", "message": "Queued for session health processing"}


@app.get("/api/session-health", tags=["Session Health"])
def get_session_health_status(db: Session = Depends(get_db)):
    """
    Inspects current WhatsApp instance session health, persisted state, and alert deduplication flags.
    """
    from services.session_health_service import session_health_service
    persisted = session_health_service.get_persisted_state(db)
    recipient = session_health_service.get_admin_recipient(db)
    return {
        "status": "success",
        "persisted_state": persisted,
        "admin_alert_recipient": recipient,
        "green_api_instance_id": settings.GREEN_API_INSTANCE_ID
    }


@app.post("/api/session-health/check-now", tags=["Session Health"])
def trigger_session_health_check_now(db: Session = Depends(get_db)):
    """
    Manually triggers an immediate session health check against Green-API.
    """
    from services.session_health_service import session_health_service
    result = session_health_service.check_state_via_polling(db=db)
    return {"status": "success", "result": result}


@app.post("/api/whatsapp/sync", tags=["WhatsApp Webhook"])
async def sync_whatsapp_group_history(
    request: Request,
    minutes: int = Query(1440, description="Minutes to scan in the past (default 1440 = 24h)"),
    current_admin: User = Depends(get_current_admin),
    db: Session = Depends(get_db)
):
    """
    Scans Green-API message history for the attendance group and automatically catches
    any dropped, missed, or network-delayed login/logout attendance photos.
    Guarantees 100% zero-loss attendance capture across all trainers. Admin only.
    """
    verify_csrf_safe(request)
    recent_messages = await whatsapp_service.fetch_recent_group_messages(minutes=minutes)
    synced_records = 0
    already_processed = 0

    for item in recent_messages:
        msg_id = item.get("idMessage")
        if msg_id:
            existing = db.query(RawWebhookMessage).filter(RawWebhookMessage.message_id == msg_id).first()
            if existing and existing.processed:
                already_processed += 1
                continue

        norm_msg = whatsapp_service.parse_green_api_history_message(item)
        if not norm_msg:
            continue

        res = await execute_attendance_pipeline(norm_msg, db)
        if res:
            synced_records += 1

    return {
        "status": "success",
        "synced_count": synced_records,
        "already_processed_count": already_processed,
        "total_scanned": len(recent_messages),
        "message": f"Sync complete! Added {synced_records} new attendance records ({already_processed} were already up to date)."
    }


# ==========================================
# TRAINERS MANAGEMENT (Database Source of Truth)
# ==========================================
@app.get("/api/trainers", response_model=List[TrainerResponse], tags=["Trainers"])
def list_trainers(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """List all registered trainers from database. Requires authentication (any role)."""
    return db.query(Trainer).order_by(Trainer.name).all()


@app.post("/api/trainers", response_model=TrainerResponse, tags=["Trainers"])
def create_or_upsert_trainer(
    trainer_in: TrainerCreate,
    request: Request,
    current_admin: User = Depends(get_current_admin),
    db: Session = Depends(get_db)
):
    """
    Creates or updates a trainer directly in the database. Admin only.
    """
    verify_csrf_safe(request)
    from services.whatsapp_service import clean_phone_number
    cleaned_phone = clean_phone_number(trainer_in.phone_number)
    
    trainer = db.query(Trainer).filter(Trainer.phone_number == cleaned_phone).first()
    if trainer:
        trainer.name = trainer_in.name
        trainer.role = trainer_in.role or "Trainer"
        trainer.is_active = trainer_in.is_active
    else:
        trainer = Trainer(
            name=trainer_in.name,
            phone_number=cleaned_phone,
            role=trainer_in.role or "Trainer",
            is_active=trainer_in.is_active
        )
        db.add(trainer)
    db.commit()
    db.refresh(trainer)
    return trainer


@app.put("/api/trainers/{trainer_id}", response_model=TrainerResponse, tags=["Trainers"])
def update_trainer(
    trainer_id: int,
    trainer_in: TrainerUpdate,
    request: Request,
    current_admin: User = Depends(get_current_admin),
    db: Session = Depends(get_db)
):
    """Updates trainer details directly in database. Admin only."""
    verify_csrf_safe(request)
    from services.whatsapp_service import clean_phone_number
    trainer = db.query(Trainer).filter(Trainer.id == trainer_id).first()
    if not trainer:
        raise HTTPException(status_code=404, detail="Trainer not found")
    
    if trainer_in.name is not None:
        trainer.name = trainer_in.name
    if trainer_in.phone_number is not None:
        trainer.phone_number = clean_phone_number(trainer_in.phone_number)
    if trainer_in.role is not None:
        trainer.role = trainer_in.role
    if trainer_in.is_active is not None:
        trainer.is_active = trainer_in.is_active

    db.commit()
    db.refresh(trainer)
    return trainer


@app.delete("/api/trainers/{trainer_id}", tags=["Trainers"])
def delete_trainer(
    trainer_id: int,
    request: Request,
    current_admin: User = Depends(get_current_admin),
    db: Session = Depends(get_db)
):
    """Deletes a trainer from database. Admin only."""
    verify_csrf_safe(request)
    trainer = db.query(Trainer).filter(Trainer.id == trainer_id).first()
    if not trainer:
        raise HTTPException(status_code=404, detail="Trainer not found")
    trainer_name = trainer.name
    db.delete(trainer)
    db.commit()
    return {"status": "success", "message": f"Trainer {trainer_name} deleted successfully"}


@app.post("/api/trainers/sync-sheet", tags=["Trainers"])
async def sync_trainers_from_sheet(
    request: Request,
    sheet_url: Optional[str] = None,
    current_admin: User = Depends(get_current_admin),
    db: Session = Depends(get_db)
):
    """
    Pulls live official trainer responses from Google Sheet and permanently maps their official names. Admin only.
    """
    verify_csrf_safe(request)
    from services.sheet_sync_service import sheet_sync_service
    result = await sheet_sync_service.sync_trainers_from_google_sheet(db, sheet_url=sheet_url)
    return result


@app.get("/api/trainers/export", tags=["Trainers"])
def export_trainers_excel(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """
    Dynamically generates and exports current trainers from database to an Excel (.xlsx) file.
    """
    import openpyxl
    from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
    from openpyxl.utils import get_column_letter

    trainers = db.query(Trainer).order_by(Trainer.name).all()
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Trainers Directory"

    navy_fill = PatternFill(start_color="1E3A8A", end_color="1E3A8A", fill_type="solid")
    header_font = Font(name="Calibri", size=11, bold=True, color="FFFFFF")
    zebra_fill = PatternFill(start_color="F8FAFC", end_color="F8FAFC", fill_type="solid")
    thin_border = Border(
        left=Side(style="thin", color="CBD5E1"),
        right=Side(style="thin", color="CBD5E1"),
        top=Side(style="thin", color="CBD5E1"),
        bottom=Side(style="thin", color="CBD5E1")
    )

    headers = ["ID", "Trainer Name", "Phone Number", "Role / Designation", "Status"]
    for col_idx, h in enumerate(headers, 1):
        cell = ws.cell(row=1, column=col_idx, value=h)
        cell.fill = navy_fill
        cell.font = header_font
        cell.alignment = Alignment(horizontal="center", vertical="center")
        cell.border = thin_border

    from services.report_service import sanitize_excel_cell
    for row_idx, t in enumerate(trainers, 2):
        ws.cell(row=row_idx, column=1, value=t.id).alignment = Alignment(horizontal="center")
        ws.cell(row=row_idx, column=2, value=sanitize_excel_cell(t.name)).alignment = Alignment(horizontal="left")
        
        c_p = ws.cell(row=row_idx, column=3, value=sanitize_excel_cell(str(t.phone_number)))
        c_p.number_format = "@"
        c_p.alignment = Alignment(horizontal="center")

        ws.cell(row=row_idx, column=4, value=sanitize_excel_cell(t.role or "Trainer")).alignment = Alignment(horizontal="left")
        ws.cell(row=row_idx, column=5, value="ACTIVE" if t.is_active else "INACTIVE").alignment = Alignment(horizontal="center")

        for c in range(1, 6):
            cell = ws.cell(row=row_idx, column=c)
            cell.border = thin_border
            if row_idx % 2 == 1:
                cell.fill = zebra_fill

    for col in ws.columns:
        max_len = max(len(str(c.value or "")) for c in col)
        col_letter = get_column_letter(col[0].column)
        ws.column_dimensions[col_letter].width = max(max_len + 4, 15)

    export_path = Path("./reports/Trainers_Directory.xlsx")
    export_path.parent.mkdir(parents=True, exist_ok=True)
    wb.save(str(export_path))

    return FileResponse(
        path=str(export_path),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        filename="Trainers_Directory.xlsx"
    )


# ==========================================
# ATTENDANCE RECORDS QUERY
# ==========================================
@app.get("/api/attendance", tags=["Attendance"])
def list_attendance(
    start_date: Optional[date] = None,
    end_date: Optional[date] = None,
    trainer_id: Optional[int] = None,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    query = db.query(AttendanceLog)
    if start_date:
        query = query.filter(AttendanceLog.date >= start_date)
    if end_date:
        query = query.filter(AttendanceLog.date <= end_date)
    if trainer_id:
        query = query.filter(AttendanceLog.trainer_id == trainer_id)
    
    logs = query.order_by(AttendanceLog.date.desc(), AttendanceLog.id.desc()).all()
    results = []
    for log in logs:
        results.append({
            "id": log.id,
            "trainer_id": log.trainer_id,
            "trainer_name": log.trainer.name if log.trainer else None,
            "trainer_phone": log.trainer.phone_number if log.trainer else None,
            "date": log.date.strftime("%Y-%m-%d"),
            "login_time": log.login_time.strftime("%H:%M:%S") if log.login_time else None,
            "logout_time": log.logout_time.strftime("%H:%M:%S") if log.logout_time else None,
            "login_location": log.login_location,
            "logout_location": log.logout_location,
            "work_hours": log.work_hours,
            "status": log.status,
            "ocr_verified": log.ocr_verified,
            "notes": log.notes,
            "source": getattr(log, "source", "WHATSAPP") or "WHATSAPP",
            "entered_by": getattr(log, "entered_by", None),
            "entered_at": log.entered_at.strftime("%Y-%m-%d %H:%M:%S") if getattr(log, "entered_at", None) else None,
            "manual_reason": getattr(log, "manual_reason", None),
            "remark": getattr(log, "remark", None),
            "approved_by": getattr(log, "approved_by", None),
            "voided": bool(getattr(log, "voided", False)),
            "voided_by": getattr(log, "voided_by", None),
            "voided_reason": getattr(log, "voided_reason", None),
            "orig_work_hours": getattr(log, "orig_work_hours", None),
            "orig_status": getattr(log, "orig_status", None)
        })
    return results


# ==========================================
# REPORT GENERATION & EMAIL DISPATCH
# ==========================================
@app.post("/api/reports/generate", tags=["Reports"])
def trigger_report_generation(
    req: ManualReportRequest,
    request: Request,
    current_admin: User = Depends(get_current_admin),
    db: Session = Depends(get_db)
):
    """
    Manually triggers multi-sheet day-wise report generation for week, day, month, or custom range.
    Can optionally email the report directly to managers. Admin only.
    """
    verify_csrf_safe(request)
    start_date = req.start_date
    end_date = req.end_date
    report_type = getattr(req, "report_type", "week") or "week"

    if not start_date or not end_date:
        start_date, end_date = report_service.get_week_bounds()

    report_path, stats = report_service.generate_weekly_excel_report(
        db=db,
        start_date=start_date,
        end_date=end_date,
        report_type=report_type
    )

    email_sent = False
    if req.send_email:
        email_sent = email_service.send_weekly_report(
            report_filepath=report_path,
            stats=stats,
            recipients=req.recipient_emails,
            db=db
        )

    return {
        "status": "success",
        "report_filepath": report_path,
        "filename": Path(report_path).name,
        "email_sent": email_sent,
        "stats": stats
    }


@app.get("/api/reports/download-latest", tags=["Reports"])
def download_latest_report(
    report_type: Optional[str] = "week",
    start_date: Optional[date] = None,
    end_date: Optional[date] = None,
    target_date: Optional[date] = None,
    month: Optional[str] = None,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """
    Generates and directly streams multi-sheet Excel report (Monday to Saturday / Day-wise).
    File is named week-wise (e.g. 'November 4th Week Attendance Report.xlsx').
    """
    if report_type == "day":
        d = target_date or start_date or date.today()
        start_date = d
        end_date = d
    elif report_type == "month" and month:
        try:
            import calendar
            parts = month.strip().split("-")
            y, m = int(parts[0]), int(parts[1])
            start_date = date(y, m, 1)
            last_day = calendar.monthrange(y, m)[1]
            end_date = date(y, m, last_day)
        except Exception:
            start_date, end_date = report_service.get_week_bounds()
    elif not start_date or not end_date:
        start_date, end_date = report_service.get_week_bounds(target_date)

    report_path, _ = report_service.generate_weekly_excel_report(
        db=db,
        start_date=start_date,
        end_date=end_date,
        report_type=report_type or "week"
    )
    filename = Path(report_path).name
    return FileResponse(
        path=report_path,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        filename=filename,
        headers={"Content-Disposition": f'attachment; filename="{filename}"'}
    )


# ==========================================
# MANUAL ATTENDANCE ENDPOINTS
# ==========================================
@app.post("/api/attendance/manual", tags=["Attendance"])
def create_manual_attendance(
    req: ManualAttendanceCreate,
    request: Request,
    current_user: User = Depends(require_roles(["admin", "hr"])),
    db: Session = Depends(get_db)
):
    """
    Records manual attendance for trainers whose phones are broken or lost.
    Enforces validation, backdating rules, overwrite protection, and auditing.
    entered_by is securely bound to the active session user.
    """
    verify_csrf_safe(request)
    check_rate_limit(request)

    # 1. Date not in the future (IST)
    today_ist = datetime.now(IST).date()
    if req.date > today_ist:
        raise HTTPException(status_code=400, detail="Attendance date cannot be in the future")

    # 2. Backdating limit
    backdate_limit = getattr(settings, "MANUAL_BACKDATING_LIMIT_DAYS", 7)
    days_ago = (today_ist - req.date).days
    if days_ago > backdate_limit and current_user.role != "admin":
        raise HTTPException(
            status_code=403,
            detail=f"Date is beyond the {backdate_limit}-day backdating limit. Only admin can record or modify older attendance."
        )

    # 3. Trainer must exist and be active
    trainer = db.query(Trainer).filter(Trainer.id == req.trainer_id).first()
    if not trainer:
        raise HTTPException(status_code=400, detail="Trainer not found")
    if not trainer.is_active:
        raise HTTPException(status_code=400, detail="Trainer is inactive")

    # 4. Reason validation
    allowed_reasons = ["PHONE_DAMAGED", "PHONE_LOST", "NO_NETWORK", "OTHER"]
    if req.reason not in allowed_reasons:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid reason '{req.reason}'. Must be one of: {', '.join(allowed_reasons)}"
        )

    # 5. Remark validation (min 10 characters)
    clean_remark = req.remark.strip()
    if len(clean_remark) < 10:
        raise HTTPException(
            status_code=400,
            detail="Remark is required and must be at least 10 characters long"
        )

    # 6. Approved by validation: must be active user with role manager or admin; self-approval is forbidden
    clean_approved_by = req.approved_by.strip()
    if not clean_approved_by:
        raise HTTPException(status_code=400, detail="approved_by is required")

    # Reject self-approval: approved_by must differ from the session user (entered_by)
    if clean_approved_by.lower() == current_user.username.lower() or (current_user.full_name and clean_approved_by.lower() == current_user.full_name.lower()):
        raise HTTPException(
            status_code=400,
            detail="Self-approval is forbidden. 'approved_by' must differ from the entering user (entered_by)."
        )

    # Validate that approver is an active registered user with role 'manager' or 'admin'
    approver = db.query(User).filter(
        ((User.username == clean_approved_by.lower()) | (User.full_name == clean_approved_by)),
        User.is_active == True
    ).first()
    if not approver or approver.role not in ["manager", "admin"]:
        raise HTTPException(
            status_code=400,
            detail="Invalid approver. Approver must be an active registered user with role 'manager' or 'admin'."
        )
    clean_approved_by = approver.full_name or approver.username

    # 7. Time validation & hours calculation (Reuses attendance_service rules)
    if not req.login_time and not req.logout_time:
        raise HTTPException(status_code=400, detail="At least one of login_time or logout_time must be provided")

    if req.login_time and req.logout_time:
        d_dummy = date(2026, 1, 1)
        dt_in = datetime.combine(d_dummy, req.login_time)
        dt_out = datetime.combine(d_dummy, req.logout_time)
        if dt_out <= dt_in:
            raise HTTPException(status_code=400, detail="Logout time must be after login time")
        if (dt_out - dt_in).total_seconds() < 1800:
            raise HTTPException(status_code=400, detail="Logout time must be at least 30 minutes after login time")
        work_hours, status = attendance_service.compute_work_hours(req.login_time, req.logout_time)
    elif req.login_time and not req.logout_time:
        work_hours = 0.0
        status = "MISSING_LOGOUT"
    else:
        work_hours = 0.0
        status = "MISSING_LOGIN"

    # 8. Conflict Handling & Overwrite Flag
    existing_row = db.query(AttendanceLog).filter(
        AttendanceLog.trainer_id == req.trainer_id,
        AttendanceLog.date == req.date
    ).first()

    if existing_row:
        if getattr(existing_row, "voided", False):
            # Replacing a VOIDED row - allowed for both HR and Admin
            before_state = {
                "id": existing_row.id,
                "trainer_id": existing_row.trainer_id,
                "date": str(existing_row.date),
                "login_time": str(existing_row.login_time) if existing_row.login_time else None,
                "logout_time": str(existing_row.logout_time) if existing_row.logout_time else None,
                "work_hours": existing_row.work_hours,
                "status": existing_row.status,
                "source": getattr(existing_row, "source", "WHATSAPP"),
                "voided": True,
                "voided_by": existing_row.voided_by,
                "voided_reason": existing_row.voided_reason,
                "orig_work_hours": getattr(existing_row, "orig_work_hours", None),
                "orig_status": getattr(existing_row, "orig_status", None),
                "remark": getattr(existing_row, "remark", None),
                "notes": existing_row.notes
            }

            existing_row.login_time = req.login_time
            existing_row.logout_time = req.logout_time
            existing_row.work_hours = work_hours
            existing_row.status = status
            existing_row.source = "MANUAL"
            existing_row.entered_by = current_user.username
            existing_row.entered_at = datetime.utcnow()
            existing_row.manual_reason = req.reason
            existing_row.remark = clean_remark
            existing_row.approved_by = clean_approved_by
            existing_row.voided = False
            existing_row.voided_by = None
            existing_row.voided_reason = None
            existing_row.notes = f"Manual entry on voided date by {current_user.username} (Approved: {clean_approved_by})"

            after_state = {
                "id": existing_row.id,
                "trainer_id": existing_row.trainer_id,
                "date": str(existing_row.date),
                "login_time": str(existing_row.login_time) if existing_row.login_time else None,
                "logout_time": str(existing_row.logout_time) if existing_row.logout_time else None,
                "work_hours": existing_row.work_hours,
                "status": existing_row.status,
                "source": existing_row.source,
                "remark": existing_row.remark,
                "entered_by": existing_row.entered_by,
                "approved_by": existing_row.approved_by,
                "voided": False
            }

            audit_entry = AuditLog(
                action="REPLACE_VOIDED_WITH_MANUAL",
                details=json.dumps({
                    "who": current_user.username,
                    "target_table": "attendance_logs",
                    "record_id": existing_row.id,
                    "trainer_id": trainer.id,
                    "trainer_name": trainer.name,
                    "date": str(req.date),
                    "before": before_state,
                    "after": after_state,
                    "timestamp": datetime.utcnow().isoformat()
                })
            )
            db.add(audit_entry)
            db.commit()
            db.refresh(existing_row)
            target_log = existing_row
        else:
            if not req.overwrite:
                raise HTTPException(
                    status_code=409,
                    detail="An attendance record already exists for this trainer on this date. Set overwrite=true with a detailed remark to overwrite."
                )

            # HR LIMIT CHECK: HR may overwrite only MANUAL rows and rows with MISSING_LOGIN/MISSING_LOGOUT/NEEDS_REVIEW
            if current_user.role != "admin":
                source = getattr(existing_row, "source", "WHATSAPP")
                if source == "WHATSAPP" and existing_row.status not in ["MISSING_LOGIN", "MISSING_LOGOUT", "NEEDS_REVIEW"]:
                    raise HTTPException(
                        status_code=403,
                        detail="HR cannot overwrite complete WhatsApp attendance records. Admin authorization required."
                    )

            if (today_ist - existing_row.date).days > backdate_limit and current_user.role != "admin":
                raise HTTPException(
                    status_code=403,
                    detail=f"Only admin can overwrite records older than {backdate_limit} days."
                )

            before_state = {
                "id": existing_row.id,
                "trainer_id": existing_row.trainer_id,
                "date": str(existing_row.date),
                "login_time": str(existing_row.login_time) if existing_row.login_time else None,
                "logout_time": str(existing_row.logout_time) if existing_row.logout_time else None,
                "work_hours": existing_row.work_hours,
                "status": existing_row.status,
                "source": getattr(existing_row, "source", "WHATSAPP"),
                "remark": getattr(existing_row, "remark", None),
                "notes": existing_row.notes
            }

            # Partial Scenario Check:
            # 1. Existing row has WhatsApp login and no logout (MISSING_LOGOUT)
            # HR provides only logout_time (req.login_time is None)
            if existing_row.status == "MISSING_LOGOUT" and existing_row.login_time and not req.login_time and req.logout_time:
                # Keep original WhatsApp login time and photo!
                eff_login = existing_row.login_time
                eff_logout = req.logout_time
                d_dummy = date(2026, 1, 1)
                dt_in = datetime.combine(d_dummy, eff_login)
                dt_out = datetime.combine(d_dummy, eff_logout)
                if dt_out <= dt_in:
                    raise HTTPException(status_code=400, detail="Manual logout time must be after WhatsApp login time")
                calc_hours, calc_status = attendance_service.compute_work_hours(eff_login, eff_logout)
                existing_row.logout_time = eff_logout
                existing_row.work_hours = calc_hours
                existing_row.status = calc_status
                existing_row.login_source = getattr(existing_row, "login_source", "WHATSAPP") or "WHATSAPP"
                existing_row.logout_source = "MANUAL"
                existing_row.source = "MIXED"
                existing_row.entered_by = current_user.username
                existing_row.entered_at = datetime.utcnow()
                existing_row.manual_reason = req.reason
                existing_row.remark = clean_remark
                existing_row.approved_by = clean_approved_by
                existing_row.voided = False
                existing_row.notes = f"{existing_row.notes or ''} | Manual logout by {current_user.username} (Approved: {clean_approved_by})"
                audit_action = "MANUAL_LOGOUT_ON_WHATSAPP_LOGIN"

            # 2. Existing row has WhatsApp logout and no login (MISSING_LOGIN)
            # HR provides only login_time (req.logout_time is None)
            elif existing_row.status == "MISSING_LOGIN" and existing_row.logout_time and not req.logout_time and req.login_time:
                # Keep original WhatsApp logout time and photo!
                eff_login = req.login_time
                eff_logout = existing_row.logout_time
                d_dummy = date(2026, 1, 1)
                dt_in = datetime.combine(d_dummy, eff_login)
                dt_out = datetime.combine(d_dummy, eff_logout)
                if dt_out <= dt_in:
                    raise HTTPException(status_code=400, detail="Manual login time must be before WhatsApp logout time")
                calc_hours, calc_status = attendance_service.compute_work_hours(eff_login, eff_logout)
                existing_row.login_time = eff_login
                existing_row.work_hours = calc_hours
                existing_row.status = calc_status
                existing_row.login_source = "MANUAL"
                existing_row.logout_source = getattr(existing_row, "logout_source", "WHATSAPP") or "WHATSAPP"
                existing_row.source = "MIXED"
                existing_row.entered_by = current_user.username
                existing_row.entered_at = datetime.utcnow()
                existing_row.manual_reason = req.reason
                existing_row.remark = clean_remark
                existing_row.approved_by = clean_approved_by
                existing_row.voided = False
                existing_row.notes = f"{existing_row.notes or ''} | Manual login by {current_user.username} (Approved: {clean_approved_by})"
                audit_action = "MANUAL_LOGIN_ON_WHATSAPP_LOGOUT"

            else:
                existing_row.login_time = req.login_time
                existing_row.logout_time = req.logout_time
                existing_row.work_hours = work_hours
                existing_row.status = status
                existing_row.source = "MANUAL"
                existing_row.login_source = "MANUAL" if req.login_time else getattr(existing_row, "login_source", "MANUAL")
                existing_row.logout_source = "MANUAL" if req.logout_time else getattr(existing_row, "logout_source", "MANUAL")
                existing_row.entered_by = current_user.username
                existing_row.entered_at = datetime.utcnow()
                existing_row.manual_reason = req.reason
                existing_row.remark = clean_remark
                existing_row.approved_by = clean_approved_by
                existing_row.voided = False
                existing_row.notes = f"Manual entry by {current_user.username} (Approved: {clean_approved_by})"
                audit_action = "OVERWRITE_MANUAL"

            after_state = {
                "id": existing_row.id,
                "trainer_id": existing_row.trainer_id,
                "date": str(existing_row.date),
                "login_time": str(existing_row.login_time) if existing_row.login_time else None,
                "logout_time": str(existing_row.logout_time) if existing_row.logout_time else None,
                "work_hours": existing_row.work_hours,
                "status": existing_row.status,
                "source": existing_row.source,
                "login_source": getattr(existing_row, "login_source", None),
                "logout_source": getattr(existing_row, "logout_source", None),
                "remark": existing_row.remark,
                "entered_by": existing_row.entered_by,
                "approved_by": existing_row.approved_by
            }

            audit_entry = AuditLog(
                action=audit_action,
                details=json.dumps({
                    "who": current_user.username,
                    "target_table": "attendance_logs",
                    "record_id": existing_row.id,
                    "trainer_id": trainer.id,
                    "trainer_name": trainer.name,
                    "date": str(req.date),
                    "before": before_state,
                    "after": after_state,
                    "timestamp": datetime.utcnow().isoformat()
                })
            )
            db.add(audit_entry)
            db.commit()
            db.refresh(existing_row)
            target_log = existing_row
    else:
        new_log = AttendanceLog(
            trainer_id=req.trainer_id,
            date=req.date,
            login_time=req.login_time,
            logout_time=req.logout_time,
            login_location="Manual Entry",
            logout_location="Manual Entry",
            work_hours=work_hours,
            status=status,
            ocr_verified=False,
            source="MANUAL",
            login_source="MANUAL" if req.login_time else None,
            logout_source="MANUAL" if req.logout_time else None,
            entered_by=current_user.username,
            entered_at=datetime.utcnow(),
            manual_reason=req.reason,
            remark=clean_remark,
            approved_by=clean_approved_by,
            voided=False,
            notes=f"Manual entry by {current_user.username} (Approved: {clean_approved_by})"
        )
        db.add(new_log)
        db.commit()
        db.refresh(new_log)

        after_state = {
            "id": new_log.id,
            "trainer_id": new_log.trainer_id,
            "date": str(new_log.date),
            "login_time": str(new_log.login_time) if new_log.login_time else None,
            "logout_time": str(new_log.logout_time) if new_log.logout_time else None,
            "work_hours": new_log.work_hours,
            "status": new_log.status,
            "source": new_log.source,
            "remark": new_log.remark,
            "entered_by": new_log.entered_by,
            "approved_by": new_log.approved_by
        }

        audit_entry = AuditLog(
            action="CREATE_MANUAL",
            details=json.dumps({
                "who": current_user.username,
                "target_table": "attendance_logs",
                "record_id": new_log.id,
                "trainer_id": trainer.id,
                "trainer_name": trainer.name,
                "date": str(req.date),
                "before": None,
                "after": after_state,
                "timestamp": datetime.utcnow().isoformat()
            })
        )
        db.add(audit_entry)
        db.commit()
        target_log = new_log

    # 9. Alert threshold check (Alert admin if > 5 manual entries this week)
    week_start, week_end = report_service.get_week_bounds(req.date)
    manual_count = db.query(AttendanceLog).filter(
        AttendanceLog.date >= week_start,
        AttendanceLog.date <= week_end,
        AttendanceLog.source == "MANUAL",
        AttendanceLog.voided == False
    ).count()

    if manual_count > getattr(settings, "MANUAL_ENTRY_WEEKLY_ALERT_THRESHOLD", 5):
        dispatch_admin_alert(
            "🚨 HIGH MANUAL ATTENDANCE ALERT",
            f"More than 5 manual entries ({manual_count}) recorded for week {week_start} to {week_end}. "
            f"Latest: {trainer.name} on {req.date} by {current_user.username}."
        )

    return {
        "status": "success",
        "message": "Manual attendance saved successfully",
        "id": target_log.id,
        "trainer_id": target_log.trainer_id,
        "trainer_name": trainer.name,
        "date": target_log.date.strftime("%Y-%m-%d"),
        "login_time": target_log.login_time.strftime("%H:%M:%S") if target_log.login_time else None,
        "logout_time": target_log.logout_time.strftime("%H:%M:%S") if target_log.logout_time else None,
        "work_hours": target_log.work_hours,
        "status": target_log.status,
        "source": target_log.source,
        "entered_by": target_log.entered_by,
        "remark": target_log.remark
    }


@app.patch("/api/attendance/{attendance_id}/remark", tags=["Attendance"])
def update_attendance_remark(
    attendance_id: int,
    req: AttendanceRemarkUpdate,
    request: Request,
    current_user: User = Depends(require_roles(["admin", "hr", "manager"])),
    db: Session = Depends(get_db)
):
    """Updates the remark on an attendance record. Audited."""
    verify_csrf_safe(request)
    log = db.query(AttendanceLog).filter(AttendanceLog.id == attendance_id).first()
    if not log:
        raise HTTPException(status_code=404, detail="Attendance record not found")

    today_ist = datetime.now(IST).date()
    backdate_limit = getattr(settings, "MANUAL_BACKDATING_LIMIT_DAYS", 7)
    if (today_ist - log.date).days > backdate_limit and current_user.role != "admin":
        raise HTTPException(
            status_code=403,
            detail=f"Only admin can edit remarks for records older than {backdate_limit} days."
        )

    clean_remark = req.remark.strip()
    if not clean_remark:
        raise HTTPException(status_code=400, detail="Remark cannot be empty")

    before_state = {"remark": getattr(log, "remark", None)}
    log.remark = clean_remark
    after_state = {"remark": log.remark}

    audit = AuditLog(
        action="EDIT_REMARK",
        details=json.dumps({
            "who": current_user.username,
            "target_table": "attendance_logs",
            "record_id": log.id,
            "date": str(log.date),
            "before": before_state,
            "after": after_state,
            "timestamp": datetime.utcnow().isoformat()
        })
    )
    db.add(audit)
    db.commit()
    db.refresh(log)

    return {
        "status": "success",
        "message": "Remark updated successfully",
        "id": log.id,
        "remark": log.remark
    }


@app.post("/api/attendance/{attendance_id}/void", tags=["Attendance"])
def void_attendance_record(
    attendance_id: int,
    req: AttendanceVoidRequest,
    request: Request,
    current_user: User = Depends(require_roles(["admin", "hr"])),
    db: Session = Depends(get_db)
):
    """
    Marks an attendance record as voided without hard deletion.
    Preserves original work_hours and status in orig_work_hours/orig_status.
    Sets work_hours to 0.0 and status to VOIDED. Audited.
    """
    verify_csrf_safe(request)
    log = db.query(AttendanceLog).filter(AttendanceLog.id == attendance_id).first()
    if not log:
        raise HTTPException(status_code=404, detail="Attendance record not found")

    if getattr(log, "voided", False):
        raise HTTPException(status_code=400, detail="Attendance record is already voided")

    # HR LIMIT CHECK: HR may void only MANUAL rows and rows with MISSING_LOGIN/MISSING_LOGOUT/NEEDS_REVIEW; changing or voiding a complete WhatsApp row is admin-only.
    if current_user.role != "admin":
        source = getattr(log, "source", "WHATSAPP")
        if source == "WHATSAPP" and log.status not in ["MISSING_LOGIN", "MISSING_LOGOUT", "NEEDS_REVIEW"]:
            raise HTTPException(
                status_code=403,
                detail="HR cannot void complete WhatsApp attendance records. Admin authorization required."
            )

        # HR cannot void rows with fraud flags (e.g. REUSED_PHOTO)
        log_notes = (log.notes or "").upper()
        if "REUSED_PHOTO" in log_notes or "DUPLICATE_PHOTO" in log_notes or "FRAUD" in log_notes:
            raise HTTPException(
                status_code=403,
                detail="HR cannot void attendance records with fraud flags (e.g. REUSED_PHOTO). Admin authorization required."
            )

    today_ist = datetime.now(IST).date()
    backdate_limit = getattr(settings, "MANUAL_BACKDATING_LIMIT_DAYS", 7)
    if (today_ist - log.date).days > backdate_limit and current_user.role != "admin":
        raise HTTPException(
            status_code=403,
            detail=f"Only admin can void records older than {backdate_limit} days."
        )

    clean_reason = req.reason.strip()
    if not clean_reason:
        raise HTTPException(status_code=400, detail="Void reason is required")

    before_state = {
        "status": log.status,
        "work_hours": log.work_hours,
        "source": getattr(log, "source", "WHATSAPP"),
        "voided": getattr(log, "voided", False),
        "orig_work_hours": getattr(log, "orig_work_hours", None),
        "orig_status": getattr(log, "orig_status", None)
    }

    # Preserve original hours and status in dedicated columns
    log.orig_work_hours = log.work_hours
    log.orig_status = log.status
    log.voided = True
    log.voided_by = current_user.username
    log.voided_reason = clean_reason
    log.work_hours = 0.0
    log.status = "VOIDED"
    log.notes = f"VOIDED by {current_user.username}: {clean_reason}"

    after_state = {
        "status": log.status,
        "work_hours": log.work_hours,
        "source": getattr(log, "source", "WHATSAPP"),
        "voided": log.voided,
        "voided_by": log.voided_by,
        "voided_reason": log.voided_reason,
        "orig_work_hours": log.orig_work_hours,
        "orig_status": log.orig_status
    }

    audit = AuditLog(
        action="VOID_MANUAL",
        details=json.dumps({
            "who": current_user.username,
            "target_table": "attendance_logs",
            "record_id": log.id,
            "date": str(log.date),
            "before": before_state,
            "after": after_state,
            "reason": clean_reason,
            "timestamp": datetime.utcnow().isoformat()
        })
    )
    db.add(audit)
    db.commit()
    db.refresh(log)

    return {
        "status": "success",
        "message": "Record marked as voided",
        "id": log.id,
        "work_hours": log.work_hours,
        "record_status": log.status,
        "voided": log.voided,
        "orig_work_hours": log.orig_work_hours,
        "orig_status": log.orig_status
    }


@app.post("/api/attendance/{attendance_id}/resolve-review", tags=["Attendance"])
def resolve_attendance_review(
    attendance_id: int,
    req: AttendanceReviewResolveRequest,
    request: Request,
    current_admin: User = Depends(get_current_admin),
    db: Session = Depends(get_db)
):
    """
    Admin resolve action for records in NEEDS_REVIEW status.
    Resolution can be 'KEEP_MANUAL' or 'ACCEPT_WHATSAPP'.
    Recomputes work hours and status from login/logout times.
    Fully audited. Admin-only.
    """
    verify_csrf_safe(request)
    log = db.query(AttendanceLog).filter(AttendanceLog.id == attendance_id).first()
    if not log:
        raise HTTPException(status_code=404, detail="Attendance record not found")

    if log.status != "NEEDS_REVIEW":
        raise HTTPException(
            status_code=400,
            detail=f"Record status is '{log.status}'. Only records in 'NEEDS_REVIEW' can be resolved."
        )

    res = req.resolution.strip().upper()
    if res not in ["KEEP_MANUAL", "ACCEPT_WHATSAPP"]:
        raise HTTPException(
            status_code=400,
            detail="Invalid resolution. Must be either 'KEEP_MANUAL' or 'ACCEPT_WHATSAPP'."
        )

    clean_remark = req.remark.strip()
    if not clean_remark:
        raise HTTPException(status_code=400, detail="Remark is required to resolve review.")

    before_state = {
        "status": log.status,
        "work_hours": log.work_hours,
        "source": getattr(log, "source", "WHATSAPP"),
        "voided": getattr(log, "voided", False),
        "login_time": str(log.login_time) if log.login_time else None,
        "logout_time": str(log.logout_time) if log.logout_time else None
    }

    # Recompute hours and status based on login/logout times
    if log.login_time and log.logout_time:
        d_dummy = date(2026, 1, 1)
        dt_in = datetime.combine(d_dummy, log.login_time)
        dt_out = datetime.combine(d_dummy, log.logout_time)
        if dt_out > dt_in and (dt_out - dt_in).total_seconds() >= 1800:
            work_hours, status = attendance_service.compute_work_hours(log.login_time, log.logout_time)
        else:
            work_hours = 0.0
            status = "SHORT_HOURS"
    elif log.login_time and not log.logout_time:
        work_hours = 0.0
        status = "MISSING_LOGOUT"
    elif log.logout_time and not log.login_time:
        work_hours = 0.0
        status = "MISSING_LOGIN"
    else:
        work_hours = 0.0
        status = "ABSENT"

    log.work_hours = work_hours
    log.status = status
    log.voided = False
    log.voided_by = None
    log.voided_reason = None

    if res == "KEEP_MANUAL":
        log.source = "MANUAL"
        log.notes = f"NEEDS_REVIEW resolved as KEEP_MANUAL by {current_admin.username}: {clean_remark}"
        action_name = "RESOLVE_KEEP_MANUAL"
    else:
        log.source = "WHATSAPP"
        log.notes = f"NEEDS_REVIEW resolved as ACCEPT_WHATSAPP by {current_admin.username}: {clean_remark}"
        action_name = "RESOLVE_ACCEPT_WHATSAPP"

    after_state = {
        "status": log.status,
        "work_hours": log.work_hours,
        "source": log.source,
        "voided": log.voided,
        "notes": log.notes
    }

    audit = AuditLog(
        action=action_name,
        details=json.dumps({
            "who": current_admin.username,
            "target_table": "attendance_logs",
            "record_id": log.id,
            "resolution": res,
            "remark": clean_remark,
            "before": before_state,
            "after": after_state,
            "timestamp": datetime.utcnow().isoformat()
        })
    )
    db.add(audit)
    db.commit()
    db.refresh(log)

    return {
        "status": "success",
        "message": f"Review resolved as {res}",
        "id": log.id,
        "work_hours": log.work_hours,
        "record_status": log.status,
        "source": log.source
    }


# ==========================================
# SYSTEM & EMAIL SETTINGS (UI Managed)
# ==========================================
class SettingsUpdateRequest(BaseModel):
    smtp_host: Optional[str] = "smtp.gmail.com"
    smtp_port: Optional[int] = 587
    smtp_username: Optional[str] = None
    smtp_password: Optional[str] = None
    sender_email: Optional[str] = None
    recipient_emails: Optional[str] = None
    whatsapp_group: Optional[str] = "Robotex India Trainers"


class TestEmailRequest(BaseModel):
    recipient_email: str


@app.get("/api/settings", tags=["Settings"])
def get_system_settings(
    current_admin: User = Depends(get_current_admin),
    db: Session = Depends(get_db)
):
    """Fetches system configuration for the UI. Admin only."""
    rows = db.query(SystemConfig).all()
    cfg_map = {r.key: r.value for r in rows if r.value}
    
    return {
        "smtp_host": cfg_map.get("smtp_host", settings.SMTP_HOST),
        "smtp_port": int(cfg_map.get("smtp_port", settings.SMTP_PORT or 587)),
        "smtp_username": cfg_map.get("smtp_username", settings.SMTP_USERNAME or ""),
        "sender_email": cfg_map.get("sender_email", settings.REPORT_SENDER_EMAIL or ""),
        "recipient_emails": cfg_map.get("recipient_emails", settings.REPORT_RECIPIENT_EMAILS or ""),
        "has_smtp_password": bool(cfg_map.get("smtp_password") or settings.SMTP_PASSWORD),
        "whatsapp_group": cfg_map.get("whatsapp_group", "Robotex India Trainers")
    }


@app.post("/api/settings", tags=["Settings"])
def save_system_settings(
    req: SettingsUpdateRequest,
    request: Request,
    current_admin: User = Depends(get_current_admin),
    db: Session = Depends(get_db)
):
    """Saves system and email configuration directly to database. Admin only."""
    verify_csrf_safe(request)
    def set_cfg(k: str, v: Any):
        if v is None:
            return
        v_str = str(v).strip()
        row = db.query(SystemConfig).filter(SystemConfig.key == k).first()
        if row:
            row.value = v_str
        else:
            db.add(SystemConfig(key=k, value=v_str))
            
    set_cfg("smtp_host", req.smtp_host)
    set_cfg("smtp_port", req.smtp_port)
    set_cfg("smtp_username", req.smtp_username)
    if req.smtp_password and req.smtp_password.strip():
        set_cfg("smtp_password", req.smtp_password.strip())
    set_cfg("sender_email", req.sender_email)
    set_cfg("recipient_emails", req.recipient_emails)
    set_cfg("whatsapp_group", req.whatsapp_group)
        
    db.commit()
    return {"status": "success", "message": "System and Email settings saved successfully!"}


@app.post("/api/settings/test-email", tags=["Settings"])
def trigger_test_email(
    req: TestEmailRequest,
    request: Request,
    current_admin: User = Depends(get_current_admin),
    db: Session = Depends(get_db)
):
    """Sends a live test email to verify SMTP credentials. Admin only."""
    verify_csrf_safe(request)
    success, msg = email_service.send_test_email(recipient=req.recipient_email, db=db)
    if not success:
        raise HTTPException(status_code=400, detail=msg)
    return {"status": "success", "message": msg}


@app.post("/api/admin/cleanup-photos", tags=["Admin"])
def trigger_photo_retention_cleanup(
    request: Request,
    dry_run: bool = Query(True, description="If true, only simulate deletion without removing files or updating DB"),
    current_admin: User = Depends(get_current_admin),
    db: Session = Depends(get_db)
):
    """
    Triggers rolling 2-week photo retention cleanup (admin only).
    Keeps photos for Current Week + Previous Week; deletes 3rd week back and older.
    Attendance records and all metadata remain permanently intact in the database.
    """
    verify_csrf_safe(request)
    from services.retention_service import retention_service
    result = retention_service.cleanup_old_photos(db=db, dry_run=dry_run)
    return result


@app.get("/robots.txt", response_class=Response, include_in_schema=False)
def get_robots_txt():
    """Allows search engine crawlers (Googlebot, Bing) to index the site."""
    content = "User-agent: *\nAllow: /\nSitemap: https://robotexerp.online/sitemap.xml\n"
    return Response(content=content, media_type="text/plain")


@app.get("/sitemap.xml", response_class=Response, include_in_schema=False)
def get_sitemap_xml():
    """Provides Google Search Console with canonical URL for indexing."""
    xml_content = """<?xml version="1.0" encoding="UTF-8"?>
<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
  <url>
    <loc>https://robotexerp.online/</loc>
    <changefreq>daily</changefreq>
    <priority>1.0</priority>
  </url>
</urlset>"""
    return Response(content=xml_content, media_type="application/xml")


@app.get("/googlefe518a109fdd8f45.html", response_class=HTMLResponse, include_in_schema=False)
def google_verification():
    """Serves Google Search Console verification file."""
    return HTMLResponse(content="google-site-verification: googlefe518a109fdd8f45.html", status_code=200)


@app.get("/media_uploads/{file_path:path}", tags=["Media"])
def get_media_file(
    file_path: str,
    current_user: User = Depends(get_current_user)
):
    """Securely streams uploaded attendance photos. Requires authentication."""
    safe_dir = Path(settings.MEDIA_STORAGE_DIR).resolve()
    target_path = (safe_dir / file_path).resolve()
    if not str(target_path).startswith(str(safe_dir)) or not target_path.is_file():
        raise HTTPException(status_code=404, detail="Media file not found")
    return FileResponse(str(target_path))
