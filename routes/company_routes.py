"""
TrackIt System - Company CRUD Routes
Partner companies for OJT (Host Training Establishments)
"""

from flask import Blueprint, request, jsonify
from flask_jwt_extended import jwt_required
from services.firebase_service import FirebaseService

company_bp = Blueprint('companies', __name__)

import time as _time
_co_cache: dict = {}
_CO_TTL = 60  # seconds — companies change rarely

def _co_cache_get(key):
    e = _co_cache.get(key)
    if e and (_time.time() - e['ts']) < _CO_TTL:
        return e['val']
    return None

def _co_cache_set(key, val):
    _co_cache[key] = {'val': val, 'ts': _time.time()}

def _co_cache_clear():
    _co_cache.clear()

_firebase_service = None


def set_firebase_service(service: FirebaseService):
    global _firebase_service
    _firebase_service = service


def _get_service() -> FirebaseService:
    global _firebase_service
    if _firebase_service is None:
        _firebase_service = FirebaseService()
    return _firebase_service


# ─────────────────────────────────────────────────────────────────────────────
# ASSIGNMENT AVAILABILITY HELPERS
# Firestore is the source of truth: a supervisor/adviser counts as assigned
# when any company or HTE profile record still references them (by id or by
# exact name), or when an assignment claim names a company that still exists.
# ─────────────────────────────────────────────────────────────────────────────
_ASSIGN_KIND_FIELDS = {
    'supervisor': ('supervisorId', 'supervisor', ('supervisor',)),
    'adviser':    ('adviserId',    'adviser',   ('adviser', 'adviserName')),
}


def _iter_company_records(svc):
    """Yield every company / HTE profile record Firestore holds."""
    for getter in (svc.get_companies, getattr(svc, 'get_hte_profiles', None)):
        if getter is None:
            continue
        try:
            for rec in (getter() or []):
                if isinstance(rec, dict):
                    yield rec
        except Exception as e:
            print(f"[assignments] record scan skipped: {e}")


def _claim_conflict(svc, kind, user_id):
    """Return the claim dict holding this supervisor/adviser, or None."""
    try:
        for claim in (svc.get_company_assignment_claims() or []):
            if not isinstance(claim, dict):
                continue
            if (claim.get('kind') or '').strip().lower() != kind:
                continue
            if (claim.get('userId') or '').strip() == user_id:
                return claim
    except Exception as e:
        print(f"[assignments] claim scan skipped: {e}")
    return None


def _assigned_elsewhere(svc, kind, user_id, exclude_company_id=''):
    """Return the company record currently holding this user, or None."""
    if not user_id:
        return None
    user = None
    try:
        user = svc.get_user(user_id)
    except Exception:
        user = None
    uname = ((user or {}).get('name') or '').strip().lower()
    id_field, name_field, _ = _ASSIGN_KIND_FIELDS.get(kind, ('', '', ()))
    exclude = (exclude_company_id or '').strip()

    for rec in _iter_company_records(svc):
        rid = (rec.get('id') or '').strip()
        if rid and rid == exclude:
            continue
        held_id = (rec.get(id_field) or '').strip() if id_field else ''
        held_name = (rec.get(name_field) or '').strip().lower() if name_field else ''
        if held_id == user_id or (uname and held_name == uname):
            return rec

    claim = _claim_conflict(svc, kind, user_id)
    if claim:
        cid = (claim.get('companyId') or '').strip()
        if cid and cid != exclude:
            named = None
            try:
                named = svc.get_company(cid)
            except Exception:
                named = None
            return {'id': cid, 'name': (named or {}).get('name') or cid}
    return None


def _conflict_response(kind, conflict):
    label = 'Supervisor' if kind == 'supervisor' else 'Adviser'
    where = (conflict.get('name') or conflict.get('id') or 'another partner company')
    return jsonify({'error': f'{label} is already assigned to {where}. '
                             'Remove that assignment first.'}), 409


def _clear_record_assignment(svc, company_id, fields):
    """Clear assignment fields on a company record in whichever collection holds it."""
    try:
        if svc.update_company(company_id, dict(fields)).get('success'):
            return
    except Exception as e:
        print(f"[assignments] clear via companies failed: {e}")
    try:
        svc.update_hte_profile(company_id, dict(fields))
    except Exception as e:
        print(f"[assignments] clear via hte_profiles failed: {e}")


def _clear_other_assignments(svc, kind, user_id, exclude_company_id=''):
    """Strip this supervisor/adviser from every OTHER company record.

    Keeps a link from ever existing on two companies at once: the assign
    endpoints intentionally move a person, so older records are cleared while
    the caller keeps exclusive ownership of the assignment.
    """
    if not user_id:
        return
    id_field, name_field, _ = _ASSIGN_KIND_FIELDS.get(kind, ('', '', ()))
    clear_fields = {id_field: '', name_field: ''}
    exclude = (exclude_company_id or '').strip()
    user = None
    try:
        user = svc.get_user(user_id)
    except Exception:
        user = None
    uname = ((user or {}).get('name') or '').strip().lower()

    for rec in _iter_company_records(svc):
        rid = (rec.get('id') or '').strip()
        if rid and rid == exclude:
            continue
        held_id = (rec.get(id_field) or '').strip() if id_field else ''
        held_name = (rec.get(name_field) or '').strip().lower() if name_field else ''
        if held_id == user_id or (uname and held_name == uname):
            target = rid or (rec.get('companyId') or '')
            if target:
                _clear_record_assignment(svc, target, clear_fields)
    _release_assignment(svc, kind, user_id)


def _claim_assignment(svc, kind, user_id, company_id, allow_takeover=False):
    """Best-effort claim write; logs only (guards already ran before writes)."""
    try:
        result = svc.claim_company_assignment(kind, user_id, company_id,
                                              allow_takeover=allow_takeover)
        if not result.get('success'):
            print(f"[assignments] claim {kind} {user_id} -> {company_id} rejected: {result.get('error')}")
    except Exception as e:
        print(f"[assignments] claim {kind} {user_id} -> {company_id} failed: {e}")


def _release_assignment(svc, kind, user_id):
    if not user_id:
        return
    try:
        svc.release_company_assignment(kind, user_id)
    except Exception as e:
        print(f"[assignments] release {kind} {user_id} failed: {e}")


def _link_user_company(svc, user_id, company):
    """Mirror the company assignment onto the supervisor/adviser user record."""
    if not user_id or not company:
        return
    try:
        svc.update_user(user_id, {
            'companyId':   company.get('id', ''),
            'companyName': company.get('name', ''),
            'company':     company.get('name', ''),
        })
    except Exception as e:
        print(f"[assignments] link user {user_id} to company failed: {e}")


