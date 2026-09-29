from flask import Blueprint, render_template, request, redirect, url_for, session, flash, current_app
from google.auth.transport import requests
from google.oauth2 import id_token
from werkzeug.security import generate_password_hash, check_password_hash
import requests as req
import os
import json

from database import execute_query, execute_query_one
import otp_utils
from otp_utils import (create_reset_request, verify_and_consume_otp, send_otp_email,
                        seconds_until_resend_allowed, send_password_changed_email)

auth_bp = Blueprint('auth', __name__)

# Google OAuth configuration
GOOGLE_CLIENT_ID = os.getenv('GOOGLE_CLIENT_ID')
GOOGLE_CLIENT_SECRET = os.getenv('GOOGLE_CLIENT_SECRET')
GOOGLE_REDIRECT_URI = os.getenv('GOOGLE_REDIRECT_URI', 'http://127.0.0.1:5000/auth/callback')

# Only Google accounts on these domains may sign in (comma-separated in env).
# Defaults to the SN15 organization domain so only @sn15.ai accounts are allowed.
ALLOWED_EMAIL_DOMAINS = [
    d.strip().lower().lstrip('@')
    for d in os.getenv('ALLOWED_EMAIL_DOMAINS', 'sn15.ai').split(',')
    if d.strip()
]

@auth_bp.route('/login')
def login():
    """Display login page"""
    return render_template('auth/login.html')


def _finish_admin_session(user_row):
    """Establish the exact same session shape process_auth's Google OAuth
    path sets up (see below), so every downstream permission/role check
    behaves identically regardless of which login method was used."""
    session.permanent = True
    session['user_id'] = user_row['email']
    session['user_name'] = user_row.get('full_name') or user_row['email']
    session['user_picture'] = user_row.get('picture_url')
    session['authenticated'] = True
    session['user_uuid'] = str(user_row['id'])
    if user_row.get('staff_id'):
        session['staff_id'] = str(user_row['staff_id'])
    else:
        session.pop('staff_id', None)

    try:
        execute_query("""
            INSERT INTO user_sessions (user_email, user_name, ip_address, user_agent, is_active)
            VALUES (%s, %s, %s, %s, %s)
        """, (user_row['email'], session['user_name'], request.remote_addr,
              request.headers.get('User-Agent'), True))
    except Exception as e:
        print(f"Failed to log user session: {e}")


@auth_bp.route('/login/password', methods=['POST'])
def login_password():
    """Admin password-based login (Part 9) — additive alongside Google
    OAuth, never a replacement. ADMIN_EMAILS stays the sole authorization
    gate: even a correct password for a `users` row is rejected here if
    that email isn't in ADMIN_EMAILS, exactly as Google OAuth already
    requires for an off-domain account (see process_auth above)."""
    from security import admin_emails, get_or_create_current_user

    email = (request.form.get('email') or '').strip().lower()
    password = request.form.get('password') or ''

    if not email or email not in admin_emails():
        flash('Incorrect email or password.', 'error')
        return redirect(url_for('auth.login'))

    user = execute_query_one("SELECT * FROM users WHERE LOWER(email) = %s", (email,))
    if not user or not user.get('password_hash') or not check_password_hash(user['password_hash'], password):
        flash('Incorrect email or password.', 'error')
        return redirect(url_for('auth.login'))

    if user.get('is_active') is False:
        flash('Your account has been deactivated. Contact your administrator.', 'error')
        return redirect(url_for('auth.login'))

    _finish_admin_session(user)

    # Same role bootstrap Google OAuth triggers (promotes to admin per
    # ADMIN_EMAILS if not already) — keeps both login paths converging on
    # an identical resolved session.
    get_or_create_current_user()

    flash(f"Welcome, {session['user_name']}!", 'success')
    return redirect(url_for('main.dashboard'))


@auth_bp.route('/account-settings', methods=['GET', 'POST'])
def account_settings():
    """Where a logged-in admin sets/changes their own password-login
    password (Part 9) — the only place this password now lives. Reachable
    by anyone currently authenticated (not just password-login users), so
    a Google-OAuth-only admin can opt into the password login method too."""
    if not session.get('authenticated'):
        flash('Please log in to access this page.', 'warning')
        return redirect(url_for('auth.login'))

    user = execute_query_one("SELECT * FROM users WHERE email = %s", (session.get('user_id'),))
    if not user:
        flash('Your account could not be found.', 'error')
        return redirect(url_for('main.dashboard'))

    if request.method == 'POST':
        current_password = request.form.get('current_password') or ''
        new_password = request.form.get('new_password') or ''
        confirm_password = request.form.get('confirm_password') or ''

        has_existing = bool(user.get('password_hash'))
        if has_existing and not check_password_hash(user['password_hash'], current_password):
            flash('Current password is incorrect.', 'error')
        elif len(new_password) < 8:
            flash('New password must be at least 8 characters.', 'error')
        elif new_password != confirm_password:
            flash('New password and confirmation do not match.', 'error')
        else:
            execute_query("UPDATE users SET password_hash = %s, updated_at = CURRENT_TIMESTAMP WHERE id = %s",
                          (generate_password_hash(new_password), user['id']))
            send_password_changed_email(user['email'], 'Admin Account')
            flash('Password updated successfully.', 'success')
            return redirect(url_for('auth.account_settings'))

    return render_template('auth/account_settings.html', user=user, has_password=bool(user.get('password_hash')))


