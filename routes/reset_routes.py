"""
TrackIt System - Student Account Reset Routes
Coordinator-only endpoint to reset various parts of a student's account.
"""

import json
import sys
from flask import Blueprint, request, jsonify
from flask_jwt_extended import jwt_required, get_jwt_identity
from datetime import datetime, timezone, timedelta
from services.firebase_service import FirebaseService

reset_bp = Blueprint('reset', __name__)

_firebase_service = None

ROLE_ALIASES = {'admin': 'coordinator', 'employee': 'adviser'}

VALID_RESET_TYPES = {'profile', 'company', 'attendance', 'account', 'complete'}

PH_TZ = timezone(timedelta(hours=8))

# Maximum serialized chunk size in bytes (800 KB – leaves headroom below the 1 MB limit)
_CHUNK_MAX_BYTES = 800 * 1024

# Maximum operations per Firestore batch (Firestore limit is 500; stay at 499)
_BATCH_MAX_OPS = 499

# Pagination page size when reading large collections
_PAGE_SIZE = 500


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


# ── Chunked backup helpers ────────────────────────────────────────────────────

def _fetch_all_paginated(query, page_size=_PAGE_SIZE):
    """Fetch all documents from a Firestore query using pagination.

    Returns a list of Firestore document snapshots.  Using pagination avoids
    loading an unbounded number of documents into memory at once.
    """
    results = []
    last_doc = None
    while True:
        if last_doc is None:
            page = list(query.limit(page_size).get())
        else:
            page = list(query.limit(page_size).start_after(last_doc).get())
        results.extend(page)
        if len(page) < page_size:
            break
        last_doc = page[-1]
    return results


def _split_into_chunks(records, max_bytes=_CHUNK_MAX_BYTES):
    """Split a list of plain-dict records into groups each below max_bytes when
    JSON-serialised.  Returns a list of lists.

    If a single record is larger than max_bytes it goes in its own chunk and a
    warning is raised so the caller knows the chunk will exceed the limit.  The
    alternative (silently dropping data) is worse; the caller can decide whether
    to strip large binary fields before archiving.
    """
    chunks = []
    current = []
    current_size = 0
    for record in records:
        serialised = len(json.dumps(record, default=str).encode('utf-8'))
        if serialised > max_bytes:
            # Single record exceeds the limit — flush current chunk first, then
            # place the oversized record in its own chunk and raise so the caller
            # is aware that this chunk will exceed the Firestore 1 MB ceiling.
            if current:
                chunks.append(current)
                current = []
                current_size = 0
            chunks.append([record])
            raise RuntimeError(
                f'A single attendance record ({serialised} bytes) exceeds the '
                f'{max_bytes}-byte chunk limit. Remove large binary fields '
                f'(e.g. faceDescriptor, base64 images) before archiving.'
            )
        if current and current_size + serialised > max_bytes:
            chunks.append(current)
            current = [record]
            current_size = serialised
        else:
            current.append(record)
            current_size += serialised
    if current:
        chunks.append(current)
    return chunks


