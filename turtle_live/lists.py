"""
Fund holdings, the F&O list and the Nifty Total Market list: the uploaded lists
the Live Scanner and Exit Radar read.

Fund holdings: one workbook, one sheet per fund (WM, GM, PM), symbols in
column A. Each upload replaces the previous holdings wholesale.

F&O list: one sheet, symbols in column A. It is the single source of truth for
Profit Manager's FNO/TM value, which decides the PROP category everywhere. See
db.TRIGGERS for how that is enforced.

Nifty Total Market list (~750 stocks): NSE's constituents file as it comes
(the "Symbol" column is found by its header) or symbols in column A. Once
uploaded, the Live ATH Scanner scans only the Profit Manager stocks on it and
shows only those; nothing else in the app reads it. No list: all of Profit
Manager, as before.

Every upload is two-step: the file is parsed and previewed, and nothing is
written until the user confirms. The parsed list goes back to the browser and is
posted again on confirm, so an abandoned preview leaves no state behind.
"""
import io
import math
import re
import sqlite3
from datetime import datetime

import pandas as pd
from flask import abort, jsonify, render_template, request, send_file
from flask_login import current_user
from openpyxl import Workbook

from . import bp
from .access import admin_required, is_admin
from .db import ensure_tables, get_db

FUNDS = (('WM', 'WealthMantra'), ('GM', 'GrowthMantra'), ('PM', 'ProfitMantra'))
FUND_NAMES = dict(FUNDS)

# Sheet names accepted for each fund, compared with letters only, upper-cased.
_SHEET_ALIASES = {
    'WM': 'WM', 'WEALTH': 'WM', 'WEALTHMANTRA': 'WM',
    'GM': 'GM', 'GROWTH': 'GM', 'GROWTHMANTRA': 'GM',
    'PM': 'PM', 'PROFIT': 'PM', 'PROFITMANTRA': 'PM',
}

# A first cell that is one of these, or contains a space, is a header row.
# Deliberately NOT "any lower-case text": a list typed in lower case would then
# lose its first stock.
_HEADER_WORDS = {'STOCK', 'STOCKS', 'SYMBOL', 'SYMBOLS', 'TICKER', 'TICKERS',
                 'SCRIP', 'SCRIPS', 'CODE', 'NSECODE', 'NAME', 'COMPANY'}

# Holdings that are not equities. Cash is never rated; ETFs are rated on the
# price-based checks only (no quarterly profit to test).
_CASH_LIKE = {'CASH', 'LIQUIDCASE', 'LIQUIDBEES', 'LIQUIDETF', 'LIQUIDIETF', 'LIQUID'}

_SYMBOL_RE = re.compile(r'^[A-Z0-9][A-Z0-9&\-_]*$')

# A header cell naming the symbol column (NSE's index files put it in column C).
_SYMBOL_HEADERS = {'SYMBOL', 'SYMBOLS', 'NSESYMBOL', 'NSECODE', 'TICKER', 'TICKERS'}
TM_NAME = 'Nifty Total Market'
TM_EXPECTED = (600, 900)          # outside this, the preview asks whether it's the right file

FNO_REMINDER_DAYS = 30


# ---------------------------------------------------------------- parsing

def _cell_text(raw):
    if raw is None:
        return ''
    if isinstance(raw, float):
        if math.isnan(raw):
            return ''
        if raw.is_integer():          # a numeric code read as 500325.0
            raw = int(raw)
    return str(raw).strip()


