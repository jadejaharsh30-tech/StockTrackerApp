"""
Live ATH Scanner engine.

Same rules as the EOD scanner, separate state. Detection and analysis are the
EOD engine's own shared functions (scanner_engine.detect_ath_hits /
analyse_hits / annotate_profit_flags), so the two scanners cannot drift apart.
What differs is only what is written:

  * never ath_tracking_table (baselines, today_ath) and never the EOD result
    tables; a live run only writes live_runs / live_results;
  * a run commits all of its rows and flips itself to 'done' in one
    transaction, and readers only ever show the latest 'done' run, so the
    previous results stay on screen until a new run has fully finished.

Runs start from three places: the GitHub Actions schedule ('schedule'), a
viewer opening the page when results are stale ('view'), and the Run Scan Now
button ('manual'). All of them go through try_start(), which claims the run
inside a write transaction so two can never run at once.

Only TODAY's candles are judged. Before the first trade, on a holiday or at a
weekend, the latest bar belongs to an earlier session, and its high may
already be the baseline (EOD Sync or the morning job raised it from that very
bar), so it would show up as a hit that never triggered. A run that finds no
bar for today is recorded as 'no_data' and the previous results stay up.
"""
import json
import logging
import sqlite3
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, time as dtime

from scanner_engine import (analyse_hits, annotate_profit_flags, detect_ath_hits,
                            fetch_nifty_live, get_current_ath_map,
                            get_profit_tracker_tickers)
from trade_rules import TRACKED_CATEGORIES, final_trigger, get_investment_category

from . import clock
from .db import db_path, get_db
from .lists import TM_NAME, get_futures, get_tm_industries, get_tm_symbols, holdings_by_symbol
from .settings import get_json, get_setting, owner_info, owner_user_id

logger = logging.getLogger(__name__)

RUN_STALE_SECONDS = 10 * 60      # a 'running' run silent this long is dead
VIEW_REFRESH_AFTER = 15 * 60     # a viewer starts a run once results are this old
SCHEDULE_MIN_GAP = 10 * 60       # a schedule call is skipped if a run finished this recently
VIEW_RETRY_AFTER = 5 * 60        # a viewer retries this long after a failed / no-data attempt
NO_SESSION_RETRY_AFTER = 60 * 60  # no bar for today by 10:00: probably a holiday, check hourly
KEEP_DONE_RUNS = 2               # result rows kept for this many completed runs
KEEP_RUN_LOG_DAYS = 14
HOLIDAY_CHECK_AFTER = dtime(10, 0)  # by now a trading day has its own bar
EOD_LOCK_MINUTES = 30            # matches scanner_status.STALE_AFTER_SECONDS

SECTION_ORDER = ('go_fund', 'go_prop', 'at_ath', 'no_entry')


# ------------------------------------------------------------------ helpers

# The scan and the radar both download from Yahoo every 15 minutes, started by
# the same tick. They take turns: older yfinance versions keep a download's
# state in module globals, so two at once can mix their results.
_price_lock = threading.Lock()


@contextmanager
def price_turn(beat):
    """Wait for the other price job, keeping this run's heartbeat fresh. Never waits past 10 minutes."""
    got = False
    for _ in range(40):
        got = _price_lock.acquire(timeout=15)
        if got:
            break
        beat('Waiting for the other price update...')
    try:
        yield
    finally:
        if got:
            _price_lock.release()


def _autocommit_conn():
    """Connection with manual transactions, for the BEGIN IMMEDIATE claim."""
    conn = sqlite3.connect(db_path(), timeout=30, isolation_level=None)
    conn.execute('PRAGMA journal_mode=WAL')
    conn.row_factory = sqlite3.Row
    return conn


