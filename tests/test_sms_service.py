"""Unit tests for backend/services/sms_service.py"""

import os
import sys
import unittest
from unittest.mock import patch, MagicMock

# Ensure the backend package root is on the path when tests are run from the
# backend/ directory (pytest discovers from there).
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from services.sms_service import (
    validate_ph_number,
    normalize_ph_number,
    build_account_sms,
    send_sms,
)


class TestValidatePhNumber(unittest.TestCase):

    def test_validate_ph_number_valid(self):
        self.assertTrue(validate_ph_number('09171234567'))
        self.assertTrue(validate_ph_number('+639171234567'))

    def test_validate_ph_number_invalid(self):
        self.assertFalse(validate_ph_number('12345'))
        self.assertFalse(validate_ph_number('639171234567'))
        self.assertFalse(validate_ph_number(''))


class TestNormalizePhNumber(unittest.TestCase):

    def test_normalize(self):
        # PhilSMS expects 639XXXXXXXXX (no leading +)
        self.assertEqual(normalize_ph_number('09171234567'), '639171234567')
        self.assertEqual(normalize_ph_number('+639171234567'), '639171234567')


class TestBuildAccountSms(unittest.TestCase):

    def test_build_account_sms_contains_fields(self):
        msg = build_account_sms('Juan Cruz', 'student', '2024-001', 'j@test.com')
        self.assertIn('Juan Cruz', msg)
        self.assertIn('Student', msg)
        self.assertIn('2024-001', msg)
        self.assertIn('j@test.com', msg)

    def test_build_account_sms_blank_id_number(self):
        msg = build_account_sms('Maria Reyes', 'adviser', '', 'm@test.com')
        self.assertIn('N/A', msg)
        self.assertIn('Adviser', msg)


class TestSendSms(unittest.TestCase):

    def test_send_sms_not_configured(self):
        """With no API token set, send_sms uses simulate mode and returns (True, None)."""
        with patch('services.sms_service._ensure_dotenv'):
            old = os.environ.pop('PHILSMS_API_TOKEN', None)
            os.environ['PHILSMS_API_TOKEN'] = ''
            try:
                with patch('requests.post') as mock_post:
                    ok, err = send_sms('09171234567', 'test')
                    self.assertTrue(ok)   # simulate mode succeeds
                    self.assertIsNone(err)
                    mock_post.assert_not_called()  # no real HTTP call
            finally:
                if old is not None:
                    os.environ['PHILSMS_API_TOKEN'] = old
                else:
                    os.environ.pop('PHILSMS_API_TOKEN', None)

    def test_send_sms_success(self):
        """With a valid API token and a 200 success response, send_sms returns (True, None)."""
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {'status': 'success', 'data': 'ok'}
        with patch('services.sms_service._ensure_dotenv'):
            with patch.dict(os.environ, {'PHILSMS_API_TOKEN': 'test_token_123'}):
                with patch('requests.post', return_value=mock_resp) as mock_post:
                    ok, err = send_sms('09171234567', 'hello')
                    self.assertTrue(ok)
                    self.assertIsNone(err)
                    mock_post.assert_called_once()

    def test_send_sms_api_error(self):
        """A 400 response causes send_sms to return (False, ...)."""
        mock_resp = MagicMock()
        mock_resp.status_code = 400
        mock_resp.text = 'Bad request'
        with patch('services.sms_service._ensure_dotenv'):
            with patch.dict(os.environ, {'PHILSMS_API_TOKEN': 'test_token_123'}):
                with patch('requests.post', return_value=mock_resp):
                    ok, err = send_sms('09171234567', 'hello')
                    self.assertFalse(ok)
                    self.assertIsNotNone(err)

    def test_send_sms_invalid_number(self):
        """An invalid number causes send_sms to return (False, ...) without calling requests."""
        with patch('requests.post') as mock_post:
            ok, err = send_sms('12345', 'hello')
            self.assertFalse(ok)
            self.assertIsNotNone(err)
            mock_post.assert_not_called()


if __name__ == '__main__':
    unittest.main()
