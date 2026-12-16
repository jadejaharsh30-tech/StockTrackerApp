"""
Exit Radar: a daily health check of every stock and ETF our funds hold.

Three checks, each scoring 1 when healthy and 0 when flagged (only a check
that is shown to be healthy scores 1; no data counts as flagged):

  profit      latest quarter's profit is its all-time high (profit_history).
              Stocks only.
  supertrend  ta.supertrend(4, 15) on daily bars is in an uptrend.
  swing       close is at or above the latest ZigZag swing low the line has
              since turned up from (TradingView/ZigZag/9, 5% deviation, pivot
              legs 9): a low counts once a swing high has formed after it, so
              the still-open low at the end of the line doesn't count yet, nor
              do projected pivots.

A holding is FLAGGED only when its total is FLAG_AT_MOST (1) or less, i.e.
two or more checks fail (an ETF, scored out of 2: one or more). A single
failed check shows in the health bar but doesn't flag it (the user's rule).

ETFs are rated on supertrend and swing only; cash is listed, not rated. RS
against the Nifty 500 is shown (same calculation as the scanners) but never
scored. Prices are unadjusted, like the user's TradingView charts.

Readings are per symbol; funds are joined in when the page is read, so a new
holdings upload shows at once (and starts a refresh for any new symbol).

The Supertrend rating and the swing low can be overridden by hand. An
override holds until a refresh computes a different value than the one it was
set against; then it is dropped and flagged for a re-check.

Runs follow the live scan's pattern (claimed in a write transaction, published
in one transaction, the page shows the latest finished run), on a daily
rhythm: due once a day from 08:00 IST, reading the previous session's settled
close (every day, so Saturday's refresh picks up Friday). A refresh run by hand
during the day still uses the previous session; today's bar only counts from
16:00, once the close has settled.
"""
import json
import logging
import os
import sqlite3
import threading
import time
from datetime import date, datetime, timedelta, time as dtime

import pandas as pd
import yfinance as yf

from scanner_engine import BATCH_SIZE, _symbol_frame, calculate_rs_outperformance, fetch_nifty_live

from . import clock
from .db import db_path, get_db
from .engine import eod_lock_held
from .indicators import supertrend, turned_swing_low, zigzag
from .lists import FUNDS, get_fund_holdings

logger = logging.getLogger(__name__)

ST_FACTOR, ST_PERIOD = 4.0, 15          # Supertrend (ATR length 15, factor 4)
ZZ_DEVIATION, ZZ_DEPTH = 5.0, 9         # ZigZag: 5% deviation, pivot legs 9
HISTORY = '2y'                          # ~495 bars; results settle after ~150
SPECIAL_SESSIONS_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'special_sessions.json')
FLAG_AT_MOST = 1                        # flagged at a total of 1 or 0 (see the docstring)
SPECIAL_WARN_DAYS = 90                  # a missing special candle is flagged while this recent
SETTLED_AFTER = dtime(16, 0)            # today's bar counts from here
REFRESH_AT = dtime(8, 0)                # the daily refresh point (every day)
RUN_STALE_SECONDS = 10 * 60
VIEW_RETRY_AFTER = 5 * 60
SCHEDULE_MIN_GAP = 30 * 60
KEEP_DONE_RUNS = 2
KEEP_RUN_LOG_DAYS = 30
FIELDS = ('supertrend', 'swing_low')


# ------------------------------------------------------------------ clock

def last_refresh_point(now):
    """The latest 08:00 IST at or before `now`."""
    day = now.date()
    point = datetime.combine(day, REFRESH_AT, tzinfo=clock.IST)
    while point > now:
        day -= timedelta(days=1)
        point = datetime.combine(day, REFRESH_AT, tzinfo=clock.IST)
    return point


def next_refresh_point(now):
    day = now.date()
    point = datetime.combine(day, REFRESH_AT, tzinfo=clock.IST)
    while point <= now:
        day += timedelta(days=1)
        point = datetime.combine(day, REFRESH_AT, tzinfo=clock.IST)
    return point


def settled_cutoff(now):
    """Bars dated on or before this day are finished sessions."""
    if now.weekday() < 5 and now.time() >= SETTLED_AFTER:
        return now.date()
    return now.date() - timedelta(days=1)


# ------------------------------------------------------------------ running