def eod_lock_held(conn):
    """True while an EOD scan or profit refresh holds scanner_state (any user)."""
    try:
        row = conn.execute(
            "SELECT 1 FROM scanner_state WHERE is_running = 1 "
            "AND last_updated >= datetime('now', ?) LIMIT 1",
            (f'-{EOD_LOCK_MINUTES} minutes',)).fetchone()
        return row is not None
    except sqlite3.OperationalError:
        return False


def _latest(conn, status):
    return conn.execute(
        'SELECT * FROM live_runs WHERE status = ? ORDER BY id DESC LIMIT 1', (status,)).fetchone()


def _running(conn):
    row = _latest(conn, 'running')
    if row and time.time() - (row['heartbeat'] or 0) < RUN_STALE_SECONDS:
        return row
    return None


def _auto_blocker(conn, trigger, now):
    """Why an automatic run should not start now, or None if it should."""
    end = clock.SCHEDULE_GRACE_END if trigger == 'schedule' else clock.SCAN_END
    if not clock.in_scan_window(now, end=end):
        return 'outside the scan window (weekdays 09:15-16:15 IST)'

    last = conn.execute('SELECT * FROM live_runs ORDER BY id DESC LIMIT 1').fetchone()
    if last and last['status'] in ('no_data', 'failed'):
        started = clock.parse(last['started_at'])
        if started and started.date() == now.date():
            elapsed = (now - started).total_seconds()
            if last['status'] == 'no_data' and started.time() >= HOLIDAY_CHECK_AFTER:
                # Still no bar for today after 10:00: almost certainly a market
                # holiday. Check hourly rather than every 15 minutes, and never
                # give up for the day, in case it was only Yahoo running late.
                if elapsed < NO_SESSION_RETRY_AFTER:
                    return 'no prices for today (a market holiday?); checking again hourly'
            elif trigger == 'view' and elapsed < VIEW_RETRY_AFTER:
                # Without this every poll of an open page would start a new
                # attempt while Yahoo or the index fetch is failing.
                return 'the last attempt did not complete; retrying in a few minutes'

    done = _latest(conn, 'done')
    if done:
        finished = clock.parse(done['finished_at'])
        gap = SCHEDULE_MIN_GAP if trigger == 'schedule' else VIEW_REFRESH_AFTER
        if finished and (now - finished).total_seconds() < gap:
            return 'the latest results are still fresh'
    return None


# ------------------------------------------------------------------ running

def try_start(trigger, force=False, run_async=True):
    """
    Claim and start a run. Returns (run_id, None) or (None, reason).

    force=True (the Run Scan Now button) skips the market-hours and freshness
    checks, but never runs alongside another live run or an EOD scan/profit
    refresh: those read and rewrite data a live run depends on.
    """
    now = clock.now_ist()
    stamp = clock.fmt(now)
    conn = _autocommit_conn()
    try:
        conn.execute('BEGIN IMMEDIATE')
        current = _latest(conn, 'running')
        if current and time.time() - (current['heartbeat'] or 0) < RUN_STALE_SECONDS:
            conn.execute('ROLLBACK')
            return None, 'a scan is already running'
        if current:
            conn.execute(
                "UPDATE live_runs SET status = 'failed', finished_at = ?, "
                "message = 'Stopped responding (the server may have restarted)' "
                "WHERE status = 'running'", (stamp,))
        if not force:
            reason = _auto_blocker(conn, trigger, now)
            if reason:
                conn.execute('COMMIT')
                return None, reason
        if eod_lock_held(conn):
            if trigger != 'view':
                conn.execute(
                    "INSERT INTO live_runs (trigger, status, started_at, finished_at, message) "
                    "VALUES (?, 'skipped', ?, ?, ?)",
                    (trigger, stamp, stamp, 'Skipped: an EOD scan or profit refresh was running'))
            conn.execute('COMMIT')
            return None, 'an EOD scan or profit refresh is running'
        cur = conn.execute(
            "INSERT INTO live_runs (trigger, status, started_at, heartbeat, message) "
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
                         name=f'live-scan-{run_id}').start()
    else:
        execute_run(run_id)
    return run_id, None


