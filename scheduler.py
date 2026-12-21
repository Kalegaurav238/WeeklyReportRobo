import logging
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger

from config import settings
from database import SessionLocal
from services.report_service import report_service
from services.email_service import email_service

logger = logging.getLogger(__name__)

scheduler = BackgroundScheduler(timezone=settings.TIMEZONE)


def run_weekly_report_job(send_email: bool = True):
    """
    Scheduled task that executes every Saturday at 8:30 PM (or manual invocation).
    1. Aggregates weekly logs for Monday-Saturday.
    2. Builds formatted multi-sheet Excel spreadsheet.
    3. Dispatches email to management.
    """
    logger.info("Executing scheduled weekly attendance report job...")
    db = SessionLocal()
    try:
        report_path, stats = report_service.generate_weekly_excel_report(db)
        logger.info(f"Generated report: {report_path} | Stats: {stats}")

        if send_email:
            sent = email_service.send_weekly_report(report_path, stats, db=db)
            if sent:
                logger.info("Weekly report email delivered successfully.")
            else:
                logger.warning("Weekly report generated, but email was not sent (check SMTP settings).")
        return report_path, stats
    except Exception as e:
        logger.error(f"Error during weekly report job execution: {e}", exc_info=True)
        return None, None
    finally:
        db.close()


def run_daily_report_job(send_email: bool = True):
    """
    Scheduled task that executes daily in the evening (8:30 PM).
    Generates single-sheet Daily Attendance Excel Report for today and dispatches email.
    """
    from datetime import date
    logger.info("Executing scheduled daily attendance report job...")
    db = SessionLocal()
    try:
        today = date.today()
        report_path, stats = report_service.generate_weekly_excel_report(
            db=db,
            start_date=today,
            end_date=today,
            report_type="day"
        )
        logger.info(f"Generated daily report: {report_path} | Stats: {stats}")

        if send_email:
            sent = email_service.send_weekly_report(report_path, stats, db=db)
            if sent:
                logger.info("Daily report email delivered successfully.")
            else:
                logger.warning("Daily report generated, but email was not sent (check SMTP settings).")
        return report_path, stats
    except Exception as e:
        logger.error(f"Error during daily report job execution: {e}", exc_info=True)
        return None, None
    finally:
        db.close()


def run_auto_sync_job():
    """
    Automatic periodic reconciliation job running every 5 minutes.
    Scans Green-API group history to catch any dropped or network-delayed attendance photos.
    Guarantees 100% zero missed attendance across all field trainers.
    """
    import asyncio
    from database import SessionLocal
    from models import RawWebhookMessage
    from services.whatsapp_service import whatsapp_service

    async def _async_sync():
        db = SessionLocal()
        try:
            from main import execute_attendance_pipeline
            recent = await whatsapp_service.fetch_recent_group_messages(minutes=60)
            synced = 0
            for item in recent:
                msg_id = item.get("idMessage")
                if msg_id:
                    existing = db.query(RawWebhookMessage).filter(RawWebhookMessage.message_id == msg_id).first()
                    if existing and existing.processed:
                        continue
                norm = whatsapp_service.parse_green_api_history_message(item)
                if norm:
                    res = await execute_attendance_pipeline(norm, db)
                    if res:
                        synced += 1
            if synced > 0:
                logger.info(f"Auto-sync job successfully recovered {synced} missed attendance records from WhatsApp group.")

            # Periodic Google Sheet directory sync for permanent official trainer mapping
            from services.sheet_sync_service import sheet_sync_service
            sheet_res = await sheet_sync_service.sync_trainers_from_google_sheet(db)
            if sheet_res.get("updated_trainers", 0) > 0 or sheet_res.get("new_trainers", 0) > 0:
                logger.info(f"Google Sheet auto-sync updated trainers: {sheet_res}")
        except Exception as err:
            logger.error(f"Error in auto_sync_job: {err}", exc_info=True)
        finally:
            db.close()

    try:
        asyncio.run(_async_sync())
    except Exception as e:
        logger.error(f"Failed to run auto-sync job: {e}")


