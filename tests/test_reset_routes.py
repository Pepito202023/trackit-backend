"""
Unit tests for the student account reset endpoint.

Tests:
- 403 for non-coordinator caller
- 400 for non-student target
- 400 for invalid reset type
- profile reset clears the correct fields
- company reset clears company/supervisor/adviser fields (does not delete company doc)
- attendance reset archives data, deletes attendance docs, zeros completedHours
- account reset sets setup flags correctly
- complete reset triggers all four sub-resets
- audit_logs entry is written on every successful reset
"""

import sys
import os
import unittest
from unittest.mock import MagicMock, patch, call
from datetime import datetime

# Ensure routes package is importable from the backend directory
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

from flask import Flask
from flask_jwt_extended import JWTManager, create_access_token

# Import after path is set
from routes.reset_routes import (
    reset_bp,
    set_firebase_service,
    _reset_profile,
    _reset_company,
    _reset_attendance,
    _reset_account,
    _reset_complete,
    _write_audit_log,
)


def _make_app():
    app = Flask(__name__)
    app.config['JWT_SECRET_KEY'] = 'test-secret'
    JWTManager(app)
    app.register_blueprint(reset_bp, url_prefix='/api/reset')
    return app


def _token(app, identity):
    with app.app_context():
        return create_access_token(identity=identity)


def _make_svc(coordinator_id='coord1', student_id='stu1',
              coordinator_role='coordinator', student_role='student'):
    svc = MagicMock()
    coordinator_doc = {'id': coordinator_id, 'name': 'Coord Name', 'role': coordinator_role}
    student_doc = {'id': student_id, 'name': 'Student Name', 'role': student_role}

    def get_user(uid):
        if uid == coordinator_id:
            return coordinator_doc
        if uid == student_id:
            return student_doc
        return None

    svc.get_user.side_effect = get_user
    svc.db = MagicMock()
    return svc


class TestResetAuth(unittest.TestCase):
    """Permission and input validation tests."""

    def setUp(self):
        self.app = _make_app()
        self.client = self.app.test_client()

    def _post(self, student_id, body, token):
        return self.client.post(
            f'/api/reset/{student_id}',
            json=body,
            headers={'Authorization': f'Bearer {token}'},
        )

    def test_non_coordinator_returns_403(self):
        svc = _make_svc(coordinator_role='student')
        set_firebase_service(svc)
        token = _token(self.app, 'coord1')
        resp = self._post('stu1', {'type': 'profile'}, token)
        self.assertEqual(resp.status_code, 403)
        data = resp.get_json()
        self.assertIn('Permission denied', data.get('error', ''))

    def test_adviser_role_returns_403(self):
        svc = _make_svc(coordinator_role='adviser')
        set_firebase_service(svc)
        token = _token(self.app, 'coord1')
        resp = self._post('stu1', {'type': 'profile'}, token)
        self.assertEqual(resp.status_code, 403)

    def test_non_student_target_returns_400(self):
        svc = _make_svc(student_role='coordinator')
        set_firebase_service(svc)
        token = _token(self.app, 'coord1')
        resp = self._post('stu1', {'type': 'profile'}, token)
        self.assertEqual(resp.status_code, 400)
        data = resp.get_json()
        self.assertIn('not a student', data.get('error', ''))

    def test_invalid_type_returns_400(self):
        svc = _make_svc()
        set_firebase_service(svc)
        token = _token(self.app, 'coord1')
        resp = self._post('stu1', {'type': 'destroy_everything'}, token)
        self.assertEqual(resp.status_code, 400)
        data = resp.get_json()
        self.assertIn('Invalid reset type', data.get('error', ''))

    def test_missing_type_returns_400(self):
        svc = _make_svc()
        set_firebase_service(svc)
        token = _token(self.app, 'coord1')
        resp = self._post('stu1', {}, token)
        self.assertEqual(resp.status_code, 400)


