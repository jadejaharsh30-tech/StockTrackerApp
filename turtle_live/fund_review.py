"""
Fund Review: the WM / GM / PM performance pages, brought in from the
standalone dashboard (index.html) the user kept on GitHub Pages, with the
same look, now stored in tracker.db instead of one browser's localStorage.

Stored:
  fund_review_current    one row per fund: what the page shows now. The sheet
                         sync rewrites the stock lists, the MTD values and the
                         NAV series it finds; everything typed by hand (PRI,
                         Benchmark MTD when the sheet has no column for it, the
                         labels) is kept, exactly as the old page's Sync did.
  fund_review_snapshots  the ledger: one row per (date, Weekly|Monthly) with all
                         three funds, saved automatically or by hand, backdatable.
  live_settings          'fund_review_sheets' (the three published-CSV links) and
                         'fund_review_auto' (the automatic job's record).

A fund's state is the old page's extractFundState() output, so a ledger
exported from the old page imports unchanged, and our export loads back into it:
  {benchmark, titleDate, title, xirr: {fund_mtd, bench_mtd}, navDates, fundNavs,
   benchNavs, stocks: [{name, alloc, calcAlloc, ret, rsRank, score, isCrown,
   isCash}], textEntries}

parse_rows() is a line-for-line port of the old page's populateSlideFromExcel(),
quirks included (header matching takes the first column that matches, a bare
fraction under 1 is read as a percentage), so a sheet reads the same here as it
did in the browser; a parity test runs the old page's own code on the same
sheets and compares field by field. One deliberate difference: NAV chart
labels keep the sheet's own date text, where the old page's Excel library
rewrote dates as US-style m/d/yy ('2026-12-01' became '12/1/26'). All the
arithmetic (alpha, totals, charts) stays in the page's own JavaScript.

Automatic job (jobs.tick): weekdays from 16:00 IST the sheets are synced once;
on Fridays a Weekly snapshot and on the month's last weekday a Monthly one are
saved right after that sync. A snapshot deleted by hand is not recreated, and
one already saved by hand for that date is left alone.
"""
import copy
import csv
import html
import io
import json
import logging
import re
import threading
from datetime import date, datetime, time, timedelta
from decimal import ROUND_HALF_UP, Decimal
from urllib.parse import parse_qs, urlencode, urlsplit

from . import clock
from .db import get_db
from .settings import get_json, set_json

logger = logging.getLogger(__name__)

FUNDS = (('wm', 'Wealth Mantra'), ('gm', 'Growth Mantra'), ('pm', 'Profit Mantra'))
FUND_CODES = tuple(code for code, _ in FUNDS)
KINDS = ('Weekly', 'Monthly')

SHEETS_KEY = 'fund_review_sheets'
AUTO_KEY = 'fund_review_auto'
SHEET_PREFIX = 'https://docs.google.com/spreadsheets/'

SYNC_AT = time(16, 0)                 # weekdays, after the close
SYNC_RETRY_AFTER = 30 * 60
SYNC_MAX_ATTEMPTS = 3
CATCH_UP = timedelta(days=3)          # a missed Friday is still saved over the weekend
FETCH_TIMEOUT = 25

MAX_STOCKS, MAX_NAV, MAX_TEXT = 400, 800, 200

_sync_lock = threading.Lock()


class SyncError(Exception):
    """A sheet could not be read. `network` marks a failure to reach Google at all."""

    def __init__(self, message, network=False):
        super().__init__(message)
        self.network = network


class Conflict(Exception):
    """A snapshot for that date and kind exists already."""

    def __init__(self, snap_id):
        super().__init__(snap_id)
        self.snap_id = snap_id


# ------------------------------------------------------------------ states

def default_state(fund):
    return {'benchmark': '0', 'titleDate': 'Monthly Review',
            'title': f'{fund.upper()} – Performance Breakdown',
            'xirr': {'fund_mtd': '0.00%', 'bench_mtd': '0.00%'},
            'navDates': [], 'fundNavs': [], 'benchNavs': [], 'stocks': [], 'textEntries': []}


def _text(value, limit=MAX_TEXT):
    if value is None:
        return ''
    if isinstance(value, bool):
        value = 'true' if value else 'false'
    return str(value).replace('\xa0', ' ')[:limit]


def _plain(value, limit=MAX_TEXT):
    """A label the old page kept as innerHTML: tags dropped, entities decoded."""
    text = _text(value, 4 * limit)
    if '<' in text or '&' in text:
        text = html.unescape(re.sub(r'<[^>]*>', '', text))
    return text.replace('\xa0', ' ').strip()[:limit]