def maybe_auto_run():
    """
    The page's own fallback for the schedule: start a run when someone views
    the page during market hours and the results are over 15 minutes old.
    Read-only unless a run is actually due, so polling stays cheap.
    """
    now = clock.now_ist()
    if not clock.in_scan_window(now):
        return None
    conn = get_db()
    try:
        if _running(conn) or _auto_blocker(conn, 'view', now):
            return None
    except sqlite3.OperationalError:
        return None
    finally:
        conn.close()
    run_id, _ = try_start('view')
    return run_id


def _beat(run_id, message):
    conn = get_db()
    try:
        conn.execute('UPDATE live_runs SET heartbeat = ?, message = ? WHERE id = ?',
                     (time.time(), message, run_id))
        conn.commit()
    finally:
        conn.close()


def _fail(run_id, message):
    conn = get_db()
    try:
        conn.execute("UPDATE live_runs SET status = 'failed', finished_at = ?, message = ? WHERE id = ?",
                     (clock.fmt(clock.now_ist()), message, run_id))
        conn.commit()
    finally:
        conn.close()


def _no_data(run_id, session, universe_size):
    """No bar for today yet: record it, publish nothing, keep the old results up."""
    conn = get_db()
    try:
        conn.execute(
            "UPDATE live_runs SET status = 'no_data', finished_at = ?, heartbeat = ?, message = ?, "
            "session_date = ?, universe_size = ? WHERE id = ?",
            (clock.fmt(clock.now_ist()), time.time(),
             f"No prices for today yet; Yahoo's latest bar is from {session.strftime('%a %d %b')}.",
             session.isoformat(), universe_size, run_id))
        conn.commit()
    finally:
        conn.close()


def execute_run(run_id):
    """Run one live scan and publish it. Never raises; failures are recorded."""
    with price_turn(lambda message: _beat(run_id, message)):
        _execute_run(run_id)


def _execute_run(run_id):
    try:
        conn = get_db()
        try:
            owner = owner_user_id(conn)
            tm = get_tm_symbols(conn)
        finally:
            conn.close()
        tickers = get_profit_tracker_tickers(owner) if owner is not None else []
        if not tickers:
            _fail(run_id, 'No Profit Manager list to scan.')
            return
        # Once the Nifty Total Market list is uploaded, only the Profit Manager
        # stocks on it are scanned (and counted as scanned).
        if tm:
            tickers = [t for t in tickers if t in tm]
            if not tickers:
                _fail(run_id, f'None of the Profit Manager stocks are on the {TM_NAME} list.')
                return

        today = clock.now_ist().date()
        ath_map = get_current_ath_map()
        awaiting = sum(1 for t in tickers if ath_map.get(t, 0) <= 0)

        hits, _unresolved, session = detect_ath_hits(
            tickers, ath_map,
            on_batch=lambda i, n: _beat(run_id, f'Downloading prices, batch {i + 1} of {n}...'))
        if session is None:
            _fail(run_id, 'No prices came back from Yahoo Finance (network or Yahoo problem).')
            return
        if session != today:
            _no_data(run_id, session, len(tickers))
            return
        # A symbol whose latest bar is older than today (not traded yet,
        # suspended, or late at Yahoo) would be judged on a stale candle.
        hits = {s: h for s, h in hits.items() if h.get('Date') == today}

        _beat(run_id, f'Fetching Nifty 500 for {len(hits)} hits...')
        nifty = fetch_nifty_live()          # raises after retries: run fails, old results stay
        results = analyse_hits(
            hits, nifty,
            on_hit=lambda i, n, sym: _beat(run_id, f'Analysing {sym} ({i + 1} of {n})...'))
        if results:
            _beat(run_id, f'Checking profit history for {len(results)} hits...')
            try:
                annotate_profit_flags(results, user_id=owner, criterion='D')
            except Exception:
                # Same as the EOD scan: the hits still stand, Profit shows N/A.
                logger.exception('Profit classification failed in live run %s', run_id)

        for r in results:
            candle = hits.get(r['symbol'], {})
            ltp = candle.get('Close')
            prev_ath = candle.get('TriggerPrice')
            r['ltp'] = round(ltp, 2) if ltp is not None else None
            r['day_high'] = round(candle['High'], 2) if candle.get('High') is not None else None
            r['prev_close'] = round(candle['PrevClose'], 2) if candle.get('PrevClose') is not None else None
            r['pct_vs_ath'] = (round((ltp / prev_ath - 1) * 100, 2)
                               if ltp is not None and prev_ath else None)

        _publish(run_id, results, session, len(tickers), awaiting)
        if results:
            # Each hit gets its stock card once a session (see card.py).
            try:
                from .card import build_due
                build_due()
            except Exception:
                logger.exception('Live scan %s: building stock cards failed', run_id)
    except Exception as e:
        logger.exception('Live scan %s failed', run_id)
        _fail(run_id, f'Scan failed: {e}')