def _unlink_user_company(svc, user_id, kind):
    """Free a supervisor/adviser user record from its (now removed) company."""
    if not user_id:
        return
    try:
        user = svc.get_user(user_id)
    except Exception:
        user = None
    if not user:
        return
    role = (user.get('role') or '').lower().strip()
    role = {'admin': 'coordinator', 'employee': 'adviser'}.get(role, role)
    if role != kind:
        return
    try:
        svc.update_user(user_id, {'companyId': '', 'companyName': '', 'company': ''})
    except Exception as e:
        print(f"[assignments] unlink user {user_id} failed: {e}")


# ─────────────────────────────────────────────
# LIST  GET /api/companies[?search=<name>]
# ─────────────────────────────────────────────
@company_bp.route('', methods=['GET'])
@jwt_required()
def list_companies():
    """
    Get all partner companies.
    Optional query param ?search=<name> filters results to companies whose
    name contains the search string (case-insensitive substring match).
    """
    svc = _get_service()
    search = (request.args.get('search') or '').strip().lower()
    cache_key = f'companies:{search}'
    cached = _co_cache_get(cache_key)
    if cached is not None:
        return jsonify(cached), 200

    companies = list(svc.get_companies() or [])

    # Include HTE profiles uploaded by coordinators/chairpersons so the
    # mobile app sees the same establishments as the web admin.
    try:
        seen = {(c.get('name') or '').strip().lower() for c in companies if c.get('name')}
        hte_profiles = svc.get_hte_profiles() or []
        print(f"[list_companies] Found {len(hte_profiles)} HTE profiles")
        for h in hte_profiles:
            name = (h.get('name') or '').strip()
            if not name:
                continue
            key = name.lower()
            if key in seen:
                continue
            seen.add(key)
            # Debug: print HTE profile details
            print(f"[list_companies] Adding HTE: {name}, skills: {h.get('requiredSkills')}, adviser: {h.get('adviser')}")
            companies.append({
                'id': h.get('id'),
                'name': name,
                'address': h.get('address') or h.get('location') or '',
                'location': h.get('location') or h.get('address') or '',
                'supervisor': h.get('supervisor') or h.get('contactPerson') or '',
                'contact': h.get('contact') or h.get('contactPhone') or h.get('contactEmail') or '',
                'description': h.get('description') or '',
                'status': h.get('status') or 'active',
                'internCount': h.get('internCount') or 0,
                'requiredSkills': h.get('requiredSkills') or [],
                'adviser': h.get('adviser') or h.get('adviserName') or '',
                'source': 'hte_profiles',
            })
    except Exception as e:
        print(f"[list_companies] HTE merge skipped: {e}")

    if search:
        companies = [
            c for c in companies
            if search in (c.get('name') or '').strip().lower()
        ]

    _co_cache_set(cache_key, companies)
    return jsonify(companies), 200


# ─────────────────────────────────────────────
# LOOKUP BY NAME  GET /api/companies/by-name/<name>
# ─────────────────────────────────────────────
@company_bp.route('/by-name/<path:company_name>', methods=['GET'])
@jwt_required()
def get_company_by_name(company_name):
    """
    GET /api/companies/by-name/<company_name>
    Finds a company whose name matches company_name using:
      1. Exact case-insensitive match
      2. Substring / partial match (the stored name contains company_name)
      3. Reverse partial match (company_name contains the stored name)
    Returns the first match or 404.
    This endpoint allows the Flutter client to resolve a company when only
    the display name is known (e.g. "NEXEN" → "NEXEN Innovation Technologies Inc.").
    """
    svc = _get_service()
    needle = company_name.strip().lower()
    if not needle:
        return jsonify({'error': 'Company name is required'}), 400

    companies = svc.get_companies()

    # Pass 1: exact case-insensitive match
    for c in companies:
        if (c.get('name') or '').strip().lower() == needle:
            return jsonify(c), 200

    # Pass 2: stored name contains the search term
    for c in companies:
        haystack = (c.get('name') or '').strip().lower()
        if needle in haystack:
            return jsonify(c), 200

    # Pass 3: search term contains the stored name (e.g. needle is the full name,
    # stored is an abbreviation)
    for c in companies:
        haystack = (c.get('name') or '').strip().lower()
        if haystack and haystack in needle:
            return jsonify(c), 200

    return jsonify({'error': 'Company not found'}), 404


# ─────────────────────────────────────────────
# CREATE  POST /api/companies
# ─────────────────────────────────────────────
@company_bp.route('', methods=['POST'])
@jwt_required()
def create_company():
    """Create a new company"""
    svc = _get_service()
    data = request.get_json()

    if not data:
        return jsonify({'error': 'No data provided'}), 400

    name = data.get('name', '').strip()
    address = data.get('address', '').strip()
    supervisor = data.get('supervisor', '').strip()
    supervisor_id = (data.get('supervisorId') or '').strip()
    contact = data.get('contact', '').strip()
    status = data.get('status', 'active').strip()
    description = data.get('description', '').strip()
    logo = data.get('logo', '').strip()
    document_data = data.get('document', '').strip()
    document_name = data.get('documentName', '').strip()
    document_type = data.get('documentType', '').strip()
    adviser = data.get('adviser', '').strip()
    adviser_id = data.get('adviserId', '').strip()
    required_skills = data.get('requiredSkills', [])
    intern_capacity = int(data.get('internCapacity', 0) or 0)
    latitude = data.get('latitude')
    longitude = data.get('longitude')
    gps_radius = data.get('gpsRadius', 200)

    if not name:
        return jsonify({'error': 'Company name is required'}), 400

    # Duplicate-assignment guard: the selected supervisor/adviser must not
    # already be linked to another partner company (Firestore is the source
    # of truth, so concurrent coordinators are checked server-side).
    for kind, user_id in (('supervisor', supervisor_id), ('adviser', adviser_id)):
        if not user_id:
            continue
        conflict = _assigned_elsewhere(svc, kind, user_id)
        if conflict:
            return _conflict_response(kind, conflict)

    company_data = {
        'name': name,
        'address': address,
        'supervisor': supervisor,
        'supervisorId': supervisor_id,
        'contact': contact,
        'status': status,
        'description': description,
        'logo': logo,
        'document': document_data,
        'documentName': document_name,
        'documentType': document_type,
        'adviser': adviser,
        'adviserId': adviser_id,
        'adviserName': adviser,
        'requiredSkills': required_skills,
        'internCapacity': intern_capacity,
        'totalSlots': intern_capacity,
        'availableSlots': intern_capacity,
        'gpsRadius': int(gps_radius) if gps_radius is not None else 200,
    }
    if latitude is not None:
        company_data['latitude'] = float(latitude)
    if longitude is not None:
        company_data['longitude'] = float(longitude)

    result = svc.create_company(company_data)

    if result.get('success'):
        created = result.get('company') or company_data
        _co_cache_clear()
        # Record assignment claims and link the user records so the
        # supervisor/adviser is immediately hidden from other company forms.
        for kind, user_id in (('supervisor', supervisor_id), ('adviser', adviser_id)):
            if user_id:
                _claim_assignment(svc, kind, user_id, created.get('id', ''))
                _link_user_company(svc, user_id, created)
        return jsonify(created), 201
    return jsonify({'error': result.get('error', 'Failed to create company')}), 400