def _num_or_none(value):
    if value is None or value == '' or isinstance(value, bool):
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if out == out and abs(out) != float('inf') else None


def _int(value, default=0):
    try:
        out = int(float(value))
    except (TypeError, ValueError):
        return default
    return max(-9, min(9, out))


def clean_state(fund, state):
    """Keep only the fields the page uses, of the right types and sizes."""
    out = default_state(fund)
    if not isinstance(state, dict):
        return out
    if state.get('benchmark') is not None:
        out['benchmark'] = _text(state['benchmark'], 20).strip()
    if state.get('titleDate') is not None:
        out['titleDate'] = _plain(state['titleDate'], 80)
    if state.get('title') is not None:
        out['title'] = _plain(state['title'], 120)
    xirr = state.get('xirr') if isinstance(state.get('xirr'), dict) else {}
    for key in ('fund_mtd', 'bench_mtd'):
        if xirr.get(key) not in (None, ''):
            out['xirr'][key] = _text(xirr[key], 40).strip()
    dates = state.get('navDates') if isinstance(state.get('navDates'), list) else []
    out['navDates'] = [_text(d, 40) for d in dates[:MAX_NAV]]
    for key in ('fundNavs', 'benchNavs'):
        values = state.get(key) if isinstance(state.get(key), list) else []
        out[key] = [_num_or_none(v) for v in values[:MAX_NAV]]
    stocks = state.get('stocks') if isinstance(state.get('stocks'), list) else []
    for st in stocks[:MAX_STOCKS]:
        if not isinstance(st, dict):
            continue
        out['stocks'].append({
            'name': _text(st.get('name'), 80), 'alloc': _text(st.get('alloc'), 24),
            'calcAlloc': _num_or_none(st.get('calcAlloc')), 'ret': _text(st.get('ret'), 24),
            'rsRank': _text(st.get('rsRank'), 24), 'score': _int(st.get('score')),
            'isCrown': bool(st.get('isCrown')), 'isCash': bool(st.get('isCash')),
        })
    entries = state.get('textEntries') if isinstance(state.get('textEntries'), list) else []
    out['textEntries'] = [_plain(t, 4000) for t in entries[:20] if isinstance(t, str)]
    return out


# ------------------------------------------------------------------ reading a sheet (port of populateSlideFromExcel)

_NUM_STRIP = re.compile(r'[^0-9.-]')                   # JS /[^\d.-]/g (\d is ASCII in JS)
_FLOAT_PREFIX = re.compile(r'[+-]?(?:[0-9]+\.?[0-9]*|\.[0-9]+)')
_INT_PREFIX = re.compile(r'\s*([+-]?[0-9]+)')


def _js_float(text):
    """parseFloat() on an already-stripped string: the numeric prefix, None for NaN."""
    m = _FLOAT_PREFIX.match(text)
    return float(m.group(0)) if m else None


def _js_int(text):
    """parseInt(): leading integer, None for NaN."""
    m = _INT_PREFIX.match(text)
    return int(m.group(1)) if m else None


def _to_fixed(x, digits=1):
    """Number.prototype.toFixed(): ties away from zero on the exact binary value, '-0.0' kept."""
    if x == 0:
        x = 0.0                                          # (-0).toFixed(1) is '0.0'
    q = Decimal(x).quantize(Decimal(1).scaleb(-digits), rounding=ROUND_HALF_UP)
    return f'{q:.{digits}f}'


def _one_decimal(text):
    """
    The page's formatToOneDecimal(), which re-rounds every Alloc and Return % on
    screen after a sheet is read (so '-0.0%' shows as '0.0%'). Applied here so the
    stored text is what the page shows and extracts.
    """
    trimmed = text.strip()
    if trimmed in ('', '–', '-'):
        return trimmed
    num = _js_float(_NUM_STRIP.sub('', trimmed))
    if num is None:
        return trimmed
    had_percent = '%' in trimmed
    if not had_percent and abs(num) < 1 and num != 0:
        num *= 100
    sign = '+' if trimmed.startswith('+') and num > 0 else ''
    return sign + _to_fixed(num, 1) + '%'


def _js_string(value):
    """String(value) for what a sheet row can hold; None for an empty cell."""
    if value is None:
        return None
    if isinstance(value, bool):
        return 'true' if value else 'false'
    if isinstance(value, float):
        if value.is_integer() and abs(value) < 1e21:
            return str(int(value))
        return repr(value)
    return str(value)


def csv_rows(text):
    """Google's CSV to rows. An empty field is an empty cell, as SheetJS reads it."""
    return [[None if field == '' else field for field in row]
            for row in csv.reader(io.StringIO(text))]


