"""
Unit tests for the /api/auth/login endpoint.

Tests:
- Student login via idNumber returns 200 with a token
- Coordinator login via email returns 200 with role == 'coordinator'
- Adviser, Supervisor, Chairman logins each return 200 with the correct role
- Wrong password returns 401 with error key
- Firestore ResourceExhausted from find_user_by_firebase_uid returns 503 with error key
"""
import sys
import os
import unittest
from unittest.mock import MagicMock, patch
from datetime import datetime, timezone

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

from flask import Flask
from flask_jwt_extended import JWTManager

from routes.auth_routes import auth_bp, set_firebase_service


def _make_app():
    app = Flask(__name__)
    app.config['JWT_SECRET_KEY'] = 'test-secret'
    JWTManager(app)
    app.register_blueprint(auth_bp, url_prefix='/api/auth')
    return app


def _make_svc_for_role(role: str, user_id: str = 'uid-1', email: str = 'user@test.com',
                       id_number: str = 'ID001'):
    """Return a minimal mock FirebaseService for the given role."""
    svc = MagicMock()
    svc.db = MagicMock()
    user_doc = {
        'id': user_id,
        'email': email,
        'idNumber': id_number,
        'name': f'{role.capitalize()} User',
        'role': role,
        'password': 'pass123',
    }
    svc.verify_user.return_value = {'success': True, 'user': dict(user_doc)}
    svc.verify_user_by_id.return_value = {'success': True, 'user': dict(user_doc)}
    svc.find_user_by_firebase_uid.return_value = dict(user_doc)
    svc.find_users_by_email.return_value = [dict(user_doc)]
    return svc


class TestLoginEndpoint(unittest.TestCase):

    def setUp(self):
        self.app = _make_app()
        self.client = self.app.test_client()

    # ── Student login by idNumber ─────────────────────────────────────────────
    def test_student_login_by_id_number(self):
        svc = _make_svc_for_role('student', id_number='STU001')
        set_firebase_service(svc)
        resp = self.client.post('/api/auth/login', json={
            'idNumber': 'STU001',
            'password': 'pass123',
            'role': 'student',
        })
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertIn('token', data)
        self.assertTrue(data.get('success'))

    # ── Coordinator login by email ────────────────────────────────────────────
    @patch('routes.auth_routes._firebase_password_sign_in')
    def test_coordinator_login_by_email(self, mock_fb):
        mock_fb.return_value = {'error': 'user_not_found'}  # fall through to Firestore
        svc = _make_svc_for_role('coordinator', email='coord@test.com')
        set_firebase_service(svc)
        resp = self.client.post('/api/auth/login', json={
            'email': 'coord@test.com',
            'password': 'pass123',
        })
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertEqual(data.get('user', {}).get('role'), 'coordinator')
        self.assertIn('token', data)

    # ── Adviser login ─────────────────────────────────────────────────────────
    @patch('routes.auth_routes._firebase_password_sign_in')
    def test_adviser_login(self, mock_fb):
        mock_fb.return_value = {'error': 'user_not_found'}
        svc = _make_svc_for_role('adviser', email='adviser@test.com')
        set_firebase_service(svc)
        resp = self.client.post('/api/auth/login', json={
            'email': 'adviser@test.com',
            'password': 'pass123',
        })
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertEqual(data.get('user', {}).get('role'), 'adviser')

    # ── Supervisor login ──────────────────────────────────────────────────────
    @patch('routes.auth_routes._firebase_password_sign_in')
    def test_supervisor_login(self, mock_fb):
        mock_fb.return_value = {'error': 'user_not_found'}
        svc = _make_svc_for_role('supervisor', email='super@test.com')
        set_firebase_service(svc)
        resp = self.client.post('/api/auth/login', json={
            'email': 'super@test.com',
            'password': 'pass123',
        })
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertEqual(data.get('user', {}).get('role'), 'supervisor')

    # ── Chairman login ────────────────────────────────────────────────────────
    @patch('routes.auth_routes._firebase_password_sign_in')
    def test_chairman_login(self, mock_fb):
        mock_fb.return_value = {'error': 'user_not_found'}
        svc = _make_svc_for_role('chairman', email='chair@test.com')
        set_firebase_service(svc)
        resp = self.client.post('/api/auth/login', json={
            'email': 'chair@test.com',
            'password': 'pass123',
        })
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertEqual(data.get('user', {}).get('role'), 'chairman')

    # ── Wrong password returns 401 ────────────────────────────────────────────
    @patch('routes.auth_routes._firebase_password_sign_in')
    def test_wrong_password_returns_401(self, mock_fb):
        mock_fb.return_value = {'error': 'wrong_password'}
        svc = MagicMock()
        svc.db = MagicMock()
        svc.verify_user.return_value = {'success': False, 'error': 'Incorrect password. Please try again.'}
        set_firebase_service(svc)
        resp = self.client.post('/api/auth/login', json={
            'email': 'user@test.com',
            'password': 'wrongpassword',
        })
        self.assertEqual(resp.status_code, 401)
        data = resp.get_json()
        self.assertIn('error', data)

    # ── Firestore ResourceExhausted → 503, not 500 ───────────────────────────
    @patch('routes.auth_routes._firebase_password_sign_in')
    def test_firestore_quota_error_returns_503(self, mock_fb):
        mock_fb.return_value = {'uid': 'firebase-uid-1'}
        svc = MagicMock()
        svc.db = MagicMock()
        # Simulate Firestore 429 / quota error from find_user_by_firebase_uid
        svc.find_user_by_firebase_uid.side_effect = Exception('429 Quota exceeded')
        svc.find_users_by_email.side_effect = Exception('429 Quota exceeded')
        set_firebase_service(svc)
        resp = self.client.post('/api/auth/login', json={
            'email': 'user@test.com',
            'password': 'pass123',
        })
        self.assertEqual(resp.status_code, 503)
        data = resp.get_json()
        self.assertIn('error', data)

    # ── Missing password returns 400 ──────────────────────────────────────────
    def test_missing_password_returns_400(self):
        set_firebase_service(MagicMock())
        resp = self.client.post('/api/auth/login', json={'email': 'user@test.com'})
        self.assertEqual(resp.status_code, 400)
        self.assertIn('error', resp.get_json())

    # ── Unhandled exception returns 503 JSON (not 500 HTML) ───────────────────
    @patch('routes.auth_routes._firebase_password_sign_in')
    def test_unhandled_exception_returns_503_json(self, mock_fb):
        mock_fb.side_effect = RuntimeError('Unexpected crash')
        set_firebase_service(MagicMock())
        resp = self.client.post('/api/auth/login', json={
            'email': 'user@test.com',
            'password': 'pass123',
        })
        self.assertEqual(resp.status_code, 503)
        data = resp.get_json()
        self.assertIsNotNone(data)
        self.assertIn('error', data)


if __name__ == '__main__':
    unittest.main()
