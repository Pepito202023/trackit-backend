"""
TrackIt System - Attendance Routes
Handles check-in, check-out, and attendance record retrieval.
Accepts both multipart/form-data (with face photo) and JSON.
"""

from flask import Blueprint, request, jsonify, g
from flask_jwt_extended import jwt_required, get_jwt_identity
from datetime import datetime, timedelta, timezone
from services.firebase_service import FirebaseService
from services.location_service import (
    LocationService,
    CAMPUS_LAT,
    CAMPUS_LNG,
    CAMPUS_RADIUS_METERS,
)
from routes.face_routes import _registered_image_bytes, _image_match_score, _parse_descriptor, _descriptor_distance
import os
import copy
import uuid
import uuid as _uuid
import urllib.parse as _urllib_parse

attendance_bp = Blueprint('attendance', __name__)

# Shared service instance — injected by app.py
_firebase_service = None

# Firebase Storage bucket name (projectId.appspot.com)
STORAGE_BUCKET = os.environ.get('FIREBASE_STORAGE_BUCKET', 'trackit-system-3fcdd.firebasestorage.app')


def _upload_to_firebase_storage(image_bytes: bytes, destination_path: str):
    """Firebase Storage requires Blaze plan — skip and return None to use base64 fallback."""
    print(f"[Storage] Skipping Firebase Storage (Spark plan) — using base64 fallback for {destination_path}")
    return None


def set_firebase_service(service):
    global _firebase_service
    _firebase_service = service


def _get_service() -> FirebaseService:
    global _firebase_service
    if _firebase_service is None:
        _firebase_service = FirebaseService()
    return _firebase_service


def _get_current_user(svc: FirebaseService, user_id: str):
    """Fetch the current user's document, cached on Flask's g for the
    lifetime of the request (Fix 6 — avoids repeated get_user reads)."""
    if not getattr(g, '_current_user_loaded', False):
        g._current_user = svc.get_user(user_id)
        g._current_user_id = user_id
        g._current_user_loaded = True
    elif getattr(g, '_current_user_id', None) != user_id:
        # Different user id in the same request — refetch
        g._current_user = svc.get_user(user_id)
        g._current_user_id = user_id
    return g._current_user


def _hhmm(value, default_minutes: int) -> int:
    try:
        hour_text, minute_text = str(value).strip().split(':')[:2]
        return int(hour_text) * 60 + int(minute_text)
    except Exception:
        return default_minutes


def _log_session(entry: dict) -> str:
    session = str((entry or {}).get('session') or '').strip().lower()
    if session in ('morning', 'am'):
        return 'morning'
    if session in ('afternoon', 'pm'):
        return 'afternoon'
    return ''


def _is_open_log(entry: dict) -> bool:
    return bool(entry.get('checkIn')) and not entry.get('checkOut')


def _latest_open_log_index(logs: list):
    for index in range(len(logs) - 1, -1, -1):
        if _is_open_log(logs[index]):
            return index
    return None


def _entry_hours(entry: dict):
    # Absent sessions never credit hours, even if a legacy record stored some.
    if str((entry or {}).get('status') or '').strip().lower() == 'absent' \
            or entry.get('autoAbsent'):
        return 0.0
    hours = entry.get('workHours', entry.get('hours'))
    if hours is None:
        hours = FirebaseService._hours_between(entry.get('checkIn'), entry.get('checkOut'))
    try:
        return float(hours) if hours is not None else 0.0
    except (TypeError, ValueError):
        return 0.0


def _completed_hours(logs: list) -> float:
    return round(sum(_entry_hours(e) for e in logs if e.get('checkOut')), 2)


def _first_checkin_time(record: dict, logs: list):
    times = [e.get('checkIn') for e in logs if e.get('checkIn')]
    if record.get('checkIn'):
        times.append(record.get('checkIn'))
    return min((t for t in times if t), key=lambda t: str(t), default=None)


def _read_upload_bytes(file_storage):
    """Read a Werkzeug FileStorage fully into memory so the stream can be reused."""
    if not file_storage:
        return None
    try:
        file_storage.stream.seek(0)
    except Exception:
        pass
    data = file_storage.read()
    try:
        file_storage.stream.seek(0)
    except Exception:
        pass
    return data or None


def _compress_face_photo(image_bytes: bytes, max_dim: int = 800, quality: int = 70) -> bytes:
    """Downscale/re-encode a JPEG so base64 fallback stays well under Firestore's 1 MiB doc limit."""
    try:
        from PIL import Image
        import io
        img = Image.open(io.BytesIO(image_bytes))
        img = img.convert('RGB')
        img.thumbnail((max_dim, max_dim))
        buf = io.BytesIO()
        img.save(buf, format='JPEG', quality=quality, optimize=True)
        return buf.getvalue()
    except Exception as e:
        print(f"[PHOTO] Compression failed, using original bytes: {e}")
        return image_bytes


def _save_face_photo_bytes(image_bytes: bytes, user_id: str, event: str, filename_hint: str = 'photo.jpg'):
    """
    Upload face photo to Firebase Storage; return the public download URL.
    Falls back to a base64 data URL so the photo is never silently lost.
    """
    if not image_bytes:
        return None

    ext = os.path.splitext(filename_hint or 'photo.jpg')[1] or '.jpg'
    if ext.lower() not in ('.jpg', '.jpeg', '.png', '.webp'):
        ext = '.jpg'
    filename = f"{event}_{user_id}_{uuid.uuid4().hex[:8]}{ext}"

    # Compress first — smaller uploads and a much smaller base64 fallback.
    compressed = _compress_face_photo(image_bytes)

    url = _upload_to_firebase_storage(compressed, f'checkin_photos/{filename}')
    if url:
        print(f"[OK] Face photo uploaded to Firebase Storage: {url}")
        return url

    # Firebase Storage is unavailable on this project (no billing/bucket).
    # Fall back to a compressed base64 data URL stored in Firestore.
    print(f"[WARN] Firebase Storage upload failed — using base64 data URL fallback")
    import base64 as _b64
    b64 = _b64.b64encode(compressed).decode('utf-8')
    data_url = f"data:image/jpeg;base64,{b64}"
    print(f"[OK] Face photo stored as base64 data URL ({len(data_url)} chars)")
    return data_url


def _save_face_photo(file_storage, user_id: str, event: str):
    """Save an uploaded face photo and return a displayable URL."""
    data = _read_upload_bytes(file_storage)
    if not data:
        return None
    hint = getattr(file_storage, 'filename', None) or 'photo.jpg'
    return _save_face_photo_bytes(data, user_id, event, hint)


