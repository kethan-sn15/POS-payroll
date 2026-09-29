"""Emp2oyee Self-Service Portal — the entire experience for the 'employee'
role (routes/security.py's ROLE_EMPLOYEE): a plain staff member who signed in
with an email matching an existing staff.email but isn't an admin. Scoped
strictly to their OWN data — every route below reads staff_id from
session['staff_id'] only, never from a URL/form param, so there is no way
for one employee session to view or act on another employee's records.

This blueprint is intentionally separate from routes/payroll.py (the admin
Payroll module): reusing payroll's own routes would mean either (a) widening
PAYROLL_SELF_SERVICE_ENDPOINTS to admin routes that take staff_id from the
URL — a real cross-employee data leak — or (b) bolting a self-scoping branch
onto every admin route. A dedicated blueprint with its own before_request
guard (portal_login_required) is the safer, clearer boundary. Where the
underlying data model/logic already exists in payroll.py, it's imported and
reused rather than duplicated (see the _effective_now/_is_on_leave/etc.
imports below).
"""
from datetime import date, datetime, timedelta
from functools import wraps

from flask import Blueprint, render_template, request, redirect, url_for, flash, session, g
from werkzeug.security import check_password_hash

from database import execute_query, execute_query_one, record_audit_log
from security import (get_or_create_current_user, current_user_role, admin_emails, ROLE_EMPLOYEE,
                      employee_access_block_message)
from password_vault import encrypt_password, decrypt_password
import otp_utils
from otp_utils import (create_reset_request, verify_and_consume_otp, send_otp_email,
                        seconds_until_resend_allowed, send_password_changed_email)
from .helpers import compute_standard_hours_per_day, time_to_12h_parts
from .payroll import (
    _effective_now,
    _is_on_leave,
    _approved_leave_request_dates,
    _approved_leave_overlap_dates,
    _format_leave_overlap_error,
    _attendance_marked_leave_dates,
    _break_hours_by_date,
    _current_break_open,
)

portal_bp = Blueprint('portal', __name__)


def portal_login_required(f):
    """Blueprint-level guard (applied per-route, mirroring the pattern every
    payroll.py route already uses with @login_required): every /portal/*
    route requires a real, currently-resolved 'employee' role — not just
    "logged in" — and a linked staff_id. An admin/manager/worker session
    hitting any /portal/ URL directly is bounced, not just kept off the nav.

    staff_id is re-resolved from get_or_create_current_user() (the same
    self-healing DB-backed lookup security.py uses for role) rather than
    trusted from session['staff_id'] alone — that key is normally seeded at
    login (either routes/auth.py's Google OAuth, or this blueprint's own
    email+password login()), but the role/staff-link bootstrap in
    security.get_or_create_current_user() also re-checks on every request,
    so this stays correct even for a session that was already open when its
    staff.email link first appeared, not just a fresh login afterward."""
    @wraps(f)
    def wrapped(*args, **kwargs):
        if not session.get('authenticated'):
            return redirect(url_for('portal.login'))
        # Resolved first so a disabled / deactivated employee is signed out
        # on their very next request (security.get_or_create_current_user
        # returns None for them and records why), instead of keeping a
        # 30-day session alive after an admin switches their access off.
        user = get_or_create_current_user()
        blocked = getattr(g, '_sn_access_blocked', None)
        if user is None and blocked:
            session.clear()
            flash(blocked, 'error')
            return redirect(url_for('portal.login'))
        if current_user_role() != ROLE_EMPLOYEE:
            flash('That section is for employee accounts only.', 'error')
            return redirect(url_for('main.dashboard'))
        staff_id = user.get('staff_id') if user else None
        if not staff_id:
            flash('Your account is not linked to a staff record. Please contact an administrator.', 'error')
            return redirect(url_for('portal.logout'))
        session['staff_id'] = str(staff_id)
        return f(*args, **kwargs)
    return wrapped