class TestResetHelpers(unittest.TestCase):
    """Unit tests for each _reset_* helper against a mocked Firestore."""

    def _make_svc(self):
        svc = MagicMock()
        svc.db = MagicMock()
        return svc

    def test_profile_reset_clears_profile_fields(self):
        """Profile reset must call update with DELETE_FIELD for profile fields."""
        from firebase_admin import firestore as _fs
        svc = self._make_svc()
        student_doc = {'id': 'stu1', 'name': 'Student', 'role': 'student'}
        _reset_profile(svc, 'stu1', student_doc, 'coord1')
        svc.db.collection.assert_called_with('users')
        update_call_args = svc.db.collection('users').document('stu1').update.call_args
        updated_fields = update_call_args[0][0]
        # Critical identity fields must NOT be in the update
        for kept in ('idNumber', 'email', 'password', 'firebaseUid', 'role', 'status', 'name'):
            self.assertNotIn(kept, updated_fields,
                             f"Field '{kept}' must NOT be cleared by profile reset")
        # Profile fields must be cleared
        for cleared in ('profilePicture', 'facePhotoUrl', 'faceDescriptor', 'personalInfo',
                        'address', 'phone', 'birthdate', 'gender'):
            self.assertIn(cleared, updated_fields,
                          f"Field '{cleared}' must be cleared by profile reset")
        self.assertFalse(updated_fields.get('profileComplete'),
                         "profileComplete must be set to False")

    def test_company_reset_clears_company_fields(self):
        """Company reset must clear company/supervisor/adviser fields on the user doc."""
        from firebase_admin import firestore as _fs
        svc = self._make_svc()
        student_doc = {'id': 'stu1', 'role': 'student'}
        # Simulate no plans
        svc.db.collection('application_plans').where.return_value.get.return_value = []
        _reset_company(svc, 'stu1', student_doc, 'coord1')
        update_calls = svc.db.collection('users').document('stu1').update.call_args_list
        self.assertTrue(len(update_calls) >= 1)
        updated = update_calls[0][0][0]
        for field in ('companyId', 'company', 'companyName', 'supervisorId',
                      'supervisorName', 'adviserId', 'adviserName'):
            self.assertIn(field, updated,
                          f"Field '{field}' must be cleared by company reset")

    def test_company_reset_does_not_delete_company_doc(self):
        """Company reset must never delete a document from hte_profiles or companies."""
        svc = self._make_svc()
        student_doc = {'id': 'stu1', 'role': 'student'}
        svc.db.collection('application_plans').where.return_value.get.return_value = []
        _reset_company(svc, 'stu1', student_doc, 'coord1')
        # Ensure neither 'hte_profiles' nor 'companies' collections were written
        all_collection_calls = [str(c) for c in svc.db.collection.call_args_list]
        self.assertFalse(
            any('hte_profiles' in c or 'companies' in c for c in all_collection_calls),
            "company reset must not touch hte_profiles or companies collections",
        )

    def test_attendance_reset_archives_before_delete(self):
        """Attendance reset must write to reset_archives before deleting docs."""
        svc = self._make_svc()
        student_doc = {'id': 'stu1', 'role': 'student'}

        # Simulate two attendance docs
        doc1 = MagicMock()
        doc1.id = 'att1'
        doc1.to_dict.return_value = {'userId': 'stu1', 'date': '2026-01-01', 'workHours': 8}
        doc2 = MagicMock()
        doc2.id = 'att2'
        doc2.to_dict.return_value = {'userId': 'stu1', 'date': '2026-01-02', 'workHours': 7}

        # Use a persistent dict of mock collections so the same mock is returned each call
        collections = {}
        def collection_side_effect(name):
            if name not in collections:
                mock_coll = MagicMock()
                if name == 'attendance':
                    mock_coll.where.return_value.get.return_value = [doc1, doc2]
                if name == 'reset_archives':
                    # add() returns (update_time, DocumentReference) — return a 2-tuple
                    mock_coll.add.return_value = (MagicMock(), MagicMock())
                collections[name] = mock_coll
            return collections[name]

        svc.db.collection.side_effect = collection_side_effect

        _reset_attendance(svc, 'stu1', student_doc, 'coord1')

        # reset_archives.add must have been called
        archive_coll = collections.get('reset_archives')
        self.assertIsNotNone(archive_coll, "reset_archives collection must be accessed")
        self.assertTrue(archive_coll.add.called,
                        "reset_archives.add must be called before deleting attendance")
        archive_payload = archive_coll.add.call_args[0][0]
        self.assertEqual(archive_payload['resetType'], 'attendance')
        self.assertEqual(archive_payload['studentId'], 'stu1')
        self.assertIn('archivedData', archive_payload)
        self.assertEqual(archive_payload.get('archiveStatus'), 'started',
                         "archiveStatus must be 'started' in the initial archive write")

    def test_attendance_reset_zeros_completed_hours(self):
        """Attendance reset must set completedHours to 0 on the user doc."""
        svc = self._make_svc()
        student_doc = {'id': 'stu1', 'role': 'student'}

        # Use persistent mocks so we can inspect the same instance later
        collections = {}
        def collection_side_effect(name):
            if name not in collections:
                mock_coll = MagicMock()
                if name == 'attendance':
                    mock_coll.where.return_value.get.return_value = []
                if name == 'reset_archives':
                    # add() returns (update_time, DocumentReference) — return a 2-tuple
                    mock_coll.add.return_value = (MagicMock(), MagicMock())
                collections[name] = mock_coll
            return collections[name]

        svc.db.collection.side_effect = collection_side_effect

        _reset_attendance(svc, 'stu1', student_doc, 'coord1')

        users_coll = collections.get('users')
        self.assertIsNotNone(users_coll, "users collection must be accessed")
        users_coll.document('stu1').update.assert_called_with({'completedHours': 0})

    def test_account_reset_sets_flags(self):
        """Account reset must set the correct onboarding flags."""
        svc = self._make_svc()
        student_doc = {'id': 'stu1', 'role': 'student'}
        _reset_account(svc, 'stu1', student_doc, 'coord1')
        update_call = svc.db.collection('users').document('stu1').update.call_args[0][0]
        self.assertFalse(update_call.get('accountSetupComplete'))
        self.assertFalse(update_call.get('profileComplete'))
        self.assertEqual(update_call.get('onboardingStep'), 0)
        self.assertEqual(update_call.get('setupStep'), 0)
        self.assertTrue(update_call.get('mustChangePassword'))

    def test_complete_reset_calls_all_sub_resets(self):
        """Complete reset must invoke profile, company, attendance, and account resets."""
        svc = self._make_svc()
        student_doc = {'id': 'stu1', 'role': 'student'}

        called = []

        import routes.reset_routes as rr

        orig_profile = rr._reset_profile
        orig_company = rr._reset_company
        orig_attendance = rr._reset_attendance
        orig_account = rr._reset_account

        def mock_profile(s, sid, sd, cid): called.append('profile')
        def mock_company(s, sid, sd, cid): called.append('company')
        def mock_attendance(s, sid, sd, cid): called.append('attendance')
        def mock_account(s, sid, sd, cid): called.append('account')

        rr._reset_profile = mock_profile
        rr._reset_company = mock_company
        rr._reset_attendance = mock_attendance
        rr._reset_account = mock_account
        try:
            _reset_complete(svc, 'stu1', student_doc, 'coord1')
        finally:
            rr._reset_profile = orig_profile
            rr._reset_company = orig_company
            rr._reset_attendance = orig_attendance
            rr._reset_account = orig_account

        self.assertIn('profile', called)
        self.assertIn('company', called)
        self.assertIn('attendance', called)
        self.assertIn('account', called)

    def test_write_audit_log(self):
        """_write_audit_log must add a document to audit_logs with correct fields."""
        svc = self._make_svc()
        _write_audit_log(svc, 'coord1', 'Coord Name', 'stu1', 'Student Name', 'profile')
        add_call = svc.db.collection('audit_logs').add
        self.assertTrue(add_call.called)
        payload = add_call.call_args[0][0]
        self.assertEqual(payload['coordinatorId'], 'coord1')
        self.assertEqual(payload['studentId'], 'stu1')
        self.assertEqual(payload['resetType'], 'profile')
        self.assertEqual(payload['action'], 'student_reset')