# ─────────────────────────────────────────────
# READ ONE  GET /api/companies/<company_id>
# ─────────────────────────────────────────────
@company_bp.route('/<company_id>', methods=['GET'])
@jwt_required()
def get_company(company_id):
    """Get a single company by ID"""
    svc = _get_service()
    company = svc.get_company(company_id)

    if not company:
        return jsonify({'error': 'Company not found'}), 404

    return jsonify(company), 200


# ─────────────────────────────────────────────
# UPDATE  PUT /api/companies/<company_id>
# ─────────────────────────────────────────────
@company_bp.route('/<company_id>', methods=['PUT'])
@jwt_required()
def update_company(company_id):
    """Update company fields"""
    svc = _get_service()
    data = request.get_json()

    if not data:
        return jsonify({'error': 'No data provided'}), 400

    allowed = {'name', 'address', 'supervisor', 'contact', 'contactPhone', 'status', 'description', 'logo',
               'document', 'documentName', 'documentType',
               'internCapacity', 'totalSlots', 'availableSlots', 'adviser', 'adviserId', 'adviserName', 'requiredSkills',
               'latitude', 'longitude', 'gpsRadius', 'supervisorId'}
    update_data = {k: v for k, v in data.items() if k in allowed}

    # Cast slot/capacity fields to int
    for int_field in ('internCapacity', 'totalSlots', 'availableSlots'):
        if int_field in update_data:
            try:
                update_data[int_field] = int(update_data[int_field])
            except (TypeError, ValueError):
                return jsonify({'error': f'{int_field} must be a number'}), 400

    # Normalise assignment ids so guards below always see plain strings
    for id_field in ('supervisorId', 'adviserId'):
        if id_field in update_data:
            try:
                update_data[id_field] = str(update_data[id_field] or '').strip()
            except Exception:
                update_data[id_field] = ''

    if not update_data:
        return jsonify({'error': 'No valid fields to update'}), 400

    company = None
    try:
        company = svc.get_company(company_id)
    except Exception:
        company = None
    old_supervisor_id = ((company or {}).get('supervisorId') or '').strip()
    old_adviser_id = ((company or {}).get('adviserId') or '').strip()

    # Duplicate-assignment guard + claim bookkeeping for the new selections
    for kind, id_field in (('supervisor', 'supervisorId'), ('adviser', 'adviserId')):
        new_id = update_data.get(id_field, None)
        if new_id is None:
            continue
        if new_id:
            conflict = _assigned_elsewhere(svc, kind, new_id, exclude_company_id=company_id)
            if conflict:
                return _conflict_response(kind, conflict)
        elif kind == 'supervisor' and old_supervisor_id and old_supervisor_id != new_id:
            # Assignment cleared: free the supervisor immediately
            _release_assignment(svc, 'supervisor', old_supervisor_id)
            _unlink_user_company(svc, old_supervisor_id, 'supervisor')
        elif kind == 'adviser' and old_adviser_id and old_adviser_id != new_id:
            # Assignment cleared: free the adviser immediately
            _release_assignment(svc, 'adviser', old_adviser_id)
            _unlink_user_company(svc, old_adviser_id, 'adviser')

    result = svc.update_company(company_id, update_data)

    if result.get('success'):
        updated = result.get('company') or {}
        _co_cache_clear()
        for kind, new_id, old_id in (
                ('supervisor', update_data.get('supervisorId'), old_supervisor_id),
                ('adviser', update_data.get('adviserId'), old_adviser_id)):
            if new_id is None:
                continue
            if new_id:
                _claim_assignment(svc, kind, new_id, company_id, allow_takeover=True)
                _link_user_company(svc, new_id, updated or {'id': company_id, 'name': updated.get('name', '')})
            elif old_id and old_id != new_id:
                _release_assignment(svc, kind, old_id)
        # Mirror assignment changes to the hte_profiles copy when one exists,
        # so availability scans never read a stale supervisor/adviser link.
        mirror_keys = {'supervisor', 'supervisorId', 'adviser', 'adviserId', 'adviserName'}
        mirror_fields = {k: v for k, v in update_data.items() if k in mirror_keys}
        if mirror_fields:
            try:
                svc.update_hte_profile(company_id, mirror_fields)
            except Exception as mirror_err:
                print(f"[update_company] hte_profiles mirror skipped (non-fatal): {mirror_err}")
        return jsonify(updated), 200
    return jsonify({'error': result.get('error', 'Update failed')}), 400


# ─────────────────────────────────────────────
# DELETE  DELETE /api/companies/<company_id>
# ─────────────────────────────────────────────
@company_bp.route('/<company_id>', methods=['DELETE'])
@jwt_required()
def delete_company(company_id):
    """Delete a company by ID (also accepts ?name=<name> to delete by name as fallback)"""
    svc = _get_service()

    # Capture the supervisor/adviser links before the record disappears so the
    # accounts can be freed as soon as the company is deleted.
    company = None
    try:
        company = svc.get_company(company_id)
    except Exception:
        company = None
    company = company or {}
    sup_id = (company.get('supervisorId') or '').strip()
    adv_id = (company.get('adviserId') or '').strip()
    company_name = (company.get('name') or '').strip()

    # Try by ID first
    result = svc.delete_company(company_id)

    # If ID-based delete failed, try name-based fallback
    if not result.get('success'):
        name_hint = (request.args.get('name') or '').strip() or company_name
        if name_hint:
            result = svc.delete_company_by_name(name_hint)

    if result.get('success'):
        _co_cache_clear()
        # Free the supervisor and adviser immediately
        for kind, user_id in (('supervisor', sup_id), ('adviser', adv_id)):
            _release_assignment(svc, kind, user_id)
            _unlink_user_company(svc, user_id, kind)
        return jsonify({'message': 'Company deleted successfully'}), 200
    return jsonify({'error': result.get('error', 'Delete failed')}), 400


