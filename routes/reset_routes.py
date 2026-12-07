"""
TrackIt System - Student Account Reset Routes
Coordinator-only endpoint to reset various parts of a student's account.
"""

from flask import Blueprint, request, jsonify
from flask_jwt_extended import jwt_required, get_jwt_identity
from datetime import datetime, timezone, timedelta
from services.firebase_service import FirebaseService

reset_bp = Blueprint('reset', __name__)

_firebase_service = None

ROLE_ALIASES = {'admin': 'coordinator', 'employee': 'adviser'}

VALID_RESET_TYPES = {'profile', 'company', 'attendance', 'account', 'complete'}

PH_TZ = timezone(timedelta(hours=8))


def set_firebase_service(service: FirebaseService):
    global _firebase_service
    _firebase_service = service


def _get_service() -> FirebaseService:
    global _firebase_service
    if _firebase_service is None:
        _firebase_service = FirebaseService()
    return _firebase_service


def _effective_role(role: str) -> str:
    r = (role or '').strip().lower()
    return ROLE_ALIASES.get(r, r)


# ── Reset helpers ─────────────────────────────────────────────────────────────

def _reset_profile(svc: FirebaseService, student_id: str, student_doc: dict, coordinator_id: str):
    """Clear editable profile fields; keep identity fields.

    Also deletes any documents from the face_data collection owned by this student,
    so face embeddings stored there do not survive a profile reset.
    """
    from firebase_admin import firestore as _fs

    fields_to_clear = {
        'profilePicture': _fs.DELETE_FIELD,
        'avatar': _fs.DELETE_FIELD,
        'facePhotoUrl': _fs.DELETE_FIELD,
        'faceDescriptor': _fs.DELETE_FIELD,
        'faceData': _fs.DELETE_FIELD,
        'faceThumb': _fs.DELETE_FIELD,
        'faceEncoding': _fs.DELETE_FIELD,
        'facePhotoBase64': _fs.DELETE_FIELD,
        'personalInfo': _fs.DELETE_FIELD,
        'address': _fs.DELETE_FIELD,
        'phone': _fs.DELETE_FIELD,
        'birthdate': _fs.DELETE_FIELD,
        'gender': _fs.DELETE_FIELD,
        'schoolYear': _fs.DELETE_FIELD,
        'semester': _fs.DELETE_FIELD,
        'section': _fs.DELETE_FIELD,
        'bio': _fs.DELETE_FIELD,
        '_tempPw': _fs.DELETE_FIELD,
        '_emailSent': _fs.DELETE_FIELD,
        'profileComplete': False,
    }
    # Delete any face_data collection documents belonging to this student first.
    # Documents are keyed arbitrarily but carry a userId field — query by that.
    face_docs = svc.db.collection('face_data').where('userId', '==', student_id).get()
    face_batch = svc.db.batch()
    for doc in face_docs:
        face_batch.delete(doc.reference)
    face_batch.commit()

    # Clear profile fields from the users doc (this call last so tests can assert it).
    svc.db.collection('users').document(student_id).update(fields_to_clear)


def _reset_company(svc: FirebaseService, student_id: str, student_doc: dict, coordinator_id: str):
    """Clear HTE company, supervisor, and adviser links from the student's user doc.
    Also un-assign all application_plans for this student regardless of their current status,
    so a complete reset returns the student to a blank slate with no plan history assigned."""
    from firebase_admin import firestore as _fs

    company_fields = {
        'companyId': _fs.DELETE_FIELD,
        'company': _fs.DELETE_FIELD,
        'companyName': _fs.DELETE_FIELD,
        'supervisorId': _fs.DELETE_FIELD,
        'supervisorName': _fs.DELETE_FIELD,
        'adviserId': _fs.DELETE_FIELD,
        'adviserName': _fs.DELETE_FIELD,
    }
    svc.db.collection('users').document(student_id).update(company_fields)

    # Un-assign ALL application_plans for this student (assigned, pending, rejected, draft)
    # so the student's internship assignment and application status are fully reset.
    plans_ref = svc.db.collection('application_plans')
    all_plans = plans_ref.where('studentId', '==', student_id).get()
    batch = svc.db.batch()
    for plan_doc in all_plans:
        batch.update(plan_doc.reference, {
            'status': 'reset',
            'assignedHteId': _fs.DELETE_FIELD,
            'assignedHteName': _fs.DELETE_FIELD,
            'assignedAt': _fs.DELETE_FIELD,
            'assignedBy': _fs.DELETE_FIELD,
        })
    batch.commit()


