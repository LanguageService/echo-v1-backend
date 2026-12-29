"""Google Sign-In only accepts ID tokens issued for Echo's own OAuth clients.

Tokens are real RS256 JWTs signed with a throwaway key; only the download of Google's
public keys is stubbed, so google-auth's signature/expiry/issuer/audience checks all run.
"""
import time
from unittest.mock import patch

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from django.conf import settings
from django.contrib.auth import get_user_model
from google.auth import crypt, jwt
from rest_framework.test import APITestCase

User = get_user_model()
URL = "/api/v1/auth/google/"

_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
_PRIVATE_PEM = _KEY.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                  serialization.NoEncryption())
_PUBLIC_PEM = _KEY.public_key().public_bytes(serialization.Encoding.PEM,
                                             serialization.PublicFormat.SubjectPublicKeyInfo)


def google_token(aud, email="person@example.com", email_verified=True):
    now = int(time.time())
    claims = {
        "iss": "https://accounts.google.com", "aud": aud, "sub": "1234567890",
        "email": email, "email_verified": email_verified,
        "given_name": "Ada", "family_name": "Obi", "iat": now, "exp": now + 600,
    }
    signer = crypt.RSASigner.from_string(_PRIVATE_PEM, key_id="test-key")
    return jwt.encode(signer, claims).decode()


@patch("google.oauth2.id_token._fetch_certs", lambda request, url: {"test-key": _PUBLIC_PEM})
@patch("notification.services.email.EmailDispatcher.send_onboarding")
class GoogleLoginAudienceTests(APITestCase):
    def test_token_for_our_web_client_logs_in(self, _mail):
        r = self.client.post(URL, {"id_token": google_token(settings.GOOGLE_CLIENT_IDS[0])}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertIn("access", r.json()["data"]["token"])
        self.assertFalse(User.objects.get(email="person@example.com").has_usable_password())

    def test_token_for_our_ios_client_logs_in(self, _mail):
        r = self.client.post(URL, {"id_token": google_token(settings.GOOGLE_CLIENT_IDS[1])}, format="json")
        self.assertEqual(r.status_code, 200, r.content)

    def test_token_issued_for_another_app_is_rejected(self, _mail):
        victim = User.objects.create_user(email="person@example.com", password="Pass-12345678")
        r = self.client.post(URL, {"id_token": google_token("999-other-app.apps.googleusercontent.com")},
                             format="json")
        self.assertEqual(r.status_code, 400)
        self.assertEqual(r.json()["message"], "Invalid Google token")
        self.assertNotIn("data", r.json())
        victim.refresh_from_db()
        self.assertTrue(victim.has_usable_password())

    def test_unverified_google_email_is_rejected(self, _mail):
        r = self.client.post(URL, {"id_token": google_token(settings.GOOGLE_CLIENT_IDS[0], email_verified=False)},
                             format="json")
        self.assertEqual(r.status_code, 400)
        self.assertIn("not verified", r.json()["message"])
        self.assertFalse(User.objects.filter(email="person@example.com").exists())
