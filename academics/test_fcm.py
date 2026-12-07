import io
import json
import os
import urllib.error
from unittest.mock import MagicMock, patch
from django.contrib.auth import get_user_model
from rest_framework import status
from rest_framework.test import APITestCase

from academics.models import FCMDevice, Notification
from academics.services.fcm_service import FCMService

User = get_user_model()


class FCMNotificationBackendTests(APITestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username="student_raj",
            email="raj@smarttime.edu",
            password="Password123!",
            role=User.Role.STUDENT,
        )
        self.other_user = User.objects.create_user(
            username="student_priya",
            email="priya@smarttime.edu",
            password="Password123!",
            role=User.Role.STUDENT,
        )
        self.register_url = "/api/v1/notifications/devices/"
        self.unregister_url = "/api/v1/notifications/devices/unregister/"

    def test_01_unauthenticated_cannot_register_device(self):
        res = self.client.post(self.register_url, {"registration_token": "token_abc"})
        self.assertEqual(res.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_02_register_fcm_token_success(self):
        self.client.force_authenticate(user=self.user)
        res = self.client.post(
            self.register_url,
            {
                "registration_token": "token_test_123",
                "device_type": "ANDROID",
                "device_id": "device_pixel_8",
            },
        )
        self.assertEqual(res.status_code, status.HTTP_201_CREATED)
        self.assertTrue(res.data["success"])
        self.assertTrue(res.data["is_active"])
        # Token is not exposed in response
        self.assertNotIn("token_test_123", str(res.data))

        device = FCMDevice.objects.get(registration_token="token_test_123")
        self.assertEqual(device.user, self.user)
        self.assertTrue(device.is_active)
        self.assertEqual(device.device_id, "device_pixel_8")

    def test_03_token_reassignment_between_users(self):
        """When another user logs in on same device/token, it reassigns and stays active."""
        self.client.force_authenticate(user=self.user)
        self.client.post(self.register_url, {"registration_token": "shared_token_xyz"})

        device = FCMDevice.objects.get(registration_token="shared_token_xyz")
        self.assertEqual(device.user, self.user)

        # Other user logs in and registers same token
        self.client.force_authenticate(user=self.other_user)
        res = self.client.post(self.register_url, {"registration_token": "shared_token_xyz"})
        self.assertEqual(res.status_code, status.HTTP_200_OK)

        device.refresh_from_db()
        self.assertEqual(device.user, self.other_user)
        self.assertTrue(device.is_active)

    def test_04_device_id_deactivates_older_tokens(self):
        """New token on same device_id deactivates old token for same user."""
        self.client.force_authenticate(user=self.user)
        self.client.post(
            self.register_url,
            {"registration_token": "old_token_1", "device_id": "phone_1"},
        )
        old_device = FCMDevice.objects.get(registration_token="old_token_1")
        self.assertTrue(old_device.is_active)

        self.client.post(
            self.register_url,
            {"registration_token": "new_token_2", "device_id": "phone_1"},
        )
        old_device.refresh_from_db()
        self.assertFalse(old_device.is_active)

        new_device = FCMDevice.objects.get(registration_token="new_token_2")
        self.assertTrue(new_device.is_active)

    def test_05_unregister_fcm_token_on_logout(self):
        self.client.force_authenticate(user=self.user)
        self.client.post(self.register_url, {"registration_token": "token_to_logout"})

        device = FCMDevice.objects.get(registration_token="token_to_logout")
        self.assertTrue(device.is_active)

        unreg_res = self.client.post(
            self.unregister_url,
            {"registration_token": "token_to_logout"},
        )
        self.assertEqual(unreg_res.status_code, status.HTTP_200_OK)
        self.assertTrue(unreg_res.data["unregistered"])

        device.refresh_from_db()
        self.assertFalse(device.is_active)

    def test_06_fcm_service_dispatches_with_mock(self):
        FCMDevice.objects.create(
            user=self.user,
            registration_token="mock_fcm_token_valid",
            is_active=True,
        )

        with patch.object(FCMService, "_dispatch_to_token", return_value=(True, False)) as mock_send:
            res = FCMService.send_push_to_user(
                user=self.user,
                title="Class Update",
                body="Room changed to 101",
                notification_id="notif_1",
                slot_id="slot_99",
            )
            self.assertTrue(res["success"])
            self.assertEqual(res["sent_count"], 1)
            mock_send.assert_called_once()
            call_kwargs = mock_send.call_args[1]
            self.assertEqual(call_kwargs["title"], "Class Update")
            self.assertEqual(call_kwargs["data"]["notification_id"], "notif_1")
            self.assertEqual(call_kwargs["data"]["slot_id"], "slot_99")

    def test_07_invalid_token_deactivates_fcm_device(self):
        device = FCMDevice.objects.create(
            user=self.user,
            registration_token="mock_fcm_token_stale",
            is_active=True,
        )

        with patch.object(FCMService, "_dispatch_to_token", return_value=(False, True)):
            res = FCMService.send_push_to_user(
                user=self.user,
                title="Notice",
                body="Testing stale",
            )
            self.assertEqual(res["deactivated_count"], 1)
            device.refresh_from_db()
            self.assertFalse(device.is_active)

    def test_08_notification_creation_triggers_push_safely(self):
        FCMDevice.objects.create(
            user=self.user,
            registration_token="active_token_student",
            is_active=True,
        )

        with patch.object(FCMService, "send_push_to_user") as mock_push:
            notif = FCMService.create_notification_with_push(
                recipient=self.user,
                title="Exam Schedule",
                message="Final timetable released.",
            )
            self.assertIsNotNone(notif.id)
            mock_push.assert_called_once()
            self.assertEqual(mock_push.call_args[1]["title"], "Exam Schedule")

    def test_09_http_v1_endpoint_and_payload_format(self):
        FCMDevice.objects.create(
            user=self.user,
            registration_token="v1_token_abc",
            is_active=True,
        )
        mock_creds = MagicMock()
        mock_resp = MagicMock()
        mock_resp.status = 200
        mock_resp.__enter__.return_value = mock_resp
        mock_resp.__exit__.return_value = False

        with patch.object(
            FCMService, "_load_service_account_credentials", return_value=(mock_creds, "smart-time-proj", None)
        ), patch.object(
            FCMService, "_get_oauth2_access_token", return_value="oauth2-access-token-xyz"
        ), patch("urllib.request.urlopen", return_value=mock_resp) as mock_urlopen:
            res = FCMService.send_push_to_user(
                user=self.user,
                title="Room Update",
                body="Moved to Lab 2",
                notification_id="notif-v1",
                slot_id="slot-v1",
            )

        self.assertTrue(res["success"])
        self.assertEqual(res["sent_count"], 1)
        req = mock_urlopen.call_args[0][0]
        self.assertEqual(
            req.full_url,
            "https://fcm.googleapis.com/v1/projects/smart-time-proj/messages:send",
        )
        self.assertEqual(req.get_header("Authorization"), "Bearer oauth2-access-token-xyz")
        payload = json.loads(req.data.decode("utf-8"))
        self.assertEqual(payload["message"]["token"], "v1_token_abc")
        self.assertEqual(payload["message"]["notification"]["title"], "Room Update")
        self.assertEqual(payload["message"]["data"]["slot_id"], "slot-v1")

    def test_10_missing_firebase_configuration_returns_truthful_failure(self):
        FCMDevice.objects.create(
            user=self.user,
            registration_token="v1_token_unconfigured",
            is_active=True,
        )
        with patch.dict(
            os.environ,
            {
                "FIREBASE_SERVICE_ACCOUNT_JSON": "",
                "FIREBASE_SERVICE_ACCOUNT_PATH": "",
                "GOOGLE_APPLICATION_CREDENTIALS": "",
            },
            clear=False,
        ):
            res = FCMService.send_push_to_user(
                user=self.user,
                title="Test",
                body="No config",
            )
        self.assertFalse(res["success"])
        self.assertEqual(res["sent_count"], 0)
        self.assertEqual(res["failed_count"], 1)

    def test_11_oauth_authentication_failure_preserves_device(self):
        device = FCMDevice.objects.create(
            user=self.user,
            registration_token="v1_token_auth_fail",
            is_active=True,
        )
        with patch.object(
            FCMService, "_load_service_account_credentials", return_value=(MagicMock(), "smart-time-proj", None)
        ), patch.object(FCMService, "_get_oauth2_access_token", return_value=None):
            res = FCMService.send_push_to_user(user=self.user, title="Auth Fail", body="Body")

        self.assertFalse(res["success"])
        self.assertEqual(res["failed_count"], 1)
        self.assertEqual(res["deactivated_count"], 0)
        device.refresh_from_db()
        self.assertTrue(device.is_active)

    def test_12_unregistered_http_v1_error_deactivates_device_token(self):
        device = FCMDevice.objects.create(
            user=self.user,
            registration_token="v1_token_stale",
            is_active=True,
        )
        err_body = json.dumps(
            {
                "error": {
                    "code": 404,
                    "message": "Requested entity was not found.",
                    "details": [{"@type": "type.googleapis.com/google.firebase.fcm.v1.FcmError", "errorCode": "UNREGISTERED"}],
                }
            }
        ).encode("utf-8")
        http_err = urllib.error.HTTPError(
            url="https://fcm.googleapis.com/v1/projects/p/messages:send",
            code=404,
            msg="Not Found",
            hdrs=None,
            fp=io.BytesIO(err_body),
        )
        with patch.object(
            FCMService, "_load_service_account_credentials", return_value=(MagicMock(), "smart-time-proj", None)
        ), patch.object(
            FCMService, "_get_oauth2_access_token", return_value="tok"
        ), patch("urllib.request.urlopen", side_effect=http_err):
            res = FCMService.send_push_to_user(user=self.user, title="Stale", body="Body")

        self.assertFalse(res["success"])
        self.assertEqual(res["deactivated_count"], 1)
        device.refresh_from_db()
        self.assertFalse(device.is_active)

    def test_13_network_failure_returns_failure_without_crashing(self):
        device = FCMDevice.objects.create(
            user=self.user,
            registration_token="v1_token_net_err",
            is_active=True,
        )
        with patch.object(
            FCMService, "_load_service_account_credentials", return_value=(MagicMock(), "smart-time-proj", None)
        ), patch.object(
            FCMService, "_get_oauth2_access_token", return_value="tok"
        ), patch("urllib.request.urlopen", side_effect=urllib.error.URLError("Network unreachable")):
            res = FCMService.send_push_to_user(user=self.user, title="NetErr", body="Body")

        self.assertFalse(res["success"])
        self.assertEqual(res["failed_count"], 1)
        device.refresh_from_db()
        self.assertTrue(device.is_active)

    def test_14_multiple_registered_devices_all_dispatched(self):
        FCMDevice.objects.create(user=self.user, registration_token="dev_tok_1", is_active=True)
        FCMDevice.objects.create(user=self.user, registration_token="dev_tok_2", is_active=True)
        mock_resp = MagicMock()
        mock_resp.status = 200
        mock_resp.__enter__.return_value = mock_resp
        mock_resp.__exit__.return_value = False

        with patch.object(
            FCMService, "_load_service_account_credentials", return_value=(MagicMock(), "smart-time-proj", None)
        ), patch.object(
            FCMService, "_get_oauth2_access_token", return_value="tok"
        ), patch("urllib.request.urlopen", return_value=mock_resp) as mock_urlopen:
            res = FCMService.send_push_to_user(user=self.user, title="Multi", body="Both devices")

        self.assertTrue(res["success"])
        self.assertEqual(res["total_devices"], 2)
        self.assertEqual(res["sent_count"], 2)
        self.assertEqual(mock_urlopen.call_count, 2)

    def test_15_substitution_and_rescheduling_push_integration_and_db_fallback(self):
        from datetime import time
        from accounts.models import StudentProfile, TeacherProfile
        from academics.models import (
            Classroom,
            Department,
            Division,
            Program,
            Semester,
            Subject,
            TeacherSubject,
            Timetable,
            TimetableSlot,
        )
        from academics.services.rescheduling_service import ReschedulingSuggestionService
        from academics.services.substitute_service import SubstituteSuggestionService

        staff_u = User.objects.create_user(
            username="fcm_staff", email="fcm_staff@smarttime.edu", password="Password123!", role=User.Role.STAFF
        )
        t1_u = User.objects.create_user(
            username="fcm_t1", email="fcm_t1@smarttime.edu", password="Password123!", role=User.Role.TEACHER
        )
        t2_u = User.objects.create_user(
            username="fcm_t2", email="fcm_t2@smarttime.edu", password="Password123!", role=User.Role.TEACHER
        )
        dept = Department.objects.create(name="FCM Dept", code="FCM_DEPT")
        prog = Program.objects.create(department=dept, name="B.Tech FCM", code="BTECH_FCM")
        sem = Semester.objects.create(program=prog, number=1, academic_year="2026-2027")
        div = Division.objects.create(semester=sem, name="Div-F1", capacity=60)
        subj = Subject.objects.create(program=prog, name="Cloud", code="FCM_CLD", type="LECTURE")
        t1 = TeacherProfile.objects.create(user=t1_u, employee_code="EMP_FCM_1", department=dept, designation="Prof")
        t2 = TeacherProfile.objects.create(user=t2_u, employee_code="EMP_FCM_2", department=dept, designation="Prof")
        TeacherSubject.objects.create(teacher=t1, subject=subj, priority=1)
        TeacherSubject.objects.create(teacher=t2, subject=subj, priority=1)
        StudentProfile.objects.create(
            user=self.user, student_code="FCMSTU1", roll_number="1", division=div, admission_year=2026
        )
        cr = Classroom.objects.create(building="Main", room_number="F101", capacity=60)
        tt = Timetable.objects.create(
            semester=sem, academic_year="2026-2027", version=1, status=Timetable.Status.PUBLISHED, created_by=staff_u
        )
        slot = TimetableSlot.objects.create(
            timetable=tt, division=div, subject=subj, teacher=t1, classroom=cr,
            day="MONDAY", start_time=time(9, 0), end_time=time(10, 0), session_type="LECTURE",
        )

        FCMDevice.objects.create(user=self.user, registration_token="stu_fcm_tok", is_active=True)
        FCMDevice.objects.create(user=t2_u, registration_token="t2_fcm_tok", is_active=True)

        # 1. Substitution: push fails with network error, yet DB notifications are preserved
        with patch.object(
            FCMService, "_load_service_account_credentials", return_value=(MagicMock(), "smart-time-proj", None)
        ), patch.object(
            FCMService, "_get_oauth2_access_token", return_value="tok"
        ), patch("urllib.request.urlopen", side_effect=urllib.error.URLError("down")) as mock_urlopen:
            with self.captureOnCommitCallbacks(execute=True):
                SubstituteSuggestionService.confirm_substitution(
                    slot_id=slot.id,
                    substitute_teacher_id=t2.id,
                    reason="Sub test",
                    assigned_by=staff_u,
                )
            self.assertEqual(mock_urlopen.call_count, 2)  # t2_u + self.user

        self.assertTrue(Notification.objects.filter(recipient=self.user).exists())
        self.assertTrue(Notification.objects.filter(recipient=t2_u).exists())
        self.assertTrue(Notification.objects.filter(recipient=t1_u).exists())

        # 2. Rescheduling: push succeeds and dispatches HTTP v1 to affected devices
        mock_resp = MagicMock()
        mock_resp.status = 200
        mock_resp.__enter__.return_value = mock_resp
        mock_resp.__exit__.return_value = False
        with patch.object(
            FCMService, "_load_service_account_credentials", return_value=(MagicMock(), "smart-time-proj", None)
        ), patch.object(
            FCMService, "_get_oauth2_access_token", return_value="tok"
        ), patch("urllib.request.urlopen", return_value=mock_resp) as mock_urlopen2:
            with self.captureOnCommitCallbacks(execute=True):
                ReschedulingSuggestionService.confirm_reschedule(
                    slot_id=slot.id,
                    teacher_id=t2.id,
                    day="TUESDAY",
                    start_time="10:00",
                    end_time="11:00",
                    classroom_id=cr.id,
                    reason="Resched test",
                    user=staff_u,
                )
            self.assertEqual(mock_urlopen2.call_count, 2)

