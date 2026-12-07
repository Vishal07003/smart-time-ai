from django.contrib import messages
from django.contrib.auth import authenticate, login as auth_login, logout as auth_logout
from django.core.exceptions import PermissionDenied, ValidationError
from django.http import HttpResponseForbidden
from django.shortcuts import redirect, render
from django.urls import reverse
from django.views import View

from academics.models import Division, Examination, ExamSchedule, MarksAuditLog, StudentMark, Subject
from academics.services.academic_results_service import AcademicResultsService
from accounts.models import StudentProfile, User


class TeacherRequiredMixin:
    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return redirect(f"{reverse('teacher_web:login')}?next={request.path}")
        if getattr(request.user, "role", None) != User.Role.TEACHER or not hasattr(request.user, "teacher_profile"):
            return HttpResponseForbidden("Teacher access required.")
        return super().dispatch(request, *args, **kwargs)


class TeacherWebLoginView(View):
    template_name = "teacher/login.html"

    def get(self, request):
        if request.user.is_authenticated and getattr(request.user, "role", None) == User.Role.TEACHER:
            return redirect("teacher_web:marks")
        return render(request, self.template_name)

    def post(self, request):
        username = request.POST.get("username", "").strip()
        password = request.POST.get("password", "")
        user = authenticate(request, username=username, password=password)
        if user is not None and user.is_active and user.role == User.Role.TEACHER:
            auth_login(request, user)
            return redirect("teacher_web:marks")
        messages.error(request, "Invalid teacher credentials.")
        return render(request, self.template_name, status=401)


class TeacherWebLogoutView(View):
    def post(self, request):
        auth_logout(request)
        return redirect("teacher_web:login")


class TeacherMarksManageView(TeacherRequiredMixin, View):
    template_name = "teacher/marks.html"

    def _get_context(self, request, exam_id=None, subject_id=None, division_id=None):
        teacher = request.user.teacher_profile
        assigned_subjects = AcademicResultsService.get_teacher_assigned_subjects(teacher)
        selected_subject = None
        if subject_id:
            selected_subject = next((s for s in assigned_subjects if str(s.id) == str(subject_id)), None)
            if not selected_subject:
                raise PermissionDenied("You are not assigned to this subject.")
        elif assigned_subjects:
            selected_subject = assigned_subjects[0]

        authorized_divisions = (
            AcademicResultsService.get_teacher_authorized_divisions(teacher, subject=selected_subject)
            if selected_subject
            else []
        )
        selected_division = None
        if division_id:
            selected_division = next((d for d in authorized_divisions if str(d.id) == str(division_id)), None)
            if not selected_division:
                raise PermissionDenied("You are not authorized for this division.")
        elif authorized_divisions:
            selected_division = authorized_divisions[0]

        examinations = (
            Examination.objects.filter(semester=selected_division.semester)
            if selected_division
            else Examination.objects.none()
        )
        selected_exam = None
        if exam_id:
            selected_exam = examinations.filter(id=exam_id).first()
        elif examinations.exists():
            selected_exam = examinations.first()

        schedule = None
        students_rows = []
        audit_logs = []
        if selected_exam and selected_subject and selected_division:
            schedule = ExamSchedule.objects.filter(
                examination=selected_exam, subject=selected_subject
            ).first()
            students = StudentProfile.objects.filter(
                division=selected_division, status=StudentProfile.Status.ACTIVE, user__is_active=True
            ).select_related("user").order_by("roll_number")

            marks_by_student = {}
            if schedule:
                for m in StudentMark.objects.filter(exam_schedule=schedule, student__in=students):
                    marks_by_student[m.student_id] = m
                audit_logs = list(
                    MarksAuditLog.objects.filter(
                        student_mark__exam_schedule=schedule,
                        student_mark__student__division=selected_division,
                    ).select_related("changed_by", "student_mark__student")[:25]
                )

            for stu in students:
                students_rows.append({"student": stu, "mark": marks_by_student.get(stu.id)})

        return {
            "assigned_subjects": assigned_subjects,
            "authorized_divisions": authorized_divisions,
            "examinations": examinations,
            "selected_subject": selected_subject,
            "selected_division": selected_division,
            "selected_exam": selected_exam,
            "schedule": schedule,
            "students_rows": students_rows,
            "audit_logs": audit_logs,
        }

    def get(self, request):
        try:
            ctx = self._get_context(
                request,
                exam_id=request.GET.get("exam"),
                subject_id=request.GET.get("subject"),
                division_id=request.GET.get("division"),
            )
        except PermissionDenied as e:
            return HttpResponseForbidden(str(e))
        return render(request, self.template_name, ctx)

    def post(self, request):
        action = request.POST.get("action")
        schedule_id = request.POST.get("schedule_id")
        exam_id = request.POST.get("exam_id")
        subject_id = request.POST.get("subject_id")
        division_id = request.POST.get("division_id")

        try:
            if action == "save_mark":
                AcademicResultsService.enter_or_update_mark(
                    user=request.user,
                    exam_schedule_id=schedule_id,
                    student_id=request.POST.get("student_id"),
                    marks_obtained=request.POST.get("marks_obtained", "0"),
                    is_absent=request.POST.get("is_absent") == "on",
                    remarks=request.POST.get("remarks", ""),
                    reason=request.POST.get("reason", "Teacher web entry"),
                )
                messages.success(request, "Marks saved as DRAFT.")
            elif action == "publish_marks":
                count = AcademicResultsService.publish_marks(
                    user=request.user,
                    exam_schedule_id=schedule_id,
                    division_id=division_id,
                )
                messages.success(request, f"Published {count} student mark(s).")
        except PermissionDenied as e:
            return HttpResponseForbidden(str(e))
        except (ValidationError, Exception) as e:
            messages.error(request, str(e))

        return redirect(
            f"{reverse('teacher_web:marks')}?exam={exam_id or ''}&subject={subject_id or ''}&division={division_id or ''}"
        )