# ─────────────────────────────────────────────────────────────────────────────
# CAPACITY  GET /api/companies/<company_id>/capacity
# ─────────────────────────────────────────────────────────────────────────────
@company_bp.route('/<company_id>/capacity', methods=['GET'])
@jwt_required()
def get_company_capacity(company_id):
    """
    Get current intern capacity stats for a company.
    Returns: { internCapacity, internCount, occupied, available, isFull }
    """
    svc = _get_service()
    company = svc.get_company(company_id)
    if not company:
        return jsonify({'error': 'Company not found'}), 404

    capacity = company.get('internCapacity') or company.get('totalSlots') or 0
    try:
        capacity = int(capacity)
    except (TypeError, ValueError):
        capacity = 0

    # Count active interns currently assigned to this company
    try:
        occupied = 0
        if svc.db:
            for doc in (svc.db.collection('users')
                        .where('role', '==', 'student').get()):
                d = doc.to_dict()
                if (d.get('companyId') == company_id or
                        (d.get('company') or '').strip().lower() ==
                        (company.get('name') or '').strip().lower()):
                    occupied += 1
        else:
            for u in (svc.users_db or {}).values():
                if u.get('role') == 'student' and (
                        u.get('companyId') == company_id or
                        (u.get('company') or '').strip().lower() ==
                        (company.get('name') or '').strip().lower()):
                    occupied += 1
    except Exception as e:
        print(f"[capacity] Warning: could not count interns: {e}")
        occupied = company.get('internCount', 0)

    available = max(0, capacity - occupied) if capacity > 0 else None
    is_full = (capacity > 0 and occupied >= capacity)

    return jsonify({
        'companyId':     company_id,
        'companyName':   company.get('name', ''),
        'internCapacity': capacity,
        'internCount':   occupied,
        'occupied':      occupied,
        'available':     available,
        'isFull':        is_full,
    }), 200


# ─────────────────────────────────────────────────────────────────────────────
# SET CAPACITY  PUT /api/companies/<company_id>/capacity
# Supervisor-only: set how many interns their company can take
# ─────────────────────────────────────────────────────────────────────────────
@company_bp.route('/<company_id>/capacity', methods=['PUT'])
@jwt_required()
def set_company_capacity(company_id):
    """
    Set the intern capacity for a company.
    Only the supervisor assigned to that company (or coordinator/chairman) may call this.
    Body: { "internCapacity": <int> }
    Validation: capacity must be >= current active intern count.
    Works for both 'companies' and 'hte_profiles' collections.
    """
    from flask_jwt_extended import get_jwt_identity
    svc = _get_service()
    current_user_id = get_jwt_identity()
    data = request.get_json() or {}

    # get_company now falls back to hte_profiles automatically
    print(f"[set_capacity] company_id={company_id!r}")
    company = svc.get_company(company_id)
    print(f"[set_capacity] company resolved: {company.get('name') if company else None}, source={company.get('_source') if company else 'NOT FOUND'}")

    # Last resort: the stored companyId may be stale — find by supervisor's company name
    if not company:
        caller_pre = svc.get_user(get_jwt_identity())
        if caller_pre:
            fallback_name = (caller_pre.get('company') or caller_pre.get('companyName') or '').strip()
            if fallback_name:
                print(f"[set_capacity] Trying name-based fallback: '{fallback_name}'")
                for cmp in (svc.get_companies() or []):
                    if (cmp.get('name') or '').strip().lower() == fallback_name.lower():
                        # Update the caller's companyId so next call uses the right ID
                        try:
                            svc.update_user(caller_pre['id'], {'companyId': cmp['id']})
                        except Exception:
                            pass
                        company = cmp
                        # Determine source from cmp data
                        company['_source'] = cmp.get('source', 'hte_profiles') if cmp.get('source') == 'hte_profiles' else 'companies'
                        # Re-resolve properly
                        company = svc.get_company(cmp['id']) or company
                        print(f"[set_capacity] Name fallback found: '{company.get('name')}' id={cmp['id']}")
                        break

    if not company:
        return jsonify({'error': 'Company not found'}), 404

    # Track which collection this record lives in
    record_source = company.get('_source', 'companies')

    caller = svc.get_user(current_user_id)
    if not caller:
        return jsonify({'error': 'Caller not found'}), 403

    role = (caller.get('role') or '').lower().strip()
    ROLE_ALIASES = {'admin': 'coordinator', 'employee': 'adviser'}
    role = ROLE_ALIASES.get(role, role)

    # Supervisors: must be assigned to this company
    if role == 'supervisor':
        caller_company = (caller.get('company') or '').strip().lower()
        cmp_name = (company.get('name') or '').strip().lower()
        cmp_id   = company.get('id', '')
        if (caller_company != cmp_name and
                caller.get('companyId', '') != cmp_id):
            return jsonify({'error': 'You can only manage the capacity of your own company'}), 403
    elif role not in ('coordinator', 'chairman'):
        return jsonify({'error': 'Only supervisors, coordinators, or chairpersons can set company capacity'}), 403

    try:
        new_capacity = int(data.get('internCapacity', 0))
    except (TypeError, ValueError):
        return jsonify({'error': 'internCapacity must be a positive integer'}), 400

    if new_capacity < 0:
        return jsonify({'error': 'internCapacity cannot be negative'}), 400

    # Count current active interns — capacity cannot be set below this
    try:
        occupied = 0
        if svc.db:
            for doc in (svc.db.collection('users')
                        .where('role', '==', 'student').get()):
                d = doc.to_dict()
                if (d.get('companyId') == company_id or
                        (d.get('company') or '').strip().lower() ==
                        (company.get('name') or '').strip().lower()):
                    occupied += 1
        else:
            for u in (svc.users_db or {}).values():
                if u.get('role') == 'student' and (
                        u.get('companyId') == company_id or
                        (u.get('company') or '').strip().lower() ==
                        (company.get('name') or '').strip().lower()):
                    occupied += 1
    except Exception:
        occupied = 0

    if new_capacity > 0 and new_capacity < occupied:
        return jsonify({
            'error': (
                f'Cannot set capacity to {new_capacity} — '
                f'the company currently has {occupied} active intern(s). '
                'Increase the capacity or remove interns first.'
            )
        }), 400

    available = max(0, new_capacity - occupied) if new_capacity > 0 else None
    new_status = 'full' if (new_capacity > 0 and occupied >= new_capacity) else 'active'

    capacity_fields = {
        'internCapacity': new_capacity,
        'totalSlots':     new_capacity,
        'availableSlots': available if available is not None else new_capacity,
        'status': new_status,
    }

    # Update the correct collection
    if record_source == 'hte_profiles':
        result = svc.update_hte_profile(company_id, capacity_fields)
        # Mirror the change to the matching companies record if one exists
        try:
            cmp_name_key = (company.get('name') or '').strip().lower()
            if cmp_name_key:
                for cmp in (svc.get_companies() or []):
                    if (cmp.get('name') or '').strip().lower() == cmp_name_key:
                        svc.update_company(cmp['id'], capacity_fields)
                        break
        except Exception as mirror_err:
            print(f"[set_capacity] Mirror to companies failed (non-fatal): {mirror_err}")
        success = result.get('success')
    else:
        result = svc.update_company(company_id, capacity_fields)
        success = result.get('success')

    if success:
        return jsonify({
            'success':        True,
            'internCapacity': new_capacity,
            'occupied':       occupied,
            'available':      available,
            'isFull':         new_status == 'full',
            'status':         new_status,
        }), 200
    return jsonify({'error': result.get('error', 'Failed to update capacity')}), 400