def _autocommit_conn():
    conn = sqlite3.connect(db_path(), timeout=30, isolation_level=None)
    conn.execute('PRAGMA journal_mode=WAL')
    conn.row_factory = sqlite3.Row
    return conn


def _latest(conn, status=None):
    if status:
        return conn.execute('SELECT * FROM radar_runs WHERE status = ? ORDER BY id DESC LIMIT 1',
                            (status,)).fetchone()
    return conn.execute('SELECT * FROM radar_runs ORDER BY id DESC LIMIT 1').fetchone()


def _running(conn):
    row = _latest(conn, 'running')
    if row and time.time() - (row['heartbeat'] or 0) < RUN_STALE_SECONDS:
        return row
    return None


def _blocker(conn, trigger, now):
    """
    Why an automatic refresh should not start now, or None. 'view' and 'tick'
    (Turtle Live's clock, jobs.tick) run once a day from 08:00; 'schedule' (a
    direct /live/cron/radar call) runs unless a refresh finished in the last 30
    minutes.
    """
    last = _latest(conn)
    if trigger in ('view', 'tick') and last and last['status'] == 'failed':
        started = clock.parse(last['started_at'])
        if started and (now - started).total_seconds() < VIEW_RETRY_AFTER:
            return 'the last attempt failed a few minutes ago'
    done = _latest(conn, 'done')
    started = clock.parse(done['started_at']) if done else None
    if trigger == 'schedule':
        if started and (now - started).total_seconds() < SCHEDULE_MIN_GAP:
            return 'refreshed less than 30 minutes ago'
        return None
    if started and started >= last_refresh_point(now):
        return 'already up to date'
    return None


def try_start(trigger, force=False, run_async=True):
    """Claim and start a refresh. Returns (run_id, None) or (None, reason)."""
    now = clock.now_ist()
    stamp = clock.fmt(now)
    conn = _autocommit_conn()
    try:
        conn.execute('BEGIN IMMEDIATE')
        current = _latest(conn, 'running')
        if current and time.time() - (current['heartbeat'] or 0) < RUN_STALE_SECONDS:
            conn.execute('ROLLBACK')
            return None, 'a refresh is already running'
        if current:
            conn.execute("UPDATE radar_runs SET status = 'failed', finished_at = ?, "
                         "message = 'Stopped responding (the server may have restarted)' "
                         "WHERE status = 'running'", (stamp,))
        if not force:
            reason = _blocker(conn, trigger, now)
            if reason:
                conn.execute('COMMIT')
                return None, reason
        if eod_lock_held(conn):
            if trigger not in ('view', 'tick'):
                conn.execute("INSERT INTO radar_runs (trigger, status, started_at, finished_at, message) "
                             "VALUES (?, 'skipped', ?, ?, ?)",
                             (trigger, stamp, stamp, 'Skipped: an EOD scan or profit refresh was running'))
            conn.execute('COMMIT')
            return None, 'an EOD scan or profit refresh is running'
        cur = conn.execute("INSERT INTO radar_runs (trigger, status, started_at, heartbeat, message) "
                           "VALUES (?, 'running', ?, ?, 'Starting...')", (trigger, stamp, time.time()))
        run_id = cur.lastrowid
        conn.execute('COMMIT')
    except Exception:
        try:
            conn.execute('ROLLBACK')
        except sqlite3.Error:
            pass
        raise
    finally:
        conn.close()
    if run_async:
        threading.Thread(target=execute_run, args=(run_id,), daemon=True,
                         name=f'radar-{run_id}').start()
    else:
        execute_run(run_id)
    return run_id, None


def maybe_auto_run(trigger='view'):
    """Start the day's refresh if it hasn't happened yet (a page view, or the clock's tick)."""
    now = clock.now_ist()
    conn = get_db()
    try:
        if _running(conn) or _blocker(conn, trigger, now):
            return None
    except sqlite3.OperationalError:
        return None
    finally:
        conn.close()
    run_id, _ = try_start(trigger)
    return run_id


def _beat(run_id, message):
    conn = get_db()
    try:
        conn.execute('UPDATE radar_runs SET heartbeat = ?, message = ? WHERE id = ?',
                     (time.time(), message, run_id))
        conn.commit()
    finally:
        conn.close()


