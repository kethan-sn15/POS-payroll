import psycopg2
import psycopg2.extras
import psycopg2.pool
import os
import threading
from flask import current_app
from typing import Optional, List, Dict, Any, Tuple
import hashlib
import secrets
import json

# ---------------------------------------------------------------------------
# Connection pool — reuse connections instead of opening a new one per query.
# This is a large speed-up: each request previously paid a full TCP + auth
# handshake for every single query.
# ---------------------------------------------------------------------------
_pool = None
_pool_lock = threading.Lock()


def _get_pool():
    global _pool
    if _pool is None:
        with _pool_lock:
            if _pool is None:
                _pool = psycopg2.pool.ThreadedConnectionPool(
                    1, 10, dsn=current_app.config['DATABASE_URL']
                )
    return _pool


def get_db_connection():
    """Borrow a pooled DB connection (falls back to a direct connect if pooling
    is somehow unavailable)."""
    try:
        return _get_pool().getconn()
    except Exception as e:
        print(f"Database connection error: {e}")
        # Last-resort fallback so the app keeps working even if the pool breaks.
        return psycopg2.connect(current_app.config['DATABASE_URL'])


def _put(conn, broken=False):
    """Return a connection to the pool (or close it if it's broken)."""
    try:
        _get_pool().putconn(conn, close=broken)
    except Exception:
        try:
            conn.close()
        except Exception:
            pass


def _execute(query, params, fetch):
    """fetch: 'all' | 'one' | None. Retries idempotent reads once if a pooled
    connection turns out to be stale."""
    for attempt in (1, 2):
        conn = get_db_connection()
        cursor = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) if fetch else conn.cursor()
        try:
            cursor.execute(query, params or ())
            result = cursor.fetchall() if fetch == 'all' else (cursor.fetchone() if fetch == 'one' else None)
            conn.commit()
            cursor.close()
            _put(conn)
            return result
        except (psycopg2.OperationalError, psycopg2.InterfaceError):
            try:
                cursor.close()
            except Exception:
                pass
            _put(conn, broken=True)            # drop the stale/broken connection
            if fetch and attempt == 1:
                continue                        # safe to retry a read once
            raise
        except Exception:
            try:
                cursor.close()
            except Exception:
                pass
            try:
                conn.rollback()
                _put(conn)                      # query error; connection still healthy
            except Exception:
                _put(conn, broken=True)
            raise


# Utility functions for database operations
def execute_query(query, params=None, fetch=False):
    """Execute a database query."""
    return _execute(query, params, 'all' if fetch else None)


def execute_query_one(query, params=None):
    """Execute a query and fetch one result."""
    return _execute(query, params, 'one')


def execute_transaction(operations):
    """Run several (query, params) statements in ONE transaction — all commit
    together or none do. Use for multi-row writes that must stay consistent
    (e.g. an order + its items), so a failure can never leave a half-saved row."""
    conn = get_db_connection()
    cursor = conn.cursor()
    try:
        for query, params in operations:
            cursor.execute(query, params or ())
        conn.commit()
        cursor.close()
        _put(conn)
    except Exception:
        try:
            cursor.close()
        except Exception:
            pass
        try:
            conn.rollback()
            _put(conn)
        except Exception:
            _put(conn, broken=True)
        raise


