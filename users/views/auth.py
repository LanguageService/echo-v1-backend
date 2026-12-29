from django.contrib.auth import get_user_model
from django.utils.translation import gettext_lazy as _
from rest_framework import status
from rest_framework.decorators import action
from rest_framework.generics import GenericAPIView
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.viewsets import GenericViewSet
from rest_framework_simplejwt.views import TokenObtainPairView, TokenRefreshView
from rest_framework_simplejwt.exceptions import InvalidToken, AuthenticationFailed
from drf_spectacular.utils import extend_schema

from core.utils import error_400, serializer_errors, error_401
from notification.services.email import EmailDispatcher
from .. import choices, models, serializers


User = get_user_model()


class HealthCheckView(GenericAPIView):
    permission_classes = [AllowAny]
    serializer_class = []

    def get(self, request):
        return Response(status=status.HTTP_200_OK)


@extend_schema(tags=["Auth"])
class CustomTokenObtainPairView(TokenObtainPairView):
    serializer_class = serializers.LoginSerializer

    def post(self, request, *args, **kwargs):
        try:
            return super().post(request, *args, **kwargs)
        except AuthenticationFailed as e:
            return error_401(str(e))
        except InvalidToken as e:
            return error_400(str(e))
        except Exception as e:
            # Handle other potential exceptions
            return error_400(str(e))


@extend_schema(tags=["Auth"])
class CustomTokenRefreshView(TokenRefreshView):
    """
    Custom Token Refresh View tagged for Auth category
    """
    pass


