"""
TrackIt System - User CRUD Routes
Full Create, Read, Update, Delete for the users collection in Firestore.
"""

from flask import Blueprint, request, jsonify
from flask_jwt_extended import jwt_required, get_jwt_identity, get_jwt
from datetime import datetime
from services.firebase_service import FirebaseService
from services.email_service import (
    generate_temp_password,
    send_account_setup_email,
    send_welcome_email,
    WEB_BASE_URL,
    smtp_session,
    last_email_error,
)
from services.sms_service import (
    validate_ph_number,
    build_account_sms,
    send_sms,
)
import os
import uuid
import base64

# Names that are role-based placeholders — rejected at creation time and
# corrected at login time.
PLACEHOLDER_NAMES = {
    'adviser', 'coordinator', 'supervisor', 'chairperson', 'chairman',
    'student', 'admin', 'administrator', 'user', 'test', 'new adviser',
    'new user', 'staff', 'teacher', 'employee',
}

user_bp = Blueprint('users', __name__)

_firebase_service = None

# ── Simple in-memory response cache (TTL: 30 seconds) ────────────────────────
import time as _time
_cache: dict = {}
_CACHE_TTL = 30  # seconds

def _cache_get(key):
    entry = _cache.get(key)
    if entry and (_time.time() - entry['ts']) < _CACHE_TTL:
        return entry['val']
    return None

def _cache_set(key, val):
    _cache[key] = {'val': val, 'ts': _time.time()}

def _cache_clear(prefix=''):
    keys = [k for k in list(_cache.keys()) if k.startswith(prefix)]
    for k in keys:
        _cache.pop(k, None)

# Roles a coordinator may create via the admin panel
COORDINATOR_CREATABLE_ROLES = {'student', 'adviser', 'supervisor', 'chairman'}
VALID_ROLES = COORDINATOR_CREATABLE_ROLES | {'coordinator'}
ROLE_ALIASES = {'admin': 'coordinator', 'employee': 'adviser'}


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


def _current_user_role(svc: FirebaseService) -> str:
    current = svc.get_user(get_jwt_identity())
    if not current:
        return ''
    return _effective_role(current.get('role', ''))


def _assignment_scan(svc: FirebaseService, kind: str) -> dict:
    """Return {'ids': set, 'names': set} of supervisors/advisers currently
    assigned to a partner company.

    Firestore is the source of truth: both the 'companies' and 'hte_profiles'
    collections are scanned for supervisorId/adviserId links (plus legacy
    name-only links), and 'company_assignments' claims are included when the
    company they name still exists. Deleted companies / cleared assignments
    stop matching, so the person becomes available again immediately.
    """
    id_field, name_field, extra_name_fields = {
        'supervisor': ('supervisorId', 'supervisor', ()),
        'adviser':    ('adviserId',    'adviser',   ('adviserName',)),
    }.get(kind, ('', '', ()))

    ids, names = set(), set()
    known_company_ids = set()
    records = []
    for getter_name in ('get_companies', 'get_hte_profiles'):
        getter = getattr(svc, getter_name, None)
        if getter is None:
            continue
        try:
            batch = getter() or []
        except Exception as e:
            print(f"[availability] {getter_name} scan skipped: {e}")
            continue
        try:
            records.extend([r for r in batch if isinstance(r, dict)])
        except Exception as e:
            print(f"[availability] {getter_name} read skipped: {e}")

    for rec in records:
        rid = (rec.get('id') or '').strip()
        if rid:
            known_company_ids.add(rid)
        held_id = (rec.get(id_field) or '').strip() if id_field else ''
        if held_id:
            ids.add(held_id)
        for nf in (name_field,) + tuple(extra_name_fields):
            held_name = (rec.get(nf) or '').strip().lower() if nf else ''
            if held_name:
                names.add(held_name)

    try:
        claims = svc.get_company_assignment_claims() or []
    except Exception as e:
        print(f"[availability] claim scan skipped: {e}")
        claims = []
    for claim in claims:
        if not isinstance(claim, dict):
            continue
        if (claim.get('kind') or '').strip().lower() != kind:
            continue
        uid = (claim.get('userId') or '').strip()
        cid = (claim.get('companyId') or '').strip()
        if not uid or not cid:
            continue
        if cid in known_company_ids:
            ids.add(uid)
            continue
        try:
            exists = bool((svc.get_company(cid) or {}).get('id'))
        except Exception:
            exists = False
        if exists:
            ids.add(uid)
    return {'ids': ids, 'names': names}


def _availability_filters() -> tuple:
    """Parse ?available=1&include=<ids> query params."""
    available = (request.args.get('available') or '').strip().lower() in ('1', 'true', 'yes', 'on')
    include_ids = {x.strip() for x in (request.args.get('include') or '').split(',') if x.strip()}
    return available, include_ids


def _send_account_setup_email(svc: FirebaseService, user: dict) -> tuple:
    """Generate a temp password, store it, and email the credentials to the user.
    Returns (sent: bool, error: str|None)."""
    email = (user.get('email') or '').strip()
    if not email:
        return False, 'User has no email address'
    # Generate a fresh temp password
    temp_pw = generate_temp_password()
    # Hash and store it
    user_id = user.get('id') or ''
    if user_id:
        try:
            svc.set_user_password(user_id, temp_pw)
            svc.db.collection('users').document(user_id).update({'_tempPw': temp_pw})
        except Exception as _e:
            print(f"[EMAIL SETUP] Could not store temp password: {_e}")
    try:
        # Send email with temporary password directly (not setup link)
        sent = send_welcome_email(
            {**user, 'idNumber': user.get('idNumber') or ''},
            temp_pw,
        )
        if not sent:
            return False, last_email_error() or 'Email send failed'
        return True, None
    except Exception as e:
        return False, str(e)


def _upload_to_firebase_storage(image_bytes: bytes, destination_path: str):
    """Upload bytes to Firebase Storage and return the public download URL."""
    try:
        from firebase_admin import storage
        bucket = storage.bucket()
        blob = bucket.blob(destination_path)
        blob.upload_from_string(image_bytes, content_type='image/jpeg')
        blob.make_public()
        return blob.public_url
    except Exception as e:
        print(f"[ERROR] Firebase Storage upload failed for {destination_path}: {e}")
        return None


def _persist_profile_picture(value, user_id: str):
    """Upload data-URL images to Firebase Storage; keep http(s) URLs as-is."""
    if not value or not isinstance(value, str):
        return value
    s = value.strip()
    if s.startswith(('http://', 'https://')):
        return s
    if not s.startswith('data:image'):
        return s
    try:
        header, b64 = s.split(',', 1)
        ext = 'jpg'
        if 'png' in header:
            ext = 'png'
        elif 'webp' in header:
            ext = 'webp'
        raw = base64.b64decode(b64)
        if not raw:
            return s
        filename = f"{user_id}_{uuid.uuid4().hex[:8]}.{ext}"
        url = _upload_to_firebase_storage(raw, f'profile_photos/{filename}')
        if url:
            return url
        # If Storage upload fails, don't save a huge data-URL
        if len(s) > 900_000:
            return None
        return s
    except Exception as e:
        print(f"[WARNING] persist profile picture failed: {e}")
        if len(s) > 900_000:
            return None
        return s


