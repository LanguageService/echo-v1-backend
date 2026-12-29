"""Unified history endpoint: text, speech and image translations in one list.

Rewritten: the old version used a ``Translation`` model with ``feature_type`` that was
replaced by separate Text/Speech/Image models; the API now reports ``type``.
"""
from django.contrib.auth import get_user_model
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APITestCase

from translation.choices import TranslationMode
from translation.models import SpeechTranslation, TextTranslation

User = get_user_model()


class GeneralTranslationHistoryAPITest(APITestCase):
    def setUp(self):
        self.user = User.objects.create_user(email="history@example.com", password="testpassword123")
        self.user.is_active = True
        self.user.save()
        self.client.force_authenticate(user=self.user)
        self.url = reverse("general_translation_history")

    def test_lists_text_and_speech_with_type(self):
        TextTranslation.objects.create(user=self.user, original_text="Hello", translated_text="Bawo",
                                       original_language="en", target_language="yo")
        SpeechTranslation.objects.create(user=self.user, original_text="Speech", translated_text="Hotuba",
                                         original_language="en", target_language="sw")
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["count"], 2)
        self.assertEqual(sorted(t["type"] for t in response.data["results"]), ["speech", "text"])

    def test_documents_are_not_in_the_short_history(self):
        TextTranslation.objects.create(user=self.user, original_language="en", target_language="ha",
                                       mode=TranslationMode.LARGE)
        self.assertEqual(self.client.get(self.url).data["count"], 0)

    def test_only_own_translations_and_pagination(self):
        other = User.objects.create_user(email="other-history@example.com", password="x-12345678")
        TextTranslation.objects.create(user=other, original_text="Not mine", original_language="en", target_language="yo")
        for i in range(3):
            TextTranslation.objects.create(user=self.user, original_text=f"t{i}", original_language="en", target_language="yo")
        response = self.client.get(self.url, {"limit": 2, "offset": 0})
        self.assertEqual(response.data["count"], 3)
        self.assertEqual(len(response.data["results"]), 2)

    def test_invalid_pagination_is_400(self):
        self.assertEqual(self.client.get(self.url, {"limit": "abc"}).status_code, status.HTTP_400_BAD_REQUEST)

    def test_requires_login(self):
        self.client.force_authenticate(user=None)
        self.assertEqual(self.client.get(self.url).status_code, status.HTTP_401_UNAUTHORIZED)
