"""Barcode ID-card attendance scanning — the Employee Portal login page's
"Mark Attendance" option (templates/portal/login.html +
static/js/attendance-scan.js). Deliberately its OWN blueprint, separate
from routes/portal.py, because every route here is intentionally
UNAUTHENTICATED: it must work for someone who has not signed in at all
(that's the entire point — marking attendance before/without logging in).

Isolated on purpose, for easy review/rollback:
  - Never imports or touches `session` — grep this file for that word and
    you won't find it. A scan can never create a login session for anyone,
    however employee_id is spoofed or replayed.
  - Writes to exactly two tables: attendance_records (reusing the identical
    one-pair-per-day logic routes/portal.py's own attendance_clock() uses)
    and attendance_scan_log (an audit/cooldown row for every attempt,
    matched or not — see database.py's init_attendance_scan_log_schema).
    Nothing else — not staff, not users, not any payroll table.
  - No blueprint-wide guard is registered for this blueprint in app.py
    (unlike every other blueprint there) — that absence is what makes this
    reachable pre-login; that's a deliberate, reviewed choice, not an
    oversight.

Known, accepted limitation (not solved here, per the confirmed design): a
photographed or otherwise copied barcode is indistinguishable from the real
card ("buddy punching") — this endpoint can only verify that a valid,
active employee_id was presented, not who physically presented it.
"""
from datetime import datetime, timedelta

import psycopg2
from flask import Blueprint, request, jsonify

from database import execute_query, execute_query_one
from .payroll import _effective_now, _is_on_leave

attendance_kiosk_bp = Blueprint('attendance_kiosk', __name__)

# attendance_scan_log.employee_id_raw is VARCHAR(50) (database.py's
# init_attendance_scan_log_schema) — reject anything that wouldn't fit
# rather than truncate it, so a too-long/garbage value never reaches the
# INSERT and crashes with an unhandled StringDataRightTruncation.
MAX_EMPLOYEE_ID_LEN = 50

# Per-employee_id: blocks a rapid double-read of the same card (camera
# catching the same frame twice, or someone re-presenting it a second
# later) from being logged as two separate actions.
SCAN_COOLDOWN_SECONDS = 10

# Per-source-IP: caps TOTAL scan attempts from one source in the window,
# regardless of which employee_id(s) it's trying — blunts a scripted sweep
# through the whole EMP0001... range, which per-employee cooldown alone
# would not stop (a script can trivially cycle IDs to dodge that). 30/min
# rather than 15/min — a shared kiosk during a shift-change rush could
# plausibly produce 15 legitimate back-to-back scans from different
# employees on its own.
IP_MAX_ATTEMPTS = 30
IP_WINDOW_SECONDS = 60


def _log_scan_attempt(employee_id_raw, staff_id, action, success, source_ip, user_agent):
    execute_query("""
        INSERT INTO attendance_scan_log
            (employee_id_raw, staff_id, action, success, source_ip, user_agent)
        VALUES (%s, %s, %s, %s, %s, %s)
    """, (employee_id_raw, staff_id, action, success, source_ip, user_agent))


def _recent_scan_within(employee_id_raw, seconds):
    """True if this exact employee_id had ANY scan attempt (matched or not)
    within the last `seconds` — read from attendance_scan_log itself rather
    than kept in a Python-process dict, because this app runs multiple
    gunicorn worker processes (wsgi.py); an in-memory cooldown would only
    apply within whichever single worker happened to handle a given
    request, not across all of them."""
    row = execute_query_one("""
        SELECT created_at FROM attendance_scan_log
        WHERE employee_id_raw = %s ORDER BY created_at DESC LIMIT 1
    """, (employee_id_raw,))
    if not row:
        return False
    return (datetime.now() - row['created_at']).total_seconds() < seconds


def _ip_attempts_within(source_ip, seconds):
    if not source_ip:
        return 0
    row = execute_query_one("""
        SELECT COUNT(*) AS count FROM attendance_scan_log
        WHERE source_ip = %s AND created_at > %s
    """, (source_ip, datetime.now() - timedelta(seconds=seconds)))
    return row['count'] if row else 0


