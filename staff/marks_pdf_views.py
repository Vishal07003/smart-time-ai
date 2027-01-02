"""
Staff-only Academic Marks PDF Import view (upload -> editable preview -> atomic confirm).
Reuses existing StudentMark and MarksAuditLog models with zero schema changes.
"""

from __future__ import annotations

from decimal import Decimal, InvalidOperation

from django.contrib import messages
from django.db import transaction
from django.shortcuts import get_object_or_404, redirect, render
from django.views import View

from academics.models import (
    Division,
    ExamSchedule,
    MarksAuditLog,
    Program,
    Semester,
    StudentMark,
    Subject,
)
from accounts.models import StudentProfile

from .marks_pdf_service import (
    extract_raw_rows_from_pdf,
    match_and_validate_rows,
    validate_pdf_upload,
)
from .mixins import StaffRequiredMixin

SESSION_KEY = "staff_marks_pdf_preview"


class StaffMarksPDFImportView(StaffRequiredMixin, View):
    """
    GET  /staff/academic/marks/import-pdf/ -> Upload form + recent PDF import history.
    POST action=extract -> Parse PDF and show editable preview & validation table.
    POST action=confirm -> Re-validate and atomically import confirmed marks as DRAFT.
    POST action=cancel  -> Clear preview session state.
    """

    template_name = "staff/academics/marks_import_pdf.html"

    def _base_context(
        self,
        selected_schedule: ExamSchedule | None = None,
        selected_division: Division | None = None,
        selected_program: Program | None = None,
        selected_semester: Semester | None = None,
        selected_subject: Subject | None = None,
        import_name: str = "",
    ):
        programs = Program.objects.order_by("code", "name")
        semesters = Semester.objects.select_related("program").order_by("program__code", "number")
        divisions = (
            Division.objects.select_related("semester", "semester__program")
            .order_by("semester__program__code", "semester__number", "name")
        )
        subjects = Subject.objects.select_related("program").order_by("program__code", "code")
        students_qs = StudentProfile.objects.select_related("user", "division").order_by(
            "roll_number", "student_code"
        )
        if selected_division is not None:
            students_qs = students_qs.filter(division=selected_division)
        elif selected_schedule and selected_schedule.examination and selected_schedule.examination.semester_id:
            students_qs = students_qs.filter(
                division__semester_id=selected_schedule.examination.semester_id
            )
        else:
            students_qs = students_qs.none()
        recent_imports = (
            MarksAuditLog.objects.filter(reason__startswith="Imported from PDF:")
            .select_related(
                "student_mark",
                "student_mark__student",
                "student_mark__student__user",
                "student_mark__student__division",
                "student_mark__exam_schedule",
                "student_mark__exam_schedule__subject",
                "changed_by",
            )
            .order_by("-created_at")[:25]
        )
        return {
            "programs": programs,
            "semesters": semesters,
            "divisions": divisions,
            "subjects": subjects,
            "students": students_qs,
            "selected_program": selected_program,
            "selected_semester": selected_semester,
            "selected_division": selected_division,
            "selected_subject": selected_subject,
            "selected_schedule": selected_schedule,
            "import_name": import_name,
            "recent_imports": recent_imports,
        }

    def get(self, request):
        preview = request.session.get(SESSION_KEY)
        selected_division = None
        if preview and preview.get("division_id"):
            selected_division = (
                Division.objects.select_related("semester", "semester__program")
                .filter(id=preview["division_id"])
                .first()
            )
        ctx = self._base_context(selected_division=selected_division)
        ctx["preview"] = preview
        return render(request, self.template_name, ctx)

    def post(self, request):
        action = (request.POST.get("action") or "extract").strip().lower()

        if action == "cancel":
            request.session.pop(SESSION_KEY, None)
            messages.info(request, "PDF import preview cleared.")
            return redirect("staff:marks_import_pdf")

        if action == "confirm":
            return self._handle_confirm(request)

        return self._handle_extract(request)

    def _handle_extract(self, request):
        program_id = (request.POST.get("program") or "").strip()
        semester_id = (request.POST.get("semester") or "").strip()
        division_id = (request.POST.get("division") or "").strip()
        subject_id = (request.POST.get("subject") or "").strip()
        import_name = (request.POST.get("import_name") or "").strip()[:120]

        if not (program_id and semester_id and division_id):
            messages.error(
                request,
                "Programme, Semester, and Division are required.",
            )
            return redirect("staff:marks_import_pdf")

        program = get_object_or_404(Program, id=program_id)
        semester = get_object_or_404(Semester, id=semester_id, program=program)
        division = get_object_or_404(
            Division.objects.select_related("semester", "semester__program"),
            id=division_id,
            semester=semester,
        )
        subject = get_object_or_404(Subject, id=subject_id, program=program) if subject_id else None

        if not import_name:
            subj_part = f" - {subject.code}" if subject else ""
            import_name = f"{program.code} Sem {semester.number} Div {division.name}{subj_part}"

        exam_schedule = (
            ExamSchedule.objects.select_related("examination", "examination__semester", "subject")
            .filter(examination__semester=semester, subject=subject)
            .order_by("-exam_date")
            .first()
            if subject
            else None
        )

        uploaded_file = request.FILES.get("pdf_file")
        err = validate_pdf_upload(uploaded_file)
        if err:
            messages.error(request, err)
            ctx = self._base_context(
                selected_program=program,
                selected_semester=semester,
                selected_division=division,
                selected_subject=subject,
                selected_schedule=exam_schedule,
                import_name=import_name,
            )
            return render(request, self.template_name, ctx)

        raw_rows, warnings = extract_raw_rows_from_pdf(uploaded_file)
        if subject and not exam_schedule:
            warnings.append(
                f"No existing exam schedule found for {program.code} Semester {semester.number} — {subject.code}. "
                "You can select another subject in the preview below before confirming."
            )
        preview_rows = match_and_validate_rows(raw_rows, exam_schedule, division=division) if raw_rows else []

        preview_payload = {
            "program_id": str(program.id),
            "semester_id": str(semester.id),
            "division_id": str(division.id),
            "subject_id": str(subject.id) if subject else "",
            "exam_schedule_id": str(exam_schedule.id) if exam_schedule else "",
            "division_label": f"{program.code} Sem {semester.number} • Div {division.name}",
            "import_name": import_name,
            "source_filename": uploaded_file.name,
            "max_marks": str(exam_schedule.max_marks) if exam_schedule else "",
            "warnings": warnings,
            "rows": preview_rows,
            "total_rows": len(preview_rows),
            "valid_rows": sum(1 for r in preview_rows if not r["has_blocking_error"]),
            "error_rows": sum(1 for r in preview_rows if r["has_blocking_error"]),
        }
        request.session[SESSION_KEY] = preview_payload
        request.session.modified = True

        ctx = self._base_context(
            selected_program=program,
            selected_semester=semester,
            selected_division=division,
            selected_subject=subject,
            selected_schedule=exam_schedule,
            import_name=import_name,
        )
        ctx["preview"] = preview_payload
        return render(request, self.template_name, ctx)

    def _handle_confirm(self, request):
        division_id = (request.POST.get("division") or "").strip()
        subject_id = (request.POST.get("subject") or "").strip()
        import_name = (request.POST.get("import_name") or "").strip()[:120]
        source_filename = (request.POST.get("source_filename") or "uploaded.pdf").strip()[:180]
        overwrite_existing = request.POST.get("overwrite_existing") == "on"

        if not division_id:
            messages.error(request, "Division is required to confirm PDF marks import.")
            return redirect("staff:marks_import_pdf")
        if not subject_id:
            messages.error(request, "Please select a Subject inside the preview before confirming import.")
            return redirect("staff:marks_import_pdf")

        division = get_object_or_404(
            Division.objects.select_related("semester", "semester__program"),
            id=division_id,
        )
        semester = division.semester
        program = semester.program
        subject = get_object_or_404(Subject, id=subject_id, program=program)

        if not import_name:
            import_name = f"{program.code} Sem {semester.number} Div {division.name} - {subject.code}"

        exam_schedule = (
            ExamSchedule.objects.select_related("examination", "examination__semester", "subject")
            .filter(examination__semester=semester, subject=subject)
            .order_by("-exam_date")
            .first()
        )
        if not exam_schedule:
            messages.error(
                request,
                f"No existing exam schedule found for {program.code} Semester {semester.number} — {subject.code}. "
                "Please create an exam schedule first so maximum marks are defined.",
            )
            return redirect("staff:marks_import_pdf")

        max_marks = Decimal(str(exam_schedule.max_marks or 100))

        try:
            row_count = int(request.POST.get("row_count") or 0)
        except ValueError:
            row_count = 0

        created_count = 0
        updated_count = 0
        skipped_count = 0
        errors: list[str] = []
        seen_student_ids: set[str] = set()

        with transaction.atomic():
            for i in range(row_count):
                if request.POST.get(f"include_{i}") != "on":
                    skipped_count += 1
                    continue

                student_id = (request.POST.get(f"student_id_{i}") or "").strip()
                raw_marks = (request.POST.get(f"marks_{i}") or "").strip()
                is_absent = request.POST.get(f"absent_{i}") == "on"
                remarks = (request.POST.get(f"remarks_{i}") or "").strip()[:255]

                if not student_id:
                    errors.append(f"Row {i + 1}: No student selected.")
                    continue
                if student_id in seen_student_ids:
                    errors.append(f"Row {i + 1}: Duplicate student in submission.")
                    continue
                seen_student_ids.add(student_id)

                student_qs = StudentProfile.objects.filter(division=division)
                try:
                    student = student_qs.filter(id=student_id).first()
                except Exception:
                    student = None
                if not student:
                    errors.append(f"Row {i + 1}: Selected student is not assigned to Division {division.name}.")
                    continue

                if is_absent:
                    marks_val = Decimal("0.00")
                else:
                    try:
                        marks_val = Decimal(raw_marks)
                    except (InvalidOperation, ValueError):
                        errors.append(f"Row {i + 1}: Invalid marks value '{raw_marks}'.")
                        continue
                    if marks_val < Decimal("0") or marks_val > max_marks:
                        errors.append(
                            f"Row {i + 1}: Marks {marks_val} must be between 0 and {max_marks}."
                        )
                        continue

                existing = StudentMark.objects.filter(
                    exam_schedule=exam_schedule, student=student
                ).first()
                label_part = f"{import_name} | " if import_name else ""
                reason = (
                    f"Imported from PDF: {source_filename} | {label_part}"
                    f"{division.semester.program.code} Sem {division.semester.number} Div {division.name} - {exam_schedule.subject.code}"
                )[:500]

                if existing:
                    if not overwrite_existing:
                        skipped_count += 1
                        continue
                    old_marks = existing.marks_obtained
                    old_status = existing.status
                    existing.marks_obtained = marks_val
                    existing.is_absent = is_absent
                    existing.remarks = remarks or existing.remarks
                    existing.entered_by = request.user
                    existing.save(
                        update_fields=["marks_obtained", "is_absent", "remarks", "entered_by", "updated_at"]
                    )
                    MarksAuditLog.objects.create(
                        student_mark=existing,
                        action=MarksAuditLog.Action.UPDATED,
                        old_marks=old_marks,
                        new_marks=marks_val,
                        old_status=old_status,
                        new_status=existing.status,
                        changed_by=request.user,
                        reason=reason,
                    )
                    updated_count += 1
                else:
                    mark = StudentMark.objects.create(
                        exam_schedule=exam_schedule,
                        student=student,
                        marks_obtained=marks_val,
                        is_absent=is_absent,
                        remarks=remarks,
                        status=StudentMark.Status.DRAFT,
                        entered_by=request.user,
                    )
                    MarksAuditLog.objects.create(
                        student_mark=mark,
                        action=MarksAuditLog.Action.CREATED,
                        old_marks=None,
                        new_marks=marks_val,
                        old_status="",
                        new_status=mark.status,
                        changed_by=request.user,
                        reason=reason,
                    )
                    created_count += 1

        request.session.pop(SESSION_KEY, None)
        summary = (
            f"PDF import complete ({source_filename}): "
            f"{created_count} created, {updated_count} updated, {skipped_count} skipped."
        )
        if errors:
            messages.warning(request, f"{summary} {len(errors)} row(s) had errors: " + "; ".join(errors[:5]))
        else:
            messages.success(request, summary)
        return redirect("staff:marks_manage")
