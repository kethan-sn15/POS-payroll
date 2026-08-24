"""Deletes a Pay Calendar (and any payroll_entries under it) created by a
test run, by period month+year — so tests that exercise Create Pay Calendar
don't leave permanent fixtures behind. Never touches any other table.

Usage: python cleanup_cycle.py <month> <year>
"""
import sys
import os

POS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', '..', 'pos')
sys.path.insert(0, POS_DIR)
os.chdir(POS_DIR)

import app as appmod


def cleanup(month, year):
    flask_app = appmod.create_app()
    with flask_app.app_context():
        from database import execute_query, execute_query_one
        cycle = execute_query_one(
            "SELECT id FROM payroll_cycles WHERE period_month = %s AND period_year = %s",
            (month, year))
        if not cycle:
            return
        execute_query("DELETE FROM payroll_entries WHERE payroll_cycle_id = %s", (cycle['id'],))
        execute_query("DELETE FROM payroll_cycles WHERE id = %s", (cycle['id'],))


if __name__ == '__main__':
    if len(sys.argv) != 3:
        print('Usage: python cleanup_cycle.py <month> <year>', file=sys.stderr)
        sys.exit(1)
    cleanup(int(sys.argv[1]), int(sys.argv[2]))