@portal_bp.route('/login', methods=['GET', 'POST'])
def login():
    """Employee Portal's own email + password login — entirely separate
    from, and never calls into, the admin Google OAuth flow
    (routes/auth.py, unchanged). Checks staff.email + staff.password_hash
    directly (see database.init_portal_auth_schema).

    On success, the session is seeded through the exact same
    get_or_create_current_user() role/staff-link resolution the Google
    OAuth flow already uses (routes/auth.py, security.py) — so every
    existing employee-role guard (this blueprint's portal_login_required,
    plus payroll_access_guard/require_module_view on every other module)
    keeps working completely unchanged for a password-authenticated
    session, with zero new authorization logic to get wrong.

    Deliberately does NOT redirect an already-authenticated employee away
    to portal.home. This page also hosts the barcode "Mark Attendance"
    kiosk scanner (static/js/attendance-scan.js) — an unauthenticated
    widget meant to work on a shared device regardless of who (if anyone)
    is currently logged in on it. An auto-redirect here made that scanner
    completely unreachable any time an employee session was already active
    in that browser (e.g. a second tab, or someone who forgot to sign out)
    — confirmed via a real browser test: opening this URL in a new tab
    while logged in landed on the portal dashboard instead of the login/
    scan page. Harmless to leave reachable while logged in: submitting the
    form again just re-authenticates the same session.

    Instead, a signed-in visitor sees a small "Signed in as ..." notice
    with a direct link to their dashboard (see already_signed_in_as below)
    — so a plain revisit isn't a silent dead-end, without blocking the
    scan panel the way a hard redirect would.

    already_signed_in_as is deliberately gated on role == ROLE_EMPLOYEE,
    not just session.get('authenticated') — this page (and this browser)
    is also reachable while an ADMIN/manager is signed into the main app
    (e.g. the same device, or the same browser profile). Showing "Signed
    in as <admin>" with a "Go to Dashboard" link here would be both wrong
    (an admin has no Employee Portal dashboard) and misleading — that link
    would just bounce them straight back with a "That section is for
    employee accounts only" flash (portal_login_required, above)."""
    already_signed_in_as = None
    if session.get('authenticated') and current_user_role() == ROLE_EMPLOYEE:
        already_signed_in_as = session.get('user_name')

    if request.method == 'POST':
        email = (request.form.get('email') or '').strip().lower()
        password = request.form.get('password') or ''

        # An admin typing their own email into this form is a wrong-door
        # mistake, not a bad password — called out explicitly (and checked
        # before the staff lookup below) so they're told to use the main
        # Payroll login instead of getting a misleading "incorrect password".
        if email and email in admin_emails():
            flash('This looks like an admin account. Please use the main Payroll login instead of the Employee Portal.', 'error')
            return render_template('portal/login.html')

        staff = execute_query_one(
            "SELECT id, first_name, last_name, email, password_hash, password_encrypted "
            "FROM staff WHERE LOWER(email) = %s",
            (email,)) if email else None

        # Reversible encryption (password_encrypted) is the current scheme —
        # decrypt-and-compare. A staff row that hasn't been reset since that
        # change still only has the legacy one-way password_hash, so it
        # falls back to hash-compare; either way the message below stays
        # identical, never revealing which part (or which scheme) was wrong.
        password_ok = False
        if staff and staff.get('password_encrypted'):
            password_ok = decrypt_password(staff['password_encrypted']) == password
        elif staff and staff.get('password_hash'):
            password_ok = check_password_hash(staff['password_hash'], password)

        if not staff or not password_ok:
            flash('Incorrect email or password.', 'error')
            return render_template('portal/login.html')

        # Login Access (Employee Accounts) off, or the employee marked
        # Inactive, blocks the login OUTRIGHT even with a correct password.
        # Checked only AFTER the password is verified so this specific
        # message can't be used to probe which emails exist/are disabled.
        # No data is touched; re-enabling restores access immediately.
        blocked = employee_access_block_message(staff['id'])
        if blocked:
            flash(blocked, 'error')
            return render_template('portal/login.html')

        session.clear()
        session.permanent = True
        session['authenticated'] = True
        session['user_id'] = staff['email']
        session['user_name'] = f"{staff['first_name']} {staff['last_name']}"

        user = get_or_create_current_user()
        if not user or user.get('role') != ROLE_EMPLOYEE or not user.get('staff_id'):
            # Only reachable if this account's role was manually set to
            # something else (e.g. manager) via Users & Access — the
            # Portal's password login is for plain employee accounts only.
            session.clear()
            flash('This account is not set up for Portal access. Contact an administrator.', 'error')
            return render_template('portal/login.html')

        session['staff_id'] = str(user['staff_id'])
        flash(f"Welcome, {staff['first_name']}!", 'success')
        return redirect(url_for('portal.home'))

    return render_template('portal/login.html', already_signed_in_as=already_signed_in_as)


