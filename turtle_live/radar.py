"""
Exit Radar: a daily health check of every stock and ETF our funds hold.

Three checks, each scoring 1 when healthy and 0 when flagged (only a check
that is shown to be healthy scores 1; no data counts as flagged):

  profit      latest quarter's profit is its all-time high (profit_history).
              Stocks only.
  supertrend  ta.supertrend(4, 15) on daily bars is in an uptrend.
  swing       close is at or above the ZigZag swing low (TradingView/ZigZag/9,
              5% deviation, pivot legs 9) right before the last all-time high
              the stock closed above. Later lows don't matter. Trading above
              that high without closing above it changes nothing; a close above
              it moves the level (indicators.ath_swing_low).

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
in one transaction, the page shows the latest finished run). There are two kinds:

  settled  once a day from 08:00 IST, on the previous session's close (every
           day, so Saturday's picks up Friday). Reads each stock's whole price
           history, drops overrides whose computed value changed, and is what
           the stock cards are built from.
  live     weekdays 09:15-16:15, every 15 minutes like the scan: today's price
           so far as the last bar. Continues from the all-time high the settled
           run found (`ath` in each row), so two years of prices are enough,
           and never drops an override: a check can flip back by the close.
           With no bar for today (a holiday) it publishes nothing ('no_data').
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
from . import engine
from .engine import eod_lock_held
from .indicators import ath_swing_low, supertrend, zigzag
from .lists import FUNDS, get_fund_holdings

logger = logging.getLogger(__name__)

ST_FACTOR, ST_PERIOD = 4.0, 15          # Supertrend (ATR length 15, factor 4)
ZZ_DEVIATION, ZZ_DEPTH = 5.0, 9         # ZigZag: 5% deviation, pivot legs 9
HISTORY = 'max'                         # the all-time high can be years back
LIVE_HISTORY = '2y'                     # ~495 bars; Supertrend and ZigZag settle after ~150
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


def _settled_due(conn, now):
    """True until the daily refresh for the latest 08:00 has run."""
    row = conn.execute("SELECT started_at FROM radar_runs WHERE status = 'done' AND COALESCE(live, 0) = 0 "
                       'ORDER BY id DESC LIMIT 1').fetchone()
    started = clock.parse(row['started_at']) if row else None
    return not started or started < last_refresh_point(now)


def is_live_run(conn, now):
    """Which kind a run starting now is: live in market hours, once the day's settled run is in."""
    return clock.in_scan_window(now, end=clock.SCHEDULE_GRACE_END) and not _settled_due(conn, now)


def _live_blocker(conn, trigger, now):
    """In market hours: a run every 15 minutes, hourly on a holiday (the scan's own rhythm)."""
    if trigger == 'view' and not clock.in_scan_window(now):
        return 'the last update of the day has passed'
    last, done = _latest(conn), _latest(conn, 'done')
    if last and last['status'] == 'no_data':
        started = clock.parse(last['started_at'])
        if started and started.date() == now.date():
            wait = (engine.NO_SESSION_RETRY_AFTER if started.time() >= engine.HOLIDAY_CHECK_AFTER
                    else engine.VIEW_RETRY_AFTER)
            if (now - started).total_seconds() < wait:
                return 'no prices for today yet (a market holiday?)'
    finished = clock.parse(done['finished_at']) if done and done['live'] else None
    gap = engine.VIEW_REFRESH_AFTER if trigger == 'view' else engine.SCHEDULE_MIN_GAP
    if finished and (now - finished).total_seconds() < gap:
        return 'the latest readings are still fresh'
    return None