def _resolve_face_photo_url(parsed, current_user_id: str, event: str):
    """Persist the uploaded file; prefer a public http(s) URL for dashboards."""
    face_photo_file = parsed.get('facePhoto')
    override = (parsed.get('facePhotoUrl') or '').strip() or None
    saved = None

    def _log_url(u):
        if not u:
            return None
        return u if len(u) < 120 else f"{u[:80]}...<{len(u)} chars>"

    print(f"[PHOTO RESOLVE] event={event} user={current_user_id} has_file={face_photo_file is not None} override_url={_log_url(override)}")

    if face_photo_file:
        saved = _save_face_photo(face_photo_file, current_user_id, event)
        print(f"[PHOTO RESOLVE] saved local/storage URL: {_log_url(saved)}")

    if override and override.startswith(('http://', 'https://')):
        print(f"[PHOTO RESOLVE] using override Firebase URL: {override}")
        return override

    final_url = saved or override
    print(f"[PHOTO RESOLVE] final URL returned: {_log_url(final_url)}")
    return final_url


def _absolutize_photo_url(url):
    if not url or not isinstance(url, str):
        return url
    s = url.strip()
    if not s or s in ('null', 'undefined', 'local'):
        return None
    if s.startswith(('http://', 'https://', 'data:image')):
        return s
    base = (request.host_url or 'http://127.0.0.1:5000/').rstrip('/')
    return base + (s if s.startswith('/') else '/' + s)


def _absolutize_attendance_record(record):
    if not isinstance(record, dict):
        return record
    for key in (
        'checkInFacePhotoUrl', 'checkOutFacePhotoUrl',
        'checkInPhotoUrl', 'checkOutPhotoUrl', 'facePhotoUrl',
    ):
        if record.get(key):
            record[key] = _absolutize_photo_url(record[key])
    logs = record.get('timeLogs')
    if isinstance(logs, list):
        for log in logs:
            if not isinstance(log, dict):
                continue
            for key in (
                'checkInFacePhotoUrl', 'checkOutFacePhotoUrl',
                'checkInPhotoUrl', 'checkOutPhotoUrl', 'facePhotoUrl',
            ):
                if log.get(key):
                    log[key] = _absolutize_photo_url(log[key])
    return record


def _enforce_gps_radius(svc: FirebaseService, user_id: str, latitude, longitude):
    """GPS radius enforcement — checks that the user is within their assigned HTE radius."""
    cannot_verify = ('Cannot verify your location. Please ensure your HTE has a registered address and try again.', 422)

    try:
        user = _get_current_user(svc, user_id)
        if not user:
            return None  # no profile — cannot enforce

        company_id = str(user.get('companyId') or user.get('assignedHteId') or '').strip()
        company_name = str(
            user.get('companyName') or user.get('assignedHteName') or user.get('company') or ''
        ).strip()

        if not company_id or not company_name:
            try:
                plans = svc.get_application_plans(student_id=user_id) or []
                for plan in plans:
                    if not company_id:
                        company_id = str(plan.get('assignedHteId') or plan.get('companyId') or '').strip()
                    if not company_name:
                        company_name = str(
                            plan.get('assignedHteName') or plan.get('companyName') or ''
                        ).strip()
                    if company_id or company_name:
                        break
            except Exception as plan_err:
                print(f"[GPS RADIUS] plan lookup failed: {plan_err}")

        company = svc.get_company(company_id) if company_id else None
        address = str((company or {}).get('address') or (company or {}).get('location') or '').strip()
        name = str((company or {}).get('name') or company_name)
        campus_hte = LocationService.looks_like_ustp_oroquieta_campus(name=name, address=address)
        on_campus = LocationService.is_near_ustp_oroquieta_campus(latitude, longitude)

        if on_campus and campus_hte:
            return None

        hte_lat, hte_lng = LocationService.extract_hte_coordinates(company)
        if hte_lat is None and campus_hte:
            hte_lat, hte_lng = CAMPUS_LAT, CAMPUS_LNG
        if hte_lat is None and address:
            hte_lat, hte_lng = LocationService.geocode_address(address)
        if hte_lat is None and company_name:
            hte_lat, hte_lng = LocationService.geocode_address(company_name)
        if hte_lat is None and on_campus:
            blob = f'{name} {address} {company_name}'.lower()
            if any(token in blob for token in ('oroquieta', 'misamis', 'mobod', 'ustp')):
                hte_lat, hte_lng = CAMPUS_LAT, CAMPUS_LNG

        if hte_lat is None or hte_lng is None:
            return cannot_verify

        radius = (company or {}).get('gpsRadius')
        try:
            radius = float(radius) if radius is not None else CAMPUS_RADIUS_METERS
        except (TypeError, ValueError):
            radius = CAMPUS_RADIUS_METERS
        if campus_hte or on_campus:
            radius = max(radius, CAMPUS_RADIUS_METERS)

        within = LocationService.is_within_radius(
            float(latitude), float(longitude),
            hte_lat, hte_lng,
            radius_meters=radius
        )
        if not within:
            return (
                'Attendance Failed! You are not within your assigned HTE location. '
                'Please go to your assigned workplace to check in or check out.',
                403,
            )
    except Exception as e:
        print(f"[GPS RADIUS] check failed: {e}")
        try:
            if LocationService.is_near_ustp_oroquieta_campus(latitude, longitude):
                return None
        except Exception:
            pass
        return cannot_verify

    return None


def _parse_request():
    """Parse check-in/out data from multipart or JSON."""
    if request.content_type and 'multipart/form-data' in request.content_type:
        lat = request.form.get('latitude', '').strip()
        lng = request.form.get('longitude', '').strip()
        acc = request.form.get('accuracy', '').strip()
        return {
            'latitude':         float(lat) if lat else None,
            'longitude':        float(lng) if lng else None,
            'accuracy':         float(acc) if acc else None,
            'address':          request.form.get('address'),
            'faceVerified':     request.form.get('faceVerified', 'false').lower() == 'true',
            'livenessVerified': request.form.get('livenessVerified', 'false').lower() == 'true',
            'locationDisabled': request.form.get('locationDisabled', 'false').lower() == 'true',
            'facePhoto':        request.files.get('facePhoto'),
            'facePhotoUrl':     request.form.get('facePhotoUrl'),  # Firebase Storage URL
            '_faceVerifiedPresent': 'faceVerified' in request.form,
        }
    else:
        data = request.get_json() or {}
        location = data.get('location') or {}
        return {
            'latitude':         location.get('latitude'),
            'longitude':        location.get('longitude'),
            'accuracy':         location.get('accuracy'),
            'address':          location.get('address'),
            'faceVerified':     data.get('faceVerified', False),
            'livenessVerified': data.get('livenessVerified', False),
            'locationDisabled': data.get('locationDisabled', False),
            'facePhoto':        None,
            'facePhotoUrl':     data.get('facePhotoUrl'),
            '_faceVerifiedPresent': 'faceVerified' in data,
        }