@portal_bp.route('/logout')
def logout():
    """Employee Portal's own logout — returns to /portal/login, never to
    admin's Google sign-in page. Independent of routes/auth.py's logout()
    (which stays admin-only and unchanged); this one skips the
    user_sessions bookkeeping that route does since password-login sessions
    never write a user_sessions row in the first place (that logging only
    happens in the Google OAuth callback)."""
    session.clear()
    # "Signed out" (account session), never "Logged out" — that wording is
    # reserved for the Clock In/Out attendance action below, which this
    # route has nothing to do with. Before this rename, both used
    # "Logged out"-shaped text (this route's own flash, plus
    # attendance_clock's 'Logged out successfully.'), which read as the
    # same event even though ending your session and clocking out for the
    # day are completely independent — confirmed as the actual source of
    # confusion this was fixed for.
    flash('You have been signed out.', 'info')
    return redirect(url_for('portal.login'))


@portal_bp.route('/forgot-password', methods=['GET', 'POST'])
def forgot_password():
    """Employee Portal 'Forgot Password' — step 1 (request an OTP), and also
    the target of the Reset Password page's own "Resend OTP" button (same
    route, same email re-submitted). Always shows a generic confirmation
    when the email doesn't match any staff record, so this can never be
    used to enumerate employee emails — but a REAL SMTP failure for an
    email that DOES match surfaces a real error instead of a fake success
    (explicit requirement), and a resend within the cooldown window is
    rejected with a clear "wait N seconds" message rather than silently
    sending another email."""
    if request.method == 'POST':
        email = (request.form.get('email') or '').strip().lower()
        staff = execute_query_one("SELECT id, email FROM staff WHERE LOWER(email) = %s", (email,)) if email else None
        if staff:
            wait = seconds_until_resend_allowed('staff_password_resets', 'staff_id', staff['id'])
            if wait > 0:
                flash(f'Please wait {wait} second(s) before requesting another code.', 'warning')
                return redirect(url_for('portal.reset_password', email=request.form.get('email', '')))

            otp = create_reset_request('staff_password_resets', 'staff_id', staff['id'])
            result, detail = send_otp_email(staff['email'], otp, 'Employee Portal')
            if result == otp_utils.SENT:
                flash('A reset code has been sent to that email.', 'success')
            elif result == otp_utils.NOT_CONFIGURED:
                flash(f'{detail} Contact an administrator.', 'error')
                return redirect(url_for('portal.forgot_password'))
            else:
                flash(f'{detail} Please try again in a few minutes.', 'error')
                return redirect(url_for('portal.forgot_password'))
        else:
            # Deliberately identical wording/redirect as the success path
            # above so an unknown email can't be distinguished from a real
            # one that was just rate-limited or successfully sent.
            flash('If that email is registered, a reset code has been sent.', 'info')
        return redirect(url_for('portal.reset_password', email=request.form.get('email', '')))

    return render_template('portal/forgot_password.html')


@portal_bp.route('/reset-password', methods=['GET', 'POST'])
def reset_password():
    """Employee Portal 'Forgot Password' — step 2 (verify OTP + set new
    password)."""
    if request.method == 'POST':
        email = (request.form.get('email') or '').strip().lower()
        otp = request.form.get('otp') or ''
        new_password = request.form.get('new_password') or ''
        confirm_password = request.form.get('confirm_password') or ''

        staff = execute_query_one("SELECT id FROM staff WHERE LOWER(email) = %s", (email,)) if email else None
        if not staff:
            flash('Invalid or expired code.', 'error')
        elif len(new_password) < 8:
            flash('New password must be at least 8 characters.', 'error')
        elif new_password != confirm_password:
            flash('New password and confirmation do not match.', 'error')
        elif not verify_and_consume_otp('staff_password_resets', 'staff_id', staff['id'], otp):
            flash('Invalid or expired code.', 'error')
        else:
            # Clears the legacy hash (if any) as part of the same write —
            # password_encrypted is the sole source of truth going forward
            # for this employee, and admin can view this new value
            # immediately (Part 1, point 5) since it's stored encrypted,
            # not hashed.
            execute_query("UPDATE staff SET password_hash = NULL, password_encrypted = %s WHERE id = %s",
                          (encrypt_password(new_password), staff['id']))
            record_audit_log(
                actor_user_id=None, actor_api_key_id=None,
                action='employee_portal.password_reset_self',
                target_type='staff', target_id=staff['id'],
                route=request.path, method=request.method, status_code=200,
                ip_address=request.remote_addr, user_agent=request.headers.get('User-Agent'),
                success=True, metadata={'method': 'otp_self_reset'},
            )
            send_password_changed_email(email, 'Employee Portal')
            flash('Password reset successfully. You can now sign in with your new password.', 'success')
            return redirect(url_for('portal.login'))

    return render_template('portal/reset_password.html', email=request.args.get('email', ''))


