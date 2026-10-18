"""Cross-check the dividend/split adjustment math of the cached price matrix.

Reconstruct total-return (dividend-reinvested) prices from RAW (split-only
adjusted) closes + per-share dividends, and compare against the yfinance
auto_adjust=True cache used by all the engines.

Wired into the nightly pipeline (update_data.sh) after run_backtest.py.  It was
previously a print-only script, so nothing could act on it; it now writes a
report and exits non-zero when the worst deviation breaches the tolerance.

COVERAGE - read this before trusting a PASS.  This check is limited to the
names present in BOTH the raw OHLC cache and the adjusted price cache.  With
the caches on this box that is ~105 names over a fixed 2020-2026 window, i.e.
roughly 4% of the ~2,700-ticker universe the backtest fetches, and it does not
move with the daily cache.  A PASS here is evidence that the adjustment math is
sound where it was sampled; it is NOT a clean bill of health for the universe.
Widening it means fetching raw OHLC + dividends for the production frame, which
is a separate piece of work.

Run:  python backtrader/_check_adjustments.py [--tolerance 2.0]
Exit: 0 within tolerance, 1 on breach, 2 on unusable inputs.
"""

import argparse
import glob
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
CACHE = ROOT / "cache"
REPORT = ROOT / "dashboard" / "adjustment_audit.json"

DEFAULT_TOLERANCE = 2.0  # percent; observed worst is ~0.92% (LYB)


def newest(pattern):
    hits = glob.glob(str(CACHE / pattern))
    if not hits:
        return None
    return Path(max(hits, key=lambda p: Path(p).stat().st_mtime))


def resolve_inputs():
    """Raw OHLC, and a dividends/prices pair that share a cache key."""
    raw = newest("ohlc_*.csv")
    if raw is None:
        raw = CACHE / "ohlc_2020_2026.csv"
    if not raw.exists():
        raise FileNotFoundError("no raw OHLC cache in %s" % CACHE)

    pairs = []
    for div in glob.glob(str(CACHE / "dividends_*.csv")):
        key = Path(div).name[len("dividends_"):]
        adj = CACHE / ("prices_" + key)
        if adj.exists():
            pairs.append((Path(div), adj))
    if not pairs:
        raise FileNotFoundError("no dividends_<key>.csv + prices_<key>.csv pair in %s" % CACHE)
    # Prefer the pair the old hardcoded run used, else the newest.
    legacy = CACHE / "prices_e958659260f689ee3fc54788815cddbe.csv"
    chosen = next(((d, a) for d, a in pairs if a == legacy), None)
    if chosen is None:
        chosen = max(pairs, key=lambda p: p[1].stat().st_mtime)
    return raw, chosen[0], chosen[1]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--tolerance", type=float, default=DEFAULT_TOLERANCE,
                    help="max allowed relative deviation, in percent")
    args = ap.parse_args()

    try:
        raw_path, div_path, adj_path = resolve_inputs()
    except FileNotFoundError as exc:
        print("INCOMPLETE: %s" % exc)
        return 2

    print("raw        : %s" % raw_path.name)
    print("dividends  : %s" % div_path.name)
    print("adjusted   : %s" % adj_path.name)

    raw_all = pd.read_csv(raw_path, index_col=0, parse_dates=True, header=[0, 1])
    divs = pd.read_csv(div_path, index_col=0, parse_dates=True)
    adj = pd.read_csv(adj_path, index_col=0, parse_dates=True)

    if "Close" not in raw_all.columns.get_level_values(0):
        print("INCOMPLETE: raw cache has no Close level (columns=%s)"
              % list(raw_all.columns.get_level_values(0).unique())[:5])
        return 2
    raw = raw_all["Close"]

    names = [c for c in raw.columns if c in adj.columns]
    print("window     : %s -> %s" % (raw.index[0].date(), raw.index[-1].date()))
    print("coverage   : checking %d names of %d in the adjusted cache (%.1f%%)"
          % (len(names), adj.shape[1], 100.0 * len(names) / max(adj.shape[1], 1)))
    if len(names) < 100:
        print("INCOMPLETE: only %d names comparable - inputs look mismatched" % len(names))
        return 2

    worst = []
    for t in names:
        r = raw[t].dropna()
        if len(r) < 100:
            continue
        d = divs[t].reindex(r.index).fillna(0.0) if t in divs.columns else 0.0
        # reinvested total-return index: tr(t) = tr(t-1)*raw(t)/raw(t-1)*(1+div(t)/raw(t-1))
        tr = (r / r.shift(1)).fillna(1.0) * (1.0 + d / r.shift(1)).fillna(1.0)
        tr = 100.0 * tr.cumprod()
        a = adj[t].reindex(tr.index)
        a = 100.0 * a / a.iloc[0]
        both = pd.concat([tr, a], axis=1).dropna()
        both.columns = ["reconstructed", "cache"]
        if len(both) < 100:
            continue
        rel = ((both["reconstructed"] / both["cache"]) - 1.0).abs()
        worst.append((float(rel.max()) * 100.0, t))

    if not worst:
        print("INCOMPLETE: no comparable series")
        return 2

    worst.sort(reverse=True)
    median = sorted(w for w, _ in worst)[len(worst) // 2]
    top = [{"ticker": t, "max_deviation_pct": round(w, 4)} for w, t in worst[:8]]
    breached = [t for w, t in worst if w > args.tolerance]

    print("median deviation: %.4f%%" % median)
    print("largest max-relative-deviations (reconstructed vs cache):")
    for w, t in worst[:8]:
        print("  %-6s max deviation: %.4f%%" % (t, w))

    report = {
        "generated": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "tolerance_pct": args.tolerance,
        "names_checked": len(worst),
        "names_in_adjusted_cache": int(adj.shape[1]),
        "coverage_pct": round(100.0 * len(worst) / max(adj.shape[1], 1), 2),
        "window": [str(raw.index[0].date()), str(raw.index[-1].date())],
        "median_deviation_pct": round(median, 4),
        "worst": top,
        "breaches": breached,
        "passed": not breached,
        "sources": {"raw": raw_path.name, "dividends": div_path.name,
                    "adjusted": adj_path.name},
        "caveat": ("Sampled subset only (~4% of the universe, fixed 2020-2026 window). "
                   "Not a clean bill of health for the full price frame."),
    }
    REPORT.parent.mkdir(parents=True, exist_ok=True)
    REPORT.write_text(json.dumps(report, indent=2) + "\n")
    print("wrote %s" % REPORT.relative_to(ROOT))

    if breached:
        print("\nFAIL: %d name(s) exceed the %.2f%% tolerance: %s"
              % (len(breached), args.tolerance, ", ".join(breached[:10])))
        return 1
    print("\nPASS: all %d names within %.2f%% (worst %.4f%% = %s)"
          % (len(worst), args.tolerance, worst[0][0], worst[0][1]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
