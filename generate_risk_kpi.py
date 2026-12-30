"""
Generate the Macro-Financial Risk KPI dataset (dashboard/risk_kpi.json).

Model: Prototype v1 + PMI rollover (approved replacement for the original weighted
macro score). Research background: prototype_risk_kpi.py / prototype_risk_kpi_v2.py.

Data hygiene
------------
* Runs strictly on NYSE trading days (the ^GSPC trading calendar). No weekend/holiday
  reindexing, so SMA200 / SMA50 are true 200- and 50-trading-day averages.
* Default uses latest revised FRED values (not vintage-safe). SAHMREALTIME (indexed to the reference month) is only made available on the
  5th business day of the following month; NFCI (weekly) is lagged 5 days; regional Fed
  surveys (Philly Fed, Empire State) are made available on the 3rd Thursday of the reference
  month; CFNAI on the last business day of the following month. No .bfill() anywhere.
  Expanding percentiles only use observations strictly before the current one.
* Missing data is explicit: an unavailable component is NaN (never silently 0); pillars are
  averaged over available components; if a pillar or the composite is unavailable the script
  exits with an error instead of writing partial data.

Signal architecture
-------------------
Each raw market feature is mapped to 0-100 by its expanding percentile rank versus its own
past (min 756 trading days ~ 3 years), keeping only the upper half:
        s(x) = clip((pct_rank(x) - 0.5) / 0.5, 0, 1) * 100

Market-stress pillar (fast), equal-weighted groups:
  Trend      : mean( s(-price/SMA200 + 1), s(-price/SMA50 + 1), s(-63d return),
                     s(-drawdown from 252d high) )
  Volatility : mean( s(VIX), s(VIX / SMA50(VIX)), s(MOVE) )
  Credit     : mean( s(BAA10Y), s(BAA10Y - BAA10Y 63 trading days ago) )
  Fin. cond. : s(NFCI)
  MarketStress = mean(Trend, Volatility, Credit, Financial conditions)

Macro pillar (slow), equal weights:
  Curve : T10Y2Y re-steepening after inversion. If T10Y2Y < 0 within the last 378 trading
          days: clip((T10Y2Y - min(T10Y2Y, last 126 td)) / 1.00pp) * 100, else 0.
  Sahm  : clip(SAHM / 0.50, 0, 1) * 100, publication-lagged.
  Fed   : clip(DFF - min(DFF, last 252 td), 0, 2.5pp) / 2.5pp * 100.
  PMI   : business-cycle rollover from Philly Fed, Empire State and CFNAI. Each survey is
          smoothed with a 3-month average; rollover = max(decline from its 12-month peak,
          negative 6-month change); scored by expanding percentile over strictly prior
          monthly releases (min 36); averaged across the surveys.
  Macro = mean(Curve, Sahm, Fed, PMI)

Composite:
  Base      = 0.5 * MarketStress + 0.5 * Macro
  Override  = mean(Trend, Volatility)        (fast equity price/volatility stress)
  Composite = max(Base, Override)

Defensive (Ult-RiskKPI) when Composite >= 50 (weekly checks with 50/40 hysteresis in the backtest).

Defensive sleeve (Bravos Macro+Trend, used by Ult-RiskKPI while defensive): see
build_defensive_sleeve(). Stored under "defensive_sleeve" in dashboard/risk_kpi.json.
"""
import argparse
import bisect
from pathlib import Path
import io
import json
import logging
import os
import sys
import time
from datetime import datetime

import numpy as np
import pandas as pd
import requests
import yfinance as yf
import pandas_market_calendars as mcal

from import_alfred import (MANIFEST_NAME, SERIES_IDS, AlfredImportError, iso_date, verify_bundle)

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger(__name__)

DASHBOARD_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "dashboard")
OUTPUT_PATH = os.path.join(DASHBOARD_DIR, "risk_kpi.json")
CACHE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "cache", "risk_kpi")

DATA_START = "2000-01-01"     # warm-up for expanding percentiles and 18m curve lookback
EVAL_START = "2004-01-01"
EVAL_END = None
MIN_PCT_HISTORY = 756         # ~3 years of trading days
MIN_MONTHLY_HISTORY = 36      # monthly releases
DEFENSIVE_THRESHOLD = 50.0
MODEL_NAME = "prototype_v1_plus_pmi_rollover"
FIRST_RELEASE_DIR = None