def _fail(run_id, message):
    conn = get_db()
    try:
        conn.execute("UPDATE radar_runs SET status = 'failed', finished_at = ?, message = ? WHERE id = ?",
                     (clock.fmt(clock.now_ist()), message, run_id))
        conn.commit()
    finally:
        conn.close()


def holding_kinds(conn):
    """{symbol: 'stock' | 'etf'} for everything the funds hold that gets rated."""
    kinds = {}
    for items in get_fund_holdings(conn).values():
        for item in items:
            if item['kind'] in ('stock', 'etf'):
                kinds[item['symbol']] = item['kind']
    return kinds


def execute_run(run_id):
    """Refresh every fund holding's readings. Never raises; failures are recorded."""
    try:
        now = clock.now_ist()
        conn = get_db()
        try:
            kinds = holding_kinds(conn)
        finally:
            conn.close()
        symbols = sorted(kinds)
        if not symbols:
            _fail(run_id, 'No fund holdings uploaded yet (Tools → Fund & F&O Lists).')
            return

        _beat(run_id, f'Downloading prices for {len(symbols)} holdings...')
        frames = download_history(symbols, settled_cutoff(now))
        sessions = load_special_sessions()
        missing_special = {}
        for sym, frame in list(frames.items()):
            frames[sym], missing_special[sym] = add_special_sessions(sym, frame, sessions)
        if not frames:
            _fail(run_id, 'No prices came back from Yahoo Finance (network or Yahoo problem).')
            return

        notes = []
        try:
            nifty = fetch_nifty_live()
        except Exception as e:
            # RS is only shown, never scored, so the radar still stands without it.
            # There is no substitute index: RS reads N/A instead.
            logger.error('Radar: Nifty 500 unavailable: %s', e)
            nifty = None
            notes.append('Nifty 500 unavailable, so RS is blank')

        _beat(run_id, 'Checking profit history...')
        profit = profit_info([s for s in symbols if kinds[s] == 'stock'])

        rows = [compute_symbol(s, kinds[s], frames.get(s), nifty, profit.get(s),
                               missing_special.get(s)) for s in symbols]
        missing = [r['symbol'] for r in rows if r.get('error')]
        if missing:
            notes.append(f"no prices for {', '.join(missing)}")
        sessions = [r['session'] for r in rows if r.get('session')]
        _publish(run_id, rows, max(sessions) if sessions else None, notes)
        _build_cards()
    except Exception as e:
        logger.exception('Radar refresh %s failed', run_id)
        _fail(run_id, f'Refresh failed: {e}')


def _build_cards():
    """The holdings' stock cards follow each refresh (see card.py). Never raises."""
    try:
        from .card import build_due
        build_due()
    except Exception:
        logger.exception('Radar: building stock cards failed')


def download_history(symbols, cutoff):
    """{symbol: daily OHLCV frame} up to `cutoff`, unadjusted, oldest first."""
    out = {}
    for i in range(0, len(symbols), BATCH_SIZE):
        batch = symbols[i:i + BATCH_SIZE]
        try:
            data = yf.download([f'{s}.NS' for s in batch], period=HISTORY, interval='1d',
                               auto_adjust=False, progress=False)
        except Exception as e:
            logger.error('Radar download failed: %s', e)
            continue
        if data is None or data.empty:
            continue
        for sym in batch:
            try:
                frame = _symbol_frame(data, f'{sym}.NS')
                if frame is None:
                    continue
                frame = frame[['Open', 'High', 'Low', 'Close', 'Volume']].dropna(
                    subset=['High', 'Low', 'Close'])
                frame.index = pd.to_datetime(frame.index).normalize()
                frame = frame[[ix.date() <= cutoff for ix in frame.index]]
                if not frame.empty:
                    out[sym] = frame
            except Exception as e:
                logger.warning('Radar: could not read %s: %s', sym, e)
    return out


def profit_info(symbols):
    """{symbol: {'qtr_ath', 'latest', 'peak', 'quarters'}} from profit_history."""
    from profit_scanner import classify_many, get_series
    if not symbols:
        return {}
    verdicts = classify_many(symbols)
    out = {}
    conn = get_db()
    try:
        for sym in symbols:
            q = [v for _, v in get_series(conn, sym, 'Q')]
            out[sym] = {'qtr_ath': verdicts.get(sym.upper(), {}).get('profit_qtr_ath', 'N/A'),
                        'latest': q[-1] if q else None, 'peak': max(q) if q else None,
                        'quarters': len(q)}
    finally:
        conn.close()
    return out


