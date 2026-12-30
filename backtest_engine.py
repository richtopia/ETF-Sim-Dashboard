"""
ETF Backtesting Engine

Core logic for:
- Fetching historical price data from yfinance
- Computing approximate market caps for ranking
- Monthly rebalancing with configurable selection rules
- Computing portfolio performance metrics
"""

import os
import json
import logging
import hashlib
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta
from pathlib import Path

import numpy as np
import pandas as pd
import yfinance as yf
import yaml
import io
import requests

from universes import get_universe, get_all_ticker_names, get_sp500_sectors
from sp500_membership import SP500Membership, restrict_to_members

logger = logging.getLogger(__name__)

CACHE_DIR = Path(__file__).parent / "cache"
TRADING_DAYS_PER_YEAR = 252
RISK_FREE_RATE = 0.04  # fallback only when daily DTB3 series is unavailable
DEFAULT_TRANSACTION_COST_BPS = 10.0  # 10 bps one-way transaction cost

# Companies with multiple share classes that should be treated as one entity.
# Maps the "primary" ticker to a list of alternate tickers whose market cap
# should be combined with the primary for ranking purposes.
COMPANY_GROUPS = {
    "GOOGL": ["GOOG"],   # Alphabet Class A + Class C
}


# ---------------------------------------------------------------------------
# Data fetching
# ---------------------------------------------------------------------------

def _cache_path(tickers: list[str], start: str, end: str) -> Path:
    """Generate a cache file path based on tickers and date range."""
    key = hashlib.md5(f"{sorted(tickers)}_{start}_{end}".encode()).hexdigest()
    return CACHE_DIR / f"prices_{key}.csv"


def fetch_macro_data(start: str, end: str) -> pd.DataFrame:
    """Fetch T10Y2Y yield curve data from FRED."""
    cache_file = CACHE_DIR / "macro_T10Y2Y.csv"
    if cache_file.exists():
        df = pd.read_csv(cache_file, index_col=0, parse_dates=True)
        # Check if cache is sufficient
        if df.index[0] <= pd.Timestamp(start) and df.index[-1] >= pd.Timestamp(end) - timedelta(days=5):
            return df

    logger.info("Downloading T10Y2Y macro data from FRED...")
    url = "https://fred.stlouisfed.org/graph/fredgraph.csv?id=T10Y2Y"
    try:
        resp = requests.get(url, timeout=15)
        resp.raise_for_status()
        df = pd.read_csv(io.StringIO(resp.text), index_col=0, parse_dates=True)
        # Clean data (FRED uses '.' for missing values)
        df = df.replace(".", np.nan)
        df = df.astype(float)
        df = df.ffill()
        CACHE_DIR.mkdir(exist_ok=True)
        df.to_csv(cache_file)
        return df
    except Exception as e:
        logger.error(f"Failed to fetch FRED macro data: {e}")
        return pd.DataFrame(columns=["T10Y2Y"], index=pd.DatetimeIndex([]))


def fetch_prices_and_dividends(
    tickers: list[str],
    start: str,
    end: str,
    use_cache: bool = True,
    return_unadjusted: bool = False,
):
    """
    Fetch adjusted close prices (for total returns), unadjusted close prices (for dividend yield),
    and dividends for a list of tickers, aligned strictly to US equity trading days (SPY calendar).
    No backward-fill (.bfill()) is used anywhere.

    Returns:
      (prices_df, dividends_df) by default, or
      (prices_df, dividends_df, unadj_prices_df) when return_unadjusted=True.
    """
    key = hashlib.md5(f"v2_uscal_{sorted(tickers)}_{start}_{end}".encode()).hexdigest()
    prices_cache = CACHE_DIR / f"prices_v2_{key}.csv"
    unadj_cache = CACHE_DIR / f"unadj_v2_{key}.csv"
    div_cache = CACHE_DIR / f"dividends_v2_{key}.csv"

    if use_cache and prices_cache.exists() and unadj_cache.exists() and div_cache.exists():
        logger.info("Loading cached US-calendar prices, unadjusted closes, and dividends")
        prices_df = pd.read_csv(prices_cache, index_col=0, parse_dates=True)
        unadj_df = pd.read_csv(unadj_cache, index_col=0, parse_dates=True)
        dividends_df = pd.read_csv(div_cache, index_col=0, parse_dates=True)
        return (prices_df, dividends_df, unadj_df) if return_unadjusted else (prices_df, dividends_df)

    logger.info(f"Downloading prices and dividends for {len(tickers)} tickers from {start} to {end}...")

    batch_size = 50
    all_adj = []
    all_unadj = []
    all_dividends = []

    for i in range(0, len(tickers), batch_size):
        batch = tickers[i : i + batch_size]
        logger.info(f"  Batch {i // batch_size + 1}/{(len(tickers) + batch_size - 1) // batch_size}: {len(batch)} tickers")
        try:
            data = yf.download(
                batch,
                start=start,
                end=end,
                auto_adjust=False,
                actions=True,
                progress=False,
                threads=True,
            )
            if data.empty:
                continue

            if isinstance(data.columns, pd.MultiIndex):
                adj = data["Adj Close"] if "Adj Close" in data.columns.levels[0] else data["Close"]
                unadj = data["Close"]
                divs = data["Dividends"] if "Dividends" in data.columns.levels[0] else pd.DataFrame(0.0, index=adj.index, columns=adj.columns)
            else:
                adj_col = "Adj Close" if "Adj Close" in data.columns else "Close"
                adj = data[[adj_col]].rename(columns={adj_col: batch[0]})
                unadj = data[["Close"]].rename(columns={"Close": batch[0]})
                if "Dividends" in data.columns:
                    divs = data[["Dividends"]].rename(columns={"Dividends": batch[0]})
                else:
                    divs = pd.DataFrame(0.0, index=adj.index, columns=[batch[0]])

            all_adj.append(adj)
            all_unadj.append(unadj)
            all_dividends.append(divs)
        except Exception as e:
            logger.error(f"  Error downloading batch: {e}")

    if not all_adj:
        raise RuntimeError("No price data could be downloaded")

    prices_df = pd.concat(all_adj, axis=1).sort_index()
    prices_df = prices_df.loc[:, ~prices_df.columns.duplicated()]
    prices_df.index = pd.to_datetime(prices_df.index).tz_localize(None)

    unadj_df = pd.concat(all_unadj, axis=1).sort_index()
    unadj_df = unadj_df.loc[:, ~unadj_df.columns.duplicated()]
    unadj_df.index = pd.to_datetime(unadj_df.index).tz_localize(None)

    # Drop columns that are entirely NaN in adjusted prices
    valid_cols = prices_df.dropna(how="all", axis=1).columns
    dropped = set(prices_df.columns) - set(valid_cols)
    if dropped:
        logger.warning(f"Dropped {len(dropped)} tickers with no price data: {sorted(dropped)[:20]}")
    prices_df = prices_df[valid_cols]
    unadj_df = unadj_df.reindex(columns=valid_cols)

    # Align strictly to US equity trading days (SPY dates, weekdays only) so foreign listings
    # never inject weekend rows or distort row-based lookbacks / rebalance dates.
    if "SPY" in prices_df.columns:
        spy_valid = prices_df["SPY"].dropna()
        us_calendar = spy_valid.index[spy_valid.index.dayofweek < 5]
    else:
        us_calendar = prices_df.index[prices_df.index.dayofweek < 5]

    # Forward-fill ONLY across short holidays/gaps (max 5 trading days); never .bfill()
    prices_df = prices_df.ffill(limit=5).reindex(us_calendar)
    unadj_df = unadj_df.ffill(limit=5).reindex(us_calendar)

    if all_dividends:
        dividends_df = pd.concat(all_dividends, axis=1).sort_index()
        dividends_df = dividends_df.loc[:, ~dividends_df.columns.duplicated()]
        dividends_df.index = pd.to_datetime(dividends_df.index).tz_localize(None)
        dividends_df = dividends_df.reindex(index=us_calendar, columns=valid_cols).fillna(0.0)
    else:
        dividends_df = pd.DataFrame(0.0, index=us_calendar, columns=valid_cols)

    # Cache
    CACHE_DIR.mkdir(exist_ok=True)
    prices_df.to_csv(prices_cache)
    unadj_df.to_csv(unadj_cache)
    dividends_df.to_csv(div_cache)
    logger.info(f"Cached US-calendar prices ({len(prices_df)} days, {len(prices_df.columns)} tickers)")

    return (prices_df, dividends_df, unadj_df) if return_unadjusted else (prices_df, dividends_df)


