from flask import Blueprint, render_template, request, redirect, url_for, flash, jsonify, current_app, session
from database import execute_query, execute_query_one, record_audit_log
from otp_utils import send_password_changed_email
from password_vault import encrypt_password, decrypt_password
from security import get_or_create_current_user
from attendance_jobs import run_daily_attendance_checks
from .auth import login_required
from .helpers import (compute_standard_hours_per_day, time_to_12h_parts,
                       format_time12, format_hrs_min)
from datetime import datetime, date, timedelta
import calendar
import json
import re
import uuid
import psycopg2

payroll_bp = Blueprint('payroll', __name__)


def _home_crumb(**kwargs):
    """The root breadcrumb segment every Payroll page's trail starts with.
    kwargs are forwarded to url_for('payroll.index', ...) so it restores
    whatever Pay Calendar/Location/Expense Period state each route already
    carries as pass-through (the same values `back_url` used to restore)."""
    return {'label': 'Payroll', 'url': url_for('payroll.index', **kwargs)}


def _leave_crumb(url=None):
    return {'label': 'Leave Management', 'url': url or url_for('payroll.leave')}


def _reports_crumb(url=None):
    return {'label': 'Reports', 'url': url or url_for('payroll.reports')}


def _employee_accounts_crumb(url=None):
    return {'label': 'Employee Accounts', 'url': url or url_for('payroll.employee_accounts')}


def _dedupe_by_id(rows, id_key='id'):
    """Display-level dedupe for any employee list/dropdown: keeps the FIRST
    row seen for each distinct id_key value, preserving order. Always keys
    on the real ID, never on the display name — two different employees who
    happen to share a name must never be collapsed into one entry, only
    literal repeats of the same person (e.g. from a one-to-many JOIN fanout)
    are removed. Never touches the underlying staff rows/query results
    themselves — purely a presentation-layer filter applied to whatever list
    is about to be handed to a template."""
    seen = set()
    deduped = []
    for row in rows:
        key = row[id_key]
        if key not in seen:
            seen.add(key)
            deduped.append(row)
    return deduped


@payroll_bp.route('/employee-accounts')
@login_required
def employee_accounts():
    """Employee Portal login administration: every employee's portal
    email + whether a password is set, with an edit/reset action per row.
    Deliberately lives here, NOT in the Staff module — Staff must not be
    touched for this feature (see this batch's explicit scope rule); Payroll
    already owns the rest of what an employee's own Portal experience is
    built from (Leave, Attendance, the pay/bank fields on Employee Profile),
    so this is a natural sibling rather than a new top-level nav item."""
    staff_rows = execute_query("""
        SELECT s.id, s.employee_id, s.first_name, s.last_name, s.email,
               (s.password_hash IS NOT NULL OR s.password_encrypted IS NOT NULL) AS has_password,
               (s.password_encrypted IS NOT NULL) AS password_viewable,
               s.portal_login_enabled, s.is_active,
               d.name AS department_name
        FROM staff s
        LEFT JOIN departments d ON s.department_id = d.id
        ORDER BY s.is_active DESC, s.employee_id
    """, fetch=True) or []

    breadcrumbs = [_home_crumb(), {'label': 'Employee Accounts', 'url': None}]
    return render_template('payroll/employee_accounts.html', staff_rows=staff_rows, breadcrumbs=breadcrumbs)


@payroll_bp.route('/employee-accounts/<staff_id>/update', methods=['POST'])
@login_required
def employee_accounts_update(staff_id):
    """Set/change one employee's Portal login email and/or reset their
    password from here. Email and Password are both mandatory fields on
    this screen (Part 4) — Email can never be cleared to blank; Password
    must be set at least once (first-time setup), but on a later edit,
    leaving it blank keeps the current password rather than forcing a
    reset on every save (the same "leave blank to keep current" convention
    used before this was relocated out of Staff). Always hashed via
    encrypt_password (reversible — see password_vault.py) — never
    logged in plain text, and restricted to authenticated admin sessions
    only. Sends a "your password was changed" confirmation email (Part 5)
    via the same SMTP infrastructure as the OTP flow when a password was
    actually reset — failure to send never blocks the reset itself. Also
    writes an audit log entry (who changed it, for whom, when)."""
    staff = execute_query_one("SELECT id, email, password_hash, password_encrypted FROM staff WHERE id = %s", (staff_id,))
    if not staff:
        flash('Employee not found.', 'error')
        return redirect(url_for('payroll.employee_accounts'))

    email = (request.form.get('email') or '').strip().lower()
    new_password = request.form.get('new_password') or ''

    if not email:
        flash('Portal Login Email is required.', 'error')
        return redirect(url_for('payroll.employee_accounts'))

    if not new_password and not staff.get('password_hash') and not staff.get('password_encrypted'):
        flash('A password is required — this employee has no portal password set yet.', 'error')
        return redirect(url_for('payroll.employee_accounts'))

    if new_password and len(new_password) < 8:
        flash('New password must be at least 8 characters.', 'error')
        return redirect(url_for('payroll.employee_accounts'))

    try:
        if new_password:
            # Overwrites (invalidates) whatever was there before — legacy
            # hash or prior encrypted value — with the new encrypted
            # password; nothing of the old one is retained anywhere.
            execute_query(
                "UPDATE staff SET email = %s, password_hash = NULL, password_encrypted = %s, "
                "updated_at = CURRENT_TIMESTAMP WHERE id = %s",
                (email, encrypt_password(new_password), staff_id))
            flash('Portal email and password updated.', 'success')
            send_password_changed_email(email, 'Employee Portal')
            admin_user = get_or_create_current_user()
            record_audit_log(
                actor_user_id=admin_user['id'] if admin_user else None, actor_api_key_id=None,
                action='employee_portal.password_changed', target_type='staff', target_id=staff_id,
                route=request.path, method=request.method, status_code=200,
                ip_address=request.remote_addr, user_agent=request.headers.get('User-Agent'),
                success=True, metadata={'employee_email': email},
            )
        else:
            execute_query(
                "UPDATE staff SET email = %s, updated_at = CURRENT_TIMESTAMP WHERE id = %s",
                (email, staff_id))
            flash('Portal email updated.', 'success')
    except psycopg2.IntegrityError:
        flash('That email is already in use by another account.', 'error')

    return redirect(url_for('payroll.employee_accounts'))


@payroll_bp.route('/employee-accounts/<staff_id>/password', methods=['GET'])
@login_required
def employee_accounts_reveal_password(staff_id):
    """Returns the real, decrypted current Employee Portal password for one
    employee — the ONLY place in the app this ever happens. Reachable only
    from here: this route lives in payroll_bp, gated (same as every other
    route in this blueprint, via payroll_bp.before_request in app.py) behind
    payroll_access_guard's payroll.view permission check, so it is never
    reachable from the Employee Portal or any non-admin session. Called via
    fetch() by the Edit modal's "Current Password" eye toggle (Part 2) —
    fetched fresh on every reveal (not cached from page load) so each
    genuine view is captured, and every call is logged to audit_logs."""
    staff = execute_query_one(
        "SELECT id, email, password_encrypted FROM staff WHERE id = %s", (staff_id,))
    if not staff:
        return jsonify({'success': False, 'message': 'Employee not found.'}), 404

    plain = decrypt_password(staff['password_encrypted']) if staff.get('password_encrypted') else None
    if plain is None:
        return jsonify({'success': False, 'message': 'Not viewable — please reset to enable viewing.'})

    admin_user = get_or_create_current_user()
    record_audit_log(
        actor_user_id=admin_user['id'] if admin_user else None, actor_api_key_id=None,
        action='employee_portal.password_viewed', target_type='staff', target_id=staff_id,
        route=request.path, method=request.method, status_code=200,
        ip_address=request.remote_addr, user_agent=request.headers.get('User-Agent'),
        success=True, metadata={'employee_email': staff.get('email')},
    )
    return jsonify({'success': True, 'password': plain})


@payroll_bp.route('/employee-accounts/<staff_id>/toggle-access', methods=['POST'])
@login_required
def employee_accounts_toggle_access(staff_id):
    """Flip Login Access for one employee (Part 4) — independent of
    staff.is_active (general HR status). When off, portal.login() blocks
    that employee's sign-in outright (even with a correct email/password)
    with a specific "access disabled" message instead of a generic
    incorrect-credentials error, and any session they already have is
    ended on its next request (security.get_or_create_current_user).
    Nothing is deleted — turning it back on restores access as-is."""
    staff = execute_query_one("SELECT id, portal_login_enabled FROM staff WHERE id = %s", (staff_id,))
    if not staff:
        flash('Employee not found.', 'error')
        return redirect(url_for('payroll.employee_accounts'))

    new_state = not staff['portal_login_enabled']
    execute_query("UPDATE staff SET portal_login_enabled = %s, updated_at = CURRENT_TIMESTAMP WHERE id = %s",
                  (new_state, staff_id))
    flash(f"Login Access {'enabled' if new_state else 'disabled'}.", 'success')
    return redirect(url_for('payroll.employee_accounts'))


def _cycle_chain_crumbs(from_cycle, origin, carry_location, cycle_origin=None, hist_year=None, hist_location=None):
    """Breadcrumb segments from Payroll home down to (but not including) the
    employee/page currently being viewed, for anything reached via a Pay
    Calendar's employee table. Reused by employee_profile() and by
    attendance_timesheet() (when opened from a profile page). Mirrors the
    exact branches `back_url` used to follow — from_cycle+origin=='home' vs
    a standalone Cycle Detail page vs no cycle at all — plus `cycle_origin`,
    which recovers one more level when that Cycle Detail page was itself
    reached from Pay Calendars History (see the `cycle_origin` param threaded
    through _cycle_content.html's Employee link)."""
    if not from_cycle:
        return [_home_crumb(location=carry_location or None)]

    cycle = execute_query_one("SELECT name FROM payroll_cycles WHERE id = %s", (from_cycle,))
    cycle_name = cycle['name'] if cycle else 'Pay Calendar'

    if origin == 'home':
        return [
            _home_crumb(),
            {'label': cycle_name,
             'url': url_for('payroll.index', pay_calendar=from_cycle, location=carry_location or None)},
        ]

    if cycle_origin == 'history':
        return [
            _home_crumb(),
            {'label': 'Pay Calendars History',
             'url': url_for('payroll.pay_calendars_history', pay_calendar=from_cycle, location=carry_location or None,
                             hist_year=hist_year or None, hist_location=hist_location or None)},
            {'label': cycle_name,
             'url': url_for('payroll.view_payroll_cycle', cycle_id=from_cycle, location=carry_location or None,
                             origin='history', hist_year=hist_year or None, hist_location=hist_location or None)},
        ]

    return [
        _home_crumb(),
        {'label': cycle_name,
         'url': url_for('payroll.view_payroll_cycle', cycle_id=from_cycle, location=carry_location or None)},
    ]


def _next_calendar_month_year(existing_cycles):
    """Pick a sensible default month+year for the "Create Pay Calendar"
    picker: the month after the latest existing Pay Calendar (falls back to
    the current calendar month if none exist yet). Blindly defaulting to
    "this month" every time is what previously caused creation to always
    collide with an existing period covering the current month."""
    if existing_cycles:
        latest = max((c['period_year'], c['period_month']) for c in existing_cycles)
        year, month = latest
        month += 1
        if month > 12:
            month = 1
            year += 1
    else:
        today = date.today()
        year, month = today.year, today.month

    return month, year


def _approved_leave_request_dates(staff_id, period_start, period_end):
    """Every individual date (as an ISO string) covered by an APPROVED
    leave_request for this staff member that overlaps [period_start,
    period_end]. Expands each request's EFFECTIVE range — applied_start_date
    (if set — see Part 5's partial multi-day conflict resolution in
    approve_leave/_detect_leave_attendance_conflicts) instead of start_date,
    since applied_start_date is where the leave actually starts once its
    leading date(s) with already-logged hours have been excluded — through
    end_date (the range's end is never trimmed by that rule), clipped to the
    period, into one date string per day."""
    reqs = execute_query("""
        SELECT COALESCE(applied_start_date, start_date) AS start_date, end_date FROM leave_requests
        WHERE staff_id = %s AND status = 'approved'
          AND COALESCE(applied_start_date, start_date) <= %s AND end_date >= %s
    """, (staff_id, period_end, period_start), fetch=True) or []
    dates = []
    for r in reqs:
        d = max(r['start_date'], period_start)
        last = min(r['end_date'], period_end)
        while d <= last:
            dates.append(d.isoformat())
            d += timedelta(days=1)
    return dates


def _approved_leave_overlap_dates(staff_id, start_date, end_date):
    """Part 8 — leave-vs-leave overlap prevention. Every individual date (as
    a date object) in [start_date, end_date] that already falls within an
    APPROVED leave request for this SAME employee — Pending/Rejected/
    Cancelled requests never block a new one, only Approved does, and this
    is scoped per staff_id so one employee's approved leave can never block
    a different employee. Uses each existing request's EFFECTIVE range
    (COALESCE(applied_start_date, start_date), same as
    _approved_leave_request_dates) rather than its originally-requested
    start_date, since a leading date trimmed off by the multi-day
    partial-conflict rule (Part 5) is no longer actually covered by that
    leave — only the effective range should be able to block a new request.
    A completely separate check from leave-vs-attendance conflict detection
    (_detect_leave_attendance_conflicts) — that's logged-hours-vs-leave on
    the SAME request; this is leave-vs-leave across DIFFERENT requests."""
    overlapping = execute_query("""
        SELECT COALESCE(applied_start_date, start_date) AS start_date, end_date
        FROM leave_requests
        WHERE staff_id = %s AND status = 'approved'
          AND COALESCE(applied_start_date, start_date) <= %s AND end_date >= %s
    """, (staff_id, end_date, start_date), fetch=True) or []
    conflict_dates = set()
    for r in overlapping:
        d = max(r['start_date'], start_date)
        last = min(r['end_date'], end_date)
        while d <= last:
            conflict_dates.add(d)
            d += timedelta(days=1)
    return sorted(conflict_dates)


def _format_leave_overlap_error(overlap_dates):
    """Shared, specific (never generic) error message for Part 8 — names
    every conflicting date rather than just saying "dates unavailable"."""
    formatted = ', '.join(d.strftime('%b %d, %Y') for d in overlap_dates)
    verb = 'is' if len(overlap_dates) == 1 else 'are'
    return f"{formatted} {verb} already marked as approved leave. Please choose different dates."


def _attendance_marked_leave_dates(staff_id, period_start, period_end):
    """Every date this staff member was marked On Leave via the
    Attendance page (attendance_leave_marks), within [period_start,
    period_end]."""
    marks = execute_query("""
        SELECT mark_date FROM attendance_leave_marks
        WHERE staff_id = %s AND mark_date BETWEEN %s AND %s
    """, (staff_id, period_start, period_end), fetch=True) or []
    return [m['mark_date'].isoformat() for m in marks]


def _leave_attendance_conflict_resolutions(staff_id, period_start, period_end):
    """{date_iso: pay_resolution} for every attendance_leave_conflicts row
    in this period — pay_resolution is None for a still-unresolved conflict
    (the dict key is still present; only the value is None), which is how
    callers tell "no conflict at all" (key absent) apart from "conflict,
    not yet resolved" (key present, value None)."""
    rows = execute_query("""
        SELECT conflict_date, pay_resolution FROM attendance_leave_conflicts
        WHERE staff_id = %s AND conflict_date BETWEEN %s AND %s
    """, (staff_id, period_start, period_end), fetch=True) or []
    return {r['conflict_date'].isoformat(): r['pay_resolution'] for r in rows}


def _effective_leave_dates(staff_id, period_start, period_end):
    """Single source of truth for the Pay Calculator's "Leave Days Taken" —
    and, per the policy reversal that removed manual leave-day selection
    from the Pay Calculator entirely, the ONLY source: there is no more
    admin-editable override to merge in. Leave days are always exactly the
    union of (a) dates covered by an APPROVED leave_request, and (b) dates
    marked On Leave via the Attendance page (attendance_leave_marks,
    including auto-marks). (a) and (b) are two different ADMISSION paths to
    the same underlying fact ("this employee didn't work this day") and are
    merged by date so a day covered by both never counts twice.

    A date from (a)/(b) that also has an attendance_leave_conflicts row
    (real logged hours the same day) is instead resolved by pay_resolution:
    'worked' EXCLUDES it entirely (a real payable day, not leave); any other
    resolved value ('leave', or a legacy 'half_day' row from before
    half-day support was removed — see the module-level note near
    _compute_pay_figures) counts as one normal full leave day, since
    half-day leave is not currently a supported concept anywhere in this
    app. An unresolved conflict (pay_resolution IS NULL) also excludes it
    (defaults to worked, per the stated policy) but is reported back
    separately in case a caller wants to flag it.

    Returns (leave_dates, leave_day_count, unresolved_conflict_dates) —
    leave_dates is a list of {date, half} dicts (half is always False; the
    key is kept only so a future half-day feature can reuse this shape),
    sorted by date."""
    conflict_resolutions = _leave_attendance_conflict_resolutions(staff_id, period_start, period_end)
    unresolved_conflict_dates = set()

    merged = []
    combined_dates = set(_approved_leave_request_dates(staff_id, period_start, period_end)) | \
        set(_attendance_marked_leave_dates(staff_id, period_start, period_end))
    for date_str in sorted(combined_dates):
        if date_str in conflict_resolutions:
            resolution = conflict_resolutions[date_str]
            if resolution == 'worked':
                pass  # a real payable day — excluded from leave entirely
            elif resolution:
                merged.append({'date': date_str, 'half': False})  # 'leave' or legacy 'half_day' — a full day
            else:
                unresolved_conflict_dates.add(date_str)  # defaults to worked, flagged
        else:
            merged.append({'date': date_str, 'half': False})

    return merged, len(merged), unresolved_conflict_dates


def _worked_hours_by_date(staff_id, period_start, period_end):
    """{date_iso: hours} from attendance_records for one staff member in one
    period — same clock_in/clock_out -> hours math routes/portal.py's
    attendance() already uses (there's no stored `hours` column, only
    timestamps), just keyed by date instead of aggregated into a running
    total. Used ONLY by the Hourly pay-mode calculation below; every other
    consumer of attendance_records still treats it as tracking-only (see the
    comment above the Clock In/Out section further down this file) — a day
    with no clock_out yet (still clocked in) contributes 0 hours here, same
    as it would for an in-progress Payable Days calculation."""
    rows = execute_query("""
        SELECT record_date, clock_in_time, clock_out_time FROM attendance_records
        WHERE staff_id = %s AND record_date BETWEEN %s AND %s AND clock_out_time IS NOT NULL
    """, (staff_id, period_start, period_end), fetch=True) or []
    return {r['record_date'].isoformat(): round((r['clock_out_time'] - r['clock_in_time']).total_seconds() / 3600, 2)
            for r in rows}


def _compute_pay_figures(staff, staff_id, from_date, to_date, leave_dates, deduction_amount):
    """Pure calculation shared by save_salary_calculation (admin explicit
    Save) and _resync_entry_leave (automatic background re-sync when source
    leave data changes after a Save) — kept as one function so the two
    never drift into computing pay differently. `staff` needs
    effective_salary, standard_hours_per_day-derived fields (via
    compute_standard_hours_per_day), hourly_paid_leave, pay_mode,
    hourly_rate. `leave_dates` is a [{date, half}] list, already the
    authoritative one from _effective_leave_dates — never client-supplied.

    Half-day leave has been removed entirely (whole days only, going
    forward): every entry in `leave_dates` counts as exactly one full day
    here regardless of its `half` flag — that key is only still present in
    the shape for backward compatibility with any already-stored data, it
    is never read for arithmetic anymore."""
    total_days = (to_date - from_date).days + 1
    leave_days = len(leave_dates)
    payable_days = max(0, total_days - leave_days)
    standard_hours = compute_standard_hours_per_day(staff)
    pay_mode = staff.get('pay_mode') or 'monthly'

    if pay_mode == 'hourly':
        # Hourly: Pay = (Total Hours Worked in the period x Hourly Rate)
        # - Amount Taken. A leave date counts 0% of that day's logged
        # hours. If hourly_paid_leave is enabled, each leave date instead
        # credits a full standard_hours_per_day as paid leave, at the same
        # hourly_rate.
        worked_hours_by_date = _worked_hours_by_date(staff_id, from_date, to_date)
        leave_date_set = {d['date'] for d in leave_dates}
        total_hours = 0.0
        for date_iso, hours in worked_hours_by_date.items():
            if date_iso not in leave_date_set:
                total_hours += hours
        if staff.get('hourly_paid_leave'):
            total_hours += standard_hours * len(leave_dates)
        total_hours = round(total_hours, 2)

        hourly_rate = float(staff['hourly_rate']) if staff.get('hourly_rate') else 0
        gross_pay = round(total_hours * hourly_rate, 2)
        net_pay = round(gross_pay - deduction_amount, 2)
        payable_days = None
        per_day_rate = None
        total_working_hours = total_hours
    else:
        # Monthly: Pay = (Payable Days x Per Day Pay) - Amount Taken.
        salary = float(staff['effective_salary']) if staff.get('effective_salary') else 0
        per_day_rate = (salary / total_days) if salary and total_days else 0
        gross_pay = round(payable_days * per_day_rate, 2)
        net_pay = round(gross_pay - deduction_amount, 2)
        total_hours = None
        # Reference-only figure — never enters the gross/net pay math above.
        total_working_hours = round(payable_days * standard_hours, 2)

    return {
        'total_days': total_days, 'leave_days': leave_days, 'payable_days': payable_days,
        'per_day_rate': per_day_rate, 'total_hours': total_hours, 'gross_pay': gross_pay,
        'net_pay': net_pay, 'total_working_hours': total_working_hours, 'pay_mode': pay_mode,
    }


