"""
The one clock that runs Turtle Live: tick() starts whatever is due, and does
nothing (cheaply) when nothing is.

    07:30 every day        refresh profit history from the profit feed, then
                           apply the Dual verdicts to Profit Manager
    08:00 every day        Exit Radar refresh (previous session's close)
    09:15-16:15 weekdays   Exit Radar on today's prices, every 15 minutes
    08:30 weekdays         morning baseline job
    09:15-16:15 weekdays   live scan every 15 minutes
    after each scan/radar  stock cards for the hits / the holdings

Each job keeps its own "is it due" rule, so calling tick() more often than
needed is harmless, and a missed call is made up by the next one: if the 08:00
call never arrives, the 08:15 one runs the radar. The schedule (GitHub Actions,
every 15 minutes) calls /live/cron/tick; every page view and poll calls
tick('view') too, which keeps things moving while anyone has a page open.

The profit step is the only one that writes outside Turtle Live's own tables:
profit_history (as the Refresh Profit Data button does) and
profit_tracker.ath_profit (as Apply Profit Flags does). It holds the same
scanner_state lock as those buttons, so it never overlaps an EOD scan. When the
refresh would change an unusually large share of the flags (or the feed's
column order looks wrong) it refreshes but does not apply, and says so on the
Settings page, because that is far more likely a feed problem than a results
season.
"""
import logging
import threading
from datetime import time as dtime

from . import baselines, card, clock, engine, fund_review, radar
from .db import get_db
from .settings import get_json, owner_user_id, set_json

logger = logging.getLogger(__name__)

PROFIT_AT = dtime(7, 30)
PROFIT_LAST = 'profit_auto_last'
PROFIT_STUCK_SECONDS = 40 * 60       # a refresh still "running" after this died with the server
PROFIT_RETRY_AFTER = 60 * 60
PROFIT_MAX_ATTEMPTS = 3
AUTO_APPLY_MAX_SHARE = 0.2           # hold for review when more than this share of flags would flip
AUTO_APPLY_MIN_HOLD = 10             # ...and more than this many
MORNING_FROM, MORNING_UNTIL = dtime(8, 30), dtime(15, 30)

_profit_lock = threading.Lock()
_cards_thread = {'t': None}


def tick(trigger='schedule'):
    """Start everything that is due. Returns {job: what happened} for the log."""
    now = clock.now_ist()
    out = {}
    conn = get_db()
    try:
        profit = profit_due(conn, now)
        morning = morning_due(conn, now)
        cards_due = bool(card.due_symbols(conn))
        funds_due = fund_review.auto_due(conn, now)
    finally:
        conn.close()

    if funds_due:
        # Google Sheets only; reads nothing the other jobs write, so it never waits on them.
        out['funds'] = 'started' if fund_review.start_auto(trigger) else 'busy'

    if profit:
        started = start_profit_job(trigger)
        out['profit'] = 'started' if started else 'busy'
        if started:
            # The refresh holds the EOD lock and rewrites profit_history, which
            # the radar and the scan read: everything else waits for the next tick.
            return out
    if morning:
        out['morning'] = 'started' if baselines.start_morning_job(trigger) else 'busy'
    if trigger == 'schedule':
        if clock.in_scan_window(now, end=clock.SCHEDULE_GRACE_END):
            run_id, reason = engine.try_start('schedule')
            out['scan'] = f'started run {run_id}' if run_id else reason
    else:
        out['scan'] = 'started' if engine.maybe_auto_run() else 'not due'
    # After the scan, so in market hours the radar waits its turn behind it.
    out['radar'] = 'started' if radar.maybe_auto_run('tick' if trigger == 'schedule' else 'view') else 'not due'
    if cards_due:
        out['cards'] = 'started' if start_cards() else 'busy'
    return out


# ------------------------------------------------------------------ morning job

def morning_due(conn, now):
    """Weekdays from 08:30, once a day. Not after the close: the next morning covers it."""
    if now.weekday() >= 5 or not MORNING_FROM <= now.time() < MORNING_UNTIL:
        return False
    last = get_json(conn, baselines.MORNING_LAST) or {}
    ran = clock.parse(last.get('ran_at'))
    skipped = str(last.get('note') or '').startswith('Skipped')
    return not (ran and ran.date() == now.date() and ran.time() >= MORNING_FROM and not skipped)


# ------------------------------------------------------------------ cards

def start_cards():
    """Build due stock cards in the background (one builder at a time)."""
    t = _cards_thread['t']
    if t and t.is_alive():
        return False

    def work():
        with engine.price_turn(lambda message: None):     # not while a scan or radar is downloading
            card.build_due()

    t = threading.Thread(target=work, daemon=True, name='live-cards')
    _cards_thread['t'] = t
    t.start()
    return True


# ------------------------------------------------------------------ profit

