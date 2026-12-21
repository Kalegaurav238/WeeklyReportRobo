import logging
from datetime import date, timedelta
from pathlib import Path
from typing import Optional, Tuple
import openpyxl
from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
from openpyxl.utils import get_column_letter
from sqlalchemy.orm import Session

from models import Trainer, AttendanceLog

logger = logging.getLogger(__name__)


def sanitize_excel_cell(val):
    """
    Sanitizes string inputs to prevent CSV / Excel Formula Injection (CSV Injection / CWE-1236).
    Prepends a single apostrophe (') to any string starting with '=', '+', '-', or '@'.
    """
    if isinstance(val, str) and val and val[0] in ("=", "+", "-", "@"):
        return f"'{val}"
    return val


class ReportService:
    @staticmethod
    def get_week_bounds(target_date: Optional[date] = None) -> Tuple[date, date]:
        """
        Returns (monday_date, saturday_date) for the given target date (defaults to today).
        """
        ref_date = target_date or date.today()
        # Monday is weekday 0, Saturday is 5
        monday = ref_date - timedelta(days=ref_date.weekday())
        saturday = monday + timedelta(days=5)
        return monday, saturday

    @staticmethod
    def get_report_filename(start_date: date, end_date: date, report_type: str = "week") -> str:
        """
        Calculates human-readable week/day/month filenames:
          - Week: 'November 4th Week Attendance Report.xlsx'
          - Day: '19 October 2026 Daily Attendance Report.xlsx'
          - Month: 'October 2026 Monthly Attendance Report.xlsx'
        """
        if report_type == "day" or start_date == end_date:
            return f"{start_date.strftime('%d %B %Y')} Daily Attendance Report.xlsx"
        elif report_type == "month":
            return f"{start_date.strftime('%B %Y')} Monthly Attendance Report.xlsx"
        else:
            month_name = start_date.strftime("%B")
            dom = start_date.day
            week_num = ((dom - 1) // 7) + 1
            ord_suffix = {1: "1st", 2: "2nd", 3: "3rd", 4: "4th", 5: "5th"}.get(week_num, f"{week_num}th")
            return f"{month_name} {ord_suffix} Week Attendance Report.xlsx"

    def generate_weekly_excel_report(
        self,
        db: Session,
        start_date: Optional[date] = None,
        end_date: Optional[date] = None,
        report_type: str = "week",
        output_dir: str = "./reports"
    ) -> Tuple[str, dict]:
        """
        Builds a multi-sheet, styled Excel report:
          - Sheet 1: Master Summary & KPIs (Total hours per trainer, Days present, Averages, Missing logouts)
          - Sheets 2+: Day-by-Day Attendance Logs (e.g. 'Monday (19 Oct)', 'Tuesday (20 Oct)', etc.)
        Returns (filepath, summary_stats_dict).
        """
        Path(output_dir).mkdir(parents=True, exist_ok=True)

        if not start_date or not end_date:
            start_date, end_date = self.get_week_bounds()

        # Query all active trainers and attendance records for the window
        trainers = db.query(Trainer).filter(Trainer.is_active == True).order_by(Trainer.name).all()
        logs = db.query(AttendanceLog).filter(
            AttendanceLog.date >= start_date,
            AttendanceLog.date <= end_date
        ).order_by(AttendanceLog.date.asc(), AttendanceLog.trainer_id.asc()).all()

        # Build workbook
        wb = openpyxl.Workbook()
        
        # Styles
        navy_fill = PatternFill(start_color="1E3A8A", end_color="1E3A8A", fill_type="solid")
        header_font = Font(name="Calibri", size=11, bold=True, color="FFFFFF")
        title_font = Font(name="Calibri", size=16, bold=True, color="1E3A8A")
        sub_font = Font(name="Calibri", size=10, italic=True, color="475569")
        bold_font = Font(name="Calibri", size=11, bold=True)
        regular_font = Font(name="Calibri", size=11)
        kpi_num_font = Font(name="Calibri", size=18, bold=True, color="1E3A8A")
        kpi_lbl_font = Font(name="Calibri", size=9, bold=True, color="64748B")

        thin_side = Side(border_style="thin", color="CBD5E1")
        card_border = Border(top=thin_side, left=thin_side, right=thin_side, bottom=thin_side)
        zebra_fill = PatternFill(start_color="F8FAFC", end_color="F8FAFC", fill_type="solid")

        # Status fills
        status_fills = {
            "PRESENT": PatternFill(start_color="DCFCE7", end_color="DCFCE7", fill_type="solid"),
            "HALF_DAY": PatternFill(start_color="FEF08A", end_color="FEF08A", fill_type="solid"),
            "MISSING_LOGOUT": PatternFill(start_color="FEE2E2", end_color="FEE2E2", fill_type="solid"),
            "MISSING_LOGIN": PatternFill(start_color="FFEDD5", end_color="FFEDD5", fill_type="solid"),
            "VOIDED": PatternFill(start_color="F1F5F9", end_color="F1F5F9", fill_type="solid")
        }

        is_daily = (report_type == "day" or start_date == end_date)

        # Calculate Trainer Aggregates (VOIDED records are excluded from working totals)
        trainer_metrics = {}
        total_hours_all = 0.0
        complete_shifts = 0
        missing_logouts = 0
        manual_entries_count = len([l for l in logs if getattr(l, 'source', 'WHATSAPP') == 'MANUAL' and not getattr(l, 'voided', False)])

        for t in trainers:
            t_logs = [l for l in logs if l.trainer_id == t.id and not getattr(l, 'voided', False)]
            t_hours = sum(l.work_hours for l in t_logs)
            t_missing = len([l for l in t_logs if l.status == "MISSING_LOGOUT"])
            t_present = len([l for l in t_logs if l.status in ("PRESENT", "HALF_DAY")])
            days_active = len(t_logs)
            avg_hours = round(t_hours / days_active, 2) if days_active > 0 else 0.0

            total_hours_all += t_hours
            complete_shifts += t_present
            missing_logouts += t_missing

            trainer_metrics[t.id] = {
                "name": t.name,
                "phone": t.phone_number,
                "days_active": days_active,
                "missing_logouts": t_missing,
                "total_hours": round(t_hours, 2),
                "avg_hours": avg_hours
            }

        # Distinct unique trainers who marked valid attendance during this window
        active_trainer_set = set()
        for l in logs:
            if not getattr(l, 'voided', False):
                if l.trainer_id:
                    active_trainer_set.add(l.trainer_id)
                elif l.trainer and l.trainer.name:
                    active_trainer_set.add(l.trainer.name)
        active_trainers_count = len(active_trainer_set)

        if not is_daily:
            # -------------------------------------------------------------
            # SHEET 1: SUMMARY & KPIS (Only for Weekly / Multi-day Reports)
            # -------------------------------------------------------------
            ws_summary = wb.active
            ws_summary.title = "Weekly Summary" if report_type == "week" else "Executive Summary"
            ws_summary.views.sheetView[0].showGridLines = True

            # Title
            ws_summary["A1"] = "Field Attendance & Work Hours Report"
            ws_summary["A1"].font = title_font
            ws_summary["A2"] = f"Period: {start_date.strftime('%d %b %Y')} to {end_date.strftime('%d %b %Y')} | Generated: {date.today().strftime('%d %b %Y')}"
            ws_summary["A2"].font = sub_font

            # KPI Dashboard Cards (Row 4 to 6)
            kpis = [
                ("ACTIVE TRAINERS", str(active_trainers_count), "A"),
                ("TOTAL WORK HOURS", f"{total_hours_all:.1f} hrs", "C"),
                ("SHIFTS LOGGED", str(complete_shifts), "E"),
                ("MISSING LOGOUTS", str(missing_logouts), "G")
            ]

            for label, val, col in kpis:
                col_idx = openpyxl.utils.column_index_from_string(col)
                next_col = openpyxl.utils.get_column_letter(col_idx + 1)
                ws_summary.merge_cells(f"{col}4:{next_col}4")
                ws_summary.merge_cells(f"{col}5:{next_col}5")
                
                top_cell = ws_summary[f"{col}4"]
                val_cell = ws_summary[f"{col}5"]
                
                top_cell.value = label
                top_cell.font = kpi_lbl_font
                top_cell.alignment = Alignment(horizontal="center", vertical="center")
                top_cell.fill = zebra_fill
                
                val_cell.value = val
                val_cell.font = kpi_num_font
                val_cell.alignment = Alignment(horizontal="center", vertical="center")
                val_cell.fill = zebra_fill

                for r in range(4, 6):
                    for c in range(col_idx, col_idx + 2):
                        ws_summary.cell(row=r, column=c).border = card_border

            # Summary Table Header (Row 8) - No Half Day / Full Day columns
            summary_headers = [
                "Trainer Name", "Phone Number", 
                "Days Logged", "Missing Logouts",
                "Total Hours Worked", "Avg Daily Hours"
            ]
            start_row = 8
            for col_idx, header in enumerate(summary_headers, start=1):
                cell = ws_summary.cell(row=start_row, column=col_idx, value=header)
                cell.font = header_font
                cell.fill = navy_fill
                cell.alignment = Alignment(horizontal="center", vertical="center")
                cell.border = card_border

            # Populate Summary Rows
            row_curr = start_row + 1
            for m in trainer_metrics.values():
                ws_summary.cell(row=row_curr, column=1, value=m["name"]).alignment = Alignment(horizontal="left")
                ws_summary.cell(row=row_curr, column=2, value=m["phone"]).alignment = Alignment(horizontal="center")
                ws_summary.cell(row=row_curr, column=3, value=m["days_active"]).alignment = Alignment(horizontal="center")
                
                # Missing logout alert cell
                c_missing = ws_summary.cell(row=row_curr, column=4, value=m["missing_logouts"])
                c_missing.alignment = Alignment(horizontal="center")
                if m["missing_logouts"] > 0:
                    c_missing.fill = status_fills["MISSING_LOGOUT"]
                    c_missing.font = Font(name="Calibri", size=11, bold=True, color="991B1B")

                c_total = ws_summary.cell(row=row_curr, column=5, value=m["total_hours"])
                c_total.alignment = Alignment(horizontal="right")
                c_total.number_format = "#,##0.00"

                c_avg = ws_summary.cell(row=row_curr, column=6, value=m["avg_hours"])
                c_avg.alignment = Alignment(horizontal="right")
                c_avg.number_format = "#,##0.00"

                for c in range(1, 7):
                    cell = ws_summary.cell(row=row_curr, column=c)
                    cell.border = card_border
                    if row_curr % 2 == 0 and c != 4:
                        cell.fill = zebra_fill
                row_curr += 1

            # Summary Total Row
            total_row = row_curr
            ws_summary.cell(row=total_row, column=1, value="TOTAL").font = bold_font
            ws_summary.cell(row=total_row, column=3, value=f"=SUM(C{start_row+1}:C{total_row-1})").font = bold_font
            ws_summary.cell(row=total_row, column=4, value=f"=SUM(D{start_row+1}:D{total_row-1})").font = bold_font
            ws_summary.cell(row=total_row, column=5, value=f"=SUM(E{start_row+1}:E{total_row-1})").font = bold_font
            ws_summary.cell(row=total_row, column=5).number_format = "#,##0.00"
            ws_summary.cell(row=total_row, column=6, value=f"=AVERAGE(F{start_row+1}:F{total_row-1})").font = bold_font
            ws_summary.cell(row=total_row, column=6).number_format = "#,##0.00"

            for c in range(1, 7):
                ws_summary.cell(row=total_row, column=c).border = card_border
                ws_summary.cell(row=total_row, column=c).fill = zebra_fill

            # Auto adjust column widths for Summary
            for col in ws_summary.columns:
                max_len = max(len(str(cell.value or '')) for cell in col)
                col_letter = get_column_letter(col[0].column)
                ws_summary.column_dimensions[col_letter].width = max(max_len + 4, 14)

            ws_summary.freeze_panes = "A9"

        # -------------------------------------------------------------
        # DAY-WISE ATTENDANCE SHEETS
        # -------------------------------------------------------------
        num_days = (end_date - start_date).days + 1
        all_dates = [start_date + timedelta(days=i) for i in range(num_days)]

        day_headers = [
            "Trainer Name", "Mobile Number", "Source", "Login Location", "Logout Location", 
            "Login Time", "Logout Time", "Actual Work Hours", 
            "OCR Verified?", "Notes / Remarks"
        ]

        manual_fill = PatternFill(start_color="EDE9FE", end_color="EDE9FE", fill_type="solid")
        manual_font = Font(name="Calibri", size=10, bold=True, color="6D28D9")

        for cur_date in all_dates:
            day_name = cur_date.strftime("%A")
            date_disp = cur_date.strftime("%d %b")
            
            # Format clean title e.g. "Wednesday (21 Oct)"
            if is_daily:
                sheet_title = f"{day_name} ({date_disp})"
                ws_day = wb.active  # Use the primary sheet directly for daily report
            else:
                if num_days <= 7:
                    sheet_title = f"{day_name} ({date_disp})"
                else:
                    sheet_title = f"{date_disp} ({day_name[:3]})"
                ws_day = wb.create_sheet(title=sheet_title[:31])
            
            ws_day.title = sheet_title[:31]
            ws_day.views.sheetView[0].showGridLines = True

            # Day Sheet Header Block
            title_prefix = "Daily Attendance Logs" if is_daily else "Attendance Logs"
            ws_day["A1"] = f"{title_prefix} - {day_name}, {cur_date.strftime('%d %B %Y')}"
            ws_day["A1"].font = title_font
            ws_day["A2"] = "Robotex India Field Monitoring | Official Report"
            ws_day["A2"].font = sub_font

            # Table Headers (Row 4)
            for col_idx, header in enumerate(day_headers, start=1):
                cell = ws_day.cell(row=4, column=col_idx, value=header)
                cell.font = header_font
                cell.fill = navy_fill
                cell.alignment = Alignment(horizontal="center", vertical="center")
                cell.border = card_border

            # Day Data
            day_logs = [l for l in logs if l.date == cur_date]
            row_idx = 5

            if not day_logs:
                empty_cell = ws_day.cell(row=5, column=1, value="No attendance records logged for this day.")
                empty_cell.font = Font(name="Calibri", size=11, italic=True, color="64748B")
                ws_day.merge_cells("A5:J5")
            else:
                for log in day_logs:
                    trainer_name = log.trainer.name if log.trainer else f"Trainer #{log.trainer_id}"
                    phone_disp = f"+{log.trainer.phone_number}" if (log.trainer and log.trainer.phone_number) else "--"
                    src_val = getattr(log, "source", "WHATSAPP") or "WHATSAPP"
                    login_loc_disp = log.login_location or ("Manual Entry" if src_val == "MANUAL" else "Not Stamped in Photo")
                    logout_loc_disp = log.logout_location or ("Manual Entry" if src_val == "MANUAL" else "Not Stamped in Photo")

                    ws_day.cell(row=row_idx, column=1, value=sanitize_excel_cell(trainer_name)).alignment = Alignment(horizontal="left")
                    ws_day.cell(row=row_idx, column=2, value=sanitize_excel_cell(phone_disp)).alignment = Alignment(horizontal="center")
                    
                    c_src = ws_day.cell(row=row_idx, column=3, value=sanitize_excel_cell(src_val))
                    c_src.alignment = Alignment(horizontal="center")
                    if src_val == "MANUAL":
                        c_src.fill = manual_fill
                        c_src.font = manual_font

                    ws_day.cell(row=row_idx, column=4, value=sanitize_excel_cell(login_loc_disp)).alignment = Alignment(horizontal="left")
                    ws_day.cell(row=row_idx, column=5, value=sanitize_excel_cell(logout_loc_disp)).alignment = Alignment(horizontal="left")
                    
                    c_login = ws_day.cell(row=row_idx, column=6)
                    c_login.alignment = Alignment(horizontal="center")
                    if log.login_time:
                        c_login.value = log.login_time.strftime("%I:%M %p")
                    else:
                        c_login.value = "Missing In"
                        c_login.fill = status_fills["MISSING_LOGOUT"]
                        c_login.font = Font(name="Calibri", size=10, bold=True, color="991B1B")

                    c_logout = ws_day.cell(row=row_idx, column=7)
                    c_logout.alignment = Alignment(horizontal="center")
                    if log.logout_time:
                        c_logout.value = log.logout_time.strftime("%I:%M %p")
                    else:
                        c_logout.value = "Missing Out"
                        c_logout.fill = status_fills["MISSING_LOGOUT"]
                        c_logout.font = Font(name="Calibri", size=10, bold=True, color="991B1B")
                    
                    # If voided, work hours is 0.00
                    h_val = 0.0 if getattr(log, "voided", False) else (log.work_hours or 0.0)
                    c_hours = ws_day.cell(row=row_idx, column=8, value=h_val)
                    c_hours.alignment = Alignment(horizontal="right")
                    c_hours.number_format = "0.00"

                    if getattr(log, "voided", False):
                        ocr_disp = "VOIDED"
                    elif src_val == "MANUAL":
                        ocr_disp = "Manual HR"
                    elif log.ocr_verified:
                        ocr_disp = "✓ Verified"
                    else:
                        ocr_disp = "Fallback"

                    c_ocr = ws_day.cell(row=row_idx, column=9, value=ocr_disp)
                    c_ocr.alignment = Alignment(horizontal="center")
                    if getattr(log, "voided", False):
                        c_ocr.fill = status_fills["VOIDED"]
                    elif not log.ocr_verified and src_val != "MANUAL":
                        c_ocr.font = Font(name="Calibri", size=10, italic=True, color="B45309")

                    # Single clean merged Notes / Remarks column
                    rem = getattr(log, "remark", None)
                    not_val = log.notes
                    if rem and not_val:
                        note_text = f"{rem} | {not_val}"
                    elif rem:
                        note_text = rem
                    elif not_val:
                        note_text = not_val
                    else:
                        note_text = ""
                    ws_day.cell(row=row_idx, column=10, value=sanitize_excel_cell(note_text)).alignment = Alignment(horizontal="left")

                    for c in range(1, 11):
                        ws_day.cell(row=row_idx, column=c).border = card_border
                        if row_idx % 2 == 1:
                            if not (c == 6 and not log.login_time) and not (c == 7 and not log.logout_time) and not (c == 3 and src_val == "MANUAL"):
                                ws_day.cell(row=row_idx, column=c).fill = zebra_fill
                    row_idx += 1

                # Total Row for the day
                tot_r = row_idx
                ws_day.cell(row=tot_r, column=1, value="TOTAL WORK HOURS").font = bold_font
                c_day_tot = ws_day.cell(row=tot_r, column=8, value=f"=SUM(H5:H{tot_r-1})")
                c_day_tot.font = bold_font
                c_day_tot.number_format = "0.00"

                for c in range(1, 11):
                    ws_day.cell(row=tot_r, column=c).border = card_border
                    ws_day.cell(row=tot_r, column=c).fill = zebra_fill

            # Auto adjust column widths for this day sheet
            for col in ws_day.columns:
                max_len = max(len(str(cell.value or '')) for cell in col)
                col_letter = get_column_letter(col[0].column)
                ws_day.column_dimensions[col_letter].width = min(max(max_len + 4, 12), 38)

            ws_day.freeze_panes = "A5"

        # -------------------------------------------------------------
        # MANUAL ENTRIES & VOID AUDIT SHEET
        # -------------------------------------------------------------
        ws_manual = wb.create_sheet(title="Manual Entries")
        ws_manual.views.sheetView[0].showGridLines = True
        ws_manual["A1"] = "Manual Attendance Entries & Audit Records"
        ws_manual["A1"].font = title_font
        ws_manual["A2"] = f"Period: {start_date.strftime('%d %b %Y')} to {end_date.strftime('%d %b %Y')} | Generated: {date.today().strftime('%d %b %Y')}"
        ws_manual["A2"].font = sub_font

        manual_headers = [
            "Trainer Name", "Mobile Number", "Date", "Source", "Login Time", "Logout Time", 
            "Actual Work Hours", "Original Hours", "Original Status", "Reason", "Remark", 
            "Entered By", "Entered At", "Approved By", "Status", "Voided By", "Voided Reason"
        ]
        for col_idx, header in enumerate(manual_headers, start=1):
            cell = ws_manual.cell(row=4, column=col_idx, value=header)
            cell.font = header_font
            cell.fill = navy_fill
            cell.alignment = Alignment(horizontal="center", vertical="center")
            cell.border = card_border

        # Include all MANUAL rows as well as any VOIDED rows
        manual_logs = [l for l in logs if getattr(l, "source", "WHATSAPP") == "MANUAL" or getattr(l, "voided", False)]
        m_row = 5
        if not manual_logs:
            empty_m = ws_manual.cell(row=5, column=1, value="No manual or voided attendance entries recorded for this period.")
            empty_m.font = Font(name="Calibri", size=11, italic=True, color="64748B")
            ws_manual.merge_cells("A5:Q5")
        else:
            for m_log in manual_logs:
                t_name = m_log.trainer.name if m_log.trainer else f"Trainer #{m_log.trainer_id}"
                t_phone = f"+{m_log.trainer.phone_number}" if (m_log.trainer and m_log.trainer.phone_number) else "--"
                d_str = m_log.date.strftime("%Y-%m-%d") if m_log.date else "--"
                src_val = getattr(m_log, "source", "WHATSAPP") or "WHATSAPP"
                lin_str = m_log.login_time.strftime("%I:%M %p") if m_log.login_time else "--:--"
                lout_str = m_log.logout_time.strftime("%I:%M %p") if m_log.logout_time else "--:--"
                ent_at_str = m_log.entered_at.strftime("%Y-%m-%d %H:%M") if getattr(m_log, "entered_at", None) else "--"
                orig_hrs = getattr(m_log, "orig_work_hours", None)
                orig_st = getattr(m_log, "orig_status", None) or "--"
                v_by = getattr(m_log, "voided_by", None) or "--"
                v_reason = getattr(m_log, "voided_reason", None) or "--"

                ws_manual.cell(row=m_row, column=1, value=sanitize_excel_cell(t_name)).alignment = Alignment(horizontal="left")
                ws_manual.cell(row=m_row, column=2, value=sanitize_excel_cell(t_phone)).alignment = Alignment(horizontal="center")
                ws_manual.cell(row=m_row, column=3, value=d_str).alignment = Alignment(horizontal="center")
                ws_manual.cell(row=m_row, column=4, value=src_val).alignment = Alignment(horizontal="center")
                ws_manual.cell(row=m_row, column=5, value=lin_str).alignment = Alignment(horizontal="center")
                ws_manual.cell(row=m_row, column=6, value=lout_str).alignment = Alignment(horizontal="center")
                
                c_hrs = ws_manual.cell(row=m_row, column=7, value=m_log.work_hours)
                c_hrs.alignment = Alignment(horizontal="right")
                c_hrs.number_format = "0.00"

                c_orig_hrs = ws_manual.cell(row=m_row, column=8, value=orig_hrs if orig_hrs is not None else "--")
                c_orig_hrs.alignment = Alignment(horizontal="right")
                if orig_hrs is not None:
                    c_orig_hrs.number_format = "0.00"

                ws_manual.cell(row=m_row, column=9, value=sanitize_excel_cell(orig_st)).alignment = Alignment(horizontal="center")
                ws_manual.cell(row=m_row, column=10, value=sanitize_excel_cell(getattr(m_log, "manual_reason", "") or "--")).alignment = Alignment(horizontal="center")
                ws_manual.cell(row=m_row, column=11, value=sanitize_excel_cell(getattr(m_log, "remark", "") or "--")).alignment = Alignment(horizontal="left")
                ws_manual.cell(row=m_row, column=12, value=sanitize_excel_cell(getattr(m_log, "entered_by", "") or "--")).alignment = Alignment(horizontal="center")
                ws_manual.cell(row=m_row, column=13, value=ent_at_str).alignment = Alignment(horizontal="center")
                ws_manual.cell(row=m_row, column=14, value=sanitize_excel_cell(getattr(m_log, "approved_by", "") or "--")).alignment = Alignment(horizontal="left")
                ws_manual.cell(row=m_row, column=15, value="VOIDED" if getattr(m_log, "voided", False) else m_log.status).alignment = Alignment(horizontal="center")
                ws_manual.cell(row=m_row, column=16, value=sanitize_excel_cell(v_by)).alignment = Alignment(horizontal="center")
                ws_manual.cell(row=m_row, column=17, value=sanitize_excel_cell(v_reason)).alignment = Alignment(horizontal="left")

                for c in range(1, 18):
                    ws_manual.cell(row=m_row, column=c).border = card_border
                    if m_row % 2 == 1:
                        ws_manual.cell(row=m_row, column=c).fill = zebra_fill
                m_row += 1

        for col in ws_manual.columns:
            max_len = max(len(str(cell.value or '')) for cell in col)
            col_letter = get_column_letter(col[0].column)
            ws_manual.column_dimensions[col_letter].width = min(max(max_len + 4, 12), 35)
        ws_manual.freeze_panes = "A5"

        # Save file with week-wise name (e.g. 'November 4th Week Attendance Report.xlsx')
        filename = self.get_report_filename(start_date=start_date, end_date=end_date, report_type=report_type)
        filepath = str(Path(output_dir) / filename)
        wb.save(filepath)
        logger.info(f"Generated multi-sheet day-wise Excel report saved at: {filepath}")

        summary_stats = {
            "start_date": start_date.strftime("%Y-%m-%d"),
            "end_date": end_date.strftime("%Y-%m-%d"),
            "report_type": report_type,
            "filename": filename,
            "total_trainers": active_trainers_count,
            "active_trainers": active_trainers_count,
            "registered_trainers": len(trainers),
            "total_hours": round(total_hours_all, 2),
            "complete_shifts": complete_shifts,
            "missing_logouts": missing_logouts,
            "manual_entries": manual_entries_count,
            "report_filepath": filepath
        }

        return filepath, summary_stats

        return filepath, summary_stats


report_service = ReportService()