@attendance_bp.route('/', methods=['GET'])
@jwt_required()
def get_attendance_records():
    svc = _get_service()
    current_user_id = get_jwt_identity()
    records = svc.get_attendance_records(
        user_id=current_user_id,
        date=request.args.get('date'),
        employee_id=request.args.get('employeeId'),
        start_date=request.args.get('startDate'),
        end_date=request.args.get('endDate'),
    )
    return jsonify(records), 200


@attendance_bp.route('/all', methods=['GET'])
@jwt_required()
def get_all_attendance_records():
    """Get all attendance records for admin view.
    Coordinators/admins see all students.
    Advisers see only their assigned students.
    """
    from flask_jwt_extended import get_jwt
    svc = _get_service()
    current_user_id = get_jwt_identity()
    date = request.args.get('date')
    start_date = request.args.get('startDate')
    end_date = request.args.get('endDate')

    # Determine caller role
    claims = get_jwt() or {}
    role = (claims.get('role') or '').lower().strip()
    role_aliases = {'admin': 'coordinator', 'employee': 'adviser'}
    effective_role = role_aliases.get(role, role)

    # If adviser, restrict to their assigned students
    if effective_role == 'adviser':
        my_students = svc.get_students_by_adviser(current_user_id)
        student_ids = {s['id'] for s in my_students}
        all_records = []
        for sid in student_ids:
            recs = svc.get_attendance_records(
                user_id=sid,
                date=date,
                start_date=start_date,
                end_date=end_date,
            )
            all_records.extend(recs)
        records = all_records
    elif effective_role == 'supervisor':
        # Supervisors see only attendance records for their assigned students
        my_students = svc.get_students_by_supervisor(current_user_id)
        student_ids = {s['id'] for s in my_students}
        all_records = []
        for sid in student_ids:
            recs = svc.get_attendance_records(
                user_id=sid,
                date=date,
                start_date=start_date,
                end_date=end_date,
            )
            all_records.extend(recs)
        records = all_records
    else:
        records = svc.get_attendance_records(
            date=date,
            start_date=start_date,
            end_date=end_date,
        )

    # Build a single user lookup map so each student doc is read at most once
    user_map = {}
    enriched_records = []
    for record in records:
        student = user_map.get(record.get('userId'))
        if student is None and record.get('userId'):
            student = svc.get_user(record.get('userId'))
            if student:
                user_map[record.get('userId')] = student
        if student:
            record['studentName'] = student.get('name', 'Unknown')
            record['idNumber'] = student.get('idNumber', '')
            record['department'] = student.get('department', '')
            # Include the student's assigned company so the frontend can filter by HTE
            record['company'] = (student.get('company') or student.get('companyName') or '').strip()
        enriched_records.append(_absolutize_attendance_record(record))

    # ── Recalculate present/late/absent status and credited hours using the
    # CURRENT OJT schedule (per-student override → supervisor schedule →
    # global settings). A check-in at or after the session end time is
    # absent and credits 0 hours. Corrected values are also written back to
    # the stored record so reports and total-hour endpoints stay consistent.
    try:
        settings = svc.get_settings()
        completed_hours_fixes = {}
        for rec in enriched_records:
            stu = user_map.get(rec.get('userId'))
            schedule = svc.get_student_session_schedule(stu, settings)
            time_logs = [
                copy.deepcopy(e) if isinstance(e, dict) else e
                for e in (rec.get('timeLogs') or [])
            ]
            orig_status = rec.get('status')
            orig_hours = rec.get('workHours')
            needs_fix = False
            for entry in time_logs:
                if not isinstance(entry, dict):
                    continue
                ci = entry.get('checkIn')
                if not ci:
                    if entry.get('autoAbsent'):
                        entry['workHours'] = 0.0
                        entry['hours'] = 0.0
                    continue
                session = _log_session(entry) or 'afternoon'
                ci_minutes = svc.checkin_minutes_of_day(ci)
                if ci_minutes is not None and not entry.get('autoAbsent'):
                    entry['status'] = svc.attendance_status_for_checkin(
                        session, ci_minutes, schedule
                    )
                if entry.get('checkOut'):
                    hours = svc.credited_session_hours(
                        session, ci, entry.get('checkOut'), schedule
                    )
                else:
                    hours = 0.0
                if entry.get('workHours') != hours or entry.get('hours') != hours:
                    entry['workHours'] = hours
                    entry['hours'] = hours
                    needs_fix = True

            status = svc.aggregate_attendance_status(
                time_logs, fallback=str(orig_status or 'present')
            )
            total_hours = round(
                sum(_entry_hours(e) for e in time_logs
                    if isinstance(e, dict) and e.get('checkOut')),
                2,
            )
            rec['timeLogs'] = time_logs
            rec['status'] = status
            rec['workHours'] = total_hours
            rec['hours'] = total_hours

            if (needs_fix or status != orig_status or total_hours != orig_hours) \
                    and rec.get('id'):
                uid = rec.get('userId')
                try:
                    svc.update_attendance_record(rec['id'], {
                        'status': status,
                        'workHours': total_hours,
                        'hours': total_hours,
                        'timeLogs': time_logs,
                    })
                    if uid:
                        completed_hours_fixes[uid] = True
                except Exception as _fix_err:
                    print(f"[attendance/all] status fix write failed for {rec.get('id')}: {_fix_err}")

        # Re-sync the running completedHours total for any student whose
        # stored records were just corrected (e.g. sessions that used to be
        # credited as late but are absent under the current schedule).
        for uid in completed_hours_fixes:
            try:
                user_records = svc.get_attendance_records(user_id=uid)
                credited = round(sum(
                    float(r.get('workHours') or 0)
                    for r in user_records
                    if str(r.get('status') or '').strip().lower() != 'absent'
                ), 2)
                svc.update_user(uid, {'completedHours': credited})
            except Exception as _hours_err:
                print(f"[attendance/all] completedHours re-sync failed for {uid}: {_hours_err}")
    except Exception as recalc_err:
        print(f"[attendance/all] Status recalc skipped: {recalc_err}")

    return jsonify(enriched_records), 200