def _save_payroll_entry(staff_id, cycle_id, employee_type_id, leave_dates, deduction_amount, figures):
    """Insert-or-update the day-based payroll_entries row for one staff
    member in one cycle from an already-computed `figures` dict
    (_compute_pay_figures) and the `leave_dates` that produced it. Shared by
    save_salary_calculation (an explicit admin Save) and _resync_entry_leave
    (an automatic correction), so both write the exact same set of columns
    the exact same way."""
    execute_query("""
        INSERT INTO payroll_entries
            (staff_id, payroll_cycle_id, employee_type_id, total_days, leave_days,
             payable_days, per_day_rate, regular_hours, regular_pay, gross_pay, deductions, net_pay,
             total_working_hours, leave_dates, pay_mode, status, processed_at)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s, 'calculated', CURRENT_TIMESTAMP)
        ON CONFLICT (staff_id, payroll_cycle_id) DO UPDATE SET
            total_days = EXCLUDED.total_days,
            leave_days = EXCLUDED.leave_days,
            payable_days = EXCLUDED.payable_days,
            per_day_rate = EXCLUDED.per_day_rate,
            regular_hours = EXCLUDED.regular_hours,
            regular_pay = EXCLUDED.regular_pay,
            gross_pay = EXCLUDED.gross_pay,
            deductions = EXCLUDED.deductions,
            net_pay = EXCLUDED.net_pay,
            total_working_hours = EXCLUDED.total_working_hours,
            leave_dates = EXCLUDED.leave_dates,
            pay_mode = EXCLUDED.pay_mode,
            status = 'calculated',
            processed_at = CURRENT_TIMESTAMP,
            updated_at = CURRENT_TIMESTAMP
    """, (staff_id, cycle_id, employee_type_id, figures['total_days'], figures['leave_days'],
          figures['payable_days'], figures['per_day_rate'], figures['total_hours'],
          (figures['gross_pay'] if figures['pay_mode'] == 'hourly' else None),
          figures['gross_pay'], deduction_amount, figures['net_pay'], figures['total_working_hours'],
          json.dumps(leave_dates) if leave_dates else None, figures['pay_mode']))


def _leave_dates_match(a, b):
    """True if two [{date, half}] lists (in any order) cover the exact same
    dates. Half-day leave has been removed (whole days only), so this
    compares dates alone — a stored `half` flag from before that removal is
    never a reason to consider two lists different."""
    norm = lambda lst: sorted(d['date'] for d in (lst or []))
    return norm(a) == norm(b)


def _resync_entry_leave(entry, cycle):
    """Re-derives a Saved payroll_entries row's Leave Days (and every pay
    figure that depends on it) from CURRENT source data (approved leave
    requests, Attendance auto-marks, resolved attendance/leave conflicts)
    and silently corrects it if it has drifted since the entry was last
    Saved — e.g. a leave request approved (or a conflict resolved) AFTER
    this employee's entry already existed for this cycle. This is what lets
    the Pay Calendar's employee table stay correct without an admin having
    to reopen and re-save every affected employee's Pay Calculator by hand
    (Amount Taken is preserved exactly as last entered — this never touches
    it). No-ops (no extra query beyond the leave-date lookup) when nothing
    has changed. Mutates `entry` in place so the caller's already-fetched
    row reflects the correction immediately. `entry` may come from either
    _load_cycle_view_data's aliased columns (entry_id) or a plain
    `payroll_entries.*` row (id) — both are accepted."""
    entry_id = entry.get('entry_id') or entry.get('id')
    if not entry_id:
        return
    leave_dates, _count, _unresolved = _effective_leave_dates(
        entry['staff_id'], cycle['start_date'], cycle['end_date'])
    stored_leave_days = entry.get('leave_days')
    # Half-day leave has been removed (whole days only) — a stored
    # leave_days that isn't a whole number is itself stale (a leftover
    # fractional value from before that removal, most likely on an Hourly
    # row the one-time startup cleanup couldn't safely recompute — see
    # init_remove_half_day_leave_data), even when the leave DATE set hasn't
    # changed, so that alone also forces a recorrection here.
    stored_is_whole = stored_leave_days is not None and float(stored_leave_days) == int(stored_leave_days)
    if _leave_dates_match(entry.get('leave_dates'), leave_dates) and stored_is_whole:
        return

    staff = execute_query_one("""
        SELECT s.id, COALESCE(pov.salary, s.monthly_salary, s.salary) AS effective_salary,
               s.standard_hours_per_day, s.hourly_paid_leave,
               COALESCE(pov.pay_mode, 'monthly') AS pay_mode, pov.hourly_rate AS hourly_rate,
               s.work_start_time, s.work_end_time, s.work_break_minutes
        FROM staff s
        LEFT JOIN payroll_profile_overrides pov ON pov.staff_id = s.id
        WHERE s.id = %s
    """, (entry['staff_id'],))
    if not staff:
        return

    figures = _compute_pay_figures(staff, entry['staff_id'], cycle['start_date'], cycle['end_date'],
                                    leave_dates, float(entry.get('deductions') or 0))
    _save_payroll_entry(entry['staff_id'], cycle['id'], entry['employee_type_id'],
                         leave_dates, float(entry.get('deductions') or 0), figures)

    entry['leave_days'] = figures['leave_days']
    entry['payable_days'] = figures['payable_days']
    entry['gross_pay'] = figures['gross_pay']
    entry['net_pay'] = figures['net_pay']
    entry['total_working_hours'] = figures['total_working_hours']
    entry['leave_dates'] = leave_dates


@payroll_bp.route('/')
@login_required
def index():
    """Payroll landing page: Pay Calendar card (left) + Location card
    (right), independent filters that combine (query params pay_calendar
    and location — plain GET, page reload on selection, same pattern as the
    Sales Analytics filter bar).

    With no Pay Calendar selected: the Employee list is the general company
    roster (optionally narrowed to one location), same as before.
    With a Pay Calendar selected: the Employee list becomes that month's
    Cycle Detail table (Pending/Saved, Edit/View actions — reusing
    _cycle_content.html), optionally narrowed to one location too.
    A "View Full Pay Calendar" link still reaches the standalone detail page
    (view_payroll_cycle) exactly as selecting a cycle always has.

    Default view (fresh load, no `pay_calendar` query param at all — e.g. a
    bare bookmark of /payroll/): defaults to the CURRENT month's Pay
    Calendar if one exists, so a first-time visit shows real, active data
    instead of an arbitrary/empty state. An explicit user choice to view
    "All Months" is distinguished from that bare/fresh case by passing the
    sentinel `pay_calendar=none` (see the "All Months" links in the
    template) — only a request with NO pay_calendar key at all triggers the
    default; once the user has clicked anything, every link on this page
    always carries an explicit value (a real cycle id or `none`), so the
    default never re-applies after that."""
    location_filter = (request.args.get('location') or '').strip()
    raw_pay_calendar = request.args.get('pay_calendar')
    if raw_pay_calendar is None:
        default_cycle = execute_query_one(
            "SELECT id FROM payroll_cycles WHERE period_month = %s AND period_year = %s",
            (date.today().month, date.today().year))
        pay_calendar_id = str(default_cycle['id']) if default_cycle else ''
    elif raw_pay_calendar.strip().lower() == 'none':
        pay_calendar_id = ''
    else:
        pay_calendar_id = raw_pay_calendar.strip()

    # The Payroll Expense card's period toggle (This Month/Last Month/3M/6M)
    # updates live via AJAX (expense_stats) with no page reload, but its
    # selection is mirrored into the URL via history.replaceState (see the
    # extra_js block below) purely so Back returns to a document whose URL
    # still carries it — without this, a fresh render here always defaulted
    # to 'this_month' regardless of what was selected before navigating
    # away, which is exactly the "Back undoes my filter" bug this exists to
    # fix.
    expense_period = (request.args.get('expense_period') or 'this_month').strip()
    if expense_period not in MONTH_PERIODS:
        expense_period = 'this_month'

    try:
        stats = get_payroll_stats(location_filter, period=expense_period)
        locations = execute_query("SELECT id, name FROM locations ORDER BY name", fetch=True) or []

        # Backs the "Total Employees" KPI's drill-down popup — every
        # employee (active AND inactive), scoped by the same location
        # filter as stats['total_employees_all'] so the popup's row count
        # always matches the number on the card, regardless of whether a
        # Pay Calendar is selected (unlike `employees` below, which is only
        # populated for the general-roster view).
        popup_loc_clause = 'WHERE s.location_id = %s' if location_filter else ''
        popup_params = (location_filter,) if location_filter else ()
        all_employees_popup = _dedupe_by_id(execute_query(f"""
            SELECT s.id, s.first_name, s.last_name, s.is_active,
                   p.title AS position_title, d.name AS department_name,
                   l.name AS location_name
            FROM staff s
            LEFT JOIN positions p ON s.position_id = p.id
            LEFT JOIN departments d ON s.department_id = d.id
            LEFT JOIN locations l ON s.location_id = l.id
            {popup_loc_clause}
            ORDER BY s.is_active DESC, s.first_name, s.last_name
        """, popup_params, fetch=True) or [])

        # Every existing Pay Calendar — for the Pay Calendar card's popup
        # list and the summary table below it (calculated_count/totals are
        # company-wide here regardless of the location filter, same as the
        # popup list; the location filter only narrows the Employee section).
        #
        # eligible_count is scoped PER CYCLE (active AND hired on/before that
        # cycle's own end date) rather than one live company-wide headcount —
        # using a single current count for every cycle was the root cause of
        # a completed past cycle flashing "Pending" again whenever anyone's
        # Active/Inactive status changed, regardless of which cycle. A
        # 'completed' cycle (locked by _load_cycle_view_data the moment it
        # first finishes) always shows 0 pending here too, so it can never
        # be reopened by that count drifting.
        # calculated_count/total_gross_pay/total_net_pay are aggregated in
        # Python (not a SQL SUM) so every entry can be self-healed first
        # (see _resync_entry_leave) — a plain SUM(pe.gross_pay) here would
        # silently keep showing a stale total after a leave request is
        # approved (or a conflict resolved) for an employee whose entry was
        # already Saved, exactly the bug this card exists to avoid.
        pay_calendars_entries = execute_query("""
            SELECT pc.id AS cycle_id, pc.start_date, pc.end_date,
                   pe.id AS entry_id, pe.staff_id, pe.employee_type_id, pe.leave_dates, pe.deductions,
                   pe.gross_pay, pe.net_pay
            FROM payroll_cycles pc
            JOIN payroll_entries pe ON pe.payroll_cycle_id = pc.id AND pe.total_days IS NOT NULL
        """, fetch=True) or []
        pay_calendar_totals = {}
        for e in pay_calendars_entries:
            _resync_entry_leave(e, {'id': e['cycle_id'], 'start_date': e['start_date'], 'end_date': e['end_date']})
            agg = pay_calendar_totals.setdefault(
                e['cycle_id'], {'calculated_count': 0, 'total_gross_pay': 0.0, 'total_net_pay': 0.0})
            agg['calculated_count'] += 1
            agg['total_gross_pay'] += float(e['gross_pay'] or 0)
            agg['total_net_pay'] += float(e['net_pay'] or 0)

        pay_calendars_raw = execute_query("""
            SELECT pc.id, pc.name, pc.start_date, pc.end_date, pc.period_month, pc.period_year, pc.status,
                   (SELECT COUNT(*) FROM staff s2
                     WHERE s2.is_active = TRUE AND (s2.hire_date IS NULL OR s2.hire_date <= pc.end_date)) AS eligible_count
            FROM payroll_cycles pc
            ORDER BY pc.period_year DESC, pc.period_month DESC
        """, fetch=True) or []
        _empty_totals = {'calculated_count': 0, 'total_gross_pay': 0.0, 'total_net_pay': 0.0}
        pay_calendars_raw = [{**c, **pay_calendar_totals.get(c['id'], _empty_totals)} for c in pay_calendars_raw]
        pay_calendars = []
        for c in pay_calendars_raw:
            if c['status'] == 'completed':
                pending = 0
            else:
                pending = max(0, c['eligible_count'] - c['calculated_count'])
            pay_calendars.append({**c, 'pending_count': pending, 'is_fully_saved': pending == 0})

        next_month, next_year = _next_calendar_month_year(pay_calendars)

        # Blocks the Create Pay Calendar picker's month buttons for periods
        # that already have a calendar — client-side mirror of the same
        # UNIQUE(period_month, period_year) check enforced server-side.
        existing_periods = [f"{c['period_year']}-{c['period_month']}" for c in pay_calendars]

        # Pay Calendar dropdown grouped by year (most recent year first) so
        # the list shows year headers instead of one long flat scroll —
        # pay_calendars is already ordered year/month DESC, so this just
        # buckets consecutive rows by year without re-sorting.
        pay_calendars_by_year = []
        for c in pay_calendars:
            if pay_calendars_by_year and pay_calendars_by_year[-1][0] == c['period_year']:
                pay_calendars_by_year[-1][1].append(c)
            else:
                pay_calendars_by_year.append((c['period_year'], [c]))

        selected_calendar = cycle_entries = cycle_totals = cycle_banner = None
        if pay_calendar_id:
            selected_calendar, cycle_entries, cycle_totals, cycle_banner = _load_cycle_view_data(
                pay_calendar_id, location_filter or None)
            if not selected_calendar:
                flash('Pay Calendar not found', 'error')
                pay_calendar_id = ''
            else:
                # Active Employees must always match the roster shown below
                # for this exact filter state — deriving the count from the
                # very same `cycle_entries` rows (rather than a parallel
                # is_active/location-only query) is what guarantees they can
                # never contradict each other. This is what previously
                # caused "Active Employees: 1" next to an empty "No Active
                # Employees" list: the KPI counted is_active company/location
                # wide with no awareness of this cycle's own hire-date-based
                # eligibility, while the list below correctly excluded an
                # employee whose hire_date falls after this cycle's period.
                stats['total_employees_active'] = sum(1 for e in cycle_entries if e['is_active'])

        employees = None
        if not pay_calendar_id:
            # General roster — every employee (active AND inactive; inactive
            # ones stay visible, just visually distinct), scoped to the
            # location filter. Salary is COALESCE(monthly_salary, salary):
            # the Staff module's real, actively-maintained field is
            # monthly_salary, but the original seed data (and any record
            # never re-saved through Staff's edit form) only has the legacy
            # `salary` column populated.
            employee_params = []
            location_clause = ''
            if location_filter:
                location_clause = 'WHERE s.location_id = %s'
                employee_params.append(location_filter)
            employees = execute_query(f"""
                SELECT s.id, s.first_name, s.last_name, s.employee_id, s.is_active,
                       COALESCE(s.monthly_salary, s.salary) AS salary,
                       p.title AS position_title, d.name AS department_name,
                       l.name AS location_name
                FROM staff s
                LEFT JOIN positions p ON s.position_id = p.id
                LEFT JOIN departments d ON s.department_id = d.id
                LEFT JOIN locations l ON s.location_id = l.id
                {location_clause}
                ORDER BY s.is_active DESC, s.first_name, s.last_name
            """, tuple(employee_params) if employee_params else None, fetch=True) or []

        # Pending Leave Requests card — same query payroll/leave/index.html's
        # own "Pending Requests" list already uses (routes/payroll.py's
        # leave()), just surfaced here too so the Payroll home page has a
        # visible entry point instead of requiring a trip to the separate
        # Leave Management page. Company-wide (not location-scoped) to match
        # that existing query exactly.
        pending_leave_requests = execute_query("""
            SELECT lr.*, s.first_name || ' ' || s.last_name as employee_name,
                   lt.name as leave_type_name, lt.color
            FROM leave_requests lr
            JOIN staff s ON lr.staff_id = s.id
            JOIN leave_types lt ON lr.leave_type_id = lt.id
            WHERE lr.status = 'pending'
            ORDER BY lr.created_at DESC
        """, fetch=True) or []

        return render_template('payroll/index.html',
                             stats=stats, employees=employees,
                             all_employees_popup=all_employees_popup,
                             locations=locations, location_filter=location_filter,
                             pay_calendars=pay_calendars, pay_calendars_by_year=pay_calendars_by_year,
                             pay_calendar_id=pay_calendar_id,
                             selected_calendar=selected_calendar,
                             # Matches _cycle_content.html's expected variable names
                             # (cycle/entries/totals/banner) — it's {% include %}d
                             # here exactly as on the standalone Cycle Detail page.
                             cycle=selected_calendar, entries=cycle_entries,
                             totals=cycle_totals, banner=cycle_banner,
                             next_month=next_month, next_year=next_year,
                             existing_periods=existing_periods,
                             pending_leave_requests=pending_leave_requests)

    except Exception as e:
        flash(f'Error loading payroll dashboard: {str(e)}', 'error')
        next_month, next_year = _next_calendar_month_year([])
        return render_template('payroll/index.html',
                             stats=get_payroll_stats(location_filter),
                             employees=[], all_employees_popup=[], locations=[], location_filter=location_filter,
                             pay_calendars=[], pay_calendars_by_year=[],
                             pay_calendar_id='', selected_calendar=None,
                             cycle=None, entries=None, totals=None, banner=None,
                             next_month=next_month, next_year=next_year,
                             existing_periods=[], pending_leave_requests=[])

@payroll_bp.route('/history')
@login_required
def pay_calendars_history():
    """Full-page Pay Calendars history — Month/Employees/Actual
    Salary/Pay/Status/Actions for every Pay Calendar, filterable by Year
    and/or Location. Was previously a compressed popup on the main Payroll
    page; now its own dedicated page, reached via the History button.

    `pay_calendar`/`location` are accepted purely as pass-through state (the
    main page's CURRENT selection at the moment History was opened) so the
    breadcrumb's "Payroll" segment restores exactly that state — same
    state-preservation convention used by Employee Profile's breadcrumb and
    the Cycle Detail page."""
    hist_location = (request.args.get('hist_location') or '').strip()
    hist_year_raw = (request.args.get('hist_year') or '').strip()
    hist_year = int(hist_year_raw) if hist_year_raw.isdigit() else None

    main_pay_calendar = (request.args.get('pay_calendar') or '').strip()
    main_location = (request.args.get('location') or '').strip()
    back_url = url_for('payroll.index',
                        pay_calendar=main_pay_calendar or 'none',
                        location=main_location or None)
    breadcrumbs = [_home_crumb(pay_calendar=main_pay_calendar or 'none', location=main_location or None),
                   {'label': 'Pay Calendars History', 'url': None}]

    locations = execute_query("SELECT id, name FROM locations ORDER BY name", fetch=True) or []
    history_years = execute_query(
        "SELECT DISTINCT period_year FROM payroll_cycles ORDER BY period_year DESC", fetch=True) or []
    history_years = [r['period_year'] for r in history_years]
    history_pay_calendars = _get_history_pay_calendars(hist_location or None, hist_year)

    return render_template('payroll/history.html',
                         history_pay_calendars=history_pay_calendars, history_years=history_years,
                         hist_location=hist_location, hist_year=hist_year,
                         locations=locations, back_url=back_url, breadcrumbs=breadcrumbs,
                         main_pay_calendar=main_pay_calendar, main_location=main_location)


def _get_history_pay_calendars(location_filter=None, year_filter=None):
    """Pay Calendars list for the full-page History view — optionally
    narrowed to one Location (in which case Employees/Actual Salary/Pay are
    recomputed scoped to just that location's entries, same convention the
    Cycle Detail page uses) and/or one Year.

    calculated_count/total_gross_pay/total_net_pay are aggregated in Python
    (not a SQL SUM) so every entry can be self-healed first (see
    _resync_entry_leave) — same reason index()'s pay_calendars_raw does this
    instead of a plain SUM: a stale stored gross/net pay must never survive
    into this Total Pay column just because nobody happened to reopen that
    employee's Pay Calculator after their leave was approved."""
    loc_join = 'JOIN staff s3 ON s3.id = pe.staff_id AND s3.location_id = %s' if location_filter else ''
    eligible_loc = 'AND s2.location_id = %s' if location_filter else ''
    year_where = 'WHERE pc.period_year = %s' if year_filter else ''

    entry_params = [location_filter] if location_filter else []
    entries = execute_query(f"""
        SELECT pc.id AS cycle_id, pc.start_date, pc.end_date,
               pe.id AS entry_id, pe.staff_id, pe.employee_type_id, pe.leave_dates, pe.deductions,
               pe.gross_pay, pe.net_pay
        FROM payroll_cycles pc
        JOIN payroll_entries pe ON pe.payroll_cycle_id = pc.id AND pe.total_days IS NOT NULL
        {loc_join}
    """, tuple(entry_params) if entry_params else None, fetch=True) or []
    cycle_totals = {}
    for e in entries:
        _resync_entry_leave(e, {'id': e['cycle_id'], 'start_date': e['start_date'], 'end_date': e['end_date']})
        agg = cycle_totals.setdefault(e['cycle_id'], {'calculated_count': 0, 'total_gross_pay': 0.0, 'total_net_pay': 0.0})
        agg['calculated_count'] += 1
        agg['total_gross_pay'] += float(e['gross_pay'] or 0)
        agg['total_net_pay'] += float(e['net_pay'] or 0)

    params = [location_filter] if location_filter else []
    if year_filter:
        params.append(year_filter)

    raw = execute_query(f"""
        SELECT pc.id, pc.name, pc.start_date, pc.end_date, pc.period_month, pc.period_year, pc.status,
               (SELECT COUNT(*) FROM staff s2
                 WHERE s2.is_active = TRUE AND (s2.hire_date IS NULL OR s2.hire_date <= pc.end_date) {eligible_loc}) AS eligible_count
        FROM payroll_cycles pc
        {year_where}
        ORDER BY pc.period_year DESC, pc.period_month DESC
    """, tuple(params) if params else None, fetch=True) or []
    _empty_totals = {'calculated_count': 0, 'total_gross_pay': 0.0, 'total_net_pay': 0.0}
    raw = [{**c, **cycle_totals.get(c['id'], _empty_totals)} for c in raw]

    result = []
    for c in raw:
        if c['status'] == 'completed':
            pending = 0
        else:
            pending = max(0, c['eligible_count'] - c['calculated_count'])
        result.append({**c, 'pending_count': pending, 'is_fully_saved': pending == 0})
    return result