def fetch_prices(tickers: list[str], start: str, end: str, use_cache: bool = True) -> pd.DataFrame:
    """Fetch close prices (fallback wrapper)."""
    prices_df, _ = fetch_prices_and_dividends(tickers, start, end, use_cache)
    return prices_df


def fetch_shares_outstanding(tickers: list[str]) -> dict[str, float]:
    """
    Fetch current shares outstanding for market cap estimation.
    Returns dict of ticker -> shares outstanding.
    """
    cache_file = CACHE_DIR / "shares_outstanding.json"
    cached = {}
    if cache_file.exists():
        with open(cache_file) as f:
            cached = json.load(f)

    result = {}
    missing = [t for t in tickers if t not in cached]

    if missing:
        logger.info(f"Fetching shares outstanding for {len(missing)} tickers (parallel)...")

        def _fetch_one(ticker: str):
            try:
                info = yf.Ticker(ticker).info
                sh = info.get("sharesOutstanding", None)
                if sh and sh > 0:
                    return ticker, float(sh)
            except Exception as e:
                logger.warning(f"  Error fetching info for {ticker}: {e}")
            return ticker, None

        with ThreadPoolExecutor(max_workers=8) as pool:
            futs = [pool.submit(_fetch_one, t) for t in missing]
            for fut in as_completed(futs):
                t, sh = fut.result()
                if sh is not None:
                    result[t] = sh
                    cached[t] = sh
                else:
                    logger.warning(f"  No shares outstanding for {t}")

        # Update cache
        CACHE_DIR.mkdir(exist_ok=True)
        with open(cache_file, "w") as f:
            json.dump(cached, f, indent=2)

    for t in tickers:
        if t in cached:
            result[t] = cached[t]

    logger.info(f"Got shares outstanding for {len(result)}/{len(tickers)} tickers")
    return result


# ---------------------------------------------------------------------------
# Rebalancing logic
# ---------------------------------------------------------------------------

def get_rebalance_dates(price_index: pd.DatetimeIndex, frequency: str) -> list[pd.Timestamp]:
    """Get the rebalance dates from the price index based on frequency."""
    dates = pd.Series(price_index)
    monthly = dates.groupby([dates.dt.year, dates.dt.month]).first()
    monthly_dates = monthly.tolist()
    
    if frequency == "monthly":
        return monthly_dates
    elif frequency == "yearly":
        return monthly_dates[::12]
    elif frequency == "13_months":
        return monthly_dates[::13]
    else:
        raise ValueError(f"Unknown frequency: {frequency}")


def select_top_n_by_market_cap(
    prices: pd.DataFrame,
    shares: dict[str, float],
    date: pd.Timestamp,
    n: int,
) -> list[str]:
    """
    Select the top N tickers by approximate market cap on a given date.
    Market cap = price × shares outstanding (using current shares as proxy).

    Companies with multiple share classes (e.g. Alphabet GOOGL/GOOG) are
    combined into a single entity for ranking. Only the primary ticker is
    included in the result.
    """
    available_tickers = [t for t in prices.columns if t in shares]

    # Get prices on or just before the target date
    mask = prices.index <= date
    if not mask.any():
        return []

    latest_prices = prices.loc[mask].iloc[-1]

    # Approximate FX rates to USD mapped by ticker suffix
    # This prevents local currencies (e.g. KRW, JPY, SAR) from inflating the MC ranking
    fx_multipliers = {
        ".KS": 0.00075,
        ".HK": 0.13,
        ".NS": 0.012,
        ".SR": 0.27,
        ".TW": 0.031,
        ".T":  0.0066,
        ".AX": 0.65,
        ".L":  1.26,
        ".DE": 1.08,
        ".PA": 1.08,
        ".MI": 1.08,
        ".MC": 1.08,
        ".SW": 1.11,
        ".CO": 0.14,
        ".BK": 0.027,
        ".JO": 0.053,
    }

    # Compute individual market caps normalized to USD
    individual_caps = {}
    for ticker in available_tickers:
        price = latest_prices.get(ticker, np.nan)
        if pd.notna(price) and price > 0:
            raw_mc = price * shares[ticker]
            # Extract suffix
            suffix = ticker[ticker.rfind("."):] if "." in ticker else ""
            multiplier = fx_multipliers.get(suffix, 1.0)
            individual_caps[ticker] = raw_mc * multiplier

    # Build set of alternate tickers that should be folded into a primary
    alt_to_primary = {}
    for primary, alts in COMPANY_GROUPS.items():
        for alt in alts:
            alt_to_primary[alt] = primary

    # Combine market caps for grouped companies
    market_caps = {}
    for ticker, cap in individual_caps.items():
        if ticker in alt_to_primary:
            # Add this cap to the primary ticker's total
            primary = alt_to_primary[ticker]
            market_caps[primary] = market_caps.get(primary, 0) + cap
        else:
            market_caps[ticker] = market_caps.get(ticker, 0) + cap

    # Sort and return top N
    sorted_tickers = sorted(market_caps.keys(), key=lambda t: market_caps[t], reverse=True)
    top_n = sorted_tickers[:n]

    return top_n


def select_top_n_by_momentum(
    prices: pd.DataFrame,
    date: pd.Timestamp,
    n: int,
    sector_map: dict[str, str] = None,
    max_per_sector: int = None,
) -> list[str]:
    """
    Select the top N stocks by trailing 12-month momentum, skipping the most recent month.
    When sector_map and max_per_sector are provided, enforces a cap of at most max_per_sector
    stocks per GICS sector (and deduplicates multi-class shares of the same company).
    """
    available = list(prices.columns)
    if not available:
        return []

    price_slice = prices.loc[:date]
    if len(price_slice) < 252:
        return []

    prices_end = price_slice.iloc[-21]
    prices_start = price_slice.iloc[-252]

    valid_mask = (prices_start > 0) & (prices_end > 0)
    prices_start = prices_start[valid_mask]
    prices_end = prices_end[valid_mask]

    momentum = (prices_end / prices_start) - 1.0
    momentum = momentum.dropna().sort_values(ascending=False)

    if not sector_map or not max_per_sector:
        return momentum.index[:n].tolist()

    selected: list[str] = []
    seen_comp: set[str] = set()
    sector_counts: dict[str, int] = {}
    for ticker in momentum.index:
        base = get_base_company_ticker(ticker)
        if base in seen_comp:
            continue
        sec = sector_map.get(ticker)
        if sec is not None and sector_counts.get(sec, 0) >= max_per_sector:
            continue
        selected.append(ticker)
        seen_comp.add(base)
        if sec is not None:
            sector_counts[sec] = sector_counts.get(sec, 0) + 1
        if len(selected) >= n:
            break
    return selected


def select_top_n_by_low_volatility(
    prices: pd.DataFrame,
    date: pd.Timestamp,
    n: int,
) -> list[str]:
    """
    Select the top N stocks by lowest standard deviation of daily returns over the trailing 12 months.
    """
    price_slice = prices.loc[:date]
    if len(price_slice) < 252:
        return []

    price_slice = price_slice.tail(252)
    daily_returns = price_slice.pct_change(fill_method=None)
    valid_counts = daily_returns.count()
    volatility = daily_returns.std().where(valid_counts >= 126)
    volatility = volatility.dropna().sort_values(ascending=True)
    return volatility.index[:n].tolist()


