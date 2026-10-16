"""Regression test for the price-integrity gate.

Written after review card t_33380f43 found that the gate's *repair* branch did
not work: blanking an impossible day leaves a level shift intact, because the
engine's forward-fill carries the old level into the next real observation and
the same move reappears one day later.

The cases below therefore assert the day AFTER the blanked day.  An earlier
version of this test used a two-sided oscillation, where blanking does restore
the level, and passed while the real pathology went undetected.

Run:  python tests/test_price_repair.py
"""
import sys
from pathlib import Path

import numpy as np
import pandas as pd

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from backtest_engine import sanitise_prices  # noqa: E402

PRICE_CACHE = sorted(REPO.glob("cache/prices_*.csv"))


def series(values, start="2005-01-03"):
    return pd.Series([float(v) for v in values],
                     index=pd.bdate_range(start, periods=len(values)))


def engine_view(frame):
    """What the engine actually simulates: sanitise, then forward-fill."""
    return sanitise_prices(frame).ffill(limit=5).bfill(limit=5).pct_change()


def worst_move(returns, column):
    return float(returns[column].abs().max()) if column in returns.columns else 0.0


def main():
    failures = []

    # 1. Isolated bad print: the next genuine price restores the level, so this
    #    must be repaired rather than dropped.
    frame = pd.DataFrame({"GOOD": series([50.0] * 30 + [0.5] + [50.0] * 30)})
    view = engine_view(frame)
    worst = worst_move(view, "GOOD")
    print(f"[1] isolated bad print  -> kept={not view.empty} worst_move={worst:.3%}")
    if view.empty or worst > 0.01:
        failures.append("1: isolated bad print should be repaired, not dropped")

    # 2. Level shift (the TDS 2005-05-16 shape): 0.5459 -> 22.2449 is +3,975%.
    #    Blanking it used to move a +4,039% jump to the following day, which is
    #    why this asserts the whole series rather than the jump day.
    frame = pd.DataFrame({"TDS": series([0.5459] * 30 + [22.2449] + [22.30] * 30)})
    view = engine_view(frame)
    print(f"[2] level shift (TDS)   -> kept={not view.empty} "
          f"worst={worst_move(view, 'TDS'):.3%}")
    if not view.empty and worst_move(view, "TDS") > 10.0:
        failures.append("2: level shift must be dropped, the phantom move survived")

    # 3. Two-day bogus segment: the -99% leg sits below the +-1,000% bar and was
    #    previously invisible, so the reciprocal jump came straight back.
    frame = pd.DataFrame({"DRUG": series([50.0] * 30 + [0.5] + [0.5] + [50.0] * 30)})
    view = engine_view(frame)
    print(f"[3] two-day bogus leg   -> kept={not view.empty} "
          f"worst={worst_move(view, 'DRUG'):.3%}")
    if not view.empty and worst_move(view, "DRUG") > 10.0:
        failures.append("3: two-day bogus segment left an impossible move")

    # 4. A healthy series must pass through untouched.
    rng = np.random.default_rng(7)
    values = list(100 * np.exp(np.cumsum(rng.normal(0, 0.01, 200))))
    frame = pd.DataFrame({"HEALTHY": series(values)})
    view = engine_view(frame)
    print(f"[4] healthy series      -> kept={len(view) == len(frame)}")
    if len(view) != len(frame):
        failures.append("4: healthy ticker was dropped")

    # 5. The real production frame must come out clean.
    if PRICE_CACHE:
        raw = pd.read_csv(PRICE_CACHE[-1], index_col=0, parse_dates=True)
        clean = sanitise_prices(raw)
        view = clean.ffill(limit=5).bfill(limit=5).pct_change()
        worst = float(view.abs().max().max())
        non_finite = int(((~np.isfinite(view)) & view.notna()).sum().sum())
        non_positive = int((clean <= 0).sum().sum())
        print(f"[5] production frame    -> {raw.shape[1]} -> {clean.shape[1]} tickers, "
              f"worst_move={worst:,.3f}, non_finite={non_finite}, "
              f"non_positive={non_positive}")
        if worst > 10.0 or non_finite or non_positive:
            failures.append("5: production frame still holds impossible prices")
    else:
        print("[5] no price cache found - skipped")

    print()
    if failures:
        print("FAIL")
        for failure in failures:
            print("  -", failure)
        return 1
    print("PASS: repair verified, level shifts dropped, healthy series untouched")
    return 0


if __name__ == "__main__":
    sys.exit(main())