def parse_symbol_column(cells, detect_header=True):
    """
    Turn one spreadsheet column into a clean symbol list.

    Returns {'symbols', 'header', 'duplicates', 'invalid'}: the header text if
    row 1 was a header (None otherwise), and what was dropped. Blank cells are
    skipped, a trailing .NS is removed, case is normalised.
    """
    cleaned = [t for t in (_cell_text(c) for c in cells) if t and t.lower() != 'nan']
    header = None
    if cleaned and detect_header:
        first = cleaned[0]
        if re.sub(r'[^A-Z]', '', first.upper()) in _HEADER_WORDS or ' ' in first:
            header = cleaned.pop(0)

    symbols, seen, duplicates, invalid = [], set(), [], []
    for text in cleaned:
        sym = text.upper()
        if sym.endswith('.NS'):
            sym = sym[:-3]
        if not _SYMBOL_RE.match(sym):
            invalid.append(text)
            continue
        if sym in seen:
            duplicates.append(sym)
            continue
        seen.add(sym)
        symbols.append(sym)
    return {'symbols': symbols, 'header': header,
            'duplicates': duplicates, 'invalid': invalid}


def classify_holding(symbol):
    """'cash', 'etf' or 'stock'."""
    if symbol in _CASH_LIKE:
        return 'cash'
    if symbol.endswith('BEES') or 'ETF' in symbol:
        return 'etf'
    return 'stock'


def _first_column(df):
    return df.iloc[:, 0].tolist() if df.shape[1] else []


def parse_fund_workbook(file_storage):
    """
    Read the holdings workbook. Returns (funds, notes, error).

    funds: {'WM': [{'symbol', 'kind'}, ...], 'GM': [...], 'PM': [...]}
    All three funds must be present, because an upload replaces every fund's
    holdings: a missing sheet would otherwise wipe that fund silently.
    """
    name = (file_storage.filename or '').lower()
    if not name.endswith(('.xlsx', '.xlsm', '.xls')):
        return None, [], 'Upload an Excel workbook (.xlsx) with one sheet per fund.'
    try:
        sheets = pd.read_excel(file_storage, sheet_name=None, header=None)
    except Exception as e:
        return None, [], f'Could not read the workbook: {e}'

    funds, notes, ignored = {}, [], []
    for sheet_name, df in sheets.items():
        code = _SHEET_ALIASES.get(re.sub(r'[^A-Z]', '', str(sheet_name).upper()))
        if not code:
            ignored.append(str(sheet_name))
            continue
        if code in funds:
            return None, [], f"Two sheets both look like {FUND_NAMES[code]} ({code}). Keep one."
        parsed = parse_symbol_column(_first_column(df))
        funds[code] = [{'symbol': s, 'kind': classify_holding(s)} for s in parsed['symbols']]
        bits = [f"{len(parsed['symbols'])} entries"]
        if parsed['header']:
            bits.append(f"row 1 '{parsed['header']}' read as a header")
        if parsed['duplicates']:
            bits.append(f"duplicates skipped: {', '.join(parsed['duplicates'])}")
        if parsed['invalid']:
            bits.append(f"unreadable cells skipped: {', '.join(parsed['invalid'][:5])}")
        notes.append(f"Sheet '{sheet_name}' → {code}: " + '; '.join(bits))

    missing = [code for code, _ in FUNDS if code not in funds]
    if missing:
        found = ', '.join(map(str, sheets.keys())) or 'none'
        return None, notes, (f"Missing a sheet for {', '.join(missing)}. Sheets found: {found}. "
                             f"Name them WM, GM and PM.")
    if ignored:
        notes.append(f"Ignored sheets that aren't a fund: {', '.join(ignored)}")
    return funds, notes, None


def parse_fno_file(file_storage):
    """Read the F&O list (first sheet, or a CSV). Returns (parsed, error)."""
    name = (file_storage.filename or '').lower()
    try:
        if name.endswith('.csv'):
            df = pd.read_csv(file_storage, header=None)
        elif name.endswith(('.xlsx', '.xlsm', '.xls')):
            df = pd.read_excel(file_storage, sheet_name=0, header=None)
        else:
            return None, 'Upload the F&O list as .xlsx or .csv.'
    except Exception as e:
        return None, f'Could not read the file: {e}'
    parsed = parse_symbol_column(_first_column(df))
    if not parsed['symbols']:
        return None, 'No symbols found in column A.'
    return parsed, None