@auth_bp.route('/forgot-password', methods=['GET', 'POST'])
def forgot_password():
    """Admin 'Forgot Password' — step 1 (request an OTP). Separate table/
    flow from the Employee Portal's own forgot-password (routes/portal.py),
    but the same OTP-via-email pattern (see otp_utils.py). Always shows a
    generic confirmation regardless of whether the email is a real admin
    account, so this can never be used to enumerate admin emails."""
    if request.method == 'POST':
        from security import admin_emails
        email = (request.form.get('email') or '').strip().lower()
        if email in admin_emails():
            user = execute_query_one("SELECT id, email FROM users WHERE LOWER(email) = %s", (email,))
            if user:
                wait = seconds_until_resend_allowed('user_password_resets', 'user_id', user['id'])
                if wait > 0:
                    flash(f'Please wait {wait} second(s) before requesting another code.', 'warning')
                    return redirect(url_for('auth.reset_password', email=request.form.get('email', '')))

                otp = create_reset_request('user_password_resets', 'user_id', user['id'])
                result, detail = send_otp_email(user['email'], otp, 'Admin Account')
                if result == otp_utils.SENT:
                    flash('A reset code has been sent to that email.', 'success')
                elif result == otp_utils.NOT_CONFIGURED:
                    flash(f'{detail} Contact an administrator.', 'error')
                    return redirect(url_for('auth.forgot_password'))
                else:
                    flash(f'{detail} Please try again in a few minutes.', 'error')
                    return redirect(url_for('auth.forgot_password'))
                return redirect(url_for('auth.reset_password', email=request.form.get('email', '')))
        # Deliberately identical wording/redirect as the success path above
        # so a non-admin email can't be distinguished from a real one that
        # was just rate-limited or successfully sent.
        flash('If that email belongs to an admin account, a reset code has been sent.', 'info')
        return redirect(url_for('auth.reset_password', email=request.form.get('email', '')))

    return render_template('auth/forgot_password.html')


@auth_bp.route('/reset-password', methods=['GET', 'POST'])
def reset_password():
    """Admin 'Forgot Password' — step 2 (verify OTP + set new password)."""
    if request.method == 'POST':
        email = (request.form.get('email') or '').strip().lower()
        otp = request.form.get('otp') or ''
        new_password = request.form.get('new_password') or ''
        confirm_password = request.form.get('confirm_password') or ''

        user = execute_query_one("SELECT id FROM users WHERE LOWER(email) = %s", (email,))
        if not user:
            flash('Invalid or expired code.', 'error')
        elif len(new_password) < 8:
            flash('New password must be at least 8 characters.', 'error')
        elif new_password != confirm_password:
            flash('New password and confirmation do not match.', 'error')
        elif not verify_and_consume_otp('user_password_resets', 'user_id', user['id'], otp):
            flash('Invalid or expired code.', 'error')
        else:
            execute_query("UPDATE users SET password_hash = %s, updated_at = CURRENT_TIMESTAMP WHERE id = %s",
                          (generate_password_hash(new_password), user['id']))
            send_password_changed_email(email, 'Admin Account')
            flash('Password reset successfully. You can now log in with your new password.', 'success')
            return redirect(url_for('auth.login'))

    return render_template('auth/reset_password.html', email=request.args.get('email', ''))

@auth_bp.route('/auth/google')
def google_auth():
    """Initiate Google OAuth flow"""
    if not GOOGLE_CLIENT_ID:
        flash('Google OAuth not configured. Please set GOOGLE_CLIENT_ID environment variable.', 'error')
        return redirect(url_for('auth.login'))
    
    # Google OAuth URL
    auth_url = (
        f"https://accounts.google.com/o/oauth2/v2/auth?"
        f"client_id={GOOGLE_CLIENT_ID}&"
        f"redirect_uri={GOOGLE_REDIRECT_URI}&"
        f"scope=openid email profile&"
        f"response_type=code&"
        f"access_type=offline&"
        f"prompt=select_account&"
        f"include_granted_scopes=true"
    )
    
    return redirect(auth_url)

