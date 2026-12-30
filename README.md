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
# The public-data strategy lineup is exploratory, not a verified historical dataset.
python run_backtest.py --allow-biased-data
```
The default minimum coverage is **95%** of the eligible universe on each selection date (both price and cap availability). The bundled Yahoo data is unlikely to pass for the 2004 start, because many historical constituents have disappeared. A failed build writes `dashboard/results.coverage.json` with its reason and leaves the previous result unchanged; the dashboard refuses to display it as a successful new run. To run a deliberately lower-coverage research scenario, pass an explicit `--min-coverage 0.55` (example only; read the manifest before interpreting results). Missing required inputs and unpriced held positions still abort. This is not a recommendation to lower the threshold.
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
  3. **`Ult-Yield`:** Checks weekly with 50/40 hysteresis on the post-inversion curve re-steepening score (`curve_resteepening` from `dashboard/risk_kpi.json`).
  4. **`Ult-VIX`:** Checks weekly with 25/20 VIX hysteresis (enter defensive $> 25$, exit $< 20$).
  5. **`Grok`:** Fixed-upfront strategy that does not use market cap (so current shares outstanding cannot distort it). Monthly S&P 500 equity sleeve (eligible: $\ge 252$d history, $> 200$-SMA, $+6$M return; ranked by `12-1M return / 126d vol`; top 10, max 2/GICS sector, 63d inv-vol, 15% cap) + weekly 16% vol target (no leverage, buffer to T-bills) + 3-tier Risk-KPI scaling (40/55 with 5-pt exit hysteresis) + 2-slot defensive sleeve (50% Bravos Gold/Cash + 50% `IEF` trend/momentum vs T-bills).
* **Risk-On (Growth) sleeve (all 4 `Ult-*`):** Refreshed monthly — Top 5 Momentum (capped at **max 2 stocks per GICS sector**) + Top 5 Market Cap, weighted by **trailing 63-day inverse volatility** with a **20% single-name cap**.
* **Risk-Off (Defensive) sleeve (all 4 `Ult-*`):** **Bravos Macro+Trend Gold/Cash mix** (`GLD` / 3M T-bill `DTB3`), refreshed weekly while defensive.

### 2. Macro-Financial Risk Scoreboard
* `generate_risk_kpi.py` computes the **v1 + PMI** Consolidated Risk Score on NYSE trading days, with estimated publication lags applied. Default FRED downloads contain revised history; the optional initial-release input below uses actual release dates instead:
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

## Backtest accuracy and historical inputs

The previous 2004–2026 performance table was removed: it was produced before these corrections and is **not independently validated**. Do not use those figures for strategy selection. Rebuild against sufficient historical data.

### Corrected calculations

- **Calendar / coverage:** verify SPY against the NYSE calendar, the required signal and benchmark histories, holdings and market-cap coverage. A valid result contains a per-rebalance coverage manifest; failed runs publish no new metrics. Start/end are inclusive completed US sessions; the first signal is the first session in the selected range, even mid-month. Warm-up is only for indicators.
- **Execution / fees:** generate targets at the close and execute at the next session's close. Existing positions earn returns before trades. Dollar weights drift naturally. Transaction fees are 10 bps per dollar actually bought or sold (including the initial purchase, excluding cash transfers); solve against NAV after commission. Infeasible single-name caps leave residual cash instead of violating the cap.
- **Missing securities:** missing held returns stop the build instead of silently becoming zero. For external data, explicit delisting returns mark the recovery and transfer proceeds to cash. Missing quote or unknown recovery is not a license to sell at a stale price.
- **Market caps:** rank by point-in-time USD capitalization where supplied; an explicitly exploratory current-shares proxy uses split-adjusted Close, not dividend-adjusted prices. Grouped share classes are aggregated only if priced and eligible. Current shares are not historical shares.
- **International:** local equity marks are converted into USD using dated prior-session FX (GBp and ZAc divided by 100). Carry local prices on scheduled foreign market closures only and postpone trades until affected markets are open. This is an end-of-day USD valuation approximation, not intraday execution; ADR ratios and grouped foreign classes require accurate cap data.
- **Benchmarks / metrics:** each ETF begins with $10,000 in the selected window, never before known inception. No benchmark gaps are silently filled. Python and dashboard use the same daily DTB3 excess-return Sharpe; selected-period drawdown and normalization use actual daily observations. The table reports each series' true period; comparisons should use common dates. Heatmap comparisons use overlapping returns and daily excess-return regression for beta/annualized Jensen alpha.
- **Caching:** price cache is per-symbol and exact range (no fake fills or all-empty symbols). A failed provider batch remains missing; retries reuse successful symbols. `--no-cache` bypasses price, current-share and IEF caches.

### Use point-in-time data rather than estimates

The free Yahoo/Wikipedia sources do **not** supply a complete historical universe, delisting recoveries, contemporaneous capitalization or historical sector classifications. The latest-value FRED download does not supply the historical vintages (use ALFRED instead). The default lineup deliberately requires `--allow-biased-data` to acknowledge exploratory inputs; a data coverage pass is not a certification of an investable historical strategy. Taxes, realistic foreign market slippage, and gold-futures rolling costs remain unmodeled.

You can supply your own historical data under a directory outside the repository:

| File | Required schema |
| --- | --- |
| `adjusted_close.csv` | Wide date-indexed daily total-return marks, columns = stable provider ticker IDs, native price units; include SPY, required benchmarks/signals and FX pairs (see `backtest_validation.FX`). |
| `close.csv` | Same dates/columns, split-adjusted closes, not dividend-adjusted. |
| `membership.csv` | `date,universe,ticker,sector` — full membership snapshots as known on each change date (including removed/delisted names; universe = sp500, efa, eem). No modern symbol reuse; map to stable price identifiers. |
| `market_caps.csv` | `available_date,ticker,market_cap_usd` — historical share-class capitalization actually available by that date, in USD. Maximum carry 7 calendar days. |
| `delistings.csv` (optional) | `date,ticker,total_return` — final cash-equivalent recovery vs previous US mark, decimal return (-1 = total loss). One event per stable security identifier. |

Prices must include at least 400 calendar days of warm-up before the requested window; the actual backtest must also have DTB3, the defensive sleeve and required regime data. Use the same stable ticker identifiers consistently. Foreign symbols use the recognized native market suffixes, and FX pairs use the specified Yahoo-style units; market caps supplied directly in USD are not converted again.

### Import ALFRED first-release macro history

Get your own free [FRED API key](https://fred.stlouisfed.org/docs/api/api_key.html) and keep it outside the repository. The importer reads the `FRED_API_KEY` environment variable, not a command-line argument or configuration file. On Bash, the following enters the key without recording it in your command history:

```bash
read -rsp "FRED API key: " FRED_API_KEY; echo
export FRED_API_KEY
python import_alfred.py
unset FRED_API_KEY
```

The default output is `cache/alfred_first_releases/`, excluded from Git. The importer retrieves all 11 required series (BAA10Y, NFCI, T10Y2Y, SAHMREALTIME, DFF, GACDFSA066MSFRBPHI, GACDISA066MSFRBNY, CFNAI, DGS2, DFII10 and DTB3) using the official [FRED observations API, output type 4](https://fred.stlouisfed.org/docs/api/fred/series_observations.html). It requests initial releases from the earliest available real-time period and preserves the row's recorded ALFRED availability date. An API or parsing failure is an error, not permission to substitute revised values; the previous completed snapshot remains unchanged if a download fails.

Each CSV has `observation_date,available_date,value`. A checksum manifest records request bounds, archived and usable date coverage, missing observations and collapsed/late backfills. Late archive additions are never treated as if available on their earlier observation dates. You can verify the import later without a key:

```bash
python import_alfred.py --check-only
# Optional: reproduce a historical cutoff, with enough observation warmup
# python import_alfred.py --observation-start 2000-01-01 --as-of 2024-12-31
```

Run the risk generator with this corpus. Use an explicit evaluation start if the early archived releases cannot support all signal warmup periods; do not assume that 2004 is valid merely because the observation dates go back that far. A series may have been introduced much later, or ALFRED may lack early release dates. On a missing required signal, the generator reports the missing dates and (if available) suggests a continuous suffix for those signals; the defensive inputs must also pass. The manifest's availability cutoff constrains the evaluation end. Set the output to an ignored cache file to keep the existing dashboard risk scores unchanged until the new run is verified.

```bash
# Example dates only; use the import's coverage and generator validation.
python generate_risk_kpi.py --fred-first-releases cache/alfred_first_releases \
    --eval-start 2019-01-01 --output cache/risk_kpi_alfred.json
