"""Shared OTP generation/verification helpers for the two "Forgot Password"
flows: Employee Portal (routes/portal.py, backed by staff_password_resets)
and Admin (routes/auth.py, backed by user_password_resets). Both tables
share the same shape (see database.init_portal_password_reset_schema/
init_admin_password_reset_schema) so the logic here is generic over which
table/owner-column to use.

OTPs are always: 6 digits, generated via `secrets` (never `random`), stored
only as a sha256 hash (never the raw code), single-use, and time-limited.
The raw OTP itself is never logged anywhere, at any point — the only place
it ever exists in plaintext is the one email sent to the user."""
import hashlib
import secrets
from datetime import datetime, timedelta

from flask import current_app
from flask_mail import Message

from database import execute_query, execute_query_one
from extensions import mail

OTP_TTL_MINUTES = 10
RESEND_COOLDOWN_SECONDS = 60

SENT = 'sent'
NOT_CONFIGURED = 'not_configured'
FAILED = 'failed'


def generate_otp() -> str:
    """A genuinely random 6-digit numeric code, zero-padded (e.g. '004821')."""
    return f"{secrets.randbelow(1_000_000):06d}"


def hash_otp(otp: str) -> str:
    return hashlib.sha256(otp.encode('utf-8')).hexdigest()


def seconds_until_resend_allowed(table: str, owner_column: str, owner_id: str,
                                  cooldown: int = RESEND_COOLDOWN_SECONDS) -> int:
    """0 if a new OTP can be requested right now for this owner; otherwise
    the number of whole seconds still left to wait — checked against the
    most recent request regardless of whether it was ever used, so rapid
    repeat clicks on "Resend" can't spam the inbox (or an SMTP provider's
    rate limits)."""
    row = execute_query_one(
        f"SELECT created_at FROM {table} WHERE {owner_column} = %s ORDER BY created_at DESC LIMIT 1",
        (owner_id,))
    if not row:
        return 0
    elapsed = (datetime.now() - row['created_at']).total_seconds()
    remaining = cooldown - elapsed
    return max(0, int(remaining) + (1 if remaining % 1 else 0))


def create_reset_request(table: str, owner_column: str, owner_id: str) -> str:
    """Insert a new reset row for owner_id (a staff_id or user_id, per
    `table`) and return the plaintext OTP to email. Does not invalidate any
    still-pending prior request — an old one simply won't match once its
    own otp_hash is checked, and it will separately no longer verify once
    expired. Callers must check seconds_until_resend_allowed() first."""
    otp = generate_otp()
    expires_at = datetime.now() + timedelta(minutes=OTP_TTL_MINUTES)
    execute_query(
        f"INSERT INTO {table} ({owner_column}, otp_hash, expires_at) VALUES (%s, %s, %s)",
        (owner_id, hash_otp(otp), expires_at)
    )
    return otp


def verify_and_consume_otp(table: str, owner_column: str, owner_id: str, otp: str) -> bool:
    """True and marks the row used if `otp` matches a still-valid (unused,
    unexpired) reset request for this owner. False otherwise — including a
    correct code that's already expired or already been used once."""
    otp_hash = hash_otp((otp or '').strip())
    row = execute_query_one(f"""
        SELECT id FROM {table}
        WHERE {owner_column} = %s AND otp_hash = %s AND used_at IS NULL AND expires_at > CURRENT_TIMESTAMP
        ORDER BY created_at DESC LIMIT 1
    """, (owner_id, otp_hash))
    if not row:
        return False
    execute_query(f"UPDATE {table} SET used_at = CURRENT_TIMESTAMP WHERE id = %s", (row['id'],))
    return True


