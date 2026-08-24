# Sip & Snack Portal — Project Architecture Guide

A beginner-friendly, detailed walkthrough of the `pos` Flask project, based on the actual files in this folder. No code was changed to produce this — it's a read-only analysis.

---

## 1. Project Overview

**What it is:** A restaurant-chain management web app ("Sip & Snack Portal") built with Flask (Python) and PostgreSQL, no ORM — every database call is raw SQL. It runs as a server-rendered website that is also installable as a PWA (Progressive Web App) on phones, plus a companion native Android app for Bluetooth receipt printing.

**Main purpose:** Run day-to-day operations for a multi-location restaurant/snack chain: taking orders, managing a shared menu, tracking inventory and purchases, running payroll/attendance, managing staff and departments, controlling user permissions, and monitoring a physical "Electric Idli Machine" (an IoT cooking appliance).

**Main modules/features** (each is a Flask Blueprint — see Section 4):
- **Auth** — Google OAuth login restricted to a company email domain
- **Dashboard** — KPI overview (orders, revenue, staff, inventory)
- **Master Menu** — central catalog of menu items (owner-managed)
- **Locations** — the physical stores/branches
- **Location Menu** — which menu items each store sells, and at what price
- **Orders** — point-of-sale order entry and order history
- **Staff / Departments / Positions** — HR org structure
- **Payroll** — clock in/out, breaks, leave requests, pay cycles, timesheets
- **Inventory** — master inventory catalog, per-store stock, purchases, daily usage, leftovers, suppliers, purchase lists (with OCR-assisted purchase-list scanning)
- **Users & Access** — user administration, role/position/department permissions, API keys, audit logs
- **Machines** — dashboard for physical kitchen hardware (Vada/Idly machines via Node-RED, and the Electric Idli Machine via a separate FastAPI service)

---

## 2. Folder Structure Explanation

```
pos/
├── app.py                 Flask app factory — wires everything together (BACKEND CORE)
├── wsgi.py                Production entrypoint for gunicorn (DEPLOYMENT)
├── database.py            DB connection pool + generic query helpers + schema setup (DATABASE)
├── security.py            Auth/permissions/roles/audit logging (AUTHENTICATION)
├── eidli_client.py        HTTP client for the external Idli-machine service (INTEGRATION)
├── ocr.py                 Gemini-based OCR for handwritten purchase lists (INTEGRATION)
├── requirements.txt       Python dependencies
├── database_setup.sql     Full PostgreSQL schema + sample data (DATABASE)
├── .env / dev.env.example / .env.production.example   Environment configuration
├── routes/                All backend route handlers (BACKEND / ROUTES)
│   ├── __init__.py            marks it as a package (empty)
│   ├── auth.py                 login, Google OAuth callback, logout, login_required
│   ├── main.py                 dashboard, PWA manifest/service worker, app download
│   ├── helpers.py              shared helper: get_current_staff_id()
│   ├── master_menu.py, locations.py, location_menu.py, orders.py
│   ├── staff.py, departments.py, positions.py, payroll.py
│   ├── inventory.py            largest route file (1739 lines) — stock/purchases/suppliers
│   ├── users.py                user admin, permissions, API keys, audit log viewer
│   └── machines.py             Node-RED ingestion + Electric Idli Machine dashboard
├── templates/              All Jinja2 HTML views (FRONTEND)
│   ├── base.html               the master layout every page extends
│   ├── dashboard.html
│   ├── auth/, departments/, staff/, positions/, orders/, inventory/,
│   │   location_menu/, locations/, master_menu/, payroll/, users/, machines/
│   │   (one subfolder per Blueprint, each with index/add/edit/view.html etc.)
├── static/                  Frontend assets served directly (FRONTEND / STATIC)
│   ├── css/                    Bootstrap, dashboard.css, eidli-hmi.css, fonts
│   ├── js/                     Bootstrap JS, Chart.js, dashboard.js, printer.js, eidli/*.js
│   ├── vendor/remixicon/       icon font used throughout templates
│   ├── menu-images/            uploaded/seed menu item photos
│   ├── icons/, img/            PWA icons, logo, favicon
│   ├── download/                the distributable Android .apk
│   └── index.html, offline.html   static fallback pages
├── android-printer-app/    Native Android app source (Kotlin) — Bluetooth receipt printing (EXTERNAL APP)
├── deploy/                  Production deployment configuration (DEPLOYMENT)
│   ├── DEPLOYMENT.md            step-by-step server setup guide
│   ├── sipnsnack.service        systemd unit that runs gunicorn
│   ├── cloudflared.service, cloudflared-config.yml   Cloudflare Tunnel (public HTTPS)
│   ├── sipnsnack-portal.service
│   └── BUILD_ANDROID_APP.md
├── scripts/                 One-off admin SQL (make_root_user_pgadmin.sql)
├── docs/                    Misc supplementary docs
├── AUTH_SETUP.md, MACHINES_API_DOCUMENTATION.md, NODE_RED_INTEGRATION_GUIDE.md, README.md
│                             (DOCUMENTATION)
└── _verify_api_key.py       standalone script to test an API key
```

