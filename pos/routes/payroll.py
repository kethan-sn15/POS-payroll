from flask import Blueprint, render_template, request, redirect, url_for, flash, jsonify, current_app, session
from database import execute_query, execute_query_one
from security import current_user_role, ROLE_ADMIN
from attendance_jobs import run_daily_attendance_checks
from .auth import login_required
from .helpers import (get_current_staff_id, compute_standard_hours_per_day, time_to_12h_parts,
                       format_time12, format_hrs_min)
from datetime import datetime, date, timedelta
import calendar
import json
import re
import uuid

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
    period_end]. Expands each request's start_date..end_date range, clipped
    to the period, into one date string per day."""
    reqs = execute_query("""
        SELECT start_date, end_date FROM leave_requests
        WHERE staff_id = %s AND status = 'approved'
          AND start_date <= %s AND end_date >= %s
    """, (staff_id, period_end, period_start), fetch=True) or []
    dates = []
    for r in reqs:
        d = max(r['start_date'], period_start)
        last = min(r['end_date'], period_end)
        while d <= last:
            dates.append(d.isoformat())
            d += timedelta(days=1)
    return dates


def _attendance_marked_leave_dates(staff_id, period_start, period_end):
    """Every date this staff member was marked On Leave via the
    Attendance page (attendance_leave_marks), within [period_start,
    period_end]."""
    marks = execute_query("""
        SELECT mark_date FROM attendance_leave_marks
        WHERE staff_id = %s AND mark_date BETWEEN %s AND %s
    """, (staff_id, period_start, period_end), fetch=True) or []
    return [m['mark_date'].isoformat() for m in marks]


def _effective_leave_dates(staff_id, period_start, period_end, saved_leave_dates=None):
    """Single source of truth for a Pay Calculator's "Leave Days Taken":
    the union of (a) whatever leave_dates were already explicitly saved on
    this cycle's payroll_entries row (an admin's own prior edits — always
    kept, including any half-day flag), (b) dates covered by an APPROVED
    leave_request, and (c) dates marked On Leave via the Attendance
    page. (b) and (c) are two different ADMISSION paths to the same
    underlying fact ("this employee didn't work this day") and are merged
    by date so a day covered by both never counts twice — de-duplication
    here is keyed purely on the date string, first-seen-wins (so an
    already-saved half-day flag is never silently overwritten by a plain
    full-day auto-fill).

    Returns (merged_leave_dates, auto_filled_count) — the second value is
    how many entries came from (b)/(c) and were NOT already present in
    `saved_leave_dates`, used to show a transparency note in the UI so an
    admin always knows when Attendance/Leave data has silently pre-filled
    the form for them."""
    seen = set()
    merged = []
    for d in (saved_leave_dates or []):
        key = d['date'] if isinstance(d, dict) else d
        if key not in seen:
            seen.add(key)
            merged.append(d if isinstance(d, dict) else {'date': d, 'half': False})

    auto_filled = 0
    combined_auto_dates = set(_approved_leave_request_dates(staff_id, period_start, period_end)) | \
        set(_attendance_marked_leave_dates(staff_id, period_start, period_end))
    for date_str in sorted(combined_auto_dates):
        if date_str not in seen:
            seen.add(date_str)
            merged.append({'date': date_str, 'half': False})
            auto_filled += 1

    return merged, auto_filled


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
        all_employees_popup = execute_query(f"""
            SELECT s.id, s.first_name, s.last_name, s.is_active,
                   p.title AS position_title, d.name AS department_name,
                   l.name AS location_name
            FROM staff s
            LEFT JOIN positions p ON s.position_id = p.id
            LEFT JOIN departments d ON s.department_id = d.id
            LEFT JOIN locations l ON s.location_id = l.id
            {popup_loc_clause}
            ORDER BY s.is_active DESC, s.first_name, s.last_name
        """, popup_params, fetch=True) or []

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
        pay_calendars_raw = execute_query("""
            SELECT pc.id, pc.name, pc.start_date, pc.end_date, pc.period_month, pc.period_year, pc.status,
                   COUNT(pe.id) AS calculated_count,
                   COALESCE(SUM(pe.gross_pay), 0) AS total_gross_pay,
                   COALESCE(SUM(pe.net_pay), 0) AS total_net_pay,
                   (SELECT COUNT(*) FROM staff s2
                     WHERE s2.is_active = TRUE AND (s2.hire_date IS NULL OR s2.hire_date <= pc.end_date)) AS eligible_count
            FROM payroll_cycles pc
            LEFT JOIN payroll_entries pe
                   ON pe.payroll_cycle_id = pc.id AND pe.total_days IS NOT NULL
            GROUP BY pc.id
            ORDER BY pc.period_year DESC, pc.period_month DESC
        """, fetch=True) or []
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
                             existing_periods=existing_periods)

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
                             existing_periods=[])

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
    Cycle Detail page uses) and/or one Year. Uses correlated subqueries (not
    a JOIN+GROUP BY) so the same location parameter can be reused across all
    three aggregate columns without a fragile hand-built params list."""
    loc_exists = 'AND EXISTS (SELECT 1 FROM staff s3 WHERE s3.id = pe.staff_id AND s3.location_id = %s)' if location_filter else ''
    eligible_loc = 'AND s2.location_id = %s' if location_filter else ''
    year_where = 'WHERE pc.period_year = %s' if year_filter else ''

    params = []
    if location_filter:
        params.extend([location_filter, location_filter, location_filter, location_filter])
    if year_filter:
        params.append(year_filter)

    raw = execute_query(f"""
        SELECT pc.id, pc.name, pc.start_date, pc.end_date, pc.period_month, pc.period_year, pc.status,
               (SELECT COUNT(*) FROM payroll_entries pe
                 WHERE pe.payroll_cycle_id = pc.id AND pe.total_days IS NOT NULL {loc_exists}) AS calculated_count,
               (SELECT COALESCE(SUM(pe.gross_pay), 0) FROM payroll_entries pe
                 WHERE pe.payroll_cycle_id = pc.id AND pe.total_days IS NOT NULL {loc_exists}) AS total_gross_pay,
               (SELECT COALESCE(SUM(pe.net_pay), 0) FROM payroll_entries pe
                 WHERE pe.payroll_cycle_id = pc.id AND pe.total_days IS NOT NULL {loc_exists}) AS total_net_pay,
               (SELECT COUNT(*) FROM staff s2
                 WHERE s2.is_active = TRUE AND (s2.hire_date IS NULL OR s2.hire_date <= pc.end_date) {eligible_loc}) AS eligible_count
        FROM payroll_cycles pc
        {year_where}
        ORDER BY pc.period_year DESC, pc.period_month DESC
    """, tuple(params) if params else None, fetch=True) or []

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

        current = execute_query_one(f"""
            SELECT COALESCE(SUM(pe.net_pay), 0) as total FROM payroll_entries pe
            JOIN payroll_cycles pc ON pe.payroll_cycle_id = pc.id
            LEFT JOIN staff s ON s.id = pe.staff_id
            WHERE pc.end_date >= %s AND pc.end_date <= %s
              AND pe.total_days IS NOT NULL {pe_loc_clause}
        """, tuple([cur_from, cur_to] + ([location_filter] if location_filter else [])))
        current_val = float(current['total']) if current else 0.0

        prior = execute_query_one(f"""
            SELECT COALESCE(SUM(pe.net_pay), 0) as total FROM payroll_entries pe
            JOIN payroll_cycles pc ON pe.payroll_cycle_id = pc.id
            LEFT JOIN staff s ON s.id = pe.staff_id
            WHERE pc.end_date >= %s AND pc.end_date <= %s
              AND pe.total_days IS NOT NULL {pe_loc_clause}
        """, tuple([prior_from, prior_to] + ([location_filter] if location_filter else [])))
        prior_val = float(prior['total']) if prior else 0.0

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
        SELECT s.id, s.employee_id, s.first_name, s.last_name,
               l.name AS location_name, d.name AS department_name,
               pc.name AS cycle_name, pe.gross_pay, pe.deductions, pe.net_pay
        FROM payroll_entries pe
        JOIN payroll_cycles pc ON pe.payroll_cycle_id = pc.id
        JOIN staff s ON s.id = pe.staff_id
        LEFT JOIN locations l ON s.location_id = l.id
        LEFT JOIN departments d ON s.department_id = d.id
        WHERE pc.end_date >= %s AND pc.end_date <= %s
          AND pe.total_days IS NOT NULL {loc_clause}
        ORDER BY l.name NULLS LAST, s.first_name, s.last_name
    """, tuple(params), fetch=True) or []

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
        # Get leave balances for all employees
        leave_balances = execute_query("""
            SELECT lb.*, s.first_name || ' ' || s.last_name as employee_name,
                   lt.name as leave_type_name, lt.color
            FROM leave_balances lb
            JOIN staff s ON lb.staff_id = s.id
            JOIN leave_types lt ON lb.leave_type_id = lt.id
            WHERE s.is_active = TRUE AND lt.is_active = TRUE
            ORDER BY s.last_name, s.first_name, lt.name
        """, fetch=True)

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

        breadcrumbs = [_home_crumb(), {'label': 'Leave Management', 'url': None}]
        return render_template('payroll/leave/index.html',
                             leave_balances=leave_balances or [],
                             pending_requests=pending_requests or [],
                             approved_this_month=int(approved_this_month['count']), breadcrumbs=breadcrumbs)

    except Exception as e:
        flash(f'Error loading leave management: {str(e)}', 'error')
        breadcrumbs = [_home_crumb(), {'label': 'Leave Management', 'url': None}]
        return render_template('payroll/leave/index.html', leave_balances=[], pending_requests=[], breadcrumbs=breadcrumbs)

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
        staff = execute_query("SELECT id, first_name || ' ' || last_name as name FROM staff WHERE is_active = TRUE ORDER BY last_name, first_name", fetch=True)

        # Get leave types
        leave_types = execute_query("SELECT id, name, description FROM leave_types WHERE is_active = TRUE ORDER BY name", fetch=True)

        breadcrumbs = [_home_crumb(), _leave_crumb(), {'label': 'Request Leave', 'url': None}]
        return render_template('payroll/leave/request.html', staff=staff or [], leave_types=leave_types or [],
                             breadcrumbs=breadcrumbs)

    except Exception as e:
        flash(f'Error loading leave request form: {str(e)}', 'error')
        breadcrumbs = [_home_crumb(), _leave_crumb(), {'label': 'Request Leave', 'url': None}]
        return render_template('payroll/leave/request.html', staff=[], leave_types=[], breadcrumbs=breadcrumbs)

@payroll_bp.route('/leave/approve/<request_id>', methods=['POST'])
@login_required
def approve_leave(request_id):
    """Approve leave request"""
    try:
        approved_by = get_current_staff_id()

        if not approved_by:
            flash('Your account is not linked to a staff record. Please contact an administrator.', 'error')
            return redirect(url_for('payroll.leave'))

        execute_query("""
            UPDATE leave_requests
            SET status = 'approved', approved_by = %s, approved_at = CURRENT_TIMESTAMP
            WHERE id = %s
        """, (approved_by, request_id))

        flash('Leave request approved!', 'success')

    except Exception as e:
        flash(f'Error approving leave request: {str(e)}', 'error')

    return redirect(url_for('payroll.leave'))

@payroll_bp.route('/leave/reject/<request_id>', methods=['POST'])
@login_required
def reject_leave(request_id):
    """Reject leave request"""
    try:
        comments = request.form.get('comments')
        approved_by = get_current_staff_id()

        if not approved_by:
            flash('Your account is not linked to a staff record. Please contact an administrator.', 'error')
            return redirect(url_for('payroll.leave'))

        execute_query("""
            UPDATE leave_requests
            SET status = 'rejected', approved_by = %s, approved_at = CURRENT_TIMESTAMP,
                comments = %s
            WHERE id = %s
        """, (approved_by, comments, request_id))

        flash('Leave request rejected!', 'success')

    except Exception as e:
        flash(f'Error rejecting leave request: {str(e)}', 'error')

    return redirect(url_for('payroll.leave'))

@payroll_bp.route('/leave/history/<staff_id>')
@login_required
def leave_history(staff_id):
    """View leave history for a specific employee"""
    try:
        # Get staff information
        staff_info = execute_query_one("""
            SELECT s.*, d.name as department_name, l.name as location_name
            FROM staff s
            LEFT JOIN departments d ON s.department_id = d.id
            LEFT JOIN locations l ON s.location_id = l.id
            WHERE s.id = %s AND s.is_active = TRUE
        """, (staff_id,))

        if not staff_info:
            flash('Employee not found', 'error')
            return redirect(url_for('payroll.leave'))

        # Get leave requests history
        leave_requests = execute_query("""
            SELECT lr.*, lt.name as leave_type_name, lt.color,
                   CASE
                       WHEN lr.approved_by IS NOT NULL THEN
                           (SELECT first_name || ' ' || last_name FROM staff WHERE id = lr.approved_by)
                       ELSE NULL
                   END as approved_by_name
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
                    # Create new balance
                    execute_query("""
                        INSERT INTO leave_balances (staff_id, leave_type_id, allocated_days, used_days, remaining_days)
                        VALUES (%s, %s, %s, 0, %s)
                    """, (staff_id, leave_type['id'], allocated_days, allocated_days))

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

                # Calculate used days from approved leave requests
                used_days = execute_query_one("""
                    SELECT COALESCE(SUM(total_days), 0) as used_days
                    FROM leave_requests
                    WHERE staff_id = %s AND leave_type_id = %s AND status = 'approved'
                """, (staff_id, leave_type_id))

                used_days = used_days['used_days'] if used_days else 0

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
                    # Only create balance if there are allocated days or used days
                    if allocated_days > 0 or used_days > 0:
                        execute_query("""
                            INSERT INTO leave_balances (staff_id, leave_type_id, allocated_days, used_days, remaining_days)
                            VALUES (%s, %s, %s, %s, %s)
                        """, (staff_id, leave_type_id, allocated_days, used_days, remaining_days))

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
            writer.writerow(['Total Days Taken', f"{total_days:.1f}"])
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
                        f"{days_taken:.1f}",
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
                        f"{days_taken:.1f}",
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
                        f"{(dept['total_days_taken'] or 0):.1f}"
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
               d.name AS department_name, pos.title AS position_title,
               l.name AS location_name,
               pe.id AS entry_id, pe.total_days, pe.leave_days, pe.payable_days,
               pe.per_day_rate, pe.gross_pay, pe.net_pay, pe.deductions, pe.status,
               pe.total_working_hours
        FROM staff s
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
    # to the staff table itself.
    staff = execute_query_one("""
        SELECT s.*,
               COALESCE(pov.salary, s.monthly_salary, s.salary) AS effective_salary,
               COALESCE(pov.phone, s.phone) AS phone,
               COALESCE(pov.email, s.email) AS email,
               COALESCE(pov.bank_account_number, s.bank_account_number) AS bank_account_number,
               COALESCE(pov.ifsc_code, s.ifsc_code) AS ifsc_code,
               COALESCE(pov.bank_name, s.bank_name) AS bank_name,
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
# Digits only — deliberately no length bound (account number length varies
# by bank), matching the client-side filter in employee_profile.html.
PROFILE_BANK_ACCOUNT_RE = re.compile(r'^[0-9]+$')
# Letters and spaces only (multi-word bank names like "State Bank of India").
PROFILE_BANK_NAME_RE = re.compile(r'^[A-Za-z ]+$')


@payroll_bp.route('/staff/<staff_id>/profile-override', methods=['POST'])
@login_required
def save_profile_override(staff_id):
    """Unified Edit/Save for the Employee Profile's Contact, Bank, and
    Salary fields — writes ONLY to payroll_profile_overrides, never to the
    staff table. This is a deliberate, confirmed design: Payroll keeps its
    own corrected view of these fields (used everywhere Payroll displays or
    calculates with them, via COALESCE(override, staff-value)) without ever
    touching Staff's own record. Every field is optional — leaving one
    blank clears that override, falling back to the live staff value."""
    staff = execute_query_one("SELECT id FROM staff WHERE id = %s", (staff_id,))
    if not staff:
        return jsonify({'success': False, 'message': 'Employee not found'}), 404

    phone = (request.form.get('phone') or '').strip()
    email = (request.form.get('email') or '').strip()
    bank_account_number = (request.form.get('bank_account_number') or '').strip()
    ifsc_code = (request.form.get('ifsc_code') or '').strip().upper()
    bank_name = (request.form.get('bank_name') or '').strip()
    salary_raw = (request.form.get('salary') or '').strip()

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
    if bank_account_number and not PROFILE_BANK_ACCOUNT_RE.match(bank_account_number):
        errors['bank_account_number'] = 'Bank account number can only contain numbers.'
    if ifsc_code and not PROFILE_IFSC_RE.match(ifsc_code):
        errors['ifsc_code'] = 'IFSC Code must be in a valid format (e.g. SBIN0005814).'
    if bank_name and not PROFILE_BANK_NAME_RE.match(bank_name):
        errors['bank_name'] = 'Bank name can only contain letters.'
    salary = None
    if salary_raw:
        try:
            salary = float(salary_raw)
            if salary <= 0:
                errors['salary'] = 'Salary must be a positive number.'
        except ValueError:
            errors['salary'] = 'Salary must be a valid number.'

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
                (staff_id, phone, email, bank_account_number, ifsc_code, bank_name, salary, updated_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s, CURRENT_TIMESTAMP)
            ON CONFLICT (staff_id) DO UPDATE SET
                phone = EXCLUDED.phone, email = EXCLUDED.email,
                bank_account_number = EXCLUDED.bank_account_number, ifsc_code = EXCLUDED.ifsc_code,
                bank_name = EXCLUDED.bank_name, salary = EXCLUDED.salary,
                updated_at = CURRENT_TIMESTAMP
        """, (staff_id, phone or None, email or None, bank_account_number or None,
              ifsc_code or None, bank_name or None, salary))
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
               COALESCE(pov.ifsc_code, s.ifsc_code) AS ifsc_code,
               COALESCE(pov.bank_name, s.bank_name) AS bank_name,
               COALESCE(pov.salary, s.monthly_salary, s.salary) AS effective_salary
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
        }
    })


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
    (From/To dates default to the cycle's own dates but are editable),
    and Payment History for one staff member within one payroll cycle."""
    try:
        cycle = execute_query_one("SELECT * FROM payroll_cycles WHERE id = %s", (cycle_id,))
        if not cycle:
            return '<div class="alert alert-danger">Payroll cycle not found</div>'

        staff = execute_query_one("""
            SELECT s.*, COALESCE(pov.salary, s.monthly_salary, s.salary) AS effective_salary,
                   COALESCE(pov.bank_account_number, s.bank_account_number) AS bank_account_number,
                   COALESCE(pov.ifsc_code, s.ifsc_code) AS ifsc_code,
                   COALESCE(pov.bank_name, s.bank_name) AS bank_name,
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

        # Pre-fills the leave-dates picker with any date covered by an
        # approved leave request OR marked On Leave via Attendance,
        # merged with (never overwriting) whatever was already explicitly
        # saved here — see _effective_leave_dates()'s docstring for the
        # de-duplication rule. auto_filled_count > 0 drives a transparency
        # note in the template so this is never a silent change.
        effective_leave_dates, auto_filled_count = _effective_leave_dates(
            staff_id, cycle['start_date'], cycle['end_date'],
            saved_leave_dates=(existing['leave_dates'] if existing else None))

        return render_template('payroll/payroll_cycles/calculate_modal.html',
                             cycle=cycle, staff=staff, existing=existing, history=history,
                             effective_leave_dates=effective_leave_dates,
                             auto_filled_count=auto_filled_count)
    except Exception as e:
        return f'<div class="alert alert-danger">Error loading calculator: {str(e)}</div>'


@payroll_bp.route('/payroll-cycles/<cycle_id>/staff/<staff_id>/calculate', methods=['POST'])
@login_required
def save_salary_calculation(cycle_id, staff_id):
    """Save (insert or update) the day-based salary calculation for one staff
    member in one cycle. Total Days now comes from the submitted From/To
    dates (editable in the Calculator, defaulting to the cycle's own dates),
    not fixed to the cycle's dates. Half-day leave values and a real
    deduction amount are both honoured in the math."""
    try:
        staff = execute_query_one("""
            SELECT COALESCE(pov.salary, s.monthly_salary, s.salary) AS effective_salary,
                   s.standard_hours_per_day,
                   s.work_start_time, s.work_end_time, s.work_break_minutes
            FROM staff s
            LEFT JOIN payroll_profile_overrides pov ON pov.staff_id = s.id
            WHERE s.id = %s
        """, (staff_id,))
        if not staff:
            return jsonify({'success': False, 'message': 'Employee not found'}), 404

        # No locking: a Saved entry remains editable indefinitely, no matter
        # how much time has passed or whether the cycle's period has ended.

        from_date_str = request.form.get('from_date')
        to_date_str = request.form.get('to_date')
        try:
            from_date = datetime.strptime(from_date_str, '%Y-%m-%d').date()
            to_date = datetime.strptime(to_date_str, '%Y-%m-%d').date()
        except (TypeError, ValueError):
            return jsonify({'success': False, 'message': 'Invalid From/To date'}), 400
        if to_date < from_date:
            return jsonify({'success': False, 'message': 'To date must be on or after From date'}), 400

        # Leave dates come from the Pay Calculator's multi-date calendar as a
        # JSON array of {date, half}. Leave Days Taken is derived from this
        # (1.0 per full day + 0.5 per half day) rather than typed directly.
        # Falls back to a plain leave_days number for any caller that doesn't
        # send leave_dates (defensive — the current UI always sends it).
        leave_dates_raw = request.form.get('leave_dates')
        leave_dates = []
        if leave_dates_raw:
            try:
                parsed = json.loads(leave_dates_raw)
                for item in parsed:
                    d = datetime.strptime(item['date'], '%Y-%m-%d').date()
                    if from_date <= d <= to_date:
                        leave_dates.append({'date': item['date'], 'half': bool(item.get('half'))})
            except (ValueError, TypeError, KeyError):
                return jsonify({'success': False, 'message': 'Invalid leave dates'}), 400
            leave_dates.sort(key=lambda x: x['date'])
            leave_days = sum(0.5 if d['half'] else 1.0 for d in leave_dates)
        else:
            try:
                leave_days = float(request.form.get('leave_days', 0) or 0)
            except ValueError:
                leave_days = 0
            if leave_days < 0:
                leave_days = 0

        try:
            deduction_amount = float(request.form.get('deduction_amount', 0) or 0)
        except ValueError:
            deduction_amount = 0
        if deduction_amount < 0:
            deduction_amount = 0

        total_days = (to_date - from_date).days + 1
        payable_days = max(0, total_days - leave_days)
        salary = float(staff['effective_salary']) if staff.get('effective_salary') else 0
        per_day_rate = (salary / total_days) if salary and total_days else 0
        gross_pay = round(payable_days * per_day_rate, 2)
        net_pay = round(gross_pay - deduction_amount, 2)
        # Reference-only figure — never enters the gross/net pay math above.
        standard_hours = compute_standard_hours_per_day(staff)
        total_working_hours = round(payable_days * standard_hours, 2)

        salaried_type = execute_query_one("SELECT id FROM employee_types WHERE code = 'FT_SALARIED'")
        if not salaried_type:
            return jsonify({'success': False, 'message': "Setup issue: 'Full-time Salaried' employee type not found."}), 500

        # Every Save sets status='calculated' ("Saved") — the only two
        # states are Pending (no row) and Saved (this row), always editable.
        execute_query("""
            INSERT INTO payroll_entries
                (staff_id, payroll_cycle_id, employee_type_id, total_days, leave_days,
                 payable_days, per_day_rate, gross_pay, deductions, net_pay,
                 total_working_hours, leave_dates, status, processed_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, 'calculated', CURRENT_TIMESTAMP)
            ON CONFLICT (staff_id, payroll_cycle_id) DO UPDATE SET
                total_days = EXCLUDED.total_days,
                leave_days = EXCLUDED.leave_days,
                payable_days = EXCLUDED.payable_days,
                per_day_rate = EXCLUDED.per_day_rate,
                gross_pay = EXCLUDED.gross_pay,
                deductions = EXCLUDED.deductions,
                net_pay = EXCLUDED.net_pay,
                total_working_hours = EXCLUDED.total_working_hours,
                leave_dates = EXCLUDED.leave_dates,
                status = 'calculated',
                processed_at = CURRENT_TIMESTAMP,
                updated_at = CURRENT_TIMESTAMP
        """, (staff_id, cycle_id, salaried_type['id'], total_days, leave_days,
              payable_days, per_day_rate, gross_pay, deduction_amount, net_pay, total_working_hours,
              json.dumps(leave_dates) if leave_dates else None))

        return jsonify({
            'success': True,
            'message': 'Salary calculation saved.',
            'total_days': total_days,
            'leave_days': leave_days,
            'leave_dates': leave_dates,
            'payable_days': payable_days,
            'per_day_rate': round(per_day_rate, 2),
            'gross_pay': gross_pay,
            'deduction_amount': deduction_amount,
            'net_pay': net_pay,
            'total_working_hours': total_working_hours,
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

# =============================================================================
# TEMPORARY DEV/TESTING TOOL — Date/Time Simulator
# =============================================================================
# Lets an admin fast-forward the Attendance subsystem's notion of "now" (date
# AND time) for their own session only, so end-of-day auto-logic (auto-logout
# at shift end, auto-mark On Leave — see attendance_jobs.py) can be exercised
# instantly instead of waiting for real time to pass. Replaces the earlier
# "Testing Mode" toggle, which only unlocked arbitrary-date editing and did
# nothing for the auto-logic itself.
#
# Deliberately self-contained so it's a clean, low-risk deletion before
# shipping to production — everything lives behind these two boundaries:
#   1. Backend: this route + _effective_now(), both in this file. Every other
#      attendance route calls _effective_now() instead of datetime.now()/
#      date.today() directly, specifically so removal is a mechanical
#      find-and-replace back to the real clock, then delete these two.
#   2. Frontend: the "Date/Time Simulator" card + its banner + its <script>
#      block in templates/payroll/attendance.html (search "DATETIME SIMULATOR").
# =============================================================================

def _effective_now():
    """Real datetime.now(), unless an admin has an active Date/Time Simulator
    override for this session (see attendance_datetime_simulator). Re-checks
    the admin role here (not just at set-time) so a role downgrade mid-session
    can't leave a stale non-admin session with the override still active."""
    raw = session.get('payroll_sim_datetime')
    if raw and current_user_role() == ROLE_ADMIN:
        try:
            return datetime.fromisoformat(raw)
        except ValueError:
            pass
    return datetime.now()


@payroll_bp.route('/attendance/datetime-simulator', methods=['POST'])
@login_required
def attendance_datetime_simulator():
    """Set (or clear, with clear=true) the simulated "now" for this admin's
    session. See the module note above for exactly what to remove when this
    tool is no longer needed."""
    if current_user_role() != ROLE_ADMIN:
        return jsonify({'success': False, 'message': 'Admin only.'}), 403

    if request.form.get('clear') == 'true':
        session.pop('payroll_sim_datetime', None)
        return jsonify({'success': True, 'active': False})

    try:
        simulated = datetime.strptime(request.form.get('datetime', ''), '%Y-%m-%dT%H:%M')
    except ValueError:
        return jsonify({'success': False, 'message': 'Invalid date/time.'}), 400

    session['payroll_sim_datetime'] = simulated.isoformat()
    return jsonify({'success': True, 'active': True,
                     'simulated_display': simulated.strftime('%b %d, %Y %I:%M %p').replace(' 0', ' ')})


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
        WHERE status = 'approved' AND start_date <= %s AND end_date >= %s
    """, (selected_date, selected_date), fetch=True) or [])}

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
        mark = marked_by_staff.get(sid)
        rows.append({
            **s,
            'log': log,
            'total_hours': total_hours,
            'on_leave_marked': mark is not None,
            'on_leave_auto': bool(mark and mark['is_auto']),
            'on_leave_approved': sid in approved_leave_staff_ids,
            'on_leave': mark is not None or sid in approved_leave_staff_ids,
        })

    locations = execute_query("SELECT id, name FROM locations ORDER BY name", fetch=True) or []

    is_admin = current_user_role() == ROLE_ADMIN
    sim_raw = session.get('payroll_sim_datetime') if is_admin else None

    # The breadcrumb's "Payroll" segment is a direct, unconditional link to
    # Payroll home — not browser-history navigation. `home_pay_calendar`/
    # `home_expense_period` are pass-through state only (the values Home
    # actually had selected when its "Log In/Out" card was clicked — see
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
                            is_admin=is_admin, back_url=back_url, breadcrumbs=breadcrumbs,
                            home_pay_calendar=home_pay_calendar, home_expense_period=home_expense_period,
                            sim_active=bool(sim_raw),
                            sim_datetime_value=(sim_raw[:16] if sim_raw else effective_now.strftime('%Y-%m-%dT%H:%M')),
                            sim_display=(effective_now.strftime('%b %d, %Y %I:%M %p').replace(' 0', ' ') if sim_raw else None))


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
          AND start_date <= %s AND end_date >= %s
    """, (staff_id, on_date, on_date)):
        return True
    return False


@payroll_bp.route('/attendance/<staff_id>/clock', methods=['POST'])
@login_required
def attendance_clock(staff_id):
    """Toggle Log In / Log Out for one employee — ONE pair per day, not
    multiple cycles (the earlier break-supporting multi-cycle design has
    been reversed; see init_attendance_schema's consolidation step). Always
    targets _effective_now() — the real current moment, unless an admin has
    the Date/Time Simulator active for their session, in which case it's
    exactly as if that simulated moment were real (both the date AND the
    timestamp recorded).

    Once a day has both a Log In and a Log Out, this route has nothing left
    to do for that day — attendance_clear_log is the admin's "undo" if a
    correction is needed (e.g. before switching that day to On Leave).

    Mutually exclusive with On Leave (see _is_on_leave): starting a NEW Log
    In is blocked while the employee is marked On Leave for the target date
    — Logging Out of an already-open day is never blocked (lets an admin
    close out a day even if a leave mark was somehow added afterward)."""
    staff = execute_query_one("SELECT id FROM staff WHERE id = %s", (staff_id,))
    if not staff:
        return jsonify({'success': False, 'message': 'Employee not found'}), 404

    now = _effective_now()
    target_date = now.date()
    existing = execute_query_one(
        "SELECT id, clock_out_time FROM attendance_records WHERE staff_id = %s AND record_date = %s",
        (staff_id, target_date))

    if existing and existing['clock_out_time']:
        return jsonify({'success': False, 'message': 'Already logged out for this day.'}), 400

    if not existing and _is_on_leave(staff_id, target_date):
        return jsonify({'success': False,
                         'message': 'This employee is marked On Leave that day — Log In is disabled. Remove the On Leave mark first if this is a mistake.'}), 400

    if existing:
        execute_query(
            "UPDATE attendance_records SET clock_out_time = %s, updated_at = CURRENT_TIMESTAMP WHERE id = %s",
            (now, existing['id']))
        status = 'out'
    else:
        execute_query(
            "INSERT INTO attendance_records (staff_id, record_date, clock_in_time) VALUES (%s, %s, %s)",
            (staff_id, target_date, now))
        status = 'in'

    total_hours = 0
    if status == 'out':
        row = execute_query_one(
            "SELECT clock_in_time, clock_out_time FROM attendance_records WHERE staff_id = %s AND record_date = %s",
            (staff_id, target_date))
        total_hours = round((row['clock_out_time'] - row['clock_in_time']).total_seconds() / 3600, 2)

    return jsonify({'success': True, 'status': status, 'time': now.strftime('%I:%M %p').lstrip('0'),
                     'total_hours': total_hours})


@payroll_bp.route('/attendance/<staff_id>/leave-mark', methods=['POST'])
@login_required
def attendance_leave_mark(staff_id):
    """Toggle On Leave for one employee on a specific date.

    CREATING a new mark is restricted to today only (per _effective_now() —
    the real today, unless an admin has the Date/Time Simulator active) —
    same rule as Clock In/Out (see attendance_clock); this prevents casual
    backdating from the UI, which was a real bug in an earlier version.

    REMOVING an existing mark is NEVER date-restricted — this is the
    required override path for a wrongly auto-marked day (see
    attendance_jobs.run_daily_attendance_checks): an admin must always be
    able to look back at a past day's auto-generated On Leave mark and
    correct it, exactly as much after the fact as needed, not just on the
    day it happened. Whether the mark being removed was manual or
    auto-generated (is_auto) makes no difference to this — both are
    corrected the same way.

    This DOES feed the Pay Calculator's Leave Days for the relevant Pay
    Calendar period the next time it's opened — see _effective_leave_dates().

    Mutually exclusive with Log In/Out: marking On Leave is blocked while a
    Log In/Out record exists for that staff+date — an admin must clear it
    first (attendance_clear_log) before marking the day On Leave."""
    staff = execute_query_one("SELECT id FROM staff WHERE id = %s", (staff_id,))
    if not staff:
        return jsonify({'success': False, 'message': 'Employee not found'}), 404

    try:
        mark_date = datetime.strptime(request.form.get('date', ''), '%Y-%m-%d').date()
    except ValueError:
        return jsonify({'success': False, 'message': 'Invalid date.'}), 400

    existing = execute_query_one(
        "SELECT id FROM attendance_leave_marks WHERE staff_id = %s AND mark_date = %s",
        (staff_id, mark_date))
    if existing:
        # Override path — always allowed, regardless of date.
        execute_query("DELETE FROM attendance_leave_marks WHERE id = %s", (existing['id'],))
        marked = False
    else:
        if mark_date != _effective_now().date():
            return jsonify({'success': False,
                             'message': 'On Leave is only editable for today.'}), 400
        has_log = execute_query_one(
            "SELECT id FROM attendance_records WHERE staff_id = %s AND record_date = %s LIMIT 1",
            (staff_id, mark_date))
        if has_log:
            return jsonify({'success': False,
                             'message': 'This employee has a Log In/Out record for this day — clear it first before marking On Leave.'}), 400
        execute_query(
            "INSERT INTO attendance_leave_marks (staff_id, mark_date, marked_by, is_auto) VALUES (%s, %s, %s, FALSE)",
            (staff_id, mark_date, session.get('user_id')))
        marked = True

    return jsonify({'success': True, 'marked': marked})


@payroll_bp.route('/attendance/<staff_id>/clear-log', methods=['POST'])
@login_required
def attendance_clear_log(staff_id):
    """Delete the Log In/Out record for one employee on a specific date —
    the admin-facing "undo" for a wrongly-logged day, which is what
    re-enables marking that day On Leave (mutual exclusivity is enforced at
    write-time in attendance_leave_mark, not just hidden in the UI)."""
    staff = execute_query_one("SELECT id FROM staff WHERE id = %s", (staff_id,))
    if not staff:
        return jsonify({'success': False, 'message': 'Employee not found'}), 404

    try:
        clear_date = datetime.strptime(request.form.get('date', ''), '%Y-%m-%d').date()
    except ValueError:
        return jsonify({'success': False, 'message': 'Invalid date.'}), 400

    execute_query("DELETE FROM attendance_records WHERE staff_id = %s AND record_date = %s",
                  (staff_id, clear_date))
    return jsonify({'success': True})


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