class DataError(RuntimeError):
    pass


# ---------------------------------------------------------------------------
# Download helpers
# ---------------------------------------------------------------------------

def load_first_release(path):
    """Freeze each observation at its actual first release.

    Required CSV: observation_date, available_date, value (ALFRED initial-release
    export, not latest FRED values). Date-only timestamps are made usable the
    following calendar day, conservatively avoiding after-close releases.
    A late backfill of older observations never replaces a newer observation.
    """
    try:
        frame = pd.read_csv(path, dtype={"observation_date": str, "available_date": str, "value": str},
                            keep_default_na=False)
        for column in ("observation_date", "available_date"):
            frame[column] = pd.to_datetime(frame[column], format="%Y-%m-%d", errors="raise")
        # Accept explicit missing release values, but reject malformed numeric data.
        frame = frame.loc[~frame["value"].isin([".", ""])].copy()
        frame["value"] = pd.to_numeric(frame["value"], errors="raise")
    except (OSError, KeyError, ValueError, TypeError) as e:
        raise DataError(f"Invalid initial release CSV: {path}") from e
    if frame.empty or frame[["observation_date", "available_date"]].isna().any().any() or not np.isfinite(frame["value"]).all():
        raise DataError(f"Missing/invalid initial release data: {path}")
    if (frame["available_date"] < frame["observation_date"]).any():
        raise DataError(f"Observation released before reference date: {path}")
    if (frame.groupby(["available_date", "observation_date"])["value"].nunique() > 1).any():
        raise DataError(f"Conflicting values on the same release date: {path}")
    first = frame.sort_values(["available_date", "observation_date"]).drop_duplicates("observation_date")
    # Ignore older observations newly backfilled after more recent releases.
    first = first[first["observation_date"] == first["observation_date"].cummax()]
    first = first.drop_duplicates("available_date", keep="last")
    return pd.Series(first["value"].values, index=pd.DatetimeIndex(first["available_date"] + pd.Timedelta(days=1)))


def release_series(raw, rule):
    # Supplied ALFRED values have already been dated to actual availability.
    return raw if FIRST_RELEASE_DIR is not None else release_dated(raw, rule)


def download_fred(series_id):
    if FIRST_RELEASE_DIR is not None:
        path = Path(FIRST_RELEASE_DIR) / f"{series_id}.csv"
        if not path.is_file():
            raise DataError(f"Missing point-in-time FRED input: {path}")
        return load_first_release(path).rename(series_id)
    os.makedirs(CACHE_DIR, exist_ok=True)
    cache = os.path.join(CACHE_DIR, f"fred_{series_id}.csv")
    url = f"https://fred.stlouisfed.org/graph/fredgraph.csv?id={series_id}"
    last_err = None
    for attempt in range(3):
        try:
            logger.info(f"Downloading {series_id} from FRED...")
            resp = requests.get(url, timeout=60)
            resp.raise_for_status()
            df = pd.read_csv(io.StringIO(resp.text), index_col=0, parse_dates=True)
            s = df.iloc[:, 0].replace(".", np.nan).astype(float)
            s.name = series_id
            if s.dropna().empty:
                raise DataError(f"FRED series {series_id} is empty")
            s.to_csv(cache)
            return s
        except Exception as e:  # noqa: BLE001
            last_err = e
            logger.warning(f"Attempt {attempt + 1} failed for {series_id}: {e}")
            time.sleep(2)
    if os.path.exists(cache):
        logger.warning(f"Using cached FRED {series_id} from {cache}")
        return pd.read_csv(cache, index_col=0, parse_dates=True).iloc[:, 0]
    raise DataError(f"Could not download FRED series {series_id}: {last_err}")


def download_yahoo(ticker):
    logger.info(f"Downloading {ticker} from Yahoo Finance...")
    df = yf.download(ticker, start=DATA_START, progress=False, auto_adjust=False)
    if df is None or df.empty:
        raise DataError(f"Yahoo Finance returned no data for {ticker}")
    s = df["Close"]
    if isinstance(s, pd.DataFrame):
        s = s.iloc[:, 0]
    s = s.dropna().astype(float)
    s.index = pd.to_datetime(s.index).tz_localize(None)
    s.name = ticker
    return s


