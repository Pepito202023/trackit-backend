"""
Unit tests: auto-hide assigned supervisors/advisers in company forms.

Covers the server-side half of the feature:
  1. GET /api/users/supervisors?available=1 hides supervisors already
     linked to a partner company, while ?include= keeps a company's own
     supervisor visible (edit-form retention).
  2. POST /api/companies rejects a supervisor/adviser already assigned to
     another company (409 duplicate-assignment guard).
  3. POST /api/companies/<id>/assign-supervisor clears the other company
     that still holds the supervisor, so a link never exists on two companies.
"""

import sys
import os
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))


def _make_user(uid, role, name):
    return {'id': uid, 'role': role, 'name': name, 'email': f'{uid}@t.test'}


def _svc_mock():
    svc = MagicMock()
    svc.get_companies.return_value = []
    svc.get_hte_profiles.return_value = []
    svc.get_company_assignment_claims.return_value = []
    svc.claim_company_assignment.return_value = {'success': True}
    svc.release_company_assignment.return_value = {'success': True}
    return svc


class _AppCase(unittest.TestCase):
    def _make_app(self, blueprint, prefix):
        from flask import Flask
        from flask_jwt_extended import JWTManager
        app = Flask(__name__)
        app.config['JWT_SECRET_KEY'] = 'test-secret'
        app.config['TESTING'] = True
        JWTManager(app)
        app.register_blueprint(blueprint, url_prefix=prefix)
        return app

    def _token(self, app, user_id='coord-1'):
        from flask_jwt_extended import create_access_token
        with app.app_context():
            return create_access_token(identity=user_id)


class TestAvailableSupervisors(_AppCase):
    def setUp(self):
        from routes.user_routes import user_bp
        self.app = self._make_app(user_bp, '/api/users')
        self.client = self.app.test_client()
        self.token = self._token(self.app)

    def _svc(self):
        svc = _svc_mock()
        svc.get_user.side_effect = lambda uid: {'id': uid, 'role': 'coordinator', 'name': 'Coord'}
        svc.get_all_users.return_value = [
            _make_user('coord-1', 'coordinator', 'Coord'),
            _make_user('sup-1', 'supervisor', 'Assigned Sup'),
            _make_user('sup-2', 'supervisor', 'Free Sup'),
        ]
        svc.get_companies.return_value = [
            {'id': 'co-1', 'name': 'ACME', 'supervisorId': 'sup-1', 'supervisor': 'Assigned Sup'},
        ]
        return svc

    def _get(self, query, svc):
        with patch('routes.user_routes._get_service', return_value=svc):
            return self.client.get(
                f'/api/users/supervisors{query}',
                headers={'Authorization': f'Bearer {self.token}'},
            )

    def test_available_hides_assigned_supervisor(self):
        resp = self._get('?available=1', self._svc())
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True))
        ids = [s['id'] for s in resp.get_json()]
        self.assertIn('sup-2', ids)
        self.assertNotIn('sup-1', ids)

    def test_include_retains_current_company_supervisor(self):
        resp = self._get('?available=1&include=sup-1', self._svc())
        self.assertEqual(resp.status_code, 200)
        ids = [s['id'] for s in resp.get_json()]
        self.assertIn('sup-1', ids)
        self.assertIn('sup-2', ids)

    def test_without_available_flag_lists_everyone(self):
        resp = self._get('', self._svc())
        self.assertEqual(resp.status_code, 200)
        ids = [s['id'] for s in resp.get_json()]
        self.assertIn('sup-1', ids)
        self.assertIn('sup-2', ids)


class TestCompanyDuplicateGuard(_AppCase):
    def setUp(self):
        from routes.company_routes import company_bp
        self.app = self._make_app(company_bp, '/api/companies')
        self.client = self.app.test_client()
        self.token = self._token(self.app)

    def _svc(self):
        svc = _svc_mock()
        svc.get_user.side_effect = lambda uid: (
            {'id': 'coord-1', 'role': 'coordinator', 'name': 'Coord'} if uid == 'coord-1'
            else {'id': uid, 'role': 'supervisor', 'name': 'Sup ' + uid}
        )
        svc.get_companies.return_value = [
            {'id': 'co-1', 'name': 'ACME', 'supervisorId': 'sup-1', 'supervisor': 'Assigned Sup'},
        ]
        svc.create_company.return_value = {'success': True, 'company': {'id': 'co-2', 'name': 'Beta'}}
        svc.update_company.return_value = {'success': True, 'company': {'id': 'co-1', 'name': 'ACME'}}
        return svc

    def _post(self, path, body, svc):
        with patch('routes.company_routes._get_service', return_value=svc):
            return self.client.post(
                path, json=body,
                headers={'Authorization': f'Bearer {self.token}'},
            )

    def test_create_rejects_assigned_supervisor(self):
        svc = self._svc()
        resp = self._post('/api/companies', {'name': 'Beta', 'supervisorId': 'sup-1'}, svc)
        self.assertEqual(resp.status_code, 409, resp.get_data(as_text=True))
        self.assertIn('already assigned', resp.get_json().get('error', ''))
        svc.create_company.assert_not_called()

    def test_create_accepts_free_supervisor_and_claims_it(self):
        svc = self._svc()
        resp = self._post('/api/companies', {'name': 'Beta', 'supervisorId': 'sup-9'}, svc)
        self.assertEqual(resp.status_code, 201, resp.get_data(as_text=True))
        svc.create_company.assert_called_once()
        svc.claim_company_assignment.assert_called_once()
        self.assertEqual(svc.update_user.call_count, 1)

    def test_assign_supervisor_clears_other_company_record(self):
        svc = self._svc()
        svc.get_company.return_value = {'id': 'co-2', 'name': 'Beta', 'supervisorId': '', 'supervisor': ''}
        resp = self._post('/api/companies/co-2/assign-supervisor',
                          {'supervisorId': 'sup-1', 'supervisorName': 'Assigned Sup'}, svc)
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True))
        cleared = [c for c in svc.update_company.call_args_list
                   if c[0][0] == 'co-1']
        self.assertTrue(cleared, svc.update_company.call_args_list)
        self.assertEqual(cleared[0][0][1].get('supervisorId'), '')
        self.assertEqual(cleared[0][0][1].get('supervisor'), '')
        svc.claim_company_assignment.assert_called_once()


if __name__ == '__main__':
    unittest.main()