def load_special_sessions(path=None):
    """{'YYYY-MM-DD': {'name', 'candles': {symbol: [o, h, l, c, v]}}} from special_sessions.json."""
    try:
        with open(path or SPECIAL_SESSIONS_FILE) as f:
            return json.load(f).get('sessions', {})
    except (OSError, ValueError) as e:
        logger.error('Radar: could not read the special-session candles: %s', e)
        return {}


def add_special_sessions(symbol, frame, sessions):
    """
    Insert stored candles for special sessions (Diwali Muhurat trading) that
    Yahoo's history leaves out, so the indicators see the same bars as
    TradingView. A day Yahoo already has is left alone.

    Returns (frame, missing): `missing` lists recent special days inside the
    frame's range with no stored candle for this symbol, which the page flags.
    """
    missing = []
    if frame is None or frame.empty or not sessions:
        return frame, missing
    first, last = frame.index[0].date(), frame.index[-1].date()
    for day_str, session in sorted(sessions.items()):
        try:
            day = date.fromisoformat(day_str)
        except ValueError:
            continue
        if not first <= day <= last:
            continue
        stamp = pd.Timestamp(day)
        if frame.index.tz is not None:
            stamp = stamp.tz_localize(frame.index.tz)
        if stamp in frame.index:
            continue
        candle = (session.get('candles') or {}).get(symbol)
        if not candle:
            if (last - day).days <= SPECIAL_WARN_DAYS:
                missing.append({'date': day_str, 'name': session.get('name', 'special session')})
            continue
        o, h, l, c, v = candle
        frame = frame.copy()
        frame.loc[stamp, ['Open', 'High', 'Low', 'Close', 'Volume']] = [o, h, l, c, v]
        frame = frame.sort_index()
    return frame, missing


def compute_symbol(symbol, kind, frame, nifty, profit, special_missing=None):
    """One holding's readings from its daily bars. Pure: no I/O."""
    row = {'symbol': symbol, 'kind': kind}
    if special_missing:
        row['special_missing'] = special_missing
    if kind == 'stock':
        row['profit'] = profit or {'qtr_ath': 'N/A', 'latest': None, 'peak': None, 'quarters': 0}
    if frame is None or len(frame) < 2:
        row['error'] = 'No price data from Yahoo Finance'
        return row
    high = [float(v) for v in frame['High']]
    low = [float(v) for v in frame['Low']]
    close = [float(v) for v in frame['Close']]
    dates = [ix.date().isoformat() for ix in frame.index]
    row.update(session=dates[-1], close=round(close[-1], 2), prev_close=round(close[-2], 2),
               bars=len(close))

    if len(close) >= ST_PERIOD:
        st, direction = supertrend(high, low, close, ST_FACTOR, ST_PERIOD)
        row['supertrend'] = round(st[-1], 2)
        row['st_dir'] = direction[-1]
        flipped = next((i for i in range(len(direction) - 1, ST_PERIOD - 1, -1)
                        if direction[i] != direction[i - 1]), None)
        row['st_since'] = dates[flipped] if flipped is not None else None
    pivots = zigzag(high, low, ZZ_DEVIATION, ZZ_DEPTH)
    swing, turn = turned_swing_low(pivots)
    if swing:
        row['swing_low'] = round(swing['price'], 2)
        row['swing_low_date'] = dates[swing['index']]
        row['swing_turn_high'] = round(turn['price'], 2)
        row['swing_turn_date'] = dates[turn['index']]
    if pivots and not pivots[-1]['is_high']:
        # The open low at the end of the line: shown for information, not rated.
        row['swing_low_open'] = round(pivots[-1]['price'], 2)
        row['swing_low_open_date'] = dates[pivots[-1]['index']]

    row.update(rs=None, rs_ath=None, rs_window=None, rs_anchor_date=None)
    if nifty is not None:
        closes = frame['Close'].astype(float)
        rs = calculate_rs_outperformance(closes.iloc[:-1], float(closes.iloc[-1]),
                                         closes.index[-1], nifty)
        row.update(rs=rs.get('current_rs'), rs_ath=rs.get('ath_rs'),
                   rs_window=rs.get('rs_window'), rs_anchor_date=rs.get('rs_anchor_date'))
    return row


def _computed(row, field):
    return row.get('st_dir') if field == 'supertrend' else row.get('swing_low')