@extend_schema(tags=["Auth"])
class AuthViewSet(GenericViewSet):
    queryset = User.objects.all()
    serializer_class = serializers.UserSerializer
    permission_classes = [IsAuthenticated]

    def send_activation_mail(self, user):
        otp_obj = models.OneTimePassword.generate_otp(user.email)
        print(f"OTP: {otp_obj.token}")
        EmailDispatcher.send_verification(user, otp_code=otp_obj.token)
        return otp_obj.token

    @action(
        detail=False,
        methods=["post"],
        authentication_classes=[],
        permission_classes=[AllowAny],
        serializer_class=serializers.CustomerRegistrationSerializer,
        url_path="customer/user",
    )
    @extend_schema(tags=["Auth"])
    def create_customer_user(self, request):
        serializer = self.get_serializer(data=request.data)
        if not serializer.is_valid():
            errors = serializer.errors
            # Check if the error is specifically because the email already exists.
            if 'email' in errors and any('already exist' in e for e in errors['email']):
                try:
                    user = User.objects.get(email=request.data.get('email'))
                    otp = self.send_activation_mail(user) if not user.is_verified else None
                    return error_400("User already exist")
                except User.DoesNotExist:
                    # This is unlikely but handles a race condition.
                    return error_400(serializer_errors(errors))
            
            return error_400(serializer_errors(errors))

        user = serializer.save()
        otp = self.send_activation_mail(user)
        user_data = serializers.UserSerializer(user).data
        return Response(
            {
                "code": status.HTTP_201_CREATED,
                "status": "success",
                "message": "User created successfully, Check email for verification code",
                "data": {
                    "token": user.token(),
                    "user": user_data
                }
            }
        )

    @action(
        detail=False,
        methods=["post"],
        permission_classes=[IsAuthenticated],
        serializer_class=serializers.AdminUserRegistrationSerializer,
        url_path="admin/user",
    )
    @extend_schema(tags=["Auth"])
    def create_admin_user(self, request):
        serializer = self.get_serializer(data=request.data)
        if serializer.is_valid():
            user = serializer.save()
            self.send_activation_mail(user)
            return Response(
                {
                    "code": status.HTTP_201_CREATED,
                    "status": "success",
                    "message": "Admin User created successfully, Check email for verification code",
                    "token": user.token(),
                },
                status=status.HTTP_201_CREATED,
            )
        default_errors = serializer.errors
        error_message = serializer_errors(default_errors)

        return error_400(error_message)

    @action(
        detail=False,
        methods=["post"],
        authentication_classes=[],
        permission_classes=[AllowAny],
        serializer_class=serializers.SuperAdminUserRegistrationSerializer,
        url_path="super/user",
    )
    @extend_schema(tags=["Auth"])
    def create_super_admin_user(self, request):
        serializer = self.get_serializer(data=request.data)
        if serializer.is_valid():
            user = serializer.save()
            self.send_activation_mail(user)
            return Response(
                {
                    "code": status.HTTP_201_CREATED,
                    "status": "success",
                    "message": "Super Admin User created successfully, Check email for verification code",
                    "token": user.token(),
                },
                status=status.HTTP_201_CREATED,
            )
        default_errors = serializer.errors
        error_message = serializer_errors(default_errors)

        return error_400(error_message)

    @action(
        methods=["POST"],
        detail=False,
        url_path="resend-otp",
        serializer_class=serializers.EmailSerializer,
        authentication_classes=[],
        permission_classes=[],
    )
    @extend_schema(tags=["Auth"])
    def resend_otp(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        if serializer.is_valid():
            email = serializer.validated_data["email"]
            user = User.objects.filter(email=email, is_verified=False).first()
            if not user:
                return error_400("User with email does not exist")

            otp = models.OneTimePassword.generate_otp(email)
            EmailDispatcher.send_verification(user, otp_code=otp.token)
            return Response(
                {
                    "code": status.HTTP_200_OK,
                    "status": "success",
                    "message": "Check email for verification code",
                },
                status=status.HTTP_200_OK,
            )
        return error_400("An error occurred")

    @action(
        methods=["POST"],
        detail=False,
        url_path="change-password",
        serializer_class=serializers.ChangePasswordSerializer,
        permission_classes=[IsAuthenticated],
    )
    @extend_schema(tags=["Auth"])
    def change_password(self, request, *args, **kwargs):
        if not request.user.has_usable_password():
            # Google-only account: adding a password requires the emailed code (set-password).
            return error_400("Your account has no password yet. Use Set Password instead.")
        serializer = self.get_serializer(data=request.data)
        if serializer.is_valid():
            user = request.user
            user.set_password(serializer.validated_data["new_password"])
            user.save()
            return Response(
                {"success": True, "message": _("Password updated successfully.")},
                status=status.HTTP_200_OK,
            )
        default_errors = serializer.errors
        error_message = serializer_errors(default_errors)
        return error_400(error_message)

    # ── Set a first password (Google Sign-In accounts) ─────────────────────────
    SET_PASSWORD_MAX_ATTEMPTS = 5

    @action(
        methods=["POST"],
        detail=False,
        url_path="set-password/initiate",
        serializer_class=None,
        permission_classes=[IsAuthenticated],
    )
    @extend_schema(tags=["Auth"], request=None)
    def initiate_set_password(self, request, *args, **kwargs):
        """Email a 6-digit code to the signed-in user, to confirm adding a password."""
        user = request.user
        if user.has_usable_password():
            return error_400("Your account already has a password. Use Change Password instead.")

        otp = models.OneTimePassword.generate_otp(user.email, token_type=choices.TokenType.SET_PASSWORD)
        from django.core.cache import cache
        cache.delete(f"set-password-attempts:{user.pk}")
        EmailDispatcher.send_set_password(user, otp_code=otp.token)
        return Response(
            {"success": True, "message": _("We sent a 6-digit code to %(email)s.") % {"email": user.email}},
            status=status.HTTP_200_OK,
        )

    @action(
        methods=["POST"],
        detail=False,
        url_path="set-password",
        serializer_class=serializers.SetPasswordSerializer,
        permission_classes=[IsAuthenticated],
    )
    @extend_schema(tags=["Auth"])
    def set_password(self, request, *args, **kwargs):
        """Set the first password of a Google-only account, using the emailed code."""
        from datetime import timedelta
        from django.conf import settings
        from django.core.cache import cache
        from django.utils import timezone

        user = request.user
        if user.has_usable_password():
            return error_400("Your account already has a password. Use Change Password instead.")

        serializer = self.get_serializer(data=request.data)
        if not serializer.is_valid():
            return error_400(serializer_errors(serializer.errors))

        otp = models.OneTimePassword.objects.filter(
            email=user.email, token_type=choices.TokenType.SET_PASSWORD, used=False,
        ).first()
        expiry = timedelta(minutes=getattr(settings, "OTP_EXPIRY_MINUTES", 10))
        if not otp or not otp.created or timezone.now() - otp.created > expiry:
            return error_400("This code has expired. Request a new one.")

        # A wrong guess counts against the code; after a few, the code is burnt.
        attempts_key = f"set-password-attempts:{user.pk}"
        if str(otp.token) != serializer.validated_data["otp_code"]:
            attempts = cache.get(attempts_key, 0) + 1
            cache.set(attempts_key, attempts, int(expiry.total_seconds()))
            if attempts >= self.SET_PASSWORD_MAX_ATTEMPTS:
                otp.used = True
                otp.save(update_fields=["used"])
                cache.delete(attempts_key)
                return error_400("Too many wrong codes. Request a new one.")
            return error_400("The code is incorrect.")

        user.set_password(serializer.validated_data["new_password"])
        user.save()
        otp.used = True
        otp.save(update_fields=["used"])
        cache.delete(attempts_key)
        return Response(
            {"success": True, "message": _("Password set. You can now sign in with your email and password, or with Google.")},
            status=status.HTTP_200_OK,
        )

    @action(
        methods=["post"],
        detail=False,
        url_path="verify-otp",
        serializer_class=serializers.OTPVerificationSerializer,
        authentication_classes=[],
        permission_classes=[],
    )
    @extend_schema(tags=["Auth"])
    def verify_otp(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        if serializer.is_valid():
            email = serializer.validated_data["email"]
            otp_code = serializer.validated_data["otp_code"]
            success, msg = models.OneTimePassword.activate_user(token=otp_code,email=email)
            if not success:
                return error_400(msg)

            user = User.objects.filter(email=email).first()
            if user:
                EmailDispatcher.send_onboarding(user)

            return Response(
                {
                    "code": 200,
                    "status": "success",
                    "token": msg,
                },
                status=status.HTTP_200_OK,
            )
        else:
            default_errors = serializer.errors
            error_message = serializer_errors(default_errors)
            return error_400(error_message)

    @action(
        methods=["POST"],
        detail=False,
        url_path="reset-password/initiate",
        authentication_classes=[],
        permission_classes=[],
        serializer_class=serializers.EmailSerializer,
    )
    @extend_schema(tags=["Auth"])
    def initiate_reset_password(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        if serializer.is_valid():
            email = serializer.validated_data["email"]
            user = User.objects.filter(email=email).first()
            if not user:
                return error_400("User with this email does not exist")
                
            otp_obj = models.OneTimePassword.generate_otp(
                email,
                token_type=choices.TokenType.RESET_PASSWORD,
            )

            EmailDispatcher.send_password_reset(user, otp_code=otp_obj.token)
            return Response(
                {
                    "code": status.HTTP_200_OK,
                    "status": "Email Sent Successful",
                },
                status=status.HTTP_200_OK,
            )

        default_errors = serializer.errors
        error_message = serializer_errors(default_errors)
        return error_400(error_message)

    @action(
        methods=["POST"],
        detail=False,
        url_path="reset-password",
        serializer_class=serializers.ResetPasswordSerializer,
        authentication_classes=[],
        permission_classes=[],
    )
    @extend_schema(tags=["Auth"])
    def reset_password(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        if serializer.is_valid():

            success, msg = models.OneTimePassword.set_password(
                token=serializer.validated_data["otp_code"],
                password=serializer.validated_data["password"],
            )
            if not success:
                return error_400(msg)

            return Response(
                {
                    "code": status.HTTP_200_OK,
                    "message": msg,
                },
                status=status.HTTP_200_OK,
            )

        default_errors = serializer.errors
        error_message = serializer_errors(default_errors)
        return error_400(error_message)

    @action(
        methods=["post"],
        detail=False,
        url_path="login/verify",
        serializer_class=serializers.OTPVerificationSerializer,
        authentication_classes=[],
        permission_classes=[],
    )
    @extend_schema(tags=["Auth"])
    def verify_login(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        if serializer.is_valid():
            otp_code = serializer.validated_data["otp_code"]
            success, user = models.OneTimePassword.verify_login(otp_code)
            
            if not success:
                return error_400("Unable to verify token")

            return Response(
                {
                    "code": 200,
                    "status": "success",
                    "token": user.token(),
                },
                status=status.HTTP_200_OK,
            )
        else:
            default_errors = serializer.errors
            error_message = serializer_errors(default_errors)
            return error_400(error_message)

    @action(
        methods=["post"],
        detail=False,
        url_path="google",
        serializer_class=serializers.GoogleLoginSerializer,
        authentication_classes=[],
        permission_classes=[AllowAny],
    )
    @extend_schema(tags=["Auth"])
    def google_login(self, request, *args, **kwargs):
        from google.oauth2 import id_token
        from google.auth.transport import requests as google_requests
        from notification.models import NotificationPlatform, Platform
        from wallet.models import Wallet
        
        serializer = self.get_serializer(data=request.data)
        if serializer.is_valid():
            token = serializer.validated_data["id_token"]
            try:
                from django.conf import settings as django_settings
                # Only accept tokens Google issued for OUR apps; a token a user gave some
                # other site must not log into Echo. Also checks signature, expiry, issuer.
                idinfo = id_token.verify_oauth2_token(
                    token, google_requests.Request(), audience=django_settings.GOOGLE_CLIENT_IDS
                )

                email = idinfo.get("email")
                if not email:
                    return error_400("Email not provided by Google")
                # Accounts are matched by email, so Google must have verified it.
                if not idinfo.get("email_verified"):
                    return error_400("Your Google email address is not verified")
                
                first_name = idinfo.get("given_name", "")
                last_name = idinfo.get("family_name", "")
                
                user = User.objects.filter(email=email).first()
                if not user:
                    user = User.objects.create(
                        email=email,
                        first_name=first_name,
                        last_name=last_name,
                        is_verified=True,
                        is_active=True,
                        user_type=User.CUSTOMER,
                    )
                    user.set_unusable_password()
                    user.save()
                    
                    # set the default notification platform
                    NotificationPlatform.objects.get_or_create(
                        user=user, platform=Platform.EMAIL.value, status=True
                    )
                    
                    Wallet.fetch_for_user(user)
                    
                    # Send welcome email for new Google Auth users
                    EmailDispatcher.send_onboarding(user)
                    
                elif not user.is_verified or not user.is_active:
                    user.is_verified = True
                    user.is_active = True
                    user.save()
                
                # Use LoginSerializer to get token pair
                refresh = serializers.LoginSerializer.get_token(user)
                user_data = serializers.UserSerializer(user).data
                
                return Response(
                    {
                        "code": status.HTTP_200_OK,
                        "status": "success",
                        "message": "Google Login successful",
                        "data": {
                            "token": {
                                "refresh": str(refresh),
                                "access": str(refresh.access_token),
                            },
                            "user": user_data
                        }
                    },
                    status=status.HTTP_200_OK,
                )
                
            except ValueError:
                return error_400("Invalid Google token")
            except Exception as e:
                return error_400(str(e))
            
        default_errors = serializer.errors
        return error_400(serializer_errors(default_errors))
