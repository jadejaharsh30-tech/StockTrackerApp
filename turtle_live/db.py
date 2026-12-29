"""
Database access for the Turtle Live module.

Same file as the main app (tracker.db, or DATABASE_PATH), same connection
shape: WAL, 30 s timeout, sqlite3.Row. The path is read per call rather than at
import so tests and a future standalone app can point it elsewhere.
"""
import os
import sqlite3

REPO_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def db_path():
    return os.environ.get('DATABASE_PATH', os.path.join(REPO_DIR, 'tracker.db'))


def get_db():
    conn = sqlite3.connect(db_path(), timeout=30)
    conn.execute('PRAGMA journal_mode=WAL')
    conn.row_factory = sqlite3.Row
    return conn


SCHEMA = """
CREATE TABLE IF NOT EXISTS fund_holdings (
    fund      TEXT NOT NULL,          -- 'WM' | 'GM' | 'PM'
    symbol    TEXT NOT NULL,
    kind      TEXT NOT NULL,          -- 'stock' | 'etf' | 'cash'
    position  INTEGER,                -- row order in the uploaded sheet
    PRIMARY KEY (fund, symbol)
);

CREATE TABLE IF NOT EXISTS fno_symbols (
    symbol TEXT PRIMARY KEY
);

-- The Nifty Total Market list (~750 stocks). Once uploaded, the Live ATH
-- Scanner scans and shows only Profit Manager stocks on it (lists.py).
CREATE TABLE IF NOT EXISTS tm_symbols (
    symbol   TEXT PRIMARY KEY,
    industry TEXT                     -- NSE's "Industry" column, when the file has one
);

-- Stocks held in futures, typed on the lists page. The Live ATH Scanner marks
-- and counts them among the hits, like the funds' holdings.
CREATE TABLE IF NOT EXISTS futures_holdings (
    symbol   TEXT PRIMARY KEY,
    position INTEGER                  -- the order they were typed in
);

-- One row per uploaded list: when, from which file, how many entries.
CREATE TABLE IF NOT EXISTS list_uploads (
    list_name   TEXT PRIMARY KEY,     -- 'funds' | 'fno' | 'tm' | 'futures'
    uploaded_at TEXT NOT NULL,
    filename    TEXT,
    item_count  INTEGER
);

-- Small key/value store: share token, scheduler key, scan owner, job logs.
-- Fund Review (fund_review.py). The page's own state format, as JSON.
CREATE TABLE IF NOT EXISTS fund_review_current (
    fund        TEXT PRIMARY KEY,     -- 'wm' | 'gm' | 'pm'
    data        TEXT,                 -- what the page shows now; NULL until the first sync or edit
    version     INTEGER NOT NULL DEFAULT 0,   -- +1 on every write, so an edit can't undo a sync it didn't see
    updated_at  TEXT,                 -- IST
    synced_at   TEXT,                 -- last successful sheet sync, IST
    sync_error  TEXT                  -- why the last sync failed; cleared by a successful one
);

-- The ledger: all three funds at a date, saved by the job, by hand or imported.
CREATE TABLE IF NOT EXISTS fund_review_snapshots (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    as_of     TEXT NOT NULL,          -- the date it stands for (can be backdated)
    kind      TEXT NOT NULL,          -- 'Weekly' | 'Monthly'
    data      TEXT NOT NULL,          -- {"wm": state|null, "gm": ..., "pm": ...}
    source    TEXT NOT NULL,          -- 'auto' | 'manual' | 'import'
    saved_at  TEXT NOT NULL,          -- IST
    saved_by  TEXT,
    note      TEXT,
    UNIQUE (as_of, kind)
);

CREATE TABLE IF NOT EXISTS live_settings (
    key   TEXT PRIMARY KEY,
    value TEXT
);

-- One row per Live scan attempt. Times are IST 'YYYY-MM-DD HH:MM:SS'.
-- Only a 'done' run is ever shown, so a run in progress never replaces the
-- previous results until it has committed all of its own.
CREATE TABLE IF NOT EXISTS live_runs (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    trigger           TEXT,           -- 'schedule' | 'view' | 'manual'
    status            TEXT NOT NULL,  -- 'running' | 'done' | 'failed' | 'skipped' | 'no_data'
    started_at        TEXT NOT NULL,
    finished_at       TEXT,
    heartbeat         REAL,           -- epoch seconds of the last progress update
    message           TEXT,
    session_date      TEXT,           -- trading day the prices belong to
    universe_size     INTEGER,
    hits              INTEGER,
    awaiting_baseline INTEGER         -- universe symbols with no ATH baseline yet
);

-- Hits of a run. The row is the full scan result as JSON, so adding a field
-- to the scan never needs a migration here.
CREATE TABLE IF NOT EXISTS live_results (
    run_id INTEGER NOT NULL,
    symbol TEXT NOT NULL,
    data   TEXT NOT NULL,
    PRIMARY KEY (run_id, symbol)
);

-- Exit Radar: one row per daily refresh, same lifecycle as live_runs.
CREATE TABLE IF NOT EXISTS radar_runs (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    trigger      TEXT,
    status       TEXT NOT NULL,   -- 'running' | 'done' | 'failed' | 'skipped'
    started_at   TEXT NOT NULL,
    finished_at  TEXT,
    heartbeat    REAL,
    message      TEXT,
    session_date TEXT,            -- latest session the prices belong to
    symbols      INTEGER,
    live         INTEGER          -- 1: read during the day; 0/NULL: the daily refresh on settled closes
);

-- Computed technicals per symbol (not per fund: a stock held by two funds has
-- one reading). Scores are derived when the page is read, after overrides.
CREATE TABLE IF NOT EXISTS radar_results (
    run_id INTEGER NOT NULL,
    symbol TEXT NOT NULL,
    data   TEXT NOT NULL,
    PRIMARY KEY (run_id, symbol)
);

-- Hand overrides, both prices. A swing low is dropped ('reverted') once a
-- refresh computes something other than `basis`, the computed value when it was
-- set, and the row stays as a re-check flag until someone dismisses it. A
-- Supertrend value carries on from the bar in `seed` (JSON: session, dir, and the
-- last settled close to spot a split) and is deleted once the app's own line is
-- the same. Before 29 Dec 2026 a Supertrend override was only a rating (-1 up /
-- 1 down, no seed); those still work, dropped as a swing low is.
CREATE TABLE IF NOT EXISTS radar_overrides (
    symbol      TEXT NOT NULL,
    field       TEXT NOT NULL,    -- 'supertrend' | 'swing_low'
    value       REAL NOT NULL,
    basis       REAL,
    set_at      TEXT NOT NULL,
    set_by      TEXT,
    status      TEXT NOT NULL DEFAULT 'active',   -- 'active' | 'reverted'
    reverted_at TEXT,
    new_basis   REAL,
    seed        TEXT,
    PRIMARY KEY (symbol, field)
);

-- Stock detail page: the part of a stock's card that comes from Yahoo (prices,
-- RS, fundamentals, computed readings), built by the jobs and kept 15 days.
-- `data` is the card as zlib-compressed JSON; the other columns are copies the
-- scanner and radar tables read without unpacking it. Anything held in the
-- database is read fresh on every view instead.
CREATE TABLE IF NOT EXISTS stock_cards (
    symbol        TEXT PRIMARY KEY,
    built_epoch   REAL NOT NULL,
    data          BLOB NOT NULL,
    session       TEXT,           -- latest daily bar in the card
    profile_epoch REAL,           -- when the rating and company part was fetched
    name          TEXT,
    score         REAL
);
"""