def init_user_admin_schema():
    """Create tables for user administration, permissions, API keys, and audit logs if they don't exist."""
    # Core users table
    execute_query(
        """
        CREATE TABLE IF NOT EXISTS users (
            id UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
            email VARCHAR(255) UNIQUE NOT NULL,
            full_name VARCHAR(255),
            picture_url TEXT,
            is_active BOOLEAN DEFAULT TRUE,
            staff_id UUID REFERENCES staff(id),
            position_id UUID REFERENCES positions(id),
            department_id UUID REFERENCES departments(id),
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        """
    )

    # Access role for each user: 'worker' (default), 'manager', or 'admin'.
    # Added via ALTER so existing databases pick it up too.
    execute_query(
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS role VARCHAR(20) NOT NULL DEFAULT 'worker'"
    )

    # The store a worker is tied to. When set (and role='worker') the user only
    # sees that location's data. NULL = not scoped (owner/manager, or unassigned).
    execute_query(
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS location_id UUID REFERENCES locations(id)"
    )

    # Track when/by whom an order was edited after being placed, so the admin
    # can see an "Edited" marker on the order.
    execute_query("ALTER TABLE orders ADD COLUMN IF NOT EXISTS edited_at TIMESTAMP")
    execute_query("ALTER TABLE orders ADD COLUMN IF NOT EXISTS edited_by UUID")

    # Self-healing migrations for features added over time. Every column uses
    # "IF NOT EXISTS" so a deploy (fresh DB or existing) always converges to the
    # right schema with no manual SQL — the safe pattern to follow when payroll
    # and other modules are switched on later.
    execute_query("ALTER TABLE orders ADD COLUMN IF NOT EXISTS payment_method VARCHAR(20) DEFAULT 'cash'")
    execute_query("ALTER TABLE location_menu ADD COLUMN IF NOT EXISTS section VARCHAR(20) DEFAULT 'all'")
    # Idempotency key for offline order queue: a unique client id makes a
    # re-sent / queued order return the same order instead of duplicating it.
    execute_query("ALTER TABLE orders ADD COLUMN IF NOT EXISTS client_order_id VARCHAR(64)")
    execute_query("CREATE UNIQUE INDEX IF NOT EXISTS orders_client_order_id_uniq "
                  "ON orders (client_order_id) WHERE client_order_id IS NOT NULL")

    # Staff module: bank details + monthly salary. Auto-generated Employee
    # IDs (EMP01, EMP02, ...) are computed fresh from MAX(employee_id) on
    # each add (see routes/staff.py _generate_employee_id) rather than via a
    # DB sequence, so a gap left by deleting the highest-numbered staff
    # member is reclaimed immediately instead of only at the next restart.
    execute_query("ALTER TABLE staff ADD COLUMN IF NOT EXISTS bank_account_number VARCHAR(50)")
    execute_query("ALTER TABLE staff ADD COLUMN IF NOT EXISTS ifsc_code VARCHAR(20)")
    execute_query("ALTER TABLE staff ADD COLUMN IF NOT EXISTS monthly_salary DECIMAL(10,2)")
    # Per-employee Hourly vs Monthly pay mode. Default 'monthly' for every
    # existing employee, so the existing Payable Days x Per Day Pay formula
    # (routes/payroll.py save_salary_calculation) stays unchanged unless an
    # admin explicitly switches someone to Hourly. hourly_paid_leave defaults
    # to FALSE (unpaid leave for Hourly staff) — per-employee, admin-editable.
    execute_query("ALTER TABLE staff ADD COLUMN IF NOT EXISTS pay_mode VARCHAR(10) DEFAULT 'monthly'")
    execute_query("ALTER TABLE staff ADD COLUMN IF NOT EXISTS hourly_rate DECIMAL(10,2)")
    execute_query("ALTER TABLE staff ADD COLUMN IF NOT EXISTS hourly_paid_leave BOOLEAN DEFAULT FALSE")
    # payroll_entries itself is only created by the one-time database_setup.sql
    # (not by any block in this file), so its own column additions normally
    # live there too — but that script isn't re-run automatically against an
    # already-provisioned database, so this one column needs the same
    # self-healing treatment as everything else in this function to actually
    # reach an existing deployment. Snapshots which formula (Monthly/Hourly)
    # produced a given saved row — see routes/payroll.py save_salary_calculation.
    execute_query("ALTER TABLE payroll_entries ADD COLUMN IF NOT EXISTS pay_mode VARCHAR(10) DEFAULT 'monthly'")
    # Optional demographic field used by the Staff and Payroll employee profiles.
    # This is additive so existing databases update automatically on startup.
    execute_query("ALTER TABLE staff ADD COLUMN IF NOT EXISTS gender VARCHAR(30)")
    # Some environments have an older, differently-named `bank_ifsc_code`
    # column already holding real data. Backfill it into `ifsc_code` (without
    # ever overwriting an ifsc_code that's already set) so that data isn't
    # orphaned; the legacy column itself is left untouched.
    execute_query("""
        DO $$
        BEGIN
            IF EXISTS (
                SELECT 1 FROM information_schema.columns
                WHERE table_name = 'staff' AND column_name = 'bank_ifsc_code'
            ) THEN
                UPDATE staff SET ifsc_code = bank_ifsc_code
                WHERE ifsc_code IS NULL AND bank_ifsc_code IS NOT NULL;
            END IF;
        END $$;
    """)
    # Drop the old sequence-based approach's leftover object, if present -
    # it's no longer used and its drift is exactly what caused ID gaps.
    execute_query("DROP SEQUENCE IF EXISTS staff_employee_id_seq")

    # Permissions catalog
    execute_query(
        """
        CREATE TABLE IF NOT EXISTS permissions (
            id UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
            code VARCHAR(100) UNIQUE NOT NULL, -- e.g., 'inventory.view'
            module VARCHAR(100) NOT NULL,
            action VARCHAR(100) NOT NULL,
            description TEXT
        );
        """
    )

    # Grants/denies at different levels
    execute_query(
        """
        CREATE TABLE IF NOT EXISTS user_permissions (
            id UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
            user_id UUID REFERENCES users(id) ON DELETE CASCADE NOT NULL,
            permission_id UUID REFERENCES permissions(id) ON DELETE CASCADE NOT NULL,
            effect VARCHAR(10) NOT NULL CHECK (effect IN ('allow','deny')),
            UNIQUE(user_id, permission_id)
        );
        """
    )

    execute_query(
        """
        CREATE TABLE IF NOT EXISTS position_permissions (
            id UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
            position_id UUID REFERENCES positions(id) ON DELETE CASCADE NOT NULL,
            permission_id UUID REFERENCES permissions(id) ON DELETE CASCADE NOT NULL,
            effect VARCHAR(10) NOT NULL CHECK (effect IN ('allow','deny')),
            UNIQUE(position_id, permission_id)
        );
        """
    )

    execute_query(
        """
        CREATE TABLE IF NOT EXISTS department_permissions (
            id UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
            department_id UUID REFERENCES departments(id) ON DELETE CASCADE NOT NULL,
            permission_id UUID REFERENCES permissions(id) ON DELETE CASCADE NOT NULL,
            effect VARCHAR(10) NOT NULL CHECK (effect IN ('allow','deny')),
            UNIQUE(department_id, permission_id)
        );
        """
    )

    # API keys
    execute_query(
        """
        CREATE TABLE IF NOT EXISTS api_keys (
            id UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
            user_id UUID REFERENCES users(id) ON DELETE CASCADE NOT NULL,
            name VARCHAR(255) NOT NULL,
            token_prefix VARCHAR(12) NOT NULL,
            token_hash VARCHAR(128) NOT NULL,
            scopes JSONB NOT NULL DEFAULT '[]'::jsonb, -- array of permission codes
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            last_used_at TIMESTAMP,
            revoked_at TIMESTAMP,
            UNIQUE(token_prefix)
        );
        """
    )

    # Audit logs
    execute_query(
        """
        CREATE TABLE IF NOT EXISTS audit_logs (
            id UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
            actor_user_id UUID REFERENCES users(id),
            actor_api_key_id UUID REFERENCES api_keys(id),
            action VARCHAR(100) NOT NULL, -- e.g., 'user.create', 'orders.update_status'
            target_type VARCHAR(100), -- e.g., 'user','order','position'
            target_id UUID,
            route TEXT,
            method VARCHAR(10),
            status_code INTEGER,
            ip_address INET,
            user_agent TEXT,
            success BOOLEAN,
            metadata JSONB,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        """
    )

    # Helpful indexes
    execute_query("CREATE INDEX IF NOT EXISTS idx_users_email ON users(email);")
    execute_query("CREATE INDEX IF NOT EXISTS idx_audit_logs_actor ON audit_logs(actor_user_id);")
    execute_query("CREATE INDEX IF NOT EXISTS idx_audit_logs_route ON audit_logs(route);")
    execute_query("CREATE INDEX IF NOT EXISTS idx_api_keys_user ON api_keys(user_id);")


