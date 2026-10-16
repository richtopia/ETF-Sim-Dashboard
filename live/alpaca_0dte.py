"""
Alpaca paper-trading runner for the SPY 0DTE Momentum strategy
(high-risk, daily trades, separate Alpaca paper account).

Strategy (defined once, runs identically every trading day):
    Underlying: SPY 0DTE options (most liquid options chain on the market).
    Entry     : 10:00-10:06 ET. Bullish if SPY trades above its intraday VWAP
                (+0.1% band) AND the last 10 minutes of price action are up;
                bearish if below VWAP AND momentum is down. Buy the ATM
                (nearest $1) call or put expiring TODAY. A 20-day SMA trend
                filter blocks trades against the daily regime. No signal ->
                stay in cash.
    Sizing    : risk 50% of account equity in option premium per day
                (contracts = floor(budget / (premium x 100))).
    Exits     : +100% take profit, -50% stop loss (vs entry premium), hard
                time-stop at 12:00 ET (or 20 min before an early close).
                0DTE means no overnight exposure by definition.
    Parking   : on days with no signal, idle cash is parked in SGOV (0-3m
                T-bill ETF) by the scheduler (--park) - Alpaca pays nothing
                on idle cash.
    Premium   : Black-Scholes estimate (realized 20-day vol + time-to-close);
                when Alpaca option bars are available the live last price
                is used instead.

Parameters were tuned on the 120-day Alpaca IEX sample via
live/optimize_0dte.py (band 0.1%, time-stop 12:00, trend filter on);
overridable via ALPACA_0DTE_* in live/.env.

Usage:
    python live/alpaca_0dte.py --check      verify connectivity + option support
    python live/alpaca_0dte.py --dry-run    compute today's signal/plan, no orders
    python live/alpaca_0dte.py --plan       live plan using account equity, no orders
    python live/alpaca_0dte.py --entry      place the entry order (10:00-10:06 ET)
    python live/alpaca_0dte.py --manage     check stop/target/time-stop (every 5 min)
    python live/alpaca_0dte.py --status     print state + current estimated P&L
    python live/alpaca_0dte.py --park       park idle cash in SGOV (T-bill ETF)
    python live/alpaca_0dte.py --close      force-close any open option position

Config (live/.env, git-ignored, SEPARATE paper account from Ult-Hybrid):
    ALPACA_0DTE_API_KEY=...
    ALPACA_0DTE_SECRET_KEY=...
    ALPACA_0DTE_PAPER=true
    ALPACA_0DTE_RISK_FRACTION=0.50   # share of equity put into premium/day
    ALPACA_0DTE_BAND=0.001           # VWAP band (tuned: 0.1%)
    ALPACA_0DTE_MOM_MIN=0.0          # min 10-min momentum
    ALPACA_0DTE_TIME_STOP=12:00      # ET hard close (tuned)
    ALPACA_0DTE_TREND_FILTER=true    # only trade with the 20d SMA regime

Scheduling (Windows Task Scheduler or cron), Mon-Fri every 5 min 09:55-16:05
America/New_York:
    python live/run_0dte_if_due.py

State and logs: live/logs/0dte_state.json and live/logs/runs_0dte.log.
"""

import argparse
import json
import math
import os
import sys
import time
from datetime import date, datetime, time as dtime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import pandas as pd  # noqa: E402

LOG_DIR = Path(__file__).resolve().parent / "logs"
STATE_FILE = LOG_DIR / "0dte_state.json"

UNDERLYING = "SPY"
DEFAULT_RISK_FRACTION = 0.50   # share of equity risked in premium per day
ENTRY_OPEN = dtime(10, 0)      # ET
ENTRY_CLOSE = dtime(10, 6)     # ET  (last time to place today's entry)
CLOSE_LEAD = 20                # minutes before market close = hard time-stop
TAKE_PROFIT = 0.99             # close at +100% of entry premium
STOP_LOSS = -0.50              # close at -50% of entry premium
VWAP_BAND = 0.0005             # reference band (see strategy_params for live)
MOM_WINDOW_MIN = 10            # minutes of price action for the momentum leg
VOL_LOOKBACK_DAYS = 20         # SPY daily bars for realized vol
VOL_MIN, VOL_MAX = 0.10, 0.60
RATE = 0.045                   # r (approx SOFR) for Black-Scholes
DIV_YIELD = 0.012              # q (SPY trailing dividend yield)


