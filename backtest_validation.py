"""Fail-closed data checks and valuation conventions for the backtest."""
import numpy as np
import pandas as pd
import pandas_market_calendars as mcal

CASH = "CASH (T-bills)"
# USD per major currency unit. London and Johannesburg quote in minor units.
FX = {
    ".KS": ("KRW=X", -1), ".HK": ("HKD=X", -1),
    ".NS": ("INR=X", -1), ".SR": ("SAR=X", -1),
    ".TW": ("TWD=X", -1), ".T": ("JPY=X", -1),
    ".AX": ("AUDUSD=X", 1), ".L": ("GBPUSD=X", .01),
    ".DE": ("EURUSD=X", 1), ".PA": ("EURUSD=X", 1),
    ".MI": ("EURUSD=X", 1), ".MC": ("EURUSD=X", 1),
    ".SW": ("CHF=X", -1), ".CO": ("DKK=X", -1),
    ".BK": ("THB=X", -1), ".JO": ("ZAR=X", -.01),
}


class DataQualityError(RuntimeError):
    """Required prices, signals or historical coverage are inadequate."""


def fx_spec(ticker):
    return FX.get("." + ticker.rsplit(".", 1)[-1]) if "." in ticker else None


LOCAL_CALENDAR = {
    ".KS": "XKRX", ".HK": "HKEX", ".NS": "NSE", ".SR": "XSAU",
    ".TW": "XTAI", ".T": "JPX", ".AX": "ASX", ".L": "LSE",
    ".DE": "XETR", ".PA": "XPAR", ".MI": "XMIL", ".MC": "XMAD",
    ".SW": "SIX", ".CO": "XCSE", ".BK": "XBKK", ".JO": "XJSE",
}


def usd_prices(prices, unadjusted, equity_tickers, *, return_open=False):
    """Translate local closes into USD with prior-US-close FX observations.

    Carry a local mark only on a scheduled foreign exchange closure, never on
    a session with a missing quote. Return a separate market-open mask so
    simulated purchases/sales cannot execute on carried holiday marks.
    """
    adj, raw = prices.copy(), unadjusted.copy()
    open_mask = pd.DataFrame(True, index=adj.index, columns=equity_tickers)
    calendars = {}
    for ticker in equity_tickers:
        spec = fx_spec(ticker)
        if spec is None or ticker not in adj:
            continue
        fx, unit = spec
        if fx not in adj:
            raise DataQualityError(f"Required FX series missing: {fx} ({ticker})")
        rate = adj[fx].shift(1)
        rate = rate * unit if unit > 0 else abs(unit) / rate
        rate = rate.where(rate > 0)
        cal = LOCAL_CALENDAR["." + ticker.rsplit(".", 1)[-1]]
        if cal not in calendars:
            sessions = mcal.get_calendar(cal).schedule(start_date=adj.index[0], end_date=adj.index[-1]).index
            calendars[cal] = adj.index.isin(sessions)
        is_open = calendars[cal]
        open_mask[ticker] = is_open
        # As of the most recent scheduled local session in the US calendar.
        last_session = pd.Series(adj.index.where(is_open), index=adj.index).ffill()
        for frame in (adj, raw):
            mark = frame[ticker].reindex(pd.DatetimeIndex(last_session)).set_axis(adj.index)
            frame[ticker] = mark * rate
    return (adj, raw, open_mask) if return_open else (adj, raw)


def require_series(series, dates, name, *, positive=False):
    """Require an observation on each requested session (no stale signal fallback)."""
    if series is None:
        raise DataQualityError(f"Required series missing: {name}")
    aligned = series.reindex(dates)
    valid = np.isfinite(aligned)
    if positive:
        valid &= aligned > 0
    if not valid.all():
        bad = aligned.index[~valid]
        raise DataQualityError(f"{name}: {len(bad)} missing/invalid sessions, first {bad[0].date()}")
    return aligned


def market_caps_at(caps, close, date):
    """Market caps in USD by security/share class, available by decision close.

    DataFrame is dated point-in-time capitalization; dict is explicitly an
    exploratory current share-count proxy multiplied by USD split-adjusted Close.
    """
    if isinstance(caps, pd.DataFrame):
        if date not in caps.index:
            return pd.Series(dtype=float)
        return caps.loc[date].reindex(close.index)
    return close * pd.Series(caps, dtype=float).reindex(close.index)


def load_market_caps(path, index):
    """CSV: available_date,ticker,market_cap_usd; no future backfill.

    Values must be as known on available_date, share-class-specific, in USD.
    A snapshot may be carried for up to seven calendar days (not indefinitely).
    """
    data = pd.read_csv(path, parse_dates=["available_date"])
    if data.duplicated(["available_date", "ticker"]).any():
        raise DataQualityError("Duplicate market-cap observation")
    if not (np.isfinite(data.market_cap_usd) & (data.market_cap_usd > 0)).all():
        raise DataQualityError("Market caps must be positive and finite")
    frame = data.pivot(index="available_date", columns="ticker", values="market_cap_usd").sort_index()
    out = {}
    for ticker in frame:
        s = frame[ticker].dropna()
        out[ticker] = s.reindex(index, method="ffill", tolerance=pd.Timedelta(days=7))
    return pd.DataFrame(out, index=index)


def mark_positions(positions, returns, date, delistings=None):
    """Mark held positions, including explicit delisting proceeds when supplied.

    A delisting return is measured from the previous portfolio mark to the
    final cash-equivalent recovery including corporate actions. Do not guess
    recovery from a missing quote or count delisting proceeds twice.
    """
    updated = {}
    proceeds = 0.0
    delistings = delistings or {}
    for ticker, value in positions.items():
        if ticker in delistings:
            proceeds += value * (1 + delistings[ticker])
            continue
        r = returns.get(ticker, np.nan)
        if not np.isfinite(r) or r < -1:
            raise DataQualityError(f"Unpriced held position {ticker} at {date.date()}; supply a valid quote/delisting return")
        updated[ticker] = value * (1 + r)
    if proceeds:
        updated[CASH] = updated.get(CASH, 0.0) + proceeds
    return updated


