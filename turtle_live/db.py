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

-- One row per uploaded list: when, from which file, how many entries.
CREATE TABLE IF NOT EXISTS list_uploads (
    list_name   TEXT PRIMARY KEY,     -- 'funds' | 'fno'
    uploaded_at TEXT NOT NULL,
    filename    TEXT,
    item_count  INTEGER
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


def ensure_tables(conn=None):
    """Create this module's tables, and the F&O triggers once profit_tracker exists."""
    own = conn is None
    conn = conn or get_db()
    try:
        conn.executescript(SCHEMA)
        has_tracker = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='profit_tracker'"
        ).fetchone()
        if has_tracker:
            conn.executescript(TRIGGERS)
        conn.commit()
    finally:
        if own:
            conn.close()
