"""Mints a signed Flask session cookie for a given user email, without going
through the real login (magic-link/OTP) flow — the same technique used
throughout this project's own manual verification scripts. Prints a single
JSON line: {"name": "<cookie name>", "value": "<signed cookie value>"}.

Usage: python mint_session.py <email> [active_location_id]

active_location_id mirrors what main.select_location writes into the
session when a store-manager-scoped (role='worker') user picks a store —
without it, a brand-new worker test user with no assigned location gets
redirected to /select-location by the app's own _require_store_selection
hook before ever reaching Payroll, which isn't what most Payroll specs
want to exercise.

The app itself is never started by this script (no server needed just to
sign a cookie) — it only needs the app's SECRET_KEY, which create_app()
loads the same way whether or not a server is running.
"""
import sys
import os
import json

POS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', '..', 'pos')
sys.path.insert(0, POS_DIR)
# app.py's load_dotenv('.env') resolves against the process cwd, not this
# file's location — chdir first so DATABASE_URL etc. are found regardless
# of where this script was invoked from.
os.chdir(POS_DIR)

import app as appmod
from flask.sessions import SecureCookieSessionInterface


def mint(email, active_location_id=None):
    flask_app = appmod.create_app()
    interface = SecureCookieSessionInterface()
    serializer = interface.get_signing_serializer(flask_app)
    session_dict = {'authenticated': True, 'user_id': email}
    if active_location_id:
        session_dict['active_location_id'] = active_location_id
    cookie_value = serializer.dumps(session_dict)
    cookie_name = flask_app.config.get('SESSION_COOKIE_NAME', 'session')
    return cookie_name, cookie_value


if __name__ == '__main__':
    if len(sys.argv) not in (2, 3):
        print('Usage: python mint_session.py <email> [active_location_id]', file=sys.stderr)
        sys.exit(1)
    name, value = mint(sys.argv[1], sys.argv[2] if len(sys.argv) == 3 else None)
    print(json.dumps({'name': name, 'value': value}))