def _backup_data_chunked(svc, coordinator_id, student_id, reset_type, records):
    """Write a chunked backup to reset_archives.

    Protocol:
      1. Write metadata doc with status='pending'.
      2. Write each chunk as a subcollection document.
      3. If any chunk fails: mark metadata status='failed', raise.
      4. Re-read chunk count to verify.
      5. Mark metadata status='complete'.

    Returns the backup_id string on success.
    Raises on any failure (caller must NOT proceed with deletion).
    """
    now_iso = datetime.now(PH_TZ).isoformat()
    all_data_json = json.dumps(records, default=str)
    original_size = len(all_data_json.encode('utf-8'))
    chunks = _split_into_chunks(records)
    total_chunks = len(chunks)

    # Step 1: write metadata with status='pending'
    _update_time, meta_ref = svc.db.collection('reset_archives').add({
        'backupId': '',          # filled in after we have the doc id
        'createdAt': now_iso,
        'totalChunks': total_chunks,
        'originalDataSize': original_size,
        'status': 'pending',
        'coordinatorId': coordinator_id,
        'studentId': student_id,
        'resetType': reset_type,
    })
    backup_id = meta_ref.id
    meta_ref.update({'backupId': backup_id})

    # Step 2: write each chunk
    chunks_ref = meta_ref.collection('chunks')
    try:
        for idx, chunk in enumerate(chunks):
            chunk_doc = {
                'chunkIndex': idx,
                'data': chunk,
            }
            chunks_ref.document(str(idx)).set(chunk_doc)
    except Exception as chunk_exc:
        # Mark backup failed so it is identifiable; do NOT delete student data
        try:
            meta_ref.update({'status': 'failed', 'failureReason': str(chunk_exc)})
        except Exception:
            pass
        raise RuntimeError(
            f'Backup chunk write failed at chunk {idx}: {chunk_exc}'
        ) from chunk_exc

    # Step 3: verify chunk count
    written = list(chunks_ref.get())
    if len(written) != total_chunks:
        try:
            meta_ref.update({
                'status': 'failed',
                'failureReason': f'Expected {total_chunks} chunks, found {len(written)}',
            })
        except Exception:
            pass
        raise RuntimeError(
            f'Backup verification failed: expected {total_chunks} chunks, '
            f'found {len(written)} in Firestore'
        )

    # Step 4: mark complete
    meta_ref.update({'status': 'complete'})
    return backup_id, total_chunks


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
    face_query = svc.db.collection('face_data').where('userId', '==', student_id)
    face_docs = _fetch_all_paginated(face_query)
    for i in range(0, len(face_docs), _BATCH_MAX_OPS):
        face_batch = svc.db.batch()
        for doc in face_docs[i:i + _BATCH_MAX_OPS]:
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
    plans_query = svc.db.collection('application_plans').where('studentId', '==', student_id)
    all_plans = _fetch_all_paginated(plans_query)
    for i in range(0, len(all_plans), _BATCH_MAX_OPS):
        batch = svc.db.batch()
        for plan_doc in all_plans[i:i + _BATCH_MAX_OPS]:
            batch.update(plan_doc.reference, {
                'status': 'reset',
                'assignedHteId': _fs.DELETE_FIELD,
                'assignedHteName': _fs.DELETE_FIELD,
                'assignedAt': _fs.DELETE_FIELD,
                'assignedBy': _fs.DELETE_FIELD,
                'supervisorId': _fs.DELETE_FIELD,
                'supervisorName': _fs.DELETE_FIELD,
                'adviserId': _fs.DELETE_FIELD,
                'adviserName': _fs.DELETE_FIELD,
            })
        batch.commit()


def _reset_attendance(svc: FirebaseService, student_id: str, student_doc: dict, coordinator_id: str):
    """Archive all attendance records (chunked), delete them, and zero completedHours.

    Safe sequence:
      1. Paginate-fetch all attendance docs.
      2. Write chunked backup with status transitions pending -> complete.
         Abort if any step fails — no student data is deleted.
      3. Delete attendance docs in batches of _BATCH_MAX_OPS.
      4. Zero completedHours.

    Returns a dict with backup and deletion summary (passed up to the endpoint).
    """
    # Step 1: paginate-fetch all attendance docs
    att_query = svc.db.collection('attendance').where('userId', '==', student_id)
    att_docs = _fetch_all_paginated(att_query)
    att_data = [{'id': doc.id, **doc.to_dict()} for doc in att_docs]

    # Step 2: write chunked backup (raises on failure — caller must not delete)
    backup_id, total_chunks = _backup_data_chunked(
        svc,
        coordinator_id=coordinator_id,
        student_id=student_id,
        reset_type='attendance',
        records=att_data,
    )

    # Step 3: delete attendance docs in safe batches
    deleted_count = 0
    for i in range(0, len(att_docs), _BATCH_MAX_OPS):
        batch = svc.db.batch()
        for doc in att_docs[i:i + _BATCH_MAX_OPS]:
            batch.delete(doc.reference)
        batch.commit()
        deleted_count += len(att_docs[i:i + _BATCH_MAX_OPS])

    # Step 4: zero out accumulated hours
    svc.db.collection('users').document(student_id).update({'completedHours': 0})

    return {
        'backupId': backup_id,
        'archivedRecords': len(att_data),
        'deletedRecords': deleted_count,
        'totalChunks': total_chunks,
    }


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
    """Perform all four resets in sequence: attendance, company, profile, account.

    Returns the dict from _reset_attendance so the endpoint can surface backup
    metadata (backupId, archivedRecords, totalChunks) for a complete reset.
    """
    attendance_result = _reset_attendance(svc, student_id, student_doc, coordinator_id)
    _reset_company(svc, student_id, student_doc, coordinator_id)
    _reset_profile(svc, student_id, student_doc, coordinator_id)
    _reset_account(svc, student_id, student_doc, coordinator_id)
    return attendance_result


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


