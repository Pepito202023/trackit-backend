"""
TrackIt System - Flask Backend
Employee Attendance Management System
"""

from flask import Flask, jsonify, request, send_from_directory
from flask_cors import CORS
from flask_jwt_extended import JWTManager, create_access_token, jwt_required, get_jwt_identity
from datetime import datetime, timedelta
import os

# Load backend/.env so TRACKIT_EMAIL_FROM etc. are available even if cwd is not backend/
try:
    from dotenv import load_dotenv
    _env_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), '.env')
    load_dotenv(_env_path, override=True)
except ImportError:
    pass  # python-dotenv not installed — env vars must be set manually

# Import routes
from routes.auth_routes import auth_bp, set_firebase_service as set_auth_firebase
from routes.attendance_routes import attendance_bp, set_firebase_service as set_attendance_firebase
from routes.report_routes import report_bp, set_firebase_service as set_report_firebase
from routes.document_routes import document_bp, set_firebase_service as set_document_firebase
from routes.message_routes import message_bp, set_firebase_service as set_message_firebase
from routes.ojt_routes import ojt_bp, set_firebase_service as set_ojt_firebase
from routes.face_routes import face_bp, set_firebase_service as set_face_firebase
from routes.user_routes import user_bp, set_firebase_service as set_user_firebase
from routes.task_routes import task_bp, set_firebase_service as set_task_firebase
from routes.company_routes import company_bp, set_firebase_service as set_company_firebase
from routes.evaluation_routes import evaluation_bp, set_firebase_service as set_evaluation_firebase
from routes.rules_routes import rules_bp, set_firebase_service as set_rules_firebase
from routes.application_plan_routes import application_plan_bp, set_firebase_service as set_application_plan_firebase
from routes.reset_routes import reset_bp, set_firebase_service as set_reset_firebase
from services.firebase_service import FirebaseService
from services.absent_detector import AbsentDetectorService

# Initialize Flask app
app = Flask(__name__)

# Configuration
# Use longer, more secure secrets for production (32+ bytes for SHA256)
app.config['SECRET_KEY'] = os.environ.get('SECRET_KEY', 'trackit-secret-key-2024-secure-production-key-32bytes')
app.config['JWT_SECRET_KEY'] = os.environ.get('JWT_SECRET_KEY', 'trackit-jwt-secret-2024-secure-production-key-32bytes')
app.config['JWT_ACCESS_TOKEN_EXPIRES'] = timedelta(hours=24)
app.config['MAX_CONTENT_LENGTH'] = 16 * 1024 * 1024

# Enable CORS
CORS(app, resources={
    r"/api/*": {"origins": "*", "methods": ["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"], "allow_headers": ["Content-Type", "Authorization"]},
    r"/uploads/*": {"origins": "*"},
})

# Initialize JWT
jwt = JWTManager(app)

# Initialize Firebase
firebase_service = FirebaseService()

# Inject shared instance into blueprints that need it
set_auth_firebase(firebase_service)
set_attendance_firebase(firebase_service)
set_user_firebase(firebase_service)
set_report_firebase(firebase_service)
set_message_firebase(firebase_service)
set_ojt_firebase(firebase_service)
set_face_firebase(firebase_service)
set_task_firebase(firebase_service)
set_document_firebase(firebase_service)
set_company_firebase(firebase_service)
set_evaluation_firebase(firebase_service)
set_rules_firebase(firebase_service)
set_application_plan_firebase(firebase_service)
set_reset_firebase(firebase_service)

# Register Blueprints
app.register_blueprint(auth_bp, url_prefix='/api/auth')
app.register_blueprint(attendance_bp, url_prefix='/api/attendance')
app.register_blueprint(report_bp, url_prefix='/api/reports')
app.register_blueprint(document_bp, url_prefix='/api/documents')
app.register_blueprint(message_bp, url_prefix='/api/messages')
app.register_blueprint(ojt_bp, url_prefix='/api/ojt')
app.register_blueprint(face_bp, url_prefix='/api/face')
app.register_blueprint(user_bp, url_prefix='/api/users')
app.register_blueprint(task_bp, url_prefix='/api/tasks')
app.register_blueprint(company_bp, url_prefix='/api/companies')
app.register_blueprint(evaluation_bp, url_prefix='/api/evaluations')
app.register_blueprint(rules_bp, url_prefix='/api/rules')
app.register_blueprint(application_plan_bp, url_prefix='/api/application-plans')
app.register_blueprint(reset_bp, url_prefix='/api/reset')

