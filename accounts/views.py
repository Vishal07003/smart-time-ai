import logging
from django.conf import settings
from django.contrib.auth.tokens import default_token_generator
from django.core.mail import send_mail
from django.utils.encoding import force_bytes
from django.utils.http import urlsafe_base64_encode
from rest_framework import status
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from .serializers import (
    ChangePasswordSerializer,
    ForgotPasswordSerializer,
    LoginSerializer,
    LogoutSerializer,
    ResetPasswordSerializer,
    StudentRegisterSerializer,
    StudentResendOTPSerializer,
    StudentVerifyEmailSerializer,
    UserSerializer,
    UserUpdateSerializer,
)
from .services import resend_student_otp, verify_student_otp

logger = logging.getLogger(__name__)


class LoginView(APIView):
    """
    POST /api/v1/auth/login/
    Authenticates user via username or email and password.
    Returns access & refresh JWT tokens and user profile (with role).
    """

    permission_classes = [AllowAny]
    throttle_scope = "auth_login"

    def post(self, request):
        serializer = LoginSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        user = serializer.validated_data["user"]
        tokens = LoginSerializer.get_tokens_for_user(user)

        return Response(
            {
                "success": True,
                "message": "Login successful.",
                "user": UserSerializer(user).data,
                "tokens": tokens,
            },
            status=status.HTTP_200_OK,
        )


class StudentRegisterView(APIView):
    """
    POST /api/v1/auth/student-register/
    Public registration endpoint strictly for STUDENTS.
    Creates unverified user account, generates 6-digit OTP, and dispatches verification email.
    """

    permission_classes = [AllowAny]
    throttle_scope = "student_register"

    def post(self, request):
        serializer = StudentRegisterSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        user = serializer.save()

        return Response(
            {
                "success": True,
                "message": "Registration successful. A verification code has been sent to your email.",
                "user": UserSerializer(user).data,
            },
            status=status.HTTP_201_CREATED,
        )


