"""
Generate embedded data snapshots for the Blueshift Ult-Hybrid strategy.

!!! IMPORTANT: THIS SCRIPT RUNS LOCALLY ONLY - DO NOT UPLOAD IT TO BLUESHIFT !!!
It imports requests, yfinance, io and json, none of which are on the Blueshift
import whitelist. Only blueshift/ult_hybrid.py is meant for the web platform.

Blueshift's US Equities dataset only exposes OHLCV prices, so the strategy
needs three pieces of data that are not available on the platform:

1. SP500_TICKERS      - current S&P 500 constituents (for the investment universe)
2. SHARES_OUTSTANDING - shares outstanding snapshot used for the market cap ranking
3. DIVIDEND_YIELD     - trailing 12-month dividend yield snapshot for the
                        high-dividend ranking
4. RISK_SCORES        - Consolidated Risk Score at each month-start, extracted
                        from dashboard/risk_kpi.json (the same file the local
                        ETF_Simulator backtest uses)

The output is written to blueshift/snapshot_data.py (readable copy) and the
compact serialization is spliced into quantconnect/ult_hybrid.py (so the
QuantConnect file stays under the editor size limit).

Usage:
    python blueshift/generate_snapshots.py
    # for the Blueshift platform, re-paste the regenerated constants into
    # blueshift/ult_hybrid.py; for QuantConnect, the strategy file is rebuilt
    # automatically.
"""

import io
import json
import logging
import time
from pathlib import Path

import pandas as pd
import requests
import yfinance as yf

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parent.parent
CACHE_DIR = ROOT / "cache"
OUTPUT_PATH = Path(__file__).resolve().parent / "snapshot_data.py"


# ---------------------------------------------------------------------------
# 1. S&P 500 constituents (same source as universes.py)
# ---------------------------------------------------------------------------

def get_sp500_tickers() -> list[str]:
    url = "https://en.wikipedia.org/wiki/List_of_S%26P_500_companies"
    html = requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=30).text
    # pandas 3.x requires a file-like object for read_html
    df = pd.read_html(io.StringIO(html))[0]
    # Keep the dot-format (e.g. BRK.B, BF.B) which matches Blueshift symbology
    return [t.strip() for t in df["Symbol"].tolist()]


# ---------------------------------------------------------------------------
# 2. Shares outstanding (reuse the local backtest engine's cache if possible)
# ---------------------------------------------------------------------------

def get_shares_outstanding(tickers: list[str]) -> dict[str, float]:
    cached = {}
    cache_file = CACHE_DIR / "shares_outstanding.json"
    if cache_file.exists():
        with open(cache_file) as f:
            cached = json.load(f)

    result = {t: float(cached[t]) for t in tickers if t in cached and cached[t]}
    missing = [t for t in tickers if t not in result]
    if missing:
        logger.info(f"Fetching shares outstanding for {len(missing)} missing tickers...")
        for t in missing:
            try:
                info = yf.Ticker(t).info
                shares = info.get("sharesOutstanding")
                if shares and shares > 0:
                    result[t] = float(shares)
                    cached[t] = float(shares)
            except Exception as e:
                logger.warning(f"  {t}: {e}")
            time.sleep(0.2)
        CACHE_DIR.mkdir(exist_ok=True)
        with open(cache_file, "w") as f:
            json.dump(cached, f, indent=2)
    return result


# ---------------------------------------------------------------------------
# 3. Trailing 12-month dividend yield snapshot
# ---------------------------------------------------------------------------

def get_dividend_yields(tickers: list[str]) -> dict[str, float]:
    cache_file = CACHE_DIR / "dividend_yields.json"
    cached = {}
    if cache_file.exists():
        with open(cache_file) as f:
            cached = json.load(f)

    result = {t: float(cached[t]) for t in tickers if t in cached and cached[t]}
    missing = [t for t in tickers if t not in result]
    if missing:
        logger.info(f"Fetching dividend yields for {len(missing)} tickers...")
        for t in missing:
            try:
                info = yf.Ticker(t).info
                yield_ = info.get("dividendYield") or info.get("trailingAnnualDividendYield")
                if yield_ and yield_ > 0:
                    result[t] = float(yield_)
                    cached[t] = float(yield_)
            except Exception as e:
                logger.warning(f"  {t}: {e}")
            time.sleep(0.2)
        CACHE_DIR.mkdir(exist_ok=True)
        with open(cache_file, "w") as f:
            json.dump(cached, f, indent=2)
    return result


# ---------------------------------------------------------------------------
# 4. Consolidated Risk Score at each month-start
# ---------------------------------------------------------------------------

def get_risk_scores() -> dict[str, float]:
    """Extract the composite risk score as of the 1st day of each calendar month."""
    with open(ROOT / "dashboard" / "risk_kpi.json") as f:
        data = json.load(f)
    dates = pd.to_datetime(data["dates"])
    scores = pd.Series(data["composite"], index=dates)

    monthly_first = scores.groupby([dates.year, dates.month]).first()
    out = {}
    for (year, month), score in monthly_first.items():
        out[f"{year:04d}{month:02d}01"] = round(float(score), 2)
    return out


# ---------------------------------------------------------------------------
# Emit Python module
# ---------------------------------------------------------------------------

def emit(tickers, shares, yields_, scores) -> str:
    lines = []
    lines.append('"""')
    lines.append("Embedded data snapshots for the Blueshift Ult-Hybrid strategy.")
    lines.append("")
    lines.append("GENERATED BY blueshift/generate_snapshots.py - DO NOT EDIT BY HAND.")
    lines.append("Re-run the generator to refresh these snapshots.")
    lines.append('"""')
    lines.append("")
    lines.append(f"SP500_TICKERS = {tickers!r}")
    lines.append("")
    lines.append(f"SHARES_OUTSTANDING = {shares!r}")
    lines.append("")
    lines.append(f"DIVIDEND_YIELD = {yields_!r}")
    lines.append("")
    lines.append(f"RISK_SCORES = {scores!r}")
    lines.append("")
    return "\n".join(lines)


def main():
    logger.info("Fetching S&P 500 constituents...")
    tickers = get_sp500_tickers()
    logger.info(f"  {len(tickers)} members")

    logger.info("Loading shares outstanding...")
    shares = get_shares_outstanding(tickers)
    logger.info(f"  {len(shares)}/{len(tickers)} tickers covered")

    logger.info("Loading dividend yields...")
    yields_ = get_dividend_yields(tickers)
    logger.info(f"  {len(yields_)}/{len(tickers)} tickers covered")

    logger.info("Loading month-start risk scores...")
    scores = get_risk_scores()
    logger.info(f"  {len(scores)} monthly entries ({min(scores)} to {max(scores)})")

    content = emit(tickers, shares, yields_, scores)
    OUTPUT_PATH.write_text(content, encoding="utf-8")
    logger.info(f"Wrote {OUTPUT_PATH} ({OUTPUT_PATH.stat().st_size / 1024:.1f} KB)")

    # Rebuild the compact data inside the QuantConnect strategy file
    import subprocess
    import sys as _sys
    build = ROOT / "quantconnect" / "_build_compact.py"
    result = subprocess.run([_sys.executable, str(build)],
                            capture_output=True, text=True)
    logger.info(result.stdout.strip() or result.stderr.strip())


if __name__ == "__main__":
    main()