def _symbol_cells(df):
    """
    The column headed "Symbol" (or similar) in the first five rows, when there
    is one. Returns (symbol cells, header text, industry cells or None), or
    (None, None, None) when there is no such header.
    """
    for i in range(min(5, df.shape[0])):
        row = [re.sub(r'[^A-Z]', '', _cell_text(df.iat[i, j]).upper()) for j in range(df.shape[1])]
        for j, key in enumerate(row):
            if key in _SYMBOL_HEADERS:
                ind = row.index('INDUSTRY') if 'INDUSTRY' in row else None
                return (df.iloc[i + 1:, j].tolist(), _cell_text(df.iat[i, j]),
                        df.iloc[i + 1:, ind].tolist() if ind is not None else None)
    return None, None, None


def _clean_symbol(text):
    sym = _cell_text(text).upper()
    return sym[:-3] if sym.endswith('.NS') else sym


def parse_tm_file(file_storage):
    """Read the Nifty Total Market list (first sheet, or a CSV). Returns (parsed, error)."""
    name = (file_storage.filename or '').lower()
    try:
        if name.endswith('.csv'):
            df = pd.read_csv(file_storage, header=None, dtype=str, encoding_errors='replace')
        elif name.endswith(('.xlsx', '.xlsm', '.xls')):
            df = pd.read_excel(file_storage, sheet_name=0, header=None, dtype=str)
        else:
            return None, 'Upload the list as .xlsx or .csv.'
    except Exception as e:
        return None, f'Could not read the file: {e}'
    cells, header, ind_cells = _symbol_cells(df)
    if cells is not None:
        parsed = parse_symbol_column(cells, detect_header=False)
        parsed['header'] = header
        parsed['column'] = 'Symbol'
        industries = {}
        for sym, ind in zip(cells, ind_cells or []):
            sym, ind = _clean_symbol(sym), _cell_text(ind)
            if ind and ind.lower() != 'nan' and sym not in industries:
                industries[sym] = ind[:80]
        keep = set(parsed['symbols'])
        parsed['industries'] = {k: v for k, v in industries.items() if k in keep}
    else:
        parsed = parse_symbol_column(_first_column(df))
        parsed['column'] = 'A'
        parsed['industries'] = {}
    if not parsed['symbols']:
        return None, 'No symbols found (no "Symbol" column, and nothing usable in column A).'
    return parsed, None


# ---------------------------------------------------------------- storage

def _now():
    return datetime.now().strftime('%Y-%m-%d %H:%M:%S')


def _record_upload(conn, list_name, filename, count):
    conn.execute(
        """INSERT INTO list_uploads (list_name, uploaded_at, filename, item_count)
           VALUES (?, ?, ?, ?)
           ON CONFLICT(list_name) DO UPDATE SET uploaded_at = excluded.uploaded_at,
               filename = excluded.filename, item_count = excluded.item_count""",
        (list_name, _now(), filename, count))


def save_fund_holdings(conn, funds, filename=None):
    """Replace every fund's holdings. `funds` maps fund code -> list of symbols."""
    conn.execute('DELETE FROM fund_holdings')
    total = 0
    for code, _ in FUNDS:
        for position, sym in enumerate(funds.get(code, []), start=1):
            conn.execute(
                'INSERT OR IGNORE INTO fund_holdings (fund, symbol, kind, position) VALUES (?, ?, ?, ?)',
                (code, sym, classify_holding(sym), position))
            total += 1
    _record_upload(conn, 'funds', filename, total)
    conn.commit()
    return total


def get_fund_holdings(conn):
    """{'WM': [{'symbol', 'kind'}, ...], ...} in upload order."""
    out = {code: [] for code, _ in FUNDS}
    for r in conn.execute('SELECT fund, symbol, kind FROM fund_holdings ORDER BY fund, position'):
        out.setdefault(r['fund'], []).append({'symbol': r['symbol'], 'kind': r['kind']})
    return out