# ---------------------------------------------------------------------------
# Alignment and release lags
# ---------------------------------------------------------------------------

def align_to_trading_days(s, cal, max_stale_days=10):
    """As-of alignment onto trading days using only observations dated on/before each day.
    Forward-fill only (never backfill); values older than max_stale_days become NaN."""
    s = s.dropna().sort_index()
    left = pd.DataFrame({"date": pd.DatetimeIndex(cal).astype("datetime64[ns]")})
    right = pd.DataFrame({"obs_date": pd.DatetimeIndex(s.index).astype("datetime64[ns]"), "value": s.values})
    merged = pd.merge_asof(left, right, left_on="date", right_on="obs_date", direction="backward")
    stale = (merged["date"] - merged["obs_date"]).dt.days > max_stale_days
    merged.loc[stale, "value"] = np.nan
    return pd.Series(merged["value"].values, index=cal, dtype=float)


def nth_business_day_of_next_month(month_start, n=5):
    first_next = (pd.Timestamp(month_start) + pd.offsets.MonthBegin(1)).normalize()
    return pd.bdate_range(first_next, periods=n)[-1]


def sahm_with_publication_lag(sahm):
    """SAHMREALTIME is dated to the first day of the reference month; the unemployment report
    for month M is released in the first week of M+1. Re-date to the 5th business day of M+1."""
    sahm = sahm.dropna()
    out = pd.Series(sahm.values, index=pd.DatetimeIndex([nth_business_day_of_next_month(d, 5) for d in sahm.index]))
    return out[~out.index.duplicated(keep="last")].sort_index()


def third_thursday(month_start):
    d = pd.Timestamp(month_start).normalize().replace(day=1)
    return pd.date_range(d, d + pd.offsets.MonthEnd(0), freq="W-THU")[2]


def last_business_day_of_next_month(month_start):
    nxt = pd.Timestamp(month_start).normalize().replace(day=1) + pd.offsets.MonthBegin(1)
    return pd.bdate_range(nxt, nxt + pd.offsets.MonthEnd(0))[-1]


def release_dated(series, rule):
    s = series.dropna().sort_index()
    out = pd.Series(s.values, index=pd.DatetimeIndex([rule(d) for d in s.index]))
    return out[~out.index.duplicated(keep="last")].sort_index()


# ---------------------------------------------------------------------------
# Scoring helpers
# ---------------------------------------------------------------------------

def expanding_pct_upper_half(x, min_history=MIN_PCT_HISTORY):
    """0-100 score from the expanding percentile rank of x among STRICTLY PRIOR observations.
    Ranks <= 50th percentile -> 0; 100th percentile -> 100."""
    vals = x.values.astype(float)
    out = np.full(len(vals), np.nan)
    history = []
    for i, v in enumerate(vals):
        if len(history) >= min_history and not np.isnan(v):
            k = bisect.bisect_right(history, v)
            pct = k / len(history)
            out[i] = min(max((pct - 0.5) / 0.5, 0.0), 1.0) * 100.0
        if not np.isnan(v):
            bisect.insort(history, v)
    return pd.Series(out, index=x.index)


def row_mean_available(df, min_available=1):
    cnt = df.notna().sum(axis=1)
    m = df.mean(axis=1, skipna=True)
    m[cnt < min_available] = np.nan
    return m


def rollover_feature(released):
    """Monthly release-dated observations: max(decline from 12m peak, negative 6m change) of the 3m average."""
    ma3 = released.rolling(3, min_periods=3).mean()
    decline_from_peak = (ma3.rolling(12, min_periods=6).max() - ma3).clip(lower=0)
    neg_change_6m = (-(ma3 - ma3.shift(6))).clip(lower=0)
    return pd.concat([decline_from_peak, neg_change_6m], axis=1).max(axis=1)


# ---------------------------------------------------------------------------
# Model
# ---------------------------------------------------------------------------

