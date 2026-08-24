"""Deletes one staff member's payroll_profile_overrides row — so an
Employee Profile edit test doesn't leave a permanent override behind.
Never touches the staff table itself (profile overrides are deliberately
separate — see save_profile_override's docstring).

Usage: python clear_profile_override.py <staff_id>
"""
import sys
import os

POS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', '..', 'pos')
sys.path.insert(0, POS_DIR)
os.chdir(POS_DIR)

import app as appmod


def clear(staff_id):
    flask_app = appmod.create_app()
    with flask_app.app_context():
        from database import execute_query
        execute_query("DELETE FROM payroll_profile_overrides WHERE staff_id = %s", (staff_id,))


if __name__ == '__main__':
    if len(sys.argv) != 2:
        print('Usage: python clear_profile_override.py <staff_id>', file=sys.stderr)
        sys.exit(1)
    clear(sys.argv[1])
