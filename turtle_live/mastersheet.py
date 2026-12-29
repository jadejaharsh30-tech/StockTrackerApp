"""
The PMS Mastersheet, a separate Flask project, served inside Turtle Live.

  /live/mastersheet/             full access, for the admin account only
  /live/s/<token>/mastersheet/   the shared link: asks for the project's viewer
                                 password, and never gives more than viewing

The project stays in its own folder and private repository, unchanged: this
file imports it, hands it each request and sends back its answer. Its code,
pms.db and local_settings.py must never be copied into this (public) repo.

Its folder is, in order: PMS_MASTERSHEET_DIR; the path written in a
`.mastersheet_path` file next to app.py; `pms_mastersheet` beside this app's
folder. Without one, or without its pms.db, the tab simply isn't there.

Who has full access is set in the project itself: ADMIN_ACCOUNT in its config.py
(or local_settings.py), the exact username in this app. Sign-up is open here, so
the comparison is exact, and with no ADMIN_ACCOUNT nobody gets in.
"""
import hashlib
import importlib
import logging
import os
import re
import sqlite3
import sys

from flask import Response, abort, current_app, redirect, request, url_for
from flask.sessions import SecureCookieSessionInterface
from flask_login import current_user, login_required

from . import bp
from .lists import FUNDS, get_fund_holdings

logger = logging.getLogger(__name__)

APP_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ROLE = 'live.mastersheet_role'                      # set on each request handed over: 'editor' | 'viewer'
METHODS = ['GET', 'HEAD', 'POST']
_loaded = {'app': None, 'config': None, 'db': None, 'folder': None, 'error': None}


# ------------------------------------------------------------------ loading the project

def folder():
    path = os.environ.get('PMS_MASTERSHEET_DIR', '').strip()
    if not path:
        try:
            with open(os.path.join(APP_DIR, '.mastersheet_path'), encoding='utf-8-sig') as f:
                path = f.read().strip().strip('"')
        except OSError:
            path = ''
    return os.path.abspath(path or os.path.join(os.path.dirname(APP_DIR), 'pms_mastersheet'))


def load():
    """
    Import the project once, at startup. Its modules have plain names (app, db,
    config...) that would clash with this app's own `app`, so they are imported
    with those names set aside and then taken out of sys.modules again; they
    keep working through the references they hold to each other.
    """
    where = folder()
    _loaded.update(app=None, config=None, db=None, folder=where, error=None)
    if not os.path.isfile(os.path.join(where, 'app.py')):
        _loaded['error'] = f'not found at {where}'
        return
    names = {f[:-3] for f in os.listdir(where) if f.endswith('.py')} | {'local_settings'}
    aside = {n: sys.modules.pop(n) for n in names if n in sys.modules}
    sys.path.insert(0, where)
    importlib.invalidate_caches()
    try:
        inner = importlib.import_module('app').app
        inner.session_interface = _Session()
        inner.config.update(SESSION_COOKIE_NAME='mastersheet_session', SESSION_COOKIE_SAMESITE='Lax')
        _loaded.update(app=inner, config=sys.modules['config'], db=sys.modules['db'])
    except Exception as e:
        logger.exception('PMS Mastersheet could not be loaded from %s', where)
        _loaded['error'] = f'could not be loaded: {e}'
    finally:
        sys.path.remove(where)
        for n in names:
            sys.modules.pop(n, None)
        sys.modules.update(aside)


def problem():
    """Why the mastersheet can't be shown, or None."""
    if _loaded['error']:
        return _loaded['error']
    if not _loaded['app']:
        return 'not loaded'
    if not os.path.isfile(_loaded['db'].DB_PATH):
        return f"its database is missing ({_loaded['db'].DB_PATH})"
    return None


def admin_account():
    return getattr(_loaded['config'], 'ADMIN_ACCOUNT', None) or None


def is_admin():
    name = admin_account()
    return bool(name and current_user.is_authenticated and current_user.username == name)


def share_problem():
    """Why the shared link can't offer it, or None: the passwords in the project's config.py are public defaults."""
    if problem():
        return problem()
    cfg = _loaded['config']
    if cfg.VIEWER_PASSWORD in ('', 'viewer') or cfg.EDITOR_PASSWORD in ('', 'editor'):
        return 'set VIEWER_PASSWORD and EDITOR_PASSWORD in its local_settings.py first'
    return None


def status():
    """For the Settings page."""
    return {'problem': problem(), 'admin': admin_account(), 'share_problem': share_problem()}


# ------------------------------------------------------------------ handing requests over

class _Session(SecureCookieSessionInterface):
    """
    The project's own sign-in, decided here instead: the admin account is
    already signed in as editor, and nobody on the shared link is ever more
    than a viewer, whichever password they typed. One cookie per address, so
    the two never mix.
    """

    def get_cookie_path(self, app):
        return request.script_root or '/'

    def open_session(self, app, req):
        s = super().open_session(app, req)
        if s is None:
            return s
        role, name = req.environ.get(ROLE, ('viewer', None))
        if role == 'editor':
            if (s.get('role'), s.get('name')) != ('editor', name):
                s['role'], s['name'] = 'editor', name
        elif s.get('role') == 'editor':
            s['role'] = 'viewer'
        return s


