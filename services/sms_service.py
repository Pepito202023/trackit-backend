"""
TrackIt — SMS Service
Sends SMS notifications via Semaphore (semaphore.co — Philippine SMS gateway).

Configuration (set in environment variables or backend/.env):
  SEMAPHORE_API_KEY      Your Semaphore API key
  SEMAPHORE_SENDER_NAME  Alphanumeric sender name, max 11 chars (default: TrackIt)

Semaphore API reference: https://semaphore.co/docs
"""

import os
import re
import requests
from pathlib import Path

SEMAPHORE_API_URL = 'https://api.semaphore.co/api/v4/messages'
_PH_NUMBER_RE = re.compile(r'^(\+63|0)9\d{9}$')

_last_sms_error = None


def _ensure_dotenv():
    try:
        from dotenv import load_dotenv
        env_path = Path(__file__).resolve().parent.parent / '.env'
        if not env_path.exists():
            env_path = Path(__file__).resolve().parent / '.env'
        load_dotenv(env_path, override=True)
    except ImportError:
        pass


def last_sms_error():
    return _last_sms_error


def _set_sms_error(msg: str):
    global _last_sms_error
    _last_sms_error = msg
    print(f"[SMS] {msg}")


def _get_sms_config():
    """Read SMS credentials from environment at call time (never at import time)."""
    _ensure_dotenv()
    api_key = (os.environ.get('SEMAPHORE_API_KEY') or '').strip()
    sender_name = (os.environ.get('SEMAPHORE_SENDER_NAME') or 'TrackIt').strip()
    return api_key, sender_name


def validate_ph_number(number: str) -> bool:
    """Return True if number matches the Philippine mobile format: 09XXXXXXXXX or +639XXXXXXXXX."""
    if not number:
        return False
    return bool(_PH_NUMBER_RE.match(number.strip()))


def normalize_ph_number(number: str) -> str:
    """Convert 09XXXXXXXXX to +639XXXXXXXXX; leave +639... unchanged."""
    n = (number or '').strip()
    if n.startswith('0'):
        return '+63' + n[1:]
    return n


def send_sms(to: str, message: str):
    """
    Send an SMS via Semaphore.

    Returns:
        (True, None)           on success
        (False, error_string)  on failure
    """
    global _last_sms_error

    if not validate_ph_number(to):
        msg = f'Invalid Philippine mobile number: {to!r}'
        _set_sms_error(msg)
        return False, msg

    api_key, sender_name = _get_sms_config()

    if not api_key:
        msg = 'SMS not configured — set SEMAPHORE_API_KEY in backend/.env'
        _set_sms_error(msg)
        return False, msg

    normalized = normalize_ph_number(to)

    try:
        resp = requests.post(
            SEMAPHORE_API_URL,
            data={
                'apikey': api_key,
                'number': normalized,
                'message': message,
                'sendername': sender_name,
            },
            timeout=15,
        )
    except requests.RequestException as e:
        msg = f'SMS request failed: {type(e).__name__}: {e}'
        _set_sms_error(msg)
        return False, msg

    if resp.status_code in (200, 201):
        _last_sms_error = None
        print(f"[SMS] [OK] Sent to {normalized}")
        return True, None

    msg = f'Semaphore API error {resp.status_code}: {resp.text[:200]}'
    _set_sms_error(msg)
    return False, msg


def build_account_sms(name: str, role: str, id_number: str, email: str) -> str:
    """
    Build the standard account-creation SMS message.

    Args:
        name:      Full name of the new user
        role:      User role (title-cased in the message, e.g. "Student", "Adviser")
        id_number: ID number, shown as "N/A" when blank
        email:     Email address

    Returns:
        The formatted SMS string.
    """
    role_label = (role or 'User').strip().title()
    id_display = (id_number or '').strip() or 'N/A'
    return (
        "TRACK-IT ACCOUNT NOTIFICATION\n\n"
        f"Hello {name}!\n\n"
        "Your Track-It account has been successfully created.\n\n"
        f"Role: {role_label}\n"
        f"ID Number: {id_display}\n"
        f"Email: {email}\n\n"
        "Please check your registered email for your account activation "
        "and password setup instructions.\n\n"
        "Welcome to Track-It!"
    )