# ── Absent detector service ───────────────────────────────────────────────────
try:
    absent_detector = AbsentDetectorService(firebase_service)
    absent_detector.start()
except Exception as _absent_exc:
    import logging as _logging
    _logging.warning(f'[app] AbsentDetectorService could not start: {_absent_exc}')

# ── Update current user's name  PUT /api/profile/name ────────────────────────
# Registered here (not inside user_bp) to avoid the /<user_id> route conflict.
@app.route('/api/profile/name', methods=['PUT'])
@jwt_required()
def update_profile_name():
    """Any authenticated user can update their own display name."""
    current_user_id = get_jwt_identity()
    data = request.get_json() or {}

    first_name = data.get('first_name')
    last_name  = data.get('last_name')
    name_field = data.get('name')

    if first_name is not None or last_name is not None:
        full_name = (str(first_name or '').strip() + ' ' + str(last_name or '').strip()).strip()
    elif name_field is not None:
        full_name = str(name_field).strip()
    else:
        return jsonify({'error': 'first_name, last_name, or name is required'}), 400

    if not full_name:
        return jsonify({'error': 'Name must not be empty'}), 400

    try:
        user = firebase_service.get_user(current_user_id)
        if not user:
            return jsonify({'error': 'User not found'}), 404
        result = firebase_service.update_user(current_user_id, {'name': full_name})
    except Exception as e:
        return jsonify({'error': 'Database error', 'details': str(e)}), 500

    if not result.get('success'):
        return jsonify({'error': result.get('error', 'Failed to update name')}), 400

    updated = result.get('user') or {}
    updated.pop('password', None)
    return jsonify(updated), 200

# Dashboard Route
@app.route('/api/dashboard/stats', methods=['GET'])
@jwt_required()
def get_dashboard_stats():
    """Get dashboard statistics"""
    current_user_id = get_jwt_identity()
    
    # Get stats from Firebase
    stats = firebase_service.get_dashboard_stats()
    
    return jsonify(stats)

# Employees Route
@app.route('/api/employees', methods=['GET'])
@jwt_required()
def get_employees():
    """Get all employees"""
    employees = firebase_service.get_all_employees()
    return jsonify(employees)

@app.route('/api/employees', methods=['POST'])
@jwt_required()
def add_employee():
    """Add new employee"""
    data = request.get_json()
    
    result = firebase_service.add_employee(data)
    
    if result['success']:
        return jsonify(result), 201
    else:
        return jsonify(result), 400

# Reports Route
@app.route('/api/reports/<report_type>', methods=['POST'])
@jwt_required()
def generate_report(report_type):
    """Generate attendance report"""
    data = request.get_json()
    start_date = data.get('startDate')
    end_date = data.get('endDate')
    
    report = firebase_service.generate_report(report_type, start_date, end_date)
    
    return jsonify(report)

# Public config (no login) — phones on mobile data read tunnel URL from Firestore;
# this endpoint is for local tools; tunnel URL is also in settings/general.
@app.route('/api/config/public', methods=['GET'])
def public_config():
    """Return public API base URL for clients on any network."""
    public_url = os.environ.get('PUBLIC_API_BASE_URL', '').strip()
    tunnel_file = os.path.join(os.path.dirname(__file__), 'tunnel_url.txt')
    if not public_url and os.path.isfile(tunnel_file):
        with open(tunnel_file, encoding='utf-8') as f:
            public_url = f.read().strip()
    if not public_url:
        try:
            # get_settings() uses a 5-minute in-memory cache; on cache-miss it
            # calls Firestore.  The except fallback below ensures this endpoint
            # always returns 200 even when Firestore is temporarily unavailable.
            public_url = (firebase_service.get_settings() or {}).get(
                'publicApiBaseUrl', ''
            )
        except Exception:
            public_url = ''
    return jsonify({
        'publicApiBaseUrl': public_url or None,
        'hint': 'Run START_TRACKIT.bat on the PC to enable mobile data / any Wi-Fi',
    }), 200