# ---------------------------------------------------------------------------
# Strategy parameters (tuned on the 120-day Alpaca sample, see
# optimize_0dte.py): 0.1% VWAP band + 12:00 ET time-stop + 20d SMA trend
# filter. Overridable via ALPACA_0DTE_* in live/.env.
# ---------------------------------------------------------------------------

def strategy_params():
    def _f(key, default, cast):
        raw = os.environ.get(key)
        return cast(raw) if raw not in (None, "") else default

    return dict(
        band=_f("ALPACA_0DTE_BAND", 0.001, float),
        mom_min=_f("ALPACA_0DTE_MOM_MIN", 0.0, float),
        time_stop=_f("ALPACA_0DTE_TIME_STOP", "12:00", str),
        trend_filter=_f("ALPACA_0DTE_TREND_FILTER", "true",
                        lambda s: s.lower() == "true"),
    )


def hard_stop_et(session_close):
    """Earliest of the configured time-stop and close-20min (early-close days
    are protected by the session-based bound)."""
    params = strategy_params()
    try:
        hh, mm = params["time_stop"].split(":")
        conf_stop = session_close.replace(hour=int(hh), minute=int(mm),
                                          second=0, microsecond=0)
    except Exception:
        conf_stop = session_close + timedelta(days=1)  # invalid cfg = no cap
    return min(conf_stop, session_close - timedelta(minutes=CLOSE_LEAD))


# ---------------------------------------------------------------------------
# Cash parking (T-bill ETF on idle days - no yield on Alpaca idle cash)
# ---------------------------------------------------------------------------

PARKING_SYMBOL = "SGOV"       # 0-3 month T-bill ETF
PARK_FRACTION = 0.97          # park ~97% of idle cash
PARK_MIN_CASH = 5000.0        # below this, parking is not worth the order


# ---------------------------------------------------------------------------
# Minimal .env loader (mirrors alpaca_paper.py)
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
    with open(LOG_DIR / "runs_0dte.log", "a", encoding="utf-8") as f:
        f.write(line + "\n")


def with_retry(fn, retries=4, delay=2.0, backoff=2.0, what="request"):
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


def ny_tz():
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo("America/New_York")
    except Exception:
        import pytz
        return pytz.timezone("America/New_York")


def now_et():
    return datetime.now(ny_tz())


# ---------------------------------------------------------------------------
# Option symbol + Black-Scholes (pure)
# ---------------------------------------------------------------------------

def option_symbol(underlying, expiry, side, strike):
    """Alpaca OCC-style symbol, e.g. SPY260812C00550000."""
    code = "C" if side == "call" else "P"
    return "%s%s%s%08d" % (underlying.upper(), expiry.strftime("%y%m%d"),
                           code, int(round(strike * 1000)))


def norm_cdf(x):
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def bs_premium(side, S, K, T_years, r=RATE, q=DIV_YIELD, sigma=0.20):
    """Black-Scholes option premium. side: 'call' | 'put'."""
    if T_years <= 0 or S <= 0 or K <= 0:
        return 0.0
    if sigma <= 0:
        sigma = 1e-6
    try:
        d1 = (math.log(S / K) + (r - q + 0.5 * sigma ** 2) * T_years) \
            / (sigma * math.sqrt(T_years))
    except (ValueError, ZeroDivisionError):
        return 0.0
    d2 = d1 - sigma * math.sqrt(T_years)
    if side == "call":
        return S * math.exp(-q * T_years) * norm_cdf(d1) \
            - K * math.exp(-r * T_years) * norm_cdf(d2)
    return K * math.exp(-r * T_years) * norm_cdf(-d2) \
        - S * math.exp(-q * T_years) * norm_cdf(-d1)


