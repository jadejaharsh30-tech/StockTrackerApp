"""
Stock detail page (Phase 4): one stock on one page, built only from the app's
own data and rules. There is no written analysis: every line is a number, or
one of our rules applied to one.

  ath checks   the scanners' tests on the latest session. Close above the
               previous all-time high (the highest high before this session),
               RS at its window high (calculate_rs_outperformance, the function
               both scanners call), TTM profit at or above the best reported FY
               and the latest quarter at or above every earlier one
               (profit_scanner.classify_symbol). The green candle is shown too.
  exit checks  the Exit Radar's three checks. A fund holding shows the radar's
               own latest reading, overrides included; any other stock is
               computed the same way (radar.compute_symbol) when the card is
               built.
  rating       the Turtle 4-pillar grade from Fundamental Analysis
               (get_stock_fundamentals): score out of 100, grade, pillars.
  charts       about a year of daily candles with the previous ATH, Supertrend,
               the Zig Zag line and the swing low; RS against the Nifty 500
               rebased to 100 at the window's anchor; quarterly and yearly
               profit.

A card is built on request and kept for CARD_TTL seconds in stock_cards, so
repeat views don't go back to Yahoo. Everything that lives in the database
(fund badges, Profit Manager, the radar's reading and overrides, the live
scan's verdict) is read fresh on every view instead. Each part fails on its
own: no index means no RS, no fundamentals means no rating, and the rest still
shows.
"""
import json
import logging
import math
import re
import time

import pandas as pd
import yfinance as yf

from scanner_engine import (LOOKBACK, MIN_RS_SESSIONS, RS_BENCHMARK, _symbol_frame,
                            calculate_rs_outperformance, fetch_nifty_live)
from trade_rules import get_investment_category

from . import clock, radar
from .db import get_db
from .indicators import supertrend, zigzag
from .lists import classify_holding, get_fno_symbols, holdings_by_symbol
from .settings import owner_user_id

logger = logging.getLogger(__name__)

CARD_TTL = 15 * 60            # a built card is reused for this long
KEEP_CARDS_DAYS = 7           # cached cards older than this are deleted
CHART_BARS = 250              # about a year of daily candles on the price chart
QUARTERS_SHOWN = 12           # bars on the quarterly profit chart (the rule uses them all)
SYMBOL_RE = re.compile(r'^[A-Z0-9&_\-]{1,20}$')
PILLARS = (('Growth', 'Growth'), ('Profitability', 'Quality'),
           ('Valuation', 'Value'), ('Technicals', 'Technical'))


def normalise_symbol(raw):
    """'titan', 'TITAN.NS' -> 'TITAN'; None if it can't be an NSE symbol."""
    sym = (raw or '').strip().upper()
    if sym.endswith('.NS'):
        sym = sym[:-3]
    return sym if SYMBOL_RE.match(sym) else None


def universe(conn):
    """
    {symbol: [sources]} for the stocks the shared pages cover: the scan owner's
    Profit Manager list and every fund holding (cash excluded). The read-only
    link opens only these, so a stranger can't use it to query anything else.
    """
    out = {}
    try:
        owner = owner_user_id(conn)
        if owner is not None:
            for r in conn.execute('SELECT symbol FROM profit_tracker WHERE user_id = ?', (owner,)):
                if r['symbol']:
                    out.setdefault(r['symbol'].strip().upper(), []).append('pm')
    except Exception as e:      # profit_tracker missing on a bare database
        logger.warning('Stock page: could not read Profit Manager: %s', e)
    for r in conn.execute("SELECT DISTINCT symbol FROM fund_holdings WHERE kind != 'cash'"):
        out.setdefault(r['symbol'], []).append('fund')
    return out


# ------------------------------------------------------------------ building

def download_prices(symbol):
    """The stock's whole daily history from Yahoo, unadjusted, oldest first (or None)."""
    try:
        data = yf.download(f'{symbol}.NS', period='max', interval='1d',
                           auto_adjust=False, progress=False)
    except Exception as e:
        logger.warning('Stock page: price download for %s failed: %s', symbol, e)
        return None
    if data is None or data.empty:
        return None
    frame = _symbol_frame(data, f'{symbol}.NS')
    if frame is None:
        return None
    frame = frame[['Open', 'High', 'Low', 'Close', 'Volume']].dropna(subset=['High', 'Low', 'Close'])
    frame.index = pd.to_datetime(frame.index).normalize()
    frame = frame[~frame.index.duplicated(keep='last')].sort_index()
    return frame if len(frame) else None