def holdings_by_symbol(conn):
    """{'DIVISLAB': ['WM', 'PM'], ...} — which funds hold each symbol, in WM, GM, PM order."""
    order = {code: i for i, (code, _name) in enumerate(FUNDS)}
    out = {}
    for r in conn.execute('SELECT fund, symbol FROM fund_holdings'):
        out.setdefault(r['symbol'], []).append(r['fund'])
    for funds in out.values():
        funds.sort(key=lambda f: order.get(f, len(order)))
    return out


def get_futures(conn):
    """Stocks held in futures, in the order they were typed."""
    try:
        return [r['symbol'] for r in conn.execute('SELECT symbol FROM futures_holdings ORDER BY position')]
    except sqlite3.OperationalError:
        return []


def save_futures(conn, symbols):
    """Replace the futures list; an empty one means no open positions."""
    ensure_tables(conn)
    conn.execute('DELETE FROM futures_holdings')
    conn.executemany('INSERT INTO futures_holdings (symbol, position) VALUES (?, ?)',
                     [(s, i) for i, s in enumerate(symbols, start=1)])
    _record_upload(conn, 'futures', None, len(symbols))
    conn.commit()


def get_fno_symbols(conn):
    return {r['symbol'] for r in conn.execute('SELECT symbol FROM fno_symbols')}


def fno_list_active(conn):
    """True once an F&O list has been uploaded; FNO/TM is then list-driven."""
    try:
        return conn.execute('SELECT 1 FROM fno_symbols LIMIT 1').fetchone() is not None
    except Exception:
        return False


def preview_fno_change(conn, symbols, user_id):
    """What applying this list would change in the user's Profit Manager."""
    wanted = set(symbols)
    rows = conn.execute('SELECT symbol, idx_type FROM profit_tracker WHERE user_id = ?',
                        (user_id,)).fetchall()
    tracked = {r['symbol'] for r in rows}
    to_fno = sorted(r['symbol'] for r in rows if r['symbol'] in wanted and r['idx_type'] != 'FNO')
    to_tm = sorted(r['symbol'] for r in rows if r['symbol'] not in wanted and r['idx_type'] != 'TM')
    not_tracked = sorted(wanted - tracked)
    return {
        'count': len(wanted),
        'to_fno': to_fno,
        'to_tm': to_tm,
        'unchanged': len(rows) - len(to_fno) - len(to_tm),
        'not_in_profit_manager': not_tracked,
    }


def apply_fno_list(conn, symbols, filename=None):
    """
    Store the list and set every Profit Manager row's FNO/TM from it.

    The update covers all rows, not one user's: F&O membership is a property of
    the stock. The triggers keep it that way for rows written later.
    """
    ensure_tables(conn)
    conn.execute('DELETE FROM fno_symbols')
    conn.executemany('INSERT OR IGNORE INTO fno_symbols (symbol) VALUES (?)',
                     [(s,) for s in symbols])
    before = conn.total_changes
    conn.execute(
        """UPDATE profit_tracker
              SET idx_type = CASE WHEN symbol IN (SELECT symbol FROM fno_symbols)
                                  THEN 'FNO' ELSE 'TM' END
            WHERE idx_type IS NOT CASE WHEN symbol IN (SELECT symbol FROM fno_symbols)
                                       THEN 'FNO' ELSE 'TM' END""")
    changed = conn.total_changes - before
    _record_upload(conn, 'fno', filename, len(symbols))
    conn.commit()
    return changed


def get_tm_industries(conn):
    """{symbol: NSE industry} for the list's stocks that came with one."""
    try:
        return {r['symbol']: r['industry'] for r in conn.execute(
            'SELECT symbol, industry FROM tm_symbols WHERE industry IS NOT NULL')}
    except sqlite3.OperationalError:
        return {}