def realized_vol_annual(daily_closes):
    """Annualized stdev of daily log returns, clipped to [VOL_MIN, VOL_MAX]."""
    s = pd.Series(daily_closes).dropna()
    if len(s) < 10:
        return 0.20
    rets = s.pct_change().dropna()
    rets = rets[rets.abs() < 0.25]  # ignore split/error bars
    if len(rets) < 5:
        return 0.20
    return float(min(VOL_MAX, max(VOL_MIN, rets.std() * math.sqrt(252))))


def time_to_close_years(now_et_dt, session_close_et):
    """Fraction of a 390-min trading day remaining until the session close."""
    minutes = max(0.0, (session_close_et - now_et_dt).total_seconds() / 60.0)
    return minutes / (390.0 * 252.0)


# ---------------------------------------------------------------------------
# State persistence
# ---------------------------------------------------------------------------

def load_state():
    if not STATE_FILE.exists():
        return None
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except Exception:
        return None


def save_state(state):
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    STATE_FILE.write_text(json.dumps(state, indent=2), encoding="utf-8")


def clear_state(reason):
    log("clearing state: %s" % reason)
    if STATE_FILE.exists():
        STATE_FILE.unlink()


# ---------------------------------------------------------------------------
# Alpaca broker wrapper (separate account from Ult-Hybrid)
# ---------------------------------------------------------------------------

