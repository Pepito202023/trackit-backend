"""
Unit test: update_company falls back to hte_profiles when company ID is absent
from the companies collection.

Covers the code path added in:
  fix: update_company falls back to hte_profiles when id absent from companies

The test creates a FirebaseService whose mock db returns:
  - companies/<id>.exists  -> False
  - hte_profiles/<id>.exists -> True

It then calls update_company and asserts that:
  - the write went to hte_profiles (not companies)
  - the return value has success: True
"""

import sys
import os
import unittest
from unittest.mock import MagicMock

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

from services.firebase_service import FirebaseService


class TestUpdateCompanyHteProfilesFallback(unittest.TestCase):
    """update_company writes to hte_profiles when the ID is not in companies."""

    def _make_svc(self, hte_id='hte-001'):
        svc = FirebaseService()

        # --- companies/<hte_id> does NOT exist ---
        companies_doc_ref = MagicMock()
        companies_doc_snap = MagicMock()
        companies_doc_snap.exists = False
        companies_doc_ref.get.return_value = companies_doc_snap

        # --- hte_profiles/<hte_id> DOES exist ---
        hte_doc_ref = MagicMock()
        hte_doc_snap_before = MagicMock()
        hte_doc_snap_before.exists = True

        # Snapshot returned after update() call
        hte_doc_snap_after = MagicMock()
        hte_doc_snap_after.to_dict.return_value = {
            'name': 'Test HTE Company',
            'supervisorId': 'sup-001',
        }
        # First call to .get() checks existence; second call fetches updated doc
        hte_doc_ref.get.side_effect = [hte_doc_snap_before, hte_doc_snap_after]

        # --- Wire collections ---
        companies_coll = MagicMock()
        companies_coll.document.return_value = companies_doc_ref

        hte_coll = MagicMock()
        hte_coll.document.return_value = hte_doc_ref

        def mock_collection(name):
            if name == 'companies':
                return companies_coll
            if name == 'hte_profiles':
                return hte_coll
            return MagicMock()

        svc.db = MagicMock()
        svc.db.collection.side_effect = mock_collection
        return svc, hte_doc_ref, companies_doc_ref

    def test_writes_to_hte_profiles_when_not_in_companies(self):
        svc, hte_doc_ref, companies_doc_ref = self._make_svc()

        result = svc.update_company('hte-001', {'supervisorId': 'sup-001', 'supervisor': 'Jane'})

        self.assertTrue(result.get('success'), f"Expected success: True, got: {result}")
        # update() must have been called on the hte_profiles doc ref
        hte_doc_ref.update.assert_called_once()
        call_args = hte_doc_ref.update.call_args[0][0]
        self.assertEqual(call_args['supervisorId'], 'sup-001')
        # update() must NOT have been called on the companies doc ref
        companies_doc_ref.update.assert_not_called()

    def test_returned_company_has_correct_id(self):
        svc, _, _ = self._make_svc('hte-002')
        # Rebuild for a different ID
        svc2, hte_ref2, _ = self._make_svc('hte-002')
        result = svc2.update_company('hte-002', {'supervisorId': 'sup-002'})
        self.assertTrue(result.get('success'))
        self.assertEqual(result.get('company', {}).get('id'), 'hte-002')


if __name__ == '__main__':
    unittest.main()
