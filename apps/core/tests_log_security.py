"""
Security tests for /api/logs/ endpoint (M-05).

Verifies that global system logs are only accessible to staff users.
Non-staff authenticated users must receive HTTP 403 and must not see
any log content. get_system_logs must not be called for non-staff.
"""

from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import TestCase

from apps.core.logger import add_system_log


class SystemLogsAuthorizationTests(TestCase):
    """Tests for staff-only authorization on /api/logs/."""

    def setUp(self):
        self.non_staff_user = User.objects.create_user(
            username='nonstaff_user', password='pw', is_staff=False,
        )
        self.staff_user = User.objects.create_user(
            username='staff_user', password='pw', is_staff=True,
        )

    def test_non_staff_gets_403_and_marker_not_leaked(self):
        """Non-staff user: 403, no log marker in response, get_system_logs not called."""
        marker = 'M05_SECRET_MARKER_xyz123'
        add_system_log('INFO', 'test.logger', marker)

        self.client.force_login(self.non_staff_user)

        with patch('apps.core.views.get_system_logs') as mock_get_logs:
            response = self.client.get('/api/logs/')

        self.assertEqual(response.status_code, 403)
        self.assertNotIn(marker, response.content.decode())
        mock_get_logs.assert_not_called()

    def test_non_staff_403_before_get_system_logs_called(self):
        """Explicitly verify get_system_logs is never called for non-staff."""
        self.client.force_login(self.non_staff_user)

        with patch('apps.core.views.get_system_logs') as mock_get_logs:
            response = self.client.get('/api/logs/')

        self.assertEqual(response.status_code, 403)
        mock_get_logs.assert_not_called()

    def test_staff_gets_200_and_can_read_logs(self):
        """Staff user: 200 OK and can read logs."""
        marker = 'M05_STAFF_VISIBLE_MARKER_abc789'
        add_system_log('INFO', 'test.logger', marker)

        self.client.force_login(self.staff_user)
        response = self.client.get('/api/logs/')

        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertTrue(data.get('ok'))
        self.assertIn('logs', data)
        # Verify the marker is present in the logs
        log_messages = [entry.get('message', '') for entry in data['logs']]
        self.assertIn(marker, log_messages)

    def test_unauthenticated_user_redirected_to_login(self):
        """Unauthenticated user should be redirected to login (login_required)."""
        response = self.client.get('/api/logs/')
        # Django redirects unauthenticated users to login (302)
        self.assertEqual(response.status_code, 302)