def _public_photo_url(url):
    if not url or not isinstance(url, str):
        return url
    s = url.strip()
    if s.startswith('/uploads/'):
        return request.host_url.rstrip('/') + s
    return s


def _with_public_photos(user):
    if not isinstance(user, dict):
        return user
    for key in ('profilePicture', 'avatar', 'facePhotoUrl'):
        if user.get(key):
            user[key] = _public_photo_url(user[key])
    # Clean up stale 'adviser' field that mistakenly stores the student's own name
    own_name = (user.get('name') or '').strip().lower()
    adviser_field = (user.get('adviser') or '').strip().lower()
    if adviser_field and adviser_field == own_name:
        user.pop('adviser', None)
    return user


# ─────────────────────────────────────────────
# CREATE  POST /api/users
# ─────────────────────────────────────────────
@user_bp.route('', methods=['POST'])
@jwt_required()
def create_user():
    """Create a new user (coordinator admin panel)"""
    svc = _get_service()
    data = request.get_json()

    if not data:
        return jsonify({'error': 'No data provided'}), 400

    email    = data.get('email', '').strip().lower()
    password = data.get('password', '')
    name     = data.get('name', '').strip()
    role     = _effective_role(data.get('role', 'student'))
    department = data.get('department', '').strip()
    id_number  = data.get('idNumber', '').strip()
    company    = data.get('company', '').strip()

    if not name:
        return jsonify({'error': 'Full name is required'}), 400
    # Fix 4: Reject placeholder/role names — coordinators must enter a real name
    if name.strip().lower() in PLACEHOLDER_NAMES:
        return jsonify({
            'success': False,
            'error': "Please enter the user's real full name, not a role or placeholder."
        }), 400
    if not email and not id_number:
        return jsonify({'error': 'Email or ID number is required'}), 400
    # Validate email format
    if email and ('@' not in email or '.' not in email.split('@')[-1]):
        return jsonify({'error': 'Invalid email address format'}), 400
    if role not in VALID_ROLES:
        return jsonify({'error': f'Invalid role. Must be one of: {", ".join(sorted(VALID_ROLES))}'}), 400

    # Auto-generate a temp password if the caller did not provide one
    is_temp = not password or len(password) < 6
    if is_temp:
        password = generate_temp_password()

    creator_role = _current_user_role(svc)
    if creator_role == 'coordinator' and role not in COORDINATOR_CREATABLE_ROLES:
        return jsonify({
            'error': 'Coordinators can only create student, adviser, supervisor, and chairman accounts'
        }), 403
    # Chairmen may create all roles except other chairman accounts (only coordinator can do that)
    CHAIRMAN_CREATABLE_ROLES = {'student', 'adviser', 'supervisor'}
    if creator_role == 'chairman' and role not in CHAIRMAN_CREATABLE_ROLES:
        return jsonify({
            'error': 'Only the Coordinator can create Chairperson accounts.'
        }), 403

    if id_number:
        result = svc.create_user_by_id(
            id_number, password, name, role,
            department or None, email or None, company or None
        )
    else:
        result = svc.create_user(email, password, name, role, department or None)

    if result.get('success'):
        user = result['user']
        # Clear user cache so next GET /users returns fresh data
        _cache_clear('all_users')
        # Fix 6: If an adviserId was provided (e.g. when creating a student),
        # link the student to the adviser on the newly created document.
        # Non-fatal: log the error but do not fail the whole creation.
        adviser_id_for_create = (data.get('adviserId') or '').strip()
        if adviser_id_for_create and user.get('id'):
            try:
                adviser_doc = svc.get_user(adviser_id_for_create)
                if adviser_doc and _effective_role(adviser_doc.get('role', '')) == 'adviser':
                    adviser_name_for_create = adviser_doc.get('name', '')
                    svc.update_user(user['id'], {
                        'adviserId': adviser_id_for_create,
                        'adviserName': adviser_name_for_create,
                    })
                    user['adviserId'] = adviser_id_for_create
                    user['adviserName'] = adviser_name_for_create
            except Exception as adv_err:
                print(f"[CREATE] Could not assign adviserId at creation: {adv_err}")

        # Mark account as requiring a password change on first login
        if is_temp and user.get('id'):
            try:
                svc.update_user(user['id'], {'mustChangePassword': True})
            except Exception:
                pass

        # Send the account SMS synchronously — a single Semaphore HTTP call is
        # fast, so the response reports the real send result. The welcome email
        # stays asynchronous because SMTP can take up to 90 s to time out.
        email_sent = False
        email_error = None
        sms_sent = False
        sms_error = None
        user_id = user.get('id', '')
        mobile_number = (data.get('mobileNumber') or '').strip()

        # Persist mobile number to Firestore immediately if provided
        if mobile_number and user_id:
            try:
                svc.db.collection('users').document(user_id).update({'mobile_number': mobile_number})
            except Exception as mn_err:
                print(f"[CREATE] Could not persist mobile_number: {mn_err}")

        if mobile_number:
            if not validate_ph_number(mobile_number):
                sms_error = 'Invalid Philippine mobile number'
                print(f"[CREATE] SMS skipped for {user_id}: {sms_error}")
                if user_id:
                    try:
                        svc.db.collection('users').document(user_id).update(
                            {'sms_sent': False, 'sms_error': sms_error})
                    except Exception:
                        pass
            else:
                sms_message = build_account_sms(name, role, id_number, email)
                sms_sent, sms_error = send_sms(mobile_number, sms_message)
                if user_id:
                    try:
                        svc.db.collection('users').document(user_id).update({
                            'sms_sent': sms_sent,
                            'sms_sent_at': datetime.utcnow().isoformat() if sms_sent else None,
                            'sms_error': sms_error if not sms_sent else None,
                        })
                    except Exception as fw_err:
                        print(f"[CREATE] SMS Firestore update failed: {fw_err}")
        else:
            sms_error = 'No mobile number provided'

        if email:
            import threading
            user_payload = {**user, 'idNumber': id_number or user.get('idNumber', '')}

            def _bg_send(svc=svc, user_payload=user_payload, user_id=user_id):
                sent, err = _send_account_setup_email(svc, user_payload)
                try:
                    svc.update_user(user_id, {'_emailSent': sent})
                except Exception as fw_err:
                    print(f"[CREATE] Firestore metadata write failed: {fw_err}")
                if err:
                    print(f"[CREATE] Background email error: {err}")

            threading.Thread(target=_bg_send, daemon=True).start()
            # Optimistically report email as queued — UI won't hang
            email_sent = True
        elif is_temp:
            email_error = 'User has no email address'

        user.pop('password', None)
        response = {**user, 'emailSent': email_sent, 'smsSent': sms_sent}
        if email_error:
            response['emailError'] = email_error
        if sms_error:
            response['smsError'] = sms_error
        return jsonify(response), 201
    return jsonify({'error': result.get('error', 'Failed to create user')}), 400


