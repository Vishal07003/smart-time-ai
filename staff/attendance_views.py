import calendar
import uuid
from datetime import date as date_cls

from django.core.paginator import Paginator
from django.db.models import Count, Sum
from django.shortcuts import get_object_or_404, render
from django.utils import timezone
from django.views import View

from academics.models import (
    AttendanceRecord,
    AttendanceSession,
    Division,
    Program,
    Subject,
)
from accounts.models import TeacherProfile

from .views import StaffRequiredMixin


def _parse_uuid(value: str | None) -> str | None:
    if not value:
        return None
    try:
        return str(uuid.UUID(value.strip()))
    except (ValueError, AttributeError, TypeError):
        return None


def _parse_iso_date(value: str | None, fallback: date_cls | None = None) -> date_cls | None:
    if not value:
        return fallback
    try:
        return date_cls.fromisoformat(value.strip())
    except ValueError:
        return fallback


def _parse_month(value: str | None, fallback_date: date_cls) -> tuple[int, int]:
    if value:
        parts = value.strip().split("-")
        if len(parts) == 2:
            try:
                year, month = int(parts[0]), int(parts[1])
                if 1 <= month <= 12 and 2000 <= year <= 2100:
                    return year, month
            except ValueError:
                pass
    return fallback_date.year, fallback_date.month


def _shift_month(year: int, month: int, delta: int) -> str:
    total = (year * 12 + (month - 1)) + delta
    new_year, new_month_idx = divmod(total, 12)
    return f"{new_year:04d}-{new_month_idx + 1:02d}"


def _calc_percentage(present: int, absent: int) -> float:
    total = (present or 0) + (absent or 0)
    if total <= 0:
        return 0.0
    return round((present / total) * 100, 1)


