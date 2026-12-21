import logging
from datetime import datetime, date, time, timedelta
from typing import Optional, Tuple
from sqlalchemy.orm import Session

from models import Trainer, AttendanceLog, RawWebhookMessage
from schemas import OCRExtractionResult, NormalizedWhatsAppMessage
from config import AttendanceStatus, HOURS_FULL_DAY_MIN, HOURS_HALF_DAY_MIN, DELIVERY_DELAY_FLAG_MINUTES, settings

logger = logging.getLogger(__name__)



class AttendanceService:
    @staticmethod
    def get_or_create_trainer(db: Session, phone_number: str, sender_name: Optional[str] = None) -> Trainer:
        """
        Finds existing trainer by normalized phone number or auto-creates with phone number
        as fallback name so no attendance photo is ever dropped.
        """
        trainer = db.query(Trainer).filter(Trainer.phone_number == phone_number).first()
        if not trainer:
            # If sender_name is not provided or looks like a placeholder, use phone number as name
            clean_name = sender_name.strip() if sender_name and sender_name.strip() else f"+{phone_number}"
            trainer = Trainer(
                name=clean_name,
                phone_number=phone_number,
                default_location="Field",
                role="New Trainer",
                is_active=True
            )
            db.add(trainer)
            db.commit()
            db.refresh(trainer)
            logger.info(f"Auto-registered new trainer: {trainer.name} ({trainer.phone_number})")
        elif sender_name and (trainer.name == trainer.phone_number or trainer.name.startswith("+") or not trainer.name):
            # Only set sender_name if trainer has no official name yet
            if getattr(trainer, "role", "") != "Official Trainer":
                trainer.name = sender_name.strip()
                db.commit()
                db.refresh(trainer)
        return trainer


    @staticmethod
    def compute_work_hours(login_t: time, logout_t: time) -> Tuple[float, str]:
        """
        Computes elapsed hours between login and logout times.
        Returns (decimal_hours, status).
        """
        if not login_t or not logout_t:
            return 0.0, "INCOMPLETE"

        # Construct dummy date to compute timedelta
        dummy_date = date(2026, 1, 1)
        dt_login = datetime.combine(dummy_date, login_t)
        dt_logout = datetime.combine(dummy_date, logout_t)

        # Handle crossing midnight if needed
        if dt_logout < dt_login:
            dt_logout += timedelta(days=1)

        diff = dt_logout - dt_login
        hours = round(diff.total_seconds() / 3600.0, 2)

        # Status classification
        if hours >= HOURS_FULL_DAY_MIN:
            status = AttendanceStatus.PRESENT.value
        elif hours >= HOURS_HALF_DAY_MIN:
            status = AttendanceStatus.HALF_DAY.value
        elif hours > 0:
            status = AttendanceStatus.SHORT_HOURS.value
        else:
            status = AttendanceStatus.IRREGULAR.value

        return hours, status


    @staticmethod
    def infer_event_type_from_caption(caption: Optional[str]) -> Optional[str]:
        """
        Infers whether an attendance submission is a LOGIN or LOGOUT from the user caption.
        Includes extensive keyword dictionary supporting English, Hindi, Marathi, Hinglish, and typos.
        """
        if not caption:
            return None
        text = caption.lower().strip()
        import re

        # Logout / Departure patterns
        logout_keywords = [
            # English
            r"\blogout\b", r"\blog\s*out\b", r"\blogged\s*out\b", r"\bleaving\b", r"\bleave\b",
            r"\bleft\b", r"\bdeparture\b", r"\bexit\b", r"\bschool\s*over\b", r"\bclass\s*over\b",
            r"\bshift\s*end\b", r"\bbye\b", r"\bpack\s*up\b", r"\bclosed\b",
            # Hindi / Marathi (Latin script & Devanagari)
            r"\bnikal\w*\b", r"\bnikle\b", r"\bsuttli\b", r"\bsutti\b", r"\bchutti\b", r"\bchhutti\b",
            r"\bjaat\s*aahe\b", r"\bghari\b", r"\bghar\b", r"\bsampla\b", r"\bsampala\b",
            r"निघाले", r"निघाली", r"सुट्टी", r"सुटली", r"लॉगआउट", r"लॉग\s*आउट", r"शाळा\s*संपली",
            # Common typos
            r"\blogut\b", r"\bloout\b", r"\blagout\b", r"\blout\b", r"\bleavin\b", r"\bleving\b"
        ]

        # Login / Arrival patterns
        login_keywords = [
            # English
            r"\blogin\b", r"\blog\s*in\b", r"\blogged\s*in\b", r"\bentry\b", r"\breached\b",
            r"\breach\b", r"\barrived\b", r"\barrival\b", r"\bpresent\b", r"\bmorning\b",
            r"\bstart\b", r"\bstarted\b", r"\bat\s*school\b", r"\bin\s*school\b",
            # Hindi / Marathi (Latin script & Devanagari)
            r"\baagaye\b", r"\baagaya\b", r"\baagayi\b", r"\bpahuch\w*\b", r"\bpahoch\w*\b",
            r"\baalo\b", r"\baale\b", r"\bshala\s*suru\b", r"\bsuru\b", r"\bshuru\b",
            r"पोहोचले", r"आलो", r"आले", r"लॉगिन", r"लॉग\s*इन", r"सुरू", r"हजर",
            # Common typos
            r"\blogi\b", r"\bligin\b", r"\blgin\b", r"\blognin\b", r"\breachd\b"
        ]

        for pat in logout_keywords:
            if re.search(pat, text):
                return "LOGOUT"

        for pat in login_keywords:
            if re.search(pat, text):
                return "LOGIN"

        return None

    @staticmethod
    def _legacy_event_type(existing_log: Optional[AttendanceLog], ocr_event_type: Optional[str]) -> str:
        event_type = (ocr_event_type or "UNKNOWN").upper()
        if event_type == "UNKNOWN":
            if existing_log and existing_log.login_time and not existing_log.logout_time:
                return "LOGOUT"
            if not existing_log or not existing_log.login_time:
                return "LOGIN"
            return "LOGOUT"
        return event_type

    def _experimental_event_type(
        self,
        existing_log: Optional[AttendanceLog],
        ocr_event_type: Optional[str],
        caption: Optional[str]
    ) -> str:
        event_type = (ocr_event_type or "UNKNOWN").upper()
        caption_hint = self.infer_event_type_from_caption(caption)
        if caption_hint and (event_type == "UNKNOWN" or (event_type == "LOGIN" and caption_hint == "LOGOUT")):
            event_type = caption_hint
        return self._legacy_event_type(existing_log, event_type)

    def resolve_event_type(
        self,
        existing_log: Optional[AttendanceLog],
        ocr_event_type: Optional[str],
        message: NormalizedWhatsAppMessage
    ) -> str:
        """
        Keeps legacy chronology-based pairing live by default while allowing the
        caption-based pairing logic to run in shadow mode for audit comparison.
        """
        legacy = self._legacy_event_type(existing_log, ocr_event_type)
        experimental = self._experimental_event_type(existing_log, ocr_event_type, message.caption)
        mode = (settings.ATTENDANCE_PAIRING_MODE or "shadow").lower()

        if mode == "experimental":
            return experimental
        if mode == "legacy":
            return legacy

        if experimental != legacy:
            logger.info(
                "Shadow pairing divergence for %s on %s: legacy=%s experimental=%s caption=%r ocr=%s",
                message.sender_phone,
                message.timestamp.date(),
                legacy,
                experimental,
                message.caption,
                ocr_event_type,
            )
        return legacy

    def process_attendance_event(
        self,
        db: Session,
        trainer: Trainer,
        ocr_result: OCRExtractionResult,
        media_path: Optional[str],
        message: NormalizedWhatsAppMessage
    ) -> AttendanceLog:
        """
        Core reconciliation engine:
        - Pairs login and logout events for the date.
        - Resolves ambiguous captions using chronology and multilingual caption hints.
        - Computes working hours.
        """
        # Parse target date with validation against WhatsApp message timestamp
        target_date: date
        msg_date = message.timestamp.date()
        if ocr_result.date_str:
            try:
                parsed_date = datetime.strptime(ocr_result.date_str, "%Y-%m-%d").date()
                if abs((parsed_date - msg_date).days) <= 1:
                    target_date = parsed_date
                else:
                    logger.warning(f"OCR date {parsed_date} deviates from WhatsApp message date {msg_date}. Defaulting to message date.")
                    target_date = msg_date
            except ValueError:
                target_date = msg_date
        else:
            target_date = msg_date

        # Parse event time
        event_time: time
        if ocr_result.time_str:
            try:
                event_time = datetime.strptime(ocr_result.time_str, "%H:%M:%S").time()
            except ValueError:
                event_time = message.timestamp.time()
        else:
            event_time = message.timestamp.time()

        # Query existing log for this trainer and date
        log = db.query(AttendanceLog).filter(
            AttendanceLog.trainer_id == trainer.id,
            AttendanceLog.date == target_date
        ).first()

        event_type = self.resolve_event_type(log, ocr_result.event_type, message)

        if not log:
            # First event of the day
            if event_type == "LOGIN":
                log = AttendanceLog(
                    trainer_id=trainer.id,
                    date=target_date,
                    login_time=event_time,
                    login_location=ocr_result.location_text,  # Dynamic from image watermark
                    login_image_url=media_path,
                    status="MISSING_LOGOUT",
                    ocr_verified=ocr_result.ocr_verified,
                    notes="Login recorded. Pending logout.",
                    source="WHATSAPP"
                )
            else:
                # Started day with a logout (Missing login)
                log = AttendanceLog(
                    trainer_id=trainer.id,
                    date=target_date,
                    logout_time=event_time,
                    logout_location=ocr_result.location_text,  # Dynamic from image watermark
                    logout_image_url=media_path,
                    status="MISSING_LOGIN",
                    ocr_verified=ocr_result.ocr_verified,
                    notes="Logout recorded without prior login.",
                    source="WHATSAPP"
                )
            db.add(log)
        else:
            # Check for conflict: If existing record is VOIDED, flag NEEDS_REVIEW without silent un-voiding
            if getattr(log, "voided", False):
                logger.warning(
                    f"WhatsApp {event_type} photo arrived for Trainer {trainer.name} on {target_date} "
                    f"which is marked as VOIDED (by {log.voided_by}). Setting status to NEEDS_REVIEW without silent un-voiding."
                )
                log.status = AttendanceStatus.NEEDS_REVIEW.value
                conflict_note = f"WhatsApp {event_type} photo received ({event_time.strftime('%H:%M:%S')}) on VOIDED day. Flagged NEEDS_REVIEW."
                if log.notes:
                    log.notes = f"{log.notes} | {conflict_note}"
                else:
                    log.notes = conflict_note

                try:
                    import json
                    from models import AuditLog
                    audit = AuditLog(
                        action="WHATSAPP_ON_VOIDED_FLAGGED",
                        details=json.dumps({
                            "who": "whatsapp_webhook",
                            "target_table": "attendance_logs",
                            "record_id": log.id,
                            "trainer_id": trainer.id,
                            "trainer_name": trainer.name,
                            "date": str(target_date),
                            "event_type": event_type,
                            "event_time": str(event_time),
                            "voided_by": log.voided_by,
                            "voided_reason": log.voided_reason,
                            "reason": "WhatsApp photo arrived on VOIDED day"
                        })
                    )
                    db.add(audit)
                except Exception as audit_err:
                    logger.warning(f"Could not record WHATSAPP_ON_VOIDED_FLAGGED in audit_logs: {audit_err}")

                db.commit()
                db.refresh(log)
                return log

            # Reverse Partial Scenario:
            # 1. Existing row has manual login (MISSING_LOGOUT) and WhatsApp photo is LOGOUT
            if getattr(log, "source", "WHATSAPP") in ["MANUAL", "MIXED"] and log.login_time and not log.logout_time and event_type == "LOGOUT" and not getattr(log, "voided", False):
                logger.info(
                    f"WhatsApp LOGOUT photo arrived for Trainer {trainer.name} on {target_date} "
                    f"completing manual login ({log.login_time}). Recomputing hours."
                )
                before_state = {
                    "id": log.id,
                    "status": log.status,
                    "work_hours": log.work_hours,
                    "login_time": str(log.login_time),
                    "logout_time": None,
                    "source": log.source,
                    "login_source": getattr(log, "login_source", "MANUAL"),
                    "logout_source": getattr(log, "logout_source", None)
                }
                log.logout_time = event_time
                log.logout_location = ocr_result.location_text
                log.logout_image_url = media_path
                log.login_source = getattr(log, "login_source", None) if getattr(log, "login_source", None) in ["MANUAL", "WHATSAPP"] else ("MANUAL" if log.source == "MANUAL" else "WHATSAPP")
                log.logout_source = "WHATSAPP"
                log.source = "MIXED"
                calc_hours, calc_status = self.compute_work_hours(log.login_time, log.logout_time)
                log.work_hours = calc_hours
                log.status = calc_status
                comp_note = f"WhatsApp logout received ({event_time.strftime('%H:%M:%S')}) completing manual login."
                log.notes = f"{log.notes} | {comp_note}" if log.notes else comp_note

                try:
                    import json
                    from models import AuditLog
                    audit = AuditLog(
                        action="WHATSAPP_LOGOUT_ON_MANUAL_LOGIN",
                        details=json.dumps({
                            "who": "whatsapp_webhook",
                            "target_table": "attendance_logs",
                            "record_id": log.id,
                            "trainer_id": trainer.id,
                            "date": str(target_date),
                            "before": before_state,
                            "after": {
                                "id": log.id,
                                "status": log.status,
                                "work_hours": log.work_hours,
                                "login_time": str(log.login_time),
                                "logout_time": str(log.logout_time),
                                "source": log.source,
                                "login_source": log.login_source,
                                "logout_source": log.logout_source
                            },
                            "timestamp": datetime.utcnow().isoformat()
                        })
                    )
                    db.add(audit)
                except Exception as audit_err:
                    logger.warning(f"Could not record WHATSAPP_LOGOUT_ON_MANUAL_LOGIN in audit_logs: {audit_err}")

                db.commit()
                db.refresh(log)
                return log

            # 2. Existing row has manual logout (MISSING_LOGIN) and WhatsApp photo is LOGIN
            if getattr(log, "source", "WHATSAPP") in ["MANUAL", "MIXED"] and log.logout_time and not log.login_time and event_type == "LOGIN" and not getattr(log, "voided", False):
                logger.info(
                    f"WhatsApp LOGIN photo arrived for Trainer {trainer.name} on {target_date} "
                    f"completing manual logout ({log.logout_time}). Recomputing hours."
                )
                before_state = {
                    "id": log.id,
                    "status": log.status,
                    "work_hours": log.work_hours,
                    "login_time": None,
                    "logout_time": str(log.logout_time),
                    "source": log.source,
                    "login_source": getattr(log, "login_source", None),
                    "logout_source": getattr(log, "logout_source", "MANUAL")
                }
                log.login_time = event_time
                log.login_location = ocr_result.location_text
                log.login_image_url = media_path
                log.login_source = "WHATSAPP"
                log.logout_source = getattr(log, "logout_source", None) if getattr(log, "logout_source", None) in ["MANUAL", "WHATSAPP"] else ("MANUAL" if log.source == "MANUAL" else "WHATSAPP")
                log.source = "MIXED"
                calc_hours, calc_status = self.compute_work_hours(log.login_time, log.logout_time)
                log.work_hours = calc_hours
                log.status = calc_status
                comp_note = f"WhatsApp login received ({event_time.strftime('%H:%M:%S')}) completing manual logout."
                log.notes = f"{log.notes} | {comp_note}" if log.notes else comp_note

                try:
                    import json
                    from models import AuditLog
                    audit = AuditLog(
                        action="WHATSAPP_LOGIN_ON_MANUAL_LOGOUT",
                        details=json.dumps({
                            "who": "whatsapp_webhook",
                            "target_table": "attendance_logs",
                            "record_id": log.id,
                            "trainer_id": trainer.id,
                            "date": str(target_date),
                            "before": before_state,
                            "after": {
                                "id": log.id,
                                "status": log.status,
                                "work_hours": log.work_hours,
                                "login_time": str(log.login_time),
                                "logout_time": str(log.logout_time),
                                "source": log.source,
                                "login_source": log.login_source,
                                "logout_source": log.logout_source
                            },
                            "timestamp": datetime.utcnow().isoformat()
                        })
                    )
                    db.add(audit)
                except Exception as audit_err:
                    logger.warning(f"Could not record WHATSAPP_LOGIN_ON_MANUAL_LOGOUT in audit_logs: {audit_err}")

                db.commit()
                db.refresh(log)
                return log

            # Check for conflict: If existing record is MANUAL and not voided, NEVER overwrite silently!
            if getattr(log, "source", "WHATSAPP") in ["MANUAL", "MIXED"] and not getattr(log, "voided", False):
                logger.warning(
                    f"WhatsApp {event_type} photo arrived for Trainer {trainer.name} on {target_date} "
                    f"which already has MANUAL/MIXED attendance by {log.entered_by}. Preserving manual row and setting NEEDS_REVIEW."
                )
                log.status = AttendanceStatus.NEEDS_REVIEW.value
                conflict_note = f"WhatsApp {event_type} photo received ({event_time.strftime('%H:%M:%S')}) after manual entry by {log.entered_by}. Flagged NEEDS_REVIEW."
                if log.notes:
                    log.notes = f"{log.notes} | {conflict_note}"
                else:
                    log.notes = conflict_note

                # Write to audit_logs
                try:
                    import json
                    from models import AuditLog
                    audit = AuditLog(
                        action="WHATSAPP_MANUAL_CONFLICT",
                        details=json.dumps({
                            "who": "whatsapp_webhook",
                            "target_table": "attendance_logs",
                            "record_id": log.id,
                            "trainer_id": trainer.id,
                            "trainer_name": trainer.name,
                            "date": str(target_date),
                            "event_type": event_type,
                            "event_time": str(event_time),
                            "manual_entered_by": log.entered_by,
                            "manual_remark": log.remark,
                            "reason": "WhatsApp photo arrived for date with existing MANUAL attendance"
                        })
                    )
                    db.add(audit)
                except Exception as audit_err:
                    logger.warning(f"Could not record conflict in audit_logs: {audit_err}")

                db.commit()
                db.refresh(log)
                return log

            # Record already exists for this date - reconcile
            notes_append = []

            if event_type == "LOGIN":
                if log.login_time:
                    # Duplicate login: Keep earliest login time
                    if event_time < log.login_time:
                        log.login_time = event_time
                        log.login_location = ocr_result.location_text or log.login_location
                        log.login_image_url = media_path or log.login_image_url
                        notes_append.append("Updated to earlier login time.")
                    else:
                        notes_append.append(f"Ignored duplicate later login at {event_time}.")
                else:
                    log.login_time = event_time
                    log.login_location = ocr_result.location_text or log.login_location
                    log.login_image_url = media_path or log.login_image_url

            elif event_type == "LOGOUT":
                if log.logout_time:
                    # Duplicate logout: Keep latest logout time
                    if event_time > log.logout_time:
                        log.logout_time = event_time
                        log.logout_location = ocr_result.location_text or log.logout_location
                        log.logout_image_url = media_path or log.logout_image_url
                        notes_append.append("Updated to later logout time.")
                    else:
                        notes_append.append(f"Ignored earlier logout at {event_time}.")
                else:
                    log.logout_time = event_time
                    log.logout_location = ocr_result.location_text or log.logout_location
                    log.logout_image_url = media_path or log.logout_image_url

            # Re-calculate hours if both login and logout exist
            if log.login_time and log.logout_time:
                hours, status = self.compute_work_hours(log.login_time, log.logout_time)
                log.work_hours = hours
                log.status = status
                # Clear pending logout or missing login note once shift is complete
                if log.notes and ("pending logout" in log.notes.lower() or "without prior login" in log.notes.lower()):
                    log.notes = "Shift complete" if not notes_append else "; ".join(notes_append)
                elif not log.notes:
                    log.notes = "Shift complete"
            elif log.login_time and not log.logout_time:
                log.status = "MISSING_LOGOUT"
                if not log.notes:
                    log.notes = "Login recorded. Pending logout."
            elif not log.login_time and log.logout_time:
                log.status = "MISSING_LOGIN"
                if not log.notes:
                    log.notes = "Logout recorded without prior login."

            # Combine OCR verification flags
            log.ocr_verified = log.ocr_verified or ocr_result.ocr_verified

            if notes_append:
                current_notes = log.notes or ""
                if current_notes and current_notes != "Shift complete":
                    log.notes = f"{current_notes} | {'; '.join(notes_append)}".strip(" | ")
                else:
                    log.notes = "; ".join(notes_append)

        db.commit()
        db.refresh(log)
        logger.info(f"Processed attendance for Trainer {trainer.name} on {target_date}: Status={log.status}, Hours={log.work_hours}")
        return log


attendance_service = AttendanceService()
