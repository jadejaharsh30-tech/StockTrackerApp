"""
Compare calculate_rs_outperformance against the TradingView indicator's formula.

The Pine source ("Anchored & ATH StockVal - Harshraj", Bars Back = 212 on the
user's chart) anchors like this:

    rs          = close / comp * 100              # comp forward-filled onto the stock's bars
    anchor      = rs at bar_index == last_bar_index - barsBackInput
                  ... or at bar_index == 0 when the listing is shorter
    anchoredRS  = rs / anchor * 100
    ath_value   = running max of anchoredRS from the anchor bar onward

bar_index counts the STOCK's bars on TradingView's chart, which include the
Diwali Muhurat session. Yahoo has that session for neither the stock nor the
index, so the scanner adds the Muhurat dates from special_sessions.json to its
count. What this checks:

  1. No Muhurat, no gaps: numbers equal Pine's exactly, anchor 212 bars back.
  2. A Muhurat session inside the window (Yahoo has no bar, the chart does):
     the anchor still lands on Pine's anchor date.
  3. A session missing from the index: the anchor does not move (Pine counts
     the stock's bars, not the index's).
  4. A short listing anchors at its first bar, like Pine.
  5. The real special_sessions.json: 8 Nov 2026 is counted.
  6. card.rs_line draws the same window the verdict uses.

Run directly:  python test_rs_matches_pine.py
"""
import numpy as np
import pandas as pd

import scanner_engine as se

BARS_BACK = 212


def pine(stock_tv, index_tv):
    """Pine's anchoring on TradingView's own bars (the stock's chart). Returns (anchor date, curr, ath)."""
    comp = index_tv.reindex(stock_tv.index).ffill()
    raw = stock_tv / comp * 100.0
    pos = max(0, len(raw) - 1 - BARS_BACK)
    line = raw.iloc[pos:] / raw.iloc[pos] * 100.0
    return raw.index[pos].date().isoformat(), round(float(line.iloc[-1]), 2), round(float(line.max()), 2)


def series(dates, seed):
    rng = np.random.default_rng(seed)
    n = len(dates)
    index = pd.Series(20000 * np.cumprod(1 + rng.normal(0.0004, 0.006, n)), index=dates)
    stock = pd.Series(500 * np.cumprod(1 + rng.normal(0.0011, 0.017, n)), index=dates)
    return stock, index


def ours(stock, index):
    """The scanner's call: history before the last bar, the last bar as 'today'."""
    today = stock.index[-1]
    return se.calculate_rs_outperformance(stock.iloc[:-1], float(stock.iloc[-1]), today, index)


def with_special(dates):
    se.special_session_dates = lambda: sorted(pd.Timestamp(d) for d in dates)


real_special = se.special_session_dates
failures = 0


def check(name, cond, detail=''):
    global failures
    failures += not cond
    print(f"{'ok  ' if cond else 'FAIL'} {name}  {detail}")


def main():
    print(f"configured: PINE_BARS_BACK={se.PINE_BARS_BACK}, full window LOOKBACK={se.LOOKBACK} chart bars\n")
    assert se.PINE_BARS_BACK == BARS_BACK and se.LOOKBACK == BARS_BACK + 1

    # 1. No Muhurat, no gaps: exact agreement.
    with_special([])
    for n, seed in ((248, 5), (260, 12), (300, 99), (400, 77)):
        dates = pd.bdate_range('2024-01-02', periods=n)
        stock, index = series(dates, seed)
        want, got = pine(stock, index), ours(stock, index)
        check(f"plain n={n}", (got['rs_anchor_date'], got['current_rs'], got['ath_rs']) == want and got['rs_window'] == se.LOOKBACK,
              f"pine {want} | ours {got['rs_anchor_date']} {got['current_rs']} {got['ath_rs']} window={got['rs_window']}")

    # 2. Muhurat on a Sunday inside the window: the chart has the bar, Yahoo doesn't.
    tv_dates = pd.bdate_range('2026-01-01', '2026-12-18').union(pd.DatetimeIndex(['2026-11-08']))
    stock_tv, index_tv = series(tv_dates, 3)
    yahoo = tv_dates[tv_dates != pd.Timestamp('2026-11-08')]
    with_special(['2026-11-08'])
    want = pine(stock_tv, index_tv)
    got = ours(stock_tv.reindex(yahoo), index_tv.reindex(yahoo))
    check("muhurat in window: anchor", got['rs_anchor_date'] == want[0] and got['rs_window'] == se.LOOKBACK,
          f"pine {want[0]} | ours {got['rs_anchor_date']} window={got['rs_window']}")
    check("muhurat in window: current RS", got['current_rs'] == want[1], f"pine {want[1]} | ours {got['current_rs']}")
    with_special([])
    old = ours(stock_tv.reindex(yahoo), index_tv.reindex(yahoo))
    prev = yahoo[yahoo.get_loc(pd.Timestamp(want[0])) - 1].date().isoformat()
    check("without the Muhurat date it would reach one session further back",
          old['rs_anchor_date'] == prev, f"{old['rs_anchor_date']} vs {want[0]}")

    # 3. A session missing from the index: the anchor stays put.
    with_special([])
    dates = pd.bdate_range('2025-01-01', periods=300)
    stock, index = series(dates, 8)
    gap = dates[200]
    want = pine(stock, index.drop(gap))
    got = ours(stock, index.drop(gap))
    check("index gap: anchor unchanged", got['rs_anchor_date'] == want[0] and got['rs_window'] == se.LOOKBACK,
          f"pine {want[0]} | ours {got['rs_anchor_date']}")
    check("index gap: current RS", got['current_rs'] == want[1], f"pine {want[1]} | ours {got['current_rs']}")

    # 4. Short listing: anchored at the first bar.
    dates = pd.bdate_range('2025-06-02', periods=120)
    stock, index = series(dates, 21)
    want, got = pine(stock, index), ours(stock, index)
    check("short listing", (got['rs_anchor_date'], got['current_rs'], got['ath_rs']) == want and got['rs_window'] == 120,
          f"pine {want} | ours {got['rs_anchor_date']} {got['current_rs']} {got['ath_rs']} window={got['rs_window']}")

    # 5. The real file counts 8 Nov 2026.
    se.special_session_dates = real_special
    check("special_sessions.json has 8 Nov 2026", pd.Timestamp('2026-11-08') in se.special_session_dates())
    anchor, bars = se.rs_anchor(yahoo)
    want = pine(stock_tv, index_tv)[0]
    check("real file: anchor matches the chart", anchor.date().isoformat() == want and bars == se.LOOKBACK,
          f"{anchor.date()} vs {want}")

    # 6. The Stock Detail chart draws the same window.
    from turtle_live.card import rs_line
    s, i = stock_tv.reindex(yahoo), index_tv.reindex(yahoo)
    line, got = rs_line(s, i), ours(s, i)
    check("card chart = verdict window", line[0][0] == got['rs_anchor_date'] and line[-1][1] == got['current_rs']
          and max(v for _, v in line) == got['ath_rs'], f"{line[0][0]} .. {line[-1]}")

    if failures:
        raise SystemExit(f"{failures} check(s) failed")
    print("\nRS anchors where the indicator does: 212 bars back on the stock's chart, Muhurat counted.")


if __name__ == '__main__':
    main()