def tm_industry(conn, symbol):
    """NSE's industry for one stock, or None (not on the list, or the file had none)."""
    try:
        row = conn.execute('SELECT industry FROM tm_symbols WHERE symbol = ?', (symbol,)).fetchone()
    except sqlite3.OperationalError:
        return None
    return row['industry'] if row else None


def get_tm_symbols(conn):
    """The Nifty Total Market list as a set; empty until one is uploaded."""
    try:
        return {r['symbol'] for r in conn.execute('SELECT symbol FROM tm_symbols')}
    except sqlite3.OperationalError:
        return set()


def preview_tm_change(conn, symbols, user_id):
    """What this list would do to the Live ATH Scanner's universe."""
    wanted = set(symbols)
    tracked = {r['symbol'] for r in conn.execute(
        'SELECT DISTINCT symbol FROM profit_tracker WHERE user_id = ?', (user_id,))}
    current = get_tm_symbols(conn)
    lo, hi = TM_EXPECTED
    # Counts only: the page doesn't name the stocks that differ.
    return {
        'count': len(wanted),
        'scanned': len(wanted & tracked),
        'missing': len(wanted - tracked),     # on the list, not in Profit Manager: can't be scanned
        'profit_manager': len(tracked),
        'added': len(wanted - current) if current else 0,
        'removed': len(current - wanted) if current else 0,
        'had_list': bool(current),
        'unusual_size': not lo <= len(wanted) <= hi,
    }


def apply_tm_list(conn, symbols, filename=None, industries=None):
    """Replace the stored list (with each stock's industry, when the file had them)."""
    ensure_tables(conn)
    industries = industries or {}
    conn.execute('DELETE FROM tm_symbols')
    conn.executemany('INSERT OR IGNORE INTO tm_symbols (symbol, industry) VALUES (?, ?)',
                     [(s, industries.get(s)) for s in symbols])
    _record_upload(conn, 'tm', filename, len(symbols))
    conn.commit()


# ---------------------------------------------------------------- status

def _age_days(stamp):
    try:
        return (datetime.now() - datetime.strptime(stamp, '%Y-%m-%d %H:%M:%S')).days
    except (TypeError, ValueError):
        return None


def list_status(conn):
    """Upload dates, ages and whether the monthly F&O reminder is due."""
    rows = {r['list_name']: dict(r) for r in conn.execute('SELECT * FROM list_uploads')}
    for r in rows.values():
        r['age_days'] = _age_days(r.get('uploaded_at'))
    fno = rows.get('fno')
    fno_due = fno is None or (fno['age_days'] is not None and fno['age_days'] >= FNO_REMINDER_DAYS)
    return {'funds': rows.get('funds'), 'fno': fno, 'fno_due': fno_due, 'tm': rows.get('tm'),
            'futures': rows.get('futures'),
            'reminder_days': FNO_REMINDER_DAYS}


def fno_reminder_text(status):
    if not status['fno_due']:
        return None
    if status['fno'] is None:
        return 'No F&O list uploaded yet, so FNO/TM is still set by hand.'
    return (f"The F&O list was last uploaded {status['fno']['age_days']} days ago. "
            f"Upload this month's list.")


@bp.app_context_processor
def _inject_fno_reminder():
    """Feeds the monthly reminder strip in base.html, and marks FNO/TM as
    list-driven in Profit Manager. Logged-in pages only."""
    try:
        if not current_user.is_authenticated:
            return {}
        conn = get_db()
        try:
            status = list_status(conn)
            admin = is_admin()
            return {'live_admin': admin,
                    'fno_reminder': fno_reminder_text(status) if admin else None,
                    'fno_list_on': status['fno'] is not None and fno_list_active(conn)}
        finally:
            conn.close()
    except Exception:
        return {}     # the strip is a convenience; never break a page over it


# ---------------------------------------------------------------- routes

