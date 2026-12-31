"""
Academic Examinations, Marks Entry, Independent Teacher Publication,
Student Results, Audit History, and Marksheet PDF Service.
"""

from decimal import Decimal, InvalidOperation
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

        if user.role != User.Role.STAFF:
            raise PermissionDenied("Only staff can enter or edit marks.")

        if student.division.semester_id != schedule.examination.semester_id:
            raise ValidationError(
                {"student": "Student does not belong to this examination's semester."}
            )

        try:
            dec_marks = Decimal("0.00") if is_absent else Decimal(str(marks_obtained))
        except (InvalidOperation, ValueError, TypeError):
            raise ValidationError({"marks_obtained": "Marks must be a valid decimal number."})
        if dec_marks < Decimal("0.00") or dec_marks > Decimal(str(schedule.max_marks)):
            raise ValidationError(
                {"marks_obtained": f"Marks must be between 0 and {schedule.max_marks}."}
            )

        existing = StudentMark.objects.filter(exam_schedule=schedule, student=student).first()
        if existing:
            old_marks = existing.marks_obtained
            old_absent = existing.is_absent
            old_remarks = existing.remarks
            old_status = existing.status
            new_absent = bool(is_absent)
            new_remarks = (remarks or "").strip()

            # Skip no-op updates so duplicate unchanged UPDATED audit logs are not created
            if old_marks == dec_marks and old_absent == new_absent and old_remarks == new_remarks:
                return existing

            existing.marks_obtained = dec_marks
            existing.is_absent = new_absent
            existing.remarks = new_remarks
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

        if user.role != User.Role.STAFF:
            raise PermissionDenied("Only staff can publish marks.")

        now = timezone.now()
        to_publish = list(marks_qs)
        created_notifications = []

        from django.db import transaction
        from academics.models import Notification
        from academics.services.fcm_service import FCMService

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

            # Notify only the respective student; never include marks in push payload.
            recipient_user = getattr(m.student, "user", None)
            if recipient_user and getattr(recipient_user, "is_active", False):
                notif_title = "Result Published"
                notif_message = (
                    f"Your result for {schedule.subject.name} "
                    f"({schedule.examination.name}) is now published."
                )
                already_sent = Notification.objects.filter(
                    recipient=recipient_user,
                    notification_type="RESULT_PUBLISHED",
                    title=notif_title,
                    message=notif_message,
                ).exists()
                if not already_sent:
                    created_notifications.append(
                        Notification.objects.create(
                            recipient=recipient_user,
                            title=notif_title,
                            message=notif_message,
                            notification_type="RESULT_PUBLISHED",
                        )
                    )

        if created_notifications:
            transaction.on_commit(
                lambda: FCMService.dispatch_notifications_push(created_notifications)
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

        # Load centralized CollegeProfile gracefully (never invent institution details)
        from accounts.models import CollegeProfile
        college = CollegeProfile.objects.filter(pk=1).first()
        header_lines = []
        if college and college.official_name:
            header_lines.append(college.official_name.upper())
        else:
            header_lines.append("SMART-TIME AI - OFFICIAL MARKSHEET")
        if college:
            meta_parts = []
            if college.university_name:
                meta_parts.append(college.university_name)
            if college.college_code:
                meta_parts.append(f"Code: {college.college_code}")
            if meta_parts:
                header_lines.append(" | ".join(meta_parts))
            if college.address:
                header_lines.append(college.address.replace("\n", ", ")[:90])
            contact_parts = []
            if college.contact_number:
                contact_parts.append(college.contact_number)
            if college.official_email:
                contact_parts.append(college.official_email)
            if contact_parts:
                header_lines.append(" | ".join(contact_parts))
            if college.accreditation_details:
                header_lines.append(college.accreditation_details)

        lines = header_lines + [
            "OFFICIAL MARKSHEET",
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
        if college and college.principal_name:
            lines.append(f"Principal / Director: {college.principal_name}")
        if college and college.marksheet_footer:
            lines.append(college.marksheet_footer.replace("\n", " ")[:110])

        # Build professional A4 portrait (595 x 842 pt) vector PDF 1.4 document
        def _esc(txt: Any) -> str:
            s = str(txt if txt is not None else "")
            return s.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")

        def _text(ops, x, y, txt, font="F1", size=9, r_c=0.1, g_c=0.1, b_c=0.12):
            ops.append(f"{r_c:.2f} {g_c:.2f} {b_c:.2f} rg")
            ops.append(f"BT /{font} {size} Tf 1 0 0 1 {x:.1f} {y:.1f} Tm ({_esc(txt)}) Tj ET")

        def _line(ops, x1, y1, x2, y2, w=0.6, r_c=0.75, g_c=0.78, b_c=0.84):
            ops.append(f"{w:.2f} w {r_c:.2f} {g_c:.2f} {b_c:.2f} RG {x1:.1f} {y1:.1f} m {x2:.1f} {y2:.1f} l S")

        def _rect(ops, x, y, w, h, fill=None, stroke=None, lw=0.6):
            if fill:
                ops.append(f"{fill[0]:.2f} {fill[1]:.2f} {fill[2]:.2f} rg {x:.1f} {y:.1f} {w:.1f} {h:.1f} re f")
            if stroke:
                ops.append(f"{lw:.2f} w {stroke[0]:.2f} {stroke[1]:.2f} {stroke[2]:.2f} RG {x:.1f} {y:.1f} {w:.1f} {h:.1f} re S")

        ops = []
        # Subtle double border frame on A4 portrait
        _rect(ops, 24, 24, 547, 794, stroke=(0.24, 0.27, 0.45), lw=1.2)
        _rect(ops, 28, 28, 539, 786, stroke=(0.80, 0.82, 0.88), lw=0.5)

        # Header banner
        y = 782
        title_txt = (college.official_name.upper() if (college and college.official_name) else "OFFICIAL MARKSHEET")
        _text(ops, 42, y, title_txt[:68], font="F2", size=14, r_c=0.11, g_c=0.13, b_c=0.35)
        y -= 14
        for extra in header_lines[1:]:
            _text(ops, 42, y, extra[:92], font="F1", size=8.5, r_c=0.35, g_c=0.38, b_c=0.45)
            y -= 12

        _line(ops, 42, y, 553, y, w=1.0, r_c=0.24, g_c=0.27, b_c=0.55)
        y -= 18

        # Statement of Marks heading bar
        _rect(ops, 42, y - 6, 511, 22, fill=(0.94, 0.95, 0.99), stroke=(0.80, 0.82, 0.92), lw=0.6)
        _text(ops, 225, y + 2, "STATEMENT OF MARKS", font="F2", size=11, r_c=0.16, g_c=0.18, b_c=0.45)
        y -= 28

        # Two-column Student & Examination Details box
        box_h = 68
        _rect(ops, 42, y - box_h + 12, 511, box_h, stroke=(0.82, 0.84, 0.89), lw=0.6)
        _text(ops, 52, y - 2, f"Student Name:  {student_name[:34]}", font="F2", size=9)
        _text(ops, 52, y - 16, f"Student Code:  {student.student_code}", font="F1", size=9)
        _text(ops, 52, y - 30, f"Roll Number:   {student.roll_number}", font="F1", size=9)
        _text(ops, 52, y - 44, f"Division:      {student.division.name}", font="F1", size=9)

        _text(ops, 308, y - 2, f"Examination:   {r['examination_name'][:28]}", font="F2", size=9)
        _text(ops, 308, y - 16, f"Exam Type:     {r['exam_type']}", font="F1", size=9)
        _text(ops, 308, y - 30, f"Semester:      {r['semester_number']}  |  AY: {r['academic_year']}", font="F1", size=9)
        result_ref = str(examination_id)[:8].upper()
        _text(ops, 308, y - 44, f"Result Ref:    {result_ref}", font="F1", size=8.5, r_c=0.35, g_c=0.38, b_c=0.45)
        y -= box_h + 12

        # Subject-wise Marks Table Header
        _rect(ops, 42, y - 6, 511, 20, fill=(0.18, 0.21, 0.42))
        _text(ops, 48, y + 1, "CODE", font="F2", size=8, r_c=1, g_c=1, b_c=1)
        _text(ops, 118, y + 1, "SUBJECT NAME", font="F2", size=8, r_c=1, g_c=1, b_c=1)
        _text(ops, 325, y + 1, "PASS", font="F2", size=8, r_c=1, g_c=1, b_c=1)
        _text(ops, 378, y + 1, "OBTAINED / MAX", font="F2", size=8, r_c=1, g_c=1, b_c=1)
        _text(ops, 468, y + 1, "GRADE", font="F2", size=8, r_c=1, g_c=1, b_c=1)
        _text(ops, 510, y + 1, "STATUS", font="F2", size=8, r_c=1, g_c=1, b_c=1)
        y -= 22

        # Table rows
        for idx, s in enumerate(r["subjects"]):
            if y < 130:
                break
            if idx % 2 == 1:
                _rect(ops, 42, y - 5, 511, 18, fill=(0.97, 0.98, 0.99))
            marks_str = "AB" if s["is_absent"] else f"{s['marks_obtained']:.1f}/{s['max_marks']:.0f}"
            status_str = "PASS" if s["is_pass"] else "FAIL"
            st_col = (0.06, 0.45, 0.25) if s["is_pass"] else (0.72, 0.12, 0.16)
            _text(ops, 48, y + 1, s["subject_code"][:11], font="F2", size=8.5)
            _text(ops, 118, y + 1, s["subject_name"][:34], font="F1", size=8.5)
            _text(ops, 325, y + 1, f"{s['passing_marks']:.0f}", font="F1", size=8.5)
            _text(ops, 378, y + 1, marks_str, font="F2", size=8.5)
            _text(ops, 474, y + 1, s["grade"], font="F2", size=8.5)
            _text(ops, 510, y + 1, status_str, font="F2", size=8.5, r_c=st_col[0], g_c=st_col[1], b_c=st_col[2])
            _line(ops, 42, y - 5, 553, y - 5, w=0.4, r_c=0.86, g_c=0.88, b_c=0.92)
            y -= 18

        y -= 12
        # Summary box
        _rect(ops, 42, y - 24, 511, 32, fill=(0.95, 0.96, 0.98), stroke=(0.75, 0.78, 0.86), lw=0.7)
        res_col = (0.06, 0.45, 0.25) if r["result_status"] == "PASS" else (0.72, 0.12, 0.16)
        _text(ops, 54, y - 10, f"Grand Total: {r['total_obtained']:.1f} / {r['total_max']:.0f}", font="F2", size=10)
        _text(ops, 255, y - 10, f"Percentage: {r['percentage']}%", font="F2", size=10)
        _text(ops, 430, y - 10, f"Result: {r['result_status']}", font="F2", size=10, r_c=res_col[0], g_c=res_col[1], b_c=res_col[2])

        # Authorized signature & footer
        _line(ops, 385, 92, 540, 92, w=0.7, r_c=0.45, g_c=0.48, b_c=0.55)
        sig_label = f"Principal / Director: {college.principal_name}" if (college and college.principal_name) else "Authorized Signatory"
        _text(ops, 385, 80, sig_label[:38], font="F2", size=8, r_c=0.25, g_c=0.28, b_c=0.35)

        pub_date = timezone.localdate().strftime("%d %b %Y")
        _text(ops, 42, 80, f"Issued: {pub_date}  |  Digitally generated document", font="F1", size=7.5, r_c=0.45, g_c=0.48, b_c=0.55)
        if college and college.marksheet_footer:
            _text(ops, 42, 62, college.marksheet_footer.replace("\n", " ")[:105], font="F1", size=7.5, r_c=0.45, g_c=0.48, b_c=0.55)

        stream_bytes = "\n".join(ops).encode("latin-1", errors="replace")

        objs = [
            b"1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n",
            b"2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 >> endobj\n",
            b"3 0 obj << /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Contents 4 0 R /Resources << /Font << /F1 5 0 R /F2 6 0 R >> >> >> endobj\n",
            f"4 0 obj << /Length {len(stream_bytes)} >>\nstream\n".encode("ascii") + stream_bytes + b"\nendstream endobj\n",
            b"5 0 obj << /Type /Font /Subtype /Type1 /BaseFont /Helvetica >> endobj\n",
            b"6 0 obj << /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold >> endobj\n",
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
