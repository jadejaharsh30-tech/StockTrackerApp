"""
Routes for the Live ATH Scanner.

  /live/                     logged-in page (Run Scan Now, sharing & schedule)
  /live/s/<token>            the same page, read-only, no login
  /live/api/state            JSON the page polls (and /live/s/<token>/api/state)
  /live/api/run              Run Scan Now                         (login)
  /live/api/settings/<act>   share link / scheduler key / owner   (login)
  /live/api/morning          run the morning baseline job now     (login)
  /live/cron/<job>           GitHub Actions schedule: scan|morning (scheduler key)

Viewing either page, or polling it, during market hours starts a run when the
results are over 15 minutes old. That is the fallback for the GitHub schedule,
which GitHub pauses in a repository with no commits for 60 days.
"""
from flask import abort, jsonify, render_template, request, url_for
from flask_login import current_user, login_required

from . import baselines, bp, clock, engine
from .db import ensure_tables, get_db
from .settings import (CRON_KEY, OWNER, SHARE_TOKEN, get_or_create_secret, get_setting,
                       regenerate_secret, secret_matches, set_setting)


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
    conn = get_db()
    try:
        ensure_tables(conn)
        # The first logged-in user to open the page owns the scheduled scan
        # until someone takes it over from the settings panel.
        if not get_setting(conn, OWNER):
            set_setting(conn, OWNER, str(current_user.id))
        share = get_or_create_secret(conn, SHARE_TOKEN)
        cron_key = get_or_create_secret(conn, CRON_KEY)
    finally:
        conn.close()
    engine.maybe_auto_run()
    return render_template(
        'live/scanner.html', state=engine.state(public=False), public=False,
        state_url=url_for('live.api_state'),
        share_path=url_for('live.public_scanner', token=share),
        cron_key=cron_key, active_page='live')


@bp.route('/s/<token>')
def public_scanner(token):
    _check_token(token)
    engine.maybe_auto_run()
    return render_template(
        'live/scanner.html', state=engine.state(public=True), public=True,
        state_url=url_for('live.public_state', token=token), embed_mode=True)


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
        if job not in ('scan', 'morning'):
            abort(404)
        set_setting(conn, f'last_cron_{job}', clock.fmt(clock.now_ist()))
    finally:
        conn.close()

    if job == 'scan':
        run_id, reason = engine.try_start('schedule', force=request.args.get('force') == '1')
        return jsonify({'started': bool(run_id), 'run_id': run_id, 'reason': reason}), 202
    started = baselines.start_morning_job('schedule')
    return jsonify({'started': started}), 202