# The uploaded F&O list is the single source of truth for profit_tracker's
# FNO/TM column. Rows reach that column through at least eight code paths (the
# add forms, Excel uploads, the Toggle button), so the rule is enforced in the
# database rather than in each of them: whenever a row is inserted, or its
# idx_type is changed to disagree with the list, it is reset from the list.
# Both triggers are inert until a list has been uploaded (fno_symbols empty),
# so FNO/TM stays hand-managed until then.
_FNO_FROM_LIST = (
    "CASE WHEN EXISTS (SELECT 1 FROM fno_symbols f WHERE f.symbol = NEW.symbol) "
    "THEN 'FNO' ELSE 'TM' END"
)
TRIGGERS = f"""
CREATE TRIGGER IF NOT EXISTS profit_tracker_fno_on_insert
AFTER INSERT ON profit_tracker
WHEN EXISTS (SELECT 1 FROM fno_symbols)
BEGIN
    UPDATE profit_tracker SET idx_type = {_FNO_FROM_LIST} WHERE id = NEW.id;
END;

CREATE TRIGGER IF NOT EXISTS profit_tracker_fno_on_update
AFTER UPDATE OF idx_type ON profit_tracker
WHEN EXISTS (SELECT 1 FROM fno_symbols)
 AND NEW.idx_type IS NOT {_FNO_FROM_LIST}
BEGIN
    UPDATE profit_tracker SET idx_type = {_FNO_FROM_LIST} WHERE id = NEW.id;
END;
"""


def _table_exists(conn, name):
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


def ensure_tables(conn=None):
    """Create this module's tables, plus the bits it adds to shared tables."""
    own = conn is None
    conn = conn or get_db()
    try:
        conn.executescript(SCHEMA)
        if _table_exists(conn, 'profit_tracker'):
            conn.executescript(TRIGGERS)
        if _table_exists(conn, 'ath_tracking_table'):
            # When a baseline was last corrected by hand (Manage Database). Kept
            # apart from last_updated, which the EOD scan also stamps, so the
            # morning job can tell a manual correction from a scan and never
            # undo one. Epoch seconds, NULL if never edited.
            cols = {r[1] for r in conn.execute('PRAGMA table_info(ath_tracking_table)')}
            if 'manual_edit_at' not in cols:
                conn.execute('ALTER TABLE ath_tracking_table ADD COLUMN manual_edit_at REAL')
        # stock_cards started with three columns; add the rest to an older copy.
        cols = {r[1] for r in conn.execute('PRAGMA table_info(stock_cards)')}
        for col, kind in (('session', 'TEXT'), ('profile_epoch', 'REAL'), ('name', 'TEXT'),
                          ('score', 'REAL')):
            if col not in cols:
                conn.execute(f'ALTER TABLE stock_cards ADD COLUMN {col} {kind}')
        # radar_runs started with daily refreshes only.
        if 'live' not in {r[1] for r in conn.execute('PRAGMA table_info(radar_runs)')}:
            conn.execute('ALTER TABLE radar_runs ADD COLUMN live INTEGER')
        # radar_overrides started without a Supertrend value's starting bar.
        if 'seed' not in {r[1] for r in conn.execute('PRAGMA table_info(radar_overrides)')}:
            conn.execute('ALTER TABLE radar_overrides ADD COLUMN seed TEXT')
        # tm_symbols started without the industry column.
        if 'industry' not in {r[1] for r in conn.execute('PRAGMA table_info(tm_symbols)')}:
            conn.execute('ALTER TABLE tm_symbols ADD COLUMN industry TEXT')
        conn.commit()
    finally:
        if own:
            conn.close()
