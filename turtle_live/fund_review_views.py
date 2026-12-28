"""
Routes for Fund Review (fund_review.py).

  /live/funds                    the page: edit, sync, settings, ledger for the admin account
                                 (access.py); read-only for any other login
  /live/s/<token>/funds          the same page read-only, on the team link
  /live/funds/api/...            sync, sheet links, edits, uploads, the ledger (admin account)
  /live/s/<token>/funds/api/snapshots/<id>   a saved snapshot, read-only

The page is standalone (it keeps the look of the dashboard it replaces), so it
gets its links back to the app from here.
"""
from flask import Response, abort, jsonify, render_template, request, url_for
from flask_login import current_user, login_required

from . import bp
from . import fund_review as fr
from .access import REFUSED, admin_required, is_admin
from .views import _check_token, _owner_and_secrets, _tick


def _boot(public, token=None):
    boot = fr.page_state(public=public)
    boot['public'] = public
    boot['names'] = dict(fr.FUNDS)
    if public:
        # The team link, or (no token) a login that isn't the admin's.
        boot['api'] = {'snapshot': url_for('live.public_fund_snapshot', token=token, snap_id=0) if token
                       else url_for('live.fund_api_snapshot', snap_id=0)}
        boot['home'] = url_for('live.public_scanner', token=token) if token else url_for('live.scanner')
    else:
        boot['api'] = {
            'state': url_for('live.fund_api_state'), 'sync': url_for('live.fund_api_sync'),
            'sheets': url_for('live.fund_api_sheets'), 'rows': url_for('live.fund_api_rows', fund='FUND'),
            'current': url_for('live.fund_api_current', fund='FUND'),
            'snapshots': url_for('live.fund_api_snapshots'),
            'snapshot': url_for('live.fund_api_snapshot', snap_id=0),
            'export': url_for('live.fund_api_export'), 'import': url_for('live.fund_api_import'),
            'export_html': url_for('live.fund_api_export_html'),
        }
        boot['home'] = url_for('live.scanner')
    return boot


@bp.route('/funds')
@login_required
def fund_review():
    _owner_and_secrets()
    _tick()
    view_only = not is_admin()
    return render_template('live/fund_review.html', public=view_only, boot=_boot(view_only))


@bp.route('/s/<token>/funds')
def public_fund_review(token):
    _check_token(token)
    _tick()
    return render_template('live/fund_review.html', public=True, boot=_boot(True, token))


@bp.route('/s/<token>/funds/api/snapshots/<int:snap_id>')
def public_fund_snapshot(token, snap_id):
    _check_token(token)
    snap = fr.get_snapshot(snap_id)
    if not snap:
        abort(404)
    return jsonify(snap)


# ------------------------------------------------------------------ logged in

def _fund(fund):
    if fund not in fr.FUND_CODES:
        abort(404)
    return fund


def _json():
    data = request.get_json(silent=True)
    return data if isinstance(data, dict) else {}


@bp.route('/funds/api/state')
@admin_required
def fund_api_state():
    return jsonify(fr.page_state(public=False))


@bp.route('/funds/api/sync', methods=['POST'])
@admin_required
def fund_api_sync():
    results = fr.manual_sync()
    if results is None:
        return jsonify({'error': 'A sync is already running. Try again in a minute.'}), 409
    out = fr.page_state(public=False)
    out['results'] = results
    return jsonify(out)


@bp.route('/funds/api/sheets', methods=['POST'])
@admin_required
def fund_api_sheets():
    from .db import get_db
    conn = get_db()
    try:
        urls = fr.set_sheets(conn, _json().get('urls'))
    except ValueError as e:
        return jsonify({'error': str(e)}), 400
    finally:
        conn.close()
    return jsonify({'urls': urls})


@bp.route('/funds/api/rows/<fund>', methods=['POST'])
@admin_required
def fund_api_rows(fund):
    """A sheet read in the browser (Excel upload, or a CSV Google wouldn't serve the server)."""
    fund, body = _fund(fund), _json()
    rows = body.get('rows')
    if isinstance(body.get('csv'), str):
        rows = fr.csv_rows(body['csv'])
    if not isinstance(rows, list) or len(rows) > 5000:
        return jsonify({'error': 'No rows to read.'}), 400
    rows = [r if isinstance(r, list) else [] for r in rows]
    try:
        if body.get('save'):
            out = fr.apply_rows(fund, rows, synced=bool(body.get('synced')))
        else:
            out = {'state': fr.preview_rows(fund, rows, body.get('base'))}
    except ValueError as e:
        return jsonify({'error': str(e)}), 400
    return jsonify(out)


@bp.route('/funds/api/current/<fund>', methods=['POST'])
@admin_required
def fund_api_current(fund):
    """Edits made on the live page (labels, PRI, MTD values, and stock lists if no sync intervened)."""
    fund, body = _fund(fund), _json()
    stocks = body.get('stocks') if isinstance(body.get('stocks'), list) else None
    try:
        version = int(body.get('version') or 0)
    except (TypeError, ValueError):
        version = -1
    return jsonify(fr.update_current(fund, version, body.get('changes'), stocks))


@bp.route('/funds/api/snapshots', methods=['POST'])
@admin_required
def fund_api_snapshots():
    body = _json()
    try:
        snap_id = fr.save_snapshot(body.get('date'), body.get('type'), {f: body.get(f) for f in fr.FUND_CODES},
                                   'manual', by=current_user.username, replace=bool(body.get('replace')))
    except fr.Conflict as e:
        return jsonify({'error': 'exists', 'id': e.snap_id}), 409
    except ValueError as e:
        return jsonify({'error': str(e)}), 400
    return jsonify({'id': snap_id, 'snapshots': fr.list_snapshots()})


@bp.route('/funds/api/snapshots/<int:snap_id>', methods=['GET', 'DELETE'])
@login_required
def fund_api_snapshot(snap_id):
    if request.method == 'DELETE':
        if not is_admin():
            return jsonify({'error': REFUSED}), 403
        if not fr.delete_snapshot(snap_id):
            abort(404)
        return jsonify({'snapshots': fr.list_snapshots()})
    snap = fr.get_snapshot(snap_id)
    if not snap:
        abort(404)
    return jsonify(snap)


@bp.route('/funds/api/export')
@admin_required
def fund_api_export():
    from .clock import now_ist
    resp = jsonify(fr.export_ledger())
    resp.headers['Content-Disposition'] = f'attachment; filename=TRM_Ledger_Backup_{now_ist().date()}.json'
    return resp


@bp.route('/funds/api/export-html', methods=['POST'])
@admin_required
def fund_api_export_html():
    """Export HTML: the page as shown, with the ledger, as one file that opens on its own."""
    from .clock import now_ist
    body = _json()
    boot = fr.export_state({f: body.get(f) for f in fr.FUND_CODES}, body.get('view'))
    boot.update(public=True, standalone=True, names=dict(fr.FUNDS), api={}, home=None)
    page = render_template('live/fund_review.html', public=True, standalone=True, boot=boot)
    resp = Response(page, mimetype='text/html')
    resp.headers['Content-Disposition'] = f'attachment; filename=TRM_PMS_Dashboard_{now_ist().date()}.html'
    return resp


@bp.route('/funds/api/import', methods=['POST'])
@admin_required
def fund_api_import():
    data = request.get_json(silent=True)
    try:
        summary = fr.import_ledger(data, by=current_user.username)
    except ValueError as e:
        return jsonify({'error': str(e)}), 400
    return jsonify({'summary': summary, 'snapshots': fr.list_snapshots()})