def profit_due(conn, now):
    if now.time() < PROFIT_AT:
        return False
    # The refresh rewrites profit_history, which a running scan or radar
    # refresh is reading; wait for them (the next tick tries again).
    if engine._running(conn) or radar._running(conn):
        return False
    st = get_json(conn, PROFIT_LAST) or {}
    if st.get('date') != now.date().isoformat():
        return True
    status = st.get('status')
    at = clock.parse(st.get('at'))
    if status == 'running':
        return bool(at and (now - at).total_seconds() > PROFIT_STUCK_SECONDS)
    if status == 'failed':
        return (st.get('attempts', 0) < PROFIT_MAX_ATTEMPTS and at is not None
                and (now - at).total_seconds() >= PROFIT_RETRY_AFTER)
    return False


def start_profit_job(trigger='schedule', run_async=True):
    if not _profit_lock.acquire(blocking=False):
        return False

    def work():
        try:
            run_profit_job(trigger)
        except Exception:
            logger.exception('Automatic profit refresh failed')
        finally:
            _profit_lock.release()

    if run_async:
        threading.Thread(target=work, daemon=True, name='live-profit').start()
    else:
        work()
    return True


def _record(conn, **fields):
    st = get_json(conn, PROFIT_LAST) or {}
    st.update(fields)
    set_json(conn, PROFIT_LAST, st)
    return st


def run_profit_job(trigger='schedule'):
    """Refresh profit_history, then apply the Dual verdicts unless the change looks wrong."""
    from profit_feed import apply_flag_changes, preview_flag_changes, refresh
    from scanner_status import ScannerStatusManager

    now = clock.now_ist()
    today = now.date().isoformat()
    conn = get_db()
    try:
        owner = owner_user_id(conn)
        prev = get_json(conn, PROFIT_LAST) or {}
        attempts = prev.get('attempts', 0) + 1 if prev.get('date') == today else 1
        if engine.eod_lock_held(conn):
            _record(conn, date=today, status='failed', at=clock.fmt(now), attempts=attempts - 1,
                    trigger=trigger, note='An EOD scan was running; trying again later.')
            return
        _record(conn, date=today, status='running', at=clock.fmt(now), attempts=attempts,
                trigger=trigger, note=None, changes=[], applied=False)
    finally:
        conn.close()
    if owner is None:
        conn = get_db()
        try:
            _record(conn, status='failed', note='No Profit Manager owner yet.')
        finally:
            conn.close()
        return

    status = ScannerStatusManager()
    status.set_status(owner, True, 0, 100, 'Automatic profit data refresh...', force=True)
    result = {}
    try:
        summary = refresh(progress_callback=lambda pct, msg: status.set_status(owner, True, pct, 100, msg))
        preview = preview_flag_changes(owner)
        changes = preview['changes']
        limit = max(AUTO_APPLY_MIN_HOLD, int(preview['total'] * AUTO_APPLY_MAX_SHARE))
        result = {'symbols': summary.get('symbols'), 'rows': summary.get('rows'),
                  'changes': changes[:60], 'change_count': len(changes), 'total': preview['total']}
        if not summary.get('ordering_ok', True):
            result.update(status='held', applied=False,
                          note="The feed's quarter order looks wrong (TTM no longer equals the latest four "
                               'quarters), so the flags were not changed. Check the sheet, then apply from '
                               'the ATH Scanner.')
        elif len(changes) > limit:
            result.update(status='held', applied=False,
                          note=f'{len(changes)} of {preview["total"]} flags would change, more than a normal '
                               f'day, so they were not applied. Check them on the ATH Scanner (Apply Profit Flags).')
        else:
            if changes:
                apply_flag_changes(owner)
            result.update(status='done', applied=True, note=None)
        msg = f"Automatic profit refresh: {summary.get('symbols')} symbols; " + (
            f"{len(changes)} flag(s) updated." if result.get('applied') else 'flags held for review.')
        status.set_status(owner, False, 100, 100, msg, force=True)
    except Exception as e:
        logger.exception('Automatic profit refresh failed')
        result = {'status': 'failed', 'note': f'Refresh failed: {e}'}
        status.set_status(owner, False, 0, 100, f'Automatic profit refresh failed: {e}', force=True)
    conn = get_db()
    try:
        _record(conn, finished_at=clock.fmt(clock.now_ist()), **result)
    finally:
        conn.close()


def running(conn):
    """
    Which jobs are running right now, with the progress line where there is
    one; the Settings page's Run now buttons follow this until their job ends.
    Scan and radar runs are read from their tables (any worker can see them);
    the other three are held by this process.
    """
    scan, rad = engine._running(conn), radar._running(conn)
    t = _cards_thread['t']
    profit = get_json(conn, PROFIT_LAST) or {}
    return {
        'scan': {'running': bool(scan), 'message': scan['message'] if scan else None},
        'radar': {'running': bool(rad), 'message': rad['message'] if rad else None},
        'morning': {'running': baselines._morning_lock.locked(), 'message': None},
        'profit': {'running': _profit_lock.locked(),
                   'message': profit.get('note') if profit.get('status') == 'running' else None},
        'cards': {'running': bool(t and t.is_alive()) or card._build_lock.locked(), 'message': None},
        'funds': {'running': fund_review._sync_lock.locked(), 'message': None},
    }


def status(conn):
    """What the Settings page shows about the automatic jobs."""
    return {
        'profit': get_json(conn, PROFIT_LAST),
        'morning': get_json(conn, baselines.MORNING_LAST),
    }