@attendance_bp.route('/checkin', methods=['POST'])
@jwt_required()
def record_checkin():
    svc = _get_service()
    current_user_id = get_jwt_identity()

    try:
        parsed = _parse_request()
    except Exception as e:
        print(f"[ERROR] Failed to parse check-in request: {e}")
        return jsonify({'error': f'Invalid request data: {str(e)}'}), 400

    latitude          = parsed['latitude']
    longitude         = parsed['longitude']
    address           = parsed['address']
    face_verified     = parsed['faceVerified']
    liveness_verified = parsed['livenessVerified']
    location_disabled = parsed['locationDisabled']
    face_photo_file   = parsed['facePhoto']
    face_photo_url_override = parsed.get('facePhotoUrl')  # Firebase Storage URL
    face_photo_url = _resolve_face_photo_url(parsed, current_user_id, 'checkin')
    accuracy          = parsed.get('accuracy')

    print(f"[CHECK-IN] user={current_user_id} lat={latitude} lng={longitude} "
          f"face={face_verified} liveness={liveness_verified} "
          f"loc_disabled={location_disabled} has_photo={face_photo_file is not None} "
          f"storage_url={bool(face_photo_url_override)} saved_url={bool(face_photo_url)}")

    # ── Server-side face re-verification ─────────────────────────────────────
    user_profile = _get_current_user(svc, current_user_id)
    has_registered_face = bool(
        (user_profile or {}).get('facePhotoUrl') or
        (user_profile or {}).get('faceDescriptor') or
        (user_profile or {}).get('faceThumb')
    ) if user_profile else False

    if not has_registered_face:
        return jsonify({
            'error': 'No registered face found. Register your face in Profile before check-in.'
        }), 403

    if face_photo_file and user_profile:
        photo_bytes_for_verify = _read_upload_bytes(face_photo_file)
        if photo_bytes_for_verify:
            registered_photo = _registered_image_bytes(user_profile, current_user_id)
            if registered_photo:
                photo_score, gray_score = _image_match_score(
                    registered_photo, photo_bytes_for_verify, None, None
                )
                print(f"[CHECK-IN RE-VERIFY] user={current_user_id} "
                      f"photo={photo_score:.3f} gray={gray_score:.3f}")
                if photo_score < 0.30 or gray_score < 0.20:
                    face_verified = False
                    return jsonify({
                        'error': 'Face verification failed. The submitted photo does not match your registered face.'
                    }), 403

    # face_verified key must be present — absence means the client skipped face verification
    if not parsed.get('_faceVerifiedPresent', True):
        return jsonify({'error': 'face_verified field is required. Face verification must be completed before check-in.'}), 403

    if not face_verified:
        return jsonify({'error': 'Face verification required. Please retake your photo.'}), 400
    if not liveness_verified:
        return jsonify({'error': 'Liveness check required. Please blink during capture.'}), 400

    # ── Server-side GPS radius enforcement ───────────────────────────────────
    if not location_disabled:
        radius_error = _enforce_gps_radius(svc, current_user_id, latitude, longitude)
        if radius_error:
            return jsonify({'error': radius_error[0]}), radius_error[1]

    # Use Philippine Time (UTC+8) for the date field so records are stored
    # under the local calendar date, not the UTC date.
    PH_TZ_OFFSET = timedelta(hours=8)
    now_ph = datetime.now(timezone.utc) + PH_TZ_OFFSET
    today = now_ph.strftime('%Y-%m-%d')
    now_iso = datetime.now(timezone.utc).isoformat()

    # ── Load two-session schedule ─────────────────────────────────────────────
    try:
        settings = svc.get_settings()
        student = _get_current_user(svc, current_user_id)
        def _t(hhmm):
            h, m = map(int, hhmm.split(':'))
            return h * 60 + m

        morning_checkin_str  = (student.get('ojtMorningCheckinTime')    if student else None) or settings.get('ojtMorningCheckinTime',  '08:00')
        morning_checkout_str = (student.get('ojtMorningCheckoutTime')   if student else None) or settings.get('ojtMorningCheckoutTime', '12:00')
        afternoon_checkin_str  = (student.get('ojtAfternoonCheckinTime')  if student else None) or settings.get('ojtAfternoonCheckinTime',  '13:00')
        afternoon_checkout_str = (student.get('ojtAfternoonCheckoutTime') if student else None) or settings.get('ojtAfternoonCheckoutTime', '17:00')
        late_thresh_min = (student.get('ojtLateThresholdMinutes') if student else None)
        if late_thresh_min is None:
            late_thresh_min = (student.get('ojtLateThreshold') if student else None)
        if late_thresh_min is None:
            late_thresh_min = settings.get('lateThreshold', 15)
        late_thresh_min = int(late_thresh_min)

        now_total = now_ph.hour * 60 + now_ph.minute
        t_morning_ci    = _t(morning_checkin_str)
        t_morning_co    = _t(morning_checkout_str)
        t_afternoon_ci  = _t(afternoon_checkin_str)
        t_afternoon_co  = _t(afternoon_checkout_str)

        # Determine session — no time restrictions; students can check in
        # at any time including during lunch break and evening hours.
        # Priority: morning window first, then afternoon, then proximity.
        if t_morning_ci <= now_total < t_morning_co:
            session = 'morning'
            session_checkin_str = morning_checkin_str
        elif now_total >= t_afternoon_ci:
            session = 'afternoon'
            session_checkin_str = afternoon_checkin_str
        elif now_total < t_morning_ci:
            # Before morning session — still allow as morning check-in
            session = 'morning'
            session_checkin_str = morning_checkin_str
        else:
            # Lunch window (morning_co <= now < afternoon_ci) — allow as afternoon
            session = 'afternoon'
            session_checkin_str = afternoon_checkin_str

        # Determine status against the session window:
        #   absent — check-in at/after the session end time
        #   late   — after the grace cutoff but still inside the session
        #   present — on or before session start + late threshold
        session_start_total = t_morning_ci if session == 'morning' else t_afternoon_ci
        session_end_total   = t_morning_co if session == 'morning' else t_afternoon_co
        if now_total >= session_end_total:
            attendance_status = 'absent'
        elif now_total > session_start_total + late_thresh_min:
            attendance_status = 'late'
        else:
            attendance_status = 'present'

        print(f"[CHECK-IN] session={session} now={now_ph.strftime('%H:%M')} status={attendance_status}")

        # ── Official check-in time normalization ──────────────────────────────
        # If student arrives EARLY (before scheduled time), snap to scheduled time.
        # If on-time or late, record actual time.
        # Preserve actual timestamp in actualCheckIn for audit.
        actual_checkin_iso = now_iso
        scheduled_ci_total = _t(session_checkin_str)
        if now_total < scheduled_ci_total:
            # Early arrival — snap to scheduled check-in time
            scheduled_ci_dt = now_ph.replace(
                hour=scheduled_ci_total // 60,
                minute=scheduled_ci_total % 60,
                second=0, microsecond=0
            ) - PH_TZ_OFFSET  # convert back to UTC
            official_checkin_iso = scheduled_ci_dt.isoformat()
        else:
            # On-time or late — record actual
            official_checkin_iso = now_iso

        # Also store scheduled checkout time for normalization at checkout
        session_checkout_str = morning_checkout_str if session == 'morning' else afternoon_checkout_str

    except Exception as e:
        print(f"[CHECK-IN] schedule detection failed: {e}")
        session = 'morning'
        attendance_status = 'present'
        official_checkin_iso = now_iso
        actual_checkin_iso = now_iso
        session_checkout_str = '12:00'
    # ─────────────────────────────────────────────────────────────────────────

    try:
        existing = svc.get_today_attendance(current_user_id, today)
    except Exception as e:
        print(f"[ERROR] get_today_attendance failed: {e}")
        return jsonify({'error': f'Database error: {str(e)}'}), 500

    try:
        settings = svc.get_settings()
        student = _get_current_user(svc, current_user_id)
    except Exception:
        settings = {}
        student = None

    supervisor_id_val = (student.get('supervisorId') if student else None) or ''

    new_log_entry = {
        'checkIn':       official_checkin_iso,
        'actualCheckIn': actual_checkin_iso,
        'session':  session,
        'status':   attendance_status,
        'date':     today,
        'student_id': current_user_id,
        'checkInLocation': {
            'latitude':  latitude,
            'longitude': longitude,
            'address':   address,
            'accuracy':  accuracy,
        },
        'faceVerified':        face_verified,
        'livenessVerified':    liveness_verified,
        'locationDisabled':    location_disabled,
    }
    if supervisor_id_val:
        new_log_entry['supervisor_id'] = supervisor_id_val
    if face_photo_url:
        new_log_entry['checkInFacePhotoUrl'] = face_photo_url
        print(f"[CHECK-IN] Added checkInFacePhotoUrl to log entry: {face_photo_url[:80]}..." if len(face_photo_url) > 120 else f"[CHECK-IN] Added checkInFacePhotoUrl to log entry: {face_photo_url}")
    else:
        print(f"[CHECK-IN] WARNING: No face_photo_url available to save")

    def _checkin_mutation(current_record: dict):
        normalized = svc.normalize_attendance_record(
            current_record, student=student, settings=settings
        )
        time_logs = normalized.get('timeLogs') or []

        same_session_logs = [
            entry for entry in time_logs
            if _log_session(entry) == session and entry.get('checkIn')
        ]
        if same_session_logs:
            if any(entry.get('checkOut') for entry in same_session_logs):
                return {'_error': 'You have already completed this session.'}
            return {
                '_error': 'Please check out first. You already have an active attendance session.'
            }

        open_index = _latest_open_log_index(time_logs)
        if open_index is not None:
            open_session = _log_session(time_logs[open_index]) or 'another'
            return {
                '_error': (
                    'Please check out first. You already have an active '
                    f'{open_session} attendance session.'
                )
            }

        time_logs.append(dict(new_log_entry))
        update_data = {
            'timeLogs':  time_logs,
            'checkIn':   _first_checkin_time(normalized, time_logs) or now_iso,
            'updatedAt': now_iso,
            'status':    attendance_status,
        }
        if session == 'morning':
            update_data['morningSession'] = 'checked_in'
        elif session == 'afternoon':
            update_data['afternoonSession'] = 'checked_in'

        has_checkin_photo = bool(current_record.get('checkInFacePhotoUrl')) or any(
            entry.get('checkInFacePhotoUrl') or entry.get('checkInPhotoUrl')
            for entry in time_logs[:-1]
        )
        if face_photo_url and not has_checkin_photo:
            update_data['checkInFacePhotoUrl'] = face_photo_url

        return update_data

    record_to_update = existing
    while True:
        if record_to_update:
            try:
                result = svc.mutate_attendance_record(
                    record_to_update['id'], _checkin_mutation
                )
            except Exception as e:
                print(f"[ERROR] mutate_attendance_record failed: {e}")
                return jsonify({'error': f'Failed to update record: {str(e)}'}), 500

            if result.get('success'):
                log_count = len((result.get('record') or {}).get('timeLogs') or [])
                print(
                    f"[CHECK-IN] Re-check-in success for user={current_user_id} "
                    f"session={session} (log #{log_count})"
                )
                # Fire-and-forget FCM notification — must not break attendance
                try:
                    import threading as _threading
                    from services.notification_service import notify_check_in_out as _notify_ci
                    _student_prof = _get_current_user(svc, current_user_id)
                    _hte = (_student_prof or {}).get('company') or (_student_prof or {}).get('companyName') or 'your HTE'
                    _sname = (_student_prof or {}).get('name') or current_user_id
                    _tstr = now_ph.strftime('%I:%M %p')
                    _threading.Thread(
                        target=_notify_ci,
                        args=(current_user_id, _sname, _hte, 'In', _tstr),
                        daemon=True,
                    ).start()
                except Exception as _fcm_err:
                    print(f'[CHECK-IN] FCM notify error (non-fatal): {_fcm_err}')
                return jsonify({
                    'success': True,
                    'record': result['record'],
                    'session': session,
                    'status': attendance_status,
                }), 201
            return jsonify({'error': result.get('error', 'Check-in failed')}), 400

        record = {
            'userId':    current_user_id,
            'date':      today,
            # Top-level fields kept for backward-compat
            'checkIn':   now_iso,
            'checkInLocation': {
                'latitude':  latitude,
                'longitude': longitude,
                'address':   address,
                'accuracy':  accuracy,
            },
            'faceVerified':        face_verified,
            'livenessVerified':    liveness_verified,
            'locationDisabled':    location_disabled,
            'status':    attendance_status,
            'session':   session,
            'createdAt': now_iso,
            # New: array of individual time-log pairs
            'timeLogs': [new_log_entry],
        }
        if session == 'morning':
            record['morningSession'] = 'checked_in'
        elif session == 'afternoon':
            record['afternoonSession'] = 'checked_in'
        if face_photo_url:
            record['checkInFacePhotoUrl'] = face_photo_url

        try:
            result = svc.create_attendance_record_once(record)
        except Exception as e:
            print(f"[ERROR] create_attendance_record_once failed: {e}")
            return jsonify({'error': f'Failed to save record: {str(e)}'}), 500

        if result.get('success'):
            print(f"[CHECK-IN] Success for user={current_user_id} session={session}")
            # Fire-and-forget FCM notification — must not break attendance
            try:
                import threading as _threading
                from services.notification_service import notify_check_in_out as _notify_ci
                _student_prof = _get_current_user(svc, current_user_id)
                _hte = (_student_prof or {}).get('company') or (_student_prof or {}).get('companyName') or 'your HTE'
                _sname = (_student_prof or {}).get('name') or current_user_id
                _tstr = now_ph.strftime('%I:%M %p')
                _threading.Thread(
                    target=_notify_ci,
                    args=(current_user_id, _sname, _hte, 'In', _tstr),
                    daemon=True,
                ).start()
            except Exception as _fcm_err:
                print(f'[CHECK-IN] FCM notify error (non-fatal): {_fcm_err}')
            return jsonify({
                'success': True,
                'record': result['record'],
                'session': session,
                'status': attendance_status,
            }), 201

        if result.get('conflict') and result.get('record'):
            record_to_update = result['record']
            continue

        print(f"[ERROR] Check-in failed: {result.get('error')}")
        return jsonify({'error': result.get('error', 'Check-in failed')}), 400


