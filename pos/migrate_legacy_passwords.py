"""One-time migration: every employee still on the old one-way-hashed
Employee Portal password (staff.password_hash, pre-dating the reversible
encryption change — see password_vault.py) gets a new auto-generated
password, stored the new way (staff.password_encrypted), so Employee
Accounts can show a real, viewable Current Password for every employee with
no manual per-employee admin reset needed.

A one-way hash cannot be decrypted under any circumstances — there is no way
to recover an employee's actual old password, so "make it viewable" here
necessarily means "replace it with a new one," functionally the same as an
admin resetting it, just done once for every legacy account in a single run.

Does NOT touch: the encryption mechanism itself, admin's own password
storage (users.password_hash), Case A employees with no password at all, or
the Staff module.

Usage (from pos/, with the venv active):
    python migrate_legacy_passwords.py          # dry run — lists who WOULD be migrated
    python migrate_legacy_passwords.py --apply  # actually performs the migration

Safe to re-run: only ever touches staff rows that still have password_hash
set and password_encrypted NULL, so once a row is migrated it is never
touched again — this script should never have real work to do after its
first successful --apply run.
"""
import sys

from app import create_app
from database import execute_query, record_audit_log
from password_vault import encrypt_password, generate_strong_password
from otp_utils import send_auto_migrated_password_email


def _legacy_rows():
    return execute_query("""
        SELECT id, email, first_name, last_name, password_hash
        FROM staff
        WHERE password_hash IS NOT NULL AND password_encrypted IS NULL
        ORDER BY employee_id
    """, fetch=True) or []


def migrate(apply: bool, reset_url: str):
    rows = _legacy_rows()
    if not rows:
        print("No legacy-hashed employees found — nothing to migrate.")
        return

    print(f"Found {len(rows)} employee(s) still on the old hashed password scheme:")
    for r in rows:
        print(f"  - {r['first_name']} {r['last_name']} <{r['email']}>")

    if not apply:
        print("\nDry run only — no changes made. Re-run with --apply to perform the migration.")
        return

    print("\nApplying migration...")
    for r in rows:
        staff_id = r['id']
        email = r['email']

        # Backup the pre-migration hash before it's overwritten (a true hash
        # can never be decrypted back into a password, but the row is kept
        # for the record) — the destructive step (clearing password_hash on
        # staff) never runs without this having been written first.
        execute_query(
            "INSERT INTO staff_password_migration_backups (staff_id, old_password_hash) VALUES (%s, %s)",
            (staff_id, r['password_hash']))

        new_password = generate_strong_password()
        execute_query(
            "UPDATE staff SET password_hash = NULL, password_encrypted = %s, updated_at = CURRENT_TIMESTAMP WHERE id = %s",
            (encrypt_password(new_password), staff_id))

        # System-initiated, not attributed to any admin — actor_user_id is
        # deliberately None so this is distinguishable in audit_logs from
        # both an admin-driven reset (employee_portal.password_changed) and
        # an employee's own OTP self-reset (employee_portal.password_reset_self).
        record_audit_log(
            actor_user_id=None, actor_api_key_id=None,
            action='employee_portal.password_auto_migrated',
            target_type='staff', target_id=staff_id,
            route=None, method=None, status_code=None,
            ip_address=None, user_agent=None,
            success=True,
            metadata={'employee_email': email, 'trigger': 'system_migration',
                      'script': 'migrate_legacy_passwords.py'},
        )

        status, _ = send_auto_migrated_password_email(email, new_password, reset_url, 'Employee Portal')
        print(f"  - {email}: migrated (email {status})")

    print(f"\nDone — migrated {len(rows)} employee(s).")


if __name__ == '__main__':
    import os
    from flask import url_for

    app = create_app()
    # test_request_context (rather than a bare app_context) so url_for(...,
    # _external=True) can build a full URL without needing SERVER_NAME
    # configured globally — base_url defaults to the same host GOOGLE_REDIRECT_URI
    # already points at for local dev; override with APP_BASE_URL in .env for
    # a real deployment.
    base_url = os.getenv('APP_BASE_URL', 'http://localhost:5000')
    with app.test_request_context(base_url=base_url):
        apply = '--apply' in sys.argv
        reset_url = url_for('portal.forgot_password', _external=True)
        migrate(apply=apply, reset_url=reset_url)

