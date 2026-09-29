"""Shared Flask extension instances that need to be importable from route
modules without triggering a circular import on app.py's create_app(). Just
Flask-Mail for now (OTP forgot-password emails — see otp_utils.py)."""
from flask_mail import Mail

mail = Mail()