@attendance_bp.route('/checkout', methods=['POST'])
@jwt_required()
def record_checkout():
    svc = _get_service()
    current_user_id = get_jwt_identity()

    try:
        parsed = _parse_request()
    except Exception as e:
        return jsonify({'error': f'Invalid request data: {str(e)}'}), 400

    latitude          = parsed['latitude']
    longitude         = parsed['longitude']
    address           = parsed['address']
    face_verified     = parsed['faceVerified']
    location_disabled = parsed['locationDisabled']
    face_photo_file   = parsed['facePhoto']
    face_photo_url = _resolve_face_photo_url(parsed, current_user_id, 'checkout')
    accuracy          = parsed.get('accuracy')

    # ── Server-side face re-verification ─────────────────────────────────────
    user_profile = _get_current_user(svc, current_user_id)
    has_registered_face = bool(
        (user_profile or {}).get('facePhotoUrl') or
        (user_profile or {}).get('faceDescriptor') or
        (user_profile or {}).get('faceThumb')
    ) if user_profile else False

    if not has_registered_face:
        return jsonify({
            'error': 'No registered face found. Register your face in Profile before check-in.'
        }), 403

    if face_photo_file and user_profile:
        photo_bytes_for_verify = _read_upload_bytes(face_photo_file)
        if photo_bytes_for_verify:
            registered_photo = _registered_image_bytes(user_profile, current_user_id)
            if registered_photo:
                photo_score, gray_score = _image_match_score(
                    registered_photo, photo_bytes_for_verify, None, None
                )
                print(f"[CHECK-OUT RE-VERIFY] user={current_user_id} "
                      f"photo={photo_score:.3f} gray={gray_score:.3f}")
                if photo_score < 0.30 or gray_score < 0.20:
                    face_verified = False
                    return jsonify({
                        'error': 'Face verification failed. The submitted photo does not match your registered face.'
                    }), 403

    # face_verified key must be present
    if not parsed.get('_faceVerifiedPresent', True):
        return jsonify({'error': 'face_verified field is required. Face verification must be completed before check-out.'}), 403

    if not face_verified:
        return jsonify({'error': 'Face verification required. Please retake your photo.'}), 400

    # ── Server-side GPS radius enforcement ───────────────────────────────────
    if not location_disabled:
        radius_error = _enforce_gps_radius(svc, current_user_id, latitude, longitude)
        if radius_error:
            return jsonify({'error': radius_error[0]}), radius_error[1]

    today = (datetime.now(timezone.utc) + timedelta(hours=8)).strftime('%Y-%m-%d')

    # (No lunch-break or evening time restrictions — students can check out at any time.)
    try:
        existing = svc.get_today_attendance(current_user_id, today)
    except Exception as e:
        return jsonify({'error': f'Database error: {str(e)}'}), 500

    if not existing:
        return jsonify({'error': 'You must check in before checking out.'}), 400

    try:
        settings = svc.get_settings()
        student = _get_current_user(svc, current_user_id)
    except Exception:
        settings = {}
        student = None

    PH_TZ_OFFSET = timedelta(hours=8)
    check_out_time = datetime.now(timezone.utc)
    check_out_iso  = check_out_time.isoformat()
    checkout_session = None
    session_hours = 0.0
    total_hours = 0.0

    def _checkout_mutation(current_record: dict):
        nonlocal checkout_session, session_hours, total_hours

        normalized = svc.normalize_attendance_record(
            current_record, student=student, settings=settings
        )
        time_logs = normalized.get('timeLogs') or []
        has_any_checkin = bool(normalized.get('checkIn')) or any(
            entry.get('checkIn') for entry in time_logs
        )
        if not has_any_checkin:
            return {'_error': 'You must check in before checking out.'}

        open_idx = _latest_open_log_index(time_logs)
        if open_idx is None:
            return {'_error': 'You have already completed this session.'}

        entry = time_logs[open_idx]
        checkout_session = _log_session(entry) or 'morning'

        # ── Official check-out time normalization ─────────────────────────────
        # Official checkout is always the scheduled checkout time.
        # Actual time is preserved in actualCheckOut for audit.
        actual_checkout_iso = check_out_iso
        try:
            _def_t = lambda hhmm: int(hhmm.split(':')[0]) * 60 + int(hhmm.split(':')[1])
            if checkout_session == 'morning':
                sched_co_str = (student.get('ojtMorningCheckoutTime') if student else None) or settings.get('ojtMorningCheckoutTime', '12:00')
            else:
                sched_co_str = (student.get('ojtAfternoonCheckoutTime') if student else None) or settings.get('ojtAfternoonCheckoutTime', '17:00')
            sched_co_min = _def_t(sched_co_str)
            co_ph = check_out_time + PH_TZ_OFFSET
            sched_co_dt = co_ph.replace(
                hour=sched_co_min // 60,
                minute=sched_co_min % 60,
                second=0, microsecond=0
            ) - PH_TZ_OFFSET
            official_checkout_iso = sched_co_dt.isoformat()
        except Exception as _e:
            print(f"[CHECK-OUT] normalization failed: {_e}, using actual time")
            official_checkout_iso = check_out_iso

        entry['checkOut']       = official_checkout_iso
        entry['actualCheckOut'] = actual_checkout_iso
        entry['checkOutLocation'] = {
            'latitude':  latitude,
            'longitude': longitude,
            'address':   address,
            'accuracy':  accuracy,
        }
        if face_photo_url:
            entry['checkOutFacePhotoUrl'] = face_photo_url
            print(f"[CHECK-OUT] Added checkOutFacePhotoUrl to log entry: {face_photo_url[:80]}..." if len(face_photo_url) > 120 else f"[CHECK-OUT] Added checkOutFacePhotoUrl to log entry: {face_photo_url}")
        else:
            print(f"[CHECK-OUT] WARNING: No face_photo_url available to save")
        entry['checkOutFaceVerified'] = face_verified
        entry['locationDisabled']     = location_disabled

        # ── Status/hours under the current schedule ───────────────────────────
        # An invalid (post-session-end) check-in keeps its absent status and
        # credits 0 hours; valid sessions are clamped to the session window.
        schedule = svc.get_student_session_schedule(student, settings)
        ci_minutes = svc.checkin_minutes_of_day(entry.get('checkIn'))
        if ci_minutes is not None and not entry.get('autoAbsent'):
            entry['status'] = svc.attendance_status_for_checkin(
                checkout_session, ci_minutes, schedule
            )
        session_hours = svc.credited_session_hours(
            checkout_session, entry.get('checkIn'), official_checkout_iso, schedule
        )
        entry['workHours'] = session_hours
        entry['hours'] = session_hours  # alias per spec
        time_logs[open_idx] = entry

        # Total hours come only from completed sessions; an open check-in is
        # intentionally excluded until it has a check-out timestamp.
        total_hours = _completed_hours(time_logs)

        overall_status = svc.aggregate_attendance_status(
            time_logs, fallback=str(normalized.get('status') or 'present')
        )

        update_data = {
            'timeLogs':             time_logs,
            # Top-level checkOut = official (normalized) checkout time
            'checkOut':             official_checkout_iso,
            'actualCheckOut':       actual_checkout_iso,
            'checkOutLocation': {
                'latitude':  latitude,
                'longitude': longitude,
                'address':   address,
                'accuracy':  accuracy,
            },
            'checkOutFaceVerified': face_verified,
            'locationDisabled':     location_disabled,
            'workHours':            total_hours,
            'status':               overall_status,
            'updatedAt':            check_out_iso,
        }
        if checkout_session == 'morning':
            update_data['morningSession'] = 'completed'
        elif checkout_session == 'afternoon':
            update_data['afternoonSession'] = 'completed'
        if face_photo_url:
            update_data['checkOutFacePhotoUrl'] = face_photo_url

        return update_data

    print(
        f"[CHECK-OUT] user={current_user_id} record={existing.get('id')} "
        f"attempting mutate"
    )
    try:
        result = svc.mutate_attendance_record(existing['id'], _checkout_mutation)
    except Exception as e:
        print(f"[CHECK-OUT] mutate raised: {type(e).__name__}: {e}")
        return jsonify({'error': f'Failed to update record: {str(e)}'}), 500

    if result.get('success'):
        # Atomically increment the student's running completedHours so that
        # /api/ojt/hours/summary stays O(students) instead of O(students×records)
        # (Fix 5). Fire-and-forget; don't fail the response if this fails.
        try:
            if session_hours and session_hours > 0:
                svc.increment_completed_hours(current_user_id, session_hours)
        except Exception as _inc_err:
            print(f"[CHECK-OUT] increment_completed_hours failed (non-fatal): {_inc_err}")
        # Fire-and-forget FCM notification — must not break attendance
        try:
            import threading as _co_threading
            from services.notification_service import notify_check_in_out as _notify_co
            _co_student = _get_current_user(svc, current_user_id)
            _co_hte = (_co_student or {}).get('company') or (_co_student or {}).get('companyName') or 'your HTE'
            _co_name = (_co_student or {}).get('name') or current_user_id
            _co_time = (datetime.now(timezone.utc) + timedelta(hours=8)).strftime('%I:%M %p')
            _co_threading.Thread(
                target=_notify_co,
                args=(current_user_id, _co_name, _co_hte, 'Out', _co_time),
                daemon=True,
            ).start()
        except Exception as _co_fcm_err:
            print(f'[CHECK-OUT] FCM notify error (non-fatal): {_co_fcm_err}')
        return jsonify({
            'success': True,
            'record': result['record'],
            'session': checkout_session,
            'sessionHours': session_hours,
            'totalHours': total_hours,
        }), 200

    return jsonify({'error': result.get('error', 'Check-out failed')}), 400