**Quick file-type map:**
- **Backend/routes:** `app.py`, everything in `routes/`, `security.py`, `database.py`, `eidli_client.py`, `ocr.py`
- **Frontend/templates:** everything in `templates/*.html`
- **Static assets:** everything in `static/`
- **Database:** `database.py`, `database_setup.sql`, `scripts/*.sql`
- **Authentication:** `routes/auth.py`, `security.py`
- **Deployment:** `wsgi.py`, `deploy/*`, `requirements.txt`, `.env*`
- **Documentation:** the `*.md` files and `docs/`

---

## 3. Request Flow / Execution Flow

### A typical page load (e.g. visiting "Departments")

1. Browser sends `GET /departments/` (the URL prefix `/departments` comes from how the blueprint is registered in `app.py`).
2. Flask's routing matches this to `departments_bp`'s `index()` view in `routes/departments.py`.
3. Before the view runs, two `before_request` hooks fire (registered in `app.py`):
   - `_require_store_selection` — redirects store-manager workers who haven't picked a store yet.
   - The blueprint-level guard `require_module_view('departments.view')` (from `security.py`) — checks the logged-in user has that permission; otherwise flashes an error and redirects to the dashboard.
4. Inside `index()`, the view calls `get_db_connection()` from `database.py`, runs a raw SQL `SELECT ... JOIN staff ...` query, and builds a plain Python list of dicts.
5. `render_template('departments/index.html', departments=departments)` hands that data to Jinja2.
6. `departments/index.html` starts with `{% extends "base.html" %}`, so Jinja2 first renders `base.html` (the whole page shell: `<head>`, sidebar nav, top bar, flash messages) and substitutes the child template's `{% block content %}` and `{% block extra_js %}` into it.
7. Inside `base.html`, the sidebar loops over `has_perm(...)` calls (injected into every template via `register_template_helpers` in `security.py`) to decide which nav links to show for this user's role.
8. Flask returns the finished HTML. The browser also requests linked static files (`/static/css/...`, `/static/js/...`) which Flask serves directly from `static/`.

### A form submission (e.g. "Add Department")

1. Browser `GET /departments/add` → `add()` view renders `departments/add.html` (a form).
2. User fills the form and submits `POST /departments/add`.
3. The same `add()` view runs again, but now `request.method == 'POST'`, so it reads `request.form.get('name')` etc.
4. It validates required fields, then calls `execute_query()` (from `database.py`) with an `INSERT ... VALUES (%s, %s, ...)` parameterized query (this is what prevents SQL injection).
5. On success it calls `flash('Department added successfully!', 'success')` and `redirect(url_for('departments.index'))` — this is the Post/Redirect/Get pattern, so refreshing the page doesn't resubmit the form.
6. On failure (e.g. a duplicate name, caught via `psycopg2.IntegrityError`) it flashes an error and re-renders the form.
7. The redirect target (`index()`) re-runs the full page-load flow above; the flashed message appears at the top of `base.html`'s `{% block content %}` via `get_flashed_messages()`.

### How templates, routes, and DB functions connect (the chain)

```
Browser  →  Flask routing (app.py registers blueprints)
         →  before_request guards (security.py)
         →  route view function (routes/*.py)
         →  database.py (execute_query / execute_query_one / execute_transaction)
         →  PostgreSQL
         →  view function builds a dict/list and calls render_template()
         →  templates/<module>/<page>.html  {% extends "base.html" %}
         →  base.html (shared shell, nav gated by has_perm())
         →  HTML response  →  Browser (plus static/ CSS/JS/images)
```

---

## 4. Architecture Explanation

**Overall pattern:** Classic server-rendered MVC-ish Flask app — no REST/SPA framework, no ORM. Views build SQL and dicts directly; "M" (model) is just SQL tables plus the shared helper functions in `database.py`.

**Blueprints:** Each feature area is a `Blueprint` object (e.g. `departments_bp = Blueprint('departments', __name__)` in `routes/departments.py`). `app.py`'s `create_app()`:
1. Imports every blueprint.
2. Attaches permission guards with `blueprint.before_request(...)` (from `security.py`) *before* registering — so every route in that blueprint is automatically protected.
3. Registers each with `app.register_blueprint(bp, url_prefix='/whatever')`, which is why the URL for departments is `/departments/...`, staff is `/staff/...`, etc. `auth_bp` and `main_bp` have no prefix (so login is `/login`, dashboard is `/`).

