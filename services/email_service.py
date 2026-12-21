import smtplib
import logging
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.mime.base import MIMEBase
from email import encoders
from pathlib import Path
from typing import List, Optional, Any

from config import settings

logger = logging.getLogger(__name__)


class EmailService:
    @staticmethod
    def build_html_body(stats: dict) -> str:
        """
        Creates an executive HTML summary email with clean corporate styling.
        """
        start = stats.get("start_date", "")
        end = stats.get("end_date", "")
        total_trainers = stats.get("active_trainers", stats.get("total_trainers", 0))
        total_hours = stats.get("total_hours", 0.0)
        complete_shifts = stats.get("complete_shifts", 0)
        missing_logouts = stats.get("missing_logouts", 0)
        manual_entries = stats.get("manual_entries", 0)

        is_daily = stats.get("report_type") == "day" or start == end
        is_corrected = stats.get("is_corrected", False)
        is_provisional = stats.get("is_provisional", is_daily and not is_corrected)
        
        status_tag = "[CORRECTED] " if is_corrected else ("[PROVISIONAL] " if is_provisional else "[FINAL] ")
        header_title = f"{status_tag}Daily Attendance Report" if is_daily else f"{status_tag}Field Trainers Attendance & Work Hours Report"
        period_text = f"Date: {start}" if is_daily else f"Report Period: {start} to {end} (Weekly Summary)"
        intro_text = (
            f"The daily attendance reconciliation for {start} across all field training centers has completed ({'CORRECTED' if is_corrected else ('PROVISIONAL' if is_provisional else 'FINAL')}). "
            f"All attendance photos and timestamps submitted to the WhatsApp monitoring group have been verified and processed."
            if is_daily else
            f"The weekly attendance reconciliation for all field training centers across distributed locations has completed ({'CORRECTED' if is_corrected else ('PROVISIONAL' if is_provisional else 'FINAL')}). "
            f"All attendance photos and timestamps submitted to the WhatsApp monitoring group have been verified and processed."
        )

        missing_banner = ""
        if missing_logouts > 0:
            missing_banner = f"""
            <div style="background-color: #FEF2F2; border-left: 4px solid #EF4444; padding: 12px 16px; margin: 20px 0; border-radius: 4px;">
                <p style="color: #991B1B; margin: 0; font-size: 14px; font-weight: 600;">
                    Attention Required: {missing_logouts} unclosed / missing logout records detected for this period. 
                    Please review the attached Excel sheet for details.
                </p>
            </div>
            """

        html = f"""
        <!DOCTYPE html>
        <html>
        <head>
            <meta charset="utf-8">
            <style>
                body {{ font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif; line-height: 1.6; color: #1E293B; background-color: #F8FAFC; padding: 24px; }}
                .container {{ max-width: 650px; margin: 0 auto; background: #FFFFFF; border-radius: 8px; border: 1px solid #E2E8F0; overflow: hidden; }}
                .header {{ background-color: #1E3A8A; color: #FFFFFF; padding: 24px 32px; }}
                .header h1 {{ margin: 0; font-size: 20px; font-weight: 600; letter-spacing: -0.5px; }}
                .header p {{ margin: 6px 0 0 0; font-size: 13px; color: #93C5FD; }}
                .content {{ padding: 32px; }}
                .kpi-grid {{ display: table; width: 100%; table-layout: fixed; margin: 20px 0; border-spacing: 12px 0; }}
                .kpi-card {{ display: table-cell; background: #F8FAFC; border: 1px solid #E2E8F0; border-radius: 6px; padding: 16px; text-align: center; }}
                .kpi-val {{ font-size: 22px; font-weight: 700; color: #1E3A8A; margin: 0; }}
                .kpi-lbl {{ font-size: 11px; text-transform: uppercase; color: #64748B; font-weight: 600; margin-top: 4px; }}
                .footer {{ background: #F1F5F9; padding: 16px 32px; font-size: 12px; color: #64748B; text-align: center; border-top: 1px solid #E2E8F0; }}
            </style>
        </head>
        <body>
            <div class="container">
                <div class="header">
                    <h1>{header_title}</h1>
                    <p>{period_text}</p>
                </div>
                <div class="content">
                    <p style="font-size: 14px; margin-top: 0;">Hello Management Team,</p>
                    <p style="font-size: 14px; color: #475569;">
                        {intro_text}
                    </p>

                    <div class="kpi-grid">
                        <div class="kpi-card">
                            <div class="kpi-val">{total_trainers}</div>
                            <div class="kpi-lbl">Active Trainers</div>
                        </div>
                        <div class="kpi-card">
                            <div class="kpi-val">{total_hours}h</div>
                            <div class="kpi-lbl">Total Work Hours</div>
                        </div>
                        <div class="kpi-card">
                            <div class="kpi-val">{complete_shifts}</div>
                            <div class="kpi-lbl">Completed Shifts</div>
                        </div>
                        <div class="kpi-card">
                            <div class="kpi-val">{manual_entries}</div>
                            <div class="kpi-lbl">Manual Entries</div>
                        </div>
                    </div>

                    {missing_banner}

                    <p style="font-size: 13px; color: #475569; margin-top: 24px;">
                        <strong>Key Report Highlights:</strong>
                    </p>
                    <ul style="font-size: 13px; color: #475569; padding-left: 20px;">
                        <li>Detailed sheet includes daily login/logout timestamps, burned watermark addresses, and OCR verification tags.</li>
                        <li>Summary sheet calculates cumulative trainer hours, average shift length, and flags irregular check-ins.</li>
                        <li>Full spreadsheet is attached: <code>{Path(stats.get('report_filepath', '')).name}</code>.</li>
                    </ul>
                </div>
                <div class="footer">
                    Automated Attendance Bot • Generated by Antigravity Automation Engine • Confidential & Internal Use Only
                </div>
            </div>
        </body>
        </html>
        """
        return html

    @staticmethod
    def get_smtp_config(db: Optional[Any] = None) -> dict:
        """
        Retrieves SMTP configuration from DB SystemConfig if present,
        falling back to environment settings.
        """
        config = {
            "host": settings.SMTP_HOST,
            "port": settings.SMTP_PORT,
            "use_tls": settings.SMTP_USE_TLS,
            "username": settings.SMTP_USERNAME,
            "password": settings.SMTP_PASSWORD,
            "sender_email": settings.REPORT_SENDER_EMAIL,
            "recipient_list": settings.recipient_list
        }
        
        if db:
            try:
                from models import SystemConfig
                rows = db.query(SystemConfig).all()
                db_map = {r.key: r.value for r in rows if r.value}
                if "smtp_host" in db_map: config["host"] = db_map["smtp_host"]
                if "smtp_port" in db_map: 
                    try: config["port"] = int(db_map["smtp_port"])
                    except Exception: pass
                if "smtp_username" in db_map: config["username"] = db_map["smtp_username"]
                if "smtp_password" in db_map: config["password"] = db_map["smtp_password"]
                if "sender_email" in db_map: config["sender_email"] = db_map["sender_email"]
                if "recipient_emails" in db_map:
                    raw_rec = db_map["recipient_emails"]
                    config["recipient_list"] = [e.strip() for e in raw_rec.split(",") if e.strip()]
            except Exception as e:
                logger.warning(f"Could not load SMTP config from DB: {e}")
        
        return config

    def send_weekly_report(
        self,
        report_filepath: str,
        stats: dict,
        recipients: Optional[List[str]] = None,
        db: Optional[Any] = None
    ) -> bool:
        """
        Dispatches email with HTML summary body and Excel attachment via SMTP.
        """
        cfg = self.get_smtp_config(db)
        recipient_list = recipients or cfg["recipient_list"]
        
        if not recipient_list:
            logger.warning("No recipient emails configured.")
            return False

        if getattr(settings, "STUB_ALL_SENDS", False):
            logger.info(f"[STUB_ALL_SENDS] Stubbed weekly report email to {recipient_list}. Report file: {report_filepath}")
            return True

        if not cfg["username"] or not cfg["password"]:
            logger.warning("SMTP credentials not configured. Skipping email dispatch. (Report saved locally)")
            return False

        try:
            msg = MIMEMultipart("mixed")
            msg["From"] = cfg["sender_email"] or cfg["username"]
            msg["To"] = ", ".join(recipient_list)
            is_daily = stats.get("report_type") == "day" or stats.get("start_date") == stats.get("end_date")
            is_corrected = stats.get("is_corrected", False)
            is_provisional = stats.get("is_provisional", is_daily and not is_corrected)
            status_tag = "[CORRECTED] " if is_corrected else ("[PROVISIONAL] " if is_provisional else "[FINAL] ")

            if is_daily:
                date_str = stats.get("start_date")
                msg["Subject"] = f"{status_tag}Daily Field Trainers Attendance Report - {date_str}"
            else:
                msg["Subject"] = f"{status_tag}{settings.REPORT_EMAIL_SUBJECT} ({stats.get('start_date')} - {stats.get('end_date')})"

            # HTML Body
            html_content = self.build_html_body(stats)
            msg.attach(MIMEText(html_content, "html"))

            # Attachment (.xlsx)
            file_path = Path(report_filepath)
            if file_path.exists():
                with open(file_path, "rb") as f:
                    part = MIMEBase("application", "vnd.openxmlformats-officedocument.spreadsheetml.sheet")
                    part.set_payload(f.read())
                    encoders.encode_base64(part)
                    part.add_header("Content-Disposition", f"attachment; filename={file_path.name}")
                    msg.attach(part)
            else:
                logger.error(f"Attachment file not found at: {report_filepath}")
                return False

            # Send via SMTP
            server = smtplib.SMTP(cfg["host"], cfg["port"], timeout=20)
            if cfg["use_tls"]:
                server.starttls()
            server.login(cfg["username"], cfg["password"])
            server.sendmail(msg["From"], recipient_list, msg.as_string())
            server.quit()

            logger.info(f"Weekly attendance report successfully sent to: {', '.join(recipient_list)}")
            return True

        except Exception as e:
            logger.error(f"Failed to send weekly report email: {e}", exc_info=True)
            return False

    def send_test_email(self, recipient: str, db: Optional[Any] = None) -> tuple[bool, str]:
        """
        Tests current SMTP connection and sends a test email to verify credentials.
        """
        cfg = self.get_smtp_config(db)
        if not cfg["username"] or not cfg["password"]:
            return False, "SMTP Username and Password / App Password are required."

        try:
            msg = MIMEMultipart()
            msg["From"] = cfg["sender_email"] or cfg["username"]
            msg["To"] = recipient
            msg["Subject"] = "✅ Robotex Attendance Bot - SMTP Test Email"
            
            body = (
                "<h3>SMTP Configuration Verified!</h3>"
                "<p>This is a test notification from your <strong>WhatsApp Attendance & Work Hours Monitoring Portal</strong>.</p>"
                "<p>Your automated Saturday 8:30 PM Excel reports will be successfully delivered to all management recipients.</p>"
            )
            msg.attach(MIMEText(body, "html"))

            server = smtplib.SMTP(cfg["host"], cfg["port"], timeout=15)
            if cfg["use_tls"]:
                server.starttls()
            server.login(cfg["username"], cfg["password"])
            server.sendmail(msg["From"], [recipient], msg.as_string())
            server.quit()
            return True, f"Test email successfully sent to {recipient}!"
        except Exception as e:
            logger.error(f"Test email failed: {e}")
            return False, str(e)


email_service = EmailService()