@attendance_bp.route('/auto-checkout', methods=['POST'])
@jwt_required()
def auto_checkout():
    """Automatic checkout triggered by the client when OJT End Time is reached.
    Face verification is not required — the session is ended by the timer, not the student.
    """
    svc = _get_service()
    current_user_id = get_jwt_identity()
    today = (datetime.now(timezone.utc) + timedelta(hours=8)).strftime('%Y-%m-%d')

    try:
        existing = svc.get_today_attendance(current_user_id, today)
    except Exception as e:
        return jsonify({'error': f'Database error: {str(e)}'}), 500

    if not existing:
        return jsonify({'success': True, 'message': 'No active session'}), 200

    try:
        settings = svc.get_settings()
        student = _get_current_user(svc, current_user_id)
    except Exception:
        settings = {}
        student = None

    check_out_time = datetime.now(timezone.utc)
    check_out_iso = check_out_time.isoformat()

    def _auto_checkout_mutation(current_record: dict):
        normalized = svc.normalize_attendance_record(
            current_record, student=student, settings=settings
        )
        time_logs = normalized.get('timeLogs') or []
        open_idx = _latest_open_log_index(time_logs)
        if open_idx is None:
            return {'_error': 'No active session'}

        entry = time_logs[open_idx]
        session = _log_session(entry) or 'morning'

        # Recompute status/hours against the current schedule — a check-in
        # at/after the session end is absent and credits 0 hours.
        schedule = svc.get_student_session_schedule(student, settings)
        ci_minutes = svc.checkin_minutes_of_day(entry.get('checkIn'))
        if ci_minutes is not None and not entry.get('autoAbsent'):
            entry['status'] = svc.attendance_status_for_checkin(
                session, ci_minutes, schedule
            )
        entry['checkOut'] = check_out_iso
        entry['autoCheckout'] = True
        entry['workHours'] = svc.credited_session_hours(
            session, entry.get('checkIn'), check_out_iso, schedule
        )
        entry['hours'] = entry['workHours']
        time_logs[open_idx] = entry

        total_hours = _completed_hours(time_logs)
        overall_status = svc.aggregate_attendance_status(
            time_logs, fallback=str(normalized.get('status') or 'present')
        )

        update_data = {
            'timeLogs':   time_logs,
            'checkOut':   check_out_iso,
            'workHours':  total_hours,
            'status':     overall_status,
            'autoCheckout': True,
            'updatedAt':  check_out_iso,
        }
        if session == 'morning':
            update_data['morningSession'] = 'completed'
        elif session == 'afternoon':
            update_data['afternoonSession'] = 'completed'
        return update_data

    try:
        result = svc.mutate_attendance_record(existing['id'], _auto_checkout_mutation)
    except Exception as e:
        return jsonify({'error': f'Failed to update record: {str(e)}'}), 500

    if result.get('success'):
        return jsonify({'success': True, 'record': result['record']}), 200
    if result.get('error') == 'No active session':
        return jsonify({'success': True, 'message': 'No active session'}), 200
    return jsonify({'error': result.get('error', 'Auto-checkout failed')}), 400