@bp.route('/lists')
@admin_required
def lists_page():
    conn = get_db()
    try:
        ensure_tables(conn)
        status = list_status(conn)
        holdings = get_fund_holdings(conn)
        fno = sorted(get_fno_symbols(conn))
        tm = sorted(get_tm_symbols(conn))
        futures = get_futures(conn)
        tracked = {r['symbol'] for r in conn.execute(
            'SELECT DISTINCT symbol FROM profit_tracker WHERE user_id = ?', (current_user.id,))}
    finally:
        conn.close()
    tm_info = {'scanned': len(set(tm) & tracked), 'missing': len(set(tm) - tracked)}
    return render_template('live/lists.html', active_page='live_lists', status=status,
                           holdings=holdings, funds=FUNDS, fno=fno, tm=tm, tm_info=tm_info,
                           tm_name=TM_NAME, futures=futures,
                           # Only once there is an F&O list to check against.
                           futures_not_fno=[s for s in futures if s not in set(fno)] if fno else [])


# Example uploads linked from How it works, in the exact shape each parser reads.
# This repo is public: large, well-known names only, never the funds' own holdings.
EXAMPLES = {
    'funds': ('Example_Fund_Stocks.xlsx', {'WM': ['Stock', 'RELIANCE', 'TCS', 'CASH'],
                                           'GM': ['Stock', 'INFY', 'GOLDBEES', 'CASH'],
                                           'PM': ['Stock', 'RELIANCE', 'ITC', 'CASH']}),
    'fno': ('Example_FNO_Stocks.xlsx', {'Sheet1': ['Symbols', 'RELIANCE', 'TCS', 'INFY', 'ITC']}),
    'tm': ('Example_Nifty_Total_Market.csv',
           'Company Name,Industry,Symbol,ISIN Code\r\n'
           'Infosys Ltd.,Information Technology,INFY,INE009A01021\r\n'
           'ITC Ltd.,Fast Moving Consumer Goods,ITC,INE154A01025\r\n'
           'Reliance Industries Ltd.,Oil Gas & Consumable Fuels,RELIANCE,INE002A01018\r\n'
           'Tata Consultancy Services Ltd.,Information Technology,TCS,INE467B01029\r\n'),
}


@bp.route('/lists/example/<name>')
@admin_required
def list_example(name):
    if name not in EXAMPLES:
        abort(404)
    filename, content = EXAMPLES[name]
    if isinstance(content, str):
        out = io.BytesIO(content.encode())
    else:
        book = Workbook()
        book.remove(book.active)
        for title, column in content.items():
            sheet = book.create_sheet(title)
            for cell in column:
                sheet.append([cell])
        out = io.BytesIO()
        book.save(out)
        out.seek(0)
    return send_file(out, as_attachment=True, download_name=filename)


@bp.route('/lists/futures', methods=['POST'])
@admin_required
def futures_save():
    """The futures box as typed: symbols split by commas, spaces or new lines."""
    text = (request.get_json(silent=True) or {}).get('text')
    parsed = parse_symbol_column(re.split(r'[\s,;]+', text if isinstance(text, str) else ''), detect_header=False)
    if parsed['invalid']:
        return jsonify({'success': False, 'error': 'Not a symbol: ' + ', '.join(parsed['invalid'][:5])})
    conn = get_db()
    try:
        save_futures(conn, parsed['symbols'])
    finally:
        conn.close()
    return jsonify({'success': True, 'saved': len(parsed['symbols'])})


@bp.route('/lists/funds/preview', methods=['POST'])
@admin_required
def funds_preview():
    file = request.files.get('file')
    if not file or not file.filename:
        return jsonify({'success': False, 'error': 'Choose a file first.'})
    funds, notes, error = parse_fund_workbook(file)
    if error:
        return jsonify({'success': False, 'error': error, 'notes': notes})
    return jsonify({'success': True, 'funds': funds, 'notes': notes, 'filename': file.filename,
                    'names': FUND_NAMES})