@attendance_kiosk_bp.route('/attendance/scan', methods=['POST'])
def scan():
    """Body: {"employee_id": "<decoded barcode value>"}. Always returns
    JSON (never a redirect/flash — this is called by fetch() from the
    login-page scan panel, not submitted as a form). `first_name` is
    included on a real match so the kiosk screen can show "Clocked in —
    welcome, <First Name>!" as on-screen confirmation — deliberately never
    the full name (see Step 2 design note): employee_id is sequential
    (EMP0001, EMP0002, ...) and this endpoint is reachable with no login,
    so a scripted sweep through the ID range must not be able to harvest a
    full name list. First name alone still confirms "yes, that's me" to
    whoever is physically at the scanner."""
    data = request.get_json(silent=True) or {}
    employee_id_raw = data.get('employee_id')
    # A crafted/malformed body (e.g. a JSON number or object instead of a
    # string) must not reach .strip()/the DB layer at all — both would
    # otherwise raise an unhandled exception instead of this clean 400.
    if not isinstance(employee_id_raw, str):
        return jsonify({'success': False, 'status': 'error', 'message': 'No code scanned.'}), 400
    employee_id_raw = employee_id_raw.strip()
    source_ip = request.remote_addr
    user_agent = request.headers.get('User-Agent')

    if not employee_id_raw:
        return jsonify({'success': False, 'status': 'error', 'message': 'No code scanned.'}), 400

    if len(employee_id_raw) > MAX_EMPLOYEE_ID_LEN:
        # Too long to be a real employee_id and too long for
        # attendance_scan_log.employee_id_raw (VARCHAR(50)) — reject before
        # any query, rather than let the later INSERT crash.
        return jsonify({'success': False, 'status': 'not_recognized', 'message': 'Card not recognized.'})

    if _ip_attempts_within(source_ip, IP_WINDOW_SECONDS) >= IP_MAX_ATTEMPTS:
        # Checked before any staff lookup, so it can't be dodged by trying
        # a different employee_id — this throttles the SOURCE, not the code.
        _log_scan_attempt(employee_id_raw, None, 'blocked_rate_limit', False, source_ip, user_agent)
        return jsonify({'success': False, 'status': 'rate_limited',
                         'message': 'Too many attempts. Please wait a moment and try again.'}), 429

    if _recent_scan_within(employee_id_raw, SCAN_COOLDOWN_SECONDS):
        # Not logged as its own row — the scan it's cooling down FROM is
        # already logged; logging this too would just be duplicate noise
        # for every camera double-read.
        return jsonify({'success': False, 'status': 'cooldown',
                         'message': 'Already scanned — please wait a moment.'}), 429

    staff = execute_query_one(
        "SELECT id, first_name, is_active, portal_login_enabled FROM staff WHERE employee_id = %s",
        (employee_id_raw,))

    # Same two access switches security.employee_access_block_message()
    # checks for the (logged-in) Portal — is_active (Employee Profile
    # Active/Inactive) AND portal_login_enabled (Employee Accounts > Login
    # Access) must both be on. Deliberately collapsed into the same generic
    # 'not_recognized' response as an unknown employee_id (rather than a
    # distinct "access disabled" message): this endpoint has no login, so a
    # scripted sweep through the ID range must not be able to tell a
    # disabled/inactive employee_id apart from one that doesn't exist.
    if not staff or not staff.get('is_active') or staff.get('portal_login_enabled') is False:
        _log_scan_attempt(employee_id_raw, staff['id'] if staff else None,
                           'not_recognized', False, source_ip, user_agent)
        return jsonify({'success': False, 'status': 'not_recognized', 'message': 'Card not recognized.'})

    staff_id = staff['id']
    now = _effective_now()
    target_date = now.date()

    existing = execute_query_one(
        "SELECT id, clock_out_time FROM attendance_records WHERE staff_id = %s AND record_date = %s",
        (staff_id, target_date))

    # Same mutual-exclusion rule routes/portal.py's own (logged-in)
    # attendance_clock() already enforces — a kiosk scan must not be able
    # to create attendance data that path deliberately refuses to create.
    if not existing and _is_on_leave(staff_id, target_date):
        _log_scan_attempt(employee_id_raw, staff_id, 'blocked_on_leave', False, source_ip, user_agent)
        return jsonify({'success': False, 'status': 'blocked', 'first_name': staff['first_name'],
                         'message': 'Marked On Leave today — Clock In is disabled.'})

    if existing and existing['clock_out_time']:
        # 'already_checked_out' stays the wire-format status value (matched
        # by static/js/attendance-scan.js's STATUS_DISPLAY) — only the
        # human-readable message text changes wording, not the API contract.
        _log_scan_attempt(employee_id_raw, staff_id, 'already_checked_out', False, source_ip, user_agent)
        return jsonify({'success': False, 'status': 'already_checked_out', 'first_name': staff['first_name'],
                         'message': 'Already clocked out for today.'})

    if existing:
        execute_query(
            "UPDATE attendance_records SET clock_out_time = %s, updated_at = CURRENT_TIMESTAMP WHERE id = %s",
            (now, existing['id']))
        action = 'check_out'
        message = f"Clocked out — see you next time, {staff['first_name']}!"
    else:
        try:
            execute_query(
                "INSERT INTO attendance_records (staff_id, record_date, clock_in_time) VALUES (%s, %s, %s)",
                (staff_id, target_date, now))
        except psycopg2.errors.UniqueViolation:
            # Two near-simultaneous scans of the same badge (a double-read,
            # or the card presented twice within the same instant) can both
            # pass the SELECT above before either INSERT commits — the
            # other request won the race and already created today's row.
            # Report the true state instead of letting the UNIQUE
            # (staff_id, record_date) violation surface as a raw 500, and
            # still log the attempt so it's reconstructable in the audit
            # trail rather than silently vanishing.
            _log_scan_attempt(employee_id_raw, staff_id, 'duplicate_scan', False, source_ip, user_agent)
            # 200, not an error status — matches every sibling "not written"
            # response below (blocked, already_checked_out): all are a
            # normal decision this endpoint made, not a transport failure.
            return jsonify({'success': False, 'status': 'duplicate_scan', 'first_name': staff['first_name'],
                             'message': 'Already clocked in — please try again in a moment.'})
        action = 'check_in'
        message = f"Clocked in — welcome, {staff['first_name']}!"

    _log_scan_attempt(employee_id_raw, staff_id, action, True, source_ip, user_agent)

    return jsonify({'success': True, 'status': action, 'first_name': staff['first_name'], 'message': message})