@attendance_bp.route('/reset-today', methods=['POST'])
@jwt_required()
def reset_today_attendance():
    """Clear today's attendance so the student can check in again (e.g. mistaken early checkout)."""
    svc = _get_service()
    current_user_id = get_jwt_identity()
    today = (datetime.now(timezone.utc) + timedelta(hours=8)).strftime('%Y-%m-%d')

    try:
        existing = svc.get_today_attendance(current_user_id, today)
    except Exception as e:
        return jsonify({'error': f'Database error: {str(e)}'}), 500

    if not existing:
        return jsonify({'success': True, 'message': 'No attendance record for today'}), 200

    record_id = existing.get('id')
    if not record_id:
        return jsonify({'error': 'Invalid attendance record'}), 400

    result = svc.delete_attendance_record(record_id)
    if result.get('success'):
        return jsonify({'success': True, 'message': 'Today\'s attendance cleared'}), 200

    return jsonify({'error': result.get('error', 'Failed to reset attendance')}), 400


@attendance_bp.route('/upload-checkin-photo', methods=['POST'])
@jwt_required()
def upload_checkin_photo():
    """Upload a face photo for an existing attendance record (e.g. after offline check-in)."""
    current_user_id = get_jwt_identity()
    svc = _get_service()

    event = request.form.get('event', 'checkin')  # 'checkin' or 'checkout'
    record_id = request.form.get('recordId', '').strip()

    if 'facePhoto' not in request.files:
        return jsonify({'error': 'No photo file'}), 400

    file = request.files['facePhoto']
    if not file or not file.filename:
        return jsonify({'error': 'No photo file'}), 400

    photo_url = _save_face_photo(file, current_user_id, event)
    if not photo_url:
        return jsonify({'error': 'Failed to save photo'}), 500

    # If a record ID was provided, patch it
    if record_id:
        field = 'checkInFacePhotoUrl' if event == 'checkin' else 'checkOutFacePhotoUrl'
        try:
            svc.update_attendance_record(record_id, {field: photo_url})
        except Exception:
            pass  # best-effort; URL is still returned

    return jsonify({'success': True, 'photoUrl': photo_url}), 201