def build():
    spx = download_yahoo("^GSPC")
    vix = download_yahoo("^VIX")
    move = download_yahoo("^MOVE")
    completed = (pd.Timestamp.now(tz="America/New_York").normalize().tz_localize(None)
                 - pd.Timedelta(days=1)).strftime("%Y-%m-%d")
    last_day = EVAL_END or completed
    cal = mcal.get_calendar("NYSE").schedule(DATA_START, last_day).index
    if cal.empty:
        raise DataError("No NYSE sessions in requested evaluation range")

    baa10y = download_fred("BAA10Y")
    nfci = download_fred("NFCI")
    t10y2y = download_fred("T10Y2Y")
    sahm = download_fred("SAHMREALTIME")
    dff = download_fred("DFF")
    philly = download_fred("GACDFSA066MSFRBPHI")
    empire = download_fred("GACDISA066MSFRBNY")
    cfnai = download_fred("CFNAI")

    df = pd.DataFrame(index=cal)
    df["SPX"] = spx.reindex(cal)
    if df["SPX"].isna().any():
        gap = df["SPX"].isna()
        raise DataError(f"S&P 500 price history is missing {int(gap.sum())} NYSE sessions; first {cal[gap][0].date()}")
    df["VIX"] = align_to_trading_days(vix, cal)
    df["MOVE"] = align_to_trading_days(move, cal)
    df["BAA10Y"] = align_to_trading_days(baa10y, cal)
    # NFCI is weekly (week ending Friday), released the following Wednesday: lag 5 calendar days.
    df["NFCI"] = align_to_trading_days(nfci if FIRST_RELEASE_DIR is not None else nfci.set_axis(nfci.index + pd.Timedelta(days=5)), cal, max_stale_days=21)
    df["T10Y2Y"] = align_to_trading_days(t10y2y, cal)
    df["SAHM"] = align_to_trading_days(sahm if FIRST_RELEASE_DIR is not None else sahm_with_publication_lag(sahm), cal, max_stale_days=45)
    df["DFF"] = align_to_trading_days(dff, cal)

    # ---------------- market-stress features (trading-day windows) ----------------
    p = df["SPX"]
    df["SMA200"] = p.rolling(200, min_periods=200).mean()
    df["SMA50"] = p.rolling(50, min_periods=50).mean()
    feats = {
        "below200": -(p / df["SMA200"] - 1.0),
        "below50": -(p / df["SMA50"] - 1.0),
        "negmom63": -(p / p.shift(63) - 1.0),
        "dd252": -(p / p.rolling(252, min_periods=252).max() - 1.0),
        "vix": df["VIX"],
        "vix_spike": df["VIX"] / df["VIX"].rolling(50, min_periods=50).mean(),
        "move": df["MOVE"],
        "credit": df["BAA10Y"],
        "credit_widen": df["BAA10Y"] - df["BAA10Y"].shift(63),
        "nfci": df["NFCI"],
    }
    logger.info("Computing expanding percentile scores...")
    for k, v in feats.items():
        df[f"S_{k}"] = expanding_pct_upper_half(v)

    df["G_Trend"] = row_mean_available(df[["S_below200", "S_below50", "S_negmom63", "S_dd252"]], 2)
    df["G_Vol"] = row_mean_available(df[["S_vix", "S_vix_spike", "S_move"]], 2)
    df["G_Credit"] = row_mean_available(df[["S_credit", "S_credit_widen"]], 1)
    df["G_FCI"] = df["S_nfci"]
    df["MarketStress"] = row_mean_available(df[["G_Trend", "G_Vol", "G_Credit", "G_FCI"]], 3)

    # ---------------- macro pillar ----------------
    yc = df["T10Y2Y"]
    min_recent = yc.rolling(378, min_periods=252).min()
    resteep = (yc - yc.rolling(126, min_periods=63).min()).clip(lower=0)
    df["M_Curve"] = np.where(min_recent < 0, (resteep / 1.00).clip(upper=1.0) * 100.0, 0.0)
    df.loc[min_recent.isna(), "M_Curve"] = np.nan
    df["M_Sahm"] = (df["SAHM"] / 0.50).clip(lower=0, upper=1) * 100.0
    tightening = (df["DFF"] - df["DFF"].rolling(252, min_periods=126).min()).clip(lower=0)
    df["M_Fed"] = (tightening / 2.5).clip(upper=1) * 100.0

    # PMI rollover (release-dated monthly percentile)
    for name, raw, rule in [("Philly", philly, third_thursday), ("Empire", empire, third_thursday),
                            ("CFNAI", cfnai, last_business_day_of_next_month)]:
        rel = release_series(raw, rule)
        roll = rollover_feature(rel)
        df[f"PMI_{name}_rollover"] = align_to_trading_days(roll, cal, max_stale_days=75)
        df[f"M_PMI_{name}"] = align_to_trading_days(
            expanding_pct_upper_half(roll, min_history=MIN_MONTHLY_HISTORY), cal, max_stale_days=75)
        df[f"PMI_{name}_value"] = align_to_trading_days(rel, cal, max_stale_days=75)
    df["M_PMI"] = row_mean_available(df[["M_PMI_Philly", "M_PMI_Empire", "M_PMI_CFNAI"]], 2)

    df["Macro"] = row_mean_available(df[["M_Curve", "M_Sahm", "M_Fed", "M_PMI"]], 3)

    # ---------------- composite ----------------
    df["Base"] = 0.5 * df["MarketStress"] + 0.5 * df["Macro"]
    df["Override"] = row_mean_available(df[["G_Trend", "G_Vol"]], 2)
    df["Composite"] = df[["Base", "Override"]].max(axis=1, skipna=True)
    # If either pillar is missing the base is missing; never fall back silently.
    df.loc[df["Base"].isna() | df["Override"].isna(), "Composite"] = np.nan

    out = df.loc[EVAL_START:].copy()
    if out.empty:
        raise DataError("No trading sessions at or after requested evaluation start")
    # The strategy lineup uses the curve trigger and PMI gold gate separately
    # from the composite. A valid composite alone cannot substitute for them.
    required = ["Composite", "M_Curve", "M_PMI"]
    bad = out[required].isna().any(axis=1)
    if bad.any():
        last_missing = out.index[bad][-1]
        remaining = out.index[out.index > last_missing]
        suffix = (f" These signals have a continuous suffix starting {remaining[0].date()}; "
                  "other defensive-sleeve inputs must still pass."
                  if len(remaining) else " At least one required signal is still unavailable at the requested end.")
        missing = ", ".join(f"{name}: {int(out[name].isna().sum())}" for name in required if out[name].isna().any())
        raise DataError(f"Required risk signals unavailable on {int(bad.sum())} days from {EVAL_START} ({missing}) "
                        f"(first {out.index[bad][0].date()}); refusing to write a partial dataset." + suffix)
    out["Defensive"] = out["Composite"] >= DEFENSIVE_THRESHOLD
    sleeve = build_defensive_sleeve(out)
    return out, sleeve