def _hand_over(prefix, role, home, name=None):
    """Run the current request through the project, mounted at `prefix`."""
    inner = _loaded['app']
    if not inner.config.get('LIVE_KEY_SET'):
        # Never the project's own default key: that one is in its code.
        inner.secret_key = hashlib.sha256(f'mastersheet:{current_app.secret_key}'.encode()).hexdigest()
        inner.config['LIVE_KEY_SET'] = True
    env = {k: v for k, v in request.environ.items() if not k.startswith(('werkzeug.', 'flask.'))}
    root = request.script_root + prefix
    env['SCRIPT_NAME'] = root
    env['PATH_INFO'] = request.environ['PATH_INFO'][len(prefix):] or '/'
    env[ROLE] = (role, name)
    resp = Response.from_app(inner.wsgi_app, env)

    # The project returns to addresses like /fund/WM after signing in; keep them under the prefix.
    loc = resp.headers.get('Location')
    if loc and loc.startswith('/') and not loc.startswith(root + '/'):
        resp.headers['Location'] = root + '/' if loc.startswith('//') else root + loc
    if resp.mimetype == 'text/html':
        back = f'<a class="signout" href="{home}">⚡ Live</a>'
        html = resp.get_data(as_text=True)
        # Signing out means nothing to the admin (they are signed in here), so the link leads back instead.
        out = re.sub(r'<a class="signout"[^>]*>Sign out</a>',
                     lambda m: back if role == 'editor' else back + m.group(0), html, count=1)
        resp.set_data(out)
    return resp


@bp.route('/mastersheet')
def mastersheet_home():
    return redirect(url_for('live.mastersheet'))


@bp.route('/mastersheet/', defaults={'path': ''}, methods=METHODS)
@bp.route('/mastersheet/<path:path>', methods=METHODS)
@login_required
def mastersheet(path):
    if not is_admin():
        abort(403, 'The PMS Mastersheet opens for its admin account only. Use the shared link instead.')
    if problem():
        abort(404, f'PMS Mastersheet: {problem()}')
    return _hand_over('/live/mastersheet', 'editor', url_for('live.scanner'), current_user.username)


@bp.route('/s/<token>/mastersheet')
def public_mastersheet_home(token):
    return redirect(url_for('live.public_mastersheet', token=token))


@bp.route('/s/<token>/mastersheet/', defaults={'path': ''}, methods=METHODS)
@bp.route('/s/<token>/mastersheet/<path:path>', methods=METHODS)
def public_mastersheet(token, path):
    from .views import _check_token
    _check_token(token)
    if share_problem():
        abort(404)
    return _hand_over(f'/live/s/{token}/mastersheet', 'viewer', url_for('live.public_scanner', token=token))


# ------------------------------------------------------------------ do the two fund lists agree?

def open_positions():
    """{'WM': {symbol: its Yahoo ticker without the exchange}, ...} for the mastersheet's open trades."""
    uri = 'file:' + _loaded['db'].DB_PATH.replace('\\', '/').replace('?', '%3f').replace('#', '%23') + '?mode=ro'
    conn = sqlite3.connect(uri, uri=True, timeout=5)
    try:
        out = {code: {} for code, _ in FUNDS}
        for fund, symbol, ticker in conn.execute("SELECT fund, symbol, yf_ticker FROM trades WHERE status = 'OPEN'"):
            out.setdefault(fund, {})[symbol.strip().upper()] = (ticker or '').split('.')[0].strip().upper()
        return out
    finally:
        conn.close()


def fund_differences(conn):
    """
    Where the uploaded fund holdings and the mastersheet's open trades differ:
    [{'code', 'name', 'live_only', 'sheet_only'}], only the funds that do. Cash
    isn't compared (the mastersheet has none). None when there is nothing to
    compare: no mastersheet here, or no holdings uploaded.
    """
    if problem():
        return None
    holdings = get_fund_holdings(conn)
    if not any(holdings.values()):
        return None
    try:
        sheet = open_positions()
    except sqlite3.Error as e:
        logger.warning('PMS Mastersheet: open trades unreadable: %s', e)
        return None
    out = []
    for code, name in FUNDS:
        live = {h['symbol'] for h in holdings.get(code, []) if h['kind'] != 'cash'}
        trades = sheet.get(code, {})
        known = set(trades) | set(trades.values())
        live_only = sorted(live - known)
        sheet_only = sorted(s for s, ticker in trades.items() if s not in live and ticker not in live)
        if live_only or sheet_only:
            out.append({'code': code, 'name': name, 'live_only': live_only, 'sheet_only': sheet_only})
    return out


@bp.app_context_processor
def _inject_mastersheet():
    """The menu entry and the fund-list warning on logged-in pages, for the admin account only."""
    try:
        if not current_user.is_authenticated or not is_admin() or problem():
            return {}
        from .db import get_db
        conn = get_db()
        try:
            return {'mastersheet_url': url_for('live.mastersheet'), 'fund_differences': fund_differences(conn)}
        finally:
            conn.close()
    except Exception:
        logger.exception('PMS Mastersheet: menu entry skipped')
        return {}     # never break a page over it


load()
