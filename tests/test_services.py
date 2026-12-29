from django.test import TestCase
from django.contrib.auth import get_user_model
from django.utils import timezone
from datetime import timedelta
from unittest.mock import patch

from users.services import EmailService, UserStatsService, SecurityService

User = get_user_model()


class EmailServiceTestCase(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            email='emailservice@example.com',
            password='testpass123'
        )
        self.user.first_name = 'Email'
        self.user.last_name = 'Service'
        self.user.save()

    @patch('users.services.send_mail')
    def test_send_verification_email(self, mock_send_mail):
        EmailService.send_verification_email(self.user, '123456')
        mock_send_mail.assert_called_once()
        args, kwargs = mock_send_mail.call_args
        self.assertIn('123456', kwargs['message'])
        self.assertEqual(kwargs['recipient_list'], [self.user.email])

    @patch('users.services.send_mail')
    def test_send_password_reset_email(self, mock_send_mail):
        EmailService.send_password_reset_email(self.user, '654321')
        mock_send_mail.assert_called_once()
        args, kwargs = mock_send_mail.call_args
        self.assertIn('654321', kwargs['message'])

    @patch('users.services.send_mail')
    def test_send_welcome_email(self, mock_send_mail):
        EmailService.send_welcome_email(self.user)
        mock_send_mail.assert_called_once()
        args, kwargs = mock_send_mail.call_args
        self.assertIn('Welcome to LET US ECHO', kwargs['message'])

    @patch('users.services.send_mail')
    def test_send_password_changed_email(self, mock_send_mail):
        EmailService.send_password_changed_email(self.user)
        mock_send_mail.assert_called_once()

    @patch('users.services.send_mail')
    def test_send_email_exception(self, mock_send_mail):
        mock_send_mail.side_effect = Exception("SMTP Error")
        result = EmailService._send_email('test@example.com', 'Subject', 'Body')
        self.assertFalse(result)


class SecurityServiceTestCase(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            email='security@example.com',
            password='testpass123'
        )

    def test_handle_failed_login(self):
        self.assertEqual(self.user.login_attempts, 0)
        SecurityService.handle_failed_login(self.user)
        self.user.refresh_from_db()
        self.assertEqual(self.user.login_attempts, 1)

    def test_handle_failed_login_locks_account(self):
        for _ in range(5):
            SecurityService.handle_failed_login(self.user)
        self.user.refresh_from_db()
        self.assertEqual(self.user.login_attempts, 5)
        self.assertIsNotNone(self.user.account_locked_until)

    def test_handle_successful_login(self):
        self.user.login_attempts = 3
        self.user.account_locked_until = timezone.now() + timedelta(minutes=10)
        self.user.save()

        SecurityService.handle_successful_login(self.user)
        self.user.refresh_from_db()
        self.assertEqual(self.user.login_attempts, 0)
        self.assertIsNotNone(self.user.last_login)
        self.assertIsNone(self.user.account_locked_until)

    def test_check_account_security(self):
        now = timezone.now()
        self.user.is_verified = True
        self.user.account_locked_until = now + timedelta(minutes=10)
        self.user.save()
        ok, message = SecurityService.check_account_security(self.user, '127.0.0.1')
        self.assertFalse(ok)
        self.assertIn('Account locked', message)

        self.user.account_locked_until = now - timedelta(minutes=10)
        self.user.save()
        self.assertEqual(SecurityService.check_account_security(self.user),
                         (True, 'Account security check passed'))

    def test_check_account_security_requires_verified_email(self):
        self.user.is_verified = False
        self.user.save()
        ok, message = SecurityService.check_account_security(self.user)
        self.assertFalse(ok)
        self.assertIn('verify your email', message)


class UserStatsServiceTestCase(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(email='stats@example.com', password='testpass123')
        self.user.user_type = 'customer'
        self.user.save()

    @patch('users.services.UserStatsService._get_user_specific_stats')
    def test_user_statistics(self, mock_get_user_stats):
        mock_get_user_stats.return_value = {'documents': 5}
        self.assertEqual(UserStatsService.get_user_statistics(user=self.user), {'documents': 5})
        self.assertEqual(mock_get_user_stats.call_args.args[0], self.user)

    @patch('users.services.UserStatsService._get_admin_statistics')
    def test_system_statistics(self, mock_get_admin_stats):
        mock_get_admin_stats.return_value = {'total_users': 10}
        self.assertEqual(UserStatsService.get_user_statistics(), {'total_users': 10})

    def test_real_statistics_count_speech_translations(self):
        """Runs the real queries (they used a removed Translation model before)."""
        from translation.choices import TranslationStatus
        from translation.models import SpeechTranslation
        SpeechTranslation.objects.create(user=self.user, original_language='en', target_language='yo',
                                         status=TranslationStatus.COMPLETED, total_processing_time=4.0)
        SpeechTranslation.objects.create(user=self.user, original_language='en', target_language='yo',
                                         status=TranslationStatus.FAILED)
        stats = UserStatsService.get_user_statistics(user=self.user)
        self.assertIn('user_info', stats)
        flat = repr(stats)
        self.assertIn('4.0', flat)  # average voice processing time
        system = UserStatsService.get_user_statistics()
        self.assertIn('system_overview', system)