# ─────────────────────────────────────────────────────────────────────────────
# ASSIGN SUPERVISOR  POST /api/companies/<company_id>/assign-supervisor
# Links a Supervisor user account to a company and vice versa.
# ─────────────────────────────────────────────────────────────────────────────
@company_bp.route('/<company_id>/assign-supervisor', methods=['POST'])
@jwt_required()
def assign_supervisor(company_id):
    """
    POST /api/companies/<company_id>/assign-supervisor
    Body: { "supervisorId": "<user_id>", "supervisorName": "<name>" }
    Links the company to the supervisor's user account:
      - Updates company.supervisorId + company.supervisor (name)
      - Updates supervisor user's company + companyId + companyName fields
    Only coordinators and chairpersons may call this.
    """
    from flask_jwt_extended import get_jwt_identity
    svc = _get_service()
    current_user_id = get_jwt_identity()
    data = request.get_json() or {}

    caller = svc.get_user(current_user_id)
    if not caller:
        return jsonify({'error': 'Caller not found'}), 403
    role = (caller.get('role') or '').lower().strip()
    role = {'admin': 'coordinator', 'employee': 'adviser'}.get(role, role)
    if role not in ('coordinator', 'chairman'):
        return jsonify({'error': 'Only coordinators or chairpersons can assign supervisors'}), 403

    company = svc.get_company(company_id)
    if not company:
        return jsonify({'error': 'Company not found'}), 404

    supervisor_id   = (data.get('supervisorId') or '').strip()
    supervisor_name = (data.get('supervisorName') or '').strip()

    if not supervisor_id:
        return jsonify({'error': 'supervisorId is required'}), 400

    supervisor = svc.get_user(supervisor_id)
    if not supervisor:
        return jsonify({'error': 'Supervisor user not found'}), 404
    sup_role = (supervisor.get('role') or '').lower().strip()
    sup_role = {'admin': 'coordinator', 'employee': 'adviser'}.get(sup_role, sup_role)
    if sup_role != 'supervisor':
        return jsonify({'error': 'Selected user is not a Supervisor'}), 400

    if not supervisor_name:
        supervisor_name = supervisor.get('name', '')

    # Server-side duplicate prevention: strip this supervisor from any other
    # company that still references them before the new link is written.
    _clear_other_assignments(svc, 'supervisor', supervisor_id, exclude_company_id=company_id)

    # Clear supervisorId from the supervisor's previous company so the
    # coordinator dashboard does not show a stale link after reassignment.
    old_company_id = (supervisor.get('companyId') or '').strip()
    if old_company_id and old_company_id != company_id:
        old_company = svc.get_company(old_company_id)
        if old_company:
            old_source = old_company.get('_source', 'companies')
            if old_source == 'hte_profiles':
                svc.update_hte_profile(old_company_id, {'supervisorId': '', 'supervisor': ''})
            else:
                svc.update_company(old_company_id, {'supervisorId': '', 'supervisor': ''})
        else:
            # Attempt both collections as fallback
            svc.update_company(old_company_id, {'supervisorId': '', 'supervisor': ''})
            try:
                svc.update_hte_profile(old_company_id, {'supervisorId': '', 'supervisor': ''})
            except Exception:
                pass
        print(f"[assign-supervisor] Cleared stale supervisorId from old company '{old_company_id}'")

    # Update the new company record (and its hte_profiles mirror if applicable)
    record_source = company.get('_source', 'companies')
    company_update = {
        'supervisorId': supervisor_id,
        'supervisor':   supervisor_name,
    }
    if record_source == 'hte_profiles':
        cmp_result = svc.update_hte_profile(company_id, company_update)
    else:
        cmp_result = svc.update_company(company_id, company_update)
        # Also mirror to hte_profiles if a matching record exists
        try:
            svc.update_hte_profile(company_id, company_update)
        except Exception:
            pass
    if not cmp_result.get('success'):
        return jsonify({'error': cmp_result.get('error', 'Failed to update company')}), 400

    # Update supervisor's user record so their dashboard shows the company
    svc.update_user(supervisor_id, {
        'companyId':   company_id,
        'companyName': company.get('name', ''),
        'company':     company.get('name', ''),
    })

    # Record the claim so concurrent coordinators cannot grab the same supervisor
    _claim_assignment(svc, 'supervisor', supervisor_id, company_id, allow_takeover=True)

    # Cascade to students: update companyId/companyName/company for all students
    # currently linked to this supervisor.  Uses Firestore batch writes (max 499 ops).
    new_company_name = company.get('name', '')
    try:
        if svc.db:
            student_docs = (svc.db.collection('users')
                            .where('supervisorId', '==', supervisor_id)
                            .get())
            student_list = [d for d in student_docs if (d.to_dict().get('role', '') or '').lower() == 'student']
            batch_size = 499
            for i in range(0, len(student_list), batch_size):
                batch = svc.db.batch()
                for doc in student_list[i:i + batch_size]:
                    batch.update(doc.reference, {
                        'companyId':   company_id,
                        'companyName': new_company_name,
                        'company':     new_company_name,
                    })
                batch.commit()
            print(f"[assign-supervisor] Cascaded company to {len(student_list)} student(s)")
    except Exception as ce:
        print(f"[assign-supervisor] Student cascade warning (non-fatal): {ce}")

    print(f"[assign-supervisor] Company '{company.get('name')}' linked to supervisor '{supervisor_name}' ({supervisor_id})")
    return jsonify({
        'success':        True,
        'companyId':      company_id,
        'companyName':    company.get('name', ''),
        'supervisorId':   supervisor_id,
        'supervisorName': supervisor_name,
    }), 200