def load_delistings(directory, prices):
    """Optional delistings.csv: date,ticker,total_return (decimal, >= -1).

    Event date is the US valuation session on which the security ceases to be
    tradable. Prices may not continue trading under a reused ticker identifier.
    """
    from pathlib import Path
    p = Path(directory) / "delistings.csv"
    if not p.is_file():
        return {}
    df = pd.read_csv(p, parse_dates=["date"])
    if df.duplicated(["date", "ticker"]).any() or df.ticker.duplicated().any():
        raise DataQualityError("Duplicate delisting event/security")
    if not (np.isfinite(df.total_return) & (df.total_return >= -1)).all():
        raise DataQualityError("Invalid delisting returns")
    out = {}
    for row in df.itertuples():
        if row.ticker not in prices:
            raise DataQualityError(f"Delisting event for unknown {row.ticker}")
        if row.date not in prices.index:
            continue
        prices.loc[row.date:, row.ticker] = np.nan
        out.setdefault(row.date, {})[row.ticker] = float(row.total_return)
    return out


def execute_target(positions, value, weights, quotes, date, cost_bps):
    """Execute a prior-close target at this session's close.

    Cost is applied to actual equity/ETF dollars bought AND sold; cash is not
    a traded security. Cash is included in the allocation and initial purchases
    incur costs, too. Turnover is half the full allocation change incl. cash.
    """
    if not np.isfinite(value) or value <= 0:
        raise DataQualityError(f"Non-positive portfolio value on {date.date()}")
    weights = dict(weights)
    if sum(weights.values()) > 1 + 1e-8 or any(not np.isfinite(w) or w < 0 for w in weights.values()):
        raise ValueError("Invalid portfolio target")
    residual = 1 - sum(weights.values())
    if residual > 1e-10:
        weights[CASH] = weights.get(CASH, 0) + residual
    for t, w in weights.items():
        if w > 0 and t != CASH and (not np.isfinite(quotes.get(t, np.nan)) or quotes[t] <= 0):
            raise DataQualityError(f"Cannot execute trade in {t} without a price on {date.date()}")
    drift = {t: v / value for t, v in positions.items()} if positions else {CASH: 1.0}
    keys = set(drift) | set(weights)
    turnover = .5 * sum(abs(weights.get(t, 0) - drift.get(t, 0)) for t in keys)
    # Solve the self-financing equation: posttrade NAV + commissions on
    # actual net-NAV target trades = pretrade NAV. Exclude cash transfers.
    pretrade = value
    rate = cost_bps / 10000
    if rate:
        lo, hi = 0.0, pretrade
        for _ in range(45):
            mid = (lo + hi) / 2
            traded = sum(abs(weights.get(t, 0)*mid - drift.get(t, 0)*pretrade) for t in keys if t != CASH)
            if mid + traded * rate > pretrade:
                hi = mid
            else:
                lo = mid
        value = (lo + hi) / 2
    return {t: value * w for t, w in weights.items() if w > 0}, value, turnover


def align_prior(series, index):
    """Align previously published observations without future backfill."""
    return series.sort_index().reindex(index, method="ffill", tolerance=pd.Timedelta(days=7))


class DatedMembership:
    """Complete provider snapshots, using stable price-column symbols, one date per change.

    CSV columns: date,universe,ticker,sector. Provider must supply the membership
    as known on that date (not today's holdings backfilled). Every snapshot
    must enumerate the whole universe, including subsequently delisted members.
    """
    def __init__(self, frame):
        if frame.empty or frame[["date", "ticker", "sector"]].isna().any().any():
            raise DataQualityError("Empty/incomplete historical membership")
        if frame.duplicated(["date", "ticker"]).any():
            raise DataQualityError("Duplicate member in a historical snapshot")
        self.snapshots = {d: group.set_index("ticker")["sector"].to_dict()
                          for d, group in frame.groupby("date", sort=True)}
        self.dates = pd.DatetimeIndex(list(self.snapshots))
        self.tickers = sorted(set(frame.ticker))

    def _snapshot(self, date):
        i = self.dates.searchsorted(date, side="right") - 1
        if i < 0:
            raise DataQualityError(f"No historical universe snapshot by {date.date()}")
        return self.snapshots[self.dates[i]]

    def members_as_traded(self, date):
        return set(self._snapshot(date))

    def eligible(self, date, columns):
        members = self._snapshot(date)
        return [t for t in columns if t in members]

    def sectors(self, date):
        return self._snapshot(date)


def load_price_files(directory, dates):
    """Local provider data, not Yahoo. Daily wide CSVs with date index.

    adjusted_close.csv is a total-return mark (include corporate actions and
    delisting proceeds); close.csv is split-adjusted close in native quote
    units. Required FX symbols use the conventions in FX. Input dates are
    exchange-local daily dates. Reject duplicates and do not backfill.
    """
    from pathlib import Path
    def read(name):
        p = Path(directory) / name
        df = pd.read_csv(p, index_col=0, parse_dates=True)
        if not isinstance(df.index, pd.DatetimeIndex) or df.index.has_duplicates or df.columns.has_duplicates:
            raise DataQualityError(f"Bad price-file keys: {p}")
        return df.astype(float).sort_index().reindex(dates)
    adj = read("adjusted_close.csv")
    close = read("close.csv").reindex(columns=adj.columns)
    return adj, pd.DataFrame(0.0, index=adj.index, columns=adj.columns), close
