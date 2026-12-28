"""
ATH baselines for both scanners: created when a stock is added, and the
08:30 IST morning job.

The live scan itself never writes a baseline. Baselines change in exactly
these places: the EOD scan's own seeding step, EOD Sync (promote), Refresh
Baselines, the Manage Database edits, and this module.

Morning job, in order:
  1. Create baselines missing from the owner's Profit Manager list (and retry
     broken ones), exactly as the EOD scan's first step does.
  2. Raise each baseline to the last completed session's high when that high
     went above it. This is the safety net for a day when EOD Sync was not
     run, so it steps aside whenever the user has already decided:
       * if EOD Sync ran after that session closed, nothing is raised: EOD
         Sync promotes only the hits the user selects, and an unselected hit
         is a deliberate choice;
       * a stock whose baseline was edited by hand after that session closed
         is left alone;
       * a candle that looks broken (volume under 1,000 shares, or a high more
         than twice the close) is never used.
     Baselines are only ever raised, never lowered.
"""
import logging
import threading
import time
from datetime import datetime

import pandas as pd
import yfinance as yf

from scanner_engine import BATCH_SIZE, _symbol_frame, sync_new_stocks_to_ath_tracker

from . import clock
from .db import get_db
from .engine import eod_lock_held
from .settings import get_setting, owner_user_id, set_json, set_setting

logger = logging.getLogger(__name__)

BAD_CANDLE_MIN_VOLUME = 1000
BAD_CANDLE_MAX_HIGH_TO_CLOSE = 2.0
LAST_EOD_SYNC = 'last_eod_sync_at'
MORNING_LAST = 'morning_last'

_seed_lock = threading.Lock()
_morning_lock = threading.Lock()


# ------------------------------------------------------------ on add

def _missing_symbols(conn):
    """Profit Manager symbols (any user) with no baseline row at all."""
    return [r['symbol'] for r in conn.execute(
        'SELECT DISTINCT p.symbol FROM profit_tracker p '
        'LEFT JOIN ath_tracking_table a ON a.symbol = p.symbol WHERE a.symbol IS NULL')]


def seed_missing_baselines_async():
    """
    Called after anything adds stocks to Profit Manager. Creates their
    baselines in the background (a few seconds per stock), so they appear in
    the next live scan instead of waiting for an EOD scan.

    Only symbols with no row at all are seeded here; a row that failed before
    (baseline 0) is retried by the EOD scan and the morning job instead, so a
    renamed ticker isn't re-downloaded on every add.
    """
    if not _seed_lock.acquire(blocking=False):
        return False     # a seeding pass is running; it re-checks before it stops

    def work():
        try:
            for _ in range(3):       # pick up stocks added while a pass was running
                conn = get_db()
                try:
                    missing = _missing_symbols(conn)
                finally:
                    conn.close()
                if not missing:
                    break
                sync_new_stocks_to_ath_tracker(missing)
        except Exception:
            logger.exception('Background baseline seeding failed')
        finally:
            _seed_lock.release()

    threading.Thread(target=work, daemon=True, name='seed-baselines').start()
    return True


# ------------------------------------------------------------ EOD Sync marker

def record_eod_sync():
    """Called by the EOD Sync route: the user has made this session's decisions."""
    conn = get_db()
    try:
        set_setting(conn, LAST_EOD_SYNC, clock.fmt(clock.now_ist()))
    finally:
        conn.close()


# ------------------------------------------------------------ morning job

def _last_session_bars(symbols, today):
    """
    {symbol: (date, high, close, volume)} for each symbol's last daily bar
    dated before `today`. Unadjusted prices, like the baselines themselves.
    """
    out = {}
    for i in range(0, len(symbols), BATCH_SIZE):
        batch = symbols[i:i + BATCH_SIZE]
        try:
            data = yf.download([f'{s}.NS' for s in batch], period='5d', interval='1d',
                               auto_adjust=False, progress=False)
        except Exception as e:
            logger.error(f'Morning job download failed: {e}')
            continue
        if data is None or data.empty:
            continue
        for sym in batch:
            try:
                frame = _symbol_frame(data, f'{sym}.NS')
                if frame is None:
                    continue
                frame = frame.dropna(subset=['High', 'Close'])
                frame = frame[[pd.Timestamp(ix).date() < today for ix in frame.index]]
                if frame.empty:
                    continue
                last = frame.iloc[-1]
                vol = last.get('Volume')
                out[sym] = (pd.Timestamp(frame.index[-1]).date(), float(last['High']),
                            float(last['Close']), float(vol) if pd.notna(vol) else 0.0)
            except Exception:
                continue
    return out