# ─────────────────────────────────────────────────────────────────────────────
# ASSIGN ADVISER  POST /api/companies/<company_id>/assign-adviser
# Links an Adviser user account to a company and vice versa.
# ─────────────────────────────────────────────────────────────────────────────
@company_bp.route('/<company_id>/assign-adviser', methods=['POST'])
@jwt_required()
def assign_adviser(company_id):
    """
    POST /api/companies/<company_id>/assign-adviser
    Body: { "adviserId": "<user_id>", "adviserName": "<name>" }
    Links the company to the adviser's user account:
      - Clears adviserId/adviser from the adviser's previous company (both collections).
      - Writes adviserId/adviser/adviserName to the new company record.
      - Writes companyId/companyName/company to the adviser's users document.
      - Cascades companyId/companyName/company to students linked to this adviser.
    Only coordinators and chairpersons may call this.
    """
    from flask_jwt_extended import get_jwt_identity
    svc = _get_service()
    current_user_id = get_jwt_identity()
    data = request.get_json() or {}

    caller = svc.get_user(current_user_id)
    if not caller:
        return jsonify({'error': 'Caller not found'}), 403
    role = (caller.get('role') or '').lower().strip()
    role = {'admin': 'coordinator', 'employee': 'adviser'}.get(role, role)
    if role not in ('coordinator', 'chairman'):
        return jsonify({'error': 'Only coordinators or chairpersons can assign advisers'}), 403

    company = svc.get_company(company_id)
    if not company:
        return jsonify({'error': 'Company not found'}), 404

    adviser_id   = (data.get('adviserId') or '').strip()
    adviser_name = (data.get('adviserName') or '').strip()

    if not adviser_id:
        return jsonify({'error': 'adviserId is required'}), 400

    adviser = svc.get_user(adviser_id)
    if not adviser:
        return jsonify({'error': 'Adviser user not found'}), 404
    adv_role = (adviser.get('role') or '').lower().strip()
    adv_role = {'admin': 'coordinator', 'employee': 'adviser'}.get(adv_role, adv_role)
    if adv_role != 'adviser':
        return jsonify({'error': 'Selected user is not an Adviser'}), 400

    if not adviser_name:
        adviser_name = adviser.get('name', '')

    # Server-side duplicate prevention: strip this adviser from any other
    # company that still references them before the new link is written.
    _clear_other_assignments(svc, 'adviser', adviser_id, exclude_company_id=company_id)

    # Clear adviserId from the adviser's previous company (both collections)
    old_company_id = (adviser.get('companyId') or '').strip()
    if old_company_id and old_company_id != company_id:
        old_company = svc.get_company(old_company_id)
        clear_fields = {'adviserId': '', 'adviser': '', 'adviserName': ''}
        if old_company:
            old_source = old_company.get('_source', 'companies')
            if old_source == 'hte_profiles':
                svc.update_hte_profile(old_company_id, clear_fields)
            else:
                svc.update_company(old_company_id, clear_fields)
                try:
                    svc.update_hte_profile(old_company_id, clear_fields)
                except Exception:
                    pass
        else:
            svc.update_company(old_company_id, clear_fields)
            try:
                svc.update_hte_profile(old_company_id, clear_fields)
            except Exception:
                pass
        print(f"[assign-adviser] Cleared stale adviserId from old company '{old_company_id}'")

    # Write adviser fields to the new company record
    record_source = company.get('_source', 'companies')
    company_update = {
        'adviserId':   adviser_id,
        'adviser':     adviser_name,
        'adviserName': adviser_name,
    }
    if record_source == 'hte_profiles':
        cmp_result = svc.update_hte_profile(company_id, company_update)
    else:
        cmp_result = svc.update_company(company_id, company_update)
        try:
            svc.update_hte_profile(company_id, company_update)
        except Exception:
            pass
    if not cmp_result.get('success'):
        return jsonify({'error': cmp_result.get('error', 'Failed to update company')}), 400

    # Update adviser's user record so their dashboard shows the company
    svc.update_user(adviser_id, {
        'companyId':   company_id,
        'companyName': company.get('name', ''),
        'company':     company.get('name', ''),
    })

    # Record the claim so concurrent coordinators cannot grab the same adviser
    _claim_assignment(svc, 'adviser', adviser_id, company_id, allow_takeover=True)

    # Cascade to students: update companyId/companyName/company for all students
    # currently linked to this adviser.
    new_company_name = company.get('name', '')
    try:
        if svc.db:
            student_docs = (svc.db.collection('users')
                            .where('adviserId', '==', adviser_id)
                            .get())
            student_list = [d for d in student_docs if (d.to_dict().get('role', '') or '').lower() == 'student']
            batch_size = 499
            for i in range(0, len(student_list), batch_size):
                batch = svc.db.batch()
                for doc in student_list[i:i + batch_size]:
                    batch.update(doc.reference, {
                        'companyId':   company_id,
                        'companyName': new_company_name,
                        'company':     new_company_name,
                    })
                batch.commit()
            print(f"[assign-adviser] Cascaded company to {len(student_list)} student(s)")
    except Exception as ce:
        print(f"[assign-adviser] Student cascade warning (non-fatal): {ce}")

    print(f"[assign-adviser] Company '{company.get('name')}' linked to adviser '{adviser_name}' ({adviser_id})")
    return jsonify({
        'success':     True,
        'companyId':   company_id,
        'companyName': company.get('name', ''),
        'adviserId':   adviser_id,
        'adviserName': adviser_name,
    }), 200