class StaffAttendanceDashboardView(StaffRequiredMixin, View):
    """
    Read-only Staff Attendance Management Dashboard.
    Supports daily overview KPIs, monthly calendar history, and filtering
    by date, teacher, program, division, and subject.
    """

    template_name = "staff/attendance/dashboard.html"

    def get(self, request):
        today = timezone.localdate()
        date_param = (request.GET.get("date") or "").strip()
        selected_date = _parse_iso_date(date_param, None) if date_param else None

        teacher_id = _parse_uuid(request.GET.get("teacher")) or ""
        program_id = _parse_uuid(request.GET.get("program")) or ""
        division_id = _parse_uuid(request.GET.get("division")) or ""
        subject_id = _parse_uuid(request.GET.get("subject")) or ""

        base_date_for_month = selected_date or today
        cal_year, cal_month = _parse_month(request.GET.get("month"), base_date_for_month)

        # Daily overview KPIs (for selected_date if chosen, otherwise today)
        overview_date = selected_date or today
        overview_qs = AttendanceSession.objects.filter(date=overview_date)
        overview_agg = overview_qs.aggregate(
            total_present=Sum("present_count"),
            total_absent=Sum("absent_count"),
            session_count=Count("id"),
        )
        overview_present = overview_agg["total_present"] or 0
        overview_absent = overview_agg["total_absent"] or 0
        overview_sessions = overview_agg["session_count"] or 0
        overview_percentage = _calc_percentage(overview_present, overview_absent)
        submitted_teachers_count = (
            overview_qs.exclude(submitted_by__isnull=True)
            .values("submitted_by_id")
            .distinct()
            .count()
        )

        # Filtered session queryset
        sessions_qs = AttendanceSession.objects.select_related(
            "timetable_slot",
            "timetable_slot__subject",
            "timetable_slot__division",
            "timetable_slot__division__semester",
            "timetable_slot__division__semester__program",
            "timetable_slot__teacher",
            "timetable_slot__teacher__user",
            "submitted_by",
        ).order_by("-date", "-submitted_at")

        if selected_date:
            sessions_qs = sessions_qs.filter(date=selected_date)
        if teacher_id:
            sessions_qs = sessions_qs.filter(timetable_slot__teacher_id=teacher_id)
        if program_id:
            sessions_qs = sessions_qs.filter(
                timetable_slot__division__semester__program_id=program_id
            )
        if division_id:
            sessions_qs = sessions_qs.filter(timetable_slot__division_id=division_id)
        if subject_id:
            sessions_qs = sessions_qs.filter(timetable_slot__subject_id=subject_id)

        # Monthly calendar counts (respecting non-date filters)
        month_sessions_qs = AttendanceSession.objects.filter(
            date__year=cal_year,
            date__month=cal_month,
        )
        if teacher_id:
            month_sessions_qs = month_sessions_qs.filter(timetable_slot__teacher_id=teacher_id)
        if program_id:
            month_sessions_qs = month_sessions_qs.filter(
                timetable_slot__division__semester__program_id=program_id
            )
        if division_id:
            month_sessions_qs = month_sessions_qs.filter(timetable_slot__division_id=division_id)
        if subject_id:
            month_sessions_qs = month_sessions_qs.filter(timetable_slot__subject_id=subject_id)

        date_counts = {
            row["date"]: row["total"]
            for row in month_sessions_qs.values("date").annotate(total=Count("id"))
        }

        cal = calendar.Calendar(firstweekday=0)
        calendar_weeks = []
        for week in cal.monthdatescalendar(cal_year, cal_month):
            week_cells = []
            for day_date in week:
                week_cells.append(
                    {
                        "date": day_date,
                        "iso": day_date.isoformat(),
                        "in_month": day_date.month == cal_month,
                        "is_today": day_date == today,
                        "is_selected": selected_date == day_date,
                        "count": date_counts.get(day_date, 0),
                    }
                )
            calendar_weeks.append(week_cells)

        # Division-wise summary for current filter
        division_rows = (
            sessions_qs.values(
                "timetable_slot__division_id",
                "timetable_slot__division__name",
                "timetable_slot__division__semester__number",
                "timetable_slot__division__semester__program__code",
            )
            .annotate(
                sessions_count=Count("id"),
                total_present=Sum("present_count"),
                total_absent=Sum("absent_count"),
            )
            .order_by("timetable_slot__division__semester__program__code", "timetable_slot__division__name")
        )
        division_summary = [
            {
                "division_id": row["timetable_slot__division_id"],
                "division_name": row["timetable_slot__division__name"],
                "semester_name": f"Semester {row['timetable_slot__division__semester__number']}",
                "program_code": row["timetable_slot__division__semester__program__code"],
                "sessions_count": row["sessions_count"],
                "present": row["total_present"] or 0,
                "absent": row["total_absent"] or 0,
                "percentage": _calc_percentage(row["total_present"] or 0, row["total_absent"] or 0),
            }
            for row in division_rows
        ]

        # Paginate sessions list
        paginator = Paginator(sessions_qs, 20)
        page_obj = paginator.get_page(request.GET.get("page"))
        for session in page_obj:
            session.attendance_percentage = _calc_percentage(
                session.present_count, session.absent_count
            )

        context = {
            "today": today,
            "overview_date": overview_date,
            "selected_date": selected_date,
            "selected_date_str": selected_date.isoformat() if selected_date else "",
            "overview_sessions": overview_sessions,
            "overview_present": overview_present,
            "overview_absent": overview_absent,
            "overview_percentage": overview_percentage,
            "submitted_teachers_count": submitted_teachers_count,
            "calendar_month_label": f"{calendar.month_name[cal_month]} {cal_year}",
            "current_month": f"{cal_year:04d}-{cal_month:02d}",
            "prev_month": _shift_month(cal_year, cal_month, -1),
            "next_month": _shift_month(cal_year, cal_month, 1),
            "calendar_weeks": calendar_weeks,
            "division_summary": division_summary,
            "page_obj": page_obj,
            "teachers": TeacherProfile.objects.select_related("user").order_by("user__first_name", "user__last_name"),
            "programs": Program.objects.order_by("code", "name"),
            "divisions": Division.objects.select_related("semester", "semester__program").order_by("semester__program__code", "name"),
            "subjects": Subject.objects.order_by("code", "name"),
            "filter_teacher": teacher_id,
            "filter_program": program_id,
            "filter_division": division_id,
            "filter_subject": subject_id,
        }
        return render(request, self.template_name, context)


class StaffAttendanceDetailView(StaffRequiredMixin, View):
    """
    Read-only Staff view for a single submitted AttendanceSession and its
    student-wise PRESENT / ABSENT records.
    """

    template_name = "staff/attendance/detail.html"

    def get(self, request, id):
        session = get_object_or_404(
            AttendanceSession.objects.select_related(
                "timetable_slot",
                "timetable_slot__subject",
                "timetable_slot__division",
                "timetable_slot__division__semester",
                "timetable_slot__division__semester__program",
                "timetable_slot__teacher",
                "timetable_slot__teacher__user",
                "submitted_by",
            ),
            id=id,
        )
        records = (
            AttendanceRecord.objects.filter(session=session)
            .select_related("student", "student__user")
            .order_by("student__roll_number", "student__student_code")
        )
        total_students = session.present_count + session.absent_count
        percentage = _calc_percentage(session.present_count, session.absent_count)

        context = {
            "session": session,
            "records": records,
            "total_students": total_students,
            "percentage": percentage,
        }
        return render(request, self.template_name, context)