MONTH_PERIODS = ('this_month', 'last_month', '3m', '6m')


def _month_period_bounds(period):
    """Calendar-month boundaries for the Payroll Expense card's filter —
    this module is Pay-Calendar/month-driven, so its trend windows are
    whole calendar months, not raw day counts. Returns
    (cur_from, cur_to, prior_from, prior_to, label); `prior` is always the
    equal-length block of months immediately preceding the current one."""
    today = date.today()

    def shift(y, m, delta):
        idx = y * 12 + (m - 1) + delta
        return idx // 12, idx % 12 + 1

    def bounds(y, m):
        return date(y, m, 1), date(y, m, calendar.monthrange(y, m)[1])

    if period == 'last_month':
        y, m = shift(today.year, today.month, -1)
        cur_from, cur_to = bounds(y, m)
        py, pm = shift(y, m, -1)
        prior_from, prior_to = bounds(py, pm)
        label = f"{calendar.month_name[m]} {y}"
    elif period in ('3m', '6m'):
        span = 3 if period == '3m' else 6
        y0, m0 = shift(today.year, today.month, -(span - 1))
        cur_from, _ = bounds(y0, m0)
        _, cur_to = bounds(today.year, today.month)
        py0, pm0 = shift(y0, m0, -span)
        prior_from, _ = bounds(py0, pm0)
        py1, pm1 = shift(today.year, today.month, -span)
        _, prior_to = bounds(py1, pm1)
        label = f"Last {span} Months"
    else:
        period = 'this_month'
        cur_from, cur_to = bounds(today.year, today.month)
        y, m = shift(today.year, today.month, -1)
        prior_from, prior_to = bounds(y, m)
        label = f"{calendar.month_name[today.month]} {today.year}"

    return cur_from, cur_to, prior_from, prior_to, label


def get_payroll_stats(location_filter='', period='this_month'):
    """Payroll landing-page KPI figures, optionally scoped to a location
    (Total Locations always stays company-wide — see index() for why).

    The Payroll Expense card's window is a calendar-month period (This
    Month / Last Month / 3 Months / 6 Months — see _month_period_bounds),
    matching the rest of the module's Pay-Calendar-driven mental model
    rather than a raw day count. The "prior period" comparison is always
    the equal-length block of months immediately before the current one."""
    stats = {
        'total_employees_all': 0,
        'total_employees_active': 0,
        'total_locations': 0,
        'payroll_expense_amount': 0.0,
        'payroll_expense_prior_amount': 0.0,
        'payroll_expense_pct_change': 0.0,
        'payroll_expense_trend_up': True,
        'payroll_expense_range_label': '',
        'payroll_expense_period': period,
    }

    try:
        loc_clause = 'AND location_id = %s' if location_filter else ''
        loc_params = (location_filter,) if location_filter else ()

        result = execute_query_one(f"SELECT COUNT(*) as count FROM staff WHERE TRUE {loc_clause}", loc_params)
        stats['total_employees_all'] = result['count'] if result else 0

        result = execute_query_one(
            f"SELECT COUNT(*) as count FROM staff WHERE is_active = TRUE {loc_clause}", loc_params)
        stats['total_employees_active'] = result['count'] if result else 0

        result = execute_query_one("SELECT COUNT(*) as count FROM locations")
        stats['total_locations'] = result['count'] if result else 0

        pe_loc_clause = 'AND s.location_id = %s' if location_filter else ''
        cur_from, cur_to, prior_from, prior_to, label = _month_period_bounds(period)
        stats['payroll_expense_range_label'] = label
        stats['payroll_expense_period'] = period

        current_rows = execute_query(f"""
            SELECT pe.id AS entry_id, pe.staff_id, pe.employee_type_id, pe.leave_dates, pe.deductions, pe.net_pay,
                   pc.id AS cycle_id, pc.start_date, pc.end_date
            FROM payroll_entries pe
            JOIN payroll_cycles pc ON pe.payroll_cycle_id = pc.id
            LEFT JOIN staff s ON s.id = pe.staff_id
            WHERE pc.end_date >= %s AND pc.end_date <= %s
              AND pe.total_days IS NOT NULL {pe_loc_clause}
        """, tuple([cur_from, cur_to] + ([location_filter] if location_filter else [])), fetch=True) or []
        # Self-heal each entry before summing (see _resync_entry_leave) — this
        # KPI reads gross/net pay straight from payroll_entries same as the
        # Cycle Detail table did before that fix, so it needs the same
        # protection against showing a stale total after leave is approved
        # (or a conflict resolved) on an already-Saved entry.
        for row in current_rows:
            _resync_entry_leave(row, {'id': row['cycle_id'], 'start_date': row['start_date'], 'end_date': row['end_date']})
        current_val = sum(float(row['net_pay'] or 0) for row in current_rows)

        prior_rows = execute_query(f"""
            SELECT pe.id AS entry_id, pe.staff_id, pe.employee_type_id, pe.leave_dates, pe.deductions, pe.net_pay,
                   pc.id AS cycle_id, pc.start_date, pc.end_date
            FROM payroll_entries pe
            JOIN payroll_cycles pc ON pe.payroll_cycle_id = pc.id
            LEFT JOIN staff s ON s.id = pe.staff_id
            WHERE pc.end_date >= %s AND pc.end_date <= %s
              AND pe.total_days IS NOT NULL {pe_loc_clause}
        """, tuple([prior_from, prior_to] + ([location_filter] if location_filter else [])), fetch=True) or []
        for row in prior_rows:
            _resync_entry_leave(row, {'id': row['cycle_id'], 'start_date': row['start_date'], 'end_date': row['end_date']})
        prior_val = sum(float(row['net_pay'] or 0) for row in prior_rows)

        stats['payroll_expense_amount'] = current_val
        stats['payroll_expense_prior_amount'] = prior_val
        if prior_val > 0:
            stats['payroll_expense_pct_change'] = round((current_val - prior_val) / prior_val * 100, 1)
        else:
            stats['payroll_expense_pct_change'] = 100.0 if current_val > 0 else 0.0
        stats['payroll_expense_trend_up'] = current_val >= prior_val

    except Exception as e:
        print(f"Error getting payroll stats: {e}")

    return stats


@payroll_bp.route('/expense-stats')
@login_required
def expense_stats():
    """AJAX endpoint backing the Payroll Expense KPI card's month-based
    filter — returns just the expense figures so the card can update live
    without a full page reload."""
    location_filter = (request.args.get('location') or '').strip()
    period = (request.args.get('period') or 'this_month').strip()
    if period not in MONTH_PERIODS:
        return jsonify({'success': False, 'message': 'Invalid period'}), 400

    stats = get_payroll_stats(location_filter, period=period)
    return jsonify({
        'success': True,
        'amount': stats['payroll_expense_amount'],
        'prior_amount': stats['payroll_expense_prior_amount'],
        'pct_change': stats['payroll_expense_pct_change'],
        'trend_up': stats['payroll_expense_trend_up'],
        'label': stats['payroll_expense_range_label'],
    })

@payroll_bp.route('/expense-details')
@login_required
def expense_details():
    """Full breakdown behind the Payroll Expense KPI figure: a per-location
    summary plus a per-employee table, for the same period window
    (This Month/Last Month/3M/6M) and location filter the KPI card itself
    uses — see _month_period_bounds/get_payroll_stats, whose date-window
    logic this reuses exactly so the totals always agree."""
    location_filter = (request.args.get('location') or '').strip()
    period = (request.args.get('period') or 'this_month').strip()
    if period not in MONTH_PERIODS:
        period = 'this_month'

    cur_from, cur_to, _, _, label = _month_period_bounds(period)

    loc_clause = 'AND s.location_id = %s' if location_filter else ''
    params = [cur_from, cur_to] + ([location_filter] if location_filter else [])

    employees = execute_query(f"""
        SELECT s.id, pe.staff_id, pe.id AS entry_id, pe.employee_type_id, pe.leave_dates, pe.deductions,
               s.employee_id, s.first_name, s.last_name,
               l.name AS location_name, d.name AS department_name,
               pc.id AS cycle_id, pc.start_date, pc.end_date, pc.name AS cycle_name,
               pe.gross_pay, pe.net_pay
        FROM payroll_entries pe
        JOIN payroll_cycles pc ON pe.payroll_cycle_id = pc.id
        JOIN staff s ON s.id = pe.staff_id
        LEFT JOIN locations l ON s.location_id = l.id
        LEFT JOIN departments d ON s.department_id = d.id
        WHERE pc.end_date >= %s AND pc.end_date <= %s
          AND pe.total_days IS NOT NULL {loc_clause}
        ORDER BY l.name NULLS LAST, s.first_name, s.last_name
    """, tuple(params), fetch=True) or []
    # Same self-heal as get_payroll_stats above — this table reads
    # gross/net pay straight from payroll_entries too.
    for e in employees:
        _resync_entry_leave(e, {'id': e['cycle_id'], 'start_date': e['start_date'], 'end_date': e['end_date']})

    location_summary = {}
    for e in employees:
        key = e['location_name'] or 'No location'
        loc = location_summary.setdefault(key, {'location_name': key, 'employee_count': 0, 'total_net': 0.0, 'total_gross': 0.0})
        loc['employee_count'] += 1
        loc['total_gross'] += float(e['gross_pay'] or 0)
        loc['total_net'] += float(e['net_pay'] or 0)
    location_rows = sorted(location_summary.values(), key=lambda r: -r['total_net'])

    total_net = sum(float(e['net_pay'] or 0) for e in employees)
    total_gross = sum(float(e['gross_pay'] or 0) for e in employees)

    locations = execute_query("SELECT id, name FROM locations ORDER BY name", fetch=True) or []

    # The breadcrumb's "Payroll" segment is a direct, unconditional link to
    # Payroll home (not browser-history navigation), restoring the Pay
    # Calendar selection Home had when its Payroll Expense card was clicked
    # (see index.html) plus this same location/period.
    home_pay_calendar = (request.args.get('pay_calendar') or '').strip()
    back_url = url_for('payroll.index', pay_calendar=home_pay_calendar or 'none',
                        location=location_filter or None, expense_period=period)
    breadcrumbs = [_home_crumb(pay_calendar=home_pay_calendar or 'none', location=location_filter or None,
                                expense_period=period),
                   {'label': 'Payroll Expense Details', 'url': None}]

    return render_template('payroll/expense_details.html',
                            employees=employees, location_rows=location_rows,
                            total_net=total_net, total_gross=total_gross,
                            period=period, label=label, location_filter=location_filter,
                            locations=locations, back_url=back_url, breadcrumbs=breadcrumbs)


# Leave management routes
@payroll_bp.route('/leave')
@login_required
def leave():
    """Leave management dashboard"""
    try:
        # Get leave balances for all employees — ONE row per active employee
        # (not per employee-per-leave-type; there's no per-type breakdown
        # shown here anymore, so a type-level row would just be a silent
        # duplicate). Still starts FROM staff (never FROM leave_balances
        # itself) so every active employee shows up regardless of whether an
        # allocation row exists yet for them.
        #
        # Used is now computed LIVE (Part 1) instead of read from
        # leave_balances.used_days, which only ever changed when someone
        # clicked "Update Balances" (recalculate_leave_balances) — a manual
        # batch step. This CTE reproduces that exact same math
        # (gross approved total_days minus the attendance-conflict
        # adjustment, floored at 0, per staff+leave_type — see
        # recalculate_leave_balances's docstring/comments for why the floor
        # must happen per leave_type BEFORE summing across types, not after)
        # but as a plain SELECT evaluated fresh on every page load, so
        # approving/rejecting a request updates this instantly with no
        # separate recalculation step, ever. Allocated still only comes from
        # whatever leave_balances rows already exist (that parked 0.0 issue
        # is unchanged) — only Used/Remaining are now truly live.
        leave_balances = execute_query("""
            WITH per_type_used AS (
                SELECT lr.staff_id, lr.leave_type_id,
                       GREATEST(
                           COALESCE(SUM(lr.total_days), 0) - COALESCE((
                               -- Half-day leave has been removed (whole days
                               -- only): a legacy 'half_day' resolution row
                               -- from before that removal no longer gets its
                               -- own fractional adjustment — only a full
                               -- 'worked' day is subtracted from Used.
                               SELECT SUM(CASE WHEN c.pay_resolution = 'worked' THEN 1 ELSE 0 END)
                               FROM attendance_leave_conflicts c
                               JOIN leave_requests lr2 ON c.leave_request_id = lr2.id
                               WHERE lr2.staff_id = lr.staff_id AND lr2.leave_type_id = lr.leave_type_id
                                 AND lr2.status = 'approved'
                           ), 0),
                       0) AS used_days
                FROM leave_requests lr
                WHERE lr.status = 'approved'
                GROUP BY lr.staff_id, lr.leave_type_id
            ),
            used_by_staff AS (
                SELECT staff_id, SUM(used_days) AS used_days FROM per_type_used GROUP BY staff_id
            ),
            allocated_by_staff AS (
                SELECT lb.staff_id, SUM(lb.allocated_days) AS allocated_days
                FROM leave_balances lb
                JOIN leave_types lt ON lb.leave_type_id = lt.id AND lt.is_active = TRUE
                WHERE lb.year = %s
                GROUP BY lb.staff_id
            )
            SELECT s.id AS staff_id, s.first_name || ' ' || s.last_name as employee_name,
                   COALESCE(ab.allocated_days, 0) AS allocated_days,
                   COALESCE(ub.used_days, 0) AS used_days,
                   COALESCE(ab.allocated_days, 0) - COALESCE(ub.used_days, 0) AS remaining_days
            FROM staff s
            LEFT JOIN allocated_by_staff ab ON ab.staff_id = s.id
            LEFT JOIN used_by_staff ub ON ub.staff_id = s.id
            WHERE s.is_active = TRUE
            ORDER BY s.last_name, s.first_name
        """, (date.today().year,), fetch=True)

        # Get pending leave requests
        pending_requests = execute_query("""
            SELECT lr.*, s.first_name || ' ' || s.last_name as employee_name,
                   lt.name as leave_type_name, lt.color
            FROM leave_requests lr
            JOIN staff s ON lr.staff_id = s.id
            JOIN leave_types lt ON lr.leave_type_id = lt.id
            WHERE lr.status = 'pending'
            ORDER BY lr.created_at DESC
        """, fetch=True)

        # Count leave approvals completed this month
        approved_this_month = execute_query_one("""
            SELECT COUNT(*) as count
            FROM leave_requests
            WHERE status = 'approved'
              AND approved_at IS NOT NULL
              AND approved_at >= date_trunc('month', CURRENT_DATE)
              AND approved_at < date_trunc('month', CURRENT_DATE) + INTERVAL '1 month'
        """) or {'count': 0}

        # All Leave Requests — every request regardless of status (Pending,
        # Approved, Rejected), so a decision made from the Pending card above
        # stays reviewable afterward instead of just disappearing. Filterable
        # by employee/status/date range via plain GET query params, same
        # pattern as Pay Calendars History's own Year/Location filters
        # (templates/payroll/history.html) — a fresh page load per filter
        # change, no AJAX needed for a table this size.
        filter_employee_id = (request.args.get('employee_id') or '').strip()
        filter_status = (request.args.get('status') or '').strip()
        filter_date_from = (request.args.get('date_from') or '').strip()
        filter_date_to = (request.args.get('date_to') or '').strip()

        history_where = []
        history_params = []
        if filter_employee_id:
            history_where.append('lr.staff_id = %s')
            history_params.append(filter_employee_id)
        if filter_status in ('pending', 'approved', 'rejected'):
            history_where.append('lr.status = %s')
            history_params.append(filter_status)
        if filter_date_from:
            history_where.append('lr.end_date >= %s')
            history_params.append(filter_date_from)
        if filter_date_to:
            history_where.append('lr.start_date <= %s')
            history_params.append(filter_date_to)
        history_clause = ('WHERE ' + ' AND '.join(history_where)) if history_where else ''

        all_leave_requests = execute_query(f"""
            SELECT lr.*, s.first_name || ' ' || s.last_name as employee_name,
                   lt.name as leave_type_name, lt.color,
                   lr.approved_by as approved_by_name
            FROM leave_requests lr
            JOIN staff s ON lr.staff_id = s.id
            JOIN leave_types lt ON lr.leave_type_id = lt.id
            {history_clause}
            ORDER BY lr.created_at DESC
        """, tuple(history_params) if history_params else None, fetch=True) or []

        # Every staff member who has ever submitted a request — not just
        # active ones — so the Employee filter can still find history for
        # someone no longer active, matching "what did I approve for X last
        # month" even after they've left.
        # SELECT DISTINCT on (id, name) already collapses one row per
        # employee at the SQL level (id alone determines uniqueness here),
        # but _dedupe_by_id is applied anyway as a display-level guarantee
        # that's independent of the query shape — see its docstring.
        leave_request_staff = _dedupe_by_id(execute_query("""
            SELECT DISTINCT s.id, s.first_name || ' ' || s.last_name as name
            FROM staff s
            JOIN leave_requests lr ON lr.staff_id = s.id
            ORDER BY name
        """, fetch=True) or [])

        history_filters = {
            'employee_id': filter_employee_id, 'status': filter_status,
            'date_from': filter_date_from, 'date_to': filter_date_to,
        }

        # Needs Review manual UI has been removed — a conflict (approved
        # leave overlapping a day with real logged hours) now auto-resolves
        # to pay_resolution='worked' the moment it's detected (see
        # _detect_leave_attendance_conflicts below), so there's no longer a
        # pending/unresolved state for this page to surface. The
        # attendance_leave_conflicts row itself, and the underlying
        # attendance_records/leave_requests data, are still written exactly
        # as before — only the admin review step is gone.

        breadcrumbs = [_home_crumb(), {'label': 'Leave Management', 'url': None}]
        return render_template('payroll/leave/index.html',
                             leave_balances=leave_balances or [],
                             pending_requests=pending_requests or [],
                             approved_this_month=int(approved_this_month['count']),
                             all_leave_requests=all_leave_requests,
                             leave_request_staff=leave_request_staff,
                             history_filters=history_filters,
                             breadcrumbs=breadcrumbs)

    except Exception as e:
        flash(f'Error loading leave management: {str(e)}', 'error')
        breadcrumbs = [_home_crumb(), {'label': 'Leave Management', 'url': None}]
        return render_template('payroll/leave/index.html', leave_balances=[], pending_requests=[], breadcrumbs=breadcrumbs,
                             all_leave_requests=[], leave_request_staff=[],
                             history_filters={'employee_id': '', 'status': '', 'date_from': '', 'date_to': ''})

@payroll_bp.route('/leave/request', methods=['GET', 'POST'])
@login_required
def leave_request():
    """Submit leave request"""
    if request.method == 'POST':
        staff_id = request.form.get('staff_id')
        leave_type_id = request.form.get('leave_type_id')
        start_date = request.form.get('start_date')
        end_date = request.form.get('end_date')
        reason = request.form.get('reason')

        if not all([staff_id, leave_type_id, start_date, end_date]):
            flash('All fields are required', 'error')
            return redirect(url_for('payroll.leave_request'))

        try:
            # Calculate total days
            start = datetime.strptime(start_date, '%Y-%m-%d').date()
            end = datetime.strptime(end_date, '%Y-%m-%d').date()

            # Part 8: block if this range overlaps this SAME employee's
            # already-approved leave — checked server-side regardless of
            # the frontend (this route also needs its own safety net, not
            # just portal.leave()'s). Pending/Rejected/Cancelled never
            # block; a different employee's approved leave never blocks
            # this one either — see _approved_leave_overlap_dates.
            overlap_dates = _approved_leave_overlap_dates(staff_id, start, end)
            if overlap_dates:
                flash(_format_leave_overlap_error(overlap_dates), 'error')
                return redirect(url_for('payroll.leave_request'))

            # Count business days (excluding weekends)
            total_days = 0
            current_date = start
            while current_date <= end:
                if current_date.weekday() < 5:  # Monday to Friday
                    total_days += 1
                current_date += timedelta(days=1)

            # Insert leave request
            execute_query("""
                INSERT INTO leave_requests (staff_id, leave_type_id, start_date, end_date, total_days, reason)
                VALUES (%s, %s, %s, %s, %s, %s)
            """, (staff_id, leave_type_id, start_date, end_date, total_days, reason))

            flash('Leave request submitted successfully!', 'success')
            return redirect(url_for('payroll.leave'))

        except Exception as e:
            flash(f'Error submitting leave request: {str(e)}', 'error')

    # GET request - show form
    try:
        # Get staff list
        staff = _dedupe_by_id(execute_query(
            "SELECT id, first_name || ' ' || last_name as name FROM staff WHERE is_active = TRUE ORDER BY last_name, first_name",
            fetch=True) or [])

        # Get leave types
        leave_types = execute_query("SELECT id, name, description FROM leave_types WHERE is_active = TRUE ORDER BY name", fetch=True)

        breadcrumbs = [_home_crumb(), _leave_crumb(), {'label': 'Request Leave', 'url': None}]
        return render_template('payroll/leave/request.html', staff=staff or [], leave_types=leave_types or [],
                             breadcrumbs=breadcrumbs)

    except Exception as e:
        flash(f'Error loading leave request form: {str(e)}', 'error')
        breadcrumbs = [_home_crumb(), _leave_crumb(), {'label': 'Request Leave', 'url': None}]
        return render_template('payroll/leave/request.html', staff=[], leave_types=[], breadcrumbs=breadcrumbs)