def set_staff_portal_password(email: str, password: str):
    """Set/replace a staff member's Employee Portal password. Not exposed
    as an HTTP route (no admin UI for this yet — out of this feature's
    scope) — call from a one-off script/shell, e.g.:
        python -c "from routes.portal import set_staff_portal_password as s; s('EMAIL', 'PASSWORD')"
    Returns True if a matching staff row was found and updated."""
    email = (email or '').strip().lower()
    staff = execute_query_one("SELECT id FROM staff WHERE LOWER(email) = %s", (email,))
    if not staff:
        return False
    execute_query("UPDATE staff SET password_hash = NULL, password_encrypted = %s WHERE id = %s",
                  (encrypt_password(password), staff['id']))
    return True


def _current_staff_id():
    """The ONLY source of "which employee" for every route in this
    blueprint — never a URL or form parameter. Guaranteed present (and
    freshly re-verified) by portal_login_required before any view function
    runs."""
    return session['staff_id']


def _current_staff_row():
    return execute_query_one("""
        SELECT s.*, d.name AS department_name, p.title AS position_title, l.name AS location_name
        FROM staff s
        LEFT JOIN departments d ON s.department_id = d.id
        LEFT JOIN positions p ON s.position_id = p.id
        LEFT JOIN locations l ON s.location_id = l.id
        WHERE s.id = %s
    """, (_current_staff_id(),))


@portal_bp.context_processor
def inject_portal_identity():
    """Makes the logged-in employee's name/ID available to every portal/*
    template (the sidebar header, templates/portal/_base.html) without every
    view function having to fetch and pass it individually. Reads
    session['staff_id'] only (never a URL/form param, same rule as
    _current_staff_id()) and is a no-op outside an authenticated portal
    request (e.g. portal/login.html, which doesn't extend _base.html and
    never has staff_id set) so it's always safe to call."""
    staff_id = session.get('staff_id')
    if not staff_id:
        return {}
    identity = execute_query_one(
        "SELECT first_name, last_name, employee_id FROM staff WHERE id = %s", (staff_id,))
    return {'portal_identity': identity}


def _home_crumb():
    return {'label': 'Employee Portal', 'url': url_for('portal.home')}


def _parse_date_arg(raw):
    """Parse a 'YYYY-MM-DD' query-string date, returning None for anything
    missing/malformed so callers can fall back to a sane default instead of
    erroring on a hand-edited URL."""
    if not raw:
        return None
    try:
        return datetime.strptime(raw, '%Y-%m-%d').date()
    except ValueError:
        return None


