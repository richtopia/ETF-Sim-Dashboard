"""
Alpaca paper-trading runner for the Ult-Hybrid strategy.

Uses the exact validated factor logic from the backtrader port (TTM-dividend
sleeve by default). Runs once per month on the first trading day.

Modes:
    python live/alpaca_paper.py                 place this month's orders (paper)
    python live/alpaca_paper.py --dry-run       compute targets from local data, no API
    python live/alpaca_paper.py --check         verify Alpaca connectivity + account
    python live/alpaca_paper.py --reconcile     compare positions vs last targets
    python live/alpaca_paper.py --force         run even if today is not month-start

Config (live/.env, git-ignored):
    ALPACA_API_KEY=...
    ALPACA_SECRET_KEY=...
    ALPACA_PAPER=true          # true = paper account
    ALPACA_FRACTIONAL=false    # true = fractional share orders
    ALPACA_TIF=day             # day | opg (market-on-open, best matches the
                               # backtest's open-ish fills; submit before 09:28 ET)

Scheduling (Windows Task Scheduler or cron), on the 1st of each month at
~08:30 ET so orders are in before the open:
    python live/refresh_data.py      # refresh risk scores + snapshots + dividends
    python live/alpaca_paper.py
Then after the open (e.g., 10:00 ET):
    python live/alpaca_paper.py --reconcile

Logs and saved targets go to live/logs/.
"""

import argparse
import json
import os
import sys
import time
from datetime import date, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "blueshift"))
sys.path.insert(0, str(ROOT / "backtrader"))

import pandas as pd

from snapshot_data import (  # noqa: E402
    SP500_TICKERS, SHARES_OUTSTANDING, DIVIDEND_YIELD, RISK_SCORES,
)
import ult_hybrid_bt as bt_port  # noqa: E402  (validated factor logic)

LOG_DIR = Path(__file__).resolve().parent / "logs"
PRICE_CACHE = ROOT / "cache" / "prices_e958659260f689ee3fc54788815cddbe.csv"
DIVIDENDS_LIVE = ROOT / "cache" / "dividends_live.csv"
CASH_BUFFER = 0.01      # keep 1% of equity in cash for slippage/rounding
RISK_SCORE_MAX_AGE_DAYS = 45


# ---------------------------------------------------------------------------
# Minimal .env loader (no external dependencies)
# ---------------------------------------------------------------------------

def load_env(path=None):
    path = Path(path) if path else Path(__file__).resolve().parent / ".env"
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def log(msg, level="INFO"):
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    line = "%s [%s] %s" % (datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                           level, msg)
    print(line)
    with open(LOG_DIR / "runs.log", "a", encoding="utf-8") as f:
        f.write(line + "\n")


def with_retry(fn, retries=4, delay=2.0, backoff=2.0, what="request"):
    """Retry a network call with exponential backoff on transient errors
    (Alpaca's API occasionally drops connections; one blip must not kill a
    rebalance)."""
    last = None
    for attempt in range(retries):
        try:
            return fn()
        except Exception as exc:
            last = exc
            if attempt < retries - 1:
                wait = delay * (backoff ** attempt)
                log("  %s failed (attempt %d/%d): %s - retrying in %.0fs"
                    % (what, attempt + 1, retries, exc, wait))
                time.sleep(wait)
    raise last


# ---------------------------------------------------------------------------
# Signal computation (pure, mirrors the validated backtrader port)
# ---------------------------------------------------------------------------

def normalize_index(closes):
    """Make the DataFrame index tz-naive dates."""
    idx = pd.to_datetime(closes.index)
    if getattr(idx, "tz", None) is not None:
        idx = idx.tz_localize(None)
    closes.index = idx
    return closes


def compute_targets(closes, spy_closes, dividends_df, today):
    """Compute Ult-Hybrid target weights from a wide closes DataFrame
    (columns = ticker strings). Mirrors backtrader/ult_hybrid_bt.py exactly.
    """
    bt_port.CLOSES_MATRIX = closes
    bt_port.SPY_SERIES = spy_closes
    bt_port.DIVIDENDS_MATRIX = dividends_df if dividends_df is not None else None
    today_str = pd.Timestamp(today).strftime("%Y%m%d")
    weights, score, defensive_pct = bt_port.build_targets(
        closes, spy_closes, today_str)
    return weights, score, defensive_pct


