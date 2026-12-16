"""
Routes for the Live ATH Scanner.

  /live/                     logged-in page (Run Scan Now, sharing & schedule)
  /live/s/<token>            the same page, read-only, no login
  /live/api/state            JSON the page polls (and /live/s/<token>/api/state)
  /live/api/run              Run Scan Now                         (login)
  /live/api/settings/<act>   share link / scheduler key / owner   (login)
  /live/api/morning          run the morning baseline job now     (login)
  /live/cron/<job>           GitHub Actions schedule: scan|morning|radar (scheduler key)
  /live/radar                Exit Radar (login); /live/s/<token>/radar read-only
  /live/radar/api/...        state, run, override

Viewing either page, or polling it, during market hours starts a run when the
results are over 15 minutes old. That is the fallback for the GitHub schedule,
which GitHub pauses in a repository with no commits for 60 days.
"""
from flask import abort, jsonify, render_template, request, url_for
from flask_login import current_user, login_required

from . import baselines, bp, clock, engine, radar
from .db import ensure_tables, get_db
from .settings import (CRON_KEY, OWNER, SHARE_TOKEN, get_or_create_secret, get_setting,
                       regenerate_secret, secret_matches, set_setting)


def _tabs(public, token=None):
    """Links for the Live Scanner / Exit Radar tab bar."""
    if public:
        return {'scanner': url_for('live.public_scanner', token=token),
                'radar': url_for('live.public_radar', token=token)}
    return {'scanner': url_for('live.scanner'), 'radar': url_for('live.radar_page'),
            'lists': url_for('live.lists_page')}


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
    share, cron_key = _owner_and_secrets()
    engine.maybe_auto_run()
    return render_template(
        'live/scanner.html', state=engine.state(public=False), public=False,
        state_url=url_for('live.api_state'),
        share_path=url_for('live.public_scanner', token=share),
        cron_key=cron_key, active_page='live', tabs=_tabs(False), tab='scanner')


@bp.route('/s/<token>')
def public_scanner(token):
    _check_token(token)
    engine.maybe_auto_run()
    return render_template(
        'live/scanner.html', state=engine.state(public=True), public=True,
        state_url=url_for('live.public_state', token=token), embed_mode=True,
        tabs=_tabs(True, token), tab='scanner')


@bp.route('/api/state')
@login_required
def api_state():
    engine.maybe_auto_run()
    return jsonify(engine.state(public=False))


@bp.route('/s/<token>/api/state')
def public_state(token):
    _check_token(token)
    engine.maybe_auto_run()
    return jsonify(engine.state(public=True))


@bp.route('/api/run', methods=['POST'])
@login_required
def api_run():
    run_id, reason = engine.try_start('manual', force=True)
    if run_id:
        return jsonify({'success': True, 'run_id': run_id})
    return jsonify({'success': False, 'error': f'Not started: {reason}.'})


@bp.route('/api/settings/<action>', methods=['POST'])
@login_required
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
@login_required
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
        if job not in ('scan', 'morning', 'radar'):
            abort(404)
        set_setting(conn, f'last_cron_{job}', clock.fmt(clock.now_ist()))
    finally:
        conn.close()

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
    share, _ = _owner_and_secrets()
    radar.maybe_auto_run()
    return render_template(
        'live/radar.html', state=radar.state(public=False), public=False,
        state_url=url_for('live.radar_state'),
        share_path=url_for('live.public_radar', token=share),
        active_page='live', tabs=_tabs(False), tab='radar')


@bp.route('/s/<token>/radar')
def public_radar(token):
    _check_token(token)
    radar.maybe_auto_run()
    return render_template(
        'live/radar.html', state=radar.state(public=True), public=True,
        state_url=url_for('live.public_radar_state', token=token), embed_mode=True,
        tabs=_tabs(True, token), tab='radar')


@bp.route('/radar/api/state')
@login_required
def radar_state():
    radar.maybe_auto_run()
    return jsonify(radar.state(public=False))


@bp.route('/s/<token>/radar/api/state')
def public_radar_state(token):
    _check_token(token)
    radar.maybe_auto_run()
    return jsonify(radar.state(public=True))


@bp.route('/radar/api/run', methods=['POST'])
@login_required
def radar_run():
    run_id, reason = radar.try_start('manual', force=True)
    if run_id:
        return jsonify({'success': True, 'run_id': run_id})
    return jsonify({'success': False, 'error': f'Not started: {reason}.'})


@bp.route('/radar/api/override', methods=['POST'])
@login_required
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
