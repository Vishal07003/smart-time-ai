from datetime import date as date_cls

from django.db import IntegrityError, transaction
from django.utils import timezone
from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.models import StudentProfile, User
from accounts.permissions import IsTeacherRole

from .models import AttendanceRecord, AttendanceSession, Notification, TimetableSlot
from .services.fcm_service import FCMService

 
class TeacherSlotStudentsView(APIView):
    """
    GET /api/v1/teacher/attendance/slots/<uuid:slot_id>/students/?date=YYYY-MM-DD
    Returns enrolled students for the authenticated teacher's assigned timetable slot
    and whether attendance has already been submitted for that date.
    """

    permission_classes = [IsAuthenticated, IsTeacherRole]

    def get(self, request, slot_id):
        slot = (
            TimetableSlot.objects.select_related(
                "subject",
                "division",
                "division__semester",
                "teacher",
                "teacher__user",
            )
            .filter(id=slot_id)
            .first()
        )
        if not slot:
            return Response({"detail": "Timetable slot not found."}, status=status.HTTP_404_NOT_FOUND)

        if not slot.teacher or slot.teacher.user_id != request.user.id:
            return Response(
                {"detail": "You can only access students for your own assigned timetable slots."},
                status=status.HTTP_403_FORBIDDEN,
            )

        target_date_str = request.query_params.get("date")
        if target_date_str:
            try:
                target_date = date_cls.fromisoformat(target_date_str)
            except ValueError:
                return Response(
                    {"detail": "Invalid date format. Use YYYY-MM-DD."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
        else:
            target_date = timezone.localdate()

        existing_session = AttendanceSession.objects.filter(
            timetable_slot=slot,
            date=target_date,
        ).first()

        students_qs = (
            StudentProfile.objects.filter(division=slot.division, user__is_active=True)
            .select_related("user")
            .order_by("roll_number", "student_code")
        )
        students = [
            {
                "id": str(s.id),
                "student_code": s.student_code,
                "roll_number": s.roll_number,
                "full_name": (
                    f"{s.user.first_name} {s.user.last_name}".strip()
                    if s.user
                    else s.student_code
                ),
            }
            for s in students_qs
        ]

        return Response(
            {
                "slot": {
                    "id": str(slot.id),
                    "subject_name": slot.subject.name if slot.subject else "",
                    "division_name": slot.division.name if slot.division else "",
                    "start_time": str(slot.start_time),
                    "end_time": str(slot.end_time),
                },
                "date": str(target_date),
                "already_submitted": existing_session is not None,
                "session_id": str(existing_session.id) if existing_session else None,
                "students": students,
            },
            status=status.HTTP_200_OK,
        )


class TeacherAttendanceSubmitView(APIView):
    """
    POST /api/v1/teacher/attendance/submit/
    Body: { "timetable_slot": "<uuid>", "date": "YYYY-MM-DD", "records": [{ "student": "<uuid>", "status": "PRESENT|ABSENT" }] }
    Immutable once submitted. One session per (timetable_slot, date).
    """

    permission_classes = [IsAuthenticated, IsTeacherRole]

    def post(self, request):
        slot_id = request.data.get("timetable_slot")
        date_str = request.data.get("date")
        records_data = request.data.get("records")

        if not slot_id or not isinstance(records_data, list):
            return Response(
                {"detail": "timetable_slot and records list are required."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        slot = (
            TimetableSlot.objects.select_related("subject", "division", "teacher", "teacher__user")
            .filter(id=slot_id)
            .first()
        )
        if not slot:
            return Response({"detail": "Timetable slot not found."}, status=status.HTTP_404_NOT_FOUND)

        if not slot.teacher or slot.teacher.user_id != request.user.id:
            return Response(
                {"detail": "You can only submit attendance for your own assigned timetable slots."},
                status=status.HTTP_403_FORBIDDEN,
            )

        if date_str:
            try:
                target_date = date_cls.fromisoformat(str(date_str))
            except ValueError:
                return Response(
                    {"detail": "Invalid date format. Use YYYY-MM-DD."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
        else:
            target_date = timezone.localdate()

        eligible_ids = set(
            str(s_id)
            for s_id in StudentProfile.objects.filter(
                division=slot.division,
                user__is_active=True,
            ).values_list("id", flat=True)
        )

        valid_statuses = {AttendanceRecord.Status.PRESENT, AttendanceRecord.Status.ABSENT}
        seen_ids = set()
        cleaned_records = []
        for entry in records_data:
            if not isinstance(entry, dict):
                return Response({"detail": "Each record must be an object."}, status=status.HTTP_400_BAD_REQUEST)
            sid = str(entry.get("student") or "")
            st = str(entry.get("status") or "").upper()
            if st not in valid_statuses:
                return Response(
                    {"detail": f"Invalid attendance status: {st}. Use PRESENT or ABSENT."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            if sid not in eligible_ids:
                return Response(
                    {"detail": "One or more students do not belong to this slot's division."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            if sid in seen_ids:
                return Response(
                    {"detail": "Duplicate student entry in attendance submission."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            seen_ids.add(sid)
            cleaned_records.append((sid, st))

        if seen_ids != eligible_ids:
            return Response(
                {"detail": "Every active enrolled student in this division must be marked PRESENT or ABSENT."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        present_count = sum(1 for _, st in cleaned_records if st == AttendanceRecord.Status.PRESENT)
        absent_count = sum(1 for _, st in cleaned_records if st == AttendanceRecord.Status.ABSENT)

        try:
            with transaction.atomic():
                session = AttendanceSession.objects.create(
                    timetable_slot=slot,
                    date=target_date,
                    submitted_by=request.user,
                    present_count=present_count,
                    absent_count=absent_count,
                )
                AttendanceRecord.objects.bulk_create(
                    [
                        AttendanceRecord(session=session, student_id=sid, status=st)
                        for sid, st in cleaned_records
                    ]
                )

                staff_users = User.objects.filter(role=User.Role.STAFF, is_active=True)
                notif_title = "Attendance Submitted"
                subject_name = slot.subject.name if slot.subject else "Class"
                div_name = slot.division.name if slot.division else ""
                notif_msg = (
                    f"{request.user.get_full_name() or request.user.username} submitted "
                    f"attendance for {subject_name} (Div {div_name}) on {target_date}: "
                    f"{present_count} Present, {absent_count} Absent."
                )
                staff_notifs = [
                    Notification.objects.create(
                        recipient=staff_u,
                        title=notif_title,
                        message=notif_msg,
                        notification_type="ATTENDANCE_SUBMITTED",
                    )
                    for staff_u in staff_users
                ]
                if staff_notifs:
                    transaction.on_commit(
                        lambda: FCMService.dispatch_notifications_push(staff_notifs)
                    )
        except IntegrityError:
            return Response(
                {"detail": "Attendance has already been submitted for this slot and date."},
                status=status.HTTP_409_CONFLICT,
            )

        return Response(
            {
                "success": True,
                "session": {
                    "id": str(session.id),
                    "timetable_slot": str(slot.id),
                    "date": str(session.date),
                    "present_count": session.present_count,
                    "absent_count": session.absent_count,
                    "submitted_at": session.submitted_at.isoformat(),
                },
            },
            status=status.HTTP_201_CREATED,
        )


class TeacherAttendanceSessionListView(APIView):
    """
    GET /api/v1/teacher/attendance/sessions/
    Read-only list of submitted attendance sessions.
    Teachers see only their own submissions; Staff sees all sessions.
    """

    permission_classes = [IsAuthenticated]

    def get(self, request):
        qs = AttendanceSession.objects.select_related(
            "timetable_slot",
            "timetable_slot__subject",
            "timetable_slot__division",
            "submitted_by",
        )
        if request.user.role == User.Role.TEACHER:
            qs = qs.filter(submitted_by=request.user)
        elif request.user.role != User.Role.STAFF:
            return Response({"detail": "Permission denied."}, status=status.HTTP_403_FORBIDDEN)

        data = [
            {
                "id": str(s.id),
                "timetable_slot": str(s.timetable_slot_id),
                "subject_name": s.timetable_slot.subject.name if s.timetable_slot.subject else "",
                "division_name": s.timetable_slot.division.name if s.timetable_slot.division else "",
                "date": str(s.date),
                "present_count": s.present_count,
                "absent_count": s.absent_count,
                "submitted_at": s.submitted_at.isoformat(),
            }
            for s in qs[:50]
        ]
        return Response({"sessions": data}, status=status.HTTP_200_OK)
