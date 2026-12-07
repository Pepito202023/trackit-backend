"""
Unit test: assign_supervisor clears the old company's supervisorId when a
supervisor is reassigned to a different company.

Covers the code path added in:
  fix: clear old company supervisorId on supervisor reassignment

The test verifies:
  - update_company is called twice: once to clear the old company and once to
    set the new company's supervisorId.
  - The old company's supervisorId and supervisor fields are cleared.
  - The new company's supervisorId is set to the new supervisor.
  - If the supervisor has no old companyId, only the new company update fires.
"""

import sys
import os
import unittest
from unittest.mock import MagicMock, patch, call

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_app():
    """Create a minimal Flask app with the company blueprint registered."""
    from flask import Flask
    from flask_jwt_extended import JWTManager
    from routes.company_routes import company_bp

    app = Flask(__name__)
    app.config['JWT_SECRET_KEY'] = 'test-secret'
    app.config['TESTING'] = True
    JWTManager(app)
    app.register_blueprint(company_bp, url_prefix='/api/companies')
    return app


def _make_access_token(app, user_id='coord-1'):
    from flask_jwt_extended import create_access_token
    with app.app_context():
        return create_access_token(identity=user_id)


def _build_svc_mock(supervisor_old_company_id, new_company_id='new-co-1'):
    """Return a FirebaseService mock configured for a reassignment scenario."""
    svc = MagicMock()

    coordinator = {
        'id': 'coord-1',
        'role': 'coordinator',
        'name': 'Test Coordinator',
    }

    supervisor = {
        'id': 'sup-1',
        'role': 'supervisor',
        'name': 'Jane Supervisor',
        'companyId': supervisor_old_company_id,
    }

    new_company = {
        'id': new_company_id,
        'name': 'New HTE Company',
        'supervisorId': '',
        'supervisor': '',
    }

    svc.get_user.side_effect = lambda uid: (
        coordinator if uid == 'coord-1' else
        supervisor  if uid == 'sup-1'  else
        None
    )
    svc.get_company.return_value = new_company
    svc.update_company.return_value = {'success': True, 'company': new_company}
    svc.update_user.return_value = {'success': True}

    return svc


class TestAssignSupervisorOldCompanyClear(unittest.TestCase):
    """assign_supervisor clears supervisorId on the old company when reassigning."""

    def setUp(self):
        self.app = _make_app()
        self.client = self.app.test_client()
        self.token = _make_access_token(self.app)

    def _post(self, company_id, body, svc_mock):
        with patch('routes.company_routes._get_service', return_value=svc_mock):
            return self.client.post(
                f'/api/companies/{company_id}/assign-supervisor',
                json=body,
                headers={'Authorization': f'Bearer {self.token}'},
            )

    # ------------------------------------------------------------------
    # Case 1: supervisor already assigned to a *different* old company
    # ------------------------------------------------------------------
    def test_clears_old_company_on_reassignment(self):
        old_company_id = 'old-co-1'
        new_company_id = 'new-co-1'
        svc = _build_svc_mock(supervisor_old_company_id=old_company_id,
                               new_company_id=new_company_id)

        resp = self._post(new_company_id,
                          {'supervisorId': 'sup-1', 'supervisorName': 'Jane Supervisor'},
                          svc)

        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True))

        # update_company must be called twice
        self.assertEqual(svc.update_company.call_count, 2,
                         f"Expected 2 update_company calls, got: {svc.update_company.call_args_list}")

        # First call: clear the old company
        first_call_id, first_call_data = svc.update_company.call_args_list[0][0]
        self.assertEqual(first_call_id, old_company_id)
        self.assertEqual(first_call_data.get('supervisorId'), '')
        self.assertEqual(first_call_data.get('supervisor'), '')

        # Second call: set the new company
        second_call_id, second_call_data = svc.update_company.call_args_list[1][0]
        self.assertEqual(second_call_id, new_company_id)
        self.assertEqual(second_call_data.get('supervisorId'), 'sup-1')

    # ------------------------------------------------------------------
    # Case 2: supervisor has no previous companyId — only one update fires
    # ------------------------------------------------------------------
    def test_no_old_company_clear_when_not_previously_assigned(self):
        svc = _build_svc_mock(supervisor_old_company_id='',
                               new_company_id='new-co-1')

        resp = self._post('new-co-1',
                          {'supervisorId': 'sup-1', 'supervisorName': 'Jane Supervisor'},
                          svc)

        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True))

        # Only one update_company call: for the new company
        self.assertEqual(svc.update_company.call_count, 1,
                         f"Expected 1 update_company call, got: {svc.update_company.call_args_list}")
        called_id = svc.update_company.call_args_list[0][0][0]
        self.assertEqual(called_id, 'new-co-1')

    # ------------------------------------------------------------------
    # Case 3: same company reassignment — no old-company clear call
    # ------------------------------------------------------------------
    def test_no_old_company_clear_when_same_company(self):
        same_company_id = 'same-co-1'
        svc = _build_svc_mock(supervisor_old_company_id=same_company_id,
                               new_company_id=same_company_id)

        resp = self._post(same_company_id,
                          {'supervisorId': 'sup-1', 'supervisorName': 'Jane Supervisor'},
                          svc)

        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True))

        # Only one update_company call (for the new company, same as old)
        self.assertEqual(svc.update_company.call_count, 1,
                         f"Expected 1 update_company call, got: {svc.update_company.call_args_list}")


if __name__ == '__main__':
    unittest.main()
