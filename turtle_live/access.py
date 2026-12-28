"""
Who may change what every account shares in Turtle Live: Live Settings, the
Fund & F&O lists, Exit Radar overrides and Fund Review. Sign-up is open, so
being logged in isn't enough.

The admin is the account named in ADMIN_ACCOUNT in the PMS Mastersheet project's
config.py, matched exactly. Where that project isn't installed, or names nobody,
it is the account whose Profit Manager list is scanned (Live → Settings), so
nobody is locked out before it is set up. The mastersheet itself is stricter: it
opens only for ADMIN_ACCOUNT.
"""
import functools

from flask import flash, jsonify, redirect, request, url_for
from flask_login import current_user, login_required

from .db import get_db
from .settings import owner_user_id

REFUSED = 'Only the admin account can open or change this.'


def is_admin():
    if not current_user.is_authenticated:
        return False
    from .mastersheet import admin_account
    name = admin_account()
    if name:
        return current_user.username == name
    conn = get_db()
    try:
        return str(owner_user_id(conn)) == str(current_user.id)
    finally:
        conn.close()


def admin_required(view):
    @functools.wraps(view)
    def wrapped(*args, **kwargs):
        if not is_admin():
            if request.method == 'GET' and '/api/' not in request.path:
                flash(REFUSED, 'danger')
                return redirect(url_for('live.scanner'))
            return jsonify({'success': False, 'error': REFUSED}), 403
        return view(*args, **kwargs)
    return login_required(wrapped)