# ─────────────────────────────────────────────
# PREVIEW EXCEL  POST /api/users/preview-excel
# Returns rows parsed from an uploaded Excel file
# (used as fallback when SheetJS is unavailable)
# ─────────────────────────────────────────────
@user_bp.route('/preview-excel', methods=['POST'])
@jwt_required()
def preview_excel():
    """Parse an uploaded Excel file and return rows as JSON for client-side preview."""
    import io
    creator_role = _current_user_role(_get_service())
    if creator_role not in ('coordinator', 'chairman'):
        return jsonify({'error': 'Permission denied'}), 403

    if 'file' not in request.files:
        return jsonify({'error': 'No file uploaded'}), 400

    f = request.files['file']
    if not (f.filename or '').lower().endswith(('.xlsx', '.xls')):
        return jsonify({'error': 'Only .xlsx files are supported'}), 400

    try:
        import openpyxl
        wb = openpyxl.load_workbook(io.BytesIO(f.read()), read_only=True, data_only=True)
        ws = wb.active
        headers = None
        rows = []
        for row in ws.iter_rows(values_only=True):
            if headers is None:
                headers = [str(c or '').strip().lower() for c in row]
                continue
            rows.append({headers[i]: str(v or '').strip()
                         for i, v in enumerate(row) if i < len(headers)})
        wb.close()
        return jsonify({'rows': rows}), 200
    except Exception as e:
        return jsonify({'error': f'Could not read Excel file: {e}'}), 400


# ─────────────────────────────────────────────
# RESEND EMAIL  POST /api/users/<user_id>/resend-email
# ─────────────────────────────────────────────
@user_bp.route('/<user_id>/resend-email', methods=['POST'])
@jwt_required()
def resend_welcome_email(user_id):
    """
    Resend the welcome/credentials email for an existing account.
    Uses the stored _tempPw if available; otherwise generates a fresh one
    and resets the user's password.
    Only coordinators and chairmen can call this.
    """
    svc = _get_service()
    creator_role = _current_user_role(svc)
    if creator_role not in ('coordinator', 'chairman'):
        return jsonify({'error': 'Permission denied'}), 403

    user = svc.get_user(user_id)
    if not user:
        return jsonify({'error': 'User not found'}), 404

    email = (user.get('email') or '').strip()
    if not email:
        return jsonify({'error': 'User has no email address — cannot send email'}), 400

    # Ensure the account has a Firebase Auth identity, then email a fresh
    # one-time setup link. Never resend plaintext passwords.
    if not user.get('firebaseUid'):
        uid = svc.ensure_firebase_auth_user(
            email, None, user.get('name', ''))
        if uid:
            try:
                svc.db.collection('users').document(user_id).update({'firebaseUid': uid})
                user['firebaseUid'] = uid
            except Exception:
                pass

    email_sent, email_error = _send_account_setup_email(svc, user)
    if email_sent:
        return jsonify({'success': True, 'message': f'Account setup email sent to {email}'}), 200
    return jsonify({
        'success': False,
        'error': email_error or (
            'Failed to send email. '
            'Check TRACKIT_EMAIL_FROM and TRACKIT_EMAIL_PASSWORD in backend/.env, '
            'then restart the backend.'
        ),
    }), 500


# ─────────────────────────────────────────────
# RESEND SMS  POST /api/users/<user_id>/resend-sms
# ─────────────────────────────────────────────
@user_bp.route('/<user_id>/resend-sms', methods=['POST'])
@jwt_required()
def resend_sms(user_id):
    """
    Resend the account-creation SMS for an existing user.
    Only coordinators and chairmen can call this.
    """
    svc = _get_service()
    creator_role = _current_user_role(svc)
    if creator_role not in ('coordinator', 'chairman'):
        return jsonify({'error': 'Permission denied'}), 403

    user = svc.get_user(user_id)
    if not user:
        return jsonify({'error': 'User not found'}), 404

    mobile_number = (user.get('mobile_number') or '').strip()
    if not mobile_number:
        return jsonify({'error': 'User has no mobile number on record'}), 400

    name = (user.get('name') or '').strip()
    role = (user.get('role') or 'user').strip()
    id_number = (user.get('idNumber') or '').strip()
    email = (user.get('email') or '').strip()

    message = build_account_sms(name, role, id_number, email)
    ok, err = send_sms(mobile_number, message)

    update_fields = {
        'sms_sent': ok,
        'sms_sent_at': datetime.utcnow().isoformat() if ok else None,
        'sms_error': err if not ok else None,
    }
    try:
        svc.db.collection('users').document(user_id).update(update_fields)
    except Exception as fw_err:
        print(f"[RESEND-SMS] Firestore update failed: {fw_err}")

    if ok:
        return jsonify({'success': True, 'message': f'SMS sent to {mobile_number}'}), 200
    return jsonify({
        'success': False,
        'error': err or 'Failed to send SMS. Check SEMAPHORE_API_KEY in backend/.env',
    }), 500


# ─────────────────────────────────────────────
# ADVISERS  GET /api/users/advisers
# ─────────────────────────────────────────────
@user_bp.route('/advisers', methods=['GET'])
@jwt_required()
def list_advisers():
    """List advisers (optional ?search=, plus ?available=1&include=<ids> to
    return only advisers not currently assigned to another partner company)."""
    svc = _get_service()
    search = (request.args.get('search') or '').strip().lower()
    available, include_ids = _availability_filters()
    assigned = _assignment_scan(svc, 'adviser') if available else {'ids': set(), 'names': set()}

    source = []
    try:
        if hasattr(svc, 'get_all_advisers'):
            source = svc.get_all_advisers() or []
    except Exception as e:
        print(f"[list_advisers] get_all_advisers failed: {e}")
    if not source:
        source = svc.get_all_users()

    advisers = []
    seen = set()
    for u in source:
        if _effective_role(u.get('role', '')) != 'adviser':
            continue
        uid = u.get('id')
        if uid in seen:
            continue
        seen.add(uid)
        name = (u.get('name') or '').strip()
        if search and search not in name.lower():
            continue
        if available and uid not in include_ids:
            if uid in assigned['ids'] or name.lower() in assigned['names']:
                continue
        advisers.append({
            'id': uid,
            'name': name,
            'department': u.get('department') or '',
            'email': u.get('email') or '',
        })

    advisers.sort(key=lambda a: (a.get('name') or '').lower())
    return jsonify(advisers), 200


# ─────────────────────────────────────────────
# SUPERVISORS  GET /api/users/supervisors
# ─────────────────────────────────────────────
@user_bp.route('/supervisors', methods=['GET'])
@jwt_required()
def list_supervisors():
    """List supervisors (optional ?search=, plus ?available=1&include=<ids>
    to return only supervisors not assigned to another partner company)."""
    svc = _get_service()
    search = (request.args.get('search') or '').strip().lower()
    available, include_ids = _availability_filters()
    assigned = _assignment_scan(svc, 'supervisor') if available else {'ids': set(), 'names': set()}

    supervisors = []
    for u in svc.get_all_users():
        if _effective_role(u.get('role', '')) != 'supervisor':
            continue
        uid = u.get('id')
        name = (u.get('name') or '').strip()
        if search and search not in name.lower():
            continue
        if available and uid not in include_ids:
            if uid in assigned['ids'] or name.lower() in assigned['names']:
                continue
        supervisors.append({
            'id': uid,
            'name': name,
            'department': u.get('department', ''),
            'company': u.get('company', ''),
        })

    supervisors.sort(key=lambda s: (s.get('name') or '').lower())
    return jsonify(supervisors), 200