def init_store_purchases_schema():
    """Create the store_purchases table if it doesn't exist. Workers log what
    they bought (item, quantity, price); this is a spend log only and does not
    touch location_inventory stock."""
    execute_query(
        """
        CREATE TABLE IF NOT EXISTS store_purchases (
            id UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
            location_id UUID REFERENCES locations(id) NOT NULL,
            item_name VARCHAR(255) NOT NULL,
            quantity DECIMAL(10,3) NOT NULL,
            unit VARCHAR(20) NOT NULL DEFAULT 'pieces',
            price DECIMAL(10,2) NOT NULL,
            purchased_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
            recorded_by UUID REFERENCES staff(id) NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        """
    )
    execute_query("CREATE INDEX IF NOT EXISTS idx_store_purchases_location "
                  "ON store_purchases(location_id, purchased_at DESC);")
    # Edit tracking: when/by whom a purchase was corrected, so the admin sees an
    # "Edited" marker (workers may correct their own store's same-day entries).
    execute_query("ALTER TABLE store_purchases ADD COLUMN IF NOT EXISTS edited_at TIMESTAMP")
    execute_query("ALTER TABLE store_purchases ADD COLUMN IF NOT EXISTS edited_by UUID")
    # Optional link to the inventory catalog (set only when a scanned/reviewed
    # purchase row is confirmed with a chosen catalog item — see
    # inventory.confirm_scanned_purchases). NULL for every plain manual entry.
    execute_query("ALTER TABLE store_purchases ADD COLUMN IF NOT EXISTS master_inventory_id UUID REFERENCES master_inventory(id)")
    # Same edit-tracking on daily usage records.
    execute_query("ALTER TABLE daily_inventory_usage ADD COLUMN IF NOT EXISTS edited_at TIMESTAMP")
    execute_query("ALTER TABLE daily_inventory_usage ADD COLUMN IF NOT EXISTS edited_by UUID")