def parse_rows(rows):
    """
    The part of a fund's state a sheet provides: {'stocks', 'xirr', 'nav'}.
    `rows` is the sheet as a list of rows, the first holding the headers.
    Raises ValueError with the old page's own messages.
    """
    if not rows or len(rows) < 2:
        raise ValueError('Sheet has no data rows.')

    headers = []
    for h in rows[0] or []:
        s = _js_string(h)
        headers.append(s.lower().strip() if s else '')

    def find(pred):
        for i, h in enumerate(headers):
            if h and pred(h):
                return i
        return -1

    def cell(row, idx):
        if idx < 0 or idx >= len(row):
            return None
        return _js_string(row[idx])

    col_name = find(lambda h: 'name' in h or 'stock' in h or 'company' in h)
    col_alloc_calc = find(lambda h: 'alloc calc' in h)
    col_alloc_disp = find(lambda h: 'alloc display' in h)
    if col_alloc_calc == -1:
        col_alloc_calc = find(lambda h: 'alloc' in h or 'weight' in h)
    if col_alloc_disp == -1:
        col_alloc_disp = col_alloc_calc
    col_score = find(lambda h: 'score' in h)
    col_ret = find(lambda h: 'return' in h or 'mtd' in h)
    col_crown = find(lambda h: 'crown' in h)
    col_rs = find(lambda h: any(k in h for k in ('em rank', 'emrank', 'em_rank', 'rs rank', 'rsrank',
                                                 'rs_rank', 'relative strength', 'rs rating'))
                  or h in ('rs', 'em'))
    date_idx = find(lambda h: 'date' in h)
    fnav_idx = find(lambda h: h == 'fund nav' or 'fund nav' in h)
    if fnav_idx == -1:
        fnav_idx = find(lambda h: 'fund' in h)
    bnav_idx = find(lambda h: h == 'benchmark nav' or 'bench nav' in h or 'benchmark' in h)
    if col_name == -1:
        col_name = 0
    if col_score == -1:
        col_score = 1
    if col_ret == -1:
        col_ret = 3

    def pct_text(raw):
        num = _js_float(_NUM_STRIP.sub('', raw))
        if num is None:
            return raw
        if '%' not in raw and abs(num) < 1 and num != 0:
            num *= 100
        return _to_fixed(num, 1) + '%'

    stocks, xirr = [], {}
    nav_dates, fund_navs, bench_navs = [], [], []
    for i in range(1, len(rows)):
        row = rows[i] or []
        if all(v is None for v in row):
            continue

        if date_idx != -1:
            d = cell(row, date_idx)
            if d is not None and d.strip() != '':
                nav_dates.append(d.strip())
                for idx, out in ((fnav_idx, fund_navs), (bnav_idx, bench_navs)):
                    raw = cell(row, idx) if idx != -1 else None
                    out.append(_js_float(_NUM_STRIP.sub('', raw if raw is not None else '')))

        if i == 1:
            # Only MTD comes from the first data row: Fund MTD and Benchmark MTD (TRI).
            for keys, field in ((('fund mtd xirr', 'fund mtd'), 'fund_mtd'),
                                (('bench mtd xirr', 'bench mtd', 'benchmark mtd'), 'bench_mtd')):
                idx = -1
                for k in keys:
                    idx = find(lambda h, k=k: k in h)
                    if idx != -1:
                        break
                v = cell(row, idx) if idx != -1 else None
                if v is not None and v.strip() != '':
                    xirr[field] = (v.replace('%', '', 1) + '%').strip()

        raw_name = cell(row, col_name)
        ticker = raw_name.strip() if raw_name is not None else ''
        if ticker == '':
            continue
        raw_score = cell(row, col_score)
        score = _js_int(raw_score) if raw_score else 0

        wc = cell(row, col_alloc_calc)
        wc_raw = wc.strip() if wc is not None else '0'
        wd = cell(row, col_alloc_disp)
        wd_raw = wd.strip() if wd is not None else wc_raw
        wc_num = _js_float(_NUM_STRIP.sub('', wc_raw))
        if '%' not in wc_raw and wc_num is not None and abs(wc_num) < 1 and wc_num != 0:
            wc_num *= 100
        calc_val = 0 if wc_num is None else wc_num

        r = cell(row, col_ret)
        r_raw = r.strip() if r is not None else '0'

        crown = cell(row, col_crown) if col_crown != -1 else None
        is_crown = crown is not None and crown.lower().strip() in ('yes', 'true', '1')
        is_cash = ticker.lower() in ('cash', 'cahs')
        rs = cell(row, col_rs) if col_rs != -1 else None
        rs_raw = rs.strip() if rs is not None else ''

        stocks.append({
            'name': ticker, 'alloc': _one_decimal(pct_text(wd_raw)), 'calcAlloc': calc_val,
            'ret': _one_decimal(pct_text(r_raw)),
            'rsRank': rs_raw if rs_raw != '' and not is_cash else '–',
            'score': 0 if is_cash or score is None else score,
            'isCrown': is_crown and not is_cash, 'isCash': is_cash,
        })

    nav = ({'navDates': nav_dates, 'fundNavs': fund_navs, 'benchNavs': bench_navs}
           if nav_dates else None)
    return {'stocks': stocks, 'xirr': xirr, 'nav': nav}