class Alpaca0DTEBroker:
    def __init__(self, paper=True):
        from alpaca.data.historical.option import OptionHistoricalDataClient
        from alpaca.data.historical.stock import StockHistoricalDataClient
        from alpaca.trading.client import TradingClient

        api_key = os.environ["ALPACA_0DTE_API_KEY"]
        secret = os.environ["ALPACA_0DTE_SECRET_KEY"]
        self.trading = TradingClient(api_key, secret, paper=paper)
        self.stock_data = StockHistoricalDataClient(api_key, secret)
        self.option_data = OptionHistoricalDataClient(api_key, secret)

    # -- account / clock ------------------------------------------------

    def equity(self):
        return float(with_retry(
            lambda: self.trading.get_account().equity, what="get_account"))

    def positions(self):
        out = {}
        for pos in with_retry(self.trading.get_all_positions,
                              what="get_all_positions"):
            qty = float(pos.qty)
            if qty:
                out[pos.symbol] = qty
        return out

    def clock(self):
        return with_retry(self.trading.get_clock, what="get_clock")

    def session_close_et(self, day=None):
        """Session close as a tz-aware ET datetime (handles early closes)."""
        from alpaca.trading.requests import GetCalendarRequest
        day = day or date.today()

        def _cal():
            return self.trading.get_calendar(
                GetCalendarRequest(start=day, end=day))

        cal = with_retry(_cal, what="get_calendar")
        if not cal:
            return None
        # Alpaca returns naive ET datetimes - attach the ET tz explicitly
        return cal[0].close.replace(tzinfo=ny_tz())

    # -- SPY data --------------------------------------------------------

    def spy_intraday(self, today, minutes=90):
        """1-min SPY bars for today, tz-naive index, from session open."""
        from alpaca.data.requests import StockBarsRequest
        from alpaca.data.timeframe import TimeFrame

        start = datetime.combine(today, dtime(9, 30))
        def _bars():
            return self.stock_data.get_stock_bars(StockBarsRequest(
                symbol_or_symbols=UNDERLYING, timeframe=TimeFrame.Minute,
                start=start, end=datetime.combine(today, dtime(23, 59)),
                adjustment="raw", feed="iex"))

        result = with_retry(_bars, what="spy_intraday")
        if result is None:
            return None
        df = getattr(result, "df", result)
        if df is None or not len(df):
            return None
        df = df.reset_index()
        if "timestamp" in df.columns:
            df["ts"] = pd.to_datetime(df["timestamp"])
        else:
            df["ts"] = pd.to_datetime(df["index"])
        if df["ts"].dt.tz is not None:
            df["ts"] = df["ts"].dt.tz_convert(ny_tz())
        else:
            df["ts"] = df["ts"].dt.tz_localize("UTC").dt.tz_convert(ny_tz())
        df["ts"] = df["ts"].dt.tz_localize(None)
        df = df.drop_duplicates("ts").set_index("ts").sort_index()
        # Alpaca returns extended-hours bars; signal needs the RTH session
        df = df.between_time("09:30", "15:59")
        return df[["open", "high", "low", "close", "volume"]]

    def spy_last(self, today):
        """Latest intraday SPY close (for live BS-based management)."""
        bars = self.spy_intraday(today, minutes=30)
        if bars is None or not len(bars):
            return None
        return float(bars["close"].iloc[-1])

    def spy_daily(self, today, lookback=40):
        """Daily SPY closes for realized volatility."""
        from alpaca.data.requests import StockBarsRequest
        from alpaca.data.timeframe import TimeFrame

        start = pd.Timestamp(today) - pd.Timedelta(days=lookback * 2)
        def _bars():
            return self.stock_data.get_stock_bars(StockBarsRequest(
                symbol_or_symbols=UNDERLYING, timeframe=TimeFrame.Day,
                start=start, end=pd.Timestamp(today) + pd.Timedelta(days=1),
                adjustment="all", feed="iex"))

        result = with_retry(_bars, what="spy_daily")
        if result is None:
            return None
        df = getattr(result, "df", result)
        if df is None or not len(df):
            return None
        closes = df.reset_index()["close"]
        return list(closes)

    # -- option pricing (live if available, else Black-Scholes) ----------

    def option_last(self, symbol):
        """Last option trade price from Alpaca (paid/indicative feeds only).
        Returns None when the free tier cannot serve option bars."""
        from alpaca.data.requests import OptionBarsRequest
        from alpaca.data.timeframe import TimeFrame

        try:
            def _bars():
                return self.option_data.get_option_bars(OptionBarsRequest(
                    symbol_or_symbols=[symbol], timeframe=TimeFrame.Minute,
                    start=datetime.now() - timedelta(days=2),
                    end=datetime.now() + timedelta(days=1)))

            result = with_retry(_bars, what="option_bars %s" % symbol,
                                retries=2, delay=1.0)
            if result is None:
                return None
            df = getattr(result, "df", result)
            if df is None or not len(df):
                return None
            return float(df["close"].iloc[-1])
        except Exception as exc:
            log("  option bars unavailable (%s) - using Black-Scholes" % exc,
                "WARN")
            return None

    # -- orders ----------------------------------------------------------

    def cancel_open_orders(self):
        try:
            with_retry(self.trading.cancel_all_orders,
                       what="cancel_all_orders")
        except Exception as exc:
            log("  could not cancel open orders: %s" % exc, "WARN")

    def submit_market(self, symbol, qty, side, tif="day"):
        from alpaca.trading.enums import AssetClass, OrderSide, TimeInForce
        from alpaca.trading.requests import MarketOrderRequest

        side_enum = OrderSide.BUY if side == "BUY" else OrderSide.SELL
        tif_enum = TimeInForce.OPG if tif == "opg" else TimeInForce.DAY
        req = MarketOrderRequest(symbol=symbol, qty=str(qty),
                                 side=side_enum, time_in_force=tif_enum,
                                 type="market", asset_class=AssetClass.US_OPTION)
        order = with_retry(lambda: self.trading.submit_order(req),
                           what="submit_order %s" % symbol, retries=1)
        return order

    def submit_equity_market(self, symbol, qty, side):
        """Market order for a regular equity (e.g. the SGOV parking ETF)."""
        from alpaca.trading.enums import OrderSide, TimeInForce
        from alpaca.trading.requests import MarketOrderRequest

        side_enum = OrderSide.BUY if side == "BUY" else OrderSide.SELL
        req = MarketOrderRequest(symbol=symbol, qty=str(qty),
                                 side=side_enum, time_in_force=TimeInForce.DAY,
                                 type="market")
        order = with_retry(lambda: self.trading.submit_order(req),
                           what="submit_order %s" % symbol, retries=1)
        return order

    def sgov_price(self):
        """Latest SGOV close (daily bars - reliable on the free IEX feed)."""
        from alpaca.data.requests import StockBarsRequest
        from alpaca.data.timeframe import TimeFrame

        try:
            res = with_retry(lambda: self.stock_data.get_stock_bars(
                StockBarsRequest(
                    symbol_or_symbols=PARKING_SYMBOL,
                    timeframe=TimeFrame.Day,
                    start=pd.Timestamp("today") - pd.Timedelta(days=10),
                    end=pd.Timestamp("today") + pd.Timedelta(days=1),
                    adjustment="all", feed="iex")), what="sgov_price")
            df = getattr(res, "df", None)
            if df is not None and len(df):
                return float(df["close"].iloc[-1])
        except Exception as exc:
            log("  sgov daily bar failed (%s)" % exc, "WARN")
        return None

    def order_fill(self, order_id):
        order = with_retry(
            lambda: self.trading.get_order_by_id(order_id=order_id),
            what="get_order %s" % order_id)
        return order

    def close_position(self, symbol, qty):
        if qty <= 0:
            return
        try:
            self.submit_market(symbol, qty, "SELL")
            log("  closed %s x%s" % (symbol, qty))
        except Exception as exc:
            log("  close failed for %s: %s" % (symbol, exc), "ERROR")

    # -- cash parking ------------------------------------------------------

    def park_uninvested(self):
        """Buy SGOV with ~97% of idle cash when nothing else is deployed."""
        if not self.clock().is_open:
            return "market_closed"
        if load_state():
            return "state_open"
        positions = self.positions()
        if positions.get(PARKING_SYMBOL, 0) > 0:
            return "already_parked"
        cash = float(self.trading.get_account().cash)
        if cash < PARK_MIN_CASH:
            return "low_cash"
        px = self.sgov_price()
        if not px or px != px or px <= 0:
            log("  could not get %s price - skipping park" % PARKING_SYMBOL,
                "WARN")
            return "no_price"
        qty = int(cash * PARK_FRACTION / px)
        if qty <= 0:
            return "low_cash"
        self.submit_equity_market(PARKING_SYMBOL, qty, "BUY")
        log("parked ~$%.0f in %s (%d sh @ ~$%.2f)"
            % (qty * px, PARKING_SYMBOL, qty, px))
        return "parked"

    def unpark_all(self):
        """Sell the whole SGOV position (called right before an option
        entry so the premium budget is in cash)."""
        positions = self.positions()
        qty = positions.get(PARKING_SYMBOL, 0)
        if qty <= 0:
            return False
        self.submit_equity_market(PARKING_SYMBOL, qty, "SELL")
        log("unparked %s x%s for entry" % (PARKING_SYMBOL, qty))
        return True