@portal_bp.route('/')
@portal_login_required
def home():
    """Portal hub: today's clock status, a This Week preview, and the most
    recent leave requests — each links through to its own full page (My
    Attendance / Request Leave) rather than repeating the top nav's own
    role as a plain destination list."""
    staff_id = _current_staff_id()
    staff = _current_staff_row()
    if not staff:
        flash('Your staff record could not be found. Please contact an administrator.', 'error')
        return redirect(url_for('portal.logout'))

    effective_now = _effective_now()
    today = effective_now.date()
    log = execute_query_one(
        "SELECT clock_in_time, clock_out_time FROM attendance_records WHERE staff_id = %s AND record_date = %s",
        (staff_id, today))
    on_leave_today = _is_on_leave(staff_id, today)
    today_hours = 0
    if log:
        if log['clock_out_time']:
            today_hours = round((log['clock_out_time'] - log['clock_in_time']).total_seconds() / 3600, 2)
        else:
            elapsed = (effective_now - log['clock_in_time']).total_seconds()
            today_hours = round(max(0, elapsed) / 3600, 2)
        break_today = _break_hours_by_date(staff_id, today, today, effective_now).get(today, 0.0)
        today_hours = round(max(0.0, today_hours - break_today), 2)
    on_break_today = _current_break_open(staff_id, today) is not None
    # See attendance()'s identical today_is_conflict for the full rationale.
    today_is_conflict = on_leave_today and log is not None

    pending_count = execute_query_one(
        "SELECT COUNT(*) AS count FROM leave_requests WHERE staff_id = %s AND status = 'pending'",
        (staff_id,))

    # This Week preview — same attendance_records + hours-so-far computation
    # as the full Attendance page (attendance() below), just aggregated to a
    # single days-worked/total-hours pair instead of a day-by-day table, so
    # the Home page can show something real instead of empty space without
    # duplicating the Attendance page's own detailed view.
    week_start = today - timedelta(days=6)
    week_log_rows = execute_query("""
        SELECT record_date, clock_in_time, clock_out_time FROM attendance_records
        WHERE staff_id = %s AND record_date BETWEEN %s AND %s
    """, (staff_id, week_start, today), fetch=True) or []
    week_log_by_date = {r['record_date']: r for r in week_log_rows}
    week_days_worked = 0
    week_total_hours = 0.0
    d = week_start
    while d <= today:
        day_log = week_log_by_date.get(d)
        if day_log:
            week_days_worked += 1
            if day_log['clock_out_time']:
                week_total_hours += (day_log['clock_out_time'] - day_log['clock_in_time']).total_seconds() / 3600
            elif d == today:
                elapsed = (effective_now - day_log['clock_in_time']).total_seconds()
                week_total_hours += max(0, elapsed) / 3600
        d += timedelta(days=1)

    # Recent leave requests preview — same query as the Request Leave page
    # (leave() below), just capped to the latest 3 so it fits a summary
    # card; "View all requests" links through to the full list.
    recent_leave_requests = execute_query("""
        SELECT lr.start_date, lr.end_date, lr.status, lt.name AS leave_type_name, lt.color
        FROM leave_requests lr
        JOIN leave_types lt ON lr.leave_type_id = lt.id
        WHERE lr.staff_id = %s
        ORDER BY lr.created_at DESC
        LIMIT 3
    """, (staff_id,), fetch=True) or []

    # Home is the Portal's own root/landing page — a single-segment
    # breadcrumb here just renders as a standalone "Employee Portal" label
    # (portal/_breadcrumb.html's {% if breadcrumbs %} guard, since there's
    # nothing to link back to before it), which duplicated the sidebar's
    # own "EMPLOYEE PORTAL" branding sitting right next to it. Every other
    # page's breadcrumbs (My Attendance, My Profile, Request Leave, etc.)
    # are untouched — this is specific to Home having no real trail to show.
    breadcrumbs = []
    return render_template('portal/home.html', staff=staff, log=log, today=today,
                            on_leave_today=on_leave_today, today_hours=today_hours,
                            today_is_conflict=today_is_conflict, on_break_today=on_break_today,
                            pending_leave_count=(pending_count['count'] if pending_count else 0),
                            week_days_worked=week_days_worked, week_total_hours=round(week_total_hours, 2),
                            recent_leave_requests=recent_leave_requests,
                            breadcrumbs=breadcrumbs)