def _current_reviewer_identity():
    """Who to record in leave_requests.approved_by for the admin acting
    right now — their real Google-account display name, falling back to
    their login email if no name is on the session. Deliberately NOT
    get_current_staff_id(): the acting admin isn't necessarily a staff
    member, and that call auto-provisions a minimal staff record the
    moment one doesn't exist — exactly what produced the EMP006/EMP007
    fake-employee cleanup. approved_by is a plain TEXT column (see
    database.py's init_leave_requests_reviewer_schema) specifically so no
    staff record is ever required just to record who reviewed a request."""
    return (session.get('user_name') or session.get('user_id') or '').strip() or None


def _hours_worked_for_record(record, effective_now):
    """Real worked hours for one attendance_records row — clock_out - clock_in
    if closed out, or hours-so-far if it's still an open clock-in on today's
    date (the exact same "in-progress" computation portal.py's own
    attendance()/home() routes use, so a live conflict reads the same hours
    everywhere). Returns 0 for a stale open clock-in on a past date (no real
    duration to report until it's closed) — never negative.

    Deliberately does NOT subtract break time (see _break_hours_for_date) —
    this feeds _detect_leave_attendance_conflicts, which only needs to know
    "were there any real worked hours at all that day", not the exact
    pay-relevant total; the Attendance/Timesheet/Portal display figures are
    what actually subtract breaks."""
    if not record or not record['clock_in_time']:
        return 0.0
    if record['clock_out_time']:
        return max(0.0, (record['clock_out_time'] - record['clock_in_time']).total_seconds() / 3600)
    if record['record_date'] == effective_now.date():
        return max(0.0, (effective_now - record['clock_in_time']).total_seconds() / 3600)
    return 0.0


def _break_hours_by_date(staff_id, period_start, period_end, effective_now):
    """{date: hours} of On Break time (Part 6) within [period_start,
    period_end] for one staff member — closed breaks count their full
    duration; a still-open break (break_end IS NULL) counts up to
    effective_now if it's today's date, same "in-progress" convention
    _hours_worked_for_record uses for an open clock-in. Tracking-only, same
    as all attendance data: never affects pay (see the Hourly pay-mode
    formula's _worked_hours_by_date, which this deliberately does NOT feed
    into — that formula is out of scope for this change and stays exactly
    as it read attendance_records before breaks existed as a concept).
    Used only to subtract break time out of the Working Hours figure shown
    on the Attendance/Timesheet/Portal pages."""
    rows = execute_query("""
        SELECT record_date, break_start, break_end FROM attendance_breaks
        WHERE staff_id = %s AND record_date BETWEEN %s AND %s
    """, (staff_id, period_start, period_end), fetch=True) or []
    totals = {}
    today = effective_now.date()
    for r in rows:
        end = r['break_end'] or (effective_now if r['record_date'] == today else None)
        if not end:
            continue
        hours = max(0.0, (end - r['break_start']).total_seconds() / 3600)
        totals[r['record_date']] = totals.get(r['record_date'], 0.0) + hours
    return totals


def _current_break_open(staff_id, record_date):
    """The open (break_end IS NULL) attendance_breaks row for this
    staff+date, if any — "currently On Break" is exactly this being not
    None."""
    return execute_query_one(
        "SELECT id, break_start FROM attendance_breaks WHERE staff_id = %s AND record_date = %s AND break_end IS NULL",
        (staff_id, record_date))


def _detect_leave_attendance_conflicts(staff_id, start_date, end_date, leave_request_id):
    """Called right after a leave request is approved (approve_leave below).
    For every date in [start_date, end_date] that ALREADY has real logged
    hours (attendance_records.clock_in_time set, hours > 0), record a
    conflict row instead of letting the leave approval silently overwrite
    what actually happened that day — attendance_records and leave_requests
    are both left completely untouched either way; this only ever ADDS a
    row to attendance_leave_conflicts.

    Auto-resolved to pay_resolution='worked' immediately on insert — there is
    no more manual Needs Review step. This is exactly the same outcome an
    unresolved conflict already defaulted to before (see
    _effective_leave_dates's "'worked'/NULL both exclude it" rule), so this
    is a no-op for pay math, just removing the admin action that used to be
    required to reach it. `resolved_by`/`resolved_at` are stamped too, purely
    for an audit trail of when/how this was decided.

    On conflict (staff+date already has a row — e.g. an overlapping second
    leave request, or an earlier admin resolution from before this change),
    only leave_request_id is refreshed; pay_resolution is never touched here,
    so a pre-existing 'leave'/'half_day' resolution from before this change
    is never silently reset to 'worked'."""
    effective_now = _effective_now()
    records = execute_query("""
        SELECT record_date, clock_in_time, clock_out_time FROM attendance_records
        WHERE staff_id = %s AND record_date BETWEEN %s AND %s AND clock_in_time IS NOT NULL
    """, (staff_id, start_date, end_date), fetch=True) or []

    conflict_dates = []
    for r in records:
        if _hours_worked_for_record(r, effective_now) > 0:
            conflict_dates.append(r['record_date'])

    for conflict_date in conflict_dates:
        execute_query("""
            INSERT INTO attendance_leave_conflicts
                (staff_id, conflict_date, leave_request_id, pay_resolution, resolved_by, resolved_at)
            VALUES (%s, %s, %s, 'worked', 'system (auto-resolved)', CURRENT_TIMESTAMP)
            ON CONFLICT (staff_id, conflict_date) DO UPDATE
                SET leave_request_id = EXCLUDED.leave_request_id
        """, (staff_id, conflict_date, leave_request_id))

    return conflict_dates


def _compute_applied_leave_start(start_date, end_date, conflict_dates):
    """Part 5 — partial multi-day leave conflict resolution. Given the
    dates already recorded as 'worked' conflicts (_detect_leave_attendance_
    conflicts, called just before this), find the first date in
    [start_date, end_date] with NO logged attendance and return it as the
    applied start of the leave. Only a LEADING run of conflicting dates
    trims the start — a conflict date elsewhere in the middle/end of the
    range is still excluded from leave via its own attendance_leave_
    conflicts row (the existing per-date mechanism, unchanged), but does
    NOT further split the applied range; only the range's start moves.
    Returns start_date unchanged (no adjustment) if start_date itself has
    no conflict."""
    conflict_date_set = set(conflict_dates)
    d = start_date
    while d in conflict_date_set and d <= end_date:
        d += timedelta(days=1)
    return d


@payroll_bp.route('/leave/approve/<request_id>', methods=['POST'])
@login_required
def approve_leave(request_id):
    """Approve leave request. Never overwrites attendance: any date in this
    request's range that already has real logged hours is recorded as a
    conflict (attendance_leave_conflicts) instead — see
    _detect_leave_attendance_conflicts, which auto-resolves it to 'worked'
    (a real payable day) immediately, no admin review needed. The leave
    request itself is still approved as normal either way; the underlying
    attendance record for that specific date is untouched."""
    try:
        # Reason is OPTIONAL for Approve (only Reject requires one) — see
        # reject_leave below for the mandatory check.
        comments = (request.form.get('comments') or '').strip() or None

        reviewer = _current_reviewer_identity()

        if not reviewer:
            flash('Could not identify your account. Please log in again.', 'error')
            return redirect(url_for('payroll.leave'))

        leave_request = execute_query_one(
            "SELECT staff_id, start_date, end_date FROM leave_requests WHERE id = %s", (request_id,))
        if not leave_request:
            flash('Leave request not found.', 'error')
            return redirect(url_for('payroll.leave'))

        execute_query("""
            UPDATE leave_requests
            SET status = 'approved', approved_by = %s, approved_at = CURRENT_TIMESTAMP, comments = %s
            WHERE id = %s
        """, (reviewer, comments, request_id))

        conflict_dates = _detect_leave_attendance_conflicts(
            leave_request['staff_id'], leave_request['start_date'], leave_request['end_date'], request_id)

        # Part 5: if the range's leading date(s) already had logged hours,
        # the leave is applied starting from the first date with none —
        # this is purely a display/Pay-Calculator concern (_effective_leave_
        # dates/_approved_leave_request_dates read applied_start_date), no
        # extra "needs review" step, fully automatic like the rest of this
        # conflict resolution.
        applied_start = _compute_applied_leave_start(
            leave_request['start_date'], leave_request['end_date'], conflict_dates)
        applied_start_to_store = applied_start if applied_start != leave_request['start_date'] else None
        execute_query(
            "UPDATE leave_requests SET applied_start_date = %s WHERE id = %s",
            (applied_start_to_store, request_id))

        if applied_start_to_store:
            flash(f"Leave request approved! {leave_request['start_date'].strftime('%b %d, %Y')} through "
                  f"{(applied_start_to_store - timedelta(days=1)).strftime('%b %d, %Y')} already had logged "
                  f"attendance — counted as Worked for pay instead. Leave is applied starting "
                  f"{applied_start_to_store.strftime('%b %d, %Y')}.", 'warning')
        elif conflict_dates:
            flash(f"Leave request approved! {len(conflict_dates)} date(s) already had logged attendance — "
                  f"automatically counted as Worked for pay instead of being overwritten.", 'warning')
        else:
            flash('Leave request approved!', 'success')

    except Exception as e:
        flash(f'Error approving leave request: {str(e)}', 'error')

    return redirect(url_for('payroll.leave'))

@payroll_bp.route('/leave/reject/<request_id>', methods=['POST'])
@login_required
def reject_leave(request_id):
    """Reject leave request"""
    try:
        comments = (request.form.get('comments') or '').strip()
        if not comments:
            return jsonify({'error': 'A reason is required to reject this leave request.'}), 400

        reviewer = _current_reviewer_identity()

        if not reviewer:
            flash('Could not identify your account. Please log in again.', 'error')
            return redirect(url_for('payroll.leave'))

        execute_query("""
            UPDATE leave_requests
            SET status = 'rejected', approved_by = %s, approved_at = CURRENT_TIMESTAMP,
                comments = %s
            WHERE id = %s
        """, (reviewer, comments, request_id))

        flash('Leave request rejected!', 'success')

    except Exception as e:
        flash(f'Error rejecting leave request: {str(e)}', 'error')

    return redirect(url_for('payroll.leave'))


@payroll_bp.route('/leave/history/<staff_id>')
@login_required
def leave_history(staff_id):
    """View leave history for a specific employee"""
    try:
        # Get staff information — no is_active filter: this page must stay
        # reachable for an inactive employee too (e.g. via Employee
        # Profile's own "Leave History" link, which shows both active and
        # inactive staff with no such restriction).
        staff_info = execute_query_one("""
            SELECT s.*, d.name as department_name, l.name as location_name
            FROM staff s
            LEFT JOIN departments d ON s.department_id = d.id
            LEFT JOIN locations l ON s.location_id = l.id
            WHERE s.id = %s
        """, (staff_id,))

        if not staff_info:
            flash('Employee not found', 'error')
            return redirect(url_for('payroll.leave'))

        # Get leave requests history
        leave_requests = execute_query("""
            SELECT lr.*, lt.name as leave_type_name, lt.color,
                   lr.approved_by as approved_by_name
            FROM leave_requests lr
            JOIN leave_types lt ON lr.leave_type_id = lt.id
            WHERE lr.staff_id = %s
            ORDER BY lr.created_at DESC
        """, (staff_id,), fetch=True)

        # Get current leave balances
        leave_balances = execute_query("""
            SELECT lb.*, lt.name as leave_type_name, lt.color
            FROM leave_balances lb
            JOIN leave_types lt ON lb.leave_type_id = lt.id
            WHERE lb.staff_id = %s AND lt.is_active = TRUE
            ORDER BY lt.name
        """, (staff_id,), fetch=True)

        # Calculate leave statistics
        total_requests = len(leave_requests) if leave_requests else 0
        approved_requests = len([r for r in leave_requests if r['status'] == 'approved']) if leave_requests else 0
        pending_requests = len([r for r in leave_requests if r['status'] == 'pending']) if leave_requests else 0
        rejected_requests = len([r for r in leave_requests if r['status'] == 'rejected']) if leave_requests else 0

        total_days_taken = sum([r['total_days'] for r in leave_requests if r['status'] == 'approved']) if leave_requests else 0

        breadcrumbs = [_home_crumb(), _leave_crumb(),
                       {'label': f"{staff_info['first_name']} {staff_info['last_name']} — Leave History", 'url': None}]
        return render_template('payroll/leave/history.html',
                             staff_info=staff_info,
                             leave_requests=leave_requests or [],
                             leave_balances=leave_balances or [],
                             stats={
                                 'total_requests': total_requests,
                                 'approved_requests': approved_requests,
                                 'pending_requests': pending_requests,
                                 'rejected_requests': rejected_requests,
                                 'total_days_taken': total_days_taken
                             }, breadcrumbs=breadcrumbs)

    except Exception as e:
        flash(f'Error loading leave history: {str(e)}', 'error')
        return redirect(url_for('payroll.leave'))

@payroll_bp.route('/leave/types')
@login_required
def leave_types():
    """Manage leave types"""
    try:
        leave_types_data = execute_query("""
            SELECT lt.*,
                   COUNT(lr.id) as usage_count,
                   COUNT(CASE WHEN lr.status = 'approved' THEN 1 END) as approved_count
            FROM leave_types lt
            LEFT JOIN leave_requests lr ON lt.id = lr.leave_type_id
            GROUP BY lt.id
            ORDER BY lt.name
        """, fetch=True)

        breadcrumbs = [_home_crumb(), _leave_crumb(), {'label': 'Leave Types', 'url': None}]
        return render_template('payroll/leave/types.html', leave_types=leave_types_data or [], breadcrumbs=breadcrumbs)

    except Exception as e:
        flash(f'Error loading leave types: {str(e)}', 'error')
        breadcrumbs = [_home_crumb(), _leave_crumb(), {'label': 'Leave Types', 'url': None}]
        return render_template('payroll/leave/types.html', leave_types=[], breadcrumbs=breadcrumbs)

@payroll_bp.route('/leave/types/add', methods=['GET', 'POST'])
@login_required
def add_leave_type():
    """Add new leave type"""
    if request.method == 'POST':
        try:
            name = request.form.get('name')
            code = request.form.get('code')
            description = request.form.get('description')
            is_paid = request.form.get('is_paid') == 'on'
            requires_approval = request.form.get('requires_approval') == 'on'
            max_days_per_year = request.form.get('max_days_per_year')
            carry_forward_days = request.form.get('carry_forward_days')
            color = request.form.get('color', '#157a5e')

            if not all([name, code]):
                flash('Name and code are required', 'error')
                return redirect(url_for('payroll.add_leave_type'))

            # Check if code already exists
            existing = execute_query_one("SELECT id FROM leave_types WHERE code = %s", (code,))
            if existing:
                flash('Leave type code already exists', 'error')
                return redirect(url_for('payroll.add_leave_type'))

            execute_query("""
                INSERT INTO leave_types (name, code, description, is_paid, requires_approval,
                                       max_days_per_year, carry_forward_days, color)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
            """, (name, code, description, is_paid, requires_approval,
                  max_days_per_year, carry_forward_days, color))

            flash('Leave type added successfully!', 'success')
            return redirect(url_for('payroll.leave_types'))

        except Exception as e:
            flash(f'Error adding leave type: {str(e)}', 'error')

    breadcrumbs = [_home_crumb(), _leave_crumb(), {'label': 'Leave Types', 'url': url_for('payroll.leave_types')},
                   {'label': 'Add Leave Type', 'url': None}]
    return render_template('payroll/leave/types/add.html', breadcrumbs=breadcrumbs)

@payroll_bp.route('/leave/types/edit/<type_id>', methods=['GET', 'POST'])
@login_required
def edit_leave_type(type_id):
    """Edit leave type"""
    try:
        leave_type = execute_query_one("SELECT * FROM leave_types WHERE id = %s", (type_id,))
        if not leave_type:
            flash('Leave type not found', 'error')
            return redirect(url_for('payroll.leave_types'))

        if request.method == 'POST':
            name = request.form.get('name')
            code = request.form.get('code')
            description = request.form.get('description')
            is_paid = request.form.get('is_paid') == 'on'
            requires_approval = request.form.get('requires_approval') == 'on'
            max_days_per_year = request.form.get('max_days_per_year')
            carry_forward_days = request.form.get('carry_forward_days')
            color = request.form.get('color', '#157a5e')
            is_active = request.form.get('is_active') == 'on'

            if not all([name, code]):
                flash('Name and code are required', 'error')
                return redirect(url_for('payroll.edit_leave_type', type_id=type_id))

            # Check if code already exists (excluding current type)
            existing = execute_query_one("SELECT id FROM leave_types WHERE code = %s AND id != %s", (code, type_id))
            if existing:
                flash('Leave type code already exists', 'error')
                return redirect(url_for('payroll.edit_leave_type', type_id=type_id))

            execute_query("""
                UPDATE leave_types
                SET name = %s, code = %s, description = %s, is_paid = %s,
                    requires_approval = %s, max_days_per_year = %s,
                    carry_forward_days = %s, color = %s, is_active = %s,
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = %s
            """, (name, code, description, is_paid, requires_approval,
                  max_days_per_year, carry_forward_days, color, is_active, type_id))

            flash('Leave type updated successfully!', 'success')
            return redirect(url_for('payroll.leave_types'))

        breadcrumbs = [_home_crumb(), _leave_crumb(), {'label': 'Leave Types', 'url': url_for('payroll.leave_types')},
                       {'label': f"Edit: {leave_type['name']}", 'url': None}]
        return render_template('payroll/leave/types/edit.html', leave_type=leave_type, breadcrumbs=breadcrumbs)

    except Exception as e:
        flash(f'Error loading leave type: {str(e)}', 'error')
        return redirect(url_for('payroll.leave_types'))

@payroll_bp.route('/leave/types/delete/<type_id>', methods=['POST'])
@login_required
def delete_leave_type(type_id):
    """Delete leave type"""
    try:
        # Check if leave type is being used
        usage_count = execute_query_one("""
            SELECT COUNT(*) as count FROM leave_requests WHERE leave_type_id = %s
        """, (type_id,))

        if usage_count and usage_count['count'] > 0:
            flash('Cannot delete leave type that is being used in leave requests', 'error')
            return redirect(url_for('payroll.leave_types'))

        execute_query("DELETE FROM leave_types WHERE id = %s", (type_id,))
        flash('Leave type deleted successfully!', 'success')

    except Exception as e:
        flash(f'Error deleting leave type: {str(e)}', 'error')

    return redirect(url_for('payroll.leave_types'))

@payroll_bp.route('/leave/holidays')
@login_required
def holidays():
    """Manage holidays"""
    try:
        holidays_data = execute_query("""
            SELECT h.*,
                   EXTRACT(YEAR FROM h.date) as year,
                   CASE
                       WHEN h.is_recurring THEN 'Recurring'
                       ELSE 'One-time'
                   END as type_label
            FROM holidays h
            ORDER BY h.date DESC
        """, fetch=True)

        # Group by year for display
        holidays_by_year = {}
        if holidays_data:
            for holiday in holidays_data:
                year = holiday['year']
                if year not in holidays_by_year:
                    holidays_by_year[year] = []
                holidays_by_year[year].append(holiday)

        breadcrumbs = [_home_crumb(), _leave_crumb(), {'label': 'Holidays', 'url': None}]
        return render_template('payroll/leave/holidays.html',
                             holidays=holidays_data or [],
                             holidays_by_year=holidays_by_year, breadcrumbs=breadcrumbs)

    except Exception as e:
        flash(f'Error loading holidays: {str(e)}', 'error')
        breadcrumbs = [_home_crumb(), _leave_crumb(), {'label': 'Holidays', 'url': None}]
        return render_template('payroll/leave/holidays.html', holidays=[], holidays_by_year={}, breadcrumbs=breadcrumbs)