# ---------------------------------------------------------------------------
# Signal computation (pure)
# ---------------------------------------------------------------------------

def compute_signal(bars, band=None, mom_min=None):
    """Return (side, price, vwap, mom) where side in {'call','put',None}.

    bars: intraday SPY frame with columns close/high/low/volume,
          indexed by tz-naive timestamps starting at 09:30.
    """
    if band is None or mom_min is None:
        params = strategy_params()
        band = band if band is not None else params["band"]
        mom_min = mom_min if mom_min is not None else params["mom_min"]
    if bars is None or len(bars) < 15:
        return None, None, None, None
    volume = bars["volume"].fillna(0)
    typical = (bars["high"] + bars["low"] + bars["close"]) / 3.0
    vwap = (typical * volume).sum() / volume.sum() if volume.sum() else None
    if vwap is None or vwap <= 0:
        return None, None, None, None
    price = float(bars["close"].iloc[-1])
    anchor = bars["close"].iloc[-(MOM_WINDOW_MIN + 1)]
    mom = (price - anchor) / anchor if anchor else 0.0

    bull = price > vwap * (1.0 + band) and mom > mom_min
    bear = price < vwap * (1.0 - band) and mom < -mom_min
    if bull:
        return "call", price, vwap, mom
    if bear:
        return "put", price, vwap, mom
    return None, price, vwap, mom


