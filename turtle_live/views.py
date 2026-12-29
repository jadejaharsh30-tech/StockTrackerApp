"""
Routes for Turtle Live.

  /live/                     Live ATH Scanner (login); /live/s/<token> read-only
  /live/radar                Exit Radar (login); /live/s/<token>/radar read-only
  /live/stock/<symbol>       Stock Detail (login, with a search box);
                             /live/s/<token>/stock/<symbol> read-only, no search, and only
                             for stocks whose page the jobs have already built
  /live/funds                Fund Review (also /live/s/<token>/funds), see fund_review_views.py
  /live/mastersheet/         the PMS Mastersheet project (admin account; shared link by password), see mastersheet.py
  /live/how                  How it works (also /live/s/<token>/how)
  /live/settings             sharing, scheduler key, the automatic jobs and their logs (admin account, access.py)
  /live/api/...              page state (login); manual runs, settings (admin account)
  /live/cron/<job>           the schedule: tick (everything), or scan|morning|radar|profit

Everything runs on its own: jobs.tick() starts whatever is due, and is called
by the schedule (GitHub Actions, every 15 minutes) and by every page view and
poll, so an open page keeps things moving even if the schedule stalls (GitHub
pauses schedules in a repository with no commits for 60 days).
"""
from flask import abort, jsonify, redirect, render_template, request, url_for
from flask_login import current_user, login_required

from . import baselines, bp, card, clock, engine, fund_review, jobs, mastersheet, radar
from .access import admin_required, is_admin
from .db import ensure_tables, get_db
from .settings import (CRON_KEY, OWNER, SHARE_TOKEN, get_or_create_secret, get_setting,
                       regenerate_secret, secret_matches, set_setting)


def _tabs(public, token=None):
    """Links for the tab bar. The read-only view has no stock search and no settings."""
    if public:
        return {'scanner': url_for('live.public_scanner', token=token),
                'radar': url_for('live.public_radar', token=token),
                'funds': url_for('live.public_fund_review', token=token),
                'sheet': None if mastersheet.share_problem() else url_for('live.public_mastersheet', token=token),
                'how': url_for('live.public_how', token=token)}
    return {'scanner': url_for('live.scanner'), 'radar': url_for('live.radar_page'),
            'stock': url_for('live.stock_page'), 'funds': url_for('live.fund_review'),
            'sheet': url_for('live.mastersheet') if mastersheet.is_admin() and not mastersheet.problem() else None,
            'how': url_for('live.how'), 'settings': url_for('live.settings_page') if is_admin() else None}


def _tick():
    """Every view and poll nudges the clock; a failure here must never break the page."""
    try:
        jobs.tick('view')
    except Exception:
        import logging
        logging.getLogger(__name__).exception('Turtle Live tick failed')


def _owner_and_secrets():
    """The first logged-in viewer claims the scan; secrets are created on first use."""
    conn = get_db()
    try:
        ensure_tables(conn)
        if not get_setting(conn, OWNER):
            set_setting(conn, OWNER, str(current_user.id))
        return get_or_create_secret(conn, SHARE_TOKEN), get_or_create_secret(conn, CRON_KEY)
    finally:
        conn.close()


def _check_token(token):
    conn = get_db()
    try:
        if not secret_matches(conn, SHARE_TOKEN, token):
            abort(404)
    finally:
        conn.close()


@bp.route('/')
@login_required
def scanner():
    # The first logged-in user to open the page owns the scheduled scan until
    # someone takes it over from the settings panel.
    _owner_and_secrets()
    _tick()
    return render_template(
        'live/scanner.html', state=engine.state(public=False), public=False,
        state_url=url_for('live.api_state'), active_page='live', tabs=_tabs(False), tab='scanner',
        stock_base=url_for('live.stock_page'))


@bp.route('/s/<token>')
def public_scanner(token):
    _check_token(token)
    _tick()
    return render_template(
        'live/scanner.html', state=engine.state(public=True), public=True,
        state_url=url_for('live.public_state', token=token), embed_mode=True,
        tabs=_tabs(True, token), tab='scanner', stock_base=url_for('live.public_stock', token=token))


@bp.route('/api/state')
@login_required
def api_state():
    _tick()
    return jsonify(engine.state(public=False))


@bp.route('/s/<token>/api/state')
def public_state(token):
    _check_token(token)
    _tick()
    return jsonify(engine.state(public=True))


@bp.route('/api/run', methods=['POST'])
@admin_required
def api_run():
    run_id, reason = engine.try_start('manual', force=True)
    if run_id:
        return jsonify({'success': True, 'run_id': run_id})
    return jsonify({'success': False, 'error': f'Not started: {reason}.'})