@payroll_bp.route('/leave/holidays/add', methods=['GET', 'POST'])
@login_required
def add_holiday():
    """Add new holiday"""
    if request.method == 'POST':
        try:
            name = request.form.get('name')
            date = request.form.get('date')
            description = request.form.get('description')
            is_recurring = request.form.get('is_recurring') == 'on'

            if not all([name, date]):
                flash('Name and date are required', 'error')
                return redirect(url_for('payroll.add_holiday'))

            execute_query("""
                INSERT INTO holidays (name, date, description, is_recurring)
                VALUES (%s, %s, %s, %s)
            """, (name, date, description, is_recurring))

            flash('Holiday added successfully!', 'success')
            return redirect(url_for('payroll.holidays'))

        except Exception as e:
            flash(f'Error adding holiday: {str(e)}', 'error')

    breadcrumbs = [_home_crumb(), _leave_crumb(), {'label': 'Holidays', 'url': url_for('payroll.holidays')},
                   {'label': 'Add Holiday', 'url': None}]
    return render_template('payroll/leave/holidays/add.html', breadcrumbs=breadcrumbs)

@payroll_bp.route('/leave/holidays/edit/<holiday_id>', methods=['GET', 'POST'])
@login_required
def edit_holiday(holiday_id):
    """Edit holiday"""
    try:
        holiday = execute_query_one("SELECT * FROM holidays WHERE id = %s", (holiday_id,))
        if not holiday:
            flash('Holiday not found', 'error')
            return redirect(url_for('payroll.holidays'))

        if request.method == 'POST':
            name = request.form.get('name')
            date = request.form.get('date')
            description = request.form.get('description')
            is_recurring = request.form.get('is_recurring') == 'on'
            is_active = request.form.get('is_active') == 'on'

            if not all([name, date]):
                flash('Name and date are required', 'error')
                return redirect(url_for('payroll.edit_holiday', holiday_id=holiday_id))

            execute_query("""
                UPDATE holidays
                SET name = %s, date = %s, description = %s,
                    is_recurring = %s, is_active = %s,
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = %s
            """, (name, date, description, is_recurring, is_active, holiday_id))

            flash('Holiday updated successfully!', 'success')
            return redirect(url_for('payroll.holidays'))

        breadcrumbs = [_home_crumb(), _leave_crumb(), {'label': 'Holidays', 'url': url_for('payroll.holidays')},
                       {'label': f"Edit: {holiday['name']}", 'url': None}]
        return render_template('payroll/leave/holidays/edit.html', holiday=holiday, breadcrumbs=breadcrumbs)

    except Exception as e:
        flash(f'Error loading holiday: {str(e)}', 'error')
        return redirect(url_for('payroll.holidays'))

@payroll_bp.route('/leave/holidays/delete/<holiday_id>', methods=['POST'])
@login_required
def delete_holiday(holiday_id):
    """Delete holiday"""
    try:
        execute_query("DELETE FROM holidays WHERE id = %s", (holiday_id,))
        flash('Holiday deleted successfully!', 'success')

    except Exception as e:
        flash(f'Error deleting holiday: {str(e)}', 'error')

    return redirect(url_for('payroll.holidays'))

@payroll_bp.route('/leave/holidays/generate/<year>', methods=['POST'])
@login_required
def generate_recurring_holidays(year):
    """Generate recurring holidays for a specific year"""
    try:
        # Get all recurring holidays
        recurring_holidays = execute_query("""
            SELECT name, EXTRACT(MONTH FROM date) as month, EXTRACT(DAY FROM date) as day, description
            FROM holidays
            WHERE is_recurring = TRUE AND is_active = TRUE
        """, fetch=True)

        if recurring_holidays:
            generated_count = 0
            for holiday in recurring_holidays:
                try:
                    holiday_date = f"{year}-{holiday['month']:02d}-{holiday['day']:02d}"

                    # Check if holiday already exists for this year
                    existing = execute_query_one("""
                        SELECT id FROM holidays
                        WHERE name = %s AND EXTRACT(YEAR FROM date) = %s
                    """, (holiday['name'], year))

                    if not existing:
                        execute_query("""
                            INSERT INTO holidays (name, date, description, is_recurring, is_active)
                            VALUES (%s, %s, %s, %s, %s)
                        """, (holiday['name'], holiday_date, holiday['description'], True, True))
                        generated_count += 1

                except Exception as e:
                    # Skip invalid dates (like Feb 29 on non-leap years)
                    continue

            flash(f'Generated {generated_count} recurring holidays for {year}!', 'success')
        else:
            flash('No recurring holidays found to generate', 'warning')

    except Exception as e:
        flash(f'Error generating holidays: {str(e)}', 'error')

    return redirect(url_for('payroll.holidays'))

@payroll_bp.route('/leave/balances')
@login_required
def leave_balances():
    """Manage leave balances"""
    try:
        # Get all staff with their leave balances
        staff_with_balances = execute_query("""
            SELECT s.id, s.first_name, s.last_name, s.employee_id, s.email,
                   s.department_id, d.name as department_name,
                   COUNT(DISTINCT lb.leave_type_id) as leave_types_count,
                   COALESCE(SUM(lb.allocated_days), 0) as total_allocated,
                   COALESCE(SUM(lb.used_days), 0) as total_used,
                   COALESCE(SUM(lb.remaining_days), 0) as total_remaining
            FROM staff s
            LEFT JOIN departments d ON s.department_id = d.id
            LEFT JOIN leave_balances lb ON s.id = lb.staff_id
            WHERE s.is_active = TRUE
            GROUP BY s.id, s.first_name, s.last_name, s.employee_id, s.email, s.department_id, d.name
            ORDER BY s.first_name, s.last_name
        """, fetch=True)

        breadcrumbs = [_home_crumb(), _leave_crumb(), {'label': 'Leave Balances', 'url': None}]
        return render_template('payroll/leave/balances.html',
                             staff_list=staff_with_balances or [], breadcrumbs=breadcrumbs)

    except Exception as e:
        flash(f'Error loading leave balances: {str(e)}', 'error')
        breadcrumbs = [_home_crumb(), _leave_crumb(), {'label': 'Leave Balances', 'url': None}]
        return render_template('payroll/leave/balances.html', staff_list=[], breadcrumbs=breadcrumbs)

@payroll_bp.route('/leave/balances/edit/<staff_id>')
@login_required
def edit_leave_balances_form(staff_id):
    """Get edit form for leave balances"""
    try:
        # Get staff information
        staff = execute_query_one("""
            SELECT s.*, d.name as department_name
            FROM staff s
            LEFT JOIN departments d ON s.department_id = d.id
            WHERE s.id = %s AND s.is_active = TRUE
        """, (staff_id,))

        if not staff:
            return '<div class="alert alert-danger">Employee not found</div>'

        # Get all active leave types
        leave_types = execute_query("""
            SELECT lt.id, lt.name, lt.code, lt.max_days_per_year, lt.carry_forward_days
            FROM leave_types lt
            WHERE lt.is_active = TRUE
            ORDER BY lt.name
        """, fetch=True)

        # Get current balances for this staff
        current_balances = {}
        if leave_types:
            balances = execute_query("""
                SELECT leave_type_id, allocated_days, used_days, remaining_days
                FROM leave_balances
                WHERE staff_id = %s
            """, (staff_id,), fetch=True)

            for balance in balances:
                current_balances[balance['leave_type_id']] = balance

        return render_template('payroll/leave/balances/edit.html',
                             staff=staff,
                             leave_types=leave_types or [],
                             current_balances=current_balances)

    except Exception as e:
        return f'<div class="alert alert-danger">Error loading balances: {str(e)}</div>'

@payroll_bp.route('/leave/balances/update/<staff_id>', methods=['POST'])
@login_required
def update_leave_balance(staff_id):
    """Update leave balance for a specific employee"""
    try:
        # Verify staff exists
        staff = execute_query_one("SELECT * FROM staff WHERE id = %s AND is_active = TRUE", (staff_id,))
        if not staff:
            flash('Employee not found', 'error')
            return redirect(url_for('payroll.leave_balances'))

        # Get all active leave types
        leave_types = execute_query("""
            SELECT lt.id, lt.name, lt.code, lt.max_days_per_year, lt.carry_forward_days
            FROM leave_types lt
            WHERE lt.is_active = TRUE
            ORDER BY lt.name
        """, fetch=True)

        if not leave_types:
            flash('No active leave types found', 'warning')
            return redirect(url_for('payroll.leave_balances'))

        updated_count = 0

        for leave_type in leave_types:
            allocated_days = request.form.get(f'allocated_{leave_type["id"]}')
            if allocated_days is not None:
                allocated_days = float(allocated_days) if allocated_days else 0

                # Check if balance already exists
                existing_balance = execute_query_one("""
                    SELECT id FROM leave_balances
                    WHERE staff_id = %s AND leave_type_id = %s
                """, (staff_id, leave_type['id']))

                if existing_balance:
                    # Update existing balance
                    execute_query("""
                        UPDATE leave_balances
                        SET allocated_days = %s, updated_at = CURRENT_TIMESTAMP
                        WHERE staff_id = %s AND leave_type_id = %s
                    """, (allocated_days, staff_id, leave_type['id']))
                else:
                    # Create new balance. year is NOT NULL with no default —
                    # pre-existing bug found while verifying the used_days
                    # fix below: this INSERT always failed for any staff
                    # member who never had a leave_balances row before,
                    # regardless of leave/attendance conflicts.
                    execute_query("""
                        INSERT INTO leave_balances (staff_id, leave_type_id, year, allocated_days, used_days, remaining_days)
                        VALUES (%s, %s, %s, %s, 0, %s)
                    """, (staff_id, leave_type['id'], date.today().year, allocated_days, allocated_days))

                updated_count += 1

        flash(f'Updated leave balances for {staff["first_name"]} {staff["last_name"]}!', 'success')
        return redirect(url_for('payroll.leave_balances'))

    except Exception as e:
        flash(f'Error updating leave balance: {str(e)}', 'error')
        return redirect(url_for('payroll.leave_balances'))

@payroll_bp.route('/leave/balances/recalculate', methods=['POST'])
@login_required
def recalculate_leave_balances():
    """Recalculate all leave balances based on approved leave requests"""
    try:
        # Get all active staff
        staff_list = execute_query("SELECT id FROM staff WHERE is_active = TRUE", fetch=True)

        if not staff_list:
            flash('No active employees found', 'warning')
            return redirect(url_for('payroll.leave_balances'))

        total_updated = 0

        for staff in staff_list:
            staff_id = staff['id']

            # Get all active leave types
            leave_types = execute_query("SELECT id, name FROM leave_types WHERE is_active = TRUE", fetch=True)

            for leave_type in leave_types:
                leave_type_id = leave_type['id']

                # Calculate used days from approved leave requests, minus any
                # date within them that's resolved as Worked (-1) in
                # attendance_leave_conflicts — otherwise a day the employee
                # actually worked would still count against their leave
                # balance just because the request covering it was approved
                # before the conflict was caught. A conflict is now
                # auto-resolved to 'worked' the moment it's detected (see
                # _detect_leave_attendance_conflicts) rather than sitting
                # unresolved pending manual admin review, so this subtracts
                # essentially every conflict date automatically. Half-day
                # leave has been removed (whole days only): a legacy
                # 'half_day' resolution row no longer gets its own
                # fractional adjustment.
                used_days_row = execute_query_one("""
                    SELECT COALESCE(SUM(lr.total_days), 0) as gross_used,
                           COALESCE((
                               SELECT SUM(CASE WHEN c.pay_resolution = 'worked' THEN 1 ELSE 0 END)
                               FROM attendance_leave_conflicts c
                               JOIN leave_requests lr2 ON c.leave_request_id = lr2.id
                               WHERE lr2.staff_id = %s AND lr2.leave_type_id = %s AND lr2.status = 'approved'
                           ), 0) as resolved_adjustment
                    FROM leave_requests lr
                    WHERE lr.staff_id = %s AND lr.leave_type_id = %s AND lr.status = 'approved'
                """, (staff_id, leave_type_id, staff_id, leave_type_id))

                used_days = 0
                if used_days_row:
                    used_days = max(0, float(used_days_row['gross_used']) - float(used_days_row['resolved_adjustment']))

                # Get current allocated days
                current_balance = execute_query_one("""
                    SELECT allocated_days FROM leave_balances
                    WHERE staff_id = %s AND leave_type_id = %s
                """, (staff_id, leave_type_id))

                allocated_days = current_balance['allocated_days'] if current_balance else 0
                remaining_days = allocated_days - used_days

                # Update or create balance
                if current_balance:
                    execute_query("""
                        UPDATE leave_balances
                        SET used_days = %s, remaining_days = %s, updated_at = CURRENT_TIMESTAMP
                        WHERE staff_id = %s AND leave_type_id = %s
                    """, (used_days, remaining_days, staff_id, leave_type_id))
                else:
                    # Only create balance if there are allocated days or used days.
                    # year is NOT NULL with no default — see the identical fix/
                    # note in update_leave_balance above.
                    if allocated_days > 0 or used_days > 0:
                        execute_query("""
                            INSERT INTO leave_balances (staff_id, leave_type_id, year, allocated_days, used_days, remaining_days)
                            VALUES (%s, %s, %s, %s, %s, %s)
                        """, (staff_id, leave_type_id, date.today().year, allocated_days, used_days, remaining_days))

                total_updated += 1

        flash(f'Recalculated leave balances for {len(staff_list)} employees!', 'success')
        return redirect(url_for('payroll.leave_balances'))

    except Exception as e:
        flash(f'Error recalculating leave balances: {str(e)}', 'error')
        return redirect(url_for('payroll.leave_balances'))

# Reporting routes
@payroll_bp.route('/reports')
@login_required
def reports():
    """Reports index page"""
    breadcrumbs = [_home_crumb(), {'label': 'Reports', 'url': None}]
    return render_template('payroll/reports/index.html', breadcrumbs=breadcrumbs)

@payroll_bp.route('/reports/leave')
@login_required
def leave_reports():
    """Leave reports and analytics"""
    try:
        export = request.args.get('export')

        # Leave usage summary by type
        leave_usage = execute_query("""
            SELECT lt.name as leave_type_name, lt.color,
                   COUNT(lr.id) as total_requests,
                   COUNT(CASE WHEN lr.status = 'approved' THEN 1 END) as approved_requests,
                   SUM(CASE WHEN lr.status = 'approved' THEN lr.total_days ELSE 0 END) as total_days_taken,
                   AVG(CASE WHEN lr.status = 'approved' THEN lr.total_days ELSE NULL END) as avg_days_per_request
            FROM leave_types lt
            LEFT JOIN leave_requests lr ON lt.id = lr.leave_type_id
            WHERE lt.is_active = TRUE
            GROUP BY lt.id, lt.name, lt.color
            ORDER BY total_days_taken DESC NULLS LAST
        """, fetch=True)

        # Leave requests by month (last 12 months)
        monthly_leave = execute_query("""
            SELECT
                TO_CHAR(lr.created_at, 'YYYY-MM') as month,
                TO_CHAR(lr.created_at, 'Month YYYY') as month_name,
                COUNT(lr.id) as total_requests,
                COUNT(CASE WHEN lr.status = 'approved' THEN 1 END) as approved_requests,
                SUM(CASE WHEN lr.status = 'approved' THEN lr.total_days ELSE 0 END) as total_days
            FROM leave_requests lr
            WHERE lr.created_at >= CURRENT_DATE - INTERVAL '12 months'
            GROUP BY TO_CHAR(lr.created_at, 'YYYY-MM'), TO_CHAR(lr.created_at, 'Month YYYY')
            ORDER BY month DESC
        """, fetch=True)

        # Department leave usage
        dept_leave = execute_query("""
            SELECT d.name as department_name,
                   COUNT(lr.id) as total_requests,
                   COUNT(CASE WHEN lr.status = 'approved' THEN 1 END) as approved_requests,
                   SUM(CASE WHEN lr.status = 'approved' THEN lr.total_days ELSE 0 END) as total_days_taken
            FROM departments d
            LEFT JOIN staff s ON d.id = s.department_id
            LEFT JOIN leave_requests lr ON s.id = lr.staff_id
            GROUP BY d.id, d.name
            ORDER BY total_days_taken DESC NULLS LAST
        """, fetch=True)

        if export == 'csv':
            import csv
            import io

            total_requests = sum([(u['total_requests'] or 0) for u in leave_usage]) if leave_usage else 0
            total_approved = sum([(u['approved_requests'] or 0) for u in leave_usage]) if leave_usage else 0
            total_days = sum([(u['total_days_taken'] or 0) for u in leave_usage]) if leave_usage else 0
            approval_rate = (total_approved / total_requests * 100) if total_requests else 0

            output = io.StringIO()
            writer = csv.writer(output)

            writer.writerow(['Leave Analytics Report'])
            writer.writerow(['Generated On', datetime.now().strftime('%Y-%m-%d %H:%M:%S')])
            writer.writerow([''])

            writer.writerow(['Summary'])
            writer.writerow(['Total Requests', total_requests])
            writer.writerow(['Total Approved', total_approved])
            writer.writerow(['Total Days Taken', f"{total_days:.0f}"])
            writer.writerow(['Approval Rate', f"{approval_rate:.2f}%"])
            writer.writerow([''])

            writer.writerow(['Leave Usage by Type'])
            writer.writerow(['Leave Type', 'Total Requests', 'Approved Requests', 'Total Days Taken', 'Avg Days/Request', 'Approval Rate %'])
            if leave_usage:
                for usage in leave_usage:
                    total_req = usage['total_requests'] or 0
                    approved_req = usage['approved_requests'] or 0
                    days_taken = usage['total_days_taken'] or 0
                    avg_days = usage['avg_days_per_request'] or 0
                    rate = (approved_req / total_req * 100) if total_req else 0
                    writer.writerow([
                        usage['leave_type_name'],
                        total_req,
                        approved_req,
                        f"{days_taken:.0f}",
                        f"{avg_days:.1f}",
                        f"{rate:.2f}"
                    ])
            writer.writerow([''])

            writer.writerow(['Monthly Leave Trends (Last 12 Months)'])
            writer.writerow(['Month', 'Total Requests', 'Approved', 'Total Days', 'Approval Rate %'])
            if monthly_leave:
                for month in monthly_leave:
                    total_req = month['total_requests'] or 0
                    approved_req = month['approved_requests'] or 0
                    days_taken = month['total_days'] or 0
                    rate = (approved_req / total_req * 100) if total_req else 0
                    writer.writerow([
                        month['month_name'],
                        total_req,
                        approved_req,
                        f"{days_taken:.0f}",
                        f"{rate:.2f}"
                    ])
            writer.writerow([''])

            writer.writerow(['Department Leave Usage'])
            writer.writerow(['Department', 'Total Requests', 'Approved Requests', 'Total Days Taken'])
            if dept_leave:
                for dept in dept_leave:
                    writer.writerow([
                        dept['department_name'],
                        dept['total_requests'] or 0,
                        dept['approved_requests'] or 0,
                        f"{(dept['total_days_taken'] or 0):.0f}"
                    ])

            output.seek(0)
            response = current_app.response_class(
                output.getvalue(),
                mimetype='application/vnd.ms-excel',
                direct_passthrough=True
            )
            filename = f"leave-analytics-{datetime.now().strftime('%Y%m%d-%H%M%S')}.csv"
            response.headers['Content-Disposition'] = f'attachment; filename={filename}'
            return response

        breadcrumbs = [_home_crumb(), _reports_crumb(), {'label': 'Leave Reports', 'url': None}]
        return render_template('payroll/reports/leave.html',
                             leave_usage=leave_usage or [],
                             monthly_leave=monthly_leave or [],
                             dept_leave=dept_leave or [], breadcrumbs=breadcrumbs)

    except Exception as e:
        flash(f'Error loading leave reports: {str(e)}', 'error')
        breadcrumbs = [_home_crumb(), _reports_crumb(), {'label': 'Leave Reports', 'url': None}]
        return render_template('payroll/reports/leave.html', leave_usage=[], monthly_leave=[], dept_leave=[],
                             breadcrumbs=breadcrumbs)

@payroll_bp.route('/reports/timesheets')
@login_required
def timesheet_reports():
    """Timesheet reports and analytics"""
    try:
        # Timesheet summary by month
        monthly_hours = execute_query("""
            SELECT
                TO_CHAR(t.date, 'YYYY-MM') as month,
                TO_CHAR(t.date, 'Month YYYY') as month_name,
                COUNT(DISTINCT t.id) as total_entries,
                COUNT(DISTINCT t.staff_id) as active_employees,
                SUM(t.total_hours) as total_hours,
                AVG(t.total_hours) as avg_hours_per_entry,
                SUM(t.regular_hours) as regular_hours,
                SUM(t.break_hours) as break_hours
            FROM timesheets t
            WHERE t.date >= CURRENT_DATE - INTERVAL '12 months'
            GROUP BY TO_CHAR(t.date, 'YYYY-MM'), TO_CHAR(t.date, 'Month YYYY')
            ORDER BY month DESC
        """, fetch=True)

        # Department hours summary
        dept_hours = execute_query("""
            SELECT d.name as department_name,
                   COUNT(DISTINCT t.id) as total_entries,
                   COUNT(DISTINCT t.staff_id) as employees,
                   SUM(t.total_hours) as total_hours,
                   AVG(t.total_hours) as avg_hours_per_entry
            FROM departments d
            LEFT JOIN staff s ON d.id = s.department_id
            LEFT JOIN timesheets t ON s.id = t.staff_id
            WHERE t.date >= CURRENT_DATE - INTERVAL '3 months'
            GROUP BY d.id, d.name
            ORDER BY total_hours DESC NULLS LAST
        """, fetch=True)

        # Weekly hours trend (last 12 weeks)
        weekly_trend = execute_query("""
            SELECT
                TO_CHAR(t.date, 'IYYY-IW') as week,
                TO_CHAR(t.date, 'Mon DD, YYYY') as week_start,
                COUNT(DISTINCT t.id) as entries,
                SUM(t.total_hours) as total_hours,
                AVG(t.total_hours) as avg_hours
            FROM timesheets t
            WHERE t.date >= CURRENT_DATE - INTERVAL '12 weeks'
            GROUP BY TO_CHAR(t.date, 'IYYY-IW'), TO_CHAR(t.date, 'Mon DD, YYYY')
            ORDER BY week DESC
        """, fetch=True)

        breadcrumbs = [_home_crumb(), _reports_crumb(), {'label': 'Timesheet Reports', 'url': None}]
        return render_template('payroll/reports/timesheets.html',
                             monthly_hours=monthly_hours or [],
                             dept_hours=dept_hours or [],
                             weekly_trend=weekly_trend or [], breadcrumbs=breadcrumbs)

    except Exception as e:
        flash(f'Error loading timesheet reports: {str(e)}', 'error')
        breadcrumbs = [_home_crumb(), _reports_crumb(), {'label': 'Timesheet Reports', 'url': None}]
        return render_template('payroll/reports/timesheets.html', monthly_hours=[], dept_hours=[], weekly_trend=[],
                             breadcrumbs=breadcrumbs)

