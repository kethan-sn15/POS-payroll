from datetime import date, datetime, timedelta

from flask import session, flash

from database import execute_query_one, execute_query


def compute_standard_hours_per_day(staff):
    """Standard Hours/Day, derived from an employee's configured
    work_start_time/work_end_time/work_break_minutes when set: (end - start)
    - break. Falls back to the flat standard_hours_per_day column (default
    10) when the timings haven't been configured for that employee. Handles
    an overnight shift (end time earlier than start time) by treating it as
    crossing midnight rather than producing a negative duration."""
    start = staff.get('work_start_time')
    end = staff.get('work_end_time')
    if not start or not end:
        return float(staff.get('standard_hours_per_day') or 10)

    anchor = date.today()
    start_dt = datetime.combine(anchor, start)
    end_dt = datetime.combine(anchor, end)
    if end_dt <= start_dt:
        end_dt += timedelta(days=1)

    break_minutes = float(staff.get('work_break_minutes') or 0)
    total_minutes = (end_dt - start_dt).total_seconds() / 60
    net_minutes = max(0, total_minutes - break_minutes)
    return round(net_minutes / 60, 2)


def format_time12(value):
    """A datetime.time as '9:00 AM' — shared by the `time12` Jinja filter
    (app.py) and any JSON endpoint that needs the same formatting."""
    if not value:
        return '—'
    try:
        return value.strftime('%I:%M %p').lstrip('0')
    except Exception:
        return str(value)


def format_hrs_min(value):
    """A decimal-hours float as 'X hr Y min' — shared by the `hrs_min` Jinja
    filter (app.py) and any JSON endpoint that needs the same formatting."""
    if value is None:
        return '—'
    try:
        total_minutes = round(float(value) * 60)
    except (TypeError, ValueError):
        return str(value)
    hours, minutes = divmod(total_minutes, 60)
    if hours and minutes:
        return f'{hours} hr {minutes} min'
    if hours:
        return f'{hours} hr'
    return f'{minutes} min'


def format_date_short(iso_date):
    """A single 'YYYY-MM-DD' string as 'Aug 5' — used for the Employee
    Profile's per-date leave chips (format_leave_dates above handles the
    joined one-line version used elsewhere)."""
    try:
        dt = datetime.strptime(iso_date, '%Y-%m-%d')
        return f"{dt.strftime('%b')} {dt.day}"
    except (ValueError, TypeError):
        return iso_date or ''


def format_leave_dates(leave_dates):
    """The specific dates counted as leave for a payroll entry, formatted for
    Payment History (e.g. 'Aug 5, Aug 12, Aug 13'). Shared by the
    `leave_dates_display` Jinja filter (app.py). Half-day leave has been
    removed (whole days only) — a stored `half` flag (legacy data only, may
    still ride along in the dict shape) is never shown here."""
    if not leave_dates:
        return ''
    parts = []
    for d in sorted(leave_dates, key=lambda x: x['date']):
        try:
            dt = datetime.strptime(d['date'], '%Y-%m-%d')
            label = f"{dt.strftime('%b')} {dt.day}"  # portable day-without-leading-zero (avoids %-d/%#d platform differences)
        except (ValueError, KeyError):
            label = d.get('date', '?')
        parts.append(label)
    return ', '.join(parts)


def time_to_12h_parts(value):
    """Split a datetime.time into (hour12, minute, ampm) for the Working
    Timings form's Hour/Minute/AM-PM selects — native <input type="time">
    can't be forced to render 12-hour across browsers, so the form uses
    plain selects instead and needs these parts to pre-select the saved
    value. Returns None for each part when there's no saved time."""
    if not value:
        return None, None, None
    hour12 = value.hour % 12 or 12
    ampm = 'PM' if value.hour >= 12 else 'AM'
    return hour12, value.minute, ampm


def generate_employee_id():
    """Assign the next sequential Employee ID (EMP001, EMP002, ...), based on
    the highest EMP-numbered ID currently in the table. Computed fresh on
    every call (not a DB sequence) so a gap left by a deleted staff member -
    e.g. the highest employee_id being removed - is reclaimed immediately on
    the very next add, instead of only at the next app restart. Shared by the
    manual "Add Staff" flow (routes/staff.py) and the auto-provision fallback
    below, so every staff-creation path in the app produces the same format
    (previously the fallback used a random 'AUTO-xxxxxxxx' ID instead)."""
    row = execute_query_one("""
        SELECT COALESCE(MAX(CAST(SUBSTRING(employee_id FROM '^EMP([0-9]+)$') AS INTEGER)), 0) AS max_n
        FROM staff WHERE employee_id ~ '^EMP[0-9]+$'
    """)
    return f"EMP{(row['max_n'] + 1):03d}"


def _split_name_defaults(full_name: str, email: str):
    """Split a user's name into first/last parts with sensible fallbacks."""
    fallback = (full_name or '').strip()
    if not fallback:
        fallback = (email or 'User Account').split('@')[0]

    parts = fallback.split(None, 1)
    first = parts[0] if parts else 'User'
    last = parts[1] if len(parts) > 1 else 'Account'
    return first, last


def _auto_create_staff_for_user(email: str):
    """Create a minimal staff record for a logged-in user when none exists."""
    if not email:
        return None

    first_name, last_name = _split_name_defaults(session.get('user_name', ''), email)
    employee_id = generate_employee_id()
    today = date.today()

    location_row = execute_query_one("SELECT id FROM locations ORDER BY name LIMIT 1")
    department_row = execute_query_one("SELECT id FROM departments ORDER BY name LIMIT 1")
    position_row = execute_query_one("SELECT id FROM positions ORDER BY title LIMIT 1")

    try:
        staff = execute_query_one("""
            INSERT INTO staff (
                employee_id, first_name, last_name, email, hire_date,
                location_id, department_id, position_id, is_active
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, TRUE)
            RETURNING id
        """, (
            employee_id, first_name, last_name, email, today,
            location_row['id'] if location_row else None,
            department_row['id'] if department_row else None,
            position_row['id'] if position_row else None
        ))
    except Exception as e:
        print(f"Failed to auto-create staff record for {email}: {e}")
        return None

    if not staff or not staff.get('id'):
        return None

    staff_id = str(staff['id'])
    session['staff_id'] = staff_id

    try:
        execute_query("""
            UPDATE users
            SET staff_id = %s,
                department_id = COALESCE(department_id, %s),
                position_id = COALESCE(position_id, %s)
            WHERE email = %s
        """, (
            staff_id,
            department_row['id'] if department_row else None,
            position_row['id'] if position_row else None,
            email
        ))
    except Exception as e:
        print(f"Failed to link user to staff record for {email}: {e}")

    flash('A staff profile was automatically created for your account to complete this action.', 'info')
    return staff_id


def get_current_staff_id():
    """Return the logged-in user's staff ID (string), auto-creating one if needed."""
    staff_id = session.get('staff_id')
    if staff_id:
        return staff_id

    user_email = session.get('user_id')
    if not user_email:
        return None

    staff = execute_query_one("SELECT id FROM staff WHERE email = %s", (user_email,))
    if staff and staff.get('id'):
        staff_id = str(staff['id'])
        session['staff_id'] = staff_id
        return staff_id

    return _auto_create_staff_for_user(user_email)


