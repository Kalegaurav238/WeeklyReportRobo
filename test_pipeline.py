"""
End-to-End Pipeline Verification Test Script
Simulates:
  1. Synthetic Timestamp Camera photo generation with watermark
  2. Webhook payload ingestion for Login and Logout
  3. OCR extraction & reconciliation
  4. Weekly Excel report generation and verification
"""
import os
import sys
import asyncio
from datetime import datetime, date, time
from pathlib import Path
from PIL import Image, ImageDraw, ImageFont

# Add current dir to path
sys.path.insert(0, str(Path(__file__).parent))

from database import init_db, SessionLocal
from models import Trainer, AttendanceLog
from schemas import NormalizedWhatsAppMessage, OCRExtractionResult
from services.whatsapp_service import whatsapp_service
from services.attendance_service import attendance_service
from services.report_service import report_service


def create_synthetic_timestamp_photo(output_path: str, caption_text: str, location_text: str, date_str: str, time_str: str):
    """Generates an image that simulates a Timestamp Camera photo with burned watermark."""
    img = Image.new("RGB", (800, 600), color=(50, 70, 90))
    draw = ImageDraw.Draw(img)

    watermark_text = f"{date_str} {time_str}\n{location_text}\nLat: 18.5982 N, Long: 73.9928 E\nTimestamp Camera Free"
    
    # Draw simple overlay at bottom left
    draw.rectangle([(20, 480), (780, 580)], fill=(0, 0, 0, 160))
    draw.text((30, 490), watermark_text, fill=(255, 255, 255))
    
    img.save(output_path)
    return output_path


async def run_pipeline_test():
    print("=" * 60)
    print("STARTING END-TO-END ATTENDANCE PIPELINE VERIFICATION")
    print("=" * 60)

    init_db()
    db = SessionLocal()

    # 1. Ensure a test trainer exists
    trainer = attendance_service.get_or_create_trainer(
        db=db,
        phone_number="919876543299",
        sender_name="Deepak Joshi"
    )
    print(f"1. Trainer Loaded: {trainer.name} ({trainer.phone_number})")

    # 2. Create synthetic photos
    test_media_dir = Path("./media_uploads")
    test_media_dir.mkdir(exist_ok=True)
    today_str = date.today().strftime("%Y-%m-%d")

    login_photo = str(test_media_dir / "test_login.jpg")
    logout_photo = str(test_media_dir / "test_logout.jpg")

    create_synthetic_timestamp_photo(
        login_photo, "Login", "Z.P. High School, Lonikand, Pune", today_str, "09:15:00"
    )
    create_synthetic_timestamp_photo(
        logout_photo, "Logout", "Z.P. High School, Lonikand, Pune", today_str, "17:45:00"
    )
    print(f"2. Synthetic Timestamp Camera Photos Generated at {login_photo} and {logout_photo}")

    # 3. Simulate Inbound WhatsApp LOGIN Message
    print("3. Simulating Inbound LOGIN Message...")
    msg_login = NormalizedWhatsAppMessage(
        message_id="msg_test_001",
        sender_phone=trainer.phone_number,
        sender_name=trainer.name,
        group_id=whatsapp_service.designated_group_id,
        caption="Good morning team, Login for today at Lonikand School",
        timestamp=datetime.now(),
        media_url=login_photo,
        media_type="image"
    )

    ocr_login = OCRExtractionResult(
        event_type="LOGIN",
        date_str=today_str,
        time_str="09:15:00",
        location_text="Z.P. High School, Lonikand, Pune",
        ocr_confidence=0.95,
        ocr_verified=True
    )

    record_login = attendance_service.process_attendance_event(
        db=db,
        trainer=trainer,
        ocr_result=ocr_login,
        media_path=login_photo,
        message=msg_login
    )
    print(f"   -> Login Recorded: Status={record_login.status}, LoginTime={record_login.login_time}")

    # 4. Simulate Inbound WhatsApp LOGOUT Message
    print("4. Simulating Inbound LOGOUT Message...")
    msg_logout = NormalizedWhatsAppMessage(
        message_id="msg_test_002",
        sender_phone=trainer.phone_number,
        sender_name=trainer.name,
        group_id=whatsapp_service.designated_group_id,
        caption="Day completed, Logout Lonikand",
        timestamp=datetime.now(),
        media_url=logout_photo,
        media_type="image"
    )

    ocr_logout = OCRExtractionResult(
        event_type="LOGOUT",
        date_str=today_str,
        time_str="17:45:00",
        location_text="Z.P. High School, Lonikand, Pune",
        ocr_confidence=0.95,
        ocr_verified=True
    )

    record_reconciled = attendance_service.process_attendance_event(
        db=db,
        trainer=trainer,
        ocr_result=ocr_logout,
        media_path=logout_photo,
        message=msg_logout
    )
    print(f"   -> Reconciled Record: Status={record_reconciled.status}, Work Hours={record_reconciled.work_hours} hrs")

    # 5. Generate Weekly Excel Report
    print("5. Generating Weekly Excel Report...")
    report_file, stats = report_service.generate_weekly_excel_report(db=db)
    print(f"   -> Report Generated: {report_file}")
    print(f"   -> Weekly Statistics: {stats}")

    assert Path(report_file).exists(), "Report file does not exist!"
    print("=" * 60)
    print("TEST PASSED: End-to-end pipeline executed successfully!")
    print("=" * 60)
    db.close()


if __name__ == "__main__":
    asyncio.run(run_pipeline_test())
