# ETF Simulator & Macro-Financial Risk Dashboard

An interactive quantitative simulation platform and macroeconomic scoreboard. The project simulates concentrated, monthly-rebalanced ETF portfolios against global benchmarks and integrates a multi-factor **Consolidated Risk Score** (the v1 + PMI two-pillar model) to dynamically switch between a Growth equity regime and a defensive Gold/Cash sleeve.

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
├── sp500_membership.py     # Point-in-time S&P 500 membership lookup
├── data/sp500_pit/         # Historical S&P 500 membership data (fja05680/sp500) and former-member list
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
* Lineup of **8 distinct strategies** defined in `etf_definitions.yaml` (3 monthly Market-Cap sleeves: `MAG 10`, `Mag 10 EAFE`, `Mag 10 EEM`; 4 weekly regime-switching `Ult-*` variants; and **`Grok`**):
  1. **`Ult-RiskKPI`:** Checks the v1 + PMI Consolidated Risk Score weekly (last US trading day of each week) with 50/40 hysteresis (enter defensive $\ge 50$, exit $< 40$).
  2. **`Ult-200SMA`:** Checks weekly whether `SPY` closes below its 200-day Simple Moving Average.
  3. **`Ult-Yield`:** Checks weekly with 50/40 hysteresis on the zero-lookahead post-inversion curve re-steepening score (`curve_resteepening` from `dashboard/risk_kpi.json`).
  4. **`Ult-VIX`:** Checks weekly with 25/20 VIX hysteresis (enter defensive $> 25$, exit $< 20$).
  5. **`Grok`:** Fixed-upfront strategy that does not use market cap (so current shares outstanding cannot distort it). Monthly S&P 500 equity sleeve (eligible: $\ge 252$d history, $> 200$-SMA, $+6$M return; ranked by `12-1M return / 126d vol`; top 10, max 2/GICS sector, 63d inv-vol, 15% cap) + weekly 16% vol target (no leverage, buffer to T-bills) + 3-tier Risk-KPI scaling (40/55 with 5-pt exit hysteresis) + 2-slot defensive sleeve (50% Bravos Gold/Cash + 50% `IEF` trend/momentum vs T-bills).
* **Risk-On (Growth) sleeve (all 4 `Ult-*`):** Refreshed monthly — Top 5 Momentum (capped at **max 2 stocks per GICS sector**) + Top 5 Market Cap, weighted by **trailing 63-day inverse volatility** with a **20% single-name cap**.
* **Risk-Off (Defensive) sleeve (all 4 `Ult-*`):** **Bravos Macro+Trend Gold/Cash mix** (`GLD` / 3M T-bill `DTB3`), refreshed weekly while defensive.

### 2. Macro-Financial Risk Scoreboard
* `generate_risk_kpi.py` computes the **v1 + PMI** Consolidated Risk Score on NYSE trading days, with publication lags applied and no lookahead:
  * **Composite** = max(0.5 × Market Stress + 0.5 × Macro, mean(Trend, Volatility)). The second term is a fast Trend/Volatility override.
  * **Market Stress** (fast pillar) = mean(Trend, Volatility, Credit [BAA10Y], Financial Conditions [NFCI]).
  * **Macro** (slow pillar) = mean(T10Y2Y re-steepening after inversion, Sahm Rule [publication-lagged], Fed tightening, PMI rollover from the Philly Fed, Empire State and CFNAI surveys).
  * Each input is scored 0–100 by its expanding percentile versus its own past, keeping only the upper half.
* It also computes the **Bravos Macro+Trend defensive sleeve** and stores it under `defensive_sleeve` in `dashboard/risk_kpi.json` (`gold_weight`, `cash_weight`, `macro_gate`, `trend_gate`, `dtb3_rate`, `gld_price`, plus the native gold-price and DTB3 series the backtest uses):
  * **Macro gate:** PMI rollover ≥ 50 OR 63-day change in `DGS2` < 0 OR 63-day change in `DFII10` < 0.
  * **Trend gate:** gold price > its 100-trading-day SMA. Gold is `GLD`, with `GC=F` spliced in before GLD's 2004-11-18 inception.
  * **Sizing:** 100% Gold if both gates are true; 50% Gold / 50% T-bill cash (`DTB3`) if only the macro gate is true; otherwise 100% T-bill cash.
* `backtest_engine.py` reads the scores and the sleeve straight from `dashboard/risk_kpi.json` (no extra downloads) and fails loudly if the file or the sleeve section is missing or invalid.
* The dedicated dashboard plots these series with NBER recession bands, dynamic monthly scaling, and an overlay of the S&P 500 Index on a secondary right-hand Y-axis, plus a status bar with the latest scores and the current sleeve mix.

---

## 📊 Backtest Performance Summary (2004-01-01 – 2026-12-24)