def merge(state, parsed):
    """What the old page's Sync did to a slide: stock lists replaced, the rest kept unless the sheet has it."""
    out = copy.deepcopy(state)
    out['stocks'] = parsed['stocks']
    out['xirr'] = dict(out.get('xirr') or {}, **parsed['xirr'])
    if parsed['nav']:
        out.update(parsed['nav'])
    return out


def fetch_rows(url):
    import requests
    try:
        resp = requests.get(url, timeout=FETCH_TIMEOUT,
                            headers={'User-Agent': 'Mozilla/5.0 (fund review sync)'})
    except requests.exceptions.RequestException as e:
        raise SyncError(f'Could not reach Google Sheets ({type(e).__name__})', network=True)
    if resp.status_code != 200:
        raise SyncError(f'HTTP error {resp.status_code}')
    text = resp.content.decode('utf-8-sig', errors='replace')
    head = text.strip()[:100].lower()
    if head.startswith('<!doctype html') or head.startswith('<html'):
        raise SyncError('URL returned a Webpage, not a CSV: share the sheet as "Anyone with the link: Viewer", '
                        'or use File → Share → Publish to web → CSV.')
    rows = csv_rows(text)
    if len(rows) < 2:
        raise SyncError('Sheet is empty or has no data rows.')
    return rows


# ------------------------------------------------------------------ current state

def get_sheets(conn):
    urls = get_json(conn, SHEETS_KEY) or {}
    return {f: urls.get(f) or '' for f in FUND_CODES}


_SHEET_ID = re.compile(r'^[A-Za-z0-9_-]{10,200}$')


def sheet_csv_url(url):
    """
    The CSV address of a Google Sheet link. Two kinds are taken:
      - the ordinary link from the browser's address bar (…/d/<id>/edit#gid=<tab>),
        turned into that tab's CSV export; it works once the sheet is shared as
        "Anyone with the link: Viewer";
      - a File → Share → Publish to web link (…/d/e/<id>/pub…), set to CSV.
    Raises ValueError for anything else.
    """
    parts = urlsplit(url.strip())
    segs = parts.path.split('/')
    if parts.scheme != 'https' or parts.netloc != 'docs.google.com' or segs[1:3] != ['spreadsheets', 'd'] or len(segs) < 4:
        raise ValueError('not a Google Sheets link')
    query, frag = parse_qs(parts.query), parse_qs(parts.fragment)
    gid = (query.get('gid') or frag.get('gid') or [''])[0]
    if gid and not gid.isdigit():
        raise ValueError('the tab number (gid) in the link is not valid')
    if segs[3] == 'e':
        if len(segs) < 5 or not _SHEET_ID.match(segs[4]):
            raise ValueError('the published link is incomplete')
        params = {'gid': gid} if gid else {}
        if query.get('single'):
            params['single'] = query['single'][0]
        params['output'] = 'csv'
        return f'{SHEET_PREFIX}d/e/{segs[4]}/pub?{urlencode(params)}'
    if not _SHEET_ID.match(segs[3]):
        raise ValueError('the sheet link is incomplete')
    return f'{SHEET_PREFIX}d/{segs[3]}/export?format=csv&gid={gid or 0}'


def set_sheets(conn, urls):
    """Store the three links, each as its CSV address."""
    clean = {}
    for f in FUND_CODES:
        url = str((urls or {}).get(f) or '').strip()
        if url:
            try:
                url = sheet_csv_url(url)
            except ValueError as e:
                raise ValueError(f'{f.upper()}: {e}. Paste the Google Sheet\'s link (docs.google.com/spreadsheets/…).')
        clean[f] = url[:1000]
    set_json(conn, SHEETS_KEY, clean)
    return clean


def current_rows(conn):
    return {r['fund']: r for r in conn.execute('SELECT * FROM fund_review_current')}