def check_risk_score_freshness(today):
    latest = max(RISK_SCORES.keys())
    age = (pd.Timestamp(today) - pd.Timestamp(latest)).days
    if age > RISK_SCORE_MAX_AGE_DAYS:
        log("WARNING: embedded risk score is %d days old (last: %s) - run "
            "live/refresh_data.py before relying on it." % (age, latest))


# ---------------------------------------------------------------------------
# Order building (pure)
# ---------------------------------------------------------------------------

def build_orders(weights, prices, positions, equity, fractional=False,
                 cash_buffer=CASH_BUFFER):
    """Return (orders, targets).

    orders: list of (symbol, qty, side_str) with sells first.
    targets: dict symbol -> target share count.
    """
    targets = {}
    for ticker, weight in weights.items():
        px = prices.get(ticker)
        if not px or px != px or px <= 0:
            log("  skipped target %s: no valid price" % ticker)
            continue
        if fractional:
            qty = weight * equity * (1.0 - cash_buffer) / px
        else:
            qty = int(weight * equity * (1.0 - cash_buffer) / px)
        if qty > 0:
            targets[ticker] = qty

    orders = []
    for symbol, held in positions.items():
        target = targets.get(symbol, 0)
        if held > target:
            qty = held - target if fractional else int(held - target)
            if qty > 0:
                orders.append((symbol, qty, "SELL"))
    for ticker, qty in targets.items():
        delta = qty - positions.get(ticker, 0)
        if delta > 0:
            orders.append((ticker, delta, "BUY"))
    return orders, targets


# ---------------------------------------------------------------------------
# Alpaca broker wrapper
# ---------------------------------------------------------------------------

class AlpacaBroker:
    """Thin wrapper over alpaca-py (trading + data clients)."""

    def __init__(self, paper=True):
        from alpaca.data.historical import StockHistoricalDataClient
        from alpaca.trading.client import TradingClient

        api_key = os.environ["ALPACA_API_KEY"]
        secret = os.environ["ALPACA_SECRET_KEY"]
        self.trading = TradingClient(api_key, secret, paper=paper)
        self.data = StockHistoricalDataClient(api_key, secret)

    def equity(self):
        return float(with_retry(
            lambda: self.trading.get_account().equity, what="get_account"))

    def first_trading_day_of_month(self, today):
        from alpaca.trading.requests import GetCalendarRequest

        def _cal():
            return self.trading.get_calendar(
                GetCalendarRequest(start=today.replace(day=1), end=today))

        cal = with_retry(_cal, what="get_calendar")
        return bool(cal) and cal[0].date == today

    def fetch_closes(self, symbols, today, lookback_days=420):
        """Wide DataFrame of daily closes (split+dividend adjusted)."""
        from alpaca.data.requests import StockBarsRequest
        from alpaca.data.timeframe import TimeFrame

        chunks = [symbols[i:i + 150] for i in range(0, len(symbols), 150)]
        start = pd.Timestamp(today) - pd.Timedelta(days=lookback_days)
        frames = []
        for chunk in chunks:
            def _bars(c=chunk):
                req = StockBarsRequest(
                    symbol_or_symbols=list(c), timeframe=TimeFrame.Day,
                    start=start, end=pd.Timestamp(today) + pd.Timedelta(days=1),
                    adjustment="all", feed="iex")   # free tier = IEX feed only
                return self.data.get_stock_bars(req)

            result = with_retry(_bars, what="stock_bars (%d symbols)"
                                % len(chunk))
            if result is not None:
                frame = getattr(result, "df", result)
                if frame is not None and len(frame):
                    frames.append(frame)
        if not frames:
            return None
        closes = pd.concat(frames)["close"].unstack(0)
        closes = normalize_index(closes).sort_index()
        # drop the current (in-progress) day's bar if present
        closes = closes[closes.index < pd.Timestamp(today).normalize()]
        return closes

    def positions(self):
        out = {}
        for pos in with_retry(self.trading.get_all_positions,
                              what="get_all_positions"):
            qty = float(pos.qty)
            if qty:
                out[pos.symbol] = qty
        return out

    def cancel_open_orders(self):
        try:
            with_retry(self.trading.cancel_all_orders,
                       what="cancel_all_orders")
        except Exception as exc:
            log("  could not cancel open orders: %s" % exc, "WARN")

    def submit(self, symbol, qty, side, tif):
        from alpaca.trading.enums import OrderSide, TimeInForce
        from alpaca.trading.requests import MarketOrderRequest

        side_enum = OrderSide.BUY if side == "BUY" else OrderSide.SELL
        tif_enum = TimeInForce.OPG if tif == "opg" else TimeInForce.DAY
        req = MarketOrderRequest(symbol=symbol, qty=str(qty), side=side_enum,
                                 time_in_force=tif_enum)
        order = with_retry(lambda: self.trading.submit_order(req),
                           what="submit_order %s" % symbol)
        log("  order: %s %s %s (%s)" % (side, qty, symbol,
                                        getattr(order, "id", "?")))