# Payroll processing routes
@payroll_bp.route('/payroll-cycles', methods=['GET', 'POST'])
@login_required
def payroll_cycles():
    """Create a Pay Calendar (month + year, e.g. "August 2026") — replaces
    the old arbitrary Start/End/Pay Date entry. The period is derived
    entirely from month+year: day 1 through the real last day of that
    calendar month, pay date defaulting to the 5th of the following month.
    GET redirects to the merged landing page (payroll/index.html), which
    hosts the Pay Calendar list."""
    if request.method == 'POST':
        try:
            try:
                month = int(request.form.get('month'))
                year = int(request.form.get('year'))
            except (TypeError, ValueError):
                return jsonify({'success': False, 'message': 'Pick a month and year.'}), 400
            if not (1 <= month <= 12):
                return jsonify({'success': False, 'message': 'Invalid month.'}), 400

            # No duplicates for the same month+year — checked here for a
            # clear message, and enforced for real by the DB's UNIQUE
            # constraint on (period_month, period_year) as the backstop.
            existing = execute_query_one(
                "SELECT id, name FROM payroll_cycles WHERE period_month = %s AND period_year = %s",
                (month, year))
            if existing:
                return jsonify({'success': False, 'message': (
                    f"A Pay Calendar for {existing['name']} already exists. Select it from the list instead."
                )}), 400

            start_date = date(year, month, 1)
            last_day = calendar.monthrange(year, month)[1]
            end_date = start_date.replace(day=last_day)
            pay_month = month + 1
            pay_year = year + (1 if pay_month > 12 else 0)
            pay_month = 1 if pay_month > 12 else pay_month
            pay_date = date(pay_year, pay_month, 5)
            cycle_name = f"{calendar.month_name[month]} {year}"

            cycle_id = str(uuid.uuid4())
            execute_query("""
                INSERT INTO payroll_cycles (id, name, start_date, end_date, pay_date, status, period_month, period_year)
                VALUES (%s, %s, %s, %s, %s, 'draft', %s, %s)
            """, (cycle_id, cycle_name, start_date, end_date, pay_date, month, year))

            return jsonify({'success': True, 'message': f'{cycle_name} Pay Calendar created successfully!',
                             'cycle_id': cycle_id, 'calendar_name': cycle_name})

        except Exception as e:
            return jsonify({'success': False, 'message': f'Error creating Pay Calendar: {str(e)}'}), 500

    # The Pay Calendar list now lives on the merged landing page (index()) —
    # nothing links to a GET here anymore, but keep it working (redirect
    # instead of 404) in case of an old bookmark/link.
    return redirect(url_for('payroll.index'))

def _load_cycle_view_data(cycle_id, location_filter=None):
    """Shared by the full Cycle Detail page, its AJAX refresh partial, and
    the Payroll home page's Pay Calendar selection (optionally narrowed to
    one location there via `location_filter`).

    Two-state system: every employee is either "Pending" (no entry yet) or
    "Saved" (has an entry — always editable, no locking, no third
    "Processed" state). Each employee is saved individually via their own
    row action; there is no bulk finalize action.

    The roster itself is still locked in once a cycle is fully saved —
    payroll_cycles.status flips to 'completed' the moment every eligible
    employee has an entry. This is unrelated to per-employee editability
    (which never locks): it only protects a completed cycle's historical
    MEMBERSHIP from later Active/Inactive toggles on unrelated staff — e.g.
    reactivating someone after a cycle has closed doesn't retroactively
    make them (or anyone else) appear/disappear from that closed cycle's
    roster. While a cycle is still open, the Pending roster is "currently
    active AND hired on/before this cycle's period", unioned with anyone
    who already has an entry (so someone Saved while active who later goes
    inactive mid-cycle doesn't lose their existing record)."""
    cycle = execute_query_one("SELECT * FROM payroll_cycles WHERE id = %s", (cycle_id,))
    if not cycle:
        return None, None, None, None

    loc_clause = 'AND s.location_id = %s' if location_filter else ''
    loc_params = (location_filter,) if location_filter else ()

    if cycle['status'] == 'completed':
        # A "completed" lock is a one-way snapshot taken the moment every
        # THEN-eligible employee had an entry — but eligibility can change
        # afterward (a staff record added, reactivated, or hire_date
        # corrected). If that leaves a currently-active, already-hired
        # employee with no entry, the lock must not permanently strand them
        # with no way to be configured (no row = no Configure button) —
        # that violates this module's whole no-hard-locking philosophy
        # (every entry stays editable/correctable forever). Reopen the
        # cycle the moment such a gap is detected; it re-locks itself
        # automatically below once that employee is actually saved.
        gap = execute_query_one(f"""
            SELECT s.id FROM staff s
            LEFT JOIN payroll_entries pe
                   ON pe.staff_id = s.id AND pe.payroll_cycle_id = %s AND pe.total_days IS NOT NULL
            WHERE s.is_active = TRUE AND (s.hire_date IS NULL OR s.hire_date <= %s) AND pe.id IS NULL
            LIMIT 1
        """, (cycle_id, cycle['end_date']))
        if gap:
            execute_query("UPDATE payroll_cycles SET status = 'draft' WHERE id = %s", (cycle_id,))
            cycle = {**cycle, 'status': 'draft'}

    if cycle['status'] == 'completed':
        # Membership locked: exactly the staff who have a real entry for
        # this cycle, regardless of their current is_active status either
        # way. Their entry itself is still always editable (see Actions).
        join_clause = 'JOIN payroll_entries pe ON pe.staff_id = s.id AND pe.payroll_cycle_id = %s AND pe.total_days IS NOT NULL'
        where_clause = f'WHERE TRUE {loc_clause}'
    else:
        # Open: currently-active-and-already-hired staff (the live Pending
        # pool) UNIONed with anyone who already has an entry (so someone who
        # was Saved while active, then went inactive mid-cycle, doesn't
        # lose their existing record).
        join_clause = 'LEFT JOIN payroll_entries pe ON pe.staff_id = s.id AND pe.payroll_cycle_id = %s AND pe.total_days IS NOT NULL'
        where_clause = f"""WHERE ((s.is_active = TRUE AND (s.hire_date IS NULL OR s.hire_date <= %s)) OR pe.id IS NOT NULL) {loc_clause}"""

    # Placeholder order must match their appearance in the SQL text below:
    # join_clause's %s (cycle_id), then where_clause's hire_date-cutoff %s
    # (only for an open cycle), then its location %s (only when filtering
    # by location).
    params = [cycle_id]
    if cycle['status'] != 'completed':
        params.append(cycle['end_date'])
    params.extend(loc_params)

    entries = execute_query(f"""
        SELECT s.id AS staff_id, s.first_name, s.last_name, s.employee_id, s.is_active,
               COALESCE(pov.pay_mode, 'monthly') AS pay_mode,
               d.name AS department_name, pos.title AS position_title,
               l.name AS location_name,
               pe.id AS entry_id, pe.employee_type_id, pe.total_days, pe.leave_days, pe.payable_days,
               pe.per_day_rate, pe.gross_pay, pe.net_pay, pe.deductions, pe.status,
               pe.total_working_hours, pe.leave_dates
        FROM staff s
        LEFT JOIN payroll_profile_overrides pov ON pov.staff_id = s.id
        LEFT JOIN departments d ON s.department_id = d.id
        LEFT JOIN positions pos ON s.position_id = pos.id
        LEFT JOIN locations l ON s.location_id = l.id
        {join_clause}
        {where_clause}
        ORDER BY s.first_name, s.last_name
    """, tuple(params), fetch=True) or []

    # Stable sort: pending (entry_id IS NULL) first, then saved — alphabetical
    # order from the query above is preserved within each group.
    entries = sorted(entries, key=lambda e: e['entry_id'] is not None)

    # Self-heal: correct any Saved entry whose Leave Days has drifted from
    # current source data (a leave request approved, or a conflict
    # resolved, AFTER this entry was last Saved) — see _resync_entry_leave.
    # This is what makes the Pay Calendar table reflect newly-approved
    # leave immediately, with no need to reopen and re-save the Pay
    # Calculator by hand.
    for e in entries:
        _resync_entry_leave(e, cycle)

    # Two per-employee states only: Pending (no entry) or Saved (has an
    # entry — regardless of whatever status value is stored on it; legacy
    # rows from before this simplification are treated as Saved too).
    pending_count = sum(1 for e in entries if not e['entry_id'])
    saved_count = sum(1 for e in entries if e['entry_id'])
    total_employees = len(entries)
    banner = {
        # Whole cycle shows "Saved" once nobody is left Pending.
        'is_fully_saved': total_employees > 0 and pending_count == 0,
        'pending_count': pending_count,
        'saved_count': saved_count,
    }
    calculated = [e for e in entries if e['entry_id']]
    totals = {
        'total_employees': total_employees,
        'calculated_count': len(calculated),
        'total_gross_pay': sum(float(e['gross_pay'] or 0) for e in calculated),
        'total_net_pay': sum(float(e['net_pay'] or 0) for e in calculated),
    }

    # Lock the cycle's MEMBERSHIP (not any individual entry's editability)
    # the moment it becomes fully saved, so future Active/Inactive toggles
    # can never again change who's on this cycle's historical roster.
    if banner['is_fully_saved'] and cycle['status'] != 'completed':
        execute_query("UPDATE payroll_cycles SET status = 'completed' WHERE id = %s", (cycle_id,))
        cycle = {**cycle, 'status': 'completed'}

    return cycle, entries, totals, banner


@payroll_bp.route('/payroll-cycles/<cycle_id>')
@login_required
def view_payroll_cycle(cycle_id):
    """Cycle detail page. `location` is accepted purely as pass-through state
    (not used to filter this page's own data) so Back can restore the
    Payroll home page's previous Location selection, and every "View" link
    here can keep carrying it further into Employee Profile — the same
    query-param-chain pattern used throughout this state-preservation fix.

    `origin`/`hist_year`/`hist_location` mirror the from_cycle/origin
    pattern used by employee_profile(): when this page was reached from the
    History list (history.html sets origin='history' on its "View" links),
    Back must return to History (with its own year/location filters
    restored), not always fall through to Payroll home."""
    location_filter = (request.args.get('location') or '').strip()
    origin = request.args.get('origin')
    try:
        cycle, entries, totals, banner = _load_cycle_view_data(cycle_id)
        if not cycle:
            flash('Payroll cycle not found', 'error')
            return redirect(url_for('payroll.index'))

        hist_year = request.args.get('hist_year')
        hist_location = request.args.get('hist_location')
        if origin == 'history':
            back_url = url_for('payroll.pay_calendars_history',
                                pay_calendar=cycle_id, location=location_filter or None,
                                hist_year=hist_year or None, hist_location=hist_location or None)
            breadcrumbs = [
                _home_crumb(),
                {'label': 'Pay Calendars History',
                 'url': url_for('payroll.pay_calendars_history', pay_calendar=cycle_id,
                                 location=location_filter or None, hist_year=hist_year or None,
                                 hist_location=hist_location or None)},
                {'label': cycle['name'], 'url': None},
            ]
        else:
            back_url = url_for('payroll.index', pay_calendar=cycle_id, location=location_filter or None)
            breadcrumbs = [
                _home_crumb(),
                {'label': cycle['name'], 'url': None},
            ]

        return render_template('payroll/payroll_cycles/view.html',
                             cycle=cycle, entries=entries, totals=totals, banner=banner,
                             location_filter=location_filter, back_url=back_url, breadcrumbs=breadcrumbs,
                             origin=origin, hist_year=hist_year, hist_location=hist_location)

    except Exception as e:
        flash(f'Error loading payroll cycle: {str(e)}', 'error')
        return redirect(url_for('payroll.index'))


@payroll_bp.route('/payroll-cycles/<cycle_id>/content')
@login_required
def view_payroll_cycle_content(cycle_id):
    """AJAX partial: just the banner + stats + employee grid for one cycle,
    re-fetched and swapped in place after an individual Save so the page
    reflects the new state live, with no full-page reload.

    Whether `location` actually FILTERS the entries depends on where this
    was called from — matching each page's own initial-load behavior,
    which is what this AJAX refresh must stay consistent with or the
    employee list silently changes shape right after a Save:
      - origin=home: the Payroll home page's embedded cycle table IS
        filtered by location on its initial load (see index()), so the
        refresh must filter too — otherwise saving an employee (with a
        Location filter active) would make the list balloon back out to
        every location's staff the moment the refresh landed, looking like
        unrelated employees appeared/disappeared out of nowhere.
      - origin=cycle_detail (default): the standalone Cycle Detail page
        never filters its own data by location (see view_payroll_cycle) —
        `location` there is pass-through state only, for Back/View links —
        so the refresh must not filter either."""
    location_filter = (request.args.get('location') or '').strip()
    origin_page = 'home' if request.args.get('origin') == 'home' else 'cycle_detail'
    filter_for_query = location_filter if origin_page == 'home' else None
    cycle, entries, totals, banner = _load_cycle_view_data(cycle_id, filter_for_query)
    if not cycle:
        return '<div class="alert alert-danger">Payroll cycle not found</div>', 404

    return render_template('payroll/payroll_cycles/_cycle_content.html',
                         cycle=cycle, entries=entries, totals=totals, banner=banner,
                         location_filter=location_filter, origin_page=origin_page)


@payroll_bp.route('/staff/<staff_id>/profile')
@login_required
def employee_profile(staff_id):
    """Employee Profile: full details, bank info, Standard Working Hours/Day
    (with its per-employee working-timings configuration), an Active/Inactive
    toggle, and Payment History. If reached from a Cycle Detail page's
    employee table (?from_cycle=<id> on the link), the breadcrumb trail
    includes that cycle (and, if that cycle was itself reached from Pay
    Calendars History, History too) instead of jumping straight to Home."""
    # Payroll's own overrides (phone/email/bank/salary) are merged in via
    # COALESCE(override, staff-value) so the profile always shows Payroll's
    # corrected value if one was set, live staff data otherwise — and Save
    # from this page only ever writes to payroll_profile_overrides, never
    # to the staff table itself. ifsc_code is the one exception: once an
    # override row exists, it's used as-is (CASE on pov.staff_id IS NULL)
    # so an intentionally-cleared IFSC stays blank instead of falling back
    # to staff.ifsc_code — see save_profile_override()'s docstring.
    staff = execute_query_one("""
        SELECT s.*,
               COALESCE(pov.salary, s.monthly_salary, s.salary) AS effective_salary,
               COALESCE(pov.phone, s.phone) AS phone,
               COALESCE(pov.email, s.email) AS email,
               COALESCE(pov.bank_account_number, s.bank_account_number) AS bank_account_number,
               CASE WHEN pov.staff_id IS NULL THEN s.ifsc_code ELSE pov.ifsc_code END AS ifsc_code,
               COALESCE(pov.bank_name, s.bank_name) AS bank_name,
               COALESCE(pov.pay_mode, 'monthly') AS pay_mode,
               pov.hourly_rate AS hourly_rate,
               d.name AS department_name, pos.title AS position_title,
               l.name AS location_name
        FROM staff s
        LEFT JOIN payroll_profile_overrides pov ON pov.staff_id = s.id
        LEFT JOIN departments d ON s.department_id = d.id
        LEFT JOIN positions pos ON s.position_id = pos.id
        LEFT JOIN locations l ON s.location_id = l.id
        WHERE s.id = %s
    """, (staff_id,))
    if not staff:
        flash('Employee not found', 'error')
        return redirect(url_for('payroll.index'))
    staff['effective_standard_hours'] = compute_standard_hours_per_day(staff)

    # Every past cycle this employee has a saved day-based record for,
    # most recent first, for the Payment History table.
    history = execute_query("""
        SELECT pe.*, pc.name AS cycle_name, pc.start_date, pc.end_date
        FROM payroll_entries pe
        JOIN payroll_cycles pc ON pe.payroll_cycle_id = pc.id
        WHERE pe.staff_id = %s AND pe.total_days IS NOT NULL
        ORDER BY pc.start_date DESC
    """, (staff_id,), fetch=True) or []

    # Self-heal each entry the same way the Cycle Detail table does (see
    # _resync_entry_leave) so Payment History never shows a Leave
    # Days/Payable Days/Pay figure that's gone stale relative to current
    # leave/attendance data — "no locking, always editable" applies here too.
    for h in history:
        _resync_entry_leave(h, {'id': h['payroll_cycle_id'], 'start_date': h['start_date'], 'end_date': h['end_date']})

    # Back restores whatever state the user actually came from: if opened
    # from a Pay Calendar's employee table (?from_cycle=<id> on the link),
    # return to that same cycle; either way, carry the active Location
    # filter (?location=<id>) forward so it's still selected when the chain
    # of Back clicks eventually reaches the Payroll home page.
    #
    # `origin` distinguishes WHICH page that cycle view was rendered on,
    # since the employee row (and its View link) is shared markup
    # (_cycle_content.html) included by both the Payroll home page (a Pay
    # Calendar selected there) and the standalone Cycle Detail page. Without
    # this, Back always went to the standalone page even when the user came
    # from Home with a calendar selected — a real "lands somewhere
    # unexpected" bug, not just a generic one-level-up shortcut.
    from_cycle = request.args.get('from_cycle')
    origin = request.args.get('origin')
    cycle_origin = request.args.get('cycle_origin')
    hist_year = request.args.get('hist_year')
    hist_location = request.args.get('hist_location')
    carry_location = (request.args.get('location') or '').strip()
    if from_cycle and origin == 'home':
        back_url = url_for('payroll.index', pay_calendar=from_cycle, location=carry_location or None)
    elif from_cycle:
        back_url = url_for('payroll.view_payroll_cycle', cycle_id=from_cycle, location=carry_location or None)
    else:
        back_url = url_for('payroll.index', location=carry_location or None)

    breadcrumbs = _cycle_chain_crumbs(from_cycle, origin, carry_location, cycle_origin, hist_year, hist_location)
    breadcrumbs = breadcrumbs + [{'label': f"{staff['first_name']} {staff['last_name']}", 'url': None}]

    start_hour12, start_minute, start_ampm = time_to_12h_parts(staff.get('work_start_time'))
    end_hour12, end_minute, end_ampm = time_to_12h_parts(staff.get('work_end_time'))
    break_total = staff.get('work_break_minutes') or 0
    break_hours, break_minutes_part = divmod(break_total, 60)

    return render_template('payroll/employee_profile.html', staff=staff, history=history, back_url=back_url,
                         breadcrumbs=breadcrumbs,
                         from_cycle=from_cycle, origin=origin, cycle_origin=cycle_origin,
                         hist_year=hist_year, hist_location=hist_location, carry_location=carry_location,
                         start_hour12=start_hour12, start_minute=start_minute, start_ampm=start_ampm,
                         end_hour12=end_hour12, end_minute=end_minute, end_ampm=end_ampm,
                         break_hours=break_hours, break_minutes_part=break_minutes_part)


PHONE_DIGITS_RE = re.compile(r'^[0-9]*$')
PROFILE_EMAIL_RE = re.compile(r'^[^@\s]+@[^@\s]+\.[^@\s]+$')
PROFILE_IFSC_RE = re.compile(r'^[A-Z]{4}0[A-Z0-9]{6}$')
# Digits only, 9-18 characters — the standard tolerant range for Indian
# bank account numbers (varies by bank, so not a stricter per-bank rule).
PROFILE_BANK_ACCOUNT_RE = re.compile(r'^[0-9]{9,18}$')
# Letters and spaces only (multi-word bank names like "State Bank of India").
PROFILE_BANK_NAME_RE = re.compile(r'^[A-Za-z ]+$')