@bp.route('/lists/funds/apply', methods=['POST'])
@admin_required
def funds_apply():
    data = request.get_json(silent=True) or {}
    raw = data.get('funds') or {}
    funds = {}
    for code, _ in FUNDS:
        # Re-clean on the server; never trust the browser's copy as-is.
        funds[code] = parse_symbol_column(raw.get(code) or [], detect_header=False)['symbols']
        if not funds[code]:
            return jsonify({'success': False, 'error': f'{FUND_NAMES[code]} has no symbols.'})
    conn = get_db()
    try:
        ensure_tables(conn)
        total = save_fund_holdings(conn, funds, data.get('filename'))
    finally:
        conn.close()
    # New holdings need Exit Radar readings; refresh in the background.
    from . import radar
    radar.try_start('lists', force=True)
    return jsonify({'success': True, 'saved': total})


@bp.route('/lists/fno/preview', methods=['POST'])
@admin_required
def fno_preview():
    file = request.files.get('file')
    if not file or not file.filename:
        return jsonify({'success': False, 'error': 'Choose a file first.'})
    parsed, error = parse_fno_file(file)
    if error:
        return jsonify({'success': False, 'error': error})
    conn = get_db()
    try:
        ensure_tables(conn)
        diff = preview_fno_change(conn, parsed['symbols'], current_user.id)
    finally:
        conn.close()
    return jsonify({'success': True, 'symbols': parsed['symbols'], 'header': parsed['header'],
                    'duplicates': parsed['duplicates'], 'invalid': parsed['invalid'],
                    'filename': file.filename, **diff})


@bp.route('/lists/fno/apply', methods=['POST'])
@admin_required
def fno_apply():
    data = request.get_json(silent=True) or {}
    symbols = parse_symbol_column(data.get('symbols') or [], detect_header=False)['symbols']
    if not symbols:
        return jsonify({'success': False, 'error': 'No symbols to save.'})
    conn = get_db()
    try:
        changed = apply_fno_list(conn, symbols, data.get('filename'))
    finally:
        conn.close()
    return jsonify({'success': True, 'saved': len(symbols), 'changed': changed})


@bp.route('/lists/tm/preview', methods=['POST'])
@admin_required
def tm_preview():
    file = request.files.get('file')
    if not file or not file.filename:
        return jsonify({'success': False, 'error': 'Choose a file first.'})
    parsed, error = parse_tm_file(file)
    if error:
        return jsonify({'success': False, 'error': error})
    conn = get_db()
    try:
        ensure_tables(conn)
        diff = preview_tm_change(conn, parsed['symbols'], current_user.id)
    finally:
        conn.close()
    return jsonify({'success': True, 'symbols': parsed['symbols'], 'header': parsed['header'],
                    'column': parsed['column'], 'duplicates': parsed['duplicates'],
                    'invalid': parsed['invalid'], 'filename': file.filename,
                    'industries': parsed['industries'],
                    'industry_count': len(set(parsed['industries'].values())), **diff})


@bp.route('/lists/tm/apply', methods=['POST'])
@admin_required
def tm_apply():
    data = request.get_json(silent=True) or {}
    symbols = parse_symbol_column(data.get('symbols') or [], detect_header=False)['symbols']
    if not symbols:
        return jsonify({'success': False, 'error': 'No symbols to save.'})
    raw = data.get('industries') if isinstance(data.get('industries'), dict) else {}
    keep = set(symbols)
    industries = {_clean_symbol(k): v.strip()[:80] for k, v in raw.items()
                  if isinstance(v, str) and v.strip() and _clean_symbol(k) in keep}
    conn = get_db()
    try:
        apply_tm_list(conn, symbols, data.get('filename'), industries)
    finally:
        conn.close()
    # The page drops stocks off the list at once; in market hours a fresh scan
    # also brings the "scanned" count in line.
    from . import clock, engine
    if clock.in_scan_window(clock.now_ist()):
        engine.try_start('lists', force=True)
    return jsonify({'success': True, 'saved': len(symbols)})
