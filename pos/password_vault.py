"""Reversible encryption for Employee Portal passwords ONLY (staff.password_
encrypted) — a deliberate policy reversal from one-way hashing so an admin
can view an employee's real current password on demand (see
templates/payroll/employee_accounts.html and routes/payroll.py's
employee_accounts_reveal_password). Admin's own login password
(users.password_hash, routes/auth.py) is completely untouched by this
module and remains hashed, one-way, never viewable.

The key lives ONLY in the PASSWORD_ENCRYPTION_KEY env var (.env) — never
hardcoded, never sent to the frontend, never logged. Generate one with:
    python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
"""
import os
import secrets
from typing import Optional

from cryptography.fernet import Fernet, InvalidToken

_PASSWORD_CHARS = 'ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz23456789!@#$%'


def generate_strong_password(length: int = 14) -> str:
    """A genuinely random password (via `secrets`, never `random`) — used by
    migrate_legacy_passwords.py to auto-generate a replacement for every
    employee still on the old hashed scheme. Same alphabet (no ambiguous
    0/O/1/l/I) as the admin-facing Generate button in Employee Accounts."""
    return ''.join(secrets.choice(_PASSWORD_CHARS) for _ in range(length))


def _cipher() -> Fernet:
    key = os.getenv('PASSWORD_ENCRYPTION_KEY')
    if not key:
        raise RuntimeError(
            'PASSWORD_ENCRYPTION_KEY is not set. Generate one with '
            '`python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"` '
            'and set it in .env.')
    return Fernet(key.encode('utf-8'))


def encrypt_password(plain_password: str) -> str:
    """Encrypt a plaintext password for storage in staff.password_encrypted."""
    return _cipher().encrypt(plain_password.encode('utf-8')).decode('utf-8')


def decrypt_password(token: str) -> Optional[str]:
    """Decrypt a staff.password_encrypted value. Returns None (never raises)
    on a corrupt/foreign token or a wrong/rotated key, so callers can show a
    graceful "not viewable" state instead of a 500."""
    if not token:
        return None
    try:
        return _cipher().decrypt(token.encode('utf-8')).decode('utf-8')
    except (InvalidToken, ValueError):
        return None