def current_states(conn):
    """{fund: {'state', 'version', 'synced_at', 'sync_error', 'updated_at'}} for every fund (state None: no data yet)."""
    rows = current_rows(conn)
    out = {}
    for f in FUND_CODES:
        r = rows.get(f)
        state = None
        if r and r['data']:
            try:
                state = clean_state(f, json.loads(r['data']))
            except ValueError:
                state = default_state(f)
        out[f] = {'state': state, 'version': r['version'] if r else 0,
                  'synced_at': r['synced_at'] if r else None, 'sync_error': r['sync_error'] if r else None,
                  'updated_at': r['updated_at'] if r else None}
    return out


def _write_current(conn, fund, state, *, synced=False):
    now = clock.fmt(clock.now_ist())
    row = conn.execute('SELECT version, synced_at FROM fund_review_current WHERE fund = ?', (fund,)).fetchone()
    version = (row['version'] if row else 0) + 1
    synced_at = now if synced else (row['synced_at'] if row else None)
    conn.execute(
        'INSERT INTO fund_review_current (fund, data, version, updated_at, synced_at, sync_error) '
        'VALUES (?, ?, ?, ?, ?, NULL) ON CONFLICT(fund) DO UPDATE SET data = excluded.data, '
        'version = excluded.version, updated_at = excluded.updated_at, synced_at = excluded.synced_at, '
        'sync_error = CASE WHEN ? THEN NULL ELSE fund_review_current.sync_error END',
        (fund, json.dumps(clean_state(fund, state)), version, now, synced_at, 1 if synced else 0))
    conn.commit()
    return version


def _record_sync_error(conn, fund, message):
    """Keep the fund's data; just note why the last sync failed (a row without data if it never synced)."""
    conn.execute('INSERT INTO fund_review_current (fund, data, version, sync_error) VALUES (?, NULL, 0, ?) '
                 'ON CONFLICT(fund) DO UPDATE SET sync_error = excluded.sync_error', (fund, message[:300]))
    conn.commit()


def apply_rows(fund, rows, *, synced):
    """Read a sheet's rows into a fund's current state and store it."""
    parsed = parse_rows(rows)
    conn = get_db()
    try:
        cur = current_states(conn)[fund]
        state = merge(cur['state'] or default_state(fund), parsed)
        version = _write_current(conn, fund, state, synced=synced)
        return {'state': clean_state(fund, state), 'version': version}
    finally:
        conn.close()


def preview_rows(fund, rows, base):
    """The same reading applied to a state on screen (a loaded snapshot), stored nowhere."""
    return clean_state(fund, merge(clean_state(fund, base), parse_rows(rows)))


def update_current(fund, version, changes, stocks):
    """
    Edits made on the page. Labels, PRI and MTD values always apply; edited
    stock lists only if nothing (a sync) rewrote the fund since the page loaded it.
    """
    conn = get_db()
    try:
        cur = current_states(conn)[fund]
        state = copy.deepcopy(cur['state'] or default_state(fund))
        changes = changes if isinstance(changes, dict) else {}
        for key in ('benchmark', 'titleDate', 'title'):
            if key in changes and changes[key] is not None:
                state[key] = changes[key]
        if isinstance(changes.get('xirr'), dict):
            state['xirr'] = dict(state.get('xirr') or {}, **{k: v for k, v in changes['xirr'].items()
                                                             if k in ('fund_mtd', 'bench_mtd') and v is not None})
        conflict = False
        if stocks is not None:
            if version == cur['version']:
                state['stocks'] = stocks
            else:
                conflict = True
        new_version = _write_current(conn, fund, state)
        return {'state': clean_state(fund, state), 'version': new_version, 'conflict': conflict}
    finally:
        conn.close()


def sync(funds=None):
    """
    Read the published sheets now. {fund: {'ok', 'error', 'network'}} for every
    fund with a link. Callers hold _sync_lock.
    """
    conn = get_db()
    try:
        urls = get_sheets(conn)
    finally:
        conn.close()
    results = {}
    for fund in funds or FUND_CODES:
        url = urls.get(fund)
        if not url:
            continue
        try:
            apply_rows(fund, fetch_rows(url), synced=True)
            results[fund] = {'ok': True}
        except (SyncError, ValueError) as e:
            network = getattr(e, 'network', False)
            results[fund] = {'ok': False, 'error': str(e), 'network': network}
            conn = get_db()
            try:
                _record_sync_error(conn, fund, str(e))
            finally:
                conn.close()
        except Exception as e:                     # never let one fund stop the others
            logger.exception('Fund Review: sync of %s failed', fund)
            results[fund] = {'ok': False, 'error': f'Unexpected error: {e}', 'network': False}
    return results