def _reset_attendance(svc: FirebaseService, student_id: str, student_doc: dict, coordinator_id: str):
    """Archive all attendance records, delete them, and zero completedHours.

    Uses a two-phase archiveStatus marker so a crash mid-delete is detectable:
      archiveStatus='started'  — written before any delete batch begins
      archiveStatus='complete' — written after all batches and the hours update succeed
    Any archive document left in 'started' state indicates an incomplete operation.
    """
    from firebase_admin import firestore as _fs

    # Fetch all attendance docs for this student
    attendance_ref = svc.db.collection('attendance')
    att_docs = list(attendance_ref.where('userId', '==', student_id).get())
    att_data = [{'id': doc.id, **doc.to_dict()} for doc in att_docs]

    # Write archive document with status='started' BEFORE any deletions
    now_iso = datetime.now(PH_TZ).isoformat()
    _update_time, archive_doc_ref = svc.db.collection('reset_archives').add({
        'coordinatorId': coordinator_id,
        'studentId': student_id,
        'resetType': 'attendance',
        'timestamp': now_iso,
        'archivedData': att_data,
        'archiveStatus': 'started',
    })

    # Delete attendance docs in batches of 450
    chunk_size = 450
    for i in range(0, len(att_docs), chunk_size):
        chunk = att_docs[i:i + chunk_size]
        batch = svc.db.batch()
        for doc in chunk:
            batch.delete(doc.reference)
        batch.commit()

    # Zero out accumulated hours
    svc.db.collection('users').document(student_id).update({'completedHours': 0})

    # Mark archive as complete — any document left in 'started' signals an incomplete run
    archive_doc_ref.update({'archiveStatus': 'complete'})


def _reset_account(svc: FirebaseService, student_id: str, student_doc: dict, coordinator_id: str):
    """Reset account setup/onboarding flags so the student must complete setup again."""
    svc.db.collection('users').document(student_id).update({
        'accountSetupComplete': False,
        'profileComplete': False,
        'onboardingStep': 0,
        'setupStep': 0,
        'mustChangePassword': True,
    })


def _reset_complete(svc: FirebaseService, student_id: str, student_doc: dict, coordinator_id: str):
    """Perform all four resets in sequence: attendance, company, profile, account."""
    _reset_attendance(svc, student_id, student_doc, coordinator_id)
    _reset_company(svc, student_id, student_doc, coordinator_id)
    _reset_profile(svc, student_id, student_doc, coordinator_id)
    _reset_account(svc, student_id, student_doc, coordinator_id)


def _write_audit_log(svc: FirebaseService, coordinator_id: str, coordinator_name: str,
                     student_id: str, student_name: str, reset_type: str):
    """Write an audit log entry to the audit_logs collection."""
    svc.db.collection('audit_logs').add({
        'coordinatorId': coordinator_id,
        'coordinatorName': coordinator_name,
        'studentId': student_id,
        'studentName': student_name,
        'resetType': reset_type,
        'timestamp': datetime.now(PH_TZ).isoformat(),
        'action': 'student_reset',
    })


# ── Main endpoint ─────────────────────────────────────────────────────────────

_RESET_DISPATCH = {
    'profile': _reset_profile,
    'company': _reset_company,
    'attendance': _reset_attendance,
    'account': _reset_account,
    'complete': _reset_complete,
}


@reset_bp.route('/<student_id>', methods=['POST'])
@jwt_required()
def reset_student(student_id):
    """Reset a student's account data. Coordinator-only."""
    svc = _get_service()

    # 1. Verify caller is coordinator
    current_user_id = get_jwt_identity()
    caller = svc.get_user(current_user_id)
    if not caller:
        return jsonify({'error': 'Caller not found'}), 401
    if _effective_role(caller.get('role', '')) != 'coordinator':
        return jsonify({'error': 'Permission denied'}), 403

    # 2. Fetch and verify target is a student
    student_doc = svc.get_user(student_id)
    if not student_doc:
        return jsonify({'error': 'Student not found'}), 404
    if _effective_role(student_doc.get('role', '')) != 'student':
        return jsonify({'error': 'Target user is not a student'}), 400

    # 3. Validate reset type
    body = request.get_json(silent=True) or {}
    reset_type = body.get('type', '').strip().lower()
    if reset_type not in VALID_RESET_TYPES:
        return jsonify({'error': f'Invalid reset type. Must be one of: {", ".join(sorted(VALID_RESET_TYPES))}'}), 400

    # 4. Perform reset
    try:
        handler = _RESET_DISPATCH[reset_type]
        handler(svc, student_id, student_doc, current_user_id)
    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify({'error': f'Reset failed: {str(e)}'}), 500

    # 5. Write audit log
    # For destructive resets, a failed audit write causes the request to fail so an
    # irreversible operation is never left without an audit record.
    # For non-destructive resets, log the failure but do not block the response.
    _DESTRUCTIVE_RESET_TYPES = {'attendance', 'complete'}
    try:
        _write_audit_log(
            svc,
            coordinator_id=current_user_id,
            coordinator_name=caller.get('name', ''),
            student_id=student_id,
            student_name=student_doc.get('name', ''),
            reset_type=reset_type,
        )
    except Exception as audit_exc:
        if reset_type in _DESTRUCTIVE_RESET_TYPES:
            import traceback
            traceback.print_exc()
            return jsonify({'error': f'Reset succeeded but audit log write failed: {audit_exc}'}), 500
        else:
            import traceback
            traceback.print_exc()  # Log server-side; non-destructive reset proceeds

    # 6. Clear in-memory user cache
    try:
        from routes.user_routes import _cache_clear
        _cache_clear('all_users')
    except Exception:
        pass

    now_iso = datetime.now(PH_TZ).isoformat()
    return jsonify({
        'success': True,
        'resetType': reset_type,
        'studentId': student_id,
        'timestamp': now_iso,
    }), 200
