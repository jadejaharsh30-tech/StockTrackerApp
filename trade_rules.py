"""
Trade classification rules shared by the dashboard, GO list, AJAX add and the
nightly archive (daily_tasks.py).

These used to be copied into app.py and daily_tasks.py separately, and the
GO/WAIT test was re-typed in four places. Keep every caller on this module so a
rule change lands everywhere at once.
"""

FUND = "FUND"
PROP = "PROP"
FUND_PROP = "FUND + PROP"
NO_ENTRY = "NO ENTRY"

# Categories that are eligible for a GO trigger.
TRACKED_CATEGORIES = (FUND, PROP, FUND_PROP)

# Remarks that put a stock on the watchlist in the nightly archive.
REMARK_BELOW_ROUNDING = "Rounding > CMP"
REMARK_SCAN_BELOW_ATH = "Close <= ATH at scan"
WATCHLIST_REMARKS = (REMARK_BELOW_ROUNDING, REMARK_SCAN_BELOW_ATH,
                     "ATH Profit is 'N'", "ATH OP is 'N'")


def get_investment_category(ath_outperformance, ath_profit, idx_type):
    """
    ATH outperformance is the hard gate. Profit at ATH qualifies a stock for
    the fund; F&O qualifies it for prop. A stock with both qualifies for both,
    and is reported as FUND + PROP so neither desk misses it.
    """
    if ath_outperformance != 'Y':
        return NO_ENTRY, "ATH OP is 'N'"
    if ath_profit == 'Y':
        return (FUND_PROP if idx_type == 'FNO' else FUND), ""
    if idx_type == 'FNO':
        return PROP, ""
    return NO_ENTRY, "Index is not 'FNO'"


def is_from_scan(stock):
    """True for dashboard rows added from the EOD ATH scan (Add Selected)."""
    try:
        return stock['source'] == 'scan'
    except (KeyError, IndexError):
        return False   # row predates the source column: treat as hand-added


def rounding_flag(stock, price):
    """
    The 'CMP > Rounding' leg of the GO trigger, as 'Y', 'N' or 'N/A'.

    For rows added from the scan, Rounding IS the scan's trigger price, i.e. the
    previous ATH, so this test and the scan's Close > ATH check the same level.
    Re-testing it against the live price made GO/WAIT drift with every tick, so
    scan rows carry the scan's own verdict. Hand-added rows have a rounding
    level of the user's choosing and keep the live comparison.
    """
    if is_from_scan(stock):
        flag = stock['is_close_above_ath']
        return flag if flag in ('Y', 'N') else 'N/A'
    if price is None or price == 'N/A':
        return 'N/A'
    return 'Y' if price > stock['rounding'] else 'N'


def rounding_remark(stock):
    """Remark shown when rounding_flag() is 'N'."""
    return REMARK_SCAN_BELOW_ATH if is_from_scan(stock) else REMARK_BELOW_ROUNDING


def final_trigger(category, stock, rounding_ok, base_remark=""):
    """
    GO when the category is tradeable and green candle, rounding and
    close-above-ATH all hold. Returns (trigger, remark).
    """
    if category not in TRACKED_CATEGORIES:
        return 'WAIT', base_remark
    if (stock['is_green_candle'] == 'Y' and rounding_ok == 'Y'
            and stock['is_close_above_ath'] == 'Y'):
        return 'GO', ""
    if rounding_ok == 'N':
        return 'WAIT', rounding_remark(stock)
    return 'WAIT', base_remark