@bp.route('/api/settings/<action>', methods=['POST'])
@admin_required
def api_settings(action):
    conn = get_db()
    try:
        if action == 'share-token':
            token = regenerate_secret(conn, SHARE_TOKEN)
            return jsonify({'success': True, 'path': url_for('live.public_scanner', token=token)})
        if action == 'cron-key':
            return jsonify({'success': True, 'key': regenerate_secret(conn, CRON_KEY)})
        if action == 'owner':
            set_setting(conn, OWNER, str(current_user.id))
            return jsonify({'success': True})
    finally:
        conn.close()
    abort(404)


@bp.route('/api/morning', methods=['POST'])
@admin_required
def api_morning():
    started = baselines.start_morning_job('manual')
    return jsonify({'success': started,
                    'error': None if started else 'The morning job is already running.'})


@bp.route('/cron/<job>', methods=['POST'])
def cron(job):
    """Called by the GitHub Actions schedule with the scheduler key."""
    presented = request.headers.get('X-Live-Key') or request.args.get('key')
    conn = get_db()
    try:
        if not secret_matches(conn, CRON_KEY, presented):
            abort(403)
        if job not in ('tick', 'scan', 'morning', 'radar', 'profit'):
            abort(404)
        set_setting(conn, f'last_cron_{job}', clock.fmt(clock.now_ist()))
    finally:
        conn.close()

    if job == 'tick':
        return jsonify(jobs.tick('schedule')), 202
    if job == 'profit':
        return jsonify({'started': jobs.start_profit_job('schedule')}), 202

    if job in ('scan', 'radar'):
        module = engine if job == 'scan' else radar
        run_id, reason = module.try_start('schedule', force=request.args.get('force') == '1')
        return jsonify({'started': bool(run_id), 'run_id': run_id, 'reason': reason}), 202
    started = baselines.start_morning_job('schedule')
    return jsonify({'started': started}), 202


# ------------------------------------------------------------------ Exit Radar

@bp.route('/radar')
@login_required
def radar_page():
    _owner_and_secrets()
    _tick()
    return render_template(
        'live/radar.html', state=radar.state(public=False), public=False, can_edit=is_admin(),
        state_url=url_for('live.radar_state'),
        active_page='live', tabs=_tabs(False), tab='radar', stock_base=url_for('live.stock_page'))


@bp.route('/s/<token>/radar')
def public_radar(token):
    _check_token(token)
    _tick()
    return render_template(
        'live/radar.html', state=radar.state(public=True), public=True, can_edit=False,
        state_url=url_for('live.public_radar_state', token=token), embed_mode=True,
        tabs=_tabs(True, token), tab='radar', stock_base=url_for('live.public_stock', token=token))


@bp.route('/radar/api/state')
@login_required
def radar_state():
    _tick()
    return jsonify(radar.state(public=False))


@bp.route('/s/<token>/radar/api/state')
def public_radar_state(token):
    _check_token(token)
    _tick()
    return jsonify(radar.state(public=True))


@bp.route('/radar/api/run', methods=['POST'])
@admin_required
def radar_run():
    run_id, reason = radar.try_start('manual', force=True)
    if run_id:
        return jsonify({'success': True, 'run_id': run_id})
    return jsonify({'success': False, 'error': f'Not started: {reason}.'})


@bp.route('/radar/api/override', methods=['POST'])
@admin_required
def radar_override():
    data = request.get_json(silent=True) or {}
    symbol = (data.get('symbol') or '').strip().upper()
    if not symbol:
        return jsonify({'success': False, 'error': 'No symbol.'})
    conn = get_db()
    try:
        error = radar.set_override(conn, symbol, data.get('field'), data.get('value'),
                                   getattr(current_user, 'username', None))
    finally:
        conn.close()
    return jsonify({'success': error is None, 'error': error})


# ------------------------------------------------------------------ Stock detail

def _universe():
    conn = get_db()
    try:
        ensure_tables(conn)
        return card.universe(conn)
    finally:
        conn.close()


def _fund_lists():
    from .lists import FUNDS, get_fund_holdings
    conn = get_db()
    try:
        holdings = get_fund_holdings(conn)
    finally:
        conn.close()
    return [{'code': code, 'name': name,
             'symbols': [h['symbol'] for h in holdings.get(code, []) if h['kind'] != 'cash']}
            for code, name in FUNDS]