def trend_filter_allows(broker, today, side, price):
    """Skip trades that fight the 20-day SMA regime of SPY (tuned param)."""
    params = strategy_params()
    if not params["trend_filter"]:
        return True
    closes = broker.spy_daily(today)
    s = pd.Series(closes).dropna() if closes else pd.Series()
    if len(s) <= 20:
        return True  # not enough history - do not filter
    prior = s.iloc[:-1]  # drop today's in-progress bar (if present)
    sma20 = float(prior.tail(20).mean())
    if side == "call" and price < sma20:
        log("trend filter: CALL below 20d SMA %.2f - no trade" % sma20)
        return False
    if side == "put" and price > sma20:
        log("trend filter: PUT above 20d SMA %.2f - no trade" % sma20)
        return False
    return True


def entry_plan(broker, today, now_dt, session_close):
    """Compute (side, symbol, strike, qty, premium_est) or None."""
    bars = broker.spy_intraday(today)
    if bars is not None:
        # only the bars up to the end of the entry window are signal inputs
        bars = bars[bars.index <= pd.Timestamp(
            datetime.combine(today, ENTRY_CLOSE))]
    side, price, vwap, mom = compute_signal(bars)
    if side is None:
        log("no signal at %s (vwap=%.2f price=%.2f mom=%+.3f) - cash day"
            % (now_dt.strftime("%H:%M"), vwap or -1, price or -1,
               mom or 0))
        return None
    if not trend_filter_allows(broker, today, side, price):
        log("trend filter blocked the %s signal - cash day" % side)
        return None
    log("SIGNAL: %s at $%.2f | vwap=%.2f | 10m mom=%+.3f"
        % (side.upper(), price, vwap, mom))

    strike = float(round(price))
    expiry = today
    symbol = option_symbol(UNDERLYING, expiry, side, strike)
    T_years = time_to_close_years(now_dt, session_close)
    sigma = realized_vol_annual(broker.spy_daily(today))
    premium = bs_premium(side, price, strike, T_years, sigma=sigma)
    if premium <= 0:
        log("premium estimate <= 0 - skipping", "ERROR")
        return None

    equity = broker.equity()
    fraction = float(os.environ.get("ALPACA_0DTE_RISK_FRACTION",
                                    DEFAULT_RISK_FRACTION))
    budget = equity * min(1.0, max(0.01, fraction))
    qty = max(1, int(budget / (premium * 100.0)))
    notional = qty * 100.0 * strike
    log("plan: %s %s x%d | est premium $%.2f | budget $%.0f (%.0f%% equity) "
        "| notional $%.0f | vol %.0f%% | T %.3fy"
        % (side.upper(), symbol, qty, premium, budget, fraction * 100,
           notional, sigma * 100, T_years))
    return {"side": side, "symbol": symbol, "strike": strike, "qty": qty,
            "premium_est": premium, "price": price}


# ---------------------------------------------------------------------------
# Position management
# ---------------------------------------------------------------------------

def manage_position(broker, state, now_dt, session_close):
    """Check take-profit / stop-loss / time-stop. Returns action string."""
    symbol = state["symbol"]
    qty = state["qty"]
    entry_prem = state["entry_premium"]
    if entry_prem <= 0:
        log("state has invalid entry premium - closing position", "ERROR")
        broker.close_position(symbol, qty)
        return "close_invalid_state"

    live = broker.option_last(symbol)
    if live is None:
        price = broker.spy_last(date.today()) or state["underlying_price"]
        T_years = time_to_close_years(now_dt, session_close)
        sigma = realized_vol_annual(broker.spy_daily(date.today()))
        live = bs_premium(state["side"], price, state["strike"], T_years,
                          sigma=sigma)
    pnl_pct = (live - entry_prem) / entry_prem

    hard_stop = hard_stop_et(session_close)
    if now_dt >= hard_stop:
        log("TIME STOP %s reached - closing %s x%d (pnl %+.0f%%)"
            % (hard_stop.strftime("%H:%M"), symbol, qty, pnl_pct * 100))
        broker.close_position(symbol, qty)
        return "time_stop"
    if pnl_pct >= TAKE_PROFIT:
        log("TAKE PROFIT +%.0f%% - closing %s x%d"
            % (pnl_pct * 100, symbol, qty))
        broker.close_position(symbol, qty)
        return "take_profit"
    if pnl_pct <= STOP_LOSS:
        log("STOP LOSS %.0f%% - closing %s x%d"
            % (pnl_pct * 100, symbol, qty))
        broker.close_position(symbol, qty)
        return "stop_loss"
    log("holding %s x%d | est $%.2f vs entry $%.2f | pnl %+.1f%%"
        % (symbol, qty, live, entry_prem, pnl_pct * 100))
    return "hold"