def select_top_n_by_high_dividend(
    prices: pd.DataFrame,
    dividends: pd.DataFrame,
    date: pd.Timestamp,
    n: int,
    unadj_prices: pd.DataFrame = None,
) -> list[str]:
    """
    Select the top N stocks by trailing 12-month dividend yield.
    Uses unadjusted Close prices (split-adjusted, not dividend-adjusted) when provided so
    historical yields are not inflated by dividend back-adjustment.
    """
    if dividends is None or dividends.empty:
        return []

    # Trailing 12 months (365 days)
    start_date = date - pd.Timedelta(days=365)
    # Sum dividends in the trailing 12 months
    div_slice = dividends.loc[start_date:date]
    ttm_dividends = div_slice.sum(axis=0)

    # Get latest price on or before date
    px_source = unadj_prices if unadj_prices is not None else prices
    price_slice = px_source.loc[:date]
    if price_slice.empty:
        return []
    latest_prices = price_slice.iloc[-1]

    # Calculate yield: TTM Dividends / Price
    valid_prices = latest_prices[latest_prices > 0]
    yields = ttm_dividends.reindex(valid_prices.index) / valid_prices
    yields = yields.replace([np.inf, -np.inf], np.nan).dropna().sort_values(ascending=False)
    return yields.index[:n].tolist()


def get_base_company_ticker(ticker: str) -> str:
    """Return the base company identifier to prevent duplicate share classes."""
    ticker_upper = ticker.upper()
    mapping = {
        "GOOGL": "GOOG",
        "FOXA": "FOX",
        "NWSA": "NWS",
        "UAA": "UA",
        "LEN.B": "LEN",
        "LEN_B": "LEN",
    }
    return mapping.get(ticker_upper, ticker_upper)


def compute_equal_weights(tickers: list[str]) -> dict[str, float]:
    """Assign equal weights to all tickers."""
    if not tickers:
        return {}
    w = 1.0 / len(tickers)
    return {t: w for t in tickers}


def compute_inverse_vol_weights(
    prices: pd.DataFrame,
    tickers: list[str],
    date: pd.Timestamp,
    lookback: int = 63,
    max_weight: float = 0.20,
    vol_floor: float = 0.005,
) -> dict[str, float]:
    """
    Compute inverse-volatility weights using trailing `lookback` trading days of realized
    daily return standard deviation, with volatility floored at `vol_floor` and single-name
    weights iteratively capped at `max_weight` (redistributing excess proportionally).
    """
    if not tickers:
        return {}
    if len(tickers) == 1:
        return {tickers[0]: 1.0}

    px_slice = prices.loc[:date, [t for t in tickers if t in prices.columns]].tail(lookback + 1)
    rets = px_slice.pct_change(fill_method=None)

    vols: dict[str, float] = {}
    valid_stds: list[float] = []
    for t in tickers:
        if t in rets.columns:
            col = rets[t].dropna()
            if len(col) >= 20:
                s = float(col.std())
                if np.isfinite(s) and s > 0:
                    vols[t] = s
                    valid_stds.append(s)

    fallback_std = float(np.median(valid_stds)) if valid_stds else 0.015
    inv_vol = {t: 1.0 / max(vols.get(t, fallback_std), vol_floor) for t in tickers}

    # If cap is mathematically infeasible (e.g. fewer than 1/max_weight tickers), return equal weights
    if len(tickers) * max_weight < 1.0 - 1e-9:
        return compute_equal_weights(tickers)

    weights: dict[str, float] = {}
    remaining = set(tickers)
    budget = 1.0

    while remaining:
        total_iv = sum(inv_vol[t] for t in remaining)
        if total_iv <= 0:
            eq = budget / len(remaining)
            for t in remaining:
                weights[t] = eq
            break
        over = []
        for t in remaining:
            w = budget * (inv_vol[t] / total_iv)
            if w > max_weight + 1e-12:
                over.append(t)
        if not over:
            for t in remaining:
                weights[t] = budget * (inv_vol[t] / total_iv)
            break
        for t in over:
            weights[t] = max_weight
            remaining.remove(t)
            budget -= max_weight

    return weights


# ---------------------------------------------------------------------------
# Portfolio simulation
# ---------------------------------------------------------------------------

def simulate_portfolio(
    prices: pd.DataFrame,
    shares: dict[str, float],
    rebalance_dates: list[pd.Timestamp],
    selection_rule: str,
    n: int,
    weighting: str,
    starting_value: float = 10000.0,
    dividends: pd.DataFrame = None,
    macro: pd.DataFrame = None,
    vix_prices: pd.Series = None,
    benchmark_prices: pd.Series = None,
    risk_kpi_scores: pd.Series = None,
    unadj_prices: pd.DataFrame = None,
    transaction_cost_bps: float = DEFAULT_TRANSACTION_COST_BPS,
    membership=None,
) -> tuple[pd.Series, list[dict]]:
    """
    Simulate a portfolio with natural weight drift between rebalances and realistic rebalance-day accounting.

    On every trading day:
      1. Existing (drifted) positions earn that day's return first (no rebalance-day 0% return bug).
      2. If it is a rebalance date, target weights are computed from data through the close,
         one-way turnover is measured against actual pre-trade drifted weights, transaction costs
         are deducted, and positions are set to target weights (which earn from the next trading day).
    """
    daily_returns = prices.pct_change(fill_method=None).fillna(0.0)
    rebset = set(rebalance_dates)

    portfolio_values = pd.Series(index=prices.index, dtype=float)
    holdings_log = []
    current_value = starting_value
    positions: dict[str, float] = {}  # ticker -> current dollar value (drifts naturally)

    for i, date in enumerate(prices.index):
        # 1. Earn today's return on existing drifted positions
        if positions:
            new_val = 0.0
            for ticker, pos_val in list(positions.items()):
                ret = daily_returns.at[date, ticker] if ticker in daily_returns.columns else 0.0
                if pd.isna(ret):
                    ret = 0.0
                updated = pos_val * (1.0 + ret)
                positions[ticker] = updated
                new_val += updated
            current_value = new_val

        # 2. If rebalance date, rebalance at close with transaction costs on actual drifted turnover
        if date in rebset:
            if selection_rule == "top_n_by_market_cap":
                new_tickers = select_top_n_by_market_cap(restrict_to_members(prices, date, membership), shares, date, n)
            else:
                raise ValueError(f"Unknown selection rule for simulate_portfolio: {selection_rule}")

            if not new_tickers:
                logger.warning(f"No tickers selected on {date}, keeping previous holdings")
                target_weights = {}
            elif weighting == "equal":
                target_weights = compute_equal_weights(new_tickers)
            elif weighting == "inverse_vol":
                target_weights = compute_inverse_vol_weights(prices, new_tickers, date)
            else:
                raise ValueError(f"Unknown weighting: {weighting}")

            if target_weights:
                if positions and current_value > 0:
                    drifted_w = {t: v / current_value for t, v in positions.items()}
                    all_keys = set(target_weights) | set(drifted_w)
                    turnover = 0.5 * sum(abs(target_weights.get(k, 0.0) - drifted_w.get(k, 0.0)) for k in all_keys)
                else:
                    turnover = 0.0

                if transaction_cost_bps > 0 and turnover > 0:
                    current_value *= (1.0 - turnover * (transaction_cost_bps / 10000.0))

                positions = {t: current_value * w for t, w in target_weights.items() if w > 0}
                holdings_log.append({
                    "date": date.strftime("%Y-%m-%d"),
                    "turnover": round(turnover, 4),
                    "holdings": [
                        {"ticker": t, "weight": round(w, 4)}
                        for t, w in target_weights.items() if w > 0
                    ],
                })

        portfolio_values.iloc[i] = current_value

    return portfolio_values, holdings_log


def simulate_benchmark(prices: pd.Series, starting_value: float = 10000.0) -> pd.Series:
    """Simulate buy-and-hold for a benchmark ETF."""
    daily_returns = prices.pct_change().fillna(0)
    values = starting_value * (1 + daily_returns).cumprod()
    values.iloc[0] = starting_value
    return values


# ---------------------------------------------------------------------------
# Performance metrics
# ---------------------------------------------------------------------------