**Route organization:** Within a blueprint, routes usually follow a CRUD convention: `/` (list), `/add`, `/edit/<id>`, `/view/<id>`, `/delete/<id>`, plus small JSON helper endpoints like `/check-name`. `routes/helpers.py` holds logic shared across blueprints (`get_current_staff_id`) rather than belonging to any one module.

**Template inheritance:** `templates/base.html` is the single master layout — it defines `<html>`/`<head>`, all shared CSS (embedded inline `<style>` plus linked Bootstrap/Remix Icon files), the sidebar/topbar/bottom-nav navigation, flash-message rendering, and closing scripts (offline banner, order queue, service worker registration). It declares three overridable blocks: `{% block title %}`, `{% block extra_head %}`, `{% block content %}`, and `{% block extra_js %}`. Every page template starts with `{% extends "base.html" %}` and only fills in `content` (and optionally the others) — e.g. `departments/index.html`.

**Static file serving:** Flask's built-in static handler serves everything under `static/` at the URL path `/static/...`. Templates always reference these via `{{ url_for('static', filename='css/dashboard.css') }}` rather than hardcoded paths, so the URL stays correct even if the app is mounted at a different prefix.

**Authentication & permissions (high level — full detail in Section 9):** Google OAuth restricted to `@sn15.ai` (configurable) sets `session['authenticated'] = True`. `security.py` implements a three-role system (`worker` / `manager` / `admin`) layered with fine-grained permission codes (`module.action`, e.g. `inventory.view`) that can be overridden per-position, per-department, or per-user, with deny always beating allow. Blueprint-level `before_request` guards and route-level `@permission_required(...)` decorators both consult this system.

---

## 5. File-to-File Connections

- **`app.py`** imports and wires: `security.py` (schema init, guards, template helpers, audit hooks), `database.py` (store-purchases schema init), every module in `routes/`, and `eidli_client.py` (background status poller). It registers Jinja filters (`ist`, `unit_label`) used inside templates.
- **`wsgi.py`** imports only `app.create_app` — this is what `gunicorn wsgi:app` runs in production.
- **`routes/*.py`** each import from `database.py` (`execute_query`, `execute_query_one`, sometimes `get_db_connection` directly for multi-statement work) and from `.auth` (`login_required`) and/or `security.py` (`permission_required`, role/location helpers). They call `render_template('<blueprint>/<page>.html', ...)`, which is how a route connects to its templates.
- **`routes/auth.py`** depends on `google.auth`/`google.oauth2` libraries, `security.py` (`admin_emails`), and `database.py` (`upsert_user_from_session`, `execute_query`). It sets the `session` dict that every other guarded route checks.
- **`security.py`** depends on `database.py` for all its reads/writes (`users`, `permissions`, `*_permissions`, `audit_logs` tables) and is itself depended on by `app.py` and nearly every file in `routes/`.
- **`database.py`** depends only on `psycopg2` and Flask's `current_app` (to read `DATABASE_URL` from config) — it has no knowledge of routes or templates, keeping it a clean, reusable data-access layer.
- **`routes/machines.py`** depends on `eidli_client.py` for all outbound calls to the external Electric Idli Machine service, plus `database.py`/`security.py` like other route modules.
- **`routes/inventory.py`** additionally depends on `ocr.py` for the "scan a handwritten purchase list" feature.
- **Templates → routes:** every `{{ url_for('blueprint.endpoint', ...) }}` call in a template is a hard link to a specific view function; every form's `action` (implicit or via `url_for`) posts back to a route.
- **Templates → base.html:** all child templates depend on `base.html` for layout, on its injected `has_perm`/`current_role`/`is_store_manager` helpers (from `security.py` via `register_template_helpers`) for conditional nav/UI, and on Flask's `session`/`request` objects (available in Jinja automatically).
- **Static → templates:** templates reference `static/css/*.css` and `static/js/*.js` by filename; `static/js/eidli/*.js` is used specifically by `templates/machines/idli*.html`.

**Relationship summary:** Routes are the only place SQL and permission checks happen. Templates are "dumb" — they only render data already prepared by the route and call `has_perm()`/`current_role()` for display logic, never touch the database directly. `database.py` and `security.py` are the two shared foundations every route stands on.

---

## 6. Backend Components

