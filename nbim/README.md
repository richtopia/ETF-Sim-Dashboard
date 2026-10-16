# NBIM — Norway's sovereign wealth fund, mirrored

`NBIM` in the simulator reproduces the **equity portfolio of Norges Bank
Investment Management**, which manages Norway's Government Pension Fund Global
(the "oil fund"). Every other strategy in this project generates its holdings
from a rule (top-10 by market cap, momentum, regime switching...). NBIM is
different: its holdings *are the fund's own published positions*.

## 1. Source data

The fund publishes its complete holdings twice a year (annually up to 2023),
back to its first investment in 1998. There is a public CSV/XLSX endpoint:

```
https://www.nbim.no/api/investments/v2/report/?assetType=eq&date=YYYY-MM-DD&fileType=csv
```

The export is UTF-16, semicolon separated, and carries:

| column | meaning |
| :--- | :--- |
| Region / Country | issuer location |
| Name | company name |
| Industry | sector |
| Market Value(NOK) / (USD) | **the fund's position value** (not the company's size) |
| Voting / Ownership | the fund's share of votes / of the company |
| Incorporation Country | country of incorporation |

`nbim/fetch_holdings.py` probes every plausible report date, normalises each
file to UTF-8 CSV under `nbim/cache/holdings/` and writes `holdings_index.json`.
The archive currently holds 31 reports from 1998-12-31 to 2026-06-30,
spanning 2,085 → 9,338 positions.

## 2. The ticker problem

**The source data contains no ISIN and no ticker** — only a company name and a
country, e.g. `Banco Santander SA` / `Spain`. To backtest a position you need a
price series, so every name has to be resolved to a Yahoo Finance symbol. This
is the hard part of the mirror and the main source of error, because:

* Yahoo's search returns secondary "mirror" listings (`.SG`, `.MU`, `.HA`,
  `.XD`, `.BA`, `.NE`...) and sometimes prefers them over the home exchange;
* name search fails on `&`, on the `/The` suffix, and on historical names;
* companies get renamed or absorbed (`Bpamoco` → `BP`, `Glaxo Wellcome` → `GSK`,
  `Total Fina Elf` → `TTE`, `Mannesmann` → `VOD`), so a 1998 report cannot be
  matched by searching for the modern name.

`nbim/build_ticker_map.py` handles this with three stages:

1. **Search + rank.** Several query variants per name (raw, without `/The`,
   legal-suffix stripped). Candidates are scored on name similarity plus a
   country-aware exchange preference: for a US company a bare symbol is rewarded
   and any foreign suffix penalised; for a Spanish company `.MC` is rewarded and
   mirror listings are penalised.
2. **Verify.** This is what makes the map trustworthy. NBIM publishes its
   ownership stake, so the company's market cap is implied by the fund's own
   numbers:

   ```
   implied_company_cap_usd = market_value_usd / (ownership_pct / 100)
   ```

   A correct symbol has a live market cap close to that value and a wrong
   company is normally off by orders of magnitude — this is what catches
   `General Electric → POR` (Portland General Electric, ratio 0.01) or
   `GlaxoSmithKline → GLAXO.NS` (Indian GSK Pharma, ratio 0.04).

   Two details matter: the check uses the company's **most recent** appearance
   in the archive (comparing a 2000-era peak value against a 2026 market cap
   produces meaningless ratios for long-lived names), and when the best-scoring
   candidate fails, the runner-up candidates are tried — so the validator
   *selects* the ticker rather than merely rejecting it. Accepted matches must
   fall inside a 0.5–2.0 ratio band.
3. **Curate.** `ticker_overrides.json` pins tickers for names that search and
   validation cannot settle — the renamed/merged historical companies and the
   large caps where search only finds a mirror listing (`Banco Santander`,
   `Iberdrola`, `ING`, `LVMH`, `Nestlé`...).

Every decision is written to **`nbim/ticker_review.csv`**, one row per company
with the chosen symbol, the ratio and the rejected alternatives, so the mapping
can be audited by hand.

## 3. Portfolio construction

