"""
Turtle Live: the Live ATH Scanner, Exit Radar and the fund / F&O lists they read.

Self-contained on purpose. It is registered on the main app as the `live`
blueprint under /live, but owns its own routes, templates (templates/live/) and
tables. From the rest of the app it imports only scanner_engine (the detection
and analysis the EOD scanner uses, so the two scanners can't drift) and
trade_rules; everything else goes through the shared tracker.db. That keeps the
option open to run it as a separate web app later without a rewrite.

    from turtle_live import bp, ensure_tables
    ensure_tables()
    app.register_blueprint(bp)
"""
from flask import Blueprint

bp = Blueprint('live', __name__, url_prefix='/live')

from .db import ensure_tables  # noqa: E402
from . import lists, views, fund_review_views, mastersheet  # noqa: E402,F401  (register routes on bp)

__all__ = ['bp', 'ensure_tables']
