"""
Market clock in IST.

IST is a fixed UTC+05:30 with no daylight saving, so it is a plain fixed
offset. Deliberately not zoneinfo: on Windows (local testing) zoneinfo needs the
separate `tzdata` package, and PythonAnywhere's servers run on UTC, so local
time is wrong in one place or the other.

NSE holidays are not modelled. A weekday holiday shows up in the data instead:
the latest bar's date stays on the previous session, which engine.py uses to
stop re-scanning the same stale prices all day.
"""
from datetime import datetime, time, timedelta, timezone

IST = timezone(timedelta(hours=5, minutes=30), 'IST')

MARKET_OPEN = time(9, 15)
MARKET_CLOSE = time(15, 30)
SCAN_END = time(16, 15)          # runs continue past the close for the closing auction
SCHEDULE_GRACE_END = time(16, 30)  # a late GitHub schedule call is still honoured until here
SLOT_MINUTES = 15

FMT = '%Y-%m-%d %H:%M:%S'


def now_ist():
    return datetime.now(IST)


def fmt(dt):
    return dt.astimezone(IST).strftime(FMT)


def parse(stamp):
    """IST string from the database back to an aware datetime (None if blank)."""
    if not stamp:
        return None
    try:
        return datetime.strptime(stamp, FMT).replace(tzinfo=IST)
    except ValueError:
        return None


def is_trading_weekday(dt):
    return dt.weekday() < 5


def in_scan_window(dt=None, end=SCAN_END):
    """Weekday between the open and `end` (16:15 by default), IST."""
    dt = dt or now_ist()
    return is_trading_weekday(dt) and MARKET_OPEN <= dt.time() <= end


def market_phase(dt=None):
    """'open' during the session, 'after_close' until scans stop, else 'closed'."""
    dt = dt or now_ist()
    if not is_trading_weekday(dt):
        return 'closed'
    t = dt.time()
    if MARKET_OPEN <= t < MARKET_CLOSE:
        return 'open'
    if MARKET_CLOSE <= t <= SCAN_END:
        return 'after_close'
    return 'closed'


def session_close(day):
    """The moment a given trading day's session closed, as an aware IST datetime."""
    return datetime.combine(day, MARKET_CLOSE, tzinfo=IST)


def next_scheduled_run(dt=None):
    """Next 15-minute slot inside the scan window, rolling over weekends."""
    dt = (dt or now_ist()).astimezone(IST)
    day = dt.date()
    if is_trading_weekday(dt) and dt.time() < MARKET_OPEN:
        return datetime.combine(day, MARKET_OPEN, tzinfo=IST)
    if in_scan_window(dt):
        minutes = dt.hour * 60 + dt.minute
        slot = (minutes // SLOT_MINUTES + 1) * SLOT_MINUTES
        candidate = datetime.combine(day, time(0, 0), tzinfo=IST) + timedelta(minutes=slot)
        if candidate.time() <= SCAN_END and candidate.date() == day:
            return candidate
    nxt = day + timedelta(days=1)
    while nxt.weekday() >= 5:
        nxt += timedelta(days=1)
    return datetime.combine(nxt, MARKET_OPEN, tzinfo=IST)