def run_morning_job(trigger='schedule'):
    """Seed and raise baselines. Returns (and stores) a summary of what it did."""
    now = clock.now_ist()
    summary = {'ran_at': clock.fmt(now), 'trigger': trigger, 'session': None,
               'seeded': 0, 'raised': [], 'skipped': [], 'note': None}
    conn = get_db()
    try:
        if eod_lock_held(conn):
            summary['note'] = 'Skipped: an EOD scan or profit refresh was running.'
            return _save(summary)
        owner = owner_user_id(conn)
        tickers = [r['symbol'] for r in conn.execute(
            'SELECT DISTINCT symbol FROM profit_tracker WHERE user_id = ?', (owner,))] \
            if owner is not None else []
    finally:
        conn.close()
    if not tickers:
        summary['note'] = 'No Profit Manager list to work on.'
        return _save(summary)

    # 1. Create missing baselines and retry broken ones (the EOD scan's step 1).
    def unusable(c):
        rows = {r['symbol']: r['previous_ath'] for r in c.execute(
            'SELECT symbol, previous_ath FROM ath_tracking_table')}
        return {t for t in tickers if not rows.get(t) or rows[t] <= 0}
    conn = get_db()
    try:
        before = unusable(conn)
    finally:
        conn.close()
    if before:
        try:
            sync_new_stocks_to_ath_tracker(sorted(before))
        except Exception as e:
            logger.error(f'Morning seeding failed: {e}')
    conn = get_db()
    try:
        summary['seeded'] = len(before - unusable(conn))
        baselines = {r['symbol']: (r['previous_ath'], r['manual_edit_at']) for r in conn.execute(
            'SELECT symbol, previous_ath, manual_edit_at FROM ath_tracking_table '
            'WHERE previous_ath > 0')}
        last_sync = clock.parse(get_setting(conn, LAST_EOD_SYNC))
    finally:
        conn.close()

    # 2. Raise from the last completed session.
    targets = [t for t in tickers if t in baselines]
    bars = _last_session_bars(targets, now.date())
    if not bars:
        summary['note'] = 'No price data for the last session.'
        return _save(summary)
    session = max(b[0] for b in bars.values())
    summary['session'] = session.isoformat()
    closed_at = clock.session_close(session)

    if last_sync and last_sync >= closed_at:
        summary['note'] = (f'EOD Sync ran at {clock.fmt(last_sync)[:16]}, after the '
                           f'{session.isoformat()} close, so its choices stand. Nothing raised.')
        return _save(summary)

    updates = []
    for sym, (day, high, close, volume) in sorted(bars.items()):
        if day != session:
            continue     # didn't trade in that session
        prev, edited_at = baselines[sym]
        if round(high, 2) <= round(prev, 2):
            continue
        if volume < BAD_CANDLE_MIN_VOLUME or (close > 0 and high > BAD_CANDLE_MAX_HIGH_TO_CLOSE * close):
            summary['skipped'].append({'symbol': sym, 'high': round(high, 2),
                                       'reason': 'candle looks broken'})
            continue
        if edited_at and datetime.fromtimestamp(edited_at, clock.IST) >= closed_at:
            summary['skipped'].append({'symbol': sym, 'high': round(high, 2),
                                       'reason': 'baseline edited by hand since that close'})
            continue
        updates.append((round(high, 2), session.isoformat(), time.time(), sym, round(high, 2)))
        summary['raised'].append({'symbol': sym, 'from': round(prev, 2), 'to': round(high, 2)})

    if updates:
        conn = get_db()
        try:
            # The `previous_ath < ?` guard keeps this raise-only even if a
            # baseline moved between reading and writing.
            conn.executemany(
                'UPDATE ath_tracking_table SET previous_ath = ?, ath_date = ?, last_updated = ? '
                'WHERE symbol = ? AND previous_ath < ?', updates)
            conn.commit()
        finally:
            conn.close()
    return _save(summary)


def _save(summary):
    conn = get_db()
    try:
        set_json(conn, MORNING_LAST, summary)
    finally:
        conn.close()
    return summary


def start_morning_job(trigger):
    """Run the morning job in the background; one at a time."""
    if not _morning_lock.acquire(blocking=False):
        return False

    def work():
        try:
            run_morning_job(trigger)
        except Exception:
            logger.exception('Morning job failed')
        finally:
            _morning_lock.release()

    threading.Thread(target=work, daemon=True, name='live-morning').start()
    return True
