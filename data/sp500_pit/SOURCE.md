# Point-in-time S&P 500 membership data

Source: fja05680/sp500, https://github.com/fja05680/sp500 (copied from the earlier membership check in /workspace/etf-membership-check on 2026-12-30).

| File here | Original file | Use |
| :--- | :--- | :--- |
| sp500_historical_components.csv | S&P 500 Historical Components.csv | Full index membership on every date it changed, 1996-01-02 to 2026-12-21, using the ticker that traded on that day. Membership on date D is the last row with date <= D. |
| sp500_changes.csv | inputs/sp500_changes.csv | Every addition/removal with a reason. Rows with reason "rename" or "domicile" link a company's old and new tickers, so current Yahoo symbols can be traced back to the symbol that traded on D. |
| sp500_ticker_intervals.csv | S&P 500 Ticker Intervals.csv | Same history by ticker (reference only; not read by the engine). |
| former_members_with_prices.csv | derived | Former members (in the index at some point since 2002-11-27 but not on 2026-12-21) whose Yahoo Finance history covers their membership period and whose current Yahoo name matches the member company. Includes GICS sector (mapped from the Yahoo sector) and current shares outstanding. |

Why this dataset: the Wikipedia "Date added" column only describes today's constituents and misses removals, re-additions and renames. The fja05680 history records the ticker that traded on each day, includes companies that later left, and was rebuilt in December 2026 against S&P announcements, filings and volume data.

Limits:
- Yahoo Finance does not provide prices for most delisted or acquired former members (e.g. LEH, MER, BSC, SIVB, MON, CELG, AET, TWX). Of 574 tickers that were members at some point from 2002-11-27 to 2026-12-21 but were not members on 2026-12-21, 119 are included. The rest are missing, so some survivorship bias remains.
- Four former tickers with Yahoo data were excluded because the symbol now belongs to a different company: BBT (Beacon Financial, not BB&T), CCU (Compania Cervecerias Unidas, not Clear Channel), EP (Empire Petroleum, not El Paso) and PARA (Parabolic Technologies, not Paramount). BB&T and Paramount are still covered through their successor symbols TFC and SKYD.
- UA (Under Armour Class C) has Yahoo data only from 2016-03-23, so it cannot be selected before then.
- Sectors for former members come from Yahoo's sector labels mapped to GICS names, not from official GICS history.