* The mirror holds the **largest `n` positions of each report** (`n: 250` in
  `etf_definitions.yaml`), measured by the fund's own position value.
* Weights are the fund's **reported market values**, renormalised across the
  positions we can actually price — so the mirror reproduces NBIM's *relative*
  positioning rather than an equal weighting.
* The portfolio rebalances on **NBIM's reporting dates**, not a calendar rule.
* **Publication lag:** the annual report appears in late February and the
  half-year report in August, so positions are public roughly 60 days after the
  period end. Weights are applied 60 days after the snapshot date
  (`NBIM_PUBLICATION_LAG_DAYS`) so the simulation never trades on figures the
  fund had not yet published.

## 4. Coverage

Measured against the most recent report (2026-06-30):

| quantity | value |
| :--- | ---: |
| the fund's equity book | $1,661bn across 7,077 companies |
| the mirror (top-250 positions) | $1,046bn — **63.0% of the book** |
| of the 250, resolved to a ticker | 250 (100%) |

Across the whole archive the resolver maps **1064 of 1452** distinct
company names that appear in any report's top 250 — 779 distinct
tickers. Weighted by the fund's own position values:

| verdict | share of mirrored value |
| :--- | ---: |
| **verified** — market cap matches the fund's disclosed stake | **84.8%** |
| unverifiable — only appears in reports older than 2 years | 11.2% |
| unresolved — delisted, renamed, or sanctioned | 4.1% |
| failed validation | 0.0% |

The unverifiable bucket is mostly companies that dropped out of the top 250
years ago (`Facebook Inc`, `Daimler AG`, `Tesco PLC`), so there is no live report
to check against; those were hand-checked where they carry weight. The per-company
audit trail — chosen symbol, ratio, rejected alternatives — is in
`ticker_review.csv`.

## 5. Known limitations

* **Equities only.** Fixed income, unlisted real estate and renewable energy
  infrastructure are about 30% of the fund. The engine simulates equity price
  series only, and none of those asset classes have a tradeable price history,
  so they are excluded rather than approximated.
* **Concentration is amplified.** The real fund holds ~7,000 companies, so its
  largest position is under 4% of the book. A 250-name mirror holds the same
  *relative* weights but they are renormalised over the subset, so its top
  holding is roughly double the fund's. Expect a higher tracking error against
  the real fund than the holding count suggests.
* **Survivorship / rename bias.** Positions are resolved to symbols that exist
  *today*. Companies that were delisted, nationalised or absorbed map to the
  surviving acquirer or drop out entirely, which flatters early-period returns
  — the same caveat the README already records for `Ult-Momentum10-R2000`.
* **Currency.** The fund reports in NOK and invests unhedged; this mirror is
  priced in USD like every other strategy in the simulator. Relative exposure is
  preserved, the currency basket is not.
* **Unresolved names are dropped**, not guessed, and the remaining weights are
  renormalised.

## 6. Refreshing

```bash
python nbim/fetch_holdings.py          # archive any newly published reports
python nbim/build_ticker_map.py --top 250
python run_backtest.py                 # regenerates dashboard/results.json
```

`build_ticker_map.py` caches resolutions (`nbim/cache/resolve_cache.json`) and
market caps (`nbim/cache/cap_cache.json`), so re-runs only look up what is new.
To mirror more of the fund, raise `n` in `etf_definitions.yaml` and pass the
same value to `--top`.

## 7. Files

| path | committed | purpose |
| :--- | :--- | :--- |
| `fetch_holdings.py` | yes | download + normalise NBIM reports |
| `build_ticker_map.py` | yes | resolve and verify company names → tickers |
| `ticker_overrides.json` | yes | curated tickers for names search cannot settle |
| `ticker_map.json` | yes | the resolved map the backtest consumes |
| `ticker_review.csv` | yes | audit trail: verdict + ratio for every name |
| `holdings_index.json` | yes | which reports exist and how big they are |
| `cache/holdings/` | no | normalised snapshots (re-fetchable) |
| `cache/*.json` | no | resolver/cap/fx caches |