def _blocker(conn, trigger, now):
    """
    Why an automatic refresh should not start now, or None. 'view' and 'tick'
    (Turtle Live's clock, jobs.tick) run once a day from 08:00 and every 15
    minutes in market hours; 'schedule' (a direct /live/cron/radar call) runs
    outside them unless a refresh finished in the last 30 minutes.
    """
    last = _latest(conn)
    if trigger in ('view', 'tick') and last and last['status'] == 'failed':
        started = clock.parse(last['started_at'])
        if started and (now - started).total_seconds() < VIEW_RETRY_AFTER:
            return 'the last attempt failed a few minutes ago'
    if is_live_run(conn, now):
        return _live_blocker(conn, trigger, now)
    done = _latest(conn, 'done')
    started = clock.parse(done['started_at']) if done else None
    if trigger == 'schedule':
        if started and (now - started).total_seconds() < SCHEDULE_MIN_GAP:
            return 'refreshed less than 30 minutes ago'
        return None
    return None if _settled_due(conn, now) else 'already up to date'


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
        cur = conn.execute("INSERT INTO radar_runs (trigger, status, started_at, heartbeat, message, live) "
                           "VALUES (?, 'running', ?, ?, 'Starting...', ?)",
                           (trigger, stamp, time.time(), int(is_live_run(conn, now))))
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


def _no_data(run_id, session):
    """A live run that found no bar for today: publish nothing, keep the last readings up."""
    conn = get_db()
    try:
        conn.execute("UPDATE radar_runs SET status = 'no_data', finished_at = ?, session_date = ?, message = ? "
                     'WHERE id = ?', (clock.fmt(clock.now_ist()), session, 'No prices for today yet.', run_id))
        conn.commit()
    finally:
        conn.close()


def _prior_highs(conn):
    """{symbol: its all-time-high state as of the last settled close}, carried by every run's rows."""
    done = _latest(conn, 'done')
    out = {}
    if done:
        for r in conn.execute('SELECT symbol, data FROM radar_results WHERE run_id = ?', (done['id'],)):
            ath = json.loads(r['data']).get('ath')
            if ath:
                out[r['symbol']] = ath
    return out


def execute_run(run_id):
    """Refresh every fund holding's readings. Never raises; failures are recorded."""
    with engine.price_turn(lambda message: _beat(run_id, message)):
        _execute_run(run_id)


def _execute_run(run_id):
    try:
        now = clock.now_ist()
        today = now.date().isoformat()
        conn = get_db()
        try:
            kinds = holding_kinds(conn)
            live = bool(conn.execute('SELECT live FROM radar_runs WHERE id = ?', (run_id,)).fetchone()['live'])
            prior = _prior_highs(conn) if live else {}
            typed = typed_supertrends(conn)
        finally:
            conn.close()
        symbols = sorted(kinds)
        if not symbols:
            _fail(run_id, 'No fund holdings uploaded yet (Tools → Fund & F&O Lists).')
            return

        _beat(run_id, f'Downloading prices for {len(symbols)} holdings...')
        if live:
            known = [s for s in symbols if s in prior]
            frames = {**download_history(known, now.date(), LIVE_HISTORY),
                      **download_history([s for s in symbols if s not in prior], now.date())}
        else:
            frames = download_history(symbols, settled_cutoff(now))
        sessions = load_special_sessions()
        missing_special = {}
        for sym, frame in list(frames.items()):
            frames[sym], missing_special[sym] = add_special_sessions(sym, frame, sessions)
        if not frames:
            _fail(run_id, 'No prices came back from Yahoo Finance (network or Yahoo problem).')
            return
        newest = max(f.index[-1] for f in frames.values()).date().isoformat()
        if live and newest != today:
            _no_data(run_id, newest)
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

        rows = [compute_symbol(s, kinds[s], frames.get(s), nifty, profit.get(s), missing_special.get(s),
                               prior=prior.get(s), open_day=today if live else None, typed=typed.get(s))
                for s in symbols]
        missing = [r['symbol'] for r in rows if r.get('error')]
        if missing:
            notes.append(f"no prices for {', '.join(missing)}")
        sessions = [r['session'] for r in rows if r.get('session')]
        _publish(run_id, rows, max(sessions) if sessions else None, notes, live)
        if not live:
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