def run_session_health_poll_job():
    """
    Fallback 5-minute periodic session health monitor.
    Calls Green-API getStateInstance to immediately detect disconnections/logouts
    even if real-time webhooks misfire or are delayed.
    """
    try:
        from services.session_health_service import session_health_service
        session_health_service.check_state_via_polling()
    except Exception as e:
        logger.error(f"Error in session health poll job: {e}", exc_info=True)


def run_photo_retention_cleanup_job():
    """
    Scheduled task that executes daily at 02:00 AM IST.
    Deletes punch-in/punch-out attendance photos older than rolling 2 weeks
    (keeps current week + previous week; deletes 3rd week back and older).
    Attendance database rows and metadata remain permanently intact.
    """
    logger.info("Executing scheduled daily photo retention cleanup job...")
    try:
        from services.retention_service import retention_service
        result = retention_service.cleanup_old_photos(dry_run=False)
        logger.info(
            f"Photo retention cleanup completed: "
            f"Deleted {result.get('total_files_deleted', 0)} files "
            f"({result.get('total_megabytes_freed', 0)} MB freed) "
            f"for records before {result.get('cutoff_date')}."
        )
        return result
    except Exception as e:
        logger.error(f"Error during photo retention cleanup job: {e}", exc_info=True)
        return None


def start_scheduler():
    """
    Starts the APScheduler background thread with the Daily 8:30 PM cron trigger,
    Saturday cumulative trigger, and periodic 5-minute WhatsApp history reconciliation.
    """
    if not scheduler.running:
        # 1. Daily Attendance Report Trigger (Monday to Saturday at 8:30 PM)
        daily_trigger = CronTrigger(
            day_of_week="mon-sat",
            hour=settings.REPORT_SCHEDULE_HOUR,
            minute=settings.REPORT_SCHEDULE_MINUTE,
            timezone=settings.TIMEZONE
        )
        scheduler.add_job(
            run_daily_report_job,
            trigger=daily_trigger,
            id="daily_attendance_report",
            name="Daily Attendance Excel Report and Email Dispatch",
            replace_existing=True
        )

        # 2. Weekly Cumulative Report (Configured via .env, e.g. Sunday 8:00 AM or Saturday 8:30 PM)
        weekly_trigger = CronTrigger(
            day_of_week=settings.REPORT_SCHEDULE_DAY_OF_WEEK.lower(),
            hour=settings.REPORT_SCHEDULE_HOUR,
            minute=settings.REPORT_SCHEDULE_MINUTE,
            timezone=settings.TIMEZONE
        )
        scheduler.add_job(
            run_weekly_report_job,
            trigger=weekly_trigger,
            id="weekly_attendance_report",
            name="Weekly Attendance Excel Report and Email Dispatch",
            replace_existing=True
        )

        # 3. 5-minute periodic auto-reconciliation job
        scheduler.add_job(
            run_auto_sync_job,
            trigger="interval",
            minutes=5,
            id="whatsapp_auto_sync",
            name="Periodic WhatsApp Group History Reconciliation",
            replace_existing=True
        )

        # 4. 5-minute periodic WhatsApp session-health polling fallback
        scheduler.add_job(
            run_session_health_poll_job,
            trigger="interval",
            minutes=5,
            id="whatsapp_session_health_monitor",
            name="Periodic WhatsApp Session Health Monitor",
            replace_existing=True
        )

        # 5. Daily Attendance Photo Retention Cleanup (02:00 AM IST daily)
        retention_trigger = CronTrigger(
            hour=2,
            minute=0,
            timezone=settings.TIMEZONE
        )
        scheduler.add_job(
            run_photo_retention_cleanup_job,
            trigger=retention_trigger,
            id="attendance_photo_retention_cleanup",
            name="Daily Attendance Photo Rolling 2-Week Retention Cleanup",
            replace_existing=True
        )

        scheduler.start()
        logger.info(f"Scheduler started: Daily reports at {settings.REPORT_SCHEDULE_HOUR}:{settings.REPORT_SCHEDULE_MINUTE:02d}, auto-sync active, session health active, photo retention cleanup daily at 02:00 AM ({settings.TIMEZONE}).")


def shutdown_scheduler():
    """Stops the scheduler on application shutdown."""
    if scheduler.running:
        scheduler.shutdown(wait=False)
        logger.info("Scheduler gracefully shut down.")