def init_attendance_schema():
    """Create the attendance tracking tables if they don't exist.

    attendance_records: ONE row per staff_id+record_date — a single daily
    Log In / Log Out (the earlier multi-cycle/break-supporting design has
    been reversed; see the consolidation step below for DBs that still have
    leftover multi-row days from that period). Working hours for the day =
    clock_out_time - clock_in_time, a single duration. This is TRACKING
    ONLY: no FK/join to payroll_entries or payroll_cycles, and no
    pay-calculation code reads from it — hours never affect the day-based
    salary formula.

    attendance_leave_marks: one row per staff_id+mark_date the employee was
    marked On Leave, either manually (via the Attendance page) or
    automatically (is_auto=TRUE — no Log In recorded by shift end/end of
    day; see attendance_jobs.py). Per the confirmed policy change, THIS
    table (unlike attendance_records) DOES feed into the Pay Calculator's
    Leave Days — see _effective_leave_dates() in routes/payroll.py, which
    merges these marks with approved leave_requests (deduplicated by date)
    when pre-filling the calculator's leave-dates picker. is_auto is purely
    a display/review flag — an auto mark is stored and can be removed
    exactly like a manual one (see attendance_leave_mark route), there is
    no separate "locked" auto state."""
    execute_query(
        """
        CREATE TABLE IF NOT EXISTS attendance_records (
            id UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
            staff_id UUID REFERENCES staff(id) NOT NULL,
            record_date DATE NOT NULL,
            clock_in_time TIMESTAMP,
            clock_out_time TIMESTAMP,
            auto_closed BOOLEAN DEFAULT FALSE,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        """
    )
    execute_query("ALTER TABLE attendance_records ADD COLUMN IF NOT EXISTS auto_closed BOOLEAN DEFAULT FALSE")

    # Idempotent upgrade path for DBs left with leftover multi-row days from
    # the earlier (now-reversed) multi-cycle design: merge every such day
    # into one row (earliest clock-in, latest clock-out) before the UNIQUE
    # constraint below is (re-)added, so that ADD CONSTRAINT can never fail
    # on leftover duplicates. No-ops entirely when there's nothing to merge.
    execute_transaction([
        ("""CREATE TEMP TABLE attendance_consolidate_tmp ON COMMIT DROP AS
            SELECT staff_id, record_date, MIN(clock_in_time) AS clock_in_time,
                   MAX(clock_out_time) AS clock_out_time, MIN(created_at) AS created_at
            FROM attendance_records GROUP BY staff_id, record_date HAVING COUNT(*) > 1""", None),
        ("""DELETE FROM attendance_records ar USING attendance_consolidate_tmp t
            WHERE ar.staff_id = t.staff_id AND ar.record_date = t.record_date""", None),
        ("""INSERT INTO attendance_records (staff_id, record_date, clock_in_time, clock_out_time, created_at)
            SELECT staff_id, record_date, clock_in_time, clock_out_time, created_at FROM attendance_consolidate_tmp""", None),
    ])
    execute_query("ALTER TABLE attendance_records DROP CONSTRAINT IF EXISTS attendance_records_staff_id_record_date_key;")
    execute_query("""
        DO $$ BEGIN
            IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'attendance_records_staff_date_unique') THEN
                ALTER TABLE attendance_records ADD CONSTRAINT attendance_records_staff_date_unique UNIQUE (staff_id, record_date);
            END IF;
        END $$;
    """)
    execute_query("CREATE INDEX IF NOT EXISTS idx_attendance_records_staff_date "
                  "ON attendance_records(staff_id, record_date);")

    execute_query(
        """
        CREATE TABLE IF NOT EXISTS attendance_leave_marks (
            id UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
            staff_id UUID REFERENCES staff(id) NOT NULL,
            mark_date DATE NOT NULL,
            marked_by VARCHAR(255),
            is_auto BOOLEAN DEFAULT FALSE,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(staff_id, mark_date)
        );
        """
    )
    execute_query("ALTER TABLE attendance_leave_marks ADD COLUMN IF NOT EXISTS is_auto BOOLEAN DEFAULT FALSE")
    execute_query("CREATE INDEX IF NOT EXISTS idx_attendance_leave_marks_staff_date "
                  "ON attendance_leave_marks(staff_id, mark_date);")

    # attendance_leave_conflicts: one row per staff_id+conflict_date where an
    # approved leave request overlaps a date that ALREADY has real logged
    # hours (attendance_records.clock_in_time set, hours > 0). Recording this
    # as its own row — rather than overwriting anything on attendance_records
    # or leave_requests — is what lets both facts (worked AND approved-leave)
    # coexist instead of one silently clobbering the other (see
    # routes/payroll.py's approve_leave()/_detect_leave_attendance_conflicts).
    # pay_resolution is auto-set to 'worked' the moment a conflict is
    # detected (routes/payroll.py's _detect_leave_attendance_conflicts) — no
    # more manual "Needs Review" admin step. resolved_by is the acting
    # admin's real session identity (name/email) for a manual override, or
    # the literal string 'system (auto-resolved)' for the normal automatic
    # path — same plain-text pattern as leave_requests.approved_by (see
    # init_leave_requests_reviewer_schema), never a staff record.
    execute_query("""
        CREATE TABLE IF NOT EXISTS attendance_leave_conflicts (
            id UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
            staff_id UUID REFERENCES staff(id) NOT NULL,
            conflict_date DATE NOT NULL,
            leave_request_id UUID REFERENCES leave_requests(id),
            pay_resolution VARCHAR(20),
            resolved_by TEXT,
            resolved_at TIMESTAMP,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(staff_id, conflict_date)
        );
    """)
    execute_query("CREATE INDEX IF NOT EXISTS idx_attendance_leave_conflicts_staff_date "
                  "ON attendance_leave_conflicts(staff_id, conflict_date);")
    execute_query("CREATE INDEX IF NOT EXISTS idx_attendance_leave_conflicts_unresolved "
                  "ON attendance_leave_conflicts(pay_resolution) WHERE pay_resolution IS NULL;")
    # One-time backfill for any conflict rows created before the Needs Review
    # UI was removed: they already counted as a payable Worked day (NULL was
    # always the "defaults to worked" state — see _effective_leave_dates()),
    # this just makes that permanent/explicit so there's no leftover
    # unresolved state anywhere once this runs. Safe to re-run: a no-op once
    # every row has a resolution.
    execute_query("""
        UPDATE attendance_leave_conflicts SET pay_resolution = 'worked',
            resolved_by = 'system (auto-resolved)', resolved_at = CURRENT_TIMESTAMP
        WHERE pay_resolution IS NULL
    """)


