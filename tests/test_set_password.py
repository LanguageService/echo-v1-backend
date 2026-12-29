"""Google-only accounts add a password with an emailed code; reset no longer leaks the code."""
from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.utils import timezone
from rest_framework.test import APITestCase

from users.choices import TokenType
from users.models import OneTimePassword

User = get_user_model()
AUTH = "/api/v1/auth"
SEND = "notification.services.email.EmailDispatcher.send_set_password"


def make_user(email, password=None):
    user = User.objects.create_user(email=email, password=password or "Old-pass-12345")
    if password is None:
        user.set_unusable_password()  # as Google Sign-In does
    user.is_active = True
    user.is_verified = True
    user.save()
    return user


class SetPasswordTests(APITestCase):
    def setUp(self):
        cache.clear()
        self.user = make_user("google-only@example.com")
        self.client.force_authenticate(self.user)

    def request_code(self):
        with patch(SEND) as send:
            r = self.client.post(f"{AUTH}/set-password/initiate/")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertNotIn("token", r.json())  # the code only goes by email
        return send.call_args.kwargs["otp_code"]

    def test_profile_reports_no_password(self):
        r = self.client.get("/api/v1/user/users/me/")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertFalse(r.json()["has_password"])

    def test_set_password_with_emailed_code(self):
        code = self.request_code()
        r = self.client.post(f"{AUTH}/set-password/", {"otp_code": str(code), "new_password": "N3w-strong-pass!"})
        self.assertEqual(r.status_code, 200, r.content)
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password("N3w-strong-pass!"))
        self.assertTrue(self.client.get("/api/v1/user/users/me/").json()["has_password"])
        # the code is single use, and the endpoint is closed once a password exists
        r = self.client.post(f"{AUTH}/set-password/", {"otp_code": str(code), "new_password": "Other-pass-999!"})
        self.assertEqual(r.status_code, 400)
        self.assertIn("already has a password", r.json()["message"])

    def test_wrong_code_and_lockout(self):
        code = str(self.request_code())
        wrong = "000000" if code != "000000" else "111111"
        for _ in range(4):
            r = self.client.post(f"{AUTH}/set-password/", {"otp_code": wrong, "new_password": "N3w-strong-pass!"})
            self.assertEqual(r.json()["message"], "The code is incorrect.")
        r = self.client.post(f"{AUTH}/set-password/", {"otp_code": wrong, "new_password": "N3w-strong-pass!"})
        self.assertIn("Too many wrong codes", r.json()["message"])
        # even the right code no longer works
        r = self.client.post(f"{AUTH}/set-password/", {"otp_code": code, "new_password": "N3w-strong-pass!"})
        self.assertEqual(r.status_code, 400)
        self.user.refresh_from_db()
        self.assertFalse(self.user.has_usable_password())

    def test_expired_code(self):
        code = self.request_code()
        OneTimePassword.objects.filter(email=self.user.email, token_type=TokenType.SET_PASSWORD).update(
            created=timezone.now() - timedelta(minutes=11))
        r = self.client.post(f"{AUTH}/set-password/", {"otp_code": str(code), "new_password": "N3w-strong-pass!"})
        self.assertIn("expired", r.json()["message"])

    def test_another_users_code_does_not_work(self):
        other = make_user("someone-else@example.com")
        self.client.force_authenticate(other)
        other_code = self.request_code()
        self.client.force_authenticate(self.user)
        self.request_code()
        r = self.client.post(f"{AUTH}/set-password/", {"otp_code": str(other_code), "new_password": "N3w-strong-pass!"})
        # (only succeeds if the two random codes happen to match)
        if str(other_code) != str(OneTimePassword.objects.get(email=self.user.email, token_type=TokenType.SET_PASSWORD).token):
            self.assertEqual(r.status_code, 400)

    def test_weak_password_rejected(self):
        code = self.request_code()
        r = self.client.post(f"{AUTH}/set-password/", {"otp_code": str(code), "new_password": "123"})
        self.assertEqual(r.status_code, 400)

    def test_change_password_cannot_bypass_the_code(self):
        r = self.client.post(f"{AUTH}/change-password/", {"new_password": "N3w-strong-pass!"})
        self.assertEqual(r.status_code, 400)
        self.assertIn("Set Password", r.json()["message"])
        self.user.refresh_from_db()
        self.assertFalse(self.user.has_usable_password())

    def test_requires_login(self):
        self.client.force_authenticate(None)
        self.assertEqual(self.client.post(f"{AUTH}/set-password/initiate/").status_code, 401)


class PasswordUserTests(APITestCase):
    def setUp(self):
        self.user = make_user("has-pass@example.com", password="Old-pass-12345")
        self.client.force_authenticate(self.user)

    def test_users_with_a_password_cannot_use_set_password(self):
        r = self.client.post(f"{AUTH}/set-password/initiate/")
        self.assertEqual(r.status_code, 400)
        self.assertIn("Change Password", r.json()["message"])

    def test_change_password_still_works(self):
        r = self.client.post(f"{AUTH}/change-password/",
                             {"old_password": "Old-pass-12345", "new_password": "N3w-strong-pass!"})
        self.assertEqual(r.status_code, 200, r.content)

    def test_reset_initiate_does_not_return_the_code(self):
        self.client.force_authenticate(None)
        with patch("notification.services.email.EmailDispatcher.send_password_reset"):
            r = self.client.post(f"{AUTH}/reset-password/initiate/", {"email": self.user.email})
        self.assertEqual(r.status_code, 200, r.content)
        self.assertNotIn("token", r.json())