# ─────────────────────────────────────────────
# STUDENT SUPERVISOR  PUT /api/users/me/supervisor
# ─────────────────────────────────────────────
@user_bp.route('/me/supervisor', methods=['PUT'])
@jwt_required()
def set_my_supervisor():
    """Student selects their company supervisor."""
    svc = _get_service()
    current_user_id = get_jwt_identity()
    student = svc.get_user(current_user_id)

    if not student:
        return jsonify({'error': 'User not found'}), 404
    if _effective_role(student.get('role', '')) != 'student':
        return jsonify({'error': 'Only students can select a supervisor'}), 403

    data = request.get_json() or {}
    supervisor_id = (data.get('supervisorId') or '').strip()
    if not supervisor_id:
        return jsonify({'error': 'supervisorId is required'}), 400

    supervisor = svc.get_user(supervisor_id)
    if not supervisor:
        return jsonify({'error': 'Supervisor not found'}), 404
    if _effective_role(supervisor.get('role', '')) != 'supervisor':
        return jsonify({'error': 'Selected user is not a supervisor'}), 400

    result = svc.update_user(current_user_id, {
        'supervisorId': supervisor_id,
        'supervisorName': supervisor.get('name', ''),
    })
    if result.get('success'):
        return jsonify(result['user']), 200
    return jsonify({'error': result.get('error', 'Failed to update supervisor')}), 400


# ─────────────────────────────────────────────
# STUDENT ADVISER  PUT /api/users/me/adviser
# ─────────────────────────────────────────────
@user_bp.route('/me/adviser', methods=['PUT'])
@jwt_required()
def set_my_adviser():
    """Student selects their programme adviser."""
    svc = _get_service()
    current_user_id = get_jwt_identity()
    student = svc.get_user(current_user_id)

    if not student:
        return jsonify({'error': 'User not found'}), 404
    if _effective_role(student.get('role', '')) != 'student':
        return jsonify({'error': 'Only students can select an adviser'}), 403

    data = request.get_json() or {}
    adviser_id = (data.get('adviserId') or '').strip()
    if not adviser_id:
        return jsonify({'error': 'adviserId is required'}), 400

    adviser = svc.get_user(adviser_id)
    if not adviser:
        return jsonify({'error': 'Adviser not found'}), 404
    if _effective_role(adviser.get('role', '')) != 'adviser':
        return jsonify({'error': 'Selected user is not an adviser'}), 400

    result = svc.update_user(current_user_id, {
        'adviserId': adviser_id,
        'adviserName': adviser.get('name', ''),
    })
    if result.get('success'):
        return jsonify(result['user']), 200
    return jsonify({'error': result.get('error', 'Failed to update adviser')}), 400


# ─────────────────────────────────────────────
# STUDENT COMPANY (HTE)  PUT /api/users/me/company
# ─────────────────────────────────────────────
@user_bp.route('/me/company', methods=['PUT'])
@jwt_required()
def set_my_company():
    """HTE is assigned automatically from the internship plan — students cannot pick one."""
    return jsonify({
        'error': 'Your HTE is assigned automatically from your internship plan. '
                 'Complete and save the plan to get matched.'
    }), 403


# ─────────────────────────────────────────────
# UPDATE MY NAME  PUT /api/users/me/name
# ─────────────────────────────────────────────
@user_bp.route('/me/name', methods=['PUT'])
@jwt_required()
def update_my_name():
    """Any authenticated user can update their own display name."""
    svc = _get_service()
    current_user_id = get_jwt_identity()

    data = request.get_json() or {}

    # Accept { first_name, last_name } or { name }
    first_name = data.get('first_name')
    last_name  = data.get('last_name')
    name_field = data.get('name')

    if first_name is not None or last_name is not None:
        full_name = (
            (str(first_name or '').strip() + ' ' + str(last_name or '').strip()).strip()
        )
    elif name_field is not None:
        full_name = str(name_field).strip()
    else:
        return jsonify({'error': 'first_name, last_name, or name is required'}), 400

    if not full_name:
        return jsonify({'error': 'Name must not be empty'}), 400

    try:
        user = svc.get_user(current_user_id)
        if not user:
            return jsonify({'error': 'User not found'}), 404

        result = svc.update_user(current_user_id, {'name': full_name})
    except Exception as e:
        return jsonify({'error': 'Database error', 'details': str(e)}), 500

    if not result.get('success'):
        return jsonify({'error': result.get('error', 'Failed to update name')}), 400

    updated = result.get('user') or {}
    updated.pop('password', None)
    return jsonify(updated), 200


# ─────────────────────────────────────────────
# MY STUDENTS  GET /api/users/my-students
# ─────────────────────────────────────────────
@user_bp.route('/my-students', methods=['GET'])
@jwt_required()
def get_my_students():
    """Return students assigned to the current adviser or supervisor."""
    svc = _get_service()
    current_user_id = get_jwt_identity()
    caller = svc.get_user(current_user_id)
    if not caller:
        return jsonify({'error': 'User not found'}), 404
    if _effective_role(caller.get('role', '')) not in ('adviser', 'coordinator', 'chairman', 'supervisor'):
        return jsonify({'error': 'Unauthorized'}), 403
    effective_role = _effective_role(caller.get('role', ''))
    if effective_role == 'supervisor':
        students = svc.get_students_by_supervisor(current_user_id)
    else:
        students = svc.get_students_by_adviser(current_user_id)
        # Fallback: if no students are directly assigned by adviserId,
        # show students from the same company (matched via company name on the HTE record)
        if not students:
            try:
                all_companies = svc.get_companies() if hasattr(svc, 'get_companies') else []
                adviser_name = (caller.get('name') or '').strip().lower()
                linked_company = None
                for c in all_companies:
                    c_adviser = (c.get('adviser') or c.get('adviserName') or '').strip().lower()
                    if c_adviser and c_adviser == adviser_name:
                        linked_company = c
                        break
                if linked_company:
                    c_name = (linked_company.get('name') or '').strip().lower()
                    c_id   = linked_company.get('id') or ''
                    adv_id_from_company = (linked_company.get('adviserId') or '').strip()
                    all_users = svc.get_all_users()
                    students = [
                        u for u in all_users
                        if _effective_role(u.get('role', '')) == 'student'
                        and (
                            (u.get('companyId') or '') == c_id
                            or (u.get('company') or u.get('companyName') or '').strip().lower() == c_name
                        )
                    ]
                    # Strip passwords; also backfill adviserId on students missing it
                    for u in students:
                        u.pop('password', None)
                        u.pop('_tempPw', None)
                        # If this student doesn't have adviserId set, backfill it now
                        if adv_id_from_company and not u.get('adviserId'):
                            try:
                                svc.update_user(u['id'], {
                                    'adviserId':   adv_id_from_company,
                                    'adviserName': linked_company.get('adviser') or linked_company.get('adviserName') or '',
                                })
                                u['adviserId']   = adv_id_from_company
                                u['adviserName'] = linked_company.get('adviser') or linked_company.get('adviserName') or ''
                            except Exception:
                                pass
            except Exception as fb_err:
                print(f'[my-students] company fallback error: {fb_err}')
    return jsonify(students), 200