def compute_metrics(values: pd.Series, rf_daily: pd.Series = None) -> dict:
    """Compute key performance metrics from a portfolio value series.

    When rf_daily (daily 3M T-bill accrual) is provided, Sharpe is computed as:
        annualized mean(daily_return - rf_daily) / annualized std(daily_return - rf_daily).
    """
    values = values.dropna()
    if len(values) < 2:
        return {
            "total_return_pct": 0,
            "annualized_return_pct": 0,
            "max_drawdown_pct": 0,
            "volatility_pct": 0,
            "sharpe_ratio": 0,
        }

    total_return = (values.iloc[-1] / values.iloc[0]) - 1
    n_days = (values.index[-1] - values.index[0]).days
    n_years = n_days / 365.25
    annualized_return = (1 + total_return) ** (1 / max(n_years, 0.01)) - 1

    # Daily returns
    daily_returns = values.pct_change().dropna()
    volatility = daily_returns.std() * np.sqrt(TRADING_DAYS_PER_YEAR)

    # Sharpe ratio (time-varying DTB3 daily excess return when available)
    if rf_daily is not None and not rf_daily.empty:
        rf_aligned = rf_daily.reindex(daily_returns.index).ffill().fillna(0.0)
        excess = daily_returns - rf_aligned
        ex_std = excess.std()
        sharpe = (excess.mean() / ex_std) * np.sqrt(TRADING_DAYS_PER_YEAR) if ex_std > 0 else 0.0
    else:
        excess_return = annualized_return - RISK_FREE_RATE
        sharpe = excess_return / volatility if volatility > 0 else 0.0

    # Max drawdown
    cummax = values.cummax()
    drawdown = (values - cummax) / cummax
    max_drawdown = drawdown.min()

    return {
        "total_return_pct": round(float(total_return) * 100, 2),
        "annualized_return_pct": round(float(annualized_return) * 100, 2),
        "max_drawdown_pct": round(float(max_drawdown) * 100, 2),
        "volatility_pct": round(float(volatility) * 100, 2),
        "sharpe_ratio": round(float(sharpe), 2),
    }


def compute_drawdown_series(values: pd.Series) -> pd.Series:
    """Compute drawdown percentage series."""
    cummax = values.cummax()
    drawdown = (values - cummax) / cummax * 100
    return drawdown


def compute_monthly_returns(values: pd.Series) -> pd.DataFrame:
    """
    Compute monthly returns formatted as year × month table.
    Returns DataFrame with year as index and month (1-12) as columns.
    """
    monthly = values.resample("ME").last()
    monthly_returns = monthly.pct_change().dropna() * 100

    result = []
    for date, ret in monthly_returns.items():
        result.append({"year": date.year, "month": date.month, "return": round(ret, 2)})

    return result


def load_risk_kpi_scores() -> pd.Series:
    """Load Consolidated Risk Scores from dashboard/risk_kpi.json.

    Fails loudly: a missing or invalid file raises instead of returning an empty
    series, which would silently leave Ult-RiskKPI in growth mode.
    Run generate_risk_kpi.py first.
    """
    path = Path(__file__).parent / "dashboard" / "risk_kpi.json"
    if not path.exists():
        raise FileNotFoundError(
            f"risk_kpi.json not found at {path}. Run 'python generate_risk_kpi.py' before the backtest; "
            "refusing to run Ult-RiskKPI without risk scores."
        )
    try:
        with open(path) as f:
            data = json.load(f)
        dates = pd.to_datetime(data["dates"])
        scores = pd.Series(data["composite"], index=dates, dtype=float).dropna()
    except Exception as e:
        raise ValueError(f"Failed to parse risk_kpi.json at {path}: {e}") from e
    if scores.empty:
        raise ValueError(f"risk_kpi.json at {path} contains no valid composite scores")
    return scores.sort_index()



def load_curve_resteepening_scores() -> pd.Series:
    """Load zero-lookahead post-inversion curve re-steepening scores from dashboard/risk_kpi.json."""
    path = Path(__file__).parent / "dashboard" / "risk_kpi.json"
    if not path.exists():
        raise FileNotFoundError(
            f"risk_kpi.json not found at {path}. Run 'python generate_risk_kpi.py' before the backtest."
        )
    try:
        with open(path) as f:
            data = json.load(f)
        dates = pd.to_datetime(data["dates"])
        scores = pd.Series(data["components"]["curve_resteepening"], index=dates, dtype=float).dropna()
    except Exception as e:
        raise ValueError(f"Failed to parse curve_resteepening from {path}: {e}") from e
    if scores.empty:
        raise ValueError(f"curve_resteepening in {path} is empty")
    return scores.sort_index()


def load_defensive_sleeve() -> dict:
    """Load the Bravos Macro+Trend Gold/Cash defensive sleeve from dashboard/risk_kpi.json.

    Returns dict with:
      gold_weight: pd.Series of target gold weight (0, 0.5 or 1) on the KPI calendar
      gold_price:  pd.Series of spliced gold price on its native dates
      dtb3:        pd.Series of 3M T-bill rate (%) on its native dates
    Fails loudly if the section is missing or invalid.
    """
    path = Path(__file__).parent / "dashboard" / "risk_kpi.json"
    if not path.exists():
        raise FileNotFoundError(
            f"risk_kpi.json not found at {path}. Run 'python generate_risk_kpi.py' before the backtest."
        )
    try:
        with open(path) as f:
            data = json.load(f)
        sleeve = data["defensive_sleeve"]
        dates = pd.to_datetime(data["dates"])
        gold_weight = pd.Series(sleeve["gold_weight"], index=dates, dtype=float)
        gp = sleeve["gold_price_series"]
        gold_price = pd.Series(gp["values"], index=pd.to_datetime(gp["dates"]), dtype=float).dropna()
        tb = sleeve["dtb3_series"]
        dtb3 = pd.Series(tb["values"], index=pd.to_datetime(tb["dates"]), dtype=float).dropna()
    except Exception as e:
        raise ValueError(
            f"risk_kpi.json at {path} has no valid 'defensive_sleeve' section ({e}). "
            "Re-run 'python generate_risk_kpi.py'."
        ) from e
    if gold_weight.dropna().empty or gold_price.empty or dtb3.empty:
        raise ValueError(f"defensive_sleeve in {path} is empty")
    return {
        "gold_weight": gold_weight.sort_index(),
        "gold_price": gold_price.sort_index(),
        "dtb3": dtb3.sort_index(),
    }


def _asof_value(series: pd.Series, date: pd.Timestamp):
    sl = series.loc[:date].dropna()
    return float(sl.iloc[-1]) if len(sl) else np.nan


def weekly_check_dates(index: pd.DatetimeIndex) -> set:
    """Last US trading day of each ISO week. Weekend rows (added by foreign listings) are ignored."""
    us = index[index.dayofweek < 5]
    s = pd.Series(us, index=us)
    iso = us.isocalendar()
    key = iso["year"].astype(str) + "-" + iso["week"].astype(str)
    return set(pd.DatetimeIndex(s.groupby(key.values).max().values))


def _dedupe_companies(seq: list[str], n: int) -> list[str]:
    out, seen = [], set()
    for t in seq:
        b = get_base_company_ticker(t)
        if b not in seen:
            out.append(t)
            seen.add(b)
    return out[:n]


