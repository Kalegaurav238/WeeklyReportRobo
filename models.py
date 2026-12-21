from datetime import datetime, date
from sqlalchemy import (
    Column, Integer, String, Float, Boolean, Date, Time, DateTime, 
    ForeignKey, Text, Index
)
from sqlalchemy.orm import relationship
from database import Base


class Trainer(Base):
    __tablename__ = "trainers"

    id = Column(Integer, primary_key=True, index=True, autoincrement=True)
    name = Column(String(100), nullable=False)
    phone_number = Column(String(20), unique=True, index=True, nullable=False)
    default_location = Column(String(100), nullable=True)
    role = Column(String(100), default="Trainer", nullable=True)
    is_active = Column(Boolean, default=True)
    created_at = Column(DateTime, default=datetime.utcnow)

    # Relationship
    attendance_records = relationship("AttendanceLog", back_populates="trainer", cascade="all, delete-orphan")

    def __repr__(self):
        return f"<Trainer(id={self.id}, name='{self.name}', phone='{self.phone_number}')>"


class AttendanceLog(Base):
    __tablename__ = "attendance_logs"

    id = Column(Integer, primary_key=True, index=True, autoincrement=True)
    trainer_id = Column(Integer, ForeignKey("trainers.id"), nullable=False, index=True)
    date = Column(Date, nullable=False, index=True)
    
    # Timestamps
    login_time = Column(Time, nullable=True)
    logout_time = Column(Time, nullable=True)
    
    # Geolocation / Addresses extracted from Timestamp Camera or metadata
    login_location = Column(String(255), nullable=True)
    logout_location = Column(String(255), nullable=True)
    
    # Photo media paths or URLs
    login_image_url = Column(String(500), nullable=True)
    logout_image_url = Column(String(500), nullable=True)
    photo_deleted = Column(Boolean, default=False, nullable=True)
    
    # Computed metrics
    work_hours = Column(Float, default=0.0)  # Decimal hours e.g., 7.50
    status = Column(String(50), default="PRESENT")  # PRESENT, MISSING_LOGOUT, MISSING_LOGIN, HALF_DAY, IRREGULAR
    ocr_verified = Column(Boolean, default=False)
    notes = Column(Text, nullable=True)

    # Manual Attendance & Auditing fields
    source = Column(String(20), default="WHATSAPP", nullable=False)  # 'WHATSAPP', 'MANUAL', or 'MIXED'
    login_source = Column(String(20), default="WHATSAPP", nullable=True)  # 'WHATSAPP' or 'MANUAL'
    logout_source = Column(String(20), default="WHATSAPP", nullable=True)  # 'WHATSAPP' or 'MANUAL'
    entered_by = Column(String(100), nullable=True)
    entered_at = Column(DateTime, nullable=True)
    manual_reason = Column(String(50), nullable=True)  # PHONE_DAMAGED, PHONE_LOST, NO_NETWORK, OTHER
    remark = Column(Text, nullable=True)
    approved_by = Column(String(100), nullable=True)
    voided = Column(Boolean, default=False)
    voided_by = Column(String(100), nullable=True)
    voided_reason = Column(Text, nullable=True)
    orig_work_hours = Column(Float, nullable=True)
    orig_status = Column(String(50), nullable=True)

    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    # Relationships
    trainer = relationship("Trainer", back_populates="attendance_records")

    __table_args__ = (
        Index("idx_trainer_date", "trainer_id", "date"),
    )

    def __repr__(self):
        return f"<AttendanceLog(trainer_id={self.trainer_id}, date={self.date}, status='{self.status}', hours={self.work_hours}, source='{self.source}')>"


class RawWebhookMessage(Base):
    __tablename__ = "raw_webhook_messages"

    id = Column(Integer, primary_key=True, index=True, autoincrement=True)
    message_id = Column(String(100), unique=True, index=True, nullable=True)
    sender_phone = Column(String(20), index=True, nullable=False)
    group_id = Column(String(100), index=True, nullable=True)
    caption = Column(Text, nullable=True)
    event_type = Column(String(20), nullable=True)  # LOGIN, LOGOUT, UNKNOWN
    media_path = Column(String(500), nullable=True)
    extracted_data = Column(Text, nullable=True)  # JSON serialized
    received_at = Column(DateTime, default=datetime.utcnow)
    processed = Column(Boolean, default=False)

    def __repr__(self):
        return f"<RawWebhookMessage(id={self.id}, sender='{self.sender_phone}', event='{self.event_type}')>"


class SystemConfig(Base):
    __tablename__ = "system_configs"

    id = Column(Integer, primary_key=True, autoincrement=True)
    key = Column(String(100), unique=True, index=True, nullable=False)
    value = Column(Text, nullable=True)
    description = Column(String(255), nullable=True)

    def __repr__(self):
        return f"<SystemConfig(key='{self.key}', value='{self.value}')>"


class User(Base):
    __tablename__ = "users"

    id = Column(Integer, primary_key=True, autoincrement=True)
    username = Column(String(50), unique=True, index=True, nullable=False)
    password_hash = Column(String(255), nullable=False)
    full_name = Column(String(100), nullable=True)
    role = Column(String(20), nullable=False, default="hr")  # "admin" or "hr"
    is_active = Column(Boolean, default=True)
    failed_login_attempts = Column(Integer, default=0)
    locked_until = Column(DateTime, nullable=True)
    must_change_password = Column(Boolean, default=True)
    created_at = Column(DateTime, default=datetime.utcnow)

    def __repr__(self):
        return f"<User(id={self.id}, username='{self.username}', role='{self.role}')>"


class AuditLog(Base):
    __tablename__ = "audit_logs"

    id = Column(Integer, primary_key=True, autoincrement=True)
    action = Column(String(50), nullable=False)
    details = Column(Text, nullable=True)
    timestamp = Column(DateTime, default=datetime.utcnow)

    def __repr__(self):
        return f"<AuditLog(id={self.id}, action='{self.action}', timestamp='{self.timestamp}')>"