@payroll_bp.route('/staff/<staff_id>/profile-override', methods=['POST'])
@login_required
def save_profile_override(staff_id):
    """Unified Edit/Save for the Employee Profile's Contact, Bank, Salary,
    and Pay Mode fields — writes ONLY to payroll_profile_overrides, never to
    the staff table. This is a deliberate, confirmed design: Payroll keeps
    its own corrected view of these fields (used everywhere Payroll
    displays or calculates with them, via COALESCE(override, staff-value))
    without ever touching Staff's own record. Phone/email/bank name/salary
    stay optional — leaving one blank clears that override, falling back to
    the live staff value. Bank Account Number and IFSC Code are the
    EXCEPTION on two fronts (Part 2): both are now mandatory — save is
    blocked if either is empty — and once an override row exists for this
    staff member, ifsc_code (specifically) is authoritative as-is rather
    than falling back to staff.ifsc_code (a previously reported bug —
    clearing IFSC and saving silently "restored" the old value because
    COALESCE(pov.ifsc_code, s.ifsc_code) treated a cleared override the same
    as a never-set one; now moot in practice since IFSC can no longer be
    saved blank at all, but the CASE is kept for defense in depth). See
    employee_profile()/save_profile_override()'s re-read/
    calculate_salary_form()'s SELECTs, which all use a CASE on
    `pov.staff_id IS NULL` (no override row at all) instead of COALESCE for
    this one column.

    pay_mode/hourly_rate are a SEPARATE relocation from Staff's own
    pay_mode/hourly_rate columns (routes/staff.py, still off-limits and
    left completely untouched) — this is Payroll's own independent copy,
    defaulting new employees to 'monthly' (never reading staff.pay_mode/
    staff.hourly_rate anywhere in this file going forward). hourly_rate has
    no COALESCE-to-staff fallback at all (unlike Salary) — it's Payroll-only
    from day one for every employee, since staff.hourly_rate is a
    completely different, disconnected value now."""
    staff = execute_query_one("SELECT id FROM staff WHERE id = %s", (staff_id,))
    if not staff:
        return jsonify({'success': False, 'message': 'Employee not found'}), 404

    phone = (request.form.get('phone') or '').strip()
    email = (request.form.get('email') or '').strip()
    bank_account_number = (request.form.get('bank_account_number') or '').strip()
    ifsc_code = (request.form.get('ifsc_code') or '').strip().upper()
    bank_name = (request.form.get('bank_name') or '').strip()
    salary_raw = (request.form.get('salary') or '').strip()
    pay_mode = (request.form.get('pay_mode') or 'monthly').strip().lower()
    if pay_mode not in ('monthly', 'hourly'):
        pay_mode = 'monthly'
    hourly_rate_raw = (request.form.get('hourly_rate') or '').strip()

    errors = {}
    if phone:
        # Order matters: an invalid first digit is the more fundamental
        # problem, so it's reported even when the length is also wrong —
        # never overwritten by the length message.
        if not PHONE_DIGITS_RE.match(phone):
            errors['phone'] = 'Phone number can only contain digits (0-9) — no spaces, +, or -.'
        elif phone[0] not in '6789':
            errors['phone'] = 'Phone number must start with 6, 7, 8, or 9.'
        elif len(phone) != 10:
            errors['phone'] = f"Phone number must be 10 digits — you've entered {len(phone)}."
    if email and not PROFILE_EMAIL_RE.match(email):
        errors['email'] = 'Enter a valid email address.'
    # Bank Account Number, IFSC Code and Bank Name are mandatory in Payroll's corrected
    # view (Part 2) — unlike phone/email/bank name/salary, which stay
    # optional. This is Payroll's own requirement, enforced only on this
    # form/table; it has no effect on (and isn't enforced anywhere near)
    # the Staff module's own bank fields.
    if not bank_account_number:
        errors['bank_account_number'] = 'Bank Account Number is required.'
    elif not PROFILE_BANK_ACCOUNT_RE.match(bank_account_number):
        errors['bank_account_number'] = 'Bank account number must be 9-18 digits, numbers only.'
    if not ifsc_code:
        errors['ifsc_code'] = 'IFSC Code is required.'
    elif not PROFILE_IFSC_RE.match(ifsc_code):
        errors['ifsc_code'] = 'IFSC Code must be in a valid format (e.g. SBIN0005814).'
    bank_name = ' '.join(bank_name.split())  # trim + collapse repeated spaces
    if not bank_name:
        errors['bank_name'] = 'Bank Name is required.'
    elif not PROFILE_BANK_NAME_RE.match(bank_name):
        errors['bank_name'] = 'Bank name can only contain letters.'
    salary = None
    if salary_raw:
        try:
            salary = float(salary_raw)
            if salary <= 0:
                errors['salary'] = 'Salary must be a positive number.'
        except ValueError:
            errors['salary'] = 'Salary must be a valid number.'

    hourly_rate = None
    if pay_mode == 'hourly':
        if not hourly_rate_raw:
            errors['hourly_rate'] = 'Hourly Rate is required for an Hourly pay mode employee.'
        else:
            try:
                hourly_rate = float(hourly_rate_raw)
                if hourly_rate <= 0:
                    errors['hourly_rate'] = 'Hourly Rate must be a positive number.'
            except ValueError:
                errors['hourly_rate'] = 'Hourly Rate must be a valid number.'
    elif hourly_rate_raw:
        # Monthly mode: an Hourly Rate typed in but not currently active is
        # still kept (not discarded) so switching back to Hourly later
        # doesn't lose it — same "field stays stored, just unused in
        # calculation while inactive" rule the task specified for Salary.
        try:
            hourly_rate = float(hourly_rate_raw)
        except ValueError:
            hourly_rate = None

    if errors:
        return jsonify({'success': False, 'errors': errors, 'message': 'Please fix the highlighted fields.'}), 400

    # Any exception here (broken pooled connection, an unexpected DB
    # constraint, etc.) previously propagated straight into an unhandled
    # Flask 500 — an HTML error page, not JSON. The frontend's `r.json()`
    # then threw, and its .catch() masked the real cause behind a generic
    # "Network error saving changes." with nothing to grep for server-side.
    # Catching it here logs the real error and returns a proper JSON
    # failure instead, and — critically — guarantees the UI is only ever
    # told "success" once this INSERT has actually committed.
    try:
        execute_query("""
            INSERT INTO payroll_profile_overrides
                (staff_id, phone, email, bank_account_number, ifsc_code, bank_name, salary,
                 pay_mode, hourly_rate, updated_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, CURRENT_TIMESTAMP)
            ON CONFLICT (staff_id) DO UPDATE SET
                phone = EXCLUDED.phone, email = EXCLUDED.email,
                bank_account_number = EXCLUDED.bank_account_number, ifsc_code = EXCLUDED.ifsc_code,
                bank_name = EXCLUDED.bank_name, salary = EXCLUDED.salary,
                pay_mode = EXCLUDED.pay_mode, hourly_rate = EXCLUDED.hourly_rate,
                updated_at = CURRENT_TIMESTAMP
        """, (staff_id, phone or None, email or None, bank_account_number or None,
              ifsc_code or None, bank_name or None, salary, pay_mode, hourly_rate))
    except Exception as e:
        print(f"[payroll.save_profile_override] failed to save profile override for staff {staff_id}: {e}")
        return jsonify({'success': False, 'message': 'A server error occurred while saving. Please try again.'}), 500

    # Re-read the merged (override-or-staff) view — straight from the DB,
    # not an in-memory echo of what was submitted — so the UI can update in
    # place with exactly what is now actually persisted and will be shown
    # everywhere else. This is what the save handler's success response is
    # built from; it is never assumed from the request body.
    updated = execute_query_one("""
        SELECT COALESCE(pov.phone, s.phone) AS phone,
               COALESCE(pov.email, s.email) AS email,
               COALESCE(pov.bank_account_number, s.bank_account_number) AS bank_account_number,
               CASE WHEN pov.staff_id IS NULL THEN s.ifsc_code ELSE pov.ifsc_code END AS ifsc_code,
               COALESCE(pov.bank_name, s.bank_name) AS bank_name,
               COALESCE(pov.salary, s.monthly_salary, s.salary) AS effective_salary,
               COALESCE(pov.pay_mode, 'monthly') AS pay_mode,
               pov.hourly_rate AS hourly_rate
        FROM staff s
        LEFT JOIN payroll_profile_overrides pov ON pov.staff_id = s.id
        WHERE s.id = %s
    """, (staff_id,))

    if not updated:
        # staff row vanished between the existence check above and here —
        # vanishingly unlikely, but report it as a failure rather than a
        # false "success" with an empty staff object.
        print(f"[payroll.save_profile_override] post-save re-read found no staff row for {staff_id}")
        return jsonify({'success': False, 'message': 'Could not confirm the save. Please reload and try again.'}), 500

    return jsonify({
        'success': True,
        'staff': {
            'phone': updated['phone'] or '',
            'email': updated['email'] or '',
            'bank_account_number': updated['bank_account_number'] or '',
            'ifsc_code': updated['ifsc_code'] or '',
            'bank_name': updated['bank_name'] or '',
            'effective_salary': float(updated['effective_salary']) if updated['effective_salary'] else None,
            'pay_mode': updated['pay_mode'],
            'hourly_rate': float(updated['hourly_rate']) if updated['hourly_rate'] else None,
        }
    })


@payroll_bp.route('/staff/<staff_id>/pay-mode', methods=['POST'])
@login_required
def set_pay_mode(staff_id):
    """Pay Mode-ONLY update — used by the Pay Calculator's own Monthly/
    Hourly toggle so an admin can switch mode in-context and immediately
    see the recalculated figure, without leaving the modal to visit
    Employee Profile's full Contact/Bank/Salary/Pay Mode form
    (save_profile_override above). Writes to the exact same
    payroll_profile_overrides.pay_mode column that route writes, so Pay
    Mode is a single setting shared by both surfaces — changing it here is
    immediately what Employee Profile shows on its next load, and vice
    versa; this is a real, persisted change, not a calculator-only preview.

    Hourly Rate is deliberately NOT accepted here (policy reversal — it was
    briefly settable inline from the Calculator, now reversed): it can only
    be set/changed on Employee Profile (save_profile_override). Switching
    to Hourly from the Calculator with no rate on file yet is still never
    blocked — hourly_rate is simply left exactly as it already was (NULL,
    if none is on file) — the Calculator instead shows the pay figure as
    unavailable/pending until an admin sets a rate on Employee Profile."""
    staff = execute_query_one("SELECT id FROM staff WHERE id = %s", (staff_id,))
    if not staff:
        return jsonify({'success': False, 'message': 'Employee not found'}), 404

    pay_mode = (request.form.get('pay_mode') or '').strip().lower()
    if pay_mode not in ('monthly', 'hourly'):
        return jsonify({'success': False, 'message': 'Invalid pay mode'}), 400

    try:
        execute_query("""
            INSERT INTO payroll_profile_overrides (staff_id, pay_mode, updated_at)
            VALUES (%s, %s, CURRENT_TIMESTAMP)
            ON CONFLICT (staff_id) DO UPDATE SET
                pay_mode = EXCLUDED.pay_mode, updated_at = CURRENT_TIMESTAMP
        """, (staff_id, pay_mode))
    except Exception as e:
        print(f"[payroll.set_pay_mode] failed to save pay mode for staff {staff_id}: {e}")
        return jsonify({'success': False, 'message': 'A server error occurred while saving. Please try again.'}), 500

    current = execute_query_one(
        "SELECT hourly_rate FROM payroll_profile_overrides WHERE staff_id = %s", (staff_id,))
    return jsonify({'success': True, 'pay_mode': pay_mode,
                     'hourly_rate': float(current['hourly_rate']) if current and current['hourly_rate'] else None})


@payroll_bp.route('/staff/<staff_id>/toggle-active', methods=['POST'])
@login_required
def toggle_staff_active(staff_id):
    """Flip staff.is_active immediately — no separate save step. Used by the
    Active/Inactive toggle on the Employee Profile. Every other place that
    shows this status (the Employee table, the Active Employees KPI) queries
    is_active live on its own next load, so nothing else needs to be told
    about this directly — there's no stale cache to invalidate."""
    staff = execute_query_one("SELECT is_active FROM staff WHERE id = %s", (staff_id,))
    if not staff:
        return jsonify({'success': False, 'message': 'Employee not found'}), 404

    new_status = not staff['is_active']
    execute_query("UPDATE staff SET is_active = %s, updated_at = CURRENT_TIMESTAMP WHERE id = %s",
                  (new_status, staff_id))

    return jsonify({'success': True, 'is_active': new_status})


@payroll_bp.route('/staff/<staff_id>/working-timings', methods=['POST'])
@login_required
def save_working_timings(staff_id):
    """Save an employee's Start Time / End Time / Break Duration, used to
    derive Standard Hours/Day = (End - Start) - Break. Any field left blank
    clears that timing, so the employee falls back to the flat 10hr default
    (compute_standard_hours_per_day already handles that fallback)."""
    staff = execute_query_one("SELECT id FROM staff WHERE id = %s", (staff_id,))
    if not staff:
        return jsonify({'success': False, 'message': 'Employee not found'}), 404

    start_time = request.form.get('work_start_time') or None
    end_time = request.form.get('work_end_time') or None
    break_minutes_raw = request.form.get('work_break_minutes')
    try:
        break_minutes = int(break_minutes_raw) if break_minutes_raw else 0
    except ValueError:
        break_minutes = 0
    if break_minutes < 0:
        break_minutes = 0

    execute_query("""
        UPDATE staff
        SET work_start_time = %s, work_end_time = %s, work_break_minutes = %s,
            updated_at = CURRENT_TIMESTAMP
        WHERE id = %s
    """, (start_time, end_time, break_minutes, staff_id))

    updated = execute_query_one("""
        SELECT standard_hours_per_day, work_start_time, work_end_time, work_break_minutes
        FROM staff WHERE id = %s
    """, (staff_id,))
    effective_hours = compute_standard_hours_per_day(updated)
    is_configured = bool(start_time and end_time)

    if is_configured:
        break_display = format_hrs_min((updated['work_break_minutes'] or 0) / 60)
        timings_summary = (f"{format_time12(updated['work_start_time'])} – "
                            f"{format_time12(updated['work_end_time'])}, break {break_display}")
    else:
        timings_summary = 'Not configured (using default)'

    return jsonify({
        'success': True,
        'effective_standard_hours': effective_hours,
        'effective_standard_hours_display': format_hrs_min(effective_hours),
        'is_configured': is_configured,
        'timings_summary': timings_summary,
    })


@payroll_bp.route('/payroll-cycles/<cycle_id>/staff/<staff_id>/calculate')
@login_required
def calculate_salary_form(cycle_id, staff_id):
    """AJAX partial: employee basics + bank details, the Pay Calculator
    (period is always the cycle's own fixed dates), and Payment History for
    one staff member within one payroll cycle. Leave Days is always
    recomputed fresh here from current source data — there is no manual
    override to pre-fill from anymore (see _effective_leave_dates).

    origin_page/location/cycle_origin/hist_year/hist_location are optional,
    purely pass-through state (mirroring _cycle_content.html's own View
    link) — forwarded by openCalculator() in view.html/index.html whenever
    it's known, and used only to build this partial's "View Employee
    Profile" link so Employee Profile's existing back_url/breadcrumb chain
    (_cycle_chain_crumbs) returns here correctly instead of a fixed
    fallback. Never affects what's calculated."""
    try:
        origin_page = (request.args.get('origin_page') or 'cycle_detail').strip()
        location_filter = (request.args.get('location') or '').strip()
        cycle_origin = (request.args.get('cycle_origin') or '').strip() or None
        hist_year = (request.args.get('hist_year') or '').strip() or None
        hist_location = (request.args.get('hist_location') or '').strip() or None

        cycle = execute_query_one("SELECT * FROM payroll_cycles WHERE id = %s", (cycle_id,))
        if not cycle:
            return '<div class="alert alert-danger">Payroll cycle not found</div>'

        staff = execute_query_one("""
            SELECT s.*, COALESCE(pov.salary, s.monthly_salary, s.salary) AS effective_salary,
                   COALESCE(pov.bank_account_number, s.bank_account_number) AS bank_account_number,
                   CASE WHEN pov.staff_id IS NULL THEN s.ifsc_code ELSE pov.ifsc_code END AS ifsc_code,
                   COALESCE(pov.bank_name, s.bank_name) AS bank_name,
                   COALESCE(pov.pay_mode, 'monthly') AS pay_mode,
                   pov.hourly_rate AS hourly_rate,
                   d.name AS department_name, pos.title AS position_title,
                   l.name AS location_name
            FROM staff s
            LEFT JOIN payroll_profile_overrides pov ON pov.staff_id = s.id
            LEFT JOIN departments d ON s.department_id = d.id
            LEFT JOIN positions pos ON s.position_id = pos.id
            LEFT JOIN locations l ON s.location_id = l.id
            WHERE s.id = %s
        """, (staff_id,))
        if not staff:
            return '<div class="alert alert-danger">Employee not found</div>'
        staff['effective_standard_hours'] = compute_standard_hours_per_day(staff)

        # This cycle's own calculation, if already saved (pre-fills the form).
        existing = execute_query_one("""
            SELECT * FROM payroll_entries WHERE staff_id = %s AND payroll_cycle_id = %s
        """, (staff_id, cycle_id))

        history = execute_query("""
            SELECT pe.*, pc.name AS cycle_name, pc.start_date, pc.end_date
            FROM payroll_entries pe
            JOIN payroll_cycles pc ON pe.payroll_cycle_id = pc.id
            WHERE pe.staff_id = %s AND pe.payroll_cycle_id != %s AND pe.total_days IS NOT NULL
            ORDER BY pc.start_date DESC
        """, (staff_id, cycle_id), fetch=True) or []
        for h in history:
            _resync_entry_leave(h, {'id': h['payroll_cycle_id'], 'start_date': h['start_date'], 'end_date': h['end_date']})

        # Leave Days is always the CURRENT, live set of dates covered by an
        # approved leave request or marked On Leave via Attendance (see
        # _effective_leave_dates) — read-only in the UI, never a manual
        # selection. Third return value (dates with a still-unresolved
        # conflict) isn't surfaced here — every conflict is auto-resolved to
        # 'worked' the instant it's detected now (see
        # _detect_leave_attendance_conflicts), so this is always empty in
        # practice; kept as a plain discard rather than changing
        # _effective_leave_dates's signature.
        effective_leave_dates, leave_day_count, _unresolved_conflict_dates = _effective_leave_dates(
            staff_id, cycle['start_date'], cycle['end_date'])

        # Hourly-mode-only: actual logged hours per date in the cycle's
        # period, keyed to the same calendar the read-only Leave Days list
        # shows — the modal's JS uses this to display Hours Worked, mirroring
        # how Monthly's Payable Days is derived from the same source. Empty
        # dict (harmless, unused) for a Monthly employee.
        daily_worked_hours = _worked_hours_by_date(staff_id, cycle['start_date'], cycle['end_date']) \
            if staff.get('pay_mode') == 'hourly' else {}

        return render_template('payroll/payroll_cycles/calculate_modal.html',
                             cycle=cycle, staff=staff, existing=existing, history=history,
                             effective_leave_dates=effective_leave_dates,
                             leave_day_count=leave_day_count,
                             daily_worked_hours=daily_worked_hours,
                             origin_page=origin_page, location_filter=location_filter,
                             cycle_origin=cycle_origin, hist_year=hist_year, hist_location=hist_location)
    except Exception as e:
        return f'<div class="alert alert-danger">Error loading calculator: {str(e)}</div>'


