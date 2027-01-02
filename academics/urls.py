from django.urls import path
from rest_framework.routers import DefaultRouter

from .attendance_views import (
    TeacherAttendanceSessionListView,
    TeacherAttendanceSubmitView,
    TeacherSlotStudentsView,
)
from .views import (
    ClassroomViewSet,
    ConstraintGenerateTimetableView,
    ConstraintParseAndValidateView,
    DivisionViewSet,
    ExaminationViewSet,
    ExamScheduleViewSet,
    FCMDeviceRegisterView,
    FCMDeviceUnregisterView,
    IoTHeartbeatView,
    IoTOccupancyEventView,
    LaboratoryViewSet,
    NotificationViewSet,
    ProgramViewSet,
    ReschedulingConfirmView,
    ReschedulingSuggestionsView,
    SemesterViewSet,
    StaffDashboardView,
    StudentDashboardView,
    StudentMarkViewSet,
    StudentMarksheetPDFView,
    StudentResultsView,
    SubjectViewSet,
    SubstituteSuggestionsView,
    TeacherAcademicAssignmentsView,
    TeacherAvailabilityViewSet,
    TeacherDashboardView,
    TeacherLeaveViewSet,
    TeacherSubjectViewSet,
    TeacherSubstitutionViewSet,
    TimetableChangeLogViewSet,
    TimetableConflictViewSet,
    TimetableSlotViewSet,
    TimetableViewSet,
)

app_name = "academics"

router = DefaultRouter()
router.register("programs", ProgramViewSet, basename="program")
router.register("semesters", SemesterViewSet, basename="semester")
router.register("divisions", DivisionViewSet, basename="division")
router.register("subjects", SubjectViewSet, basename="subject")
router.register("teacher-subjects", TeacherSubjectViewSet, basename="teacher-subject")
router.register("teacher-availability", TeacherAvailabilityViewSet, basename="teacher-availability")
router.register("teacher-leaves", TeacherLeaveViewSet, basename="teacher-leave")
router.register("classrooms", ClassroomViewSet, basename="classroom")
router.register("laboratories", LaboratoryViewSet, basename="laboratory")
router.register("timetables", TimetableViewSet, basename="timetable")
router.register("timetable-slots", TimetableSlotViewSet, basename="timetable-slot")
router.register("timetable-conflicts", TimetableConflictViewSet, basename="timetable-conflict")
router.register("substitutions", TeacherSubstitutionViewSet, basename="substitution")
router.register("notifications", NotificationViewSet, basename="notification")
router.register("timetable-history", TimetableChangeLogViewSet, basename="timetable-history")
router.register("examinations", ExaminationViewSet, basename="examination")
router.register("exam-schedules", ExamScheduleViewSet, basename="exam-schedule")
router.register("marks", StudentMarkViewSet, basename="student-mark")

urlpatterns = [
    path(
        "constraints/parse-and-validate/",
        ConstraintParseAndValidateView.as_view(),
        name="constraint-parse-and-validate",
    ),
    path(
        "constraints/generate-timetable/",
        ConstraintGenerateTimetableView.as_view(),
        name="constraint-generate-timetable",
    ),
    path(
        "substitutions/suggestions/",
        SubstituteSuggestionsView.as_view(),
        name="substitute-suggestions",
    ),
    path(
        "rescheduling/suggestions/",
        ReschedulingSuggestionsView.as_view(),
        name="rescheduling-suggestions",
    ),
    path(
        "rescheduling/confirm/",
        ReschedulingConfirmView.as_view(),
        name="rescheduling-confirm",
    ),
    path(
        "staff/dashboard/",
        StaffDashboardView.as_view(),
        name="staff-dashboard",
    ),
    path(
        "teacher/dashboard/",
        TeacherDashboardView.as_view(),
        name="teacher-dashboard",
    ),
    path(
        "student/dashboard/",
        StudentDashboardView.as_view(),
        name="student-dashboard",
    ),
    path(
        "teacher/assignments/",
        TeacherAcademicAssignmentsView.as_view(),
        name="teacher-assignments",
    ),
    path(
        "student/results/",
        StudentResultsView.as_view(),
        name="student-results",
    ),
    path(
        "student/marksheets/<uuid:examination_id>/pdf/",
        StudentMarksheetPDFView.as_view(),
        name="student-marksheet-pdf",
    ),
    path(
        "notifications/devices/",
        FCMDeviceRegisterView.as_view(),
        name="fcm-device-register",
    ),
    path(
        "notifications/devices/unregister/",
        FCMDeviceUnregisterView.as_view(),
        name="fcm-device-unregister",
    ),
    path(
        "teacher/attendance/slots/<uuid:slot_id>/students/",
        TeacherSlotStudentsView.as_view(),
        name="teacher-attendance-slot-students",
    ),
    path(
        "teacher/attendance/submit/",
        TeacherAttendanceSubmitView.as_view(),
        name="teacher-attendance-submit",
    ),
    path(
        "teacher/attendance/sessions/",
        TeacherAttendanceSessionListView.as_view(),
        name="teacher-attendance-sessions",
    ),
    path(
        "iot/heartbeat/",
        IoTHeartbeatView.as_view(),
        name="iot-heartbeat",
    ),
    path(
        "iot/occupancy/",
        IoTOccupancyEventView.as_view(),
        name="iot-occupancy",
    ),
] + router.urls



