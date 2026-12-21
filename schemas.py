from datetime import date, time, datetime
from typing import Optional, List, Dict, Any
from pydantic import BaseModel, Field


# ==========================================
# Trainer Schemas
# ==========================================
class TrainerBase(BaseModel):
    name: str
    phone_number: str
    default_location: Optional[str] = None
    role: Optional[str] = "Trainer"
    is_active: bool = True


class TrainerCreate(TrainerBase):
    pass


class TrainerUpdate(BaseModel):
    name: Optional[str] = None
    phone_number: Optional[str] = None
    role: Optional[str] = None
    is_active: Optional[bool] = None


class TrainerResponse(TrainerBase):
    id: int
    created_at: Optional[datetime] = None

    class Config:
        from_attributes = True


# ==========================================
# Attendance Schemas
# ==========================================
class AttendanceRecordResponse(BaseModel):
    id: int
    trainer_id: int
    trainer_name: Optional[str] = None
    date: date
    login_time: Optional[time] = None
    logout_time: Optional[time] = None
    login_location: Optional[str] = None
    logout_location: Optional[str] = None
    login_image_url: Optional[str] = None
    logout_image_url: Optional[str] = None
    photo_deleted: Optional[bool] = False
    work_hours: float
    status: str
    ocr_verified: bool
    notes: Optional[str] = None
    source: Optional[str] = "WHATSAPP"
    entered_by: Optional[str] = None
    entered_at: Optional[datetime] = None
    manual_reason: Optional[str] = None
    remark: Optional[str] = None
    approved_by: Optional[str] = None
    voided: Optional[bool] = False
    voided_by: Optional[str] = None
    voided_reason: Optional[str] = None
    orig_work_hours: Optional[float] = None
    orig_status: Optional[str] = None

    class Config:
        from_attributes = True


class ManualAttendanceCreate(BaseModel):
    trainer_id: int
    date: date
    login_time: Optional[time] = None
    logout_time: Optional[time] = None
    reason: str = Field(..., description="PHONE_DAMAGED | PHONE_LOST | NO_NETWORK | OTHER")
    remark: str = Field(..., min_length=10, description="Detailed explanation (min 10 characters)")
    approved_by: str = Field(..., min_length=1, description="Approver name")
    overwrite: bool = False


class AttendanceRemarkUpdate(BaseModel):
    remark: str = Field(..., min_length=1)


class AttendanceVoidRequest(BaseModel):
    reason: str = Field(..., min_length=1)


class AttendanceReviewResolveRequest(BaseModel):
    resolution: str = Field(..., description="KEEP_MANUAL | ACCEPT_WHATSAPP")
    remark: str = Field(..., min_length=1, description="Reason for resolution")


class UserLoginRequest(BaseModel):
    username: str
    password: str


class UserResponse(BaseModel):
    id: int
    username: str
    full_name: Optional[str] = None
    role: str
    is_active: bool
    must_change_password: bool = True

    class Config:
        from_attributes = True


class ChangePasswordRequest(BaseModel):
    old_password: str
    new_password: str = Field(..., min_length=10, description="New password (minimum 10 characters)")


class UserStatusUpdateRequest(BaseModel):
    is_active: bool


class UserRoleUpdateRequest(BaseModel):
    role: str = Field(..., description="Role: 'admin', 'hr', 'manager', or 'viewer'")


class UserResetPasswordRequest(BaseModel):
    new_password: str = Field(..., min_length=10, description="New temporary password (minimum 10 characters)")


class ApproverResponse(BaseModel):
    id: int
    username: str
    full_name: Optional[str] = None
    role: str

    class Config:
        from_attributes = True


# ==========================================
# OCR Extraction Result
# ==========================================
class OCRExtractionResult(BaseModel):
    event_type: str = Field(description="LOGIN, LOGOUT, or UNKNOWN")
    date_str: Optional[str] = Field(default=None, description="YYYY-MM-DD or DD/MM/YYYY")
    time_str: Optional[str] = Field(default=None, description="HH:MM:SS (24-hr or 12-hr with AM/PM)")
    location_text: Optional[str] = Field(default=None, description="Address or locality stamped on the image")
    latitude: Optional[float] = None
    longitude: Optional[float] = None
    ocr_confidence: float = Field(default=0.0, description="Confidence score from 0.0 to 1.0")
    ocr_verified: bool = False
    raw_text: Optional[str] = None


# ==========================================
# Normalized Inbound WhatsApp Message
# ==========================================
class NormalizedWhatsAppMessage(BaseModel):
    message_id: str
    sender_phone: str
    sender_name: Optional[str] = None
    group_id: Optional[str] = None
    chat_name: Optional[str] = None
    caption: str = ""
    timestamp: datetime
    media_url: Optional[str] = None
    media_type: Optional[str] = None  # 'image', 'document', etc.
    raw_payload: Optional[Dict[str, Any]] = None


# ==========================================
# Report Trigger Schemas
# ==========================================
class ManualReportRequest(BaseModel):
    start_date: Optional[date] = None
    end_date: Optional[date] = None
    report_type: Optional[str] = "week"
    send_email: bool = True
    recipient_emails: Optional[List[str]] = None