def init_payroll_profile_overrides_schema():
    """Payroll's own Contact/Bank/Salary corrections for an employee — see
    routes/payroll.py's employee_profile()/save_profile_override() docstrings
    for the COALESCE(override, staff-value) design. Created here (not just in
    the one-time database_setup.sql) so a database that predates this table,
    or predates a column widening, always converges on the right schema on
    startup with no manual SQL.

    bank_account_number was originally VARCHAR(20): any real account number
    longer than that made the INSERT raise a Postgres "value too long" error,
    which surfaced to the user as a generic, hard-to-diagnose save failure.
    Account number length legitimately varies by bank, so it's widened well
    past any real-world length rather than guessing a new fixed cap."""
    execute_query("""
        CREATE TABLE IF NOT EXISTS payroll_profile_overrides (
            id UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
            staff_id UUID REFERENCES staff(id) NOT NULL UNIQUE,
            phone VARCHAR(20),
            email VARCHAR(255),
            bank_account_number VARCHAR(64),
            ifsc_code VARCHAR(20),
            bank_name VARCHAR(255),
            salary DECIMAL(12,2),
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
    """)
    execute_query("ALTER TABLE payroll_profile_overrides ALTER COLUMN bank_account_number TYPE VARCHAR(64)")

    # pay_mode/hourly_rate: relocated here from staff.pay_mode/staff.hourly_rate
    # (routes/staff.py, off-limits) — this is now the SOLE source of truth
    # Payroll's own code reads, never staff.pay_mode/staff.hourly_rate again.
    # Defaults 'monthly' for any employee with no override row yet (matches
    # the COALESCE(pov.pay_mode, 'monthly') fallback used everywhere this is
    # read in routes/payroll.py).
    execute_query("ALTER TABLE payroll_profile_overrides ADD COLUMN IF NOT EXISTS pay_mode VARCHAR(20)")
    execute_query("ALTER TABLE payroll_profile_overrides ADD COLUMN IF NOT EXISTS hourly_rate DECIMAL(10,2)")

    # One-time defensive backfill: any staff member ALREADY configured as
    # Hourly on the (still off-limits) Staff module, who doesn't yet have a
    # payroll_profile_overrides row at all, gets one seeded from their
    # current staff.pay_mode/staff.hourly_rate — so switching the read path
    # over to this table can never silently reset an already-Hourly
    # employee back to Monthly. A no-op once every such employee has a row
    # (ON CONFLICT DO NOTHING), and irrelevant for anyone already Monthly
    # (the COALESCE default already covers them with no row needed).
    execute_query("""
        INSERT INTO payroll_profile_overrides (staff_id, pay_mode, hourly_rate)
        SELECT id, pay_mode, hourly_rate FROM staff
        WHERE pay_mode = 'hourly'
        ON CONFLICT (staff_id) DO NOTHING
    """)


def init_leave_requests_reviewer_schema():
    """leave_requests.approved_by used to be a UUID FK to staff.id, populated
    via get_current_staff_id() whenever an admin approved/rejected a
    request. The problem: the acting admin isn't necessarily a staff
    member at all, and get_current_staff_id() auto-provisions a minimal
    staff record the moment one doesn't exist — this is exactly what
    produced the EMP006/EMP007 fake-employee cleanup. Repurposed to a
    plain TEXT column instead, storing the acting admin's real session
    identity (their Google account name, falling back to email — see
    routes/payroll.py's approve_leave/reject_leave) captured AT THE TIME
    of the action. No FK, so no staff record is ever required or created
    just to record who reviewed a request. Safe to run on every startup:
    dropping an already-absent constraint and re-asserting an
    already-correct column type are both no-ops."""
    execute_query("ALTER TABLE leave_requests DROP CONSTRAINT IF EXISTS leave_requests_approved_by_fkey")
    execute_query("ALTER TABLE leave_requests ALTER COLUMN approved_by TYPE TEXT USING approved_by::text")


def init_portal_auth_schema():
    """Employee Self-Service Portal login — email + password, stored on the
    staff row itself and completely separate from the admin Google OAuth
    flow (users.email/users.role). password_hash is NULL until an admin
    sets one (see routes/portal.py's set_password helper); a staff member
    with no password set simply can't use /portal/login yet. Hashing is
    werkzeug.security's salted method (see routes/portal.py) — this table
    only ever stores the hash, never a plain password."""
    execute_query("ALTER TABLE staff ADD COLUMN IF NOT EXISTS password_hash VARCHAR(255)")
    # Login Access (Employee Accounts, Part 4): whether this employee's
    # Portal login is allowed at all — deliberately independent of
    # staff.is_active (general HR active/inactive status). Defaults TRUE so
    # no existing employee is silently locked out the moment this column is
    # added; an admin toggles it off per-employee from Employee Accounts.
    execute_query("ALTER TABLE staff ADD COLUMN IF NOT EXISTS portal_login_enabled BOOLEAN NOT NULL DEFAULT TRUE")