# ─────────────────────────────────────────────
# BULK IMPORT  POST /api/users/import
# ─────────────────────────────────────────────
@user_bp.route('/import', methods=['POST'])
@jwt_required()
def import_users():
    """
    Bulk-import users from a CSV or Excel (.xlsx) file.
    Columns (case-insensitive, spaces/underscores ignored):
      name, email, idNumber, password, role, department, company

    Behaviour:
    - New accounts  → generate temp password, create user, send welcome email,
                      mark mustChangePassword=True.
    - Existing accounts (matched by email or idNumber) → update non-empty
                      fields (name, department, company, role); do NOT reset
                      password unless the row explicitly provides one.
    Returns: { created, updated, skipped, errors: [...], emailsSent }
    """
    import io

    svc = _get_service()
    creator_role = _current_user_role(svc)
    print(f"[IMPORT] Called by role: {creator_role!r}")
    if creator_role not in ('coordinator', 'chairman'):
        print(f"[IMPORT] Rejected — role {creator_role!r} not allowed")
        return jsonify({'error': 'Only coordinators and chairmen can import users'}), 403

    if 'file' not in request.files:
        return jsonify({'error': 'No file uploaded. Attach a CSV or Excel file as "file".'}), 400

    f = request.files['file']
    filename = (f.filename or '').lower()
    file_bytes = f.read()

    # ── Parse rows from CSV or Excel ─────────────────────────────────────────
    rows = []  # list of plain dicts

    if filename.endswith('.csv'):
        import csv
        try:
            content = file_bytes.decode('utf-8-sig')
        except UnicodeDecodeError:
            return jsonify({'error': 'File encoding error. Please save the CSV as UTF-8.'}), 400
        reader = csv.DictReader(io.StringIO(content))
        if not reader.fieldnames:
            return jsonify({'error': 'CSV file is empty or has no headers.'}), 400
        rows = list(reader)

    elif filename.endswith(('.xlsx', '.xls')):
        try:
            import openpyxl
        except ImportError:
            return jsonify({'error': 'openpyxl not installed. Run: pip install openpyxl'}), 500
        try:
            wb = openpyxl.load_workbook(io.BytesIO(file_bytes), read_only=True, data_only=True)
            ws = wb.active
            headers = None
            for row in ws.iter_rows(values_only=True):
                if headers is None:
                    headers = [str(c or '').strip() for c in row]
                    continue
                rows.append(dict(zip(headers, [str(c or '').strip() for c in row])))
            wb.close()
        except Exception as e:
            return jsonify({'error': f'Could not read Excel file: {e}'}), 400

    else:
        return jsonify({'error': 'Only CSV (.csv) and Excel (.xlsx) files are supported.'}), 400

    if not rows:
        return jsonify({'error': 'The file contains no data rows.'}), 400

    # ── Process each row ──────────────────────────────────────────────────────
    created       = 0
    updated       = 0
    skipped       = 0
    emails_sent   = 0
    emails_failed = []   # list of {name, email, reason} for accounts that failed to send
    errors        = []

    all_users = []
    try:
        all_users = svc.get_all_users() or []
    except Exception as e:
        print(f"[IMPORT] get_all_users failed: {e}")

    # ── Process rows first (no email) ─────────────────────────────────────────
    # Emails are sent asynchronously after account creation so SMTP latency
    # never delays the HTTP response.
    pending_emails = []   # list of (payload_dict, uid, addr, name) emailed after the loop
    sms_results    = []   # per-row SMS outcome for newly created accounts
    sms_sent_count = 0
    sms_errors_list = []

    for row_num, raw_row in enumerate(rows, start=2):
        # Normalise keys
        row = {
            k.strip().lower().replace(' ', '').replace('_', ''): (v or '').strip()
            for k, v in raw_row.items() if k
        }

        name       = row.get('name', '')
        email      = row.get('email', '')
        id_number  = (row.get('idnumber', '') or row.get('idno', '')
                      or row.get('studentid', '') or row.get('id', ''))
        role       = _effective_role(row.get('role', 'student'))
        department = row.get('department', '') or row.get('dept', '')
        company    = row.get('company', '')
        mobile_number = (row.get('mobilenumber', '') or row.get('mobile', '')
                         or row.get('phone', '') or row.get('mobileno', ''))
        # If caller provides a password use it; otherwise generate one for new accounts
        provided_pw = row.get('password', '')

        if not name:
            errors.append(f'Row {row_num}: name is required — skipped')
            skipped += 1
            continue
        if role not in VALID_ROLES:
            errors.append(f'Row {row_num} ({name}): invalid role "{role}" — skipped')
            skipped += 1
            continue
        # Chairmen cannot create other chairman accounts via import
        if creator_role == 'chairman' and role == 'chairman':
            errors.append(f'Row {row_num} ({name}): only the Coordinator can create Chairperson accounts — skipped')
            skipped += 1
            continue
        if not email and not id_number:
            errors.append(f'Row {row_num} ({name}): email or idNumber required — skipped')
            skipped += 1
            continue

        # ── Determine if the user already exists ──────────────────────────────
        existing_user = None
        for u in all_users:
            u_email = (u.get('email') or '').strip().lower()
            u_id    = (u.get('idNumber') or '').strip()
            if email and u_email == email.lower():
                existing_user = u
                break
            if id_number and u_id == id_number:
                existing_user = u
                break

        try:
            if existing_user:
                # ── UPDATE existing account ───────────────────────────────────
                update_fields = {}
                if name:
                    update_fields['name'] = name
                if email:
                    update_fields['email'] = email
                if department:
                    update_fields['department'] = department
                # Only update company for non-student roles via import.
                # Students' company is set exclusively by the assignment flow.
                existing_role = _effective_role(existing_user.get('role', ''))
                if company and existing_role != 'student':
                    update_fields['company'] = company
                if id_number:
                    update_fields['idNumber'] = id_number
                # Persist the mobile number on updated accounts too, but do not
                # re-send the creation SMS — only newly created accounts get one.
                if mobile_number:
                    update_fields['mobile_number'] = mobile_number

                # Only reset password if the row explicitly provides a new one
                temp_pw = None
                if provided_pw and len(provided_pw) >= 6:
                    temp_pw = provided_pw
                    svc.change_password(existing_user['id'], existing_user.get('password', ''), temp_pw)
                    update_fields['mustChangePassword'] = True

                if update_fields:
                    svc.update_user(existing_user['id'], update_fields)

                # Email a fresh setup link whenever the account has an email —
                # both for password resets and to deliver the Firebase Auth link.
                if (email or existing_user.get('email')):
                    merged = {**existing_user, **update_fields}
                    pending_emails.append((merged, existing_user.get('id', ''),
                                          email or existing_user.get('email', ''), name))

                updated += 1

            else:
                # ── CREATE new account ────────────────────────────────────────
                temp_pw = (provided_pw if provided_pw and len(provided_pw) >= 6
                           else generate_temp_password())

                if id_number:
                    # Students' company is set only via the assignment flow.
                    create_company = company if role != 'student' else ''
                    result = svc.create_user_by_id(
                        id_number, temp_pw, name, role,
                        department or None, email or None, create_company or None
                    )
                else:
                    result = svc.create_user(email, temp_pw, name, role, department or None)

                if result.get('success'):
                    new_user = result['user']
                    all_users.append(new_user)
                    new_uid = new_user.get('id', '')
                    # Mark as requiring password change — user sets it via the
                    # emailed one-time setup link.
                    if new_uid:
                        update_new = {'mustChangePassword': True}
                        if mobile_number:
                            update_new['mobile_number'] = mobile_number
                        svc.update_user(new_uid, update_new)
                    payload = {
                        **new_user,
                        'email': email or new_user.get('email', ''),
                        'idNumber': id_number or new_user.get('idNumber', ''),
                        'role': role or new_user.get('role', ''),
                        'name': name or new_user.get('name', ''),
                    }
                    if payload.get('email'):
                        print(f"[IMPORT] Row {row_num}: Queuing setup email to {payload.get('email')}")
                        pending_emails.append((payload, new_uid,
                                              payload.get('email', ''), name))
                    else:
                        errors.append(f'Row {row_num} ({name}): account created but no email — setup link not sent')

                    # Send the account SMS synchronously so the import result
                    # reports the real per-row send outcome.
                    sms_row = {'name': name, 'mobileNumber': mobile_number, 'sent': False, 'error': None}
                    if not mobile_number:
                        sms_row['error'] = 'No mobile number in row'
                    elif not validate_ph_number(mobile_number):
                        sms_row['error'] = 'Invalid Philippine mobile number'
                    else:
                        sms_message = build_account_sms(
                            payload.get('name', name), payload.get('role', role),
                            payload.get('idNumber', ''), payload.get('email', ''))
                        sms_ok, sms_e = send_sms(mobile_number, sms_message)
                        sms_row['sent'] = sms_ok
                        sms_row['error'] = sms_e if not sms_ok else None
                        if sms_ok:
                            sms_sent_count += 1
                        else:
                            sms_errors_list.append({'name': name, 'error': sms_e or 'SMS send failed'})
                        if new_uid:
                            try:
                                svc.db.collection('users').document(new_uid).update({
                                    'sms_sent': sms_ok,
                                    'sms_sent_at': datetime.utcnow().isoformat() if sms_ok else None,
                                    'sms_error': sms_e if not sms_ok else None,
                                })
                            except Exception:
                                pass
                        print(f"[IMPORT] Row {row_num} SMS to {mobile_number}: "
                              f"{'OK' if sms_ok else 'FAILED — ' + str(sms_e)}")
                    sms_results.append(sms_row)
                    created += 1
                else:
                    err_msg = result.get('error', 'Unknown error')
                    errors.append(f'Row {row_num} ({name}): {err_msg}')
                    skipped += 1

        except Exception as e:
            print(f"[IMPORT] Row {row_num} ({name}): EXCEPTION — {type(e).__name__}: {e}")
            errors.append(f'Row {row_num} ({name}): {str(e)}')
            skipped += 1

    # ── Send emails asynchronously so SMTP latency doesn't block the response ─
    import threading

    def _send_all(pending, svc_ref):
        print(f"[IMPORT] Background thread: sending {len(pending)} setup email(s)...")
        with smtp_session() as mailer:
            for payload, uid, addr, uname in pending:
                # Provision the Firebase Auth identity if the profile predates it
                if not payload.get('firebaseUid') and addr:
                    try:
                        fb_uid = svc_ref.ensure_firebase_auth_user(addr, None, payload.get('name', ''))
                        if fb_uid and uid:
                            svc_ref.db.collection('users').document(uid).update({'firebaseUid': fb_uid})
                            payload['firebaseUid'] = fb_uid
                    except Exception as prov_err:
                        print(f"[IMPORT] Auth provisioning failed for {addr}: {prov_err}")
                try:
                    ok, err = _send_account_setup_email(svc_ref, payload)
                except Exception as mail_err:
                    ok, err = False, str(mail_err)
                print(f"[IMPORT] Setup email to {addr}: {'OK' if ok else 'FAILED — ' + str(err)}")
                try:
                    svc_ref.update_user(uid, {'_emailSent': ok, '_emailSentAt': datetime.now().isoformat()})
                except Exception:
                    pass

    if pending_emails:
        t = threading.Thread(target=_send_all, args=(pending_emails, svc), daemon=True)
        t.start()
        # Give it up to 5 seconds to connect before we return — catches fast success/fail
        t.join(timeout=5)
        if not t.is_alive():
            # Thread finished within 5s — we know the result
            pass
        # Whether done or still running, we report optimistically
        emails_sent = len(pending_emails)   # assume success; frontend can retry if needed

    return jsonify({
        'created':      created,
        'updated':      updated,
        'skipped':      skipped,
        'errors':       errors,
        'emailsSent':   emails_sent,
        'emailsFailed': emails_failed,
        'emailError':   last_email_error() if not pending_emails else None,
        'smsSent':      sms_sent_count,
        'smsErrors':    sms_errors_list,
        'smsResults':   sms_results,
    }), 200 if (created + updated) > 0 or skipped == 0 else 207