# ---------------------------------------------------------------------------
# Bravos Macro+Trend defensive sleeve (Gold / Cash)
# ---------------------------------------------------------------------------

GLD_INCEPTION_NOTE = "GLD from its 2004-11-18 inception; GC=F before that (level scaled to GLD)"


def download_yahoo_adjusted(ticker):
    logger.info(f"Downloading {ticker} from Yahoo Finance...")
    df = yf.download(ticker, start=DATA_START, progress=False, auto_adjust=True)
    if df is None or df.empty:
        raise DataError(f"Yahoo Finance returned no data for {ticker}")
    s = df["Close"]
    if isinstance(s, pd.DataFrame):
        s = s.iloc[:, 0]
    s = s.dropna().astype(float)
    s.index = pd.to_datetime(s.index).tz_localize(None)
    s.name = ticker
    return s


def build_defensive_sleeve(df):
    """Compute the Bravos Macro+Trend Gold/Cash sleeve on the KPI trading-day calendar.

    macro_gate : PMI rollover >= 50 OR 63-observation change in DGS2 < 0 OR 63-observation change in DFII10 < 0
    trend_gate : spliced gold price > its 100-trading-day SMA (computed on gold's own trading days)
    gold_weight: 1.0 if both gates, 0.5 if macro only, else 0.0; cash_weight = 1 - gold_weight
    Inputs are aligned as-of; only supplied initial-release FRED files avoid revision lookahead.
    Also stores the gold price level and the DTB3 rate so the backtest can compute sleeve
    returns on its own price index without extra downloads.
    """
    cal = df.index
    dgs2 = download_fred("DGS2").dropna()
    dfii10 = download_fred("DFII10").dropna()
    dtb3 = download_fred("DTB3").dropna()
    gld = download_yahoo_adjusted("GLD")
    gcf = download_yahoo_adjusted("GC=F")

    gld_start = gld.index[0]
    pre = gcf[gcf.index < gld_start]
    if pre.empty:
        raise DataError("GC=F has no data before GLD inception; cannot splice gold history")
    gold = pd.concat([pre / pre.iloc[-1] * gld.iloc[0], gld])
    gold = gold[~gold.index.duplicated(keep="last")].sort_index()

    sma100 = gold.rolling(100, min_periods=100).mean()
    trend_native = (gold > sma100).astype(float).where(sma100.notna())

    out = pd.DataFrame(index=cal)
    out["gold_price"] = align_to_trading_days(gold, cal, max_stale_days=10)
    out["gold_sma100"] = align_to_trading_days(sma100, cal, max_stale_days=10)
    trend = align_to_trading_days(trend_native, cal, max_stale_days=10)
    out["dgs2"] = align_to_trading_days(dgs2, cal, max_stale_days=10)
    out["dfii10"] = align_to_trading_days(dfii10, cal, max_stale_days=10)
    out["dgs2_chg63"] = align_to_trading_days(dgs2 - dgs2.shift(63), cal, max_stale_days=10)
    out["dfii10_chg63"] = align_to_trading_days(dfii10 - dfii10.shift(63), cal, max_stale_days=10)
    out["dtb3_rate"] = align_to_trading_days(dtb3, cal, max_stale_days=10)
    pmi = df["M_PMI"]

    macro = (pmi >= 50.0) | (out["dgs2_chg63"] < 0) | (out["dfii10_chg63"] < 0)
    trend_gate = trend == 1.0
    gold_w = pd.Series(0.0, index=cal)
    gold_w[macro & ~trend_gate] = 0.5
    gold_w[macro & trend_gate] = 1.0

    ev = cal >= pd.Timestamp(EVAL_START)
    for name, s in [("gold price", out["gold_price"]), ("gold SMA100", out["gold_sma100"]),
                    ("DTB3", out["dtb3_rate"]), ("DGS2 63d change", out["dgs2_chg63"]),
                    ("DFII10 63d change", out["dfii10_chg63"])]:
        if s[ev].isna().any():
            raise DataError(f"Defensive sleeve input '{name}' unavailable on {int(s[ev].isna().sum())} days from {EVAL_START}")

    out["macro_gate"] = macro
    out["trend_gate"] = trend_gate
    out["gold_weight"] = gold_w
    out["cash_weight"] = 1.0 - gold_w
    out.attrs["gold_native"] = gold.loc[:cal[-1]]
    out.attrs["dtb3_native"] = dtb3.loc[:cal[-1]]
    out.attrs["gld_start"] = gld_start
    return out