def manual_sync():
    if not _sync_lock.acquire(blocking=False):
        return None
    try:
        return sync()
    finally:
        _sync_lock.release()


# ------------------------------------------------------------------ the ledger

def _valid_date(text):
    try:
        d = date.fromisoformat(str(text)[:10])
    except ValueError:
        raise ValueError('Pick a valid date.')
    if d > clock.now_ist().date():
        raise ValueError("A snapshot can't be dated in the future.")
    return d.isoformat()


def _kind(text):
    k = str(text or '').strip().capitalize()
    if k not in KINDS:
        raise ValueError('Type must be Weekly or Monthly.')
    return k


def save_snapshot(as_of, kind, funds, source, by=None, note=None, replace=False):
    """Store one snapshot of all three funds. Conflict if that date and kind exist, unless `replace`."""
    as_of, kind = _valid_date(as_of), _kind(kind)
    data = {f: (clean_state(f, funds.get(f)) if isinstance(funds.get(f), dict) else None) for f in FUND_CODES}
    if not any(data.values()):
        raise ValueError('Nothing to save: no fund has data yet.')
    now = clock.fmt(clock.now_ist())
    conn = get_db()
    try:
        row = conn.execute('SELECT id FROM fund_review_snapshots WHERE as_of = ? AND kind = ?',
                           (as_of, kind)).fetchone()
        if row and not replace:
            raise Conflict(row['id'])
        if row:
            conn.execute('UPDATE fund_review_snapshots SET data = ?, source = ?, saved_at = ?, saved_by = ?, '
                         'note = ? WHERE id = ?', (json.dumps(data), source, now, by, note, row['id']))
            snap_id = row['id']
        else:
            snap_id = conn.execute(
                'INSERT INTO fund_review_snapshots (as_of, kind, data, source, saved_at, saved_by, note) '
                'VALUES (?, ?, ?, ?, ?, ?, ?)', (as_of, kind, json.dumps(data), source, now, by, note)).lastrowid
        conn.commit()
        return snap_id
    finally:
        conn.close()


def delete_snapshot(snap_id):
    conn = get_db()
    try:
        n = conn.execute('DELETE FROM fund_review_snapshots WHERE id = ?', (snap_id,)).rowcount
        conn.commit()
        return n > 0
    finally:
        conn.close()


def _light(state):
    """What the ledger list and the Trends charts need from a fund's state."""
    if not state:
        return None
    return {'benchmark': state.get('benchmark'),
            'stocks': [{k: s.get(k) for k in ('name', 'alloc', 'calcAlloc', 'ret', 'score', 'isCrown', 'isCash')}
                       for s in state.get('stocks') or []]}


def list_snapshots(public=False):
    """Newest first, light: {id, date, type, source, saved_at, note, [saved_by], wm, gm, pm}."""
    conn = get_db()
    try:
        rows = conn.execute('SELECT * FROM fund_review_snapshots ORDER BY as_of DESC, id DESC').fetchall()
    finally:
        conn.close()
    out = []
    for r in rows:
        try:
            data = json.loads(r['data'])
        except ValueError:
            data = {}
        item = {'id': r['id'], 'date': r['as_of'], 'type': r['kind'], 'source': r['source'],
                'saved_at': r['saved_at'], 'note': r['note']}
        if not public:
            item['saved_by'] = r['saved_by']
        for f in FUND_CODES:
            item[f] = _light(data.get(f))
        out.append(item)
    return out


def get_snapshot(snap_id):
    conn = get_db()
    try:
        r = conn.execute('SELECT * FROM fund_review_snapshots WHERE id = ?', (snap_id,)).fetchone()
    finally:
        conn.close()
    if not r:
        return None
    data = json.loads(r['data'])
    out = {'id': r['id'], 'date': r['as_of'], 'type': r['kind'], 'source': r['source'],
           'saved_at': r['saved_at'], 'note': r['note']}
    for f in FUND_CODES:
        out[f] = clean_state(f, data[f]) if data.get(f) else None
    return out


def export_ledger():
    """The old page's ledger format (newest first), so it also imports back into index.html."""
    conn = get_db()
    try:
        rows = conn.execute('SELECT id FROM fund_review_snapshots ORDER BY as_of DESC, id DESC').fetchall()
    finally:
        conn.close()
    return [get_snapshot(r['id']) for r in rows]