# ─────────────────────────────────────────────
# READ ALL  GET /api/users
# ─────────────────────────────────────────────
@user_bp.route('', methods=['GET'])
@jwt_required()
def get_all_users():
    """Get all users (passwords excluded).

    Supervisors may only see students assigned to them — not the full user list.
    All other privileged roles (coordinator, chairman, adviser) see all users.
    """
    svc = _get_service()
    caller_role = _current_user_role(svc)
    role_filter = request.args.get('role')

    # Supervisors are restricted to their assigned students only.
    if caller_role == 'supervisor':
        current_user_id = get_jwt_identity()
        users = svc.get_students_by_supervisor(current_user_id)
        if role_filter:
            users = [u for u in users if _effective_role(u.get('role', '')) == _effective_role(role_filter)]
        return jsonify([_with_public_photos(u) for u in users]), 200

    cache_key = f'all_users:{role_filter or "all"}'
    cached = _cache_get(cache_key)
    if cached is not None:
        return jsonify(cached), 200

    users = svc.get_all_users()

    if role_filter:
        users = [u for u in users if _effective_role(u.get('role', '')) == _effective_role(role_filter)]

    result = [_with_public_photos(u) for u in users]
    _cache_set(cache_key, result)
    return jsonify(result), 200


# ─────────────────────────────────────────────
# READ ONE  GET /api/users/<user_id>
# ─────────────────────────────────────────────
@user_bp.route('/<user_id>', methods=['GET'])
@jwt_required()
def get_user(user_id):
    """Get a single user by ID"""
    svc = _get_service()
    user = svc.get_user(user_id)

    if not user:
        return jsonify({'error': 'User not found'}), 404

    user.pop('password', None)
    return jsonify(_with_public_photos(user)), 200