@portal_bp.route('/attendance')
@portal_login_required
def attendance():
    """My Attendance: today's status + a date-range history (days
    worked/total hours) for this employee only. Same underlying
    attendance_records/leave data model the admin Attendance/Timesheet pages
    use (see routes/payroll.py's attendance()/attendance_timesheet()) — just
    pre-scoped to this one employee, with no ID selection, and using the
    same From/To + shortcut pattern as the admin Timesheet page instead of a
    fixed window."""
    staff_id = _current_staff_id()
    effective_now = _effective_now()
    today = effective_now.date()

    log = execute_query_one(
        "SELECT clock_in_time, clock_out_time FROM attendance_records WHERE staff_id = %s AND record_date = %s",
        (staff_id, today))
    on_leave_today = _is_on_leave(staff_id, today)
    today_hours = 0
    if log:
        if log['clock_out_time']:
            today_hours = round((log['clock_out_time'] - log['clock_in_time']).total_seconds() / 3600, 2)
        else:
            elapsed = (effective_now - log['clock_in_time']).total_seconds()
            today_hours = round(max(0, elapsed) / 3600, 2)
    on_break_today = _current_break_open(staff_id, today) is not None

    # Date range: defaults to the last 7 days (including today) when no
    # from/to query params are given, but ?from=&to= (set via the Apply
    # button or a shortcut) can request any range — never clamped past
    # today, since there's no future data to show.
    period_start = _parse_date_arg(request.args.get('from')) or (today - timedelta(days=6))
    period_end = _parse_date_arg(request.args.get('to')) or today
    if period_start > period_end:
        period_start, period_end = period_end, period_start
    if period_end > today:
        period_end = today

    log_rows = execute_query("""
        SELECT record_date, clock_in_time, clock_out_time FROM attendance_records
        WHERE staff_id = %s AND record_date BETWEEN %s AND %s
    """, (staff_id, period_start, period_end), fetch=True) or []
    log_by_date = {r['record_date']: r for r in log_rows}
    leave_dates = set(_approved_leave_request_dates(staff_id, period_start, period_end)) | \
        set(_attendance_marked_leave_dates(staff_id, period_start, period_end))
    break_hours_by_date = _break_hours_by_date(staff_id, period_start, period_end, effective_now)
    today_hours = round(max(0.0, today_hours - break_hours_by_date.get(today, 0.0)), 2)

    days = []
    total_period_hours = 0
    days_worked = 0
    d = period_start
    while d <= period_end:
        day_log = log_by_date.get(d)
        hours = 0
        if day_log:
            if day_log['clock_out_time']:
                hours = round((day_log['clock_out_time'] - day_log['clock_in_time']).total_seconds() / 3600, 2)
            elif d == today:
                hours = today_hours
            hours = round(max(0.0, hours - break_hours_by_date.get(d, 0.0)), 2) if d != today else hours
            days_worked += 1
        total_period_hours += hours
        # A conflict day is simply one that's BOTH logged and on-leave —
        # real hours coexisting with an approved leave request for the same
        # date (routes/payroll.py's approve_leave never overwrites either
        # fact, see _detect_leave_attendance_conflicts). Derived directly
        # from what's already computed above rather than a separate query:
        # it's exactly the same coexistence attendance_leave_conflicts
        # exists to capture, just read here as an observation instead of a
        # stored row.
        is_leave = d.isoformat() in leave_dates
        days.append({'date': d, 'hours': hours, 'logged': day_log is not None,
                     'is_leave': is_leave, 'is_conflict': is_leave and day_log is not None})
        d += timedelta(days=1)

    # Today-specific conflict: real logged hours today AND today covered by
    # an approved leave/On Leave mark — drives the composite "Clocked In Xh
    # Ym so far — Leave approved for today" status text and keeps Clock Out
    # enabled instead of showing the disabled "On Leave" button (Step 3).
    today_is_conflict = on_leave_today and log is not None

    breadcrumbs = [_home_crumb(), {'label': 'My Attendance', 'url': None}]
    return render_template('portal/attendance.html', log=log, today=today, on_leave_today=on_leave_today,
                            today_hours=today_hours, today_is_conflict=today_is_conflict,
                            on_break_today=on_break_today,
                            days=days, days_worked=days_worked,
                            total_period_hours=round(total_period_hours, 2),
                            period_start=period_start, period_end=period_end,
                            breadcrumbs=breadcrumbs)


