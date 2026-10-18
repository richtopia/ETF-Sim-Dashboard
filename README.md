# ETF Simulator & Macro-Financial Risk Dashboard

An interactive quantitative simulation platform and macroeconomic scoreboard. The project simulates concentrated, monthly-rebalanced ETF portfolios against global benchmarks and integrates a multi-factor **Consolidated Risk Score** to dynamically switch between Growth and Defensive equity regimes.

---

## 🚀 Quick Start

### 1. Installation
Install the required dependencies (pandas, numpy, yfinance, pyyaml, requests):
```bash
pip install -r requirements.txt
```

### 2. Update Data Pipelines
Always run the data pipelines in this order to compile the latest historical datasets:
```bash
# Step 1: Download FRED/YFinance data and compile the Macro Risk Scorecard
python generate_risk_kpi.py

# Step 2: Simulate all ETF strategies (reading from etf_definitions.yaml and caching prices)
python run_backtest.py
```
*Note: Both pipelines dynamically query Yahoo Finance and FRED up to **today's date** (the current system date) on execution.*

### 3. Launch Dashboard
Start a local web server to view the interface (highly recommended over opening raw HTML to avoid CORS fetch issues):
```bash
python -m http.server 8000
```
Open your browser and navigate to:
* **ETF Simulator:** [http://localhost:8000/dashboard/index.html](http://localhost:8000/dashboard/index.html)
* **Risk Scoreboard:** [http://localhost:8000/dashboard/risk_kpi.html](http://localhost:8000/dashboard/risk_kpi.html)
* **Strategy Definitions:** [http://localhost:8000/dashboard/definitions.html](http://localhost:8000/dashboard/definitions.html)

---

## 📁 Repository Structure

```
├── backtest_engine.py      # Core simulation math (portfolio accounting, selection logic, caching)
├── run_backtest.py         # CLI entry point to execute backtest simulations
├── generate_risk_kpi.py    # Fetches FRED/YFinance macro variables and outputs the Risk Scorecard
├── etf_definitions.yaml    # Config file defining selection criteria and universes for simulated ETFs
├── universes.py            # Static lists of universe constituents (S&P 500, MSCI EAFE, MSCI EM)
├── nbim/                   # NBIM mirror: archived fund holdings, verified ticker map, audit trail
├── requirements.txt        # Package requirements
├── cache/                  # Cached stock prices and dividends (created automatically on run)
└── dashboard/              # Dynamic frontend files
    ├── index.html          # ETF Backtesting Simulator UI
    ├── app.js              # Controller handling simulator plots, metrics tables, and rebalance logs
    ├── risk_kpi.html       # Macro Risk Scoreboard UI
    ├── risk_app.js         # Controller handling risk charts, date pickers, and NBER recessions
    ├── risk_styles.css     # Glassmorphism dark-theme layout css
    ├── definitions.html    # Strategy definitions glossary UI
    ├── results.json        # Output dataset from run_backtest.py (contains timeseries & holdings logs)
    └── risk_kpi.json       # Output dataset from generate_risk_kpi.py (contains normalized scores)
```

---

## 🛠️ Work Completed (2026 Upgrades)

### 1. Regime-Switching "Ultimate" Strategies
* Replaced the original, single *Ultimate Strategy* with three variants defined in `etf_definitions.yaml` (a 2004-2026 regime comparison showed the old macro triggers — yield-curve, VIX and 200-day SMA levels — were all beaten by price-based rules, so Ult-Yield, Ult-VIX, Ult-200SMA and Ult-RiskKPI were retired in favor of the two de-risking rules below):
  1. **`Ult-GoldenCross`:** Switches to 100% Defensive when the S&P 500's 50-day SMA falls below its 200-day SMA (death cross), else 100% Growth.
  2. **`Ult-VolTarget`:** Continuously scales exposure — Growth weight = min(1, 15% / SPY 20-day realized volatility) — so the portfolio targets 15% annualized volatility; the rest is held in the Defensive sleeve.
  3. **`Ult-Hybrid`:** Dynamically scales exposure (100% Growth, 50/50 Balanced, 100% Defensive) based on the Consolidated Risk Score and enforces a 200-day SMA emergency brake (100% Defensive if S&P 500 is in a bear market).
  4. **`Ult-Momentum10`:** Same regime logic and defensive sleeve as Ult-Hybrid, but the growth sleeve is the pure top-10 by trailing 12-month momentum (no market-cap sleeve) — isolating the momentum factor; highest Sharpe of the family (0.99).
* Enforced **Risk-On** parameters: Top 5 Momentum + Top 5 Market Cap stocks.
* Enforced **Risk-Off** (Defensive) parameters: Top 5 Low Volatility + Top 5 High Dividend Yield stocks.

### 2. Price integrity gate
Vendor history for thinner, mostly non-US listings is occasionally corrupt at
the source: `LIN.DE` (Linde AG) alternates between 0.02 and 305 within a single
April 2008 week - 126 separate moves beyond +/-100%, the largest +3,748,999% -
while the same company's US listing (`LIN`) is smooth. Left alone that alone
inflated a mirror's annualised return from 9.4% to 20.2%.

`sanitise_prices()` in `backtest_engine.py` now gates **every** strategy's price
data, on load and on download:

* a **structurally damaged** series is dropped - any non-finite return (a price
  hitting zero), any move beyond +/-10,000%, more than two impossible days, or
  more than ten moves beyond +/-100% *and* at least one impossible day;
* an otherwise sound series has the individual impossible day blanked to `NaN`,
  so the forward-fill carries the last good price and the position earns ~0 that
  day instead of a fictitious jump. A day counts as impossible if it moves
  beyond +/-300%, falls -90% or more, or carries a non-positive price - the
  vendor emits 0 and negative sentinels (`DP4B.HM` -20.39, `MRSK.VI` -509.84).
  One or two such days are repaired; three or more condemn the series;
* that repair is then **verified**, because blanking only works when the
  corruption is an isolated print. When it is instead a *level shift* - a stale
  or unadjusted segment - the forward-fill carries the old level into the next
  real observation and the same impossible move reappears one day later. `TDS`
  2005-05-16 is the canonical case: 0.5459 -> 22.2449 is +3,975%, and blanking
  it merely moves the +4,039% jump to the *following* day, leaving the net
  effect identical to doing nothing. The gate therefore simulates the
  forward-fill the engine applies next and drops any ticker that still shows an
  impossible move, instead of blanking a day and calling it repaired.

Both events are logged with the affected tickers. On the frame the pipeline
currently fetches (1,059 tickers) the 300% bar drops **2** tickers outright that
the old 1,000% bar kept, and blanks **1** further day; on the older 2,701-ticker
frame the same gate dropped 27 and repaired 7.

**The impossible bar is 300%**, tightened from 1,000% on the owner's call
after review card `t_a2651bfa` showed the tightening cost had never been
measured. The cost is **frame-dependent**, so a figure is meaningless without
its frame - an earlier note here claimed "300% drops all four" (true of one
frame) while the reviewer measured "far more" (true of another):

| frame | tickers | dropped at 1,000% | dropped at 300% | extra |
| :--- | ---: | ---: | ---: | --- |
| fetched by the current pipeline | 1,059 | 0 | 2 | `CGUD`, `GE.BA` |
| older frames incl. the retired Russell 2000 universe | ~2,960 | 27 | 52 | 25 |

Measured effect on the published numbers, by A/B on **one** price cache with
hash-verified engines (`dd923aab...` old, `94cf4330...` new): **only
`Mag 10 EEM` (5,088.1% -> 4,123.6%, -964.5pp) and `Mag 10 EEM Annual`
(3,163.1% -> 2,556.5%, -606.7pp) change.** The other ten strategies and all
seven benchmarks are unchanged to the decimal, and re-running on the previous
day's data reproduced the pre-change numbers exactly, so the delta is the gate
and not a data refresh. The +/-100% "extreme" class is unchanged, and the drop
policy is unchanged: a series is removed, never substituted.

`backtrader/_check_adjustments.py` now runs in the nightly pipeline and writes
`dashboard/adjustment_audit.json`, exiting non-zero when the worst deviation
breaches its tolerance. **Its coverage is a sample, not a clean bill of health:**
~105 names shared by the raw OHLC cache and the adjusted cache - about 18% of
that cache and roughly 4% of the ~1,060-name production universe - over a fixed
2020-2026 window. Widening it requires fetching raw OHLC and dividends for the
production frame, which is separate work.

### 3. Macro-Financial Risk Scoreboard
* Programmed `generate_risk_kpi.py` to fetch daily leading economic variables from FRED and Yahoo Finance:
  * **Sahm Rule Real-time recession indicator** (FRED: `SAHMREALTIME`, Weight: 15%)
  * **MOVE Index bond volatility** (Yahoo: `^MOVE`, Weight: 20%)
  * **Trend Momentum** (S&P 500 Index `^GSPC` vs. its 200-day SMA, Weight: 20%)
  * **Yield Curve Inversion** (FRED: `T10Y2Y`, Weight: 15%)
  * **Fed Funds Rate 12M Change** (FRED: `DFF`, Weight: 20%)
  * **Oil Price Shock** (FRED: `DCOILWTICO` positive-only increases, Weight: 10%)
* Created a dedicated dashboard to plot these series with NBER recession bands, dynamic monthly scaling, and an overlay of the actual S&P 500 Index on a secondary right-hand Y-axis.
* Added a dynamic metadata status bar showing the latest scores for each component as of the last trading day.

---

## 🇳🇴 NBIM — Norway's sovereign wealth fund

This project mirrors **Norges Bank Investment Management**, which manages
Norway's Government Pension Fund Global, as **two** strategies. Unlike every
other strategy here they are not rule-generated: the holdings *are the fund's
own published positions*, archived from its public reports back to 1998
(31 equity reports; semiannual since 2024, annual before).

**`NBIM_Equities`** - the equity book:

* **Weights** are the fund's reported position values, so the mirror reproduces
  NBIM's own relative positioning rather than an equal weighting.
* **Rebalancing** happens on the fund's reporting dates — not a calendar rule —
  applied with a 60-day publication lag, so the simulation never trades on
  figures the fund had not yet published.
* The source data contains **no ISIN and no ticker**, so every company name is
  resolved to a Yahoo Finance symbol and each mapping is verified against the
  fund's own disclosed ownership stake. A **US-listed line is preferred** where
  one exists, so the mirror approximates a portfolio an American could actually
  build - but only where the line is tradeable (median daily dollar volume over
  $1m) and reaches back before the backtest start. Method, coverage figures and
  the per-company audit trail are in **[`nbim/README.md`](nbim/README.md)**.
* **Scale:** the top 250 positions of each report - 63% of the fund's equity
  book for the most recent report.

**`NBIM_Bonds`** - the bond book, about 30% of the fund and the fund's real
de-risking sleeve. NBIM publishes it too, so its composition was measured
rather than guessed: **69% government and government-related** (US Treasury,
Japan, UK, Germany, France...), **27% corporate** (largely banks) and **7%
securitized**. Individual bonds have no price series, so the sleeve is emulated
with a single listed aggregate bond ETF, **`AGG`** - the only aggregate
bond fund whose history covers the whole 2004-start backtest. A three-fund
blend matched the sector split more precisely and was dropped as unnecessary
precision for a sleeve under 30% of the fund. See
**[`nbim/README.md`](nbim/README.md)** section 5 for the derivation and its
approximations.

* Unlisted real estate and renewable energy infrastructure (~2% of the fund)
  still cannot be simulated at all.

---

## 📊 Backtest Performance Summary (2004 – October 2026)

| Strategy | Total Return | Ann. Return | Max Drawdown | Sharpe Ratio | Primary Driver |
| :--- | :---: | :---: | :---: | :---: | :--- |
| **`Ult-GoldenCross`** | 184,969.7% | 39.1% | -35.2% | 1.33 | 50/200 SMA cross; the strongest of the regime-switching rules. |
| **`Ult-VolTarget`** | 91,699.8% | 34.9% | -45.1% | 1.18 | Continuous 15% vol scaling; smooth de-risking in stress. |
| **`Ult-Momentum10`** | 342,141.7% | 42.9% | -43.3% | 1.27 | Pure top-10 momentum growth sleeve (no market-cap sleeve), same risk-KPI regime logic as Ult-Hybrid. |
| **`Ult-Hybrid`** | 65,531.2% | 32.9% | -43.5% | 1.12 | Macro-score scaling + 200-day SMA emergency brake. |
| **`NBIM_Equities`** | 719.6% | 9.7% | -51.4% | 0.36 | **Sovereign wealth fund — equity book:** the fund's own published positions (top 250 per report = 63% of its equity book), rebalanced on its reporting dates. ⚠ Renormalising over a subset roughly doubles the concentration of the largest positions versus the real fund. |
| **`NBIM_Bonds`** | 90.8% | 2.9% | -18.4% | -0.23 | **Sovereign wealth fund — bond book** (about 30% of the fund and its de-risking sleeve), emulated with `AGG` alone - the only aggregate bond ETF whose history covers the 2004-start backtest. The fund's measured 69% government / 27% corporate / 7% securitized mix is a property of `AGG` itself, not a tilt applied on top of it. |
| *S&P 500 (SPY)* | 938.5% | 10.8% | -55.2% | 0.38 | Passive benchmark buy-and-hold. |

*Figures are the production run of 2026-10-18 with the 300% price-integrity bar
(`dashboard/results.json`, regenerated daily by the nightly pipeline). The dashboard is
always authoritative. Day-to-day data refreshes move the `Ult-*` numbers by a few per
cent, which is why this table is dated; the `Mag 10 EEM` rows are not listed here and
are the ones the 300% bar moved (see the residual section above).*

> ⚠ **`Ult-Momentum10-R2000` is retired from the dashboard.** Its universe is *today's*
> Russell 2000 membership, so the ~25% of small caps a year that were delisted or went bankrupt
> have no price history - a survivorship bias so large that the headline return is meaningless
> (it swung 17x when the price-integrity gate removed three corrupt tickers). The definition is
> kept commented out in `etf_definitions.yaml`, along with `universes_russell2000.py`, so it can
> be revisited.

---

## 🤖 Handoff Guide for Future Users and AI Agents

### 1. Adding a New ETF Strategy
To define a new ETF:
1. Open `etf_definitions.yaml`.
2. Append a new block under `etfs:`:
   ```yaml
     - name: "Ult-Custom"
       description: "Your description..."
       universe: "sp500" # Choose sp500, efa, or eem
       selection_rule: "ult_custom"
       n: 10
       weighting: "equal"
       rebalance_frequency: "monthly"
   ```
3. Open `backtest_engine.py`, scroll to `simulate_portfolio` (around line 550), and map your new `selection_rule` value:
   ```python
   elif selection_rule == "ult_custom":
       # Write a select_ult_custom helper function and assign new_tickers
       new_tickers = select_ult_custom(prices, shares, date, n)
   ```
4. If you want custom weights (like the `Ult-Hybrid` scaled allocation), return a dictionary mapping `ticker: weight` directly and assign it to `current_weights`.
5. Run `python run_backtest.py` to regenerate results. Open the simulator dashboard; the new ETF will automatically render in the checkboxes list and metrics table.

### 1b. Adding a *mirror* of an external portfolio (fixed weights)

A rule-based ETF picks names per rebalance. To replicate a real portfolio whose
positions are published (as `NBIM` does), keep the weights out of the selection
logic instead:

1. Archive the source data under `nbim/` and build a verified
   `ticker_map.json` (`nbim/fetch_holdings.py`, `nbim/build_ticker_map.py`).
2. Add a `select_*` that returns a plain `{ticker: weight}` dict, and pass the
   date -> weights schedule into `simulate_portfolio` through the
   `nbim_weights` argument (see `build_nbim_rebalances` in `backtest_engine.py`).
3. Set the ETF's `rebalance_frequency` to whatever drives that schedule.
4. Apply a **publication lag** so the simulation cannot use positions before
   they were disclosed, and document any coverage limitation.

### 2. Modifying Risk Weights
To change the weight configuration of the Consolidated Risk Score:
1. Open `generate_risk_kpi.py`, locate the **Compute Consolidated Risk Score** section (around line 125).
2. Adjust the decimal coefficients. Ensure they sum to exactly `1.0`:
   ```python
   df["Composite"] = (
       0.15 * df["I_Sahm"] +
       0.20 * df["I_MOVE"] + ...
   )
   ```
3. Update the text labels in the static HTML sidebar inside `dashboard/risk_kpi.html` (around line 85) to reflect the new weights on the UI.
4. Run `python generate_risk_kpi.py` to recompile.

### 3. API Guidelines
* **yfinance downloads:** Yahoo Finance is queried directly. Standard tickers like `^MOVE` (MOVE Index), `^GSPC` (S&P 500 Index), and individual company tickers are supported. To avoid MultiIndex header issues when downloading multiple tickers, retrieve columns individually or download single tickers as series.
* **FRED downloads:** Downloads are handled directly via FRED CSV endpoints using pandas. If you add indicators, query them via `https://fred.stlouisfed.org/graph/fredgraph.csv?id=YOUR_FRED_ID`.

### 4. Code Consistency
* **Preserve comment structure:** Keep the existing docstrings and `# ---` section separators intact.
* **JS Downsampling:** Daily backtest timeseries are too large for browser JSON memory. Ensure the python scripts downsample/format outputs cleanly, and `downsampleTimeseries` remains active in both JS files (`app.js` and `risk_app.js`) to prevent browser chart lag.

---

## 🎯 SPY 0DTE Momentum Paper Trader (High-Risk, Daily)

A second Alpaca **paper** account (`PA365A506689`, keys in `live/.env` under
`ALPACA_0DTE_*`) runs a high-risk 0DTE options strategy with daily trades:

| Parameter | Value |
| :--- | :--- |
| Underlying | SPY 0DTE options (most liquid chain) |
| Entry (ET) | 10:00–10:06, once per day |
| Signal | SPY above/below intraday VWAP (±0.1% band) **and** 10-min momentum in the same direction → buy ATM call/put |
| Trend filter | 20-day SMA of SPY: no calls below it, no puts above it |
| No signal | Stay in cash (no trade that day) |
| Sizing | 50% of account equity in option premium (contracts = floor(budget / premium × 100)) |
| Take profit | +100% of entry premium |
| Stop loss | -50% of entry premium |
| Time stop | 12:00 ET (or 20 min before an early close) — never held overnight |
| Idle cash | Parked in SGOV (0–3m T-bill ETF, ~3.6% yield) on no-signal days — Alpaca pays nothing on idle cash |
| Premium model | Black-Scholes (20-day realized vol, time-to-close); live Alpaca option bars when the subscription allows |

Parameters tuned via `live/optimize_0dte.py` (parameter sweep on the
120-day Alpaca IEX sample: base config was clearly negative, -$2.9k/PF 0.73;
the tuned band + time-stop + trend filter bring it to +$308/PF 1.10 with
a 1.4% max drawdown). SGOV carry on the ~45 idle days adds ~+$730, for
+1.0% total over the sample (max drawdown 1.0%). A second-instrument
test (`live/analyze_second_position.py`) rejected QQQ 0DTE: -$1.3k
standalone, and its 13 incremental trade days lost money in both halves.
Overridable in `live/.env` via `ALPACA_0DTE_BAND`, `ALPACA_0DTE_MOM_MIN`,
`ALPACA_0DTE_TIME_STOP`, `ALPACA_0DTE_TREND_FILTER`.

### Files
* `live/alpaca_0dte.py` — strategy engine + Alpaca wrapper (modes: `--check`, `--dry-run`, `--plan`, `--entry`, `--manage`, `--status`, `--close`).
* `live/run_0dte_if_due.py` — cron wrapper run every 5 min Mon-Fri; self-schedules entry/manage/time-stop.
* `live/backtest_0dte.py` — sanity backtest over the last ~7 calendar days of 1-min SPY bars (yfinance).
* `live/Dockerfile.0dte` + `live/entrypoint_0dte.sh` — second cron container (`spy-0dte-paper` in `live/docker-compose.paper.yml`).

### Run
```bash
python live/alpaca_0dte.py --check        # connectivity + option support
python live/alpaca_0dte.py --dry-run      # today's signal/plan, no orders
python live/backtest_0dte.py              # recent-data sanity backtest
# in production, the spy-0dte-paper container runs every 5 min Mon-Fri
docker compose -f live/docker-compose.paper.yml up -d
```

### ⚠️ Risk warning
This is a deliberately high-risk strategy: 0DTE options decay to zero daily,
the -50% stop on a 50% equity allocation can lose ~25% of the account in one
session, and realized P&L will be far more volatile than the Ult-Hybrid
monthly portfolio. It is for paper-trading demonstration only.

---

## 📧 Ult-Hybrid Email Notifications

A notification is generated whenever the Ult-Hybrid paper portfolio changes:
new/removed holdings, weight shifts, the risk composite crossing the 40/60
thresholds, or any risk component moving >= 15 points since the last email.

Email content (text + HTML in `live/logs/`):
1. Current holdings with quantities, weights and estimated values
2. The selection rule behind every holding (Momentum / Market Cap /
   Low Volatility / Dividend Yield, Growth or Defensive sleeve)
3. Changes vs the previous rebalance, highlighted (ADDED / REMOVED / weight)
4. Risk KPI breakdown: composite score, the 6 weighted components with
   latest values and 30-day moves, plus flagged significant changes

Flow (credentials are NEVER stored in the repo):
```bash
python live\ult_hybrid_email.py          # builds content; exit 2 = no change
python live\send_ult_hybrid_email.py     # sends via Gmail SMTP (smtplib)
# or one click:
live\run_email.bat
```

**Deployment:** the `ult-hybrid-paper` container on the NAS already runs
`live/run_monthly_if_due.py` daily at 08:30 ET via its cron. That wrapper
now builds the notification after every rebalance and sends it when
something changed — no image rebuild needed (all scripts are mounted at
`/app`, only the entrypoint is baked into the image). The Windows scheduled
task uses the same wrapper, so both hosts behave identically.

**Credentials:** Gmail requires an **App Password** (Google account >
Security > 2-Step Verification > App passwords). Unattended sending needs
it available at runtime, so it goes in `live/.env` (git-ignored, same
pattern as the Alpaca keys) as `EMAIL_APP_PASS=xxxx xxxx xxxx xxxx`.
Alternative for zero-storage: `live/send_ult_hybrid_email.ps1` prompts
interactively (Windows only) instead of reading `.env`.