@payroll_bp.route('/payroll-cycles/<cycle_id>/staff/<staff_id>/calculate', methods=['POST'])
@login_required
def save_salary_calculation(cycle_id, staff_id):
    """Save (insert or update) the day-based salary calculation for one staff
    member in one cycle. Total Days is always the cycle's own fixed period.
    Leave Days is always recomputed server-side from current source data
    (approved leave requests + Attendance auto-marks, minus anything
    resolved as Worked) — per the policy reversal, the client no longer
    sends leave dates at all, so there is no manual-override path left
    anywhere in this route. Only Amount Taken is admin-entered."""
    try:
        cycle = execute_query_one("SELECT * FROM payroll_cycles WHERE id = %s", (cycle_id,))
        if not cycle:
            return jsonify({'success': False, 'message': 'Payroll cycle not found'}), 404

        staff = execute_query_one("""
            SELECT COALESCE(pov.salary, s.monthly_salary, s.salary) AS effective_salary,
                   s.standard_hours_per_day, s.hourly_paid_leave,
                   COALESCE(pov.pay_mode, 'monthly') AS pay_mode, pov.hourly_rate AS hourly_rate,
                   s.work_start_time, s.work_end_time, s.work_break_minutes
            FROM staff s
            LEFT JOIN payroll_profile_overrides pov ON pov.staff_id = s.id
            WHERE s.id = %s
        """, (staff_id,))
        if not staff:
            return jsonify({'success': False, 'message': 'Employee not found'}), 404

        # No locking: a Saved entry remains editable indefinitely, no matter
        # how much time has passed or whether the cycle's period has ended.

        # An Hourly employee with no Hourly Rate on file (only settable on
        # Employee Profile now — see set_pay_mode) has no valid Pay figure
        # to save at all: refuse rather than silently persisting Pay = 0,
        # which would look like a real, calculated zero-pay entry instead
        # of "not yet configured."
        if staff.get('pay_mode') == 'hourly' and not staff.get('hourly_rate'):
            return jsonify({'success': False,
                             'message': 'No Hourly Rate is set for this employee. Set it on their Employee Profile before saving.'}), 400

        leave_dates, _count, _unresolved = _effective_leave_dates(staff_id, cycle['start_date'], cycle['end_date'])

        try:
            deduction_amount = float(request.form.get('deduction_amount', 0) or 0)
        except ValueError:
            deduction_amount = 0
        if deduction_amount < 0:
            deduction_amount = 0

        figures = _compute_pay_figures(staff, staff_id, cycle['start_date'], cycle['end_date'],
                                        leave_dates, deduction_amount)

        salaried_type = execute_query_one("SELECT id FROM employee_types WHERE code = 'FT_SALARIED'")
        if not salaried_type:
            return jsonify({'success': False, 'message': "Setup issue: 'Full-time Salaried' employee type not found."}), 500

        # Every Save sets status='calculated' ("Saved") — the only two
        # states are Pending (no row) and Saved (this row), always editable.
        # total_days/leave_days are always populated (both modes) so every
        # existing "has a calculated entry" check across the app (cycle
        # Pending/Saved counts, banners, Employee Profile, Payment History —
        # all keyed on `total_days IS NOT NULL`) keeps working unchanged for
        # Hourly rows too; payable_days/per_day_rate stay NULL for Hourly
        # since they're specific to the day-based formula, and regular_hours/
        # regular_pay (pre-existing, previously-unused hourly columns) carry
        # the Hourly numbers instead. `pay_mode` snapshots which formula
        # produced THIS row, independent of the employee's current setting.
        _save_payroll_entry(staff_id, cycle_id, salaried_type['id'], leave_dates, deduction_amount, figures)

        return jsonify({
            'success': True,
            'message': 'Salary calculation saved.',
            'pay_mode': figures['pay_mode'],
            'total_days': figures['total_days'],
            'leave_days': figures['leave_days'],
            'leave_dates': leave_dates,
            'payable_days': figures['payable_days'],
            'per_day_rate': (round(figures['per_day_rate'], 2) if figures['per_day_rate'] is not None else None),
            'total_hours': figures['total_hours'],
            'hourly_rate': (float(staff['hourly_rate']) if figures['pay_mode'] == 'hourly' and staff.get('hourly_rate') else None),
            'gross_pay': figures['gross_pay'],
            'deduction_amount': deduction_amount,
            'net_pay': figures['net_pay'],
            'total_working_hours': figures['total_working_hours'],
        })
    except Exception as e:
        return jsonify({'success': False, 'message': str(e)}), 500


# ---------------------------------------------------------------------------
# Clock In/Out & Timesheet — attendance tracking. WORKING HOURS (this
# section's attendance_records reads/writes) are tracking-only and NEVER
# read by pay-calculation code (save_salary_calculation/calculate_salary_form
# above never touch attendance_records). On Leave MARKS
# (attendance_leave_marks) are the one deliberate exception per the
# confirmed policy change — they DO feed Leave Days, exclusively through
# _effective_leave_dates() (defined near the top of this file), which is the
# only place attendance_leave_marks is read outside this section.
# ---------------------------------------------------------------------------

def _effective_now():
    """The current moment for every attendance/leave computation in this
    file. Used instead of calling datetime.now() directly everywhere so
    there's a single seam if a future testing tool needs to override it
    again (the earlier Date/Time Simulator dev tool used this same hook —
    removed per the "view-only attendance" change, but this function stays
    since the underlying auto-logout/auto-On-Leave logic still needs a
    concept of "now")."""
    return datetime.now()


@payroll_bp.route('/attendance')
@login_required
def attendance():
    """Attendance roster for one date (defaults to the live current date —
    date.today(), evaluated on every request, never cached/hardcoded): one
    row per active employee showing their configured shift, their single
    daily Log In/Log Out record for that date (if any) with its working
    hours (tracking-only), and whether they're On Leave that date (either
    an approved leave_request, or an Attendance-page On Leave mark — the same
    two sources merged for pay calculation, see _effective_leave_dates).

    Also runs the auto-close/auto-On-Leave catch-up check for this date
    before reading attendance data, so the page is correct even if the
    background job (attendance_jobs.py) hasn't ticked yet — see
    run_daily_attendance_checks's docstring for why both exist. Passes
    _effective_now() (real time, unless an admin has the Date/Time
    Simulator active — see above) so the Simulator can force this check to
    run as if a simulated future moment had already arrived."""
    location_filter = (request.args.get('location') or '').strip()
    effective_now = _effective_now()
    today = effective_now.date()
    date_param = request.args.get('date')
    if date_param:
        try:
            selected_date = datetime.strptime(date_param, '%Y-%m-%d').date()
        except ValueError:
            selected_date = today
    else:
        selected_date = today

    if selected_date <= today:
        run_daily_attendance_checks(selected_date, now=effective_now)

    loc_clause = 'AND s.location_id = %s' if location_filter else ''
    # Same hire-date eligibility rule Pay Calendar's own employee list uses
    # (see _load_cycle_view_data's open-cycle where_clause) — someone hired
    # after the date being viewed shouldn't appear as if they were already
    # on staff that day. Applied against `selected_date` so it updates
    # correctly for any date.
    staff_params = (selected_date,) + ((location_filter,) if location_filter else ())
    staff_rows = execute_query(f"""
        SELECT s.id, s.employee_id, s.first_name, s.last_name,
               d.name AS department_name, l.name AS location_name,
               s.work_start_time, s.work_end_time
        FROM staff s
        LEFT JOIN departments d ON s.department_id = d.id
        LEFT JOIN locations l ON s.location_id = l.id
        WHERE s.is_active = TRUE AND (s.hire_date IS NULL OR s.hire_date <= %s) {loc_clause}
        ORDER BY s.employee_id
    """, staff_params, fetch=True) or []

    log_rows = execute_query("""
        SELECT staff_id, clock_in_time, clock_out_time, auto_closed FROM attendance_records
        WHERE record_date = %s
    """, (selected_date,), fetch=True) or []
    log_by_staff = {str(r['staff_id']): r for r in log_rows}

    leave_marks = execute_query(
        "SELECT staff_id, is_auto FROM attendance_leave_marks WHERE mark_date = %s", (selected_date,), fetch=True) or []
    marked_by_staff = {str(m['staff_id']): m for m in leave_marks}
    approved_leave_staff_ids = {str(r['staff_id']) for r in (execute_query("""
        SELECT staff_id FROM leave_requests
        WHERE status = 'approved' AND COALESCE(applied_start_date, start_date) <= %s AND end_date >= %s
    """, (selected_date, selected_date), fetch=True) or [])}

    open_break_rows = execute_query(
        "SELECT staff_id FROM attendance_breaks WHERE record_date = %s AND break_end IS NULL",
        (selected_date,), fetch=True) or []
    on_break_staff_ids = {str(r['staff_id']) for r in open_break_rows}

    rows = []
    for s in staff_rows:
        sid = str(s['id'])
        log = log_by_staff.get(sid)
        total_hours = 0
        if log:
            if log['clock_out_time']:
                total_hours = round((log['clock_out_time'] - log['clock_in_time']).total_seconds() / 3600, 2)
            elif selected_date == today:
                # Still logged in on the day being viewed (which is "today"
                # here — either the real one, or the Date/Time Simulator's,
                # since `today` is derived from effective_now above) — show
                # the live elapsed time as of right now instead of a
                # hardcoded 0, recalculated fresh on every page load/reload.
                # Clamped to zero: if effective_now has been moved backward
                # (via the Simulator) to before this Log In, there's no
                # sensible negative duration to show.
                elapsed_seconds = (effective_now - log['clock_in_time']).total_seconds()
                total_hours = round(max(0, elapsed_seconds) / 3600, 2)
            # On Break time is tracking-only, same as all attendance data —
            # subtracted here purely so the displayed Working Hours figure
            # doesn't double-count time spent on break (Part 6).
            break_total = _break_hours_by_date(sid, selected_date, selected_date, effective_now).get(selected_date, 0.0)
            total_hours = round(max(0.0, total_hours - break_total), 2)
        mark = marked_by_staff.get(sid)
        rows.append({
            **s,
            'log': log,
            'total_hours': total_hours,
            'on_break': sid in on_break_staff_ids,
            'on_leave_marked': mark is not None,
            'on_leave_auto': bool(mark and mark['is_auto']),
            'on_leave_approved': sid in approved_leave_staff_ids,
            'on_leave': mark is not None or sid in approved_leave_staff_ids,
        })

    locations = execute_query("SELECT id, name FROM locations ORDER BY name", fetch=True) or []

    # The breadcrumb's "Payroll" segment is a direct, unconditional link to
    # Payroll home — not browser-history navigation. `home_pay_calendar`/
    # `home_expense_period` are pass-through state only (the values Home
    # actually had selected when its "Clock In/Out" card was clicked — see
    # index.html) so that segment can restore them; `location` doubles as
    # both Attendance's own filter and Home's, so it's
    # reused as-is.
    home_pay_calendar = (request.args.get('home_pay_calendar') or '').strip()
    home_expense_period = (request.args.get('home_expense_period') or '').strip()
    back_url = url_for('payroll.index', pay_calendar=home_pay_calendar or 'none',
                        location=location_filter or None,
                        expense_period=home_expense_period or None)
    breadcrumbs = [_home_crumb(pay_calendar=home_pay_calendar or 'none', location=location_filter or None,
                                expense_period=home_expense_period or None),
                   {'label': 'Attendance', 'url': None}]

    return render_template('payroll/attendance.html', rows=rows, selected_date=selected_date,
                            today=today, locations=locations, location_filter=location_filter,
                            prev_date=(selected_date - timedelta(days=1)).isoformat(),
                            next_date=(selected_date + timedelta(days=1)).isoformat(),
                            back_url=back_url, breadcrumbs=breadcrumbs,
                            home_pay_calendar=home_pay_calendar, home_expense_period=home_expense_period)


@payroll_bp.route('/attendance/updates')
@login_required
def attendance_updates():
    """Polling endpoint for the Attendance dashboard's live-refresh JS
    (static/js/attendance-live.js) — the "real-time reflection" piece of
    the barcode kiosk feature (Step 2 design), so a scan made at the
    login-page scanner shows up here without a manual page reload. No
    sockets/SSE exist anywhere in this codebase, so polling is the simplest
    fit — this is the only new piece of infrastructure it needed.

    Behind the exact same @login_required + payroll_bp's payroll_access_guard
    (app.py) as every other route in this blueprint — unlike the kiosk scan
    endpoint itself (routes/attendance_kiosk.py), which is unauthenticated
    by design, this dashboard stays admin-only like the rest of Payroll.

    Deliberately narrow: returns ONLY rows whose attendance_records row
    changed after `since` (a kiosk scan can only ever check someone in/out,
    never mark On Leave/On Break — those are separate tables this endpoint
    doesn't touch), and only the plain Clocked In/Clocked Out/Not Clocked In
    state. The frontend skips patching any row currently showing On
    Leave/On Break (data-clock-state on the <tr>, set at full-page-render
    time) rather than this endpoint trying to recompute that more complex,
    multi-source derived state on every poll tick."""
    location_filter = (request.args.get('location') or '').strip()
    date_param = request.args.get('date')
    since_param = request.args.get('since')

    effective_now = _effective_now()
    today = effective_now.date()
    if date_param:
        try:
            selected_date = datetime.strptime(date_param, '%Y-%m-%d').date()
        except ValueError:
            selected_date = today
    else:
        selected_date = today

    since = None
    if since_param:
        try:
            since = datetime.strptime(since_param, '%Y-%m-%dT%H:%M:%S.%f')
        except ValueError:
            try:
                since = datetime.strptime(since_param, '%Y-%m-%dT%H:%M:%S')
            except ValueError:
                since = None

    # server_time (echoed back by the frontend as the next poll's `since`)
    # is deliberately read from the DATABASE's own clock, not effective_now
    # (the app server's clock) — attendance_records.updated_at is populated
    # by Postgres's own CURRENT_TIMESTAMP, so comparing it against a
    # watermark from a different host's clock would silently and
    # permanently drop an update on any poll tick where the app clock runs
    # even slightly ahead of the DB clock. Both sides of every `since`
    # comparison now come from the same clock. Naive (tzinfo stripped) to
    # match the naive `updated_at`/`effective_now` domain used throughout
    # this file.
    #
    # Snapshotted BEFORE the row query below, not after: a scan that writes
    # to attendance_records in between would otherwise get an updated_at
    # earlier than this poll's own "now", so it would (a) already have
    # missed the row query that already ran and (b) be excluded from every
    # future poll too, since the next `since` would be >= its updated_at —
    # silently dropping that update forever. Snapshotting first guarantees
    # any such write's updated_at is >= this poll's watermark, so it is
    # correctly picked up on the very next poll instead.
    db_now_row = execute_query_one("SELECT CURRENT_TIMESTAMP AS now")
    server_time = (db_now_row['now'].replace(tzinfo=None)
                   if db_now_row and db_now_row.get('now') else effective_now)

    loc_clause = 'AND s.location_id = %s' if location_filter else ''
    since_clause = 'AND ar.updated_at > %s' if since else ''
    params = (selected_date,) + ((location_filter,) if location_filter else ()) + ((since,) if since else ())
    log_rows = execute_query(f"""
        SELECT ar.staff_id, ar.clock_in_time, ar.clock_out_time, ar.auto_closed, ar.updated_at
        FROM attendance_records ar
        JOIN staff s ON s.id = ar.staff_id
        WHERE ar.record_date = %s {loc_clause} {since_clause}
    """, params, fetch=True) or []

    updates = []
    for r in log_rows:
        total_hours = 0
        if r['clock_out_time']:
            total_hours = round((r['clock_out_time'] - r['clock_in_time']).total_seconds() / 3600, 2)
        elif selected_date == today:
            elapsed = (effective_now - r['clock_in_time']).total_seconds()
            total_hours = round(max(0, elapsed) / 3600, 2)
        break_total = _break_hours_by_date(r['staff_id'], selected_date, selected_date, effective_now).get(selected_date, 0.0)
        total_hours = round(max(0.0, total_hours - break_total), 2)

        updates.append({
            'staff_id': str(r['staff_id']),
            'status': 'in' if not r['clock_out_time'] else 'out',
            'log_times': f"{format_time12(r['clock_in_time'])}–{format_time12(r['clock_out_time']) if r['clock_out_time'] else '…'}",
            'auto_closed': bool(r['auto_closed']),
            'working_hours': format_hrs_min(total_hours),
        })

    return jsonify({'success': True, 'server_time': server_time.isoformat(), 'updates': updates})


def _is_on_leave(staff_id, on_date):
    """True if this staff member is On Leave on this date — either marked
    via the Attendance page (attendance_leave_marks) or covered by an
    approved leave_request. Single check used to enforce mutual exclusivity
    with Clock In/Out in both directions."""
    if execute_query_one("SELECT id FROM attendance_leave_marks WHERE staff_id = %s AND mark_date = %s",
                          (staff_id, on_date)):
        return True
    if execute_query_one("""
        SELECT id FROM leave_requests WHERE staff_id = %s AND status = 'approved'
          AND COALESCE(applied_start_date, start_date) <= %s AND end_date >= %s
    """, (staff_id, on_date, on_date)):
        return True
    return False


@payroll_bp.route('/attendance/timesheet/<staff_id>')
@login_required
def attendance_timesheet(staff_id):
    """Read-only Timesheet for one employee over a date RANGE: per-day
    working hours (summed from that day's Clock In/Out cycles —
    attendance_records) and whether that day was marked On Leave
    (attendance_leave_marks OR an approved leave_request). Defaults to the
    live current calendar month when no from/to is given. Purely a summary
    view — no editing capability beyond what the Attendance page's own date
    view already offers."""
    staff = execute_query_one("""
        SELECT s.id, s.employee_id, s.first_name, s.last_name,
               d.name AS department_name, l.name AS location_name
        FROM staff s
        LEFT JOIN departments d ON s.department_id = d.id
        LEFT JOIN locations l ON s.location_id = l.id
        WHERE s.id = %s
    """, (staff_id,))
    if not staff:
        flash('Employee not found', 'error')
        return redirect(url_for('payroll.attendance'))

    effective_now = _effective_now()
    today = effective_now.date()
    from_param = request.args.get('from')
    to_param = request.args.get('to')
    try:
        period_start = datetime.strptime(from_param, '%Y-%m-%d').date() if from_param else today.replace(day=1)
        period_end = datetime.strptime(to_param, '%Y-%m-%d').date() if to_param else today.replace(
            day=calendar.monthrange(today.year, today.month)[1])
        if period_end < period_start:
            period_start, period_end = period_end, period_start
        # Sane cap so a mistyped/malicious range can't force a huge scan.
        if (period_end - period_start).days > 366:
            period_end = period_start + timedelta(days=366)
    except ValueError:
        period_start = today.replace(day=1)
        period_end = today.replace(day=calendar.monthrange(today.year, today.month)[1])

    log_rows = execute_query("""
        SELECT record_date, clock_in_time, clock_out_time, auto_closed FROM attendance_records
        WHERE staff_id = %s AND record_date BETWEEN %s AND %s
    """, (staff_id, period_start, period_end), fetch=True) or []
    log_by_date = {r['record_date']: r for r in log_rows}

    leave_marks = execute_query("""
        SELECT mark_date, is_auto FROM attendance_leave_marks
        WHERE staff_id = %s AND mark_date BETWEEN %s AND %s
    """, (staff_id, period_start, period_end), fetch=True) or []
    auto_leave_dates = {m['mark_date'] for m in leave_marks if m['is_auto']}
    leave_dates = set(_approved_leave_request_dates(staff_id, period_start, period_end)) | \
        set(_attendance_marked_leave_dates(staff_id, period_start, period_end))
    break_hours_by_date = _break_hours_by_date(staff_id, period_start, period_end, effective_now)

    days = []
    d = period_start
    total_month_hours = 0
    total_leave_days = 0
    while d <= period_end:
        log = log_by_date.get(d)
        day_hours = 0
        if log:
            if log['clock_out_time']:
                day_hours = round((log['clock_out_time'] - log['clock_in_time']).total_seconds() / 3600, 2)
            elif d == today:
                elapsed_seconds = (effective_now - log['clock_in_time']).total_seconds()
                day_hours = round(max(0, elapsed_seconds) / 3600, 2)
            # On Break time is tracking-only — subtracted from the displayed
            # figure, same as the Attendance page (Part 6).
            day_hours = round(max(0.0, day_hours - break_hours_by_date.get(d, 0.0)), 2)
        is_leave = d.isoformat() in leave_dates
        total_month_hours += day_hours
        if is_leave:
            total_leave_days += 1
        days.append({'date': d, 'logged': log is not None, 'hours': day_hours, 'is_leave': is_leave,
                     'is_leave_auto': d in auto_leave_dates})
        d += timedelta(days=1)

    # `back_url` retained for the "from Attendance" breadcrumb chain below —
    # a direct, unconditional link to the Attendance page (not
    # browser-history navigation), restoring whichever date/location it was
    # showing when its "View" link was clicked (see attendance.html).
    return_date = (request.args.get('return_date') or '').strip()
    return_location = (request.args.get('return_location') or '').strip()
    back_url = url_for('payroll.attendance', date=return_date or None, location=return_location or None)

    # Two distinct entry points, two distinct breadcrumb chains: the
    # Attendance page's own "View" link (default) vs Employee Profile's
    # "Timesheet" button (ts_origin=profile, carrying that profile's own
    # from_cycle/cycle-chain state — see employee_profile.html's Timesheet
    # link) — the trail must reflect whichever page the user actually came
    # from, not always assume Attendance.
    staff_name = f"{staff['first_name']} {staff['last_name']}"
    if request.args.get('ts_origin') == 'profile':
        from_cycle = request.args.get('from_cycle')
        cycle_chain_origin = request.args.get('cycle_chain_origin')
        cycle_origin = request.args.get('cycle_origin')
        hist_year = request.args.get('hist_year')
        hist_location = request.args.get('hist_location')
        carry_location = (request.args.get('location') or '').strip()
        profile_url = url_for('payroll.employee_profile', staff_id=staff_id, from_cycle=from_cycle or None,
                               origin=cycle_chain_origin or None, cycle_origin=cycle_origin or None,
                               hist_year=hist_year or None, hist_location=hist_location or None,
                               location=carry_location or None)
        breadcrumbs = _cycle_chain_crumbs(from_cycle, cycle_chain_origin, carry_location, cycle_origin,
                                           hist_year, hist_location)
        breadcrumbs = breadcrumbs + [{'label': staff_name, 'url': profile_url}, {'label': 'Timesheet', 'url': None}]
    else:
        home_pay_calendar = (request.args.get('home_pay_calendar') or '').strip()
        home_expense_period = (request.args.get('home_expense_period') or '').strip()
        breadcrumbs = [
            _home_crumb(pay_calendar=home_pay_calendar or 'none', location=return_location or None,
                        expense_period=home_expense_period or None),
            {'label': 'Attendance', 'url': url_for('payroll.attendance', date=return_date or None,
                                                     location=return_location or None,
                                                     home_pay_calendar=home_pay_calendar or 'none',
                                                     home_expense_period=home_expense_period or None)},
            {'label': f"Timesheet: {staff_name}", 'url': None},
        ]

    return render_template('payroll/timesheet.html', staff=staff, days=days,
                            period_start=period_start, period_end=period_end,
                            total_month_hours=round(total_month_hours, 2),
                            total_leave_days=total_leave_days,
                            today=today, back_url=back_url, breadcrumbs=breadcrumbs)