@portal_bp.route('/attendance/clock', methods=['POST'])
@portal_login_required
def attendance_clock():
    """Clock In / Clock Out for the CURRENT session's own staff_id only —
    the exact same one-pair-per-day logic as payroll.attendance_clock
    (routes/payroll.py), reimplemented here (not reused directly) because
    that route takes staff_id from the URL: whitelisting it into
    PAYROLL_SELF_SERVICE_ENDPOINTS would let any employee act on ANY
    staff_id. This version never reads staff_id from the request at all.

    Deliberately worded "Clock In/Out" everywhere (buttons, badges, these
    flash messages) rather than "Log In/Out" — this attendance action is
    otherwise easy to confuse with actually signing in/out of the account
    (portal.login/portal.logout, unrelated to this route and to
    attendance_records entirely), especially since the sidebar's own
    account-logout link used to read just "Logout". Confirmed as a real
    source of confusion; "Sign In/Out" is now reserved for the account,
    "Clock In/Out" for this."""
    staff_id = _current_staff_id()
    now = _effective_now()
    target_date = now.date()
    existing = execute_query_one(
        "SELECT id, clock_out_time FROM attendance_records WHERE staff_id = %s AND record_date = %s",
        (staff_id, target_date))

    if existing and existing['clock_out_time']:
        flash('You are already clocked out for today.', 'warning')
        return redirect(url_for('portal.attendance'))

    if not existing and _is_on_leave(staff_id, target_date):
        flash('You are marked On Leave today — Clock In is disabled. Contact an administrator if this is a mistake.', 'error')
        return redirect(url_for('portal.attendance'))

    if existing:
        execute_query(
            "UPDATE attendance_records SET clock_out_time = %s, updated_at = CURRENT_TIMESTAMP WHERE id = %s",
            (now, existing['id']))
        flash('Clocked out successfully.', 'success')
    else:
        execute_query(
            "INSERT INTO attendance_records (staff_id, record_date, clock_in_time) VALUES (%s, %s, %s)",
            (staff_id, target_date, now))
        flash('Clocked in successfully.', 'success')

    return redirect(url_for('portal.attendance'))


@portal_bp.route('/break/start', methods=['POST'])
@portal_login_required
def break_start():
    """Start an On Break period (Part 6) for the CURRENT session's own
    staff_id — only while actually clocked in today (no open clock-in, no
    break). Self-service, same as attendance_clock above; admin's
    Attendance view is read-only (see Part 3)."""
    staff_id = _current_staff_id()
    now = _effective_now()
    today = now.date()

    log = execute_query_one(
        "SELECT id, clock_out_time FROM attendance_records WHERE staff_id = %s AND record_date = %s",
        (staff_id, today))
    if not log or log['clock_out_time']:
        flash('You must be clocked in to start a break.', 'error')
        return redirect(url_for('portal.attendance'))

    if _current_break_open(staff_id, today):
        flash('You are already on break.', 'warning')
        return redirect(url_for('portal.attendance'))

    execute_query(
        "INSERT INTO attendance_breaks (staff_id, record_date, break_start) VALUES (%s, %s, %s)",
        (staff_id, today, now))
    flash('Break started.', 'success')
    return redirect(url_for('portal.attendance'))


@portal_bp.route('/break/end', methods=['POST'])
@portal_login_required
def break_end():
    """End the current On Break period — status returns to Clocked In
    (still clocked in, just resumed; see Part 6, point 19)."""
    staff_id = _current_staff_id()
    now = _effective_now()
    today = now.date()

    open_break = _current_break_open(staff_id, today)
    if not open_break:
        flash('You are not currently on break.', 'error')
        return redirect(url_for('portal.attendance'))

    execute_query("UPDATE attendance_breaks SET break_end = %s WHERE id = %s", (now, open_break['id']))
    flash('Break ended — you are Clocked In again.', 'success')
    return redirect(url_for('portal.attendance'))


@portal_bp.route('/profile')
@portal_login_required
def profile():
    """My Profile — read only. Salary/bank/contact edits stay admin-only
    (Employee Profile's own Edit form, routes/payroll.py), per the existing
    one-way payroll_profile_overrides sync rule; this page never writes."""
    staff = _current_staff_row()
    if not staff:
        flash('Your staff record could not be found. Please contact an administrator.', 'error')
        return redirect(url_for('portal.logout'))

    staff['effective_standard_hours'] = compute_standard_hours_per_day(staff)
    start_hour12, start_minute, start_ampm = time_to_12h_parts(staff.get('work_start_time'))
    end_hour12, end_minute, end_ampm = time_to_12h_parts(staff.get('work_end_time'))
    break_total = staff.get('work_break_minutes') or 0
    break_hours, break_minutes_part = divmod(break_total, 60)

    breadcrumbs = [_home_crumb(), {'label': 'My Profile', 'url': None}]
    return render_template('portal/profile.html', staff=staff,
                            start_hour12=start_hour12, start_minute=start_minute, start_ampm=start_ampm,
                            end_hour12=end_hour12, end_minute=end_minute, end_ampm=end_ampm,
                            break_hours=break_hours, break_minutes_part=break_minutes_part,
                            breadcrumbs=breadcrumbs)