def import_ledger(items, by=None):
    """
    Add a ledger exported from the old page (or from here). Snapshots already
    here for the same date and type are left as they are; within the file the
    most recently saved one of a date and type wins.
    """
    if not isinstance(items, list):
        raise ValueError('Not a ledger file: expected a list of snapshots.')
    best, invalid = {}, 0
    for pos, item in enumerate(items):
        try:
            as_of, kind = _valid_date(item.get('date')), _kind(item.get('type'))
        except (ValueError, AttributeError):
            invalid += 1
            continue
        if not any(isinstance(item.get(f), dict) for f in FUND_CODES):
            invalid += 1
            continue
        saved = item.get('id') if isinstance(item.get('id'), (int, float)) else None
        rank = (saved or 0, -pos)                  # the old ledger is newest first
        key = (as_of, kind)
        if key not in best or rank > best[key][0]:
            best[key] = (rank, item, saved)
    added = existing = 0
    for (as_of, kind), (_, item, saved) in sorted(best.items()):
        when = None
        if saved and saved > 1e12:                 # the old page's ids are Date.now()
            when = clock.fmt(datetime.fromtimestamp(saved / 1000, tz=clock.IST))
        try:
            snap_id = save_snapshot(as_of, kind, {f: item.get(f) for f in FUND_CODES}, 'import', by=by)
        except Conflict:
            existing += 1
            continue
        if when:
            conn = get_db()
            try:
                conn.execute('UPDATE fund_review_snapshots SET saved_at = ? WHERE id = ?', (when, snap_id))
                conn.commit()
            finally:
                conn.close()
        added += 1
    return {'added': added, 'existing': existing, 'invalid': invalid,
            'duplicates': max(0, len(items) - invalid - len(best))}


# ------------------------------------------------------------------ the automatic job

def _last_weekday(year, month):
    nxt = date(year + (month == 12), month % 12 + 1, 1)
    d = nxt - timedelta(days=1)
    while d.weekday() >= 5:
        d -= timedelta(days=1)
    return d


def due_points(now):
    """The latest Weekly (Friday) and Monthly (the month's last weekday) moments, 16:00 IST, at or before now."""
    today = now.date()
    friday = today - timedelta(days=(today.weekday() - 4) % 7)
    weekly = datetime.combine(friday, SYNC_AT, tzinfo=clock.IST)
    if weekly > now:
        weekly -= timedelta(days=7)
    monthly = datetime.combine(_last_weekday(today.year, today.month), SYNC_AT, tzinfo=clock.IST)
    if monthly > now:
        first = today.replace(day=1) - timedelta(days=1)
        monthly = datetime.combine(_last_weekday(first.year, first.month), SYNC_AT, tzinfo=clock.IST)
    return {'Weekly': weekly, 'Monthly': monthly}


def _sync_due(auto, now):
    if now.weekday() >= 5 or now.time() < SYNC_AT:
        return False
    s = auto.get('sync') or {}
    if s.get('date') != now.date().isoformat():
        return True
    if s.get('ok'):
        return False
    at = clock.parse(s.get('at'))
    return s.get('attempts', 0) < SYNC_MAX_ATTEMPTS and (not at or (now - at).total_seconds() >= SYNC_RETRY_AFTER)


def _snapshots_due(auto, now):
    last = auto.get('last') or {}
    return [(kind, dp) for kind, dp in due_points(now).items()
            if (last.get(kind) or '') < dp.date().isoformat() and now - dp <= CATCH_UP]


def auto_due(conn, now):
    """Cheap check for jobs.tick: is a sync or a snapshot due?"""
    auto = get_json(conn, AUTO_KEY) or {}
    has_links = any(get_sheets(conn).values())
    has_data = conn.execute('SELECT 1 FROM fund_review_current WHERE data IS NOT NULL LIMIT 1').fetchone() is not None
    if not (has_links or has_data):
        return False
    return (has_links and _sync_due(auto, now)) or bool(_snapshots_due(auto, now))


def start_auto(trigger='schedule', force_sync=False):
    """Run the job in the background; False if a sync is already running."""
    if not _sync_lock.acquire(blocking=False):
        return False

    def work():
        try:
            run_auto(trigger, force_sync=force_sync)
        except Exception:
            logger.exception('Fund Review: automatic job failed')
        finally:
            _sync_lock.release()

    threading.Thread(target=work, daemon=True, name='fund-review').start()
    return True


