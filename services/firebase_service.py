"""
TrackIt System - Firebase Service
Handles Firebase Firestore database operations
"""

import os
import json
import secrets
import hashlib
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional, Any
import copy

try:
    from werkzeug.security import generate_password_hash, check_password_hash
    _HAS_WERKZEUG = True
except ImportError:
    _HAS_WERKZEUG = False
    print("[WARN] werkzeug.security not available — passwords will be stored as plaintext")


def _hash_password(password: str) -> str:
    """Hash a password using werkzeug's PBKDF2 scheme (backward-compatible)."""
    if _HAS_WERKZEUG:
        return generate_password_hash(password)
    return password  # fallback: plaintext


def _is_hashed(password: str) -> bool:
    """Detect whether a stored password is a werkzeug hash (vs. legacy plaintext)."""
    if not password:
        return False
    # werkzeug hashes start with 'pbkdf2:', 'scrypt:', or 'argon2:'
    return password.startswith(('pbkdf2:', 'scrypt:', 'argon2:'))


def _verify_password(stored: str, provided: str) -> bool:
    """Verify a password against either a werkzeug hash or legacy plaintext."""
    if not stored:
        return True  # Google-only accounts have no password
    if _is_hashed(stored):
        if _HAS_WERKZEUG:
            return check_password_hash(stored, provided)
        return False  # can't verify hash without werkzeug
    return stored == provided  # legacy plaintext comparison

# Firebase Admin SDK imports
import firebase_admin
from firebase_admin import credentials, firestore, auth
from firebase_admin.exceptions import FirebaseError

# Google API core exceptions (for 429 / RESOURCE_EXHAUSTED detection)
try:
    from google.api_core import exceptions as _gac_exc
    _RESOURCE_EXHAUSTED_EXC = _gac_exc.ResourceExhausted
except ImportError:
    _RESOURCE_EXHAUSTED_EXC = None


def _firestore_call(fn, max_attempts: int = 2, base_delay: float = 0.5):
    """Call *fn()* with exponential backoff on Firestore 429 / quota errors.

    Retries up to *max_attempts* times when Firestore returns
    ResourceExhausted / 429.  Other exceptions are re-raised immediately.
    After all attempts are exhausted the last exception propagates.
    """
    import time as _time
    last_exc = None
    for attempt in range(max_attempts):
        try:
            return fn()
        except Exception as exc:
            exc_str = str(exc)
            is_quota = (
                (_RESOURCE_EXHAUSTED_EXC is not None and isinstance(exc, _RESOURCE_EXHAUSTED_EXC))
                or any(tok in exc_str for tok in ('429', 'quota', 'Quota', 'RESOURCE_EXHAUSTED'))
            )
            if not is_quota:
                raise
            last_exc = exc
            delay = min(base_delay * (2 ** attempt), 8.0)  # cap at 8s (was 30s)
            print(f"[WARN] Firestore quota error (attempt {attempt + 1}/{max_attempts}), "
                  f"retrying in {delay:.1f}s: {exc_str[:120]}")
            _time.sleep(delay)
    raise last_exc

# Default Storage bucket — override via FIREBASE_STORAGE_BUCKET env var
_DEFAULT_STORAGE_BUCKET = os.environ.get(
    'FIREBASE_STORAGE_BUCKET', 'trackit-system-3fcdd.firebasestorage.app'
)

# Philippine Time is fixed at UTC+8 (the deployment does not observe DST).
PH_TZ = timezone(timedelta(hours=8))


