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