def _publish(run_id, rows, session, notes):
    """Rows, override reverts and 'done' in one transaction; then prune."""
    stamp = clock.fmt(clock.now_ist())
    conn = get_db()
    try:
        conn.execute('DELETE FROM radar_results WHERE run_id = ?', (run_id,))
        conn.executemany('INSERT INTO radar_results (run_id, symbol, data) VALUES (?, ?, ?)',
                         [(run_id, r['symbol'], json.dumps(r, default=str)) for r in rows])
        by_symbol = {r['symbol']: r for r in rows}
        for o in conn.execute("SELECT * FROM radar_overrides WHERE status = 'active'").fetchall():
            row = by_symbol.get(o['symbol'])
            new = _computed(row, o['field']) if row and not row.get('error') else None
            if new is None:
                continue        # no fresh reading: the override stays
            if o['basis'] is None or abs(float(new) - float(o['basis'])) > 1e-9:
                conn.execute("UPDATE radar_overrides SET status = 'reverted', reverted_at = ?, "
                             "new_basis = ? WHERE symbol = ? AND field = ?",
                             (stamp, new, o['symbol'], o['field']))
        ok = sum(1 for r in rows if not r.get('error'))
        message = f'{ok} of {len(rows)} holdings read' + (f" ({'; '.join(notes)})" if notes else '')
        conn.execute("UPDATE radar_runs SET status = 'done', finished_at = ?, heartbeat = ?, "
                     "message = ?, session_date = ?, symbols = ? WHERE id = ?",
                     (stamp, time.time(), message, session, len(rows), run_id))
        conn.commit()
    finally:
        conn.close()
    _prune()


def _prune():
    conn = get_db()
    try:
        keep = [r['id'] for r in conn.execute(
            "SELECT id FROM radar_runs WHERE status = 'done' ORDER BY id DESC LIMIT ?", (KEEP_DONE_RUNS,))]
        keep += [r['id'] for r in conn.execute("SELECT id FROM radar_runs WHERE status = 'running'")]
        if keep:
            marks = ','.join('?' * len(keep))
            conn.execute(f'DELETE FROM radar_results WHERE run_id NOT IN ({marks})', keep)
            cutoff = clock.fmt(clock.now_ist() - timedelta(days=KEEP_RUN_LOG_DAYS))
            conn.execute(f'DELETE FROM radar_runs WHERE started_at < ? AND id NOT IN ({marks})',
                         [cutoff] + keep)
        conn.commit()
    finally:
        conn.close()


# ------------------------------------------------------------------ overrides

def latest_reading(conn, symbol):
    done = _latest(conn, 'done')
    if not done:
        return None
    row = conn.execute('SELECT data FROM radar_results WHERE run_id = ? AND symbol = ?',
                       (done['id'], symbol)).fetchone()
    return json.loads(row['data']) if row else None


def set_override(conn, symbol, field, value, user):
    """Set (value) or remove (value None) an override. Returns an error string or None."""
    if field not in FIELDS:
        return 'Unknown field.'
    if value is None:
        conn.execute('DELETE FROM radar_overrides WHERE symbol = ? AND field = ?', (symbol, field))
        conn.commit()
        return None
    try:
        value = float(value)
    except (TypeError, ValueError):
        return 'Not a number.'
    if field == 'supertrend' and value not in (-1.0, 1.0):
        return 'Supertrend must be positive (-1) or negative (1).'
    if field == 'swing_low' and not value > 0:
        return 'The swing low must be a positive price.'
    reading = latest_reading(conn, symbol)
    if reading is None or reading.get('error'):
        return 'No reading for this symbol yet; refresh first.'
    conn.execute(
        'INSERT OR REPLACE INTO radar_overrides (symbol, field, value, basis, set_at, set_by, status) '
        "VALUES (?, ?, ?, ?, ?, ?, 'active')",
        (symbol, field, value, _computed(reading, field), clock.fmt(clock.now_ist()), user))
    conn.commit()
    return None


# ------------------------------------------------------------------ reading

