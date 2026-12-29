"""
TradingView indicators, ported bar for bar, for the Exit Radar.

Both are checked against TradingView's own output on TradingView's own prices
(see WORKFLOWS.md §8.5). They take plain lists of floats, oldest first, so they
can be tested without pandas or a network.

supertrend()  ta.supertrend(factor, atrPeriod): ATR is Wilder's moving
              average (ta.rma) of true range, seeded with a simple average;
              bands on hl2 that ratchet; direction -1 = uptrend, 1 = downtrend.
zigzag()      the TradingView/ZigZag/9 library with projected pivots off: a
              pivot needs `depth // 2` bars on each side, and the line only
              turns when price has moved at least `deviation` % from the last
              pivot; a more extreme pivot in the same direction moves the last
              pivot instead of adding one.

Pine's na semantics are reproduced deliberately (nz() of a missing band is 0,
comparisons with na are false), because they decide the first few bars, and
the ratcheting bands carry that state forward until the trend first flips.
"""


def true_range(high, low, close):
    out = []
    for i in range(len(close)):
        if i == 0:
            out.append(high[i] - low[i])          # ta.tr(true): no previous close
        else:
            out.append(max(high[i] - low[i], abs(high[i] - close[i - 1]),
                           abs(low[i] - close[i - 1])))
    return out


def rma(values, length):
    """ta.rma: na until `length` values exist, seeded with their simple average."""
    out = [None] * len(values)
    alpha = 1.0 / length
    prev = None
    for i, v in enumerate(values):
        if prev is None:
            if i + 1 >= length:
                prev = sum(values[i + 1 - length:i + 1]) / length
                out[i] = prev
        else:
            prev = alpha * v + (1 - alpha) * prev
            out[i] = prev
    return out


def supertrend(high, low, close, factor=4.0, atr_period=15, start=None):
    """
    Returns (supertrend, direction) lists, raw like Pine's: direction is 1 and
    supertrend 0 or None until the ATR has `atr_period` bars. direction -1 = up.

    `start` (bar, value, direction) puts the line at `value` on that bar, as the
    support of an uptrend (-1) or the resistance of a downtrend (1), and goes on
    from there by the same rules: a value typed by hand then trails and flips
    just as the indicator's own would.
    """
    n = len(close)
    atr = rma(true_range(high, low, close), atr_period)
    st_out, dir_out = [None] * n, [None] * n
    prev_lower = prev_upper = None      # band values after the ratchet, previous bar
    prev_st = None
    for i in range(n):
        src = (high[i] + low[i]) / 2
        if atr[i] is None:
            upper = lower = None
        else:
            upper = src + factor * atr[i]
            lower = src - factor * atr[i]
        p_lower = prev_lower if prev_lower is not None else 0.0     # nz(lowerBand[1])
        p_upper = prev_upper if prev_upper is not None else 0.0     # nz(upperBand[1])
        c1 = close[i - 1] if i > 0 else None
        if not ((lower is not None and lower > p_lower) or (c1 is not None and c1 < p_lower)):
            lower = p_lower
        if not ((upper is not None and upper < p_upper) or (c1 is not None and c1 > p_upper)):
            upper = p_upper
        if start and i == start[0]:
            if start[2] == -1:
                lower = start[1]
                direction = 1 if close[i] < lower else -1
            else:
                upper = start[1]
                direction = -1 if close[i] > upper else 1
        elif i == 0 or atr[i - 1] is None:
            direction = 1
        elif prev_st is not None and prev_st == p_upper:
            direction = -1 if (upper is not None and close[i] > upper) else 1
        else:
            direction = 1 if (lower is not None and close[i] < lower) else -1
        st = lower if direction == -1 else upper
        st_out[i], dir_out[i] = st, direction     # raw, as Pine: 0 / na while ATR warms up
        prev_lower, prev_upper, prev_st = lower, upper, st
    return st_out, dir_out


def _pivot_at(src, i, length, is_high):
    """findPivotPoint: bar i - length is a pivot of `src`, judged at bar i."""
    if length * 2 > i:
        return None
    k = i - length
    price = src[k]
    for j in range(k + 1, i + 1):              # the bars after it may equal, not exceed
        if (is_high and src[j] > price) or (not is_high and src[j] < price):
            return None
    for j in range(k - length, k):             # the bars before it must be strictly beyond
        if (is_high and src[j] >= price) or (not is_high and src[j] <= price):
            return None
    return k


def zigzag(high, low, deviation=5.0, depth=9):
    """
    Pivots as a list of dicts {'is_high', 'index', 'price', 'confirmed_at'},
    oldest first, exactly as the library holds them after the last bar.
    'confirmed_at' is the bar on which the pivot (its latest position) was found.
    """
    legs = max(2, depth // 2)
    pivots = []
    for i in range(len(high)):
        for src, is_high in ((high, True), (low, False)):     # highs first, as the library
            k = _pivot_at(src, i, legs, is_high)
            if k is None:
                continue
            price = src[k]
            if not pivots:
                pivots.append({'is_high': is_high, 'index': k, 'price': price, 'confirmed_at': i})
                continue
            last = pivots[-1]
            if last['is_high'] == is_high:
                if (price > last['price']) if is_high else (price < last['price']):
                    last.update(index=k, price=price, confirmed_at=i)
            elif abs(100.0 * (price - last['price']) / abs(last['price'])) >= deviation:
                pivots.append({'is_high': is_high, 'index': k, 'price': price, 'confirmed_at': i})
    return pivots


def latest_swing_low(pivots):
    """The most recent confirmed pivot low, or None. What TradingView's line shows."""
    for p in reversed(pivots):
        if not p['is_high']:
            return p
    return None


def ath_swing_low(dates, high, low, close, pivots, upto=None, prior=None):
    """
    The swing low the Exit Radar rates against (the user's rule): the ZigZag low
    right before the last all-time high the stock CLOSED above.

    `ref` is the previous-ATH reference. Trading above it without closing above
    it changes nothing. A close above it moves `low` to the last ZigZag low
    before that day, and `ref` to the highest point so far, earlier touches
    included. The new low can be lower than the old one.

    dates are ISO strings. Bars before `upto` are read (all by default). `prior`
    continues from an earlier result instead of the first bar, for a frame that
    doesn't reach back to the all-time high. Returns a dict: ref, ref_date (the
    day of that high), confirmed (the day of the close above the old one), low,
    low_date, and touch, touch_date (a higher high not closed above since).
    """
    n = len(close) if upto is None else upto
    lows = [p for p in pivots if not p['is_high']]
    if prior:
        st = {k: prior.get(k) for k in ('ref', 'ref_date', 'confirmed', 'low', 'low_date', 'touch', 'touch_date')}
        first = next((i for i in range(n) if dates[i] > prior['session']), n)
    else:
        st = {'ref': high[0], 'ref_date': dates[0], 'confirmed': None, 'low': None, 'low_date': None,
              'touch': None, 'touch_date': None}
        first = 1
    for i in range(first, n):
        top = max(high[i], close[i])
        if top > max(st['ref'], st['touch'] or 0):
            st['touch'], st['touch_date'] = top, dates[i]
        if close[i] > st['ref']:
            st.update(ref=st['touch'], ref_date=st['touch_date'], confirmed=dates[i], touch=None, touch_date=None)
            before = [p for p in lows if p['index'] < i]
            if before:
                st.update(low=before[-1]['price'], low_date=dates[before[-1]['index']])
    return st