- **`app.py`** — the Flask *application factory* (`create_app()`). Responsible for: loading config from environment variables, enabling `ProxyFix` (so HTTPS is detected correctly behind Cloudflare Tunnel), initializing DB schemas on startup, registering all blueprints with their URL prefixes, attaching permission guards, registering Jinja filters, starting a background poller for the Idli machine, and enforcing "pick your store" redirects for store-manager workers.
- **`database.py`** — the data-access layer. Provides a thread-safe connection pool (`psycopg2.pool.ThreadedConnectionPool`) and three main functions every route uses: `execute_query()` (INSERT/UPDATE/DELETE or SELECT-all), `execute_query_one()` (SELECT one row), and `execute_transaction()` (multiple statements as one atomic commit — used for things like "create an order + its line items together"). It also defines the schema-migration functions (`init_user_admin_schema`, `init_store_purchases_schema`) using idempotent `CREATE TABLE IF NOT EXISTS` / `ALTER TABLE ADD COLUMN IF NOT EXISTS` statements, so restarting the app safely "catches up" any database to the latest expected schema. Plus user/API-key/audit-log helper functions (`upsert_user_from_session`, `create_api_key`, `record_audit_log`, etc.).
- **`security.py`** — the authorization layer. Defines the 3 roles and their baseline permission sets, `compute_effective_permission_codes()` (role → + position/department/user overrides → deny-wins), decorators (`login_required`-equivalent checks are actually in `auth.py`; `security.py` has `permission_required`, `owner_required`, `require_module_view`, `payroll_access_guard`, `api_key_required`), store-scoping helpers for "worker" (store manager) users, and the audit-log `after_request` hook that logs every request.
- **`routes/*.py`** — one file per feature module, each a Flask Blueprint. Every file follows the same shape: import DB helpers → define `@blueprint.route(...)` view functions → each view does permission check (implicit via blueprint guard, or explicit `@permission_required`) → run SQL → render a template or return JSON.
- **`routes/helpers.py`** — cross-cutting helper used by multiple blueprints: `get_current_staff_id()` resolves (or auto-creates) the `staff` row tied to the logged-in user's session, used wherever a "who did this" staff reference is needed (e.g. recording a purchase).
- **`eidli_client.py`** — a typed HTTP client wrapping calls to an entirely separate FastAPI microservice that controls the physical Electric Idli Machine (ESP32 hardware over MQTT). Centralizes error handling (`EidliError`, `EidliConflict`) and API-key header injection so `routes/machines.py` never makes raw `requests` calls itself.
- **`ocr.py`** — calls Google's Gemini vision model to transcribe a photographed handwritten purchase list into structured JSON (`item_name`, `quantity`, `unit`, `price`). Explicitly designed to *never* save data directly — the caller (`routes/inventory.py`) must show it to a human for review first.

**Where DB queries live:** Entirely inside `routes/*.py` view functions and the setup functions in `database.py` — there is no separate models/ORM layer. SQL is written inline as parameterized strings passed to `execute_query`/`execute_query_one`, or via a raw cursor from `get_db_connection()` when a route needs full control (e.g. plain, non-dict cursors in `departments.py`).

---

## 7. Frontend Components

**`templates/` folder:** Contains only server-rendered Jinja2 HTML — no separate JS framework/SPA. Organized one subfolder per Blueprint (`departments/`, `staff/`, `orders/`, `inventory/`, `payroll/`, `users/`, `machines/`, etc.), each typically holding `index.html` (list), `add.html`, `edit.html`, `view.html` following the CRUD pattern. `auth/` holds `login.html` and `loading.html` (shown during the OAuth redirect round-trip).