class TestResetEndpointAuditLog(unittest.TestCase):
    """Integration-style test: audit log is written on a successful reset."""

    def setUp(self):
        self.app = _make_app()
        self.client = self.app.test_client()

    def test_audit_log_written_on_success(self):
        svc = _make_svc()
        # Track collection calls so we can inspect audit_logs.add
        collections = {}
        def collection_side_effect(name):
            if name not in collections:
                mock_coll = MagicMock()
                # attendance returns empty list so _reset_attendance won't fail
                if name == 'attendance':
                    mock_coll.where.return_value.get.return_value = []
                collections[name] = mock_coll
            return collections[name]
        svc.db.collection.side_effect = collection_side_effect
        set_firebase_service(svc)
        token = _token(self.app, 'coord1')
        resp = self.client.post(
            '/api/reset/stu1',
            json={'type': 'account'},
            headers={'Authorization': f'Bearer {token}'},
        )
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertTrue(data.get('success'))
        # Assert that audit_logs.add was actually called
        audit_coll = collections.get('audit_logs')
        self.assertIsNotNone(audit_coll, "audit_logs collection must be accessed")
        self.assertTrue(
            audit_coll.add.called,
            "_write_audit_log must call audit_logs.add; a silently failing audit write "
            "would leave this assertion failing while still returning HTTP 200."
        )


if __name__ == '__main__':
    unittest.main()