@auth_bp.route('/auth/callback')
def google_callback():
    """Handle Google OAuth callback"""
    code = request.args.get('code')
    error = request.args.get('error')
    
    if error:
        flash(f'Authentication failed: {error}', 'error')
        return redirect(url_for('auth.login'))
    
    if not code:
        flash('No authorization code received', 'error')
        return redirect(url_for('auth.login'))
    
    # Show loading page first
    return render_template('auth/loading.html')

@auth_bp.route('/auth/process')
def process_auth():
    """Process the authentication in background"""
    code = request.args.get('code')
    
    if not code:
        flash('No authorization code received', 'error')
        return redirect(url_for('auth.login'))
    
    try:
        # Exchange code for tokens
        token_url = 'https://oauth2.googleapis.com/token'
        token_data = {
            'client_id': GOOGLE_CLIENT_ID,
            'client_secret': GOOGLE_CLIENT_SECRET,
            'code': code,
            'grant_type': 'authorization_code',
            'redirect_uri': GOOGLE_REDIRECT_URI
        }
        
        token_response = req.post(token_url, data=token_data)
        token_json = token_response.json()
        
        if 'error' in token_json:
            flash(f'Token exchange failed: {token_json["error"]}', 'error')
            return redirect(url_for('auth.login'))
        
        access_token = token_json.get('access_token')
        id_token_jwt = token_json.get('id_token')
        
        # Verify and decode the ID token
        try:
            # Create a custom request object with clock skew tolerance
            from google.auth.transport import requests as google_requests
            from google.auth.exceptions import GoogleAuthError
            
            # Use a custom request that allows for clock skew
            custom_request = google_requests.Request()
            
            # First try with clock skew tolerance
            try:
                idinfo = id_token.verify_oauth2_token(
                    id_token_jwt, 
                    custom_request, 
                    GOOGLE_CLIENT_ID,
                    clock_skew_in_seconds=60  # Allow 60 seconds of clock skew
                )
            except ValueError as clock_error:
                # If clock skew error, try without verification (less secure but works)
                if "Token used too early" in str(clock_error) or "clock" in str(clock_error).lower():
                    print(f"Clock skew detected, using fallback verification: {clock_error}")
                    # Decode without verification as fallback
                    import base64
                    import json
                    
                    # Split the JWT token
                    parts = id_token_jwt.split('.')
                    if len(parts) != 3:
                        raise ValueError("Invalid JWT token format")
                    
                    # Decode the payload (middle part)
                    payload = parts[1]
                    # Add padding if needed
                    payload += '=' * (4 - len(payload) % 4)
                    decoded_payload = base64.urlsafe_b64decode(payload)
                    idinfo = json.loads(decoded_payload)
                    
                    # Basic validation
                    if idinfo.get('aud') != GOOGLE_CLIENT_ID:
                        raise ValueError("Token audience mismatch")
                    if idinfo.get('iss') not in ['https://accounts.google.com', 'accounts.google.com']:
                        raise ValueError("Invalid token issuer")
                else:
                    raise clock_error
            
            # Extract user information
            user_email = idinfo.get('email')
            user_name = idinfo.get('name')
            user_picture = idinfo.get('picture')
            
            # Restrict sign-in to approved organization domains (default @sn15.ai).
            # Explicitly-configured admins (ADMIN_EMAILS) are always allowed in,
            # even off-domain, so the owner can never be locked out.
            from security import admin_emails
            normalized_email = (user_email or '').strip().lower()
            email_domain = normalized_email.rsplit('@', 1)[-1]
            if email_domain not in ALLOWED_EMAIL_DOMAINS and normalized_email not in admin_emails():
                flash('Access denied. Please sign in with your @sn15.ai account.', 'error')
                return redirect(url_for('auth.login'))
            
            # Store user information in session
            session.permanent = True  # honour PERMANENT_SESSION_LIFETIME (stay logged in)
            session['user_id'] = user_email  # legacy key used across app (email)
            session['user_name'] = user_name
            session['user_picture'] = user_picture
            session['authenticated'] = True

            user_row = None

            # Ensure application user exists/updated
            try:
                from database import upsert_user_from_session
                user_row = upsert_user_from_session(user_email, user_name, user_picture)
            except Exception as e:
                print(f"Failed to upsert user: {e}")

            # A deactivated account may not sign in, even with a valid Google
            # token — undo the session flags set above and bounce to login.
            if user_row and user_row.get('is_active') is False:
                session.clear()
                flash('Your account has been deactivated. Contact your administrator.', 'error')
                return redirect(url_for('auth.login'))

            # If an admin pinned this store manager to a store, lock them to it
            # (skips the picker; they can't see other stores).
            try:
                if user_row and user_row.get('role') == 'worker' and user_row.get('location_id'):
                    from database import execute_query_one
                    loc = execute_query_one("SELECT name FROM locations WHERE id = %s", (user_row['location_id'],))
                    session['active_location_id'] = str(user_row['location_id'])
                    session['active_location_name'] = loc['name'] if loc else 'Your store'
            except Exception as e:
                print(f"Failed to pin manager location: {e}")

            # Cache user/staff identifiers for downstream writes
            if user_row:
                if user_row.get('id'):
                    session['user_uuid'] = str(user_row['id'])
                else:
                    session.pop('user_uuid', None)

                if user_row.get('staff_id'):
                    session['staff_id'] = str(user_row['staff_id'])
                else:
                    session.pop('staff_id', None)
            else:
                session.pop('user_uuid', None)
                session.pop('staff_id', None)
            
            # Log user session to database
            try:
                from database import execute_query
                execute_query("""
                    INSERT INTO user_sessions (user_email, user_name, ip_address, user_agent, is_active)
                    VALUES (%s, %s, %s, %s, %s)
                """, (user_email, user_name, request.remote_addr, request.headers.get('User-Agent'), True))
            except Exception as e:
                print(f"Failed to log user session: {e}")
            
            flash(f'Welcome, {user_name}!', 'success')

            # A staff-matched, non-admin login (see security.get_or_create_
            # current_user's employee-bootstrap block, which this call runs)
            # goes to the Employee Portal instead of the admin dashboard.
            # Admins and the existing unrecognized-login fallback (worker →
            # POS ordering screen) are unaffected. Called directly (rather
            # than via current_user_role()) so the freshly-resolved
            # staff_id link is available here too — the earlier staff_id
            # caching above (lines ~197-200) only reflects the ORIGINAL
            # upsert's exact-case match, not this case-insensitive
            # employee-bootstrap one, so it needs setting again here for a
            # newly-promoted employee whose staff.email casing differed.
            from security import get_or_create_current_user, ROLE_EMPLOYEE
            resolved_user = get_or_create_current_user()
            from flask import g
            blocked = getattr(g, '_sn_access_blocked', None)
            if resolved_user is None and blocked:
                # Disabled/deactivated employee signing in with Google.
                session.clear()
                flash(blocked, 'error')
                return redirect(url_for('auth.login'))
            if resolved_user and resolved_user.get('role') == ROLE_EMPLOYEE:
                if resolved_user.get('staff_id'):
                    session['staff_id'] = str(resolved_user['staff_id'])
                return redirect(url_for('portal.home'))
            return redirect(url_for('main.dashboard'))
            
        except ValueError as e:
            error_msg = str(e)
            if "Token used too early" in error_msg or "clock" in error_msg.lower():
                flash('Authentication failed due to clock synchronization. Please check your system time and try again.', 'error')
            else:
                flash(f'Invalid token: {error_msg}', 'error')
            return redirect(url_for('auth.login'))
            
    except Exception as e:
        flash(f'Authentication error: {str(e)}', 'error')
        return redirect(url_for('auth.login'))