def rs_line(closes, nifty):
    """
    The anchored RS line the scanners judge, as [(date, value)]: stock/index on
    shared sessions, the last LOOKBACK rows, rebased to 100 at the first. The
    same steps as calculate_rs_outperformance, so its last value and its
    maximum are that function's current_rs and ath_rs.
    """
    aligned = pd.DataFrame({'Stock': closes, 'Index': nifty}).dropna()
    if len(aligned) < MIN_RS_SESSIONS:
        return []
    ratio = (aligned['Stock'] / aligned['Index']).iloc[-LOOKBACK:]
    anchor = float(ratio.iloc[0])
    if anchor == 0:
        return []
    return [(ix.date().isoformat(), round(float(v) / anchor * 100, 2)) for ix, v in ratio.items()]


def _plain(v):
    """JSON-safe copy: numpy scalars to Python, NaN and infinity to None (browsers reject NaN)."""
    if isinstance(v, dict):
        return {str(k): _plain(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [_plain(x) for x in v]
    if hasattr(v, 'item') and not isinstance(v, (str, bytes)):
        v = v.item()
    if isinstance(v, float) and (math.isnan(v) or math.isinf(v)):
        return None
    return v


def _r(v, d=2):
    return None if v is None or pd.isna(v) else round(float(v), d)


def _price_part(frame, now):
    dates = [ix.date() for ix in frame.index]
    last = frame.iloc[-1]
    close = float(last['Close'])
    prev_close = float(frame['Close'].iloc[-2]) if len(frame) >= 2 else None
    session = dates[-1]
    price = {
        'session': session.isoformat(),
        'intraday': session == now.date() and clock.market_phase(now) == 'open',
        'open': _r(last['Open']), 'high': _r(last['High']), 'low': _r(last['Low']),
        'close': _r(close), 'volume': None if pd.isna(last['Volume']) else int(last['Volume']),
        'prev_close': _r(prev_close),
        'change_pct': _r((close / prev_close - 1) * 100) if prev_close else None,
        'first_session': dates[0].isoformat(),
    }

    ath = {'verdict': 'N/A'}
    prior = frame.iloc[:-1]
    if len(prior):
        prev_ath = float(prior['High'].max())
        high = float(last['High'])
        ath = {
            'prev_ath': _r(prev_ath),
            'prev_ath_date': prior['High'].idxmax().date().isoformat(),
            'high': _r(high),
            # The scanners' rules: the day's high reaching the ATH is a hit,
            # the close above it is the breakout, close >= previous close is green.
            'hit': 'Y' if round(high, 2) >= round(prev_ath, 2) else 'N',
            'verdict': 'Y' if round(close, 2) > round(prev_ath, 2) else 'N',
            'green': ('Y' if close >= prev_close else 'N') if prev_close else 'N/A',
            'from_ath_pct': _r((close / prev_ath - 1) * 100) if prev_ath else None,
        }
    return price, ath


def _rs_part(frame, nifty):
    if nifty is None:
        return {'verdict': 'N/A', 'reason': f'the Nifty 500 ({RS_BENCHMARK}) could not be fetched'}, []
    closes = frame['Close'].astype(float)
    rs = calculate_rs_outperformance(closes.iloc[:-1], float(closes.iloc[-1]), closes.index[-1], nifty)
    out = {'verdict': rs.get('is_outperforming', 'N/A'), 'current': rs.get('current_rs'),
           'high': rs.get('ath_rs'), 'window': rs.get('rs_window'),
           'anchor_date': rs.get('rs_anchor_date'), 'full_window': LOOKBACK}
    if out['current'] is None:
        out['reason'] = (f"only {rs.get('rs_window') or 0} sessions shared with the index; "
                         f"{MIN_RS_SESSIONS} are needed")
    return out, rs_line(closes, nifty)


def _profit_part(symbol):
    from profit_scanner import classify_symbol, get_series
    conn = get_db()
    try:
        verdict = classify_symbol(conn, symbol)
        quarters = [v for _, v in get_series(conn, symbol, 'Q')]
        years = [v for _, v in get_series(conn, symbol, 'A')]
    finally:
        conn.close()
    return {
        'flag': verdict['profit_flag'], 'ttm_ath': verdict['profit_ttm_ath'],
        'qtr_ath': verdict['profit_qtr_ath'], 'yoy': verdict['profit_yoy'],
        'ttm': verdict['profit_ttm'], 'peak_fy': verdict['profit_peak_fy'],
        'reason': verdict['profit_reason'],
        'quarters': quarters, 'years': years,
        'latest_q': quarters[-1] if quarters else None,
        'best_earlier_q': max(quarters[:-1]) if len(quarters) > 1 else None,
        'year_ago_q': quarters[-5] if len(quarters) >= 5 else None,
    }


def _exit_and_overlays(symbol, kind, frame, nifty, now):
    """
    The Exit Radar's reading for this stock, computed exactly as a refresh
    would (two years of settled sessions, special-session candles added), plus
    the Supertrend line and Zig Zag pivots for the chart from the same bars.
    """
    cutoff = radar.settled_cutoff(now)
    start = pd.Timestamp(now.date()) - pd.DateOffset(years=2)
    if frame.index.tz is not None:
        start = start.tz_localize(frame.index.tz)
    settled = frame[(frame.index >= start) & [ix.date() <= cutoff for ix in frame.index]]
    sessions = radar.load_special_sessions()
    settled, missing = radar.add_special_sessions(symbol, settled, sessions)
    profit = radar.profit_info([symbol]).get(symbol) if kind == 'stock' else None
    reading = radar.compute_symbol(symbol, kind, settled, nifty, profit, missing)

    overlays = {'supertrend': [], 'zigzag': []}
    if settled is not None and len(settled) >= radar.ST_PERIOD:
        high = [float(v) for v in settled['High']]
        low = [float(v) for v in settled['Low']]
        close = [float(v) for v in settled['Close']]
        dates = [ix.date().isoformat() for ix in settled.index]
        st, direction = supertrend(high, low, close, radar.ST_FACTOR, radar.ST_PERIOD)
        overlays['supertrend'] = [[dates[i], round(st[i], 2), direction[i]]
                                  for i in range(radar.ST_PERIOD, len(dates))
                                  if st[i] is not None and not pd.isna(st[i])]
        overlays['zigzag'] = [[dates[p['index']], round(p['price'], 2), bool(p['is_high'])]
                              for p in zigzag(high, low, radar.ZZ_DEVIATION, radar.ZZ_DEPTH)]
    return reading, overlays, sessions


def _rating_part(symbol, kind):
    """The 4-pillar grade and Yahoo's company details, via Fundamental Analysis."""
    try:
        from fundamental_analysis import data_manager, get_stock_fundamentals
    except Exception as e:
        logger.error('Stock page: Fundamental Analysis unavailable: %s', e)
        return None, {}, 'Fundamental Analysis could not be loaded'
    info = {}
    try:
        info = (data_manager.get_fundamentals(symbol) or {}).get('info') or {}
    except Exception as e:
        logger.warning('Stock page: fundamentals for %s failed: %s', symbol, e)
    company = {
        'name': info.get('longName') or info.get('shortName'),
        'sector': info.get('sector'), 'industry': info.get('industry'),
        'summary': info.get('longBusinessSummary'), 'website': info.get('website'),
    }
    if kind != 'stock':
        return None, company, 'ETFs are not rated'
    try:
        fd = get_stock_fundamentals(symbol)
    except Exception as e:
        logger.warning('Stock page: 4-pillar score for %s failed: %s', symbol, e)
        fd = None
    if not fd:
        return None, company, 'Yahoo Finance has no fundamentals for this stock'

    def num(key, scale=1.0):
        v = info.get(key)
        try:
            return None if v is None else round(float(v) * scale, 2)
        except (TypeError, ValueError):
            return None

    weights = fd.get('weights_used') or {}
    rating = {
        'score': fd.get('health_score'), 'grade': fd.get('grade'),
        'pillars': [{'key': key, 'label': label, 'score': (fd.get('pillar_scores') or {}).get(key),
                     'weight': weights.get(key)} for key, label in PILLARS],
        'breakdown': [{'label': label, 'items': (fd.get('score_breakdown') or {}).get(key, [])}
                      for key, label in PILLARS],
        'metrics': {
            'market_cap_cr': num('marketCap', 1e-7),
            'pe': num('trailingPE'), 'pb': num('priceToBook'),
            'peg': fd.get('peg_ratio') or None,
            'roe_pct': num('returnOnEquity', 100), 'net_margin_pct': num('profitMargins', 100),
            'debt_to_equity': num('debtToEquity', 0.01),
            'high_52w': num('fiftyTwoWeekHigh'), 'low_52w': num('fiftyTwoWeekLow'),
            'return_12m_pct': _r(fd.get('return_12m')), 'from_52w_high_pct': _r(fd.get('drawdown')),
        },
    }
    company['name'] = company['name'] or fd.get('name')
    company['sector'] = company['sector'] or fd.get('sector')
    return rating, company, None


def build_card(symbol, now=None):
    """Everything that comes from Yahoo or is computed, as one JSON-able dict."""
    now = now or clock.now_ist()
    kind = classify_holding(symbol)
    card = {'symbol': symbol, 'kind': kind, 'built_at': clock.fmt(now),
            'built_epoch': time.time()}
    if kind == 'cash':
        card['error'] = f'{symbol} is the funds\' cash line, not a listed stock.'
        return card

    frame = download_prices(symbol)
    if frame is None:
        card['error'] = (f'Yahoo Finance returned no prices for {symbol}.NS. '
                         f'Check the symbol, or try again in a minute.')
        return card

    try:
        nifty = fetch_nifty_live()
    except Exception as e:
        logger.warning('Stock page: index fetch failed: %s', e)
        nifty = None

    card['price'], card['ath'] = _price_part(frame, now)
    card['rs'], rs_series = _rs_part(frame, nifty)
    card['profit'] = _profit_part(symbol) if kind == 'stock' else None
    reading, overlays, sessions = _exit_and_overlays(symbol, kind, frame, nifty, now)
    card['exit_computed'] = reading
    card['rating'], card['company'], card['rating_error'] = _rating_part(symbol, kind)

    # The price chart: the last year of Yahoo's candles, with the stored
    # special-session candles added so it looks like TradingView's.
    shown, _ = radar.add_special_sessions(symbol, frame.iloc[-(CHART_BARS + 10):], sessions)
    shown = shown.iloc[-CHART_BARS:]
    first = shown.index[0].date().isoformat()
    card['chart'] = {
        # A missing open (Yahoo has a few) is drawn at the close rather than breaking the chart.
        'candles': [[ix.date().isoformat(), _r(r['Close'] if pd.isna(r['Open']) else r['Open']),
                     _r(r['High']), _r(r['Low']), _r(r['Close']),
                     0 if pd.isna(r['Volume']) else int(r['Volume'])] for ix, r in shown.iterrows()],
        'supertrend': [p for p in overlays['supertrend'] if p[0] >= first],
        'zigzag': [p for p in overlays['zigzag'] if p[0] >= first],
    }
    card['rs_chart'] = rs_series
    return _plain(card)


# ------------------------------------------------------------------ reading

def _save(card):
    conn = get_db()
    try:
        conn.execute('INSERT OR REPLACE INTO stock_cards (symbol, built_epoch, data) VALUES (?, ?, ?)',
                     (card['symbol'], card['built_epoch'], json.dumps(card)))
        conn.execute('DELETE FROM stock_cards WHERE built_epoch < ?',
                     (time.time() - KEEP_CARDS_DAYS * 86400,))
        conn.commit()
    finally:
        conn.close()


def _cached(symbol):
    conn = get_db()
    try:
        row = conn.execute('SELECT built_epoch, data FROM stock_cards WHERE symbol = ?',
                           (symbol,)).fetchone()
    finally:
        conn.close()
    if row and time.time() - row['built_epoch'] < CARD_TTL:
        return json.loads(row['data'])
    return None


def get_card(symbol, refresh=False, public=False):
    """The card for one stock: cached Yahoo part plus the database part, read now."""
    card = None if refresh else _cached(symbol)
    if card is None:
        card = build_card(symbol)
        if not card.get('error'):
            _save(card)
    conn = get_db()
    try:
        return decorate(card, conn, public)
    finally:
        conn.close()


def decorate(card, conn, public=False):
    """Add what lives in the database, so it is never older than the page view."""
    sym = card['symbol']
    card = dict(card)
    card['age_seconds'] = max(0, int(time.time() - card.get('built_epoch', time.time())))
    card['funds'] = holdings_by_symbol(conn).get(sym, [])
    card['fno'] = sym in get_fno_symbols(conn)

    owner = owner_user_id(conn)
    pm = None
    if owner is not None:
        try:
            pm = conn.execute('SELECT ath_profit, idx_type FROM profit_tracker WHERE user_id = ? AND symbol = ?',
                              (owner, sym)).fetchone()
        except Exception:
            pm = None
    card['pm'] = None
    if pm:
        rs_verdict = (card.get('rs') or {}).get('verdict')
        category, reason = get_investment_category(rs_verdict, pm['ath_profit'], pm['idx_type'])
        card['pm'] = {'ath_profit': pm['ath_profit'], 'idx_type': pm['idx_type'],
                      'category': category, 'reason': reason}
        card['fno'] = card['fno'] or pm['idx_type'] == 'FNO'

    try:
        base = conn.execute('SELECT previous_ath FROM ath_tracking_table WHERE symbol = ?', (sym,)).fetchone()
    except Exception:
        base = None
    card['scanner_baseline'] = _r(base['previous_ath']) if base and base['previous_ath'] else None

    if card.get('error'):
        return card

    # Exit checks: the radar's own reading for a holding, else the computed one.
    reading, source, run = None, 'computed', None
    if card['funds']:
        reading = radar.latest_reading(conn, sym)
        if reading and not reading.get('error'):
            source = 'radar'
            run = conn.execute("SELECT finished_at, session_date FROM radar_runs WHERE status = 'done' "
                               'ORDER BY id DESC LIMIT 1').fetchone()
        else:
            reading = None
    reading = reading or card.get('exit_computed')
    if reading:
        overrides = {(o['symbol'], o['field']): dict(o) for o in conn.execute(
            'SELECT * FROM radar_overrides WHERE symbol = ?', (sym,))}
        scored = radar.score_row(dict(reading, kind=reading.get('kind') or card['kind']), overrides)
        if public:
            for o in scored.get('overrides', {}).values():
                o.pop('set_by', None)
        scored['source'] = source
        if run:
            scored['run_finished_at'] = run['finished_at']
        card['exit'] = scored
    card.pop('exit_computed', None)

    card['live_scan'] = _live_verdict(conn, sym, owner)
    return card


def _live_verdict(conn, sym, owner):
    """This stock's row in the latest finished live scan, classified as the scanner page does."""
    from .engine import _classify
    done = conn.execute("SELECT id, finished_at, session_date FROM live_runs WHERE status = 'done' "
                        'ORDER BY id DESC LIMIT 1').fetchone()
    if not done:
        return None
    row = conn.execute('SELECT data FROM live_results WHERE run_id = ? AND symbol = ?',
                       (done['id'], sym)).fetchone()
    if not row:
        return None
    data = json.loads(row['data'])
    tracker = {}
    if owner is not None:
        tracker = {r['symbol']: (r['ath_profit'], r['idx_type']) for r in conn.execute(
            'SELECT symbol, ath_profit, idx_type FROM profit_tracker WHERE user_id = ? AND symbol = ?',
            (owner, sym))}
    _classify([data], tracker, holdings_by_symbol(conn))
    return {'trigger': data.get('trigger'), 'category': data.get('category'),
            'remark': data.get('remark'), 'finished_at': done['finished_at'],
            'session': done['session_date']}
