"""Deletes one staff member's payroll_entries row for one cycle — so a test
that Configures/Saves a calculation can clean up after itself without
leaving a permanent entry behind. Never touches any other row.

Usage: python delete_entry.py <staff_id> <cycle_id>
"""
import sys
import os

POS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', '..', 'pos')
sys.path.insert(0, POS_DIR)
os.chdir(POS_DIR)

import app as appmod


def delete_entry(staff_id, cycle_id):
    flask_app = appmod.create_app()
    with flask_app.app_context():
        from database import execute_query
        execute_query(
            "DELETE FROM payroll_entries WHERE staff_id = %s AND payroll_cycle_id = %s",
            (staff_id, cycle_id))
        # An entry's Save can auto-lock its cycle to 'completed' — reverting
        # to 'draft' keeps the cycle's own state pristine for the next run
        # too (only if nothing else in the cycle still has entries).
        execute_query("""
            UPDATE payroll_cycles SET status = 'draft'
            WHERE id = %s AND status = 'completed'
              AND NOT EXISTS (SELECT 1 FROM payroll_entries WHERE payroll_cycle_id = %s)
        """, (cycle_id, cycle_id))


if __name__ == '__main__':
    if len(sys.argv) != 3:
        print('Usage: python delete_entry.py <staff_id> <cycle_id>', file=sys.stderr)
        sys.exit(1)
    delete_entry(sys.argv[1], sys.argv[2])
