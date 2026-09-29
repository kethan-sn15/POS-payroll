"""Attendance auto-close / auto-On-Leave checks.

Two things need to happen once an employee's shift is over for a given day:
  1. If they Clocked In but never Clocked Out, auto-close their day at shift
     end (attendance_records.clock_out_time, auto_closed=TRUE) instead of
     leaving them "still clocked in" forever.
  2. If they never Clocked In at all, auto-mark that day On Leave
     (attendance_leave_marks, is_auto=TRUE) so it's visible and — per the
     confirmed policy change — feeds the Pay Calculator's Leave Days like
     any other On Leave mark. This is reviewable: an admin can always
     remove an auto mark (see attendance_leave_mark in routes/payroll.py),
     at any time, regardless of date — that's the safeguard that makes
     auto-marking safe to rely on.

Cutoff: an employee's own configured shift end time (staff.work_end_time)
if they have one, else end of day (23:59:59) as a sensible fallback for
staff with no shift configured — chosen over a single fixed cutoff (e.g.
midnight for everyone) because different employees can have different
shifts, and this reuses the same per-employee shift data the Attendance
page already displays.

Run twice, for two different reasons (neither alone is reliable on this
stack — see app.py for why):
  - A daemon background thread (start_attendance_background_job), ticking
    periodically, mirroring the one existing precedent for a recurring job
    in this codebase (eidli_client.start_status_poller) — but that poller
    never touches the database, so it never needed the app-context handling
    this one does.
  - A synchronous check-on-page-load call from routes/payroll.py's
    attendance() route, for whichever date is currently being viewed — a
    fallback for whenever the background thread hasn't ticked yet (e.g. an
    admin opens Attendance moments after someone's shift just ended), or in
    a dev/CLI context where the background thread was never started at all.

Both call the exact same idempotent function, so running it twice (or
running it concurrently across multiple gunicorn worker processes, which
happens with this thread-based approach — see app.py) is always safe:
INSERT ... ON CONFLICT DO NOTHING for the leave mark, and the auto-close
UPDATE only ever matches rows still open, so a second call has nothing
left to do.

The `now` parameter (TEMPORARY, dev/testing only): the page-load call from
attendance() passes routes/payroll.py's _effective_now(), which is real
time UNLESS an admin has the Date/Time Simulator active for their session —
in that case this function evaluates shift-end cutoffs against the
simulated moment instead, so auto-logout/auto-On-Leave can be exercised
instantly. The background thread never does this — it always omits `now`
(defaulting to the real clock), since a background job silently using one
admin's simulated time would incorrectly affect every other user's real
data. See routes/payroll.py's Date/Time Simulator section for removal
instructions; this parameter can simply go back to always being
datetime.now() internally when that's deleted.
"""
import threading
import time
from datetime import date, datetime, time as dtime, timedelta

from database import execute_query, execute_query_one

_job_started = False


def _shift_end_datetime(check_date, work_end_time):
    """The datetime this employee's shift ends on check_date — their own
    configured work_end_time if set, else end of day."""
    return datetime.combine(check_date, work_end_time or dtime(23, 59, 59))


def run_daily_attendance_checks(check_date, now=None):
    """Auto-close open Log Ins and auto-mark missing Log Ins as On Leave for
    every active, already-hired employee whose shift end time (or end of
    day, if no shift is configured) has passed for check_date, as of `now`
    (defaults to the real datetime.now() — see the `now` param note in the
    module docstring for the Date/Time Simulator's use of this). Never looks
    at future dates relative to `now` — a day that hasn't happened yet
    obviously can't be auto-marked. Safe to call repeatedly for the same
    date (see module docstring)."""
    if now is None:
        now = datetime.now()
    if check_date > now.date():
        return

    staff_rows = execute_query("""
        SELECT id, work_end_time FROM staff
        WHERE is_active = TRUE AND (hire_date IS NULL OR hire_date <= %s)
    """, (check_date,), fetch=True) or []

    for s in staff_rows:
        shift_end = _shift_end_datetime(check_date, s['work_end_time'])
        if check_date == now.date() and now < shift_end:
            # Still mid-shift — nothing to auto-decide yet. Retract any
            # auto mark a PRIOR run already created for this day (e.g. the
            # Date/Time Simulator was moved forward past shift end, which
            # correctly auto-marked On Leave, then moved back to before
            # shift end): an auto mark means "shift end passed with no Log
            # In," which is no longer true as of the current `now`. Only
            # ever touches the system's own auto-generated mark
            # (is_auto=TRUE) — a manually-created mark is never removed by
            # this job, matching the existing override rule.
            execute_query("""
                DELETE FROM attendance_leave_marks
                WHERE staff_id = %s AND mark_date = %s AND is_auto = TRUE
            """, (s['id'], check_date))
            continue

        log = execute_query_one(
            "SELECT id, clock_out_time FROM attendance_records WHERE staff_id = %s AND record_date = %s",
            (s['id'], check_date))

        if log:
            if not log['clock_out_time']:
                execute_query("""
                    UPDATE attendance_records
                    SET clock_out_time = %s, auto_closed = TRUE, updated_at = CURRENT_TIMESTAMP
                    WHERE id = %s AND clock_out_time IS NULL
                """, (shift_end, log['id']))
            continue

        # No Log In at all — auto-mark On Leave, unless already covered by
        # an approved leave_request or an existing mark (manual or auto).
        already_leave = execute_query_one(
            "SELECT id FROM attendance_leave_marks WHERE staff_id = %s AND mark_date = %s",
            (s['id'], check_date))
        if already_leave:
            continue
        approved = execute_query_one("""
            SELECT id FROM leave_requests WHERE staff_id = %s AND status = 'approved'
              AND start_date <= %s AND end_date >= %s
        """, (s['id'], check_date, check_date))
        if approved:
            continue

        execute_query("""
            INSERT INTO attendance_leave_marks (staff_id, mark_date, marked_by, is_auto)
            VALUES (%s, %s, 'system:auto', TRUE)
            ON CONFLICT (staff_id, mark_date) DO NOTHING
        """, (s['id'], check_date))


def _job_loop(app, interval_seconds):
    while True:
        try:
            with app.app_context():
                today = date.today()
                run_daily_attendance_checks(today)
                run_daily_attendance_checks(today - timedelta(days=1))
        except Exception:
            pass  # never let a transient failure kill the loop
        time.sleep(interval_seconds)


def start_attendance_background_job(app, interval_seconds=300):
    """Idempotent — safe to call more than once (only the first call
    actually starts the thread), same guard style as
    eidli_client.start_status_poller."""
    global _job_started
    if _job_started:
        return
    _job_started = True
    t = threading.Thread(target=_job_loop, args=(app, interval_seconds), daemon=True)
    t.start()

