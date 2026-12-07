"""
Unit tests for the student account reset endpoint.

Tests:
- 403 for non-coordinator caller
- 400 for non-student target
- 400 for invalid reset type
- profile reset clears the correct fields
- company reset clears company/supervisor/adviser fields (does not delete company doc)
- attendance reset archives data (chunked), deletes attendance docs, zeros completedHours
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


def _make_archive_mock():
    """Return a fully wired mock for the reset_archives collection.

    The chunked backup flow does:
      reset_archives.add(metadata)          -> (update_time, meta_ref)
      meta_ref.update({'backupId': ...})
      meta_ref.collection('chunks')         -> chunks_subcoll
      chunks_subcoll.document(str(i)).set(chunk_doc)
      chunks_subcoll.get()                  -> [chunk_snap, ...]   (dynamic)
      meta_ref.update({'status': 'complete'})

    chunks_subcoll.get() dynamically returns as many snaps as have been
    written via chunks_subcoll.document(...).set(...), so the verification
    step in _backup_data_chunked always passes for any number of chunks.
    """
    archive_coll = MagicMock()
    meta_ref = MagicMock()
    meta_ref.id = 'backup123'

    # Track written chunks so get() reflects what was set()
    written_chunks = []

    chunks_doc_mock = MagicMock()

    def _doc_set(chunk_doc):
        snap = MagicMock()
        snap.to_dict.return_value = chunk_doc
        written_chunks.append(snap)

    chunks_doc_mock.set.side_effect = _doc_set

    chunks_subcoll = MagicMock()
    chunks_subcoll.document.return_value = chunks_doc_mock
    chunks_subcoll.get.side_effect = lambda: list(written_chunks)

    meta_ref.collection.return_value = chunks_subcoll

    # add() returns (update_time, DocumentReference)
    archive_coll.add.return_value = (MagicMock(), meta_ref)
    return archive_coll, meta_ref, chunks_subcoll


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
        # face_data query returns empty list
        svc.db.collection('face_data').where.return_value.limit.return_value.get.return_value = []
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
        # Simulate no plans — pagination: first page returns empty
        svc.db.collection('application_plans').where.return_value.limit.return_value.get.return_value = []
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
        svc.db.collection('application_plans').where.return_value.limit.return_value.get.return_value = []
        _reset_company(svc, 'stu1', student_doc, 'coord1')
        # Ensure neither 'hte_profiles' nor 'companies' collections were written
        all_collection_calls = [str(c) for c in svc.db.collection.call_args_list]
        self.assertFalse(
            any('hte_profiles' in c or 'companies' in c for c in all_collection_calls),
            "company reset must not touch hte_profiles or companies collections",
        )

    def _make_attendance_svc(self, att_docs=None):
        """Build a service mock wired for the chunked backup attendance flow."""
        svc = self._make_svc()
        collections = {}

        archive_coll, meta_ref, chunks_subcoll = _make_archive_mock()

        def collection_side_effect(name):
            if name not in collections:
                mock_coll = MagicMock()
                if name == 'attendance':
                    docs = att_docs or []
                    # Paginated: first page returns docs, second returns empty
                    first_call = True
                    def _limit_side(n, _first=[True]):
                        lim = MagicMock()
                        if _first[0]:
                            _first[0] = False
                            lim.get.return_value = docs
                            lim.start_after.return_value.get.return_value = []
                        else:
                            lim.get.return_value = []
                        return lim
                    mock_coll.where.return_value.limit.side_effect = _limit_side
                    mock_coll.where.return_value.limit.return_value.get.return_value = docs
                if name == 'reset_archives':
                    mock_coll = archive_coll
                collections[name] = mock_coll
            return collections[name]

        svc.db.collection.side_effect = collection_side_effect
        return svc, collections, archive_coll, meta_ref, chunks_subcoll

    def test_attendance_reset_archives_before_delete(self):
        """Attendance reset must write to reset_archives before deleting docs."""
        doc1 = MagicMock()
        doc1.id = 'att1'
        doc1.to_dict.return_value = {'userId': 'stu1', 'date': '2026-01-01', 'workHours': 8}
        doc2 = MagicMock()
        doc2.id = 'att2'
        doc2.to_dict.return_value = {'userId': 'stu1', 'date': '2026-01-02', 'workHours': 7}

        svc, collections, archive_coll, meta_ref, chunks_subcoll = \
            self._make_attendance_svc([doc1, doc2])
        student_doc = {'id': 'stu1', 'role': 'student'}

        _reset_attendance(svc, 'stu1', student_doc, 'coord1')

        # reset_archives.add must have been called with metadata
        self.assertTrue(archive_coll.add.called,
                        "reset_archives.add must be called before deleting attendance")
        archive_payload = archive_coll.add.call_args[0][0]
        self.assertEqual(archive_payload['resetType'], 'attendance')
        self.assertEqual(archive_payload['studentId'], 'stu1')
        self.assertIn('totalChunks', archive_payload,
                      "metadata must include totalChunks")
        self.assertIn('originalDataSize', archive_payload,
                      "metadata must include originalDataSize")
        self.assertEqual(archive_payload.get('status'), 'pending',
                         "initial metadata status must be 'pending'")

        # Chunks subcollection must have been written
        self.assertTrue(meta_ref.collection.called,
                        "chunks subcollection must be accessed on meta_ref")

        # meta_ref.update must have been called with status='complete'
        update_calls = [str(c) for c in meta_ref.update.call_args_list]
        self.assertTrue(
            any('complete' in c for c in update_calls),
            "metadata must be marked status='complete' after all chunks are written",
        )

    def test_attendance_reset_zeros_completed_hours(self):
        """Attendance reset must set completedHours to 0 on the user doc."""
        svc, collections, archive_coll, meta_ref, chunks_subcoll = \
            self._make_attendance_svc([])
        student_doc = {'id': 'stu1', 'role': 'student'}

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
                # attendance returns empty list (paginated: first page empty)
                if name == 'attendance':
                    mock_coll.where.return_value.limit.return_value.get.return_value = []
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


class TestRestoreEndpoint(unittest.TestCase):
    """Tests for the POST /api/reset/restore/<backup_id> endpoint."""

    def setUp(self):
        self.app = _make_app()
        self.client = self.app.test_client()

    def _post_restore(self, backup_id, token):
        return self.client.post(
            f'/api/reset/restore/{backup_id}',
            headers={'Authorization': f'Bearer {token}'},
        )

    def _make_restore_svc(self, backup_meta=None, chunks=None, exists=True):
        """Build a service mock for the restore flow."""
        svc = _make_svc()
        collections = {}

        # Build the meta snapshot
        meta_snap = MagicMock()
        meta_snap.exists = exists
        if backup_meta is not None:
            meta_snap.to_dict.return_value = backup_meta

        # Build chunk snapshots
        chunk_snaps = []
        for chunk_data in (chunks or []):
            snap = MagicMock()
            snap.to_dict.return_value = chunk_data
            chunk_snaps.append(snap)

        meta_ref = MagicMock()
        meta_ref.get.return_value = meta_snap

        chunks_subcoll = MagicMock()
        chunks_subcoll.get.return_value = chunk_snaps
        meta_ref.collection.return_value = chunks_subcoll

        archive_coll = MagicMock()
        archive_coll.document.return_value = meta_ref

        def collection_side_effect(name):
            if name not in collections:
                mock_coll = MagicMock()
                if name == 'reset_archives':
                    mock_coll = archive_coll
                collections[name] = mock_coll
            return collections[name]

        svc.db.collection.side_effect = collection_side_effect
        return svc, collections

    def test_restore_missing_backup_returns_404(self):
        """Restore with unknown backup_id must return 404."""
        svc, _ = self._make_restore_svc(exists=False)
        set_firebase_service(svc)
        token = _token(self.app, 'coord1')
        resp = self._post_restore('nonexistent', token)
        self.assertEqual(resp.status_code, 404)
        data = resp.get_json()
        self.assertIn('not found', data.get('error', '').lower())

    def test_restore_pending_backup_returns_400(self):
        """Restore with status != 'complete' must return 400."""
        meta = {
            'status': 'pending',
            'totalChunks': 1,
            'studentId': 'stu1',
        }
        svc, _ = self._make_restore_svc(backup_meta=meta, chunks=[], exists=True)
        set_firebase_service(svc)
        token = _token(self.app, 'coord1')
        resp = self._post_restore('backup123', token)
        self.assertEqual(resp.status_code, 400)
        data = resp.get_json()
        self.assertIn('pending', data.get('error', ''))

    def test_restore_chunk_count_mismatch_returns_400(self):
        """Restore where actual chunk count != totalChunks must return 400."""
        meta = {
            'status': 'complete',
            'totalChunks': 3,
            'studentId': 'stu1',
        }
        # Provide only 2 chunks when metadata says 3
        chunks = [
            {'chunkIndex': 0, 'data': [{'id': 'a1', 'userId': 'stu1'}]},
            {'chunkIndex': 1, 'data': [{'id': 'a2', 'userId': 'stu1'}]},
        ]
        svc, _ = self._make_restore_svc(backup_meta=meta, chunks=chunks, exists=True)
        set_firebase_service(svc)
        token = _token(self.app, 'coord1')
        resp = self._post_restore('backup123', token)
        self.assertEqual(resp.status_code, 400)
        data = resp.get_json()
        self.assertIn('incomplete', data.get('error', '').lower())

    def test_restore_happy_path(self):
        """Restore with a valid complete backup must return 200 and restoredRecords."""
        meta = {
            'status': 'complete',
            'totalChunks': 2,
            'studentId': 'stu1',
        }
        chunks = [
            {'chunkIndex': 0, 'data': [
                {'id': 'att1', 'userId': 'stu1', 'date': '2026-01-01'},
                {'id': 'att2', 'userId': 'stu1', 'date': '2026-01-02'},
            ]},
            {'chunkIndex': 1, 'data': [
                {'id': 'att3', 'userId': 'stu1', 'date': '2026-01-03'},
            ]},
        ]
        svc, collections = self._make_restore_svc(backup_meta=meta, chunks=chunks, exists=True)

        # Wire attendance collection for batch writes
        att_ref_mock = MagicMock()
        att_coll_mock = MagicMock()
        att_coll_mock.document.return_value = att_ref_mock

        def collection_side_effect(name):
            if name == 'attendance':
                return att_coll_mock
            if name == 'reset_archives':
                return svc.db.collection.side_effect.__self__ if False else \
                    list(svc.db.collection.call_args_list  # just go through the mock
                        if False else [None])[0] or MagicMock()
            return MagicMock()

        # Simpler: re-use the already-wired side_effect and add attendance
        orig_side_effect = svc.db.collection.side_effect

        def patched_side_effect(name):
            if name == 'attendance':
                return att_coll_mock
            return orig_side_effect(name)

        svc.db.collection.side_effect = patched_side_effect
        set_firebase_service(svc)

        token = _token(self.app, 'coord1')
        resp = self._post_restore('backup123', token)
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertTrue(data.get('success'))
        self.assertEqual(data.get('restoredRecords'), 3)
        self.assertEqual(data.get('studentId'), 'stu1')

    def test_restore_non_coordinator_returns_403(self):
        """Non-coordinator caller must be rejected with 403."""
        svc = _make_svc(coordinator_role='student')
        set_firebase_service(svc)
        token = _token(self.app, 'coord1')
        resp = self._post_restore('backup123', token)
        self.assertEqual(resp.status_code, 403)


if __name__ == '__main__':
    unittest.main()