# ─────────────────────────────────────────────
# UPDATE  PUT /api/users/<user_id>
# ─────────────────────────────────────────────
@user_bp.route('/<user_id>', methods=['PUT'])
@jwt_required()
def update_user(user_id):
    """Update user fields (name, email, department, role, company)"""
    svc = _get_service()
    data = request.get_json()

    if not data:
        return jsonify({'error': 'No data provided'}), 400

    # Only allow safe fields to be updated
    allowed = {'name', 'email', 'department', 'role', 'company', 'idNumber',
               'status', 'adviserId', 'adviserName', 'supervisorId', 'supervisorName',
               'profilePicture', 'avatar', 'mustChangePassword', '_tempPw'}
    update_data = {k: v for k, v in data.items() if k in allowed}

    if 'profilePicture' in update_data:
        stored = _persist_profile_picture(update_data.get('profilePicture'), user_id)
        if stored is None:
            return jsonify({'error': 'Profile photo is too large. Please use a smaller image.'}), 400
        update_data['profilePicture'] = stored
        update_data['avatar'] = stored

    if not update_data:
        return jsonify({'error': 'No valid fields to update'}), 400

    # Guard: look up the target user to apply role-based field restrictions.
    target = svc.get_user(user_id)
    if target is None:
        return jsonify({'error': 'User not found'}), 404
    if _effective_role(target.get('role', '')) == 'student':
        caller_role = _current_user_role(svc)
        if caller_role not in ('coordinator', 'chairman'):
            for _f in ('adviserId', 'adviserName', 'supervisorId', 'supervisorName', 'company'):
                update_data.pop(_f, None)

    result = svc.update_user(user_id, update_data)

    # Handle password update separately (update_user strips it for safety)
    new_password = data.get('password', '').strip()
    if new_password and len(new_password) >= 6:
        try:
            from services.firebase_service import _hash_password
            if svc.db:
                svc.db.collection('users').document(user_id).update({
                    'password': _hash_password(new_password),
                    'mustChangePassword': False,
                    '_tempPw': '',
                })
            else:
                if user_id in svc.users_db:
                    svc.users_db[user_id]['password'] = _hash_password(new_password)
                    svc.users_db[user_id]['mustChangePassword'] = False
                    svc._save_users_to_file()
        except Exception as pw_err:
            print(f'[update_user] password update failed: {pw_err}')

    if result.get('success'):
        return jsonify(_with_public_photos(result['user'])), 200
    return jsonify({'error': result.get('error', 'Update failed')}), 400


# ─────────────────────────────────────────────
# ASSIGN STUDENTS  POST /api/users/<adviser_id>/assign-students
# Allows a coordinator or chairperson to bulk-assign students to an adviser.
# ─────────────────────────────────────────────
@user_bp.route('/<adviser_id>/assign-students', methods=['POST'])
@jwt_required()
def assign_students_to_adviser(adviser_id):
    """
    Assign one or more students to an adviser.
    Body: { "studentIds": ["id1", "id2"] }
    Only coordinator and chairperson roles may call this endpoint.
    """
    svc = _get_service()
    caller_role = _current_user_role(svc)
    if caller_role not in ('coordinator', 'chairman'):
        return jsonify({'error': 'Only coordinators and chairpersons can assign students'}), 403

    adviser = svc.get_user(adviser_id)
    if not adviser:
        return jsonify({'error': 'Adviser not found'}), 404
    if _effective_role(adviser.get('role', '')) != 'adviser':
        return jsonify({'error': 'Target user is not an adviser'}), 400

    data = request.get_json() or {}
    student_ids = data.get('studentIds') or []
    if not isinstance(student_ids, list) or not student_ids:
        return jsonify({'error': 'studentIds must be a non-empty list'}), 400

    adviser_name = adviser.get('name', '')
    assigned = 0
    errors = []
    for sid in student_ids:
        sid = (sid or '').strip()
        if not sid:
            continue
        student = svc.get_user(sid)
        if not student:
            errors.append(f'{sid}: student not found')
            continue
        if _effective_role(student.get('role', '')) != 'student':
            errors.append(f'{sid}: user is not a student')
            continue
        try:
            svc.update_user(sid, {'adviserId': adviser_id, 'adviserName': adviser_name})
            assigned += 1
        except Exception as e:
            errors.append(f'{sid}: {str(e)}')

    return jsonify({'success': True, 'assigned': assigned, 'errors': errors}), 200


# ─────────────────────────────────────────────
# UNASSIGN ONE STUDENT  DELETE /api/users/<adviser_id>/assign-students/<student_id>
# Removes a student from a specific adviser.
# ─────────────────────────────────────────────
@user_bp.route('/<adviser_id>/assign-students/<student_id>', methods=['DELETE'])
@jwt_required()
def unassign_student_from_adviser(adviser_id, student_id):
    """
    Remove a student from an adviser's list.
    Only coordinator and chairperson roles may call this endpoint.
    """
    svc = _get_service()
    caller_role = _current_user_role(svc)
    if caller_role not in ('coordinator', 'chairman'):
        return jsonify({'error': 'Only coordinators and chairpersons can unassign students'}), 403

    student = svc.get_user(student_id)
    if not student:
        return jsonify({'error': 'Student not found'}), 404
    if _effective_role(student.get('role', '')) != 'student':
        return jsonify({'error': 'Target user is not a student'}), 400
    if student.get('adviserId') != adviser_id:
        return jsonify({'error': 'Student is not assigned to this adviser'}), 400

    result = svc.update_user(student_id, {'adviserId': None, 'adviserName': None})
    if result.get('success'):
        return jsonify({'success': True}), 200
    return jsonify({'error': result.get('error', 'Failed to unassign student')}), 400