def _publish(run_id, results, session, universe_size, awaiting):
    """Write every row and mark the run done in ONE transaction, then prune."""
    conn = get_db()
    try:
        conn.execute('DELETE FROM live_results WHERE run_id = ?', (run_id,))
        conn.executemany(
            'INSERT INTO live_results (run_id, symbol, data) VALUES (?, ?, ?)',
            [(run_id, r['symbol'], json.dumps(r, default=str)) for r in results])
        conn.execute(
            "UPDATE live_runs SET status = 'done', finished_at = ?, heartbeat = ?, message = ?, "
            "session_date = ?, universe_size = ?, hits = ?, awaiting_baseline = ? WHERE id = ?",
            (clock.fmt(clock.now_ist()), time.time(),
             f'{len(results)} ATH hits from {universe_size} stocks',
             session.isoformat() if session else None, universe_size, len(results), awaiting,
             run_id))
        conn.commit()
    finally:
        conn.close()
    _prune()


def _prune():
    conn = get_db()
    try:
        keep = [r['id'] for r in conn.execute(
            "SELECT id FROM live_runs WHERE status IN ('done') ORDER BY id DESC LIMIT ?",
            (KEEP_DONE_RUNS,))]
        keep += [r['id'] for r in conn.execute("SELECT id FROM live_runs WHERE status = 'running'")]
        if keep:
            marks = ','.join('?' * len(keep))
            conn.execute(f'DELETE FROM live_results WHERE run_id NOT IN ({marks})', keep)
            cutoff = clock.fmt(clock.now_ist() - timedelta(days=KEEP_RUN_LOG_DAYS))
            conn.execute(f'DELETE FROM live_runs WHERE started_at < ? AND id NOT IN ({marks})',
                         [cutoff] + keep)
        conn.commit()
    finally:
        conn.close()


# ------------------------------------------------------------------ reading

def _run_view(row, now):
    """A run row as the page needs it, with how final its prices are."""
    if not row:
        return None
    finished = clock.parse(row['finished_at'])
    session = row['session_date']
    # After 15:30 Yahoo's price may not be NSE's official close from the
    # closing auction yet, so those runs are provisional. Official closes are
    # the EOD scan's job.
    quality = 'provisional' if finished and finished.time() >= clock.MARKET_CLOSE else 'intraday'
    return {
        'id': row['id'], 'trigger': row['trigger'], 'status': row['status'],
        'started_at': row['started_at'], 'finished_at': row['finished_at'],
        'finished_epoch': finished.timestamp() if finished else None,
        'session_date': session, 'universe_size': row['universe_size'],
        'hits': row['hits'], 'awaiting_baseline': row['awaiting_baseline'],
        'message': row['message'], 'quality': quality,
        'previous_session': bool(session and session < now.date().isoformat()),
    }