class FirebaseService:
    """Firebase service for database operations using Firestore"""
    
    # Class-level flag: once demo-init has been confirmed in this process we
    # never issue the meta-document read again.
    _demo_check_done: bool = False

    def __init__(self):
        """Initialize Firebase connection"""
        self.db = None
        # Settings TTL cache — 5-minute TTL reduces Firestore reads per request
        self._settings_cache = None
        self._settings_cache_ts = 0.0
        self._SETTINGS_CACHE_TTL = 300  # seconds (5 minutes)
        # User TTL cache — 60-second TTL collapses repeated get_user() calls
        # (attendance lists, message participant lookups, role checks, etc.)
        self._user_cache: dict = {}           # {user_id: (data_dict, monotonic_ts)}
        self._USER_CACHE_TTL = 60             # seconds
        self._initialize_firebase()
        # Pre-warm the settings cache so the first real request hits memory, not Firestore
        self._prewarm_settings_cache()
    
    def _initialize_firebase(self):
        """Initialize Firebase Admin SDK"""
        try:
            # Check if Firebase is already initialized
            if not firebase_admin._apps:
                app_options = {'storageBucket': _DEFAULT_STORAGE_BUCKET}
                # Option 1: Load from FIREBASE_SERVICE_ACCOUNT_JSON env var (cloud hosting)
                firebase_json_str = os.environ.get('FIREBASE_SERVICE_ACCOUNT_JSON', '')
                if firebase_json_str:
                    try:
                        service_account_info = json.loads(firebase_json_str)
                        cred = credentials.Certificate(service_account_info)
                        firebase_admin.initialize_app(cred, app_options)
                        print("[OK] Firebase initialized from FIREBASE_SERVICE_ACCOUNT_JSON env var")
                    except Exception as e:
                        print(f"[ERROR] Failed to parse FIREBASE_SERVICE_ACCOUNT_JSON: {e}")
                        raise
                else:
                    # Option 2: Load from a local file path
                    cred_path = self._find_service_account_key()
                    if cred_path:
                        cred = credentials.Certificate(cred_path)
                        firebase_admin.initialize_app(cred, app_options)
                        print(f"[OK] Firebase initialized with service account: {cred_path}")
                    else:
                        # Option 3: Default credentials (GCP environments)
                        firebase_admin.initialize_app(options=app_options)
                        print("[OK] Firebase initialized with default credentials")
            
            # Get Firestore client
            self.db = firestore.client()
            print("[OK] Firestore client connected")
            
            # Initialize demo data if collections are empty
            self._init_demo_data_if_needed()
            
        except Exception as e:
            print(f"[ERROR] Firebase initialization error: {e}")
            print("[WARNING] Falling back to in-memory storage")
            self.db = None
            self._init_in_memory_storage()
    
    def _prewarm_settings_cache(self):
        """Silently fetch settings at startup so the cache is warm before requests arrive."""
        try:
            self.get_settings()
            print("[OK] Settings cache pre-warmed")
        except Exception as e:
            print(f"[WARN] Settings pre-warm failed: {e}")

    def _find_service_account_key(self) -> Optional[str]:
        """Find Firebase service account key file"""
        possible_paths = [
            os.environ.get('FIREBASE_CONFIG_PATH', ''),
            os.path.join(os.path.dirname(__file__), '..', 'serviceAccountKey.json'),
            os.path.join(os.path.dirname(__file__), 'serviceAccountKey.json'),
            'serviceAccountKey.json',
        ]
        
        for path in possible_paths:
            if path and os.path.exists(path):
                return path
        
        return None
    
    def _init_in_memory_storage(self):
        """Initialize in-memory storage as fallback, loading from JSON file if exists"""
        self.attendance_db = {}
        self.employees_db = {}
        self.reports_db = {}
        self.documents_db = {}
        self.tasks_db = {}
        self.conversations_db = {}
        self.messages_db = {}
        self.settings_db = {
            'requiredOjtHours': 600,
            'ojtStartTime': '08:00',
            'ojtEndTime': '17:00',
            'lateThreshold': 15,
            'gpsRadius': 100,
            'requireFaceVerification': True,
            'requireGpsVerification': True
        }
        self.companies_db = {}
        # Supervisor-specific OJT schedules (local-mode fallback store), keyed by supervisorId
        self.supervisor_schedules_db = {}
        # Load persisted users from file
        self.users_db = self._load_users_from_file()
        if not self.users_db:
            self._init_demo_data()

    def _get_users_file_path(self):
        return os.path.join(os.path.dirname(__file__), '..', 'data', 'users.json')

    def _load_users_from_file(self):
        try:
            path = self._get_users_file_path()
            if os.path.exists(path):
                with open(path, 'r') as f:
                    data = json.load(f)
                    print(f"[OK] Loaded {len(data)} users from file")
                    return data
        except Exception as e:
            print(f"[WARNING] Could not load users file: {e}")
        return {}

    def _save_users_to_file(self):
        try:
            path = self._get_users_file_path()
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, 'w') as f:
                json.dump(self.users_db, f, indent=2)
        except Exception as e:
            print(f"[WARNING] Could not save users file: {e}")
    
    def _init_demo_data_if_needed(self):
        """Initialize demo data if Firestore collections are empty.

        Uses a two-level guard to avoid redundant Firestore reads:
        1. Class-level ``_demo_check_done`` flag — skips the check entirely once
           confirmed per process lifetime.
        2. ``settings/app_meta.demoInitialized`` Firestore flag — prevents
           re-initialisation on a fresh process restart against an already-seeded
           project.
        """
        if FirebaseService._demo_check_done:
            return
        try:
            # Level 1: check the meta flag before touching the users collection
            meta_ref = self.db.collection('settings').document('app_meta')
            meta_doc = _firestore_call(lambda: meta_ref.get())
            if meta_doc.exists and meta_doc.to_dict().get('demoInitialized'):
                print("[INFO] Demo data already initialised (app_meta flag set) — skipping")
                FirebaseService._demo_check_done = True
                return

            # Level 2: check if users collection has any document
            users_ref = _firestore_call(lambda: list(self.db.collection('users').limit(1).get()))
            if not users_ref:
                print("[INFO] Initializing demo data in Firestore...")
                self._init_firestore_demo_data()
                # Write the one-shot flag so future restarts skip this entirely
                try:
                    meta_ref.set({
                        'demoInitialized': True,
                        'demoInitAt': datetime.now(timezone.utc).isoformat(),
                    }, merge=True)
                except Exception as flag_err:
                    print(f"[WARN] Could not write demoInitialized flag: {flag_err}")
            FirebaseService._demo_check_done = True
        except Exception as e:
            print(f"[WARNING] Could not check/init demo data: {e}")
    
    def _init_firestore_demo_data(self):
        """Initialize demo data in Firestore"""
        # Demo users
        demo_users = [
            {
                'id': 'user1',
                'idNumber': 'ADMIN001',
                'email': 'admin@trackit.com',
                'password': 'admin123',
                'name': 'Admin User',
                'role': 'coordinator',
                'department': 'IT',
                'createdAt': datetime.now().isoformat()
            },
            {
                'id': 'user2',
                'idNumber': 'EMP001',
                'email': 'employee@trackit.com',
                'password': 'employee123',
                'name': 'John Doe',
                'role': 'adviser',
                'department': 'Engineering',
                'createdAt': datetime.now().isoformat()
            },
            {
                'id': 'user3',
                'idNumber': 'STU001',
                'email': 'student@trackit.com',
                'password': 'student123',
                'name': 'Student User',
                'role': 'student',
                'department': 'Computer Science',
                'createdAt': datetime.now().isoformat()
            },
            {
                'id': 'user4',
                'idNumber': 'ADMIN002',
                'email': 'alexanderpepitojr6@gmail.com',
                'password': 'admin123',
                'name': 'Alexander Pepito',
                'role': 'coordinator',
                'department': 'IT',
                'createdAt': datetime.now().isoformat()
            },
            {
                'id': 'user5',
                'idNumber': 'ADMIN003',
                'email': 'airacelbalbido@gmail.com',
                'password': 'admin123',
                'name': 'Airacel Balbido',
                'role': 'supervisor',
                'department': 'IT',
                'createdAt': datetime.now().isoformat()
            },
            {
                'id': 'user6',
                'idNumber': 'CHAIR001',
                'email': 'chairman@trackit.com',
                'password': 'chairman123',
                'name': 'Chairman User',
                'role': 'chairman',
                'department': 'Administration',
                'createdAt': datetime.now().isoformat()
            }
        ]
        
        # Demo employees
        demo_employees = [
            {
                'id': 'emp1',
                'name': 'John Doe',
                'email': 'john@trackit.com',
                'department': 'Engineering',
                'position': 'Software Engineer',
                'phone': '+1234567890',
                'status': 'active',
                'joinDate': '2024-01-15'
            },
            {
                'id': 'emp2',
                'name': 'Jane Smith',
                'email': 'jane@trackit.com',
                'department': 'Sales',
                'position': 'Sales Manager',
                'phone': '+1234567891',
                'status': 'active',
                'joinDate': '2024-02-01'
            }
        ]
        
        # Add users to Firestore
        for user in demo_users:
            self.db.collection('users').document(user['id']).set(user)
        
        # Add employees to Firestore
        for employee in demo_employees:
            self.db.collection('employees').document(employee['id']).set(employee)
        
        # Initialize settings
        settings = {
            'requiredOjtHours': 600,
            'ojtStartTime': '08:00',
            'ojtEndTime': '17:00',
            'lateThreshold': 15,
            'gpsRadius': 100,
            'requireFaceVerification': True,
            'requireGpsVerification': True
        }
        self.db.collection('settings').document('general').set(settings)
        
        print("[OK] Demo data initialized in Firestore")
    
    def _init_demo_data(self):
        """Initialize demo data in memory (fallback)"""
        self.users_db = {
            'user1': {
                'id': 'user1',
                'idNumber': 'ADMIN001',
                'email': 'admin@trackit.com',
                'password': 'admin123',
                'name': 'Admin User',
                'role': 'coordinator',
                'department': 'IT'
            },
            'user2': {
                'id': 'user2',
                'idNumber': 'EMP001',
                'email': 'employee@trackit.com',
                'password': 'employee123',
                'name': 'John Doe',
                'role': 'adviser',
                'department': 'Engineering'
            },
            'user3': {
                'id': 'user3',
                'idNumber': 'STU001',
                'email': 'student@trackit.com',
                'password': 'student123',
                'name': 'Student User',
                'role': 'student',
                'department': 'Computer Science'
            },
            'user4': {
                'id': 'user4',
                'idNumber': 'ADMIN002',
                'email': 'alexanderpepitojr6@gmail.com',
                'password': 'admin123',
                'name': 'Alexander Pepito',
                'role': 'coordinator',
                'department': 'IT'
            },
            'user5': {
                'id': 'user5',
                'idNumber': 'ADMIN003',
                'email': 'airacelbalbido@gmail.com',
                'password': 'admin123',
                'name': 'Airacel Balbido',
                'role': 'supervisor',
                'department': 'IT'
            },
            'user6': {
                'id': 'user6',
                'idNumber': 'CHAIR001',
                'email': 'chairman@trackit.com',
                'password': 'chairman123',
                'name': 'Chairman User',
                'role': 'chairman',
                'department': 'Administration'
            }
        }
        
        self.employees_db = {
            'emp1': {
                'id': 'emp1',
                'name': 'John Doe',
                'email': 'john@trackit.com',
                'department': 'Engineering',
                'position': 'Software Engineer',
                'phone': '+1234567890',
                'status': 'active',
                'joinDate': '2024-01-15'
            },
            'emp2': {
                'id': 'emp2',
                'name': 'Jane Smith',
                'email': 'jane@trackit.com',
                'department': 'Sales',
                'position': 'Sales Manager',
                'phone': '+1234567891',
                'status': 'active',
                'joinDate': '2024-02-01'
            }
        }
    
    ROLE_ALIASES = {'admin': 'coordinator', 'employee': 'adviser'}

    def _effective_role(self, role: str) -> str:
        r = (role or '').lower().strip()
        return self.ROLE_ALIASES.get(r, r)

    def _password_matches(self, user_data: Dict, password: str) -> bool:
        stored_password = user_data.get('password', '')
        if stored_password:
            return _verify_password(stored_password, password)
        return True

    def _normalize_user_role(self, user_data: Dict, doc_ref=None) -> Dict:
        stored_role = user_data.get('role', '')
        if stored_role in self.ROLE_ALIASES:
            new_role = self.ROLE_ALIASES[stored_role]
            user_data['role'] = new_role
            if doc_ref is not None:
                try:
                    doc_ref.update({'role': new_role})
                except Exception:
                    pass
        return user_data

    # ── Firebase Authentication account helpers ──────────────────────────────
    # Firestore stores the profile; Firebase Auth stores credentials. Every
    # account with an email gets a linked Auth user so web login can use
    # Firebase sign-in while the password hash remains for the mobile app.

    def ensure_firebase_auth_user(self, email: str, password: str = None,
                                  display_name: str = '') -> Optional[str]:
        """Create or link a Firebase Auth account. Returns the UID or None."""
        email = (email or '').strip().lower()
        if not email:
            return None
        try:
            try:
                record = auth.create_user(
                    email=email,
                    password=password or None,
                    display_name=(display_name or '').strip() or None,
                )
                print(f"[Auth] Created Firebase Auth user {record.uid} for {email}")
                return record.uid
            except auth.EmailAlreadyExistsError:
                existing = auth.get_user_by_email(email)
                if password:
                    try:
                        auth.update_user(existing.uid, password=password)
                    except Exception as pw_err:
                        print(f"[Auth] Could not sync password for {email}: {pw_err}")
                print(f"[Auth] Linked existing Firebase Auth user {existing.uid} for {email}")
                return existing.uid
        except Exception as e:
            print(f"[Auth] Firebase Auth provisioning failed for {email}: {e}")
            return None

    def sync_firebase_password(self, user_data: Dict, new_password: str):
        """Best-effort mirror of a password change into Firebase Auth."""
        if not new_password or not isinstance(user_data, dict):
            return
        uid = user_data.get('firebaseUid')
        email = (user_data.get('email') or '').strip().lower()
        try:
            if uid:
                auth.update_user(uid, password=new_password)
            elif email:
                record = auth.get_user_by_email(email)
                auth.update_user(record.uid, password=new_password)
        except Exception as e:
            print(f"[Auth] Firebase password sync failed (uid={uid or '-'} email={email or '-'}): {e}")

    def find_user_by_firebase_uid(self, uid: str) -> Optional[Dict]:
        """Look up a Firestore user profile by its linked Firebase UID."""
        uid = (uid or '').strip()
        if not uid or not self.db:
            return None
        try:
            for doc in _firestore_call(
                lambda: list(self.db.collection('users').where('firebaseUid', '==', uid).limit(1).stream())
            ):
                user_data = doc.to_dict()
                user_data['id'] = doc.id
                return self._normalize_user_role(user_data)
        except Exception as e:
            print(f"[Auth] find_user_by_firebase_uid({uid}) failed: {e}")
        return None

    def _provision_auth_for_new_user(self, user_data: Dict, plaintext_password: str,
                                     doc_ref=None) -> Dict:
        """Create the Firebase Auth account for a freshly created user doc and
        store firebaseUid back on the profile. Best-effort — never fails creation."""
        email = (user_data.get('email') or '').strip().lower()
        if not email:
            return user_data
        uid = self.ensure_firebase_auth_user(email, plaintext_password, user_data.get('name', ''))
        if not uid:
            return user_data
        user_data['firebaseUid'] = uid
        if doc_ref is not None:
            try:
                doc_ref.update({'firebaseUid': uid})
            except Exception as e:
                print(f"[Auth] Could not store firebaseUid on user doc: {e}")
        return user_data

    # Authentication Methods
    def _find_user_docs_by_email(self, email: str):
        """Return (doc_id, user_data) pairs for every user doc matching email.

        Firestore '==' is case-sensitive, so query both the raw input and its
        lowercase form, then dedupe by document ID. Also matches stored emails
        case-insensitatively as a fallback for legacy mixed-case records.
        """
        raw = (email or '').strip()
        lowered = raw.lower()
        variants = {v for v in (raw, lowered) if v}
        seen = set()
        results = []

        def _collect(stream):
            for user_doc in stream:
                if user_doc.id in seen:
                    continue
                seen.add(user_doc.id)
                user_data = user_doc.to_dict()
                user_data['id'] = user_doc.id
                results.append((user_doc, user_data))

        if self.db:
            users_ref = self.db.collection('users')
            for variant in variants:
                _collect(_firestore_call(lambda v=variant: list(users_ref.where('email', '==', v).stream())))

            # Fallback: stored email may be mixed-case — scan only if the
            # targeted queries found nothing (keeps the common path cheap).
            if not results:
                for user_doc in users_ref.stream():
                    stored = (user_doc.to_dict().get('email') or '').strip().lower()
                    if stored == lowered:
                        _collect(iter([user_doc]))
        else:
            if not hasattr(self, 'users_db'):
                self._init_in_memory_storage()
            for uid, u in self.users_db.items():
                if (u.get('email') or '').strip().lower() == lowered:
                    results.append((None, dict(u)))

        return results

    def verify_user(self, email: str, password: str, role: str = None) -> Dict:
        """Verify user credentials by email (supports multiple accounts per email)."""
        try:
            requested_role = self._effective_role(role) if role else None
            email = (email or '').strip()

            all_matches = self._find_user_docs_by_email(email)

            normalized_matches = []
            for doc_ref, user_data in all_matches:
                user_data = self._normalize_user_role(user_data, doc_ref)
                normalized_matches.append(user_data)

            if not normalized_matches:
                return {'success': False, 'error': 'No account found with this email address.'}

            # Disabled / suspended accounts cannot sign in.
            for user_data in normalized_matches:
                status = (user_data.get('status') or '').strip().lower()
                if status in ('disabled', 'inactive', 'suspended', 'banned'):
                    return {'success': False, 'error': 'This account has been disabled. Contact the system administrator.'}

            candidates = [
                u for u in normalized_matches
                if self._password_matches(u, password)
            ]

            if not candidates:
                return {'success': False, 'error': 'Incorrect password. Please try again.'}

            if requested_role:
                for user_data in candidates:
                    if self._effective_role(user_data.get('role', '')) == requested_role:
                        return {'success': True, 'user': user_data}
                return {
                    'success': False,
                    'error': f'Access denied. No account with role "{role}" for this email.',
                }

            return {'success': True, 'user': candidates[0]}
        except Exception as e:
            err_str = str(e)
            print(f"Error verifying user: {e}")
            # Firestore quota exceeded (429) — retry with exponential backoff
            if '429' in err_str or 'Quota' in err_str or 'quota' in err_str or 'RESOURCE_EXHAUSTED' in err_str:
                try:
                    if self.db:
                        lowered = (email or '').strip().lower()
                        seen_ids = set()
                        matched = []

                        def _retry_query():
                            results = []
                            for variant in {v for v in ((email or '').strip(), lowered) if v}:
                                for user_doc in self.db.collection('users').where('email', '==', variant).stream():
                                    if user_doc.id not in seen_ids:
                                        seen_ids.add(user_doc.id)
                                        results.append(user_doc)
                            return results

                        docs = _firestore_call(_retry_query)
                        for user_doc in docs:
                            user_data = user_doc.to_dict()
                            user_data['id'] = user_doc.id
                            user_data = self._normalize_user_role(user_data, user_doc.reference)
                            if self._password_matches(user_data, password):
                                matched.append(user_data)
                        if matched:
                            return {'success': True, 'user': matched[0]}
                        return {'success': False, 'error': 'Incorrect password. Please try again.'}
                except Exception as e2:
                    print(f"Retry also failed: {e2}")
                    return {'success': False, 'error': 'Service temporarily busy. Please try again in a moment.'}
            return {'success': False, 'error': 'Authentication error'}
    
    def verify_user_by_id(self, id_number: str, password: str, role: str = None) -> Dict:
        """Verify user credentials by ID number"""
        ROLE_ALIASES = {'admin': 'coordinator', 'employee': 'adviser'}

        try:
            if self.db:
                users_ref = self.db.collection('users')
                query = users_ref.where('idNumber', '==', id_number).limit(1)
                results = query.get()
                
                for user_doc in results:
                    user_data = user_doc.to_dict()
                    user_data['id'] = user_doc.id
                    # Migrate legacy role
                    stored_role = user_data.get('role', '')
                    if stored_role in ROLE_ALIASES:
                        new_role = ROLE_ALIASES[stored_role]
                        user_data['role'] = new_role
                        try:
                            user_doc.reference.update({'role': new_role})
                        except Exception:
                            pass
                    # Check password (supports hashed and legacy plaintext)
                    stored_password = user_data.get('password', '')
                    if _verify_password(stored_password, password):
                        return {'success': True, 'user': user_data}
            else:
                for user in self.users_db.values():
                    if user.get('idNumber') == id_number:
                        stored_role = user.get('role', '')
                        if stored_role in ROLE_ALIASES:
                            user['role'] = ROLE_ALIASES[stored_role]
                        stored_password = user.get('password', '')
                        if _verify_password(stored_password, password):
                            return {'success': True, 'user': user}
                        if not stored_password:
                            return {'success': True, 'user': user}
            
            return {'success': False, 'error': 'Invalid ID number or password'}
        except Exception as e:
            print(f"Error verifying user: {e}")
            return {'success': False, 'error': 'Authentication error'}
    
    def create_user(self, email: str, password: str, name: str, role: str = 'employee', department: str = None) -> Dict:
        """Create new user by email (staff accounts: adviser, supervisor, chairman, coordinator etc.)"""
        try:
            # Always hash passwords before storage
            hashed_password = _hash_password(password)

            user_data = {
                'email': email,
                'password': hashed_password,
                'name': name,
                'role': role,
                'status': 'active',
                'createdAt': datetime.now().isoformat(),
            }
            if department:
                user_data['department'] = department

            if self.db:
                users_ref = self.db.collection('users')
                for doc in users_ref.where('email', '==', email).limit(10).stream():
                    if doc.to_dict().get('role') == role:
                        return {'success': False, 'error': 'An account with this email and role already exists'}
                doc_ref = self.db.collection('users').add(user_data)
                user_data['id'] = doc_ref[1].id
                user_data = self._provision_auth_for_new_user(user_data, password, doc_ref[1])
                safe = dict(user_data)
                safe.pop('password', None)
                return {'success': True, 'user': safe}
            else:
                if not hasattr(self, 'users_db'):
                    self._init_in_memory_storage()
                for user in self.users_db.values():
                    if user.get('email') == email and user.get('role') == role:
                        return {'success': False, 'error': 'An account with this email and role already exists'}
                user_id = f"user_{len(self.users_db) + 1}"
                new_user = dict(user_data)
                new_user['id'] = user_id
                new_user = self._provision_auth_for_new_user(new_user, password)
                self.users_db[user_id] = new_user
                self._save_users_to_file()
                safe = dict(new_user)
                safe.pop('password', None)
                return {'success': True, 'user': safe}
        except Exception as e:
            print(f"Error creating user: {e}")
            return {'success': False, 'error': str(e)}
    
    def get_authorized_coordinators(self) -> List[str]:
        """Return list of authorized coordinator Gmail addresses from Firestore.

        The 'authorized_coordinators' collection is managed by the system
        administrator. Only emails listed here can self-register as coordinators
        via the web admin registration form.
        """
        if not self.db:
            return []
        try:
            docs = self.db.collection('authorized_coordinators').stream()
            return [
                doc.to_dict().get('email', '').strip().lower()
                for doc in docs
                if doc.to_dict().get('email')
            ]
        except Exception as e:
            print(f"[ERROR] get_authorized_coordinators: {e}")
            return []

    def create_user_by_id(self, id_number: str, password: str, name: str, role: str = 'employee', department: str = None, email: str = None, company: str = None) -> Dict:
        """Create new user by ID number"""
        try:
            hashed_password = _hash_password(password)

            if self.db:
                # Check if ID number already exists in Firestore
                users_ref = self.db.collection('users')
                query = users_ref.where('idNumber', '==', id_number).limit(1)
                existing = list(query.get())
                
                if existing:
                    # Only block if the existing record has a valid name AND role AND was properly created
                    existing_data = existing[0].to_dict()
                    existing_name = (existing_data.get('name') or '').strip()
                    existing_role = (existing_data.get('role') or '').strip()
                    has_password = bool(existing_data.get('password'))
                    existing_email = (existing_data.get('email') or '').strip()
                    if existing_name and existing_role and has_password:
                        # Account exists — resend credentials email instead of error
                        existing_id = existing[0].id
                        existing_data['id'] = existing_id
                        print(f"[create_user_by_id] Account already exists for idNumber={id_number}, resending email to {existing_email}")
                        try:
                            from services.email_service import send_welcome_email
                            email_sent = send_welcome_email(existing_data, password) if existing_email else False
                        except Exception as mail_err:
                            email_sent = False
                            print(f"[create_user_by_id] Email resend failed: {mail_err}")
                        safe = dict(existing_data)
                        safe.pop('password', None)
                        return {
                            'success': True,
                            'user': safe,
                            'emailSent': email_sent,
                            'alreadyExisted': True
                        }
                    else:
                        # Incomplete record — delete and recreate
                        print(f"[create_user_by_id] Removing incomplete record for idNumber={id_number}, name={existing_name}")
                        try:
                            existing[0].reference.delete()
                        except Exception as del_err:
                            print(f"[create_user_by_id] Could not delete incomplete record: {del_err}")
                
                # Create new user in Firestore
                user_data = {
                    'idNumber': id_number,
                    'password': hashed_password,
                    'name': name,
                    'role': role,
                    'status': 'active',
                    'createdAt': datetime.now().isoformat()
                }
                
                if department:
                    user_data['department'] = department
                if email:
                    user_data['email'] = email
                # Students' company is set exclusively by the assignment flow.
                # Only write company for non-student roles (advisers, supervisors, etc.).
                if company and role != 'student':
                    user_data['company'] = company
                
                doc_ref = self.db.collection('users').add(user_data)
                user_data['id'] = doc_ref[1].id
                user_data = self._provision_auth_for_new_user(user_data, password, doc_ref[1])
                safe = dict(user_data)
                safe.pop('password', None)
                return {
                    'success': True,
                    'user': safe
                }
            else:
                # Fallback to in-memory storage
                for user in self.users_db.values():
                    if user.get('idNumber') == id_number:
                        return {
                            'success': False,
                            'error': 'ID number already registered'
                        }
                
                user_id = f"user_{len(self.users_db) + 1}"
                new_user = {
                    'id': user_id,
                    'idNumber': id_number,
                    'password': hashed_password,
                    'name': name,
                    'role': role,
                    'status': 'active',
                    'createdAt': datetime.now().isoformat()
                }
                
                if department:
                    new_user['department'] = department
                if email:
                    new_user['email'] = email
                # Students' company is set exclusively by the assignment flow.
                if company and role != 'student':
                    new_user['company'] = company
                new_user = self._provision_auth_for_new_user(new_user, password)
                self.users_db[user_id] = new_user
                self._save_users_to_file()
                safe = dict(new_user)
                safe.pop('password', None)
                return {
                    'success': True,
                    'user': safe
                }
        except Exception as e:
            print(f"Error creating user: {e}")
            return {
                'success': False,
                'error': f'Failed to create user: {str(e)}'
            }
    
    def get_user(self, user_id: str) -> Optional[Dict]:
        """Get user by ID.

        Results are cached in-process for _USER_CACHE_TTL seconds to avoid a
        Firestore read on every call.  Call invalidate_user_cache(user_id) after
        any write that mutates the user document so stale data is not served.
        """
        import time as _time
        try:
            now = _time.monotonic()
            cached_entry = self._user_cache.get(user_id)
            if cached_entry is not None:
                cached_data, cached_ts = cached_entry
                if now - cached_ts < self._USER_CACHE_TTL:
                    return cached_data

            if self.db:
                user_doc = self.db.collection('users').document(user_id).get()
                if user_doc.exists:
                    user_data = user_doc.to_dict()
                    user_data['id'] = user_doc.id
                    # Ensure supervisor and adviser data is included
                    user_data = self._normalize_user_role(user_data)
                    # Log for debugging
                    print(f"[FirebaseService] get_user({user_id}): supervisorName={user_data.get('supervisorName')}, adviserName={user_data.get('adviserName')}")
                    self._user_cache[user_id] = (user_data, now)
                    return user_data
                # Cache negative (None) result to avoid repeated misses
                self._user_cache[user_id] = (None, now)
                return None
            else:
                user = self.users_db.get(user_id)
                if user:
                    user_data = self._normalize_user_role(dict(user))
                    print(f"[FirebaseService] get_user({user_id}) from local: supervisorName={user_data.get('supervisorName')}, adviserName={user_data.get('adviserName')}")
                    self._user_cache[user_id] = (user_data, now)
                    return user_data
                self._user_cache[user_id] = (None, now)
                return None
        except Exception as e:
            print(f"Error getting user: {e}")
            return None

    def invalidate_user_cache(self, user_id: str) -> None:
        """Remove a single user from the in-process cache (call after update_user / delete_user)."""
        self._user_cache.pop(user_id, None)

    _HEAVY_USER_FIELDS = {
        'password', 'faceData', 'facePhotoBase64', 'faceDescriptor',
        'faceEncoding', 'mlkitData', '_tempPw',
    }

    def _sanitize_user_for_list(self, user: Dict, include_photo: bool = True) -> Dict:
        """Drop secrets and oversized blobs so user-list APIs stay fast."""
        safe = dict(user)
        for key in self._HEAVY_USER_FIELDS:
            safe.pop(key, None)
        pic = safe.get('profilePicture') or safe.get('avatar') or ''
        if isinstance(pic, str) and pic.startswith('data:') and len(pic) > 80_000:
            # Keep list payloads small; dashboards fall back to initials.
            safe.pop('profilePicture', None)
            safe.pop('avatar', None)
        elif include_photo and pic:
            safe['profilePicture'] = pic
        return safe

    def get_all_users(self) -> List[Dict]:
        """Get all users"""
        try:
            if self.db:
                users = []
                for doc in _firestore_call(lambda: list(self.db.collection('users').get())):
                    u = doc.to_dict()
                    u['id'] = doc.id
                    u.pop('password', None)  # never expose password
                    # Normalize legacy roles (admin→coordinator, employee→adviser)
                    self._normalize_user_role(u)
                    users.append(self._sanitize_user_for_list(u))
                return users
            else:
                result = []
                for u in self.users_db.values():
                    safe = dict(u)
                    safe.pop('password', None)
                    self._normalize_user_role(safe)
                    result.append(self._sanitize_user_for_list(safe))
                return result
        except Exception as e:
            print(f"Error getting all users: {e}")
            return []

    def update_user(self, user_id: str, update_data: Dict) -> Dict:
        """Update user fields (name, email, department, role, company)"""
        try:
            # Never allow password update through this method
            update_data.pop('password', None)
            update_data['updatedAt'] = datetime.now().isoformat()

            if self.db:
                doc_ref = self.db.collection('users').document(user_id)
                if not doc_ref.get().exists:
                    return {'success': False, 'error': 'User not found'}
                doc_ref.update(update_data)
                updated = doc_ref.get().to_dict()
                updated['id'] = user_id
                updated.pop('password', None)
                self.invalidate_user_cache(user_id)
                return {'success': True, 'user': updated}
            else:
                if user_id not in self.users_db:
                    return {'success': False, 'error': 'User not found'}
                self.users_db[user_id].update(update_data)
                self._save_users_to_file()
                safe = dict(self.users_db[user_id])
                safe.pop('password', None)
                self.invalidate_user_cache(user_id)
                return {'success': True, 'user': safe}
        except Exception as e:
            print(f"Error updating user: {e}")
            return {'success': False, 'error': str(e)}

    def increment_completed_hours(self, user_id: str, hours: float) -> bool:
        """Atomically add ``hours`` to a student's completedHours field.

        Uses firestore.Increment so concurrent checkouts cannot clobber each
        other (Fix 5 — running totalHours maintained on the student doc).
        """
        try:
            if self.db:
                self.db.collection('users').document(user_id).update(
                    {'completedHours': firestore.Increment(float(hours or 0.0))}
                )
            else:
                user = self.users_db.get(user_id)
                if user is None:
                    return False
                user['completedHours'] = float(
                    user.get('completedHours') or 0.0
                ) + float(hours or 0.0)
                self._save_users_to_file()
            return True
        except Exception as e:
            print(f"[increment_completed_hours] Failed for {user_id}: {e}")
            return False

    def set_user_password(self, user_id: str, plaintext_password: str) -> bool:
        """Hash and store a new password for the user. Returns True on success."""
        try:
            hashed = _hash_password(plaintext_password)
            user_data = None
            if self.db:
                doc_ref = self.db.collection('users').document(user_id)
                doc = doc_ref.get()
                if doc.exists:
                    user_data = doc.to_dict()
                doc_ref.update({
                    'password': hashed,
                    'mustChangePassword': True,
                    'updatedAt': datetime.now().isoformat(),
                })
            else:
                if user_id in self.users_db:
                    user_data = dict(self.users_db[user_id])
                    self.users_db[user_id]['password'] = hashed
                    self.users_db[user_id]['mustChangePassword'] = True
                    self._save_users_to_file()
            self.sync_firebase_password(user_data or {}, plaintext_password)
            self.invalidate_user_cache(user_id)
            return True
        except Exception as e:
            print(f"[set_user_password] Failed for {user_id}: {e}")
            return False

    def delete_user(self, user_id: str) -> Dict:
        """Delete a user by ID"""
        try:
            if self.db:
                doc_ref = self.db.collection('users').document(user_id)
                if not doc_ref.get().exists:
                    return {'success': False, 'error': 'User not found'}
                doc_ref.delete()
                self.invalidate_user_cache(user_id)
                return {'success': True}
            else:
                if user_id not in self.users_db:
                    return {'success': False, 'error': 'User not found'}
                del self.users_db[user_id]
                self._save_users_to_file()
                self.invalidate_user_cache(user_id)
                return {'success': True}
        except Exception as e:
            print(f"Error deleting user: {e}")
            return {'success': False, 'error': str(e)}

    def change_password(self, user_id: str, current_password: str, new_password: str) -> Dict:
        """Change user password — verifies current password then updates to new one."""
        try:
            if self.db:
                doc_ref = self.db.collection('users').document(user_id)
                doc = doc_ref.get()
                if not doc.exists:
                    return {'success': False, 'error': 'User not found'}
                user_data = doc.to_dict()
                stored = user_data.get('password', '')
                if stored and not _verify_password(stored, current_password):
                    return {'success': False, 'error': 'Current password is incorrect'}
                doc_ref.update({'password': _hash_password(new_password)})
                self.sync_firebase_password(user_data, new_password)
                self.invalidate_user_cache(user_id)
                return {'success': True}
            else:
                if user_id not in self.users_db:
                    return {'success': False, 'error': 'User not found'}
                stored = self.users_db[user_id].get('password', '')
                if stored and not _verify_password(stored, current_password):
                    return {'success': False, 'error': 'Current password is incorrect'}
                self.users_db[user_id]['password'] = _hash_password(new_password)
                self.sync_firebase_password(self.users_db[user_id], new_password)
                self._save_users_to_file()
                self.invalidate_user_cache(user_id)
                return {'success': True}
        except Exception as e:
            print(f"Error changing password: {e}")
            return {'success': False, 'error': str(e)}

    # ── Password reset (forgot password) ────────────────────────────────────

    def find_users_by_email(self, email: str) -> List[Dict]:
        """Return all user documents matching *email* (may be multiple roles)."""
        email = (email or '').strip().lower()
        if not email:
            return []
        try:
            if self.db:
                users = []
                for doc in _firestore_call(
                    lambda: list(self.db.collection('users').where('email', '==', email).stream())
                ):
                    u = doc.to_dict()
                    u['id'] = doc.id
                    u = self._normalize_user_role(u)
                    users.append(u)
                # Also try the original email casing if lowercase found nothing
                if not users and email != (email or '').strip():
                    for doc in _firestore_call(
                        lambda: list(self.db.collection('users').where('email', '==', (email or '').strip()).stream())
                    ):
                        u = doc.to_dict()
                        u['id'] = doc.id
                        u = self._normalize_user_role(u)
                        users.append(u)
                return users
            else:
                if not hasattr(self, 'users_db'):
                    self._init_in_memory_storage()
                return [
                    dict(u) for u in self.users_db.values()
                    if (u.get('email') or '').lower() == email
                ]
        except Exception as e:
            print(f"Error finding users by email: {e}")
            return []

    def create_password_reset_token(self, email: str) -> Optional[str]:
        """
        Create a one-time, expiring password-reset token for the given email.
        Returns the raw token (to embed in the reset link) or None on failure.
        The token is stored *hashed* (SHA-256) in the ``password_resets``
        collection so that a database leak does not expose valid tokens.
        """
        raw_token = secrets.token_urlsafe(32)
        token_hash = hashlib.sha256(raw_token.encode()).hexdigest()
        now = datetime.now(timezone.utc)
        expires_at = now + timedelta(hours=1)

        doc_data = {
            'token_hash': token_hash,
            'email': email.lower(),
            'created_at': now.isoformat(),
            'expires_at': expires_at.isoformat(),
            'used': False,
            'used_at': None,
        }
        try:
            if self.db:
                self.db.collection('password_resets').add(doc_data)
            else:
                if not hasattr(self, '_password_resets_db'):
                    self._password_resets_db = []
                self._password_resets_db.append(doc_data)
            return raw_token
        except Exception as e:
            print(f"Error creating password reset token: {e}")
            return None

    def verify_password_reset_token(self, raw_token: str) -> Dict:
        """
        Validate a raw reset token. Returns a dict with:
          - ``valid``: True/False
          - ``email``: the email associated with the token (if valid)
          - ``reason``: human-readable explanation when invalid
        """
        token_hash = hashlib.sha256((raw_token or '').encode()).hexdigest()
        now = datetime.now(timezone.utc)
        try:
            record = None
            if self.db:
                for doc in self.db.collection('password_resets').where('token_hash', '==', token_hash).limit(1).stream():
                    record = doc.to_dict()
                    record['_doc_id'] = doc.id
                    break
            else:
                if not hasattr(self, '_password_resets_db'):
                    self._password_resets_db = []
                for entry in self._password_resets_db:
                    if entry.get('token_hash') == token_hash:
                        record = dict(entry)
                        break

            if not record:
                return {'valid': False, 'reason': 'Invalid reset link. Please request a new one.'}

            if record.get('used'):
                return {'valid': False, 'reason': 'This reset link has already been used. Please request a new one.'}

            try:
                expires_at = datetime.fromisoformat(record['expires_at'])
                if expires_at.tzinfo is None:
                    expires_at = expires_at.replace(tzinfo=timezone.utc)
            except Exception:
                return {'valid': False, 'reason': 'Invalid reset link.'}

            if now > expires_at:
                return {'valid': False, 'reason': 'This reset link has expired. Please request a new one.'}

            return {'valid': True, 'email': record.get('email', '')}
        except Exception as e:
            print(f"Error verifying reset token: {e}")
            return {'valid': False, 'reason': 'Could not verify reset link.'}

    def use_password_reset_token(self, raw_token: str) -> bool:
        """Mark a reset token as used (one-time enforcement)."""
        token_hash = hashlib.sha256((raw_token or '').encode()).hexdigest()
        now = datetime.now(timezone.utc).isoformat()
        try:
            if self.db:
                for doc in self.db.collection('password_resets').where('token_hash', '==', token_hash).limit(1).stream():
                    doc.reference.update({'used': True, 'used_at': now})
                    return True
            else:
                if not hasattr(self, '_password_resets_db'):
                    self._password_resets_db = []
                for entry in self._password_resets_db:
                    if entry.get('token_hash') == token_hash:
                        entry['used'] = True
                        entry['used_at'] = now
                        return True
            return False
        except Exception as e:
            print(f"Error marking token as used: {e}")
            return False

    def set_password_for_email(self, email: str, new_password: str) -> Dict:
        """
        Set a new password for ALL user documents matching *email*.
        Used by the password-reset flow (does NOT require the current password).
        Does not change any other field (role, department, status, etc.).
        """
        email = (email or '').strip().lower()
        hashed = _hash_password(new_password)
        updated_count = 0
        try:
            if self.db:
                for doc in self.db.collection('users').where('email', '==', email).stream():
                    doc.reference.update({'password': hashed, 'updatedAt': datetime.now(timezone.utc).isoformat()})
                    user_data = doc.to_dict()
                    user_data['id'] = doc.id
                    self.sync_firebase_password(user_data, new_password)
                    updated_count += 1
            else:
                if not hasattr(self, 'users_db'):
                    self._init_in_memory_storage()
                for uid, u in self.users_db.items():
                    if (u.get('email') or '').lower() == email:
                        u['password'] = hashed
                        u['updatedAt'] = datetime.now(timezone.utc).isoformat()
                        self.sync_firebase_password(u, new_password)
                        updated_count += 1
                if updated_count:
                    self._save_users_to_file()
            if updated_count == 0:
                return {'success': False, 'error': 'No account found for this email.'}
            return {'success': True, 'updated': updated_count}
        except Exception as e:
            print(f"Error setting password for email: {e}")
            return {'success': False, 'error': str(e)}
    
    # Dashboard Methods
    def get_dashboard_stats(self) -> Dict:
        """Get dashboard statistics"""
        try:
            if self.db:
                # Count students/interns from the users collection (role='student'),
                # NOT from the employees collection (demo seed data).
                total_employees = 0
                try:
                    student_docs = self.db.collection('users').where('role', '==', 'student').get()
                    total_employees = len(list(student_docs))
                except Exception as e:
                    print(f"[dashboard_stats] student role query failed: {e}")
                if total_employees == 0:
                    # Fallback: get_all_users normalizes legacy roles
                    # (admin→coordinator, employee→adviser), so this still counts
                    # students when role values are cased/aliased differently.
                    total_employees = len([
                        u for u in self.get_all_users()
                        if self._effective_role(u.get('role', '')) == 'student'
                    ])
                print(f"[dashboard_stats] total students: {total_employees}")
                
                # Get today's attendance — records are stored under the
                # Philippine calendar date (UTC+8), so use that date here too.
                today = (datetime.now(timezone.utc) + timedelta(hours=8)).strftime('%Y-%m-%d')
                attendance_ref = self.db.collection('attendance')
                today_attendance = list(attendance_ref.where('date', '==', today).get())

                # Normalize each record so statuses follow the same
                # Present/Late/Absent rules used by check-in/check-out — a
                # check-in at/after the session end counts as absent, never late.
                settings = self.get_settings()
                user_cache = {}
                normalized_today = []
                for att_doc in today_attendance:
                    rec = dict(att_doc.to_dict() or {})
                    rec['id'] = att_doc.id
                    uid = rec.get('userId')
                    student = user_cache.get(uid)
                    if student is None and uid:
                        student = self.get_user(uid)
                        user_cache[uid] = student
                    normalized_today.append(self.normalize_attendance_record(
                        rec, student=student, settings=settings
                    ))

                # Derive ONE status per student so the present/late/absent
                # counts never overlap (a student present in the morning and
                # late in the afternoon is counted once, as late).
                def _single_day_status(rec):
                    status = str(rec.get('status') or '').strip().lower()
                    if status in ('present', 'late', 'absent'):
                        return status
                    if status == 'incomplete':
                        # Attended today with an open session — not absent.
                        return 'present'
                    logs = [
                        e for e in (rec.get('timeLogs') or [])
                        if isinstance(e, dict)
                    ]
                    session_statuses = [
                        str(e.get('status') or '').strip().lower() for e in logs
                    ]
                    valid = [
                        s for s in session_statuses if s in ('present', 'late')
                    ]
                    if 'late' in valid:
                        return 'late'
                    if valid:
                        return 'present'
                    return 'absent'

                status_per_student = {}
                for rec in normalized_today:
                    uid = rec.get('userId') or rec.get('id')
                    if uid not in status_per_student:
                        status_per_student[uid] = _single_day_status(rec)

                present_today = sum(
                    1 for s in status_per_student.values() if s == 'present'
                )
                late_today = sum(
                    1 for s in status_per_student.values() if s == 'late'
                )
                absent_today = total_employees - present_today - late_today

                # Get recent attendance
                recent_attendance = []
                for att_data in normalized_today[:5]:
                    check_in_loc = att_data.get('checkInLocation', {}) or {}
                    address = check_in_loc.get('address', '') if check_in_loc else ''
                    recent_attendance.append({
                        'employeeName': att_data.get('employeeName', 'Unknown'),
                        'checkIn': att_data.get('checkIn', ''),
                        'checkOut': att_data.get('checkOut', ''),
                        'location': address,
                        'status': att_data.get('status', '')
                    })
                
                pending_reports = 0
                try:
                    for doc in self.db.collection('reports').where('status', '==', 'pending').get():
                        pending_reports += 1
                except Exception:
                    pending_reports = 0

                return {
                    'totalEmployees': total_employees,
                    'presentToday': present_today,
                    'absentToday': absent_today,
                    'lateArrivals': late_today,
                    'pendingReports': pending_reports,
                    'recentAttendance': recent_attendance,
                    'weeklyData': {
                        'labels': ['Mon', 'Tue', 'Wed', 'Thu', 'Fri'],
                        'present': [45, 48, 42, 50, 47],
                        'absent': [5, 2, 8, 0, 3],
                        'late': [3, 5, 2, 4, 3]
                    }
                }
            else:
                # Fallback to demo data — still count students from users,
                # mirroring the Firestore path (role-normalized).
                students = [
                    u for u in self.users_db.values()
                    if self._effective_role(u.get('role', '')) == 'student'
                ]
                total_employees = len(students) or len(self.employees_db)
                present_today = 5
                absent_today = total_employees - present_today
                late_arrivals = 2
                
                pending_reports = len([
                    r for r in self.reports_db.values()
                    if r.get('status') == 'pending'
                ])

                return {
                    'totalEmployees': total_employees,
                    'presentToday': present_today,
                    'absentToday': absent_today,
                    'lateArrivals': late_arrivals,
                    'pendingReports': pending_reports,
                    'recentAttendance': [
                        {
                            'employeeName': 'John Doe',
                            'checkIn': '08:30 AM',
                            'checkOut': '05:30 PM',
                            'location': 'Office',
                            'status': 'Present'
                        },
                        {
                            'employeeName': 'Jane Smith',
                            'checkIn': '09:15 AM',
                            'checkOut': '',
                            'location': 'Office',
                            'status': 'Late'
                        }
                    ],
                    'weeklyData': {
                        'labels': ['Mon', 'Tue', 'Wed', 'Thu', 'Fri'],
                        'present': [45, 48, 42, 50, 47],
                        'absent': [5, 2, 8, 0, 3],
                        'late': [3, 5, 2, 4, 3]
                    }
                }
        except Exception as e:
            print(f"Error getting dashboard stats: {e}")
            return {
                'totalEmployees': 0,
                'presentToday': 0,
                'absentToday': 0,
                'lateArrivals': 0,
                'recentAttendance': [],
                'weeklyData': {}
            }
    
    # Employee Methods
    def get_all_employees(self) -> List[Dict]:
        """Get all employees"""
        try:
            if self.db:
                employees_ref = self.db.collection('employees')
                employees = []
                for doc in employees_ref.get():
                    emp_data = doc.to_dict()
                    emp_data['id'] = doc.id
                    employees.append(emp_data)
                return employees
            else:
                return list(self.employees_db.values())
        except Exception as e:
            print(f"Error getting employees: {e}")
            return []
    
    def add_employee(self, data: Dict) -> Dict:
        """Add new employee"""
        try:
            if self.db:
                employee_data = {
                    'name': data.get('name'),
                    'email': data.get('email'),
                    'department': data.get('department'),
                    'position': data.get('position'),
                    'phone': data.get('phone'),
                    'status': 'active',
                    'joinDate': datetime.now().strftime('%Y-%m-%d')
                }
                
                doc_ref = self.db.collection('employees').add(employee_data)
                employee_data['id'] = doc_ref[1].id
                
                return {
                    'success': True,
                    'employee': employee_data
                }
            else:
                emp_id = f"emp{len(self.employees_db) + 1}"
                employee = {
                    'id': emp_id,
                    'name': data.get('name'),
                    'email': data.get('email'),
                    'department': data.get('department'),
                    'position': data.get('position'),
                    'phone': data.get('phone'),
                    'status': 'active',
                    'joinDate': datetime.now().strftime('%Y-%m-%d')
                }
                
                self.employees_db[emp_id] = employee
                
                return {
                    'success': True,
                    'employee': employee
                }
        except Exception as e:
            print(f"Error adding employee: {e}")
            return {
                'success': False,
                'error': 'Failed to add employee'
            }

    def update_employee(self, employee_id: str, update_data: Dict) -> Dict:
        """Update an employee record"""
        try:
            update_data['updatedAt'] = datetime.now().isoformat()
            if self.db:
                doc_ref = self.db.collection('employees').document(employee_id)
                if not doc_ref.get().exists:
                    return {'success': False, 'error': 'Employee not found'}
                doc_ref.update(update_data)
                updated = doc_ref.get().to_dict()
                updated['id'] = employee_id
                return {'success': True, 'employee': updated}
            else:
                if employee_id not in self.employees_db:
                    return {'success': False, 'error': 'Employee not found'}
                self.employees_db[employee_id].update(update_data)
                return {'success': True, 'employee': self.employees_db[employee_id]}
        except Exception as e:
            print(f"Error updating employee: {e}")
            return {'success': False, 'error': str(e)}

    def delete_employee(self, employee_id: str) -> Dict:
        """Delete an employee by ID"""
        try:
            if self.db:
                doc_ref = self.db.collection('employees').document(employee_id)
                if not doc_ref.get().exists:
                    return {'success': False, 'error': 'Employee not found'}
                doc_ref.delete()
                return {'success': True}
            else:
                if employee_id not in self.employees_db:
                    return {'success': False, 'error': 'Employee not found'}
                del self.employees_db[employee_id]
                return {'success': True}
        except Exception as e:
            print(f"Error deleting employee: {e}")
            return {'success': False, 'error': str(e)}
    
    @staticmethod
    def _strip_none(value):
        """Remove None values — Firestore rejects them."""
        if isinstance(value, dict):
            return {k: FirebaseService._strip_none(v) for k, v in value.items() if v is not None}
        if isinstance(value, list):
            return [FirebaseService._strip_none(v) for v in value]
        return value

    @staticmethod
    def _strip_base64_blobs(data: dict) -> dict:
        """
        Remove any base64-encoded image data from an attendance record dict before
        writing to Firestore — base64 blobs can push documents past Firestore's 1 MB
        limit and cause update failures.  URLs (http/https or Firebase Storage gs://)
        are kept; only raw data: URIs and bare base64 strings are stripped.
        """
        BASE64_FIELDS = {
            'faceData', 'checkInBase64', 'checkOutBase64',
            'facePhotoBase64', 'imageBase64', 'photoBase64',
        }
        # Photo URL fields that may legitimately contain base64 data: URIs
        # when Firebase Storage is unavailable (Spark plan).
        # These are kept so face photos appear in the web admin.
        KEEP_BASE64_FIELDS = {
            'checkInFacePhotoUrl', 'checkOutFacePhotoUrl',
            'checkInPhotoUrl', 'checkOutPhotoUrl', 'facePhotoUrl',
        }
        def _is_base64_blob(v):
            if not isinstance(v, str):
                return False
            s = v.strip()
            # data: URI (e.g. data:image/jpeg;base64,...)
            if s.startswith('data:'):
                return True
            # Known base64-blob field name handled below
            return False

        def _clean(obj):
            if isinstance(obj, dict):
                result = {}
                for k, v in obj.items():
                    if k in BASE64_FIELDS:
                        continue  # drop the whole field
                    if k not in KEEP_BASE64_FIELDS and _is_base64_blob(v):
                        continue  # drop inline blob only if not a photo URL field
                    result[k] = _clean(v)
                return result
            if isinstance(obj, list):
                return [_clean(item) for item in obj]
            return obj

        return _clean(data)

    @staticmethod
    def hydrate_attendance_photos(record: Optional[Dict]) -> Optional[Dict]:
        """Copy face photos from timeLogs / aliases onto top-level fields for the dashboards."""
        if not isinstance(record, dict):
            return record

        def _first(*vals):
            for v in vals:
                if isinstance(v, str) and v.strip():
                    return v.strip()
            return None

        def _log_safe(url):
            if not url:
                return None
            return url if len(url) < 120 else f"{url[:80]}...<{len(url)} chars>"

        logs = record.get('timeLogs') if isinstance(record.get('timeLogs'), list) else []
        check_in = _first(
            record.get('checkInFacePhotoUrl'),
            record.get('checkInPhotoUrl'),
            record.get('facePhotoUrl'),
        )
        check_out = _first(
            record.get('checkOutFacePhotoUrl'),
            record.get('checkOutPhotoUrl'),
        )
        print(f"[PHOTO NORMALIZE] record_id={record.get('id')} initial check_in={_log_safe(check_in)} check_out={_log_safe(check_out)}")
        for log in logs:
            if not isinstance(log, dict):
                continue
            if not check_in:
                check_in = _first(log.get('checkInFacePhotoUrl'), log.get('facePhotoUrl'), log.get('checkInPhotoUrl'))
            candidate_out = _first(log.get('checkOutFacePhotoUrl'), log.get('checkOutPhotoUrl'))
            if candidate_out:
                check_out = candidate_out
        if check_in:
            record['checkInFacePhotoUrl'] = check_in
            print(f"[PHOTO NORMALIZE] set checkInFacePhotoUrl={_log_safe(check_in)}")
        if check_out:
            record['checkOutFacePhotoUrl'] = check_out
            print(f"[PHOTO NORMALIZE] set checkOutFacePhotoUrl={_log_safe(check_out)}")
        return record

    # ── Attendance session helpers ────────────────────────────────────────────
    @staticmethod
    def _attendance_datetime(value) -> Optional[datetime]:
        """Parse an attendance timestamp and return it in Philippine Time."""
        if isinstance(value, datetime):
            dt = value
        elif isinstance(value, str) and value.strip():
            text = value.strip()
            try:
                dt = datetime.fromisoformat(text.replace('Z', '+00:00'))
            except ValueError:
                try:
                    dt = datetime.strptime(text[:19], '%Y-%m-%dT%H:%M:%S')
                except ValueError:
                    return None
        else:
            return None

        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(PH_TZ)

    @staticmethod
    def _attendance_session_name(value) -> Optional[str]:
        session = str(value or '').strip().lower()
        if session in ('morning', 'am'):
            return 'morning'
        if session in ('afternoon', 'pm'):
            return 'afternoon'
        return None

    @staticmethod
    def _minutes_from_hhmm(value, default: int = 13 * 60) -> int:
        try:
            hour_text, minute_text = str(value).strip().split(':')[:2]
            return int(hour_text) * 60 + int(minute_text)
        except Exception:
            return default

    def _afternoon_checkin_minutes(self, student: Optional[Dict], settings: Optional[Dict]) -> int:
        """Morning/afternoon split boundary for classifying a check-in stamp.

        Uses the effective schedule resolver (per-student → supervisor → global)
        so the boundary is the morning session's checkout time — a stamp during
        the lunch window belongs to the afternoon session, matching the
        check-in route's session picker.
        """
        schedule = self.get_student_session_schedule(student, settings)
        return int(schedule.get('morningEnd', 12 * 60))

    def _session_for_checkin(self, check_in, afternoon_checkin_minutes: int) -> str:
        dt = self._attendance_datetime(check_in)
        if dt is not None:
            minutes = dt.hour * 60 + dt.minute
        else:
            # Fallback for legacy "HH:MM" strings.
            try:
                parts = str(check_in).strip().split(':')
                minutes = int(parts[0]) * 60 + int(parts[1])
            except Exception:
                minutes = afternoon_checkin_minutes
        return 'morning' if minutes < afternoon_checkin_minutes else 'afternoon'

    # ── Two-session attendance rules (authoritative for the whole system) ────
    # present — check-in on or before session start + late threshold
    # late    — check-in after the grace cutoff but before the session ends
    # absent  — check-in at/after the session end time, or no check-in at all
    # Credited hours are the overlap of the check-in..check-out interval with
    # the session window; an absent session always credits 0 hours.

    _SUPERVISOR_SCHEDULE_CACHE_TTL = 60.0

    def _get_supervisor_schedule_cached(self, supervisor_id: str) -> Dict:
        """Supervisor schedule with a short in-process TTL cache."""
        cache = getattr(self, '_supervisor_schedule_cache', None)
        if cache is None:
            cache = self._supervisor_schedule_cache = {}
        import time as _time
        now = _time.monotonic()
        cached = cache.get(supervisor_id)
        if cached and now - cached[0] < self._SUPERVISOR_SCHEDULE_CACHE_TTL:
            return cached[1]
        schedule = self.get_supervisor_schedule(supervisor_id) or {}
        cache[supervisor_id] = (now, schedule)
        return schedule

    def get_student_session_schedule(self, student: Optional[Dict] = None,
                                     settings: Optional[Dict] = None) -> Dict:
        """Effective two-session schedule in minutes since midnight (Manila).

        Resolution order: per-student override fields → the assigned
        supervisor's saved schedule → global OJT settings → defaults.
        """
        student = student or {}
        settings = settings or {}
        supervisor_id = str(student.get('supervisorId') or '').strip()
        sup = self._get_supervisor_schedule_cached(supervisor_id) if supervisor_id else {}

        def _pick(student_key, sup_keys, settings_keys, default_minutes):
            value = student.get(student_key)
            if value in (None, ''):
                # Supervisor tier: two-session keys first, then the legacy
                # single-session keys (startTime/endTime) so schedules saved
                # before the two-session fields existed still resolve.
                for sup_key in sup_keys:
                    if sup.get(sup_key) not in (None, ''):
                        value = sup.get(sup_key)
                        break
            if value in (None, ''):
                for key in settings_keys:
                    if settings.get(key):
                        value = settings.get(key)
                        break
            return self._minutes_from_hhmm(value, default_minutes)

        threshold = student.get('ojtLateThresholdMinutes')
        if threshold in (None, ''):
            threshold = student.get('ojtLateThreshold')
        if threshold in (None, ''):
            threshold = sup.get('lateThresholdMinutes', sup.get('lateThreshold'))
        if threshold in (None, ''):
            threshold = settings.get('lateThreshold', 15)
        try:
            threshold = int(threshold)
        except (TypeError, ValueError):
            threshold = 15

        return {
            'morningStart': _pick(
                'ojtMorningCheckinTime',
                ('morningCheckinTime', 'startTime'),
                ('ojtMorningCheckinTime', 'ojtStartTime'), 8 * 60),
            'morningEnd': _pick(
                'ojtMorningCheckoutTime',
                ('morningCheckoutTime',),
                ('ojtMorningCheckoutTime',), 12 * 60),
            'afternoonStart': _pick(
                'ojtAfternoonCheckinTime',
                ('afternoonCheckinTime',),
                ('ojtAfternoonCheckinTime',), 13 * 60),
            'afternoonEnd': _pick(
                'ojtAfternoonCheckoutTime',
                ('afternoonCheckoutTime', 'endTime'),
                ('ojtAfternoonCheckoutTime', 'ojtEndTime'), 17 * 60),
            'lateThreshold': threshold,
        }

    @staticmethod
    def session_window(schedule: Dict, session) -> tuple:
        schedule = schedule or {}
        if str(session or '').strip().lower() == 'morning':
            return (
                int(schedule.get('morningStart', 8 * 60)),
                int(schedule.get('morningEnd', 12 * 60)),
            )
        return (
            int(schedule.get('afternoonStart', 13 * 60)),
            int(schedule.get('afternoonEnd', 17 * 60)),
        )

    @classmethod
    def attendance_status_for_checkin(cls, session, checkin_minutes,
                                      schedule: Dict) -> str:
        start, end = cls.session_window(schedule, session)
        threshold = int((schedule or {}).get('lateThreshold', 15))
        if checkin_minutes >= end:
            return 'absent'
        if checkin_minutes <= start + threshold:
            return 'present'
        return 'late'

    @classmethod
    def checkin_minutes_of_day(cls, check_in) -> Optional[int]:
        dt = cls._attendance_datetime(check_in)
        if dt is not None:
            return dt.hour * 60 + dt.minute
        try:
            parts = str(check_in).strip().split(':')
            return int(parts[0]) * 60 + int(parts[1])
        except Exception:
            return None

    @classmethod
    def credited_session_hours(cls, session, check_in, check_out,
                               schedule: Dict) -> float:
        """Credited hours for one session — clamped to the session window.

        Sessions whose check-in lands at/after the session end time are absent
        and always credit 0 hours.
        """
        if not check_in or not check_out:
            return 0.0
        start_min, end_min = cls.session_window(schedule, session)
        ci = cls._attendance_datetime(check_in)
        co = cls._attendance_datetime(check_out)
        if ci is None or co is None:
            return 0.0
        ci_minutes = ci.hour * 60 + ci.minute
        if cls.attendance_status_for_checkin(session, ci_minutes, schedule) == 'absent':
            return 0.0
        window_start = ci.replace(
            hour=start_min // 60, minute=start_min % 60, second=0, microsecond=0
        )
        window_end = ci.replace(
            hour=end_min // 60, minute=end_min % 60, second=0, microsecond=0
        )
        begin = ci if ci > window_start else window_start
        finish = co if co < window_end else window_end
        seconds = (finish - begin).total_seconds()
        if seconds <= 0:
            return 0.0
        return round(seconds / 3600, 2)

    @staticmethod
    def aggregate_attendance_status(logs, fallback: str = 'present') -> str:
        """Day-level status derived from the per-session log entries."""
        any_checkin = False
        latest_valid = None
        has_open_valid = False
        for entry in logs or []:
            if not isinstance(entry, dict) or not entry.get('checkIn'):
                continue
            any_checkin = True
            status = str(entry.get('status') or '').strip().lower()
            if status == 'absent' or entry.get('autoAbsent'):
                continue
            latest_valid = status if status in ('present', 'late') else 'present'
            if not entry.get('checkOut'):
                has_open_valid = True
        if not any_checkin:
            return 'absent'
        if has_open_valid:
            return 'incomplete'
        # No valid session at all (e.g. only invalid/absent check-ins) → absent
        return latest_valid or 'absent'

    @staticmethod
    def _hours_between(check_in, check_out) -> Optional[float]:
        start = FirebaseService._attendance_datetime(check_in)
        end = FirebaseService._attendance_datetime(check_out)
        if start is None or end is None:
            return None
        seconds = (end - start).total_seconds()
        if seconds < 0:
            return None
        return round(seconds / 3600, 2)

    @staticmethod
    def _first_present(*values):
        for value in values:
            if value is not None and str(value).strip() != '':
                return value
        return None

    def normalize_attendance_record(
        self,
        record: Optional[Dict],
        student: Optional[Dict] = None,
        settings: Optional[Dict] = None,
    ) -> Optional[Dict]:
        """Return an attendance record with a normalized ``timeLogs`` array.

        Older records only stored ``checkIn``/``checkOut`` at the document root,
        and offline-created entries may not have a ``session``.  Normalizing on
        read lets every client and the admin dashboard use the same session
        state without rewriting historical documents.
        """
        if not isinstance(record, dict):
            return record

        normalized = copy.deepcopy(record)
        raw_logs = normalized.get('timeLogs')
        logs = [copy.deepcopy(e) for e in raw_logs if isinstance(e, dict)] \
            if isinstance(raw_logs, list) else []

        if not logs and normalized.get('checkIn'):
            session = self._attendance_session_name(normalized.get('session'))
            if settings is None:
                settings = self.get_settings()
            if student is None and normalized.get('userId'):
                student = self.get_user(normalized.get('userId'))
            afternoon_minutes = self._afternoon_checkin_minutes(student, settings)
            if session is None:
                session = self._session_for_checkin(
                    normalized.get('checkIn'), afternoon_minutes
                )
            legacy_entry = {'checkIn': normalized.get('checkIn'), 'session': session}
            for key in (
                'checkOut', 'workHours', 'hours', 'status', 'date',
                'checkInLocation', 'checkOutLocation', 'checkInFacePhotoUrl',
                'checkOutFacePhotoUrl', 'checkInPhotoUrl', 'checkOutPhotoUrl',
                'facePhotoUrl', 'faceVerified', 'livenessVerified',
                'checkInFaceVerified', 'checkOutFaceVerified', 'locationDisabled',
            ):
                if normalized.get(key) is not None:
                    legacy_entry[key] = normalized.get(key)
            logs = [legacy_entry]

        if logs:
            if settings is None:
                settings = self.get_settings()
            if student is None and normalized.get('userId'):
                student = self.get_user(normalized.get('userId'))
            afternoon_minutes = self._afternoon_checkin_minutes(student, settings)

            schedule = self.get_student_session_schedule(student, settings)

            for entry in logs:
                session = self._attendance_session_name(entry.get('session'))
                if session is None:
                    session = self._session_for_checkin(
                        entry.get('checkIn'), afternoon_minutes
                    )
                entry['session'] = session

                # Recompute status/hours against the current schedule so every
                # client sees the same Present/Late/Absent rules. Check-ins at
                # or after the session end are absent and credit 0 hours.
                if entry.get('checkIn') and not entry.get('autoAbsent'):
                    ci_minutes = self.checkin_minutes_of_day(entry.get('checkIn'))
                    if ci_minutes is not None:
                        entry['status'] = self.attendance_status_for_checkin(
                            session, ci_minutes, schedule
                        )
                if entry.get('checkIn') and entry.get('checkOut'):
                    hours = self.credited_session_hours(
                        session, entry.get('checkIn'), entry.get('checkOut'),
                        schedule,
                    )
                    entry['workHours'] = hours
                    entry['hours'] = hours
                elif entry.get('autoAbsent') or str(
                    entry.get('status') or ''
                ).strip().lower() == 'absent':
                    entry['workHours'] = 0.0
                    entry['hours'] = 0.0

            # Some records have one root-level check-out but a timeLogs entry
            # that was created before checkout details were copied into it.
            if len(logs) == 1 and normalized.get('checkOut') \
                    and not logs[0].get('checkOut'):
                for key in (
                    'checkOut', 'checkOutLocation', 'checkOutFacePhotoUrl',
                    'checkOutPhotoUrl', 'workHours', 'hours', 'status',
                    'checkOutFaceVerified',
                ):
                    if logs[0].get(key) is None and normalized.get(key) is not None:
                        logs[0][key] = normalized.get(key)

            # Backfill per-session photos from the top-level compat fields so
            # the admin dashboard can show check-in/check-out photos for each
            # session even on records written before per-log photo fields
            # existed. Top-level check-in photo belongs to the earliest
            # check-in; top-level check-out photo to the latest check-out.
            top_check_in_photo = self._first_present(
                normalized.get('checkInFacePhotoUrl'),
                normalized.get('checkInPhotoUrl'),
                normalized.get('facePhotoUrl'),
            )
            if top_check_in_photo:
                for entry in logs:
                    if entry.get('checkIn') and not self._first_present(
                        entry.get('checkInFacePhotoUrl'),
                        entry.get('checkInPhotoUrl'),
                        entry.get('facePhotoUrl'),
                    ):
                        entry['checkInFacePhotoUrl'] = top_check_in_photo
                        break

            top_check_out_photo = self._first_present(
                normalized.get('checkOutFacePhotoUrl'),
                normalized.get('checkOutPhotoUrl'),
            )
            if top_check_out_photo:
                for entry in reversed(logs):
                    if entry.get('checkOut') and not self._first_present(
                        entry.get('checkOutFacePhotoUrl'),
                        entry.get('checkOutPhotoUrl'),
                    ):
                        entry['checkOutFacePhotoUrl'] = top_check_out_photo
                        break

            # Re-aggregate the top-level status/hours from the session logs so
            # dashboards, reports, and total-hour endpoints agree with the
            # per-session rules above. Absent days always carry 0 hours.
            total_hours = round(sum(
                float(e.get('workHours') or 0.0)
                for e in logs
                if isinstance(e, dict) and e.get('checkOut')
            ), 2)
            normalized['workHours'] = total_hours
            normalized['hours'] = total_hours
            normalized['status'] = self.aggregate_attendance_status(
                logs, fallback=str(normalized.get('status') or 'present')
            )
            normalized['timeLogs'] = logs

        return normalized

    # Attendance Methods
    def get_attendance_records(self, user_id: str = None, date: str = None,
                               employee_id: str = None, start_date: str = None,
                               end_date: str = None) -> List[Dict]:
        """Get attendance records with filters"""
        try:
            if self.db:
                attendance_ref = self.db.collection('attendance')
                query = attendance_ref

                if user_id:
                    query = query.where('userId', '==', user_id)
                if employee_id:
                    query = query.where('employeeId', '==', employee_id)
                if date:
                    query = query.where('date', '==', date)

                # Push date range into the Firestore query when a userId
                # filter is present — requires the userId(ASC)+date(ASC)
                # composite index in firestore.indexes.json. Without a userId,
                # keep the fetch unfiltered to avoid missing-index errors.
                # If the index is not yet built, fall back to the full fetch
                # and apply Python-side filters below (Fix 4).
                ranged_query = query
                if user_id:
                    if start_date:
                        ranged_query = ranged_query.where('date', '>=', start_date)
                    if end_date:
                        ranged_query = ranged_query.where('date', '<=', end_date)

                try:
                    docs = list(ranged_query.get())
                except Exception as _range_err:
                    # Fallback: index not yet deployed — fetch without date
                    # filters and rely on the Python-side filter below.
                    _err_str = str(_range_err).lower()
                    _used_range = bool(user_id and (start_date or end_date))
                    if _used_range and ('failedprecondition' in _err_str or 'index' in _err_str):
                        print(f"[WARN] Firestore date-range index not ready, falling back to Python filter: {_range_err}")
                        docs = list(query.get())
                    else:
                        raise

                # Build a user lookup map in one batch to avoid N separate Firestore reads
                user_ids = {d.to_dict().get('userId') for d in docs if d.to_dict().get('userId')}
                user_map = {}
                for uid in user_ids:
                    u = self.get_user(uid)
                    if u:
                        user_map[uid] = u
                settings = self.get_settings()

                records = []
                for doc in docs:
                    record_data = doc.to_dict()
                    record_data['id'] = doc.id
                    self.hydrate_attendance_photos(record_data)

                    # Apply start_date / end_date filter as a safety net.
                    # Also the primary filter when the Firestore range index is
                    # not yet deployed (fallback path above).
                    rec_date = record_data.get('date', '')
                    if start_date and rec_date < start_date:
                        continue
                    if end_date and rec_date > end_date:
                        continue

                    student_id = record_data.get('userId')
                    student = user_map.get(student_id) if student_id else None
                    if student:
                        record_data['employeeName'] = student.get('name', 'Unknown')
                    record_data = self.normalize_attendance_record(
                        record_data, student=student, settings=settings
                    )

                    records.append(record_data)

                return records
            else:
                records = list(self.attendance_db.values())
                
                if user_id:
                    records = [r for r in records if r.get('userId') == user_id]
                if employee_id:
                    records = [r for r in records if r.get('employeeId') == employee_id]
                if date:
                    records = [r for r in records if r.get('date') == date]
                
                # Add student names and normalize legacy session logs
                settings = self.get_settings()
                for index, record in enumerate(records):
                    self.hydrate_attendance_photos(record)
                    student_id = record.get('userId')
                    student = self.users_db.get(student_id) if student_id else None
                    if student:
                        record['employeeName'] = student.get('name', 'Unknown')
                    records[index] = self.normalize_attendance_record(
                        record, student=student, settings=settings
                    )
                
                return records
        except Exception as e:
            print(f"Error getting attendance records: {e}")
            return []
    
    def get_today_attendance(self, user_id: str, date: str) -> Optional[Dict]:
        """Get today's attendance record"""
        try:
            if self.db:
                attendance_ref = self.db.collection('attendance')
                query = (
                    attendance_ref
                    .where('userId', '==', user_id)
                    .where('date', '==', date)
                    .limit(10)
                )
                results = query.get()
                student = self.get_user(user_id)
                settings = self.get_settings()

                best_data = None
                best_key = None
                for doc in results:
                    record_data = doc.to_dict() or {}
                    record_data['id'] = doc.id
                    normalized = self.normalize_attendance_record(
                        record_data, student=student, settings=settings
                    )
                    logs = normalized.get('timeLogs') or []
                    has_open = any(
                        isinstance(e, dict) and e.get('checkIn') and not e.get('checkOut')
                        for e in logs
                    )
                    key = (
                        len(logs) if isinstance(logs, list) else 0,
                        1 if has_open else 0,
                        str(normalized.get('updatedAt') or normalized.get('createdAt') or ''),
                    )
                    if best_key is None or key > best_key:
                        best_key = key
                        best_data = normalized

                if best_data is None:
                    return None

                best_data = self.hydrate_attendance_photos(best_data)
                return best_data
            else:
                matches = [
                    record for record in self.attendance_db.values()
                    if record.get('userId') == user_id and record.get('date') == date
                ]
                if not matches:
                    return None
                student = self.users_db.get(user_id)
                settings = self.get_settings()
                best = None
                best_key = None
                for record in matches:
                    normalized = self.normalize_attendance_record(
                        record, student=student, settings=settings
                    )
                    logs = normalized.get('timeLogs') or []
                    has_open = any(
                        isinstance(e, dict) and e.get('checkIn') and not e.get('checkOut')
                        for e in logs
                    )
                    key = (
                        len(logs) if isinstance(logs, list) else 0,
                        1 if has_open else 0,
                        str(normalized.get('updatedAt') or normalized.get('createdAt') or ''),
                    )
                    if best_key is None or key > best_key:
                        best_key = key
                        best = normalized
                record = best
                record = self.hydrate_attendance_photos(record)
                return record
        except Exception as e:
            print(f"Error getting today's attendance: {e}")
            return None
    
    def get_attendance_record(self, record_id: str) -> Optional[Dict]:
        """Get specific attendance record"""
        try:
            if self.db:
                doc = self.db.collection('attendance').document(record_id).get()
                if doc.exists:
                    record_data = doc.to_dict()
                    record_data['id'] = doc.id
                    record_data = self.hydrate_attendance_photos(record_data)
                    user_id = record_data.get('userId')
                    return self.normalize_attendance_record(
                        record_data,
                        student=self.get_user(user_id) if user_id else None,
                        settings=self.get_settings(),
                    )
                return None
            else:
                record = self.attendance_db.get(record_id)
                if not record:
                    return None
                record = self.hydrate_attendance_photos(record)
                user_id = record.get('userId')
                return self.normalize_attendance_record(
                    record,
                    student=self.users_db.get(user_id) if user_id else None,
                    settings=self.get_settings(),
                )
        except Exception as e:
            print(f"Error getting attendance record: {e}")
            return None
    
    def create_attendance_record(self, record: Dict) -> Dict:
        """Create new attendance record"""
        try:
            if self.db:
                doc_ref = self.db.collection('attendance').add(self._strip_none(self._strip_base64_blobs(record)))
                record['id'] = doc_ref[1].id
                
                return {
                    'success': True,
                    'record': record
                }
            else:
                record_id = f"att{len(self.attendance_db) + 1}"
                record['id'] = record_id
                
                self.attendance_db[record_id] = record
                
                return {
                    'success': True,
                    'record': record
                }
        except Exception as e:
            print(f"Error creating attendance record: {e}")
            return {
                'success': False,
                'error': 'Failed to create attendance record'
            }

    def create_attendance_record_once(self, record: Dict, document_id: str = None) -> Dict:
        """Create today's attendance document atomically.

        The deterministic ``userId_date`` document ID prevents two concurrent
        first check-ins from creating separate records for the same day.
        """
        try:
            clean_record = self._strip_none(self._strip_base64_blobs(record))
            record_id = document_id or f"{record.get('userId')}_{record.get('date')}"

            if self.db:
                doc_ref = self.db.collection('attendance').document(record_id)

                @firestore.transactional
                def _create_once(transaction):
                    # google-cloud-firestore >=2.x returns a generator of
                    # snapshots from Transaction.get(), not a single snapshot.
                    snapshots = list(transaction.get(doc_ref))
                    snapshot = snapshots[0] if snapshots else None
                    if snapshot is not None and snapshot.exists:
                        # Document already exists — return conflict so caller can update it
                        existing = snapshot.to_dict() or {}
                        existing['id'] = snapshot.id
                        return {
                            'success': False,
                            'conflict': True,
                            'record': existing,
                        }
                    # Document doesn't exist — create it
                    transaction.set(doc_ref, clean_record)
                    return {
                        'success': True,
                        'record': {**clean_record, 'id': record_id},
                    }

                return _create_once(self.db.transaction())

            for existing_id, existing in self.attendance_db.items():
                if (existing.get('userId') == record.get('userId')
                        and existing.get('date') == record.get('date')):
                    return {
                        'success': False,
                        'conflict': True,
                        'record': {**existing, 'id': existing_id},
                    }
            self.attendance_db[record_id] = clean_record
            return {
                'success': True,
                'record': {**clean_record, 'id': record_id},
            }
        except Exception as e:
            print(
                f"Error creating attendance record once {record_id}: "
                f"{type(e).__name__}: {e}"
            )
            return {
                'success': False,
                'error': 'Failed to create attendance record'
            }

    def mutate_attendance_record(self, record_id: str, mutator) -> Dict:
        """Atomically read, validate, and update an attendance record.

        ``mutator`` receives the current document and must return either:
        - a dict of Firestore fields to update, or
        - ``{'_error': 'message'}`` to reject the operation.
        """
        try:
            if self.db:
                doc_ref = self.db.collection('attendance').document(record_id)

                @firestore.transactional
                def _mutate(transaction):
                    # google-cloud-firestore >=2.x returns a generator of
                    # snapshots from Transaction.get(), not a single snapshot.
                    snapshots = list(transaction.get(doc_ref))
                    snapshot = snapshots[0] if snapshots else None
                    if snapshot is None or not snapshot.exists:
                        return {'success': False, 'error': 'Record not found'}

                    current = snapshot.to_dict() or {}
                    current['id'] = snapshot.id
                    mutation = mutator(current)
                    if not isinstance(mutation, dict):
                        return {'success': False, 'error': 'Invalid attendance update'}

                    route_error = mutation.get('_error')
                    if route_error:
                        return {'success': False, 'error': route_error}

                    update_data = {
                        key: value for key, value in mutation.items()
                        if key != '_error'
                    }
                    if not update_data:
                        return {'success': False, 'error': 'No attendance changes'}

                    clean_update = self._strip_none(
                        self._strip_base64_blobs(update_data)
                    )
                    print(
                        f"[ATTENDANCE MUTATE] record={record_id} "
                        f"fields={sorted(clean_update.keys())}"
                    )
                    transaction.update(doc_ref, clean_update)

                    merged = dict(current)
                    for key, value in update_data.items():
                        if value is firestore.DELETE_FIELD:
                            merged.pop(key, None)
                        else:
                            merged[key] = value
                    merged['id'] = snapshot.id
                    merged = self.hydrate_attendance_photos(merged)
                    return {'success': True, 'record': merged}

                return _mutate(self.db.transaction())

            if record_id not in self.attendance_db:
                return {'success': False, 'error': 'Record not found'}

            current = dict(self.attendance_db[record_id])
            current['id'] = record_id
            mutation = mutator(current)
            if not isinstance(mutation, dict):
                return {'success': False, 'error': 'Invalid attendance update'}
            route_error = mutation.get('_error')
            if route_error:
                return {'success': False, 'error': route_error}

            update_data = {
                key: value for key, value in mutation.items()
                if key != '_error'
            }
            if not update_data:
                return {'success': False, 'error': 'No attendance changes'}

            update_data = self._strip_none(self._strip_base64_blobs(update_data))
            current.update(update_data)
            current.pop('id', None)
            self.attendance_db[record_id] = current
            current['id'] = record_id
            return {
                'success': True,
                'record': self.hydrate_attendance_photos(current),
            }
        except Exception as e:
            # Log the real Firestore exception (code + message) — the client only
            # gets a generic message, but Render logs need the actual cause.
            print(
                f"Error mutating attendance record {record_id}: "
                f"{type(e).__name__}: {e}"
            )
            return {
                'success': False,
                'error': 'Failed to update attendance record'
            }

    def update_attendance_record(self, record_id: str, update_data: Dict) -> Dict:
        """Update attendance record"""
        try:
            if self.db:
                doc_ref = self.db.collection('attendance').document(record_id)
                doc = doc_ref.get()
                
                if not doc.exists:
                    return {
                        'success': False,
                        'error': 'Record not found'
                    }
                
                doc_ref.update(self._strip_none(self._strip_base64_blobs(update_data)))
                
                return {
                    'success': True,
                    'record': {**doc.to_dict(), **update_data, 'id': record_id}
                }
            else:
                if record_id not in self.attendance_db:
                    return {
                        'success': False,
                        'error': 'Record not found'
                    }
                
                record = self.attendance_db[record_id]
                record.update(update_data)
                self.attendance_db[record_id] = record
                
                return {
                    'success': True,
                    'record': record
                }
        except Exception as e:
            print(f"Error updating attendance record: {e}")
            return {
                'success': False,
                'error': 'Failed to update attendance record'
            }

    def delete_attendance_record(self, record_id: str) -> Dict:
        """Delete an attendance record by ID"""
        try:
            if self.db:
                doc_ref = self.db.collection('attendance').document(record_id)
                if not doc_ref.get().exists:
                    return {'success': False, 'error': 'Attendance record not found'}
                doc_ref.delete()
                return {'success': True}
            else:
                if record_id not in self.attendance_db:
                    return {'success': False, 'error': 'Attendance record not found'}
                del self.attendance_db[record_id]
                return {'success': True}
        except Exception as e:
            print(f"Error deleting attendance record: {e}")
            return {'success': False, 'error': str(e)}
    
    # Report Methods
    def generate_report(self, report_type: str, start_date: str, end_date: str) -> Dict:
        """Generate attendance report"""
        try:
            records = self.get_attendance_records()
            
            return {
                'type': report_type,
                'startDate': start_date,
                'endDate': end_date,
                'totalRecords': len(records),
                'data': records
            }
        except Exception as e:
            print(f"Error generating report: {e}")
            return {
                'type': report_type,
                'startDate': start_date,
                'endDate': end_date,
                'totalRecords': 0,
                'data': []
            }
    
    def get_reports(self, user_id: str = None, status: str = None,
                   student_id: str = None, start_date: str = None,
                   end_date: str = None) -> List[Dict]:
        """Get reports with filters"""
        try:
            if self.db:
                reports_ref = self.db.collection('reports')
                query = reports_ref
                
                if student_id:
                    query = query.where('studentId', '==', student_id)
                if status:
                    query = query.where('status', '==', status)
                
                reports = []
                for doc in query.get():
                    report_data = doc.to_dict()
                    report_data['id'] = doc.id
                    
                    # Get student name
                    student_id_val = report_data.get('studentId')
                    if student_id_val:
                        student = self.get_user(student_id_val)
                        if student:
                            report_data['studentName'] = student.get('name', 'Unknown')
                    
                    # Re-resolve approver name from stored UID if name is missing
                    # (backfills existing approved reports that have no approvedByName)
                    approved_by_id = report_data.get('approvedBy')
                    if approved_by_id and not (report_data.get('approvedByName') or '').strip():
                        approver = self.get_user(approved_by_id)
                        if approver and approver.get('name', '').strip():
                            report_data['approvedByName'] = approver['name']
                    
                    reports.append(report_data)
                
                return reports
            else:
                reports = list(self.reports_db.values())
                
                if student_id:
                    reports = [r for r in reports if r.get('studentId') == student_id]
                if status:
                    reports = [r for r in reports if r.get('status') == status]
                
                # Add student names for in-memory storage
                for report in reports:
                    student_id_val = report.get('studentId')
                    if student_id_val:
                        student = self.users_db.get(student_id_val)
                        if student:
                            report['studentName'] = student.get('name', 'Unknown')
                
                return reports
        except Exception as e:
            print(f"Error getting reports: {e}")
            return []
    
    def create_report(self, report: Dict) -> Dict:
        """Create new report"""
        try:
            if self.db:
                doc_ref = self.db.collection('reports').add(report)
                report['id'] = doc_ref[1].id
                
                return {
                    'success': True,
                    'report': report
                }
            else:
                report_id = f"rep{len(self.reports_db) + 1}"
                report['id'] = report_id
                
                self.reports_db[report_id] = report
                
                return {
                    'success': True,
                    'report': report
                }
        except Exception as e:
            print(f"Error creating report: {e}")
            return {
                'success': False,
                'error': 'Failed to create report'
            }
    
    def get_report(self, report_id: str) -> Optional[Dict]:
        """Get specific report"""
        try:
            if self.db:
                doc = self.db.collection('reports').document(report_id).get()
                if doc.exists:
                    report_data = doc.to_dict()
                    report_data['id'] = doc.id
                    # Re-resolve approver name from stored UID if name is missing
                    approved_by_id = report_data.get('approvedBy')
                    if approved_by_id and not (report_data.get('approvedByName') or '').strip():
                        approver = self.get_user(approved_by_id)
                        if approver and approver.get('name', '').strip():
                            report_data['approvedByName'] = approver['name']
                    return report_data
                return None
            else:
                return self.reports_db.get(report_id)
        except Exception as e:
            print(f"Error getting report: {e}")
            return None
    
    def update_report(self, report_id: str, update_data: Dict) -> Dict:
        """Update report"""
        try:
            if self.db:
                doc_ref = self.db.collection('reports').document(report_id)
                doc = doc_ref.get()
                
                if not doc.exists:
                    return {
                        'success': False,
                        'error': 'Report not found'
                    }
                
                doc_ref.update(update_data)
                
                return {
                    'success': True,
                    'report': {**doc.to_dict(), **update_data, 'id': report_id}
                }
            else:
                if report_id not in self.reports_db:
                    return {
                        'success': False,
                        'error': 'Report not found'
                    }
                
                report = self.reports_db[report_id]
                report.update(update_data)
                self.reports_db[report_id] = report
                
                return {
                    'success': True,
                    'report': report
                }
        except Exception as e:
            print(f"Error updating report: {e}")
            return {
                'success': False,
                'error': 'Failed to update report'
            }

    def delete_report(self, report_id: str) -> Dict:
        """Delete a report by ID"""
        try:
            if self.db:
                doc_ref = self.db.collection('reports').document(report_id)
                if not doc_ref.get().exists:
                    return {'success': False, 'error': 'Report not found'}
                doc_ref.delete()
                return {'success': True}
            else:
                if report_id not in self.reports_db:
                    return {'success': False, 'error': 'Report not found'}
                del self.reports_db[report_id]
                return {'success': True}
        except Exception as e:
            print(f"Error deleting report: {e}")
            return {'success': False, 'error': str(e)}
    
    # Document Methods
    def get_documents(self, user_id: str = None, category: str = None) -> List[Dict]:
        """Get documents with filters"""
        try:
            if self.db:
                docs_ref = self.db.collection('documents')
                query = docs_ref
                
                if user_id:
                    query = query.where('userId', '==', user_id)
                if category:
                    query = query.where('category', '==', category)
                
                docs = []
                for doc in query.get():
                    doc_data = doc.to_dict()
                    doc_data['id'] = doc.id
                    docs.append(doc_data)
                
                return docs
            else:
                docs = list(self.documents_db.values())
                
                if user_id:
                    docs = [d for d in docs if d.get('userId') == user_id]
                if category:
                    docs = [d for d in docs if d.get('category') == category]
                
                return docs
        except Exception as e:
            print(f"Error getting documents: {e}")
            return []
    
    def get_document(self, document_id: str) -> Optional[Dict]:
        """Get specific document"""
        try:
            if self.db:
                doc = self.db.collection('documents').document(document_id).get()
                if doc.exists:
                    doc_data = doc.to_dict()
                    doc_data['id'] = doc.id
                    return doc_data
                return None
            else:
                return self.documents_db.get(document_id)
        except Exception as e:
            print(f"Error getting document: {e}")
            return None
    
    def create_document(self, document: Dict) -> Dict:
        """Create new document"""
        try:
            if self.db:
                doc_ref = self.db.collection('documents').add(document)
                document['id'] = doc_ref[1].id
                
                return {
                    'success': True,
                    'document': document
                }
            else:
                doc_id = f"doc{len(self.documents_db) + 1}"
                document['id'] = doc_id
                
                self.documents_db[doc_id] = document
                
                return {
                    'success': True,
                    'document': document
                }
        except Exception as e:
            print(f"Error creating document: {e}")
            return {
                'success': False,
                'error': 'Failed to create document'
            }

    def update_document(self, document_id: str, update_data: Dict) -> Dict:
        """Update a document"""
        try:
            update_data['updatedAt'] = datetime.now().isoformat()
            if self.db:
                doc_ref = self.db.collection('documents').document(document_id)
                if not doc_ref.get().exists:
                    return {'success': False, 'error': 'Document not found'}
                doc_ref.update(update_data)
                updated = doc_ref.get().to_dict()
                updated['id'] = document_id
                return {'success': True, 'document': updated}
            else:
                if document_id not in self.documents_db:
                    return {'success': False, 'error': 'Document not found'}
                self.documents_db[document_id].update(update_data)
                return {'success': True, 'document': self.documents_db[document_id]}
        except Exception as e:
            print(f"Error updating document: {e}")
            return {'success': False, 'error': str(e)}

    def delete_document(self, document_id: str) -> Dict:
        """Delete a document by ID"""
        try:
            if self.db:
                doc_ref = self.db.collection('documents').document(document_id)
                if not doc_ref.get().exists:
                    return {'success': False, 'error': 'Document not found'}
                doc_ref.delete()
                return {'success': True}
            else:
                if document_id not in self.documents_db:
                    return {'success': False, 'error': 'Document not found'}
                del self.documents_db[document_id]
                return {'success': True}
        except Exception as e:
            print(f"Error deleting document: {e}")
            return {'success': False, 'error': str(e)}
    
    # Message Methods
    def get_conversations(self, user_id: str) -> List[Dict]:
        """Get all conversations for a user.
        Coordinators and chairpersons also see all group conversations."""
        try:
            if self.db:
                conversations_ref = self.db.collection('conversations')

                # Fetch conversations where user is a participant
                query = conversations_ref.where('participants', 'array_contains', user_id)
                seen_ids = set()
                conversations = []

                for doc in query.get():
                    conv_data = doc.to_dict()
                    conv_data['id'] = doc.id
                    seen_ids.add(doc.id)
                    participants = conv_data.get('participants', [])
                    participant_names = {}
                    for pid in participants:
                        u = self.get_user(pid)
                        participant_names[pid] = u.get('name', pid) if u else pid
                    conv_data['participantNames'] = participant_names
                    # Set a friendly display name for the other participant
                    other_ids = [p for p in participants if p != user_id]
                    if other_ids:
                        conv_data['otherParticipantName'] = participant_names.get(other_ids[0], other_ids[0])
                        conv_data['otherParticipantId'] = other_ids[0]
                        # Include the other participant's role so the client
                        # can filter conversations by role (coordinator, adviser, etc.)
                        other_user = self.get_user(other_ids[0])
                        if other_user:
                            raw_role = other_user.get('role', '')
                            conv_data['otherParticipantRole'] = self.ROLE_ALIASES.get(
                                raw_role.lower().strip(), raw_role.lower().strip()
                            )
                            # Include profile picture so chat UI can show photos
                            pic = other_user.get('profilePicture') or other_user.get('avatar')
                            if pic:
                                conv_data['otherParticipantProfilePicture'] = pic

                    # Check for unread messages (sent by others, not yet read)
                    try:
                        msgs = self.db.collection('messages') \
                            .where('conversationId', '==', doc.id) \
                            .where('read', '==', False) \
                            .limit(20).get()
                        unread_msgs = [
                            m for m in msgs
                            if m.to_dict().get('senderId') != user_id
                        ]
                        conv_data['hasUnread'] = len(unread_msgs) > 0
                        conv_data['unreadCount'] = len(unread_msgs)
                    except Exception:
                        conv_data['hasUnread'] = False
                        conv_data['unreadCount'] = 0

                    conversations.append(conv_data)

                # Coordinators and chairpersons also see ALL group chats
                current_user = self.get_user(user_id)
                if current_user:
                    role = self.ROLE_ALIASES.get(
                        (current_user.get('role') or '').lower().strip(),
                        (current_user.get('role') or '').lower().strip()
                    )
                    if role in ('coordinator', 'chairman'):
                        all_groups = conversations_ref.where('isGroup', '==', True).get()
                        for doc in all_groups:
                            if doc.id in seen_ids:
                                continue
                            g_data = doc.to_dict()
                            g_data['id'] = doc.id
                            participants = g_data.get('participants', [])
                            p_names = {}
                            for pid in participants:
                                u = self.get_user(pid)
                                p_names[pid] = u.get('name', pid) if u else pid
                            g_data['participantNames'] = p_names
                            g_data['hasUnread'] = False
                            g_data['unreadCount'] = 0
                            conversations.append(g_data)
                            seen_ids.add(doc.id)

                return conversations
            else:
                conversations = []
                for conv in self.conversations_db.values():
                    if user_id in conv.get('participants', []):
                        conv = dict(conv)
                        participants = conv.get('participants', [])
                        participant_names = {}
                        for pid in participants:
                            user = self.users_db.get(pid)
                            if user:
                                participant_names[pid] = user.get('name', pid)
                            else:
                                participant_names[pid] = pid
                        conv['participantNames'] = participant_names
                        other_ids = [p for p in participants if p != user_id]
                        if other_ids:
                            conv['otherParticipantName'] = participant_names.get(other_ids[0], other_ids[0])
                            conv['otherParticipantId'] = other_ids[0]
                            other_user = self.users_db.get(other_ids[0])
                            if other_user:
                                raw_role = other_user.get('role', '')
                                conv['otherParticipantRole'] = self.ROLE_ALIASES.get(
                                    raw_role.lower().strip(), raw_role.lower().strip()
                                )
                                pic = other_user.get('profilePicture') or other_user.get('avatar')
                                if pic:
                                    conv['otherParticipantProfilePicture'] = pic
                        # Unread check for in-memory fallback
                        unread_count = sum(
                            1 for m in self.messages_db.values()
                            if m.get('conversationId') == conv.get('id')
                            and not m.get('read', False)
                            and m.get('senderId') != user_id
                        )
                        conv['hasUnread'] = unread_count > 0
                        conv['unreadCount'] = unread_count
                        conversations.append(conv)
                return conversations
        except Exception as e:
            print(f"Error getting conversations: {e}")
            return []
    
    def get_messages(self, conversation_id: str, user_id: str, limit: int = 50, before: str = None) -> List[Dict]:
        """Get messages in a conversation"""
        try:
            if self.db:
                messages_ref = self.db.collection('messages')
                # Use only the equality filter to avoid requiring a composite index.
                # Sorting is done in Python after fetching so no composite index is needed.
                query = messages_ref.where('conversationId', '==', conversation_id).limit(limit * 2)

                messages = []
                for doc in query.get():
                    msg_data = doc.to_dict()
                    msg_data['id'] = doc.id
                    messages.append(msg_data)

                # Sort descending by createdAt (newest first) then take the limit
                messages.sort(key=lambda x: x.get('createdAt', ''), reverse=True)
                return messages[:limit]
            else:
                messages = [m for m in self.messages_db.values() if m.get('conversationId') == conversation_id]
                messages.sort(key=lambda x: x.get('createdAt', ''), reverse=True)
                return messages[:limit]
        except Exception as e:
            print(f"Error getting messages: {e}")
            return []
    
    def get_broadcast_messages(self, user_id: str, limit: int = 50) -> List[Dict]:
        """Return all broadcast messages visible to a user (single query, no N+1).

        Fetches messages of type='broadcast' from every conversation the user
        participates in, sorted newest-first.
        """
        try:
            if self.db:
                # Step 1: get all conversation IDs for this user
                conv_query = self.db.collection('conversations').where(
                    'participants', 'array_contains', user_id
                )
                conv_ids = [doc.id for doc in conv_query.stream()]
                if not conv_ids:
                    return []

                # Step 2: query messages where type='broadcast' in those conversations
                # Firestore does not support IN + equality on different fields in one
                # compound query without a composite index, so we batch by conv_ids
                # using chunks of 10 (Firestore 'in' limit).
                messages: List[Dict] = []
                seen: set = set()
                sender_name_cache: Dict[str, str] = {}
                chunk_size = 10
                for i in range(0, len(conv_ids), chunk_size):
                    chunk = conv_ids[i:i + chunk_size]
                    q = (
                        self.db.collection('messages')
                        .where('conversationId', 'in', chunk)
                        .where('type', '==', 'broadcast')
                    )
                    for doc in q.stream():
                        if doc.id in seen:
                            continue
                        seen.add(doc.id)
                        data = doc.to_dict()
                        data['id'] = doc.id
                        # Enrich with sender name (cached to avoid repeated reads)
                        sender_id = data.get('senderId', '')
                        if sender_id and sender_id not in sender_name_cache:
                            try:
                                sender_doc = self.db.collection('users').document(sender_id).get()
                                sender_name_cache[sender_id] = (
                                    sender_doc.to_dict() or {}
                                ).get('name', 'Coordinator') if sender_doc.exists else 'Coordinator'
                            except Exception:
                                sender_name_cache[sender_id] = 'Coordinator'
                        data['senderName'] = sender_name_cache.get(sender_id, 'Coordinator')
                        messages.append(data)

                messages.sort(key=lambda x: x.get('createdAt', ''), reverse=True)
                return messages[:limit]
            else:
                # In-memory fallback: filter messages_db by type and participation
                user_conv_ids = {
                    cid for cid, c in self.conversations_db.items()
                    if user_id in (c.get('participants') or [])
                }
                msgs = []
                for m in self.messages_db.values():
                    if m.get('type') == 'broadcast' and m.get('conversationId') in user_conv_ids:
                        enriched = dict(m)
                        sender_id = m.get('senderId', '')
                        sender = self.users_db.get(sender_id) if sender_id else None
                        enriched['senderName'] = (sender or {}).get('name', 'Coordinator')
                        msgs.append(enriched)
                msgs.sort(key=lambda x: x.get('createdAt', ''), reverse=True)
                return msgs[:limit]
        except Exception as e:
            print(f"Error getting broadcast messages: {e}")
            return []

    def send_message(self, message: Dict) -> Dict:
        """Send a message"""
        try:
            if self.db:
                doc_ref = self.db.collection('messages').add(message)
                message['id'] = doc_ref[1].id
                
                # Update conversation's last message
                conv_ref = self.db.collection('conversations').document(message['conversationId'])
                conv_ref.update({
                    'lastMessage': message.get('content', ''),
                    'lastMessageAt': message.get('createdAt'),
                    'updatedAt': message.get('createdAt')
                })
                
                return {
                    'success': True,
                    'message': message
                }
            else:
                msg_id = f"msg{len(self.messages_db) + 1}"
                message['id'] = msg_id
                
                self.messages_db[msg_id] = message
                
                # Update conversation's last message
                if message['conversationId'] in self.conversations_db:
                    self.conversations_db[message['conversationId']]['lastMessage'] = message.get('content', '')
                    self.conversations_db[message['conversationId']]['lastMessageAt'] = message.get('createdAt')
                
                return {
                    'success': True,
                    'message': message
                }
        except Exception as e:
            print(f"Error sending message: {e}")
            return {
                'success': False,
                'error': 'Failed to send message'
            }
    
    def create_conversation(self, conversation: Dict) -> Dict:
        """Create a new conversation"""
        try:
            if self.db:
                doc_ref = self.db.collection('conversations').add(conversation)
                conversation['id'] = doc_ref[1].id
                
                return {
                    'success': True,
                    'conversation': conversation
                }
            else:
                conv_id = f"conv{len(self.conversations_db) + 1}"
                conversation['id'] = conv_id
                
                self.conversations_db[conv_id] = conversation
                
                return {
                    'success': True,
                    'conversation': conversation
                }
        except Exception as e:
            print(f"Error creating conversation: {e}")
            return {
                'success': False,
                'error': 'Failed to create conversation'
            }
    
    def mark_messages_read(self, conversation_id: str, user_id: str) -> Dict:
        """Mark messages as read.

        Uses only conversationId == conversation_id and read == False in the
        Firestore query to avoid requiring a composite index.  The senderId
        filter is applied in Python after fetching the documents.
        """
        try:
            if self.db:
                messages_ref = self.db.collection('messages')
                query = messages_ref.where('conversationId', '==', conversation_id).where('read', '==', False)
                for doc in query.get():
                    if doc.to_dict().get('senderId') != user_id:
                        doc.reference.update({'read': True})
                return {'success': True}
            else:
                for msg in self.messages_db.values():
                    if msg.get('conversationId') == conversation_id and msg.get('senderId') != user_id:
                        msg['read'] = True
                return {'success': True}
        except Exception as e:
            print(f"Error marking messages as read: {e}")
            return {'success': False, 'error': 'Failed to mark messages as read'}

    def delete_broadcast(self, message_id: str, sender_id: str) -> Dict:
        """Delete a broadcast announcement by its message ID.

        Only the original sender (coordinator/chairman) may delete their own
        broadcast. All copies of the message that share the same broadcastGroupId
        (or just the single document if no group ID was stored) are removed so
        that recipients no longer see the announcement.
        """
        try:
            if self.db:
                # Fetch the target document first to verify ownership
                doc_ref = self.db.collection('messages').document(message_id)
                doc = doc_ref.get()
                if not doc.exists:
                    return {'success': False, 'error': 'Announcement not found'}
                data = doc.to_dict()
                if data.get('senderId') != sender_id:
                    return {'success': False, 'error': 'Forbidden'}
                if data.get('type') != 'broadcast':
                    return {'success': False, 'error': 'Not a broadcast message'}

                # Delete all sibling copies that share a broadcastGroupId if present
                group_id = data.get('broadcastGroupId')
                if group_id:
                    query = self.db.collection('messages').where('broadcastGroupId', '==', group_id)
                    for sibling in query.stream():
                        sibling.reference.delete()
                else:
                    doc_ref.delete()
                return {'success': True}
            else:
                # In-memory fallback
                msg = self.messages_db.get(message_id)
                if not msg:
                    return {'success': False, 'error': 'Announcement not found'}
                if msg.get('senderId') != sender_id:
                    return {'success': False, 'error': 'Forbidden'}
                if msg.get('type') != 'broadcast':
                    return {'success': False, 'error': 'Not a broadcast message'}
                group_id = msg.get('broadcastGroupId')
                if group_id:
                    to_delete = [k for k, v in self.messages_db.items() if v.get('broadcastGroupId') == group_id]
                    for k in to_delete:
                        del self.messages_db[k]
                else:
                    del self.messages_db[message_id]
                return {'success': True}
        except Exception as e:
            print(f"Error deleting broadcast: {e}")
            return {'success': False, 'error': str(e)}

    # NOTE: get_unread_message_count is kept for backward compatibility but is no
    # longer called from the frontend after the Bug 2 fix.  The badge is now
    # driven by getConversations() counting hasUnread === true entries.
    def get_unread_message_count(self, user_id: str) -> int:
        """Get count of unread messages"""
        try:
            if self.db:
                # Only filter by read==False in Firestore (avoids composite index).
                # The senderId check is done in Python after fetching.
                messages_ref = self.db.collection('messages')
                query = messages_ref.where('read', '==', False)

                count = 0
                for doc in query.get():
                    msg_data = doc.to_dict()
                    # Skip messages sent by this user
                    if msg_data.get('senderId') == user_id:
                        continue
                    # Check if user is a participant in the conversation
                    conv_id = msg_data.get('conversationId')
                    if not conv_id:
                        continue
                    conv_ref = self.db.collection('conversations').document(conv_id)
                    conv = conv_ref.get()
                    if conv.exists and user_id in conv.to_dict().get('participants', []):
                        count += 1

                return count
            else:
                count = 0
                for msg in self.messages_db.values():
                    if msg.get('senderId') != user_id and not msg.get('read', False):
                        conv = self.conversations_db.get(msg.get('conversationId'))
                        if conv and user_id in conv.get('participants', []):
                            count += 1
                return count
        except Exception as e:
            print(f"Error getting unread message count: {e}")
            return 0
    
    def get_all_students(self) -> List[Dict]:
        """Get all students"""
        try:
            if self.db:
                users_ref = self.db.collection('users')
                query = users_ref.where('role', '==', 'student')
                
                students = []
                for doc in query.get():
                    student_data = doc.to_dict()
                    student_data['id'] = doc.id
                    students.append(student_data)
                
                return students
            else:
                return [u for u in self.users_db.values() if u.get('role') == 'student']
        except Exception as e:
            print(f"Error getting students: {e}")
            return []

    def get_all_advisers(self) -> List[Dict]:
        """Get all advisers (includes legacy employee role)."""
        try:
            if self.db:
                advisers = []
                seen = set()
                for role_value in ('adviser', 'employee', 'Adviser'):
                    try:
                        query = self.db.collection('users').where('role', '==', role_value)
                        for doc in query.get():
                            if doc.id in seen:
                                continue
                            seen.add(doc.id)
                            adviser_data = doc.to_dict()
                            adviser_data['id'] = doc.id
                            self._normalize_user_role(adviser_data)
                            if self._effective_role(adviser_data.get('role', '')) == 'adviser':
                                advisers.append(self._sanitize_user_for_list(adviser_data))
                    except Exception:
                        continue
                if not advisers:
                    for u in self.get_all_users():
                        if self._effective_role(u.get('role', '')) == 'adviser':
                            advisers.append(u)
                return advisers
            else:
                return [
                    u for u in self.users_db.values()
                    if self._effective_role(u.get('role', '')) == 'adviser'
                ]
        except Exception as e:
            print(f"Error getting advisers: {e}")
            return []
    
    def get_or_create_conversation(self, user1_id: str, user2_id: str) -> Optional[Dict]:
        """Get or create conversation between two users"""
        try:
            if self.db:
                conversations_ref = self.db.collection('conversations')
                query = conversations_ref.where('participants', 'array_contains', user1_id)
                
                for doc in query.get():
                    conv_data = doc.to_dict()
                    if user2_id in conv_data.get('participants', []):
                        conv_data['id'] = doc.id
                        return conv_data
                
                # Create new conversation
                conversation = {
                    'participants': [user1_id, user2_id],
                    'subject': '',
                    'lastMessage': None,
                    'lastMessageAt': None,
                    'createdAt': datetime.now().isoformat(),
                    'updatedAt': datetime.now().isoformat()
                }
                
                doc_ref = self.db.collection('conversations').add(conversation)
                conversation['id'] = doc_ref[1].id
                
                return conversation
            else:
                # Check if conversation exists
                for conv in self.conversations_db.values():
                    if user1_id in conv.get('participants', []) and user2_id in conv.get('participants', []):
                        return conv
                
                # Create new conversation
                conv_id = f"conv{len(self.conversations_db) + 1}"
                conversation = {
                    'id': conv_id,
                    'participants': [user1_id, user2_id],
                    'subject': '',
                    'lastMessage': None,
                    'lastMessageAt': None,
                    'createdAt': datetime.now().isoformat(),
                    'updatedAt': datetime.now().isoformat()
                }
                
                self.conversations_db[conv_id] = conversation
                
                return conversation
        except Exception as e:
            print(f"Error getting or creating conversation: {e}")
            return None
    
    # Settings Methods
    DEFAULT_SETTINGS = {
        'requiredOjtHours': 600,
        'ojtStartTime': '08:00',
        'ojtEndTime': '17:00',
        'lateThreshold': 15,
        'gpsRadius': 100,
        'requireFaceVerification': True,
        'requireGpsVerification': True,
        'academicYear': '2024-2025',
        'semester': '2nd Semester',
        'institutionName': 'USTP Oroquieta Campus',
        'institutionDepartment': 'College of Technology',
        'institutionEmail': 'ojt@ustp.edu.ph',
        'institutionCampus': '',
        'institutionLogoUrl': '',
        'defaultRegistrationRole': 'student',
    }

    def clear_settings_cache(self):
        """Invalidate the in-process settings cache."""
        self._settings_cache = None
        self._settings_cache_ts = 0.0

    def get_settings(self) -> Dict:
        """Get settings, merging defaults for any missing keys.

        Results are cached in-process for _SETTINGS_CACHE_TTL seconds to avoid
        a Firestore read on every call (Fix 1 — TTL cache).
        On error, returns the stale cache (if available) before falling back to
        DEFAULT_SETTINGS — this prevents a 429 cascade during cold starts.
        """
        import time as _time
        try:
            if self.db:
                now = _time.monotonic()
                if (self._settings_cache is not None and
                        now - self._settings_cache_ts < self._SETTINGS_CACHE_TTL):
                    return self._settings_cache
                settings_doc = _firestore_call(
                    lambda: self.db.collection('settings').document('general').get()
                )
                stored = settings_doc.to_dict() if settings_doc.exists else {}
                # Merge defaults so OJT keys are always present
                merged = {**self.DEFAULT_SETTINGS, **stored}
                self._settings_cache = merged
                self._settings_cache_ts = now
                return merged
            else:
                return {**self.DEFAULT_SETTINGS, **self.settings_db}
        except Exception as e:
            print(f"Error getting settings: {e}")
            # Return stale cache if available rather than bare defaults
            if self._settings_cache is not None:
                return self._settings_cache
            return dict(self.DEFAULT_SETTINGS)
    
    def update_settings(self, settings: Dict) -> Dict:
        """Update settings"""
        try:
            if self.db:
                doc_ref = self.db.collection('settings').document('general')
                try:
                    doc_ref.update(settings)
                except Exception as update_err:
                    if 'NOT_FOUND' in str(update_err) or '404' in str(update_err):
                        doc_ref.set(settings, merge=True)
                    else:
                        raise
                # Invalidate cache so the next read gets fresh data (Fix 1)
                self.clear_settings_cache()
                return {
                    'success': True,
                    'settings': settings
                }
            else:
                self.settings_db.update(settings)
                return {
                    'success': True,
                    'settings': self.settings_db
                }
        except Exception as e:
            print(f"Error updating settings: {e}")
            return {
                'success': False,
                'error': 'Failed to update settings'
            }

    def get_supervisor_schedule(self, supervisor_id: str) -> Dict:
        """Get a supervisor's OJT schedule.

        Returns {startTime, endTime, lateThreshold, ...} or {} when no
        schedule has been saved yet (callers fall back to global settings).
        """
        try:
            if self.db:
                doc = self.db.collection('supervisor_schedules').document(supervisor_id).get()
                if doc.exists:
                    return doc.to_dict() or {}
                return {}
            else:
                return dict(self.supervisor_schedules_db.get(supervisor_id, {}))
        except Exception as e:
            print(f"Error getting supervisor schedule: {e}")
            return {}

    def save_supervisor_schedule(self, supervisor_id: str, data: Dict) -> Dict:
        """Persist a supervisor's OJT schedule (startTime/endTime/lateThreshold)."""
        try:
            # Invalidate the cached schedule so attendance rules pick it up
            self._supervisor_schedule_cache = {}
            payload = {
                'startTime': data.get('startTime'),
                'endTime': data.get('endTime'),
                'lateThreshold': data.get('lateThreshold'),
                'updatedAt': datetime.now().isoformat(),
                'supervisorId': supervisor_id,
            }
            # Two-session schedule fields (additive — same document, same
            # collection). Persisting them lets the attendance rule resolver's
            # supervisor tier work even for students whose user records have
            # not yet received the propagated ojt* fields.
            for two_session_key in (
                'morningCheckinTime', 'morningCheckoutTime',
                'afternoonCheckinTime', 'afternoonCheckoutTime',
                'lateThresholdMinutes',
            ):
                value = data.get(two_session_key)
                if value not in (None, ''):
                    payload[two_session_key] = value
            if self.db:
                doc_ref = self.db.collection('supervisor_schedules').document(supervisor_id)
                try:
                    doc_ref.update(payload)
                except Exception as update_err:
                    if 'NOT_FOUND' in str(update_err) or '404' in str(update_err):
                        doc_ref.set(payload, merge=True)
                    else:
                        raise
                return {'success': True, 'schedule': payload}
            else:
                self.supervisor_schedules_db[supervisor_id] = payload
                return {'success': True, 'schedule': payload}
        except Exception as e:
            print(f"Error saving supervisor schedule: {e}")
            return {'success': False, 'error': 'Failed to save supervisor schedule'}

    # Task Methods
    def get_tasks_for_user(self, user_id: str) -> List[Dict]:
        """Get tasks assigned to a student/intern."""
        try:
            if self.db:
                query = self.db.collection('tasks').where('assigneeId', '==', user_id)
                tasks = []
                for doc in query.stream():
                    data = doc.to_dict()
                    data['id'] = doc.id
                    tasks.append(data)
                tasks.sort(key=lambda t: t.get('dueDate') or '', reverse=False)
                return tasks
            tasks = [
                t for t in self.tasks_db.values()
                if t.get('assigneeId') == user_id
            ]
            tasks.sort(key=lambda t: t.get('dueDate') or '')
            return tasks
        except Exception as e:
            print(f"Error getting tasks: {e}")
            return []

    def get_students_by_adviser(self, adviser_id: str) -> List[Dict]:
        """Return all students whose adviserId matches the given adviser."""
        try:
            if self.db:
                students = []
                seen_ids = set()

                # Primary lookup: by adviserId field
                for doc in self.db.collection('users').where('adviserId', '==', adviser_id).stream():
                    u = doc.to_dict()
                    u['id'] = doc.id
                    u.pop('password', None)
                    if (u.get('role') or '').lower() == 'student' and doc.id not in seen_ids:
                        students.append(u)
                        seen_ids.add(doc.id)

                # Fallback: look up adviser name and search by adviserName field
                if not students:
                    adviser_doc = self.db.collection('users').document(adviser_id).get()
                    if adviser_doc.exists:
                        adviser_name = (adviser_doc.to_dict().get('name') or '').strip()
                        if adviser_name:
                            for doc in self.db.collection('users').where('adviserName', '==', adviser_name).stream():
                                u = doc.to_dict()
                                u['id'] = doc.id
                                u.pop('password', None)
                                if (u.get('role') or '').lower() == 'student' and doc.id not in seen_ids:
                                    # Backfill adviserId so future lookups are faster
                                    try:
                                        self.db.collection('users').document(doc.id).update({'adviserId': adviser_id})
                                    except Exception:
                                        pass
                                    students.append(u)
                                    seen_ids.add(doc.id)

                return students
            return [
                dict(u) for u in self.users_db.values()
                if u.get('adviserId') == adviser_id
                and (u.get('role') or '').lower() == 'student'
            ]
        except Exception as e:
            print(f"Error getting students by adviser: {e}")
            return []

    def get_students_by_supervisor(self, supervisor_id: str) -> List[Dict]:
        """Return all students whose supervisorId matches the given supervisor."""
        try:
            if self.db:
                students = []
                for doc in self.db.collection('users').where('supervisorId', '==', supervisor_id).stream():
                    u = doc.to_dict()
                    u['id'] = doc.id
                    u.pop('password', None)
                    if (u.get('role') or '').lower() == 'student':
                        students.append(u)
                return students
            return [
                dict(u) for u in self.users_db.values()
                if u.get('supervisorId') == supervisor_id
                and (u.get('role') or '').lower() == 'student'
            ]
        except Exception as e:
            print(f"Error getting students by supervisor: {e}")
            return []
    def get_tasks_created_by(self, user_id: str) -> List[Dict]:
        """Get tasks created by a specific supervisor."""
        try:
            if self.db:
                query = self.db.collection('tasks').where('createdBy', '==', user_id)
                tasks = []
                for doc in query.stream():
                    data = doc.to_dict()
                    data['id'] = doc.id
                    tasks.append(data)
                tasks.sort(key=lambda t: t.get('createdAt') or '', reverse=True)
                return tasks
            return [
                t for t in self.tasks_db.values()
                if t.get('createdBy') == user_id
            ]
        except Exception as e:
            print(f"Error getting tasks created by {user_id}: {e}")
            return []

    def get_all_tasks(self) -> List[Dict]:
        """Get all tasks (supervisor/admin)."""
        try:
            if self.db:
                tasks = []
                for doc in self.db.collection('tasks').stream():
                    data = doc.to_dict()
                    data['id'] = doc.id
                    tasks.append(data)
                return tasks
            return list(self.tasks_db.values())
        except Exception as e:
            print(f"Error getting all tasks: {e}")
            return []

    def get_task(self, task_id: str) -> Optional[Dict]:
        try:
            if self.db:
                doc = self.db.collection('tasks').document(task_id).get()
                if doc.exists:
                    data = doc.to_dict()
                    data['id'] = doc.id
                    return data
                return None
            return self.tasks_db.get(task_id)
        except Exception as e:
            print(f"Error getting task: {e}")
            return None

    def create_task(self, task: Dict) -> Dict:
        try:
            task.setdefault('status', 'pending')
            task.setdefault('createdAt', datetime.now().isoformat())
            if self.db:
                _, ref = self.db.collection('tasks').add(task)
                task['id'] = ref.id
                return {'success': True, 'task': task}
            task_id = f"task{len(self.tasks_db) + 1}"
            task['id'] = task_id
            self.tasks_db[task_id] = task
            return {'success': True, 'task': task}
        except Exception as e:
            print(f"Error creating task: {e}")
            return {'success': False, 'error': 'Failed to create task'}

    def update_task(self, task_id: str, update_data: Dict) -> Dict:
        try:
            update_data['updatedAt'] = datetime.now().isoformat()
            print(f"[FirebaseService] Updating task {task_id} with data: {update_data}")
            if self.db:
                ref = self.db.collection('tasks').document(task_id)
                if not ref.get().exists:
                    print(f"[FirebaseService] Task {task_id} not found")
                    return {'success': False, 'error': 'Task not found'}
                ref.update(update_data)
                data = ref.get().to_dict()
                data['id'] = task_id
                print(f"[FirebaseService] Task {task_id} updated successfully")
                if 'proofPhotoUrls' in data:
                    print(f"[FirebaseService] Proof photos in task: {data['proofPhotoUrls']}")
                return {'success': True, 'task': data}
            if task_id not in self.tasks_db:
                return {'success': False, 'error': 'Task not found'}
            self.tasks_db[task_id].update(update_data)
            return {'success': True, 'task': self.tasks_db[task_id]}
        except Exception as e:
            print(f"Error updating task: {e}")
            return {'success': False, 'error': str(e)}

    def delete_task(self, task_id: str) -> Dict:
        try:
            if self.db:
                ref = self.db.collection('tasks').document(task_id)
                if not ref.get().exists:
                    return {'success': False, 'error': 'Task not found'}
                ref.delete()
                return {'success': True}
            if task_id not in self.tasks_db:
                return {'success': False, 'error': 'Task not found'}
            del self.tasks_db[task_id]
            return {'success': True}
        except Exception as e:
            print(f"Error deleting task: {e}")
            return {'success': False, 'error': str(e)}

    # Company Methods
    def get_companies(self) -> List[Dict]:
        """Get all partner companies with live intern counts."""
        try:
            if self.db:
                companies_ref = self.db.collection('companies')
                companies = []
                for doc in companies_ref.get():
                    company_data = doc.to_dict()
                    company_data['id'] = doc.id
                    companies.append(company_data)

                # ── Count active interns per company ──────────────────────
                # Students store companyId (doc ID) and/or company/companyName
                # (name string) on their user record.  We count by ID first,
                # then fall back to name matching so both assignment paths work.
                try:
                    counts_by_id: dict = {}
                    counts_by_name: dict = {}
                    student_docs = (
                        self.db.collection('users')
                        .where('role', '==', 'student')
                        .get()
                    )
                    for sdoc in student_docs:
                        d = sdoc.to_dict()
                        cid = (d.get('companyId') or '').strip()
                        cname = (
                            d.get('company') or d.get('companyName') or ''
                        ).strip().lower()
                        if cid:
                            counts_by_id[cid] = counts_by_id.get(cid, 0) + 1
                        if cname:
                            counts_by_name[cname] = (
                                counts_by_name.get(cname, 0) + 1
                            )

                    for company in companies:
                        cid = company.get('id', '')
                        cname = (company.get('name') or '').strip().lower()
                        # Prefer an exact ID match; fall back to name match
                        company['internCount'] = counts_by_id.get(
                            cid, counts_by_name.get(cname, 0)
                        )
                except Exception as count_err:
                    print(f"[get_companies] Warning: could not count interns: {count_err}")
                    # Non-fatal – return companies without counts rather than failing
                    for company in companies:
                        company.setdefault('internCount', 0)

                return companies

            # ── In-memory fallback (dev / test) ───────────────────────────
            return list(self.companies_db.values()) if hasattr(self, 'companies_db') else []
        except Exception as e:
            print(f"Error getting companies: {e}")
            return []

    def get_company(self, company_id: str) -> Optional[Dict]:
        """Get a single company by ID.
        Checks 'companies' first, then 'hte_profiles', then name-based search
        so that supervisors always find their company regardless of which
        collection it lives in or how its ID was stored.
        """
        try:
            if self.db:
                # 1. Try companies collection
                doc = self.db.collection('companies').document(company_id).get()
                if doc.exists:
                    company_data = doc.to_dict()
                    company_data['id'] = doc.id
                    company_data['_source'] = 'companies'
                    return company_data

                # 2. Try hte_profiles collection
                print(f"[get_company] ID '{company_id}' not in companies — trying hte_profiles")
                doc2 = self.db.collection('hte_profiles').document(company_id).get()
                if doc2.exists:
                    hte_data = doc2.to_dict()
                    hte_data['id'] = doc2.id
                    hte_data['_source'] = 'hte_profiles'
                    hte_data.setdefault('name', hte_data.get('name', ''))
                    hte_data.setdefault('address', hte_data.get('location', ''))
                    hte_data.setdefault('internCapacity', hte_data.get('totalSlots', 0))
                    print(f"[get_company] Found '{hte_data.get('name')}' in hte_profiles")
                    return hte_data

                # 3. Scan hte_profiles for a doc whose stored 'id' field matches
                #    (handles cases where the id field inside the doc differs from doc.id)
                print(f"[get_company] ID '{company_id}' not found by doc ID — scanning hte_profiles by field")
                for hdoc in self.db.collection('hte_profiles').get():
                    h = hdoc.to_dict()
                    if h.get('id') == company_id:
                        h['id'] = hdoc.id  # use the real Firestore doc ID
                        h['_source'] = 'hte_profiles'
                        h.setdefault('address', h.get('location', ''))
                        h.setdefault('internCapacity', h.get('totalSlots', 0))
                        print(f"[get_company] Found '{h.get('name')}' in hte_profiles by field scan")
                        return h

                print(f"[get_company] ID '{company_id}' not found in either collection")
                return None
            return self.companies_db.get(company_id) if hasattr(self, 'companies_db') else None
        except Exception as e:
            print(f"Error getting company: {e}")
            return None

    def create_company(self, company: Dict) -> Dict:
        """Create a new company"""
        try:
            company['createdAt'] = datetime.now().isoformat()
            if self.db:
                doc_ref = self.db.collection('companies').add(company)
                company['id'] = doc_ref[1].id
                return {'success': True, 'company': company}
            if not hasattr(self, 'companies_db'):
                self.companies_db = {}
            company_id = f"comp{len(self.companies_db) + 1}"
            company['id'] = company_id
            self.companies_db[company_id] = company
            return {'success': True, 'company': company}
        except Exception as e:
            print(f"Error creating company: {e}")
            return {'success': False, 'error': 'Failed to create company'}

    def update_company(self, company_id: str, update_data: Dict) -> Dict:
        """Update company fields.

        Tries ``companies`` first; falls back to ``hte_profiles`` so that HTEs
        uploaded from Excel (which live only in ``hte_profiles``) also receive
        supervisor assignment writes.
        """
        try:
            update_data['updatedAt'] = datetime.now().isoformat()
            if self.db:
                doc_ref = self.db.collection('companies').document(company_id)
                if doc_ref.get().exists:
                    doc_ref.update(update_data)
                    updated = doc_ref.get().to_dict()
                    updated['id'] = company_id
                    return {'success': True, 'company': updated}

                # Fall back to hte_profiles for HTEs not in companies collection
                hte_ref = self.db.collection('hte_profiles').document(company_id)
                if hte_ref.get().exists:
                    print(f"[update_company] '{company_id}' not in companies — updating hte_profiles")
                    hte_ref.update(update_data)
                    updated = hte_ref.get().to_dict()
                    updated['id'] = company_id
                    return {'success': True, 'company': updated}

                return {'success': False, 'error': 'Company not found'}
            if not hasattr(self, 'companies_db'):
                return {'success': False, 'error': 'Company not found'}
            if company_id not in self.companies_db:
                return {'success': False, 'error': 'Company not found'}
            self.companies_db[company_id].update(update_data)
            return {'success': True, 'company': self.companies_db[company_id]}
        except Exception as e:
            print(f"Error updating company: {e}")
            return {'success': False, 'error': str(e)}

    def delete_company(self, company_id: str) -> Dict:
        """Delete a company by ID from all collections it may appear in."""
        try:
            deleted = False
            if self.db:
                # 1. Try exact doc-ID match in companies collection
                doc_ref = self.db.collection('companies').document(company_id)
                if doc_ref.get().exists:
                    doc_ref.delete()
                    deleted = True
                    print(f"[delete_company] Deleted from companies: {company_id}")

                # 2. Try exact doc-ID match in hte_profiles collection
                # (always checked — a company can exist in both collections)
                hte_ref = self.db.collection('hte_profiles').document(company_id)
                if hte_ref.get().exists:
                    hte_ref.delete()
                    deleted = True
                    print(f"[delete_company] Deleted from hte_profiles: {company_id}")

                # 3. Scan hte_profiles for docs whose inner 'id' field matches
                # (always checked so stale copies are removed regardless of step 2)
                for doc in self.db.collection('hte_profiles').get():
                    d = doc.to_dict()
                    if d.get('id') == company_id and doc.id != company_id:
                        self.db.collection('hte_profiles').document(doc.id).delete()
                        deleted = True
                        print(f"[delete_company] Deleted hte_profiles by inner id field: {doc.id}")

                # 4. Scan companies for docs whose inner 'id' field matches
                # (always checked so stale copies are removed regardless of step 1)
                for doc in self.db.collection('companies').get():
                    d = doc.to_dict()
                    if d.get('id') == company_id and doc.id != company_id:
                        self.db.collection('companies').document(doc.id).delete()
                        deleted = True
                        print(f"[delete_company] Deleted companies by inner id field: {doc.id}")

            if deleted:
                return {'success': True}

            # 5. Local in-memory fallback
            if hasattr(self, 'companies_db') and company_id in self.companies_db:
                del self.companies_db[company_id]
                return {'success': True}

            return {'success': False, 'error': 'Company not found'}
        except Exception as e:
            print(f"Error deleting company: {e}")
            return {'success': False, 'error': str(e)}

    def delete_company_by_name(self, name: str) -> Dict:
        """Delete a company/HTE profile by name (case-insensitive) from both collections."""
        needle = (name or '').strip().lower()
        if not needle:
            return {'success': False, 'error': 'Name is required'}
        try:
            deleted = False
            if self.db:
                for collection in ('companies', 'hte_profiles'):
                    for doc in self.db.collection(collection).get():
                        d = doc.to_dict()
                        stored = (d.get('name') or '').strip().lower()
                        if stored == needle:
                            self.db.collection(collection).document(doc.id).delete()
                            deleted = True
                            print(f"[delete_company_by_name] Deleted '{name}' from {collection}: {doc.id}")
                            # Keep scanning — could exist in both collections
            if deleted:
                return {'success': True}
            return {'success': False, 'error': f'No company named "{name}" found'}
        except Exception as e:
            print(f"Error deleting company by name: {e}")
            return {'success': False, 'error': str(e)}

    # ──────────────────────────────────────────────────────────────────────────
    # COMPANY ASSIGNMENT CLAIMS (supervisor / adviser availability)
    # One Firestore document per assigned supervisor/adviser in the
    # 'company_assignments' collection: '<kind>:<userId>' ->
    # {kind, userId, companyId, updatedAt}.  Writes run inside Firestore
    # transactions so two coordinators saving concurrently cannot both claim
    # the same supervisor/adviser for different companies.
    # ──────────────────────────────────────────────────────────────────────────

    ASSIGNMENT_KINDS = ('supervisor', 'adviser')

    def _assignment_claims_store(self) -> dict:
        if not hasattr(self, '_assignment_claims'):
            self._assignment_claims = {}
        return self._assignment_claims

    def claim_company_assignment(self, kind: str, user_id: str, company_id: str,
                                 allow_takeover: bool = False) -> Dict:
        """Record that user_id is the supervisor/adviser of company_id.

        Returns {'success': True} when the claim was recorded, or
        {'success': False, 'error': ..., 'companyId': ...} when the user is
        already claimed by a different company and takeover is not allowed.
        """
        kind = (kind or '').strip().lower()
        user_id = (user_id or '').strip()
        company_id = (company_id or '').strip()
        if kind not in self.ASSIGNMENT_KINDS or not user_id or not company_id:
            return {'success': False, 'error': 'Invalid assignment claim parameters'}

        doc_id = f"{kind}:{user_id}"
        data = {
            'kind': kind,
            'userId': user_id,
            'companyId': company_id,
            'updatedAt': datetime.now().isoformat(),
        }
        try:
            if self.db:
                doc_ref = self.db.collection('company_assignments').document(doc_id)

                @firestore.transactional
                def _claim(transaction):
                    snap = transaction.get(doc_ref)
                    existing = snap.to_dict() if snap.exists else None
                    if existing:
                        held = (existing.get('companyId') or '').strip()
                        if held and held != company_id and not allow_takeover:
                            return {'success': False, 'error': 'already-assigned',
                                    'companyId': held}
                    transaction.set(doc_ref, data)
                    return {'success': True}

                return _claim(self.db.transaction())

            store = self._assignment_claims_store()
            existing = store.get(doc_id) or {}
            held = (existing.get('companyId') or '').strip()
            if held and held != company_id and not allow_takeover:
                return {'success': False, 'error': 'already-assigned', 'companyId': held}
            store[doc_id] = dict(data)
            return {'success': True}
        except Exception as e:
            print(f"[claim_company_assignment] {kind} {user_id} -> {company_id} failed: {e}")
            return {'success': False, 'error': str(e)}

    def release_company_assignment(self, kind: str, user_id: str) -> Dict:
        """Remove the supervisor/adviser claim so the user becomes available again."""
        kind = (kind or '').strip().lower()
        user_id = (user_id or '').strip()
        if kind not in self.ASSIGNMENT_KINDS or not user_id:
            return {'success': False, 'error': 'Invalid assignment release parameters'}
        doc_id = f"{kind}:{user_id}"
        try:
            if self.db:
                self.db.collection('company_assignments').document(doc_id).delete()
                return {'success': True}
            self._assignment_claims_store().pop(doc_id, None)
            return {'success': True}
        except Exception as e:
            print(f"[release_company_assignment] {kind} {user_id} failed: {e}")
            return {'success': False, 'error': str(e)}

    def get_company_assignment_claims(self) -> List[Dict]:
        """List every supervisor/adviser claim currently stored in Firestore."""
        try:
            if self.db:
                claims = []
                for doc in self.db.collection('company_assignments').get():
                    d = doc.to_dict() or {}
                    d.setdefault('kind', doc.id.split(':', 1)[0])
                    claims.append(d)
                return claims
            return [dict(v) for v in self._assignment_claims_store().values()]
        except Exception as e:
            print(f"[get_company_assignment_claims] failed: {e}")
            return []

    # Evaluation Methods
    def get_evaluation_criteria(self) -> List[Dict]:
        """Get all evaluation criteria"""
        try:
            if self.db:
                criteria = []
                for doc in self.db.collection('evaluation_criteria').get():
                    c = doc.to_dict()
                    c['id'] = doc.id
                    criteria.append(c)
                return criteria
            return []
        except Exception as e:
            print(f"Error getting evaluation criteria: {e}")
            return []

    def create_evaluation_criterion(self, criterion: Dict) -> Dict:
        """Create a new evaluation criterion"""
        try:
            if self.db:
                doc_ref = self.db.collection('evaluation_criteria').add(criterion)
                criterion['id'] = doc_ref[1].id
                return {'success': True, 'criterion': criterion}
            return {'success': False, 'error': 'No database connection'}
        except Exception as e:
            print(f"Error creating criterion: {e}")
            return {'success': False, 'error': str(e)}

    def get_evaluations(self, evaluator_id: str = None, student_id: str = None, type: str = None) -> List[Dict]:
        """Get evaluations with filters. Falls back to a full scan if a composite index is missing."""
        try:
            if not self.db:
                return []

            docs = []
            try:
                query = self.db.collection('evaluations')
                if evaluator_id:
                    query = query.where('evaluatorId', '==', evaluator_id)
                if student_id:
                    query = query.where('studentId', '==', student_id)
                if type:
                    query = query.where('type', '==', type)
                docs = list(query.get())
            except Exception as qe:
                print(f"[WARNING] evaluation query failed ({qe}); scanning collection")
                docs = list(self.db.collection('evaluations').get())

            evaluations = []
            type_norm = (type or '').strip().lower()
            for doc in docs:
                e = doc.to_dict() or {}
                e['id'] = doc.id
                if evaluator_id and e.get('evaluatorId') != evaluator_id:
                    continue
                if student_id and e.get('studentId') != student_id:
                    continue
                if type_norm and str(e.get('type') or '').strip().lower() != type_norm:
                    continue
                evaluations.append(e)
            evaluations.sort(key=lambda x: str(x.get('createdAt') or ''), reverse=True)
            return evaluations
        except Exception as e:
            print(f"Error getting evaluations: {e}")
            return []

    def get_evaluation(self, evaluation_id: str) -> Optional[Dict]:
        """Get a single evaluation by ID"""
        try:
            if self.db:
                doc = self.db.collection('evaluations').document(evaluation_id).get()
                if doc.exists:
                    e = doc.to_dict()
                    e['id'] = doc.id
                    return e
                return None
            return None
        except Exception as e:
            print(f"Error getting evaluation: {e}")
            return None

    def create_evaluation(self, evaluation: Dict) -> Dict:
        """Create a new evaluation"""
        try:
            if self.db:
                doc_ref = self.db.collection('evaluations').add(self._strip_none(evaluation))
                evaluation['id'] = doc_ref[1].id
                return {'success': True, 'evaluation': evaluation}
            return {'success': False, 'error': 'No database connection'}
        except Exception as e:
            print(f"Error creating evaluation: {e}")
            return {'success': False, 'error': str(e)}

    def update_evaluation(self, evaluation_id: str, update_data: Dict) -> Dict:
        """Update an evaluation"""
        try:
            if self.db:
                doc_ref = self.db.collection('evaluations').document(evaluation_id)
                if not doc_ref.get().exists:
                    return {'success': False, 'error': 'Evaluation not found'}
                doc_ref.update(update_data)
                updated = doc_ref.get().to_dict()
                updated['id'] = evaluation_id
                return {'success': True, 'evaluation': updated}
            return {'success': False, 'error': 'No database connection'}
        except Exception as e:
            print(f"Error updating evaluation: {e}")
            return {'success': False, 'error': str(e)}

    def delete_evaluation(self, evaluation_id: str) -> Dict:
        """Delete an evaluation by ID"""
        try:
            if self.db:
                doc_ref = self.db.collection('evaluations').document(evaluation_id)
                if not doc_ref.get().exists:
                    return {'success': False, 'error': 'Evaluation not found'}
                doc_ref.delete()
                return {'success': True}
            return {'success': False, 'error': 'No database connection'}
        except Exception as e:
            print(f"Error deleting evaluation: {e}")
            return {'success': False, 'error': str(e)}

    # ── Announcement Attachment Methods ────────────────────────────────────────

    def save_announcement_attachment(self, metadata: Dict) -> Dict:
        """Persist attachment metadata to the announcement_attachments collection."""
        try:
            if self.db:
                attachment_id = metadata.get('id')
                self.db.collection('announcement_attachments').document(attachment_id).set(metadata)
                return {'success': True}
            # In-memory fallback
            if not hasattr(self, '_attachments_db'):
                self._attachments_db = {}
            self._attachments_db[metadata['id']] = metadata
            return {'success': True}
        except Exception as e:
            print(f"Error saving announcement attachment: {e}")
            raise

    def get_announcement_attachment(self, attachment_id: str) -> Optional[Dict]:
        """Fetch a single attachment metadata document by ID."""
        try:
            if self.db:
                doc = self.db.collection('announcement_attachments').document(attachment_id).get()
                if doc.exists:
                    data = doc.to_dict()
                    data['id'] = doc.id
                    return data
                return None
            if not hasattr(self, '_attachments_db'):
                self._attachments_db = {}
            return self._attachments_db.get(attachment_id)
        except Exception as e:
            print(f"Error fetching announcement attachment: {e}")
            return None

    def get_announcement_attachments(self, attachment_ids: list) -> list:
        """Fetch multiple attachment metadata documents by ID list."""
        results = []
        for aid in attachment_ids:
            doc = self.get_announcement_attachment(aid)
            if doc:
                results.append(doc)
        return results

    # ──────────────────────────────────────────────────────────────────────────
    # Application Plan Methods
    # ──────────────────────────────────────────────────────────────────────────

    def get_application_plans(self, student_id: str = None, status: str = None) -> List[Dict]:
        """Get application plans with optional filters."""
        try:
            if self.db:
                query = self.db.collection('application_plans')
                if student_id:
                    query = query.where('studentId', '==', student_id)
                if status:
                    query = query.where('status', '==', status)
                plans = []
                for doc in query.get():
                    d = doc.to_dict()
                    d['id'] = doc.id
                    plans.append(d)
                return plans
            # in-memory fallback
            if not hasattr(self, '_plans_db'):
                self._plans_db = {}
            plans = list(self._plans_db.values())
            if student_id:
                plans = [p for p in plans if p.get('studentId') == student_id]
            if status:
                plans = [p for p in plans if p.get('status') == status]
            return plans
        except Exception as e:
            print(f"Error getting application plans: {e}")
            return []

    def get_application_plan(self, plan_id: str) -> Optional[Dict]:
        """Get a single application plan by ID."""
        try:
            if self.db:
                doc = self.db.collection('application_plans').document(plan_id).get()
                if doc.exists:
                    d = doc.to_dict()
                    d['id'] = doc.id
                    return d
                return None
            if not hasattr(self, '_plans_db'):
                self._plans_db = {}
            return self._plans_db.get(plan_id)
        except Exception as e:
            print(f"Error getting application plan: {e}")
            return None

    def create_application_plan(self, plan: Dict) -> Dict:
        """Create a new application plan."""
        try:
            plan['createdAt'] = datetime.now().isoformat()
            plan['updatedAt'] = datetime.now().isoformat()
            if self.db:
                doc_ref = self.db.collection('application_plans').add(plan)
                plan['id'] = doc_ref[1].id
                return {'success': True, 'plan': plan}
            if not hasattr(self, '_plans_db'):
                self._plans_db = {}
            import uuid
            plan_id = str(uuid.uuid4())
            plan['id'] = plan_id
            self._plans_db[plan_id] = plan
            return {'success': True, 'plan': plan}
        except Exception as e:
            print(f"Error creating application plan: {e}")
            return {'success': False, 'error': str(e)}

    def update_application_plan(self, plan_id: str, update_data: Dict) -> Dict:
        """Update an application plan."""
        try:
            update_data['updatedAt'] = datetime.now().isoformat()
            if self.db:
                doc_ref = self.db.collection('application_plans').document(plan_id)
                if not doc_ref.get().exists:
                    return {'success': False, 'error': 'Plan not found'}
                doc_ref.update(update_data)
                updated = doc_ref.get().to_dict()
                updated['id'] = plan_id
                return {'success': True, 'plan': updated}
            if not hasattr(self, '_plans_db') or plan_id not in self._plans_db:
                return {'success': False, 'error': 'Plan not found'}
            self._plans_db[plan_id].update(update_data)
            return {'success': True, 'plan': self._plans_db[plan_id]}
        except Exception as e:
            print(f"Error updating application plan: {e}")
            return {'success': False, 'error': str(e)}

    def delete_application_plan(self, plan_id: str) -> Dict:
        """Delete an application plan."""
        try:
            if self.db:
                doc_ref = self.db.collection('application_plans').document(plan_id)
                if not doc_ref.get().exists:
                    return {'success': False, 'error': 'Plan not found'}
                doc_ref.delete()
                return {'success': True}
            if not hasattr(self, '_plans_db') or plan_id not in self._plans_db:
                return {'success': False, 'error': 'Plan not found'}
            del self._plans_db[plan_id]
            return {'success': True}
        except Exception as e:
            print(f"Error deleting application plan: {e}")
            return {'success': False, 'error': str(e)}

    # ──────────────────────────────────────────────────────────────────────────
    # HTE (Host Training Establishment) Extended Methods
    # ──────────────────────────────────────────────────────────────────────────

    def get_hte_profiles(self) -> List[Dict]:
        """Get all HTE profiles (richer than companies — includes slots/skills/requirements)."""
        try:
            if self.db:
                profiles = []
                for doc in self.db.collection('hte_profiles').get():
                    d = doc.to_dict()
                    d['id'] = doc.id
                    profiles.append(d)
                return profiles
            if not hasattr(self, '_hte_db'):
                self._hte_db = {}
            return list(self._hte_db.values())
        except Exception as e:
            print(f"Error getting HTE profiles: {e}")
            return []

    def get_hte_profile(self, hte_id: str) -> Optional[Dict]:
        """Get a single HTE profile."""
        try:
            if self.db:
                doc = self.db.collection('hte_profiles').document(hte_id).get()
                if doc.exists:
                    d = doc.to_dict()
                    d['id'] = doc.id
                    return d
                return None
            if not hasattr(self, '_hte_db'):
                self._hte_db = {}
            return self._hte_db.get(hte_id)
        except Exception as e:
            print(f"Error getting HTE profile: {e}")
            return None

    def create_hte_profile(self, hte: Dict) -> Dict:
        """Create a new HTE profile."""
        try:
            hte['createdAt'] = datetime.now().isoformat()
            hte['updatedAt'] = datetime.now().isoformat()
            if self.db:
                doc_ref = self.db.collection('hte_profiles').add(hte)
                hte['id'] = doc_ref[1].id
                return {'success': True, 'hte': hte}
            if not hasattr(self, '_hte_db'):
                self._hte_db = {}
            import uuid
            hte_id = str(uuid.uuid4())
            hte['id'] = hte_id
            self._hte_db[hte_id] = hte
            return {'success': True, 'hte': hte}
        except Exception as e:
            print(f"Error creating HTE profile: {e}")
            return {'success': False, 'error': str(e)}

    def update_hte_profile(self, hte_id: str, update_data: Dict) -> Dict:
        """Update an HTE profile."""
        try:
            update_data['updatedAt'] = datetime.now().isoformat()
            if self.db:
                doc_ref = self.db.collection('hte_profiles').document(hte_id)
                if not doc_ref.get().exists:
                    return {'success': False, 'error': 'HTE not found'}
                doc_ref.update(update_data)
                updated = doc_ref.get().to_dict()
                updated['id'] = hte_id
                return {'success': True, 'hte': updated}
            if not hasattr(self, '_hte_db') or hte_id not in self._hte_db:
                return {'success': False, 'error': 'HTE not found'}
            self._hte_db[hte_id].update(update_data)
            return {'success': True, 'hte': self._hte_db[hte_id]}
        except Exception as e:
            print(f"Error updating HTE profile: {e}")
            return {'success': False, 'error': str(e)}

    def delete_hte_profile(self, hte_id: str) -> Dict:
        """Delete an HTE profile."""
        try:
            if self.db:
                doc_ref = self.db.collection('hte_profiles').document(hte_id)
                if not doc_ref.get().exists:
                    return {'success': False, 'error': 'HTE not found'}
                doc_ref.delete()
                return {'success': True}
            if not hasattr(self, '_hte_db') or hte_id not in self._hte_db:
                return {'success': False, 'error': 'HTE not found'}
            del self._hte_db[hte_id]
            return {'success': True}
        except Exception as e:
            print(f"Error deleting HTE profile: {e}")
            return {'success': False, 'error': str(e)}

    # ──────────────────────────────────────────────────────────────────────────
    # Matching Rules Methods
    # ──────────────────────────────────────────────────────────────────────────

    def get_matching_rules(self) -> List[Dict]:
        """Get all matching/assignment rules."""
        try:
            if self.db:
                rules = []
                for doc in self.db.collection('matching_rules').get():
                    d = doc.to_dict()
                    d['id'] = doc.id
                    rules.append(d)
                # Sort by priority ascending
                rules.sort(key=lambda x: x.get('priority', 99))
                return rules
            if not hasattr(self, '_rules_match_db'):
                self._rules_match_db = {}
            return sorted(self._rules_match_db.values(), key=lambda x: x.get('priority', 99))
        except Exception as e:
            print(f"Error getting matching rules: {e}")
            return []

    def save_matching_rules(self, rules: List[Dict]) -> Dict:
        """Replace all matching rules with a new set."""
        try:
            if self.db:
                col_ref = self.db.collection('matching_rules')
                # Delete existing rules
                for doc in col_ref.get():
                    doc.reference.delete()
                # Write new rules
                for rule in rules:
                    rule.pop('id', None)
                    rule['updatedAt'] = datetime.now().isoformat()
                    col_ref.add(rule)
                return {'success': True}
            if not hasattr(self, '_rules_match_db'):
                self._rules_match_db = {}
            self._rules_match_db.clear()
            import uuid
            for rule in rules:
                rid = rule.get('id') or str(uuid.uuid4())
                rule['id'] = rid
                self._rules_match_db[rid] = rule
            return {'success': True}
        except Exception as e:
            print(f"Error saving matching rules: {e}")
            return {'success': False, 'error': str(e)}

    # ──────────────────────────────────────────────────────────────────────────
    # Auto-Matching Logic
    # ──────────────────────────────────────────────────────────────────────────

    def _auto_assign_supervisor(self, student_id: str, hte_id: str = None, hte: Dict = None) -> None:
        """
        Automatically assign a supervisor to a student based on the assigned HTE.
        Priority:
          1. HTE's supervisorId (pre-resolved during Excel upload) — use directly.
          2. HTE's supervisor name — search users by name.
        Overwrites any previously assigned supervisor so the HTE-linked account
        always wins.
        """
        student = self.get_user(student_id)
        if not student:
            return

        # Get HTE data if not provided
        if not hte:
            if hte_id:
                hte = self.get_hte_profile(hte_id)
                if not hte:
                    hte = self.get_company(hte_id)
            if not hte:
                print(f"[auto-supervisor] No HTE found for student {student_id}")
                return

        # ── 1. Use pre-resolved supervisorId from the HTE record ─────────────
        supervisor_id = (hte.get('supervisorId') or '').strip()
        if supervisor_id:
            supervisor = self.get_user(supervisor_id)
            if supervisor:
                print(f"[auto-supervisor] Using pre-linked supervisor '{supervisor.get('name')}' ({supervisor_id}) for student {student_id}")
                self.update_user(student_id, {
                    'supervisorId':   supervisor_id,
                    'supervisorName': supervisor.get('name', ''),
                })
                return
            else:
                print(f"[auto-supervisor] supervisorId '{supervisor_id}' from HTE not found in users, falling back to name search")

        # ── 2. Fall back to name-based search ────────────────────────────────
        # Skip if student already has a supervisor and HTE has no ID override
        if student.get('supervisorId') or student.get('supervisorName'):
            print(f"[auto-supervisor] Student {student_id} already has supervisor and HTE has no supervisorId — skipping")
            return

        supervisor_name = (hte.get('supervisor') or
                           hte.get('contactPerson') or
                           hte.get('supervisorName') or '').strip()

        if not supervisor_name:
            print(f"[auto-supervisor] No supervisor found in HTE '{hte.get('name')}' for student {student_id}")
            return

        supervisor = None
        try:
            if self.db:
                for doc in self.db.collection('users').where('role', '==', 'supervisor').get():
                    d = doc.to_dict()
                    d['id'] = doc.id
                    if d.get('name', '').strip().lower() == supervisor_name.strip().lower():
                        supervisor = d
                        break
            else:
                for u in (self.users_db or {}).values():
                    if u.get('role') == 'supervisor' and u.get('name', '').strip().lower() == supervisor_name.strip().lower():
                        supervisor = dict(u)
                        break
        except Exception as e:
            print(f"[auto-supervisor] Error finding supervisor by name: {e}")

        if supervisor:
            print(f"[auto-supervisor] Assigning HTE supervisor '{supervisor.get('name')}' to student {student_id} via name match")
            self.update_user(student_id, {
                'supervisorId':   supervisor.get('id'),
                'supervisorName': supervisor.get('name'),
            })
        else:
            print(f"[auto-supervisor] Supervisor '{supervisor_name}' not found in users for student {student_id}")

    def _auto_assign_adviser(self, student_id: str, hte_id: str = None) -> None:
        """
        Automatically assign an adviser to a student.
        Priority:
          1. HTE's adviserId (pre-resolved during Excel upload) — use directly.
          2. HTE's adviser name — search users by name.
          3. Load-balanced assignment when HTE has no adviser at all.
        Always overrides the student's adviser with the HTE-linked account
        when an adviserId is present.
        """
        student = self.get_user(student_id)
        if not student:
            return

        # Try to get adviser from the assigned HTE first
        hte_adviser_name = None
        hte_adviser_id = None
        if hte_id:
            hte = self.get_hte_profile(hte_id)
            if not hte:
                hte = self.get_company(hte_id)
            if hte:
                hte_adviser_name = hte.get('adviser') or hte.get('adviserName') or hte.get('assignedAdviser')
                hte_adviser_id = (hte.get('adviserId') or hte.get('assignedAdviserId') or '').strip()

                # If adviserId is missing, resolve by name across both collections
                if hte_adviser_name and not hte_adviser_id:
                    try:
                        hte_name_key = (hte.get('name') or '').strip().lower()
                        adv_key = hte_adviser_name.strip().lower()
                        all_u = self.get_all_users()
                        for u in all_u:
                            if (u.get('role') or '').lower() == 'adviser' and \
                               (u.get('name') or '').strip().lower() == adv_key:
                                hte_adviser_id = u.get('id', '')
                                # Persist so future calls don't need to resolve again
                                try:
                                    self.update_company(hte_id, {'adviserId': hte_adviser_id})
                                except Exception:
                                    pass
                                try:
                                    self.update_hte_profile(hte_id, {'adviserId': hte_adviser_id})
                                except Exception:
                                    pass
                                print(f"[auto-adviser] Resolved adviserId by name: '{hte_adviser_name}' → {hte_adviser_id}")
                                break
                    except Exception as resolve_err:
                        print(f"[auto-adviser] Name-resolve error: {resolve_err}")

        # ── 1. Use pre-resolved adviserId from the HTE record ────────────────
        if hte_adviser_id:
            adviser = self.get_user(hte_adviser_id)
            if adviser:
                print(f"[auto-adviser] Using pre-linked adviser '{adviser.get('name')}' ({hte_adviser_id}) for student {student_id}")
                self.update_user(student_id, {
                    'adviserId':   hte_adviser_id,
                    'adviserName': adviser.get('name', hte_adviser_name or ''),
                })
                return
            else:
                print(f"[auto-adviser] adviserId '{hte_adviser_id}' from HTE not found in users, falling back to name search")

        # ── 2. Use HTE's adviser name to search users ─────────────────────────
        if hte_adviser_name:
            adviser = None
            try:
                if self.db:
                    for doc in self.db.collection('users').where('role', '==', 'adviser').get():
                        d = doc.to_dict()
                        d['id'] = doc.id
                        if d.get('name', '').strip().lower() == hte_adviser_name.strip().lower():
                            adviser = d
                            break
                else:
                    for u in (self.users_db or {}).values():
                        if u.get('role') == 'adviser' and u.get('name', '').strip().lower() == hte_adviser_name.strip().lower():
                            adviser = dict(u)
                            break
            except Exception as e:
                print(f"[auto-adviser] Error finding adviser by name: {e}")

            if adviser:
                print(f"[auto-adviser] Assigning HTE adviser '{adviser.get('name')}' to student {student_id} (overrides any prior adviser)")
                self.update_user(student_id, {
                    'adviserId':   adviser.get('id', hte_adviser_id),
                    'adviserName': adviser.get('name', hte_adviser_name),
                })
                return
            else:
                print(f"[auto-adviser] HTE adviser '{hte_adviser_name}' not found in users, falling back to load-balancing")
        else:
            # HTE has no adviser — skip if student already has one assigned
            # (don't override a properly-assigned adviser with nothing)
            if student.get('adviserId') or student.get('adviserName'):
                print(f"[auto-adviser] Student {student_id} already has adviser and HTE has none — skipping")
                return

        # ── 3. Fallback: load-balanced adviser assignment ─────────────────────
        advisers: List[Dict] = []
        try:
            if self.db:
                for doc in self.db.collection('users').where('role', '==', 'adviser').get():
                    d = doc.to_dict()
                    d['id'] = doc.id
                    if (d.get('status') or 'active') == 'active':
                        advisers.append(d)
            else:
                for u in (self.users_db or {}).values():
                    if u.get('role') == 'adviser' and (u.get('status') or 'active') == 'active':
                        advisers.append(dict(u))
        except Exception as e:
            print(f"[auto-adviser] Error fetching advisers: {e}")
            return

        if not advisers:
            print("[auto-adviser] No active advisers found")
            return

        # Count how many students each adviser currently has
        load: Dict[str, int] = {a['id']: 0 for a in advisers}
        try:
            if self.db:
                for doc in self.db.collection('users').where('role', '==', 'student').get():
                    aid = doc.to_dict().get('adviserId')
                    if aid and aid in load:
                        load[aid] += 1
            else:
                for u in (self.users_db or {}).values():
                    if u.get('role') == 'student':
                        aid = u.get('adviserId')
                        if aid and aid in load:
                            load[aid] += 1
        except Exception as e:
            print(f"[auto-adviser] Error counting loads: {e}")

        # Pick the adviser with the minimum load
        best_adviser = min(advisers, key=lambda a: load.get(a['id'], 0))
        print(f"[auto-adviser] Assigning load-balanced adviser '{best_adviser.get('name')}' (load={load.get(best_adviser['id'], 0)}) to student {student_id}")

        self.update_user(student_id, {
            'adviserId':   best_adviser['id'],
            'adviserName': best_adviser.get('name', ''),
        })

    def auto_match_student_to_hte(self, plan: Dict) -> Optional[Dict]:
        """
        Match a student's internship plan to the best available HTE/company.

        Strategy (in order of priority):
        1.  Score structured hte_profiles against the plan using field matching.
        2.  For the 'companies' collection (partner companies added via web admin),
            any active company is a valid candidate — score based on content
            relevance, but guarantee at least score=1 for any active company
            so they always qualify.
        3.  If multiple candidates tie, prefer the one whose name best matches
            student keywords.
        4.  FALLBACK: if nothing matches via scoring (all empty fields, etc.),
            return the first active company as a guaranteed fallback so the
            student is always assigned.
        """
        try:
            # ── Build candidate pool ──────────────────────────────────────
            candidates = []
            seen_names = set()

            # hte_profiles first (rich structured data)
            for h in self.get_hte_profiles():
                h = dict(h)
                h['_source'] = 'hte_profiles'
                candidates.append(h)
                seen_names.add((h.get('name') or '').strip().lower())

            # partner companies (basic data, always valid candidates)
            for c in self.get_companies():
                name_key = (c.get('name') or '').strip().lower()
                if name_key in seen_names:
                    continue  # skip duplicate already in hte_profiles
                normalised = {
                    'id':              c.get('id', ''),
                    'name':            c.get('name', ''),
                    'location':        c.get('address', ''),
                    'address':         c.get('address', ''),
                    'status':          c.get('status', 'active'),
                    'description':     c.get('description', ''),
                    'requiredCourses': c.get('requiredCourses') or [],
                    'requiredSkills':  c.get('requiredSkills') or [],
                    'fieldOfWork':     c.get('fieldOfWork') or [],
                    'availableSlots':  c.get('availableSlots', 999),
                    'totalSlots':      c.get('totalSlots', 999),
                    '_source':         'companies',
                }
                candidates.append(normalised)
                seen_names.add(name_key)

            if not candidates:
                print("[auto-match] No candidates in hte_profiles or companies")
                return None

            print(f"[auto-match] Total candidates: {len(candidates)}")

            # ── Student profile ───────────────────────────────────────────
            student_course    = (plan.get('course') or '').strip().lower()
            student_skills    = [s.strip().lower() for s in (plan.get('skills') or []) if s.strip()]
            student_location  = (plan.get('preferredLocation') or '').strip().lower()
            student_interests = [i.strip().lower() for i in (plan.get('interests') or []) if i.strip()]

            has_any_content = bool(student_course or student_skills or student_interests)

            # ── Score each candidate ─────────────────────────────────────
            scored = []

            for hte in candidates:
                status = (hte.get('status') or 'active').strip().lower()
                if status not in ('active', ''):
                    print(f"[auto-match] Skipping '{hte.get('name')}' — status='{status}'")
                    continue

                source = hte.get('_source', 'hte_profiles')
                raw_slots = hte.get('availableSlots', None)
                raw_total = hte.get('totalSlots', None)
                try:
                    slots = int(raw_slots) if raw_slots is not None else 999
                except (TypeError, ValueError):
                    slots = 999
                try:
                    total = int(raw_total) if raw_total is not None else 999
                except (TypeError, ValueError):
                    total = 999
                # Skip only when totalSlots is explicitly set AND fully occupied
                # (availableSlots == 0 with totalSlots == 0 means unconfigured, not full)
                if source == 'hte_profiles' and total > 0 and slots <= 0:
                    print(f"[auto-match] Skipping '{hte.get('name')}' — no slots ({slots}/{total})")
                    continue
                score  = 0

                hte_name = (hte.get('name') or '').lower()
                hte_desc = (hte.get('description') or '').lower()
                hte_text = f"{hte_name} {hte_desc}"

                # ── Criterion 1: Course ──────────────────────────────────
                hte_courses = [x.strip().lower() for x in (hte.get('requiredCourses') or []) if x.strip()]
                if student_course:
                    if hte_courses:
                        if student_course in hte_courses:
                            score += 2  # exact match worth more
                    else:
                        words = [w for w in student_course.split() if len(w) >= 2]
                        if any(w in hte_text for w in words):
                            score += 1

                # ── Criterion 2: Skills ──────────────────────────────────
                hte_skills = [x.strip().lower() for x in (hte.get('requiredSkills') or []) if x.strip()]
                if student_skills:
                    if hte_skills:
                        matched_skills = 0
                        for s in student_skills:
                            s_words = [w for w in s.split() if len(w) >= 3]
                            for hs in hte_skills:
                                hs_words = [w for w in hs.split() if len(w) >= 3]
                                # Exact match or any word overlap
                                if s == hs or any(w in hs for w in s_words) or any(w in s for w in hs_words):
                                    matched_skills += 1
                                    break
                        if matched_skills > 0:
                            score += 2 + matched_skills  # more matched skills = higher score
                    else:
                        if any(s in hte_text for s in student_skills):
                            score += 1

                # ── Criterion 3: Location ────────────────────────────────
                hte_loc = (hte.get('location') or hte.get('address') or '').lower()
                if student_location and hte_loc:
                    if student_location in hte_loc or hte_loc in student_location:
                        score += 1
                    else:
                        lw = [w for w in student_location.split() if len(w) >= 3]
                        if lw and any(w in hte_loc for w in lw):
                            score += 1

                # ── Criterion 4: Interests / field of work ───────────────
                hte_fields = [x.strip().lower() for x in (hte.get('fieldOfWork') or []) if x.strip()]
                if student_interests:
                    if hte_fields:
                        if any(i in hte_fields for i in student_interests):
                            score += 2
                    else:
                        if any(i in hte_text for i in student_interests):
                            score += 1

                # ── Criterion 5: Slots ───────────────────────────────────
                if slots > 0:
                    score += 1

                # (Guaranteed minimum score removed — companies must earn a score
                #  via skill/course/interest matching like any other candidate.)

                # ── Name keyword bonus ───────────────────────────────────
                keywords = []
                if student_course:
                    keywords += [w for w in student_course.split() if len(w) >= 2]
                for sk in student_skills:
                    keywords += [w for w in sk.split() if len(w) >= 3]
                for it in student_interests:
                    keywords += [w for w in it.split() if len(w) >= 3]

                if keywords and any(kw in hte_name for kw in keywords):
                    score += 1

                print(f"[auto-match] '{hte.get('name')}' source={source} score={score}")
                scored.append((score, hte))

            if not scored:
                print("[auto-match] No active candidates after filtering")
                return None

            # Sort by score descending, then slots descending
            scored.sort(key=lambda x: (x[0], int(x[1].get('availableSlots', 999))), reverse=True)

            # Best match: must have meaningful content match (score > 1 means beyond just slots bonus)
            best_score, best_hte = scored[0]
            if best_score > 1:
                print(f"[auto-match] Winner: '{best_hte.get('name')}' score={best_score}")
                return best_hte

            # No meaningful skills/interests/course matched any HTE
            print(f"[auto-match] No meaningful skill match found (best score={best_score}) — returning None")
            return None

        except Exception as e:
            print(f"[auto-match] ERROR: {e}")
            import traceback
            traceback.print_exc()
            return None

    def ranked_hte_matches(self, plan: Dict) -> List[Dict]:
        """Return active HTE/company candidates ordered best-first."""
        best = self.auto_match_student_to_hte(plan)
        # auto_match_student_to_hte already picks a winner; rebuild a try-order
        # by re-running candidate collection so assignment can fall through.
        try:
            winner = best
            ordered = []
            seen = set()
            if winner and winner.get('id'):
                ordered.append(winner)
                seen.add(winner.get('id'))
            for h in self.get_hte_profiles():
                hid = h.get('id')
                if hid and hid not in seen:
                    status = (h.get('status') or 'active').strip().lower()
                    if status in ('active', ''):
                        ordered.append(h)
                        seen.add(hid)
            for c in self.get_companies():
                cid = c.get('id')
                if cid and cid not in seen:
                    status = (c.get('status') or 'active').strip().lower()
                    if status in ('active', ''):
                        ordered.append(c)
                        seen.add(cid)
            return ordered
        except Exception as e:
            print(f"[auto-match] ranked_hte_matches error: {e}")
            return [best] if best else []

    def auto_assign_plan(self, plan_id: str, plan: Dict, assigned_by: str = 'system') -> Dict:
        """Match then assign. Only assigns if there is a meaningful skill/course match.
        Does NOT fall through to unrelated HTEs when no match is found."""
        best = self.auto_match_student_to_hte(plan)
        if not best:
            return {'success': False, 'error': 'No matching HTE found for your skills and course'}
        hte_id = best.get('id')
        if not hte_id:
            return {'success': False, 'error': 'No matching HTE found'}
        result = self.assign_student_to_hte(plan_id, hte_id, assigned_by=assigned_by)
        if result.get('success'):
            return result
        return {'success': False, 'error': result.get('error', 'Could not assign to matched HTE')}

    def assign_student_to_hte(self, plan_id: str, hte_id: str, assigned_by: str = 'system') -> Dict:
        """
        Assign a student to an HTE or partner company:
        1. Try hte_profiles first; fall back to companies collection.
        2. Decrement availableSlots if the HTE tracks slots.
        3. Update the application plan with assignedHteId, status=assigned.
        4. Update the student's user record (companyId / companyName) so the
           rest of the app (check-in, profile) knows which company they're at.
        5. Return the updated plan.
        """
        try:
            # ── Resolve the HTE from either collection ────────────────────
            hte = self.get_hte_profile(hte_id)
            source = 'hte_profiles'
            if not hte:
                hte = self.get_company(hte_id)
                source = 'companies'
            if not hte:
                return {'success': False, 'error': 'HTE not found'}

            hte_name = hte.get('name', '')

            # ── Slot management (only when the HTE explicitly tracks slots) ─
            if source == 'hte_profiles' and 'availableSlots' in hte and hte.get('availableSlots') is not None:
                try:
                    slots = int(hte.get('availableSlots'))
                except (TypeError, ValueError):
                    slots = None
                if slots is not None:
                    if slots <= 0:
                        return {'success': False, 'error': 'No available slots in this HTE'}
                    slot_result = self.update_hte_profile(hte_id, {'availableSlots': slots - 1})
                    if not slot_result.get('success'):
                        return slot_result

                    # ── Also sync slot counts in the matching companies document ─
                    try:
                        cmp_name_key = (hte_name or '').strip().lower()
                        companies_list = self.get_companies() if cmp_name_key else []
                        for cmp in companies_list:
                            if (cmp.get('name') or '').strip().lower() == cmp_name_key:
                                cmp_id = cmp.get('id', '')
                                if not cmp_id:
                                    break
                                cmp_slots = cmp.get('availableSlots')
                                try:
                                    cmp_slots = int(cmp_slots) if cmp_slots is not None else 0
                                except (TypeError, ValueError):
                                    cmp_slots = 0
                                cmp_interns = cmp.get('internCount')
                                try:
                                    cmp_interns = int(cmp_interns) if cmp_interns is not None else 0
                                except (TypeError, ValueError):
                                    cmp_interns = 0
                                new_cmp_slots = max(0, cmp_slots - 1)
                                cmp_update = {
                                    'availableSlots': new_cmp_slots,
                                    'internCount': cmp_interns + 1,
                                }
                                if new_cmp_slots == 0:
                                    cmp_update['status'] = 'full'
                                self.update_company(cmp_id, cmp_update)
                                break
                    except Exception as cmp_sync_err:
                        print(f"[assign] Warning: companies slot sync failed: {cmp_sync_err}")
            # ── Capacity check for companies collection ───────────────────
            elif source == 'companies':
                capacity = hte.get('internCapacity') or hte.get('totalSlots') or 0
                try:
                    capacity = int(capacity)
                except (TypeError, ValueError):
                    capacity = 0
                if capacity > 0:
                    # Count current interns for this company
                    try:
                        occupied = 0
                        cmp_name = (hte.get('name') or '').strip().lower()
                        if self.db:
                            for doc in (self.db.collection('users')
                                        .where('role', '==', 'student').get()):
                                d = doc.to_dict()
                                if (d.get('companyId') == hte_id or
                                        (d.get('company') or '').strip().lower() == cmp_name):
                                    occupied += 1
                        else:
                            for u in (self.users_db or {}).values():
                                if u.get('role') == 'student' and (
                                        u.get('companyId') == hte_id or
                                        (u.get('company') or '').strip().lower() == cmp_name):
                                    occupied += 1
                        if occupied >= capacity:
                            return {'success': False, 'error': f'No available slots — {hte_name} is at full capacity ({capacity})'}
                        # Update available slots after successful assignment (done below)
                        new_available = max(0, capacity - occupied - 1)
                        new_status = 'full' if new_available == 0 else 'active'
                        self.update_company(hte_id, {
                            'availableSlots': new_available,
                            'status': new_status,
                        })
                    except Exception as slot_err:
                        print(f"[assign] Warning: company capacity check failed: {slot_err}")

            # ── Update the application plan ───────────────────────────────
            plan_update = {
                'status': 'assigned',
                'assignedHteId': hte_id,
                'assignedHteName': hte_name,
                'assignedAt': datetime.now().isoformat(),
                'assignedBy': assigned_by,
            }

            # ── Add match metadata to plan document ─────────────────────
            hte_required_skills = hte.get('requiredSkills') or []
            supervisor_name_val = hte.get('supervisor') or hte.get('supervisorName') or ''
            supervisor_id_val   = hte.get('supervisorId') or ''
            adviser_name_val    = hte.get('adviser') or hte.get('adviserName') or ''
            adviser_id_val      = hte.get('adviserId') or ''

            # ── Fallback: resolve IDs by name if missing ──────────────────
            if supervisor_name_val and not supervisor_id_val:
                try:
                    all_u = self.get_all_users()
                    sup_key = supervisor_name_val.strip().lower()
                    for u in all_u:
                        if (u.get('role') or '').lower() == 'supervisor' and \
                           (u.get('name') or '').strip().lower() == sup_key:
                            supervisor_id_val = u.get('id', '')
                            break
                    if supervisor_id_val:
                        print(f"[assign] Resolved supervisorId by name: '{supervisor_name_val}' → {supervisor_id_val}")
                except Exception:
                    pass

            if adviser_name_val and not adviser_id_val:
                try:
                    all_u = self.get_all_users()
                    adv_key = adviser_name_val.strip().lower()
                    for u in all_u:
                        if (u.get('role') or '').lower() == 'adviser' and \
                           (u.get('name') or '').strip().lower() == adv_key:
                            adviser_id_val = u.get('id', '')
                            break
                    if adviser_id_val:
                        print(f"[assign] Resolved adviserId by name: '{adviser_name_val}' → {adviser_id_val}")
                        # Also persist the resolved ID back to the company/HTE record
                        try:
                            if source == 'companies':
                                self.update_company(hte_id, {'adviserId': adviser_id_val, 'adviserName': adviser_name_val})
                            else:
                                self.update_hte_profile(hte_id, {'adviserId': adviser_id_val})
                        except Exception:
                            pass
                except Exception:
                    pass

            # Fetch the plan to get the student's skills for score calculation
            existing_plan = self.get_application_plan(plan_id) or {}
            plan_skills = [s.strip().lower() for s in (existing_plan.get('skills') or []) if s.strip()]
            hte_skills_lower = [s.strip().lower() for s in hte_required_skills if s.strip()]
            matched_skills_count = sum(1 for s in plan_skills if s in hte_skills_lower)
            match_score = round((matched_skills_count / max(len(hte_required_skills), 1)) * 100)

            plan_update['matchScore'] = match_score
            plan_update['assignedHteSkills'] = hte_required_skills
            plan_update['supervisorName'] = supervisor_name_val
            plan_update['supervisorId']   = supervisor_id_val
            plan_update['adviserName'] = adviser_name_val
            plan_update['adviserId']   = adviser_id_val
            plan_result = self.update_application_plan(plan_id, plan_update)
            if not plan_result.get('success'):
                return plan_result

            updated_plan = plan_result['plan']

            # ── Sync company assignment to the student's user record ───────
            student_id = updated_plan.get('studentId', '')
            if student_id:
                try:
                    self.update_user(student_id, {
                        'companyId':   hte_id,
                        'companyName': hte_name,
                        'company':     hte_name,
                    })
                except Exception as e:
                    # Non-fatal: plan is already assigned; log and continue
                    print(f"[assign] Warning: could not update user companyId: {e}")

            # ── Auto-assign a supervisor (use HTE's supervisor if available) ─
            if student_id:
                try:
                    self._auto_assign_supervisor(student_id, hte_id=hte_id, hte=hte)
                except Exception as se:
                    print(f"[assign] Warning: auto supervisor assignment failed: {se}")

            # ── Auto-assign an adviser (use HTE's adviser if available, otherwise load-balanced) ─
            if student_id:
                try:
                    self._auto_assign_adviser(student_id, hte_id=hte_id)
                except Exception as ae:
                    print(f"[assign] Warning: auto adviser assignment failed: {ae}")

            return {'success': True, 'plan': updated_plan, 'hte': hte}
        except Exception as e:
            print(f"Error assigning student to HTE: {e}")
            return {'success': False, 'error': str(e)}

    # ──────────────────────────────────────────────────────────────────────────
    # Plan Template Methods  (coordinator-created internship plan templates)
    # ──────────────────────────────────────────────────────────────────────────

    def get_plan_templates(self) -> List[Dict]:
        """Get all coordinator-created plan templates."""
        try:
            if self.db:
                templates = []
                for doc in self.db.collection('plan_templates').order_by(
                    'createdAt', direction='DESCENDING' if False else 'ASCENDING'
                ).get():
                    d = doc.to_dict()
                    d['id'] = doc.id
                    templates.append(d)
                return templates
            if not hasattr(self, '_plan_templates_db'):
                self._plan_templates_db = {}
            return sorted(self._plan_templates_db.values(),
                          key=lambda x: x.get('createdAt', ''))
        except Exception as e:
            # Fallback without ordering if index missing
            try:
                if self.db:
                    templates = []
                    for doc in self.db.collection('plan_templates').get():
                        d = doc.to_dict()
                        d['id'] = doc.id
                        templates.append(d)
                    return templates
            except Exception:
                pass
            print(f"Error getting plan templates: {e}")
            return []

    def get_plan_template(self, template_id: str) -> Optional[Dict]:
        """Get a single plan template by ID."""
        try:
            if self.db:
                doc = self.db.collection('plan_templates').document(template_id).get()
                if doc.exists:
                    d = doc.to_dict()
                    d['id'] = doc.id
                    return d
                return None
            if not hasattr(self, '_plan_templates_db'):
                self._plan_templates_db = {}
            return self._plan_templates_db.get(template_id)
        except Exception as e:
            print(f"Error getting plan template: {e}")
            return None

    def create_plan_template(self, template: Dict) -> Dict:
        """Create a new plan template."""
        try:
            template['createdAt'] = datetime.now().isoformat()
            template['updatedAt'] = datetime.now().isoformat()
            if self.db:
                doc_ref = self.db.collection('plan_templates').add(template)
                template['id'] = doc_ref[1].id
                return {'success': True, 'template': template}
            if not hasattr(self, '_plan_templates_db'):
                self._plan_templates_db = {}
            import uuid
            tid = str(uuid.uuid4())
            template['id'] = tid
            self._plan_templates_db[tid] = template
            return {'success': True, 'template': template}
        except Exception as e:
            print(f"Error creating plan template: {e}")
            return {'success': False, 'error': str(e)}

    def update_plan_template(self, template_id: str, update_data: Dict) -> Dict:
        """Update a plan template."""
        try:
            update_data['updatedAt'] = datetime.now().isoformat()
            if self.db:
                doc_ref = self.db.collection('plan_templates').document(template_id)
                if not doc_ref.get().exists:
                    return {'success': False, 'error': 'Template not found'}
                doc_ref.update(update_data)
                updated = doc_ref.get().to_dict()
                updated['id'] = template_id
                return {'success': True, 'template': updated}
            if not hasattr(self, '_plan_templates_db') or template_id not in self._plan_templates_db:
                return {'success': False, 'error': 'Template not found'}
            self._plan_templates_db[template_id].update(update_data)
            return {'success': True, 'template': self._plan_templates_db[template_id]}
        except Exception as e:
            print(f"Error updating plan template: {e}")
            return {'success': False, 'error': str(e)}

    def delete_plan_template(self, template_id: str) -> Dict:
        """Delete a plan template."""
        try:
            if self.db:
                doc_ref = self.db.collection('plan_templates').document(template_id)
                if not doc_ref.get().exists:
                    return {'success': False, 'error': 'Template not found'}
                doc_ref.delete()
                return {'success': True}
            if not hasattr(self, '_plan_templates_db') or template_id not in self._plan_templates_db:
                return {'success': False, 'error': 'Template not found'}
            del self._plan_templates_db[template_id]
            return {'success': True}
        except Exception as e:
            print(f"Error deleting plan template: {e}")
            return {'success': False, 'error': str(e)}