# ── Restore endpoint ──────────────────────────────────────────────────────────

@reset_bp.route('/restore/<backup_id>', methods=['POST'])
@jwt_required()
def restore_backup(backup_id):
    """Restore a student's attendance data from a chunked backup.

    Coordinator-only.  Reads metadata, fetches all chunks, verifies the count,
    reassembles records, and writes them back to the attendance collection.
    """
    svc = _get_service()

    # Verify caller is coordinator
    current_user_id = get_jwt_identity()
    caller = svc.get_user(current_user_id)
    if not caller:
        return jsonify({'error': 'Caller not found'}), 401
    if _effective_role(caller.get('role', '')) != 'coordinator':
        return jsonify({'error': 'Permission denied'}), 403

    # Fetch metadata doc
    meta_ref = svc.db.collection('reset_archives').document(backup_id)
    meta_snap = meta_ref.get()
    if not meta_snap.exists:
        return jsonify({'error': f'Backup {backup_id} not found'}), 404
    meta = meta_snap.to_dict()

    if meta.get('status') != 'complete':
        return jsonify({
            'error': f'Backup {backup_id} has status "{meta.get("status")}", expected "complete"'
        }), 400

    total_chunks = meta.get('totalChunks', 0)

    # Fetch all chunks from subcollection
    chunks_ref = meta_ref.collection('chunks')
    chunk_snaps = list(chunks_ref.get())

    if len(chunk_snaps) != total_chunks:
        return jsonify({
            'error': (
                f'Backup {backup_id} is incomplete: expected {total_chunks} chunks, '
                f'found {len(chunk_snaps)}'
            )
        }), 400

    # Sort by chunkIndex and reassemble records
    chunk_snaps_sorted = sorted(chunk_snaps, key=lambda s: s.to_dict().get('chunkIndex', 0))
    all_records = []
    for snap in chunk_snaps_sorted:
        all_records.extend(snap.to_dict().get('data', []))

    student_id = meta.get('studentId')

    # Write records back to attendance in batches
    restored_count = 0
    for i in range(0, len(all_records), _BATCH_MAX_OPS):
        batch = svc.db.batch()
        for record in all_records[i:i + _BATCH_MAX_OPS]:
            rec_id = record.pop('id', None)
            if rec_id:
                ref = svc.db.collection('attendance').document(rec_id)
            else:
                ref = svc.db.collection('attendance').document()
            batch.set(ref, record)
        batch.commit()
        restored_count += len(all_records[i:i + _BATCH_MAX_OPS])

    return jsonify({
        'success': True,
        'backupId': backup_id,
        'studentId': student_id,
        'restoredRecords': restored_count,
    }), 200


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
    reset_detail = {}
    try:
        handler = _RESET_DISPATCH[reset_type]
        result = handler(svc, student_id, student_doc, current_user_id)
        if isinstance(result, dict):
            reset_detail = result
    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify({'error': f'Reset failed: {str(e)}'}), 500

    # 5. Write audit log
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
            traceback.print_exc()

    # 6. Clear in-memory user cache
    try:
        from routes.user_routes import _cache_clear
        _cache_clear('all_users')
    except Exception:
        pass

    now_iso = datetime.now(PH_TZ).isoformat()
    response = {
        'success': True,
        'resetType': reset_type,
        'studentId': student_id,
        'timestamp': now_iso,
        'steps': {
            'backup': 'created' if reset_detail.get('backupId') else 'n/a',
            'chunks': reset_detail.get('totalChunks',
                      1 if reset_detail.get('backupId') else 0),
            'deleted': reset_detail.get('deletedRecords', 0),
        },
    }
    if reset_detail.get('backupId'):
        response['backupId'] = reset_detail['backupId']
        response['archivedRecords'] = reset_detail.get('archivedRecords', 0)
    return jsonify(response), 200