def init_portal_password_encryption_schema():
    """Policy reversal: Employee Portal passwords (staff.password_hash) move
    from one-way hashing to reversible encryption (see password_vault.py),
    so an admin can view an employee's real current password on demand
    (routes/payroll.py's employee_accounts_reveal_password). Admin's own
    login (users.password_hash) is untouched — remains hashed.

    password_encrypted is the new source of truth going forward; the
    pre-existing password_hash column is left in place (untouched, not
    migrated — a hash cannot be decrypted) purely so login still works for
    an employee who hasn't reset since this change, and so the UI can show
    a "Not viewable — please reset to enable viewing" state for them
    instead of erroring. Every password set/reset from here on (admin-set
    in Employee Accounts, or the employee's own OTP self-reset) writes
    password_encrypted and clears password_hash, fully migrating that one
    employee to the new scheme."""
    execute_query("ALTER TABLE staff ADD COLUMN IF NOT EXISTS password_encrypted TEXT")


def init_password_migration_backup_schema():
    """Backup table for migrate_legacy_passwords.py's one-time auto-migration
    of employees still on the old hashed password scheme. Every row's
    pre-migration password_hash is copied here (never decryptable, but kept
    for record/rollback-reference) before it's cleared on `staff`, so the
    destructive part of that migration (overwriting password_hash) always
    has a backup taken first."""
    execute_query("""
        CREATE TABLE IF NOT EXISTS staff_password_migration_backups (
            id UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
            staff_id UUID REFERENCES staff(id) NOT NULL,
            old_password_hash VARCHAR(255) NOT NULL,
            migrated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
    """)


def init_attendance_breaks_schema():
    """On Break status (Part 6): a separate table from attendance_records
    rather than new columns on it, so the existing one-row-per-staff-per-day
    UNIQUE(staff_id, record_date) design is untouched and multiple breaks
    per day are naturally supported. "Currently on break" == a row for
    today with break_end IS NULL. Break time is tracking-only, same as all
    attendance data — never affects pay; it's subtracted out of the
    working-hours figure shown on the Attendance/Timesheet/Portal pages
    only (see routes/payroll.py's _hours_worked_for_record and the
    equivalent portal.py computations)."""
    execute_query("""
        CREATE TABLE IF NOT EXISTS attendance_breaks (
            id UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
            staff_id UUID REFERENCES staff(id) NOT NULL,
            record_date DATE NOT NULL,
            break_start TIMESTAMP NOT NULL,
            break_end TIMESTAMP,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
    """)
    execute_query("CREATE INDEX IF NOT EXISTS idx_attendance_breaks_staff_date "
                  "ON attendance_breaks(staff_id, record_date);")


def init_attendance_scan_log_schema():
    """Barcode ID-card attendance scanning (login-page kiosk, routes/
    attendance_kiosk.py) — every scan attempt is logged here, whether or
    not it resulted in a write to attendance_records. This is the ONLY
    table that endpoint writes to besides attendance_records itself; it
    never touches staff, users, or any payroll table.

    Two jobs, one table (deliberately, rather than a separate in-memory
    cooldown): (1) an audit trail (employee_id_raw/staff_id/action/success/
    source_ip/user_agent/created_at) for every attempt, including an
    unrecognized or inactive card, so an abuse pattern is always
    reconstructable after the fact; and (2) the per-employee scan cooldown
    is READ from this table's own rows (see attendance_kiosk.py) rather
    than kept in a Python-process dict, because this app runs multiple
    gunicorn worker processes (see wsgi.py) — an in-memory cooldown would
    only apply within whichever single worker happened to handle a given
    request, not across all of them. staff_id is nullable (and left NULL)
    for a scan whose employee_id_raw didn't match any real employee at
    all, so a spoofed/garbage code is still fully logged."""
    execute_query("""
        CREATE TABLE IF NOT EXISTS attendance_scan_log (
            id UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
            employee_id_raw VARCHAR(50) NOT NULL,
            staff_id UUID REFERENCES staff(id),
            action VARCHAR(20) NOT NULL,
            success BOOLEAN NOT NULL,
            source_ip VARCHAR(64),
            user_agent TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
    """)
    execute_query("CREATE INDEX IF NOT EXISTS idx_attendance_scan_log_employee_created "
                  "ON attendance_scan_log(employee_id_raw, created_at);")
    execute_query("CREATE INDEX IF NOT EXISTS idx_attendance_scan_log_ip_created "
                  "ON attendance_scan_log(source_ip, created_at);")


def init_leave_requests_applied_range_schema():
    """Part 5 — partial multi-day leave conflict resolution. When an
    employee has already logged real hours on the leading date(s) of a
    leave range before it gets approved, those dates are excluded (recorded
    as attendance_leave_conflicts, resolved 'worked') and the leave is
    applied starting from the first date in the range with no logged
    hours. applied_start_date/applied_end_date capture that adjusted range
    for display and for Pay Calculator's day-count purposes, while
    start_date/end_date keep recording exactly what was originally
    requested. NULL means "no adjustment happened" (applied == requested) —
    this keeps every pre-existing row correct with no backfill needed."""
    execute_query("ALTER TABLE leave_requests ADD COLUMN IF NOT EXISTS applied_start_date DATE")
    execute_query("ALTER TABLE leave_requests ADD COLUMN IF NOT EXISTS applied_end_date DATE")