# ─────────────────────────────────────────────────────────────────────────────
# REASSIGN STUDENT  POST /api/reassign-student
# ─────────────────────────────────────────────────────────────────────────────
@company_bp.route('/reassign-student', methods=['POST'])
@jwt_required()
def reassign_student():
    """
    Reassign a student from one company to another.
    Body: { "studentId": "<student_id>", "currentCompanyId": "<current_company_id>", "newCompanyId": "<new_company_id>" }
    Only coordinators and chairpersons can reassign students.
    Updates:
      - Student's companyId, companyName, and company fields
      - Old company's internCount (decrement)
      - New company's internCount (increment)
    Preserves all other student data (attendance, OJT hours, tasks, evaluations, adviser, supervisor).
    """
    from flask_jwt_extended import get_jwt_identity
    svc = _get_service()
    current_user_id = get_jwt_identity()
    data = request.get_json() or {}

    caller = svc.get_user(current_user_id)
    if not caller:
        return jsonify({'error': 'Caller not found'}), 403
    role = (caller.get('role') or '').lower().strip()
    role = {'admin': 'coordinator', 'employee': 'adviser'}.get(role, role)
    if role not in ('coordinator', 'chairman'):
        return jsonify({'error': 'Only coordinators or chairpersons can reassign students'}), 403

    student_id = data.get('studentId', '').strip()
    current_company_id = data.get('currentCompanyId', '').strip()
    new_company_id = data.get('newCompanyId', '').strip()

    if not student_id or not current_company_id or not new_company_id:
        return jsonify({'error': 'studentId, currentCompanyId, and newCompanyId are required'}), 400

    if current_company_id == new_company_id:
        return jsonify({'error': 'New company must be different from current company'}), 400

    student = svc.get_user(student_id)
    if not student:
        return jsonify({'error': 'Student not found'}), 404

    current_company = svc.get_company(current_company_id)
    new_company = svc.get_company(new_company_id)

    if not current_company or not new_company:
        return jsonify({'error': 'One or both companies not found'}), 404

    # Update student's company assignment
    student_update = {
        'companyId': new_company_id,
        'companyName': new_company.get('name', ''),
        'company': new_company.get('name', ''),
    }

    # Update supervisor from new company
    new_supervisor = new_company.get('supervisor') or new_company.get('contactPerson') or ''
    if new_supervisor:
        student_update['supervisorName'] = new_supervisor
        # Try to find supervisor user ID
        try:
            for doc in svc.db.collection('users').where('role', '==', 'supervisor').get():
                d = doc.to_dict()
                if d.get('name', '').strip().lower() == new_supervisor.strip().lower():
                    student_update['supervisorId'] = doc.id
                    break
        except:
            pass

    # Update adviser from new company
    new_adviser = new_company.get('adviser') or ''
    if new_adviser:
        student_update['adviserName'] = new_adviser
        # Try to find adviser user ID
        try:
            for doc in svc.db.collection('users').where('role', '==', 'adviser').get():
                d = doc.to_dict()
                if d.get('name', '').strip().lower() == new_adviser.strip().lower():
                    student_update['adviserId'] = doc.id
                    break
        except:
            pass

    svc.update_user(student_id, student_update)

    # Update old company's intern count
    old_intern_count = current_company.get('internCount', 0)
    if old_intern_count > 0:
        svc.update_company(current_company_id, {'internCount': old_intern_count - 1})

    # Update new company's intern count
    new_intern_count = new_company.get('internCount', 0)
    svc.update_company(new_company_id, {'internCount': new_intern_count + 1})

    print(f"[reassign-student] Student '{student.get('name')}' ({student_id}) reassigned from '{current_company.get('name')}' to '{new_company.get('name')}'")
    return jsonify({
        'success': True,
        'studentId': student_id,
        'studentName': student.get('name'),
        'previousCompany': current_company.get('name'),
        'newCompany': new_company.get('name'),
    }), 200


# ─────────────────────────────────────────────────────────────────────────────
# REMOVE COMPANY ASSIGNMENT  POST /api/remove-company-assignment
# ─────────────────────────────────────────────────────────────────────────────
@company_bp.route('/remove-company-assignment', methods=['POST'])
@jwt_required()
def remove_company_assignment():
    """
    Remove a student's company assignment (make them unassigned).
    Body: { "studentId": "<student_id>", "companyId": "<company_id>" }
    Only coordinators and chairpersons can remove assignments.
    Updates:
      - Student's companyId, companyName, and company fields (cleared)
      - Company's internCount (decrement)
    Preserves all other student data.
    """
    from flask_jwt_extended import get_jwt_identity
    svc = _get_service()
    current_user_id = get_jwt_identity()
    data = request.get_json() or {}

    caller = svc.get_user(current_user_id)
    if not caller:
        return jsonify({'error': 'Caller not found'}), 403
    role = (caller.get('role') or '').lower().strip()
    role = {'admin': 'coordinator', 'employee': 'adviser'}.get(role, role)
    if role not in ('coordinator', 'chairman'):
        return jsonify({'error': 'Only coordinators or chairpersons can remove assignments'}), 403

    student_id = data.get('studentId', '').strip()
    company_id = data.get('companyId', '').strip()

    if not student_id or not company_id:
        return jsonify({'error': 'studentId and companyId are required'}), 400

    student = svc.get_user(student_id)
    if not student:
        return jsonify({'error': 'Student not found'}), 404

    company = svc.get_company(company_id)
    if not company:
        return jsonify({'error': 'Company not found'}), 404

    # Clear student's company assignment
    student_update = {
        'companyId': '',
        'companyName': '',
        'company': '',
    }
    svc.update_user(student_id, student_update)

    # Update company's intern count
    intern_count = company.get('internCount', 0)
    if intern_count > 0:
        svc.update_company(company_id, {'internCount': intern_count - 1})

    print(f"[remove-company-assignment] Student '{student.get('name')}' ({student_id}) removed from '{company.get('name')}'")
    return jsonify({
        'success': True,
        'studentId': student_id,
        'studentName': student.get('name'),
        'previousCompany': company.get('name'),
    }), 200


