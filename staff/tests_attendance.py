import uuid
from datetime import date, time

from django.test import TestCase
from django.urls import reverse

from academics.models import (
    AttendanceRecord,
    AttendanceSession,
    Division,
    Program,
    Semester,
    Subject,
    Timetable,
    TimetableSlot,
)
from accounts.models import StudentProfile, TeacherProfile, User


class StaffAttendanceDashboardTests(TestCase):
    """Tests for read-only Staff Attendance Management dashboard and detail views."""

    def setUp(self):
        self.staff_user = User.objects.create_user(
            username="staff_att_test",
            email="staff_att@example.com",
            password="StrongPassword123!",
            role=User.Role.STAFF,
        )
        self.teacher_user = User.objects.create_user(
            username="teacher_att_test",
            email="teacher_att@example.com",
            password="StrongPassword123!",
            role=User.Role.TEACHER,
            first_name="Ananya",
            last_name="Deshmukh",
        )
        self.student_user_1 = User.objects.create_user(
            username="student_att_1",
            email="student_att1@example.com",
            password="StrongPassword123!",
            role=User.Role.STUDENT,
            first_name="Aarav",
            last_name="Sharma",
        )
        self.student_user_2 = User.objects.create_user(
            username="student_att_2",
            email="student_att2@example.com",
            password="StrongPassword123!",
            role=User.Role.STUDENT,
            first_name="Priya",
            last_name="Patel",
        )

        self.program = Program.objects.create(code="MCA", name="Master of Computer Applications")
        self.semester = Semester.objects.create(
            program=self.program,
            number=1,
            academic_year="2026-2027",
        )
        self.division_a = Division.objects.create(semester=self.semester, name="A")
        self.division_b = Division.objects.create(semester=self.semester, name="B")
        self.subject_1 = Subject.objects.create(
            program=self.program,
            code="CS101",
            name="Data Structures",
            type=Subject.Type.LECTURE,
        )
        self.subject_2 = Subject.objects.create(
            program=self.program,
            code="CS102",
            name="Operating Systems",
            type=Subject.Type.LECTURE,
        )
        self.teacher = TeacherProfile.objects.create(
            user=self.teacher_user,
            employee_code="EMP-ATT-01",
        )
        self.student_1 = StudentProfile.objects.create(
            user=self.student_user_1,
            student_code="STU-ATT-01",
            division=self.division_a,
            roll_number="101",
            admission_year=2025,
        )
        self.student_2 = StudentProfile.objects.create(
            user=self.student_user_2,
            student_code="STU-ATT-02",
            division=self.division_a,
            roll_number="102",
            admission_year=2025,
        )

        self.timetable = Timetable.objects.create(
            semester=self.semester,
            version=1,
            status=Timetable.Status.PUBLISHED,
        )
        self.slot_1 = TimetableSlot.objects.create(
            timetable=self.timetable,
            division=self.division_a,
            subject=self.subject_1,
            teacher=self.teacher,
            day=TimetableSlot.Day.MONDAY,
            start_time=time(9, 0),
            end_time=time(10, 0),
            session_type=TimetableSlot.SessionType.LECTURE,
        )
        self.slot_2 = TimetableSlot.objects.create(
            timetable=self.timetable,
            division=self.division_b,
            subject=self.subject_2,
            teacher=self.teacher,
            day=TimetableSlot.Day.TUESDAY,
            start_time=time(10, 0),
            end_time=time(11, 0),
            session_type=TimetableSlot.SessionType.LECTURE,
        )

        self.target_date = date(2027, 1, 2)
        self.session_1 = AttendanceSession.objects.create(
            timetable_slot=self.slot_1,
            date=self.target_date,
            submitted_by=self.teacher_user,
            present_count=1,
            absent_count=1,
        )
        AttendanceRecord.objects.create(
            session=self.session_1,
            student=self.student_1,
            status=AttendanceRecord.Status.PRESENT,
        )
        AttendanceRecord.objects.create(
            session=self.session_1,
            student=self.student_2,
            status=AttendanceRecord.Status.ABSENT,
        )

        self.dashboard_url = reverse("staff:attendance_dashboard")
        self.detail_url = reverse("staff:attendance_detail", kwargs={"id": self.session_1.id})

    def test_unauthenticated_redirects_to_login(self):
        resp = self.client.get(self.dashboard_url)
        self.assertEqual(resp.status_code, 302)
        self.assertIn(reverse("staff:login"), resp.url)

        resp_detail = self.client.get(self.detail_url)
        self.assertEqual(resp_detail.status_code, 302)
        self.assertIn(reverse("staff:login"), resp_detail.url)

    def test_teacher_access_denied(self):
        self.client.force_login(self.teacher_user)
        self.assertEqual(self.client.get(self.dashboard_url).status_code, 403)
        self.assertEqual(self.client.get(self.detail_url).status_code, 403)

    def test_student_access_denied(self):
        self.client.force_login(self.student_user_1)
        self.assertEqual(self.client.get(self.dashboard_url).status_code, 403)
        self.assertEqual(self.client.get(self.detail_url).status_code, 403)

    def test_staff_dashboard_and_percentage_calculation(self):
        self.client.force_login(self.staff_user)
        resp = self.client.get(self.dashboard_url, {"date": self.target_date.isoformat()})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.context["overview_sessions"], 1)
        self.assertEqual(resp.context["overview_present"], 1)
        self.assertEqual(resp.context["overview_absent"], 1)
        self.assertEqual(resp.context["overview_percentage"], 50.0)
        self.assertEqual(resp.context["submitted_teachers_count"], 1)
        self.assertEqual(len(resp.context["page_obj"]), 1)

    def test_filters_date_teacher_division_subject(self):
        self.client.force_login(self.staff_user)
        resp = self.client.get(
            self.dashboard_url,
            {
                "date": self.target_date.isoformat(),
                "teacher": str(self.teacher.id),
                "division": str(self.division_a.id),
                "subject": str(self.subject_1.id),
            },
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.context["page_obj"].paginator.count, 1)

        # Non-matching division filter returns empty
        resp_empty = self.client.get(
            self.dashboard_url,
            {"division": str(self.division_b.id)},
        )
        self.assertEqual(resp_empty.status_code, 200)
        self.assertEqual(resp_empty.context["page_obj"].paginator.count, 0)

    def test_invalid_filter_values_handled_gracefully(self):
        self.client.force_login(self.staff_user)
        resp = self.client.get(
            self.dashboard_url,
            {
                "date": "not-a-date",
                "month": "invalid-month",
                "teacher": "bad-uuid",
                "program": "bad-uuid",
                "division": "bad-uuid",
                "subject": "bad-uuid",
            },
        )
        self.assertEqual(resp.status_code, 200)

    def test_staff_detail_view_and_404(self):
        self.client.force_login(self.staff_user)
        resp = self.client.get(self.detail_url)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.context["total_students"], 2)
        self.assertEqual(resp.context["percentage"], 50.0)
        self.assertEqual(len(resp.context["records"]), 2)

        missing_url = reverse("staff:attendance_detail", kwargs={"id": uuid.uuid4()})
        self.assertEqual(self.client.get(missing_url).status_code, 404)

    def test_empty_database_state(self):
        AttendanceRecord.objects.all().delete()
        AttendanceSession.objects.all().delete()
        self.client.force_login(self.staff_user)
        resp = self.client.get(self.dashboard_url)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.context["overview_sessions"], 0)
        self.assertEqual(resp.context["overview_percentage"], 0.0)
        self.assertEqual(resp.context["page_obj"].paginator.count, 0)