python run_backtest.py --market-data-dir /path/to/historical-data --allow-biased-data --min-coverage 1 \
    --start 2019-01-02 --risk-kpi-file cache/risk_kpi_alfred.json
# Or use only the historical capitalization file with the Yahoo price workflow:
python run_backtest.py --market-caps /path/to/market_caps.csv --allow-biased-data
```

ALFRED uses actual release dates where known; some dates represent when the data were first archived rather than their original release. The generator uses the day after recorded availability (conservative for after-close releases) and freezes first values. It does **not** simulate later revisions that were genuinely available to market participants. The first-release path therefore represents a conservative, explicitly defined strategy variant rather than a reconstruction of a real-time revision-aware model. A manually supplied directory with the same CSV files is still supported, but its provenance is not manifest-verified.

Never commit an API key, raw vendor history or generated dashboard datasets. Review data-source licensing before redistribution.

The explicit research flag remains appropriate even with supplied data because the full lineup retains a modeled historical gold/cash sleeve and cannot certify the provenance of external data. For a market-cap-only config with a complete supplied historic universe no research flag is needed. `--risk-kpi-file` accepts a supplied compatible risk JSON as an alternative to generating it.

### Regression tests

```bash
python -m unittest discover -s tests -v
node tests/test_dashboard.js
```

The deterministic tests verify next-close execution, drift, fees, delisting loss/recovery, foreign units/holidays, cap data as-of, first-release vintage import/pagination, missing or late vintages, corrupted snapshots, CLI integration, benchmark availability, missing data rejection, all eight strategies and six benchmarks through the CLI, and JavaScript metrics. Synthetic fixtures test the arithmetic rather than claim historical returns.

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
5. Run `python run_backtest.py --allow-biased-data` to regenerate results. Open the simulator dashboard; the new ETF will automatically render in the checkboxes list and metrics table.

### 2. Modifying the Risk Model
The Consolidated Risk Score is no longer a fixed weighted sum. Its pillar definitions live in `build()` in `generate_risk_kpi.py`, and the defensive-sleeve rules live in `build_defensive_sleeve()`. The weekly 50/40 hysteresis and sleeve execution live in `simulate_ult_weekly()` in `backtest_engine.py`.
1. Change the model code.
2. Update the descriptions in `dashboard/risk_kpi.html`, `dashboard/definitions.html`, `dashboard/risk_app.js` and this README.
3. Run `python generate_risk_kpi.py`, then `python run_backtest.py --allow-biased-data`.

### 3. API Guidelines
* **yfinance downloads:** Yahoo Finance is queried directly. Standard tickers like `^MOVE` (MOVE Index), `^GSPC` (S&P 500 Index), and individual company tickers are supported. To avoid MultiIndex header issues when downloading multiple tickers, retrieve columns individually or download single tickers as series.
* **FRED downloads:** Downloads are handled directly via FRED CSV endpoints using pandas. If you add indicators, query them via `https://fred.stlouisfed.org/graph/fredgraph.csv?id=YOUR_FRED_ID`.

### 4. Code Consistency
* **Preserve comment structure:** Keep the existing docstrings and `# ---` section separators intact.
* **JS Downsampling:** Daily backtest timeseries are too large for browser JSON memory. Ensure the python scripts downsample/format outputs cleanly, and `downsampleTimeseries` remains active in both JS files (`app.js` and `risk_app.js`) to prevent browser chart lag.