# ─────────────────────────────────────────────────────────────────────────────
# RETROACTIVE ACCOUNT LINKING  POST /api/companies/link-accounts
# Scans every company and HTE profile whose supervisor/adviser is stored as
# plain text, looks up the matching user account by name, and saves the real
# user ID back.  Safe to call multiple times (idempotent).
# ─────────────────────────────────────────────────────────────────────────────
@company_bp.route('/link-accounts', methods=['POST'])
@jwt_required()
def link_accounts():
    """
    POST /api/companies/link-accounts
    Retroactively resolve supervisor/adviser names in all existing companies
    and HTE profiles to real user account IDs.

    Returns a summary of what was linked, what was already linked, and what
    could not be matched.
    """
    from flask_jwt_extended import get_jwt_identity
    svc = _get_service()
    current_user_id = get_jwt_identity()

    caller = svc.get_user(current_user_id)
    if not caller:
        return jsonify({'error': 'Caller not found'}), 403
    role = (caller.get('role') or '').lower().strip()
    role = {'admin': 'coordinator', 'employee': 'adviser'}.get(role, role)
    if role not in ('coordinator', 'chairman'):
        return jsonify({'error': 'Only coordinators or chairpersons can run account linking'}), 403

    # ── Build name lookup maps from all users ─────────────────────────────────
    all_users = svc.get_all_users()
    supervisor_by_name = {}
    adviser_by_name = {}
    for u in all_users:
        u_role = (u.get('role') or '').lower().strip()
        u_name_key = (u.get('name') or '').strip().lower()
        if not u_name_key:
            continue
        if u_role == 'supervisor':
            supervisor_by_name[u_name_key] = u
        elif u_role == 'adviser':
            adviser_by_name[u_name_key] = u

    def _find_user(name: str, role_map: dict):
        """Exact then partial name match. Returns user dict or None."""
        if not name:
            return None
        key = name.strip().lower()
        if key in role_map:
            return role_map[key]
        for stored_key, u in role_map.items():
            if key in stored_key or stored_key in key:
                return u
        return None

    linked = []
    already_linked = []
    unmatched = []

    # ── Process companies collection ──────────────────────────────────────────
    try:
        companies = svc.get_companies() or []
    except Exception as e:
        return jsonify({'error': f'Failed to load companies: {e}'}), 500

    for company in companies:
        cid = company.get('id', '')
        if not cid:
            continue
        cname = company.get('name', '')
        updates = {}

        # Supervisor
        sup_name = (company.get('supervisor') or company.get('contactPerson') or '').strip()
        sup_id   = (company.get('supervisorId') or '').strip()
        if sup_name and not sup_id:
            sup_user = _find_user(sup_name, supervisor_by_name)
            if sup_user:
                updates['supervisorId'] = sup_user['id']
                updates['supervisor']   = sup_user.get('name', sup_name)
                # Update the supervisor's user record to know their company
                try:
                    svc.update_user(sup_user['id'], {
                        'companyId':   cid,
                        'companyName': cname,
                        'company':     cname,
                    })
                except Exception as ue:
                    print(f"[link-accounts] Could not update supervisor user {sup_user['id']}: {ue}")
                linked.append({
                    'entity': 'company',
                    'company': cname,
                    'role': 'supervisor',
                    'name': sup_user.get('name', sup_name),
                    'id': sup_user['id'],
                })
            else:
                unmatched.append({'entity': 'company', 'company': cname, 'role': 'supervisor', 'name': sup_name})
        elif sup_id:
            already_linked.append({'entity': 'company', 'company': cname, 'role': 'supervisor', 'id': sup_id})

        # Adviser
        adv_name = (company.get('adviser') or company.get('adviserName') or '').strip()
        adv_id   = (company.get('adviserId') or '').strip()
        if adv_name and not adv_id:
            adv_user = _find_user(adv_name, adviser_by_name)
            if adv_user:
                updates['adviserId']   = adv_user['id']
                updates['adviser']     = adv_user.get('name', adv_name)
                updates['adviserName'] = adv_user.get('name', adv_name)
                linked.append({
                    'entity': 'company',
                    'company': cname,
                    'role': 'adviser',
                    'name': adv_user.get('name', adv_name),
                    'id': adv_user['id'],
                })
            else:
                unmatched.append({'entity': 'company', 'company': cname, 'role': 'adviser', 'name': adv_name})
        elif adv_id:
            already_linked.append({'entity': 'company', 'company': cname, 'role': 'adviser', 'id': adv_id})

        if updates:
            try:
                svc.update_company(cid, updates)
                print(f"[link-accounts] Updated company '{cname}': {list(updates.keys())}")
            except Exception as ue:
                print(f"[link-accounts] Failed to update company '{cname}': {ue}")

    # ── Process hte_profiles collection ──────────────────────────────────────
    try:
        hte_profiles = svc.get_hte_profiles() or []
    except Exception as e:
        hte_profiles = []
        print(f"[link-accounts] Could not load hte_profiles: {e}")

    for hte in hte_profiles:
        hid = hte.get('id', '')
        if not hid:
            continue
        hname = hte.get('name', '')
        updates = {}

        # Supervisor
        sup_name = (hte.get('supervisor') or hte.get('contactPerson') or '').strip()
        sup_id   = (hte.get('supervisorId') or '').strip()
        if sup_name and not sup_id:
            sup_user = _find_user(sup_name, supervisor_by_name)
            if sup_user:
                updates['supervisorId'] = sup_user['id']
                updates['supervisor']   = sup_user.get('name', sup_name)
                try:
                    svc.update_user(sup_user['id'], {
                        'companyId':   hid,
                        'companyName': hname,
                        'company':     hname,
                    })
                except Exception as ue:
                    print(f"[link-accounts] Could not update supervisor user {sup_user['id']}: {ue}")
                linked.append({
                    'entity': 'hte_profile',
                    'company': hname,
                    'role': 'supervisor',
                    'name': sup_user.get('name', sup_name),
                    'id': sup_user['id'],
                })
            else:
                unmatched.append({'entity': 'hte_profile', 'company': hname, 'role': 'supervisor', 'name': sup_name})
        elif sup_id:
            already_linked.append({'entity': 'hte_profile', 'company': hname, 'role': 'supervisor', 'id': sup_id})

        # Adviser
        adv_name = (hte.get('adviser') or hte.get('adviserName') or '').strip()
        adv_id   = (hte.get('adviserId') or '').strip()
        if adv_name and not adv_id:
            adv_user = _find_user(adv_name, adviser_by_name)
            if adv_user:
                updates['adviserId']   = adv_user['id']
                updates['adviser']     = adv_user.get('name', adv_name)
                updates['adviserName'] = adv_user.get('name', adv_name)
                linked.append({
                    'entity': 'hte_profile',
                    'company': hname,
                    'role': 'adviser',
                    'name': adv_user.get('name', adv_name),
                    'id': adv_user['id'],
                })
            else:
                unmatched.append({'entity': 'hte_profile', 'company': hname, 'role': 'adviser', 'name': adv_name})
        elif adv_id:
            already_linked.append({'entity': 'hte_profile', 'company': hname, 'role': 'adviser', 'id': adv_id})

        if updates:
            try:
                svc.update_hte_profile(hid, updates)
                print(f"[link-accounts] Updated HTE profile '{hname}': {list(updates.keys())}")
            except Exception as ue:
                print(f"[link-accounts] Failed to update HTE profile '{hname}': {ue}")

    print(f"[link-accounts] Done. linked={len(linked)}, already_linked={len(already_linked)}, unmatched={len(unmatched)}")
    return jsonify({
        'success': True,
        'linked': linked,
        'alreadyLinked': already_linked,
        'unmatched': unmatched,
        'summary': (
            f"Linked {len(linked)} account(s). "
            f"{len(already_linked)} already had IDs. "
            f"{len(unmatched)} name(s) could not be matched."
        ),
    }), 200