@attendance_bp.route('/today', methods=['GET'])
@jwt_required()
def get_today_attendance():
    """Get today's attendance record for the current user."""
    svc = _get_service()
    current_user_id = get_jwt_identity()
    # Use Philippine Time (UTC+8) so the date matches the stored record date.
    today = (datetime.now(timezone.utc) + timedelta(hours=8)).strftime('%Y-%m-%d')
    record = svc.get_today_attendance(current_user_id, today)
    return jsonify(record), 200


@attendance_bp.route('/summary', methods=['GET'])
@jwt_required()
def get_attendance_summary():
    svc = _get_service()
    current_user_id = get_jwt_identity()
    end_date   = datetime.now(timezone.utc)
    start_date = end_date - timedelta(days=30)
    records = svc.get_attendance_records(
        user_id=current_user_id,
        start_date=start_date.strftime('%Y-%m-%d'),
        end_date=end_date.strftime('%Y-%m-%d'),
    )
    print(f"[ATTENDANCE SUMMARY] User: {current_user_id}, Records found: {len(records)}")
    total_days   = len(records)
    present_days = sum(1 for r in records if r.get('status') in ('present', 'late'))
    late_days    = sum(1 for r in records if r.get('status') == 'late')
    absent_days  = total_days - present_days
    total_hours  = sum(
        float(r.get('workHours') or 0)
        for r in records
        if str(r.get('status') or '').strip().lower() != 'absent'
    )
    result = {
        'totalDays':      total_days,
        'presentDays':    present_days,
        'lateDays':       late_days,
        'absentDays':     absent_days,
        'totalHours':     round(total_hours, 2),
        'averageHours':   round(total_hours / present_days, 2) if present_days else 0,
        'attendanceRate': round(present_days / total_days * 100, 2) if total_days else 0,
    }
    print(f"[ATTENDANCE SUMMARY] Result: {result}")
    return jsonify(result), 200


@attendance_bp.route('/<record_id>', methods=['GET'])
@jwt_required()
def get_attendance_record(record_id):
    svc = _get_service()
    current_user_id = get_jwt_identity()
    record = svc.get_attendance_record(record_id)
    if not record:
        return jsonify({'error': 'Record not found'}), 404
    if record.get('userId') != current_user_id:
        return jsonify({'error': 'Unauthorized'}), 403
    return jsonify(record), 200


# ─────────────────────────────────────────────────────────────────────────────
# DELETE ATTENDANCE RECORD  DELETE /api/attendance/<record_id>
# Allows coordinators, chairmen, advisers, and supervisors to delete
# an attendance record from the DTR.
# ─────────────────────────────────────────────────────────────────────────────
@attendance_bp.route('/<record_id>', methods=['DELETE'])
@jwt_required()
def delete_attendance_record_by_id(record_id):
    """
    DELETE /api/attendance/<record_id>
    Deletes a specific attendance record.
    Allowed roles: coordinator, chairman, adviser, supervisor.
    """
    svc = _get_service()
    current_user_id = get_jwt_identity()

    caller = svc.get_user(current_user_id)
    if not caller:
        return jsonify({'error': 'Caller not found'}), 403

    role = (caller.get('role') or '').lower().strip()
    role_aliases = {'admin': 'coordinator', 'employee': 'adviser'}
    role = role_aliases.get(role, role)

    allowed_roles = {'coordinator', 'chairman', 'adviser', 'supervisor'}
    if role not in allowed_roles:
        return jsonify({'error': 'Only coordinators, chairmen, advisers, or supervisors can delete attendance records'}), 403

    record = svc.get_attendance_record(record_id)
    if not record:
        return jsonify({'error': 'Record not found'}), 404

    # Supervisors can only delete records for students assigned to their company
    if role == 'supervisor':
        caller_company = (caller.get('company') or caller.get('companyName') or '').strip().lower()
        if caller_company:
            student = svc.get_user(record.get('userId', ''))
            student_company = (student.get('company') or student.get('companyName') or '').strip().lower() if student else ''
            if student_company and student_company != caller_company:
                return jsonify({'error': 'You can only delete records for your own interns'}), 403

    result = svc.delete_attendance_record(record_id)
    if result.get('success'):
        print(f"[delete-attendance] Record {record_id} deleted by {caller.get('name')} ({role})")
        return jsonify({'success': True}), 200
    return jsonify({'error': result.get('error', 'Delete failed')}), 400