def simulate_ult_weekly(
    prices: pd.DataFrame,
    shares: dict[str, float],
    rebalance_dates: list[pd.Timestamp],
    n: int,
    trigger: str,
    sleeve: dict,
    weighting: str = "inverse_vol",
    sector_map: dict[str, str] = None,
    max_per_sector: int = 2,
    risk_kpi_scores: pd.Series = None,
    curve_scores: pd.Series = None,
    vix_prices: pd.Series = None,
    spy_prices: pd.Series = None,
    starting_value: float = 10000.0,
    transaction_cost_bps: float = DEFAULT_TRANSACTION_COST_BPS,
    membership=None,
) -> tuple[pd.Series, list[dict]]:
    """
    Unified weekly regime-switching simulator for all Ult-* strategies:
      - Growth sleeve: refreshed monthly on `rebalance_dates`. Top 5 momentum (capped at
        `max_per_sector` per GICS sector) + top 5 market cap, deduped by company up to `n`.
        Weighted by trailing 63-day inverse volatility (capped at 20% per stock) when
        `weighting == "inverse_vol"`.
      - Weekly regime trigger (checked on last US trading day of each ISO week):
          * "ult_riskkpi": 50/40 hysteresis on Consolidated Risk Score (enter >= 50, exit < 40)
          * "ult_yield":   50/40 hysteresis on post-inversion curve re-steepening score (enter >= 50, exit < 40)
          * "ult_vix":     25/20 hysteresis on VIX (enter > 25, exit < 20)
          * "ult_200sma":  SPY < 200-day SMA (enter < SMA, exit >= SMA)
      - Defensive sleeve: Bravos Macro+Trend Gold/Cash mix, refreshed weekly while defensive.
      - Natural weight drift, earn-before-trade rebalance-day accounting, and transaction costs
        on actual drifted one-way turnover. Zero lookahead.
    """
    daily_returns = prices.pct_change(fill_method=None).fillna(0.0)
    idx = prices.index

    tb = sleeve["dtb3"]
    tb_al = tb.reindex(tb.index.union(idx)).ffill().reindex(idx)
    cash_ret = ((tb_al.shift(1) / 100.0) / TRADING_DAYS_PER_YEAR).fillna(0.0)
    gp = sleeve["gold_price"]
    gold_px = gp.reindex(gp.index.union(idx)).ffill().reindex(idx)
    gold_ret = gold_px.pct_change().fillna(0.0)
    gold_weight = sleeve["gold_weight"]

    # Precompute SPY 200-day SMA if needed
    spy_sma200 = None
    if trigger == "ult_200sma" and spy_prices is not None and not spy_prices.empty:
        spy_sma200 = spy_prices.rolling(200, min_periods=200).mean()

    rebset = set(rebalance_dates)
    first_reb = min(rebalance_dates)
    weeks = weekly_check_dates(idx)

    values = pd.Series(index=idx, dtype=float)
    value = starting_value
    defensive = False
    growth: list[str] = []
    positions: dict[str, float] = {}
    last_target_w: dict[str, float] = {}
    log: list[dict] = []

    def sleeve_target(date) -> dict[str, float]:
        gw = _asof_value(gold_weight, date)
        if np.isnan(gw):
            gw = 0.0
        out = {}
        if gw > 0:
            out["GLD"] = gw
        if 1.0 - gw > 0:
            out["CASH (T-bills)"] = 1.0 - gw
        return out

    def evaluate_trigger(date, currently_defensive: bool) -> bool:
        if trigger == "ult_riskkpi":
            sc = _asof_value(risk_kpi_scores, date) if risk_kpi_scores is not None else np.nan
            if np.isnan(sc):
                return currently_defensive
            if not currently_defensive and sc >= 50.0:
                return True
            if currently_defensive and sc < 40.0:
                return False
            return currently_defensive

        if trigger == "ult_yield":
            sc = _asof_value(curve_scores, date) if curve_scores is not None else np.nan
            if np.isnan(sc):
                return currently_defensive
            if not currently_defensive and sc >= 50.0:
                return True
            if currently_defensive and sc < 40.0:
                return False
            return currently_defensive

        if trigger == "ult_vix":
            v = _asof_value(vix_prices, date) if vix_prices is not None else np.nan
            if np.isnan(v):
                return currently_defensive
            if not currently_defensive and v > 25.0:
                return True
            if currently_defensive and v < 20.0:
                return False
            return currently_defensive

        if trigger == "ult_200sma":
            if spy_prices is None or spy_sma200 is None:
                return currently_defensive
            px = _asof_value(spy_prices, date)
            sma = _asof_value(spy_sma200, date)
            if np.isnan(px) or np.isnan(sma):
                return currently_defensive
            return px < sma

        raise ValueError(f"Unknown Ult-* trigger: {trigger}")

    for i, date in enumerate(idx):
        # 1. Earn today's return on existing drifted positions
        if positions:
            new_val = 0.0
            for asset, pos_val in list(positions.items()):
                if asset == "GLD":
                    r = gold_ret.at[date]
                elif asset == "CASH (T-bills)":
                    r = cash_ret.at[date]
                elif asset in daily_returns.columns:
                    r = daily_returns.at[date, asset]
                else:
                    r = 0.0
                if pd.isna(r):
                    r = 0.0
                updated = pos_val * (1.0 + r)
                positions[asset] = updated
                new_val += updated
            value = new_val

        # 2. Check monthly growth refresh and weekly regime / sleeve update at close
        is_reb = date in rebset
        is_weekly = date in weeks and date >= first_reb
        do_trade = False
        regime_changed = False

        if is_reb:
            sel_prices = restrict_to_members(prices, date, membership)
            p_mom = select_top_n_by_momentum(
                sel_prices, date, 5, sector_map=sector_map, max_per_sector=max_per_sector
            )
            p_mc = select_top_n_by_market_cap(sel_prices, shares, date, 5)
            g = _dedupe_companies(p_mom + p_mc, n)
            if g:
                growth = g
            if not defensive:
                do_trade = True

        if is_weekly:
            new_def = evaluate_trigger(date, defensive)
            if new_def != defensive:
                defensive = new_def
                regime_changed = True
                do_trade = True
            elif defensive:
                do_trade = True  # weekly defensive-sleeve re-evaluation

        if do_trade:
            if not defensive:
                if growth:
                    if weighting == "inverse_vol":
                        target_w = compute_inverse_vol_weights(prices, growth, date, lookback=63, max_weight=0.20)
                    else:
                        target_w = compute_equal_weights(growth)
                else:
                    target_w = {}
            else:
                target_w = sleeve_target(date)

            if target_w:
                if positions and value > 0:
                    drifted_w = {k: v / value for k, v in positions.items()}
                    all_keys = set(target_w) | set(drifted_w)
                    turnover = 0.5 * sum(abs(target_w.get(k, 0.0) - drifted_w.get(k, 0.0)) for k in all_keys)
                else:
                    turnover = 0.0

                if transaction_cost_bps > 0 and turnover > 0:
                    value *= (1.0 - turnover * (transaction_cost_bps / 10000.0))

                positions = {k: value * w for k, w in target_w.items() if w > 0}

                if regime_changed or (not defensive and is_reb) or target_w != last_target_w:
                    log.append({
                        "date": date.strftime("%Y-%m-%d"),
                        "regime": "defensive" if defensive else "growth",
                        "turnover": round(turnover, 4),
                        "holdings": [
                            {"ticker": k, "weight": round(w, 4)}
                            for k, w in target_w.items() if w > 0
                        ],
                    })
                    last_target_w = dict(target_w)

        values.iloc[i] = value

    return values, log


def fetch_single_ticker_series(
    ticker: str,
    start_date: str,
    end_date: str,
    target_index: pd.DatetimeIndex,
) -> pd.Series:
    """
    Download and cache a single ticker's Adjusted Close series from Yahoo Finance,
    aligned strictly to `target_index` with forward-fill only (zero lookahead / no .bfill()).
    """
    CACHE_DIR.mkdir(exist_ok=True)
    safe_t = ticker.replace("^", "").replace("/", "_")
    cache_path = CACHE_DIR / f"ticker_{safe_t}_{start_date}_{end_date}.csv"

    s = None
    if cache_path.exists():
        try:
            df = pd.read_csv(cache_path, index_col=0, parse_dates=True)
            if not df.empty:
                s = df.iloc[:, 0].astype(float)
        except Exception:
            s = None

    if s is None or s.empty:
        logger.info(f"Fetching single ticker {ticker} ({start_date} to {end_date})...")
        raw = yf.download(ticker, start=start_date, end=end_date, auto_adjust=False, progress=False)
        if raw.empty:
            raise RuntimeError(f"Failed to download {ticker} from Yahoo Finance")
        if isinstance(raw.columns, pd.MultiIndex):
            col = raw["Adj Close"][ticker] if ticker in raw["Adj Close"].columns else raw["Adj Close"].iloc[:, 0]
        else:
            col = raw["Adj Close"] if "Adj Close" in raw.columns else raw["Close"]
        s = col.dropna().astype(float)
        s.index = pd.to_datetime(s.index)
        if s.index.tz is not None:
            s.index = s.index.tz_localize(None)
        s.name = ticker
        s.to_frame().to_csv(cache_path)

    s.index = pd.to_datetime(s.index)
    if s.index.tz is not None:
        s.index = s.index.tz_localize(None)
    s = s.sort_index()
    # Forward-fill only onto target_index (strictly zero lookahead)
    aligned = s.reindex(s.index.union(target_index)).ffill().reindex(target_index)
    return aligned


