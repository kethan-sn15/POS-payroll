"""Ensures a users row exists for the given test email and is promoted to
the 'manager' role — a real non-admin identity that (unlike the DB's
default 'worker' role) still has payroll.view and every other permission
except users.* (see security.py's role_permission_codes), which is what
makes it useful for testing "logged in, payroll-permitted, but not admin"
behavior such as the Date/Time Simulator's admin-only gate.

Usage: python ensure_manager_user.py <email>
"""
import sys
import os

POS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', '..', 'pos')
sys.path.insert(0, POS_DIR)
os.chdir(POS_DIR)

import app as appmod


def ensure_manager(email):
    flask_app = appmod.create_app()
    with flask_app.app_context():
        from database import execute_query, execute_query_one, upsert_user_from_session
        upsert_user_from_session(email, None, None)
        execute_query("UPDATE users SET role = 'manager' WHERE email = %s", (email,))


if __name__ == '__main__':
    if len(sys.argv) != 2:
        print('Usage: python ensure_manager_user.py <email>', file=sys.stderr)
        sys.exit(1)
    ensure_manager(sys.argv[1])
