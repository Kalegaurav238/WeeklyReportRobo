import os
from pathlib import Path
from typing import List, Optional
from pydantic_settings import BaseSettings, SettingsConfigDict


from enum import Enum


class AttendanceStatus(str, Enum):
    PRESENT = "PRESENT"                      # Work hours >= 7.5 hours
    HALF_DAY = "HALF_DAY"                    # 4.0 <= Work hours < 7.5 hours
    SHORT_HOURS = "SHORT_HOURS"              # 0.0 < Work hours < 4.0 hours
    PENDING_DECISION = "PENDING_DECISION"    # Shifts under managerial review (e.g. short shifts)
    MISSING_LOGOUT = "MISSING_LOGOUT"        # Valid login, no logout recorded before day boundary
    MISSING_LOGIN = "MISSING_LOGIN"          # Logout recorded without prior login
    IRREGULAR = "IRREGULAR"                  # Corrupt / identical login & logout time / <= 0 hours
    NEEDS_REVIEW = "NEEDS_REVIEW"            # Watermark date mismatch / reused photo / delivery anomaly


# Canonical Attendance Thresholds (Asia/Kolkata)
HOURS_FULL_DAY_MIN: float = 7.5
HOURS_HALF_DAY_MIN: float = 4.0
DELIVERY_DELAY_FLAG_MINUTES: float = 15.0


class Settings(BaseSettings):
    # App Settings
    APP_ENV: str = "development"
    APP_PORT: int = 8000
    SESSION_SECRET: Optional[str] = None


    # Database
    DATABASE_URL: str = "sqlite:///./attendance.db"

    # WhatsApp Integration
    WHATSAPP_GROUP_ID: str = ""
    WHATSAPP_VERIFY_TOKEN: str = "my_attendance_webhook_token_2026"
    WHATSAPP_PROVIDER: str = "green_api"  # 'green_api', 'cloud_api', 'generic'
    
    # Provider-specific tokens
    GREEN_API_INSTANCE_ID: Optional[str] = None
    GREEN_API_TOKEN: Optional[str] = None
    WHATSAPP_CLOUD_API_TOKEN: Optional[str] = None
    WHATSAPP_CLOUD_PHONE_NUMBER_ID: Optional[str] = None
    TRAINERS_SHEET_URL: str = ""

    # Media Storage
    MEDIA_STORAGE_DIR: str = "./media_uploads"

    # Vision & OCR Extraction
    VISION_PROVIDER: str = "gemini"  # 'gemini', 'openai', 'tesseract', 'mock'
    GEMINI_API_KEY: Optional[str] = None
    OPENAI_API_KEY: Optional[str] = None

    # Attendance decision controls
    ATTENDANCE_PAIRING_MODE: str = "standard"
    MANUAL_BACKDATING_LIMIT_DAYS: int = 7
    MANUAL_ENTRY_WEEKLY_ALERT_THRESHOLD: int = 5
    STUB_ALL_SENDS: bool = False

    # Monitor alert routing
    MONITOR_ALERT_EMAILS: Optional[str] = None
    MONITOR_ALERT_WHATSAPP_PHONE: Optional[str] = None
    SESSION_ALERT_EMAIL: str = ""

    # SMTP / Email Notification
    SMTP_HOST: str = "smtp.gmail.com"
    SMTP_PORT: int = 587
    SMTP_USE_TLS: bool = True
    SMTP_USERNAME: Optional[str] = None
    SMTP_PASSWORD: Optional[str] = None
    REPORT_SENDER_EMAIL: str = "attendance-bot@company.com"
    REPORT_RECIPIENT_EMAILS: str = "manager@company.com"
    REPORT_EMAIL_SUBJECT: str = "Weekly Field Trainers Attendance & Work Hours Report"

    # Scheduler Settings
    REPORT_SCHEDULE_DAY_OF_WEEK: str = "sat"
    REPORT_SCHEDULE_HOUR: int = 20
    REPORT_SCHEDULE_MINUTE: int = 30
    TIMEZONE: str = "Asia/Kolkata"

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore"
    )

    @property
    def recipient_list(self) -> List[str]:
        if not self.REPORT_RECIPIENT_EMAILS:
            return []
        return [email.strip() for email in self.REPORT_RECIPIENT_EMAILS.split(",") if email.strip()]

    @property
    def monitor_alert_email_list(self) -> List[str]:
        raw_value = self.MONITOR_ALERT_EMAILS or self.REPORT_RECIPIENT_EMAILS
        if not raw_value:
            return []
        return [email.strip() for email in raw_value.split(",") if email.strip()]

    @property
    def clean_monitor_whatsapp_recipient(self) -> Optional[str]:
        if not self.MONITOR_ALERT_WHATSAPP_PHONE:
            return None
        raw = self.MONITOR_ALERT_WHATSAPP_PHONE.strip().replace("+", "").replace(" ", "").replace("-", "")
        if "@g.us" in raw:
            raise ValueError(
                "SECURITY VIOLATION: Operational alerts must NEVER be sent to a WhatsApp group (@g.us). "
                "Only personal accounts (@c.us) are permitted."
            )
        if raw.endswith("@c.us"):
            return raw
        return f"{raw}@c.us"

    def validate_session_secret(self) -> str:
        """
        Validates HMAC session secret loaded from .env (SESSION_SECRET).
        Must be at least 32 bytes (256-bit cryptographically secure random).
        App refuses to start without it.
        """
        secret = self.SESSION_SECRET
        if not secret or len(secret.encode("utf-8")) < 32:
            raise RuntimeError(
                "CRITICAL SECURITY CONFIGURATION ERROR: SESSION_SECRET must be set in .env "
                "with at least 32 bytes (256-bit random string). The server refuses to start with an insecure or missing session secret."
            )
        return secret

    def ensure_directories(self) -> None:
        """Create media directory if it doesn't exist."""
        Path(self.MEDIA_STORAGE_DIR).mkdir(parents=True, exist_ok=True)
        reports_dir = Path("./reports")
        reports_dir.mkdir(parents=True, exist_ok=True)


settings = Settings()
settings.ensure_directories()