# ---------------------------------------------------------------------------
# Reconciliation (pure)
# ---------------------------------------------------------------------------

def reconcile_report(targets_file, positions):
    if not targets_file.exists():
        return ["no saved targets at %s" % targets_file]
    data = json.loads(targets_file.read_text(encoding="utf-8"))
    target_qty = data.get("target_qty", {})
    lines = ["reconcile vs %s (run %s):" % (targets_file.name, data.get("date"))]
    ok = True
    for symbol in sorted(set(target_qty) | set(positions)):
        want = target_qty.get(symbol, 0)
        have = positions.get(symbol, 0)
        if abs(want - have) > 0.5:
            ok = False
            lines.append("  MISMATCH %s: target %s held %s"
                         % (symbol, want, have))
    lines.append("OK - all positions match targets" if ok
                 else "differences found - investigate before next rebalance")
    return lines


# ---------------------------------------------------------------------------
# Modes
# ---------------------------------------------------------------------------

def run_dry(today):
    """Compute today's targets from the local cached data (no API calls)."""
    prices = pd.read_csv(PRICE_CACHE, index_col=0, parse_dates=True)
    prices = prices.loc[:pd.Timestamp(today)]
    universe = [t for t in SP500_TICKERS if t in prices.columns]
    closes = prices[universe]
    spy_closes = prices["SPY"] if "SPY" in prices.columns else None
    dividends_df = None
    if DIVIDENDS_LIVE.exists():
        dividends_df = pd.read_csv(DIVIDENDS_LIVE, index_col=0,
                                   parse_dates=True)
    check_risk_score_freshness(today)
    weights, score, defensive_pct = compute_targets(
        closes, spy_closes, dividends_df, today)
    if not weights:
        log("no targets computed")
        return
    log("DRY RUN %s: score=%.1f defensive=%.2f, %d names"
        % (today, score, defensive_pct, len(weights)))
    equity = 100000.0
    positions = {}
    orders, targets = build_orders(weights, closes.iloc[-1].to_dict(),
                                   positions, equity)
    for sym, qty, side in orders:
        log("  would %s %s %s" % (side, qty, sym))


def run_check(broker):
    account = broker.trading.get_account()
    log("account status: %s | equity: $%.2f | cash: $%.2f"
        % (account.status, float(account.equity), float(account.cash)))
    clock = broker.trading.get_clock()
    log("market open: %s | next open: %s"
        % (clock.is_open, clock.next_open))
    closes = broker.fetch_closes(["AAPL", "MSFT", "SPY"], date.today())
    if closes is None or closes.empty:
        log("DATA CHECK FAILED: could not fetch bars", "ERROR")
        sys.exit(1)
    log("data check OK: %d symbols, last bar %s"
        % (len(closes.columns), closes.index[-1].date()))