def score_row(row, overrides):
    """
    Effective values (after overrides) and the three scores. A check scores 1
    only when it is shown to be healthy; missing data scores 0.
    """
    sym = row['symbol']
    out = dict(row)
    ov_st = overrides.get((sym, 'supertrend'))
    ov_sl = overrides.get((sym, 'swing_low'))
    st_dir = ov_st['value'] if ov_st and ov_st['status'] == 'active' else row.get('st_dir')
    swing_low = ov_sl['value'] if ov_sl and ov_sl['status'] == 'active' else row.get('swing_low')
    close = row.get('close')
    out['st_dir_eff'] = int(st_dir) if st_dir is not None else None
    out['swing_low_eff'] = swing_low
    out['swing_pct'] = (round((close / swing_low - 1) * 100, 2)
                        if close is not None and swing_low else None)
    out['overrides'] = {f: dict(overrides[(sym, f)]) for f in FIELDS if (sym, f) in overrides}

    scores = {}
    if row['kind'] == 'stock':
        scores['profit'] = 1 if (row.get('profit') or {}).get('qtr_ath') == 'Y' else 0
    scores['supertrend'] = 1 if out['st_dir_eff'] == -1 else 0
    scores['swing'] = 1 if (close is not None and swing_low is not None and close >= swing_low) else 0
    out['scores'] = scores
    out['total'] = sum(scores.values())
    out['max_total'] = len(scores)
    out['flagged'] = out['total'] <= FLAG_AT_MOST
    return out


def _run_view(row):
    if not row:
        return None
    finished = clock.parse(row['finished_at'])
    return {'id': row['id'], 'trigger': row['trigger'], 'started_at': row['started_at'],
            'finished_at': row['finished_at'],
            'finished_epoch': finished.timestamp() if finished else None,
            'session_date': row['session_date'], 'symbols': row['symbols'], 'message': row['message']}


def state(public=False):
    now = clock.now_ist()
    conn = get_db()
    try:
        done = _latest(conn, 'done')
        running = _running(conn)
        last = _latest(conn)
        readings = {}
        if done:
            readings = {r['symbol']: json.loads(r['data']) for r in conn.execute(
                'SELECT symbol, data FROM radar_results WHERE run_id = ?', (done['id'],))}
        overrides = {(o['symbol'], o['field']): dict(o)
                     for o in conn.execute('SELECT * FROM radar_overrides')}
        holdings = get_fund_holdings(conn)
        from .card import summaries
        names = summaries(conn)

        funds = []
        for code, name in FUNDS:
            rows = []
            for pos, item in enumerate(holdings.get(code, [])):
                sym, kind = item['symbol'], item['kind']
                if kind == 'cash':
                    rows.append({'symbol': sym, 'kind': 'cash', 'position': pos})
                    continue
                reading = readings.get(sym) or {'symbol': sym, 'kind': kind,
                                                'error': 'Not refreshed since this holding was added'}
                if reading.get('kind') != kind:
                    reading = dict(reading, kind=kind)
                scored = score_row(reading, overrides)
                scored['position'] = pos
                scored['name'] = (names.get(sym) or {}).get('name')
                rows.append(scored)
            rated = [r for r in rows if r['kind'] != 'cash']
            funds.append({
                'code': code, 'name': name, 'rows': rows,
                'counts': {'stocks': sum(1 for r in rows if r['kind'] == 'stock'),
                           'etfs': sum(1 for r in rows if r['kind'] == 'etf'),
                           'flagged': sum(1 for r in rated if r['flagged'])},
            })

        problem = None
        if last and last['status'] in ('failed', 'skipped') and (not done or last['id'] > done['id']):
            problem = {'status': last['status'], 'at': last['started_at'], 'message': last['message']}
        out = {
            'now': clock.fmt(now), 'now_epoch': now.timestamp(),
            'run': _run_view(done),
            'running': ({'id': running['id'], 'started_at': running['started_at'],
                         'message': running['message']} if running else None),
            'problem': problem,
            'next_refresh': clock.fmt(next_refresh_point(now)),
            'funds': funds,
            'reverted': sum(1 for o in overrides.values() if o['status'] == 'reverted'),
        }
        if public:
            for fund in funds:              # who set an override is for the logged-in page
                for r in fund['rows']:
                    for o in (r.get('overrides') or {}).values():
                        o.pop('set_by', None)
        else:
            out['runs_log'] = [dict(r) for r in conn.execute(
                'SELECT id, trigger, status, started_at, finished_at, symbols, message '
                'FROM radar_runs ORDER BY id DESC LIMIT 10')]
        return out
    finally:
        conn.close()
