"""Deletes a staff member's attendance_records and attendance_leave_marks
for one date, so Attendance tests (Log In/Out, On Leave) don't leave
permanent fixtures behind. Never touches any other table.

Usage: python cleanup_attendance.py <staff_id> <YYYY-MM-DD>
"""
import sys
import os

POS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', '..', 'pos')
sys.path.insert(0, POS_DIR)
os.chdir(POS_DIR)

import app as appmod


def cleanup(staff_id, iso_date):
    flask_app = appmod.create_app()
    with flask_app.app_context():
        from database import execute_query
        execute_query("DELETE FROM attendance_records WHERE staff_id = %s AND record_date = %s", (staff_id, iso_date))
        execute_query("DELETE FROM attendance_leave_marks WHERE staff_id = %s AND mark_date = %s", (staff_id, iso_date))


if __name__ == '__main__':
    if len(sys.argv) != 3:
        print('Usage: python cleanup_attendance.py <staff_id> <YYYY-MM-DD>', file=sys.stderr)
        sys.exit(1)
    cleanup(sys.argv[1], sys.argv[2])