def _rank_by_rs(rows):
    """rs_rank: 1 = the strongest RS among the hits shown; None without an RS reading."""
    rated = sorted((r['current_rs'] for r in rows if r.get('current_rs') is not None), reverse=True)
    for r in rows:
        r['rs_rank'] = rated.index(r['current_rs']) + 1 if r.get('current_rs') is not None else None


def _classify(rows, tracker, funds):
    """Attach category, fund badges and section to each hit, from CURRENT data."""
    sections = {name: [] for name in SECTION_ORDER}
    for row in rows:
        sym = row['symbol']
        row['funds'] = funds.get(sym, [])
        # Reallocation: already held by a fund, closing above its ATH with RS at its high.
        row['ra'] = bool(row['funds']) and row.get('close_gt_ath') == 'Y' and row.get('ath_outperformance') == 'Y'
        if sym in tracker:
            pm_profit, idx_type = tracker[sym]
            category, reason = get_investment_category(row.get('ath_outperformance'), pm_profit, idx_type)
        else:
            pm_profit, idx_type = None, None
            category, reason = None, 'Not in Profit Manager'
        row['pm_profit'] = pm_profit
        row['fno'] = idx_type == 'FNO'
        row['category'] = category
        # Same GO rule as the dashboard. Rounding here is the trigger price, so
        # CMP > Rounding and Close > ATH are one test: the live close vs the ATH.
        flags = {'source': 'scan', 'is_green_candle': row.get('green_candle'),
                 'is_close_above_ath': row.get('close_gt_ath')}
        trigger, remark = final_trigger(category, flags, row.get('close_gt_ath'), reason)
        row['trigger'] = trigger
        row['remark'] = remark
        legs = category.split(' + ') if category in TRACKED_CATEGORIES else []
        if trigger == 'GO':
            if 'FUND' in legs:
                sections['go_fund'].append(row)
            if 'PROP' in legs:
                sections['go_prop'].append(row)
        elif legs:
            sections['at_ath'].append(row)
        else:
            sections['no_entry'].append(row)
    for rows_ in sections.values():
        rows_.sort(key=lambda r: r['symbol'])
    return sections


def _added_since_previous(conn, done, rows, tm):
    """
    The hits this run added over the run before it, the same session only (the
    first run of a day compares with nothing). Marks those rows is_new and
    returns {'at': previous run's finish time, 'added': [symbols]}, or None.
    The previous run's rows are kept (KEEP_DONE_RUNS); if they are not all
    there, nothing is claimed.
    """
    if not done:
        return None
    prev = conn.execute(
        "SELECT id, finished_at, session_date, hits FROM live_runs "
        "WHERE status = 'done' AND id < ? ORDER BY id DESC LIMIT 1", (done['id'],)).fetchone()
    if not prev or not done['session_date'] or prev['session_date'] != done['session_date']:
        return None
    had = {r['symbol'] for r in conn.execute('SELECT symbol FROM live_results WHERE run_id = ?', (prev['id'],))}
    if len(had) != (prev['hits'] or 0):
        return None
    if tm:
        had &= tm
    added = []
    for r in rows:
        r['is_new'] = r['symbol'] not in had
        if r['is_new']:
            added.append(r['symbol'])
    return {'at': prev['finished_at'], 'added': sorted(added)}


