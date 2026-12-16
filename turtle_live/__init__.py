"""
Turtle Live: the Live ATH Scanner, Exit Radar and the fund / F&O lists they read.

Self-contained on purpose. It is registered on the main app as the `live`
blueprint under /live, but owns its own routes, templates (templates/live/) and
tables, and reaches the rest of the app only through the shared tracker.db. That
keeps the option open to run it as a separate web app later without a rewrite.

    from turtle_live import bp, ensure_tables
    ensure_tables()
    app.register_blueprint(bp)
"""
from flask import Blueprint

bp = Blueprint('live', __name__, url_prefix='/live')

from .db import ensure_tables  # noqa: E402
from . import lists  # noqa: E402,F401  (registers routes on bp)

__all__ = ['bp', 'ensure_tables']
