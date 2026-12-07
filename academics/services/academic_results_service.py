"""
Academic Examinations, Marks Entry, Independent Teacher Publication,
Student Results, Audit History, and Marksheet PDF Service.
"""

from decimal import Decimal
from typing import Any, Dict, List, Optional
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.utils import timezone

from academics.models import (
    Division,
    Examination,
    ExamSchedule,
    MarksAuditLog,
    StudentMark,
    Subject,
    TeacherSubject,
    Timetable,
    TimetableSlot,
)
from accounts.models import StudentProfile, TeacherProfile, User


class AcademicResultsService:
    """Service for teacher marks management, student published results, and PDF marksheets."""

    @classmethod
    def get_teacher_assigned_subjects(cls, teacher: TeacherProfile) -> List[Subject]:
        return list(
            Subject.objects.filter(teacher_subjects__teacher=teacher)
            .select_related("program", "program__department")
            .distinct()
            .order_by("code")
        )

    @classmethod
    def is_teacher_authorized(
        cls, teacher: TeacherProfile, subject: Subject, division: Division
    ) -> bool:
        if not TeacherSubject.objects.filter(teacher=teacher, subject=subject).exists():
            return False

        published_slots_for_pair = TimetableSlot.objects.filter(
            timetable__status=Timetable.Status.PUBLISHED,
            subject=subject,
            division=division,
        )
        if published_slots_for_pair.exists():
            return published_slots_for_pair.filter(teacher=teacher).exists()

        return bool(
            division.semester_id
            and division.semester.program_id == subject.program_id
        )

    @classmethod
    def get_teacher_authorized_divisions(
        cls, teacher: TeacherProfile, subject: Optional[Subject] = None
    ) -> List[Division]:
        subjects = [subject] if subject else cls.get_teacher_assigned_subjects(teacher)
        if not subjects:
            return []
        program_ids = {s.program_id for s in subjects}
        candidates = list(
            Division.objects.filter(semester__program_id__in=program_ids)
            .select_related("semester", "semester__program")
            .order_by("semester__number", "name")
        )
        authorized: List[Division] = []
        for div in candidates:
            if subject:
                if cls.is_teacher_authorized(teacher, subject, div):
                    authorized.append(div)
            else:
                if any(cls.is_teacher_authorized(teacher, s, div) for s in subjects):
                    authorized.append(div)
        return authorized

    @classmethod
    @transaction.atomic
    def enter_or_update_mark(
        cls,
        user: User,
        exam_schedule_id: Any,
        student_id: Any,
        marks_obtained: Any,
        is_absent: bool = False,
        remarks: str = "",
        reason: str = "",
    ) -> StudentMark:
        try:
            schedule = ExamSchedule.objects.select_related(
                "examination", "subject", "examination__semester"
            ).get(id=exam_schedule_id)
        except (ExamSchedule.DoesNotExist, ValueError):
            raise ValidationError({"exam_schedule": "Exam schedule does not exist."})

        try:
            student = StudentProfile.objects.select_related("user", "division").get(id=student_id)
        except (StudentProfile.DoesNotExist, ValueError):
            raise ValidationError({"student": "Student does not exist."})

        if user.role == User.Role.TEACHER:
            if not hasattr(user, "teacher_profile"):
                raise PermissionDenied("Teacher profile not found.")
            if not cls.is_teacher_authorized(user.teacher_profile, schedule.subject, student.division):
                raise PermissionDenied(
                    "You are not authorized to enter marks for this subject and division."
                )
        elif user.role != User.Role.STAFF:
            raise PermissionDenied("Only teachers or staff can enter or edit marks.")

        if student.division.semester_id != schedule.examination.semester_id:
            raise ValidationError(
                {"student": "Student does not belong to this examination's semester."}
            )

        dec_marks = Decimal("0.00") if is_absent else Decimal(str(marks_obtained))
        if dec_marks < Decimal("0.00") or dec_marks > Decimal(str(schedule.max_marks)):
            raise ValidationError(
                {"marks_obtained": f"Marks must be between 0 and {schedule.max_marks}."}
            )

        existing = StudentMark.objects.filter(exam_schedule=schedule, student=student).first()
        if existing:
            old_marks = existing.marks_obtained
            old_status = existing.status
            existing.marks_obtained = dec_marks
            existing.is_absent = bool(is_absent)
            existing.remarks = (remarks or "").strip()
            existing.entered_by = user
            existing.save()
            MarksAuditLog.objects.create(
                student_mark=existing,
                action=MarksAuditLog.Action.UPDATED,
                old_marks=old_marks,
                new_marks=dec_marks,
                old_status=old_status,
                new_status=existing.status,
                changed_by=user,
                reason=reason or "Marks updated",
            )
            return existing

        mark = StudentMark.objects.create(
            exam_schedule=schedule,
            student=student,
            marks_obtained=dec_marks,
            is_absent=bool(is_absent),
            remarks=(remarks or "").strip(),
            status=StudentMark.Status.DRAFT,
            entered_by=user,
        )
        MarksAuditLog.objects.create(
            student_mark=mark,
            action=MarksAuditLog.Action.CREATED,
            old_marks=None,
            new_marks=dec_marks,
            old_status="",
            new_status=mark.status,
            changed_by=user,
            reason=reason or "Marks entered",
        )
        return mark

    @classmethod
    @transaction.atomic
    def publish_marks(
        cls,
        user: User,
        exam_schedule_id: Any,
        division_id: Optional[Any] = None,
    ) -> int:
        try:
            schedule = ExamSchedule.objects.select_related("subject", "examination").get(
                id=exam_schedule_id
            )
        except (ExamSchedule.DoesNotExist, ValueError):
            raise ValidationError({"exam_schedule": "Exam schedule does not exist."})

        marks_qs = StudentMark.objects.filter(
            exam_schedule=schedule, status=StudentMark.Status.DRAFT
        ).select_related("student", "student__division")

        if division_id:
            marks_qs = marks_qs.filter(student__division_id=division_id)

        if user.role == User.Role.TEACHER:
            if not hasattr(user, "teacher_profile"):
                raise PermissionDenied("Teacher profile not found.")
            teacher = user.teacher_profile
            if division_id:
                div = Division.objects.filter(id=division_id).first()
                if not div or not cls.is_teacher_authorized(teacher, schedule.subject, div):
                    raise PermissionDenied("Not authorized to publish marks for this division.")
            else:
                auth_divs = cls.get_teacher_authorized_divisions(teacher, subject=schedule.subject)
                marks_qs = marks_qs.filter(student__division__in=auth_divs)
        elif user.role != User.Role.STAFF:
            raise PermissionDenied("Only teachers or staff can publish marks.")

        now = timezone.now()
        to_publish = list(marks_qs)
        for m in to_publish:
            old_status = m.status
            m.status = StudentMark.Status.PUBLISHED
            m.published_by = user
            m.published_at = now
            m.save(update_fields=["status", "published_by", "published_at", "updated_at"])
            MarksAuditLog.objects.create(
                student_mark=m,
                action=MarksAuditLog.Action.PUBLISHED,
                old_marks=m.marks_obtained,
                new_marks=m.marks_obtained,
                old_status=old_status,
                new_status=StudentMark.Status.PUBLISHED,
                changed_by=user,
                reason="Result published",
            )
        return len(to_publish)

    @classmethod
    def get_student_published_results(cls, student: StudentProfile) -> List[Dict[str, Any]]:
        marks = list(
            StudentMark.objects.filter(
                student=student, status=StudentMark.Status.PUBLISHED
            )
            .select_related(
                "exam_schedule",
                "exam_schedule__examination",
                "exam_schedule__examination__semester",
                "exam_schedule__subject",
            )
            .order_by("-exam_schedule__examination__start_date", "exam_schedule__subject__code")
        )

        grouped: Dict[str, Dict[str, Any]] = {}
        for m in marks:
            exam = m.exam_schedule.examination
            eid = str(exam.id)
            if eid not in grouped:
                grouped[eid] = {
                    "examination_id": eid,
                    "examination_name": exam.name,
                    "exam_type": exam.exam_type,
                    "semester_number": exam.semester.number,
                    "academic_year": exam.academic_year,
                    "subjects": [],
                    "total_obtained": 0.0,
                    "total_max": 0.0,
                    "all_passed": True,
                }
            g = grouped[eid]
            obtained = 0.0 if m.is_absent else float(m.marks_obtained)
            max_m = float(m.exam_schedule.max_marks)
            g["total_obtained"] += obtained
            g["total_max"] += max_m
            if not m.is_pass:
                g["all_passed"] = False
            g["subjects"].append(
                {
                    "mark_id": str(m.id),
                    "subject_code": m.exam_schedule.subject.code,
                    "subject_name": m.exam_schedule.subject.name,
                    "marks_obtained": obtained,
                    "max_marks": max_m,
                    "passing_marks": float(m.exam_schedule.passing_marks),
                    "is_absent": m.is_absent,
                    "grade": m.grade,
                    "is_pass": m.is_pass,
                }
            )

        results = []
        for g in grouped.values():
            pct = round((g["total_obtained"] / g["total_max"]) * 100.0, 2) if g["total_max"] > 0 else 0.0
            g["percentage"] = pct
            g["result_status"] = "PASS" if g["all_passed"] and g["subjects"] else "FAIL"
            results.append(g)
        return results

    @classmethod
    def generate_marksheet_pdf(cls, student: StudentProfile, examination_id: Any) -> bytes:
        results = [
            r for r in cls.get_student_published_results(student)
            if r["examination_id"] == str(examination_id)
        ]
        if not results:
            raise ValidationError({"detail": "No published marksheet available for this examination."})

        r = results[0]
        student_name = student.user.get_full_name() or student.user.username
        lines = [
            "SMART-TIME AI - OFFICIAL MARKSHEET",
            f"Examination: {r['examination_name']} ({r['exam_type']})",
            f"Semester: {r['semester_number']} | Academic Year: {r['academic_year']}",
            f"Student: {student_name} | Code: {student.student_code} | Roll: {student.roll_number}",
            "-" * 72,
            f"{'Code':<12} {'Subject':<28} {'Marks':<12} {'Grade':<6} {'Status'}",
            "-" * 72,
        ]
        for s in r["subjects"]:
            marks_str = "AB" if s["is_absent"] else f"{s['marks_obtained']:.1f}/{s['max_marks']:.0f}"
            status_str = "PASS" if s["is_pass"] else "FAIL"
            lines.append(
                f"{s['subject_code'][:11]:<12} {s['subject_name'][:27]:<28} {marks_str:<12} {s['grade']:<6} {status_str}"
            )
        lines.extend(
            [
                "-" * 72,
                f"Total: {r['total_obtained']:.1f} / {r['total_max']:.0f} | Percentage: {r['percentage']}% | Result: {r['result_status']}",
            ]
        )

        # Build minimal valid PDF 1.4 document with Helvetica text
        def _esc(txt: str) -> str:
            return txt.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")

        text_ops = ["BT", "/F1 10 Tf", "40 760 Td", "14 TL"]
        for idx, line in enumerate(lines):
            if idx == 0:
                text_ops.append(f"({_esc(line)}) Tj")
            else:
                text_ops.append(f"T* ({_esc(line)}) Tj")
        text_ops.append("ET")
        stream_bytes = "\n".join(text_ops).encode("latin-1", errors="replace")

        objs = [
            b"1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n",
            b"2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 >> endobj\n",
            b"3 0 obj << /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >> endobj\n",
            f"4 0 obj << /Length {len(stream_bytes)} >>\nstream\n".encode("ascii") + stream_bytes + b"\nendstream endobj\n",
            b"5 0 obj << /Type /Font /Subtype /Type1 /BaseFont /Helvetica >> endobj\n",
        ]

        pdf = bytearray(b"%PDF-1.4\n")
        offsets = []
        for obj in objs:
            offsets.append(len(pdf))
            pdf.extend(obj)
        xref_pos = len(pdf)
        pdf.extend(f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode("ascii"))
        for off in offsets:
            pdf.extend(f"{off:010d} 00000 n \n".encode("ascii"))
        pdf.extend(
            f"trailer << /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode("ascii")
        )
        return bytes(pdf)