From `run_backtest.py` output (`dashboard/results.json`). Engine settings: **point-in-time S&P 500 membership** (today's 503 constituents plus 119 former members with Yahoo Finance price history; on each selection date only stocks that were index members that day are eligible), **US equity trading-day calendar** (`SPY` dates, zero weekend rows), **US equity trading-day calendar** (`SPY` dates, zero weekend rows), **natural weight drift** between rebalances, **earn-before-trade rebalance-day accounting**, **10 bps one-way transaction cost** on actual drifted turnover, **daily FRED `DTB3` risk-free rate** for Sharpe, **forward-fill only** (no `.bfill()` lookahead), and **unadjusted Close** for dividend yield. All 4 `Ult-*` strategies use **sector-capped momentum (max 2/GICS sector)**, **63-day inverse-volatility weighting (20% cap)**, weekly regime checks, and the **Bravos Macro+Trend Gold/Cash** defensive sleeve.

**Point-in-time membership (2026-12-30):** S&P 500 strategies previously picked from today's constituent list across the whole 2004–2026 backtest, which let stocks be selected before they joined the index. Selection now uses the historical membership from [fja05680/sp500](https://github.com/fja05680/sp500) (`data/sp500_pit/`, see `SOURCE.md`): on each selection date, only tickers that were S&P 500 members on that date can be picked. Companies that later renamed (e.g. `FB` → `META`) are traced back to the ticker that traded on that date. 119 former members that later left the index are included because Yahoo Finance still has their price history; most are companies that left the index but still trade.

*Remaining caveats:*
* **Missing former members:** Yahoo Finance does not provide prices for most delisted or acquired former members (e.g. Lehman, Merrill Lynch, Bear Stearns, SVB, Monsanto, Celgene, Aetna). Of 574 tickers that were members at some point from late 2002 to 2026-12-21 but were not members at the end, 119 are included, so some survivorship bias remains.
* **Shares outstanding:** market-cap ranking (`MAG 10` and the market-cap half of the `Ult-*` growth sleeves) uses current shares outstanding × historical price, which can distort post-merger/restructured tickers such as `SKYD`. `Grok` does not use market cap.
* **Sectors:** sector caps use today's GICS sectors for current members, and Yahoo sector labels mapped to GICS for former members.
* **Taxes:** results exclude taxes.
* **EAFE/EEM:** `Mag 10 EAFE` and `Mag 10 EEM` still use curated lists of today's largest holdings.

| Strategy | Total Return | Ann. Return | Max Drawdown | Sharpe Ratio | Volatility | Primary Driver |
| :--- | :---: | :---: | :---: | :---: | :---: | :--- |
| **`Mag 10 EEM`** | **3,288.3%** | **16.57%** | **-55.5%** | **0.69** | **23.5%** | Top 10 Emerging Markets by market cap, equal weighted (monthly). #1 CAGR; tied #1 Sharpe. |
| **`Ult-RiskKPI`** | 1,837.7% | 13.77% | -31.8% | 0.69 | 18.8% | Weekly 50/40 v1 + PMI Risk Score; Bravos Gold/Cash sleeve. Tied #1 Sharpe. |
| **`Ult-200SMA`** | 1,310.3% | 12.21% | -29.5% | 0.62 | 18.7% | Weekly `SPY < 200-SMA` switch; Bravos Gold/Cash sleeve. |
| **`Ult-Yield`** | 993.2% | 10.97% | -51.5% | 0.51 | 21.4% | Weekly 50/40 post-inversion curve re-steepening; Bravos Gold/Cash sleeve. |
| **`MAG 10`** | 838.7% | 10.24% | -68.4% | 0.48 | 21.2% | Top 10 S&P 500 by market cap, equal weighted (monthly). |
| **`Ult-VIX`** | 634.0% | 9.06% | -51.7% | 0.46 | 18.6% | Weekly 25/20 VIX hysteresis; Bravos Gold/Cash sleeve. |
| **`Grok`** | **582.9%** | **8.72%** | **-24.3%** | **0.54** | **14.1%** | Risk-adj. momentum (15% cap, inv-vol) + 16% vol target + 3-tier Risk-KPI + Gold/IEF/Cash. Shallowest Max DD & lowest vol in lineup; CAGR below `SPY`. |
| **`Mag 10 EAFE`** | 391.2% | 7.17% | -33.9% | 0.40 | 16.3% | Top 10 Developed ex-US (EAFE) by market cap, equal weighted (monthly). |
| *S&P 500 (SPY)* | 910.9% | 10.59% | -55.2% | 0.54 | 18.6% | Passive benchmark buy-and-hold. |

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
4. For weekly regime-switching strategies with the Bravos Gold/Cash sleeve and inverse-volatility growth weighting, add a trigger branch in `simulate_ult_weekly()` in `backtest_engine.py`.
5. Run `python run_backtest.py` to regenerate results. Open the simulator dashboard; the new ETF will automatically render in the checkboxes list and metrics table.

### 2. Modifying the Risk Model
The Consolidated Risk Score is no longer a fixed weighted sum. Its pillar definitions live in `build()` in `generate_risk_kpi.py`, and the defensive-sleeve rules live in `build_defensive_sleeve()`. The weekly 50/40 hysteresis and sleeve execution live in `simulate_ult_weekly()` in `backtest_engine.py`.
1. Change the model code.
2. Update the descriptions in `dashboard/risk_kpi.html`, `dashboard/definitions.html`, `dashboard/risk_app.js` and this README.
3. Run `python generate_risk_kpi.py`, then `python run_backtest.py`.

### 3. API Guidelines
* **yfinance downloads:** Yahoo Finance is queried directly. Standard tickers like `^MOVE` (MOVE Index), `^GSPC` (S&P 500 Index), and individual company tickers are supported. To avoid MultiIndex header issues when downloading multiple tickers, retrieve columns individually or download single tickers as series.
* **FRED downloads:** Downloads are handled directly via FRED CSV endpoints using pandas. If you add indicators, query them via `https://fred.stlouisfed.org/graph/fredgraph.csv?id=YOUR_FRED_ID`.

### 4. Code Consistency
* **Preserve comment structure:** Keep the existing docstrings and `# ---` section separators intact.
* **JS Downsampling:** Daily backtest timeseries are too large for browser JSON memory. Ensure the python scripts downsample/format outputs cleanly, and `downsampleTimeseries` remains active in both JS files (`app.js` and `risk_app.js`) to prevent browser chart lag.