def ensure_no_holdover(broker):
    """Clean up: cancel stale orders and close anything left from a prior
    session (e.g. an expiry that did not clear automatically)."""
    broker.cancel_open_orders()
    positions = broker.positions()
    stale = {s: q for s, q in positions.items()
             if s.upper().startswith(UNDERLYING)}
    if stale:
        for symbol, qty in stale.items():
            log("WARNING: stale position %s x%s from previous session - "
                "closing" % (symbol, qty))
            broker.close_position(symbol, qty)


# ---------------------------------------------------------------------------
# Modes
# ---------------------------------------------------------------------------

def run_check(broker, today):
    account = broker.trading.get_account()
    log("0DTE account: %s | equity: $%.2f | cash: $%.2f | status: %s"
        % (account.account_number, float(account.equity),
           float(account.cash), account.status))
    clock = broker.clock()
    log("market open: %s | next open: %s"
        % (clock.is_open, clock.next_open))
    session_close = broker.session_close_et(today)
    log("today's session close (ET): %s" % session_close)

    side, price, vwap, mom = compute_signal(broker.spy_intraday(today))
    log("signal check: side=%s price=%s vwap=%s mom=%s"
        % (side, price, vwap is not None and round(vwap, 2), mom))

    sym = option_symbol(UNDERLYING, today, "call",
                        round(price) if price else 550.0)
    try:
        contract = broker.trading.get_option_contract(symbol_or_id=sym)
        log("option contract OK: %s (strike=%s expiry=%s)"
            % (sym, contract.strike_price, contract.expiration_date))
    except Exception as exc:
        log("option contract lookup failed (%s) - paper options may need "
            "enabling in Alpaca settings" % exc, "ERROR")
        return False
    return True


def run_dry(broker, today):
    now = now_et()
    session_close = broker.session_close_et(today)
    if session_close is None:
        log("no session today (%s) - likely a market holiday" % today)
        return
    plan = entry_plan(broker, today, now, session_close)
    if plan is None:
        return
    log("DRY PLAN: buy %s x%d @ ~$%.2f (0DTE %s)"
        % (plan["side"], plan["qty"], plan["premium_est"], plan["symbol"]))


def run_entry(broker, today, force=False):
    now = now_et()
    session_close = broker.session_close_et(today)
    if session_close is None:
        log("no session today (%s) - aborting" % today)
        return
    if not force:
        t = now.time()
        if t < ENTRY_OPEN or t > ENTRY_CLOSE:
            log("entry window is 10:00-10:06 ET (now %s) - skipping "
                "(use --force to override)" % t)
            return

    state = load_state()
    if state and state.get("date") == today.isoformat():
        log("state for today already exists - managing instead of entering")
        manage_position(broker, state, now, session_close)
        return

    ensure_no_holdover(broker)
    plan = entry_plan(broker, today, now, session_close)
    if plan is None:
        return

    broker.unpark_all()          # free the cash that was parked in SGOV
    order = broker.submit_market(plan["symbol"], plan["qty"], "BUY")
    log("entry order placed: %s %s x%d (%s)"
        % ("BUY", plan["symbol"], plan["qty"],
           getattr(order, "id", "?")))
    time.sleep(3)
    order = broker.order_fill(order.id)
    filled_qty = float(getattr(order, "filled_qty", 0) or 0)
    filled_avg = float(getattr(order, "filled_avg_price", 0) or 0)
    if filled_qty <= 0 or filled_avg <= 0:
        log("entry order NOT filled - cancelling and standing aside", "WARN")
        try:
            broker.trading.cancel_order_by_id(order_id=order.id)
        except Exception:
            pass
        return

    state = {"date": today.isoformat(),
             "side": plan["side"],
             "symbol": plan["symbol"],
             "strike": plan["strike"],
             "qty": filled_qty,
             "entry_premium": filled_avg,
             "entry_time": now.strftime("%H:%M:%S"),
             "underlying_price": plan["price"]}
    save_state(state)
    log("filled %s x%.0f @ $%.2f - state saved"
        % (plan["symbol"], filled_qty, filled_avg))


