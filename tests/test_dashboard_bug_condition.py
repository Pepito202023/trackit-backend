"""
Regression Tests for Dashboard Student/Intern Count

**Validates: Requirements 1.1, 1.2, 1.3, 2.1, 2.2**

These tests lock in the fixed behavior of ``get_dashboard_stats``:
the ``totalEmployees`` metric (total interns shown on the dashboard) must be
derived from users with role ``student``, not from the ``employees``
collection (which only holds demo seed data).

Scenario encoded by the fixtures:
- 23 users with role='student' in the users collection
- 2 documents in the employees collection (demo data)

Expected correct behavior:
- totalEmployees == 23
- the users collection is queried with a role=='student' filter
- absentToday is derived from the student total (23), not the employee count (2)
"""

import unittest
import sys
import os
from unittest.mock import MagicMock

# Add parent directory to path to import firebase_service
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

from services.firebase_service import FirebaseService


class TestDashboardStudentCountRegression(unittest.TestCase):
    """
    Regression tests for the student-count bug in get_dashboard_stats.

    With 23 students in the users collection and 2 employees in the
    employees collection, totalEmployees must be 23.
    """

    def setUp(self):
        """Set up test fixtures"""
        self.firebase_service = FirebaseService()

        # Mock the Firestore database
        self.firebase_service.db = MagicMock()

        # Mock for employees collection (must NOT be used for the total)
        mock_employees_collection = MagicMock()
        mock_employee_docs = [MagicMock(), MagicMock()]  # 2 demo employees
        mock_employees_collection.get.return_value = mock_employee_docs

        # Mock for users collection: role='student' query returns 23 docs
        mock_users_collection = MagicMock()
        mock_student_docs = [MagicMock() for _ in range(23)]  # 23 students
        mock_users_query = MagicMock()
        mock_users_query.get.return_value = mock_student_docs
        mock_users_collection.where.return_value = mock_users_query

        # Create mock for attendance collection (for other metrics)
        mock_attendance_collection = MagicMock()
        mock_attendance_collection.where.return_value.get.return_value = []

        # Create mock for reports collection (for pending reports)
        mock_reports_collection = MagicMock()
        mock_reports_collection.where.return_value.get.return_value = []

        # Set up collection routing
        def mock_collection(name):
            if name == 'employees':
                return mock_employees_collection
            elif name == 'users':
                return mock_users_collection
            elif name == 'attendance':
                return mock_attendance_collection
            elif name == 'reports':
                return mock_reports_collection
            return MagicMock()

        self.firebase_service.db.collection = mock_collection
        self.mock_users_collection = mock_users_collection

    def test_total_employees_equals_student_count(self):
        """
        Test that get_dashboard_stats() returns correct totalEmployees count

        **Validates: Requirements 2.1, 2.2**

        - 23 students in users collection (role='student')
        - 2 employees in employees collection
        - Expected: totalEmployees == 23
        """
        result = self.firebase_service.get_dashboard_stats()

        self.assertEqual(
            result['totalEmployees'],
            23,
            f"totalEmployees returns {result['totalEmployees']} instead of 23 "
            f"(the student count in the users collection)"
        )

    def test_student_count_queries_users_collection(self):
        """
        Test that get_dashboard_stats() counts students from the users collection

        **Validates: Requirements 1.1, 1.2, 1.3**

        The total must come from a role=='student' query on the users
        collection, not from the employees collection.
        """
        self.firebase_service.get_dashboard_stats()

        self.mock_users_collection.where.assert_called_with('role', '==', 'student')

    def test_absent_today_uses_student_total(self):
        """
        Test that absentToday calculation uses the student total

        **Validates: Requirements 1.2, 2.2**

        With 0 present and 0 late attendance records today:
        absentToday == 23 (all students absent), not 2.
        """
        result = self.firebase_service.get_dashboard_stats()

        self.assertEqual(
            result['absentToday'],
            23,
            f"absentToday = {result['absentToday']} instead of 23 "
            f"(should be derived from the student total)"
        )


if __name__ == '__main__':
    unittest.main(verbosity=2)