# Public institution branding — no JWT required (used by login/register page)
@app.route('/api/institution/branding', methods=['GET'])
def institution_branding():
    """Return public-safe institution branding fields for the login/register page."""
    try:
        # get_settings() uses a 5-minute in-memory cache (pre-warmed at startup).
        # The except block is intentional: if Firestore is unavailable the page
        # still loads with defaults rather than returning an error.
        s = firebase_service.get_settings() or {}
    except Exception:
        s = {}
    return jsonify({
        'institutionName':         s.get('institutionName',         'USTP Oroquieta Campus'),
        'institutionDepartment':   s.get('institutionDepartment',   'College of Technology'),
        'institutionEmail':        s.get('institutionEmail',        'ojt@ustp.edu.ph'),
        'defaultRegistrationRole': s.get('defaultRegistrationRole', 'student'),
        'institutionLogoUrl':      s.get('institutionLogoUrl',      ''),
        'institutionCampus':       s.get('institutionCampus',       ''),
    }), 200


# ── Email test endpoint (coordinator only) ───────────────────────────────────
@app.route('/api/test-email', methods=['POST'])
@jwt_required()
def test_email():
    """
    POST /api/test-email  { "to": "recipient@gmail.com" }
    Sends a test email to verify SMTP is working on this deployment.
    Coordinator/chairman only.
    """
    from flask_jwt_extended import get_jwt_identity
    from services.email_service import _get_email_config, _open_smtp, _deliver, _base_html
    import smtplib

    current_user_id = get_jwt_identity()
    caller = firebase_service.get_user(current_user_id)
    if not caller:
        return jsonify({'error': 'Unauthorized'}), 403
    role = (caller.get('role') or '').lower().strip()
    role = {'admin': 'coordinator', 'employee': 'adviser'}.get(role, role)
    if role not in ('coordinator', 'chairman'):
        return jsonify({'error': 'Only coordinators can send test emails'}), 403

    data = request.get_json() or {}
    to = (data.get('to') or caller.get('email') or '').strip()
    if not to:
        return jsonify({'error': 'No recipient email address'}), 400

    ef, ep, _ = _get_email_config()
    if not ef or not ep:
        return jsonify({'error': 'TRACKIT_EMAIL_FROM and TRACKIT_EMAIL_PASSWORD not set in environment'}), 500

    body_html = _base_html('TrackIt Email Test', f"""
<p>This is a test email from your TrackIt deployment.</p>
<p><strong>SMTP is working correctly.</strong></p>
<p>Sent to: {to}</p>
<p style="color:#666;font-size:0.9rem">If you received this, email delivery is configured correctly on your server.</p>
""")
    try:
        server = _open_smtp()
        if not server:
            from services.email_service import last_email_error
            return jsonify({'success': False, 'error': last_email_error() or 'SMTP connection failed'}), 500
        ok = _deliver(server, to, 'TrackIt — Email Test', body_html)
        try: server.quit()
        except: pass
        if ok:
            return jsonify({'success': True, 'message': f'Test email sent to {to}'}), 200
        from services.email_service import last_email_error
        return jsonify({'success': False, 'error': last_email_error() or 'Send failed'}), 500
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500


# Health Check
@app.route('/api/health', methods=['GET'])
def health_check():
    """API health check"""
    from services.email_service import _get_email_config
    ef, ep, _ = _get_email_config()
    return jsonify({
        'status': 'healthy',
        'timestamp': datetime.utcnow().isoformat(),
        'service': 'TrackIt API',
        'email_configured': bool(ef and ep),
        'email_from': ef if ef else 'NOT SET',
        'build': '2026-12-16-v5'
    })


