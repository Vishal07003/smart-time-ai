import imp
from django.contrib import messages
from django.contrib.auth import login as auth_login, logout as auth_logout
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Q
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.http import url_has_allowed_host_and_scheme
from django.views import View
from django.views.generic import TemplateView
from django.utils import timezone
import logging
import json

from academics.models import (
    Classroom,
    Department,
    Division,
    Examination,
    ExamSchedule,
    Laboratory,
    MarksAuditLog,
    Program,
    Semester,
    SlotReschedule,
    StudentMark,
    Subject,
    TeacherAvailability,
    TeacherLeave,
    TeacherSubject,
    TeacherSubstitution,
    Timetable,
    TimetableChangeLog,
    TimetableConflict,
    TimetableSlot,
)
from academics.services.conflict_detection import ConflictDetectionService
from academics.services.rescheduling_service import ReschedulingSuggestionService
from academics.services.staff_dashboard_service import StaffDashboardService
from academics.services.substitute_service import SubstituteSuggestionService
from academics.services.timetable_generator import TimetableGenerationService
from academics.services.timetable_history_service import TimetableHistoryService
from academics.services.timetable_solver import SolverConfig, TimetableSolver
from accounts.models import StudentProfile, TeacherProfile, User
from .forms import (
    ClassroomForm,
    DepartmentForm,
    DivisionForm,
    LaboratoryForm,
    ProgramForm,
    ProgramScheduleConfigForm,
    SemesterForm,
    StaffLoginForm,
    StudentCreateForm,
    StudentEditForm,
    SubjectForm,
    TeacherAvailabilityForm,
    TeacherCreateForm,
    TeacherEditForm,
    TeacherLeaveForm,
    TeacherSubjectForm,
    TimetableForm,
    TimetableGenerateForm,
    TimetableSlotForm,
)
from .mixins import StaffRequiredMixin

logger = logging.getLogger(__name__)


class StaffLoginView(View):
    """
    Handles staff session login.
    Redirects already authenticated staff to the dashboard.
    """

    template_name = "staff/auth/login.html"

    def dispatch(self, request, *args, **kwargs):
        if request.user.is_authenticated:
            if getattr(request.user, "role", None) == User.Role.STAFF:
                return redirect("staff:dashboard")
        return super().dispatch(request, *args, **kwargs)

    def get(self, request, *args, **kwargs):
        form = StaffLoginForm(request=request)
        return render(request, self.template_name, {"form": form})

    def post(self, request, *args, **kwargs):
        form = StaffLoginForm(request=request, data=request.POST)
        if form.is_valid():
            user = form.get_user()
            auth_login(request, user)

            next_url = request.GET.get("next") or request.POST.get("next")
            if next_url and url_has_allowed_host_and_scheme(
                next_url, allowed_hosts={request.get_host()}
            ):
                return redirect(next_url)
            return redirect("staff:dashboard")

        return render(request, self.template_name, {"form": form})


class StaffLogoutView(View):
    """
    Handles POST logout for the staff web portal.
    """

    def post(self, request, *args, **kwargs):
        auth_logout(request)
        return redirect("staff:login")

    def get(self, request, *args, **kwargs):
        return redirect("staff:login")


class StaffDashboardHomeView(StaffRequiredMixin, TemplateView):
    """
    Protected root landing page for authenticated staff members.
    Supplies real-time operational dashboard metrics and today's schedule.
    """

    template_name = "staff/dashboard.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["staff_user"] = self.request.user
        try:
            dashboard_data = StaffDashboardService.get_dashboard_data(user=self.request.user)
            context["dashboard"] = dashboard_data
            context["summary"] = dashboard_data.get("summary", {})
            context["today"] = dashboard_data.get("today", {})
            context["conflicts"] = dashboard_data.get("conflicts", [])
            recent = dashboard_data.get("recent_changes", [])
            for ch in recent:
                if isinstance(ch, dict) and "action" in ch and "action_label" not in ch:
                    ch["action_label"] = str(ch["action"]).replace("_", " ").title()
            context["recent_changes"] = recent
            context["teacher_leaves"] = dashboard_data.get("teacher_leaves", [])
            context["substitutions"] = dashboard_data.get("substitutions", [])
            context["quick_actions"] = dashboard_data.get("quick_actions", {})

            from django.utils import timezone
            from academics.models import Division, TeacherLeave, Timetable
            today_date = timezone.localdate()
            context["active_divisions_count"] = Division.objects.count()
            context["published_timetables_count"] = Timetable.objects.filter(
                status=Timetable.Status.PUBLISHED
            ).count()
            context["approved_absences_today"] = list(
                TeacherLeave.objects.filter(
                    status=TeacherLeave.Status.APPROVED,
                    start_date__lte=today_date,
                    end_date__gte=today_date,
                ).select_related("teacher", "teacher__user")[:10]
            )
        except Exception as exc:
            logger.error("Error generating staff dashboard data: %s", exc, exc_info=True)
            context["dashboard"] = {}
            context["summary"] = {
                "active_teachers_count": 0,
                "active_students_count": 0,
                "today_classes_count": 0,
                "unresolved_conflicts_count": 0,
                "pending_leaves_count": 0,
                "pending_substitutions_count": 0,
            }
            context["today"] = {
                "classes": [],
                "current": [],
                "upcoming": [],
                "completed": [],
                "day": "Today",
                "date": "",
            }
            context["conflicts"] = []
            context["recent_changes"] = []
            context["teacher_leaves"] = []
            context["substitutions"] = []
            context["quick_actions"] = {}
            context["dashboard_error"] = "Operational dashboard data is currently unavailable."
        return context


class TeacherListView(StaffRequiredMixin, View):
    """
    Renders paginated, searchable, and filterable faculty list for Staff users.
    """

    template_name = "staff/teachers/list.html"

    def get(self, request, *args, **kwargs):
        queryset = (
            TeacherProfile.objects.select_related("user", "department")
            .prefetch_related("teacher_subjects__subject")
            .order_by("-created_at")
        )

        # Search parameter (name, username, email, phone, employee code)
        q = request.GET.get("q", "").strip()
        if q:
            queryset = queryset.filter(
                Q(user__first_name__icontains=q)
                | Q(user__last_name__icontains=q)
                | Q(user__username__icontains=q)
                | Q(user__email__icontains=q)
                | Q(user__phone__icontains=q)
                | Q(employee_code__icontains=q)
            )

        # Department filter
        dept_id = request.GET.get("department", "").strip()
        if dept_id:
            queryset = queryset.filter(department_id=dept_id)

        # Status filter
        status = request.GET.get("status", "").strip().upper()
        if status in [TeacherProfile.Status.ACTIVE, TeacherProfile.Status.INACTIVE]:
            queryset = queryset.filter(status=status)

        # Designation filter
        designation = request.GET.get("designation", "").strip()
        if designation:
            queryset = queryset.filter(designation__iexact=designation)

        # Summary statistics
        total_teachers_count = TeacherProfile.objects.count()
        active_teachers_count = TeacherProfile.objects.filter(
            status=TeacherProfile.Status.ACTIVE
        ).count()
        inactive_teachers_count = TeacherProfile.objects.filter(
            status=TeacherProfile.Status.INACTIVE
        ).count()

        # Pagination (20 per page)
        paginator = Paginator(queryset, 20)
        page_number = request.GET.get("page", 1)
        page_obj = paginator.get_page(page_number)

        # Query string preservation for pagination links
        query_params = request.GET.copy()
        if "page" in query_params:
            query_params.pop("page")
        preserved_querystring = query_params.urlencode()

        departments = Department.objects.all().order_by("name")
        all_filtered_teachers = list(queryset)
        dept_map = {}
        unassigned_teachers = []
        for t in all_filtered_teachers:
            if t.department_id:
                d_key = str(t.department_id)
                if d_key not in dept_map:
                    dept_map[d_key] = {
                        "id": d_key,
                        "name": t.department.name,
                        "code": t.department.code,
                        "teachers": [],
                    }
                dept_map[d_key]["teachers"].append(t)
            else:
                unassigned_teachers.append(t)

        department_groups = sorted(dept_map.values(), key=lambda g: g["name"].lower())
        if unassigned_teachers:
            department_groups.append(
                {
                    "id": "unassigned",
                    "name": "Unassigned Department",
                    "code": "—",
                    "teachers": unassigned_teachers,
                }
            )
        for grp in department_groups:
            grp["total_count"] = len(grp["teachers"])
            grp["active_count"] = sum(1 for t in grp["teachers"] if t.status == TeacherProfile.Status.ACTIVE)
            grp["inactive_count"] = grp["total_count"] - grp["active_count"]

        designations = (
            TeacherProfile.objects.exclude(designation="")
            .values_list("designation", flat=True)
            .distinct()
            .order_by("designation")
        )

        context = {
            "teachers": page_obj,
            "page_obj": page_obj,
            "paginator": paginator,
            "q": q,
            "current_department": dept_id,
            "current_status": status,
            "current_designation": designation,
            "departments": departments,
            "department_groups": department_groups,
            "designations": designations,
            "status_choices": TeacherProfile.Status.choices,
            "total_teachers_count": total_teachers_count,
            "active_teachers_count": active_teachers_count,
            "inactive_teachers_count": inactive_teachers_count,
            "preserved_querystring": preserved_querystring,
        }
        from django.utils.http import url_has_allowed_host_and_scheme
        next_url = request.GET.get("next", "").strip()
        if next_url and url_has_allowed_host_and_scheme(next_url, allowed_hosts={request.get_host()}):
            context["back_url"] = next_url
        else:
            context["back_url"] = reverse("staff:timetables")
        context["departments"] = Department.objects.all().order_by("name")
        context["programs"] = Program.objects.select_related("department").all().order_by("name")
        sem_subjects_map = {}
        for sem_obj in Semester.objects.prefetch_related("subjects").all():
            sem_subjects_map[str(sem_obj.id)] = [
                {
                    "id": str(subj.id),
                    "code": subj.code,
                    "name": subj.name,
                    "subject_type": subj.type,
                    "weekly_lectures": subj.weekly_lectures,
                    "weekly_practicals": subj.weekly_practicals,
                    "duration_minutes": subj.duration_minutes,
                    "practical_duration_minutes": subj.practical_duration_minutes or 120,
                }
                for subj in sem_obj.subjects.all().order_by("code")
            ]
        prog_subjects_map = {}
        for subj in Subject.objects.all().order_by("code"):
            prog_subjects_map.setdefault(str(subj.program_id), []).append({
                "id": str(subj.id),
                "code": subj.code,
                "name": subj.name,
            })
        teachers_list = [
            {"id": str(t.id), "name": t.user.get_full_name() or t.user.username, "code": t.employee_code}
            for t in TeacherProfile.objects.select_related("user").filter(status=TeacherProfile.Status.ACTIVE).order_by("user__first_name", "user__last_name")
        ]
        ts_map = {}
        sem_ts_map = {}
        for ts in TeacherSubject.objects.filter(division__isnull=False).select_related("division", "subject", "teacher"):
            key = f"{ts.division_id}|{ts.academic_year or ''}"
            ts_map.setdefault(key, {})[str(ts.subject_id)] = str(ts.teacher_id)
            if ts.division.semester_id:
                sem_ts_map.setdefault(str(ts.division.semester_id), {})[str(ts.subject_id)] = str(ts.teacher_id)

        context["spreadsheet_data"] = {
            "departments": [
                {"id": str(d.id), "name": d.name, "code": d.code}
                for d in Department.objects.all().order_by("name")
            ],
            "programs": [
                {
                    "id": str(p.id),
                    "name": p.name,
                    "code": p.code,
                    "department_id": str(p.department_id),
                    "duration_years": p.duration_years,
                }
                for p in Program.objects.select_related("department").all().order_by("name")
            ],
            "semesters": [
                {
                    "id": str(s.id),
                    "number": s.number,
                    "program_id": str(s.program_id),
                    "academic_year": s.academic_year,
                }
                for s in Semester.objects.select_related("program").all().order_by("program__name", "number")
            ],
            "divisions": [
                {
                    "id": str(div.id),
                    "name": div.name,
                    "semester_id": str(div.semester_id),
                    "capacity": div.capacity,
                }
                for div in Division.objects.select_related("semester", "semester__program").all().order_by(
                    "semester__program__name", "semester__number", "name"
                )
            ],
            "semester_subjects": sem_subjects_map,
            "program_subjects": prog_subjects_map,
            "teachers": teachers_list,
            "teacher_subjects": ts_map,
            "semester_teacher_subjects": sem_ts_map,
        }
        return render(request, self.template_name, context)


class TimetableCreateDraftView(StaffRequiredMixin, View):
    """Create a new editable DRAFT timetable by cloning a PUBLISHED timetable's slots."""

    def post(self, request, id, *args, **kwargs):
        from django.db import transaction
        from django.db.models import Max

        pub_tt = get_object_or_404(Timetable, id=id, status=Timetable.Status.PUBLISHED)
        with transaction.atomic():
            max_ver = (
                Timetable.objects.filter(
                    semester=pub_tt.semester, academic_year=pub_tt.academic_year
                ).aggregate(Max("version"))["version__max"]
                or 0
            )
            new_draft = Timetable.objects.create(
                semester=pub_tt.semester,
                academic_year=pub_tt.academic_year,
                version=max_ver + 1,
                status=Timetable.Status.DRAFT,
                created_by=request.user,
            )
            slots_to_copy = [
                TimetableSlot(
                    timetable=new_draft,
                    division=s.division,
                    subject=s.subject,
                    teacher=s.teacher,
                    classroom=s.classroom,
                    laboratory=s.laboratory,
                    day=s.day,
                    start_time=s.start_time,
                    end_time=s.end_time,
                    session_type=s.session_type,
                )
                for s in pub_tt.slots.all()
            ]
            if slots_to_copy:
                TimetableSlot.objects.bulk_create(slots_to_copy)
        messages.success(request, f"Created Draft v{new_draft.version} from Published v{pub_tt.version}.")
        return redirect("staff:timetable_detail", id=new_draft.id)


class TimetableWithdrawView(StaffRequiredMixin, View):
    """Withdraw an active PUBLISHED timetable by archiving it without deleting slots/history."""

    def post(self, request, id, *args, **kwargs):
        from django.db import transaction

        pub_tt = get_object_or_404(Timetable, id=id, status=Timetable.Status.PUBLISHED)
        with transaction.atomic():
            pub_tt.status = Timetable.Status.ARCHIVED
            pub_tt.save(update_fields=["status", "updated_at"])
        messages.success(request, f"Withdrew publication for v{pub_tt.version} (archived).")
        return redirect("staff:timetables")


class TimetableBulkDeleteOlderView(StaffRequiredMixin, View):
    """Permanently delete all timetable versions older than the latest 5 for a Semester + Academic Year."""

    def post(self, request, *args, **kwargs):
        from django.db import transaction
        from django.db.models import ProtectedError

        semester_id = request.POST.get("semester_id", "").strip()
        academic_year = request.POST.get("academic_year", "").strip()
        if not semester_id or not academic_year:
            messages.error(request, "Semester and Academic Year are required for bulk cleanup.")
            return redirect("staff:timetables")

        qs = Timetable.objects.filter(
            semester_id=semester_id, academic_year=academic_year
        ).order_by("-created_at", "-version", "-id")
        ids_to_delete = list(qs.values_list("id", flat=True)[5:])
        if not ids_to_delete:
            messages.info(request, "5 or fewer versions exist; no older versions to delete.")
        else:
            try:
                with transaction.atomic():
                    deleted_count, _ = Timetable.objects.filter(id__in=ids_to_delete).delete()
                messages.success(request, f"Deleted {len(ids_to_delete)} older timetable version(s).")
            except ProtectedError:
                messages.error(request, "Cannot delete older versions because one or more are referenced by protected records.")
        return redirect(f"{reverse('staff:timetables')}?history_semester={semester_id}&history_year={academic_year}")


class CurriculumMatrixView(StaffRequiredMixin, View):
    """Unified Semester Curriculum & Bulk Division Teacher Assignment Matrix."""

    template_name = "staff/academic/subjects/curriculum_matrix.html"

    def get(self, request, *args, **kwargs):
        from staff.forms import AcademicYearChoiceField

        programs = Program.objects.select_related("department").all().order_by("name")
        prog_id = request.GET.get("program", "").strip()
        sem_id = request.GET.get("semester", "").strip()
        acad_year = request.GET.get("academic_year", "").strip() or "2026-2027"

        semesters = Semester.objects.select_related("program").all().order_by("program__name", "number")
        if prog_id:
            semesters = semesters.filter(program_id=prog_id)

        selected_sem = None
        if sem_id:
            selected_sem = semesters.filter(id=sem_id).first()
        elif semesters.exists():
            selected_sem = semesters.first()

        divisions = list(Division.objects.filter(semester=selected_sem).order_by("name")) if selected_sem else []
        subjects = list(selected_sem.subjects.all().order_by("code")) if selected_sem else []
        teachers = list(
            TeacherProfile.objects.filter(status=TeacherProfile.Status.ACTIVE)
            .select_related("user")
            .order_by("user__first_name", "user__username")
        )

        ts_map = {}
        if selected_sem and subjects:
            for ts in TeacherSubject.objects.filter(subject__in=subjects).select_related("teacher"):
                ts_map[(ts.subject_id, ts.division_id, ts.academic_year or "")] = ts.teacher_id

        matrix_rows = []
        for subj in subjects:
            cells = []
            for div in divisions:
                tid = (
                    ts_map.get((subj.id, div.id, acad_year))
                    or ts_map.get((subj.id, div.id, ""))
                    or ts_map.get((subj.id, None, ""))
                )
                cells.append({"division": div, "teacher_id": tid})
            matrix_rows.append({"subject": subj, "cells": cells})

        ay_choices = [c[0] for c in AcademicYearChoiceField().choices if c[0]]
        if acad_year not in ay_choices:
            ay_choices.insert(0, acad_year)

        return render(
            request,
            self.template_name,
            {
                "programs": programs,
                "semesters": semesters,
                "selected_sem": selected_sem,
                "divisions": divisions,
                "teachers": teachers,
                "matrix_rows": matrix_rows,
                "current_program": prog_id,
                "current_semester": str(selected_sem.id) if selected_sem else "",
                "current_academic_year": acad_year,
                "academic_years": ay_choices,
            },
        )

    def post(self, request, *args, **kwargs):
        from django.db import transaction

        sem_id = request.POST.get("semester_id", "").strip()
        prog_id = request.POST.get("program_id", "").strip()
        acad_year = request.POST.get("academic_year", "").strip() or None
        selected_sem = get_object_or_404(Semester, id=sem_id)
        divisions = list(Division.objects.filter(semester=selected_sem))
        subjects = list(selected_sem.subjects.all())

        updated = 0
        with transaction.atomic():
            for subj in subjects:
                for div in divisions:
                    t_id = request.POST.get(f"assign_{subj.id}_{div.id}", "").strip()
                    if t_id:
                        TeacherSubject.objects.update_or_create(
                            subject=subj,
                            division=div,
                            academic_year=acad_year,
                            defaults={"teacher_id": t_id},
                        )
                        updated += 1
        messages.success(request, f"Saved {updated} division teacher assignment(s) for {selected_sem}.")
        return redirect(
            f"{reverse('staff:curriculum_matrix')}?program={prog_id}&semester={sem_id}&academic_year={acad_year or ''}"
        )


class TimetableDeleteView(StaffRequiredMixin, View):
    """Permanently delete a regular timetable version and its slots (POST-only)."""

    def post(self, request, id, *args, **kwargs):
        from django.db import transaction
        from django.db.models import ProtectedError

        tt = get_object_or_404(Timetable, id=id)
        label = f"{tt.semester} ({tt.academic_year}) v{tt.version} [{tt.status}]"
        try:
            with transaction.atomic():
                tt.delete()
            messages.success(request, f"Deleted timetable {label}.")
        except ProtectedError:
            messages.error(request, f"Cannot delete {label} because it is referenced by protected records.")
        return redirect("staff:timetables")


class TimetableBulkDeleteOlderView(StaffRequiredMixin, View):
    """Permanently delete all timetable versions older than the latest 5 for a Semester + Academic Year."""

    def post(self, request, *args, **kwargs):
        from django.db import transaction
        from django.db.models import ProtectedError

        semester_id = request.POST.get("semester_id", "").strip()
        academic_year = request.POST.get("academic_year", "").strip()
        if not semester_id or not academic_year:
            messages.error(request, "Semester and Academic Year are required for bulk cleanup.")
            return redirect("staff:timetables")

        qs = Timetable.objects.filter(
            semester_id=semester_id, academic_year=academic_year
        ).order_by("-created_at", "-version", "-id")
        ids_to_delete = list(qs.values_list("id", flat=True)[5:])
        if not ids_to_delete:
            messages.info(request, "5 or fewer versions exist; no older versions to delete.")
        else:
            try:
                with transaction.atomic():
                    deleted_count, _ = Timetable.objects.filter(id__in=ids_to_delete).delete()
                messages.success(request, f"Deleted {len(ids_to_delete)} older timetable version(s).")
            except ProtectedError:
                messages.error(request, "Cannot delete older versions because one or more are referenced by protected records.")
        return redirect(f"{reverse('staff:timetables')}?history_semester={semester_id}&history_year={academic_year}")


class CurriculumMatrixView(StaffRequiredMixin, View):
    """Unified Semester Curriculum & Bulk Division Teacher Assignment Matrix."""

    template_name = "staff/academic/subjects/curriculum_matrix.html"

    def get(self, request, *args, **kwargs):
        from staff.forms import AcademicYearChoiceField

        programs = Program.objects.select_related("department").all().order_by("name")
        prog_id = request.GET.get("program", "").strip()
        sem_id = request.GET.get("semester", "").strip()
        acad_year = request.GET.get("academic_year", "").strip() or "2026-2027"

        semesters = Semester.objects.select_related("program").all().order_by("program__name", "number")
        if prog_id:
            semesters = semesters.filter(program_id=prog_id)

        selected_sem = None
        if sem_id:
            selected_sem = semesters.filter(id=sem_id).first()
        elif semesters.exists():
            selected_sem = semesters.first()

        divisions = list(Division.objects.filter(semester=selected_sem).order_by("name")) if selected_sem else []
        subjects = list(selected_sem.subjects.all().order_by("code")) if selected_sem else []
        teachers = list(
            TeacherProfile.objects.filter(status=TeacherProfile.Status.ACTIVE)
            .select_related("user")
            .order_by("user__first_name", "user__username")
        )

        ts_map = {}
        if selected_sem and subjects:
            for ts in TeacherSubject.objects.filter(subject__in=subjects).select_related("teacher"):
                ts_map[(ts.subject_id, ts.division_id, ts.academic_year or "")] = ts.teacher_id

        matrix_rows = []
        for subj in subjects:
            cells = []
            for div in divisions:
                tid = (
                    ts_map.get((subj.id, div.id, acad_year))
                    or ts_map.get((subj.id, div.id, ""))
                    or ts_map.get((subj.id, None, ""))
                )
                cells.append({"division": div, "teacher_id": tid})
            matrix_rows.append({"subject": subj, "cells": cells})

        ay_choices = [c[0] for c in AcademicYearChoiceField().choices if c[0]]
        if acad_year not in ay_choices:
            ay_choices.insert(0, acad_year)

        return render(
            request,
            self.template_name,
            {
                "programs": programs,
                "semesters": semesters,
                "selected_sem": selected_sem,
                "divisions": divisions,
                "teachers": teachers,
                "matrix_rows": matrix_rows,
                "current_program": prog_id,
                "current_semester": str(selected_sem.id) if selected_sem else "",
                "current_academic_year": acad_year,
                "academic_years": ay_choices,
            },
        )

    def post(self, request, *args, **kwargs):
        from django.db import transaction

        sem_id = request.POST.get("semester_id", "").strip()
        prog_id = request.POST.get("program_id", "").strip()
        acad_year = request.POST.get("academic_year", "").strip() or None
        selected_sem = get_object_or_404(Semester, id=sem_id)
        divisions = list(Division.objects.filter(semester=selected_sem))
        subjects = list(selected_sem.subjects.all())

        updated = 0
        with transaction.atomic():
            for subj in subjects:
                for div in divisions:
                    t_id = request.POST.get(f"assign_{subj.id}_{div.id}", "").strip()
                    if t_id:
                        TeacherSubject.objects.update_or_create(
                            subject=subj,
                            division=div,
                            academic_year=acad_year,
                            defaults={"teacher_id": t_id},
                        )
                        updated += 1
        messages.success(request, f"Saved {updated} division teacher assignment(s) for {selected_sem}.")
        return redirect(
            f"{reverse('staff:curriculum_matrix')}?program={prog_id}&semester={sem_id}&academic_year={acad_year or ''}"
        )


def _teacher_form_context():
    default_designations = [
        "Professor",
        "Associate Professor",
        "Assistant Professor",
        "Lecturer",
        "Visiting Faculty",
        "Head of Department",
    ]
    existing_designations = list(
        TeacherProfile.objects.exclude(designation__isnull=True)
        .exclude(designation__exact="")
        .values_list("designation", flat=True)
        .distinct()
    )
    return {
        "departments": Department.objects.all().order_by("name"),
        "designations": sorted(set(default_designations) | set(existing_designations)),
    }


class TeacherCreateView(StaffRequiredMixin, View):
    """
    Handles creating a new Teacher user account and faculty profile.
    """

    template_name = "staff/teachers/form.html"

    def get(self, request, *args, **kwargs):
        form = TeacherCreateForm()
        return render(
            request,
            self.template_name,
            {"form": form, "is_edit": False, **_teacher_form_context()},
        )

    def post(self, request, *args, **kwargs):
        form = TeacherCreateForm(data=request.POST)
        if form.is_valid():
            teacher = form.save()
            messages.success(request, "Teacher created successfully.")
            return redirect("staff:teacher_detail", id=teacher.id)
        return render(
            request,
            self.template_name,
            {"form": form, "is_edit": False, **_teacher_form_context()},
        )


class TeacherEditView(StaffRequiredMixin, View):
    """
    Handles editing an existing Teacher profile and user details.
    """

    template_name = "staff/teachers/form.html"

    def _assignment_context(self, teacher, submitted_json=None, assignment_errors=None):
        if submitted_json is not None:
            assignments_data = submitted_json
        else:
            assignments_data = [
                {
                    "id": str(ts.id),
                    "subject_id": str(ts.subject_id),
                    "division_id": str(ts.division_id) if ts.division_id else "",
                    "academic_year": ts.academic_year or "",
                }
                for ts in TeacherSubject.objects.filter(teacher=teacher).select_related("subject", "division").order_by("subject__code")
            ]
        return {
            "assignments_json": assignments_data,
            "assignment_subjects": Subject.objects.select_related("program").all().order_by("code"),
            "assignment_divisions": Division.objects.select_related("semester", "semester__program").all().order_by("semester__program__name", "semester__number", "name"),
            "assignment_errors": assignment_errors or [],
        }

    def get(self, request, id, *args, **kwargs):
        teacher = get_object_or_404(
            TeacherProfile.objects.select_related("user", "department"), id=id
        )
        form = TeacherEditForm(teacher=teacher)
        return render(
            request,
            self.template_name,
            {"form": form, "teacher": teacher, "is_edit": True, **_teacher_form_context(), **self._assignment_context(teacher)},
        )

    def post(self, request, id, *args, **kwargs):
        import json
        from django.db import transaction

        teacher = get_object_or_404(
            TeacherProfile.objects.select_related("user", "department"), id=id
        )
        form = TeacherEditForm(teacher=teacher, data=request.POST)
        raw_assignments = request.POST.get("assignments_json")
        submitted_assignments = None
        assignment_errors = []

        if raw_assignments is not None and raw_assignments.strip() != "":
            try:
                submitted_assignments = json.loads(raw_assignments)
            except (ValueError, TypeError):
                assignment_errors.append("Invalid subject assignments payload.")

        if form.is_valid() and not assignment_errors:
            try:
                with transaction.atomic():
                    teacher = form.save()
                    if submitted_assignments is not None:
                        kept_ids = []
                        for idx, item in enumerate(submitted_assignments):
                            ts_id = item.get("id") or None
                            instance = None
                            if ts_id:
                                instance = TeacherSubject.objects.filter(id=ts_id, teacher=teacher).first()
                                if not instance:
                                    assignment_errors.append(f"Row {idx + 1}: Assignment does not belong to this teacher.")
                                    raise ValueError("Assignment ownership error")
                            ts_form = TeacherSubjectForm(
                                data={
                                    "teacher": str(teacher.id),
                                    "subject": item.get("subject_id") or "",
                                    "division": item.get("division_id") or "",
                                    "academic_year": (item.get("academic_year") or "").strip(),
                                    "priority": item.get("priority") or (instance.priority if instance else 1),
                                },
                                teacher=teacher,
                                instance=instance,
                            )
                            if ts_form.is_valid():
                                saved_ts = ts_form.save()
                                kept_ids.append(saved_ts.id)
                            else:
                                for fld, errs in ts_form.errors.items():
                                    assignment_errors.append(f"Row {idx + 1} ({fld}): {' '.join(errs)}")
                                raise ValueError("Assignment validation error")
                        TeacherSubject.objects.filter(teacher=teacher).exclude(id__in=kept_ids).delete()
                messages.success(request, "Teacher updated successfully.")
                return redirect("staff:teacher_detail", id=teacher.id)
            except ValueError:
                pass

        return render(
            request,
            self.template_name,
            {
                "form": form,
                "teacher": teacher,
                "is_edit": True,
                **_teacher_form_context(),
                **self._assignment_context(teacher, submitted_json=submitted_assignments, assignment_errors=assignment_errors),
            },
        )


class TeacherDetailView(StaffRequiredMixin, View):
    """
    Renders detailed profile, assigned subjects, weekly availability, and recent leave requests for a teacher.
    """

    template_name = "staff/teachers/detail.html"

    def get(self, request, id, *args, **kwargs):
        teacher = get_object_or_404(
            TeacherProfile.objects.select_related("user", "department"), id=id
        )
        assigned_subjects = (
            TeacherSubject.objects.filter(teacher=teacher)
            .select_related("subject", "subject__program")
            .order_by("priority", "created_at")
        )
        availabilities = (
            TeacherAvailability.objects.filter(teacher=teacher)
            .order_by("day", "start_time")
        )
        leaves = (
            TeacherLeave.objects.filter(teacher=teacher)
            .order_by("-created_at")[:10]
        )

        context = {
            "teacher": teacher,
            "assigned_subjects": assigned_subjects,
            "availabilities": availabilities,
            "leaves": leaves,
        }
        from django.utils.http import url_has_allowed_host_and_scheme
        next_url = request.GET.get("next", "").strip()
        if next_url and url_has_allowed_host_and_scheme(next_url, allowed_hosts={request.get_host()}):
            context["back_url"] = next_url
        else:
            context["back_url"] = reverse("staff:timetables")
        context["departments"] = Department.objects.all().order_by("name")
        context["programs"] = Program.objects.select_related("department").all().order_by("name")
        sem_subjects_map = {}
        for sem_obj in Semester.objects.prefetch_related("subjects").all():
            sem_subjects_map[str(sem_obj.id)] = [
                {
                    "id": str(subj.id),
                    "code": subj.code,
                    "name": subj.name,
                    "subject_type": subj.type,
                    "weekly_lectures": subj.weekly_lectures,
                    "weekly_practicals": subj.weekly_practicals,
                    "duration_minutes": subj.duration_minutes,
                    "practical_duration_minutes": subj.practical_duration_minutes or 120,
                }
                for subj in sem_obj.subjects.all().order_by("code")
            ]
        prog_subjects_map = {}
        for subj in Subject.objects.all().order_by("code"):
            prog_subjects_map.setdefault(str(subj.program_id), []).append({
                "id": str(subj.id),
                "code": subj.code,
                "name": subj.name,
            })
        teachers_list = [
            {"id": str(t.id), "name": t.user.get_full_name() or t.user.username, "code": t.employee_code}
            for t in TeacherProfile.objects.select_related("user").filter(status=TeacherProfile.Status.ACTIVE).order_by("user__first_name", "user__last_name")
        ]
        ts_map = {}
        sem_ts_map = {}
        for ts in TeacherSubject.objects.filter(division__isnull=False).select_related("division", "subject", "teacher"):
            key = f"{ts.division_id}|{ts.academic_year or ''}"
            ts_map.setdefault(key, {})[str(ts.subject_id)] = str(ts.teacher_id)
            if ts.division.semester_id:
                sem_ts_map.setdefault(str(ts.division.semester_id), {})[str(ts.subject_id)] = str(ts.teacher_id)

        context["spreadsheet_data"] = {
            "departments": [
                {"id": str(d.id), "name": d.name, "code": d.code}
                for d in Department.objects.all().order_by("name")
            ],
            "programs": [
                {
                    "id": str(p.id),
                    "name": p.name,
                    "code": p.code,
                    "department_id": str(p.department_id),
                    "duration_years": p.duration_years,
                }
                for p in Program.objects.select_related("department").all().order_by("name")
            ],
            "semesters": [
                {
                    "id": str(s.id),
                    "number": s.number,
                    "program_id": str(s.program_id),
                    "academic_year": s.academic_year,
                }
                for s in Semester.objects.select_related("program").all().order_by("program__name", "number")
            ],
            "divisions": [
                {
                    "id": str(div.id),
                    "name": div.name,
                    "semester_id": str(div.semester_id),
                    "capacity": div.capacity,
                }
                for div in Division.objects.select_related("semester", "semester__program").all().order_by(
                    "semester__program__name", "semester__number", "name"
                )
            ],
            "semester_subjects": sem_subjects_map,
            "program_subjects": prog_subjects_map,
            "teachers": teachers_list,
            "teacher_subjects": ts_map,
            "semester_teacher_subjects": sem_ts_map,
        }
        return render(request, self.template_name, context)


class TimetableCreateDraftView(StaffRequiredMixin, View):
    """Create a new editable DRAFT timetable by cloning a PUBLISHED timetable's slots."""

    def post(self, request, id, *args, **kwargs):
        from django.db import transaction
        from django.db.models import Max

        pub_tt = get_object_or_404(Timetable, id=id, status=Timetable.Status.PUBLISHED)
        with transaction.atomic():
            max_ver = (
                Timetable.objects.filter(
                    semester=pub_tt.semester, academic_year=pub_tt.academic_year
                ).aggregate(Max("version"))["version__max"]
                or 0
            )
            new_draft = Timetable.objects.create(
                semester=pub_tt.semester,
                academic_year=pub_tt.academic_year,
                version=max_ver + 1,
                status=Timetable.Status.DRAFT,
                created_by=request.user,
            )
            slots_to_copy = [
                TimetableSlot(
                    timetable=new_draft,
                    division=s.division,
                    subject=s.subject,
                    teacher=s.teacher,
                    classroom=s.classroom,
                    laboratory=s.laboratory,
                    day=s.day,
                    start_time=s.start_time,
                    end_time=s.end_time,
                    session_type=s.session_type,
                )
                for s in pub_tt.slots.all()
            ]
            if slots_to_copy:
                TimetableSlot.objects.bulk_create(slots_to_copy)
        messages.success(request, f"Created Draft v{new_draft.version} from Published v{pub_tt.version}.")
        return redirect("staff:timetable_detail", id=new_draft.id)


class TimetableWithdrawView(StaffRequiredMixin, View):
    """Withdraw an active PUBLISHED timetable by archiving it without deleting slots/history."""

    def post(self, request, id, *args, **kwargs):
        from django.db import transaction

        pub_tt = get_object_or_404(Timetable, id=id, status=Timetable.Status.PUBLISHED)
        with transaction.atomic():
            pub_tt.status = Timetable.Status.ARCHIVED
            pub_tt.save(update_fields=["status", "updated_at"])
        messages.success(request, f"Withdrew publication for v{pub_tt.version} (archived).")
        return redirect("staff:timetables")


class TimetableBulkDeleteOlderView(StaffRequiredMixin, View):
    """Permanently delete all timetable versions older than the latest 5 for a Semester + Academic Year."""

    def post(self, request, *args, **kwargs):
        from django.db import transaction
        from django.db.models import ProtectedError

        semester_id = request.POST.get("semester_id", "").strip()
        academic_year = request.POST.get("academic_year", "").strip()
        if not semester_id or not academic_year:
            messages.error(request, "Semester and Academic Year are required for bulk cleanup.")
            return redirect("staff:timetables")

        qs = Timetable.objects.filter(
            semester_id=semester_id, academic_year=academic_year
        ).order_by("-created_at", "-version", "-id")
        ids_to_delete = list(qs.values_list("id", flat=True)[5:])
        if not ids_to_delete:
            messages.info(request, "5 or fewer versions exist; no older versions to delete.")
        else:
            try:
                with transaction.atomic():
                    deleted_count, _ = Timetable.objects.filter(id__in=ids_to_delete).delete()
                messages.success(request, f"Deleted {len(ids_to_delete)} older timetable version(s).")
            except ProtectedError:
                messages.error(request, "Cannot delete older versions because one or more are referenced by protected records.")
        return redirect(f"{reverse('staff:timetables')}?history_semester={semester_id}&history_year={academic_year}")


class CurriculumMatrixView(StaffRequiredMixin, View):
    """Unified Semester Curriculum & Bulk Division Teacher Assignment Matrix."""

    template_name = "staff/academic/subjects/curriculum_matrix.html"

    def get(self, request, *args, **kwargs):
        from staff.forms import AcademicYearChoiceField

        programs = Program.objects.select_related("department").all().order_by("name")
        prog_id = request.GET.get("program", "").strip()
        sem_id = request.GET.get("semester", "").strip()
        acad_year = request.GET.get("academic_year", "").strip() or "2026-2027"

        semesters = Semester.objects.select_related("program").all().order_by("program__name", "number")
        if prog_id:
            semesters = semesters.filter(program_id=prog_id)

        selected_sem = None
        if sem_id:
            selected_sem = semesters.filter(id=sem_id).first()
        elif semesters.exists():
            selected_sem = semesters.first()

        divisions = list(Division.objects.filter(semester=selected_sem).order_by("name")) if selected_sem else []
        subjects = list(selected_sem.subjects.all().order_by("code")) if selected_sem else []
        teachers = list(
            TeacherProfile.objects.filter(status=TeacherProfile.Status.ACTIVE)
            .select_related("user")
            .order_by("user__first_name", "user__username")
        )

        ts_map = {}
        if selected_sem and subjects:
            for ts in TeacherSubject.objects.filter(subject__in=subjects).select_related("teacher"):
                ts_map[(ts.subject_id, ts.division_id, ts.academic_year or "")] = ts.teacher_id

        matrix_rows = []
        for subj in subjects:
            cells = []
            for div in divisions:
                tid = (
                    ts_map.get((subj.id, div.id, acad_year))
                    or ts_map.get((subj.id, div.id, ""))
                    or ts_map.get((subj.id, None, ""))
                )
                cells.append({"division": div, "teacher_id": tid})
            matrix_rows.append({"subject": subj, "cells": cells})

        ay_choices = [c[0] for c in AcademicYearChoiceField().choices if c[0]]
        if acad_year not in ay_choices:
            ay_choices.insert(0, acad_year)

        return render(
            request,
            self.template_name,
            {
                "programs": programs,
                "semesters": semesters,
                "selected_sem": selected_sem,
                "divisions": divisions,
                "teachers": teachers,
                "matrix_rows": matrix_rows,
                "current_program": prog_id,
                "current_semester": str(selected_sem.id) if selected_sem else "",
                "current_academic_year": acad_year,
                "academic_years": ay_choices,
            },
        )

    def post(self, request, *args, **kwargs):
        from django.db import transaction

        sem_id = request.POST.get("semester_id", "").strip()
        prog_id = request.POST.get("program_id", "").strip()
        acad_year = request.POST.get("academic_year", "").strip() or None
        selected_sem = get_object_or_404(Semester, id=sem_id)
        divisions = list(Division.objects.filter(semester=selected_sem))
        subjects = list(selected_sem.subjects.all())

        updated = 0
        with transaction.atomic():
            for subj in subjects:
                for div in divisions:
                    t_id = request.POST.get(f"assign_{subj.id}_{div.id}", "").strip()
                    if t_id:
                        TeacherSubject.objects.update_or_create(
                            subject=subj,
                            division=div,
                            academic_year=acad_year,
                            defaults={"teacher_id": t_id},
                        )
                        updated += 1
        messages.success(request, f"Saved {updated} division teacher assignment(s) for {selected_sem}.")
        return redirect(
            f"{reverse('staff:curriculum_matrix')}?program={prog_id}&semester={sem_id}&academic_year={acad_year or ''}"
        )


class TimetableDeleteView(StaffRequiredMixin, View):
    """Permanently delete a regular timetable version and its slots (POST-only)."""

    def post(self, request, id, *args, **kwargs):
        from django.db import transaction
        from django.db.models import ProtectedError

        tt = get_object_or_404(Timetable, id=id)
        label = f"{tt.semester} ({tt.academic_year}) v{tt.version} [{tt.status}]"
        try:
            with transaction.atomic():
                tt.delete()
            messages.success(request, f"Deleted timetable {label}.")
        except ProtectedError:
            messages.error(request, f"Cannot delete {label} because it is referenced by protected records.")
        return redirect("staff:timetables")


class TimetableBulkDeleteOlderView(StaffRequiredMixin, View):
    """Permanently delete all timetable versions older than the latest 5 for a Semester + Academic Year."""

    def post(self, request, *args, **kwargs):
        from django.db import transaction
        from django.db.models import ProtectedError

        semester_id = request.POST.get("semester_id", "").strip()
        academic_year = request.POST.get("academic_year", "").strip()
        if not semester_id or not academic_year:
            messages.error(request, "Semester and Academic Year are required for bulk cleanup.")
            return redirect("staff:timetables")

        qs = Timetable.objects.filter(
            semester_id=semester_id, academic_year=academic_year
        ).order_by("-created_at", "-version", "-id")
        ids_to_delete = list(qs.values_list("id", flat=True)[5:])
        if not ids_to_delete:
            messages.info(request, "5 or fewer versions exist; no older versions to delete.")
        else:
            try:
                with transaction.atomic():
                    deleted_count, _ = Timetable.objects.filter(id__in=ids_to_delete).delete()
                messages.success(request, f"Deleted {len(ids_to_delete)} older timetable version(s).")
            except ProtectedError:
                messages.error(request, "Cannot delete older versions because one or more are referenced by protected records.")
        return redirect(f"{reverse('staff:timetables')}?history_semester={semester_id}&history_year={academic_year}")


class CurriculumMatrixView(StaffRequiredMixin, View):
    """Unified Semester Curriculum & Bulk Division Teacher Assignment Matrix."""

    template_name = "staff/academic/subjects/curriculum_matrix.html"

    def get(self, request, *args, **kwargs):
        from staff.forms import AcademicYearChoiceField

        programs = Program.objects.select_related("department").all().order_by("name")
        prog_id = request.GET.get("program", "").strip()
        sem_id = request.GET.get("semester", "").strip()
        acad_year = request.GET.get("academic_year", "").strip() or "2026-2027"

        semesters = Semester.objects.select_related("program").all().order_by("program__name", "number")
        if prog_id:
            semesters = semesters.filter(program_id=prog_id)

        selected_sem = None
        if sem_id:
            selected_sem = semesters.filter(id=sem_id).first()
        elif semesters.exists():
            selected_sem = semesters.first()

        divisions = list(Division.objects.filter(semester=selected_sem).order_by("name")) if selected_sem else []
        subjects = list(selected_sem.subjects.all().order_by("code")) if selected_sem else []
        teachers = list(
            TeacherProfile.objects.filter(status=TeacherProfile.Status.ACTIVE)
            .select_related("user")
            .order_by("user__first_name", "user__username")
        )

        ts_map = {}
        if selected_sem and subjects:
            for ts in TeacherSubject.objects.filter(subject__in=subjects).select_related("teacher"):
                ts_map[(ts.subject_id, ts.division_id, ts.academic_year or "")] = ts.teacher_id

        matrix_rows = []
        for subj in subjects:
            cells = []
            for div in divisions:
                tid = (
                    ts_map.get((subj.id, div.id, acad_year))
                    or ts_map.get((subj.id, div.id, ""))
                    or ts_map.get((subj.id, None, ""))
                )
                cells.append({"division": div, "teacher_id": tid})
            matrix_rows.append({"subject": subj, "cells": cells})

        ay_choices = [c[0] for c in AcademicYearChoiceField().choices if c[0]]
        if acad_year not in ay_choices:
            ay_choices.insert(0, acad_year)

        return render(
            request,
            self.template_name,
            {
                "programs": programs,
                "semesters": semesters,
                "selected_sem": selected_sem,
                "divisions": divisions,
                "teachers": teachers,
                "matrix_rows": matrix_rows,
                "current_program": prog_id,
                "current_semester": str(selected_sem.id) if selected_sem else "",
                "current_academic_year": acad_year,
                "academic_years": ay_choices,
            },
        )

    def post(self, request, *args, **kwargs):
        from django.db import transaction

        sem_id = request.POST.get("semester_id", "").strip()
        prog_id = request.POST.get("program_id", "").strip()
        acad_year = request.POST.get("academic_year", "").strip() or None
        selected_sem = get_object_or_404(Semester, id=sem_id)
        divisions = list(Division.objects.filter(semester=selected_sem))
        subjects = list(selected_sem.subjects.all())

        updated = 0
        with transaction.atomic():
            for subj in subjects:
                for div in divisions:
                    t_id = request.POST.get(f"assign_{subj.id}_{div.id}", "").strip()
                    if t_id:
                        TeacherSubject.objects.update_or_create(
                            subject=subj,
                            division=div,
                            academic_year=acad_year,
                            defaults={"teacher_id": t_id},
                        )
                        updated += 1
        messages.success(request, f"Saved {updated} division teacher assignment(s) for {selected_sem}.")
        return redirect(
            f"{reverse('staff:curriculum_matrix')}?program={prog_id}&semester={sem_id}&academic_year={acad_year or ''}"
        )


class TeacherToggleStatusView(StaffRequiredMixin, View):
    """
    Handles activating or deactivating a teacher profile via POST only.
    """

    def post(self, request, id, *args, **kwargs):
        teacher = get_object_or_404(
            TeacherProfile.objects.select_related("user"), id=id
        )
        if teacher.status == TeacherProfile.Status.ACTIVE:
            teacher.status = TeacherProfile.Status.INACTIVE
            teacher.user.is_active = False
            teacher.save(update_fields=["status"])
            teacher.user.save(update_fields=["is_active"])
            messages.success(request, "Teacher deactivated successfully.")
        else:
            teacher.status = TeacherProfile.Status.ACTIVE
            teacher.user.is_active = True
            teacher.save(update_fields=["status"])
            teacher.user.save(update_fields=["is_active"])
            messages.success(request, "Teacher activated successfully.")

        next_url = request.POST.get("next") or request.META.get("HTTP_REFERER")
        if next_url and url_has_allowed_host_and_scheme(
            next_url, allowed_hosts={request.get_host()}
        ):
            return redirect(next_url)
        return redirect("staff:teacher_detail", id=teacher.id)

    def get(self, request, id, *args, **kwargs):
        messages.error(request, "Status change requires a valid POST request.")
        return redirect("staff:teacher_detail", id=id)


# ==================== STUDENT MANAGEMENT VIEWS ====================


class StudentListView(StaffRequiredMixin, View):
    """
    Staff Web Student Directory:
    List, search, filter, and paginate student accounts.
    """

    template_name = "staff/students/list.html"

    def get(self, request, *args, **kwargs):
        queryset = (
            StudentProfile.objects.select_related("user", "division", "division__semester", "division__semester__program")
            .order_by("division__name", "roll_number")
        )

        # Search filter
        q = request.GET.get("q", "").strip()
        if q:
            queryset = queryset.filter(
                Q(user__first_name__icontains=q)
                | Q(user__last_name__icontains=q)
                | Q(user__username__icontains=q)
                | Q(user__email__icontains=q)
                | Q(student_code__icontains=q)
                | Q(roll_number__icontains=q)
            )

        # Division filter
        div_id = request.GET.get("division", "").strip()
        if div_id:
            queryset = queryset.filter(division_id=div_id)

        # Status filter
        status = request.GET.get("status", "").strip().upper()
        if status in [s[0] for s in StudentProfile.Status.choices]:
            queryset = queryset.filter(status=status)

        # Admission Year filter
        admission_year = request.GET.get("admission_year", "").strip()
        if admission_year and admission_year.isdigit():
            queryset = queryset.filter(admission_year=int(admission_year))

        # Statistics
        total_students_count = StudentProfile.objects.count()
        active_students_count = StudentProfile.objects.filter(
            status=StudentProfile.Status.ACTIVE
        ).count()
        inactive_students_count = StudentProfile.objects.filter(
            status=StudentProfile.Status.INACTIVE
        ).count()

        # Pagination (20 per page)
        paginator = Paginator(queryset, 20)
        page_number = request.GET.get("page", 1)
        page_obj = paginator.get_page(page_number)

        # Query string preservation for pagination links
        query_params = request.GET.copy()
        if "page" in query_params:
            query_params.pop("page")
        preserved_querystring = query_params.urlencode()

        divisions = Division.objects.select_related("semester", "semester__program").order_by("name")

        admission_years = (
            StudentProfile.objects.values_list("admission_year", flat=True)
            .distinct()
            .order_by("-admission_year")
        )

        context = {
            "students": page_obj,
            "page_obj": page_obj,
            "paginator": paginator,
            "q": q,
            "current_division": div_id,
            "current_status": status,
            "current_admission_year": admission_year,
            "divisions": divisions,
            "admission_years": admission_years,
            "status_choices": StudentProfile.Status.choices,
            "total_students_count": total_students_count,
            "active_students_count": active_students_count,
            "inactive_students_count": inactive_students_count,
            "preserved_querystring": preserved_querystring,
        }
        from django.utils.http import url_has_allowed_host_and_scheme
        next_url = request.GET.get("next", "").strip()
        if next_url and url_has_allowed_host_and_scheme(next_url, allowed_hosts={request.get_host()}):
            context["back_url"] = next_url
        else:
            context["back_url"] = reverse("staff:timetables")
        context["departments"] = Department.objects.all().order_by("name")
        context["programs"] = Program.objects.select_related("department").all().order_by("name")
        sem_subjects_map = {}
        for sem_obj in Semester.objects.prefetch_related("subjects").all():
            sem_subjects_map[str(sem_obj.id)] = [
                {
                    "id": str(subj.id),
                    "code": subj.code,
                    "name": subj.name,
                    "subject_type": subj.type,
                    "weekly_lectures": subj.weekly_lectures,
                    "weekly_practicals": subj.weekly_practicals,
                    "duration_minutes": subj.duration_minutes,
                    "practical_duration_minutes": subj.practical_duration_minutes or 120,
                }
                for subj in sem_obj.subjects.all().order_by("code")
            ]
        prog_subjects_map = {}
        for subj in Subject.objects.all().order_by("code"):
            prog_subjects_map.setdefault(str(subj.program_id), []).append({
                "id": str(subj.id),
                "code": subj.code,
                "name": subj.name,
            })
        teachers_list = [
            {"id": str(t.id), "name": t.user.get_full_name() or t.user.username, "code": t.employee_code}
            for t in TeacherProfile.objects.select_related("user").filter(status=TeacherProfile.Status.ACTIVE).order_by("user__first_name", "user__last_name")
        ]
        ts_map = {}
        sem_ts_map = {}
        for ts in TeacherSubject.objects.filter(division__isnull=False).select_related("division", "subject", "teacher"):
            key = f"{ts.division_id}|{ts.academic_year or ''}"
            ts_map.setdefault(key, {})[str(ts.subject_id)] = str(ts.teacher_id)
            if ts.division.semester_id:
                sem_ts_map.setdefault(str(ts.division.semester_id), {})[str(ts.subject_id)] = str(ts.teacher_id)

        context["spreadsheet_data"] = {
            "departments": [
                {"id": str(d.id), "name": d.name, "code": d.code}
                for d in Department.objects.all().order_by("name")
            ],
            "programs": [
                {
                    "id": str(p.id),
                    "name": p.name,
                    "code": p.code,
                    "department_id": str(p.department_id),
                    "duration_years": p.duration_years,
                }
                for p in Program.objects.select_related("department").all().order_by("name")
            ],
            "semesters": [
                {
                    "id": str(s.id),
                    "number": s.number,
                    "program_id": str(s.program_id),
                    "academic_year": s.academic_year,
                }
                for s in Semester.objects.select_related("program").all().order_by("program__name", "number")
            ],
            "divisions": [
                {
                    "id": str(div.id),
                    "name": div.name,
                    "semester_id": str(div.semester_id),
                    "capacity": div.capacity,
                }
                for div in Division.objects.select_related("semester", "semester__program").all().order_by(
                    "semester__program__name", "semester__number", "name"
                )
            ],
            "semester_subjects": sem_subjects_map,
            "program_subjects": prog_subjects_map,
            "teachers": teachers_list,
            "teacher_subjects": ts_map,
            "semester_teacher_subjects": sem_ts_map,
        }
        return render(request, self.template_name, context)


class TimetableCreateDraftView(StaffRequiredMixin, View):
    """Create a new editable DRAFT timetable by cloning a PUBLISHED timetable's slots."""

    def post(self, request, id, *args, **kwargs):
        from django.db import transaction
        from django.db.models import Max

        pub_tt = get_object_or_404(Timetable, id=id, status=Timetable.Status.PUBLISHED)
        with transaction.atomic():
            max_ver = (
                Timetable.objects.filter(
                    semester=pub_tt.semester, academic_year=pub_tt.academic_year
                ).aggregate(Max("version"))["version__max"]
                or 0
            )
            new_draft = Timetable.objects.create(
                semester=pub_tt.semester,
                academic_year=pub_tt.academic_year,
                version=max_ver + 1,
                status=Timetable.Status.DRAFT,
                created_by=request.user,
            )
            slots_to_copy = [
                TimetableSlot(
                    timetable=new_draft,
                    division=s.division,
                    subject=s.subject,
                    teacher=s.teacher,
                    classroom=s.classroom,
                    laboratory=s.laboratory,
                    day=s.day,
                    start_time=s.start_time,
                    end_time=s.end_time,
                    session_type=s.session_type,
                )
                for s in pub_tt.slots.all()
            ]
            if slots_to_copy:
                TimetableSlot.objects.bulk_create(slots_to_copy)
        messages.success(request, f"Created Draft v{new_draft.version} from Published v{pub_tt.version}.")
        return redirect("staff:timetable_detail", id=new_draft.id)


class TimetableWithdrawView(StaffRequiredMixin, View):
    """Withdraw an active PUBLISHED timetable by archiving it without deleting slots/history."""

    def post(self, request, id, *args, **kwargs):
        from django.db import transaction

        pub_tt = get_object_or_404(Timetable, id=id, status=Timetable.Status.PUBLISHED)
        with transaction.atomic():
            pub_tt.status = Timetable.Status.ARCHIVED
            pub_tt.save(update_fields=["status", "updated_at"])
        messages.success(request, f"Withdrew publication for v{pub_tt.version} (archived).")
        return redirect("staff:timetables")


class TimetableBulkDeleteOlderView(StaffRequiredMixin, View):
    """Permanently delete all timetable versions older than the latest 5 for a Semester + Academic Year."""

    def post(self, request, *args, **kwargs):
        from django.db import transaction
        from django.db.models import ProtectedError

        semester_id = request.POST.get("semester_id", "").strip()
        academic_year = request.POST.get("academic_year", "").strip()
        if not semester_id or not academic_year:
            messages.error(request, "Semester and Academic Year are required for bulk cleanup.")
            return redirect("staff:timetables")

        qs = Timetable.objects.filter(
            semester_id=semester_id, academic_year=academic_year
        ).order_by("-created_at", "-version", "-id")
        ids_to_delete = list(qs.values_list("id", flat=True)[5:])
        if not ids_to_delete:
            messages.info(request, "5 or fewer versions exist; no older versions to delete.")
        else:
            try:
                with transaction.atomic():
                    deleted_count, _ = Timetable.objects.filter(id__in=ids_to_delete).delete()
                messages.success(request, f"Deleted {len(ids_to_delete)} older timetable version(s).")
            except ProtectedError:
                messages.error(request, "Cannot delete older versions because one or more are referenced by protected records.")
        return redirect(f"{reverse('staff:timetables')}?history_semester={semester_id}&history_year={academic_year}")


class CurriculumMatrixView(StaffRequiredMixin, View):
    """Unified Semester Curriculum & Bulk Division Teacher Assignment Matrix."""

    template_name = "staff/academic/subjects/curriculum_matrix.html"

    def get(self, request, *args, **kwargs):
        from staff.forms import AcademicYearChoiceField

        programs = Program.objects.select_related("department").all().order_by("name")
        prog_id = request.GET.get("program", "").strip()
        sem_id = request.GET.get("semester", "").strip()
        acad_year = request.GET.get("academic_year", "").strip() or "2026-2027"

        semesters = Semester.objects.select_related("program").all().order_by("program__name", "number")
        if prog_id:
            semesters = semesters.filter(program_id=prog_id)

        selected_sem = None
        if sem_id:
            selected_sem = semesters.filter(id=sem_id).first()
        elif semesters.exists():
            selected_sem = semesters.first()

        divisions = list(Division.objects.filter(semester=selected_sem).order_by("name")) if selected_sem else []
        subjects = list(selected_sem.subjects.all().order_by("code")) if selected_sem else []
        teachers = list(
            TeacherProfile.objects.filter(status=TeacherProfile.Status.ACTIVE)
            .select_related("user")
            .order_by("user__first_name", "user__username")
        )

        ts_map = {}
        if selected_sem and subjects:
            for ts in TeacherSubject.objects.filter(subject__in=subjects).select_related("teacher"):
                ts_map[(ts.subject_id, ts.division_id, ts.academic_year or "")] = ts.teacher_id

        matrix_rows = []
        for subj in subjects:
            cells = []
            for div in divisions:
                tid = (
                    ts_map.get((subj.id, div.id, acad_year))
                    or ts_map.get((subj.id, div.id, ""))
                    or ts_map.get((subj.id, None, ""))
                )
                cells.append({"division": div, "teacher_id": tid})
            matrix_rows.append({"subject": subj, "cells": cells})

        ay_choices = [c[0] for c in AcademicYearChoiceField().choices if c[0]]
        if acad_year not in ay_choices:
            ay_choices.insert(0, acad_year)

        return render(
            request,
            self.template_name,
            {
                "programs": programs,
                "semesters": semesters,
                "selected_sem": selected_sem,
                "divisions": divisions,
                "teachers": teachers,
                "matrix_rows": matrix_rows,
                "current_program": prog_id,
                "current_semester": str(selected_sem.id) if selected_sem else "",
                "current_academic_year": acad_year,
                "academic_years": ay_choices,
            },
        )

    def post(self, request, *args, **kwargs):
        from django.db import transaction

        sem_id = request.POST.get("semester_id", "").strip()
        prog_id = request.POST.get("program_id", "").strip()
        acad_year = request.POST.get("academic_year", "").strip() or None
        selected_sem = get_object_or_404(Semester, id=sem_id)
        divisions = list(Division.objects.filter(semester=selected_sem))
        subjects = list(selected_sem.subjects.all())

        updated = 0
        with transaction.atomic():
            for subj in subjects:
                for div in divisions:
                    t_id = request.POST.get(f"assign_{subj.id}_{div.id}", "").strip()
                    if t_id:
                        TeacherSubject.objects.update_or_create(
                            subject=subj,
                            division=div,
                            academic_year=acad_year,
                            defaults={"teacher_id": t_id},
                        )
                        updated += 1
        messages.success(request, f"Saved {updated} division teacher assignment(s) for {selected_sem}.")
        return redirect(
            f"{reverse('staff:curriculum_matrix')}?program={prog_id}&semester={sem_id}&academic_year={acad_year or ''}"
        )


class TimetableDeleteView(StaffRequiredMixin, View):
    """Permanently delete a regular timetable version and its slots (POST-only)."""

    def post(self, request, id, *args, **kwargs):
        from django.db import transaction
        from django.db.models import ProtectedError

        tt = get_object_or_404(Timetable, id=id)
        label = f"{tt.semester} ({tt.academic_year}) v{tt.version} [{tt.status}]"
        try:
            with transaction.atomic():
                tt.delete()
            messages.success(request, f"Deleted timetable {label}.")
        except ProtectedError:
            messages.error(request, f"Cannot delete {label} because it is referenced by protected records.")
        return redirect("staff:timetables")


class TimetableBulkDeleteOlderView(StaffRequiredMixin, View):
    """Permanently delete all timetable versions older than the latest 5 for a Semester + Academic Year."""

    def post(self, request, *args, **kwargs):
        from django.db import transaction
        from django.db.models import ProtectedError

        semester_id = request.POST.get("semester_id", "").strip()
        academic_year = request.POST.get("academic_year", "").strip()
        if not semester_id or not academic_year:
            messages.error(request, "Semester and Academic Year are required for bulk cleanup.")
            return redirect("staff:timetables")

        qs = Timetable.objects.filter(
            semester_id=semester_id, academic_year=academic_year
        ).order_by("-created_at", "-version", "-id")
        ids_to_delete = list(qs.values_list("id", flat=True)[5:])
        if not ids_to_delete:
            messages.info(request, "5 or fewer versions exist; no older versions to delete.")
        else:
            try:
                with transaction.atomic():
                    deleted_count, _ = Timetable.objects.filter(id__in=ids_to_delete).delete()
                messages.success(request, f"Deleted {len(ids_to_delete)} older timetable version(s).")
            except ProtectedError:
                messages.error(request, "Cannot delete older versions because one or more are referenced by protected records.")
        return redirect(f"{reverse('staff:timetables')}?history_semester={semester_id}&history_year={academic_year}")


class CurriculumMatrixView(StaffRequiredMixin, View):
    """Unified Semester Curriculum & Bulk Division Teacher Assignment Matrix."""

    template_name = "staff/academic/subjects/curriculum_matrix.html"

    def get(self, request, *args, **kwargs):
        from staff.forms import AcademicYearChoiceField

        programs = Program.objects.select_related("department").all().order_by("name")
        prog_id = request.GET.get("program", "").strip()
        sem_id = request.GET.get("semester", "").strip()
        acad_year = request.GET.get("academic_year", "").strip() or "2026-2027"

        semesters = Semester.objects.select_related("program").all().order_by("program__name", "number")
        if prog_id:
            semesters = semesters.filter(program_id=prog_id)

        selected_sem = None
        if sem_id:
            selected_sem = semesters.filter(id=sem_id).first()
        elif semesters.exists():
            selected_sem = semesters.first()

        divisions = list(Division.objects.filter(semester=selected_sem).order_by("name")) if selected_sem else []
        subjects = list(selected_sem.subjects.all().order_by("code")) if selected_sem else []
        teachers = list(
            TeacherProfile.objects.filter(status=TeacherProfile.Status.ACTIVE)
            .select_related("user")
            .order_by("user__first_name", "user__username")
        )

        ts_map = {}
        if selected_sem and subjects:
            for ts in TeacherSubject.objects.filter(subject__in=subjects).select_related("teacher"):
                ts_map[(ts.subject_id, ts.division_id, ts.academic_year or "")] = ts.teacher_id

        matrix_rows = []
        for subj in subjects:
            cells = []
            for div in divisions:
                tid = (
                    ts_map.get((subj.id, div.id, acad_year))
                    or ts_map.get((subj.id, div.id, ""))
                    or ts_map.get((subj.id, None, ""))
                )
                cells.append({"division": div, "teacher_id": tid})
            matrix_rows.append({"subject": subj, "cells": cells})

        ay_choices = [c[0] for c in AcademicYearChoiceField().choices if c[0]]
        if acad_year not in ay_choices:
            ay_choices.insert(0, acad_year)

        return render(
            request,
            self.template_name,
            {
                "programs": programs,
                "semesters": semesters,
                "selected_sem": selected_sem,
                "divisions": divisions,
                "teachers": teachers,
                "matrix_rows": matrix_rows,
                "current_program": prog_id,
                "current_semester": str(selected_sem.id) if selected_sem else "",
                "current_academic_year": acad_year,
                "academic_years": ay_choices,
            },
        )

    def post(self, request, *args, **kwargs):
        from django.db import transaction

        sem_id = request.POST.get("semester_id", "").strip()
        prog_id = request.POST.get("program_id", "").strip()
        acad_year = request.POST.get("academic_year", "").strip() or None
        selected_sem = get_object_or_404(Semester, id=sem_id)
        divisions = list(Division.objects.filter(semester=selected_sem))
        subjects = list(selected_sem.subjects.all())

        updated = 0
        with transaction.atomic():
            for subj in subjects:
                for div in divisions:
                    t_id = request.POST.get(f"assign_{subj.id}_{div.id}", "").strip()
                    if t_id:
                        TeacherSubject.objects.update_or_create(
                            subject=subj,
                            division=div,
                            academic_year=acad_year,
                            defaults={"teacher_id": t_id},
                        )
                        updated += 1
        messages.success(request, f"Saved {updated} division teacher assignment(s) for {selected_sem}.")
        return redirect(
            f"{reverse('staff:curriculum_matrix')}?program={prog_id}&semester={sem_id}&academic_year={acad_year or ''}"
        )


class StudentCreateView(StaffRequiredMixin, View):
    """
    Handles creating a new Student user account and student profile.
    """

    template_name = "staff/students/form.html"

    def get(self, request, *args, **kwargs):
        form = StudentCreateForm()
        divisions = Division.objects.select_related("semester", "semester__program").order_by("name")
        return render(
            request,
            self.template_name,
            {
                "form": form,
                "is_edit": False,
                "divisions": divisions,
            },
        )

    def post(self, request, *args, **kwargs):
        form = StudentCreateForm(data=request.POST)
        if form.is_valid():
            student = form.save()
            messages.success(request, "Student created successfully.")
            return redirect("staff:student_detail", id=student.id)
        divisions = Division.objects.select_related("semester", "semester__program").order_by("name")
        return render(
            request,
            self.template_name,
            {
                "form": form,
                "is_edit": False,
                "divisions": divisions,
            },
        )


class StudentEditView(StaffRequiredMixin, View):
    """
    Handles editing an existing Student profile and user details.
    """

    template_name = "staff/students/form.html"

    def get(self, request, id, *args, **kwargs):
        student = get_object_or_404(
            StudentProfile.objects.select_related("user", "division"), id=id
        )
        form = StudentEditForm(student=student)
        divisions = Division.objects.select_related("semester", "semester__program").order_by("name")
        return render(
            request,
            self.template_name,
            {
                "form": form,
                "student": student,
                "is_edit": True,
                "divisions": divisions,
            },
        )

    def post(self, request, id, *args, **kwargs):
        student = get_object_or_404(
            StudentProfile.objects.select_related("user", "division"), id=id
        )
        form = StudentEditForm(student=student, data=request.POST)
        if form.is_valid():
            student = form.save()
            messages.success(request, "Student profile updated successfully.")
            return redirect("staff:student_detail", id=student.id)
        divisions = Division.objects.select_related("semester", "semester__program").order_by("name")
        return render(
            request,
            self.template_name,
            {
                "form": form,
                "student": student,
                "is_edit": True,
                "divisions": divisions,
            },
        )


class StudentDetailView(StaffRequiredMixin, View):
    """
    Detailed profile view for a specific Student.
    Exposes no password or authentication secrets.
    """

    template_name = "staff/students/detail.html"

    def get(self, request, id, *args, **kwargs):
        student = get_object_or_404(
            StudentProfile.objects.select_related(
                "user",
                "division",
                "division__semester",
                "division__semester__program",
            ),
            id=id,
        )
        context = {
            "student": student,
        }
        from django.utils.http import url_has_allowed_host_and_scheme
        next_url = request.GET.get("next", "").strip()
        if next_url and url_has_allowed_host_and_scheme(next_url, allowed_hosts={request.get_host()}):
            context["back_url"] = next_url
        else:
            context["back_url"] = reverse("staff:timetables")
        context["departments"] = Department.objects.all().order_by("name")
        context["programs"] = Program.objects.select_related("department").all().order_by("name")
        sem_subjects_map = {}
        for sem_obj in Semester.objects.prefetch_related("subjects").all():
            sem_subjects_map[str(sem_obj.id)] = [
                {
                    "id": str(subj.id),
                    "code": subj.code,
                    "name": subj.name,
                    "subject_type": subj.type,
                    "weekly_lectures": subj.weekly_lectures,
                    "weekly_practicals": subj.weekly_practicals,
                    "duration_minutes": subj.duration_minutes,
                    "practical_duration_minutes": subj.practical_duration_minutes or 120,
                }
                for subj in sem_obj.subjects.all().order_by("code")
            ]
        prog_subjects_map = {}
        for subj in Subject.objects.all().order_by("code"):
            prog_subjects_map.setdefault(str(subj.program_id), []).append({
                "id": str(subj.id),
                "code": subj.code,
                "name": subj.name,
            })
        teachers_list = [
            {"id": str(t.id), "name": t.user.get_full_name() or t.user.username, "code": t.employee_code}
            for t in TeacherProfile.objects.select_related("user").filter(status=TeacherProfile.Status.ACTIVE).order_by("user__first_name", "user__last_name")
        ]
        ts_map = {}
        sem_ts_map = {}
        for ts in TeacherSubject.objects.filter(division__isnull=False).select_related("division", "subject", "teacher"):
            key = f"{ts.division_id}|{ts.academic_year or ''}"
            ts_map.setdefault(key, {})[str(ts.subject_id)] = str(ts.teacher_id)
            if ts.division.semester_id:
                sem_ts_map.setdefault(str(ts.division.semester_id), {})[str(ts.subject_id)] = str(ts.teacher_id)

        context["spreadsheet_data"] = {
            "departments": [
                {"id": str(d.id), "name": d.name, "code": d.code}
                for d in Department.objects.all().order_by("name")
            ],
            "programs": [
                {
                    "id": str(p.id),
                    "name": p.name,
                    "code": p.code,
                    "department_id": str(p.department_id),
                    "duration_years": p.duration_years,
                }
                for p in Program.objects.select_related("department").all().order_by("name")
            ],
            "semesters": [
                {
                    "id": str(s.id),
                    "number": s.number,
                    "program_id": str(s.program_id),
                    "academic_year": s.academic_year,
                }
                for s in Semester.objects.select_related("program").all().order_by("program__name", "number")
            ],
            "divisions": [
                {
                    "id": str(div.id),
                    "name": div.name,
                    "semester_id": str(div.semester_id),
                    "capacity": div.capacity,
                }
                for div in Division.objects.select_related("semester", "semester__program").all().order_by(
                    "semester__program__name", "semester__number", "name"
                )
            ],
            "semester_subjects": sem_subjects_map,
            "program_subjects": prog_subjects_map,
            "teachers": teachers_list,
            "teacher_subjects": ts_map,
            "semester_teacher_subjects": sem_ts_map,
        }
        return render(request, self.template_name, context)


class TimetableCreateDraftView(StaffRequiredMixin, View):
    """Create a new editable DRAFT timetable by cloning a PUBLISHED timetable's slots."""

    def post(self, request, id, *args, **kwargs):
        from django.db import transaction
        from django.db.models import Max

        pub_tt = get_object_or_404(Timetable, id=id, status=Timetable.Status.PUBLISHED)
        with transaction.atomic():
            max_ver = (
                Timetable.objects.filter(
                    semester=pub_tt.semester, academic_year=pub_tt.academic_year
                ).aggregate(Max("version"))["version__max"]
                or 0
            )
            new_draft = Timetable.objects.create(
                semester=pub_tt.semester,
                academic_year=pub_tt.academic_year,
                version=max_ver + 1,
                status=Timetable.Status.DRAFT,
                created_by=request.user,
            )
            slots_to_copy = [
                TimetableSlot(
                    timetable=new_draft,
                    division=s.division,
                    subject=s.subject,
                    teacher=s.teacher,
                    classroom=s.classroom,
                    laboratory=s.laboratory,
                    day=s.day,
                    start_time=s.start_time,
                    end_time=s.end_time,
                    session_type=s.session_type,
                )
                for s in pub_tt.slots.all()
            ]
            if slots_to_copy:
                TimetableSlot.objects.bulk_create(slots_to_copy)
        messages.success(request, f"Created Draft v{new_draft.version} from Published v{pub_tt.version}.")
        return redirect("staff:timetable_detail", id=new_draft.id)


class TimetableWithdrawView(StaffRequiredMixin, View):
    """Withdraw an active PUBLISHED timetable by archiving it without deleting slots/history."""

    def post(self, request, id, *args, **kwargs):
        from django.db import transaction

        pub_tt = get_object_or_404(Timetable, id=id, status=Timetable.Status.PUBLISHED)
        with transaction.atomic():
            pub_tt.status = Timetable.Status.ARCHIVED
            pub_tt.save(update_fields=["status", "updated_at"])
        messages.success(request, f"Withdrew publication for v{pub_tt.version} (archived).")
        return redirect("staff:timetables")


class TimetableBulkDeleteOlderView(StaffRequiredMixin, View):
    """Permanently delete all timetable versions older than the latest 5 for a Semester + Academic Year."""

    def post(self, request, *args, **kwargs):
        from django.db import transaction
        from django.db.models import ProtectedError

        semester_id = request.POST.get("semester_id", "").strip()
        academic_year = request.POST.get("academic_year", "").strip()
        if not semester_id or not academic_year:
            messages.error(request, "Semester and Academic Year are required for bulk cleanup.")
            return redirect("staff:timetables")

        qs = Timetable.objects.filter(
            semester_id=semester_id, academic_year=academic_year
        ).order_by("-created_at", "-version", "-id")
        ids_to_delete = list(qs.values_list("id", flat=True)[5:])
        if not ids_to_delete:
            messages.info(request, "5 or fewer versions exist; no older versions to delete.")
        else:
            try:
                with transaction.atomic():
                    deleted_count, _ = Timetable.objects.filter(id__in=ids_to_delete).delete()
                messages.success(request, f"Deleted {len(ids_to_delete)} older timetable version(s).")
            except ProtectedError:
                messages.error(request, "Cannot delete older versions because one or more are referenced by protected records.")
        return redirect(f"{reverse('staff:timetables')}?history_semester={semester_id}&history_year={academic_year}")


class CurriculumMatrixView(StaffRequiredMixin, View):
    """Unified Semester Curriculum & Bulk Division Teacher Assignment Matrix."""

    template_name = "staff/academic/subjects/curriculum_matrix.html"

    def get(self, request, *args, **kwargs):
        from staff.forms import AcademicYearChoiceField

        programs = Program.objects.select_related("department").all().order_by("name")
        prog_id = request.GET.get("program", "").strip()
        sem_id = request.GET.get("semester", "").strip()
        acad_year = request.GET.get("academic_year", "").strip() or "2026-2027"

        semesters = Semester.objects.select_related("program").all().order_by("program__name", "number")
        if prog_id:
            semesters = semesters.filter(program_id=prog_id)

        selected_sem = None
        if sem_id:
            selected_sem = semesters.filter(id=sem_id).first()
        elif semesters.exists():
            selected_sem = semesters.first()

        divisions = list(Division.objects.filter(semester=selected_sem).order_by("name")) if selected_sem else []
        subjects = list(selected_sem.subjects.all().order_by("code")) if selected_sem else []
        teachers = list(
            TeacherProfile.objects.filter(status=TeacherProfile.Status.ACTIVE)
            .select_related("user")
            .order_by("user__first_name", "user__username")
        )

        ts_map = {}
        if selected_sem and subjects:
            for ts in TeacherSubject.objects.filter(subject__in=subjects).select_related("teacher"):
                ts_map[(ts.subject_id, ts.division_id, ts.academic_year or "")] = ts.teacher_id

        matrix_rows = []
        for subj in subjects:
            cells = []
            for div in divisions:
                tid = (
                    ts_map.get((subj.id, div.id, acad_year))
                    or ts_map.get((subj.id, div.id, ""))
                    or ts_map.get((subj.id, None, ""))
                )
                cells.append({"division": div, "teacher_id": tid})
            matrix_rows.append({"subject": subj, "cells": cells})

        ay_choices = [c[0] for c in AcademicYearChoiceField().choices if c[0]]
        if acad_year not in ay_choices:
            ay_choices.insert(0, acad_year)

        return render(
            request,
            self.template_name,
            {
                "programs": programs,
                "semesters": semesters,
                "selected_sem": selected_sem,
                "divisions": divisions,
                "teachers": teachers,
                "matrix_rows": matrix_rows,
                "current_program": prog_id,
                "current_semester": str(selected_sem.id) if selected_sem else "",
                "current_academic_year": acad_year,
                "academic_years": ay_choices,
            },
        )

    def post(self, request, *args, **kwargs):
        from django.db import transaction

        sem_id = request.POST.get("semester_id", "").strip()
        prog_id = request.POST.get("program_id", "").strip()
        acad_year = request.POST.get("academic_year", "").strip() or None
        selected_sem = get_object_or_404(Semester, id=sem_id)
        divisions = list(Division.objects.filter(semester=selected_sem))
        subjects = list(selected_sem.subjects.all())

        updated = 0
        with transaction.atomic():
            for subj in subjects:
                for div in divisions:
                    t_id = request.POST.get(f"assign_{subj.id}_{div.id}", "").strip()
                    if t_id:
                        TeacherSubject.objects.update_or_create(
                            subject=subj,
                            division=div,
                            academic_year=acad_year,
                            defaults={"teacher_id": t_id},
                        )
                        updated += 1
        messages.success(request, f"Saved {updated} division teacher assignment(s) for {selected_sem}.")
        return redirect(
            f"{reverse('staff:curriculum_matrix')}?program={prog_id}&semester={sem_id}&academic_year={acad_year or ''}"
        )


class TimetableDeleteView(StaffRequiredMixin, View):
    """Permanently delete a regular timetable version and its slots (POST-only)."""

    def post(self, request, id, *args, **kwargs):
        from django.db import transaction
        from django.db.models import ProtectedError

        tt = get_object_or_404(Timetable, id=id)
        label = f"{tt.semester} ({tt.academic_year}) v{tt.version} [{tt.status}]"
        try:
            with transaction.atomic():
                tt.delete()
            messages.success(request, f"Deleted timetable {label}.")
        except ProtectedError:
            messages.error(request, f"Cannot delete {label} because it is referenced by protected records.")
        return redirect("staff:timetables")


class TimetableBulkDeleteOlderView(StaffRequiredMixin, View):
    """Permanently delete all timetable versions older than the latest 5 for a Semester + Academic Year."""

    def post(self, request, *args, **kwargs):
        from django.db import transaction
        from django.db.models import ProtectedError

        semester_id = request.POST.get("semester_id", "").strip()
        academic_year = request.POST.get("academic_year", "").strip()
        if not semester_id or not academic_year:
            messages.error(request, "Semester and Academic Year are required for bulk cleanup.")
            return redirect("staff:timetables")

        qs = Timetable.objects.filter(
            semester_id=semester_id, academic_year=academic_year
        ).order_by("-created_at", "-version", "-id")
        ids_to_delete = list(qs.values_list("id", flat=True)[5:])
        if not ids_to_delete:
            messages.info(request, "5 or fewer versions exist; no older versions to delete.")
        else:
            try:
                with transaction.atomic():
                    deleted_count, _ = Timetable.objects.filter(id__in=ids_to_delete).delete()
                messages.success(request, f"Deleted {len(ids_to_delete)} older timetable version(s).")
            except ProtectedError:
                messages.error(request, "Cannot delete older versions because one or more are referenced by protected records.")
        return redirect(f"{reverse('staff:timetables')}?history_semester={semester_id}&history_year={academic_year}")


class CurriculumMatrixView(StaffRequiredMixin, View):
    """Unified Semester Curriculum & Bulk Division Teacher Assignment Matrix."""

    template_name = "staff/academic/subjects/curriculum_matrix.html"

    def get(self, request, *args, **kwargs):
        from staff.forms import AcademicYearChoiceField

        programs = Program.objects.select_related("department").all().order_by("name")
        prog_id = request.GET.get("program", "").strip()
        sem_id = request.GET.get("semester", "").strip()
        acad_year = request.GET.get("academic_year", "").strip() or "2026-2027"

        semesters = Semester.objects.select_related("program").all().order_by("program__name", "number")
        if prog_id:
            semesters = semesters.filter(program_id=prog_id)

        selected_sem = None
        if sem_id:
            selected_sem = semesters.filter(id=sem_id).first()
        elif semesters.exists():
            selected_sem = semesters.first()

        divisions = list(Division.objects.filter(semester=selected_sem).order_by("name")) if selected_sem else []
        subjects = list(selected_sem.subjects.all().order_by("code")) if selected_sem else []
        teachers = list(
            TeacherProfile.objects.filter(status=TeacherProfile.Status.ACTIVE)
            .select_related("user")
            .order_by("user__first_name", "user__username")
        )

        ts_map = {}
        if selected_sem and subjects:
            for ts in TeacherSubject.objects.filter(subject__in=subjects).select_related("teacher"):
                ts_map[(ts.subject_id, ts.division_id, ts.academic_year or "")] = ts.teacher_id

        matrix_rows = []
        for subj in subjects:
            cells = []
            for div in divisions:
                tid = (
                    ts_map.get((subj.id, div.id, acad_year))
                    or ts_map.get((subj.id, div.id, ""))
                    or ts_map.get((subj.id, None, ""))
                )
                cells.append({"division": div, "teacher_id": tid})
            matrix_rows.append({"subject": subj, "cells": cells})

        ay_choices = [c[0] for c in AcademicYearChoiceField().choices if c[0]]
        if acad_year not in ay_choices:
            ay_choices.insert(0, acad_year)

        return render(
            request,
            self.template_name,
            {
                "programs": programs,
                "semesters": semesters,
                "selected_sem": selected_sem,
                "divisions": divisions,
                "teachers": teachers,
                "matrix_rows": matrix_rows,
                "current_program": prog_id,
                "current_semester": str(selected_sem.id) if selected_sem else "",
                "current_academic_year": acad_year,
                "academic_years": ay_choices,
            },
        )

    def post(self, request, *args, **kwargs):
        from django.db import transaction

        sem_id = request.POST.get("semester_id", "").strip()
        prog_id = request.POST.get("program_id", "").strip()
        acad_year = request.POST.get("academic_year", "").strip() or None
        selected_sem = get_object_or_404(Semester, id=sem_id)
        divisions = list(Division.objects.filter(semester=selected_sem))
        subjects = list(selected_sem.subjects.all())

        updated = 0
        with transaction.atomic():
            for subj in subjects:
                for div in divisions:
                    t_id = request.POST.get(f"assign_{subj.id}_{div.id}", "").strip()
                    if t_id:
                        TeacherSubject.objects.update_or_create(
                            subject=subj,
                            division=div,
                            academic_year=acad_year,
                            defaults={"teacher_id": t_id},
                        )
                        updated += 1
        messages.success(request, f"Saved {updated} division teacher assignment(s) for {selected_sem}.")
        return redirect(
            f"{reverse('staff:curriculum_matrix')}?program={prog_id}&semester={sem_id}&academic_year={acad_year or ''}"
        )


class StudentToggleStatusView(StaffRequiredMixin, View):
    """
    Toggles a Student's status between ACTIVE and INACTIVE via POST request.
    Does not hard-delete student records.
    """

    def post(self, request, id, *args, **kwargs):
        student = get_object_or_404(
            StudentProfile.objects.select_related("user"), id=id
        )
        if student.status == StudentProfile.Status.ACTIVE:
            student.status = StudentProfile.Status.INACTIVE
            student.user.is_active = False
            student.save(update_fields=["status"])
            student.user.save(update_fields=["is_active"])
            messages.success(request, f"Student {student.user.get_full_name() or student.user.username} deactivated successfully.")
        else:
            student.status = StudentProfile.Status.ACTIVE
            student.user.is_active = True
            student.save(update_fields=["status"])
            student.user.save(update_fields=["is_active"])
            messages.success(request, f"Student {student.user.get_full_name() or student.user.username} activated successfully.")

        next_url = request.POST.get("next") or request.META.get("HTTP_REFERER")
        if next_url and url_has_allowed_host_and_scheme(
            next_url, allowed_hosts={request.get_host()}
        ):
            return redirect(next_url)
        return redirect("staff:student_detail", id=student.id)

    def get(self, request, id, *args, **kwargs):
        messages.error(request, "Status change requires a valid POST request.")
        return redirect("staff:student_detail", id=id)


# ==============================================================================
# ACADEMIC MANAGEMENT VIEWS (Department -> Program -> Semester -> Division)
# ==============================================================================

class AcademicDepartmentListView(StaffRequiredMixin, View):
    """
    Lists all Academic Departments with search, statistics, and program counts.
    """

    template_name = "staff/academic/departments/list.html"

    def get(self, request, *args, **kwargs):
        queryset = Department.objects.prefetch_related("programs", "teachers").order_by("name")

        q = request.GET.get("q", "").strip()
        if q:
            queryset = queryset.filter(
                Q(name__icontains=q)
                | Q(code__icontains=q)
            )

        total_departments_count = Department.objects.count()

        paginator = Paginator(queryset, 20)
        page_number = request.GET.get("page", 1)
        page_obj = paginator.get_page(page_number)

        query_params = request.GET.copy()
        if "page" in query_params:
            query_params.pop("page")
        preserved_querystring = query_params.urlencode()

        context = {
            "departments": page_obj,
            "page_obj": page_obj,
            "paginator": paginator,
            "q": q,
            "total_departments_count": total_departments_count,
            "preserved_querystring": preserved_querystring,
        }
        from django.utils.http import url_has_allowed_host_and_scheme
        next_url = request.GET.get("next", "").strip()
        if next_url and url_has_allowed_host_and_scheme(next_url, allowed_hosts={request.get_host()}):
            context["back_url"] = next_url
        else:
            context["back_url"] = reverse("staff:timetables")
        context["departments"] = Department.objects.all().order_by("name")
        context["programs"] = Program.objects.select_related("department").all().order_by("name")
        sem_subjects_map = {}
        for sem_obj in Semester.objects.prefetch_related("subjects").all():
            sem_subjects_map[str(sem_obj.id)] = [
                {
                    "id": str(subj.id),
                    "code": subj.code,
                    "name": subj.name,
                    "subject_type": subj.type,
                    "weekly_lectures": subj.weekly_lectures,
                    "weekly_practicals": subj.weekly_practicals,
                    "duration_minutes": subj.duration_minutes,
                    "practical_duration_minutes": subj.practical_duration_minutes or 120,
                }
                for subj in sem_obj.subjects.all().order_by("code")
            ]
        prog_subjects_map = {}
        for subj in Subject.objects.all().order_by("code"):
            prog_subjects_map.setdefault(str(subj.program_id), []).append({
                "id": str(subj.id),
                "code": subj.code,
                "name": subj.name,
            })
        teachers_list = [
            {"id": str(t.id), "name": t.user.get_full_name() or t.user.username, "code": t.employee_code}
            for t in TeacherProfile.objects.select_related("user").filter(status=TeacherProfile.Status.ACTIVE).order_by("user__first_name", "user__last_name")
        ]
        ts_map = {}
        sem_ts_map = {}
        for ts in TeacherSubject.objects.filter(division__isnull=False).select_related("division", "subject", "teacher"):
            key = f"{ts.division_id}|{ts.academic_year or ''}"
            ts_map.setdefault(key, {})[str(ts.subject_id)] = str(ts.teacher_id)
            if ts.division.semester_id:
                sem_ts_map.setdefault(str(ts.division.semester_id), {})[str(ts.subject_id)] = str(ts.teacher_id)

        context["spreadsheet_data"] = {
            "departments": [
                {"id": str(d.id), "name": d.name, "code": d.code}
                for d in Department.objects.all().order_by("name")
            ],
            "programs": [
                {
                    "id": str(p.id),
                    "name": p.name,
                    "code": p.code,
                    "department_id": str(p.department_id),
                    "duration_years": p.duration_years,
                }
                for p in Program.objects.select_related("department").all().order_by("name")
            ],
            "semesters": [
                {
                    "id": str(s.id),
                    "number": s.number,
                    "program_id": str(s.program_id),
                    "academic_year": s.academic_year,
                }
                for s in Semester.objects.select_related("program").all().order_by("program__name", "number")
            ],
            "divisions": [
                {
                    "id": str(div.id),
                    "name": div.name,
                    "semester_id": str(div.semester_id),
                    "capacity": div.capacity,
                }
                for div in Division.objects.select_related("semester", "semester__program").all().order_by(
                    "semester__program__name", "semester__number", "name"
                )
            ],
            "semester_subjects": sem_subjects_map,
            "program_subjects": prog_subjects_map,
            "teachers": teachers_list,
            "teacher_subjects": ts_map,
            "semester_teacher_subjects": sem_ts_map,
        }
        return render(request, self.template_name, context)


class TimetableCreateDraftView(StaffRequiredMixin, View):
    """Create a new editable DRAFT timetable by cloning a PUBLISHED timetable's slots."""

    def post(self, request, id, *args, **kwargs):
        from django.db import transaction
        from django.db.models import Max

        pub_tt = get_object_or_404(Timetable, id=id, status=Timetable.Status.PUBLISHED)
        with transaction.atomic():
            max_ver = (
                Timetable.objects.filter(
                    semester=pub_tt.semester, academic_year=pub_tt.academic_year
                ).aggregate(Max("version"))["version__max"]
                or 0
            )
            new_draft = Timetable.objects.create(
                semester=pub_tt.semester,
                academic_year=pub_tt.academic_year,
                version=max_ver + 1,
                status=Timetable.Status.DRAFT,
                created_by=request.user,
            )
            slots_to_copy = [
                TimetableSlot(
                    timetable=new_draft,
                    division=s.division,
                    subject=s.subject,
                    teacher=s.teacher,
                    classroom=s.classroom,
                    laboratory=s.laboratory,
                    day=s.day,
                    start_time=s.start_time,
                    end_time=s.end_time,
                    session_type=s.session_type,
                )
                for s in pub_tt.slots.all()
            ]
            if slots_to_copy:
                TimetableSlot.objects.bulk_create(slots_to_copy)
        messages.success(request, f"Created Draft v{new_draft.version} from Published v{pub_tt.version}.")
        return redirect("staff:timetable_detail", id=new_draft.id)


class TimetableWithdrawView(StaffRequiredMixin, View):
    """Withdraw an active PUBLISHED timetable by archiving it without deleting slots/history."""

    def post(self, request, id, *args, **kwargs):
        from django.db import transaction

        pub_tt = get_object_or_404(Timetable, id=id, status=Timetable.Status.PUBLISHED)
        with transaction.atomic():
            pub_tt.status = Timetable.Status.ARCHIVED
            pub_tt.save(update_fields=["status", "updated_at"])
        messages.success(request, f"Withdrew publication for v{pub_tt.version} (archived).")
        return redirect("staff:timetables")


class TimetableBulkDeleteOlderView(StaffRequiredMixin, View):
    """Permanently delete all timetable versions older than the latest 5 for a Semester + Academic Year."""

    def post(self, request, *args, **kwargs):
        from django.db import transaction
        from django.db.models import ProtectedError

        semester_id = request.POST.get("semester_id", "").strip()
        academic_year = request.POST.get("academic_year", "").strip()
        if not semester_id or not academic_year:
            messages.error(request, "Semester and Academic Year are required for bulk cleanup.")
            return redirect("staff:timetables")

        qs = Timetable.objects.filter(
            semester_id=semester_id, academic_year=academic_year
        ).order_by("-created_at", "-version", "-id")
        ids_to_delete = list(qs.values_list("id", flat=True)[5:])
        if not ids_to_delete:
            messages.info(request, "5 or fewer versions exist; no older versions to delete.")
        else:
            try:
                with transaction.atomic():
                    deleted_count, _ = Timetable.objects.filter(id__in=ids_to_delete).delete()
                messages.success(request, f"Deleted {len(ids_to_delete)} older timetable version(s).")
            except ProtectedError:
                messages.error(request, "Cannot delete older versions because one or more are referenced by protected records.")
        return redirect(f"{reverse('staff:timetables')}?history_semester={semester_id}&history_year={academic_year}")


class CurriculumMatrixView(StaffRequiredMixin, View):
    """Unified Semester Curriculum & Bulk Division Teacher Assignment Matrix."""

    template_name = "staff/academic/subjects/curriculum_matrix.html"

    def get(self, request, *args, **kwargs):
        from staff.forms import AcademicYearChoiceField

        programs = Program.objects.select_related("department").all().order_by("name")
        prog_id = request.GET.get("program", "").strip()
        sem_id = request.GET.get("semester", "").strip()
        acad_year = request.GET.get("academic_year", "").strip() or "2026-2027"

        semesters = Semester.objects.select_related("program").all().order_by("program__name", "number")
        if prog_id:
            semesters = semesters.filter(program_id=prog_id)

        selected_sem = None
        if sem_id:
            selected_sem = semesters.filter(id=sem_id).first()
        elif semesters.exists():
            selected_sem = semesters.first()

        divisions = list(Division.objects.filter(semester=selected_sem).order_by("name")) if selected_sem else []
        subjects = list(selected_sem.subjects.all().order_by("code")) if selected_sem else []
        teachers = list(
            TeacherProfile.objects.filter(status=TeacherProfile.Status.ACTIVE)
            .select_related("user")
            .order_by("user__first_name", "user__username")
        )

        ts_map = {}
        if selected_sem and subjects:
            for ts in TeacherSubject.objects.filter(subject__in=subjects).select_related("teacher"):
                ts_map[(ts.subject_id, ts.division_id, ts.academic_year or "")] = ts.teacher_id

        matrix_rows = []
        for subj in subjects:
            cells = []
            for div in divisions:
                tid = (
                    ts_map.get((subj.id, div.id, acad_year))
                    or ts_map.get((subj.id, div.id, ""))
                    or ts_map.get((subj.id, None, ""))
                )
                cells.append({"division": div, "teacher_id": tid})
            matrix_rows.append({"subject": subj, "cells": cells})

        ay_choices = [c[0] for c in AcademicYearChoiceField().choices if c[0]]
        if acad_year not in ay_choices:
            ay_choices.insert(0, acad_year)

        return render(
            request,
            self.template_name,
            {
                "programs": programs,
                "semesters": semesters,
                "selected_sem": selected_sem,
                "divisions": divisions,
                "teachers": teachers,
                "matrix_rows": matrix_rows,
                "current_program": prog_id,
                "current_semester": str(selected_sem.id) if selected_sem else "",
                "current_academic_year": acad_year,
                "academic_years": ay_choices,
            },
        )

    def post(self, request, *args, **kwargs):
        from django.db import transaction

        sem_id = request.POST.get("semester_id", "").strip()
        prog_id = request.POST.get("program_id", "").strip()
        acad_year = request.POST.get("academic_year", "").strip() or None
        selected_sem = get_object_or_404(Semester, id=sem_id)
        divisions = list(Division.objects.filter(semester=selected_sem))
        subjects = list(selected_sem.subjects.all())

        updated = 0
        with transaction.atomic():
            for subj in subjects:
                for div in divisions:
                    t_id = request.POST.get(f"assign_{subj.id}_{div.id}", "").strip()
                    if t_id:
                        TeacherSubject.objects.update_or_create(
                            subject=subj,
                            division=div,
                            academic_year=acad_year,
                            defaults={"teacher_id": t_id},
                        )
                        updated += 1
        messages.success(request, f"Saved {updated} division teacher assignment(s) for {selected_sem}.")
        return redirect(
            f"{reverse('staff:curriculum_matrix')}?program={prog_id}&semester={sem_id}&academic_year={acad_year or ''}"
        )


class TimetableDeleteView(StaffRequiredMixin, View):
    """Permanently delete a regular timetable version and its slots (POST-only)."""

    def post(self, request, id, *args, **kwargs):
        from django.db import transaction
        from django.db.models import ProtectedError

        tt = get_object_or_404(Timetable, id=id)
        label = f"{tt.semester} ({tt.academic_year}) v{tt.version} [{tt.status}]"
        try:
            with transaction.atomic():
                tt.delete()
            messages.success(request, f"Deleted timetable {label}.")
        except ProtectedError:
            messages.error(request, f"Cannot delete {label} because it is referenced by protected records.")
        return redirect("staff:timetables")


class TimetableBulkDeleteOlderView(StaffRequiredMixin, View):
    """Permanently delete all timetable versions older than the latest 5 for a Semester + Academic Year."""

    def post(self, request, *args, **kwargs):
        from django.db import transaction
        from django.db.models import ProtectedError

        semester_id = request.POST.get("semester_id", "").strip()
        academic_year = request.POST.get("academic_year", "").strip()
        if not semester_id or not academic_year:
            messages.error(request, "Semester and Academic Year are required for bulk cleanup.")
            return redirect("staff:timetables")

        qs = Timetable.objects.filter(
            semester_id=semester_id, academic_year=academic_year
        ).order_by("-created_at", "-version", "-id")
        ids_to_delete = list(qs.values_list("id", flat=True)[5:])
        if not ids_to_delete:
            messages.info(request, "5 or fewer versions exist; no older versions to delete.")
        else:
            try:
                with transaction.atomic():
                    deleted_count, _ = Timetable.objects.filter(id__in=ids_to_delete).delete()
                messages.success(request, f"Deleted {len(ids_to_delete)} older timetable version(s).")
            except ProtectedError:
                messages.error(request, "Cannot delete older versions because one or more are referenced by protected records.")
        return redirect(f"{reverse('staff:timetables')}?history_semester={semester_id}&history_year={academic_year}")


class CurriculumMatrixView(StaffRequiredMixin, View):
    """Unified Semester Curriculum & Bulk Division Teacher Assignment Matrix."""

    template_name = "staff/academic/subjects/curriculum_matrix.html"

    def get(self, request, *args, **kwargs):
        from staff.forms import AcademicYearChoiceField

        programs = Program.objects.select_related("department").all().order_by("name")
        prog_id = request.GET.get("program", "").strip()
        sem_id = request.GET.get("semester", "").strip()
        acad_year = request.GET.get("academic_year", "").strip() or "2026-2027"

        semesters = Semester.objects.select_related("program").all().order_by("program__name", "number")
        if prog_id:
            semesters = semesters.filter(program_id=prog_id)

        selected_sem = None
        if sem_id:
            selected_sem = semesters.filter(id=sem_id).first()
        elif semesters.exists():
            selected_sem = semesters.first()

        divisions = list(Division.objects.filter(semester=selected_sem).order_by("name")) if selected_sem else []
        subjects = list(selected_sem.subjects.all().order_by("code")) if selected_sem else []
        teachers = list(
            TeacherProfile.objects.filter(status=TeacherProfile.Status.ACTIVE)
            .select_related("user")
            .order_by("user__first_name", "user__username")
        )

        ts_map = {}
        if selected_sem and subjects:
            for ts in TeacherSubject.objects.filter(subject__in=subjects).select_related("teacher"):
                ts_map[(ts.subject_id, ts.division_id, ts.academic_year or "")] = ts.teacher_id

        matrix_rows = []
        for subj in subjects:
            cells = []
            for div in divisions:
                tid = (
                    ts_map.get((subj.id, div.id, acad_year))
                    or ts_map.get((subj.id, div.id, ""))
                    or ts_map.get((subj.id, None, ""))
                )
                cells.append({"division": div, "teacher_id": tid})
            matrix_rows.append({"subject": subj, "cells": cells})

        ay_choices = [c[0] for c in AcademicYearChoiceField().choices if c[0]]
        if acad_year not in ay_choices:
            ay_choices.insert(0, acad_year)

        return render(
            request,
            self.template_name,
            {
                "programs": programs,
                "semesters": semesters,
                "selected_sem": selected_sem,
                "divisions": divisions,
                "teachers": teachers,
                "matrix_rows": matrix_rows,
                "current_program": prog_id,
                "current_semester": str(selected_sem.id) if selected_sem else "",
                "current_academic_year": acad_year,
                "academic_years": ay_choices,
            },
        )

    def post(self, request, *args, **kwargs):
        from django.db import transaction

        sem_id = request.POST.get("semester_id", "").strip()
        prog_id = request.POST.get("program_id", "").strip()
        acad_year = request.POST.get("academic_year", "").strip() or None
        selected_sem = get_object_or_404(Semester, id=sem_id)
        divisions = list(Division.objects.filter(semester=selected_sem))
        subjects = list(selected_sem.subjects.all())

        updated = 0
        with transaction.atomic():
            for subj in subjects:
                for div in divisions:
                    t_id = request.POST.get(f"assign_{subj.id}_{div.id}", "").strip()
                    if t_id:
                        TeacherSubject.objects.update_or_create(
                            subject=subj,
                            division=div,
                            academic_year=acad_year,
                            defaults={"teacher_id": t_id},
                        )
                        updated += 1
        messages.success(request, f"Saved {updated} division teacher assignment(s) for {selected_sem}.")
        return redirect(
            f"{reverse('staff:curriculum_matrix')}?program={prog_id}&semester={sem_id}&academic_year={acad_year or ''}"
        )


class AcademicDepartmentCreateView(StaffRequiredMixin, View):
    """
    Handles creating a new Academic Department.
    """

    template_name = "staff/academic/departments/form.html"

    def get(self, request, *args, **kwargs):
        form = DepartmentForm()
        return render(request, self.template_name, {"form": form, "is_edit": False})

    def post(self, request, *args, **kwargs):
        form = DepartmentForm(data=request.POST)
        if form.is_valid():
            department = form.save()
            messages.success(request, f"Department '{department.name}' ({department.code}) created successfully.")
            return redirect("staff:academic_departments")
        return render(request, self.template_name, {"form": form, "is_edit": False})


class AcademicDepartmentEditView(StaffRequiredMixin, View):
    """
    Handles editing an existing Academic Department.
    Preserves relationships with Teachers and Programs.
    """

    template_name = "staff/academic/departments/form.html"

    def get(self, request, id, *args, **kwargs):
        department = get_object_or_404(Department, id=id)
        form = DepartmentForm(instance=department)
        return render(request, self.template_name, {"form": form, "department": department, "is_edit": True})

    def post(self, request, id, *args, **kwargs):
        department = get_object_or_404(Department, id=id)
        form = DepartmentForm(instance=department, data=request.POST)
        if form.is_valid():
            department = form.save()
            messages.success(request, f"Department '{department.name}' ({department.code}) updated successfully.")
            return redirect("staff:academic_departments")
        return render(request, self.template_name, {"form": form, "department": department, "is_edit": True})


class AcademicProgramListView(StaffRequiredMixin, View):
    """
    Lists all Academic Programs with search, department filtering, and statistics.
    """

    template_name = "staff/academic/programs/list.html"

    def get(self, request, *args, **kwargs):
        queryset = Program.objects.select_related("department").prefetch_related("semesters").order_by("name")

        q = request.GET.get("q", "").strip()
        if q:
            queryset = queryset.filter(
                Q(name__icontains=q)
                | Q(code__icontains=q)
                | Q(department__name__icontains=q)
                | Q(department__code__icontains=q)
            )

        dept_id = request.GET.get("department", "").strip()
        if dept_id:
            queryset = queryset.filter(department_id=dept_id)

        duration = request.GET.get("duration", "").strip()
        if duration.isdigit():
            queryset = queryset.filter(duration_years=int(duration))

        total_programs_count = Program.objects.count()
        departments = Department.objects.all().order_by("name")

        paginator = Paginator(queryset, 20)
        page_number = request.GET.get("page", 1)
        page_obj = paginator.get_page(page_number)

        query_params = request.GET.copy()
        if "page" in query_params:
            query_params.pop("page")
        preserved_querystring = query_params.urlencode()

        context = {
            "programs": page_obj,
            "page_obj": page_obj,
            "paginator": paginator,
            "q": q,
            "current_department": dept_id,
            "current_duration": duration,
            "departments": departments,
            "total_programs_count": total_programs_count,
            "preserved_querystring": preserved_querystring,
        }
        from django.utils.http import url_has_allowed_host_and_scheme
        next_url = request.GET.get("next", "").strip()
        if next_url and url_has_allowed_host_and_scheme(next_url, allowed_hosts={request.get_host()}):
            context["back_url"] = next_url
        else:
            context["back_url"] = reverse("staff:timetables")
        context["departments"] = Department.objects.all().order_by("name")
        context["programs"] = Program.objects.select_related("department").all().order_by("name")
        sem_subjects_map = {}
        for sem_obj in Semester.objects.prefetch_related("subjects").all():
            sem_subjects_map[str(sem_obj.id)] = [
                {
                    "id": str(subj.id),
                    "code": subj.code,
                    "name": subj.name,
                    "subject_type": subj.type,
                    "weekly_lectures": subj.weekly_lectures,
                    "weekly_practicals": subj.weekly_practicals,
                    "duration_minutes": subj.duration_minutes,
                    "practical_duration_minutes": subj.practical_duration_minutes or 120,
                }
                for subj in sem_obj.subjects.all().order_by("code")
            ]
        prog_subjects_map = {}
        for subj in Subject.objects.all().order_by("code"):
            prog_subjects_map.setdefault(str(subj.program_id), []).append({
                "id": str(subj.id),
                "code": subj.code,
                "name": subj.name,
            })
        teachers_list = [
            {"id": str(t.id), "name": t.user.get_full_name() or t.user.username, "code": t.employee_code}
            for t in TeacherProfile.objects.select_related("user").filter(status=TeacherProfile.Status.ACTIVE).order_by("user__first_name", "user__last_name")
        ]
        ts_map = {}
        sem_ts_map = {}
        for ts in TeacherSubject.objects.filter(division__isnull=False).select_related("division", "subject", "teacher"):
            key = f"{ts.division_id}|{ts.academic_year or ''}"
            ts_map.setdefault(key, {})[str(ts.subject_id)] = str(ts.teacher_id)
            if ts.division.semester_id:
                sem_ts_map.setdefault(str(ts.division.semester_id), {})[str(ts.subject_id)] = str(ts.teacher_id)

        context["spreadsheet_data"] = {
            "departments": [
                {"id": str(d.id), "name": d.name, "code": d.code}
                for d in Department.objects.all().order_by("name")
            ],
            "programs": [
                {
                    "id": str(p.id),
                    "name": p.name,
                    "code": p.code,
                    "department_id": str(p.department_id),
                    "duration_years": p.duration_years,
                }
                for p in Program.objects.select_related("department").all().order_by("name")
            ],
            "semesters": [
                {
                    "id": str(s.id),
                    "number": s.number,
                    "program_id": str(s.program_id),
                    "academic_year": s.academic_year,
                }
                for s in Semester.objects.select_related("program").all().order_by("program__name", "number")
            ],
            "divisions": [
                {
                    "id": str(div.id),
                    "name": div.name,
                    "semester_id": str(div.semester_id),
                    "capacity": div.capacity,
                }
                for div in Division.objects.select_related("semester", "semester__program").all().order_by(
                    "semester__program__name", "semester__number", "name"
                )
            ],
            "semester_subjects": sem_subjects_map,
            "program_subjects": prog_subjects_map,
            "teachers": teachers_list,
            "teacher_subjects": ts_map,
            "semester_teacher_subjects": sem_ts_map,
        }
        return render(request, self.template_name, context)


class TimetableCreateDraftView(StaffRequiredMixin, View):
    """Create a new editable DRAFT timetable by cloning a PUBLISHED timetable's slots."""

    def post(self, request, id, *args, **kwargs):
        from django.db import transaction
        from django.db.models import Max

        pub_tt = get_object_or_404(Timetable, id=id, status=Timetable.Status.PUBLISHED)
        with transaction.atomic():
            max_ver = (
                Timetable.objects.filter(
                    semester=pub_tt.semester, academic_year=pub_tt.academic_year
                ).aggregate(Max("version"))["version__max"]
                or 0
            )
            new_draft = Timetable.objects.create(
                semester=pub_tt.semester,
                academic_year=pub_tt.academic_year,
                version=max_ver + 1,
                status=Timetable.Status.DRAFT,
                created_by=request.user,
            )
            slots_to_copy = [
                TimetableSlot(
                    timetable=new_draft,
                    division=s.division,
                    subject=s.subject,
                    teacher=s.teacher,
                    classroom=s.classroom,
                    laboratory=s.laboratory,
                    day=s.day,
                    start_time=s.start_time,
                    end_time=s.end_time,
                    session_type=s.session_type,
                )
                for s in pub_tt.slots.all()
            ]
            if slots_to_copy:
                TimetableSlot.objects.bulk_create(slots_to_copy)
        messages.success(request, f"Created Draft v{new_draft.version} from Published v{pub_tt.version}.")
        return redirect("staff:timetable_detail", id=new_draft.id)


class TimetableWithdrawView(StaffRequiredMixin, View):
    """Withdraw an active PUBLISHED timetable by archiving it without deleting slots/history."""

    def post(self, request, id, *args, **kwargs):
        from django.db import transaction

        pub_tt = get_object_or_404(Timetable, id=id, status=Timetable.Status.PUBLISHED)
        with transaction.atomic():
            pub_tt.status = Timetable.Status.ARCHIVED
            pub_tt.save(update_fields=["status", "updated_at"])
        messages.success(request, f"Withdrew publication for v{pub_tt.version} (archived).")
        return redirect("staff:timetables")


class TimetableBulkDeleteOlderView(StaffRequiredMixin, View):
    """Permanently delete all timetable versions older than the latest 5 for a Semester + Academic Year."""

    def post(self, request, *args, **kwargs):
        from django.db import transaction
        from django.db.models import ProtectedError

        semester_id = request.POST.get("semester_id", "").strip()
        academic_year = request.POST.get("academic_year", "").strip()
        if not semester_id or not academic_year:
            messages.error(request, "Semester and Academic Year are required for bulk cleanup.")
            return redirect("staff:timetables")

        qs = Timetable.objects.filter(
            semester_id=semester_id, academic_year=academic_year
        ).order_by("-created_at", "-version", "-id")
        ids_to_delete = list(qs.values_list("id", flat=True)[5:])
        if not ids_to_delete:
            messages.info(request, "5 or fewer versions exist; no older versions to delete.")
        else:
            try:
                with transaction.atomic():
                    deleted_count, _ = Timetable.objects.filter(id__in=ids_to_delete).delete()
                messages.success(request, f"Deleted {len(ids_to_delete)} older timetable version(s).")
            except ProtectedError:
                messages.error(request, "Cannot delete older versions because one or more are referenced by protected records.")
        return redirect(f"{reverse('staff:timetables')}?history_semester={semester_id}&history_year={academic_year}")


class CurriculumMatrixView(StaffRequiredMixin, View):
    """Unified Semester Curriculum & Bulk Division Teacher Assignment Matrix."""

    template_name = "staff/academic/subjects/curriculum_matrix.html"

    def get(self, request, *args, **kwargs):
        from staff.forms import AcademicYearChoiceField

        programs = Program.objects.select_related("department").all().order_by("name")
        prog_id = request.GET.get("program", "").strip()
        sem_id = request.GET.get("semester", "").strip()
        acad_year = request.GET.get("academic_year", "").strip() or "2026-2027"

        semesters = Semester.objects.select_related("program").all().order_by("program__name", "number")
        if prog_id:
            semesters = semesters.filter(program_id=prog_id)

        selected_sem = None
        if sem_id:
            selected_sem = semesters.filter(id=sem_id).first()
        elif semesters.exists():
            selected_sem = semesters.first()

        divisions = list(Division.objects.filter(semester=selected_sem).order_by("name")) if selected_sem else []
        subjects = list(selected_sem.subjects.all().order_by("code")) if selected_sem else []
        teachers = list(
            TeacherProfile.objects.filter(status=TeacherProfile.Status.ACTIVE)
            .select_related("user")
            .order_by("user__first_name", "user__username")
        )

        ts_map = {}
        if selected_sem and subjects:
            for ts in TeacherSubject.objects.filter(subject__in=subjects).select_related("teacher"):
                ts_map[(ts.subject_id, ts.division_id, ts.academic_year or "")] = ts.teacher_id

        matrix_rows = []
        for subj in subjects:
            cells = []
            for div in divisions:
                tid = (
                    ts_map.get((subj.id, div.id, acad_year))
                    or ts_map.get((subj.id, div.id, ""))
                    or ts_map.get((subj.id, None, ""))
                )
                cells.append({"division": div, "teacher_id": tid})
            matrix_rows.append({"subject": subj, "cells": cells})

        ay_choices = [c[0] for c in AcademicYearChoiceField().choices if c[0]]
        if acad_year not in ay_choices:
            ay_choices.insert(0, acad_year)

        return render(
            request,
            self.template_name,
            {
                "programs": programs,
                "semesters": semesters,
                "selected_sem": selected_sem,
                "divisions": divisions,
                "teachers": teachers,
                "matrix_rows": matrix_rows,
                "current_program": prog_id,
                "current_semester": str(selected_sem.id) if selected_sem else "",
                "current_academic_year": acad_year,
                "academic_years": ay_choices,
            },
        )

    def post(self, request, *args, **kwargs):
        from django.db import transaction

        sem_id = request.POST.get("semester_id", "").strip()
        prog_id = request.POST.get("program_id", "").strip()
        acad_year = request.POST.get("academic_year", "").strip() or None
        selected_sem = get_object_or_404(Semester, id=sem_id)
        divisions = list(Division.objects.filter(semester=selected_sem))
        subjects = list(selected_sem.subjects.all())

        updated = 0
        with transaction.atomic():
            for subj in subjects:
                for div in divisions:
                    t_id = request.POST.get(f"assign_{subj.id}_{div.id}", "").strip()
                    if t_id:
                        TeacherSubject.objects.update_or_create(
                            subject=subj,
                            division=div,
                            academic_year=acad_year,
                            defaults={"teacher_id": t_id},
                        )
                        updated += 1
        messages.success(request, f"Saved {updated} division teacher assignment(s) for {selected_sem}.")
        return redirect(
            f"{reverse('staff:curriculum_matrix')}?program={prog_id}&semester={sem_id}&academic_year={acad_year or ''}"
        )


class TimetableDeleteView(StaffRequiredMixin, View):
    """Permanently delete a regular timetable version and its slots (POST-only)."""

    def post(self, request, id, *args, **kwargs):
        from django.db import transaction
        from django.db.models import ProtectedError

        tt = get_object_or_404(Timetable, id=id)
        label = f"{tt.semester} ({tt.academic_year}) v{tt.version} [{tt.status}]"
        try:
            with transaction.atomic():
                tt.delete()
            messages.success(request, f"Deleted timetable {label}.")
        except ProtectedError:
            messages.error(request, f"Cannot delete {label} because it is referenced by protected records.")
        return redirect("staff:timetables")


class TimetableBulkDeleteOlderView(StaffRequiredMixin, View):
    """Permanently delete all timetable versions older than the latest 5 for a Semester + Academic Year."""

    def post(self, request, *args, **kwargs):
        from django.db import transaction
        from django.db.models import ProtectedError

        semester_id = request.POST.get("semester_id", "").strip()
        academic_year = request.POST.get("academic_year", "").strip()
        if not semester_id or not academic_year:
            messages.error(request, "Semester and Academic Year are required for bulk cleanup.")
            return redirect("staff:timetables")

        qs = Timetable.objects.filter(
            semester_id=semester_id, academic_year=academic_year
        ).order_by("-created_at", "-version", "-id")
        ids_to_delete = list(qs.values_list("id", flat=True)[5:])
        if not ids_to_delete:
            messages.info(request, "5 or fewer versions exist; no older versions to delete.")
        else:
            try:
                with transaction.atomic():
                    deleted_count, _ = Timetable.objects.filter(id__in=ids_to_delete).delete()
                messages.success(request, f"Deleted {len(ids_to_delete)} older timetable version(s).")
            except ProtectedError:
                messages.error(request, "Cannot delete older versions because one or more are referenced by protected records.")
        return redirect(f"{reverse('staff:timetables')}?history_semester={semester_id}&history_year={academic_year}")


class CurriculumMatrixView(StaffRequiredMixin, View):
    """Unified Semester Curriculum & Bulk Division Teacher Assignment Matrix."""

    template_name = "staff/academic/subjects/curriculum_matrix.html"

    def get(self, request, *args, **kwargs):
        from staff.forms import AcademicYearChoiceField

        programs = Program.objects.select_related("department").all().order_by("name")
        prog_id = request.GET.get("program", "").strip()
        sem_id = request.GET.get("semester", "").strip()
        acad_year = request.GET.get("academic_year", "").strip() or "2026-2027"

        semesters = Semester.objects.select_related("program").all().order_by("program__name", "number")
        if prog_id:
            semesters = semesters.filter(program_id=prog_id)

        selected_sem = None
        if sem_id:
            selected_sem = semesters.filter(id=sem_id).first()
        elif semesters.exists():
            selected_sem = semesters.first()

        divisions = list(Division.objects.filter(semester=selected_sem).order_by("name")) if selected_sem else []
        subjects = list(selected_sem.subjects.all().order_by("code")) if selected_sem else []
        teachers = list(
            TeacherProfile.objects.filter(status=TeacherProfile.Status.ACTIVE)
            .select_related("user")
            .order_by("user__first_name", "user__username")
        )

        ts_map = {}
        if selected_sem and subjects:
            for ts in TeacherSubject.objects.filter(subject__in=subjects).select_related("teacher"):
                ts_map[(ts.subject_id, ts.division_id, ts.academic_year or "")] = ts.teacher_id

        matrix_rows = []
        for subj in subjects:
            cells = []
            for div in divisions:
                tid = (
                    ts_map.get((subj.id, div.id, acad_year))
                    or ts_map.get((subj.id, div.id, ""))
                    or ts_map.get((subj.id, None, ""))
                )
                cells.append({"division": div, "teacher_id": tid})
            matrix_rows.append({"subject": subj, "cells": cells})

        ay_choices = [c[0] for c in AcademicYearChoiceField().choices if c[0]]
        if acad_year not in ay_choices:
            ay_choices.insert(0, acad_year)

        return render(
            request,
            self.template_name,
            {
                "programs": programs,
                "semesters": semesters,
                "selected_sem": selected_sem,
                "divisions": divisions,
                "teachers": teachers,
                "matrix_rows": matrix_rows,
                "current_program": prog_id,
                "current_semester": str(selected_sem.id) if selected_sem else "",
                "current_academic_year": acad_year,
                "academic_years": ay_choices,
            },
        )

    def post(self, request, *args, **kwargs):
        from django.db import transaction

        sem_id = request.POST.get("semester_id", "").strip()
        prog_id = request.POST.get("program_id", "").strip()
        acad_year = request.POST.get("academic_year", "").strip() or None
        selected_sem = get_object_or_404(Semester, id=sem_id)
        divisions = list(Division.objects.filter(semester=selected_sem))
        subjects = list(selected_sem.subjects.all())

        updated = 0
        with transaction.atomic():
            for subj in subjects:
                for div in divisions:
                    t_id = request.POST.get(f"assign_{subj.id}_{div.id}", "").strip()
                    if t_id:
                        TeacherSubject.objects.update_or_create(
                            subject=subj,
                            division=div,
                            academic_year=acad_year,
                            defaults={"teacher_id": t_id},
                        )
                        updated += 1
        messages.success(request, f"Saved {updated} division teacher assignment(s) for {selected_sem}.")
        return redirect(
            f"{reverse('staff:curriculum_matrix')}?program={prog_id}&semester={sem_id}&academic_year={acad_year or ''}"
        )


class AcademicProgramCreateView(StaffRequiredMixin, View):
    """
    Handles creating a new Academic Program.
    """

    template_name = "staff/academic/programs/form.html"

    def get(self, request, *args, **kwargs):
        form = ProgramForm()
        schedule_form = ProgramScheduleConfigForm()
        from academics.services.schedule_recommender import compute_schedule_recommendations
        recommendations = compute_schedule_recommendations(program=None)
        return render(
            request,
            self.template_name,
            {
                "form": form,
                "schedule_form": schedule_form,
                "is_edit": False,
                "schedule_recommendations": recommendations,
            },
        )

    def post(self, request, *args, **kwargs):
        form = ProgramForm(data=request.POST)
        schedule_form = ProgramScheduleConfigForm(data=request.POST)
        if form.is_valid() and schedule_form.is_valid():
            with transaction.atomic():
                program = form.save()
                schedule_form.save(program)
            messages.success(request, f"Program '{program.name}' created successfully.")
            return redirect("staff:academic_programs")
        return render(request, self.template_name, {"form": form, "schedule_form": schedule_form, "is_edit": False})


class AcademicProgramEditView(StaffRequiredMixin, View):
    """
    Handles editing an existing Academic Program.
    """

    template_name = "staff/academic/programs/form.html"

    def get(self, request, id, *args, **kwargs):
        program = get_object_or_404(Program.objects.select_related("department"), id=id)
        form = ProgramForm(instance=program)
        cfg = getattr(program, "schedule_config", None)
        schedule_form = ProgramScheduleConfigForm(instance=cfg)
        from academics.services.schedule_recommender import compute_schedule_recommendations
        recommendations = compute_schedule_recommendations(
            program=program,
            daily_start_time=str(cfg.daily_start_time) if cfg else "09:00:00",
            daily_end_time=str(cfg.daily_end_time) if cfg else "16:00:00",
            period_duration_minutes=cfg.period_duration_minutes if cfg else 60,
            working_days=cfg.working_days if cfg else None,
        )
        return render(
            request,
            self.template_name,
            {
                "form": form,
                "schedule_form": schedule_form,
                "program": program,
                "is_edit": True,
                "schedule_recommendations": recommendations,
            },
        )

    def post(self, request, id, *args, **kwargs):
        program = get_object_or_404(Program.objects.select_related("department"), id=id)
        form = ProgramForm(instance=program, data=request.POST)
        schedule_form = ProgramScheduleConfigForm(instance=getattr(program, "schedule_config", None), data=request.POST)
        if form.is_valid() and schedule_form.is_valid():
            with transaction.atomic():
                program = form.save()
                schedule_form.save(program)
            messages.success(request, f"Program '{program.name}' updated successfully.")
            return redirect("staff:academic_programs")
        return render(request, self.template_name, {"form": form, "schedule_form": schedule_form, "program": program, "is_edit": True})


class AcademicSemesterListView(StaffRequiredMixin, View):
    """
    Lists all Academic Semesters with program filtering, academic year filtering, and search.
    """

    template_name = "staff/academic/semesters/list.html"

    def get(self, request, *args, **kwargs):
        queryset = Semester.objects.select_related("program", "program__department").prefetch_related("divisions").order_by("program__name", "number")

        q = request.GET.get("q", "").strip()
        if q:
            queryset = queryset.filter(
                Q(program__name__icontains=q)
                | Q(program__code__icontains=q)
                | Q(academic_year__icontains=q)
            )

        prog_id = request.GET.get("program", "").strip()
        if prog_id:
            queryset = queryset.filter(program_id=prog_id)

        sem_id = request.GET.get("semester", "").strip()
        if sem_id:
            queryset = queryset.filter(semesters__id=sem_id).distinct()

        div_id = request.GET.get("division", "").strip()
        acad_year = request.GET.get("academic_year", "").strip()

        acad_year = request.GET.get("academic_year", "").strip()
        if acad_year:
            queryset = queryset.filter(academic_year__iexact=acad_year)

        total_semesters_count = Semester.objects.count()
        programs = Program.objects.select_related("department").all().order_by("name")
        semesters_qs = Semester.objects.select_related("program").all().order_by("program__name", "number")
        if prog_id:
            semesters_qs = semesters_qs.filter(program_id=prog_id)
        divisions_qs = Division.objects.select_related("semester").all().order_by("name")
        if sem_id:
            divisions_qs = divisions_qs.filter(semester_id=sem_id)
        teachers_qs = TeacherProfile.objects.filter(status=TeacherProfile.Status.ACTIVE).select_related("user").order_by("user__first_name", "user__username")
        academic_years = (
            Semester.objects.values_list("academic_year", flat=True)
            .distinct()
            .order_by("-academic_year")
        )

        paginator = Paginator(queryset, 20)
        page_number = request.GET.get("page", 1)
        page_obj = paginator.get_page(page_number)

        query_params = request.GET.copy()
        if "page" in query_params:
            query_params.pop("page")
        preserved_querystring = query_params.urlencode()

        context = {
            "semesters": page_obj,
            "page_obj": page_obj,
            "paginator": paginator,
            "q": q,
            "current_program": prog_id,
            "current_academic_year": acad_year,
            "programs": programs,
            "semesters": semesters_qs,
            "divisions": divisions_qs,
            "teachers": teachers_qs,
            "current_semester": sem_id,
            "current_division": div_id,
            "current_academic_year": acad_year,
            "academic_years": academic_years,
            "total_semesters_count": total_semesters_count,
            "preserved_querystring": preserved_querystring,
        }
        from django.utils.http import url_has_allowed_host_and_scheme
        next_url = request.GET.get("next", "").strip()
        if next_url and url_has_allowed_host_and_scheme(next_url, allowed_hosts={request.get_host()}):
            context["back_url"] = next_url
        else:
            context["back_url"] = reverse("staff:timetables")
        context["departments"] = Department.objects.all().order_by("name")
        context["programs"] = Program.objects.select_related("department").all().order_by("name")
        sem_subjects_map = {}
        for sem_obj in Semester.objects.prefetch_related("subjects").all():
            sem_subjects_map[str(sem_obj.id)] = [
                {
                    "id": str(subj.id),
                    "code": subj.code,
                    "name": subj.name,
                    "subject_type": subj.type,
                    "weekly_lectures": subj.weekly_lectures,
                    "weekly_practicals": subj.weekly_practicals,
                    "duration_minutes": subj.duration_minutes,
                    "practical_duration_minutes": subj.practical_duration_minutes or 120,
                }
                for subj in sem_obj.subjects.all().order_by("code")
            ]
        prog_subjects_map = {}
        for subj in Subject.objects.all().order_by("code"):
            prog_subjects_map.setdefault(str(subj.program_id), []).append({
                "id": str(subj.id),
                "code": subj.code,
                "name": subj.name,
            })
        teachers_list = [
            {"id": str(t.id), "name": t.user.get_full_name() or t.user.username, "code": t.employee_code}
            for t in TeacherProfile.objects.select_related("user").filter(status=TeacherProfile.Status.ACTIVE).order_by("user__first_name", "user__last_name")
        ]
        ts_map = {}
        sem_ts_map = {}
        for ts in TeacherSubject.objects.filter(division__isnull=False).select_related("division", "subject", "teacher"):
            key = f"{ts.division_id}|{ts.academic_year or ''}"
            ts_map.setdefault(key, {})[str(ts.subject_id)] = str(ts.teacher_id)
            if ts.division.semester_id:
                sem_ts_map.setdefault(str(ts.division.semester_id), {})[str(ts.subject_id)] = str(ts.teacher_id)

        context["spreadsheet_data"] = {
            "departments": [
                {"id": str(d.id), "name": d.name, "code": d.code}
                for d in Department.objects.all().order_by("name")
            ],
            "programs": [
                {
                    "id": str(p.id),
                    "name": p.name,
                    "code": p.code,
                    "department_id": str(p.department_id),
                    "duration_years": p.duration_years,
                }
                for p in Program.objects.select_related("department").all().order_by("name")
            ],
            "semesters": [
                {
                    "id": str(s.id),
                    "number": s.number,
                    "program_id": str(s.program_id),
                    "academic_year": s.academic_year,
                }
                for s in Semester.objects.select_related("program").all().order_by("program__name", "number")
            ],
            "divisions": [
                {
                    "id": str(div.id),
                    "name": div.name,
                    "semester_id": str(div.semester_id),
                    "capacity": div.capacity,
                }
                for div in Division.objects.select_related("semester", "semester__program").all().order_by(
                    "semester__program__name", "semester__number", "name"
                )
            ],
            "semester_subjects": sem_subjects_map,
            "program_subjects": prog_subjects_map,
            "teachers": teachers_list,
            "teacher_subjects": ts_map,
            "semester_teacher_subjects": sem_ts_map,
        }
        return render(request, self.template_name, context)


class TimetableCreateDraftView(StaffRequiredMixin, View):
    """Create a new editable DRAFT timetable by cloning a PUBLISHED timetable's slots."""

    def post(self, request, id, *args, **kwargs):
        from django.db import transaction
        from django.db.models import Max

        pub_tt = get_object_or_404(Timetable, id=id, status=Timetable.Status.PUBLISHED)
        with transaction.atomic():
            max_ver = (
                Timetable.objects.filter(
                    semester=pub_tt.semester, academic_year=pub_tt.academic_year
                ).aggregate(Max("version"))["version__max"]
                or 0
            )
            new_draft = Timetable.objects.create(
                semester=pub_tt.semester,
                academic_year=pub_tt.academic_year,
                version=max_ver + 1,
                status=Timetable.Status.DRAFT,
                created_by=request.user,
            )
            slots_to_copy = [
                TimetableSlot(
                    timetable=new_draft,
                    division=s.division,
                    subject=s.subject,
                    teacher=s.teacher,
                    classroom=s.classroom,
                    laboratory=s.laboratory,
                    day=s.day,
                    start_time=s.start_time,
                    end_time=s.end_time,
                    session_type=s.session_type,
                )
                for s in pub_tt.slots.all()
            ]
            if slots_to_copy:
                TimetableSlot.objects.bulk_create(slots_to_copy)
        messages.success(request, f"Created Draft v{new_draft.version} from Published v{pub_tt.version}.")
        return redirect("staff:timetable_detail", id=new_draft.id)


class TimetableWithdrawView(StaffRequiredMixin, View):
    """Withdraw an active PUBLISHED timetable by archiving it without deleting slots/history."""

    def post(self, request, id, *args, **kwargs):
        from django.db import transaction

        pub_tt = get_object_or_404(Timetable, id=id, status=Timetable.Status.PUBLISHED)
        with transaction.atomic():
            pub_tt.status = Timetable.Status.ARCHIVED
            pub_tt.save(update_fields=["status", "updated_at"])
        messages.success(request, f"Withdrew publication for v{pub_tt.version} (archived).")
        return redirect("staff:timetables")


class TimetableBulkDeleteOlderView(StaffRequiredMixin, View):
    """Permanently delete all timetable versions older than the latest 5 for a Semester + Academic Year."""

    def post(self, request, *args, **kwargs):
        from django.db import transaction
        from django.db.models import ProtectedError

        semester_id = request.POST.get("semester_id", "").strip()
        academic_year = request.POST.get("academic_year", "").strip()
        if not semester_id or not academic_year:
            messages.error(request, "Semester and Academic Year are required for bulk cleanup.")
            return redirect("staff:timetables")

        qs = Timetable.objects.filter(
            semester_id=semester_id, academic_year=academic_year
        ).order_by("-created_at", "-version", "-id")
        ids_to_delete = list(qs.values_list("id", flat=True)[5:])
        if not ids_to_delete:
            messages.info(request, "5 or fewer versions exist; no older versions to delete.")
        else:
            try:
                with transaction.atomic():
                    deleted_count, _ = Timetable.objects.filter(id__in=ids_to_delete).delete()
                messages.success(request, f"Deleted {len(ids_to_delete)} older timetable version(s).")
            except ProtectedError:
                messages.error(request, "Cannot delete older versions because one or more are referenced by protected records.")
        return redirect(f"{reverse('staff:timetables')}?history_semester={semester_id}&history_year={academic_year}")


class CurriculumMatrixView(StaffRequiredMixin, View):
    """Unified Semester Curriculum & Bulk Division Teacher Assignment Matrix."""

    template_name = "staff/academic/subjects/curriculum_matrix.html"

    def get(self, request, *args, **kwargs):
        from staff.forms import AcademicYearChoiceField

        programs = Program.objects.select_related("department").all().order_by("name")
        prog_id = request.GET.get("program", "").strip()
        sem_id = request.GET.get("semester", "").strip()
        acad_year = request.GET.get("academic_year", "").strip() or "2026-2027"

        semesters = Semester.objects.select_related("program").all().order_by("program__name", "number")
        if prog_id:
            semesters = semesters.filter(program_id=prog_id)

        selected_sem = None
        if sem_id:
            selected_sem = semesters.filter(id=sem_id).first()
        elif semesters.exists():
            selected_sem = semesters.first()

        divisions = list(Division.objects.filter(semester=selected_sem).order_by("name")) if selected_sem else []
        subjects = list(selected_sem.subjects.all().order_by("code")) if selected_sem else []
        teachers = list(
            TeacherProfile.objects.filter(status=TeacherProfile.Status.ACTIVE)
            .select_related("user")
            .order_by("user__first_name", "user__username")
        )

        ts_map = {}
        if selected_sem and subjects:
            for ts in TeacherSubject.objects.filter(subject__in=subjects).select_related("teacher"):
                ts_map[(ts.subject_id, ts.division_id, ts.academic_year or "")] = ts.teacher_id

        matrix_rows = []
        for subj in subjects:
            cells = []
            for div in divisions:
                tid = (
                    ts_map.get((subj.id, div.id, acad_year))
                    or ts_map.get((subj.id, div.id, ""))
                    or ts_map.get((subj.id, None, ""))
                )
                cells.append({"division": div, "teacher_id": tid})
            matrix_rows.append({"subject": subj, "cells": cells})

        ay_choices = [c[0] for c in AcademicYearChoiceField().choices if c[0]]
        if acad_year not in ay_choices:
            ay_choices.insert(0, acad_year)

        return render(
            request,
            self.template_name,
            {
                "programs": programs,
                "semesters": semesters,
                "selected_sem": selected_sem,
                "divisions": divisions,
                "teachers": teachers,
                "matrix_rows": matrix_rows,
                "current_program": prog_id,
                "current_semester": str(selected_sem.id) if selected_sem else "",
                "current_academic_year": acad_year,
                "academic_years": ay_choices,
            },
        )

    def post(self, request, *args, **kwargs):
        from django.db import transaction

        sem_id = request.POST.get("semester_id", "").strip()
        prog_id = request.POST.get("program_id", "").strip()
        acad_year = request.POST.get("academic_year", "").strip() or None
        selected_sem = get_object_or_404(Semester, id=sem_id)
        divisions = list(Division.objects.filter(semester=selected_sem))
        subjects = list(selected_sem.subjects.all())

        updated = 0
        with transaction.atomic():
            for subj in subjects:
                for div in divisions:
                    t_id = request.POST.get(f"assign_{subj.id}_{div.id}", "").strip()
                    if t_id:
                        TeacherSubject.objects.update_or_create(
                            subject=subj,
                            division=div,
                            academic_year=acad_year,
                            defaults={"teacher_id": t_id},
                        )
                        updated += 1
        messages.success(request, f"Saved {updated} division teacher assignment(s) for {selected_sem}.")
        return redirect(
            f"{reverse('staff:curriculum_matrix')}?program={prog_id}&semester={sem_id}&academic_year={acad_year or ''}"
        )


class TimetableDeleteView(StaffRequiredMixin, View):
    """Permanently delete a regular timetable version and its slots (POST-only)."""

    def post(self, request, id, *args, **kwargs):
        from django.db import transaction
        from django.db.models import ProtectedError

        tt = get_object_or_404(Timetable, id=id)
        label = f"{tt.semester} ({tt.academic_year}) v{tt.version} [{tt.status}]"
        try:
            with transaction.atomic():
                tt.delete()
            messages.success(request, f"Deleted timetable {label}.")
        except ProtectedError:
            messages.error(request, f"Cannot delete {label} because it is referenced by protected records.")
        return redirect("staff:timetables")


class TimetableBulkDeleteOlderView(StaffRequiredMixin, View):
    """Permanently delete all timetable versions older than the latest 5 for a Semester + Academic Year."""

    def post(self, request, *args, **kwargs):
        from django.db import transaction
        from django.db.models import ProtectedError

        semester_id = request.POST.get("semester_id", "").strip()
        academic_year = request.POST.get("academic_year", "").strip()
        if not semester_id or not academic_year:
            messages.error(request, "Semester and Academic Year are required for bulk cleanup.")
            return redirect("staff:timetables")

        qs = Timetable.objects.filter(
            semester_id=semester_id, academic_year=academic_year
        ).order_by("-created_at", "-version", "-id")
        ids_to_delete = list(qs.values_list("id", flat=True)[5:])
        if not ids_to_delete:
            messages.info(request, "5 or fewer versions exist; no older versions to delete.")
        else:
            try:
                with transaction.atomic():
                    deleted_count, _ = Timetable.objects.filter(id__in=ids_to_delete).delete()
                messages.success(request, f"Deleted {len(ids_to_delete)} older timetable version(s).")
            except ProtectedError:
                messages.error(request, "Cannot delete older versions because one or more are referenced by protected records.")
        return redirect(f"{reverse('staff:timetables')}?history_semester={semester_id}&history_year={academic_year}")


class CurriculumMatrixView(StaffRequiredMixin, View):
    """Unified Semester Curriculum & Bulk Division Teacher Assignment Matrix."""

    template_name = "staff/academic/subjects/curriculum_matrix.html"

    def get(self, request, *args, **kwargs):
        from staff.forms import AcademicYearChoiceField

        programs = Program.objects.select_related("department").all().order_by("name")
        prog_id = request.GET.get("program", "").strip()
        sem_id = request.GET.get("semester", "").strip()
        acad_year = request.GET.get("academic_year", "").strip() or "2026-2027"

        semesters = Semester.objects.select_related("program").all().order_by("program__name", "number")
        if prog_id:
            semesters = semesters.filter(program_id=prog_id)

        selected_sem = None
        if sem_id:
            selected_sem = semesters.filter(id=sem_id).first()
        elif semesters.exists():
            selected_sem = semesters.first()

        divisions = list(Division.objects.filter(semester=selected_sem).order_by("name")) if selected_sem else []
        subjects = list(selected_sem.subjects.all().order_by("code")) if selected_sem else []
        teachers = list(
            TeacherProfile.objects.filter(status=TeacherProfile.Status.ACTIVE)
            .select_related("user")
            .order_by("user__first_name", "user__username")
        )

        ts_map = {}
        if selected_sem and subjects:
            for ts in TeacherSubject.objects.filter(subject__in=subjects).select_related("teacher"):
                ts_map[(ts.subject_id, ts.division_id, ts.academic_year or "")] = ts.teacher_id

        matrix_rows = []
        for subj in subjects:
            cells = []
            for div in divisions:
                tid = (
                    ts_map.get((subj.id, div.id, acad_year))
                    or ts_map.get((subj.id, div.id, ""))
                    or ts_map.get((subj.id, None, ""))
                )
                cells.append({"division": div, "teacher_id": tid})
            matrix_rows.append({"subject": subj, "cells": cells})

        ay_choices = [c[0] for c in AcademicYearChoiceField().choices if c[0]]
        if acad_year not in ay_choices:
            ay_choices.insert(0, acad_year)

        return render(
            request,
            self.template_name,
            {
                "programs": programs,
                "semesters": semesters,
                "selected_sem": selected_sem,
                "divisions": divisions,
                "teachers": teachers,
                "matrix_rows": matrix_rows,
                "current_program": prog_id,
                "current_semester": str(selected_sem.id) if selected_sem else "",
                "current_academic_year": acad_year,
                "academic_years": ay_choices,
            },
        )

    def post(self, request, *args, **kwargs):
        from django.db import transaction

        sem_id = request.POST.get("semester_id", "").strip()
        prog_id = request.POST.get("program_id", "").strip()
        acad_year = request.POST.get("academic_year", "").strip() or None
        selected_sem = get_object_or_404(Semester, id=sem_id)
        divisions = list(Division.objects.filter(semester=selected_sem))
        subjects = list(selected_sem.subjects.all())

        updated = 0
        with transaction.atomic():
            for subj in subjects:
                for div in divisions:
                    t_id = request.POST.get(f"assign_{subj.id}_{div.id}", "").strip()
                    if t_id:
                        TeacherSubject.objects.update_or_create(
                            subject=subj,
                            division=div,
                            academic_year=acad_year,
                            defaults={"teacher_id": t_id},
                        )
                        updated += 1
        messages.success(request, f"Saved {updated} division teacher assignment(s) for {selected_sem}.")
        return redirect(
            f"{reverse('staff:curriculum_matrix')}?program={prog_id}&semester={sem_id}&academic_year={acad_year or ''}"
        )


class AcademicSemesterCreateView(StaffRequiredMixin, View):
    """
    Handles creating a new Academic Semester.
    """

    template_name = "staff/academic/semesters/form.html"

    def get(self, request, *args, **kwargs):
        initial = {}
        prog_id = request.GET.get("program")
        if prog_id:
            initial["program"] = prog_id
        form = SemesterForm(initial=initial)
        return render(request, self.template_name, {"form": form, "is_edit": False})

    def post(self, request, *args, **kwargs):
        form = SemesterForm(data=request.POST)
        if form.is_valid():
            semester = form.save()
            messages.success(request, f"Semester {semester.number} for '{semester.program.code}' created successfully.")
            return redirect("staff:academic_semesters")
        return render(request, self.template_name, {"form": form, "is_edit": False})


class AcademicSemesterEditView(StaffRequiredMixin, View):
    """
    Handles editing an existing Academic Semester.
    """

    template_name = "staff/academic/semesters/form.html"

    def get(self, request, id, *args, **kwargs):
        semester = get_object_or_404(Semester.objects.select_related("program"), id=id)
        form = SemesterForm(instance=semester)
        return render(request, self.template_name, {"form": form, "semester": semester, "is_edit": True})

    def post(self, request, id, *args, **kwargs):
        semester = get_object_or_404(Semester.objects.select_related("program"), id=id)
        form = SemesterForm(instance=semester, data=request.POST)
        if form.is_valid():
            semester = form.save()
            messages.success(request, f"Semester {semester.number} for '{semester.program.code}' updated successfully.")
            return redirect("staff:academic_semesters")
        return render(request, self.template_name, {"form": form, "semester": semester, "is_edit": True})


class AcademicDivisionListView(StaffRequiredMixin, View):
    """
    Lists all Class Divisions with semester filtering, program filtering, and search.
    """

    template_name = "staff/academic/divisions/list.html"

    def get(self, request, *args, **kwargs):
        queryset = Division.objects.select_related(
            "semester", "semester__program", "semester__program__department"
        ).order_by("semester__program__name", "semester__number", "name")

        q = request.GET.get("q", "").strip()
        if q:
            queryset = queryset.filter(
                Q(name__icontains=q)
                | Q(semester__program__name__icontains=q)
                | Q(semester__program__code__icontains=q)
                | Q(semester__program__department__name__icontains=q)
                | Q(semester__program__department__code__icontains=q)
                | Q(semester__academic_year__icontains=q)
            )

        prog_id = request.GET.get("program", "").strip()
        if prog_id:
            queryset = queryset.filter(semester__program_id=prog_id)

        sem_id = request.GET.get("semester", "").strip()
        if sem_id:
            queryset = queryset.filter(semester_id=sem_id)

        total_divisions_count = Division.objects.count()
        programs = Program.objects.select_related("department").all().order_by("name")
        semesters_qs = Semester.objects.select_related("program").all().order_by("program__name", "number")
        if prog_id:
            semesters_qs = semesters_qs.filter(program_id=prog_id)
        divisions_qs = Division.objects.select_related("semester").all().order_by("name")
        if sem_id:
            divisions_qs = divisions_qs.filter(semester_id=sem_id)
        teachers_qs = TeacherProfile.objects.filter(status=TeacherProfile.Status.ACTIVE).select_related("user").order_by("user__first_name", "user__username")
        semesters = Semester.objects.select_related("program").all().order_by("program__name", "number")
        if prog_id:
            semesters = semesters.filter(program_id=prog_id)

        paginator = Paginator(queryset, 20)
        page_number = request.GET.get("page", 1)
        page_obj = paginator.get_page(page_number)

        query_params = request.GET.copy()
        if "page" in query_params:
            query_params.pop("page")
        preserved_querystring = query_params.urlencode()

        context = {
            "divisions": page_obj,
            "page_obj": page_obj,
            "paginator": paginator,
            "q": q,
            "current_program": prog_id,
            "current_semester": sem_id,
            "programs": programs,
            "semesters": semesters,
            "total_divisions_count": total_divisions_count,
            "preserved_querystring": preserved_querystring,
        }
        from django.utils.http import url_has_allowed_host_and_scheme
        next_url = request.GET.get("next", "").strip()
        if next_url and url_has_allowed_host_and_scheme(next_url, allowed_hosts={request.get_host()}):
            context["back_url"] = next_url
        else:
            context["back_url"] = reverse("staff:timetables")
        context["departments"] = Department.objects.all().order_by("name")
        context["programs"] = Program.objects.select_related("department").all().order_by("name")
        sem_subjects_map = {}
        for sem_obj in Semester.objects.prefetch_related("subjects").all():
            sem_subjects_map[str(sem_obj.id)] = [
                {
                    "id": str(subj.id),
                    "code": subj.code,
                    "name": subj.name,
                    "subject_type": subj.type,
                    "weekly_lectures": subj.weekly_lectures,
                    "weekly_practicals": subj.weekly_practicals,
                    "duration_minutes": subj.duration_minutes,
                    "practical_duration_minutes": subj.practical_duration_minutes or 120,
                }
                for subj in sem_obj.subjects.all().order_by("code")
            ]
        prog_subjects_map = {}
        for subj in Subject.objects.all().order_by("code"):
            prog_subjects_map.setdefault(str(subj.program_id), []).append({
                "id": str(subj.id),
                "code": subj.code,
                "name": subj.name,
            })
        teachers_list = [
            {"id": str(t.id), "name": t.user.get_full_name() or t.user.username, "code": t.employee_code}
            for t in TeacherProfile.objects.select_related("user").filter(status=TeacherProfile.Status.ACTIVE).order_by("user__first_name", "user__last_name")
        ]
        ts_map = {}
        sem_ts_map = {}
        for ts in TeacherSubject.objects.filter(division__isnull=False).select_related("division", "subject", "teacher"):
            key = f"{ts.division_id}|{ts.academic_year or ''}"
            ts_map.setdefault(key, {})[str(ts.subject_id)] = str(ts.teacher_id)
            if ts.division.semester_id:
                sem_ts_map.setdefault(str(ts.division.semester_id), {})[str(ts.subject_id)] = str(ts.teacher_id)

        context["spreadsheet_data"] = {
            "departments": [
                {"id": str(d.id), "name": d.name, "code": d.code}
                for d in Department.objects.all().order_by("name")
            ],
            "programs": [
                {
                    "id": str(p.id),
                    "name": p.name,
                    "code": p.code,
                    "department_id": str(p.department_id),
                    "duration_years": p.duration_years,
                }
                for p in Program.objects.select_related("department").all().order_by("name")
            ],
            "semesters": [
                {
                    "id": str(s.id),
                    "number": s.number,
                    "program_id": str(s.program_id),
                    "academic_year": s.academic_year,
                }
                for s in Semester.objects.select_related("program").all().order_by("program__name", "number")
            ],
            "divisions": [
                {
                    "id": str(div.id),
                    "name": div.name,
                    "semester_id": str(div.semester_id),
                    "capacity": div.capacity,
                }
                for div in Division.objects.select_related("semester", "semester__program").all().order_by(
                    "semester__program__name", "semester__number", "name"
                )
            ],
            "semester_subjects": sem_subjects_map,
            "program_subjects": prog_subjects_map,
            "teachers": teachers_list,
            "teacher_subjects": ts_map,
            "semester_teacher_subjects": sem_ts_map,
        }
        return render(request, self.template_name, context)


class TimetableCreateDraftView(StaffRequiredMixin, View):
    """Create a new editable DRAFT timetable by cloning a PUBLISHED timetable's slots."""

    def post(self, request, id, *args, **kwargs):
        from django.db import transaction
        from django.db.models import Max

        pub_tt = get_object_or_404(Timetable, id=id, status=Timetable.Status.PUBLISHED)
        with transaction.atomic():
            max_ver = (
                Timetable.objects.filter(
                    semester=pub_tt.semester, academic_year=pub_tt.academic_year
                ).aggregate(Max("version"))["version__max"]
                or 0
            )
            new_draft = Timetable.objects.create(
                semester=pub_tt.semester,
                academic_year=pub_tt.academic_year,
                version=max_ver + 1,
                status=Timetable.Status.DRAFT,
                created_by=request.user,
            )
            slots_to_copy = [
                TimetableSlot(
                    timetable=new_draft,
                    division=s.division,
                    subject=s.subject,
                    teacher=s.teacher,
                    classroom=s.classroom,
                    laboratory=s.laboratory,
                    day=s.day,
                    start_time=s.start_time,
                    end_time=s.end_time,
                    session_type=s.session_type,
                )
                for s in pub_tt.slots.all()
            ]
            if slots_to_copy:
                TimetableSlot.objects.bulk_create(slots_to_copy)
        messages.success(request, f"Created Draft v{new_draft.version} from Published v{pub_tt.version}.")
        return redirect("staff:timetable_detail", id=new_draft.id)


class TimetableWithdrawView(StaffRequiredMixin, View):
    """Withdraw an active PUBLISHED timetable by archiving it without deleting slots/history."""

    def post(self, request, id, *args, **kwargs):
        from django.db import transaction

        pub_tt = get_object_or_404(Timetable, id=id, status=Timetable.Status.PUBLISHED)
        with transaction.atomic():
            pub_tt.status = Timetable.Status.ARCHIVED
            pub_tt.save(update_fields=["status", "updated_at"])
        messages.success(request, f"Withdrew publication for v{pub_tt.version} (archived).")
        return redirect("staff:timetables")


class TimetableBulkDeleteOlderView(StaffRequiredMixin, View):
    """Permanently delete all timetable versions older than the latest 5 for a Semester + Academic Year."""

    def post(self, request, *args, **kwargs):
        from django.db import transaction
        from django.db.models import ProtectedError

        semester_id = request.POST.get("semester_id", "").strip()
        academic_year = request.POST.get("academic_year", "").strip()
        if not semester_id or not academic_year:
            messages.error(request, "Semester and Academic Year are required for bulk cleanup.")
            return redirect("staff:timetables")

        qs = Timetable.objects.filter(
            semester_id=semester_id, academic_year=academic_year
        ).order_by("-created_at", "-version", "-id")
        ids_to_delete = list(qs.values_list("id", flat=True)[5:])
        if not ids_to_delete:
            messages.info(request, "5 or fewer versions exist; no older versions to delete.")
        else:
            try:
                with transaction.atomic():
                    deleted_count, _ = Timetable.objects.filter(id__in=ids_to_delete).delete()
                messages.success(request, f"Deleted {len(ids_to_delete)} older timetable version(s).")
            except ProtectedError:
                messages.error(request, "Cannot delete older versions because one or more are referenced by protected records.")
        return redirect(f"{reverse('staff:timetables')}?history_semester={semester_id}&history_year={academic_year}")


class CurriculumMatrixView(StaffRequiredMixin, View):
    """Unified Semester Curriculum & Bulk Division Teacher Assignment Matrix."""

    template_name = "staff/academic/subjects/curriculum_matrix.html"

    def get(self, request, *args, **kwargs):
        from staff.forms import AcademicYearChoiceField

        programs = Program.objects.select_related("department").all().order_by("name")
        prog_id = request.GET.get("program", "").strip()
        sem_id = request.GET.get("semester", "").strip()
        acad_year = request.GET.get("academic_year", "").strip() or "2026-2027"

        semesters = Semester.objects.select_related("program").all().order_by("program__name", "number")
        if prog_id:
            semesters = semesters.filter(program_id=prog_id)

        selected_sem = None
        if sem_id:
            selected_sem = semesters.filter(id=sem_id).first()
        elif semesters.exists():
            selected_sem = semesters.first()

        divisions = list(Division.objects.filter(semester=selected_sem).order_by("name")) if selected_sem else []
        subjects = list(selected_sem.subjects.all().order_by("code")) if selected_sem else []
        teachers = list(
            TeacherProfile.objects.filter(status=TeacherProfile.Status.ACTIVE)
            .select_related("user")
            .order_by("user__first_name", "user__username")
        )

        ts_map = {}
        if selected_sem and subjects:
            for ts in TeacherSubject.objects.filter(subject__in=subjects).select_related("teacher"):
                ts_map[(ts.subject_id, ts.division_id, ts.academic_year or "")] = ts.teacher_id

        matrix_rows = []
        for subj in subjects:
            cells = []
            for div in divisions:
                tid = (
                    ts_map.get((subj.id, div.id, acad_year))
                    or ts_map.get((subj.id, div.id, ""))
                    or ts_map.get((subj.id, None, ""))
                )
                cells.append({"division": div, "teacher_id": tid})
            matrix_rows.append({"subject": subj, "cells": cells})

        ay_choices = [c[0] for c in AcademicYearChoiceField().choices if c[0]]
        if acad_year not in ay_choices:
            ay_choices.insert(0, acad_year)

        return render(
            request,
            self.template_name,
            {
                "programs": programs,
                "semesters": semesters,
                "selected_sem": selected_sem,
                "divisions": divisions,
                "teachers": teachers,
                "matrix_rows": matrix_rows,
                "current_program": prog_id,
                "current_semester": str(selected_sem.id) if selected_sem else "",
                "current_academic_year": acad_year,
                "academic_years": ay_choices,
            },
        )

    def post(self, request, *args, **kwargs):
        from django.db import transaction

        sem_id = request.POST.get("semester_id", "").strip()
        prog_id = request.POST.get("program_id", "").strip()
        acad_year = request.POST.get("academic_year", "").strip() or None
        selected_sem = get_object_or_404(Semester, id=sem_id)
        divisions = list(Division.objects.filter(semester=selected_sem))
        subjects = list(selected_sem.subjects.all())

        updated = 0
        with transaction.atomic():
            for subj in subjects:
                for div in divisions:
                    t_id = request.POST.get(f"assign_{subj.id}_{div.id}", "").strip()
                    if t_id:
                        TeacherSubject.objects.update_or_create(
                            subject=subj,
                            division=div,
                            academic_year=acad_year,
                            defaults={"teacher_id": t_id},
                        )
                        updated += 1
        messages.success(request, f"Saved {updated} division teacher assignment(s) for {selected_sem}.")
        return redirect(
            f"{reverse('staff:curriculum_matrix')}?program={prog_id}&semester={sem_id}&academic_year={acad_year or ''}"
        )


class TimetableDeleteView(StaffRequiredMixin, View):
    """Permanently delete a regular timetable version and its slots (POST-only)."""

    def post(self, request, id, *args, **kwargs):
        from django.db import transaction
        from django.db.models import ProtectedError

        tt = get_object_or_404(Timetable, id=id)
        label = f"{tt.semester} ({tt.academic_year}) v{tt.version} [{tt.status}]"
        try:
            with transaction.atomic():
                tt.delete()
            messages.success(request, f"Deleted timetable {label}.")
        except ProtectedError:
            messages.error(request, f"Cannot delete {label} because it is referenced by protected records.")
        return redirect("staff:timetables")


class TimetableBulkDeleteOlderView(StaffRequiredMixin, View):
    """Permanently delete all timetable versions older than the latest 5 for a Semester + Academic Year."""

    def post(self, request, *args, **kwargs):
        from django.db import transaction
        from django.db.models import ProtectedError

        semester_id = request.POST.get("semester_id", "").strip()
        academic_year = request.POST.get("academic_year", "").strip()
        if not semester_id or not academic_year:
            messages.error(request, "Semester and Academic Year are required for bulk cleanup.")
            return redirect("staff:timetables")

        qs = Timetable.objects.filter(
            semester_id=semester_id, academic_year=academic_year
        ).order_by("-created_at", "-version", "-id")
        ids_to_delete = list(qs.values_list("id", flat=True)[5:])
        if not ids_to_delete:
            messages.info(request, "5 or fewer versions exist; no older versions to delete.")
        else:
            try:
                with transaction.atomic():
                    deleted_count, _ = Timetable.objects.filter(id__in=ids_to_delete).delete()
                messages.success(request, f"Deleted {len(ids_to_delete)} older timetable version(s).")
            except ProtectedError:
                messages.error(request, "Cannot delete older versions because one or more are referenced by protected records.")
        return redirect(f"{reverse('staff:timetables')}?history_semester={semester_id}&history_year={academic_year}")


class CurriculumMatrixView(StaffRequiredMixin, View):
    """Unified Semester Curriculum & Bulk Division Teacher Assignment Matrix."""

    template_name = "staff/academic/subjects/curriculum_matrix.html"

    def get(self, request, *args, **kwargs):
        from staff.forms import AcademicYearChoiceField

        programs = Program.objects.select_related("department").all().order_by("name")
        prog_id = request.GET.get("program", "").strip()
        sem_id = request.GET.get("semester", "").strip()
        acad_year = request.GET.get("academic_year", "").strip() or "2026-2027"

        semesters = Semester.objects.select_related("program").all().order_by("program__name", "number")
        if prog_id:
            semesters = semesters.filter(program_id=prog_id)

        selected_sem = None
        if sem_id:
            selected_sem = semesters.filter(id=sem_id).first()
        elif semesters.exists():
            selected_sem = semesters.first()

        divisions = list(Division.objects.filter(semester=selected_sem).order_by("name")) if selected_sem else []
        subjects = list(selected_sem.subjects.all().order_by("code")) if selected_sem else []
        teachers = list(
            TeacherProfile.objects.filter(status=TeacherProfile.Status.ACTIVE)
            .select_related("user")
            .order_by("user__first_name", "user__username")
        )

        ts_map = {}
        if selected_sem and subjects:
            for ts in TeacherSubject.objects.filter(subject__in=subjects).select_related("teacher"):
                ts_map[(ts.subject_id, ts.division_id, ts.academic_year or "")] = ts.teacher_id

        matrix_rows = []
        for subj in subjects:
            cells = []
            for div in divisions:
                tid = (
                    ts_map.get((subj.id, div.id, acad_year))
                    or ts_map.get((subj.id, div.id, ""))
                    or ts_map.get((subj.id, None, ""))
                )
                cells.append({"division": div, "teacher_id": tid})
            matrix_rows.append({"subject": subj, "cells": cells})

        ay_choices = [c[0] for c in AcademicYearChoiceField().choices if c[0]]
        if acad_year not in ay_choices:
            ay_choices.insert(0, acad_year)

        return render(
            request,
            self.template_name,
            {
                "programs": programs,
                "semesters": semesters,
                "selected_sem": selected_sem,
                "divisions": divisions,
                "teachers": teachers,
                "matrix_rows": matrix_rows,
                "current_program": prog_id,
                "current_semester": str(selected_sem.id) if selected_sem else "",
                "current_academic_year": acad_year,
                "academic_years": ay_choices,
            },
        )

    def post(self, request, *args, **kwargs):
        from django.db import transaction

        sem_id = request.POST.get("semester_id", "").strip()
        prog_id = request.POST.get("program_id", "").strip()
        acad_year = request.POST.get("academic_year", "").strip() or None
        selected_sem = get_object_or_404(Semester, id=sem_id)
        divisions = list(Division.objects.filter(semester=selected_sem))
        subjects = list(selected_sem.subjects.all())

        updated = 0
        with transaction.atomic():
            for subj in subjects:
                for div in divisions:
                    t_id = request.POST.get(f"assign_{subj.id}_{div.id}", "").strip()
                    if t_id:
                        TeacherSubject.objects.update_or_create(
                            subject=subj,
                            division=div,
                            academic_year=acad_year,
                            defaults={"teacher_id": t_id},
                        )
                        updated += 1
        messages.success(request, f"Saved {updated} division teacher assignment(s) for {selected_sem}.")
        return redirect(
            f"{reverse('staff:curriculum_matrix')}?program={prog_id}&semester={sem_id}&academic_year={acad_year or ''}"
        )


class AcademicDivisionCreateView(StaffRequiredMixin, View):
    """
    Handles creating a new Class Division.
    """

    template_name = "staff/academic/divisions/form.html"

    def get(self, request, *args, **kwargs):
        initial = {}
        sem_id = request.GET.get("semester")
        if sem_id:
            initial["semester"] = sem_id
        form = DivisionForm(initial=initial)
        return render(request, self.template_name, {"form": form, "is_edit": False})

    def post(self, request, *args, **kwargs):
        form = DivisionForm(data=request.POST)
        if form.is_valid():
            division = form.save()
            messages.success(request, f"Division '{division.name}' for {division.semester} created successfully.")
            return redirect("staff:academic_divisions")
        return render(request, self.template_name, {"form": form, "is_edit": False})


class AcademicDivisionEditView(StaffRequiredMixin, View):
    """
    Handles editing an existing Class Division.
    """

    template_name = "staff/academic/divisions/form.html"

    def get(self, request, id, *args, **kwargs):
        division = get_object_or_404(Division.objects.select_related("semester", "semester__program"), id=id)
        form = DivisionForm(instance=division)
        return render(request, self.template_name, {"form": form, "division": division, "is_edit": True})

    def post(self, request, id, *args, **kwargs):
        division = get_object_or_404(Division.objects.select_related("semester", "semester__program"), id=id)
        form = DivisionForm(instance=division, data=request.POST)
        if form.is_valid():
            division = form.save()
            messages.success(request, f"Division '{division.name}' for {division.semester} updated successfully.")
            return redirect("staff:academic_divisions")
        return render(request, self.template_name, {"form": form, "division": division, "is_edit": True})


class TimetableCreateDraftView(StaffRequiredMixin, View):
    """Create a new editable DRAFT timetable by cloning a PUBLISHED timetable's slots."""

    def post(self, request, id, *args, **kwargs):
        from django.db import transaction
        from django.db.models import Max

        pub_tt = get_object_or_404(Timetable, id=id, status=Timetable.Status.PUBLISHED)
        with transaction.atomic():
            max_ver = (
                Timetable.objects.filter(
                    semester=pub_tt.semester, academic_year=pub_tt.academic_year
                ).aggregate(Max("version"))["version__max"]
                or 0
            )
            new_draft = Timetable.objects.create(
                semester=pub_tt.semester,
                academic_year=pub_tt.academic_year,
                version=max_ver + 1,
                status=Timetable.Status.DRAFT,
                created_by=request.user,
            )
            slots_to_copy = [
                TimetableSlot(
                    timetable=new_draft,
                    division=s.division,
                    subject=s.subject,
                    teacher=s.teacher,
                    classroom=s.classroom,
                    laboratory=s.laboratory,
                    day=s.day,
                    start_time=s.start_time,
                    end_time=s.end_time,
                    session_type=s.session_type,
                )
                for s in pub_tt.slots.all()
            ]
            if slots_to_copy:
                TimetableSlot.objects.bulk_create(slots_to_copy)
        messages.success(request, f"Created Draft v{new_draft.version} from Published v{pub_tt.version}.")
        return redirect("staff:timetable_detail", id=new_draft.id)


class TimetableWithdrawView(StaffRequiredMixin, View):
    """Withdraw an active PUBLISHED timetable by archiving it without deleting slots/history."""

    def post(self, request, id, *args, **kwargs):
        from django.db import transaction

        pub_tt = get_object_or_404(Timetable, id=id, status=Timetable.Status.PUBLISHED)
        with transaction.atomic():
            pub_tt.status = Timetable.Status.ARCHIVED
            pub_tt.save(update_fields=["status", "updated_at"])
        messages.success(request, f"Withdrew publication for v{pub_tt.version} (archived).")
        return redirect("staff:timetables")


class TimetableBulkDeleteOlderView(StaffRequiredMixin, View):
    """Permanently delete all timetable versions older than the latest 5 for a Semester + Academic Year."""

    def post(self, request, *args, **kwargs):
        from django.db import transaction
        from django.db.models import ProtectedError

        semester_id = request.POST.get("semester_id", "").strip()
        academic_year = request.POST.get("academic_year", "").strip()
        if not semester_id or not academic_year:
            messages.error(request, "Semester and Academic Year are required for bulk cleanup.")
            return redirect("staff:timetables")

        qs = Timetable.objects.filter(
            semester_id=semester_id, academic_year=academic_year
        ).order_by("-created_at", "-version", "-id")
        ids_to_delete = list(qs.values_list("id", flat=True)[5:])
        if not ids_to_delete:
            messages.info(request, "5 or fewer versions exist; no older versions to delete.")
        else:
            try:
                with transaction.atomic():
                    deleted_count, _ = Timetable.objects.filter(id__in=ids_to_delete).delete()
                messages.success(request, f"Deleted {len(ids_to_delete)} older timetable version(s).")
            except ProtectedError:
                messages.error(request, "Cannot delete older versions because one or more are referenced by protected records.")
        return redirect(f"{reverse('staff:timetables')}?history_semester={semester_id}&history_year={academic_year}")


class CurriculumMatrixView(StaffRequiredMixin, View):
    """Unified Semester Curriculum & Bulk Division Teacher Assignment Matrix."""

    template_name = "staff/academic/subjects/curriculum_matrix.html"

    def get(self, request, *args, **kwargs):
        from staff.forms import AcademicYearChoiceField

        programs = Program.objects.select_related("department").all().order_by("name")
        prog_id = request.GET.get("program", "").strip()
        sem_id = request.GET.get("semester", "").strip()
        acad_year = request.GET.get("academic_year", "").strip() or "2026-2027"

        semesters = Semester.objects.select_related("program").all().order_by("program__name", "number")
        if prog_id:
            semesters = semesters.filter(program_id=prog_id)

        selected_sem = None
        if sem_id:
            selected_sem = semesters.filter(id=sem_id).first()
        elif semesters.exists():
            selected_sem = semesters.first()

        divisions = list(Division.objects.filter(semester=selected_sem).order_by("name")) if selected_sem else []
        subjects = list(selected_sem.subjects.all().order_by("code")) if selected_sem else []
        teachers = list(
            TeacherProfile.objects.filter(status=TeacherProfile.Status.ACTIVE)
            .select_related("user")
            .order_by("user__first_name", "user__username")
        )

        ts_map = {}
        if selected_sem and subjects:
            for ts in TeacherSubject.objects.filter(subject__in=subjects).select_related("teacher"):
                ts_map[(ts.subject_id, ts.division_id, ts.academic_year or "")] = ts.teacher_id

        matrix_rows = []
        for subj in subjects:
            cells = []
            for div in divisions:
                tid = (
                    ts_map.get((subj.id, div.id, acad_year))
                    or ts_map.get((subj.id, div.id, ""))
                    or ts_map.get((subj.id, None, ""))
                )
                cells.append({"division": div, "teacher_id": tid})
            matrix_rows.append({"subject": subj, "cells": cells})

        ay_choices = [c[0] for c in AcademicYearChoiceField().choices if c[0]]
        if acad_year not in ay_choices:
            ay_choices.insert(0, acad_year)

        return render(
            request,
            self.template_name,
            {
                "programs": programs,
                "semesters": semesters,
                "selected_sem": selected_sem,
                "divisions": divisions,
                "teachers": teachers,
                "matrix_rows": matrix_rows,
                "current_program": prog_id,
                "current_semester": str(selected_sem.id) if selected_sem else "",
                "current_academic_year": acad_year,
                "academic_years": ay_choices,
            },
        )

    def post(self, request, *args, **kwargs):
        from django.db import transaction

        sem_id = request.POST.get("semester_id", "").strip()
        prog_id = request.POST.get("program_id", "").strip()
        acad_year = request.POST.get("academic_year", "").strip() or None
        selected_sem = get_object_or_404(Semester, id=sem_id)
        divisions = list(Division.objects.filter(semester=selected_sem))
        subjects = list(selected_sem.subjects.all())

        updated = 0
        with transaction.atomic():
            for subj in subjects:
                for div in divisions:
                    t_id = request.POST.get(f"assign_{subj.id}_{div.id}", "").strip()
                    if t_id:
                        TeacherSubject.objects.update_or_create(
                            subject=subj,
                            division=div,
                            academic_year=acad_year,
                            defaults={"teacher_id": t_id},
                        )
                        updated += 1
        messages.success(request, f"Saved {updated} division teacher assignment(s) for {selected_sem}.")
        return redirect(
            f"{reverse('staff:curriculum_matrix')}?program={prog_id}&semester={sem_id}&academic_year={acad_year or ''}"
        )


class TimetableDeleteView(StaffRequiredMixin, View):
    """Permanently delete a regular timetable version and its slots (POST-only)."""

    def post(self, request, id, *args, **kwargs):
        from django.db import transaction
        from django.db.models import ProtectedError

        tt = get_object_or_404(Timetable, id=id)
        label = f"{tt.semester} ({tt.academic_year}) v{tt.version} [{tt.status}]"
        try:
            with transaction.atomic():
                tt.delete()
            messages.success(request, f"Deleted timetable {label}.")
        except ProtectedError:
            messages.error(request, f"Cannot delete {label} because it is referenced by protected records.")
        return redirect("staff:timetables")


class TimetableBulkDeleteOlderView(StaffRequiredMixin, View):
    """Permanently delete all timetable versions older than the latest 5 for a Semester + Academic Year."""

    def post(self, request, *args, **kwargs):
        from django.db import transaction
        from django.db.models import ProtectedError

        semester_id = request.POST.get("semester_id", "").strip()
        academic_year = request.POST.get("academic_year", "").strip()
        if not semester_id or not academic_year:
            messages.error(request, "Semester and Academic Year are required for bulk cleanup.")
            return redirect("staff:timetables")

        qs = Timetable.objects.filter(
            semester_id=semester_id, academic_year=academic_year
        ).order_by("-created_at", "-version", "-id")
        ids_to_delete = list(qs.values_list("id", flat=True)[5:])
        if not ids_to_delete:
            messages.info(request, "5 or fewer versions exist; no older versions to delete.")
        else:
            try:
                with transaction.atomic():
                    deleted_count, _ = Timetable.objects.filter(id__in=ids_to_delete).delete()
                messages.success(request, f"Deleted {len(ids_to_delete)} older timetable version(s).")
            except ProtectedError:
                messages.error(request, "Cannot delete older versions because one or more are referenced by protected records.")
        return redirect(f"{reverse('staff:timetables')}?history_semester={semester_id}&history_year={academic_year}")


class CurriculumMatrixView(StaffRequiredMixin, View):
    """Unified Semester Curriculum & Bulk Division Teacher Assignment Matrix."""

    template_name = "staff/academic/subjects/curriculum_matrix.html"

    def get(self, request, *args, **kwargs):
        from staff.forms import AcademicYearChoiceField

        programs = Program.objects.select_related("department").all().order_by("name")
        prog_id = request.GET.get("program", "").strip()
        sem_id = request.GET.get("semester", "").strip()
        acad_year = request.GET.get("academic_year", "").strip() or "2026-2027"

        semesters = Semester.objects.select_related("program").all().order_by("program__name", "number")
        if prog_id:
            semesters = semesters.filter(program_id=prog_id)

        selected_sem = None
        if sem_id:
            selected_sem = semesters.filter(id=sem_id).first()
        elif semesters.exists():
            selected_sem = semesters.first()

        divisions = list(Division.objects.filter(semester=selected_sem).order_by("name")) if selected_sem else []
        subjects = list(selected_sem.subjects.all().order_by("code")) if selected_sem else []
        teachers = list(
            TeacherProfile.objects.filter(status=TeacherProfile.Status.ACTIVE)
            .select_related("user")
            .order_by("user__first_name", "user__username")
        )

        ts_map = {}
        if selected_sem and subjects:
            for ts in TeacherSubject.objects.filter(subject__in=subjects).select_related("teacher"):
                ts_map[(ts.subject_id, ts.division_id, ts.academic_year or "")] = ts.teacher_id

        matrix_rows = []
        for subj in subjects:
            cells = []
            for div in divisions:
                tid = (
                    ts_map.get((subj.id, div.id, acad_year))
                    or ts_map.get((subj.id, div.id, ""))
                    or ts_map.get((subj.id, None, ""))
                )
                cells.append({"division": div, "teacher_id": tid})
            matrix_rows.append({"subject": subj, "cells": cells})

        ay_choices = [c[0] for c in AcademicYearChoiceField().choices if c[0]]
        if acad_year not in ay_choices:
            ay_choices.insert(0, acad_year)

        return render(
            request,
            self.template_name,
            {
                "programs": programs,
                "semesters": semesters,
                "selected_sem": selected_sem,
                "divisions": divisions,
                "teachers": teachers,
                "matrix_rows": matrix_rows,
                "current_program": prog_id,
                "current_semester": str(selected_sem.id) if selected_sem else "",
                "current_academic_year": acad_year,
                "academic_years": ay_choices,
            },
        )

    def post(self, request, *args, **kwargs):
        from django.db import transaction

        sem_id = request.POST.get("semester_id", "").strip()
        prog_id = request.POST.get("program_id", "").strip()
        acad_year = request.POST.get("academic_year", "").strip() or None
        selected_sem = get_object_or_404(Semester, id=sem_id)
        divisions = list(Division.objects.filter(semester=selected_sem))
        subjects = list(selected_sem.subjects.all())

        updated = 0
        with transaction.atomic():
            for subj in subjects:
                for div in divisions:
                    t_id = request.POST.get(f"assign_{subj.id}_{div.id}", "").strip()
                    if t_id:
                        TeacherSubject.objects.update_or_create(
                            subject=subj,
                            division=div,
                            academic_year=acad_year,
                            defaults={"teacher_id": t_id},
                        )
                        updated += 1
        messages.success(request, f"Saved {updated} division teacher assignment(s) for {selected_sem}.")
        return redirect(
            f"{reverse('staff:curriculum_matrix')}?program={prog_id}&semester={sem_id}&academic_year={acad_year or ''}"
        )





# ==============================================================================
# SUBJECT MANAGEMENT VIEWS
# ==============================================================================

class AcademicSubjectListView(StaffRequiredMixin, View):
    """
    Lists all Curricular Subjects / Courses with program filtering, type filtering, and search.
    """

    template_name = "staff/academic/subjects/list.html"

    def post(self, request, *args, **kwargs):
        from django.db import transaction

        subject_id = request.POST.get("subject_id", "").strip()
        teacher_id = request.POST.get("teacher_id", "").strip()
        division_id = request.POST.get("division_id", "").strip() or None
        academic_year = request.POST.get("academic_year", "").strip() or None
        next_url = request.POST.get("next", "").strip() or reverse("staff:academic_subjects")

        if not subject_id or not teacher_id:
            messages.error(request, "Subject and Teacher are required.")
            return redirect(next_url)

        subject = get_object_or_404(Subject, id=subject_id)
        teacher = get_object_or_404(TeacherProfile, id=teacher_id)
        division = get_object_or_404(Division, id=division_id) if division_id else None

        with transaction.atomic():
            TeacherSubject.objects.update_or_create(
                subject=subject,
                division=division,
                academic_year=academic_year,
                defaults={"teacher": teacher},
            )
        messages.success(
            request,
            f"Assigned {teacher.user.get_full_name() or teacher.user.username} to {subject.code}"
            + (f" ({division.name})" if division else " (Global)"),
        )
        return redirect(next_url)

    def get(self, request, *args, **kwargs):
        queryset = Subject.objects.select_related(
            "program", "program__department"
        ).prefetch_related("teacher_subjects__teacher__user").order_by("program__name", "code")

        q = request.GET.get("q", "").strip()
        if q:
            queryset = queryset.filter(
                Q(name__icontains=q)
                | Q(code__icontains=q)
                | Q(program__name__icontains=q)
                | Q(program__code__icontains=q)
                | Q(program__department__name__icontains=q)
                | Q(program__department__code__icontains=q)
            )

        prog_id = request.GET.get("program", "").strip()
        if prog_id:
            queryset = queryset.filter(program_id=prog_id)

        sem_id = request.GET.get("semester", "").strip()
        if sem_id:
            queryset = queryset.filter(semesters__id=sem_id).distinct()

        div_id = request.GET.get("division", "").strip()
        acad_year = request.GET.get("academic_year", "").strip()

        subj_type = request.GET.get("type", "").strip().upper()
        if subj_type in [choice[0] for choice in Subject.Type.choices]:
            queryset = queryset.filter(type=subj_type)

        total_subjects_count = queryset.count()
        lecture_count = queryset.filter(
            Q(weekly_lectures__gt=0) | Q(type=Subject.Type.LECTURE)
        ).distinct().count()
        practical_count = queryset.filter(
            Q(weekly_practicals__gt=0) | Q(type=Subject.Type.PRACTICAL)
        ).distinct().count()
        tutorial_count = queryset.filter(
            type=Subject.Type.TUTORIAL
        ).distinct().count()

        programs = Program.objects.select_related("department").all().order_by("name")
        semesters_qs = Semester.objects.select_related("program").all().order_by("program__name", "number")
        if prog_id:
            semesters_qs = semesters_qs.filter(program_id=prog_id)
        divisions_qs = Division.objects.select_related("semester").all().order_by("name")
        if sem_id:
            divisions_qs = divisions_qs.filter(semester_id=sem_id)
        teachers_qs = TeacherProfile.objects.filter(status=TeacherProfile.Status.ACTIVE).select_related("user").order_by("user__first_name", "user__username")

        paginator = Paginator(queryset, 20)
        page_number = request.GET.get("page", 1)
        page_obj = paginator.get_page(page_number)
        for subj in page_obj:
            seen_tids = set()
            unique_t = []
            for ts in subj.teacher_subjects.all():
                if ts.teacher_id not in seen_tids:
                    seen_tids.add(ts.teacher_id)
                    unique_t.append(ts.teacher)
            subj.unique_teachers = unique_t

        query_params = request.GET.copy()
        if "page" in query_params:
            query_params.pop("page")
        preserved_querystring = query_params.urlencode()

        context = {
            "subjects": page_obj,
            "page_obj": page_obj,
            "paginator": paginator,
            "q": q,
            "current_program": prog_id,
            "current_type": subj_type,
            "programs": programs,
            "semesters": semesters_qs,
            "divisions": divisions_qs,
            "teachers": teachers_qs,
            "current_semester": sem_id,
            "current_division": div_id,
            "current_academic_year": acad_year,
            "type_choices": Subject.Type.choices,
            "total_subjects_count": total_subjects_count,
            "lecture_count": lecture_count,
            "practical_count": practical_count,
            "tutorial_count": tutorial_count,
            "preserved_querystring": preserved_querystring,
        }
        from django.utils.http import url_has_allowed_host_and_scheme
        next_url = request.GET.get("next", "").strip()
        if next_url and url_has_allowed_host_and_scheme(next_url, allowed_hosts={request.get_host()}):
            context["back_url"] = next_url
        else:
            context["back_url"] = reverse("staff:timetables")
        context["departments"] = Department.objects.all().order_by("name")
        context["programs"] = Program.objects.select_related("department").all().order_by("name")
        sem_subjects_map = {}
        for sem_obj in Semester.objects.prefetch_related("subjects").all():
            sem_subjects_map[str(sem_obj.id)] = [
                {
                    "id": str(subj.id),
                    "code": subj.code,
                    "name": subj.name,
                    "subject_type": subj.type,
                    "weekly_lectures": subj.weekly_lectures,
                    "weekly_practicals": subj.weekly_practicals,
                    "duration_minutes": subj.duration_minutes,
                    "practical_duration_minutes": subj.practical_duration_minutes or 120,
                }
                for subj in sem_obj.subjects.all().order_by("code")
            ]
        prog_subjects_map = {}
        for subj in Subject.objects.all().order_by("code"):
            prog_subjects_map.setdefault(str(subj.program_id), []).append({
                "id": str(subj.id),
                "code": subj.code,
                "name": subj.name,
            })
        teachers_list = [
            {"id": str(t.id), "name": t.user.get_full_name() or t.user.username, "code": t.employee_code}
            for t in TeacherProfile.objects.select_related("user").filter(status=TeacherProfile.Status.ACTIVE).order_by("user__first_name", "user__last_name")
        ]
        ts_map = {}
        sem_ts_map = {}
        for ts in TeacherSubject.objects.filter(division__isnull=False).select_related("division", "subject", "teacher"):
            key = f"{ts.division_id}|{ts.academic_year or ''}"
            ts_map.setdefault(key, {})[str(ts.subject_id)] = str(ts.teacher_id)
            if ts.division.semester_id:
                sem_ts_map.setdefault(str(ts.division.semester_id), {})[str(ts.subject_id)] = str(ts.teacher_id)

        context["spreadsheet_data"] = {
            "departments": [
                {"id": str(d.id), "name": d.name, "code": d.code}
                for d in Department.objects.all().order_by("name")
            ],
            "programs": [
                {
                    "id": str(p.id),
                    "name": p.name,
                    "code": p.code,
                    "department_id": str(p.department_id),
                    "duration_years": p.duration_years,
                }
                for p in Program.objects.select_related("department").all().order_by("name")
            ],
            "semesters": [
                {
                    "id": str(s.id),
                    "number": s.number,
                    "program_id": str(s.program_id),
                    "academic_year": s.academic_year,
                }
                for s in Semester.objects.select_related("program").all().order_by("program__name", "number")
            ],
            "divisions": [
                {
                    "id": str(div.id),
                    "name": div.name,
                    "semester_id": str(div.semester_id),
                    "capacity": div.capacity,
                }
                for div in Division.objects.select_related("semester", "semester__program").all().order_by(
                    "semester__program__name", "semester__number", "name"
                )
            ],
            "semester_subjects": sem_subjects_map,
            "program_subjects": prog_subjects_map,
            "teachers": teachers_list,
            "teacher_subjects": ts_map,
            "semester_teacher_subjects": sem_ts_map,
        }
        return render(request, self.template_name, context)


class TimetableCreateDraftView(StaffRequiredMixin, View):
    """Create a new editable DRAFT timetable by cloning a PUBLISHED timetable's slots."""

    def post(self, request, id, *args, **kwargs):
        from django.db import transaction
        from django.db.models import Max

        pub_tt = get_object_or_404(Timetable, id=id, status=Timetable.Status.PUBLISHED)
        with transaction.atomic():
            max_ver = (
                Timetable.objects.filter(
                    semester=pub_tt.semester, academic_year=pub_tt.academic_year
                ).aggregate(Max("version"))["version__max"]
                or 0
            )
            new_draft = Timetable.objects.create(
                semester=pub_tt.semester,
                academic_year=pub_tt.academic_year,
                version=max_ver + 1,
                status=Timetable.Status.DRAFT,
                created_by=request.user,
            )
            slots_to_copy = [
                TimetableSlot(
                    timetable=new_draft,
                    division=s.division,
                    subject=s.subject,
                    teacher=s.teacher,
                    classroom=s.classroom,
                    laboratory=s.laboratory,
                    day=s.day,
                    start_time=s.start_time,
                    end_time=s.end_time,
                    session_type=s.session_type,
                )
                for s in pub_tt.slots.all()
            ]
            if slots_to_copy:
                TimetableSlot.objects.bulk_create(slots_to_copy)
        messages.success(request, f"Created Draft v{new_draft.version} from Published v{pub_tt.version}.")
        return redirect("staff:timetable_detail", id=new_draft.id)


class TimetableWithdrawView(StaffRequiredMixin, View):
    """Withdraw an active PUBLISHED timetable by archiving it without deleting slots/history."""

    def post(self, request, id, *args, **kwargs):
        from django.db import transaction

        pub_tt = get_object_or_404(Timetable, id=id, status=Timetable.Status.PUBLISHED)
        with transaction.atomic():
            pub_tt.status = Timetable.Status.ARCHIVED
            pub_tt.save(update_fields=["status", "updated_at"])
        messages.success(request, f"Withdrew publication for v{pub_tt.version} (archived).")
        return redirect("staff:timetables")


class TimetableBulkDeleteOlderView(StaffRequiredMixin, View):
    """Permanently delete all timetable versions older than the latest 5 for a Semester + Academic Year."""

    def post(self, request, *args, **kwargs):
        from django.db import transaction
        from django.db.models import ProtectedError

        semester_id = request.POST.get("semester_id", "").strip()
        academic_year = request.POST.get("academic_year", "").strip()
        if not semester_id or not academic_year:
            messages.error(request, "Semester and Academic Year are required for bulk cleanup.")
            return redirect("staff:timetables")

        qs = Timetable.objects.filter(
            semester_id=semester_id, academic_year=academic_year
        ).order_by("-created_at", "-version", "-id")
        ids_to_delete = list(qs.values_list("id", flat=True)[5:])
        if not ids_to_delete:
            messages.info(request, "5 or fewer versions exist; no older versions to delete.")
        else:
            try:
                with transaction.atomic():
                    deleted_count, _ = Timetable.objects.filter(id__in=ids_to_delete).delete()
                messages.success(request, f"Deleted {len(ids_to_delete)} older timetable version(s).")
            except ProtectedError:
                messages.error(request, "Cannot delete older versions because one or more are referenced by protected records.")
        return redirect(f"{reverse('staff:timetables')}?history_semester={semester_id}&history_year={academic_year}")


class CurriculumMatrixView(StaffRequiredMixin, View):
    """Unified Semester Curriculum & Bulk Division Teacher Assignment Matrix."""

    template_name = "staff/academic/subjects/curriculum_matrix.html"

    def get(self, request, *args, **kwargs):
        from staff.forms import AcademicYearChoiceField

        programs = Program.objects.select_related("department").all().order_by("name")
        prog_id = request.GET.get("program", "").strip()
        sem_id = request.GET.get("semester", "").strip()
        acad_year = request.GET.get("academic_year", "").strip() or "2026-2027"

        semesters = Semester.objects.select_related("program").all().order_by("program__name", "number")
        if prog_id:
            semesters = semesters.filter(program_id=prog_id)

        selected_sem = None
        if sem_id:
            selected_sem = semesters.filter(id=sem_id).first()
        elif semesters.exists():
            selected_sem = semesters.first()

        divisions = list(Division.objects.filter(semester=selected_sem).order_by("name")) if selected_sem else []
        subjects = list(selected_sem.subjects.all().order_by("code")) if selected_sem else []
        teachers = list(
            TeacherProfile.objects.filter(status=TeacherProfile.Status.ACTIVE)
            .select_related("user")
            .order_by("user__first_name", "user__username")
        )

        ts_map = {}
        if selected_sem and subjects:
            for ts in TeacherSubject.objects.filter(subject__in=subjects).select_related("teacher"):
                ts_map[(ts.subject_id, ts.division_id, ts.academic_year or "")] = ts.teacher_id

        matrix_rows = []
        for subj in subjects:
            cells = []
            for div in divisions:
                tid = (
                    ts_map.get((subj.id, div.id, acad_year))
                    or ts_map.get((subj.id, div.id, ""))
                    or ts_map.get((subj.id, None, ""))
                )
                cells.append({"division": div, "teacher_id": tid})
            matrix_rows.append({"subject": subj, "cells": cells})

        ay_choices = [c[0] for c in AcademicYearChoiceField().choices if c[0]]
        if acad_year not in ay_choices:
            ay_choices.insert(0, acad_year)

        return render(
            request,
            self.template_name,
            {
                "programs": programs,
                "semesters": semesters,
                "selected_sem": selected_sem,
                "divisions": divisions,
                "teachers": teachers,
                "matrix_rows": matrix_rows,
                "current_program": prog_id,
                "current_semester": str(selected_sem.id) if selected_sem else "",
                "current_academic_year": acad_year,
                "academic_years": ay_choices,
            },
        )

    def post(self, request, *args, **kwargs):
        from django.db import transaction

        sem_id = request.POST.get("semester_id", "").strip()
        prog_id = request.POST.get("program_id", "").strip()
        acad_year = request.POST.get("academic_year", "").strip() or None
        selected_sem = get_object_or_404(Semester, id=sem_id)
        divisions = list(Division.objects.filter(semester=selected_sem))
        subjects = list(selected_sem.subjects.all())

        updated = 0
        with transaction.atomic():
            for subj in subjects:
                for div in divisions:
                    t_id = request.POST.get(f"assign_{subj.id}_{div.id}", "").strip()
                    if t_id:
                        TeacherSubject.objects.update_or_create(
                            subject=subj,
                            division=div,
                            academic_year=acad_year,
                            defaults={"teacher_id": t_id},
                        )
                        updated += 1
        messages.success(request, f"Saved {updated} division teacher assignment(s) for {selected_sem}.")
        return redirect(
            f"{reverse('staff:curriculum_matrix')}?program={prog_id}&semester={sem_id}&academic_year={acad_year or ''}"
        )


class TimetableDeleteView(StaffRequiredMixin, View):
    """Permanently delete a regular timetable version and its slots (POST-only)."""

    def post(self, request, id, *args, **kwargs):
        from django.db import transaction
        from django.db.models import ProtectedError

        tt = get_object_or_404(Timetable, id=id)
        label = f"{tt.semester} ({tt.academic_year}) v{tt.version} [{tt.status}]"
        try:
            with transaction.atomic():
                tt.delete()
            messages.success(request, f"Deleted timetable {label}.")
        except ProtectedError:
            messages.error(request, f"Cannot delete {label} because it is referenced by protected records.")
        return redirect("staff:timetables")


class TimetableBulkDeleteOlderView(StaffRequiredMixin, View):
    """Permanently delete all timetable versions older than the latest 5 for a Semester + Academic Year."""

    def post(self, request, *args, **kwargs):
        from django.db import transaction
        from django.db.models import ProtectedError

        semester_id = request.POST.get("semester_id", "").strip()
        academic_year = request.POST.get("academic_year", "").strip()
        if not semester_id or not academic_year:
            messages.error(request, "Semester and Academic Year are required for bulk cleanup.")
            return redirect("staff:timetables")

        qs = Timetable.objects.filter(
            semester_id=semester_id, academic_year=academic_year
        ).order_by("-created_at", "-version", "-id")
        ids_to_delete = list(qs.values_list("id", flat=True)[5:])
        if not ids_to_delete:
            messages.info(request, "5 or fewer versions exist; no older versions to delete.")
        else:
            try:
                with transaction.atomic():
                    deleted_count, _ = Timetable.objects.filter(id__in=ids_to_delete).delete()
                messages.success(request, f"Deleted {len(ids_to_delete)} older timetable version(s).")
            except ProtectedError:
                messages.error(request, "Cannot delete older versions because one or more are referenced by protected records.")
        return redirect(f"{reverse('staff:timetables')}?history_semester={semester_id}&history_year={academic_year}")


class CurriculumMatrixView(StaffRequiredMixin, View):
    """Unified Semester Curriculum & Bulk Division Teacher Assignment Matrix."""

    template_name = "staff/academic/subjects/curriculum_matrix.html"

    def get(self, request, *args, **kwargs):
        from staff.forms import AcademicYearChoiceField

        programs = Program.objects.select_related("department").all().order_by("name")
        prog_id = request.GET.get("program", "").strip()
        sem_id = request.GET.get("semester", "").strip()
        acad_year = request.GET.get("academic_year", "").strip() or "2026-2027"

        semesters = Semester.objects.select_related("program").all().order_by("program__name", "number")
        if prog_id:
            semesters = semesters.filter(program_id=prog_id)

        selected_sem = None
        if sem_id:
            selected_sem = semesters.filter(id=sem_id).first()
        elif semesters.exists():
            selected_sem = semesters.first()

        divisions = list(Division.objects.filter(semester=selected_sem).order_by("name")) if selected_sem else []
        subjects = list(selected_sem.subjects.all().order_by("code")) if selected_sem else []
        teachers = list(
            TeacherProfile.objects.filter(status=TeacherProfile.Status.ACTIVE)
            .select_related("user")
            .order_by("user__first_name", "user__username")
        )

        ts_map = {}
        if selected_sem and subjects:
            for ts in TeacherSubject.objects.filter(subject__in=subjects).select_related("teacher"):
                ts_map[(ts.subject_id, ts.division_id, ts.academic_year or "")] = ts.teacher_id

        matrix_rows = []
        for subj in subjects:
            cells = []
            for div in divisions:
                tid = (
                    ts_map.get((subj.id, div.id, acad_year))
                    or ts_map.get((subj.id, div.id, ""))
                    or ts_map.get((subj.id, None, ""))
                )
                cells.append({"division": div, "teacher_id": tid})
            matrix_rows.append({"subject": subj, "cells": cells})

        ay_choices = [c[0] for c in AcademicYearChoiceField().choices if c[0]]
        if acad_year not in ay_choices:
            ay_choices.insert(0, acad_year)

        return render(
            request,
            self.template_name,
            {
                "programs": programs,
                "semesters": semesters,
                "selected_sem": selected_sem,
                "divisions": divisions,
                "teachers": teachers,
                "matrix_rows": matrix_rows,
                "current_program": prog_id,
                "current_semester": str(selected_sem.id) if selected_sem else "",
                "current_academic_year": acad_year,
                "academic_years": ay_choices,
            },
        )

    def post(self, request, *args, **kwargs):
        from django.db import transaction

        sem_id = request.POST.get("semester_id", "").strip()
        prog_id = request.POST.get("program_id", "").strip()
        acad_year = request.POST.get("academic_year", "").strip() or None
        selected_sem = get_object_or_404(Semester, id=sem_id)
        divisions = list(Division.objects.filter(semester=selected_sem))
        subjects = list(selected_sem.subjects.all())

        updated = 0
        with transaction.atomic():
            for subj in subjects:
                for div in divisions:
                    t_id = request.POST.get(f"assign_{subj.id}_{div.id}", "").strip()
                    if t_id:
                        TeacherSubject.objects.update_or_create(
                            subject=subj,
                            division=div,
                            academic_year=acad_year,
                            defaults={"teacher_id": t_id},
                        )
                        updated += 1
        messages.success(request, f"Saved {updated} division teacher assignment(s) for {selected_sem}.")
        return redirect(
            f"{reverse('staff:curriculum_matrix')}?program={prog_id}&semester={sem_id}&academic_year={acad_year or ''}"
        )


    def post(self, request, *args, **kwargs):
        from django.db import transaction

        subject_id = request.POST.get("subject_id", "").strip()
        teacher_id = request.POST.get("teacher_id", "").strip()
        division_id = request.POST.get("division_id", "").strip() or None
        academic_year = request.POST.get("academic_year", "").strip() or None
        next_url = request.POST.get("next", "").strip() or reverse("staff:academic_subjects")

        if not subject_id or not teacher_id:
            messages.error(request, "Subject and Teacher are required.")
            return redirect(next_url)

        subject = get_object_or_404(Subject, id=subject_id)
        teacher = get_object_or_404(TeacherProfile, id=teacher_id)
        division = get_object_or_404(Division, id=division_id) if division_id else None

        with transaction.atomic():
            TeacherSubject.objects.update_or_create(
                subject=subject,
                division=division,
                academic_year=academic_year,
                defaults={"teacher": teacher},
            )
        messages.success(
            request,
            f"Assigned {teacher.user.get_full_name() or teacher.user.username} to {subject.code}"
            + (f" ({division.name})" if division else " (Global)"),
        )
        return redirect(next_url)


class AcademicSubjectCreateView(StaffRequiredMixin, View):
    """
    Handles creating a new Curricular Subject.
    """

    template_name = "staff/academic/subjects/form.html"

    def get(self, request, *args, **kwargs):
        initial = {}
        prog_id = request.GET.get("program")
        if prog_id:
            initial["program"] = prog_id
        form = SubjectForm(initial=initial)
        return render(request, self.template_name, {"form": form, "is_edit": False})

    def post(self, request, *args, **kwargs):
        form = SubjectForm(data=request.POST)
        if form.is_valid():
            subject = form.save()
            messages.success(request, f"Subject '{subject.name}' ({subject.code}) created successfully.")
            return redirect("staff:academic_subjects")
        return render(request, self.template_name, {"form": form, "is_edit": False})


class AcademicSubjectEditView(StaffRequiredMixin, View):
    """
    Handles editing an existing Curricular Subject.
    """

    template_name = "staff/academic/subjects/form.html"

    def get(self, request, id, *args, **kwargs):
        subject = get_object_or_404(
            Subject.objects.select_related("program", "program__department"),
            id=id,
        )
        form = SubjectForm(instance=subject)
        return render(request, self.template_name, {"form": form, "subject": subject, "is_edit": True})

    def post(self, request, id, *args, **kwargs):
        subject = get_object_or_404(
            Subject.objects.select_related("program", "program__department"),
            id=id,
        )
        form = SubjectForm(instance=subject, data=request.POST)
        if form.is_valid():
            subject = form.save()
            messages.success(request, f"Subject '{subject.name}' ({subject.code}) updated successfully.")
            return redirect("staff:academic_subjects")
        return render(request, self.template_name, {"form": form, "subject": subject, "is_edit": True})


class AcademicSubjectDetailView(StaffRequiredMixin, View):
    """
    Displays detailed academic information for a subject, including assigned teachers and timetable slots.
    """

    template_name = "staff/academic/subjects/detail.html"

    def get(self, request, id, *args, **kwargs):
        subject = get_object_or_404(
            Subject.objects.select_related("program", "program__department"),
            id=id,
        )
        assigned_teachers = (
            TeacherSubject.objects.filter(subject=subject)
            .select_related("teacher", "teacher__user", "teacher__department")
            .order_by("priority", "created_at")
        )
        timetable_slots = (
            subject.timetable_slots.select_related("timetable", "teacher", "classroom", "division")
            .order_by("day", "start_time")[:15]
        )

        context = {
            "subject": subject,
            "assigned_teachers": assigned_teachers,
            "timetable_slots": timetable_slots,
        }
        from django.utils.http import url_has_allowed_host_and_scheme
        next_url = request.GET.get("next", "").strip()
        if next_url and url_has_allowed_host_and_scheme(next_url, allowed_hosts={request.get_host()}):
            context["back_url"] = next_url
        else:
            context["back_url"] = reverse("staff:timetables")
        context["departments"] = Department.objects.all().order_by("name")
        context["programs"] = Program.objects.select_related("department").all().order_by("name")
        sem_subjects_map = {}
        for sem_obj in Semester.objects.prefetch_related("subjects").all():
            sem_subjects_map[str(sem_obj.id)] = [
                {
                    "id": str(subj.id),
                    "code": subj.code,
                    "name": subj.name,
                    "subject_type": subj.type,
                    "weekly_lectures": subj.weekly_lectures,
                    "weekly_practicals": subj.weekly_practicals,
                    "duration_minutes": subj.duration_minutes,
                    "practical_duration_minutes": subj.practical_duration_minutes or 120,
                }
                for subj in sem_obj.subjects.all().order_by("code")
            ]
        prog_subjects_map = {}
        for subj in Subject.objects.all().order_by("code"):
            prog_subjects_map.setdefault(str(subj.program_id), []).append({
                "id": str(subj.id),
                "code": subj.code,
                "name": subj.name,
            })
        teachers_list = [
            {"id": str(t.id), "name": t.user.get_full_name() or t.user.username, "code": t.employee_code}
            for t in TeacherProfile.objects.select_related("user").filter(status=TeacherProfile.Status.ACTIVE).order_by("user__first_name", "user__last_name")
        ]
        ts_map = {}
        sem_ts_map = {}
        for ts in TeacherSubject.objects.filter(division__isnull=False).select_related("division", "subject", "teacher"):
            key = f"{ts.division_id}|{ts.academic_year or ''}"
            ts_map.setdefault(key, {})[str(ts.subject_id)] = str(ts.teacher_id)
            if ts.division.semester_id:
                sem_ts_map.setdefault(str(ts.division.semester_id), {})[str(ts.subject_id)] = str(ts.teacher_id)

        context["spreadsheet_data"] = {
            "departments": [
                {"id": str(d.id), "name": d.name, "code": d.code}
                for d in Department.objects.all().order_by("name")
            ],
            "programs": [
                {
                    "id": str(p.id),
                    "name": p.name,
                    "code": p.code,
                    "department_id": str(p.department_id),
                    "duration_years": p.duration_years,
                }
                for p in Program.objects.select_related("department").all().order_by("name")
            ],
            "semesters": [
                {
                    "id": str(s.id),
                    "number": s.number,
                    "program_id": str(s.program_id),
                    "academic_year": s.academic_year,
                }
                for s in Semester.objects.select_related("program").all().order_by("program__name", "number")
            ],
            "divisions": [
                {
                    "id": str(div.id),
                    "name": div.name,
                    "semester_id": str(div.semester_id),
                    "capacity": div.capacity,
                }
                for div in Division.objects.select_related("semester", "semester__program").all().order_by(
                    "semester__program__name", "semester__number", "name"
                )
            ],
            "semester_subjects": sem_subjects_map,
            "program_subjects": prog_subjects_map,
            "teachers": teachers_list,
            "teacher_subjects": ts_map,
            "semester_teacher_subjects": sem_ts_map,
        }
        return render(request, self.template_name, context)


class TimetableCreateDraftView(StaffRequiredMixin, View):
    """Create a new editable DRAFT timetable by cloning a PUBLISHED timetable's slots."""

    def post(self, request, id, *args, **kwargs):
        from django.db import transaction
        from django.db.models import Max

        pub_tt = get_object_or_404(Timetable, id=id, status=Timetable.Status.PUBLISHED)
        with transaction.atomic():
            max_ver = (
                Timetable.objects.filter(
                    semester=pub_tt.semester, academic_year=pub_tt.academic_year
                ).aggregate(Max("version"))["version__max"]
                or 0
            )
            new_draft = Timetable.objects.create(
                semester=pub_tt.semester,
                academic_year=pub_tt.academic_year,
                version=max_ver + 1,
                status=Timetable.Status.DRAFT,
                created_by=request.user,
            )
            slots_to_copy = [
                TimetableSlot(
                    timetable=new_draft,
                    division=s.division,
                    subject=s.subject,
                    teacher=s.teacher,
                    classroom=s.classroom,
                    laboratory=s.laboratory,
                    day=s.day,
                    start_time=s.start_time,
                    end_time=s.end_time,
                    session_type=s.session_type,
                )
                for s in pub_tt.slots.all()
            ]
            if slots_to_copy:
                TimetableSlot.objects.bulk_create(slots_to_copy)
        messages.success(request, f"Created Draft v{new_draft.version} from Published v{pub_tt.version}.")
        return redirect("staff:timetable_detail", id=new_draft.id)


class TimetableWithdrawView(StaffRequiredMixin, View):
    """Withdraw an active PUBLISHED timetable by archiving it without deleting slots/history."""

    def post(self, request, id, *args, **kwargs):
        from django.db import transaction

        pub_tt = get_object_or_404(Timetable, id=id, status=Timetable.Status.PUBLISHED)
        with transaction.atomic():
            pub_tt.status = Timetable.Status.ARCHIVED
            pub_tt.save(update_fields=["status", "updated_at"])
        messages.success(request, f"Withdrew publication for v{pub_tt.version} (archived).")
        return redirect("staff:timetables")


class TimetableBulkDeleteOlderView(StaffRequiredMixin, View):
    """Permanently delete all timetable versions older than the latest 5 for a Semester + Academic Year."""

    def post(self, request, *args, **kwargs):
        from django.db import transaction
        from django.db.models import ProtectedError

        semester_id = request.POST.get("semester_id", "").strip()
        academic_year = request.POST.get("academic_year", "").strip()
        if not semester_id or not academic_year:
            messages.error(request, "Semester and Academic Year are required for bulk cleanup.")
            return redirect("staff:timetables")

        qs = Timetable.objects.filter(
            semester_id=semester_id, academic_year=academic_year
        ).order_by("-created_at", "-version", "-id")
        ids_to_delete = list(qs.values_list("id", flat=True)[5:])
        if not ids_to_delete:
            messages.info(request, "5 or fewer versions exist; no older versions to delete.")
        else:
            try:
                with transaction.atomic():
                    deleted_count, _ = Timetable.objects.filter(id__in=ids_to_delete).delete()
                messages.success(request, f"Deleted {len(ids_to_delete)} older timetable version(s).")
            except ProtectedError:
                messages.error(request, "Cannot delete older versions because one or more are referenced by protected records.")
        return redirect(f"{reverse('staff:timetables')}?history_semester={semester_id}&history_year={academic_year}")


class CurriculumMatrixView(StaffRequiredMixin, View):
    """Unified Semester Curriculum & Bulk Division Teacher Assignment Matrix."""

    template_name = "staff/academic/subjects/curriculum_matrix.html"

    def get(self, request, *args, **kwargs):
        from staff.forms import AcademicYearChoiceField

        programs = Program.objects.select_related("department").all().order_by("name")
        prog_id = request.GET.get("program", "").strip()
        sem_id = request.GET.get("semester", "").strip()
        acad_year = request.GET.get("academic_year", "").strip() or "2026-2027"

        semesters = Semester.objects.select_related("program").all().order_by("program__name", "number")
        if prog_id:
            semesters = semesters.filter(program_id=prog_id)

        selected_sem = None
        if sem_id:
            selected_sem = semesters.filter(id=sem_id).first()
        elif semesters.exists():
            selected_sem = semesters.first()

        divisions = list(Division.objects.filter(semester=selected_sem).order_by("name")) if selected_sem else []
        subjects = list(selected_sem.subjects.all().order_by("code")) if selected_sem else []
        teachers = list(
            TeacherProfile.objects.filter(status=TeacherProfile.Status.ACTIVE)
            .select_related("user")
            .order_by("user__first_name", "user__username")
        )

        ts_map = {}
        if selected_sem and subjects:
            for ts in TeacherSubject.objects.filter(subject__in=subjects).select_related("teacher"):
                ts_map[(ts.subject_id, ts.division_id, ts.academic_year or "")] = ts.teacher_id

        matrix_rows = []
        for subj in subjects:
            cells = []
            for div in divisions:
                tid = (
                    ts_map.get((subj.id, div.id, acad_year))
                    or ts_map.get((subj.id, div.id, ""))
                    or ts_map.get((subj.id, None, ""))
                )
                cells.append({"division": div, "teacher_id": tid})
            matrix_rows.append({"subject": subj, "cells": cells})

        ay_choices = [c[0] for c in AcademicYearChoiceField().choices if c[0]]
        if acad_year not in ay_choices:
            ay_choices.insert(0, acad_year)

        return render(
            request,
            self.template_name,
            {
                "programs": programs,
                "semesters": semesters,
                "selected_sem": selected_sem,
                "divisions": divisions,
                "teachers": teachers,
                "matrix_rows": matrix_rows,
                "current_program": prog_id,
                "current_semester": str(selected_sem.id) if selected_sem else "",
                "current_academic_year": acad_year,
                "academic_years": ay_choices,
            },
        )

    def post(self, request, *args, **kwargs):
        from django.db import transaction

        sem_id = request.POST.get("semester_id", "").strip()
        prog_id = request.POST.get("program_id", "").strip()
        acad_year = request.POST.get("academic_year", "").strip() or None
        selected_sem = get_object_or_404(Semester, id=sem_id)
        divisions = list(Division.objects.filter(semester=selected_sem))
        subjects = list(selected_sem.subjects.all())

        updated = 0
        with transaction.atomic():
            for subj in subjects:
                for div in divisions:
                    t_id = request.POST.get(f"assign_{subj.id}_{div.id}", "").strip()
                    if t_id:
                        TeacherSubject.objects.update_or_create(
                            subject=subj,
                            division=div,
                            academic_year=acad_year,
                            defaults={"teacher_id": t_id},
                        )
                        updated += 1
        messages.success(request, f"Saved {updated} division teacher assignment(s) for {selected_sem}.")
        return redirect(
            f"{reverse('staff:curriculum_matrix')}?program={prog_id}&semester={sem_id}&academic_year={acad_year or ''}"
        )


class TimetableDeleteView(StaffRequiredMixin, View):
    """Permanently delete a regular timetable version and its slots (POST-only)."""

    def post(self, request, id, *args, **kwargs):
        from django.db import transaction
        from django.db.models import ProtectedError

        tt = get_object_or_404(Timetable, id=id)
        label = f"{tt.semester} ({tt.academic_year}) v{tt.version} [{tt.status}]"
        try:
            with transaction.atomic():
                tt.delete()
            messages.success(request, f"Deleted timetable {label}.")
        except ProtectedError:
            messages.error(request, f"Cannot delete {label} because it is referenced by protected records.")
        return redirect("staff:timetables")


class TimetableBulkDeleteOlderView(StaffRequiredMixin, View):
    """Permanently delete all timetable versions older than the latest 5 for a Semester + Academic Year."""

    def post(self, request, *args, **kwargs):
        from django.db import transaction
        from django.db.models import ProtectedError

        semester_id = request.POST.get("semester_id", "").strip()
        academic_year = request.POST.get("academic_year", "").strip()
        if not semester_id or not academic_year:
            messages.error(request, "Semester and Academic Year are required for bulk cleanup.")
            return redirect("staff:timetables")

        qs = Timetable.objects.filter(
            semester_id=semester_id, academic_year=academic_year
        ).order_by("-created_at", "-version", "-id")
        ids_to_delete = list(qs.values_list("id", flat=True)[5:])
        if not ids_to_delete:
            messages.info(request, "5 or fewer versions exist; no older versions to delete.")
        else:
            try:
                with transaction.atomic():
                    deleted_count, _ = Timetable.objects.filter(id__in=ids_to_delete).delete()
                messages.success(request, f"Deleted {len(ids_to_delete)} older timetable version(s).")
            except ProtectedError:
                messages.error(request, "Cannot delete older versions because one or more are referenced by protected records.")
        return redirect(f"{reverse('staff:timetables')}?history_semester={semester_id}&history_year={academic_year}")


class CurriculumMatrixView(StaffRequiredMixin, View):
    """Unified Semester Curriculum & Bulk Division Teacher Assignment Matrix."""

    template_name = "staff/academic/subjects/curriculum_matrix.html"

    def get(self, request, *args, **kwargs):
        from staff.forms import AcademicYearChoiceField

        programs = Program.objects.select_related("department").all().order_by("name")
        prog_id = request.GET.get("program", "").strip()
        sem_id = request.GET.get("semester", "").strip()
        acad_year = request.GET.get("academic_year", "").strip() or "2026-2027"

        semesters = Semester.objects.select_related("program").all().order_by("program__name", "number")
        if prog_id:
            semesters = semesters.filter(program_id=prog_id)

        selected_sem = None
        if sem_id:
            selected_sem = semesters.filter(id=sem_id).first()
        elif semesters.exists():
            selected_sem = semesters.first()

        divisions = list(Division.objects.filter(semester=selected_sem).order_by("name")) if selected_sem else []
        subjects = list(selected_sem.subjects.all().order_by("code")) if selected_sem else []
        teachers = list(
            TeacherProfile.objects.filter(status=TeacherProfile.Status.ACTIVE)
            .select_related("user")
            .order_by("user__first_name", "user__username")
        )

        ts_map = {}
        if selected_sem and subjects:
            for ts in TeacherSubject.objects.filter(subject__in=subjects).select_related("teacher"):
                ts_map[(ts.subject_id, ts.division_id, ts.academic_year or "")] = ts.teacher_id

        matrix_rows = []
        for subj in subjects:
            cells = []
            for div in divisions:
                tid = (
                    ts_map.get((subj.id, div.id, acad_year))
                    or ts_map.get((subj.id, div.id, ""))
                    or ts_map.get((subj.id, None, ""))
                )
                cells.append({"division": div, "teacher_id": tid})
            matrix_rows.append({"subject": subj, "cells": cells})

        ay_choices = [c[0] for c in AcademicYearChoiceField().choices if c[0]]
        if acad_year not in ay_choices:
            ay_choices.insert(0, acad_year)

        return render(
            request,
            self.template_name,
            {
                "programs": programs,
                "semesters": semesters,
                "selected_sem": selected_sem,
                "divisions": divisions,
                "teachers": teachers,
                "matrix_rows": matrix_rows,
                "current_program": prog_id,
                "current_semester": str(selected_sem.id) if selected_sem else "",
                "current_academic_year": acad_year,
                "academic_years": ay_choices,
            },
        )

    def post(self, request, *args, **kwargs):
        from django.db import transaction

        sem_id = request.POST.get("semester_id", "").strip()
        prog_id = request.POST.get("program_id", "").strip()
        acad_year = request.POST.get("academic_year", "").strip() or None
        selected_sem = get_object_or_404(Semester, id=sem_id)
        divisions = list(Division.objects.filter(semester=selected_sem))
        subjects = list(selected_sem.subjects.all())

        updated = 0
        with transaction.atomic():
            for subj in subjects:
                for div in divisions:
                    t_id = request.POST.get(f"assign_{subj.id}_{div.id}", "").strip()
                    if t_id:
                        TeacherSubject.objects.update_or_create(
                            subject=subj,
                            division=div,
                            academic_year=acad_year,
                            defaults={"teacher_id": t_id},
                        )
                        updated += 1
        messages.success(request, f"Saved {updated} division teacher assignment(s) for {selected_sem}.")
        return redirect(
            f"{reverse('staff:curriculum_matrix')}?program={prog_id}&semester={sem_id}&academic_year={acad_year or ''}"
        )



# ==============================================================================
# GUIDED ACADEMIC STRUCTURE WIZARD
# Department -> Program -> Semester -> Division -> Practical Batch (optional)
# ==============================================================================

class AcademicSafeDeleteView(StaffRequiredMixin, View):
    """
    POST-only dependency-aware deletion for Academic records.
    """

    model_key = None

    MODEL_MAP = {
        "department": (Department, "staff:academic_departments"),
        "program": (Program, "staff:academic_programs"),
        "semester": (Semester, "staff:academic_semesters"),
        "division": (Division, "staff:academic_divisions"),
        "subject": (Subject, "staff:academic_subjects"),
    }

    def post(self, request, id, *args, **kwargs):
        from academics.services.safe_delete import safe_delete_academic_record

        model_cls, redirect_url = self.MODEL_MAP[self.model_key]
        obj = get_object_or_404(model_cls, id=id)
        deleted, msg = safe_delete_academic_record(obj)
        if deleted:
            messages.success(request, msg)
        else:
            messages.error(request, msg)
        return redirect(redirect_url)


class AcademicStructureWizardView(StaffRequiredMixin, View):
    """
    Staff wizard for creating or linking Department -> Program -> Semester -> Division -> PracticalBatch.
    """

    def _handle_curriculum_action(self, payload):
        from django.db import transaction

        sem_id = payload.get("semester_id")
        action = payload.get("action")
        sem = Semester.objects.select_related("program").filter(id=sem_id).first()
        if not sem:
            return JsonResponse({"success": False, "error": "Selected semester does not exist."}, status=400)

        try:
            with transaction.atomic():
                if action == "add_existing":
                    subj = Subject.objects.filter(id=payload.get("subject_id"), program=sem.program).first()
                    if not subj:
                        return JsonResponse({"success": False, "error": "Subject not found for this program."}, status=400)
                    sem.subjects.add(subj)
                elif action == "remove_from_semester":
                    subj = Subject.objects.filter(id=payload.get("subject_id")).first()
                    if subj:
                        sem.subjects.remove(subj)
                elif action == "create_new":
                    name = (payload.get("name") or "").strip()
                    code = (payload.get("code") or "").strip().upper()
                    if not name or not code:
                        return JsonResponse({"success": False, "error": "Subject name and code are required."}, status=400)
                    if Subject.objects.filter(program=sem.program, code__iexact=code).exists():
                        return JsonResponse({"success": False, "error": f"Subject code '{code}' already exists in this program."}, status=400)
                    subj = Subject.objects.create(
                        program=sem.program,
                        name=name,
                        code=code,
                        type=payload.get("subject_type") or Subject.Type.LECTURE,
                        weekly_lectures=int(payload.get("weekly_lectures") or 0),
                        weekly_practicals=int(payload.get("weekly_practicals") or 0),
                        duration_minutes=int(payload.get("duration_minutes") or 60),
                        practical_duration_minutes=int(payload.get("practical_duration_minutes") or 120),
                    )
                    sem.subjects.add(subj)
                elif action == "update_subject":
                    subj = Subject.objects.filter(id=payload.get("subject_id")).first()
                    if not subj:
                        return JsonResponse({"success": False, "error": "Subject not found."}, status=400)
                    subj.weekly_lectures = int(payload.get("weekly_lectures") or 0)
                    subj.weekly_practicals = int(payload.get("weekly_practicals") or 0)
                    subj.duration_minutes = int(payload.get("duration_minutes") or 60)
                    subj.practical_duration_minutes = int(payload.get("practical_duration_minutes") or 120)
                    subj.save()
                else:
                    return JsonResponse({"success": False, "error": "Invalid curriculum action."}, status=400)
        except Exception as exc:
            logger.exception("Curriculum action failed.")
            return JsonResponse({"success": False, "error": str(exc)}, status=400)

        sem_subjs = [
            {
                "id": str(s.id),
                "code": s.code,
                "name": s.name,
                "subject_type": s.type,
                "weekly_lectures": s.weekly_lectures,
                "weekly_practicals": s.weekly_practicals,
                "duration_minutes": s.duration_minutes,
                "practical_duration_minutes": s.practical_duration_minutes or 120,
            }
            for s in sem.subjects.all().order_by("code")
        ]
        prog_subjs = [
            {"id": str(s.id), "code": s.code, "name": s.name}
            for s in Subject.objects.filter(program=sem.program).order_by("code")
        ]
        return JsonResponse({"success": True, "semester_subjects": sem_subjs, "program_subjects": prog_subjs})

    def _handle_save_division_assignments(self, payload):
        from django.db import transaction

        sem_id = payload.get("semester_id")
        div_id = payload.get("division_id")
        academic_year = (payload.get("academic_year") or "").strip()
        items = payload.get("assignments", [])
        if sem_id:
            sem = Semester.objects.filter(id=sem_id).first()
            if not sem:
                return JsonResponse({"success": False, "error": "Selected semester does not exist."}, status=400)
            target_divs = list(Division.objects.filter(semester=sem))
            if not academic_year:
                academic_year = sem.academic_year
        else:
            div = Division.objects.select_related("semester").filter(id=div_id).first()
            if not div:
                return JsonResponse({"success": False, "error": "Selected division does not exist."}, status=400)
            target_divs = [div]
            if not academic_year:
                academic_year = div.semester.academic_year

        try:
            with transaction.atomic():
                for div in target_divs:
                    for item in items:
                        subj_id = item.get("subject_id")
                        teacher_id = item.get("teacher_id") or None
                        if not subj_id:
                            continue
                        existing = TeacherSubject.objects.filter(
                            division=div,
                            academic_year=academic_year,
                            subject_id=subj_id,
                        ).first()
                        if not teacher_id:
                            if existing:
                                existing.delete()
                        elif existing:
                            if str(existing.teacher_id) != str(teacher_id):
                                existing.teacher_id = teacher_id
                                existing.save()
                        else:
                            TeacherSubject.objects.create(
                                teacher_id=teacher_id,
                                subject_id=subj_id,
                                division=div,
                                academic_year=academic_year,
                            )
        except Exception as exc:
            logger.exception("Failed saving semester/division assignments.")
            return JsonResponse({"success": False, "error": str(exc)}, status=400)

        updated_map = {}
        if target_divs:
            updated_map = {
                str(ts.subject_id): str(ts.teacher_id)
                for ts in TeacherSubject.objects.filter(division=target_divs[0], academic_year=academic_year)
            }
        return JsonResponse({"success": True, "teacher_subjects": updated_map})

    def _handle_spreadsheet_bulk_save(self, payload):
        from django.db import transaction

        depts_payload = payload.get("departments", [])
        progs_payload = payload.get("programs", [])
        sems_payload = payload.get("semesters", [])
        divs_payload = payload.get("divisions", [])

        errors = {}
        created = {"departments": 0, "programs": 0, "semesters": 0, "divisions": 0}
        updated = {"departments": 0, "programs": 0, "semesters": 0, "divisions": 0}

        dept_id_map = {}
        prog_id_map = {}
        sem_id_map = {}

        try:
            with transaction.atomic():
                # 1. Departments
                for idx, item in enumerate(depts_payload):
                    row_id = str(item.get("id") or "")
                    data = {"name": item.get("name", ""), "code": item.get("code", "")}
                    if row_id and not row_id.startswith("new_"):
                        obj = Department.objects.filter(id=row_id).first()
                        if not obj:
                            errors[f"dept_{idx}"] = "Department not found."
                            raise ValueError("Department error")
                        form = DepartmentForm(data=data, instance=obj)
                        if form.is_valid():
                            saved = form.save()
                            dept_id_map[row_id] = str(saved.id)
                            if item.get("_dirty"):
                                updated["departments"] += 1
                        else:
                            errors[f"dept_{idx}"] = form.errors
                            raise ValueError("Department error")
                    else:
                        form = DepartmentForm(data=data)
                        if form.is_valid():
                            saved = form.save()
                            if row_id:
                                dept_id_map[row_id] = str(saved.id)
                            created["departments"] += 1
                        else:
                            errors[f"dept_{idx}"] = form.errors
                            raise ValueError("Department error")

                # 2. Programs
                for idx, item in enumerate(progs_payload):
                    row_id = str(item.get("id") or "")
                    raw_dept = str(item.get("department_id") or "")
                    resolved_dept = dept_id_map.get(raw_dept, raw_dept)
                    data = {
                        "name": item.get("name", ""),
                        "code": item.get("code", ""),
                        "department": resolved_dept,
                        "duration_years": item.get("duration_years", 2),
                    }
                    if row_id and not row_id.startswith("new_"):
                        obj = Program.objects.filter(id=row_id).first()
                        if not obj:
                            errors[f"prog_{idx}"] = "Program not found."
                            raise ValueError("Program error")
                        form = ProgramForm(data=data, instance=obj)
                        if form.is_valid():
                            saved = form.save()
                            prog_id_map[row_id] = str(saved.id)
                            if item.get("_dirty"):
                                updated["programs"] += 1
                        else:
                            errors[f"prog_{idx}"] = form.errors
                            raise ValueError("Program error")
                    else:
                        form = ProgramForm(data=data)
                        if form.is_valid():
                            saved = form.save()
                            if row_id:
                                prog_id_map[row_id] = str(saved.id)
                            created["programs"] += 1
                        else:
                            errors[f"prog_{idx}"] = form.errors
                            raise ValueError("Program error")

                # 3. Semesters
                for idx, item in enumerate(sems_payload):
                    row_id = str(item.get("id") or "")
                    raw_prog = str(item.get("program_id") or "")
                    resolved_prog = prog_id_map.get(raw_prog, raw_prog)
                    data = {
                        "number": item.get("number", 1),
                        "program": resolved_prog,
                        "academic_year": item.get("academic_year", ""),
                    }
                    if row_id and not row_id.startswith("new_"):
                        obj = Semester.objects.filter(id=row_id).first()
                        if not obj:
                            errors[f"sem_{idx}"] = "Semester not found."
                            raise ValueError("Semester error")
                        form = SemesterForm(data=data, instance=obj)
                        if form.is_valid():
                            saved = form.save()
                            sem_id_map[row_id] = str(saved.id)
                            if item.get("_dirty"):
                                updated["semesters"] += 1
                        else:
                            errors[f"sem_{idx}"] = form.errors
                            raise ValueError("Semester error")
                    else:
                        form = SemesterForm(data=data)
                        if form.is_valid():
                            saved = form.save()
                            if row_id:
                                sem_id_map[row_id] = str(saved.id)
                            created["semesters"] += 1
                        else:
                            errors[f"sem_{idx}"] = form.errors
                            raise ValueError("Semester error")

                # 4. Divisions
                for idx, item in enumerate(divs_payload):
                    row_id = str(item.get("id") or "")
                    raw_sem = str(item.get("semester_id") or "")
                    resolved_sem = sem_id_map.get(raw_sem, raw_sem)
                    data = {
                        "name": item.get("name", ""),
                        "semester": resolved_sem,
                        "capacity": item.get("capacity", 60),
                    }
                    if row_id and not row_id.startswith("new_"):
                        obj = Division.objects.filter(id=row_id).first()
                        if not obj:
                            errors[f"div_{idx}"] = "Division not found."
                            raise ValueError("Division error")
                        form = DivisionForm(data=data, instance=obj)
                        if form.is_valid():
                            form.save()
                            if item.get("_dirty"):
                                updated["divisions"] += 1
                        else:
                            errors[f"div_{idx}"] = form.errors
                            raise ValueError("Division error")
                    else:
                        form = DivisionForm(data=data)
                        if form.is_valid():
                            new_div = form.save()
                            created["divisions"] += 1
                            # Sync existing semester-level assignments to the newly created division
                            sibling_assignments = (
                                TeacherSubject.objects.filter(
                                    division__semester=new_div.semester,
                                    academic_year=new_div.semester.academic_year,
                                )
                                .exclude(division=new_div)
                                .values("subject_id", "teacher_id")
                                .distinct()
                            )
                            for sa in sibling_assignments:
                                TeacherSubject.objects.get_or_create(
                                    division=new_div,
                                    academic_year=new_div.semester.academic_year,
                                    subject_id=sa["subject_id"],
                                    defaults={"teacher_id": sa["teacher_id"]},
                                )
                        else:
                            errors[f"div_{idx}"] = form.errors
                            raise ValueError("Division error")
        except ValueError:
            return JsonResponse({"success": False, "errors": errors}, status=400)
        except Exception as exc:
            logger.exception("Spreadsheet bulk save failed.")
            return JsonResponse({"success": False, "error": str(exc)}, status=500)

        return JsonResponse({"success": True, "created": created, "updated": updated})

    def _handle_bulk_create(self, payload):
        from django.db import transaction

        dept_mode = payload.get("dept_mode", "select")
        dept_id = payload.get("dept_id")
        dept_data = payload.get("dept_data", {})
        prog_mode = payload.get("prog_mode", "select")
        prog_id = payload.get("prog_id")
        prog_data = payload.get("prog_data", {})
        semesters_payload = payload.get("semesters", [])

        if not semesters_payload:
            return JsonResponse({"success": False, "errors": {"semesters": "At least one semester is required."}}, status=400)

        errors = {}
        created_counts = {"semesters": 0, "divisions": 0, "subjects": 0}
        updated_counts = {"semesters": 0, "divisions": 0, "subjects": 0}

        raw_ay_start = payload.get("academic_year_start")
        parsed_ay_start = None
        if raw_ay_start not in (None, ""):
            ay_str = str(raw_ay_start).strip().replace("–", "-")
            first_part = ay_str.split("-")[0].strip()
            if not first_part.isdigit() or len(first_part) != 4:
                return JsonResponse({"success": False, "errors": {"academic_year_start": "Invalid starting academic year (expected e.g. 2026-2027)."}}, status=400)
            parsed_ay_start = int(first_part)

        def _compute_ay(start_yr, sem_num):
            offset = (sem_num - 1) // 2
            y = start_yr + offset
            return f"{y}-{y + 1}"
        try:
            with transaction.atomic():
                if dept_mode == "select":
                    department = Department.objects.filter(id=dept_id).first()
                    if not department:
                        errors["dept"] = "Selected department does not exist."
                        raise ValueError("Department error")
                else:
                    dept_form = DepartmentForm(data=dept_data)
                    if dept_form.is_valid():
                        department = dept_form.save()
                    else:
                        errors["dept"] = dept_form.errors
                        raise ValueError("Department error")

                if prog_mode == "select":
                    program = Program.objects.filter(id=prog_id, department=department).first()
                    if not program:
                        errors["prog"] = "Selected program does not exist in this department."
                        raise ValueError("Program error")
                else:
                    p_data = dict(prog_data)
                    p_data["department"] = str(department.id)
                    prog_form = ProgramForm(data=p_data)
                    if prog_form.is_valid():
                        program = prog_form.save()
                    else:
                        errors["prog"] = prog_form.errors
                        raise ValueError("Program error")

                raw_total_sems = payload.get("total_semesters")
                if raw_total_sems not in (None, ""):
                    import math
                    try:
                        total_sems = int(raw_total_sems)
                    except (TypeError, ValueError):
                        total_sems = 0
                    if total_sems < 1:
                        errors["total_semesters"] = "Total semesters must be at least 1."
                        raise ValueError("Total semesters error")
                    new_duration = max(1, math.ceil(total_sems / 2))
                    if program.duration_years != new_duration:
                        program.duration_years = new_duration
                        program.save(update_fields=["duration_years"])

                semester_objs_by_idx = {}
                for s_idx, sem_item in enumerate(semesters_payload):
                    sem_id = sem_item.get("id") or sem_item.get("sem_id")
                    sem_mode = sem_item.get("sem_mode")
                    if sem_id:
                        semester = Semester.objects.filter(id=sem_id, program=program).first()
                        if not semester:
                            errors[f"semester_{s_idx}"] = "Selected semester does not exist for this program."
                            raise ValueError("Semester error")
                        s_data = dict(sem_item.get("sem_data", {}))
                        if s_data:
                            new_num = int(s_data.get("number", semester.number))
                            if new_num < 1:
                                errors[f"semester_{s_idx}"] = "Semester number must be at least 1."
                                raise ValueError("Semester error")
                            if s_data.get("academic_year"):
                                new_ay = str(s_data["academic_year"]).strip()
                            elif semester.number != new_num and parsed_ay_start is not None:
                                new_ay = _compute_ay(parsed_ay_start, new_num)
                            else:
                                new_ay = semester.academic_year
                            if semester.number != new_num or semester.academic_year != new_ay:
                                s_data["academic_year"] = new_ay
                                s_data["program"] = str(program.id)
                                sem_form = SemesterForm(data=s_data, instance=semester)
                                if sem_form.is_valid():
                                    semester = sem_form.save()
                                    updated_counts["semesters"] += 1
                                else:
                                    errors[f"semester_{s_idx}"] = sem_form.errors
                                    raise ValueError("Semester error")
                    elif sem_mode == "select":
                        errors[f"semester_{s_idx}"] = "Selected semester does not exist for this program."
                        raise ValueError("Semester error")
                    else:
                        s_data = dict(sem_item.get("sem_data", {}))
                        try:
                            sem_num = int(s_data.get("number", 0))
                        except (TypeError, ValueError):
                            sem_num = 0
                        if sem_num < 1:
                            errors[f"semester_{s_idx}"] = "Semester number must be at least 1."
                            raise ValueError("Semester error")
                        if not s_data.get("academic_year") and parsed_ay_start is not None:
                            s_data["academic_year"] = _compute_ay(parsed_ay_start, sem_num)
                        s_data["program"] = str(program.id)
                        sem_form = SemesterForm(data=s_data)
                        if sem_form.is_valid():
                            semester = sem_form.save()
                            created_counts["semesters"] += 1
                        else:
                            errors[f"semester_{s_idx}"] = sem_form.errors
                            raise ValueError("Semester error")

                    semester_objs_by_idx[s_idx] = semester
                    for d_idx, div_item in enumerate(sem_item.get("divisions", [])):
                        div_id = div_item.get("id") or div_item.get("div_id")
                        div_mode = div_item.get("div_mode")
                        if div_id:
                            division = Division.objects.filter(id=div_id, semester=semester).first()
                            if not division:
                                errors[f"semester_{s_idx}_div_{d_idx}"] = "Selected division does not exist in this semester."
                                raise ValueError("Division error")
                            d_data = dict(div_item.get("div_data", {}))
                            if d_data:
                                new_name = str(d_data.get("name", division.name)).strip()
                                new_cap = int(d_data.get("capacity", division.capacity))
                                if division.name != new_name or division.capacity != new_cap:
                                    d_data["semester"] = str(semester.id)
                                    div_form = DivisionForm(data=d_data, instance=division)
                                    if div_form.is_valid():
                                        division = div_form.save()
                                        updated_counts["divisions"] += 1
                                    else:
                                        errors[f"semester_{s_idx}_div_{d_idx}"] = div_form.errors
                                        raise ValueError("Division error")
                        elif div_mode == "select":
                            errors[f"semester_{s_idx}_div_{d_idx}"] = "Selected division does not exist in this semester."
                            raise ValueError("Division error")
                        else:
                            d_data = dict(div_item.get("div_data", {}))
                            d_data["semester"] = str(semester.id)
                            div_form = DivisionForm(data=d_data)
                            if div_form.is_valid():
                                division = div_form.save()
                                created_counts["divisions"] += 1
                            else:
                                errors[f"semester_{s_idx}_div_{d_idx}"] = div_form.errors
                                raise ValueError("Division error")

                        batches = div_item.get("batches", [])
                        if batches:
                            batch_total = sum(int(b.get("capacity") or 0) for b in batches)
                            if batch_total != division.capacity:
                                errors[f"semester_{s_idx}_div_{d_idx}_batches"] = (
                                    f"Batch capacities ({batch_total}) must equal division capacity ({division.capacity})."
                                )
                                raise ValueError("Batch capacity mismatch")

            # Process Program/Semester Subjects if provided
            sem_subjects_map = {}
            all_subj_items = list(payload.get("subjects", []))
            for s_idx, sem_item in enumerate(semesters_payload):
                if "subjects" in sem_item:
                    sem_subjects_map[s_idx] = []
                for sub_item in sem_item.get("subjects", []):
                    all_subj_items.append((s_idx, sub_item))

            for idx_or_pair in all_subj_items:
                if isinstance(idx_or_pair, tuple):
                    s_idx_ref, subj_item = idx_or_pair
                    err_key = f"semester_{s_idx_ref}_subjects"
                else:
                    s_idx_ref = None
                    subj_item = idx_or_pair
                    err_key = "subjects"
                subj_id = subj_item.get("id")
                s_data = {
                    "program": str(program.id),
                    "name": str(subj_item.get("name", "")).strip(),
                    "code": str(subj_item.get("code", "")).strip(),
                    "type": subj_item.get("type", Subject.Type.LECTURE),
                    "has_lecture": int(subj_item.get("weekly_lectures", 3) or 0) > 0,
                    "has_practical": int(subj_item.get("weekly_practicals", 0) or 0) > 0,
                    "has_tutorial": subj_item.get("type") == Subject.Type.TUTORIAL,
                    "credits": subj_item.get("credits", 3.0),
                    "weekly_lectures": subj_item.get("weekly_lectures", 3),
                    "weekly_practicals": subj_item.get("weekly_practicals", 0),
                    "duration_minutes": subj_item.get("duration_minutes", 60),
                }
                if subj_id:
                    subj = Subject.objects.filter(id=subj_id, program=program).first()
                    if not subj:
                        errors[err_key] = "Selected subject does not belong to this program."
                        raise ValueError("Subject ownership error")
                    subj_form = SubjectForm(data=s_data, instance=subj)
                    if subj_form.is_valid():
                        if subj_form.has_changed():
                            subj = subj_form.save()
                            updated_counts["subjects"] += 1
                    else:
                        errors[err_key] = subj_form.errors
                        raise ValueError("Subject error")
                else:
                    subj_form = SubjectForm(data=s_data)
                    if subj_form.is_valid():
                        subj = subj_form.save()
                        created_counts["subjects"] += 1
                    else:
                        errors[err_key] = subj_form.errors
                        raise ValueError("Subject error")
                if s_idx_ref is not None and s_idx_ref in sem_subjects_map:
                    if subj not in sem_subjects_map[s_idx_ref]:
                        sem_subjects_map[s_idx_ref].append(subj)

            for s_idx_ref, subj_list in sem_subjects_map.items():
                if s_idx_ref in semester_objs_by_idx:
                    semester_objs_by_idx[s_idx_ref].subjects.set(subj_list)

            return JsonResponse({"success": True, "created": created_counts, "updated": updated_counts})
        except ValueError:
            return JsonResponse({"success": False, "errors": errors}, status=400)
    """
    Step-by-step guided flow to configure a complete Academic Structure:
    Department -> Program -> Semester -> Division -> Practical Batch (optional)
    """

    template_name = "staff/academic/bulk_create.html"

    def get_initial_hierarchy(self):
        departments = Department.objects.all().order_by("name")
        data = []
        for d in departments:
            d_programs = []
            for p in d.programs.all().order_by("name"):
                p_semesters = []
                for s in p.semesters.all().order_by("number"):
                    s_divisions = []
                    for div in s.divisions.all().order_by("name"):
                        s_divisions.append({
                            "id": str(div.id),
                            "name": div.name,
                            "capacity": div.capacity,
                        })
                    p_semesters.append({
                        "id": str(s.id),
                        "number": s.number,
                        "academic_year": s.academic_year,
                        "display_name": f"Semester {s.number} ({s.academic_year})",
                        "divisions": s_divisions,
                    })
                d_programs.append({
                    "id": str(p.id),
                    "name": p.name,
                    "code": p.code,
                    "duration_years": p.duration_years,
                    "display_name": f"{p.name} ({p.code})",
                    "semesters": p_semesters,
                })
            data.append({
                "id": str(d.id),
                "name": d.name,
                "code": d.code,
                "display_name": f"{d.name} ({d.code})",
                "programs": d_programs,
            })
        return data

    def get(self, request, *args, **kwargs):
        if request.GET.get("action") == "load_program":
            program_id = request.GET.get("program_id")
            program = Program.objects.filter(id=program_id).first()
            if not program:
                return JsonResponse({"success": False, "error": "Program not found."}, status=404)
            semesters_data = []
            for s in program.semesters.all().order_by("number"):
                divisions_data = []
                for div in s.divisions.all().order_by("name"):
                    divisions_data.append({
                        "id": str(div.id),
                        "name": div.name,
                        "capacity": div.capacity,
                    })
                semesters_data.append({
                    "id": str(s.id),
                    "number": s.number,
                    "academic_year": s.academic_year,
                    "divisions": divisions_data,
                    "subjects": [
                        {
                            "id": str(subj.id),
                            "name": subj.name,
                            "code": subj.code,
                            "type": subj.type,
                            "credits": float(subj.credits),
                            "weekly_lectures": subj.weekly_lectures,
                            "weekly_practicals": subj.weekly_practicals,
                            "duration_minutes": subj.duration_minutes,
                        }
                        for subj in s.subjects.all().order_by("code")
                    ],
                })
            program_subjects = [
                {
                    "id": str(subj.id),
                    "name": subj.name,
                    "code": subj.code,
                    "type": subj.type,
                    "credits": float(subj.credits),
                    "weekly_lectures": subj.weekly_lectures,
                    "weekly_practicals": subj.weekly_practicals,
                    "duration_minutes": subj.duration_minutes,
                }
                for subj in program.subjects.all().order_by("code")
            ]
            return JsonResponse({
                "success": True,
                "program_id": str(program.id),
                "duration_years": program.duration_years,
                "max_semesters": (program.duration_years or 1) * 2,
                "semesters": semesters_data,
                "subjects": program_subjects,
            })

        hierarchy_data = self.get_initial_hierarchy()
        context = {
            "hierarchy_json": hierarchy_data,
        }
        from django.utils.http import url_has_allowed_host_and_scheme
        next_url = request.GET.get("next", "").strip()
        if next_url and url_has_allowed_host_and_scheme(next_url, allowed_hosts={request.get_host()}):
            context["back_url"] = next_url
        else:
            context["back_url"] = reverse("staff:timetables")
        context["departments"] = Department.objects.all().order_by("name")
        context["programs"] = Program.objects.select_related("department").all().order_by("name")
        sem_subjects_map = {}
        for sem_obj in Semester.objects.prefetch_related("subjects").all():
            sem_subjects_map[str(sem_obj.id)] = [
                {
                    "id": str(subj.id),
                    "code": subj.code,
                    "name": subj.name,
                    "subject_type": subj.type,
                    "weekly_lectures": subj.weekly_lectures,
                    "weekly_practicals": subj.weekly_practicals,
                    "duration_minutes": subj.duration_minutes,
                    "practical_duration_minutes": subj.practical_duration_minutes or 120,
                }
                for subj in sem_obj.subjects.all().order_by("code")
            ]
        prog_subjects_map = {}
        for subj in Subject.objects.all().order_by("code"):
            prog_subjects_map.setdefault(str(subj.program_id), []).append({
                "id": str(subj.id),
                "code": subj.code,
                "name": subj.name,
            })
        teachers_list = [
            {"id": str(t.id), "name": t.user.get_full_name() or t.user.username, "code": t.employee_code}
            for t in TeacherProfile.objects.select_related("user").filter(status=TeacherProfile.Status.ACTIVE).order_by("user__first_name", "user__last_name")
        ]
        ts_map = {}
        sem_ts_map = {}
        for ts in TeacherSubject.objects.filter(division__isnull=False).select_related("division", "subject", "teacher"):
            key = f"{ts.division_id}|{ts.academic_year or ''}"
            ts_map.setdefault(key, {})[str(ts.subject_id)] = str(ts.teacher_id)
            if ts.division.semester_id:
                sem_ts_map.setdefault(str(ts.division.semester_id), {})[str(ts.subject_id)] = str(ts.teacher_id)

        context["spreadsheet_data"] = {
            "departments": [
                {"id": str(d.id), "name": d.name, "code": d.code}
                for d in Department.objects.all().order_by("name")
            ],
            "programs": [
                {
                    "id": str(p.id),
                    "name": p.name,
                    "code": p.code,
                    "department_id": str(p.department_id),
                    "duration_years": p.duration_years,
                }
                for p in Program.objects.select_related("department").all().order_by("name")
            ],
            "semesters": [
                {
                    "id": str(s.id),
                    "number": s.number,
                    "program_id": str(s.program_id),
                    "academic_year": s.academic_year,
                }
                for s in Semester.objects.select_related("program").all().order_by("program__name", "number")
            ],
            "divisions": [
                {
                    "id": str(div.id),
                    "name": div.name,
                    "semester_id": str(div.semester_id),
                    "capacity": div.capacity,
                }
                for div in Division.objects.select_related("semester", "semester__program").all().order_by(
                    "semester__program__name", "semester__number", "name"
                )
            ],
            "semester_subjects": sem_subjects_map,
            "program_subjects": prog_subjects_map,
            "teachers": teachers_list,
            "teacher_subjects": ts_map,
            "semester_teacher_subjects": sem_ts_map,
        }
        return render(request, self.template_name, context)


class TimetableCreateDraftView(StaffRequiredMixin, View):
    """Create a new editable DRAFT timetable by cloning a PUBLISHED timetable's slots."""

    def post(self, request, id, *args, **kwargs):
        from django.db import transaction
        from django.db.models import Max

        pub_tt = get_object_or_404(Timetable, id=id, status=Timetable.Status.PUBLISHED)
        with transaction.atomic():
            max_ver = (
                Timetable.objects.filter(
                    semester=pub_tt.semester, academic_year=pub_tt.academic_year
                ).aggregate(Max("version"))["version__max"]
                or 0
            )
            new_draft = Timetable.objects.create(
                semester=pub_tt.semester,
                academic_year=pub_tt.academic_year,
                version=max_ver + 1,
                status=Timetable.Status.DRAFT,
                created_by=request.user,
            )
            slots_to_copy = [
                TimetableSlot(
                    timetable=new_draft,
                    division=s.division,
                    subject=s.subject,
                    teacher=s.teacher,
                    classroom=s.classroom,
                    laboratory=s.laboratory,
                    day=s.day,
                    start_time=s.start_time,
                    end_time=s.end_time,
                    session_type=s.session_type,
                )
                for s in pub_tt.slots.all()
            ]
            if slots_to_copy:
                TimetableSlot.objects.bulk_create(slots_to_copy)
        messages.success(request, f"Created Draft v{new_draft.version} from Published v{pub_tt.version}.")
        return redirect("staff:timetable_detail", id=new_draft.id)


class TimetableWithdrawView(StaffRequiredMixin, View):
    """Withdraw an active PUBLISHED timetable by archiving it without deleting slots/history."""

    def post(self, request, id, *args, **kwargs):
        from django.db import transaction

        pub_tt = get_object_or_404(Timetable, id=id, status=Timetable.Status.PUBLISHED)
        with transaction.atomic():
            pub_tt.status = Timetable.Status.ARCHIVED
            pub_tt.save(update_fields=["status", "updated_at"])
        messages.success(request, f"Withdrew publication for v{pub_tt.version} (archived).")
        return redirect("staff:timetables")


class TimetableBulkDeleteOlderView(StaffRequiredMixin, View):
    """Permanently delete all timetable versions older than the latest 5 for a Semester + Academic Year."""

    def post(self, request, *args, **kwargs):
        from django.db import transaction
        from django.db.models import ProtectedError

        semester_id = request.POST.get("semester_id", "").strip()
        academic_year = request.POST.get("academic_year", "").strip()
        if not semester_id or not academic_year:
            messages.error(request, "Semester and Academic Year are required for bulk cleanup.")
            return redirect("staff:timetables")

        qs = Timetable.objects.filter(
            semester_id=semester_id, academic_year=academic_year
        ).order_by("-created_at", "-version", "-id")
        ids_to_delete = list(qs.values_list("id", flat=True)[5:])
        if not ids_to_delete:
            messages.info(request, "5 or fewer versions exist; no older versions to delete.")
        else:
            try:
                with transaction.atomic():
                    deleted_count, _ = Timetable.objects.filter(id__in=ids_to_delete).delete()
                messages.success(request, f"Deleted {len(ids_to_delete)} older timetable version(s).")
            except ProtectedError:
                messages.error(request, "Cannot delete older versions because one or more are referenced by protected records.")
        return redirect(f"{reverse('staff:timetables')}?history_semester={semester_id}&history_year={academic_year}")


class CurriculumMatrixView(StaffRequiredMixin, View):
    """Unified Semester Curriculum & Bulk Division Teacher Assignment Matrix."""

    template_name = "staff/academic/subjects/curriculum_matrix.html"

    def get(self, request, *args, **kwargs):
        from staff.forms import AcademicYearChoiceField

        programs = Program.objects.select_related("department").all().order_by("name")
        prog_id = request.GET.get("program", "").strip()
        sem_id = request.GET.get("semester", "").strip()
        acad_year = request.GET.get("academic_year", "").strip() or "2026-2027"

        semesters = Semester.objects.select_related("program").all().order_by("program__name", "number")
        if prog_id:
            semesters = semesters.filter(program_id=prog_id)

        selected_sem = None
        if sem_id:
            selected_sem = semesters.filter(id=sem_id).first()
        elif semesters.exists():
            selected_sem = semesters.first()

        divisions = list(Division.objects.filter(semester=selected_sem).order_by("name")) if selected_sem else []
        subjects = list(selected_sem.subjects.all().order_by("code")) if selected_sem else []
        teachers = list(
            TeacherProfile.objects.filter(status=TeacherProfile.Status.ACTIVE)
            .select_related("user")
            .order_by("user__first_name", "user__username")
        )

        ts_map = {}
        if selected_sem and subjects:
            for ts in TeacherSubject.objects.filter(subject__in=subjects).select_related("teacher"):
                ts_map[(ts.subject_id, ts.division_id, ts.academic_year or "")] = ts.teacher_id

        matrix_rows = []
        for subj in subjects:
            cells = []
            for div in divisions:
                tid = (
                    ts_map.get((subj.id, div.id, acad_year))
                    or ts_map.get((subj.id, div.id, ""))
                    or ts_map.get((subj.id, None, ""))
                )
                cells.append({"division": div, "teacher_id": tid})
            matrix_rows.append({"subject": subj, "cells": cells})

        ay_choices = [c[0] for c in AcademicYearChoiceField().choices if c[0]]
        if acad_year not in ay_choices:
            ay_choices.insert(0, acad_year)

        return render(
            request,
            self.template_name,
            {
                "programs": programs,
                "semesters": semesters,
                "selected_sem": selected_sem,
                "divisions": divisions,
                "teachers": teachers,
                "matrix_rows": matrix_rows,
                "current_program": prog_id,
                "current_semester": str(selected_sem.id) if selected_sem else "",
                "current_academic_year": acad_year,
                "academic_years": ay_choices,
            },
        )

    def post(self, request, *args, **kwargs):
        from django.db import transaction

        sem_id = request.POST.get("semester_id", "").strip()
        prog_id = request.POST.get("program_id", "").strip()
        acad_year = request.POST.get("academic_year", "").strip() or None
        selected_sem = get_object_or_404(Semester, id=sem_id)
        divisions = list(Division.objects.filter(semester=selected_sem))
        subjects = list(selected_sem.subjects.all())

        updated = 0
        with transaction.atomic():
            for subj in subjects:
                for div in divisions:
                    t_id = request.POST.get(f"assign_{subj.id}_{div.id}", "").strip()
                    if t_id:
                        TeacherSubject.objects.update_or_create(
                            subject=subj,
                            division=div,
                            academic_year=acad_year,
                            defaults={"teacher_id": t_id},
                        )
                        updated += 1
        messages.success(request, f"Saved {updated} division teacher assignment(s) for {selected_sem}.")
        return redirect(
            f"{reverse('staff:curriculum_matrix')}?program={prog_id}&semester={sem_id}&academic_year={acad_year or ''}"
        )


class TimetableDeleteView(StaffRequiredMixin, View):
    """Permanently delete a regular timetable version and its slots (POST-only)."""

    def post(self, request, id, *args, **kwargs):
        from django.db import transaction
        from django.db.models import ProtectedError

        tt = get_object_or_404(Timetable, id=id)
        label = f"{tt.semester} ({tt.academic_year}) v{tt.version} [{tt.status}]"
        try:
            with transaction.atomic():
                tt.delete()
            messages.success(request, f"Deleted timetable {label}.")
        except ProtectedError:
            messages.error(request, f"Cannot delete {label} because it is referenced by protected records.")
        return redirect("staff:timetables")


class TimetableBulkDeleteOlderView(StaffRequiredMixin, View):
    """Permanently delete all timetable versions older than the latest 5 for a Semester + Academic Year."""

    def post(self, request, *args, **kwargs):
        from django.db import transaction
        from django.db.models import ProtectedError

        semester_id = request.POST.get("semester_id", "").strip()
        academic_year = request.POST.get("academic_year", "").strip()
        if not semester_id or not academic_year:
            messages.error(request, "Semester and Academic Year are required for bulk cleanup.")
            return redirect("staff:timetables")

        qs = Timetable.objects.filter(
            semester_id=semester_id, academic_year=academic_year
        ).order_by("-created_at", "-version", "-id")
        ids_to_delete = list(qs.values_list("id", flat=True)[5:])
        if not ids_to_delete:
            messages.info(request, "5 or fewer versions exist; no older versions to delete.")
        else:
            try:
                with transaction.atomic():
                    deleted_count, _ = Timetable.objects.filter(id__in=ids_to_delete).delete()
                messages.success(request, f"Deleted {len(ids_to_delete)} older timetable version(s).")
            except ProtectedError:
                messages.error(request, "Cannot delete older versions because one or more are referenced by protected records.")
        return redirect(f"{reverse('staff:timetables')}?history_semester={semester_id}&history_year={academic_year}")


class CurriculumMatrixView(StaffRequiredMixin, View):
    """Unified Semester Curriculum & Bulk Division Teacher Assignment Matrix."""

    template_name = "staff/academic/subjects/curriculum_matrix.html"

    def get(self, request, *args, **kwargs):
        from staff.forms import AcademicYearChoiceField

        programs = Program.objects.select_related("department").all().order_by("name")
        prog_id = request.GET.get("program", "").strip()
        sem_id = request.GET.get("semester", "").strip()
        acad_year = request.GET.get("academic_year", "").strip() or "2026-2027"

        semesters = Semester.objects.select_related("program").all().order_by("program__name", "number")
        if prog_id:
            semesters = semesters.filter(program_id=prog_id)

        selected_sem = None
        if sem_id:
            selected_sem = semesters.filter(id=sem_id).first()
        elif semesters.exists():
            selected_sem = semesters.first()

        divisions = list(Division.objects.filter(semester=selected_sem).order_by("name")) if selected_sem else []
        subjects = list(selected_sem.subjects.all().order_by("code")) if selected_sem else []
        teachers = list(
            TeacherProfile.objects.filter(status=TeacherProfile.Status.ACTIVE)
            .select_related("user")
            .order_by("user__first_name", "user__username")
        )

        ts_map = {}
        if selected_sem and subjects:
            for ts in TeacherSubject.objects.filter(subject__in=subjects).select_related("teacher"):
                ts_map[(ts.subject_id, ts.division_id, ts.academic_year or "")] = ts.teacher_id

        matrix_rows = []
        for subj in subjects:
            cells = []
            for div in divisions:
                tid = (
                    ts_map.get((subj.id, div.id, acad_year))
                    or ts_map.get((subj.id, div.id, ""))
                    or ts_map.get((subj.id, None, ""))
                )
                cells.append({"division": div, "teacher_id": tid})
            matrix_rows.append({"subject": subj, "cells": cells})

        ay_choices = [c[0] for c in AcademicYearChoiceField().choices if c[0]]
        if acad_year not in ay_choices:
            ay_choices.insert(0, acad_year)

        return render(
            request,
            self.template_name,
            {
                "programs": programs,
                "semesters": semesters,
                "selected_sem": selected_sem,
                "divisions": divisions,
                "teachers": teachers,
                "matrix_rows": matrix_rows,
                "current_program": prog_id,
                "current_semester": str(selected_sem.id) if selected_sem else "",
                "current_academic_year": acad_year,
                "academic_years": ay_choices,
            },
        )

    def post(self, request, *args, **kwargs):
        from django.db import transaction

        sem_id = request.POST.get("semester_id", "").strip()
        prog_id = request.POST.get("program_id", "").strip()
        acad_year = request.POST.get("academic_year", "").strip() or None
        selected_sem = get_object_or_404(Semester, id=sem_id)
        divisions = list(Division.objects.filter(semester=selected_sem))
        subjects = list(selected_sem.subjects.all())

        updated = 0
        with transaction.atomic():
            for subj in subjects:
                for div in divisions:
                    t_id = request.POST.get(f"assign_{subj.id}_{div.id}", "").strip()
                    if t_id:
                        TeacherSubject.objects.update_or_create(
                            subject=subj,
                            division=div,
                            academic_year=acad_year,
                            defaults={"teacher_id": t_id},
                        )
                        updated += 1
        messages.success(request, f"Saved {updated} division teacher assignment(s) for {selected_sem}.")
        return redirect(
            f"{reverse('staff:curriculum_matrix')}?program={prog_id}&semester={sem_id}&academic_year={acad_year or ''}"
        )

    def post(self, request, *args, **kwargs):
        import json
        from django.db import transaction

        try:
            payload = json.loads(request.body.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return JsonResponse({"success": False, "error": "Invalid JSON payload."}, status=400)

        if payload.get("mode") == "curriculum_action":
            return self._handle_curriculum_action(payload)
        if payload.get("mode") == "save_assignments":
            return self._handle_save_division_assignments(payload)
        if payload.get("mode") == "spreadsheet":
            return self._handle_spreadsheet_bulk_save(payload)

        if isinstance(payload.get("semesters"), list):
            return self._handle_bulk_create(payload)

        # Extraction
        dept_mode = payload.get("dept_mode", "select")
        dept_id = payload.get("dept_id")
        dept_data = payload.get("dept_data", {})

        prog_mode = payload.get("prog_mode", "select")
        prog_id = payload.get("prog_id")
        prog_data = payload.get("prog_data", {})

        sem_mode = payload.get("sem_mode", "select")
        sem_id = payload.get("sem_id")
        sem_data = payload.get("sem_data", {})

        div_mode = payload.get("div_mode", "select")
        div_id = payload.get("div_id")
        div_data = payload.get("div_data", {})

        batch_create = payload.get("batch_create", False)
        batch_data = payload.get("batch_data", {})

        errors = {}

        try:
            with transaction.atomic():
                # 1. DEPARTMENT
                department = None
                if dept_mode == "select":
                    if not dept_id:
                        errors["dept"] = "Please select a department."
                    else:
                        department = Department.objects.filter(id=dept_id).first()
                        if not department:
                            errors["dept"] = "Selected department does not exist."
                else:
                    dept_form = DepartmentForm(data=dept_data)
                    if dept_form.is_valid():
                        department = dept_form.save()
                    else:
                        errors["dept"] = dept_form.errors

                if errors:
                    raise ValueError("Department error")

                # 2. PROGRAM
                program = None
                if prog_mode == "select":
                    if not prog_id:
                        errors["prog"] = "Please select a program."
                    else:
                        program = Program.objects.filter(id=prog_id, department=department).first()
                        if not program:
                            # Also check if it exists in another department or general
                            program = Program.objects.filter(id=prog_id).first()
                            if not program:
                                errors["prog"] = "Selected program does not exist."
                else:
                    p_data = dict(prog_data)
                    p_data["department"] = str(department.id)
                    prog_form = ProgramForm(data=p_data)
                    if prog_form.is_valid():
                        program = prog_form.save()
                    else:
                        errors["prog"] = prog_form.errors

                if errors:
                    raise ValueError("Program error")

                # 3. SEMESTER
                semester = None
                if sem_mode == "select":
                    if not sem_id:
                        errors["sem"] = "Please select a semester."
                    else:
                        semester = Semester.objects.filter(id=sem_id).first()
                        if not semester:
                            errors["sem"] = "Selected semester does not exist."
                else:
                    s_data = dict(sem_data)
                    s_data["program"] = str(program.id)
                    sem_form = SemesterForm(data=s_data)
                    if sem_form.is_valid():
                        semester = sem_form.save()
                    else:
                        errors["sem"] = sem_form.errors

                if errors:
                    raise ValueError("Semester error")

                # 4. DIVISION
                division = None
                if div_mode == "select":
                    if not div_id:
                        errors["div"] = "Please select a division."
                    else:
                        division = Division.objects.filter(id=div_id).first()
                        if not division:
                            errors["div"] = "Selected division does not exist."
                else:
                    d_data = dict(div_data)
                    d_data["semester"] = str(semester.id)
                    div_form = DivisionForm(data=d_data)
                    if div_form.is_valid():
                        division = div_form.save()
                    else:
                        errors["div"] = div_form.errors

                if errors:
                    raise ValueError("Division error")

                if errors:
                    raise ValueError("Academic structure error")

        except ValueError:
            return JsonResponse({"success": False, "errors": errors}, status=400)
        except Exception as e:
            logger.exception("Error executing academic structure wizard.")
            return JsonResponse({"success": False, "error": str(e)}, status=500)

        # Success message
        msg = f"Academic Structure for '{department.name} > {program.name} > Semester {semester.number} > Div {division.name}' successfully configured."
        messages.success(request, msg)

        return JsonResponse({
            "success": True,
            "redirect_url": reverse("staff:academic_departments"),
            "data": {
                "department": {"id": str(department.id), "name": department.name, "code": department.code},
                "program": {"id": str(program.id), "name": program.name, "code": program.code},
                "semester": {"id": str(semester.id), "number": semester.number, "academic_year": semester.academic_year},
                "division": {"id": str(division.id), "name": division.name, "capacity": division.capacity},
            }
        })


class AcademicHierarchyApiView(StaffRequiredMixin, View):
    """
    Returns the dynamic hierarchical academic structure in JSON format
    for client-side comboboxes and filters.
    """

    def get(self, request, *args, **kwargs):
        wizard = AcademicStructureWizardView()
        return JsonResponse({"departments": wizard.get_initial_hierarchy()})


# ==================== TEACHER OPERATIONS VIEWS ====================

class TeacherSubjectAssignView(StaffRequiredMixin, View):
    """
    Assigns a Subject to a Teacher or edits an existing assignment.
    """

    template_name = "staff/teachers/assignment_form.html"

    def get(self, request, teacher_id, assignment_id=None, *args, **kwargs):
        teacher = get_object_or_404(
            TeacherProfile.objects.select_related("user", "department"), id=teacher_id
        )
        assignment = None
        if assignment_id:
            assignment = get_object_or_404(TeacherSubject, id=assignment_id, teacher=teacher)
        form = TeacherSubjectForm(instance=assignment, teacher=teacher)
        return render(
            request,
            self.template_name,
            {"form": form, "teacher": teacher, "assignment": assignment, "is_edit": bool(assignment)},
        )

    def post(self, request, teacher_id, assignment_id=None, *args, **kwargs):
        teacher = get_object_or_404(
            TeacherProfile.objects.select_related("user", "department"), id=teacher_id
        )
        assignment = None
        if assignment_id:
            assignment = get_object_or_404(TeacherSubject, id=assignment_id, teacher=teacher)
        form = TeacherSubjectForm(instance=assignment, teacher=teacher, data=request.POST)
        if form.is_valid():
            obj = form.save(commit=False)
            obj.teacher = teacher
            obj.save()
            messages.success(
                request,
                f"Subject '{obj.subject.name}' ({obj.subject.code}) assigned to {teacher.user.get_full_name() or teacher.employee_code}.",
            )
            return redirect("staff:teacher_detail", id=teacher.id)
        return render(
            request,
            self.template_name,
            {"form": form, "teacher": teacher, "assignment": assignment, "is_edit": bool(assignment)},
        )


class TeacherSubjectDeleteView(StaffRequiredMixin, View):
    """
    Removes a Subject assignment from a Teacher (POST only).
    """

    def post(self, request, teacher_id, assignment_id, *args, **kwargs):
        teacher = get_object_or_404(TeacherProfile, id=teacher_id)
        assignment = get_object_or_404(TeacherSubject, id=assignment_id, teacher=teacher)
        subj_name = assignment.subject.name
        assignment.delete()
        messages.success(request, f"Assignment for '{subj_name}' was successfully removed.")
        return redirect("staff:teacher_detail", id=teacher.id)

    def get(self, request, teacher_id, assignment_id, *args, **kwargs):
        return redirect("staff:teacher_detail", id=teacher_id)


class TeacherAvailabilityManageView(StaffRequiredMixin, View):
    """
    Manages and creates availability time slots for a teacher.
    """

    template_name = "staff/teachers/availability_form.html"

    def get(self, request, teacher_id, availability_id=None, *args, **kwargs):
        teacher = get_object_or_404(
            TeacherProfile.objects.select_related("user", "department"), id=teacher_id
        )
        availability = None
        if availability_id:
            availability = get_object_or_404(TeacherAvailability, id=availability_id, teacher=teacher)
        form = TeacherAvailabilityForm(instance=availability, teacher=teacher)
        availabilities = TeacherAvailability.objects.filter(teacher=teacher).order_by("day", "start_time")
        return render(
            request,
            self.template_name,
            {
                "form": form,
                "teacher": teacher,
                "availability": availability,
                "availabilities": availabilities,
                "is_edit": bool(availability),
            },
        )

    def post(self, request, teacher_id, availability_id=None, *args, **kwargs):
        teacher = get_object_or_404(
            TeacherProfile.objects.select_related("user", "department"), id=teacher_id
        )
        availability = None
        if availability_id:
            availability = get_object_or_404(TeacherAvailability, id=availability_id, teacher=teacher)
            form = TeacherAvailabilityForm(instance=availability, teacher=teacher, data=request.POST)
            if form.is_valid():
                slot = form.save(commit=False)
                slot.teacher = teacher
                slot.save()
                messages.success(
                    request,
                    f"Availability slot for {slot.day} ({slot.start_time.strftime('%H:%M')} - {slot.end_time.strftime('%H:%M')}) saved.",
                )
                return redirect("staff:teacher_availability", teacher_id=teacher.id)
        else:
            selected_days = [d.strip().upper() for d in request.POST.getlist("days") if d.strip()]
            if not selected_days and not request.POST.get("day"):
                messages.error(request, "Please select at least one day of the week.")
                form = TeacherAvailabilityForm(teacher=teacher, data=request.POST)
            elif selected_days:
                valid_forms = []
                error_msgs = []
                for day_val in selected_days:
                    post_copy = request.POST.copy()
                    post_copy["day"] = day_val
                    f = TeacherAvailabilityForm(teacher=teacher, data=post_copy)
                    if f.is_valid():
                        valid_forms.append(f)
                    else:
                        errs = "; ".join(str(e) for el in f.errors.values() for e in el)
                        error_msgs.append(f"{day_val}: {errs}")
                if error_msgs:
                    for msg in error_msgs:
                        messages.error(request, msg)
                    form = TeacherAvailabilityForm(teacher=teacher, data=request.POST)
                else:
                    with transaction.atomic():
                        for f in valid_forms:
                            slot = f.save(commit=False)
                            slot.teacher = teacher
                            slot.save()
                    messages.success(request, f"Availability saved for {len(valid_forms)} day(s).")
                    return redirect("staff:teacher_availability", teacher_id=teacher.id)
            else:
                form = TeacherAvailabilityForm(teacher=teacher, data=request.POST)
                if form.is_valid():
                    slot = form.save(commit=False)
                    slot.teacher = teacher
                    slot.save()
                    messages.success(
                        request,
                        f"Availability slot for {slot.day} ({slot.start_time.strftime('%H:%M')} - {slot.end_time.strftime('%H:%M')}) saved.",
                    )
                    return redirect("staff:teacher_availability", teacher_id=teacher.id)

        availabilities = TeacherAvailability.objects.filter(teacher=teacher).order_by("day", "start_time")
        return render(
            request,
            self.template_name,
            {
                "form": form,
                "teacher": teacher,
                "availability": availability,
                "availabilities": availabilities,
                "is_edit": bool(availability),
            },
        )


class TeacherAvailabilityDeleteView(StaffRequiredMixin, View):
    """
    Deletes an availability slot (POST only).
    """

    def post(self, request, teacher_id, availability_id, *args, **kwargs):
        teacher = get_object_or_404(TeacherProfile, id=teacher_id)
        slot = get_object_or_404(TeacherAvailability, id=availability_id, teacher=teacher)
        slot.delete()
        messages.success(request, "Availability slot removed successfully.")
        return redirect("staff:teacher_availability", teacher_id=teacher.id)

    def get(self, request, teacher_id, availability_id, *args, **kwargs):
        return redirect("staff:teacher_availability", teacher_id=teacher_id)


class TeacherLeaveManageView(StaffRequiredMixin, View):
    """
    Manages and creates leave requests for a teacher.
    """

    template_name = "staff/teachers/leave_form.html"

    def get(self, request, teacher_id, leave_id=None, *args, **kwargs):
        teacher = get_object_or_404(
            TeacherProfile.objects.select_related("user", "department"), id=teacher_id
        )
        leave = None
        if leave_id:
            leave = get_object_or_404(TeacherLeave, id=leave_id, teacher=teacher)
        form = TeacherLeaveForm(instance=leave, teacher=teacher)
        leaves = TeacherLeave.objects.filter(teacher=teacher).order_by("-start_date")
        return render(
            request,
            self.template_name,
            {
                "form": form,
                "teacher": teacher,
                "leave": leave,
                "leaves": leaves,
                "is_edit": bool(leave),
            },
        )

    def post(self, request, teacher_id, leave_id=None, *args, **kwargs):
        teacher = get_object_or_404(
            TeacherProfile.objects.select_related("user", "department"), id=teacher_id
        )
        leave = None
        if leave_id:
            leave = get_object_or_404(TeacherLeave, id=leave_id, teacher=teacher)
        form = TeacherLeaveForm(instance=leave, teacher=teacher, data=request.POST)
        if form.is_valid():
            l_obj = form.save(commit=False)
            l_obj.teacher = teacher
            l_obj.save()
            messages.success(
                request,
                f"Leave record from {l_obj.start_date} to {l_obj.end_date} [{l_obj.status}] saved successfully.",
            )
            return redirect("staff:teacher_leave", teacher_id=teacher.id)
        leaves = TeacherLeave.objects.filter(teacher=teacher).order_by("-start_date")
        return render(
            request,
            self.template_name,
            {
                "form": form,
                "teacher": teacher,
                "leave": leave,
                "leaves": leaves,
                "is_edit": bool(leave),
            },
        )


class TeacherLeaveStatusUpdateView(StaffRequiredMixin, View):
    """
    Quick status transition for leave (APPROVE/REJECT/PENDING) via POST.
    """

    def post(self, request, teacher_id, leave_id, *args, **kwargs):
        teacher = get_object_or_404(TeacherProfile, id=teacher_id)
        leave = get_object_or_404(TeacherLeave, id=leave_id, teacher=teacher)
        new_status = request.POST.get("status", "").strip().upper()
        if new_status in TeacherLeave.Status.values:
            leave.status = new_status
            leave.save(update_fields=["status", "updated_at"])
            messages.success(request, f"Leave status updated to {new_status}.")
        return redirect("staff:teacher_leave", teacher_id=teacher.id)

    def get(self, request, teacher_id, leave_id, *args, **kwargs):
        return redirect("staff:teacher_leave", teacher_id=teacher_id)


# ==================== RESOURCE MANAGEMENT: CLASSROOMS ====================

class ClassroomListView(StaffRequiredMixin, View):
    """
    Classroom resource directory: search, status filter, and pagination.
    """

    template_name = "staff/resources/classrooms/list.html"

    def get(self, request, *args, **kwargs):
        queryset = Classroom.objects.all().order_by("building", "room_number")

        q = request.GET.get("q", "").strip()
        if q:
            queryset = queryset.filter(
                Q(building__icontains=q)
                | Q(room_number__icontains=q)
            )

        building_filter = request.GET.get("building", "").strip()
        if building_filter:
            queryset = queryset.filter(building__iexact=building_filter)

        status_filter = request.GET.get("status", "").strip().upper()
        if status_filter in Classroom.Status.values:
            queryset = queryset.filter(status=status_filter)

        buildings = Classroom.objects.values_list("building", flat=True).distinct().order_by("building")
        total_classrooms = Classroom.objects.count()
        available_count = Classroom.objects.filter(status=Classroom.Status.AVAILABLE).count()
        maintenance_count = Classroom.objects.filter(status=Classroom.Status.MAINTENANCE).count()

        paginator = Paginator(queryset, 20)
        page_number = request.GET.get("page", 1)
        page_obj = paginator.get_page(page_number)

        query_params = request.GET.copy()
        if "page" in query_params:
            query_params.pop("page")
        preserved_querystring = query_params.urlencode()

        context = {
            "classrooms": page_obj,
            "page_obj": page_obj,
            "paginator": paginator,
            "q": q,
            "current_building": building_filter,
            "current_status": status_filter,
            "buildings": buildings,
            "status_choices": Classroom.Status.choices,
            "total_classrooms": total_classrooms,
            "available_count": available_count,
            "maintenance_count": maintenance_count,
            "preserved_querystring": preserved_querystring,
        }
        from django.utils.http import url_has_allowed_host_and_scheme
        next_url = request.GET.get("next", "").strip()
        if next_url and url_has_allowed_host_and_scheme(next_url, allowed_hosts={request.get_host()}):
            context["back_url"] = next_url
        else:
            context["back_url"] = reverse("staff:timetables")
        context["departments"] = Department.objects.all().order_by("name")
        context["programs"] = Program.objects.select_related("department").all().order_by("name")
        sem_subjects_map = {}
        for sem_obj in Semester.objects.prefetch_related("subjects").all():
            sem_subjects_map[str(sem_obj.id)] = [
                {
                    "id": str(subj.id),
                    "code": subj.code,
                    "name": subj.name,
                    "subject_type": subj.type,
                    "weekly_lectures": subj.weekly_lectures,
                    "weekly_practicals": subj.weekly_practicals,
                    "duration_minutes": subj.duration_minutes,
                    "practical_duration_minutes": subj.practical_duration_minutes or 120,
                }
                for subj in sem_obj.subjects.all().order_by("code")
            ]
        prog_subjects_map = {}
        for subj in Subject.objects.all().order_by("code"):
            prog_subjects_map.setdefault(str(subj.program_id), []).append({
                "id": str(subj.id),
                "code": subj.code,
                "name": subj.name,
            })
        teachers_list = [
            {"id": str(t.id), "name": t.user.get_full_name() or t.user.username, "code": t.employee_code}
            for t in TeacherProfile.objects.select_related("user").filter(status=TeacherProfile.Status.ACTIVE).order_by("user__first_name", "user__last_name")
        ]
        ts_map = {}
        sem_ts_map = {}
        for ts in TeacherSubject.objects.filter(division__isnull=False).select_related("division", "subject", "teacher"):
            key = f"{ts.division_id}|{ts.academic_year or ''}"
            ts_map.setdefault(key, {})[str(ts.subject_id)] = str(ts.teacher_id)
            if ts.division.semester_id:
                sem_ts_map.setdefault(str(ts.division.semester_id), {})[str(ts.subject_id)] = str(ts.teacher_id)

        context["spreadsheet_data"] = {
            "departments": [
                {"id": str(d.id), "name": d.name, "code": d.code}
                for d in Department.objects.all().order_by("name")
            ],
            "programs": [
                {
                    "id": str(p.id),
                    "name": p.name,
                    "code": p.code,
                    "department_id": str(p.department_id),
                    "duration_years": p.duration_years,
                }
                for p in Program.objects.select_related("department").all().order_by("name")
            ],
            "semesters": [
                {
                    "id": str(s.id),
                    "number": s.number,
                    "program_id": str(s.program_id),
                    "academic_year": s.academic_year,
                }
                for s in Semester.objects.select_related("program").all().order_by("program__name", "number")
            ],
            "divisions": [
                {
                    "id": str(div.id),
                    "name": div.name,
                    "semester_id": str(div.semester_id),
                    "capacity": div.capacity,
                }
                for div in Division.objects.select_related("semester", "semester__program").all().order_by(
                    "semester__program__name", "semester__number", "name"
                )
            ],
            "semester_subjects": sem_subjects_map,
            "program_subjects": prog_subjects_map,
            "teachers": teachers_list,
            "teacher_subjects": ts_map,
            "semester_teacher_subjects": sem_ts_map,
        }
        return render(request, self.template_name, context)


class TimetableCreateDraftView(StaffRequiredMixin, View):
    """Create a new editable DRAFT timetable by cloning a PUBLISHED timetable's slots."""

    def post(self, request, id, *args, **kwargs):
        from django.db import transaction
        from django.db.models import Max

        pub_tt = get_object_or_404(Timetable, id=id, status=Timetable.Status.PUBLISHED)
        with transaction.atomic():
            max_ver = (
                Timetable.objects.filter(
                    semester=pub_tt.semester, academic_year=pub_tt.academic_year
                ).aggregate(Max("version"))["version__max"]
                or 0
            )
            new_draft = Timetable.objects.create(
                semester=pub_tt.semester,
                academic_year=pub_tt.academic_year,
                version=max_ver + 1,
                status=Timetable.Status.DRAFT,
                created_by=request.user,
            )
            slots_to_copy = [
                TimetableSlot(
                    timetable=new_draft,
                    division=s.division,
                    subject=s.subject,
                    teacher=s.teacher,
                    classroom=s.classroom,
                    laboratory=s.laboratory,
                    day=s.day,
                    start_time=s.start_time,
                    end_time=s.end_time,
                    session_type=s.session_type,
                )
                for s in pub_tt.slots.all()
            ]
            if slots_to_copy:
                TimetableSlot.objects.bulk_create(slots_to_copy)
        messages.success(request, f"Created Draft v{new_draft.version} from Published v{pub_tt.version}.")
        return redirect("staff:timetable_detail", id=new_draft.id)


class TimetableWithdrawView(StaffRequiredMixin, View):
    """Withdraw an active PUBLISHED timetable by archiving it without deleting slots/history."""

    def post(self, request, id, *args, **kwargs):
        from django.db import transaction

        pub_tt = get_object_or_404(Timetable, id=id, status=Timetable.Status.PUBLISHED)
        with transaction.atomic():
            pub_tt.status = Timetable.Status.ARCHIVED
            pub_tt.save(update_fields=["status", "updated_at"])
        messages.success(request, f"Withdrew publication for v{pub_tt.version} (archived).")
        return redirect("staff:timetables")


class TimetableBulkDeleteOlderView(StaffRequiredMixin, View):
    """Permanently delete all timetable versions older than the latest 5 for a Semester + Academic Year."""

    def post(self, request, *args, **kwargs):
        from django.db import transaction
        from django.db.models import ProtectedError

        semester_id = request.POST.get("semester_id", "").strip()
        academic_year = request.POST.get("academic_year", "").strip()
        if not semester_id or not academic_year:
            messages.error(request, "Semester and Academic Year are required for bulk cleanup.")
            return redirect("staff:timetables")

        qs = Timetable.objects.filter(
            semester_id=semester_id, academic_year=academic_year
        ).order_by("-created_at", "-version", "-id")
        ids_to_delete = list(qs.values_list("id", flat=True)[5:])
        if not ids_to_delete:
            messages.info(request, "5 or fewer versions exist; no older versions to delete.")
        else:
            try:
                with transaction.atomic():
                    deleted_count, _ = Timetable.objects.filter(id__in=ids_to_delete).delete()
                messages.success(request, f"Deleted {len(ids_to_delete)} older timetable version(s).")
            except ProtectedError:
                messages.error(request, "Cannot delete older versions because one or more are referenced by protected records.")
        return redirect(f"{reverse('staff:timetables')}?history_semester={semester_id}&history_year={academic_year}")


class CurriculumMatrixView(StaffRequiredMixin, View):
    """Unified Semester Curriculum & Bulk Division Teacher Assignment Matrix."""

    template_name = "staff/academic/subjects/curriculum_matrix.html"

    def get(self, request, *args, **kwargs):
        from staff.forms import AcademicYearChoiceField

        programs = Program.objects.select_related("department").all().order_by("name")
        prog_id = request.GET.get("program", "").strip()
        sem_id = request.GET.get("semester", "").strip()
        acad_year = request.GET.get("academic_year", "").strip() or "2026-2027"

        semesters = Semester.objects.select_related("program").all().order_by("program__name", "number")
        if prog_id:
            semesters = semesters.filter(program_id=prog_id)

        selected_sem = None
        if sem_id:
            selected_sem = semesters.filter(id=sem_id).first()
        elif semesters.exists():
            selected_sem = semesters.first()

        divisions = list(Division.objects.filter(semester=selected_sem).order_by("name")) if selected_sem else []
        subjects = list(selected_sem.subjects.all().order_by("code")) if selected_sem else []
        teachers = list(
            TeacherProfile.objects.filter(status=TeacherProfile.Status.ACTIVE)
            .select_related("user")
            .order_by("user__first_name", "user__username")
        )

        ts_map = {}
        if selected_sem and subjects:
            for ts in TeacherSubject.objects.filter(subject__in=subjects).select_related("teacher"):
                ts_map[(ts.subject_id, ts.division_id, ts.academic_year or "")] = ts.teacher_id

        matrix_rows = []
        for subj in subjects:
            cells = []
            for div in divisions:
                tid = (
                    ts_map.get((subj.id, div.id, acad_year))
                    or ts_map.get((subj.id, div.id, ""))
                    or ts_map.get((subj.id, None, ""))
                )
                cells.append({"division": div, "teacher_id": tid})
            matrix_rows.append({"subject": subj, "cells": cells})

        ay_choices = [c[0] for c in AcademicYearChoiceField().choices if c[0]]
        if acad_year not in ay_choices:
            ay_choices.insert(0, acad_year)

        return render(
            request,
            self.template_name,
            {
                "programs": programs,
                "semesters": semesters,
                "selected_sem": selected_sem,
                "divisions": divisions,
                "teachers": teachers,
                "matrix_rows": matrix_rows,
                "current_program": prog_id,
                "current_semester": str(selected_sem.id) if selected_sem else "",
                "current_academic_year": acad_year,
                "academic_years": ay_choices,
            },
        )

    def post(self, request, *args, **kwargs):
        from django.db import transaction

        sem_id = request.POST.get("semester_id", "").strip()
        prog_id = request.POST.get("program_id", "").strip()
        acad_year = request.POST.get("academic_year", "").strip() or None
        selected_sem = get_object_or_404(Semester, id=sem_id)
        divisions = list(Division.objects.filter(semester=selected_sem))
        subjects = list(selected_sem.subjects.all())

        updated = 0
        with transaction.atomic():
            for subj in subjects:
                for div in divisions:
                    t_id = request.POST.get(f"assign_{subj.id}_{div.id}", "").strip()
                    if t_id:
                        TeacherSubject.objects.update_or_create(
                            subject=subj,
                            division=div,
                            academic_year=acad_year,
                            defaults={"teacher_id": t_id},
                        )
                        updated += 1
        messages.success(request, f"Saved {updated} division teacher assignment(s) for {selected_sem}.")
        return redirect(
            f"{reverse('staff:curriculum_matrix')}?program={prog_id}&semester={sem_id}&academic_year={acad_year or ''}"
        )


class TimetableDeleteView(StaffRequiredMixin, View):
    """Permanently delete a regular timetable version and its slots (POST-only)."""

    def post(self, request, id, *args, **kwargs):
        from django.db import transaction
        from django.db.models import ProtectedError

        tt = get_object_or_404(Timetable, id=id)
        label = f"{tt.semester} ({tt.academic_year}) v{tt.version} [{tt.status}]"
        try:
            with transaction.atomic():
                tt.delete()
            messages.success(request, f"Deleted timetable {label}.")
        except ProtectedError:
            messages.error(request, f"Cannot delete {label} because it is referenced by protected records.")
        return redirect("staff:timetables")


class TimetableBulkDeleteOlderView(StaffRequiredMixin, View):
    """Permanently delete all timetable versions older than the latest 5 for a Semester + Academic Year."""

    def post(self, request, *args, **kwargs):
        from django.db import transaction
        from django.db.models import ProtectedError

        semester_id = request.POST.get("semester_id", "").strip()
        academic_year = request.POST.get("academic_year", "").strip()
        if not semester_id or not academic_year:
            messages.error(request, "Semester and Academic Year are required for bulk cleanup.")
            return redirect("staff:timetables")

        qs = Timetable.objects.filter(
            semester_id=semester_id, academic_year=academic_year
        ).order_by("-created_at", "-version", "-id")
        ids_to_delete = list(qs.values_list("id", flat=True)[5:])
        if not ids_to_delete:
            messages.info(request, "5 or fewer versions exist; no older versions to delete.")
        else:
            try:
                with transaction.atomic():
                    deleted_count, _ = Timetable.objects.filter(id__in=ids_to_delete).delete()
                messages.success(request, f"Deleted {len(ids_to_delete)} older timetable version(s).")
            except ProtectedError:
                messages.error(request, "Cannot delete older versions because one or more are referenced by protected records.")
        return redirect(f"{reverse('staff:timetables')}?history_semester={semester_id}&history_year={academic_year}")


class CurriculumMatrixView(StaffRequiredMixin, View):
    """Unified Semester Curriculum & Bulk Division Teacher Assignment Matrix."""

    template_name = "staff/academic/subjects/curriculum_matrix.html"

    def get(self, request, *args, **kwargs):
        from staff.forms import AcademicYearChoiceField

        programs = Program.objects.select_related("department").all().order_by("name")
        prog_id = request.GET.get("program", "").strip()
        sem_id = request.GET.get("semester", "").strip()
        acad_year = request.GET.get("academic_year", "").strip() or "2026-2027"

        semesters = Semester.objects.select_related("program").all().order_by("program__name", "number")
        if prog_id:
            semesters = semesters.filter(program_id=prog_id)

        selected_sem = None
        if sem_id:
            selected_sem = semesters.filter(id=sem_id).first()
        elif semesters.exists():
            selected_sem = semesters.first()

        divisions = list(Division.objects.filter(semester=selected_sem).order_by("name")) if selected_sem else []
        subjects = list(selected_sem.subjects.all().order_by("code")) if selected_sem else []
        teachers = list(
            TeacherProfile.objects.filter(status=TeacherProfile.Status.ACTIVE)
            .select_related("user")
            .order_by("user__first_name", "user__username")
        )

        ts_map = {}
        if selected_sem and subjects:
            for ts in TeacherSubject.objects.filter(subject__in=subjects).select_related("teacher"):
                ts_map[(ts.subject_id, ts.division_id, ts.academic_year or "")] = ts.teacher_id

        matrix_rows = []
        for subj in subjects:
            cells = []
            for div in divisions:
                tid = (
                    ts_map.get((subj.id, div.id, acad_year))
                    or ts_map.get((subj.id, div.id, ""))
                    or ts_map.get((subj.id, None, ""))
                )
                cells.append({"division": div, "teacher_id": tid})
            matrix_rows.append({"subject": subj, "cells": cells})

        ay_choices = [c[0] for c in AcademicYearChoiceField().choices if c[0]]
        if acad_year not in ay_choices:
            ay_choices.insert(0, acad_year)

        return render(
            request,
            self.template_name,
            {
                "programs": programs,
                "semesters": semesters,
                "selected_sem": selected_sem,
                "divisions": divisions,
                "teachers": teachers,
                "matrix_rows": matrix_rows,
                "current_program": prog_id,
                "current_semester": str(selected_sem.id) if selected_sem else "",
                "current_academic_year": acad_year,
                "academic_years": ay_choices,
            },
        )

    def post(self, request, *args, **kwargs):
        from django.db import transaction

        sem_id = request.POST.get("semester_id", "").strip()
        prog_id = request.POST.get("program_id", "").strip()
        acad_year = request.POST.get("academic_year", "").strip() or None
        selected_sem = get_object_or_404(Semester, id=sem_id)
        divisions = list(Division.objects.filter(semester=selected_sem))
        subjects = list(selected_sem.subjects.all())

        updated = 0
        with transaction.atomic():
            for subj in subjects:
                for div in divisions:
                    t_id = request.POST.get(f"assign_{subj.id}_{div.id}", "").strip()
                    if t_id:
                        TeacherSubject.objects.update_or_create(
                            subject=subj,
                            division=div,
                            academic_year=acad_year,
                            defaults={"teacher_id": t_id},
                        )
                        updated += 1
        messages.success(request, f"Saved {updated} division teacher assignment(s) for {selected_sem}.")
        return redirect(
            f"{reverse('staff:curriculum_matrix')}?program={prog_id}&semester={sem_id}&academic_year={acad_year or ''}"
        )


class ClassroomCreateView(StaffRequiredMixin, View):
    """
    Creates a new Classroom resource.
    """

    template_name = "staff/resources/classrooms/form.html"

    def get(self, request, *args, **kwargs):
        form = ClassroomForm()
        return render(request, self.template_name, {"form": form, "is_edit": False})

    def post(self, request, *args, **kwargs):
        form = ClassroomForm(data=request.POST)
        if form.is_valid():
            cr = form.save()
            messages.success(request, f"Classroom '{cr.building} - {cr.room_number}' created successfully.")
            return redirect("staff:classrooms")
        return render(request, self.template_name, {"form": form, "is_edit": False})


class ClassroomEditView(StaffRequiredMixin, View):
    """
    Edits an existing Classroom resource.
    """

    template_name = "staff/resources/classrooms/form.html"

    def get(self, request, id, *args, **kwargs):
        classroom = get_object_or_404(Classroom, id=id)
        form = ClassroomForm(instance=classroom)
        return render(request, self.template_name, {"form": form, "classroom": classroom, "is_edit": True})

    def post(self, request, id, *args, **kwargs):
        classroom = get_object_or_404(Classroom, id=id)
        form = ClassroomForm(instance=classroom, data=request.POST)
        if form.is_valid():
            cr = form.save()
            messages.success(request, f"Classroom '{cr.building} - {cr.room_number}' updated successfully.")
            return redirect("staff:classroom_detail", id=cr.id)
        return render(request, self.template_name, {"form": form, "classroom": classroom, "is_edit": True})


class ClassroomDetailView(StaffRequiredMixin, View):
    """
    Renders detailed view for a Classroom resource including current schedule.
    """

    template_name = "staff/resources/classrooms/detail.html"

    def get(self, request, id, *args, **kwargs):
        classroom = get_object_or_404(Classroom, id=id)
        slots = classroom.timetable_slots.select_related("timetable", "subject", "teacher", "division").order_by("day", "start_time")
        return render(request, self.template_name, {"classroom": classroom, "slots": slots})


# ==================== RESOURCE MANAGEMENT: LABORATORIES ====================

class LaboratoryListView(StaffRequiredMixin, View):
    """
    Laboratory resource directory: search, status filter, and pagination.
    """

    template_name = "staff/resources/laboratories/list.html"

    def get(self, request, *args, **kwargs):
        queryset = Laboratory.objects.all().order_by("building", "lab_number")

        q = request.GET.get("q", "").strip()
        if q:
            queryset = queryset.filter(
                Q(building__icontains=q)
                | Q(lab_number__icontains=q)
                | Q(name__icontains=q)
            )

        building_filter = request.GET.get("building", "").strip()
        if building_filter:
            queryset = queryset.filter(building__iexact=building_filter)

        status_filter = request.GET.get("status", "").strip().upper()
        if status_filter in Laboratory.Status.values:
            queryset = queryset.filter(status=status_filter)

        buildings = Laboratory.objects.values_list("building", flat=True).distinct().order_by("building")
        total_laboratories = Laboratory.objects.count()
        available_count = Laboratory.objects.filter(status=Laboratory.Status.AVAILABLE).count()
        maintenance_count = Laboratory.objects.filter(status=Laboratory.Status.MAINTENANCE).count()

        paginator = Paginator(queryset, 20)
        page_number = request.GET.get("page", 1)
        page_obj = paginator.get_page(page_number)

        query_params = request.GET.copy()
        if "page" in query_params:
            query_params.pop("page")
        preserved_querystring = query_params.urlencode()

        context = {
            "laboratories": page_obj,
            "page_obj": page_obj,
            "paginator": paginator,
            "q": q,
            "current_building": building_filter,
            "current_status": status_filter,
            "buildings": buildings,
            "status_choices": Laboratory.Status.choices,
            "total_laboratories": total_laboratories,
            "available_count": available_count,
            "maintenance_count": maintenance_count,
            "preserved_querystring": preserved_querystring,
        }
        from django.utils.http import url_has_allowed_host_and_scheme
        next_url = request.GET.get("next", "").strip()
        if next_url and url_has_allowed_host_and_scheme(next_url, allowed_hosts={request.get_host()}):
            context["back_url"] = next_url
        else:
            context["back_url"] = reverse("staff:timetables")
        context["departments"] = Department.objects.all().order_by("name")
        context["programs"] = Program.objects.select_related("department").all().order_by("name")
        sem_subjects_map = {}
        for sem_obj in Semester.objects.prefetch_related("subjects").all():
            sem_subjects_map[str(sem_obj.id)] = [
                {
                    "id": str(subj.id),
                    "code": subj.code,
                    "name": subj.name,
                    "subject_type": subj.type,
                    "weekly_lectures": subj.weekly_lectures,
                    "weekly_practicals": subj.weekly_practicals,
                    "duration_minutes": subj.duration_minutes,
                    "practical_duration_minutes": subj.practical_duration_minutes or 120,
                }
                for subj in sem_obj.subjects.all().order_by("code")
            ]
        prog_subjects_map = {}
        for subj in Subject.objects.all().order_by("code"):
            prog_subjects_map.setdefault(str(subj.program_id), []).append({
                "id": str(subj.id),
                "code": subj.code,
                "name": subj.name,
            })
        teachers_list = [
            {"id": str(t.id), "name": t.user.get_full_name() or t.user.username, "code": t.employee_code}
            for t in TeacherProfile.objects.select_related("user").filter(status=TeacherProfile.Status.ACTIVE).order_by("user__first_name", "user__last_name")
        ]
        ts_map = {}
        sem_ts_map = {}
        for ts in TeacherSubject.objects.filter(division__isnull=False).select_related("division", "subject", "teacher"):
            key = f"{ts.division_id}|{ts.academic_year or ''}"
            ts_map.setdefault(key, {})[str(ts.subject_id)] = str(ts.teacher_id)
            if ts.division.semester_id:
                sem_ts_map.setdefault(str(ts.division.semester_id), {})[str(ts.subject_id)] = str(ts.teacher_id)

        context["spreadsheet_data"] = {
            "departments": [
                {"id": str(d.id), "name": d.name, "code": d.code}
                for d in Department.objects.all().order_by("name")
            ],
            "programs": [
                {
                    "id": str(p.id),
                    "name": p.name,
                    "code": p.code,
                    "department_id": str(p.department_id),
                    "duration_years": p.duration_years,
                }
                for p in Program.objects.select_related("department").all().order_by("name")
            ],
            "semesters": [
                {
                    "id": str(s.id),
                    "number": s.number,
                    "program_id": str(s.program_id),
                    "academic_year": s.academic_year,
                }
                for s in Semester.objects.select_related("program").all().order_by("program__name", "number")
            ],
            "divisions": [
                {
                    "id": str(div.id),
                    "name": div.name,
                    "semester_id": str(div.semester_id),
                    "capacity": div.capacity,
                }
                for div in Division.objects.select_related("semester", "semester__program").all().order_by(
                    "semester__program__name", "semester__number", "name"
                )
            ],
            "semester_subjects": sem_subjects_map,
            "program_subjects": prog_subjects_map,
            "teachers": teachers_list,
            "teacher_subjects": ts_map,
            "semester_teacher_subjects": sem_ts_map,
        }
        return render(request, self.template_name, context)


class TimetableCreateDraftView(StaffRequiredMixin, View):
    """Create a new editable DRAFT timetable by cloning a PUBLISHED timetable's slots."""

    def post(self, request, id, *args, **kwargs):
        from django.db import transaction
        from django.db.models import Max

        pub_tt = get_object_or_404(Timetable, id=id, status=Timetable.Status.PUBLISHED)
        with transaction.atomic():
            max_ver = (
                Timetable.objects.filter(
                    semester=pub_tt.semester, academic_year=pub_tt.academic_year
                ).aggregate(Max("version"))["version__max"]
                or 0
            )
            new_draft = Timetable.objects.create(
                semester=pub_tt.semester,
                academic_year=pub_tt.academic_year,
                version=max_ver + 1,
                status=Timetable.Status.DRAFT,
                created_by=request.user,
            )
            slots_to_copy = [
                TimetableSlot(
                    timetable=new_draft,
                    division=s.division,
                    subject=s.subject,
                    teacher=s.teacher,
                    classroom=s.classroom,
                    laboratory=s.laboratory,
                    day=s.day,
                    start_time=s.start_time,
                    end_time=s.end_time,
                    session_type=s.session_type,
                )
                for s in pub_tt.slots.all()
            ]
            if slots_to_copy:
                TimetableSlot.objects.bulk_create(slots_to_copy)
        messages.success(request, f"Created Draft v{new_draft.version} from Published v{pub_tt.version}.")
        return redirect("staff:timetable_detail", id=new_draft.id)


class TimetableWithdrawView(StaffRequiredMixin, View):
    """Withdraw an active PUBLISHED timetable by archiving it without deleting slots/history."""

    def post(self, request, id, *args, **kwargs):
        from django.db import transaction

        pub_tt = get_object_or_404(Timetable, id=id, status=Timetable.Status.PUBLISHED)
        with transaction.atomic():
            pub_tt.status = Timetable.Status.ARCHIVED
            pub_tt.save(update_fields=["status", "updated_at"])
        messages.success(request, f"Withdrew publication for v{pub_tt.version} (archived).")
        return redirect("staff:timetables")


class TimetableBulkDeleteOlderView(StaffRequiredMixin, View):
    """Permanently delete all timetable versions older than the latest 5 for a Semester + Academic Year."""

    def post(self, request, *args, **kwargs):
        from django.db import transaction
        from django.db.models import ProtectedError

        semester_id = request.POST.get("semester_id", "").strip()
        academic_year = request.POST.get("academic_year", "").strip()
        if not semester_id or not academic_year:
            messages.error(request, "Semester and Academic Year are required for bulk cleanup.")
            return redirect("staff:timetables")

        qs = Timetable.objects.filter(
            semester_id=semester_id, academic_year=academic_year
        ).order_by("-created_at", "-version", "-id")
        ids_to_delete = list(qs.values_list("id", flat=True)[5:])
        if not ids_to_delete:
            messages.info(request, "5 or fewer versions exist; no older versions to delete.")
        else:
            try:
                with transaction.atomic():
                    deleted_count, _ = Timetable.objects.filter(id__in=ids_to_delete).delete()
                messages.success(request, f"Deleted {len(ids_to_delete)} older timetable version(s).")
            except ProtectedError:
                messages.error(request, "Cannot delete older versions because one or more are referenced by protected records.")
        return redirect(f"{reverse('staff:timetables')}?history_semester={semester_id}&history_year={academic_year}")


class CurriculumMatrixView(StaffRequiredMixin, View):
    """Unified Semester Curriculum & Bulk Division Teacher Assignment Matrix."""

    template_name = "staff/academic/subjects/curriculum_matrix.html"

    def get(self, request, *args, **kwargs):
        from staff.forms import AcademicYearChoiceField

        programs = Program.objects.select_related("department").all().order_by("name")
        prog_id = request.GET.get("program", "").strip()
        sem_id = request.GET.get("semester", "").strip()
        acad_year = request.GET.get("academic_year", "").strip() or "2026-2027"

        semesters = Semester.objects.select_related("program").all().order_by("program__name", "number")
        if prog_id:
            semesters = semesters.filter(program_id=prog_id)

        selected_sem = None
        if sem_id:
            selected_sem = semesters.filter(id=sem_id).first()
        elif semesters.exists():
            selected_sem = semesters.first()

        divisions = list(Division.objects.filter(semester=selected_sem).order_by("name")) if selected_sem else []
        subjects = list(selected_sem.subjects.all().order_by("code")) if selected_sem else []
        teachers = list(
            TeacherProfile.objects.filter(status=TeacherProfile.Status.ACTIVE)
            .select_related("user")
            .order_by("user__first_name", "user__username")
        )

        ts_map = {}
        if selected_sem and subjects:
            for ts in TeacherSubject.objects.filter(subject__in=subjects).select_related("teacher"):
                ts_map[(ts.subject_id, ts.division_id, ts.academic_year or "")] = ts.teacher_id

        matrix_rows = []
        for subj in subjects:
            cells = []
            for div in divisions:
                tid = (
                    ts_map.get((subj.id, div.id, acad_year))
                    or ts_map.get((subj.id, div.id, ""))
                    or ts_map.get((subj.id, None, ""))
                )
                cells.append({"division": div, "teacher_id": tid})
            matrix_rows.append({"subject": subj, "cells": cells})

        ay_choices = [c[0] for c in AcademicYearChoiceField().choices if c[0]]
        if acad_year not in ay_choices:
            ay_choices.insert(0, acad_year)

        return render(
            request,
            self.template_name,
            {
                "programs": programs,
                "semesters": semesters,
                "selected_sem": selected_sem,
                "divisions": divisions,
                "teachers": teachers,
                "matrix_rows": matrix_rows,
                "current_program": prog_id,
                "current_semester": str(selected_sem.id) if selected_sem else "",
                "current_academic_year": acad_year,
                "academic_years": ay_choices,
            },
        )

    def post(self, request, *args, **kwargs):
        from django.db import transaction

        sem_id = request.POST.get("semester_id", "").strip()
        prog_id = request.POST.get("program_id", "").strip()
        acad_year = request.POST.get("academic_year", "").strip() or None
        selected_sem = get_object_or_404(Semester, id=sem_id)
        divisions = list(Division.objects.filter(semester=selected_sem))
        subjects = list(selected_sem.subjects.all())

        updated = 0
        with transaction.atomic():
            for subj in subjects:
                for div in divisions:
                    t_id = request.POST.get(f"assign_{subj.id}_{div.id}", "").strip()
                    if t_id:
                        TeacherSubject.objects.update_or_create(
                            subject=subj,
                            division=div,
                            academic_year=acad_year,
                            defaults={"teacher_id": t_id},
                        )
                        updated += 1
        messages.success(request, f"Saved {updated} division teacher assignment(s) for {selected_sem}.")
        return redirect(
            f"{reverse('staff:curriculum_matrix')}?program={prog_id}&semester={sem_id}&academic_year={acad_year or ''}"
        )


class TimetableDeleteView(StaffRequiredMixin, View):
    """Permanently delete a regular timetable version and its slots (POST-only)."""

    def post(self, request, id, *args, **kwargs):
        from django.db import transaction
        from django.db.models import ProtectedError

        tt = get_object_or_404(Timetable, id=id)
        label = f"{tt.semester} ({tt.academic_year}) v{tt.version} [{tt.status}]"
        try:
            with transaction.atomic():
                tt.delete()
            messages.success(request, f"Deleted timetable {label}.")
        except ProtectedError:
            messages.error(request, f"Cannot delete {label} because it is referenced by protected records.")
        return redirect("staff:timetables")


class TimetableBulkDeleteOlderView(StaffRequiredMixin, View):
    """Permanently delete all timetable versions older than the latest 5 for a Semester + Academic Year."""

    def post(self, request, *args, **kwargs):
        from django.db import transaction
        from django.db.models import ProtectedError

        semester_id = request.POST.get("semester_id", "").strip()
        academic_year = request.POST.get("academic_year", "").strip()
        if not semester_id or not academic_year:
            messages.error(request, "Semester and Academic Year are required for bulk cleanup.")
            return redirect("staff:timetables")

        qs = Timetable.objects.filter(
            semester_id=semester_id, academic_year=academic_year
        ).order_by("-created_at", "-version", "-id")
        ids_to_delete = list(qs.values_list("id", flat=True)[5:])
        if not ids_to_delete:
            messages.info(request, "5 or fewer versions exist; no older versions to delete.")
        else:
            try:
                with transaction.atomic():
                    deleted_count, _ = Timetable.objects.filter(id__in=ids_to_delete).delete()
                messages.success(request, f"Deleted {len(ids_to_delete)} older timetable version(s).")
            except ProtectedError:
                messages.error(request, "Cannot delete older versions because one or more are referenced by protected records.")
        return redirect(f"{reverse('staff:timetables')}?history_semester={semester_id}&history_year={academic_year}")


class CurriculumMatrixView(StaffRequiredMixin, View):
    """Unified Semester Curriculum & Bulk Division Teacher Assignment Matrix."""

    template_name = "staff/academic/subjects/curriculum_matrix.html"

    def get(self, request, *args, **kwargs):
        from staff.forms import AcademicYearChoiceField

        programs = Program.objects.select_related("department").all().order_by("name")
        prog_id = request.GET.get("program", "").strip()
        sem_id = request.GET.get("semester", "").strip()
        acad_year = request.GET.get("academic_year", "").strip() or "2026-2027"

        semesters = Semester.objects.select_related("program").all().order_by("program__name", "number")
        if prog_id:
            semesters = semesters.filter(program_id=prog_id)

        selected_sem = None
        if sem_id:
            selected_sem = semesters.filter(id=sem_id).first()
        elif semesters.exists():
            selected_sem = semesters.first()

        divisions = list(Division.objects.filter(semester=selected_sem).order_by("name")) if selected_sem else []
        subjects = list(selected_sem.subjects.all().order_by("code")) if selected_sem else []
        teachers = list(
            TeacherProfile.objects.filter(status=TeacherProfile.Status.ACTIVE)
            .select_related("user")
            .order_by("user__first_name", "user__username")
        )

        ts_map = {}
        if selected_sem and subjects:
            for ts in TeacherSubject.objects.filter(subject__in=subjects).select_related("teacher"):
                ts_map[(ts.subject_id, ts.division_id, ts.academic_year or "")] = ts.teacher_id

        matrix_rows = []
        for subj in subjects:
            cells = []
            for div in divisions:
                tid = (
                    ts_map.get((subj.id, div.id, acad_year))
                    or ts_map.get((subj.id, div.id, ""))
                    or ts_map.get((subj.id, None, ""))
                )
                cells.append({"division": div, "teacher_id": tid})
            matrix_rows.append({"subject": subj, "cells": cells})

        ay_choices = [c[0] for c in AcademicYearChoiceField().choices if c[0]]
        if acad_year not in ay_choices:
            ay_choices.insert(0, acad_year)

        return render(
            request,
            self.template_name,
            {
                "programs": programs,
                "semesters": semesters,
                "selected_sem": selected_sem,
                "divisions": divisions,
                "teachers": teachers,
                "matrix_rows": matrix_rows,
                "current_program": prog_id,
                "current_semester": str(selected_sem.id) if selected_sem else "",
                "current_academic_year": acad_year,
                "academic_years": ay_choices,
            },
        )

    def post(self, request, *args, **kwargs):
        from django.db import transaction

        sem_id = request.POST.get("semester_id", "").strip()
        prog_id = request.POST.get("program_id", "").strip()
        acad_year = request.POST.get("academic_year", "").strip() or None
        selected_sem = get_object_or_404(Semester, id=sem_id)
        divisions = list(Division.objects.filter(semester=selected_sem))
        subjects = list(selected_sem.subjects.all())

        updated = 0
        with transaction.atomic():
            for subj in subjects:
                for div in divisions:
                    t_id = request.POST.get(f"assign_{subj.id}_{div.id}", "").strip()
                    if t_id:
                        TeacherSubject.objects.update_or_create(
                            subject=subj,
                            division=div,
                            academic_year=acad_year,
                            defaults={"teacher_id": t_id},
                        )
                        updated += 1
        messages.success(request, f"Saved {updated} division teacher assignment(s) for {selected_sem}.")
        return redirect(
            f"{reverse('staff:curriculum_matrix')}?program={prog_id}&semester={sem_id}&academic_year={acad_year or ''}"
        )


class LaboratoryCreateView(StaffRequiredMixin, View):
    """
    Creates a new Laboratory resource.
    """

    template_name = "staff/resources/laboratories/form.html"

    def get(self, request, *args, **kwargs):
        form = LaboratoryForm()
        return render(request, self.template_name, {"form": form, "is_edit": False})

    def post(self, request, *args, **kwargs):
        form = LaboratoryForm(data=request.POST)
        if form.is_valid():
            lab = form.save()
            messages.success(request, f"Laboratory '{lab.name}' ({lab.building} - {lab.lab_number}) created successfully.")
            return redirect("staff:laboratories")
        return render(request, self.template_name, {"form": form, "is_edit": False})


class LaboratoryEditView(StaffRequiredMixin, View):
    """
    Edits an existing Laboratory resource.
    """

    template_name = "staff/resources/laboratories/form.html"

    def get(self, request, id, *args, **kwargs):
        lab = get_object_or_404(Laboratory, id=id)
        form = LaboratoryForm(instance=lab)
        return render(request, self.template_name, {"form": form, "laboratory": lab, "is_edit": True})

    def post(self, request, id, *args, **kwargs):
        lab = get_object_or_404(Laboratory, id=id)
        form = LaboratoryForm(instance=lab, data=request.POST)
        if form.is_valid():
            lab = form.save()
            messages.success(request, f"Laboratory '{lab.name}' ({lab.building} - {lab.lab_number}) updated successfully.")
            return redirect("staff:laboratory_detail", id=lab.id)
        return render(request, self.template_name, {"form": form, "laboratory": lab, "is_edit": True})


class LaboratoryDetailView(StaffRequiredMixin, View):
    """
    Renders detailed view for a Laboratory resource including practical batch allocations.
    """

    template_name = "staff/resources/laboratories/detail.html"

    def get(self, request, id, *args, **kwargs):
        lab = get_object_or_404(Laboratory, id=id)
        slots = lab.timetable_slots.select_related("timetable", "subject", "teacher", "division").order_by("day", "start_time")
        return render(request, self.template_name, {"laboratory": lab, "slots": slots})


# ==============================================================================
# STAFF TIMETABLE MANAGEMENT VIEWS
# ==============================================================================

class TimetableListView(StaffRequiredMixin, View):
    """
    Renders the Timetable List page with filtering by Program, Semester, Academic Year,
    Status, and search. Displays version, status badges, and actions.
    """

    template_name = "staff/timetables/list.html"

    def get(self, request, *args, **kwargs):
        queryset = Timetable.objects.select_related("semester", "semester__program", "semester__program__department", "created_by").all().order_by("-created_at", "-version", "-id")

        q = request.GET.get("q", "").strip()
        program_id = request.GET.get("program", "").strip()
        semester_id = request.GET.get("semester", "").strip()
        status_param = request.GET.get("status", "").strip().upper()
        academic_year = request.GET.get("academic_year", "").strip()

        if q:
            queryset = queryset.filter(
                Q(semester__program__name__icontains=q)
                | Q(semester__program__code__icontains=q)
                | Q(academic_year__icontains=q)
            )

        if program_id:
            queryset = queryset.filter(semester__program_id=program_id)

        if semester_id:
            queryset = queryset.filter(semester_id=semester_id)

        if status_param and status_param in Timetable.Status.values:
            queryset = queryset.filter(status=status_param)

        if academic_year:
            queryset = queryset.filter(academic_year__icontains=academic_year)

        history_semester = request.GET.get("history_semester", "").strip()
        history_year = request.GET.get("history_year", "").strip()
        show_history = bool(history_semester or history_year or request.GET.get("show_history") == "1")
        if history_semester:
            queryset = queryset.filter(semester_id=history_semester)
        if history_year:
            queryset = queryset.filter(academic_year=history_year)

        if show_history:
            older_versions_count = max(0, queryset.count() - 5) if hasattr(queryset, "count") else max(0, len(queryset) - 5)
            queryset = queryset[:5]
        else:
            older_versions_count = 0
            seen_draft_contexts = set()
            filtered_items = []
            for tt in queryset:
                if tt.status == Timetable.Status.PUBLISHED:
                    filtered_items.append(tt)
                else:
                    ctx_key = (tt.semester_id, tt.academic_year)
                    if ctx_key not in seen_draft_contexts:
                        seen_draft_contexts.add(ctx_key)
                        filtered_items.append(tt)
            queryset = filtered_items

        # Statistics
        total_timetables = Timetable.objects.count()
        published_count = Timetable.objects.filter(status=Timetable.Status.PUBLISHED).count()
        draft_count = Timetable.objects.filter(status=Timetable.Status.DRAFT).count()
        review_count = Timetable.objects.filter(status__in=[Timetable.Status.GENERATED, Timetable.Status.REVIEW]).count()

        paginator = Paginator(queryset, 10)
        page_number = request.GET.get("page", 1)
        page_obj = paginator.get_page(page_number)

        # Query param persistence
        query_params = request.GET.copy()
        if "page" in query_params:
            del query_params["page"]
        preserved_querystring = query_params.urlencode()

        programs = Program.objects.all().order_by("name")
        semesters = Semester.objects.select_related("program").all().order_by("program__name", "number")

        from django.utils.http import url_has_allowed_host_and_scheme
        next_url = request.GET.get("next", "").strip()
        if next_url and url_has_allowed_host_and_scheme(next_url, allowed_hosts={request.get_host()}):
            back_url = next_url
        else:
            back_url = reverse("staff:timetables")

        context = {
            "page_obj": page_obj,
            "show_history": show_history,
            "back_url": back_url,
            "paginator": paginator,
            "q": q,
            "current_program": program_id,
            "current_semester": semester_id,
            "current_status": status_param,
            "current_academic_year": academic_year,
            "programs": programs,
            "semesters": semesters,
            "total_timetables": total_timetables,
            "published_count": published_count,
            "draft_count": draft_count,
            "review_count": review_count,
            "preserved_querystring": preserved_querystring,
            "status_choices": Timetable.Status.choices,
            "history_semester": history_semester,
            "history_year": history_year,
            "older_versions_count": older_versions_count,
        }
        if show_history:
            return render(request, "staff/timetables/version_history.html", context)
        from django.utils.http import url_has_allowed_host_and_scheme
        next_url = request.GET.get("next", "").strip()
        if next_url and url_has_allowed_host_and_scheme(next_url, allowed_hosts={request.get_host()}):
            context["back_url"] = next_url
        else:
            context["back_url"] = reverse("staff:timetables")
        context["departments"] = Department.objects.all().order_by("name")
        context["programs"] = Program.objects.select_related("department").all().order_by("name")
        sem_subjects_map = {}
        for sem_obj in Semester.objects.prefetch_related("subjects").all():
            sem_subjects_map[str(sem_obj.id)] = [
                {
                    "id": str(subj.id),
                    "code": subj.code,
                    "name": subj.name,
                    "subject_type": subj.type,
                    "weekly_lectures": subj.weekly_lectures,
                    "weekly_practicals": subj.weekly_practicals,
                    "duration_minutes": subj.duration_minutes,
                    "practical_duration_minutes": subj.practical_duration_minutes or 120,
                }
                for subj in sem_obj.subjects.all().order_by("code")
            ]
        prog_subjects_map = {}
        for subj in Subject.objects.all().order_by("code"):
            prog_subjects_map.setdefault(str(subj.program_id), []).append({
                "id": str(subj.id),
                "code": subj.code,
                "name": subj.name,
            })
        teachers_list = [
            {"id": str(t.id), "name": t.user.get_full_name() or t.user.username, "code": t.employee_code}
            for t in TeacherProfile.objects.select_related("user").filter(status=TeacherProfile.Status.ACTIVE).order_by("user__first_name", "user__last_name")
        ]
        ts_map = {}
        sem_ts_map = {}
        for ts in TeacherSubject.objects.filter(division__isnull=False).select_related("division", "subject", "teacher"):
            key = f"{ts.division_id}|{ts.academic_year or ''}"
            ts_map.setdefault(key, {})[str(ts.subject_id)] = str(ts.teacher_id)
            if ts.division.semester_id:
                sem_ts_map.setdefault(str(ts.division.semester_id), {})[str(ts.subject_id)] = str(ts.teacher_id)

        context["spreadsheet_data"] = {
            "departments": [
                {"id": str(d.id), "name": d.name, "code": d.code}
                for d in Department.objects.all().order_by("name")
            ],
            "programs": [
                {
                    "id": str(p.id),
                    "name": p.name,
                    "code": p.code,
                    "department_id": str(p.department_id),
                    "duration_years": p.duration_years,
                }
                for p in Program.objects.select_related("department").all().order_by("name")
            ],
            "semesters": [
                {
                    "id": str(s.id),
                    "number": s.number,
                    "program_id": str(s.program_id),
                    "academic_year": s.academic_year,
                }
                for s in Semester.objects.select_related("program").all().order_by("program__name", "number")
            ],
            "divisions": [
                {
                    "id": str(div.id),
                    "name": div.name,
                    "semester_id": str(div.semester_id),
                    "capacity": div.capacity,
                }
                for div in Division.objects.select_related("semester", "semester__program").all().order_by(
                    "semester__program__name", "semester__number", "name"
                )
            ],
            "semester_subjects": sem_subjects_map,
            "program_subjects": prog_subjects_map,
            "teachers": teachers_list,
            "teacher_subjects": ts_map,
            "semester_teacher_subjects": sem_ts_map,
        }
        return render(request, self.template_name, context)


class TimetableCreateDraftView(StaffRequiredMixin, View):
    """Create a new editable DRAFT timetable by cloning a PUBLISHED timetable's slots."""

    def post(self, request, id, *args, **kwargs):
        from django.db import transaction
        from django.db.models import Max

        pub_tt = get_object_or_404(Timetable, id=id, status=Timetable.Status.PUBLISHED)
        with transaction.atomic():
            max_ver = (
                Timetable.objects.filter(
                    semester=pub_tt.semester, academic_year=pub_tt.academic_year
                ).aggregate(Max("version"))["version__max"]
                or 0
            )
            new_draft = Timetable.objects.create(
                semester=pub_tt.semester,
                academic_year=pub_tt.academic_year,
                version=max_ver + 1,
                status=Timetable.Status.DRAFT,
                created_by=request.user,
            )
            slots_to_copy = [
                TimetableSlot(
                    timetable=new_draft,
                    division=s.division,
                    subject=s.subject,
                    teacher=s.teacher,
                    classroom=s.classroom,
                    laboratory=s.laboratory,
                    day=s.day,
                    start_time=s.start_time,
                    end_time=s.end_time,
                    session_type=s.session_type,
                )
                for s in pub_tt.slots.all()
            ]
            if slots_to_copy:
                TimetableSlot.objects.bulk_create(slots_to_copy)
        messages.success(request, f"Created Draft v{new_draft.version} from Published v{pub_tt.version}.")
        return redirect("staff:timetable_detail", id=new_draft.id)


class TimetableWithdrawView(StaffRequiredMixin, View):
    """Withdraw an active PUBLISHED timetable by archiving it without deleting slots/history."""

    def post(self, request, id, *args, **kwargs):
        from django.db import transaction

        pub_tt = get_object_or_404(Timetable, id=id, status=Timetable.Status.PUBLISHED)
        with transaction.atomic():
            pub_tt.status = Timetable.Status.ARCHIVED
            pub_tt.save(update_fields=["status", "updated_at"])
        messages.success(request, f"Withdrew publication for v{pub_tt.version} (archived).")
        return redirect("staff:timetables")


class TimetableBulkDeleteOlderView(StaffRequiredMixin, View):
    """Permanently delete all timetable versions older than the latest 5 for a Semester + Academic Year."""

    def post(self, request, *args, **kwargs):
        from django.db import transaction
        from django.db.models import ProtectedError

        semester_id = request.POST.get("semester_id", "").strip()
        academic_year = request.POST.get("academic_year", "").strip()
        if not semester_id or not academic_year:
            messages.error(request, "Semester and Academic Year are required for bulk cleanup.")
            return redirect("staff:timetables")

        qs = Timetable.objects.filter(
            semester_id=semester_id, academic_year=academic_year
        ).order_by("-created_at", "-version", "-id")
        ids_to_delete = list(qs.values_list("id", flat=True)[5:])
        if not ids_to_delete:
            messages.info(request, "5 or fewer versions exist; no older versions to delete.")
        else:
            try:
                with transaction.atomic():
                    deleted_count, _ = Timetable.objects.filter(id__in=ids_to_delete).delete()
                messages.success(request, f"Deleted {len(ids_to_delete)} older timetable version(s).")
            except ProtectedError:
                messages.error(request, "Cannot delete older versions because one or more are referenced by protected records.")
        return redirect(f"{reverse('staff:timetables')}?history_semester={semester_id}&history_year={academic_year}")


class CurriculumMatrixView(StaffRequiredMixin, View):
    """Unified Semester Curriculum & Bulk Division Teacher Assignment Matrix."""

    template_name = "staff/academic/subjects/curriculum_matrix.html"

    def get(self, request, *args, **kwargs):
        from staff.forms import AcademicYearChoiceField

        programs = Program.objects.select_related("department").all().order_by("name")
        prog_id = request.GET.get("program", "").strip()
        sem_id = request.GET.get("semester", "").strip()
        acad_year = request.GET.get("academic_year", "").strip() or "2026-2027"

        semesters = Semester.objects.select_related("program").all().order_by("program__name", "number")
        if prog_id:
            semesters = semesters.filter(program_id=prog_id)

        selected_sem = None
        if sem_id:
            selected_sem = semesters.filter(id=sem_id).first()
        elif semesters.exists():
            selected_sem = semesters.first()

        divisions = list(Division.objects.filter(semester=selected_sem).order_by("name")) if selected_sem else []
        subjects = list(selected_sem.subjects.all().order_by("code")) if selected_sem else []
        teachers = list(
            TeacherProfile.objects.filter(status=TeacherProfile.Status.ACTIVE)
            .select_related("user")
            .order_by("user__first_name", "user__username")
        )

        ts_map = {}
        if selected_sem and subjects:
            for ts in TeacherSubject.objects.filter(subject__in=subjects).select_related("teacher"):
                ts_map[(ts.subject_id, ts.division_id, ts.academic_year or "")] = ts.teacher_id

        matrix_rows = []
        for subj in subjects:
            cells = []
            for div in divisions:
                tid = (
                    ts_map.get((subj.id, div.id, acad_year))
                    or ts_map.get((subj.id, div.id, ""))
                    or ts_map.get((subj.id, None, ""))
                )
                cells.append({"division": div, "teacher_id": tid})
            matrix_rows.append({"subject": subj, "cells": cells})

        ay_choices = [c[0] for c in AcademicYearChoiceField().choices if c[0]]
        if acad_year not in ay_choices:
            ay_choices.insert(0, acad_year)

        return render(
            request,
            self.template_name,
            {
                "programs": programs,
                "semesters": semesters,
                "selected_sem": selected_sem,
                "divisions": divisions,
                "teachers": teachers,
                "matrix_rows": matrix_rows,
                "current_program": prog_id,
                "current_semester": str(selected_sem.id) if selected_sem else "",
                "current_academic_year": acad_year,
                "academic_years": ay_choices,
            },
        )

    def post(self, request, *args, **kwargs):
        from django.db import transaction

        sem_id = request.POST.get("semester_id", "").strip()
        prog_id = request.POST.get("program_id", "").strip()
        acad_year = request.POST.get("academic_year", "").strip() or None
        selected_sem = get_object_or_404(Semester, id=sem_id)
        divisions = list(Division.objects.filter(semester=selected_sem))
        subjects = list(selected_sem.subjects.all())

        updated = 0
        with transaction.atomic():
            for subj in subjects:
                for div in divisions:
                    t_id = request.POST.get(f"assign_{subj.id}_{div.id}", "").strip()
                    if t_id:
                        TeacherSubject.objects.update_or_create(
                            subject=subj,
                            division=div,
                            academic_year=acad_year,
                            defaults={"teacher_id": t_id},
                        )
                        updated += 1
        messages.success(request, f"Saved {updated} division teacher assignment(s) for {selected_sem}.")
        return redirect(
            f"{reverse('staff:curriculum_matrix')}?program={prog_id}&semester={sem_id}&academic_year={acad_year or ''}"
        )


class TimetableDeleteView(StaffRequiredMixin, View):
    """Permanently delete a regular timetable version and its slots (POST-only)."""

    def post(self, request, id, *args, **kwargs):
        from django.db import transaction
        from django.db.models import ProtectedError

        tt = get_object_or_404(Timetable, id=id)
        label = f"{tt.semester} ({tt.academic_year}) v{tt.version} [{tt.status}]"
        try:
            with transaction.atomic():
                tt.delete()
            messages.success(request, f"Deleted timetable {label}.")
        except ProtectedError:
            messages.error(request, f"Cannot delete {label} because it is referenced by protected records.")
        return redirect("staff:timetables")


class TimetableBulkDeleteOlderView(StaffRequiredMixin, View):
    """Permanently delete all timetable versions older than the latest 5 for a Semester + Academic Year."""

    def post(self, request, *args, **kwargs):
        from django.db import transaction
        from django.db.models import ProtectedError

        semester_id = request.POST.get("semester_id", "").strip()
        academic_year = request.POST.get("academic_year", "").strip()
        if not semester_id or not academic_year:
            messages.error(request, "Semester and Academic Year are required for bulk cleanup.")
            return redirect("staff:timetables")

        qs = Timetable.objects.filter(
            semester_id=semester_id, academic_year=academic_year
        ).order_by("-created_at", "-version", "-id")
        ids_to_delete = list(qs.values_list("id", flat=True)[5:])
        if not ids_to_delete:
            messages.info(request, "5 or fewer versions exist; no older versions to delete.")
        else:
            try:
                with transaction.atomic():
                    deleted_count, _ = Timetable.objects.filter(id__in=ids_to_delete).delete()
                messages.success(request, f"Deleted {len(ids_to_delete)} older timetable version(s).")
            except ProtectedError:
                messages.error(request, "Cannot delete older versions because one or more are referenced by protected records.")
        return redirect(f"{reverse('staff:timetables')}?history_semester={semester_id}&history_year={academic_year}")


class CurriculumMatrixView(StaffRequiredMixin, View):
    """Unified Semester Curriculum & Bulk Division Teacher Assignment Matrix."""

    template_name = "staff/academic/subjects/curriculum_matrix.html"

    def get(self, request, *args, **kwargs):
        from staff.forms import AcademicYearChoiceField

        programs = Program.objects.select_related("department").all().order_by("name")
        prog_id = request.GET.get("program", "").strip()
        sem_id = request.GET.get("semester", "").strip()
        acad_year = request.GET.get("academic_year", "").strip() or "2026-2027"

        semesters = Semester.objects.select_related("program").all().order_by("program__name", "number")
        if prog_id:
            semesters = semesters.filter(program_id=prog_id)

        selected_sem = None
        if sem_id:
            selected_sem = semesters.filter(id=sem_id).first()
        elif semesters.exists():
            selected_sem = semesters.first()

        divisions = list(Division.objects.filter(semester=selected_sem).order_by("name")) if selected_sem else []
        subjects = list(selected_sem.subjects.all().order_by("code")) if selected_sem else []
        teachers = list(
            TeacherProfile.objects.filter(status=TeacherProfile.Status.ACTIVE)
            .select_related("user")
            .order_by("user__first_name", "user__username")
        )

        ts_map = {}
        if selected_sem and subjects:
            for ts in TeacherSubject.objects.filter(subject__in=subjects).select_related("teacher"):
                ts_map[(ts.subject_id, ts.division_id, ts.academic_year or "")] = ts.teacher_id

        matrix_rows = []
        for subj in subjects:
            cells = []
            for div in divisions:
                tid = (
                    ts_map.get((subj.id, div.id, acad_year))
                    or ts_map.get((subj.id, div.id, ""))
                    or ts_map.get((subj.id, None, ""))
                )
                cells.append({"division": div, "teacher_id": tid})
            matrix_rows.append({"subject": subj, "cells": cells})

        ay_choices = [c[0] for c in AcademicYearChoiceField().choices if c[0]]
        if acad_year not in ay_choices:
            ay_choices.insert(0, acad_year)

        return render(
            request,
            self.template_name,
            {
                "programs": programs,
                "semesters": semesters,
                "selected_sem": selected_sem,
                "divisions": divisions,
                "teachers": teachers,
                "matrix_rows": matrix_rows,
                "current_program": prog_id,
                "current_semester": str(selected_sem.id) if selected_sem else "",
                "current_academic_year": acad_year,
                "academic_years": ay_choices,
            },
        )

    def post(self, request, *args, **kwargs):
        from django.db import transaction

        sem_id = request.POST.get("semester_id", "").strip()
        prog_id = request.POST.get("program_id", "").strip()
        acad_year = request.POST.get("academic_year", "").strip() or None
        selected_sem = get_object_or_404(Semester, id=sem_id)
        divisions = list(Division.objects.filter(semester=selected_sem))
        subjects = list(selected_sem.subjects.all())

        updated = 0
        with transaction.atomic():
            for subj in subjects:
                for div in divisions:
                    t_id = request.POST.get(f"assign_{subj.id}_{div.id}", "").strip()
                    if t_id:
                        TeacherSubject.objects.update_or_create(
                            subject=subj,
                            division=div,
                            academic_year=acad_year,
                            defaults={"teacher_id": t_id},
                        )
                        updated += 1
        messages.success(request, f"Saved {updated} division teacher assignment(s) for {selected_sem}.")
        return redirect(
            f"{reverse('staff:curriculum_matrix')}?program={prog_id}&semester={sem_id}&academic_year={acad_year or ''}"
        )


class TimetableCreateView(StaffRequiredMixin, View):
    """
    Creates a new Timetable container. Automates next version for the semester and year.
    """

    template_name = "staff/timetables/form.html"

    def get(self, request, *args, **kwargs):
        form = TimetableForm()
        return render(request, self.template_name, {"form": form})

    def post(self, request, *args, **kwargs):
        form = TimetableForm(data=request.POST)
        if form.is_valid():
            semester = form.cleaned_data["semester"]
            academic_year = form.cleaned_data["academic_year"]
            status_val = form.cleaned_data.get("status") or Timetable.Status.DRAFT

            from django.db.models import Max
            max_ver = (
                Timetable.objects.filter(
                    semester=semester, academic_year=academic_year
                ).aggregate(Max("version"))["version__max"]
                or 0
            )
            timetable = Timetable.objects.create(
                semester=semester,
                academic_year=academic_year,
                version=max_ver + 1,
                status=status_val,
                created_by=request.user,
            )
            TimetableHistoryService.log_timetable_created(timetable, changed_by=request.user)
            messages.success(request, f"Timetable {timetable.semester} ({timetable.academic_year}) v{timetable.version} created.")
            return redirect("staff:timetable_detail", id=timetable.id)

        return render(request, self.template_name, {"form": form})


class ExamTimetableListView(StaffRequiredMixin, View):
    """
    Staff listing page for Examination Timetables reusing Examination and ExamSchedule models.
    """

    template_name = "staff/timetables/exam_list.html"

    def get(self, request, *args, **kwargs):
        from academics.models import Examination

        q = request.GET.get("q", "").strip()
        status_filter = request.GET.get("status", "").strip()
        exam_type_filter = request.GET.get("exam_type", "").strip()

        exams = Examination.objects.select_related("semester", "semester__program").prefetch_related("schedules").order_by("-created_at")
        if q:
            exams = exams.filter(name__icontains=q)
        if status_filter:
            exams = exams.filter(status=status_filter)
        if exam_type_filter:
            exams = exams.filter(exam_type=exam_type_filter)

        return render(
            request,
            self.template_name,
            {
                "examinations": exams,
                "q": q,
                "status_filter": status_filter,
                "exam_type_filter": exam_type_filter,
                "status_choices": Examination.Status.choices,
                "type_choices": Examination.ExamType.choices,
            },
        )


class TimetableDetailView(StaffRequiredMixin, View):
    """
    Renders weekly grid (Monday–Saturday) showing time-slot matrix,
    lecture vs practical styling, lab/room info, conflict warnings, and actions.
    """

    template_name = "staff/timetables/detail.html"

    def get(self, request, id, *args, **kwargs):
        timetable = get_object_or_404(
            Timetable.objects.select_related(
                "semester", "semester__program", "semester__program__department", "created_by"
            ),
            id=id,
        )

        division_filter = request.GET.get("division", "").strip()

        slots_qs = (
            TimetableSlot.objects.filter(timetable=timetable)
            .select_related(
                "division", "subject", "teacher", "teacher__user", "classroom", "laboratory"
            )
            .order_by("start_time")
        )

        if division_filter:
            slots_qs = slots_qs.filter(division_id=division_filter)

        slots = list(slots_qs)

        # Build time_bands from ProgramScheduleConfig, or fall back to 09:00-17:00 (excluding 13:00-14:00 lunch)
        from datetime import datetime, timedelta, time as dt_time
        from academics.models import ProgramScheduleConfig

        sched_cfg = ProgramScheduleConfig.objects.filter(program=timetable.semester.program).first()
        if sched_cfg:
            d_start = sched_cfg.daily_start_time
            d_end = sched_cfg.daily_end_time
            p_mins = int(sched_cfg.period_duration_minutes or 60)
            l_start = sched_cfg.lunch_start
            l_end = sched_cfg.lunch_end
        else:
            d_start = dt_time(9, 0)
            d_end = dt_time(17, 0)
            p_mins = 60
            l_start = dt_time(13, 0)
            l_end = dt_time(14, 0)

        time_bands = []
        cur_dt = datetime.combine(datetime.today().date(), d_start)
        end_dt = datetime.combine(datetime.today().date(), d_end)
        while cur_dt + timedelta(minutes=p_mins) <= end_dt:
            nxt_dt = cur_dt + timedelta(minutes=p_mins)
            c_t, n_t = cur_dt.time(), nxt_dt.time()
            in_lunch = bool(l_start and l_end and not (n_t <= l_start or c_t >= l_end))
            if not in_lunch:
                s_str = c_t.strftime("%H:%M:%S")
                e_str = n_t.strftime("%H:%M:%S")
                s_12 = c_t.strftime("%I:%M %p")
                e_12 = n_t.strftime("%I:%M %p")
                time_bands.append((s_str, e_str, f"{s_12} - {e_12}"))
            cur_dt = nxt_dt

        days = [
            ("MONDAY", "Monday"),
            ("TUESDAY", "Tuesday"),
            ("WEDNESDAY", "Wednesday"),
            ("THURSDAY", "Thursday"),
            ("FRIDAY", "Friday"),
            ("SATURDAY", "Saturday"),
        ]

        # Group slots by (day, start_time_str)
        grid = {}
        for day_code, _ in days:
            grid[day_code] = {}
            for start_str, _, _ in time_bands:
                grid[day_code][start_str] = []

        for s in slots:
            s_day = s.day
            s_start = s.start_time.strftime("%H:%M:%S")
            if s_day in grid:
                if s_start not in grid[s_day]:
                    grid[s_day][s_start] = []
                grid[s_day][s_start].append(s)

        # Conflict count
        conflict_count = TimetableConflict.objects.filter(
            timetable=timetable, status=TimetableConflict.Status.DETECTED
        ).count()

        divisions = Division.objects.filter(semester=timetable.semester).order_by("name")
        from academics.models import Classroom, Laboratory
        quick_assignments = list(
            TeacherSubject.objects.filter(subject__program=timetable.semester.program)
            .select_related("teacher", "teacher__user", "subject")
            .order_by("subject__code")
        )
        quick_classrooms = list(Classroom.objects.filter(status=Classroom.Status.AVAILABLE).order_by("room_number"))
        quick_laboratories = list(Laboratory.objects.filter(status=Laboratory.Status.AVAILABLE).order_by("lab_number"))

        # Other versions of this semester
        other_versions = Timetable.objects.filter(
            semester=timetable.semester, academic_year=timetable.academic_year
        ).order_by("-version")

        div_count = 1 if division_filter else max(1, divisions.count())
        available_periods = len(days) * len(time_bands) * div_count
        occupied_periods = sum(
            max(1, ((s.end_time.hour * 60 + s.end_time.minute) - (s.start_time.hour * 60 + s.start_time.minute)) // 60)
            for s in slots
        )
        by_dd = {}
        for s in slots:
            by_dd.setdefault((s.division_id, s.day), []).append(
                (s.start_time.hour * 60 + s.start_time.minute, s.end_time.hour * 60 + s.end_time.minute)
            )
        lunch_s = (sched_cfg.lunch_start.hour * 60 + sched_cfg.lunch_start.minute) if (sched_cfg and sched_cfg.lunch_start) else 780
        lunch_e = (sched_cfg.lunch_end.hour * 60 + sched_cfg.lunch_end.minute) if (sched_cfg and sched_cfg.lunch_end) else 840
        internal_gaps = 0
        for ivs in by_dd.values():
            ivs.sort()
            for idx in range(len(ivs) - 1):
                gs, ge = ivs[idx][1], ivs[idx + 1][0]
                if ge > gs and not (gs == lunch_s and ge == lunch_e):
                    internal_gaps += 1

        context = {
            "timetable": timetable,
            "days": days,
            "time_bands": time_bands,
            "grid": grid,
            "slots": slots,
            "total_slots": len(slots),
            "utilization_summary": {
                "available": available_periods,
                "occupied": occupied_periods,
                "unused": max(0, available_periods - occupied_periods),
                "internal_gaps": internal_gaps,
            },
            "conflict_count": conflict_count,
            "divisions": divisions,
            "current_division": division_filter,
            "other_versions": other_versions,
            "quick_assignments": quick_assignments,
            "quick_classrooms": quick_classrooms,
            "quick_laboratories": quick_laboratories,
        }
        from django.utils.http import url_has_allowed_host_and_scheme
        next_url = request.GET.get("next", "").strip()
        if next_url and url_has_allowed_host_and_scheme(next_url, allowed_hosts={request.get_host()}):
            context["back_url"] = next_url
        else:
            context["back_url"] = reverse("staff:timetables")
        context["departments"] = Department.objects.all().order_by("name")
        context["programs"] = Program.objects.select_related("department").all().order_by("name")
        sem_subjects_map = {}
        for sem_obj in Semester.objects.prefetch_related("subjects").all():
            sem_subjects_map[str(sem_obj.id)] = [
                {
                    "id": str(subj.id),
                    "code": subj.code,
                    "name": subj.name,
                    "subject_type": subj.type,
                    "weekly_lectures": subj.weekly_lectures,
                    "weekly_practicals": subj.weekly_practicals,
                    "duration_minutes": subj.duration_minutes,
                    "practical_duration_minutes": subj.practical_duration_minutes or 120,
                }
                for subj in sem_obj.subjects.all().order_by("code")
            ]
        prog_subjects_map = {}
        for subj in Subject.objects.all().order_by("code"):
            prog_subjects_map.setdefault(str(subj.program_id), []).append({
                "id": str(subj.id),
                "code": subj.code,
                "name": subj.name,
            })
        teachers_list = [
            {"id": str(t.id), "name": t.user.get_full_name() or t.user.username, "code": t.employee_code}
            for t in TeacherProfile.objects.select_related("user").filter(status=TeacherProfile.Status.ACTIVE).order_by("user__first_name", "user__last_name")
        ]
        ts_map = {}
        sem_ts_map = {}
        for ts in TeacherSubject.objects.filter(division__isnull=False).select_related("division", "subject", "teacher"):
            key = f"{ts.division_id}|{ts.academic_year or ''}"
            ts_map.setdefault(key, {})[str(ts.subject_id)] = str(ts.teacher_id)
            if ts.division.semester_id:
                sem_ts_map.setdefault(str(ts.division.semester_id), {})[str(ts.subject_id)] = str(ts.teacher_id)

        context["spreadsheet_data"] = {
            "departments": [
                {"id": str(d.id), "name": d.name, "code": d.code}
                for d in Department.objects.all().order_by("name")
            ],
            "programs": [
                {
                    "id": str(p.id),
                    "name": p.name,
                    "code": p.code,
                    "department_id": str(p.department_id),
                    "duration_years": p.duration_years,
                }
                for p in Program.objects.select_related("department").all().order_by("name")
            ],
            "semesters": [
                {
                    "id": str(s.id),
                    "number": s.number,
                    "program_id": str(s.program_id),
                    "academic_year": s.academic_year,
                }
                for s in Semester.objects.select_related("program").all().order_by("program__name", "number")
            ],
            "divisions": [
                {
                    "id": str(div.id),
                    "name": div.name,
                    "semester_id": str(div.semester_id),
                    "capacity": div.capacity,
                }
                for div in Division.objects.select_related("semester", "semester__program").all().order_by(
                    "semester__program__name", "semester__number", "name"
                )
            ],
            "semester_subjects": sem_subjects_map,
            "program_subjects": prog_subjects_map,
            "teachers": teachers_list,
            "teacher_subjects": ts_map,
            "semester_teacher_subjects": sem_ts_map,
        }
        return render(request, self.template_name, context)


class TimetableCreateDraftView(StaffRequiredMixin, View):
    """Create a new editable DRAFT timetable by cloning a PUBLISHED timetable's slots."""

    def post(self, request, id, *args, **kwargs):
        from django.db import transaction
        from django.db.models import Max

        pub_tt = get_object_or_404(Timetable, id=id, status=Timetable.Status.PUBLISHED)
        with transaction.atomic():
            max_ver = (
                Timetable.objects.filter(
                    semester=pub_tt.semester, academic_year=pub_tt.academic_year
                ).aggregate(Max("version"))["version__max"]
                or 0
            )
            new_draft = Timetable.objects.create(
                semester=pub_tt.semester,
                academic_year=pub_tt.academic_year,
                version=max_ver + 1,
                status=Timetable.Status.DRAFT,
                created_by=request.user,
            )
            slots_to_copy = [
                TimetableSlot(
                    timetable=new_draft,
                    division=s.division,
                    subject=s.subject,
                    teacher=s.teacher,
                    classroom=s.classroom,
                    laboratory=s.laboratory,
                    day=s.day,
                    start_time=s.start_time,
                    end_time=s.end_time,
                    session_type=s.session_type,
                )
                for s in pub_tt.slots.all()
            ]
            if slots_to_copy:
                TimetableSlot.objects.bulk_create(slots_to_copy)
        messages.success(request, f"Created Draft v{new_draft.version} from Published v{pub_tt.version}.")
        return redirect("staff:timetable_detail", id=new_draft.id)


class TimetableWithdrawView(StaffRequiredMixin, View):
    """Withdraw an active PUBLISHED timetable by archiving it without deleting slots/history."""

    def post(self, request, id, *args, **kwargs):
        from django.db import transaction

        pub_tt = get_object_or_404(Timetable, id=id, status=Timetable.Status.PUBLISHED)
        with transaction.atomic():
            pub_tt.status = Timetable.Status.ARCHIVED
            pub_tt.save(update_fields=["status", "updated_at"])
        messages.success(request, f"Withdrew publication for v{pub_tt.version} (archived).")
        return redirect("staff:timetables")


class TimetableBulkDeleteOlderView(StaffRequiredMixin, View):
    """Permanently delete all timetable versions older than the latest 5 for a Semester + Academic Year."""

    def post(self, request, *args, **kwargs):
        from django.db import transaction
        from django.db.models import ProtectedError

        semester_id = request.POST.get("semester_id", "").strip()
        academic_year = request.POST.get("academic_year", "").strip()
        if not semester_id or not academic_year:
            messages.error(request, "Semester and Academic Year are required for bulk cleanup.")
            return redirect("staff:timetables")

        qs = Timetable.objects.filter(
            semester_id=semester_id, academic_year=academic_year
        ).order_by("-created_at", "-version", "-id")
        ids_to_delete = list(qs.values_list("id", flat=True)[5:])
        if not ids_to_delete:
            messages.info(request, "5 or fewer versions exist; no older versions to delete.")
        else:
            try:
                with transaction.atomic():
                    deleted_count, _ = Timetable.objects.filter(id__in=ids_to_delete).delete()
                messages.success(request, f"Deleted {len(ids_to_delete)} older timetable version(s).")
            except ProtectedError:
                messages.error(request, "Cannot delete older versions because one or more are referenced by protected records.")
        return redirect(f"{reverse('staff:timetables')}?history_semester={semester_id}&history_year={academic_year}")


class CurriculumMatrixView(StaffRequiredMixin, View):
    """Unified Semester Curriculum & Bulk Division Teacher Assignment Matrix."""

    template_name = "staff/academic/subjects/curriculum_matrix.html"

    def get(self, request, *args, **kwargs):
        from staff.forms import AcademicYearChoiceField

        programs = Program.objects.select_related("department").all().order_by("name")
        prog_id = request.GET.get("program", "").strip()
        sem_id = request.GET.get("semester", "").strip()
        acad_year = request.GET.get("academic_year", "").strip() or "2026-2027"

        semesters = Semester.objects.select_related("program").all().order_by("program__name", "number")
        if prog_id:
            semesters = semesters.filter(program_id=prog_id)

        selected_sem = None
        if sem_id:
            selected_sem = semesters.filter(id=sem_id).first()
        elif semesters.exists():
            selected_sem = semesters.first()

        divisions = list(Division.objects.filter(semester=selected_sem).order_by("name")) if selected_sem else []
        subjects = list(selected_sem.subjects.all().order_by("code")) if selected_sem else []
        teachers = list(
            TeacherProfile.objects.filter(status=TeacherProfile.Status.ACTIVE)
            .select_related("user")
            .order_by("user__first_name", "user__username")
        )

        ts_map = {}
        if selected_sem and subjects:
            for ts in TeacherSubject.objects.filter(subject__in=subjects).select_related("teacher"):
                ts_map[(ts.subject_id, ts.division_id, ts.academic_year or "")] = ts.teacher_id

        matrix_rows = []
        for subj in subjects:
            cells = []
            for div in divisions:
                tid = (
                    ts_map.get((subj.id, div.id, acad_year))
                    or ts_map.get((subj.id, div.id, ""))
                    or ts_map.get((subj.id, None, ""))
                )
                cells.append({"division": div, "teacher_id": tid})
            matrix_rows.append({"subject": subj, "cells": cells})

        ay_choices = [c[0] for c in AcademicYearChoiceField().choices if c[0]]
        if acad_year not in ay_choices:
            ay_choices.insert(0, acad_year)

        return render(
            request,
            self.template_name,
            {
                "programs": programs,
                "semesters": semesters,
                "selected_sem": selected_sem,
                "divisions": divisions,
                "teachers": teachers,
                "matrix_rows": matrix_rows,
                "current_program": prog_id,
                "current_semester": str(selected_sem.id) if selected_sem else "",
                "current_academic_year": acad_year,
                "academic_years": ay_choices,
            },
        )

    def post(self, request, *args, **kwargs):
        from django.db import transaction

        sem_id = request.POST.get("semester_id", "").strip()
        prog_id = request.POST.get("program_id", "").strip()
        acad_year = request.POST.get("academic_year", "").strip() or None
        selected_sem = get_object_or_404(Semester, id=sem_id)
        divisions = list(Division.objects.filter(semester=selected_sem))
        subjects = list(selected_sem.subjects.all())

        updated = 0
        with transaction.atomic():
            for subj in subjects:
                for div in divisions:
                    t_id = request.POST.get(f"assign_{subj.id}_{div.id}", "").strip()
                    if t_id:
                        TeacherSubject.objects.update_or_create(
                            subject=subj,
                            division=div,
                            academic_year=acad_year,
                            defaults={"teacher_id": t_id},
                        )
                        updated += 1
        messages.success(request, f"Saved {updated} division teacher assignment(s) for {selected_sem}.")
        return redirect(
            f"{reverse('staff:curriculum_matrix')}?program={prog_id}&semester={sem_id}&academic_year={acad_year or ''}"
        )


class TimetableDeleteView(StaffRequiredMixin, View):
    """Permanently delete a regular timetable version and its slots (POST-only)."""

    def post(self, request, id, *args, **kwargs):
        from django.db import transaction
        from django.db.models import ProtectedError

        tt = get_object_or_404(Timetable, id=id)
        label = f"{tt.semester} ({tt.academic_year}) v{tt.version} [{tt.status}]"
        try:
            with transaction.atomic():
                tt.delete()
            messages.success(request, f"Deleted timetable {label}.")
        except ProtectedError:
            messages.error(request, f"Cannot delete {label} because it is referenced by protected records.")
        return redirect("staff:timetables")


class TimetableBulkDeleteOlderView(StaffRequiredMixin, View):
    """Permanently delete all timetable versions older than the latest 5 for a Semester + Academic Year."""

    def post(self, request, *args, **kwargs):
        from django.db import transaction
        from django.db.models import ProtectedError

        semester_id = request.POST.get("semester_id", "").strip()
        academic_year = request.POST.get("academic_year", "").strip()
        if not semester_id or not academic_year:
            messages.error(request, "Semester and Academic Year are required for bulk cleanup.")
            return redirect("staff:timetables")

        qs = Timetable.objects.filter(
            semester_id=semester_id, academic_year=academic_year
        ).order_by("-created_at", "-version", "-id")
        ids_to_delete = list(qs.values_list("id", flat=True)[5:])
        if not ids_to_delete:
            messages.info(request, "5 or fewer versions exist; no older versions to delete.")
        else:
            try:
                with transaction.atomic():
                    deleted_count, _ = Timetable.objects.filter(id__in=ids_to_delete).delete()
                messages.success(request, f"Deleted {len(ids_to_delete)} older timetable version(s).")
            except ProtectedError:
                messages.error(request, "Cannot delete older versions because one or more are referenced by protected records.")
        return redirect(f"{reverse('staff:timetables')}?history_semester={semester_id}&history_year={academic_year}")


class CurriculumMatrixView(StaffRequiredMixin, View):
    """Unified Semester Curriculum & Bulk Division Teacher Assignment Matrix."""

    template_name = "staff/academic/subjects/curriculum_matrix.html"

    def get(self, request, *args, **kwargs):
        from staff.forms import AcademicYearChoiceField

        programs = Program.objects.select_related("department").all().order_by("name")
        prog_id = request.GET.get("program", "").strip()
        sem_id = request.GET.get("semester", "").strip()
        acad_year = request.GET.get("academic_year", "").strip() or "2026-2027"

        semesters = Semester.objects.select_related("program").all().order_by("program__name", "number")
        if prog_id:
            semesters = semesters.filter(program_id=prog_id)

        selected_sem = None
        if sem_id:
            selected_sem = semesters.filter(id=sem_id).first()
        elif semesters.exists():
            selected_sem = semesters.first()

        divisions = list(Division.objects.filter(semester=selected_sem).order_by("name")) if selected_sem else []
        subjects = list(selected_sem.subjects.all().order_by("code")) if selected_sem else []
        teachers = list(
            TeacherProfile.objects.filter(status=TeacherProfile.Status.ACTIVE)
            .select_related("user")
            .order_by("user__first_name", "user__username")
        )

        ts_map = {}
        if selected_sem and subjects:
            for ts in TeacherSubject.objects.filter(subject__in=subjects).select_related("teacher"):
                ts_map[(ts.subject_id, ts.division_id, ts.academic_year or "")] = ts.teacher_id

        matrix_rows = []
        for subj in subjects:
            cells = []
            for div in divisions:
                tid = (
                    ts_map.get((subj.id, div.id, acad_year))
                    or ts_map.get((subj.id, div.id, ""))
                    or ts_map.get((subj.id, None, ""))
                )
                cells.append({"division": div, "teacher_id": tid})
            matrix_rows.append({"subject": subj, "cells": cells})

        ay_choices = [c[0] for c in AcademicYearChoiceField().choices if c[0]]
        if acad_year not in ay_choices:
            ay_choices.insert(0, acad_year)

        return render(
            request,
            self.template_name,
            {
                "programs": programs,
                "semesters": semesters,
                "selected_sem": selected_sem,
                "divisions": divisions,
                "teachers": teachers,
                "matrix_rows": matrix_rows,
                "current_program": prog_id,
                "current_semester": str(selected_sem.id) if selected_sem else "",
                "current_academic_year": acad_year,
                "academic_years": ay_choices,
            },
        )

    def post(self, request, *args, **kwargs):
        from django.db import transaction

        sem_id = request.POST.get("semester_id", "").strip()
        prog_id = request.POST.get("program_id", "").strip()
        acad_year = request.POST.get("academic_year", "").strip() or None
        selected_sem = get_object_or_404(Semester, id=sem_id)
        divisions = list(Division.objects.filter(semester=selected_sem))
        subjects = list(selected_sem.subjects.all())

        updated = 0
        with transaction.atomic():
            for subj in subjects:
                for div in divisions:
                    t_id = request.POST.get(f"assign_{subj.id}_{div.id}", "").strip()
                    if t_id:
                        TeacherSubject.objects.update_or_create(
                            subject=subj,
                            division=div,
                            academic_year=acad_year,
                            defaults={"teacher_id": t_id},
                        )
                        updated += 1
        messages.success(request, f"Saved {updated} division teacher assignment(s) for {selected_sem}.")
        return redirect(
            f"{reverse('staff:curriculum_matrix')}?program={prog_id}&semester={sem_id}&academic_year={acad_year or ''}"
        )


class TimetableSlotCreateView(StaffRequiredMixin, View):
    """
    Adds a new manual slot to a timetable.
    """

    template_name = "staff/timetables/slot_form.html"

    def get(self, request, timetable_id, *args, **kwargs):
        timetable = get_object_or_404(Timetable, id=timetable_id)
        if timetable.status == Timetable.Status.ARCHIVED:
            messages.error(request, "Cannot add slots to an ARCHIVED timetable.")
            return redirect("staff:timetable_detail", id=timetable.id)

        form = TimetableSlotForm(timetable=timetable)
        return render(request, self.template_name, {"form": form, "timetable": timetable, "is_edit": False})

    def post(self, request, timetable_id, *args, **kwargs):
        timetable = get_object_or_404(Timetable, id=timetable_id)
        if timetable.status == Timetable.Status.ARCHIVED:
            messages.error(request, "Cannot add slots to an ARCHIVED timetable.")
            return redirect("staff:timetable_detail", id=timetable.id)

        form = TimetableSlotForm(data=request.POST, timetable=timetable)
        if form.is_valid():
            slot = form.save(commit=False)
            slot.timetable = timetable
            slot.save()

            # Run conflict detection to update clash records
            ConflictDetectionService(timetable).detect_conflicts()

            # Audit log
            TimetableHistoryService.log_event(
                timetable=timetable,
                action=TimetableChangeLog.Action.SLOT_CREATED,
                timetable_slot=slot,
                changed_by=request.user,
                reason="Slot manually created by staff",
                new_data=TimetableHistoryService.slot_to_dict(slot),
            )
            messages.success(request, f"Scheduled slot added: {slot.subject.code} on {slot.day} {slot.start_time.strftime('%H:%M')}.")
            return redirect("staff:timetable_detail", id=timetable.id)

        return render(request, self.template_name, {"form": form, "timetable": timetable, "is_edit": False})


class TimetableSlotEditView(StaffRequiredMixin, View):
    """
    Edits an existing slot in a timetable.
    """

    template_name = "staff/timetables/slot_form.html"

    def get(self, request, timetable_id, slot_id, *args, **kwargs):
        timetable = get_object_or_404(Timetable, id=timetable_id)
        slot = get_object_or_404(TimetableSlot, id=slot_id, timetable=timetable)

        if timetable.status == Timetable.Status.ARCHIVED:
            messages.error(request, "Cannot modify slots for an ARCHIVED timetable.")
            return redirect("staff:timetable_detail", id=timetable.id)

        form = TimetableSlotForm(instance=slot, timetable=timetable)
        return render(request, self.template_name, {"form": form, "timetable": timetable, "slot": slot, "is_edit": True})

    def post(self, request, timetable_id, slot_id, *args, **kwargs):
        timetable = get_object_or_404(Timetable, id=timetable_id)
        slot = get_object_or_404(TimetableSlot, id=slot_id, timetable=timetable)

        if timetable.status == Timetable.Status.ARCHIVED:
            messages.error(request, "Cannot modify slots for an ARCHIVED timetable.")
            return redirect("staff:timetable_detail", id=timetable.id)

        old_data = TimetableHistoryService.slot_to_dict(slot)
        form = TimetableSlotForm(data=request.POST, instance=slot, timetable=timetable)
        if form.is_valid():
            updated_slot = form.save()

            ConflictDetectionService(timetable).detect_conflicts()

            TimetableHistoryService.log_event(
                timetable=timetable,
                action=TimetableChangeLog.Action.SLOT_UPDATED,
                timetable_slot=updated_slot,
                changed_by=request.user,
                reason="Slot updated by staff",
                old_data=old_data,
                new_data=TimetableHistoryService.slot_to_dict(updated_slot),
            )
            messages.success(request, f"Slot updated: {updated_slot.subject.code} on {updated_slot.day}.")
            return redirect("staff:timetable_detail", id=timetable.id)

        return render(request, self.template_name, {"form": form, "timetable": timetable, "slot": slot, "is_edit": True})


class TimetableSlotDeleteView(StaffRequiredMixin, View):
    """
    Deletes an individual slot from a timetable.
    """

    def post(self, request, timetable_id, slot_id, *args, **kwargs):
        timetable = get_object_or_404(Timetable, id=timetable_id)
        slot = get_object_or_404(TimetableSlot, id=slot_id, timetable=timetable)

        if timetable.status == Timetable.Status.ARCHIVED:
            messages.error(request, "Cannot remove slots from an ARCHIVED timetable.")
            return redirect("staff:timetable_detail", id=timetable.id)

        old_data = TimetableHistoryService.slot_to_dict(slot)
        slot_desc = f"{slot.subject.code} ({slot.day} {slot.start_time.strftime('%H:%M')})"
        slot.delete()

        ConflictDetectionService(timetable).detect_conflicts()

        TimetableHistoryService.log_event(
            timetable=timetable,
            action=TimetableChangeLog.Action.SLOT_CANCELLED,
            changed_by=request.user,
            reason=f"Slot removed: {slot_desc}",
            old_data=old_data,
        )
        messages.success(request, f"Slot '{slot_desc}' removed successfully.")
        return redirect("staff:timetable_detail", id=timetable.id)


class TimetableGenerateView(StaffRequiredMixin, View):
    """
    Staff screen for launching the AI Timetable Generation service.
    Can be invoked with a pre-selected timetable/semester or standalone.
    """
    template_name = "staff/timetables/generate.html"

    def _get_division_map_json(self):
        div_map = {}
        for d in Division.objects.select_related("semester").order_by("name"):
            sid = str(d.semester_id)
            div_map.setdefault(sid, []).append({
                "id": str(d.id),
                "name": d.name,
                "academic_year": d.semester.academic_year,
            })
        return json.dumps(div_map)

    def get(self, request, *args, **kwargs):
        timetable_id = request.GET.get("timetable_id")
        initial_data = {}
        target_timetable = None

        if timetable_id:
            target_timetable = get_object_or_404(Timetable, id=timetable_id)
            initial_data = {
                "semester": target_timetable.semester,
                "academic_year": target_timetable.academic_year,
            }
            cfg_program = target_timetable.semester.program
        else:
            first_sem = Semester.objects.select_related("program").order_by("program__name", "number").first()
            cfg_program = first_sem.program if first_sem else None

        if cfg_program:
            from academics.models import ProgramScheduleConfig
            sched_cfg = ProgramScheduleConfig.objects.filter(program=cfg_program).first()
            if sched_cfg:
                if sched_cfg.daily_start_time:
                    initial_data["daily_start_time"] = sched_cfg.daily_start_time.strftime("%I:%M %p")
                if sched_cfg.daily_end_time:
                    initial_data["daily_end_time"] = sched_cfg.daily_end_time.strftime("%I:%M %p")
                if getattr(sched_cfg, "period_duration_minutes", None):
                    initial_data["slot_duration_minutes"] = sched_cfg.period_duration_minutes
                if sched_cfg.lunch_start:
                    initial_data["lunch_break_start"] = sched_cfg.lunch_start.strftime("%I:%M %p")
                if sched_cfg.lunch_end:
                    initial_data["lunch_break_end"] = sched_cfg.lunch_end.strftime("%I:%M %p")

        form = TimetableGenerateForm(initial=initial_data)
        return render(
            request,
            self.template_name,
            {
                "form": form,
                "target_timetable": target_timetable,
                "interpreted_constraints": [],
                "division_map_json": self._get_division_map_json(),
            },
        )

    def _build_parsing_context(self, semester):
        """Constructs ParsingContext with active teachers, subjects, and divisions for semester."""
        from academics.services.constraint_parser import ParsingContext
        subjects_qs = Subject.objects.filter(program=semester.program)
        subjects_data = [{"id": str(s.id), "name": s.name, "code": s.code} for s in subjects_qs]

        teachers_qs = TeacherProfile.objects.filter(
            status=TeacherProfile.Status.ACTIVE,
            user__is_active=True,
            teacher_subjects__subject__in=subjects_qs,
        ).select_related("user").distinct()
        teachers_data = [
            {
                "id": str(t.id),
                "name": t.user.get_full_name() or t.user.username,
                "employee_code": t.employee_code,
            }
            for t in teachers_qs
        ]

        divisions_qs = Division.objects.filter(semester=semester)
        divisions_data = [{"id": str(d.id), "name": d.name} for d in divisions_qs]

        return ParsingContext(
            teachers=teachers_data,
            subjects=subjects_data,
            divisions=divisions_data,
            allowed_days=["MONDAY", "TUESDAY", "WEDNESDAY", "THURSDAY", "FRIDAY", "SATURDAY"],
        )

    def _extract_conversational_schedule_config(self, nl_text: str, working_days=None):
        """Extracts validated structured schedule settings from English/Hindi/Hinglish prompts."""
        import re

        if not nl_text:
            return {}, []
        text = nl_text.lower()
        cfg = {}
        bullets = []

        day_aliases = {
            "monday": "MONDAY", "mon": "MONDAY", "somvar": "MONDAY",
            "tuesday": "TUESDAY", "tue": "TUESDAY", "mangalvar": "TUESDAY",
            "wednesday": "WEDNESDAY", "wed": "WEDNESDAY", "budhvar": "WEDNESDAY",
            "thursday": "THURSDAY", "thu": "THURSDAY", "guruvar": "THURSDAY",
            "friday": "FRIDAY", "fri": "FRIDAY", "shukravar": "FRIDAY",
            "saturday": "SATURDAY", "sat": "SATURDAY", "shanivar": "SATURDAY",
        }
        all_days = ["MONDAY", "TUESDAY", "WEDNESDAY", "THURSDAY", "FRIDAY", "SATURDAY"]

        # 1. Individual day limits + remaining/baaki din
        indiv_limits = {}
        for alias, canon in day_aliases.items():
            m_d = re.search(rf"\b{alias}\b\s*(?:ko\s*|to\s*)?(\d{{1,2}})\b", text)
            if m_d:
                indiv_limits[canon] = max(1, min(12, int(m_d.group(1))))
        m_rem = re.search(r"(?:remaining\s*days?|baaki\s*din)\s*(\d{1,2})", text)
        if indiv_limits and m_rem:
            rem_val = max(1, min(12, int(m_rem.group(1))))
            for d in all_days:
                if d not in indiv_limits:
                    indiv_limits[d] = rem_val
            cfg["daily_period_limits"] = indiv_limits
            bullets.append("[HARD] Daily period limits: " + ", ".join(f"{d[:3]}={indiv_limits[d]}" for d in all_days) + ".")
        elif indiv_limits:
            cfg["daily_period_limits_delta"] = indiv_limits
            bullets.append("[HARD] Updated daily limits: " + ", ".join(f"{k[:3]}={v}" for k, v in indiv_limits.items()) + ".")
        else:
            m_mf_sat = re.search(
                r"(\d{1,2})\s*(?:lectures?|periods?|classes?|din)?\s*(?:on\s*)?(?:mon(?:day)?\s*(?:to|-|–)\s*fri(?:day)?).*?(\d{1,2})\s*(?:on\s*)?(?:sat(?:urday)?)",
                text,
            )
            if m_mf_sat:
                mf_val = max(1, min(12, int(m_mf_sat.group(1))))
                sat_val = max(1, min(12, int(m_mf_sat.group(2))))
                cfg["daily_period_limits"] = {
                    "MONDAY": mf_val, "TUESDAY": mf_val, "WEDNESDAY": mf_val,
                    "THURSDAY": mf_val, "FRIDAY": mf_val, "SATURDAY": sat_val,
                }
                bullets.append(f"[HARD] Monday–Friday: {mf_val} periods/day, Saturday: {sat_val} periods.")
            else:
                m_all = re.search(r"(\d{1,2})\s*(?:lectures?|periods?|classes?)\s*(?:per\s*day|daily|roz|har\s*din)", text)
                if not m_all:
                    m_all = re.search(r"(?:daily|roz|har\s*din)\s*(\d{1,2})\s*(?:lectures?|periods?|classes?)", text)
                if m_all:
                    val = max(1, min(12, int(m_all.group(1))))
                    cfg["daily_period_limits"] = {d: val for d in all_days}
                    bullets.append(f"[HARD] Daily capacity: {val} periods/day.")

        # 2. Exact practical days
        m_prac = re.search(r"(?:practicals?|labs?).{0,25}?(\d)\s*(?:different\s*)?(?:days?|din)", text)
        if not m_prac:
            m_prac = re.search(r"(\d)\s*(?:different\s*)?(?:days?|din).{0,20}?(?:practicals?|labs?)", text)
        if m_prac:
            p_days = max(0, min(6, int(m_prac.group(1))))
            cfg["exact_practical_days"] = p_days
            bullets.append(f"[HARD] Practical sessions: exactly {p_days} distinct day(s).")

        # 3. Excluded practical days (English + Hinglish + inclusive "practicals only <d1> to/se <d2>")
        excl_prac = []
        for alias, canon in day_aliases.items():
            if re.search(
                rf"(?:(?:no|avoid)\s*practicals?\s*(?:on\s*)?\b{alias}\b|\b{alias}\b\s*(?:no\s*practicals?|ko\s*practicals?\s*(?:mat\s*rakhna|mat\s*rakho|nahi\s*chahiye)))",
                text,
            ):
                if canon not in excl_prac:
                    excl_prac.append(canon)

        alias_pat = "|".join(day_aliases.keys())
        m_range = re.search(
            rf"practicals?\s*(?:sessions?\s*)?(?:only|sirf)\s*(?:from\s*)?\b({alias_pat})\b\s*(?:to|through|se|-|–)\s*\b({alias_pat})\b(?:\s*tak)?",
            text,
        )
        if m_range:
            d1 = day_aliases[m_range.group(1)]
            d2 = day_aliases[m_range.group(2)]
            if d1 in all_days and d2 in all_days:
                i1, i2 = all_days.index(d1), all_days.index(d2)
                if i1 <= i2:
                    allowed_range = set(all_days[i1 : i2 + 1])
                    active_days = [d.upper() for d in (working_days or all_days)]
                    for d in active_days:
                        if d not in allowed_range and d not in excl_prac:
                            excl_prac.append(d)

        if excl_prac:
            cfg["excluded_practical_days"] = excl_prac
            bullets.append(f"[HARD] No practicals on: {', '.join(excl_prac)}.")

        # 3b. Preferred practical days (soft preference)
        pref_prac = []
        m_pref_range = re.search(
            rf"(?:prefer(?:ably)?\s*practicals?(?:\s*sessions?)?|practicals?(?:\s*sessions?)?\s*(?:preferably)?)\s*(?:from\s*)?\b({alias_pat})\b\s*(?:to|through|se|-|–)\s*\b({alias_pat})\b(?:\s*prefer\s*karo)?",
            text,
        )
        if m_pref_range:
            d1 = day_aliases[m_pref_range.group(1)]
            d2 = day_aliases[m_pref_range.group(2)]
            if d1 in all_days and d2 in all_days and all_days.index(d1) <= all_days.index(d2):
                pref_prac = all_days[all_days.index(d1) : all_days.index(d2) + 1]
        elif re.search(r"(?:prefer(?:ably)?\s*practicals?|practicals?\s*preferably)", text):
            for alias, canon in day_aliases.items():
                if re.search(rf"\b{alias}\b", text) and canon not in pref_prac:
                    pref_prac.append(canon)
        if pref_prac:
            cfg["preferred_practical_days"] = pref_prac
            bullets.append(f"[PREF] Prefer practicals on: {', '.join(pref_prac)}.")

        # 4. Same-subject repetition allowed
        if any(kw in text for kw in ("twice on the same day", "repeat", "same day", "ek hi din me")):
            cfg["allow_same_subject_repetition"] = True
            bullets.append("[PREF] Same-subject repetition on the same day: allowed.")

        # 5. Session-wide practical time window (e.g. "All practicals are at 1st periods in morning 9am to 10:30am then 4 lectures.")
        m_prac_win = re.search(
            r"(?:all\s*)?practicals?.*?\b(\d{1,2})(?::(\d{2}))?\s*(am|pm)?\s*(?:to|-|–)\s*(\d{1,2})(?::(\d{2}))?\s*(am|pm)?",
            text,
        )
        if m_prac_win:
            def _to_24h(h_s, m_s, ap):
                h = int(h_s)
                m = int(m_s or 0)
                if ap == "pm" and h < 12:
                    h += 12
                elif ap == "am" and h == 12:
                    h = 0
                return f"{h:02d}:{m:02d}:00"
            s_24 = _to_24h(m_prac_win.group(1), m_prac_win.group(2), m_prac_win.group(3))
            e_24 = _to_24h(m_prac_win.group(4), m_prac_win.group(5), m_prac_win.group(6))
            cfg["practical_time_window"] = {"start_time": s_24, "end_time": e_24}
            m_then = re.search(r"then\s+(\d+)\s+lectures?", text)
            if m_then:
                lec_cnt = max(1, min(12, int(m_then.group(1))))
                cfg["practical_first_lectures_after"] = lec_cnt
                bullets.append(
                    f"[HARD] Practicals at {s_24[:5]}–{e_24[:5]} (first period), followed by {lec_cnt} lecture(s) on practical days."
                )
            else:
                bullets.append(f"[PREF] Practical sessions preferred at {s_24[:5]}–{e_24[:5]}.")

        return cfg, bullets

    def _parse_nl_requirements(self, text, semester, parsing_context):
        """
        Parses multi-clause or multi-line natural language text into validated StructuredConstraints.
        Returns (interpreted_list, validation_errors_list).
        """
        import re
        from academics.services.constraint_parser import ConstraintParserService
        from academics.services.constraint_validator import ConstraintValidatorService

        if not text or not text.strip():
            return [], []

        parser = ConstraintParserService()
        validator = ConstraintValidatorService()

        # Split on newlines or semicolons or full stops followed by space/newline
        raw_clauses = [c.strip() for c in re.split(r"[;\n]+|\.\s+", text) if c.strip() and len(c.strip()) > 3]
        interpreted = []
        parse_errors = []

        for clause in raw_clauses:
            parse_res = parser.parse(clause, context=parsing_context)
            if parse_res.success and parse_res.constraints:
                for parsed_c in parse_res.constraints:
                    val_res = validator.validate(parsed_c.to_dict(), semester=semester)
                    if val_res.valid and val_res.constraint:
                        c_dict = val_res.constraint
                        c_dict["raw_instruction"] = clause
                        interpreted.append(c_dict)
                    else:
                        for err in val_res.errors:
                            parse_errors.append(f"'{clause}': {err.message}")
            else:
                for err in parse_res.errors:
                    if parse_res.retryable_error:
                        parse_errors.append(err)
                    else:
                        parse_errors.append(f"'{clause}': {err}")

        return interpreted, parse_errors

    def post(self, request, *args, **kwargs):
        action = request.POST.get("action", "generate")
        if action == "reset_draft":
            request.session.pop("timetable_ai_draft", None)
            messages.info(request, "Conversational requirements reset.")
            return render(request, self.template_name, {"form": TimetableGenerateForm()})

        form = TimetableGenerateForm(data=request.POST)

        if form.is_valid():
            semester = form.cleaned_data["semester"]
            academic_year = form.cleaned_data["academic_year"]
            division = form.cleaned_data.get("division")
            working_days = form.cleaned_data.get("working_days", ["MONDAY", "TUESDAY", "WEDNESDAY", "THURSDAY", "FRIDAY", "SATURDAY"])
            start_time = form.cleaned_data.get("daily_start_time", "09:00").strip()
            end_time = form.cleaned_data.get("daily_end_time", "17:00").strip()
            slot_duration = form.cleaned_data.get("slot_duration_minutes", 60)
            lunch_start = form.cleaned_data.get("lunch_break_start", "").strip()
            lunch_end = form.cleaned_data.get("lunch_break_end", "").strip()

            prefer_practicals = form.cleaned_data.get("prefer_practicals_period", "ANY")
            custom_prac_start = form.cleaned_data.get("practical_custom_start")
            custom_prac_end = form.cleaned_data.get("practical_custom_end")
            custom_practical_window = None
            if prefer_practicals == "CUSTOM" and custom_prac_start and custom_prac_end:
                custom_practical_window = {
                    "start_time": custom_prac_start.strftime("%H:%M"),
                    "end_time": custom_prac_end.strftime("%H:%M"),
                }
            avoid_consecutive = form.cleaned_data.get("avoid_teacher_consecutive", True)
            avoid_gaps = form.cleaned_data.get("avoid_division_gaps", True)
            subject_dist = form.cleaned_data.get("subject_distribution", True)
            nl_text = form.cleaned_data.get("natural_language_requirements", "").strip()

            # Ensure start/end time have seconds
            if len(start_time) == 5:
                start_time = f"{start_time}:00"
            if len(end_time) == 5:
                end_time = f"{end_time}:00"

            parsing_context = self._build_parsing_context(semester)
            ai_cfg, ai_summary_bullets = self._extract_conversational_schedule_config(nl_text, working_days=working_days)
            nl_for_parser = "" if ai_cfg.get("practical_time_window") else nl_text
            interpreted_constraints, parse_errors = self._parse_nl_requirements(nl_for_parser, semester, parsing_context)
            if ai_cfg.get("practical_time_window"):
                pw = ai_cfg["practical_time_window"]
                interpreted_constraints.append({
                    "constraint_type": "SESSION_TIME_PREFERENCE",
                    "session_type": "PRACTICAL",
                    "time_range": "MORNING" if pw["start_time"] < "12:00:00" else "AFTERNOON",
                    "start_time": pw["start_time"],
                    "end_time": pw["end_time"],
                    "mode": "PREFER",
                    "raw_instruction": nl_text,
                })
            if ai_cfg.get("clarification_needed"):
                parse_errors.append(ai_cfg["clarification_needed"])

            # Session-based multi-turn draft (Phase C7.3)
            from django.utils import timezone
            ctx_key = (str(semester.id), academic_year, str(division.id) if division else "")
            draft = request.session.get("timetable_ai_draft")
            if not isinstance(draft, dict) or (
                draft.get("semester_id"),
                draft.get("academic_year"),
                draft.get("division_id"),
            ) != ctx_key:
                draft = {
                    "semester_id": ctx_key[0],
                    "academic_year": ctx_key[1],
                    "division_id": ctx_key[2],
                    "prompt_history": [],
                    "structured_cfg": {},
                    "summary_bullets": [],
                    "confirmed": False,
                }
            if nl_text and nl_text != draft.get("previewed_nl_text"):
                draft["prompt_history"] = (draft.get("prompt_history") or []) + [nl_text]
                merged_cfg = dict(draft.get("structured_cfg") or {})
                if "daily_period_limits" in ai_cfg:
                    merged_cfg["daily_period_limits"] = ai_cfg["daily_period_limits"]
                if "daily_period_limits_delta" in ai_cfg:
                    base_limits = dict(merged_cfg.get("daily_period_limits") or {})
                    base_limits.update(ai_cfg["daily_period_limits_delta"])
                    merged_cfg["daily_period_limits"] = base_limits
                if "exact_practical_days" in ai_cfg:
                    merged_cfg["exact_practical_days"] = ai_cfg["exact_practical_days"]
                if "excluded_practical_days" in ai_cfg:
                    existing_excl = list(merged_cfg.get("excluded_practical_days") or [])
                    for d in ai_cfg["excluded_practical_days"]:
                        if d not in existing_excl:
                            existing_excl.append(d)
                    merged_cfg["excluded_practical_days"] = existing_excl
                if "preferred_practical_days" in ai_cfg:
                    merged_cfg["preferred_practical_days"] = ai_cfg["preferred_practical_days"]
                if "practical_time_window" in ai_cfg:
                    merged_cfg["practical_time_window"] = ai_cfg["practical_time_window"]
                if "practical_first_lectures_after" in ai_cfg:
                    merged_cfg["practical_first_lectures_after"] = ai_cfg["practical_first_lectures_after"]
                if ai_cfg.get("allow_same_subject_repetition"):
                    merged_cfg["allow_same_subject_repetition"] = True
                draft["structured_cfg"] = merged_cfg
                draft["summary_bullets"] = ai_summary_bullets or draft.get("summary_bullets") or []
                draft["confirmed"] = False
            ai_cfg = dict(draft.get("structured_cfg") or {})
            ai_summary_bullets = list(draft.get("summary_bullets") or [])

            # Contradiction check: exact_practical_days vs excluded_practical_days
            if "exact_practical_days" in ai_cfg:
                excl_set = {d.upper() for d in (ai_cfg.get("excluded_practical_days") or [])}
                avail_prac_days = [d for d in working_days if d.upper() not in excl_set]
                if ai_cfg["exact_practical_days"] > len(avail_prac_days):
                    parse_errors.append(
                        f"Contradiction: Requested {ai_cfg['exact_practical_days']} practical days, "
                        f"but only {len(avail_prac_days)} working day(s) remain after exclusions."
                    )

            draft["parse_errors"] = list(parse_errors)
            draft["pending_clarification"] = bool(parse_errors)
            draft["draft_updated_at"] = timezone.now().isoformat()

            if action == "parse_preview" and not parse_errors:
                draft["previewed"] = True
                draft["previewed_nl_text"] = nl_text
                draft["confirmed"] = False
            elif nl_text and nl_text != draft.get("previewed_nl_text"):
                # Only genuinely new/changed NL input invalidates prior preview/confirmation
                draft["previewed"] = False
                draft["confirmed"] = False

            needs_confirmation = bool(nl_text or draft.get("prompt_history"))
            if action == "generate" and needs_confirmation and not draft.get("previewed"):
                parse_errors.append("Please click 'Parse & Review Understood Constraints' to review and confirm your requirements before generating.")

            if action == "generate" and not parse_errors:
                draft["confirmed"] = True
            request.session["timetable_ai_draft"] = draft

            # Build structured constraints from form toggles
            all_constraints = list(interpreted_constraints)

            # 1. Lunch Break Constraint (skip if ProgramScheduleConfig already enforces the same lunch interval)
            prog_cfg = getattr(semester.program, "schedule_config", None)
            cfg_lunch_s = prog_cfg.lunch_start.strftime("%H:%M:%S") if (prog_cfg and prog_cfg.lunch_start) else None
            cfg_lunch_e = prog_cfg.lunch_end.strftime("%H:%M:%S") if (prog_cfg and prog_cfg.lunch_end) else None
            if lunch_start and lunch_end:
                l_s = f"{lunch_start}:00" if len(lunch_start) == 5 else lunch_start
                l_e = f"{lunch_end}:00" if len(lunch_end) == 5 else lunch_end
                if not (cfg_lunch_s == l_s and cfg_lunch_e == l_e):
                    div_ids = [division.id] if division else [d.id for d in Division.objects.filter(semester=semester)]
                    for d_id in div_ids:
                        for d_day in working_days:
                            all_constraints.append({
                                "constraint_type": "DIVISION_TIME_RESTRICTION",
                                "division_id": str(d_id),
                                "day": d_day,
                                "start_time": l_s,
                                "end_time": l_e,
                                "mode": "AVOID",
                                "raw_instruction": f"Scheduled lunch break from {lunch_start} to {lunch_end}",
                            })

            # 2. Practical Period Preference (detect conflict with NL preferences)
            if prefer_practicals in ("AFTERNOON", "MORNING"):
                nl_prac_ranges = set()
                for c in interpreted_constraints:
                    if str(c.get("constraint_type", "")).upper() == "SESSION_TIME_PREFERENCE":
                        tr = str(c.get("time_range", "")).upper()
                        raw_i = str(c.get("raw_instruction", "")).upper()
                        if tr in ("AFTERNOON", "MORNING"):
                            nl_prac_ranges.add(tr)
                        elif "AFTERNOON" in raw_i:
                            nl_prac_ranges.add("AFTERNOON")
                        elif "MORNING" in raw_i:
                            nl_prac_ranges.add("MORNING")
                if nl_prac_ranges and prefer_practicals not in nl_prac_ranges:
                    parse_errors.append(
                        f"Preference conflict: Dropdown prefers {prefer_practicals.title()} practicals, "
                        f"but natural language specifies {', '.join(r.title() for r in sorted(nl_prac_ranges))}. Please resolve the conflict."
                    )
                elif prefer_practicals not in nl_prac_ranges:
                    all_constraints.append({
                        "constraint_type": "SESSION_TIME_PREFERENCE",
                        "session_type": "PRACTICAL",
                        "time_range": prefer_practicals,
                        "mode": "PREFER",
                        "raw_instruction": f"Prefer practical sessions in the {prefer_practicals.lower()}",
                    })

            # Handle PREVIEW action (Staff reviewing understood constraints without generating yet)
            if action == "parse_preview" or parse_errors:
                return render(
                    request,
                    self.template_name,
                    {
                        "form": form,
                        "preview_mode": action == "parse_preview" and not parse_errors,
                        "generation_failed": action == "generate" and bool(parse_errors),
                        "errors": parse_errors if action == "generate" else [],
                        "interpreted_constraints": all_constraints,
                        "ai_summary_bullets": ai_summary_bullets,
                        "parse_errors": parse_errors,
                        "division_map_json": self._get_division_map_json(),
                    },
                )

            # ACTION == "generate"
            from academics.services.timetable_solver import OptimizationConfig
            opt_config = OptimizationConfig(
                enabled=True,
                teacher_consecutive_weight=20 if avoid_consecutive else 0,
                division_gap_weight=25 if avoid_gaps else 0,
                subject_distribution_weight=0 if ai_cfg.get("allow_same_subject_repetition") else (15 if subject_dist else 0),
            )

            periods_per_day = form.cleaned_data.get("periods_per_day") or 5
            daily_period_limits = ai_cfg.get("daily_period_limits") or {
                "MONDAY": form.cleaned_data.get("monday_periods") or periods_per_day,
                "TUESDAY": form.cleaned_data.get("tuesday_periods") or periods_per_day,
                "WEDNESDAY": form.cleaned_data.get("wednesday_periods") or periods_per_day,
                "THURSDAY": form.cleaned_data.get("thursday_periods") or periods_per_day,
                "FRIDAY": form.cleaned_data.get("friday_periods") or periods_per_day,
                "SATURDAY": form.cleaned_data.get("saturday_periods") or min(periods_per_day, 5),
            }
            exact_prac_days = (
                ai_cfg["exact_practical_days"]
                if "exact_practical_days" in ai_cfg
                else (form.cleaned_data.get("practical_days_per_week") if "practical_days_per_week" in request.POST else None)
            )
            max_prac_per_day = ai_cfg.get("max_practicals_per_day")
            for c in all_constraints:
                if str(c.get("constraint_type", "")).upper() == "MAX_PRACTICALS_PER_DAY":
                    max_prac_per_day = c.get("max_count", 1)

            solver_config = SolverConfig(
                days=list(working_days),
                daily_start_time=start_time,
                daily_end_time=end_time,
                slot_duration_minutes=slot_duration,
                optimization=opt_config,
                max_periods_per_day=periods_per_day,
                daily_period_limits=daily_period_limits,
                exact_practical_days=exact_prac_days,
                excluded_practical_days=ai_cfg.get("excluded_practical_days"),
                preferred_practical_days=ai_cfg.get("preferred_practical_days"),
                practical_time_window=custom_practical_window or ai_cfg.get("practical_time_window"),
                practical_first_lectures_after=ai_cfg.get("practical_first_lectures_after"),
                max_practicals_per_day=max_prac_per_day,
            )

            try:
                service = TimetableGenerationService(
                    semester_id=semester.id,
                    academic_year=academic_year,
                    created_by=request.user,
                    config=solver_config,
                    constraints=all_constraints,
                    division_id=division.id if division else None,
                )
                result = service.generate()
            except Exception as exc:
                import logging
                logging.getLogger(__name__).exception("Timetable generation failed unexpectedly")
                messages.error(request, f"Timetable generation error: {exc}")
                return render(
                    request,
                    self.template_name,
                    {
                        "form": form,
                        "generation_failed": True,
                        "errors": [str(exc)],
                        "conflicts": [],
                        "interpreted_constraints": all_constraints,
                        "division_map_json": self._get_division_map_json(),
                    },
                )

            status_res = result.get("status")
            if status_res in (TimetableSolver.STATUS_OPTIMAL, TimetableSolver.STATUS_FEASIBLE):
                new_tt_id = result.get("timetable_id")
                generated_tt = Timetable.objects.select_related(
                    "semester", "semester__program"
                ).get(id=new_tt_id)
                generated_slots = list(
                    TimetableSlot.objects.filter(timetable=generated_tt)
                    .select_related(
                        "division", "subject", "teacher", "teacher__user", "classroom", "laboratory"
                    )
                    .order_by("start_time", "division__name")
                )
                preview_days = ["MONDAY", "TUESDAY", "WEDNESDAY", "THURSDAY", "FRIDAY", "SATURDAY"]
                slots_by_day = {d: [] for d in preview_days}
                for slot in generated_slots:
                    if slot.day in slots_by_day:
                        slots_by_day[slot.day].append(slot)
                from academics.services.timetable_completeness import validate_timetable_completeness
                completeness = validate_timetable_completeness(generated_tt)
                messages.success(
                    request,
                    f"Timetable {generated_tt.id} generated successfully ({status_res})! Created {result.get('total_slots', len(generated_slots))} slots."
                )
                return render(
                    request,
                    self.template_name,
                    {
                        "form": form,
                        "generated_timetable": generated_tt,
                        "quality_score": result.get("quality_score"),
                        "quality_breakdown": result.get("quality_breakdown"),
                        "generated_slots": generated_slots,
                        "slots_by_day": slots_by_day,
                        "preview_days": preview_days,
                        "division_map_json": self._get_division_map_json(),
                        "total_slots": result.get("total_slots", len(generated_slots)),
                        "solver_status": status_res,
                        "quality_score": result.get("quality_score"),
                        "conflicts": result.get("conflicts", []),
                        "completeness": completeness,
                        "interpreted_constraints": all_constraints,
                        "division_map_json": self._get_division_map_json(),
                    },
                )
            else:
                errors = result.get("errors", ["Infeasible timetable."])
                conflicts = result.get("conflicts", [])
                diagnostics = result.get("diagnostics", [])
                return render(
                    request,
                    self.template_name,
                    {
                        "form": form,
                        "generation_failed": True,
                        "solver_status": status_res,
                        "errors": errors,
                        "conflicts": conflicts,
                        "diagnostics": diagnostics,
                        "interpreted_constraints": all_constraints,
                        "ai_summary_bullets": ai_summary_bullets,
                        "parse_errors": parse_errors,
                        "division_map_json": self._get_division_map_json(),
                    },
                )

        return render(request, self.template_name, {"form": form})


class TimetableConflictListView(StaffRequiredMixin, View):
    """
    Shows detected conflicts across all timetables or for a specific timetable.
    Allows staff to trigger on-demand conflict detection or mark conflicts as resolved/ignored.
    """

    template_name = "staff/timetables/conflicts.html"

    def get(self, request, *args, **kwargs):
        timetable_id = request.GET.get("timetable")
        status_filter = request.GET.get("status", TimetableConflict.Status.DETECTED)
        conflict_type = request.GET.get("type", "")

        conflicts_qs = TimetableConflict.objects.select_related(
            "timetable",
            "timetable__semester",
            "timetable__semester__program",
            "slot",
            "slot__subject",
            "slot__teacher",
            "slot__teacher__user",
            "slot__classroom",
            "slot__laboratory",
            "slot__division",
            "conflicting_slot",
            "conflicting_slot__subject",
            "conflicting_slot__teacher",
            "conflicting_slot__teacher__user",
            "conflicting_slot__classroom",
            "conflicting_slot__laboratory",
            "conflicting_slot__division",
            "resolved_by",
        ).all().order_by("-severity", "-created_at")

        target_timetable = None
        if timetable_id:
            target_timetable = get_object_or_404(Timetable, id=timetable_id)
            conflicts_qs = conflicts_qs.filter(timetable=target_timetable)

        if status_filter:
            conflicts_qs = conflicts_qs.filter(status=status_filter)

        if conflict_type:
            conflicts_qs = conflicts_qs.filter(conflict_type=conflict_type)

        timetables = Timetable.objects.select_related("semester", "semester__program").filter(
            status__in=[Timetable.Status.DRAFT, Timetable.Status.GENERATED, Timetable.Status.REVIEW, Timetable.Status.PUBLISHED]
        ).order_by("-updated_at")

        paginator = Paginator(conflicts_qs, 15)
        page_number = request.GET.get("page", 1)
        page_obj = paginator.get_page(page_number)

        context = {
            "page_obj": page_obj,
            "paginator": paginator,
            "target_timetable": target_timetable,
            "timetables": timetables,
            "current_timetable": timetable_id,
            "current_status": status_filter,
            "current_type": conflict_type,
            "conflict_types": TimetableConflict.ConflictType.choices,
            "status_choices": TimetableConflict.Status.choices,
            "total_conflicts": conflicts_qs.count(),
        }
        from django.utils.http import url_has_allowed_host_and_scheme
        next_url = request.GET.get("next", "").strip()
        if next_url and url_has_allowed_host_and_scheme(next_url, allowed_hosts={request.get_host()}):
            context["back_url"] = next_url
        else:
            context["back_url"] = reverse("staff:timetables")
        context["departments"] = Department.objects.all().order_by("name")
        context["programs"] = Program.objects.select_related("department").all().order_by("name")
        sem_subjects_map = {}
        for sem_obj in Semester.objects.prefetch_related("subjects").all():
            sem_subjects_map[str(sem_obj.id)] = [
                {
                    "id": str(subj.id),
                    "code": subj.code,
                    "name": subj.name,
                    "subject_type": subj.type,
                    "weekly_lectures": subj.weekly_lectures,
                    "weekly_practicals": subj.weekly_practicals,
                    "duration_minutes": subj.duration_minutes,
                    "practical_duration_minutes": subj.practical_duration_minutes or 120,
                }
                for subj in sem_obj.subjects.all().order_by("code")
            ]
        prog_subjects_map = {}
        for subj in Subject.objects.all().order_by("code"):
            prog_subjects_map.setdefault(str(subj.program_id), []).append({
                "id": str(subj.id),
                "code": subj.code,
                "name": subj.name,
            })
        teachers_list = [
            {"id": str(t.id), "name": t.user.get_full_name() or t.user.username, "code": t.employee_code}
            for t in TeacherProfile.objects.select_related("user").filter(status=TeacherProfile.Status.ACTIVE).order_by("user__first_name", "user__last_name")
        ]
        ts_map = {}
        sem_ts_map = {}
        for ts in TeacherSubject.objects.filter(division__isnull=False).select_related("division", "subject", "teacher"):
            key = f"{ts.division_id}|{ts.academic_year or ''}"
            ts_map.setdefault(key, {})[str(ts.subject_id)] = str(ts.teacher_id)
            if ts.division.semester_id:
                sem_ts_map.setdefault(str(ts.division.semester_id), {})[str(ts.subject_id)] = str(ts.teacher_id)

        context["spreadsheet_data"] = {
            "departments": [
                {"id": str(d.id), "name": d.name, "code": d.code}
                for d in Department.objects.all().order_by("name")
            ],
            "programs": [
                {
                    "id": str(p.id),
                    "name": p.name,
                    "code": p.code,
                    "department_id": str(p.department_id),
                    "duration_years": p.duration_years,
                }
                for p in Program.objects.select_related("department").all().order_by("name")
            ],
            "semesters": [
                {
                    "id": str(s.id),
                    "number": s.number,
                    "program_id": str(s.program_id),
                    "academic_year": s.academic_year,
                }
                for s in Semester.objects.select_related("program").all().order_by("program__name", "number")
            ],
            "divisions": [
                {
                    "id": str(div.id),
                    "name": div.name,
                    "semester_id": str(div.semester_id),
                    "capacity": div.capacity,
                }
                for div in Division.objects.select_related("semester", "semester__program").all().order_by(
                    "semester__program__name", "semester__number", "name"
                )
            ],
            "semester_subjects": sem_subjects_map,
            "program_subjects": prog_subjects_map,
            "teachers": teachers_list,
            "teacher_subjects": ts_map,
            "semester_teacher_subjects": sem_ts_map,
        }
        return render(request, self.template_name, context)


class TimetableCreateDraftView(StaffRequiredMixin, View):
    """Create a new editable DRAFT timetable by cloning a PUBLISHED timetable's slots."""

    def post(self, request, id, *args, **kwargs):
        from django.db import transaction
        from django.db.models import Max

        pub_tt = get_object_or_404(Timetable, id=id, status=Timetable.Status.PUBLISHED)
        with transaction.atomic():
            max_ver = (
                Timetable.objects.filter(
                    semester=pub_tt.semester, academic_year=pub_tt.academic_year
                ).aggregate(Max("version"))["version__max"]
                or 0
            )
            new_draft = Timetable.objects.create(
                semester=pub_tt.semester,
                academic_year=pub_tt.academic_year,
                version=max_ver + 1,
                status=Timetable.Status.DRAFT,
                created_by=request.user,
            )
            slots_to_copy = [
                TimetableSlot(
                    timetable=new_draft,
                    division=s.division,
                    subject=s.subject,
                    teacher=s.teacher,
                    classroom=s.classroom,
                    laboratory=s.laboratory,
                    day=s.day,
                    start_time=s.start_time,
                    end_time=s.end_time,
                    session_type=s.session_type,
                )
                for s in pub_tt.slots.all()
            ]
            if slots_to_copy:
                TimetableSlot.objects.bulk_create(slots_to_copy)
        messages.success(request, f"Created Draft v{new_draft.version} from Published v{pub_tt.version}.")
        return redirect("staff:timetable_detail", id=new_draft.id)


class TimetableWithdrawView(StaffRequiredMixin, View):
    """Withdraw an active PUBLISHED timetable by archiving it without deleting slots/history."""

    def post(self, request, id, *args, **kwargs):
        from django.db import transaction

        pub_tt = get_object_or_404(Timetable, id=id, status=Timetable.Status.PUBLISHED)
        with transaction.atomic():
            pub_tt.status = Timetable.Status.ARCHIVED
            pub_tt.save(update_fields=["status", "updated_at"])
        messages.success(request, f"Withdrew publication for v{pub_tt.version} (archived).")
        return redirect("staff:timetables")


class TimetableBulkDeleteOlderView(StaffRequiredMixin, View):
    """Permanently delete all timetable versions older than the latest 5 for a Semester + Academic Year."""

    def post(self, request, *args, **kwargs):
        from django.db import transaction
        from django.db.models import ProtectedError

        semester_id = request.POST.get("semester_id", "").strip()
        academic_year = request.POST.get("academic_year", "").strip()
        if not semester_id or not academic_year:
            messages.error(request, "Semester and Academic Year are required for bulk cleanup.")
            return redirect("staff:timetables")

        qs = Timetable.objects.filter(
            semester_id=semester_id, academic_year=academic_year
        ).order_by("-created_at", "-version", "-id")
        ids_to_delete = list(qs.values_list("id", flat=True)[5:])
        if not ids_to_delete:
            messages.info(request, "5 or fewer versions exist; no older versions to delete.")
        else:
            try:
                with transaction.atomic():
                    deleted_count, _ = Timetable.objects.filter(id__in=ids_to_delete).delete()
                messages.success(request, f"Deleted {len(ids_to_delete)} older timetable version(s).")
            except ProtectedError:
                messages.error(request, "Cannot delete older versions because one or more are referenced by protected records.")
        return redirect(f"{reverse('staff:timetables')}?history_semester={semester_id}&history_year={academic_year}")


class CurriculumMatrixView(StaffRequiredMixin, View):
    """Unified Semester Curriculum & Bulk Division Teacher Assignment Matrix."""

    template_name = "staff/academic/subjects/curriculum_matrix.html"

    def get(self, request, *args, **kwargs):
        from staff.forms import AcademicYearChoiceField

        programs = Program.objects.select_related("department").all().order_by("name")
        prog_id = request.GET.get("program", "").strip()
        sem_id = request.GET.get("semester", "").strip()
        acad_year = request.GET.get("academic_year", "").strip() or "2026-2027"

        semesters = Semester.objects.select_related("program").all().order_by("program__name", "number")
        if prog_id:
            semesters = semesters.filter(program_id=prog_id)

        selected_sem = None
        if sem_id:
            selected_sem = semesters.filter(id=sem_id).first()
        elif semesters.exists():
            selected_sem = semesters.first()

        divisions = list(Division.objects.filter(semester=selected_sem).order_by("name")) if selected_sem else []
        subjects = list(selected_sem.subjects.all().order_by("code")) if selected_sem else []
        teachers = list(
            TeacherProfile.objects.filter(status=TeacherProfile.Status.ACTIVE)
            .select_related("user")
            .order_by("user__first_name", "user__username")
        )

        ts_map = {}
        if selected_sem and subjects:
            for ts in TeacherSubject.objects.filter(subject__in=subjects).select_related("teacher"):
                ts_map[(ts.subject_id, ts.division_id, ts.academic_year or "")] = ts.teacher_id

        matrix_rows = []
        for subj in subjects:
            cells = []
            for div in divisions:
                tid = (
                    ts_map.get((subj.id, div.id, acad_year))
                    or ts_map.get((subj.id, div.id, ""))
                    or ts_map.get((subj.id, None, ""))
                )
                cells.append({"division": div, "teacher_id": tid})
            matrix_rows.append({"subject": subj, "cells": cells})

        ay_choices = [c[0] for c in AcademicYearChoiceField().choices if c[0]]
        if acad_year not in ay_choices:
            ay_choices.insert(0, acad_year)

        return render(
            request,
            self.template_name,
            {
                "programs": programs,
                "semesters": semesters,
                "selected_sem": selected_sem,
                "divisions": divisions,
                "teachers": teachers,
                "matrix_rows": matrix_rows,
                "current_program": prog_id,
                "current_semester": str(selected_sem.id) if selected_sem else "",
                "current_academic_year": acad_year,
                "academic_years": ay_choices,
            },
        )

    def post(self, request, *args, **kwargs):
        from django.db import transaction

        sem_id = request.POST.get("semester_id", "").strip()
        prog_id = request.POST.get("program_id", "").strip()
        acad_year = request.POST.get("academic_year", "").strip() or None
        selected_sem = get_object_or_404(Semester, id=sem_id)
        divisions = list(Division.objects.filter(semester=selected_sem))
        subjects = list(selected_sem.subjects.all())

        updated = 0
        with transaction.atomic():
            for subj in subjects:
                for div in divisions:
                    t_id = request.POST.get(f"assign_{subj.id}_{div.id}", "").strip()
                    if t_id:
                        TeacherSubject.objects.update_or_create(
                            subject=subj,
                            division=div,
                            academic_year=acad_year,
                            defaults={"teacher_id": t_id},
                        )
                        updated += 1
        messages.success(request, f"Saved {updated} division teacher assignment(s) for {selected_sem}.")
        return redirect(
            f"{reverse('staff:curriculum_matrix')}?program={prog_id}&semester={sem_id}&academic_year={acad_year or ''}"
        )


class TimetableDeleteView(StaffRequiredMixin, View):
    """Permanently delete a regular timetable version and its slots (POST-only)."""

    def post(self, request, id, *args, **kwargs):
        from django.db import transaction
        from django.db.models import ProtectedError

        tt = get_object_or_404(Timetable, id=id)
        label = f"{tt.semester} ({tt.academic_year}) v{tt.version} [{tt.status}]"
        try:
            with transaction.atomic():
                tt.delete()
            messages.success(request, f"Deleted timetable {label}.")
        except ProtectedError:
            messages.error(request, f"Cannot delete {label} because it is referenced by protected records.")
        return redirect("staff:timetables")


class TimetableBulkDeleteOlderView(StaffRequiredMixin, View):
    """Permanently delete all timetable versions older than the latest 5 for a Semester + Academic Year."""

    def post(self, request, *args, **kwargs):
        from django.db import transaction
        from django.db.models import ProtectedError

        semester_id = request.POST.get("semester_id", "").strip()
        academic_year = request.POST.get("academic_year", "").strip()
        if not semester_id or not academic_year:
            messages.error(request, "Semester and Academic Year are required for bulk cleanup.")
            return redirect("staff:timetables")

        qs = Timetable.objects.filter(
            semester_id=semester_id, academic_year=academic_year
        ).order_by("-created_at", "-version", "-id")
        ids_to_delete = list(qs.values_list("id", flat=True)[5:])
        if not ids_to_delete:
            messages.info(request, "5 or fewer versions exist; no older versions to delete.")
        else:
            try:
                with transaction.atomic():
                    deleted_count, _ = Timetable.objects.filter(id__in=ids_to_delete).delete()
                messages.success(request, f"Deleted {len(ids_to_delete)} older timetable version(s).")
            except ProtectedError:
                messages.error(request, "Cannot delete older versions because one or more are referenced by protected records.")
        return redirect(f"{reverse('staff:timetables')}?history_semester={semester_id}&history_year={academic_year}")


class CurriculumMatrixView(StaffRequiredMixin, View):
    """Unified Semester Curriculum & Bulk Division Teacher Assignment Matrix."""

    template_name = "staff/academic/subjects/curriculum_matrix.html"

    def get(self, request, *args, **kwargs):
        from staff.forms import AcademicYearChoiceField

        programs = Program.objects.select_related("department").all().order_by("name")
        prog_id = request.GET.get("program", "").strip()
        sem_id = request.GET.get("semester", "").strip()
        acad_year = request.GET.get("academic_year", "").strip() or "2026-2027"

        semesters = Semester.objects.select_related("program").all().order_by("program__name", "number")
        if prog_id:
            semesters = semesters.filter(program_id=prog_id)

        selected_sem = None
        if sem_id:
            selected_sem = semesters.filter(id=sem_id).first()
        elif semesters.exists():
            selected_sem = semesters.first()

        divisions = list(Division.objects.filter(semester=selected_sem).order_by("name")) if selected_sem else []
        subjects = list(selected_sem.subjects.all().order_by("code")) if selected_sem else []
        teachers = list(
            TeacherProfile.objects.filter(status=TeacherProfile.Status.ACTIVE)
            .select_related("user")
            .order_by("user__first_name", "user__username")
        )

        ts_map = {}
        if selected_sem and subjects:
            for ts in TeacherSubject.objects.filter(subject__in=subjects).select_related("teacher"):
                ts_map[(ts.subject_id, ts.division_id, ts.academic_year or "")] = ts.teacher_id

        matrix_rows = []
        for subj in subjects:
            cells = []
            for div in divisions:
                tid = (
                    ts_map.get((subj.id, div.id, acad_year))
                    or ts_map.get((subj.id, div.id, ""))
                    or ts_map.get((subj.id, None, ""))
                )
                cells.append({"division": div, "teacher_id": tid})
            matrix_rows.append({"subject": subj, "cells": cells})

        ay_choices = [c[0] for c in AcademicYearChoiceField().choices if c[0]]
        if acad_year not in ay_choices:
            ay_choices.insert(0, acad_year)

        return render(
            request,
            self.template_name,
            {
                "programs": programs,
                "semesters": semesters,
                "selected_sem": selected_sem,
                "divisions": divisions,
                "teachers": teachers,
                "matrix_rows": matrix_rows,
                "current_program": prog_id,
                "current_semester": str(selected_sem.id) if selected_sem else "",
                "current_academic_year": acad_year,
                "academic_years": ay_choices,
            },
        )

    def post(self, request, *args, **kwargs):
        from django.db import transaction

        sem_id = request.POST.get("semester_id", "").strip()
        prog_id = request.POST.get("program_id", "").strip()
        acad_year = request.POST.get("academic_year", "").strip() or None
        selected_sem = get_object_or_404(Semester, id=sem_id)
        divisions = list(Division.objects.filter(semester=selected_sem))
        subjects = list(selected_sem.subjects.all())

        updated = 0
        with transaction.atomic():
            for subj in subjects:
                for div in divisions:
                    t_id = request.POST.get(f"assign_{subj.id}_{div.id}", "").strip()
                    if t_id:
                        TeacherSubject.objects.update_or_create(
                            subject=subj,
                            division=div,
                            academic_year=acad_year,
                            defaults={"teacher_id": t_id},
                        )
                        updated += 1
        messages.success(request, f"Saved {updated} division teacher assignment(s) for {selected_sem}.")
        return redirect(
            f"{reverse('staff:curriculum_matrix')}?program={prog_id}&semester={sem_id}&academic_year={acad_year or ''}"
        )

    def post(self, request, *args, **kwargs):
        # Action handler: re-run conflict detection or update status
        action = request.POST.get("action")
        timetable_id = request.POST.get("timetable_id")

        if action == "run_check" and timetable_id:
            tt = get_object_or_404(Timetable, id=timetable_id)
            service = ConflictDetectionService(tt)
            found = service.detect_conflicts()
            messages.success(request, f"Conflict check completed for {tt.semester} v{tt.version}. Found {len(found)} clash(es).")
            return redirect(f"{reverse('staff:timetable_conflicts')}?timetable={tt.id}")

        conflict_id = request.POST.get("conflict_id")
        if conflict_id and action in ("resolve", "ignore"):
            conflict = get_object_or_404(TimetableConflict, id=conflict_id)
            new_status = TimetableConflict.Status.RESOLVED if action == "resolve" else TimetableConflict.Status.IGNORED
            conflict.status = new_status
            conflict.resolved_by = request.user
            from django.utils import timezone
            conflict.resolved_at = timezone.now()
            conflict.save()
            messages.success(request, f"Conflict marked as {new_status.lower()}.")

        redirect_url = request.META.get("HTTP_REFERER") or reverse("staff:timetable_conflicts")
        return redirect(redirect_url)


class AcademicMonitoringView(StaffRequiredMixin, View):
    """
    Staff college-wide academic monitoring:
    - Teachers & assigned subjects
    - Divisions & student counts
    - Published and unpublished marks
    - Teacher-wise publication & marks audit history
    """

    template_name = "staff/academics/monitoring.html"

    def get(self, request, *args, **kwargs):
        teacher_assignments = TeacherSubject.objects.select_related(
            "teacher__user", "subject", "subject__program"
        ).order_by("teacher__employee_code", "subject__code")

        examinations = Examination.objects.select_related("semester", "semester__program").order_by("-start_date")
        marks_qs = StudentMark.objects.select_related(
            "exam_schedule__examination",
            "exam_schedule__subject",
            "student__user",
            "student__division",
            "entered_by",
            "published_by",
        ).order_by("-updated_at")[:50]

        audit_logs = MarksAuditLog.objects.select_related(
            "changed_by", "student_mark__student", "student_mark__exam_schedule__subject"
        ).order_by("-created_at")[:30]

        return render(
            request,
            self.template_name,
            {
                "teacher_assignments": teacher_assignments,
                "examinations": examinations,
                "marks": marks_qs,
                "audit_logs": audit_logs,
            },
        )


class TimetableOptimizeView(StaffRequiredMixin, View):
    """
    Staff action to safely optimize an existing timetable into a new GENERATED draft version
    while preserving existing assignments where possible.
    """

    def post(self, request, id, *args, **kwargs):
        timetable = get_object_or_404(Timetable, id=id)

        if timetable.status == Timetable.Status.ARCHIVED:
            messages.error(request, "Cannot optimize an ARCHIVED timetable.")
            return redirect("staff:timetable_detail", id=timetable.id)

        result = TimetableGenerationService.optimize_existing(
            timetable_id=timetable.id,
            created_by=request.user,
        )

        if result.get("status") in (TimetableSolver.STATUS_OPTIMAL, TimetableSolver.STATUS_FEASIBLE):
            messages.success(
                request,
                f"Optimized draft created (v{result.get('version')}, preserved {result.get('preserved_slots', 0)}/{result.get('total_slots', 0)} slots). Review and publish when ready.",
            )
            return redirect("staff:timetable_detail", id=result.get("timetable_id"))
        else:
            messages.error(request, f"Optimization could not find a feasible solution: {', '.join(result.get('errors', []))}")
            return redirect("staff:timetable_detail", id=timetable.id)


class TimetableSlotQuickCreateView(StaffRequiredMixin, View):
    """
    In-grid AJAX endpoint for creating a TimetableSlot directly from an empty grid cell,
    reusing TimetableSlotForm and enforcing existing TeacherSubject assignments.
    """

    def post(self, request, timetable_id, *args, **kwargs):

        timetable = get_object_or_404(Timetable, id=timetable_id)
        if timetable.status == Timetable.Status.PUBLISHED:
            return JsonResponse(
                {"success": False, "error": "Published timetables cannot be modified directly."},
                status=400,
            )

        form = TimetableSlotForm(timetable=timetable, data=request.POST)
        if not form.is_valid():
            return JsonResponse({"success": False, "errors": form.errors}, status=400)

        teacher = form.cleaned_data.get("teacher")
        subject = form.cleaned_data.get("subject")
        if teacher and subject and not TeacherSubject.objects.filter(teacher=teacher, subject=subject).exists():
            return JsonResponse(
                {
                    "success": False,
                    "error": f"{teacher} is not assigned to teach {subject.code} ({subject.name}).",
                },
                status=400,
            )

        slot = form.save(commit=False)
        slot.timetable = timetable
        slot.save()

        try:
            TimetableHistoryService.log_slot_created(slot, changed_by=request.user)
        except Exception:
            pass

        return JsonResponse(
            {
                "success": True,
                "slot_id": str(slot.id),
                "day": slot.day,
                "start_time": slot.start_time.strftime("%H:%M:%S"),
                "end_time": slot.end_time.strftime("%H:%M:%S"),
            }
        )


class TimetableSlotMoveView(StaffRequiredMixin, View):
    """
    Validates and persists a drag-and-drop TimetableSlot move within a draft timetable.
    """

    def post(self, request, timetable_id, slot_id, *args, **kwargs):
        import json
        from datetime import datetime

        timetable = get_object_or_404(Timetable, id=timetable_id)
        slot = get_object_or_404(
            TimetableSlot.objects.select_related("teacher", "division", "classroom", "laboratory", "subject"),
            id=slot_id,
            timetable=timetable,
        )

        if timetable.status == Timetable.Status.PUBLISHED:
            return JsonResponse(
                {"success": False, "error": "Published timetables cannot be modified directly. Create or optimize a draft."},
                status=400,
            )

        try:
            payload = json.loads(request.body.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return JsonResponse({"success": False, "error": "Invalid JSON payload."}, status=400)

        if payload.get("mode") == "curriculum_action":
            return self._handle_curriculum_action(payload)
        if payload.get("mode") == "save_assignments":
            return self._handle_save_division_assignments(payload)
        if payload.get("mode") == "spreadsheet":
            return self._handle_spreadsheet_bulk_save(payload)

        if isinstance(payload.get("semesters"), list):
            return self._handle_bulk_create(payload)

        new_day = str(payload.get("day", "")).strip().upper()
        valid_days = {"MONDAY", "TUESDAY", "WEDNESDAY", "THURSDAY", "FRIDAY", "SATURDAY"}
        if new_day not in valid_days:
            return JsonResponse({"success": False, "error": f"Invalid day '{new_day}'."}, status=400)

        def _parse_time(val):
            for fmt in ("%H:%M:%S", "%H:%M"):
                try:
                    return datetime.strptime(str(val).strip(), fmt).time()
                except ValueError:
                    continue
            return None

        new_start = _parse_time(payload.get("start_time"))
        new_end = _parse_time(payload.get("end_time"))
        if not new_start or not new_end or new_start >= new_end:
            return JsonResponse({"success": False, "error": "Invalid start or end time."}, status=400)

        overlapping = TimetableSlot.objects.filter(
            timetable=timetable,
            day=new_day,
            start_time__lt=new_end,
            end_time__gt=new_start,
        ).exclude(pk=slot.pk)

        if overlapping.filter(teacher=slot.teacher).exists():
            return JsonResponse(
                {"success": False, "error": f"Teacher Clash: {slot.teacher} is already scheduled on {new_day} at this time."},
                status=400,
            )
        if overlapping.filter(division=slot.division).exists():
            return JsonResponse(
                {"success": False, "error": f"Division Clash: {slot.division.name} already has a class on {new_day} at this time."},
                status=400,
            )
        if slot.classroom and overlapping.filter(classroom=slot.classroom).exists():
            return JsonResponse(
                {"success": False, "error": f"Classroom Clash: Room {slot.classroom.room_number} is already booked on {new_day} at this time."},
                status=400,
            )
        if slot.laboratory and overlapping.filter(laboratory=slot.laboratory).exists():
            return JsonResponse(
                {"success": False, "error": f"Laboratory Clash: Lab {slot.laboratory.lab_number} is already booked on {new_day} at this time."},
                status=400,
            )

        slot.day = new_day
        slot.start_time = new_start
        slot.end_time = new_end
        slot.save(update_fields=["day", "start_time", "end_time", "updated_at"])

        try:
            TimetableHistoryService.log_slot_updated(slot, changed_by=request.user)
        except Exception:
            pass

        return JsonResponse(
            {
                "success": True,
                "slot_id": str(slot.id),
                "day": new_day,
                "start_time": new_start.strftime("%H:%M:%S"),
                "end_time": new_end.strftime("%H:%M:%S"),
            }
        )


class TimetablePublishView(StaffRequiredMixin, View):
    """
    Publishes a Timetable, atomically archiving prior published versions for the semester & academic year.
    """

    def post(self, request, id, *args, **kwargs):
        timetable = get_object_or_404(Timetable, id=id)

        if timetable.status == Timetable.Status.PUBLISHED:
            messages.info(request, "This timetable is already published.")
            return redirect("staff:timetable_detail", id=timetable.id)

        # Ensure timetable has slots
        if not timetable.slots.exists():
            messages.error(request, "Cannot publish a timetable with no scheduled slots.")
            return redirect("staff:timetable_detail", id=timetable.id)

        from academics.services.timetable_completeness import validate_timetable_completeness
        completeness = validate_timetable_completeness(timetable)
        if not completeness.get("is_complete", True):
            issues = completeness.get("issues") or []
            detail = f": {'; '.join(issues[:3])}" if issues else ""
            if len(issues) > 3:
                detail += f" (+{len(issues) - 3} more)"
            messages.error(request, f"Cannot publish incomplete timetable{detail}.")
            return redirect("staff:timetable_detail", id=timetable.id)

        if TimetableConflict.objects.filter(
            timetable=timetable, status=TimetableConflict.Status.DETECTED
        ).exists():
            messages.error(request, "Cannot publish timetable with unresolved conflicts.")
            return redirect("staff:timetable_detail", id=timetable.id)

        try:
            with transaction.atomic():
                Timetable.objects.filter(
                    semester=timetable.semester,
                    academic_year=timetable.academic_year,
                    status=Timetable.Status.PUBLISHED,
                ).exclude(id=timetable.id).update(status=Timetable.Status.ARCHIVED)

                timetable.status = Timetable.Status.PUBLISHED
                if hasattr(timetable, "published_at"):
                    timetable.published_at = timezone.now()
                if hasattr(timetable, "published_by"):
                    timetable.published_by = request.user
                timetable.save()

            messages.success(request, f"Timetable v{timetable.version} published successfully.")
        except Exception as exc:
            logger.exception("Error publishing timetable %s: %s", timetable.id, exc)
            messages.error(request, "An unexpected error occurred while publishing the timetable.")

        return redirect("staff:timetable_detail", id=timetable.id)

class AcademicSubjectBulkView(StaffRequiredMixin, View):
    """
    Bulk curriculum & division-wise teacher assignment matrix for a selected Semester.
    """

    template_name = "staff/academic/subjects/curriculum_matrix.html"

    def get(self, request, *args, **kwargs):
        prog_id = request.GET.get("program", "").strip()
        sem_id = request.GET.get("semester", "").strip()
        acad_year = request.GET.get("academic_year", "").strip()

        programs = Program.objects.select_related("department").all().order_by("name")
        semesters = Semester.objects.select_related("program").all().order_by("program__name", "number")
        if prog_id:
            semesters = semesters.filter(program_id=prog_id)

        selected_sem = semesters.filter(id=sem_id).first() if sem_id else semesters.first()
        if selected_sem and not acad_year:
            acad_year = selected_sem.academic_year

        divisions = list(Division.objects.filter(semester=selected_sem).order_by("name")) if selected_sem else []
        subjects = list(selected_sem.subjects.all().order_by("code")) if selected_sem else []
        teachers = TeacherProfile.objects.filter(status=TeacherProfile.Status.ACTIVE).select_related("user").order_by("user__first_name", "user__username")
        academic_years = list(
            Semester.objects.values_list("academic_year", flat=True).distinct().order_by("-academic_year")
        )
        if acad_year and acad_year not in academic_years:
            academic_years.insert(0, acad_year)

        existing_map = {}
        if selected_sem and subjects and divisions:
            ts_qs = TeacherSubject.objects.filter(
                subject__in=subjects,
                division__in=divisions,
                academic_year=acad_year,
            )
            for ts in ts_qs:
                existing_map[(ts.subject_id, ts.division_id)] = ts.teacher_id

        matrix_rows = [
            {
                "subject": subj,
                "cells": [
                    {
                        "division": div,
                        "teacher_id": existing_map.get((subj.id, div.id)),
                    }
                    for div in divisions
                ],
            }
            for subj in subjects
        ]

        total_lec_hours = sum((s.weekly_lectures or 0) for s in subjects)
        total_prac_hours = sum(
            (s.weekly_practicals or 0) * max(1, round((s.practical_duration_minutes or 60) / 60))
            for s in subjects
        )
        total_req_hours = total_lec_hours + total_prac_hours
        available_hours = 36
        remaining_hours = available_hours - total_req_hours

        context = {
            "programs": programs,
            "semesters": semesters,
            "selected_sem": selected_sem,
            "divisions": divisions,
            "subjects": subjects,
            "teachers": teachers,
            "academic_years": academic_years,
            "matrix_rows": matrix_rows,
            "workload_summary": {
                "lecture_hours": total_lec_hours,
                "practical_hours": total_prac_hours,
                "required_hours": total_req_hours,
                "available_hours": available_hours,
                "remaining_hours": remaining_hours,
                "exceeds_capacity": total_req_hours > available_hours,
            },
            "current_program": prog_id,
            "current_semester": str(selected_sem.id) if selected_sem else "",
            "current_academic_year": acad_year,
            "back_url": reverse("staff:academic_subjects"),
        }
        return render(request, self.template_name, context)

    def post(self, request, *args, **kwargs):
        prog_id = request.POST.get("program_id", "").strip()
        sem_id = request.POST.get("semester_id", "").strip()
        acad_year = request.POST.get("academic_year", "").strip()

        with transaction.atomic():
            for key, val in request.POST.items():
                if not key.startswith("assign_"):
                    continue
                parts = key.split("_", 2)
                if len(parts) != 3:
                    continue
                _, subj_id, div_id = parts
                teacher_id = val.strip()
                if teacher_id:
                    TeacherSubject.objects.update_or_create(
                        subject_id=subj_id,
                        division_id=div_id,
                        academic_year=acad_year,
                        defaults={"teacher_id": teacher_id},
                    )
                else:
                    TeacherSubject.objects.filter(
                        subject_id=subj_id,
                        division_id=div_id,
                        academic_year=acad_year,
                    ).delete()

        messages.success(request, "Curriculum assignments saved.")
        redirect_url = reverse("staff:academic_subject_bulk")
        params = []
        if prog_id:
            params.append(f"program={prog_id}")
        if sem_id:
            params.append(f"semester={sem_id}")
        if acad_year:
            params.append(f"academic_year={acad_year}")
        if params:
            redirect_url = f"{redirect_url}?{'&'.join(params)}"
        return redirect(redirect_url)


class ReschedulingManageView(StaffRequiredMixin, View):
    template_name = "staff/timetables/rescheduling.html"

    def get(self, request, *args, **kwargs):
        return render(request, self.template_name, {"back_url": reverse("staff:timetables")})


class TimetableChangeLogView(StaffRequiredMixin, View):
    template_name = "staff/timetables/history.html"

    def get(self, request, *args, **kwargs):
        return render(request, self.template_name, {"back_url": reverse("staff:timetables")})


class StaffNotificationListView(StaffRequiredMixin, View):
    template_name = "staff/notifications/list.html"

    def get(self, request, *args, **kwargs):
        from academics.models import Notification
        notifications = list(
            Notification.objects.filter(recipient=request.user).order_by("-created_at")[:100]
        )
        unread_count = sum(1 for n in notifications if not n.is_read)
        return render(
            request,
            self.template_name,
            {
                "notifications": notifications,
                "unread_count": unread_count,
            },
        )

    def post(self, request, *args, **kwargs):
        from academics.models import Notification
        from academics.services.fcm_service import FCMService
        from accounts.models import User

        action = request.POST.get("action", "")
        if action == "mark_all_read":
            Notification.objects.filter(recipient=request.user, is_read=False).update(is_read=True)
            messages.success(request, "All notifications marked as read.")
            return redirect("staff:notifications")

        if action == "send":
            target_role = request.POST.get("target_role", "ALL").upper()
            title = (request.POST.get("title") or "").strip()
            body = (request.POST.get("message") or "").strip()
            if not title or not body:
                messages.error(request, "Title and message are required.")
                return redirect("staff:notifications")

            qs = User.objects.filter(is_active=True)
            if target_role in ("TEACHER", "STUDENT", "STAFF"):
                qs = qs.filter(role=target_role)
            else:
                qs = qs.filter(role__in=["TEACHER", "STUDENT", "STAFF"])

            sent_count = 0
            for user in qs:
                try:
                    FCMService.create_notification_with_push(
                        recipient=user,
                        title=title,
                        message=body,
                        notification_type=Notification.NotificationType.GENERAL,
                    )
                except Exception:
                    Notification.objects.create(
                        recipient=user,
                        title=title,
                        message=body,
                        notification_type=Notification.NotificationType.GENERAL,
                    )
                sent_count += 1

            messages.success(request, f"Notification sent to {sent_count} user(s).")
            return redirect("staff:notifications")

        return redirect("staff:notifications")


class StaffNotificationOpenView(StaffRequiredMixin, View):
    def get(self, request, id, *args, **kwargs):
        from academics.models import Notification

        notif = get_object_or_404(Notification, id=id, recipient=request.user)
        if not notif.is_read:
            notif.is_read = True
            notif.save(update_fields=["is_read"])

        if notif.notification_type in (
            Notification.NotificationType.SUBSTITUTION_ASSIGNED,
            Notification.NotificationType.SUBSTITUTION_ACCEPTED,
            Notification.NotificationType.SUBSTITUTION_DECLINED,
        ):
            return redirect("staff:substitutions")
        return redirect("staff:notifications")


class StaffHardwareMonitoringView(StaffRequiredMixin, View):
    template_name = "staff/hardware/list.html"

    def get(self, request, *args, **kwargs):
        from academics.models import Classroom, HardwareDevice, Laboratory
        devices = list(HardwareDevice.objects.select_related("room", "laboratory").all())
        rooms = list(Classroom.objects.all().order_by("building", "room_number"))
        laboratories = list(Laboratory.objects.all().order_by("building", "lab_number"))

        online_count = sum(1 for d in devices if d.get_connectivity_status() == "ONLINE")
        offline_count = len(devices) - online_count
        occupied_count = sum(1 for d in devices if d.last_occupancy == HardwareDevice.OccupancyState.OCCUPIED)
        empty_count = sum(1 for d in devices if d.last_occupancy == HardwareDevice.OccupancyState.EMPTY)
        unknown_count = sum(1 for d in devices if d.last_occupancy == HardwareDevice.OccupancyState.UNKNOWN)

        new_api_key = request.session.pop("new_hardware_api_key", None)
        new_device_id = request.session.pop("new_hardware_device_id", None)

        return render(
            request,
            self.template_name,
            {
                "devices": devices,
                "rooms": rooms,
                "laboratories": laboratories,
                "online_count": online_count,
                "offline_count": offline_count,
                "occupied_count": occupied_count,
                "empty_count": empty_count,
                "unknown_count": unknown_count,
                "new_api_key": new_api_key,
                "new_device_id": new_device_id,
            },
        )

    def post(self, request, *args, **kwargs):
        import secrets
        from academics.models import Classroom, HardwareDevice, Laboratory

        device_id = (request.POST.get("device_id") or "").strip()
        room_id = (request.POST.get("room_id") or "").strip() or None
        lab_id = (request.POST.get("laboratory_id") or "").strip() or None
        if not device_id:
            messages.error(request, "Device ID is required.")
            return redirect("staff:hardware_monitoring")
        if bool(room_id) == bool(lab_id):
            messages.error(request, "Select exactly one of Classroom or Laboratory.")
            return redirect("staff:hardware_monitoring")
        if HardwareDevice.objects.filter(device_id=device_id).exists():
            messages.error(request, f"Device '{device_id}' already exists.")
            return redirect("staff:hardware_monitoring")

        room = Classroom.objects.filter(id=room_id).first() if room_id else None
        lab = Laboratory.objects.filter(id=lab_id).first() if lab_id else None
        if (room_id and not room) or (lab_id and not lab):
            messages.error(request, "Selected Classroom or Laboratory does not exist.")
            return redirect("staff:hardware_monitoring")

        raw_key = secrets.token_urlsafe(24)
        dev = HardwareDevice(device_id=device_id, room=room, laboratory=lab)
        dev.set_api_key(raw_key)
        dev.save()

        request.session["new_hardware_api_key"] = raw_key
        request.session["new_hardware_device_id"] = dev.device_id
        messages.success(request, f"Device '{dev.device_id}' registered.")
        return redirect("staff:hardware_monitoring")


class StaffHardwareDetailView(StaffRequiredMixin, View):
    template_name = "staff/hardware/detail.html"

    def get(self, request, id, *args, **kwargs):
        from academics.models import Classroom, HardwareDevice, Laboratory, OccupancyEvent
        device = get_object_or_404(HardwareDevice.objects.select_related("room", "laboratory"), id=id)
        events = list(OccupancyEvent.objects.filter(device=device).order_by("-observed_at")[:50])
        rooms = list(Classroom.objects.all().order_by("building", "room_number"))
        laboratories = list(Laboratory.objects.all().order_by("building", "lab_number"))
        return render(
            request,
            self.template_name,
            {
                "device": device,
                "events": events,
                "rooms": rooms,
                "laboratories": laboratories,
                "connectivity": device.get_connectivity_status(),
            },
        )

    def post(self, request, id, *args, **kwargs):
        from academics.models import Classroom, HardwareDevice, Laboratory
        device = get_object_or_404(HardwareDevice, id=id)
        room_id = (request.POST.get("room_id") or "").strip() or None
        lab_id = (request.POST.get("laboratory_id") or "").strip() or None
        if bool(room_id) == bool(lab_id):
            messages.error(request, "Select exactly one of Classroom or Laboratory.")
            return redirect("staff:hardware_detail", id=device.id)
        room = Classroom.objects.filter(id=room_id).first() if room_id else None
        lab = Laboratory.objects.filter(id=lab_id).first() if lab_id else None
        if (room_id and not room) or (lab_id and not lab):
            messages.error(request, "Selected Classroom or Laboratory does not exist.")
            return redirect("staff:hardware_detail", id=device.id)
        device.room = room
        device.laboratory = lab
        device.is_active = request.POST.get("is_active") == "on"
        device.save(update_fields=["room", "laboratory", "is_active", "updated_at"])
        messages.success(request, f"Device '{device.device_id}' updated.")
        return redirect("staff:hardware_detail", id=device.id)


class AcademicSubjectBulkView(StaffRequiredMixin, View):
    """
    Bulk curriculum & division-wise teacher assignment matrix for a selected Semester.
    """

    template_name = "staff/academic/subjects/curriculum_matrix.html"

    def get(self, request, *args, **kwargs):
        prog_id = request.GET.get("program", "").strip()
        sem_id = request.GET.get("semester", "").strip()
        acad_year = request.GET.get("academic_year", "").strip()

        programs = Program.objects.select_related("department").all().order_by("name")
        semesters = Semester.objects.select_related("program").all().order_by("program__name", "number")
        if prog_id:
            semesters = semesters.filter(program_id=prog_id)

        selected_sem = semesters.filter(id=sem_id).first() if sem_id else semesters.first()
        if selected_sem and not acad_year:
            acad_year = selected_sem.academic_year

        divisions = list(Division.objects.filter(semester=selected_sem).order_by("name")) if selected_sem else []
        subjects = list(selected_sem.subjects.all().order_by("code")) if selected_sem else []
        teachers = TeacherProfile.objects.filter(status=TeacherProfile.Status.ACTIVE).select_related("user").order_by("user__first_name", "user__username")
        academic_years = list(
            Semester.objects.values_list("academic_year", flat=True).distinct().order_by("-academic_year")
        )
        if acad_year and acad_year not in academic_years:
            academic_years.insert(0, acad_year)

        existing_map = {}
        if selected_sem and subjects and divisions:
            ts_qs = TeacherSubject.objects.filter(
                subject__in=subjects,
                division__in=divisions,
                academic_year=acad_year,
            )
            for ts in ts_qs:
                existing_map[(ts.subject_id, ts.division_id)] = ts.teacher_id

        matrix_rows = [
            {
                "subject": subj,
                "cells": [
                    {
                        "division": div,
                        "teacher_id": existing_map.get((subj.id, div.id)),
                    }
                    for div in divisions
                ],
            }
            for subj in subjects
        ]

        total_lec_hours = sum((s.weekly_lectures or 0) for s in subjects)
        total_prac_hours = sum(
            (s.weekly_practicals or 0) * max(1, round((s.practical_duration_minutes or 60) / 60))
            for s in subjects
        )
        total_req_hours = total_lec_hours + total_prac_hours
        available_hours = 36
        remaining_hours = available_hours - total_req_hours

        context = {
            "programs": programs,
            "semesters": semesters,
            "selected_sem": selected_sem,
            "divisions": divisions,
            "subjects": subjects,
            "teachers": teachers,
            "academic_years": academic_years,
            "matrix_rows": matrix_rows,
            "workload_summary": {
                "lecture_hours": total_lec_hours,
                "practical_hours": total_prac_hours,
                "required_hours": total_req_hours,
                "available_hours": available_hours,
                "remaining_hours": remaining_hours,
                "exceeds_capacity": total_req_hours > available_hours,
            },
            "current_program": prog_id,
            "current_semester": str(selected_sem.id) if selected_sem else "",
            "current_academic_year": acad_year,
            "back_url": reverse("staff:academic_subjects"),
        }
        return render(request, self.template_name, context)

    def post(self, request, *args, **kwargs):
        prog_id = request.POST.get("program_id", "").strip()
        sem_id = request.POST.get("semester_id", "").strip()
        acad_year = request.POST.get("academic_year", "").strip()

        with transaction.atomic():
            for key, val in request.POST.items():
                if not key.startswith("assign_"):
                    continue
                parts = key.split("_", 2)
                if len(parts) != 3:
                    continue
                _, subj_id, div_id = parts
                teacher_id = val.strip()
                if teacher_id:
                    TeacherSubject.objects.update_or_create(
                        subject_id=subj_id,
                        division_id=div_id,
                        academic_year=acad_year,
                        defaults={"teacher_id": teacher_id},
                    )
                else:
                    TeacherSubject.objects.filter(
                        subject_id=subj_id,
                        division_id=div_id,
                        academic_year=acad_year,
                    ).delete()

        messages.success(request, "Curriculum assignments saved.")
        redirect_url = reverse("staff:academic_subject_bulk")
        params = []
        if prog_id:
            params.append(f"program={prog_id}")
        if sem_id:
            params.append(f"semester={sem_id}")
        if acad_year:
            params.append(f"academic_year={acad_year}")
        if params:
            redirect_url = f"{redirect_url}?{'&'.join(params)}"
        return redirect(redirect_url)


class ReschedulingManageView(StaffRequiredMixin, View):
    template_name = "staff/timetables/rescheduling.html"

    def get(self, request, *args, **kwargs):
        return render(request, self.template_name, {"back_url": reverse("staff:timetables")})


class TimetableChangeLogView(StaffRequiredMixin, View):
    template_name = "staff/timetables/history.html"

    def get(self, request, *args, **kwargs):
        return render(request, self.template_name, {"back_url": reverse("staff:timetables")})


class StaffNotificationListView(StaffRequiredMixin, View):
    template_name = "staff/notifications/list.html"

    def get(self, request, *args, **kwargs):
        from academics.models import Notification
        notifications = list(
            Notification.objects.filter(recipient=request.user).order_by("-created_at")[:100]
        )
        unread_count = sum(1 for n in notifications if not n.is_read)
        return render(
            request,
            self.template_name,
            {
                "notifications": notifications,
                "unread_count": unread_count,
            },
        )

    def post(self, request, *args, **kwargs):
        from academics.models import Notification
        from academics.services.fcm_service import FCMService
        from accounts.models import User

        action = request.POST.get("action", "")
        if action == "mark_all_read":
            Notification.objects.filter(recipient=request.user, is_read=False).update(is_read=True)
            messages.success(request, "All notifications marked as read.")
            return redirect("staff:notifications")

        if action == "send":
            target_role = request.POST.get("target_role", "ALL").upper()
            title = (request.POST.get("title") or "").strip()
            body = (request.POST.get("message") or "").strip()
            if not title or not body:
                messages.error(request, "Title and message are required.")
                return redirect("staff:notifications")

            qs = User.objects.filter(is_active=True)
            if target_role in ("TEACHER", "STUDENT", "STAFF"):
                qs = qs.filter(role=target_role)
            else:
                qs = qs.filter(role__in=["TEACHER", "STUDENT", "STAFF"])

            sent_count = 0
            for user in qs:
                try:
                    FCMService.create_notification_with_push(
                        recipient=user,
                        title=title,
                        message=body,
                        notification_type=Notification.NotificationType.GENERAL,
                    )
                except Exception:
                    Notification.objects.create(
                        recipient=user,
                        title=title,
                        message=body,
                        notification_type=Notification.NotificationType.GENERAL,
                    )
                sent_count += 1

            messages.success(request, f"Notification sent to {sent_count} user(s).")
            return redirect("staff:notifications")

        return redirect("staff:notifications")


class StaffNotificationOpenView(StaffRequiredMixin, View):
    def get(self, request, id, *args, **kwargs):
        from academics.models import Notification

        notif = get_object_or_404(Notification, id=id, recipient=request.user)
        if not notif.is_read:
            notif.is_read = True
            notif.save(update_fields=["is_read"])

        if notif.notification_type in (
            Notification.NotificationType.SUBSTITUTION_ASSIGNED,
            Notification.NotificationType.SUBSTITUTION_ACCEPTED,
            Notification.NotificationType.SUBSTITUTION_DECLINED,
        ):
            return redirect("staff:substitutions")
        return redirect("staff:notifications")


class StaffHardwareMonitoringView(StaffRequiredMixin, View):
    template_name = "staff/hardware/list.html"

    def get(self, request, *args, **kwargs):
        from academics.models import Classroom, HardwareDevice, Laboratory
        devices = list(HardwareDevice.objects.select_related("room", "laboratory").all())
        rooms = list(Classroom.objects.all().order_by("building", "room_number"))
        laboratories = list(Laboratory.objects.all().order_by("building", "lab_number"))

        online_count = sum(1 for d in devices if d.get_connectivity_status() == "ONLINE")
        offline_count = len(devices) - online_count
        occupied_count = sum(1 for d in devices if d.last_occupancy == HardwareDevice.OccupancyState.OCCUPIED)
        empty_count = sum(1 for d in devices if d.last_occupancy == HardwareDevice.OccupancyState.EMPTY)
        unknown_count = sum(1 for d in devices if d.last_occupancy == HardwareDevice.OccupancyState.UNKNOWN)

        new_api_key = request.session.pop("new_hardware_api_key", None)
        new_device_id = request.session.pop("new_hardware_device_id", None)

        return render(
            request,
            self.template_name,
            {
                "devices": devices,
                "rooms": rooms,
                "laboratories": laboratories,
                "online_count": online_count,
                "offline_count": offline_count,
                "occupied_count": occupied_count,
                "empty_count": empty_count,
                "unknown_count": unknown_count,
                "new_api_key": new_api_key,
                "new_device_id": new_device_id,
            },
        )

    def post(self, request, *args, **kwargs):
        import secrets
        from academics.models import Classroom, HardwareDevice, Laboratory

        device_id = (request.POST.get("device_id") or "").strip()
        room_id = (request.POST.get("room_id") or "").strip() or None
        lab_id = (request.POST.get("laboratory_id") or "").strip() or None
        if not device_id:
            messages.error(request, "Device ID is required.")
            return redirect("staff:hardware_monitoring")
        if bool(room_id) == bool(lab_id):
            messages.error(request, "Select exactly one of Classroom or Laboratory.")
            return redirect("staff:hardware_monitoring")
        if HardwareDevice.objects.filter(device_id=device_id).exists():
            messages.error(request, f"Device '{device_id}' already exists.")
            return redirect("staff:hardware_monitoring")

        room = Classroom.objects.filter(id=room_id).first() if room_id else None
        lab = Laboratory.objects.filter(id=lab_id).first() if lab_id else None
        if (room_id and not room) or (lab_id and not lab):
            messages.error(request, "Selected Classroom or Laboratory does not exist.")
            return redirect("staff:hardware_monitoring")

        raw_key = secrets.token_urlsafe(24)
        dev = HardwareDevice(device_id=device_id, room=room, laboratory=lab)
        dev.set_api_key(raw_key)
        dev.save()

        request.session["new_hardware_api_key"] = raw_key
        request.session["new_hardware_device_id"] = dev.device_id
        messages.success(request, f"Device '{dev.device_id}' registered.")
        return redirect("staff:hardware_monitoring")


class StaffHardwareDetailView(StaffRequiredMixin, View):
    template_name = "staff/hardware/detail.html"

    def get(self, request, id, *args, **kwargs):
        from academics.models import Classroom, HardwareDevice, Laboratory, OccupancyEvent
        device = get_object_or_404(HardwareDevice.objects.select_related("room", "laboratory"), id=id)
        events = list(OccupancyEvent.objects.filter(device=device).order_by("-observed_at")[:50])
        rooms = list(Classroom.objects.all().order_by("building", "room_number"))
        laboratories = list(Laboratory.objects.all().order_by("building", "lab_number"))
        return render(
            request,
            self.template_name,
            {
                "device": device,
                "events": events,
                "rooms": rooms,
                "laboratories": laboratories,
                "connectivity": device.get_connectivity_status(),
            },
        )

    def post(self, request, id, *args, **kwargs):
        from academics.models import Classroom, HardwareDevice, Laboratory
        device = get_object_or_404(HardwareDevice, id=id)
        room_id = (request.POST.get("room_id") or "").strip() or None
        lab_id = (request.POST.get("laboratory_id") or "").strip() or None
        if bool(room_id) == bool(lab_id):
            messages.error(request, "Select exactly one of Classroom or Laboratory.")
            return redirect("staff:hardware_detail", id=device.id)
        room = Classroom.objects.filter(id=room_id).first() if room_id else None
        lab = Laboratory.objects.filter(id=lab_id).first() if lab_id else None
        if (room_id and not room) or (lab_id and not lab):
            messages.error(request, "Selected Classroom or Laboratory does not exist.")
            return redirect("staff:hardware_detail", id=device.id)
        device.room = room
        device.laboratory = lab
        device.is_active = request.POST.get("is_active") == "on"
        device.save(update_fields=["room", "laboratory", "is_active", "updated_at"])
        messages.success(request, f"Device '{device.device_id}' updated.")
        return redirect("staff:hardware_detail", id=device.id)


class TimetableVersionHistoryView(StaffRequiredMixin, View):
    template_name = "staff/timetables/version_history.html"

    def get(self, request, *args, **kwargs):
        return render(request, self.template_name, {"back_url": reverse("staff:timetables")})


class SubstitutionManageView(StaffRequiredMixin, View):
    template_name = "staff/timetables/substitutions.html"

    def get(self, request, *args, **kwargs):
        from academics.models import TeacherLeave
        from academics.services.substitute_service import SubstituteSuggestionService

        pending_leaves = list(
            TeacherLeave.objects.filter(status=TeacherLeave.Status.PENDING)
            .select_related("teacher", "teacher__user")
            .order_by("start_date", "created_at")
        )
        approved_leaves = list(
            TeacherLeave.objects.filter(status=TeacherLeave.Status.APPROVED)
            .select_related("teacher", "teacher__user")
            .order_by("-start_date", "-created_at")
        )

        leave_id = (request.GET.get("leave") or "").strip()
        selected_leave = None
        suggestions_data = None
        if leave_id:
            selected_leave = get_object_or_404(
                TeacherLeave.objects.select_related("teacher", "teacher__user"),
                id=leave_id,
                status=TeacherLeave.Status.APPROVED,
            )
        elif approved_leaves:
            selected_leave = approved_leaves[0]

        if selected_leave is not None:
            suggestions_data = SubstituteSuggestionService.get_suggestions_for_leave(selected_leave)

        return render(
            request,
            self.template_name,
            {
                "pending_leaves": pending_leaves,
                "approved_leaves": approved_leaves,
                "selected_leave": selected_leave,
                "suggestions_data": suggestions_data,
                "back_url": reverse("staff:timetables"),
            },
        )

    def post(self, request, *args, **kwargs):
        from django.core.exceptions import ValidationError as DjangoValidationError
        from academics.services.substitute_service import SubstituteSuggestionService

        slot_id = (request.POST.get("slot_id") or "").strip()
        leave_id = (request.POST.get("leave_id") or "").strip()
        substitute_teacher_id = (request.POST.get("substitute_teacher_id") or "").strip()
        reason = (request.POST.get("reason") or "").strip()

        if not slot_id or not substitute_teacher_id:
            messages.error(request, "Timetable slot and substitute teacher are required.")
            return redirect("staff:substitutions")

        try:
            SubstituteSuggestionService.confirm_substitution(
                slot_id=slot_id,
                substitute_teacher_id=substitute_teacher_id,
                reason=reason,
                assigned_by=request.user,
                teacher_leave_id=leave_id or None,
            )
            messages.success(request, "Substitute teacher assigned successfully.")
        except DjangoValidationError as exc:
            err_msg = "; ".join(exc.messages) if hasattr(exc, "messages") else str(exc)
            messages.error(request, f"Could not assign substitute: {err_msg}")
        except Exception as exc:
            messages.error(request, f"Could not assign substitute: {exc}")

        if leave_id:
            return redirect(f"{reverse('staff:substitutions')}?leave={leave_id}")
        return redirect("staff:substitutions")