def state(public=False):
    """Everything the scanner page renders, as one JSON-able dict."""
    now = clock.now_ist()
    conn = get_db()
    try:
        done = _latest(conn, 'done')
        running = _running(conn)
        latest_any = conn.execute('SELECT * FROM live_runs ORDER BY id DESC LIMIT 1').fetchone()

        rows = []
        if done:
            rows = [json.loads(r['data']) for r in conn.execute(
                'SELECT data FROM live_results WHERE run_id = ?', (done['id'],))]
        # A list uploaded after this run applies at once: stocks off it drop out.
        tm = get_tm_symbols(conn)
        if tm:
            rows = [r for r in rows if r['symbol'] in tm]
        since = _added_since_previous(conn, done, rows, tm)
        owner = owner_user_id(conn)
        tracker = {}
        if owner is not None:
            tracker = {r['symbol']: (r['ath_profit'], r['idx_type']) for r in conn.execute(
                'SELECT symbol, ath_profit, idx_type FROM profit_tracker WHERE user_id = ?', (owner,))}
        funds = holdings_by_symbol(conn)
        sections = _classify(rows, tracker, funds)
        _rank_by_rs(rows)
        futures = set(get_futures(conn))
        for r in rows:
            r['futures'] = r['symbol'] in futures
        # NSE's industry for each hit (from the uploaded list), and where today's hits cluster.
        industries = get_tm_industries(conn) if tm else {}
        by_industry = {}
        for r in rows:
            r['industry'] = industries.get(r['symbol'])
            if r['industry']:
                by_industry[r['industry']] = by_industry.get(r['industry'], 0) + 1
        # Company name from each hit's stock card, once it is built (the page
        # shows names only when every row has one).
        from .card import summaries
        names = summaries(conn, [r['symbol'] for r in rows])
        for r in rows:
            r['name'] = (names.get(r['symbol']) or {}).get('name')

        # A failed or skipped attempt after the results being shown is worth
        # saying out loud: the page is showing older data, and why.
        problem = None
        if latest_any and latest_any['status'] in ('failed', 'skipped', 'no_data') and (
                not done or latest_any['id'] > done['id']):
            started = clock.parse(latest_any['started_at'])
            problem = {'status': latest_any['status'], 'at': latest_any['started_at'],
                       'message': latest_any['message'],
                       'holiday': bool(latest_any['status'] == 'no_data' and started
                                       and started.date() == now.date()
                                       and started.time() >= HOLIDAY_CHECK_AFTER)}

        nxt = clock.next_scheduled_run(now)
        out = {
            'now': clock.fmt(now),
            'now_epoch': now.timestamp(),
            'today': now.date().isoformat(),
            'market_phase': clock.market_phase(now),
            'run': _run_view(done, now),
            'running': ({'id': running['id'], 'started_at': running['started_at'],
                         'message': running['message'], 'trigger': running['trigger']}
                        if running else None),
            'problem': problem,
            'next_run': {'at': clock.fmt(nxt), 'today': nxt.date() == now.date()},
            'sections': sections,
            'since': since,
            'scan_list': ({'name': TM_NAME, 'size': len(tm),
                           # on the list but not in Profit Manager: no baseline, so never scanned
                           'missing': None if public or owner is None else len(tm - set(tracker))}
                          if tm else None),
            'industries': sorted(by_industry.items(), key=lambda kv: (-kv[1], kv[0])),
            'counts': {
                'hits': len(rows),
                'go_fund': len(sections['go_fund']),
                'go_prop': len(sections['go_prop']),
                'held': sum(1 for r in rows if r.get('funds')),
                # None until a futures list exists, so the page doesn't show a count of nothing
                'futures': sum(1 for r in rows if r['futures']) if futures else None,
                'fno': sum(1 for r in rows if r.get('fno')),
                'go': sum(1 for r in rows if r.get('trigger') == 'GO'),
                'closing_above': sum(1 for r in rows if r.get('close_gt_ath') == 'Y'),
            },
        }
        if not public:
            out['owner'] = owner_info(conn)
            out['schedule'] = {
                'last_scan_call': get_setting(conn, 'last_cron_scan'),
                'last_morning_call': get_setting(conn, 'last_cron_morning'),
            }
            out['morning_last'] = get_json(conn, 'morning_last')
            out['runs_log'] = [dict(r) for r in conn.execute(
                'SELECT id, trigger, status, started_at, finished_at, hits, message '
                'FROM live_runs ORDER BY id DESC LIMIT 10')]
        return out
    finally:
        conn.close()