@portal_bp.route('/leave', methods=['GET', 'POST'])
@portal_login_required
def leave():
    """Request Leave — a form (leave type + date range + reason) that
    inserts into the EXISTING leave_requests table, always tied to this
    session's own staff_id (no dropdown to act as someone else), plus this
    employee's own past/pending requests below it. Submitted rows need no
    admin-side changes to surface: routes/payroll.py's leave() pending-list
    query and approve_leave/reject_leave already have zero staff/admin
    scoping, and _effective_leave_dates() already picks up any
    status='approved' row with no separate sync step."""
    staff_id = _current_staff_id()

    if request.method == 'POST':
        leave_type_id = request.form.get('leave_type_id')
        start_date_raw = request.form.get('start_date')
        end_date_raw = request.form.get('end_date')
        reason = (request.form.get('reason') or '').strip()

        missing = []
        if not leave_type_id:
            missing.append('Leave Type')
        if not start_date_raw:
            missing.append('Start Date')
        if not end_date_raw:
            missing.append('End Date')
        if not reason:
            missing.append('Reason')

        if missing:
            flash('Please fill in the following required field(s): ' + ', '.join(missing) + '.', 'error')
        else:
            try:
                from datetime import datetime as _dt
                start = _dt.strptime(start_date_raw, '%Y-%m-%d').date()
                end = _dt.strptime(end_date_raw, '%Y-%m-%d').date()
            except ValueError:
                flash('Enter valid dates.', 'error')
                start = end = None

            if start and end:
                if end < start:
                    flash('End date cannot be before start date.', 'error')
                else:
                    leave_type = execute_query_one(
                        "SELECT id FROM leave_types WHERE id = %s AND is_active = TRUE", (leave_type_id,))
                    if not leave_type:
                        flash('Select a valid leave type.', 'error')
                    elif (overlap_dates := _approved_leave_overlap_dates(staff_id, start, end)):
                        # Part 8: block a request overlapping this SAME
                        # employee's own already-approved leave — the
                        # employee-facing counterpart to the admin route's
                        # identical check (payroll.leave_request()), so it
                        # can't be bypassed by submitting straight to this
                        # endpoint either. Only 'approved' status blocks;
                        # this employee's own Pending/Rejected requests, and
                        # any other employee's leave entirely, never do.
                        flash(_format_leave_overlap_error(overlap_dates), 'error')
                    else:
                        # Same business-day (Mon-Fri) counting convention as
                        # the existing admin leave_request() route
                        # (routes/payroll.py) — kept consistent rather than
                        # introducing a second definition of "how many days".
                        total_days = 0
                        d = start
                        while d <= end:
                            if d.weekday() < 5:
                                total_days += 1
                            d += timedelta(days=1)

                        execute_query("""
                            INSERT INTO leave_requests (staff_id, leave_type_id, start_date, end_date, total_days, reason)
                            VALUES (%s, %s, %s, %s, %s, %s)
                        """, (staff_id, leave_type_id, start, end, total_days, reason or None))
                        flash('Leave request submitted successfully!', 'success')
                        return redirect(url_for('portal.leave'))

    leave_types = execute_query(
        "SELECT id, name FROM leave_types WHERE is_active = TRUE ORDER BY name", fetch=True) or []
    # approved_by is the reviewing admin's real name/email captured at
    # approve/reject time (a plain TEXT column — see database.py's
    # init_leave_requests_reviewer_schema; no staff record involved), so no
    # join/derivation is needed here, unlike before.
    my_requests = execute_query("""
        SELECT lr.*, lt.name AS leave_type_name, lt.color,
               lr.approved_by AS approved_by_name
        FROM leave_requests lr
        JOIN leave_types lt ON lr.leave_type_id = lt.id
        WHERE lr.staff_id = %s
        ORDER BY lr.created_at DESC
    """, (staff_id,), fetch=True) or []

    breadcrumbs = [_home_crumb(), {'label': 'Request Leave', 'url': None}]
    return render_template('portal/leave.html', leave_types=leave_types, my_requests=my_requests,
                            today=date.today().isoformat(), breadcrumbs=breadcrumbs)