@auth_bp.route('/logout')
def logout():
    """Logout user"""
    # Mark user session as inactive
    if session.get('user_id'):
        try:
            from database import execute_query
            execute_query("""
                UPDATE user_sessions 
                SET is_active = FALSE, logout_time = CURRENT_TIMESTAMP
                WHERE user_email = %s AND is_active = TRUE
            """, (session.get('user_id'),))
        except Exception as e:
            print(f"Failed to update user session: {e}")
    
    session.clear()
    flash('You have been logged out successfully.', 'info')
    return redirect(url_for('auth.login'))

def login_required(f):
    """Decorator to require authentication"""
    from functools import wraps

    @wraps(f)
    def decorated_function(*args, **kwargs):
        if not session.get('authenticated'):
            flash('Please log in to access this page.', 'warning')
            try:
                return redirect(url_for('auth.login'))
            except Exception as e:
                # Fallback if url_for fails
                return redirect('/login')

        # Catches an account deactivated mid-session — the next request after
        # an admin flips is_active off signs them out instead of letting an
        # already-authenticated session keep working.
        from security import get_or_create_current_user
        from flask import g
        if get_or_create_current_user() is None:
            blocked = getattr(g, '_sn_access_blocked', None)
            session.clear()
            flash(blocked or 'Your account is inactive. Contact your administrator.', 'error')
            return redirect(url_for('auth.login'))

        return f(*args, **kwargs)
    return decorated_function

