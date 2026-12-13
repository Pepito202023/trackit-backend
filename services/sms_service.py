"""
TrackIt — SMS Service
Sends SMS notifications via PhilSMS (philsms.com — Philippine SMS gateway).

Configuration (set in environment variables or backend/.env):
  PHILSMS_API_TOKEN    Your PhilSMS API token (Bearer token from your dashboard)
  PHILSMS_SENDER_ID    Alphanumeric sender ID, max 11 chars (default: TrackIt)

PhilSMS API reference: https://app.philsms.com/developers/documentation
"""

import os
import re
import requests
from pathlib import Path

PHILSMS_API_URL = 'https://app.philsms.com/api/v3/sms/send'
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
    api_token = (os.environ.get('PHILSMS_API_TOKEN') or '').strip()
    sender_id = (os.environ.get('PHILSMS_SENDER_ID') or 'TrackIt').strip()
    return api_token, sender_id


def validate_ph_number(number: str) -> bool:
    """Return True if number matches the Philippine mobile format: 09XXXXXXXXX or +639XXXXXXXXX."""
    if not number:
        return False
    return bool(_PH_NUMBER_RE.match(number.strip()))


def normalize_ph_number(number: str) -> str:
    """Convert 09XXXXXXXXX to 639XXXXXXXXX (PhilSMS format); leave 639... unchanged."""
    n = (number or '').strip()
    if n.startswith('+63'):
        return n[1:]   # strip leading +, keep 63...
    if n.startswith('0'):
        return '63' + n[1:]
    return n


def send_sms(to: str, message: str):
    """
    Send an SMS via PhilSMS.

    Returns:
        (True, None)           on success
        (False, error_string)  on failure
    """
    global _last_sms_error

    if not validate_ph_number(to):
        msg = f'Invalid Philippine mobile number: {to!r}'
        _set_sms_error(msg)
        return False, msg

    api_token, sender_id = _get_sms_config()

    if not api_token:
        # Simulate mode — no API token set, log the message instead of sending.
        # Useful for demos and testing without a real SMS provider.
        # To send real SMS, set PHILSMS_API_TOKEN in backend/.env or Render environment.
        normalized = normalize_ph_number(to)
        print(f"[SMS] [SIMULATE] To: {normalized}")
        print(f"[SMS] [SIMULATE] Message:\n{message}")
        _last_sms_error = None
        return True, None

    normalized = normalize_ph_number(to)

    try:
        resp = requests.post(
            PHILSMS_API_URL,
            headers={
                'Authorization': f'Bearer {api_token}',
                'Content-Type': 'application/json',
                'Accept': 'application/json',
            },
            json={
                'recipient': normalized,
                'sender_id': sender_id,
                'type': 'plain',
                'message': message,
            },
            timeout=15,
        )
    except requests.RequestException as e:
        msg = f'SMS request failed: {type(e).__name__}: {e}'
        _set_sms_error(msg)
        return False, msg

    if resp.status_code in (200, 201):
        try:
            body = resp.json()
            if body.get('status') == 'success':
                _last_sms_error = None
                print(f"[SMS] [OK] Sent to {normalized}")
                return True, None
            # PhilSMS returned 200 but with an error status in the body
            err = body.get('message', resp.text[:200])
            msg = f'PhilSMS error: {err}'
        except ValueError:
            # Non-JSON 200 — treat as success
            _last_sms_error = None
            print(f"[SMS] [OK] Sent to {normalized}")
            return True, None
        _set_sms_error(msg)
        return False, msg

    msg = f'PhilSMS API error {resp.status_code}: {resp.text[:200]}'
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