def run_auto(trigger='schedule', force_sync=False, now=None):
    """Sync if due, then save any due snapshot. Callers hold _sync_lock."""
    now = now or clock.now_ist()
    conn = get_db()
    try:
        auto = get_json(conn, AUTO_KEY) or {}
        urls = get_sheets(conn)
        cur = current_states(conn)
    finally:
        conn.close()
    snaps = _snapshots_due(auto, now)
    has_links = any(urls.values())

    def stale(dp):
        return any(urls[f] and (cur[f]['synced_at'] or '') < clock.fmt(dp) for f in FUND_CODES)

    # Today's attempts so far: a failed sync is retried after SYNC_RETRY_AFTER, at most SYNC_MAX_ATTEMPTS times.
    today = auto.get('sync') if (auto.get('sync') or {}).get('date') == now.date().isoformat() else {}
    attempts = today.get('attempts', 0)
    last_at = clock.parse(today.get('at'))
    can_retry = attempts < SYNC_MAX_ATTEMPTS and (
        not today or today.get('ok') or not last_at or (now - last_at).total_seconds() >= SYNC_RETRY_AFTER)
    stale_any = any(stale(dp) for _, dp in snaps)

    results = {}
    if has_links and (force_sync or (can_retry and (_sync_due(auto, now) or stale_any))):
        results = sync()
        sync_ok = all(r['ok'] for r in results.values())
        attempts += 1
        auto['sync'] = {'date': now.date().isoformat(), 'at': clock.fmt(now), 'ok': sync_ok,
                        'attempts': attempts, 'trigger': trigger,
                        'errors': {f: r['error'] for f, r in results.items() if not r['ok']}}
        if not sync_ok and attempts < SYNC_MAX_ATTEMPTS:
            snaps = []                              # wait for the retry before saving anything
    elif snaps and has_links and stale_any and attempts < SYNC_MAX_ATTEMPTS:
        snaps = []                                  # a retry is coming; save after it
    if snaps:
        conn = get_db()
        try:
            cur = current_states(conn)
        finally:
            conn.close()
        funds = {f: cur[f]['state'] for f in FUND_CODES}
        stale_funds = [f.upper() for f in FUND_CODES if urls[f] and cur[f]['sync_error']]
        note = (f"Sheet sync failed for {', '.join(stale_funds)}: saved the last synced data"
                if stale_funds else None)
        for kind, dp in snaps:
            as_of = dp.date().isoformat()
            if any(funds.values()):
                try:
                    save_snapshot(as_of, kind, funds, 'auto', by='auto', note=note)
                    outcome = 'saved'
                except Conflict:
                    outcome = 'kept the one saved by hand'
            else:
                outcome = 'nothing to save'
            auto.setdefault('last', {})[kind] = as_of
            auto.setdefault('log', []).insert(0, {'at': clock.fmt(now), 'kind': kind, 'as_of': as_of,
                                                  'outcome': outcome, 'note': note})
            auto['log'] = auto['log'][:20]
    conn = get_db()
    try:
        set_json(conn, AUTO_KEY, auto)
    finally:
        conn.close()
    return {'synced': results, 'snapshots': [k for k, _ in snaps]}


def status(conn):
    """For Turtle Live's Settings page."""
    auto = get_json(conn, AUTO_KEY) or {}
    return {'auto': auto, 'links': {f: bool(u) for f, u in get_sheets(conn).items()},
            'running': _sync_lock.locked(),
            'snapshots': conn.execute('SELECT COUNT(*) FROM fund_review_snapshots').fetchone()[0]}


def export_state(states, view=None):
    """
    What Export HTML bakes into its file: the slides as they were on screen
    (live or a loaded snapshot, unsaved edits included, as the old page's export
    did) and the whole ledger in full, so the file works on its own, offline:
    tabs, Trends and loading any snapshot. Nothing in it points back at the app.
    """
    out = page_state(public=True)
    out['current'] = {f: clean_state(f, states.get(f)) if isinstance(states.get(f), dict) else None
                      for f in FUND_CODES}
    out['versions'] = {f: 0 for f in FUND_CODES}
    out['full'] = {str(s['id']): get_snapshot(s['id']) for s in out['snapshots']}
    out['exported_at'] = clock.fmt(clock.now_ist())
    out['view'] = _text(view, 60) if view else None
    return out


def page_state(public=False):
    """Everything the page boots with."""
    conn = get_db()
    try:
        cur = current_states(conn)
        urls = get_sheets(conn)
        auto = get_json(conn, AUTO_KEY) or {}
    finally:
        conn.close()
    out = {
        'current': {f: cur[f]['state'] for f in FUND_CODES},
        'versions': {f: cur[f]['version'] for f in FUND_CODES},
        'sync': {f: {'synced_at': cur[f]['synced_at'],
                     'error': cur[f]['sync_error'] if urls[f] and not public else None}
                 for f in FUND_CODES},
        'snapshots': list_snapshots(public=public),
        'auto_last': auto.get('last') or {},
    }
    if not public:
        out['urls'] = urls
    return out