def select_grok_equity_sleeve(
    prices: pd.DataFrame,
    date: pd.Timestamp,
    n: int = 10,
    sector_map: dict[str, str] = None,
    max_per_sector: int = 2,
) -> list[str]:
    """
    Grok monthly equity selection (zero reliance on sharesOutstanding / current market cap):
      - Eligible: >= 252 valid trading days of history up to `date`, price > 200-day SMA,
        and positive trailing 126-trading-day (6-month) return.
      - Ranked by risk-adjusted momentum: return_12_1m / realized_vol_126d.
      - Deduplicated by base company and capped at `max_per_sector` per GICS sector, top `n`.
    """
    price_slice = prices.loc[:date]
    if len(price_slice) < 252:
        return []

    tail_252 = price_slice.tail(252)
    valid_hist = (tail_252.notna() & (tail_252 > 0)).sum(axis=0) >= 252

    latest = price_slice.iloc[-1]
    px_21 = price_slice.iloc[-21]
    px_127 = price_slice.iloc[-127]
    px_252 = price_slice.iloc[-252]
    sma_200 = price_slice.tail(200).mean(axis=0)

    ret_6m = (latest / px_127) - 1.0
    eligible_mask = (
        valid_hist
        & (latest > 0)
        & (px_21 > 0)
        & (px_127 > 0)
        & (px_252 > 0)
        & (latest > sma_200)
        & (ret_6m > 0)
    )
    eligible_cols = eligible_mask[eligible_mask].index.tolist()
    if not eligible_cols:
        return []

    ret_12_1m = (px_21[eligible_cols] / px_252[eligible_cols]) - 1.0
    rets_126 = price_slice[eligible_cols].tail(127).pct_change(fill_method=None)
    vol_126 = rets_126.std(axis=0) * np.sqrt(TRADING_DAYS_PER_YEAR)
    vol_126 = vol_126.where(rets_126.count(axis=0) >= 100)

    scores = (ret_12_1m / vol_126).replace([np.inf, -np.inf], np.nan).dropna().sort_values(ascending=False)

    selected: list[str] = []
    seen_comp: set[str] = set()
    sector_counts: dict[str, int] = {}
    for ticker in scores.index:
        base = get_base_company_ticker(ticker)
        if base in seen_comp:
            continue
        sec = sector_map.get(ticker) if sector_map else None
        if max_per_sector and sec is not None and sector_counts.get(sec, 0) >= max_per_sector:
            continue
        selected.append(ticker)
        seen_comp.add(base)
        if sec is not None:
            sector_counts[sec] = sector_counts.get(sec, 0) + 1
        if len(selected) >= n:
            break
    return selected


def compute_grok_equity_weights(
    prices: pd.DataFrame,
    tickers: list[str],
    date: pd.Timestamp,
    lookback: int = 63,
    max_weight: float = 0.15,
) -> dict[str, float]:
    """
    63-day inverse-volatility weights with an iterative 15% single-name cap.
    If fewer than ceil(1 / max_weight) stocks qualify (e.g. < 7 in a deep bear market),
    each stock is capped at `max_weight` and the unallocated weight is left for Cash.
    """
    if not tickers:
        return {}
    if len(tickers) * max_weight < 1.0 - 1e-9:
        # Cap each qualifying stock at max_weight; unallocated remainder goes to Cash
        return {t: max_weight for t in tickers}
    return compute_inverse_vol_weights(prices, tickers, date, lookback=lookback, max_weight=max_weight)


