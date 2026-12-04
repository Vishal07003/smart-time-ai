import json
import logging
import os
from typing import Any, Dict, Iterable, List, Optional, Tuple
import urllib.error
import urllib.request

from django.conf import settings
from academics.models import FCMDevice

logger = logging.getLogger(__name__)

FCM_MESSAGING_SCOPE = "https://www.googleapis.com/auth/firebase.messaging"


class FCMService:
    """
    Service responsible for dispatching real-time FCM Push Notifications to active devices
    using the Firebase Cloud Messaging HTTP v1 API with OAuth2 service-account credentials.
    Guaranteed not to raise exceptions that break caller's database operations.
    """

    @classmethod
    def get_google_services_config(cls) -> Optional[Dict[str, Any]]:
        """
        Attempts to read project_info from google-services.json if present in repo.
        """
        paths_to_check = [
            os.path.join(settings.BASE_DIR, "..", "StudentApp", "android", "app", "google-services.json"),
            os.path.join(settings.BASE_DIR, "google-services.json"),
        ]
        for p in paths_to_check:
            if os.path.exists(p):
                try:
                    with open(p, "r", encoding="utf-8") as f:
                        return json.load(f)
                except Exception as e:
                    logger.warning("Could not parse google-services.json: %s", type(e).__name__)
        return None

    @classmethod
    def _load_service_account_credentials(cls) -> Tuple[Optional[Any], Optional[str], Optional[str]]:
        """
        Loads Google OAuth2 service-account credentials and Firebase project ID from environment
        configuration (`FIREBASE_SERVICE_ACCOUNT_JSON`, `FIREBASE_SERVICE_ACCOUNT_PATH`, or
        `GOOGLE_APPLICATION_CREDENTIALS`, plus optional `FIREBASE_PROJECT_ID`).
        Never logs credentials or private keys.
        """
        try:
            from google.oauth2 import service_account
        except ImportError:
            return None, None, "google-auth / firebase-admin is not installed."

        sa_json = os.environ.get("FIREBASE_SERVICE_ACCOUNT_JSON") or getattr(settings, "FIREBASE_SERVICE_ACCOUNT_JSON", None)
        sa_path = (
            os.environ.get("FIREBASE_SERVICE_ACCOUNT_PATH")
            or getattr(settings, "FIREBASE_SERVICE_ACCOUNT_PATH", None)
            or os.environ.get("GOOGLE_APPLICATION_CREDENTIALS")
        )
        explicit_project_id = os.environ.get("FIREBASE_PROJECT_ID") or getattr(settings, "FIREBASE_PROJECT_ID", None)

        info: Optional[Dict[str, Any]] = None
        if sa_json:
            try:
                info = json.loads(sa_json) if isinstance(sa_json, str) else sa_json
            except Exception:
                return None, None, "Invalid FIREBASE_SERVICE_ACCOUNT_JSON configuration."
        elif sa_path:
            if not os.path.exists(sa_path):
                return None, None, "Firebase service-account file path does not exist."
            try:
                with open(sa_path, "r", encoding="utf-8") as f:
                    info = json.load(f)
            except Exception:
                return None, None, "Could not read Firebase service-account JSON file."
        else:
            return None, None, "Firebase service-account credentials are not configured."

        if not isinstance(info, dict):
            return None, None, "Malformed Firebase service-account configuration."

        project_id = explicit_project_id or info.get("project_id")
        if not project_id:
            gs_config = cls.get_google_services_config()
            if gs_config:
                project_id = gs_config.get("project_info", {}).get("project_id")

        if not project_id:
            return None, None, "Firebase project_id is not configured."

        try:
            creds = service_account.Credentials.from_service_account_info(
                info, scopes=[FCM_MESSAGING_SCOPE]
            )
            return creds, str(project_id), None
        except Exception:
            return None, None, "Invalid Firebase service-account credentials."

    @classmethod
    def _get_oauth2_access_token(cls, credentials: Any) -> Optional[str]:
        """Refreshes and returns a short-lived OAuth2 Bearer access token."""
        try:
            from google.auth.transport.requests import Request as GoogleAuthRequest

            if not credentials.valid or not credentials.token:
                credentials.refresh(GoogleAuthRequest())
            return credentials.token
        except Exception as e:
            logger.warning("FCM OAuth2 token acquisition failed: %s", type(e).__name__)
            return None

    @classmethod
    def create_notification_with_push(
        cls,
        recipient,
        title: str,
        message: str,
        notification_type: str = "GENERAL",
        related_substitution=None,
        slot_id: Optional[str] = None,
        data: Optional[Dict[str, Any]] = None,
    ):
        """
        Creates the database Notification record (the single source of notification truth),
        and safely attempts real-time FCM push dispatch without raising errors on failure.
        """
        from academics.models import Notification

        notif = Notification.objects.create(
            recipient=recipient,
            notification_type=notification_type,
            title=title,
            message=message,
            related_substitution=related_substitution,
        )

        try:
            resolved_slot_id = slot_id
            if not resolved_slot_id and related_substitution and getattr(related_substitution, "timetable_slot", None):
                resolved_slot_id = str(related_substitution.timetable_slot.id)

            push_data = dict(data or {})
            push_data.setdefault("notification_type", notification_type)

            cls.send_push_to_user(
                user=recipient,
                title=title,
                body=message,
                notification_id=str(notif.id),
                slot_id=resolved_slot_id,
                data=push_data,
            )
        except Exception as e:
            logger.warning("FCM push dispatch exception (notification preserved in DB): %s", type(e).__name__)

        return notif

    @classmethod
    def dispatch_notifications_push(
        cls,
        notifications: Iterable[Any],
        slot_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Efficiently dispatches FCM HTTP v1 push notifications for a batch of persisted
        Notification objects using a single active-device query. Never raises.
        """
        notif_list = [n for n in notifications if n is not None]
        if not notif_list:
            return {"success": True, "sent_count": 0, "failed_count": 0, "deactivated_count": 0}

        user_ids = {n.recipient_id for n in notif_list if getattr(n, "recipient_id", None)}
        if not user_ids:
            return {"success": True, "sent_count": 0, "failed_count": 0, "deactivated_count": 0}

        try:
            devices = list(FCMDevice.objects.filter(user_id__in=user_ids, is_active=True))
        except Exception:
            return {"success": False, "sent_count": 0, "failed_count": 0, "reason": "FCMDevice table unavailable"}

        if not devices:
            return {"success": True, "sent_count": 0, "failed_count": 0, "reason": "No active devices"}

        devices_by_user: Dict[Any, List[FCMDevice]] = {}
        for dev in devices:
            devices_by_user.setdefault(dev.user_id, []).append(dev)

        sent_count = 0
        failed_count = 0
        deactivated_ids: List[Any] = []

        for notif in notif_list:
            user_devices = devices_by_user.get(notif.recipient_id, [])
            if not user_devices:
                continue

            resolved_slot_id = slot_id
            if not resolved_slot_id and getattr(notif, "related_substitution", None):
                rel_sub = notif.related_substitution
                if getattr(rel_sub, "timetable_slot_id", None):
                    resolved_slot_id = str(rel_sub.timetable_slot_id)

            payload_data = {
                "notification_type": str(notif.notification_type),
                "notification_id": str(notif.id),
            }
            if resolved_slot_id:
                payload_data["slot_id"] = str(resolved_slot_id)

            for device in user_devices:
                success, is_unregistered = cls._dispatch_to_token(
                    registration_token=device.registration_token,
                    title=notif.title,
                    body=notif.message,
                    data=payload_data,
                )
                if success:
                    sent_count += 1
                else:
                    failed_count += 1
                    if is_unregistered:
                        deactivated_ids.append(device.id)

        if deactivated_ids:
            FCMDevice.objects.filter(id__in=deactivated_ids).update(is_active=False)

        return {
            "success": failed_count == 0 or sent_count > 0,
            "sent_count": sent_count,
            "failed_count": failed_count,
            "deactivated_count": len(deactivated_ids),
        }

    @classmethod
    def send_push_to_user(
        cls,
        user,
        title: str,
        body: str,
        data: Optional[Dict[str, Any]] = None,
        notification_id: Optional[str] = None,
        slot_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Dispatches push notification to all active devices registered for `user`.
        Marks invalid or unregistered device tokens inactive.
        Does NOT expose registration tokens in logs.
        """
        if not user or not user.is_authenticated:
            return {"success": False, "sent_count": 0, "failed_count": 0, "reason": "User not authenticated"}

        try:
            active_devices = list(FCMDevice.objects.filter(user=user, is_active=True))
        except Exception:
            return {"success": False, "sent_count": 0, "failed_count": 0, "reason": "FCMDevice table unavailable"}

        if not active_devices:
            return {"success": True, "sent_count": 0, "failed_count": 0, "reason": "No active devices"}

        payload_data: Dict[str, str] = {}
        if data:
            payload_data.update({str(k): str(v) for k, v in data.items()})
        if notification_id:
            payload_data["notification_id"] = str(notification_id)
        if slot_id:
            payload_data["slot_id"] = str(slot_id)

        sent_count = 0
        failed_count = 0
        deactivated_count = 0

        for device in active_devices:
            success, is_unregistered = cls._dispatch_to_token(
                registration_token=device.registration_token,
                title=title,
                body=body,
                data=payload_data,
            )
            if success:
                sent_count += 1
            else:
                failed_count += 1
                if is_unregistered:
                    device.is_active = False
                    device.save(update_fields=["is_active", "updated_at"])
                    deactivated_count += 1

        return {
            "success": sent_count > 0,
            "total_devices": len(active_devices),
            "sent_count": sent_count,
            "failed_count": failed_count,
            "deactivated_count": deactivated_count,
        }

    @classmethod
    def _dispatch_to_token(
        cls,
        registration_token: str,
        title: str,
        body: str,
        data: Dict[str, str],
    ) -> Tuple[bool, bool]:
        """
        Low-level delivery to a single FCM device token via FCM HTTP v1 API.
        Returns: (success: bool, is_unregistered: bool)
        """
        creds, project_id, err_reason = cls._load_service_account_credentials()
        if not creds or not project_id:
            logger.warning("FCM push skipped: %s", err_reason)
            return False, False

        access_token = cls._get_oauth2_access_token(creds)
        if not access_token:
            return False, False

        url = f"https://fcm.googleapis.com/v1/projects/{project_id}/messages:send"
        headers = {
            "Content-Type": "application/json; UTF-8",
            "Authorization": f"Bearer {access_token}",
        }
        body_dict = {
            "message": {
                "token": registration_token,
                "notification": {
                    "title": title,
                    "body": body,
                },
                "data": {str(k): str(v) for k, v in (data or {}).items()},
                "android": {
                    "priority": "high",
                },
            }
        }

        try:
            req = urllib.request.Request(
                url,
                data=json.dumps(body_dict).encode("utf-8"),
                headers=headers,
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=5) as response:
                if 200 <= getattr(response, "status", 200) < 300:
                    return True, False
                return False, False
        except urllib.error.HTTPError as e:
            is_unregistered = False
            try:
                err_payload = json.loads(e.read().decode("utf-8"))
                err_obj = err_payload.get("error", {})
                details = err_obj.get("details", [])
                for detail in details:
                    if detail.get("errorCode") in ("UNREGISTERED", "SENDER_ID_MISMATCH"):
                        is_unregistered = True
                        break
                    if detail.get("errorCode") == "INVALID_ARGUMENT" and "registration token" in str(err_obj.get("message", "")).lower():
                        is_unregistered = True
                        break
                if e.code in (404, 410):
                    is_unregistered = True
            except Exception:
                if e.code in (404, 410):
                    is_unregistered = True
            logger.warning("FCM HTTP v1 error status=%s unregistered=%s", e.code, is_unregistered)
            return False, is_unregistered
        except Exception as e:
            logger.warning("FCM HTTP v1 dispatch communication error: %s", type(e).__name__)
            return False, False
