"""Dumps existing staff/location/payroll-cycle rows as JSON so the
TypeScript tests have stable, real IDs to point at without hardcoding them
or scraping the DOM for every single test. Read-only — never writes
anything. Prints one JSON object to stdout.
"""
import sys
import os
import json

POS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', '..', 'pos')
sys.path.insert(0, POS_DIR)
os.chdir(POS_DIR)

import app as appmod


def dump():
    flask_app = appmod.create_app()
    with flask_app.app_context():
        from database import execute_query
        staff = execute_query("""
            SELECT id, employee_id, first_name, last_name, location_id, is_active,
                   hire_date::text AS hire_date, work_start_time::text, work_end_time::text
            FROM staff ORDER BY first_name
        """, fetch=True) or []
        locations = execute_query("SELECT id, name FROM locations ORDER BY name", fetch=True) or []
        cycles = execute_query("""
            SELECT id, name, status, period_month, period_year,
                   start_date::text, end_date::text
            FROM payroll_cycles ORDER BY period_year DESC, period_month DESC
        """, fetch=True) or []
        return {'staff': staff, 'locations': locations, 'cycles': cycles}


if __name__ == '__main__':
    print(json.dumps(dump(), default=str))