def series_or_none(s, digits=2):

    return [None if pd.isna(v) else round(float(v), digits) for v in s]


def main(argv=None):
    global FIRST_RELEASE_DIR, EVAL_START, EVAL_END
    parser = argparse.ArgumentParser(description="Generate risk score history")
    parser.add_argument("--fred-first-releases", help="Directory containing actual ALFRED initial-release CSVs (created by import_alfred.py)")
    parser.add_argument("--eval-start", default="2004-01-01", help="First evaluation session; older data remain for indicator warmup")
    parser.add_argument("--eval-end", help="Inclusive end date; defaults to the last completed market day or the ALFRED snapshot cutoff, whichever is earlier")
    parser.add_argument("--output", default=OUTPUT_PATH, help="Risk KPI JSON destination")
    args = parser.parse_args(argv)
    FIRST_RELEASE_DIR = args.fred_first_releases
    EVAL_START = args.eval_start
    output = Path(args.output)
    manifest = None
    try:
        completed = (pd.Timestamp.now(tz="America/New_York").normalize().tz_localize(None)
                     - pd.Timedelta(days=1)).strftime("%Y-%m-%d")
        end_limit = completed
        if FIRST_RELEASE_DIR:
            directory = Path(FIRST_RELEASE_DIR)
            if (directory / MANIFEST_NAME).exists():
                manifest = verify_bundle(directory)
                end_limit = min(end_limit, manifest["as_of"])
            # Manually supplied initial-release files are still supported, but
            # their origin is not checked by the importer manifest.
            missing = [sid for sid in SERIES_IDS if not (directory / f"{sid}.csv").is_file()]
            if missing:
                raise DataError("Missing first-release CSVs: " + ", ".join(missing))
        EVAL_END = args.eval_end or end_limit
        if iso_date(EVAL_START) < iso_date(DATA_START) or iso_date(EVAL_START) > iso_date(EVAL_END):
            raise DataError("Require data start <= eval start <= eval end")
        if iso_date(EVAL_END) > iso_date(end_limit):
            raise DataError(f"Requested eval end exceeds completed market date or ALFRED cutoff {end_limit}")
        df, sleeve = build()
    except (DataError, AlfredImportError) as e:
        logger.error(f"DATA ERROR: {e}")
        return 1

    dates = df.index.strftime("%Y-%m-%d").tolist()
    output_data = {
        "dates": dates,
        "composite": series_or_none(df["Composite"], 8),
        "components": {
            # Legacy keys kept so dashboard/risk_app.js keeps rendering. Their meaning changed:
            #   yield -> T10Y2Y post-inversion re-steepening, move -> Volatility group,
            #   oil   -> PMI rollover, usd -> Credit group (BAA10Y).
            "yield": series_or_none(df["M_Curve"]),
            "sahm": series_or_none(df["M_Sahm"]),
            "move": series_or_none(df["G_Vol"]),
            "fed": series_or_none(df["M_Fed"]),
            "oil": series_or_none(df["M_PMI"]),
            "trend": series_or_none(df["G_Trend"]),
            "usd": series_or_none(df["G_Credit"]),
            # New, explicitly named component series
            "trend_group": series_or_none(df["G_Trend"]),
            "volatility_group": series_or_none(df["G_Vol"]),
            "credit_group": series_or_none(df["G_Credit"]),
            "financial_conditions": series_or_none(df["G_FCI"]),
            "curve_resteepening": series_or_none(df["M_Curve"], 8),
            "sahm_lagged": series_or_none(df["M_Sahm"]),
            "fed_tightening": series_or_none(df["M_Fed"]),
            "pmi_rollover": series_or_none(df["M_PMI"]),
            "pmi_philly": series_or_none(df["M_PMI_Philly"]),
            "pmi_empire": series_or_none(df["M_PMI_Empire"]),
            "pmi_cfnai": series_or_none(df["M_PMI_CFNAI"]),
            "market_stress": series_or_none(df["MarketStress"]),
            "macro": series_or_none(df["Macro"]),
            "base": series_or_none(df["Base"]),
            "override": series_or_none(df["Override"]),
        },
        "raw": {
            "t10y2y": series_or_none(df["T10Y2Y"]),
            "sahm_value": series_or_none(df["SAHM"]),
            "move_value": series_or_none(df["MOVE"]),
            "dff": series_or_none(df["DFF"]),
            "spy": series_or_none(df["SPX"]),
            "vix_value": series_or_none(df["VIX"]),
            "baa10y": series_or_none(df["BAA10Y"]),
            "nfci": series_or_none(df["NFCI"], 3),
            "philly_fed": series_or_none(df["PMI_Philly_value"]),
            "empire_state": series_or_none(df["PMI_Empire_value"]),
            "cfnai": series_or_none(df["PMI_CFNAI_value"]),
        },
        "defensive": [bool(v) for v in df["Defensive"]],
        "defensive_sleeve": {
            "rule": "Bravos Macro+Trend: gold_weight = 1.0 if macro_gate and trend_gate, 0.5 if macro_gate only, else 0.0; cash_weight = 1 - gold_weight",
            "macro_gate_rule": "PMI rollover >= 50 OR 63-observation change in DGS2 < 0 OR 63-observation change in DFII10 < 0",
            "trend_gate_rule": "gold price > 100-trading-day SMA of gold",
            "gold_source": GLD_INCEPTION_NOTE,
            "cash_source": "FRED DTB3 3-month T-bill rate, daily accrual = prior rate / 100 / 252",
            "gold_weight": series_or_none(sleeve["gold_weight"], 2),
            "cash_weight": series_or_none(sleeve["cash_weight"], 2),
            "macro_gate": [bool(v) for v in sleeve["macro_gate"]],
            "trend_gate": [bool(v) for v in sleeve["trend_gate"]],
            "dtb3_rate": series_or_none(sleeve["dtb3_rate"], 4),
            "gld_price": series_or_none(sleeve["gold_price"], 4),
            "gold_sma100": series_or_none(sleeve["gold_sma100"], 4),
            "dgs2_chg63": series_or_none(sleeve["dgs2_chg63"], 4),
            "dfii10_chg63": series_or_none(sleeve["dfii10_chg63"], 4),
            # Native observation series (own dates) so the backtest can rebuild daily sleeve
            # returns on its own price index exactly, including dates outside the KPI calendar.
            "gold_price_series": {
                "dates": sleeve.attrs["gold_native"].index.strftime("%Y-%m-%d").tolist(),
                "values": series_or_none(sleeve.attrs["gold_native"], 6),
            },
            "dtb3_series": {
                "dates": sleeve.attrs["dtb3_native"].index.strftime("%Y-%m-%d").tolist(),
                "values": series_or_none(sleeve.attrs["dtb3_native"], 4),
            },
        },
        "meta": {
            "model": MODEL_NAME,
            "calendar": "NYSE trading days (^GSPC)",
            "defensive_threshold": DEFENSIVE_THRESHOLD,
            "formula": "Composite = max(0.5*MarketStress + 0.5*Macro, mean(Trend, Volatility))",
            "legacy_component_key_map": {
                "yield": "curve_resteepening",
                "move": "volatility_group",
                "oil": "pmi_rollover",
                "usd": "credit_group",
                "trend": "trend_group",
                "sahm": "sahm_lagged",
                "fed": "fed_tightening",
            },
            "generated_at": datetime.now().isoformat(timespec="seconds"),
            "evaluation_start": dates[0],
            "evaluation_end": dates[-1],
            "macro_vintage": "point_in_time" if FIRST_RELEASE_DIR else "latest_revised",
            "macro_vintage_note": ("First archived release observations, frozen; available one calendar day after the recorded availability date. Subsequent revisions ignored; historical archive coverage can be incomplete."
                                   if FIRST_RELEASE_DIR else "Estimated publication lags are not real-time ALFRED vintages."),
            "macro_source": ("ALFRED imported snapshot (checksums verified)" if manifest else
                             "user-supplied first-release CSVs (provenance unverified)" if FIRST_RELEASE_DIR else "FRED latest revised"),
            "alfred_snapshot_as_of": manifest["as_of"] if manifest else None,
            "alfred_snapshot_fetched_at": manifest["fetched_at_utc"] if manifest else None,
            "alfred_series_sha256": ({sid: entry["sha256"] for sid, entry in manifest["series"].items()} if manifest else None),
        },
    }

    output.parent.mkdir(parents=True, exist_ok=True)
    tmp = output.with_suffix(output.suffix + ".tmp")
    try:
        with tmp.open("w") as f:
            json.dump(output_data, f, indent=2, allow_nan=False)
        os.replace(tmp, output)
    finally:
        tmp.unlink(missing_ok=True)

    logger.info(f"Successfully generated Risk KPI data at {output}")
    logger.info(f"File size: {output.stat().st_size / 1024:.1f} KB")
    last = df.iloc[-1]
    logger.info(f"Latest {df.index[-1].date()}: Composite={last['Composite']:.1f} MarketStress={last['MarketStress']:.1f} "
                f"Macro={last['Macro']:.1f} Override={last['Override']:.1f} PMI={last['M_PMI']:.1f} "
                f"Defensive={bool(last['Defensive'])}")


if __name__ == "__main__":
    raise SystemExit(main())