def run_rebalance(broker, today, fractional, tif, plan=False, force=False):
    if not force and not broker.first_trading_day_of_month(today):
        log("today %s is not the first trading day of the month - skipping "
            "(use --force to override)" % today)
        return

    log("Ult-Hybrid paper rebalance %s" % today)
    check_risk_score_freshness(today)

    universe = list(SP500_TICKERS)
    closes = broker.fetch_closes(universe + ["SPY"], today)
    if closes is None or len(closes) == 0:
        log("no price data returned - aborting", "ERROR")
        sys.exit(1)

    spy_closes = closes["SPY"].dropna() if "SPY" in closes.columns else None
    closes = closes.drop(columns=[c for c in closes.columns
                                  if c not in universe and c != "SPY"])

    with_data = sum(1 for t in universe if t in closes.columns)
    missing = sorted(t for t in universe if t not in closes.columns
                     or pd.isna(closes[t].iloc[-1]))
    log("data coverage: %d/%d universe members" % (with_data, len(universe)))
    if missing:
        log("names WITHOUT data (%d): %s" % (len(missing),
                                             ",".join(missing[:60])))

    dividends_df = None
    if DIVIDENDS_LIVE.exists():
        dividends_df = pd.read_csv(DIVIDENDS_LIVE, index_col=0,
                                   parse_dates=True)
    else:
        log("WARNING: %s not found - using static dividend-yield sleeve; "
            "run live/refresh_data.py for the TTM sleeve" % DIVIDENDS_LIVE.name)

    weights, score, defensive_pct = compute_targets(
        closes, spy_closes, dividends_df, today)
    if not weights:
        log("no targets computed - leaving positions unchanged")
        return
    log("score=%.1f defensive=%.2f, %d target names"
        % (score, defensive_pct, len(weights)))

    equity = broker.equity()
    positions = broker.positions()
    log("account equity: $%.2f | current positions: %d"
        % (equity, len(positions)))
    prices = closes.iloc[-1].to_dict()
    orders, targets = build_orders(weights, prices, positions, equity,
                                   fractional=fractional)

    if plan:
        log("PLAN ONLY - no orders placed:")
        for symbol, qty, side in orders:
            log("  would %s %s %s" % (side, qty, symbol))
        return

    broker.cancel_open_orders()
    for symbol, qty, side in orders:
        broker.submit(symbol, qty, side, tif)

    targets_file = LOG_DIR / ("targets_%s.json" % today.strftime("%Y%m"))
    targets_file.write_text(json.dumps({
        "date": today.isoformat(),
        "score": score,
        "defensive_pct": defensive_pct,
        "weights": {k: round(v, 4) for k, v in weights.items()},
        "target_qty": targets,
    }, indent=2), encoding="utf-8")
    log("placed %d orders; targets saved to %s"
        % (len(orders), targets_file.name))


def main():
    load_env()
    parser = argparse.ArgumentParser(description="Ult-Hybrid paper trader")
    parser.add_argument("--dry-run", action="store_true",
                        help="compute targets from local data, no API calls")
    parser.add_argument("--check", action="store_true",
                        help="verify Alpaca connectivity and account")
    parser.add_argument("--reconcile", action="store_true",
                        help="compare positions vs last saved targets")
    parser.add_argument("--plan", action="store_true",
                        help="fetch live data and show targets without "
                             "placing any orders")
    parser.add_argument("--force", action="store_true",
                        help="run even if today is not month-start")
    parser.add_argument("--date", default=None,
                        help="override 'today' (YYYY-MM-DD) for testing")
    args = parser.parse_args()

    today = date.fromisoformat(args.date) if args.date else date.today()

    if args.dry_run:
        run_dry(today)
        return

    paper = os.environ.get("ALPACA_PAPER", "true").lower() != "false"
    broker = AlpacaBroker(paper=paper)
    log("connected to %s Alpaca" % ("paper" if paper else "live"))

    if args.check:
        run_check(broker)
        return

    if args.reconcile:
        targets_file = LOG_DIR / ("targets_%s.json" % today.strftime("%Y%m"))
        for line in reconcile_report(targets_file, broker.positions()):
            log(line)
        return

    if not args.force and not broker.first_trading_day_of_month(today):
        log("today %s is not the first trading day of the month - skipping "
            "(use --force to override)" % today)
        return

    fractional = os.environ.get("ALPACA_FRACTIONAL", "false").lower() == "true"
    tif = os.environ.get("ALPACA_TIF", "day").lower()
    run_rebalance(broker, today, fractional, tif, plan=args.plan,
                   force=args.force)


if __name__ == "__main__":
    main()