def send_otp_email(to_email: str, otp: str, purpose: str) -> tuple:
    """Send the OTP by real SMTP (Flask-Mail, configured from SMTP_* env
    vars in app.py — MAIL_DEFAULT_SENDER is the configured admin/SN15 mail
    account; Message() below deliberately doesn't override `sender`, so
    Flask-Mail always sends from that one address). Returns
    (status, detail): status is one of SENT / NOT_CONFIGURED / FAILED;
    detail is a short, user-safe reason (never a credential, stack trace,
    or the OTP itself) suitable for a flash message on SMTP auth/connection
    failures. Never raises, and never logs the OTP under any circumstance."""
    if not current_app.config.get('MAIL_SERVER'):
        current_app.logger.warning(f"SMTP not configured — cannot send OTP email to {to_email} ({purpose}).")
        return NOT_CONFIGURED, 'Email delivery is not configured on this server.'
    try:
        msg = Message(
            subject="Password Reset Code",
            recipients=[to_email],
            body=(f"Your password reset code is: {otp}\n\n"
                  f"This code expires in {OTP_TTL_MINUTES} minutes and can only be used once. "
                  f"If you didn't request this, you can safely ignore this email.")
        )
        mail.send(msg)
        return SENT, None
    except Exception as e:
        # Classify by exception type only — the message text of an SMTP
        # exception can itself embed the username/password in some
        # smtplib versions, so it's logged by type/repr-free summary only,
        # never verbatim, and never shown to the user.
        import smtplib
        import socket
        if isinstance(e, smtplib.SMTPAuthenticationError):
            reason = 'SMTP authentication failed — check SMTP_USERNAME/SMTP_PASSWORD.'
        elif isinstance(e, (smtplib.SMTPConnectError, smtplib.SMTPServerDisconnected, socket.gaierror, socket.timeout, ConnectionRefusedError)):
            reason = 'Could not connect to the SMTP server — check SMTP_SERVER/SMTP_PORT and network access.'
        elif isinstance(e, smtplib.SMTPRecipientsRefused):
            reason = 'The mail server rejected the recipient address.'
        else:
            reason = 'The mail server rejected the request.'
        current_app.logger.error(f"Failed to send OTP email to {to_email} ({purpose}): {type(e).__name__}")
        return FAILED, reason


def send_password_changed_email(to_email: str, purpose: str) -> tuple:
    """Part 5 — confirmation email sent after a password change actually
    succeeds (self-service reset via OTP, admin-set from Employee Accounts,
    or the admin's own Account Settings change). Reuses the exact same
    Flask-Mail Message()/mail.send() call as send_otp_email — no second
    email system. Deliberately best-effort: the caller must NOT let a
    FAILED/NOT_CONFIGURED result block or undo the password change that
    already happened — this is purely a notification, logged on failure so
    it isn't silently lost, never a precondition for the reset itself."""
    changed_at = datetime.now().strftime('%b %d, %Y at %I:%M %p').replace(' 0', ' ')
    if not current_app.config.get('MAIL_SERVER'):
        current_app.logger.warning(f"SMTP not configured — could not send password-changed confirmation to {to_email} ({purpose}).")
        return NOT_CONFIGURED, None
    try:
        msg = Message(
            subject="Your Password Was Changed",
            recipients=[to_email],
            body=(f"This is a confirmation that your {purpose} password was changed on {changed_at}.\n\n"
                  f"If you did not make this change, please contact your administrator immediately.")
        )
        mail.send(msg)
        return SENT, None
    except Exception as e:
        current_app.logger.error(f"Failed to send password-changed confirmation to {to_email} ({purpose}): {type(e).__name__}")
        return FAILED, None


def send_auto_migrated_password_email(to_email: str, new_password: str, reset_url: str, purpose: str) -> tuple:
    """One-time legacy-password migration notice (migrate_legacy_passwords.py)
    — unlike send_password_changed_email above, this DOES include the new
    plaintext password, since the whole point is to hand the employee a
    working credential after their old one was auto-replaced with no
    admin-initiated reset to tell them about otherwise. Deliberately
    best-effort, same as every other email here: a NOT_CONFIGURED/FAILED
    result must never block or undo the migration itself — the admin can
    still hand out the new password manually via Employee Accounts' Current
    Password view either way."""
    if not current_app.config.get('MAIL_SERVER'):
        current_app.logger.warning(f"SMTP not configured — could not send auto-migration notice to {to_email} ({purpose}).")
        return NOT_CONFIGURED, None
    try:
        msg = Message(
            subject="Your Employee Portal Password Was Updated",
            recipients=[to_email],
            body=(f"As part of a system update to your {purpose} account, your password has been reset.\n\n"
                  f"Your new password is: {new_password}\n\n"
                  f"You can sign in with it now, or set your own password at any time here:\n{reset_url}\n\n"
                  f"If you have any questions, please contact your administrator.")
        )
        mail.send(msg)
        return SENT, None
    except Exception as e:
        current_app.logger.error(f"Failed to send auto-migration notice to {to_email} ({purpose}): {type(e).__name__}")
        return FAILED, None