# ── Temporary debug endpoint: test email lookup ───────────────────────────────
@app.route('/api/debug/lookup/<path:email>', methods=['GET'])
def debug_lookup(email):
    """TEMP: test email lookup and direct doc read."""
    try:
        users = firebase_service.find_users_by_email(email)
        # Also try direct doc read of known coordinator doc
        direct = None
        try:
            doc = firebase_service.db.collection('users').document('Nh6IJVC4c2ZrFWubUmFX').get()
            if doc.exists:
                d = doc.to_dict()
                direct = {'id': doc.id, 'email': d.get('email'), 'role': d.get('role')}
        except Exception as de:
            direct = {'error': str(de)[:100]}
        return jsonify({
            'email': email,
            'found': len(users),
            'roles': [u.get('role') for u in users],
            'ids': [u.get('id') for u in users],
            'direct_doc': direct,
            'project': firebase_service.db.project if firebase_service.db else 'NO_DB',
        })
    except Exception as e:
        return jsonify({'error': str(e)}), 500


# ── Keep-alive: ping self every 10 minutes to prevent Render free-tier sleep ──
def _start_keepalive():
    """Ping /api/health every 3 minutes to prevent Render free-tier sleep.
    When running locally behind a Cloudflare tunnel this is a no-op
    (localhost pings are essentially free).
    """
    import threading, time, urllib.request, os as _os
    def _ping():
        # Give the server 20 s to fully start before first ping
        time.sleep(20)
        while True:
            # Priority: explicit env var → tunnel_url.txt → Render fallback
            base = _os.environ.get('RENDER_EXTERNAL_URL', '').rstrip('/')
            if not base:
                tunnel_file = _os.path.join(_os.path.dirname(__file__), 'tunnel_url.txt')
                if _os.path.isfile(tunnel_file):
                    try:
                        with open(tunnel_file, encoding='utf-8') as _f:
                            base = _f.read().strip().rstrip('/')
                    except Exception:
                        base = ''
            if not base:
                base = 'https://trackit-backend-s6t6.onrender.com'
            url = f"{base}/api/health"
            try:
                urllib.request.urlopen(url, timeout=10)
                print(f"[keep-alive] pinged {url}")
            except Exception as e:
                print(f"[keep-alive] ping failed: {e}")
            time.sleep(3 * 60)
    t = threading.Thread(target=_ping, daemon=True)
    t.start()

_start_keepalive()

# Serve uploaded files
@app.route('/uploads/<path:filename>', methods=['GET'])
def serve_upload(filename):
    """Serve uploaded files"""
    upload_dir = os.path.join(os.path.dirname(__file__), 'uploads')
    return send_from_directory(upload_dir, filename)

# Serve web admin static files
WEB_ADMIN_DIR = os.path.join(os.path.dirname(__file__), '..', 'web_admin')

@app.route('/web_admin/', defaults={'filename': 'index.html'})
@app.route('/web_admin/<path:filename>')
def serve_web_admin(filename):
    """Serve the web admin panel"""
    return send_from_directory(WEB_ADMIN_DIR, filename)

@app.route('/', defaults={'filename': 'login.html'})
@app.route('/<path:filename>')
def serve_root(filename):
    """Serve web admin from root for convenience"""
    # Don't intercept /api routes
    if filename.startswith('api/'):
        from flask import abort
        abort(404)
    try:
        return send_from_directory(WEB_ADMIN_DIR, filename)
    except Exception:
        return send_from_directory(WEB_ADMIN_DIR, 'login.html')

# Error Handlers
@app.errorhandler(404)
def not_found(error):
    return jsonify({'error': 'Not found'}), 404

@app.errorhandler(500)
def internal_error(error):
    return jsonify({'error': 'Internal server error'}), 500

# Run the app
if __name__ == '__main__':
    port = int(os.environ.get('PORT', 5000))
    print(f"[STARTING] TrackIt API Server on port {port}")
    try:
        from waitress import serve
        print("[OK] Serving with Waitress WSGI")
        serve(app, host='0.0.0.0', port=port, threads=8)
    except ImportError:
        print("[WARN] Waitress not installed; falling back to Flask development server")
        app.run(host='0.0.0.0', port=port, debug=False)