class StudentVerifyEmailView(APIView):
    """
    POST /api/v1/auth/student-verify-email/
    Verifies student's email address using the 6-digit OTP.
    Activates account upon successful verification.
    """

    permission_classes = [AllowAny]
    throttle_scope = "student_verify_otp"

    def post(self, request):
        serializer = StudentVerifyEmailSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        email = serializer.validated_data["email"]
        otp = serializer.validated_data["otp"]

        success, message = verify_student_otp(email, otp)

        if not success:
            return Response(
                {
                    "success": False,
                    "message": message,
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        from .models import User
        from .validators import normalize_email

        user = User.objects.filter(
            email__iexact=normalize_email(email),
            role=User.Role.STUDENT,
        ).first()
        payload = {
            "success": True,
            "message": message,
        }
        if user and user.is_active and user.email_verified:
            payload["user"] = UserSerializer(user).data
            payload["tokens"] = LoginSerializer.get_tokens_for_user(user)

        return Response(payload, status=status.HTTP_200_OK)


class StudentResendOTPView(APIView):
    """
    POST /api/v1/auth/student-resend-otp/
    Resends a new 6-digit verification code to the student's email.
    Invalidates any previous OTP and maintains anti-enumeration.
    """

    permission_classes = [AllowAny]
    throttle_scope = "student_resend_otp"

    def post(self, request):
        serializer = StudentResendOTPSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        email = serializer.validated_data["email"]
        resend_student_otp(email)

        return Response(
            {
                "success": True,
                "message": "If the account is eligible, a verification code has been sent.",
            },
            status=status.HTTP_200_OK,
        )


class LogoutView(APIView):
    """
    POST /api/v1/auth/logout/
    Blacklists the given refresh token, logging out the user.
    """

    permission_classes = [IsAuthenticated]

    def post(self, request):
        serializer = LogoutSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        token = serializer.validated_data["refresh"]
        token.blacklist()

        return Response(
            {
                "success": True,
                "message": "Logout successful. Token has been blacklisted.",
            },
            status=status.HTTP_200_OK,
        )


class MeView(APIView):
    """
    GET /api/v1/auth/me/
    Returns profile information of the currently authenticated user.

    PATCH /api/v1/auth/me/
    Allows updating editable personal details (first_name, last_name, phone).
    Protected fields (role, is_active, email_verified, username, email) cannot be altered.
    """

    permission_classes = [IsAuthenticated]

    def get(self, request):
        serializer = UserSerializer(request.user)
        return Response(
            {
                "success": True,
                "user": serializer.data,
            },
            status=status.HTTP_200_OK,
        )

    def patch(self, request):
        serializer = UserUpdateSerializer(
            request.user,
            data=request.data,
            partial=True,
        )
        serializer.is_valid(raise_exception=True)
        serializer.save()

        return Response(
            {
                "success": True,
                "message": "Profile updated successfully.",
                "user": UserSerializer(request.user).data,
            },
            status=status.HTTP_200_OK,
        )


class ChangePasswordView(APIView):
    """
    POST /api/v1/auth/change-password/
    Allows an authenticated user to change their password.
    """

    permission_classes = [IsAuthenticated]

    def post(self, request):
        serializer = ChangePasswordSerializer(
            data=request.data,
            context={"request": request},
        )
        serializer.is_valid(raise_exception=True)
        serializer.save()

        return Response(
            {
                "success": True,
                "message": "Password changed successfully.",
            },
            status=status.HTTP_200_OK,
        )


class ForgotPasswordView(APIView):
    """
    POST /api/v1/auth/forgot-password/
    Initiates password reset process for a given email.
    Always returns a generic success message to prevent email enumeration.
    """

    permission_classes = [AllowAny]
    throttle_scope = "password_reset"

    def post(self, request):
        serializer = ForgotPasswordSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        user = serializer.context.get("user")

        if user:
            import hashlib
            import threading
            from datetime import timedelta
            from django.contrib.auth.hashers import make_password
            from django.core.cache import cache
            from django.utils import timezone
            from .services import OTP_EXPIRY_MINUTES, generate_otp

            email_key = hashlib.sha256(user.email.strip().lower().encode("utf-8")).hexdigest()
            cache_key = f"pw_reset_otp:{email_key}"
            existing = cache.get(cache_key)
            now_ts = timezone.now().timestamp()

            # 60-second resend cooldown
            if not (existing and now_ts - existing.get("sent_at", 0) < 60):
                otp = generate_otp()
                cache.set(
                    cache_key,
                    {
                        "user_id": str(user.pk),
                        "otp_hash": make_password(otp),
                        "attempts": 0,
                        "expires_at": (timezone.now() + timedelta(minutes=OTP_EXPIRY_MINUTES)).timestamp(),
                        "sent_at": now_ts,
                    },
                    timeout=OTP_EXPIRY_MINUTES * 60,
                )

                subject = "SMART-TIME AI - Password Reset Code"
                message = (
                    f"Hello {user.first_name or user.username},\n\n"
                    f"Your password reset code is: {otp}\n\n"
                    f"This 6-digit code expires in {OTP_EXPIRY_MINUTES} minutes.\n"
                    f"If you did not request a password reset, please ignore this email.\n\n"
                    f"SMART-TIME AI Team"
                )
                from_email = getattr(settings, "DEFAULT_FROM_EMAIL", "noreply@smarttime.ai")
                recipient_email = user.email

                def _send_reset_email():
                    try:
                        send_mail(
                            subject,
                            message,
                            from_email,
                            [recipient_email],
                            fail_silently=False,
                        )
                    except Exception as exc:
                        logger.warning("Failed to dispatch password reset OTP email: %s", type(exc).__name__)

                threading.Thread(target=_send_reset_email, daemon=True).start()

        return Response(
            {
                "success": True,
                "message": "If an account with that email exists, a 6-digit verification code has been sent.",
            },
            status=status.HTTP_200_OK,
        )


class VerifyPasswordResetOTPView(APIView):
    """
    POST /api/v1/auth/verify-password-reset-otp/
    Verifies a 6-digit PASSWORD_RESET OTP and returns a short-lived single-use reset_token.
    Strictly isolated from registration OTPs.
    """

    permission_classes = [AllowAny]
    throttle_scope = "password_reset"

    def post(self, request):
        import hashlib
        import secrets
        from django.contrib.auth.hashers import check_password
        from django.core.cache import cache
        from django.utils import timezone
        from .services import OTP_EXPIRY_MINUTES, OTP_MAX_ATTEMPTS

        email = str(request.data.get("email") or "").strip().lower()
        otp = str(request.data.get("otp") or "").strip()

        if not email or len(otp) != 6 or not otp.isdigit():
            return Response(
                {"success": False, "message": "Enter your email and the 6-digit verification code."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        email_key = hashlib.sha256(email.encode("utf-8")).hexdigest()
        cache_key = f"pw_reset_otp:{email_key}"
        record = cache.get(cache_key)

        if not record:
            return Response(
                {"success": False, "message": "Verification code is invalid or expired."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if timezone.now().timestamp() > record.get("expires_at", 0):
            cache.delete(cache_key)
            return Response(
                {"success": False, "message": "Verification code expired. Request a new code."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if record.get("attempts", 0) >= OTP_MAX_ATTEMPTS:
            cache.delete(cache_key)
            return Response(
                {"success": False, "message": "Maximum attempts exceeded. Request a new code."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if not check_password(otp, record.get("otp_hash", "")):
            record["attempts"] = record.get("attempts", 0) + 1
            if record["attempts"] >= OTP_MAX_ATTEMPTS:
                cache.delete(cache_key)
            else:
                remaining = max(60, int(record["expires_at"] - timezone.now().timestamp()))
                cache.set(cache_key, record, timeout=remaining)
            return Response(
                {"success": False, "message": "Invalid verification code."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Single-use: invalidate OTP and issue short-lived reset authorization token
        cache.delete(cache_key)
        reset_token = secrets.token_urlsafe(32)
        token_key = f"pw_reset_auth:{hashlib.sha256(reset_token.encode('utf-8')).hexdigest()}"
        cache.set(
            token_key,
            {"user_id": record["user_id"]},
            timeout=OTP_EXPIRY_MINUTES * 60,
        )

        return Response(
            {
                "success": True,
                "message": "Code verified. You can now set a new password.",
                "reset_token": reset_token,
            },
            status=status.HTTP_200_OK,
        )


class ResetPasswordView(APIView):
    """
    POST /api/v1/auth/reset-password/
    Resets the user's password using either:
      1. Short-lived single-use `reset_token` (from /verify-password-reset-otp/), or
      2. Legacy `uid` + `token`.
    """

    permission_classes = [AllowAny]
    throttle_scope = "password_reset"

    def post(self, request):
        reset_token = request.data.get("reset_token")
        if reset_token:
            import hashlib
            from django.contrib.auth.password_validation import validate_password
            from django.core.cache import cache
            from django.core.exceptions import ValidationError as DjangoValidationError
            from .models import User

            new_password = str(request.data.get("new_password") or "")
            confirm_password = str(request.data.get("confirm_password") or "")

            if not new_password or new_password != confirm_password:
                return Response(
                    {"success": False, "message": "Passwords do not match."},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            token_key = f"pw_reset_auth:{hashlib.sha256(str(reset_token).strip().encode('utf-8')).hexdigest()}"
            record = cache.get(token_key)
            if not record or not record.get("user_id"):
                return Response(
                    {"success": False, "message": "Reset session expired or invalid. Please request a new code."},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            user = User.objects.filter(pk=record["user_id"]).first()
            if not user:
                cache.delete(token_key)
                return Response(
                    {"success": False, "message": "Reset session expired or invalid."},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            try:
                validate_password(new_password, user=user)
            except DjangoValidationError as exc:
                return Response(
                    {"success": False, "message": " ".join(exc.messages)},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            user.set_password(new_password)
            user.save(update_fields=["password"])
            user.refresh_from_db(fields=["password"])
            if not user.check_password(new_password):
                return Response(
                    {"success": False, "message": "Password update could not be verified. Please try again."},
                    status=status.HTTP_500_INTERNAL_SERVER_ERROR,
                )
            # Single-use: consume token immediately
            cache.delete(token_key)

            return Response(
                {
                    "success": True,
                    "message": "Password has been reset successfully. You can now log in with your new password.",
                },
                status=status.HTTP_200_OK,
            )

        serializer = ResetPasswordSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        serializer.save()

        return Response(
            {
                "success": True,
                "message": "Password has been reset successfully. You can now log in with your new password.",
            },
            status=status.HTTP_200_OK,
        )