def download_history(symbols, cutoff, period=HISTORY):
    """{symbol: daily OHLCV frame} up to `cutoff`, unadjusted, oldest first."""
    out = {}
    for i in range(0, len(symbols), BATCH_SIZE):
        batch = symbols[i:i + BATCH_SIZE]
        try:
            data = yf.download([f'{s}.NS' for s in batch], period=period, interval='1d',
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


def _continue_from(prior, dates, close):
    """
    `prior` ready to continue on this frame, or None if it can't be. Yahoo
    restates old prices after a split or bonus, so the stored levels are scaled
    by what that day's close became.
    """
    if not prior or prior.get('session') not in dates:
        return None
    ratio = close[dates.index(prior['session'])] / prior['close']
    if abs(ratio - 1) < 0.005:
        return prior
    return dict(prior, **{k: prior[k] * ratio for k in ('ref', 'low', 'touch') if prior.get(k)})


def _own_supertrend(typed, dates, high, low, close):
    """
    Today's reading of a Supertrend value typed on the radar: the line started
    at that value on the bar it was typed for, moved by the indicator's own
    rules since. None if this frame doesn't reach back to that bar.
    """
    start = next((i for i in range(len(dates) - 1, -1, -1) if dates[i] <= typed['session']), None)
    if start is None or start < ST_PERIOD:
        return None
    value = typed['value']
    if typed.get('ref_session') in dates and typed.get('ref_close'):     # restated after a split or bonus
        ratio = close[dates.index(typed['ref_session'])] / typed['ref_close']
        value = value if abs(ratio - 1) < 0.005 else value * ratio
    line, direction = supertrend(high, low, close, ST_FACTOR, ST_PERIOD, start=(start, value, typed['dir']))
    flipped = next((i for i in range(len(close) - 1, start, -1) if direction[i] != direction[i - 1]), None)
    return {'set_at': typed['set_at'], 'line': round(line[-1], 2), 'dir': direction[-1],
            'since': dates[flipped] if flipped is not None else None}


def compute_symbol(symbol, kind, frame, nifty, profit, special_missing=None, prior=None, open_day=None,
                   typed=None):
    """
    One holding's readings from its daily bars. Pure: no I/O.

    `prior` is the all-time-high state of the last settled run, for a frame too
    short to hold the high itself. `open_day` is today in a live run: its bar
    counts for the readings but not for the state carried on in row['ath'].
    `typed` is a Supertrend value set by hand (typed_supertrends).
    """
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
        own = _own_supertrend(typed, dates, high, low, close) if typed else None
        if own:
            row['st_own'] = own
    pivots = zigzag(high, low, ZZ_DEVIATION, ZZ_DEPTH)
    settled = len(close) - 1 if dates[-1] == open_day else len(close)
    if settled:
        state = ath_swing_low(dates, high, low, close, pivots, upto=settled,
                              prior=_continue_from(prior, dates, close))
        row['ath'] = dict(state, session=dates[settled - 1], close=close[settled - 1])
        if settled < len(close):
            state = ath_swing_low(dates, high, low, close, pivots, prior=row['ath'])
        if state['low'] is not None:
            row['swing_low'], row['swing_low_date'] = round(state['low'], 2), state['low_date']
        row['ath_ref'], row['ath_ref_date'] = round(state['ref'], 2), state['ref_date']
        if state['touch'] is not None:
            row['ath_touch'], row['ath_touch_date'] = round(state['touch'], 2), state['touch_date']

    row.update(rs=None, rs_ath=None, rs_window=None, rs_anchor_date=None)
    if nifty is not None:
        closes = frame['Close'].astype(float)
        rs = calculate_rs_outperformance(closes.iloc[:-1], float(closes.iloc[-1]),
                                         closes.index[-1], nifty)
        row.update(rs=rs.get('current_rs'), rs_ath=rs.get('ath_rs'),
                   rs_window=rs.get('rs_window'), rs_anchor_date=rs.get('rs_anchor_date'))
    return row


def _side(price, line):
    """-1 (positive) with the price at or above the Supertrend line, else 1 (negative)."""
    return -1 if price >= line else 1


def _computed(row, field):
    return row.get('st_dir') if field == 'supertrend' else row.get('swing_low')


def _publish(run_id, rows, session, notes, live=False):
    """Rows, override reverts (settled runs only) and 'done' in one transaction; then prune."""
    stamp = clock.fmt(clock.now_ist())
    conn = get_db()
    try:
        conn.execute('DELETE FROM radar_results WHERE run_id = ?', (run_id,))
        conn.executemany('INSERT INTO radar_results (run_id, symbol, data) VALUES (?, ?, ?)',
                         [(run_id, r['symbol'], json.dumps(r, default=str)) for r in rows])
        by_symbol = {r['symbol']: r for r in rows}
        active = [] if live else conn.execute("SELECT * FROM radar_overrides WHERE status = 'active'").fetchall()
        for o in active:
            row = by_symbol.get(o['symbol'])
            if o['seed']:       # a Supertrend value: over once the app's own line is the same
                own = (row or {}).get('st_own')
                if own and own['set_at'] == o['set_at'] and (own['line'], own['dir']) == (row['supertrend'], row['st_dir']):
                    conn.execute('DELETE FROM radar_overrides WHERE symbol = ? AND field = ?',
                                 (o['symbol'], o['field']))
                continue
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


def typed_supertrends(conn):
    """{symbol: the Supertrend value typed for it and the bar it starts on}."""
    return {o['symbol']: dict(json.loads(o['seed']), value=o['value'], set_at=o['set_at'])
            for o in conn.execute("SELECT * FROM radar_overrides WHERE field = 'supertrend' "
                                  "AND status = 'active' AND seed IS NOT NULL")}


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
    if not 0 < value < float('inf'):
        return f"The {'Supertrend' if field == 'supertrend' else 'swing low'} must be a positive price."
    reading = latest_reading(conn, symbol)
    if reading is None or reading.get('error'):
        return 'No reading for this symbol yet; refresh first.'
    seed = None
    if field == 'supertrend':
        price, settled = reading['close'], reading.get('ath') or {}
        if not price / 3 <= value <= price * 3:
            return f'{value:g} is too far from the price ({price:g}).'
        seed = json.dumps({'session': reading['session'], 'dir': _side(price, value),
                           'ref_session': settled.get('session'), 'ref_close': settled.get('close')})
    conn.execute(
        'INSERT OR REPLACE INTO radar_overrides (symbol, field, value, basis, set_at, set_by, status, seed) '
        "VALUES (?, ?, ?, ?, ?, ?, 'active', ?)",
        (symbol, field, value, _computed(reading, field), clock.fmt(clock.now_ist()), user, seed))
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
    swing_low = ov_sl['value'] if ov_sl and ov_sl['status'] == 'active' else row.get('swing_low')
    close = row.get('close')
    st_line, st_dir, st_since = row.get('supertrend'), row.get('st_dir'), row.get('st_since')
    if ov_st and ov_st['status'] == 'active':
        own = row.get('st_own') or {}
        if not ov_st.get('seed'):                       # an older override: the rating alone
            st_dir, st_since = ov_st['value'], None
        elif own.get('set_at') == ov_st['set_at']:      # trailed by the latest run
            st_line, st_dir, st_since = own['line'], own['dir'], own['since']
        elif close is not None:                         # typed since that run
            st_line, st_dir, st_since = ov_st['value'], _side(close, ov_st['value']), None
    out['st_eff'], out['st_since_eff'] = st_line, st_since
    out['st_dir_eff'] = int(st_dir) if st_dir is not None else None
    out['swing_low_eff'] = swing_low
    out['swing_pct'] = (round((close / swing_low - 1) * 100, 2)
                        if close is not None and swing_low else None)
    out['overrides'] = {f: {k: v for k, v in overrides[(sym, f)].items() if k != 'seed'}
                        for f in FIELDS if (sym, f) in overrides}
    if ov_st:
        out['overrides']['supertrend']['trails'] = bool(ov_st.get('seed'))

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
    return {'id': row['id'], 'trigger': row['trigger'], 'live': bool(row['live']),
            'started_at': row['started_at'], 'finished_at': row['finished_at'],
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
            'market_phase': clock.market_phase(now),
            'next_refresh': clock.fmt(min(next_refresh_point(now), clock.next_scheduled_run(now))),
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