def init_portal_password_reset_schema():
    """Employee Portal 'Forgot Password' OTP flow (Part 8). Stores only a
    hash of the OTP (sha256 via hash_api_key, same helper the API-key
    feature already uses to avoid storing a secret in the clear) — never
    the raw code. A row is single-use (used_at) and time-limited
    (expires_at); the lookup query in routes/portal.py enforces both."""
    execute_query("""
        CREATE TABLE IF NOT EXISTS staff_password_resets (
            id UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
            staff_id UUID REFERENCES staff(id) NOT NULL,
            otp_hash VARCHAR(64) NOT NULL,
            expires_at TIMESTAMP NOT NULL,
            used_at TIMESTAMP,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
    """)
    execute_query("CREATE INDEX IF NOT EXISTS idx_staff_password_resets_staff "
                  "ON staff_password_resets(staff_id);")


def init_admin_password_schema():
    """Admin password-based login (Part 9), additive alongside the existing
    Google OAuth flow. Mirrors staff.password_hash's precedent exactly —
    NULL until the admin sets one from Account Settings; ADMIN_EMAILS stays
    the sole authorization gate regardless of which login method is used
    (see routes/auth.py's login_password route)."""
    execute_query("ALTER TABLE users ADD COLUMN IF NOT EXISTS password_hash VARCHAR(255)")


def init_admin_password_reset_schema():
    """Admin 'Forgot Password' OTP flow (Part 9) — same shape/rationale as
    init_portal_password_reset_schema, scoped to `users` instead of
    `staff`."""
    execute_query("""
        CREATE TABLE IF NOT EXISTS user_password_resets (
            id UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
            user_id UUID REFERENCES users(id) NOT NULL,
            otp_hash VARCHAR(64) NOT NULL,
            expires_at TIMESTAMP NOT NULL,
            used_at TIMESTAMP,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
    """)
    execute_query("CREATE INDEX IF NOT EXISTS idx_user_password_resets_user "
                  "ON user_password_resets(user_id);")


def init_remove_half_day_leave_data():
    """Policy reversal: half-day leave (0.5-day increments) has been removed
    entirely — leave is whole-day only, going forward, everywhere in the
    app. Nothing in the app layer writes a fractional leave value anymore
    (see routes/payroll.py's _compute_pay_figures/_effective_leave_dates),
    but any row already saved from before this removal could still hold one
    — this is a one-time, idempotent cleanup of that pre-existing data, run
    on every startup (each UPDATE's WHERE clause makes it a no-op once the
    data is clean, same pattern as every other init_* function here).

    Rounding rule used: ROUND UP (CEIL) — a day on which leave was recorded
    at all counts as one full leave day, never a fraction of one. This
    favours accurately reflecting that the employee was out that day over
    minimizing the leave-days count.

    - leave_requests.total_days: in practice this has only ever been a
      whole business-day count (see routes/portal.py's leave()/
      routes/payroll.py's leave_request()), so this is defensive — it
      protects against any row inserted some other way.
    - payroll_entries.leave_days/payable_days/gross_pay/net_pay: a Monthly
      row's payable_days/gross_pay/net_pay are safely recomputable here
      from already-stored total_days/per_day_rate/deductions once
      leave_days is rounded. An Hourly row's gross_pay instead depends on
      actual logged attendance hours per date, which isn't safe to
      re-derive in a plain SQL migration — those are corrected the next
      time they're viewed instead, by the same self-heal path that already
      keeps Leave Days in sync with current source data (see
      routes/payroll.py's _resync_entry_leave, which now also re-saves an
      entry whenever its stored leave_days isn't a whole number, not only
      when the leave date set itself has changed).
    - payroll_entries.leave_dates: each date's `half` flag (display-only,
      never read for arithmetic even before this removal) is cleared to
      false so no trace of a half-day mark is left in stored data either."""
    execute_query("UPDATE leave_requests SET total_days = CEIL(total_days) WHERE total_days <> CEIL(total_days)")

    execute_query("""
        UPDATE payroll_entries
        SET payable_days = GREATEST(0, total_days - CEIL(leave_days)),
            gross_pay = GREATEST(0, total_days - CEIL(leave_days)) * per_day_rate,
            net_pay = GREATEST(0, total_days - CEIL(leave_days)) * per_day_rate - COALESCE(deductions, 0),
            leave_days = CEIL(leave_days)
        WHERE leave_days <> CEIL(leave_days) AND payable_days IS NOT NULL AND per_day_rate IS NOT NULL
    """)
    # Hourly rows (payable_days IS NULL): only round the Leave Days figure
    # itself here — gross/net pay for these is corrected by the app-layer
    # self-heal on next view, per the docstring above.
    execute_query("""
        UPDATE payroll_entries SET leave_days = CEIL(leave_days)
        WHERE leave_days <> CEIL(leave_days) AND payable_days IS NULL
    """)

    execute_query("""
        UPDATE payroll_entries
        SET leave_dates = (
            SELECT jsonb_agg(jsonb_build_object('date', elem->>'date', 'half', false))
            FROM jsonb_array_elements(leave_dates) elem
        )
        WHERE leave_dates IS NOT NULL
          AND EXISTS (
              SELECT 1 FROM jsonb_array_elements(leave_dates) elem WHERE (elem->>'half')::boolean IS TRUE
          )
    """)