def run_manage(broker, today):
    state = load_state()
    if not state:
        log("no open state - nothing to manage")
        return
    if state.get("date") != today.isoformat():
        log("state is from %s - stale; clearing" % state.get("date"))
        clear_state("stale state from previous session")
        return
    session_close = broker.session_close_et(today)
    if session_close is None:
        clear_state("no session today")
        return
    action = manage_position(broker, state, now_et(), session_close)
    if action != "hold":
        clear_state(action)
        ensure_no_holdover(broker)


def run_status(broker, today):
    state = load_state()
    if not state:
        log("no open 0DTE state")
        return
    positions = broker.positions()
    held = positions.get(state["symbol"], 0)
    log("state: %s x%.0f @ $%.2f (entry %s) | held in account: %s"
        % (state["symbol"], state["qty"], state["entry_premium"],
           state["entry_time"], held))
    if held and held > 0:
        session_close = broker.session_close_et(today)
        live = broker.option_last(state["symbol"])
        if live is None:
            price = broker.spy_last(today) or state["underlying_price"]
            T_years = time_to_close_years(now_et(), session_close)
            sigma = realized_vol_annual(broker.spy_daily(today))
            live = bs_premium(state["side"], price,
                              state["strike"], T_years, sigma=sigma)
        pnl = (live - state["entry_premium"]) * state["qty"]
        log("est P&L: $%+.2f (%+.1f%%)" % (pnl,
            (live / state["entry_premium"] - 1) * 100 if
            state["entry_premium"] else 0))


def run_close(broker):
    ensure_no_holdover(broker)
    positions = broker.positions()
    for symbol, qty in positions.items():
        broker.close_position(symbol, qty)
    if load_state():
        clear_state("manual close")
    log("close sweep done")


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main():
    load_env()
    parser = argparse.ArgumentParser(
        description="SPY 0DTE Momentum paper trader (separate Alpaca "
                    "account)")
    parser.add_argument("--check", action="store_true",
                        help="verify connectivity + option support")
    parser.add_argument("--dry-run", action="store_true",
                        help="compute today's signal/plan, no orders")
    parser.add_argument("--plan", action="store_true",
                        help="live plan using account equity, no orders")
    parser.add_argument("--entry", action="store_true",
                        help="place today's entry order (10:00-10:06 ET)")
    parser.add_argument("--manage", action="store_true",
                        help="check stop/target/time-stop")
    parser.add_argument("--status", action="store_true",
                        help="print state + estimated P&L")
    parser.add_argument("--close", action="store_true",
                        help="force-close any open option position")
    parser.add_argument("--park", action="store_true",
                        help="park idle cash in SGOV (T-bill ETF) when no "
                             "0DTE position is open")
    parser.add_argument("--force", action="store_true",
                        help="bypass the 10:00 entry window check")
    args = parser.parse_args()

    paper = os.environ.get("ALPACA_0DTE_PAPER", "true").lower() != "false"
    broker = Alpaca0DTEBroker(paper=paper)
    log("connected to %s Alpaca 0DTE account" % ("paper" if paper else "live"))
    today = date.today()

    if args.check:
        run_check(broker, today)
    elif args.dry_run or args.plan:
        run_dry(broker, today)
    elif args.entry:
        run_entry(broker, today, force=args.force)
    elif args.manage:
        run_manage(broker, today)
    elif args.status:
        run_status(broker, today)
    elif args.close:
        run_close(broker)
    elif args.park:
        result = broker.park_uninvested()
        if result not in ("parked", "already_parked"):
            log("park skipped: %s" % result)
    else:
        parser.print_help()


if __name__ == "__main__":
    main()