**`base.html`:** The single shared layout (1541 lines). Contains: the `<head>` with PWA manifest links, service-worker registration script, all shared CSS (a large inline `<style>` block implementing the "premium theme" — colors, cards, buttons, mobile responsive rules, sidebar); an SVG icon sprite; the mobile top bar and slide-in sidebar/offcanvas navigation (built from a series of `{% if has_perm(...) %}` blocks so each user only sees links they're allowed to use); the `<main>` content area with flash-message rendering and the `{% block content %}`; a phone-only bottom navigation bar; and closing `<script>` blocks for Bootstrap JS, sidebar collapse-icon animation, a global `showToast()` helper, an offline banner, and a client-side offline order queue (`SnsOrderQueue`) that stores unsent orders in `localStorage` and retries them when connectivity returns.

**Child templates:** Extend `base.html` via `{% extends "base.html" %}` and only override `title`, `content`, and sometimes `extra_js`/`extra_head`. Example: `departments/index.html` renders stat cards, a Bootstrap table of departments, and a delete-confirmation modal, with its own `{% block extra_js %}` script for wiring up the delete button + tooltips.

**CSS:** Bootstrap 5 (`static/css/bootstrap.min.css`) is the base framework; `static/css/dashboard.css` and the inline styles in `base.html` layer a custom "premium" theme (CSS variables like `--sns-primary`, `--sns-ink`) on top. Remix Icon (`static/vendor/remixicon/`) supplies the `<i class="ri-...">` icons used everywhere. `eidli-hmi.css` is scoped specifically to the Machines/Idli dashboard pages.

**JavaScript:** No bundler/build step — plain `<script>` tags loading pre-downloaded vendor files (`bootstrap.bundle.min.js`, `chart.umd.min.js`) plus small page-specific scripts (`dashboard.js`, `printer.js`, and `static/js/eidli/*.js` for the live machine dashboard's polling/websocket-style updates). Inline `<script>` blocks inside templates handle page-specific interactivity (delete modals, form validation, AJAX calls to JSON endpoints like `/departments/check-name`).

**Forms:** Plain HTML `<form method="POST">` elements (no Flask-WTF/WTForms despite `WTF_CSRF_ENABLED` being set in config — CSRF protection is configured but the templates use vanilla forms, not `Flask-WTF`'s form objects). Submission is a standard full-page POST handled by the matching route, following the Post/Redirect/Get pattern described in Section 3. A few interactions (name-uniqueness checks, delete confirmations, order placement) use `fetch()`-based AJAX calls to small JSON-returning routes instead.

---

## 8. Database Integration

**System used:** PostgreSQL, accessed via `psycopg2` (no ORM/SQLAlchemy). Confirmed by `import psycopg2` in `database.py` and the `postgresql://` connection string format.

**How the app connects:** `database.py` maintains one global `psycopg2.pool.ThreadedConnectionPool` (1–10 connections), created lazily on first use from `current_app.config['DATABASE_URL']`. `get_db_connection()` borrows a connection from the pool; `_put()` returns it. This avoids the cost of a fresh TCP+auth handshake on every query (explicitly called out in a code comment as a major speed-up).

**Where connection functions are defined:** All in `database.py` — `get_db_connection()`, `_execute()` (the shared retry-aware executor), `execute_query()`, `execute_query_one()`, `execute_transaction()`.

**How SQL is used in routes:** Every route module imports `execute_query`/`execute_query_one` (or occasionally `get_db_connection` directly, e.g. `departments.py` uses raw cursors for a couple of its multi-column queries) and writes parameterized SQL inline, e.g.:
```python
execute_query("""
    INSERT INTO departments (name, description, manager_id, budget)
    VALUES (%s, %s, %s, %s)
""", (name, description, manager_id, budget))
```
`%s` placeholders with a separate params tuple is what makes these safe from SQL injection — never string-formatted queries.

**Schema setup:** Two mechanisms coexist —
1. `database_setup.sql` — a full schema-plus-sample-data script (~30 tables: `locations`, `master_menu`, `location_menu`, `orders`, `order_items`, `staff`, `departments`, `positions`, `suppliers`, `master_inventory`, `purchase_lists`, `location_inventory`, `payroll_cycles`, `timesheets`, `leave_requests`, etc.) run manually once, typically during initial setup or deployment (`psql -f database_setup.sql`).
2. Self-healing migrations inside `database.py`/`security.py` — functions like `init_user_admin_schema()` and `init_store_purchases_schema()` run on every app startup (from `app.py`'s `create_app()`) using `CREATE TABLE IF NOT EXISTS` and `ALTER TABLE ... ADD COLUMN IF NOT EXISTS`, so new columns/tables added over the project's life get applied automatically to any existing database without a manual migration step.

All primary keys are UUIDs (`uuid_generate_v4()`), not auto-increment integers.

---

## 9. Authentication and Security

**Login flow (Google OAuth):**
1. `/login` renders `auth/login.html` with a "Sign in with Google" button linking to `/auth/google`.
2. `/auth/google` (in `routes/auth.py`) redirects to Google's OAuth consent screen, requesting `openid email profile`.
3. Google redirects back to `/auth/callback` with an authorization `code`. This route shows a loading page (`auth/loading.html`) and immediately triggers `/auth/process` (client-side) to do the actual work without blocking the redirect.
4. `/auth/process` exchanges the code for tokens, verifies the Google ID token (with a clock-skew-tolerant fallback path), and extracts `email`/`name`/`picture`.
5. **Domain restriction:** the email's domain must be in `ALLOWED_EMAIL_DOMAINS` (default `sn15.ai`) *unless* the email is in `ADMIN_EMAILS` — otherwise access is denied.
6. On success: `session['authenticated'] = True`, plus `user_id`, `user_name`, `user_picture`; `session.permanent = True` so the session honors `PERMANENT_SESSION_LIFETIME` (30 days, set in `app.py`) instead of expiring when the browser closes.
7. `upsert_user_from_session()` (`database.py`) creates/updates the corresponding `users` row. A deactivated account (`is_active = False`) is immediately logged back out.
8. If the user is a `worker` (store manager) with an admin-assigned `location_id`, their store is pinned into the session automatically (`active_location_id`), skipping the store picker.
9. The event is logged into `user_sessions`, and the browser is redirected to `/` (dashboard).

**Session handling:** Standard Flask signed-cookie sessions (`SECRET_KEY` signs them), `HttpOnly` always on, `Secure` only in production (`SESSION_COOKIE_SECURE`), `SameSite=Lax` (chosen specifically so the cookie survives the top-level redirect back from Google). `login_required` (in `auth.py`) checks `session.get('authenticated')` on every guarded route, and additionally re-verifies via `get_or_create_current_user()` so an account deactivated *mid-session* is caught on the very next request.

**Permissions / role-based restrictions (`security.py`):**
- Three roles: `worker` (default — actually the *store manager* role, scoped to one location), `manager` (everything except user administration), `admin` (everything).
- A catalog of granular permission codes like `inventory.view`, `orders.approve`, `users.manage_permissions` is seeded into a `permissions` table (`seed_permissions_if_needed`).
- Effective permissions for a user = role's baseline codes, **layered** with allow/deny overrides from their `position_permissions`, `department_permissions`, and finally `user_permissions` — with any `deny` always winning over an `allow` at any level (`compute_effective_permission_codes`).
- Enforcement happens two ways: blueprint-wide `before_request` guards (`require_module_view('X.view')`) registered in `app.py`, and per-route decorators (`@permission_required('X.action')`) for finer control (e.g. `routes/machines.py`'s dashboard route).
- Store managers (`worker` role) are further scoped to a single `location_id` — either permanently assigned by an admin or picked once via `/select-location` — and most queries filter by this via `scoped_location_id()`.

**API keys:** `security.py`'s `api_key_required(scopes)` decorator supports machine-to-machine access via an `Authorization: Bearer <token>` or `X-API-Key` header, validated against a hashed (`sha256`) token stored in the `api_keys` table with per-key scopes — managed through the Users & Access UI (`templates/users/api_keys.html`).

**Audit logging:** `register_audit_hooks()` attaches a global `after_request` hook that writes one row to `audit_logs` per request (actor, route, method, status code, IP, user agent, success), regardless of which view handled it — visible via `/users/audit-logs`.

**Secrets/config used:** See Section 11.

---

## 10. External Services and Integrations

- **Google OAuth 2.0** — the sole login mechanism (`routes/auth.py`), using `GOOGLE_CLIENT_ID`/`GOOGLE_CLIENT_SECRET`/`GOOGLE_REDIRECT_URI`. Documented further in `AUTH_SETUP.md`.
- **Electric Idli Machine (custom FastAPI + MQTT + ESP32 service)** — a *separate* backend service this app talks to as a client, entirely through `eidli_client.py`. It exposes machine telemetry/control (heater on/off, cooking sessions, settings) over HTTP with an `X-API-Key` header for mutating calls. `routes/machines.py` proxies this into the portal's `/machines/idli/...` pages, and `app.py` runs a background poller (`eidli_client.start_status_poller`) to keep a fresh cached `/status` result so the dashboard loads instantly instead of waiting on a slow live device round-trip. Fully documented in `MACHINES_API_DOCUMENTATION.md`.
- **Node-RED** — external flows (run by a separate team) push Vada/Idly machine data into this app via plain HTTP POST to `/machines/api/push/vada` and a similar Idly endpoint, with no login session required (documented in `NODE_RED_INTEGRATION_GUIDE.md`). This is the one deliberate exception to the app's usual permission gating, since hardware can't do an OAuth login.
- **Google Gemini (`google-genai`)** — used only by `ocr.py` to transcribe photographed handwritten purchase lists into structured data for a human to review inside the Inventory module.
- **Android printer app (`android-printer-app/`)** — a separate native Kotlin app (source lives inside this repo) that pairs with a Bluetooth receipt printer; the portal serves its compiled `.apk` for download at `/app/download/native`, and `static/js/printer.js` bridges the web app to it.
- **Cloudflare Tunnel (`cloudflared`)** — not an application integration but the network layer that exposes the locally-running app to the public internet over HTTPS without opening router ports (see Section 12).

---

## 11. Environment Configuration

Configuration is loaded via `python-dotenv`'s `load_dotenv('.env')` at the top of `app.py`, then read with `os.getenv(...)` throughout the codebase. Three template files exist:
- `dev.env.example` — local development defaults
- `.env.production.example` — production template (copy to `.env` on the server)
- The live `.env` in this folder (not shown here — contains real secrets)

**Key variables** (from `app.py`, `routes/auth.py`, `security.py`, `eidli_client.py`, `routes/main.py`):

| Variable | Purpose |
|---|---|
| `SECRET_KEY` | Signs Flask session cookies and CSRF tokens |
| `FLASK_ENV` | `development` or `production` — toggles `DEBUG`/`TESTING` |
| `DATABASE_URL` | PostgreSQL connection string |
| `SESSION_COOKIE_SECURE` | `True` in production (cookie only sent over HTTPS) |
| `GOOGLE_CLIENT_ID` / `GOOGLE_CLIENT_SECRET` | Google OAuth app credentials |
| `GOOGLE_REDIRECT_URI` | Must exactly match what's registered in Google Cloud Console |
| `ALLOWED_EMAIL_DOMAINS` | Comma-separated allowed sign-in domains (default `sn15.ai`) |
| `ADMIN_EMAILS` | Comma-separated emails always promoted to `admin` role |
| `ANDROID_PACKAGE_NAME` / `ANDROID_CERT_FINGERPRINTS` | Digital Asset Links for the installed TWA (fullscreen Android app) |
| `EIDLI_API_BASE_URL` | Base URL of the separate Electric Idli Machine FastAPI service |
| `EIDLI_MACHINE_ID` | The single machine ID currently supported |
| `EIDLI_API_KEY` | Auth header for that service's mutating endpoints |
| `GEMINI_API_KEY` | Used by `ocr.py` for handwriting OCR |
| `APP_NAME` / `APP_SHORT_NAME` | PWA manifest display name |

These are consumed in: `app.py` (Flask config + admin emails init), `routes/auth.py` (OAuth), `security.py` (`admin_emails()`), `eidli_client.py` (base URL/key), `routes/main.py` (PWA manifest, Android asset links), and `ocr.py` (Gemini key).

---

## 12. Development and Deployment

**Running locally:** `python app.py` — this hits the `if __name__ == '__main__':` block at the bottom of `app.py`, which calls `create_app()` and starts Flask's built-in dev server on `0.0.0.0:5000` with `debug=True` and `threaded=True` (threading is required, not optional — the Idli machine routes make blocking outbound HTTP calls, and without threading Werkzeug's dev server serializes every request behind those).

**Production deployment** (fully detailed in `deploy/DEPLOYMENT.md`): the app runs behind **gunicorn** (a production WSGI server) fronted by **Cloudflare Tunnel** (`cloudflared`) for public HTTPS with no open router ports:

```
Store manager's phone → https://portal.YOURDOMAIN.com
                        → Cloudflare edge → cloudflared tunnel (on the server)
                        → gunicorn (127.0.0.1:5000, running wsgi:app)
                        → PostgreSQL (local only, never exposed)
```

**Role of `wsgi.py`:** the production entrypoint — `from app import create_app; app = create_app()`. Gunicorn is pointed at this module (`gunicorn --workers 3 --bind 127.0.0.1:5000 wsgi:app`) instead of running `app.py` directly, because Flask's built-in dev server isn't meant for production traffic.

**Role of `deploy/`:**
- `sipnsnack.service` — a systemd unit that runs gunicorn as a background service (auto-restart, starts on boot, loads `.env` via `EnvironmentFile`).
- `cloudflared.service` / `cloudflared-config.yml` — runs the Cloudflare Tunnel daemon that maps the public hostname to `http://127.0.0.1:5000`.
- `sipnsnack-portal.service` — a related systemd unit.
- `DEPLOYMENT.md` / `BUILD_ANDROID_APP.md` — step-by-step operational runbooks.

**Redeploying after code changes:** `git pull`, reinstall requirements, `sudo systemctl restart sipnsnack`.

---

## 13. Practical Developer Guidance

- **To change a "Department" page:** open `routes/departments.py` (the logic/queries) and the matching template in `templates/departments/` (`index.html`, `add.html`, `edit.html`, or `view.html`). If the change affects the shared page shell (nav, header, footer scripts), also check `templates/base.html`.
- **To change any CRUD module** (Staff, Positions, Locations, Master Menu, Location Menu, Orders, Payroll, Inventory, Users): the pattern is always the same — `routes/<module>.py` for the route/SQL logic, `templates/<module>/*.html` for the views. Use `departments.py` as the simplest reference implementation of the pattern (Section 6/13 example).
- **To change a form:** find the `<form method="POST">` in the relevant template, and its handling logic in the matching route's `if request.method == 'POST':` block. Field names in `request.form.get('name')` must match the form's `name="..."` attributes exactly.
- **To add a brand-new feature/module:** 
  1. Create `routes/<newmodule>.py` with a `Blueprint`, following `departments.py`'s structure.
  2. Add corresponding tables to `database_setup.sql` (and/or an idempotent schema-init function in `database.py`, following the `init_store_purchases_schema` pattern).
  3. Create `templates/<newmodule>/` with `index.html` etc., all `{% extends "base.html" %}`.
  4. In `app.py`: import the blueprint, attach a permission guard if it should be access-controlled (`require_module_view('<newmodule>.view')`), and `app.register_blueprint(...)` with a `url_prefix`.
  5. Add the module's permission codes to `seed_permissions_if_needed()` in `database.py`.
  6. Add a nav link in `templates/base.html`'s sidebar, gated by `{% if has_perm('<newmodule>.view') %}`.
- **To change styling app-wide:** edit the inline `<style>` block in `base.html` or `static/css/dashboard.css`.
- **To change navigation/permissions visibility:** edit the sidebar section of `base.html` and the permission catalog / role mappings in `security.py`.
- **To change login/auth behavior:** `routes/auth.py` (flow) and `security.py` (roles/permissions).
- **To change how the Idli machine is controlled:** `eidli_client.py` (the API contract) and `routes/machines.py` (the routes that expose it), plus `templates/machines/idli*.html` and `static/js/eidli/*.js` for the UI.

---

## 14. Best Learning Path (Step-by-Step)

1. **`README.md`** — get the 30,000-foot view and tech stack.
2. **`database_setup.sql`** — skim the `CREATE TABLE` statements to understand what data the app actually manages (locations, menu, orders, staff, inventory, payroll...). You don't need to memorize it, just recognize the shape.
3. **`database.py`** — the smallest, most self-contained backend file. Understand `execute_query`/`execute_query_one`/`execute_transaction` — you'll see these everywhere.
4. **`routes/departments.py`** — the simplest, most representative CRUD module. Trace `index()` → `add()` → `edit()` → `delete()` and see the query→template pattern repeat.
5. **`templates/base.html`** — skim it (it's long, mostly CSS). Focus on: the `{% block %}` declarations, the sidebar's `{% if has_perm(...) %}` structure, and the flash-message rendering.
6. **`templates/departments/index.html`** — see how a child template extends `base.html` and consumes the data the route passed in.
7. **`app.py`** — now that you've seen a route and its template, read the app factory to see how *everything* gets wired together (blueprints, guards, filters, background tasks).
8. **`security.py`** — the permissions/roles system. This explains every `has_perm()`, `@permission_required`, and blueprint guard you saw in steps 4–7.
9. **`routes/auth.py`** — the login flow (Google OAuth), building on the session concepts from `security.py`.
10. **A few more route modules** in increasing complexity: `locations.py` / `positions.py` (simple) → `staff.py` / `master_menu.py` (medium) → `orders.py` / `payroll.py` / `inventory.py` (large, most business logic).
11. **`eidli_client.py` + `routes/machines.py` + `ocr.py`** — the external integrations, once you're comfortable with the core app.
12. **`wsgi.py` + `deploy/DEPLOYMENT.md`** — how this all actually reaches a real server and phones in production.

---

## 15. Summary — The Mental Model

Think of this app as **one Flask process with a plugin per business area (a "Blueprint"), all sharing two foundations: a raw-SQL database layer (`database.py`) and a permissions layer (`security.py`).**

Every request follows the same shape: *URL → blueprint's route function → permission check → SQL query via `database.py` → Python dict → `render_template()` → a child template that extends `base.html` for the shared shell → HTML back to the browser.* Nothing more exotic than that — no ORM, no SPA framework, no background job queue (aside from one lightweight status poller for the Idli machine). Permissions are the one genuinely sophisticated system here: a role gives a baseline set of permission codes, and position/department/user-level overrides can add or (with priority) remove specific codes, checked fresh on almost every request.

Two things make this more than a plain CRUD app: it's a real installable PWA with offline order-taking (service worker + `localStorage` order queue, both defined inside `base.html`/`routes/main.py`), and it bridges into physical hardware — a Node-RED-fed machines dashboard and a fully proxied external microservice for the Electric Idli Machine, both kept cleanly isolated behind `routes/machines.py` and `eidli_client.py` so the rest of the app never has to know hardware is involved.