@bp.route('/stock', defaults={'symbol': None})
@bp.route('/stock/<symbol>')
@login_required
def stock_page(symbol):
    sym = card.normalise_symbol(symbol) if symbol else None
    if symbol and sym and sym != symbol:            # titan -> TITAN, keeps one URL per stock
        return redirect(url_for('live.stock_page', symbol=sym))
    _owner_and_secrets()
    return render_template(
        'live/stock.html', symbol=sym, bad_symbol=bool(symbol and not sym), public=False,
        api_url=url_for('live.stock_api', symbol=sym) if sym else None,
        stock_base=url_for('live.stock_page'), known=sorted(_universe()), fund_lists=_fund_lists(),
        active_page='live', tabs=_tabs(False), tab='stock')


@bp.route('/s/<token>/stock', defaults={'symbol': None})
@bp.route('/s/<token>/stock/<symbol>')
def public_stock(token, symbol):
    """Read-only: no search, only stocks on the lists, only pages already built."""
    _check_token(token)
    sym = card.normalise_symbol(symbol) if symbol else None
    if not sym:
        return redirect(url_for('live.public_scanner', token=token))
    if sym != symbol:
        return redirect(url_for('live.public_stock', token=token, symbol=sym))
    listed = sym in _universe()
    return render_template(
        'live/stock.html', symbol=sym, bad_symbol=False, not_listed=not listed, public=True,
        api_url=url_for('live.public_stock_api', token=token, symbol=sym) if listed else None,
        stock_base=None, known=[], fund_lists=[], embed_mode=True,
        tabs=_tabs(True, token), tab=None), (200 if listed else 404)


@bp.route('/stock/api/<symbol>')
@login_required
def stock_api(symbol):
    sym = card.normalise_symbol(symbol)
    if not sym:
        return jsonify({'error': 'Not a valid NSE symbol.'}), 400
    return jsonify(card.get_card(sym, refresh=request.args.get('refresh') == '1'))


@bp.route('/s/<token>/stock/api/<symbol>')
def public_stock_api(token, symbol):
    _check_token(token)
    sym = card.normalise_symbol(symbol)
    if not sym or sym not in _universe():
        return jsonify({'error': 'This link covers Profit Manager stocks and fund holdings only.'}), 404
    return jsonify(card.get_card(sym, public=True))


# ------------------------------------------------------------------ How it works, Settings

@bp.route('/how')
@login_required
def how():
    return render_template('live/how.html', public=False, can_edit=is_admin(), active_page='live', tabs=_tabs(False), tab='how')


@bp.route('/s/<token>/how')
def public_how(token):
    _check_token(token)
    return render_template('live/how.html', public=True, can_edit=False, embed_mode=True, tabs=_tabs(True, token), tab='how')


@bp.route('/settings')
@admin_required
def settings_page():
    share, cron_key = _owner_and_secrets()
    conn = get_db()
    try:
        from .lists import list_status
        info = {
            'jobs': jobs.status(conn),
            'cards': card.storage(conn),
            'funds': fund_review.status(conn),
            'lists': list_status(conn),
            'schedule': {job: get_setting(conn, f'last_cron_{job}')
                         for job in ('tick', 'scan', 'morning', 'radar', 'profit')},
        }
    finally:
        conn.close()
    scan, rad = engine.state(public=False), radar.state(public=False)
    return render_template(
        'live/settings.html', public=False, active_page='live', tabs=_tabs(False), tab='settings',
        scan=scan, rad=rad, info=info, sheet=mastersheet.status(), share_path=url_for('live.public_scanner', token=share),
        cron_key=cron_key, tick_path=url_for('live.cron', job='tick'),
        lists_url=url_for('live.lists_page'))


@bp.route('/api/jobs')
@admin_required
def api_jobs():
    """Settings page: which jobs are running now."""
    conn = get_db()
    try:
        return jsonify(jobs.running(conn))
    finally:
        conn.close()


@bp.route('/api/job/<job>', methods=['POST'])
@admin_required
def api_job(job):
    """Settings page: run an automatic job now."""
    if job == 'scan':
        run_id, reason = engine.try_start('manual', force=True)
        ok, msg = bool(run_id), reason
    elif job == 'radar':
        run_id, reason = radar.try_start('manual', force=True)
        ok, msg = bool(run_id), reason
    elif job == 'morning':
        ok, msg = baselines.start_morning_job('manual'), 'the morning job is already running'
    elif job == 'profit':
        ok, msg = jobs.start_profit_job('manual'), 'a profit refresh is already running'
    elif job == 'cards':
        ok, msg = jobs.start_cards(), 'stock pages are already being built'
    elif job == 'funds':
        from . import fund_review
        ok, msg = fund_review.start_auto('manual', force_sync=True), 'a sheet sync is already running'
    else:
        abort(404)
    return jsonify({'success': ok, 'error': None if ok else f'Not started: {msg}.'})
