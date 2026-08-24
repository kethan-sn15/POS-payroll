"""Sets one staff member's is_active flag directly — used ONLY to construct
the regression scenario for the "completed cycle permanently hides a
newly-eligible employee" bug (see _load_cycle_view_data's gap-detection):
temporarily deactivate a staff member so a test Pay Calendar can complete
without them, then reactivate them to trigger the reopen. Always restore
the original value in the test's own cleanup — this script does not know
or preserve the prior value itself.

Usage: python set_staff_active.py <staff_id> <true|false>
"""
import sys
import os

POS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', '..', 'pos')
sys.path.insert(0, POS_DIR)
os.chdir(POS_DIR)

import app as appmod


def set_active(staff_id, active):
    flask_app = appmod.create_app()
    with flask_app.app_context():
        from database import execute_query
        execute_query("UPDATE staff SET is_active = %s WHERE id = %s", (active, staff_id))


if __name__ == '__main__':
    if len(sys.argv) != 3 or sys.argv[2] not in ('true', 'false'):
        print('Usage: python set_staff_active.py <staff_id> <true|false>', file=sys.stderr)
        sys.exit(1)
    set_active(sys.argv[1], sys.argv[2] == 'true')