def seed_permissions_if_needed():
    """Seed the standard set of module/action permissions. Each INSERT is
    ON CONFLICT DO NOTHING, so this is safe (and necessary) to run on every
    startup — a previous version returned early whenever the table had any
    rows at all, which meant a newly-added module here would silently never
    get its permission codes inserted on an already-seeded database."""
    modules_actions: Dict[str, List[str]] = {
        'dashboard': ['view'],
        'master_menu': ['view','create','edit','delete','export'],
        'locations': ['view','create','edit','delete'],
        'location_menu': ['view','manage'],
        'orders': ['view','create','edit','delete','approve','export'],
        'staff': ['view','create','edit','delete','export'],
        'departments': ['view','create','edit','delete'],
        'positions': ['view','create','edit','delete'],
        'payroll': ['view','create','edit','approve','export'],
        'inventory': ['view','create','edit','delete','adjust','export'],
        'users': ['view','create','edit','delete','manage_permissions','manage_api_keys','view_audit'],
        'machines': ['view'],
    }

    for module, actions in modules_actions.items():
        for action in actions:
            code = f"{module}.{action}"
            execute_query(
                """
                INSERT INTO permissions (code, module, action, description)
                VALUES (%s, %s, %s, %s)
                ON CONFLICT (code) DO NOTHING
                """,
                (code, module, action, f"Permission to {action.replace('_',' ')} for {module}")
            )

    # Bootstrap: grant Users module permissions to Management department if present
    management = execute_query_one("SELECT id FROM departments WHERE name='Management' LIMIT 1")
    if management and management.get('id'):
        perm_rows = execute_query("SELECT id FROM permissions WHERE module='users'", fetch=True) or []
        for pr in perm_rows:
            execute_query(
                """
                INSERT INTO department_permissions (department_id, permission_id, effect)
                VALUES (%s, %s, 'allow')
                ON CONFLICT (department_id, permission_id) DO NOTHING
                """,
                (management['id'], pr['id'])
            )


def upsert_user_from_session(email: str, full_name: Optional[str], picture_url: Optional[str]) -> Optional[Dict[str, Any]]:
    """Ensure a users row exists for the given email. Update profile fields if changed. Return the user row."""
    if not email:
        return None
    user = execute_query_one("SELECT * FROM users WHERE email=%s", (email,))
    if user:
        execute_query(
            """
            UPDATE users SET full_name=COALESCE(%s, full_name), picture_url=COALESCE(%s, picture_url), updated_at=CURRENT_TIMESTAMP
            WHERE email=%s
            """,
            (full_name, picture_url, email)
        )
    else:
        # Try to link to staff by email if exists
        staff = execute_query_one("SELECT id, position_id, department_id FROM staff WHERE email=%s", (email,))
        execute_query(
            """
            INSERT INTO users (email, full_name, picture_url, staff_id, position_id, department_id)
            VALUES (%s, %s, %s, %s, %s, %s)
            ON CONFLICT (email) DO NOTHING
            """,
            (
                email,
                full_name,
                picture_url,
                staff['id'] if staff else None,
                staff['position_id'] if staff else None,
                staff['department_id'] if staff else None,
            )
        )
    return execute_query_one("SELECT * FROM users WHERE email=%s", (email,))


def generate_api_key_token() -> Tuple[str, str]:
    """Generate a new API key token and return (token, prefix)."""
    token = secrets.token_urlsafe(40)
    prefix = token[:12]
    return token, prefix


def hash_api_key(token: str) -> str:
    return hashlib.sha256(token.encode('utf-8')).hexdigest()


def create_api_key(user_id: str, name: str, scopes: List[str]) -> Tuple[str, Dict[str, Any]]:
    """Create an API key for a user. Returns (plain_token, api_key_row)."""
    token, prefix = generate_api_key_token()
    token_hash = hash_api_key(token)
    execute_query(
        """
        INSERT INTO api_keys (user_id, name, token_prefix, token_hash, scopes)
        VALUES (%s, %s, %s, %s, %s::jsonb)
        """,
        (user_id, name, prefix, token_hash, json.dumps(scopes or []))
    )
    row = execute_query_one("SELECT * FROM api_keys WHERE token_prefix=%s", (prefix,))
    return token, row


def revoke_api_key(api_key_id: str):
    execute_query("UPDATE api_keys SET revoked_at=CURRENT_TIMESTAMP WHERE id=%s AND revoked_at IS NULL", (api_key_id,))


def record_audit_log(
    *,
    actor_user_id: Optional[str],
    actor_api_key_id: Optional[str],
    action: str,
    target_type: Optional[str] = None,
    target_id: Optional[str] = None,
    route: Optional[str] = None,
    method: Optional[str] = None,
    status_code: Optional[int] = None,
    ip_address: Optional[str] = None,
    user_agent: Optional[str] = None,
    success: Optional[bool] = None,
    metadata: Optional[Dict[str, Any]] = None,
):
    execute_query(
        """
        INSERT INTO audit_logs (actor_user_id, actor_api_key_id, action, target_type, target_id, route, method, status_code, ip_address, user_agent, success, metadata)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb)
        """,
        (
            actor_user_id,
            actor_api_key_id,
            action,
            target_type,
            target_id,
            route,
            method,
            status_code,
            ip_address,
            user_agent,
            success,
            json.dumps(metadata) if metadata is not None else None,
        ),
    )

