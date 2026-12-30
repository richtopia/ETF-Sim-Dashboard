"""
Point-in-time S&P 500 membership.

Source: fja05680/sp500 (https://github.com/fja05680/sp500), files
  - "S&P 500 Historical Components.csv" -> data/sp500_pit/sp500_historical_components.csv
  - inputs/sp500_changes.csv           -> data/sp500_pit/sp500_changes.csv
  - "S&P 500 Ticker Intervals.csv"     -> data/sp500_pit/sp500_ticker_intervals.csv
The historical file lists, for every date on which membership changed, every member under the
ticker that traded on that day. Membership on date D is the row with the last date <= D, so the
lookup never uses information from after D.

Price columns in the engine are Yahoo Finance symbols. For companies that are still in the index,
Yahoo files the whole history under the current symbol (e.g. META carries the FB history), so a
current symbol is mapped backwards through recorded ticker renames to the symbol that traded on D.
Former members are separate columns under their historical ticker; they are eligible only on dates
when that ticker was in the index.
"""

import bisect
import logging
from pathlib import Path

import pandas as pd

logger = logging.getLogger(__name__)

DATA_DIR = Path(__file__).parent / "data" / "sp500_pit"
HISTORICAL_FILE = DATA_DIR / "sp500_historical_components.csv"
CHANGES_FILE = DATA_DIR / "sp500_changes.csv"
FORMER_FILE = DATA_DIR / "former_members_with_prices.csv"


def norm(t) -> str:
    return str(t).strip().replace(".", "-")


class SP500Membership:
    def __init__(self, current_tickers: list[str]):
        for f in (HISTORICAL_FILE, CHANGES_FILE):
            if not f.exists():
                raise RuntimeError(f"Point-in-time S&P 500 membership file missing: {f}")
        h = pd.read_csv(HISTORICAL_FILE)
        self._dates = pd.to_datetime(h["date"]).tolist()
        self._snaps = [frozenset(norm(t) for t in str(x).split(",")) for x in h["tickers"]]

        c = pd.read_csv(CHANGES_FILE)
        rv = c[(c["action"] == "add") & c["reason"].isin(["rename", "domicile"]) & c["related"].notna()].copy()
        rv["date"] = pd.to_datetime(rv["date"])
        rv = rv.sort_values("date", ascending=False, kind="stable")
        # (date, new ticker, old ticker), newest first
        self._renames = [(r.date, norm(r.ticker), norm(r.related)) for r in rv.itertuples()]

        self.current = [norm(t) for t in current_tickers]
        self._alias_cache: dict[int, frozenset] = {}

        self.former: list[str] = []
        self.former_sectors: dict[str, str] = {}
        self.former_names: dict[str, str] = {}
        self.former_shares: dict[str, float] = {}
        if FORMER_FILE.exists():
            fm = pd.read_csv(FORMER_FILE)
            for r in fm.itertuples():
                t = norm(r.ticker)
                if t in self.current:
                    continue
                self.former.append(t)
                if isinstance(r.gics_sector, str):
                    self.former_sectors[t] = r.gics_sector
                if isinstance(r.company, str):
                    self.former_names[t] = r.company
                if pd.notna(r.shares_outstanding) and r.shares_outstanding > 0:
                    self.former_shares[t] = float(r.shares_outstanding)
        else:
            logger.warning(f"Former-member list missing ({FORMER_FILE}); using current members only")

    def _snapshot_index(self, date) -> int:
        i = bisect.bisect_right(self._dates, pd.Timestamp(date)) - 1
        if i < 0:
            raise RuntimeError(f"No S&P 500 membership snapshot on or before {date}")
        return i

    def members_as_traded(self, date) -> frozenset:
        """Tickers that were S&P 500 members on `date`, as they traded on that date."""
        return self._snaps[self._snapshot_index(date)]

    def eligible_current_symbols(self, date) -> frozenset:
        """Current Yahoo symbols whose company (under the symbol it traded as then) was a member on `date`."""
        i = self._snapshot_index(date)
        if i not in self._alias_cache:
            mapping = {t: t for t in self.current}
            boundary = self._dates[i]
            for d, new, old in self._renames:
                if d > boundary:
                    nxt = dict(mapping)
                    for k, v in mapping.items():
                        if v == new:
                            nxt[k] = old
                        elif v == old:
                            # old symbol reused by another company later: stop tracing
                            nxt[k] = "__none__"
                    mapping = nxt
            snap = self._snaps[i]
            self._alias_cache[i] = frozenset(k for k, v in mapping.items() if v in snap)
        return self._alias_cache[i]

    def eligible(self, date, columns) -> list[str]:
        """Columns of `columns` that may be selected on `date`."""
        cur_ok = self.eligible_current_symbols(date)
        snap = self._snaps[self._snapshot_index(date)]
        former = set(self.former)
        current = set(self.current)
        out = []
        for c in columns:
            if c in current:
                if c in cur_ok:
                    out.append(c)
            elif c in former:
                if c in snap:
                    out.append(c)
            # anything else (not an S&P 500 symbol) is not selectable
        return out


def restrict_to_members(prices: pd.DataFrame, date, membership) -> pd.DataFrame:
    """Column subset of `prices` holding only S&P 500 members on `date` (no row filtering)."""
    if membership is None:
        return prices
    return prices[membership.eligible(date, list(prices.columns))]