def simulate_grok(
    prices: pd.DataFrame,
    rebalance_dates: list[pd.Timestamp],
    n: int,
    risk_kpi_scores: pd.Series,
    sleeve: dict,
    ief_prices: pd.Series,
    sector_map: dict[str, str] = None,
    max_per_sector: int = 2,
    membership=None,
    vol_target: float = 0.16,
    starting_value: float = 10000.0,
    transaction_cost_bps: float = DEFAULT_TRANSACTION_COST_BPS,
) -> tuple[pd.Series, list[dict]]:
    """
    Grok strategy simulator (fixed upfront rules, zero lookahead, zero market-cap distortion):
      1. Monthly equity sleeve: S&P 500 stocks with >=252d history, price > 200-SMA, positive 6M return;
         ranked by return_12_1m / vol_126d; top 10 with max 2/GICS sector; 63d inverse-vol with 15% cap.
      2. Weekly 16% annualized volatility target on trailing 21d equity-sleeve realized vol (no leverage;
         vol-scaling buffer goes to DTB3 T-bill cash).
      3. Weekly 3-tier Risk-KPI regime scaling with 5-point exit hysteresis:
           - Calm (100% Risk-On): -> Caution at >= 40, -> Stress at >= 55
           - Caution (50% Risk-On / 50% Defensive): -> Stress at >= 55, -> Calm at < 35
           - Stress (100% Defensive): -> Caution at < 50, -> Calm at < 35
      4. Weekly 2-slot Safe-Haven Defensive sleeve:
           - 50% Gold slot: Bravos Macro+Trend rule (gold_weight in {1.0, 0.5, 0.0}, rest Cash)
           - 50% Intermediate Treasury slot (IEF): IEF if IEF > SMA100(IEF) and 63d IEF return > 63d Cash return, else Cash.
    """
    daily_returns = prices.pct_change(fill_method=None).fillna(0.0)
    idx = prices.index

    tb = sleeve["dtb3"]
    tb_al = tb.reindex(tb.index.union(idx)).ffill().reindex(idx)
    cash_ret = ((tb_al.shift(1) / 100.0) / TRADING_DAYS_PER_YEAR).fillna(0.0)
    cash_index = (1.0 + cash_ret).cumprod()

    gp = sleeve["gold_price"]
    gold_px = gp.reindex(gp.index.union(idx)).ffill().reindex(idx)
    gold_ret = gold_px.pct_change().fillna(0.0)
    gold_weight = sleeve["gold_weight"]

    ief_px = ief_prices.reindex(idx).ffill()
    ief_ret = ief_px.pct_change().fillna(0.0)
    ief_sma100 = ief_px.rolling(100, min_periods=100).mean()

    rebset = set(rebalance_dates)
    first_reb = min(rebalance_dates)
    weeks = weekly_check_dates(idx)

    values = pd.Series(index=idx, dtype=float)
    value = starting_value
    regime = "calm"  # "calm" (1.0), "caution" (0.5), "stress" (0.0)
    eq_weights: dict[str, float] = {}  # target weights within the equity sleeve (sum <= 1.0)
    positions: dict[str, float] = {}
    log: list[dict] = []

    def step_regime(cur: str, sc: float) -> str:
        if np.isnan(sc):
            return cur
        if cur == "calm":
            if sc >= 55.0:
                return "stress"
            if sc >= 40.0:
                return "caution"
            return "calm"
        if cur == "caution":
            if sc >= 55.0:
                return "stress"
            if sc < 35.0:
                return "calm"
            return "caution"
        # cur == "stress"
        if sc < 35.0:
            return "calm"
        if sc < 50.0:
            return "caution"
        return "stress"

    def compute_vol_scale(date: pd.Timestamp) -> float:
        if not eq_weights:
            return 1.0
        w_sum = sum(eq_weights.values())
        if w_sum <= 0:
            return 1.0
        cols = [t for t in eq_weights if t in daily_returns.columns]
        if not cols:
            return 1.0
        ret_win = daily_returns.loc[:date, cols].tail(21)
        if len(ret_win) < 10:
            return 1.0
        w_vec = np.array([eq_weights[t] / w_sum for t in cols], dtype=float)
        port_rets = ret_win.values @ w_vec
        vol_21 = float(np.std(port_rets, ddof=1) * np.sqrt(TRADING_DAYS_PER_YEAR))
        if not np.isfinite(vol_21) or vol_21 <= 0:
            return 1.0
        return min(1.0, vol_target / vol_21)

    def build_target_weights(date: pd.Timestamp, cur_regime: str) -> dict[str, float]:
        risk_on_frac = 1.0 if cur_regime == "calm" else (0.5 if cur_regime == "caution" else 0.0)
        def_frac = 1.0 - risk_on_frac

        target: dict[str, float] = {}
        cash_w = 0.0

        # 1. Risk-on equity sleeve + volatility targeting buffer to Cash
        if risk_on_frac > 0:
            if eq_weights:
                v_scale = compute_vol_scale(date)
                eq_alloc = risk_on_frac * v_scale
                eq_sum = sum(eq_weights.values())
                for t, w in eq_weights.items():
                    if w > 0:
                        target[t] = target.get(t, 0.0) + eq_alloc * w
                # Any unallocated sleeve weight (when <7 stocks qualify) + vol-target buffer goes to Cash
                cash_w += eq_alloc * max(0.0, 1.0 - eq_sum) + risk_on_frac * (1.0 - v_scale)
            else:
                cash_w += risk_on_frac

        # 2. Defensive 2-slot Safe-Haven sleeve (50% Gold slot + 50% IEF slot)
        if def_frac > 0:
            # Slot A (50%): Bravos Macro+Trend Gold/Cash
            gw = _asof_value(gold_weight, date)
            if np.isnan(gw):
                gw = 0.0
            gold_alloc = def_frac * 0.50 * gw
            if gold_alloc > 0:
                target["GLD"] = target.get("GLD", 0.0) + gold_alloc
            cash_w += def_frac * 0.50 * (1.0 - gw)

            # Slot B (50%): IEF if IEF > SMA100(IEF) AND 63d IEF return > 63d Cash return, else Cash
            use_ief = False
            ief_sl = ief_px.loc[:date].dropna()
            sma_val = _asof_value(ief_sma100, date)
            if len(ief_sl) >= 64 and not np.isnan(sma_val):
                ief_now = float(ief_sl.iloc[-1])
                ief_63_ago = float(ief_sl.iloc[-64])
                cash_sl = cash_index.loc[:date]
                if ief_63_ago > 0 and len(cash_sl) >= 64:
                    ief_ret_63 = (ief_now / ief_63_ago) - 1.0
                    cash_ret_63 = (float(cash_sl.iloc[-1]) / float(cash_sl.iloc[-64])) - 1.0
                    if ief_now > sma_val and ief_ret_63 > cash_ret_63:
                        use_ief = True

            if use_ief:
                target["IEF"] = target.get("IEF", 0.0) + def_frac * 0.50
            else:
                cash_w += def_frac * 0.50

        if cash_w > 1e-9:
            target["CASH (T-bills)"] = target.get("CASH (T-bills)", 0.0) + cash_w

        # Clean rounding noise so weights sum cleanly to 1.0
        total_w = sum(target.values())
        if total_w > 0:
            target = {k: v / total_w for k, v in target.items() if v > 1e-9}
        return target

    for i, date in enumerate(idx):
        # 1. Earn today's return on existing drifted positions
        if positions:
            new_val = 0.0
            for asset, pos_val in list(positions.items()):
                if asset == "GLD":
                    r = gold_ret.at[date]
                elif asset == "IEF":
                    r = ief_ret.at[date]
                elif asset == "CASH (T-bills)":
                    r = cash_ret.at[date]
                elif asset in daily_returns.columns:
                    r = daily_returns.at[date, asset]
                else:
                    r = 0.0
                if pd.isna(r):
                    r = 0.0
                updated = pos_val * (1.0 + r)
                positions[asset] = updated
                new_val += updated
            value = new_val

        # 2. Check monthly equity refresh and weekly vol-target / regime / defensive-sleeve update
        is_reb = date in rebset
        is_weekly = date in weeks and date >= first_reb
        do_trade = False
        regime_changed = False

        if is_reb:
            picks = select_grok_equity_sleeve(
                restrict_to_members(prices, date, membership), date, n=n, sector_map=sector_map, max_per_sector=max_per_sector
            )
            eq_weights = compute_grok_equity_weights(prices, picks, date, lookback=63, max_weight=0.15)
            do_trade = True

        if is_weekly:
            sc = _asof_value(risk_kpi_scores, date)
            new_regime = step_regime(regime, sc)
            if new_regime != regime:
                regime = new_regime
                regime_changed = True
            do_trade = True

        if do_trade and date >= first_reb:
            target_w = build_target_weights(date, regime)
            if target_w:
                if positions and value > 0:
                    drifted_w = {k: v / value for k, v in positions.items()}
                    all_keys = set(target_w) | set(drifted_w)
                    turnover = 0.5 * sum(abs(target_w.get(k, 0.0) - drifted_w.get(k, 0.0)) for k in all_keys)
                else:
                    turnover = 0.0

                if transaction_cost_bps > 0 and turnover > 0:
                    value *= (1.0 - turnover * (transaction_cost_bps / 10000.0))

                positions = {k: value * w for k, w in target_w.items() if w > 0}

                if is_reb or regime_changed or turnover >= 0.01 or not log:
                    log.append({
                        "date": date.strftime("%Y-%m-%d"),
                        "regime": regime,
                        "turnover": round(turnover, 4),
                        "holdings": [
                            {"ticker": k, "weight": round(w, 4)}
                            for k, w in sorted(target_w.items(), key=lambda kv: -kv[1]) if w > 0
                        ],
                    })

        values.iloc[i] = value

    return values, log


# ---------------------------------------------------------------------------
# Main backtest runner
# ---------------------------------------------------------------------------