# ─────────────────────────────────────────────
# UNASSIGN  POST /api/users/<user_id>/unassign
# Removes the adviser or supervisor assignment from a student without
# deleting the student account or any records.
# ─────────────────────────────────────────────
@user_bp.route('/<user_id>/unassign', methods=['POST'])
@jwt_required()
def unassign_student(user_id):
    """
    Remove the current adviser's or supervisor's link from a student.
    - Advisers: clears student.adviserId (and adviserName if present)
    - Supervisors: clears student.supervisorId (and company/companyId)
    - Coordinators/Chairmen: can clear both
    Does NOT delete the student account or any attendance/report records.
    """
    svc = _get_service()
    current_user_id = get_jwt_identity()
    caller = svc.get_user(current_user_id)
    if not caller:
        return jsonify({'error': 'User not found'}), 403
    caller_role = _effective_role(caller.get('role', ''))
    if caller_role not in ('adviser', 'supervisor', 'coordinator', 'chairman'):
        return jsonify({'error': 'Unauthorized'}), 403

    student = svc.get_user(user_id)
    if not student:
        return jsonify({'error': 'Student not found'}), 404
    if _effective_role(student.get('role', '')) != 'student':
        return jsonify({'error': 'Target user is not a student'}), 400

    # Verify scope: advisers can only unassign their own students
    if caller_role == 'adviser':
        if student.get('adviserId') != current_user_id:
            return jsonify({'error': 'This student is not assigned to you'}), 403
        update_data = {'adviserId': None, 'adviserName': None}
    elif caller_role == 'supervisor':
        if student.get('supervisorId') != current_user_id:
            return jsonify({'error': 'This intern is not assigned to you'}), 403
        update_data = {'supervisorId': None, 'supervisorName': None,
                       'companyId': None, 'company': None, 'companyName': None}
    else:
        # Coordinator/Chairman can unassign everything
        data = (svc.db.collection('users').document(user_id).get().to_dict()
                if svc.db else student)
        update_data = {}
        if data.get('adviserId'):
            update_data.update({'adviserId': None, 'adviserName': None})
        if data.get('supervisorId'):
            update_data.update({'supervisorId': None, 'supervisorName': None,
                                'companyId': None, 'company': None, 'companyName': None})
        if not update_data:
            return jsonify({'message': 'Student has no active assignments to remove'}), 200

    result = svc.update_user(user_id, update_data)
    if result.get('success'):
        # Also update application_plans status so Part A's guard is consistent.
        try:
            if svc.db:
                assigned_plans = list(
                    svc.db.collection('application_plans')
                    .where('studentId', '==', user_id)
                    .where('status', '==', 'assigned')
                    .stream()
                )
                for plan_doc in assigned_plans:
                    plan_doc.reference.update({'status': 'unassigned'})
        except Exception as e:
            print(f"[unassign_student] Could not update plan status for {user_id}: {e}")
            # Non-fatal: user document fields are already cleared.
        return jsonify({'success': True, 'message': 'Student unassigned successfully'}), 200
    return jsonify({'error': result.get('error', 'Failed to unassign student')}), 400


# ─────────────────────────────────────────────
# DELETE  DELETE /api/users/<user_id>
# ─────────────────────────────────────────────
# ─────────────────────────────────────────────
# STUDENT RESET  POST /api/users/<user_id>/reset
# Clears face registration + pending internship plan so student can re-register.
# Only coordinators and chairmen may call this.
# Preserves attendance history, OJT hours, evaluations, and completed records.
# ─────────────────────────────────────────────
@user_bp.route('/<user_id>/reset', methods=['POST'])
@jwt_required()
def reset_student(user_id):
    """
    Reset a student's face registration and internship plan.
    Preserves all attendance, OJT hours, and historical records.
    """
    svc = _get_service()
    current_user_id = get_jwt_identity()
    caller = svc.get_user(current_user_id)
    if not caller:
        return jsonify({'error': 'Caller not found'}), 404

    caller_role = _effective_role(caller.get('role', ''))
    if caller_role not in ('coordinator', 'chairman'):
        return jsonify({'error': 'Only coordinators and chairpersons can reset student accounts'}), 403

    student = svc.get_user(user_id)
    if not student:
        return jsonify({'error': 'Student not found'}), 404
    if _effective_role(student.get('role', '')) != 'student':
        return jsonify({'error': 'This endpoint is for student accounts only'}), 400

    # Fields to clear — face registration + plan status
    reset_data = {
        'facePhotoUrl':       None,
        'faceData':           None,
        'faceDescriptor':     None,
        'faceThumb':          None,
        'faceRegisteredAt':   None,
        'resetAt':            datetime.now().isoformat(),
        'resetBy':            current_user_id,
        'resetByName':        caller.get('name', ''),
    }
    svc.update_user(user_id, reset_data)

    # Delete face records in face_registrations collection
    try:
        if svc.db:
            for doc in svc.db.collection('face_registrations') \
                    .where('userId', '==', user_id).stream():
                doc.reference.delete()
    except Exception as e:
        print(f'[reset_student] face_registrations cleanup error: {e}')

    # Withdraw pending / submitted internship plans (preserve assigned ones)
    try:
        plans = svc.get_application_plans(student_id=user_id) or []
        for plan in plans:
            if plan.get('status') in ('pending', 'submitted'):
                svc.update_application_plan(plan['id'], {
                    'status':      'withdrawn',
                    'withdrawnAt': datetime.now().isoformat(),
                    'withdrawnBy': current_user_id,
                    'withdrawNote': 'Reset by coordinator/chairperson',
                })
    except Exception as e:
        print(f'[reset_student] plan withdrawal error: {e}')

    print(f'[reset_student] Student {user_id} reset by {current_user_id} ({caller_role})')
    return jsonify({
        'success': True,
        'message': f'Student {student.get("name", user_id)} has been reset. They can now register a new face and submit a new internship plan.',
        'studentId': user_id,
        'resetBy':   current_user_id,
        'resetAt':   reset_data['resetAt'],
    }), 200


@user_bp.route('/<user_id>', methods=['DELETE'])
@jwt_required()
def delete_user(user_id):
    """Delete a user by ID"""
    svc = _get_service()

    # Prevent self-deletion
    current_user_id = get_jwt_identity()
    if current_user_id == user_id:
        return jsonify({'error': 'You cannot delete your own account'}), 403

    result = svc.delete_user(user_id)

    if result.get('success'):
        _cache_clear('all_users')
        return jsonify({'message': 'User deleted successfully'}), 200
    return jsonify({'error': result.get('error', 'Delete failed')}), 400


# ─────────────────────────────────────────────────────────────────────────────
# CLEANUP: DELETE stuck/incomplete user by ID number
# DELETE /api/users/by-id-number/<id_number>
# Coordinator/chairman only. Removes records that have the given idNumber but
# are incomplete (no password hash) so the coordinator can recreate them.
# ─────────────────────────────────────────────────────────────────────────────
@user_bp.route('/by-id-number/<id_number>', methods=['DELETE'])
@jwt_required()
def delete_user_by_id_number(id_number):
    """Remove a stuck/incomplete user record by ID number so it can be recreated."""
    svc = _get_service()
    caller_role = _current_user_role(svc)
    if caller_role not in ('coordinator', 'chairman', 'admin'):
        return jsonify({'error': 'Only coordinators and chairpersons can use this endpoint'}), 403

    if not svc.db:
        return jsonify({'error': 'Database not available'}), 503

    try:
        query = svc.db.collection('users').where('idNumber', '==', id_number).limit(5)
        docs = list(query.get())
        if not docs:
            return jsonify({'error': f'No user found with ID number {id_number}'}), 404

        deleted = 0
        for doc in docs:
            doc.reference.delete()
            deleted += 1
        _cache_clear('all_users')
        return jsonify({'success': True, 'deleted': deleted, 'message': f'Removed {deleted} record(s) with idNumber={id_number}'}), 200
    except Exception as e:
        return jsonify({'error': str(e)}), 500