def run_backtest(config_path: str, start_date: str, end_date: str, transaction_cost_bps: float = DEFAULT_TRANSACTION_COST_BPS) -> dict:
    """
    Run the full backtest pipeline.

    Args:
        config_path: path to YAML config file
        start_date: backtest start date (YYYY-MM-DD)
        end_date: backtest end date (YYYY-MM-DD)

    Returns:
        dict with all results for the dashboard
    """
    # Load config
    with open(config_path) as f:
        config = yaml.safe_load(f)

    etf_configs = config["etfs"]
    benchmark_configs = config["benchmarks"]

    results = {
        "meta": {
            "start_date": start_date,
            "end_date": end_date,
            "generated_at": datetime.now().isoformat(),
            "starting_value": 10000,
            "transaction_cost_bps": transaction_cost_bps,
            "sharpe_risk_free": "FRED DTB3 daily",
            "calendar": "US equity trading days (SPY)",
        },
        "etfs": [],
        "benchmarks": [],
    }

    # Collect all tickers we need
    all_universe_tickers = {}
    for etf_cfg in etf_configs:
        universe_name = etf_cfg["universe"]
        if universe_name not in all_universe_tickers:
            tickers = get_universe(universe_name)
            all_universe_tickers[universe_name] = tickers
            logger.info(f"Universe '{universe_name}': {len(tickers)} tickers")

    # Point-in-time S&P 500 membership: stock selection on each date only considers
    # tickers that were index members on that date. Former members with usable Yahoo
    # price history are added to the S&P 500 universe (eligible only while members).
    membership = None
    if "sp500" in all_universe_tickers:
        membership = SP500Membership(all_universe_tickers["sp500"])
        extra = [t for t in membership.former if t not in all_universe_tickers["sp500"]]
        all_universe_tickers["sp500"] = list(all_universe_tickers["sp500"]) + extra
        logger.info(
            f"Point-in-time S&P 500 membership enabled; added {len(extra)} former members with price data"
        )
        results["meta"]["sp500_membership"] = (
            "point-in-time (fja05680/sp500 historical components); former members included only where "
            "Yahoo Finance still provides their price history"
        )

    results["ticker_names"] = get_all_ticker_names()
    if membership is not None:
        for t, nm in membership.former_names.items():
            results["ticker_names"].setdefault(t, nm)
    results["ticker_names"].setdefault("GLD", "SPDR Gold Shares")
    results["ticker_names"].setdefault("IEF", "iShares 7-10 Year Treasury Bond ETF")
    results["ticker_names"].setdefault("CASH (T-bills)", "3-Month US Treasury Bills (DTB3)")

    benchmark_tickers = [b["ticker"] for b in benchmark_configs]

    # Fetch all price data (including ^VIX)
    all_tickers = list(set(
        sum(all_universe_tickers.values(), []) + benchmark_tickers + ["^VIX"]
    ))
    logger.info(f"Total unique tickers to download: {len(all_tickers)}")

    # Extend start date by 400 days to have data for trailing indicators (Momentum, Low Vol, etc.)
    fetch_start = (pd.Timestamp(start_date) - timedelta(days=400)).strftime("%Y-%m-%d")
    prices, dividends, unadj_prices = fetch_prices_and_dividends(all_tickers, fetch_start, end_date, return_unadjusted=True)
    logger.info(f"Price data: {len(prices)} trading days, {len(prices.columns)} tickers")

    # Fetch shares outstanding for market cap ranking
    universe_tickers_flat = list(set(sum(all_universe_tickers.values(), [])))
    available_tickers = [t for t in universe_tickers_flat if t in prices.columns]
    shares = fetch_shares_outstanding(available_tickers)
    if membership is not None:
        # Former members: shares outstanding recorded when their price history was validated.
        for t, sh in membership.former_shares.items():
            shares.setdefault(t, sh)

    # Fetch FRED macro indicators
    macro = fetch_macro_data(fetch_start, end_date)

    # Load cached Risk KPI scores, curve re-steepening scores, defensive sleeve, and S&P 500 sectors
    risk_kpi_scores = load_risk_kpi_scores()
    curve_scores = load_curve_resteepening_scores()
    defensive_sleeve = load_defensive_sleeve()
    sp500_sectors = get_sp500_sectors()
    if membership is not None:
        for t, sec in membership.former_sectors.items():
            sp500_sectors.setdefault(t, sec)
    logger.info(f"Loaded GICS sectors for {len(sp500_sectors)} S&P 500 tickers")
    tb_native = defensive_sleeve["dtb3"]
    tb_aligned = tb_native.reindex(tb_native.index.union(prices.index)).ffill().reindex(prices.index)
    rf_daily = ((tb_aligned.shift(1) / 100.0) / TRADING_DAYS_PER_YEAR).fillna(0.0)

    # Extract VIX and SPY benchmarks if available
    vix_prices = prices["^VIX"] if "^VIX" in prices.columns else None
    spy_prices = prices["SPY"] if "SPY" in prices.columns else None

    # Fetch IEF (7-10Y Treasury ETF) if Grok strategy is enabled (cached separately, zero lookahead)
    ief_prices = None
    if any(c.get("selection_rule") == "grok" for c in etf_configs):
        ief_prices = fetch_single_ticker_series("IEF", fetch_start, end_date, prices.index)

    # Rebalance dates will be determined per ETF based on its frequency

    # Run each hypothetical ETF
    for etf_cfg in etf_configs:
        name = etf_cfg["name"]
        universe_name = etf_cfg["universe"]
        logger.info(f"\n{'='*60}")
        logger.info(f"Simulating: {name}")
        logger.info(f"{'='*60}")

        universe_tickers = all_universe_tickers[universe_name]
        # Filter prices to this universe
        available = [t for t in universe_tickers if t in prices.columns]
        universe_prices = prices[available]

        freq = etf_cfg.get("rebalance_frequency", "monthly")
        # Rebalance dates only within actual backtest range
        all_rebalance_dates = get_rebalance_dates(prices.index, freq)
        rebalance_dates = [d for d in all_rebalance_dates if pd.Timestamp(start_date) <= d <= pd.Timestamp(end_date)]
        logger.info(f"Rebalance dates ({freq}): {len(rebalance_dates)}")

        if etf_cfg["selection_rule"] == "grok":
            portfolio_values, holdings_log = simulate_grok(
                prices=universe_prices,
                rebalance_dates=rebalance_dates,
                n=etf_cfg["n"],
                risk_kpi_scores=risk_kpi_scores,
                sleeve=defensive_sleeve,
                ief_prices=ief_prices,
                sector_map=sp500_sectors if universe_name == "sp500" else None,
                max_per_sector=2,
                membership=membership if universe_name == "sp500" else None,
                vol_target=0.16,
                transaction_cost_bps=transaction_cost_bps,
            )
        elif etf_cfg["selection_rule"] in {"ult_yield", "ult_vix", "ult_200sma", "ult_riskkpi"}:
            portfolio_values, holdings_log = simulate_ult_weekly(
                prices=universe_prices,
                shares=shares,
                rebalance_dates=rebalance_dates,
                n=etf_cfg["n"],
                trigger=etf_cfg["selection_rule"],
                sleeve=defensive_sleeve,
                weighting=etf_cfg.get("weighting", "inverse_vol"),
                sector_map=sp500_sectors if universe_name == "sp500" else None,
                max_per_sector=2,
                risk_kpi_scores=risk_kpi_scores,
                curve_scores=curve_scores,
                vix_prices=vix_prices,
                spy_prices=spy_prices,
                transaction_cost_bps=transaction_cost_bps,
                membership=membership if universe_name == "sp500" else None,
            )
        else:
            portfolio_values, holdings_log = simulate_portfolio(
                prices=universe_prices,
                shares=shares,
                rebalance_dates=rebalance_dates,
                selection_rule=etf_cfg["selection_rule"],
                n=etf_cfg["n"],
                weighting=etf_cfg["weighting"],
                dividends=dividends[available] if dividends is not None else None,
                macro=macro,
                vix_prices=vix_prices,
                benchmark_prices=spy_prices,
                risk_kpi_scores=risk_kpi_scores,
                unadj_prices=unadj_prices[available] if unadj_prices is not None else None,
                transaction_cost_bps=transaction_cost_bps,
                membership=membership if universe_name == "sp500" else None,
            )

        # Trim to actual backtest range
        portfolio_values = portfolio_values.loc[start_date:end_date].dropna()
        metrics = compute_metrics(portfolio_values, rf_daily=rf_daily)
        drawdown = compute_drawdown_series(portfolio_values)
        monthly_returns = compute_monthly_returns(portfolio_values)

        # Downsample timeseries for JSON (daily is too much data)
        ts_dates = portfolio_values.index.strftime("%Y-%m-%d").tolist()
        ts_values = portfolio_values.round(2).tolist()

        dd_values = drawdown.round(2).tolist()

        results["etfs"].append({
            "name": name,
            "description": etf_cfg["description"],
            "universe": universe_name,
            "n": etf_cfg["n"],
            "weighting": etf_cfg["weighting"],
            "metrics": metrics,
            "timeseries": {"dates": ts_dates, "values": ts_values},
            "drawdown": {"dates": ts_dates, "values": dd_values},
            "monthly_returns": monthly_returns,
            "holdings_log": holdings_log,
        })

        logger.info(f"  Total Return: {metrics['total_return_pct']}%")
        logger.info(f"  Annualized: {metrics['annualized_return_pct']}%")
        logger.info(f"  Max Drawdown: {metrics['max_drawdown_pct']}%")
        logger.info(f"  Sharpe: {metrics['sharpe_ratio']}")

    # Run benchmarks
    for bench_cfg in benchmark_configs:
        ticker = bench_cfg["ticker"]
        name = bench_cfg["name"]
        logger.info(f"\nBenchmark: {name} ({ticker})")

        if ticker not in prices.columns:
            logger.warning(f"  No data for benchmark {ticker}, skipping")
            continue

        bench_values = simulate_benchmark(prices[ticker])
        # Trim to actual backtest range
        bench_values = bench_values.loc[start_date:end_date].dropna()
        metrics = compute_metrics(bench_values, rf_daily=rf_daily)
        drawdown = compute_drawdown_series(bench_values)
        monthly_returns = compute_monthly_returns(bench_values)

        ts_dates = bench_values.index.strftime("%Y-%m-%d").tolist()
        ts_values = bench_values.round(2).tolist()
        dd_values = drawdown.round(2).tolist()

        results["benchmarks"].append({
            "name": name,
            "ticker": ticker,
            "metrics": metrics,
            "timeseries": {"dates": ts_dates, "values": ts_values},
            "drawdown": {"dates": ts_dates, "values": dd_values},
            "monthly_returns": monthly_returns,
        })

        logger.info(f"  Total Return: {metrics['total_return_pct']}%")
        logger.info(f"  Annualized: {metrics['annualized_return_pct']}%")

    return results
