"""
Ult-Hybrid rebalance notification builder.

Builds the email content (text + HTML) sent after each Ult-Hybrid paper
rebalance:

    1. Current holdings of the Ult-Hybrid strategy (actual Alpaca positions)
    2. The selection rule behind each holding (momentum / market cap /
       low volatility / dividend yield, growth or defensive sleeve)
    3. Previous holdings with changes highlighted (added / removed / weight
       shifts)
    4. Risk KPI breakdown (composite + the 6 components) with significant
       recent changes highlighted (threshold crossings, large component
       moves since the last email)

Change detection (the email is only "due" when something changed):
    - holdings differ from the previous saved targets, or
    - first notification for this account, or
    - the risk composite crossed the 40/60 thresholds or any component
      moved >= 15 points since the last email
    Use --force to build regardless. Exit code: 0 = due, 2 = no change.

Sending is a separate step (PowerShell Send-MailMessage, credentials are
never stored - see send_ult_hybrid_email.ps1 / run_email.bat).

Usage:
    python live/ult_hybrid_email.py [--force]
"""

import argparse
import json
import sys
from datetime import date, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "blueshift"))
sys.path.insert(0, str(ROOT / "backtrader"))

import pandas as pd  # noqa: E402

import alpaca_paper as ap  # noqa: E402  (env, broker, price cache)
import ult_hybrid_bt as bt_port  # noqa: E402  (exact selection logic)

LOG_DIR = ap.LOG_DIR
STATE_FILE = LOG_DIR / "ult_hybrid_email_state.json"
OUT_TXT = LOG_DIR / "ult_hybrid_email.txt"
OUT_HTML = LOG_DIR / "ult_hybrid_email.html"
SUBJECT_FILE = LOG_DIR / "ult_hybrid_email_subject.txt"
KPI_PATH = ROOT / "dashboard" / "risk_kpi.json"

COMPONENT_WEIGHTS = [
    ("Sahm rule (recession)", "sahm", 0.15, "sahm_value", "unemployment trigger"),
    ("MOVE index (bond vol)", "move", 0.20, "move_value", "index level"),
    ("Trend (S&P vs 200d SMA)", "trend", 0.20, "spy", "price vs SMA"),
    ("Yield curve (10Y-2Y)", "yield", 0.15, "t10y2y", "bps spread"),
    ("Fed funds 12m change", "fed", 0.20, "dff", "% pts"),
    ("Oil price shock", "oil", 0.10, "wti", "USD/bbl"),
]

MOM = "Momentum"
MCAP = "Market Cap"
LVOL = "Low Volatility"
DIV = "Dividend Yield"


# ---------------------------------------------------------------------------
# Data loading
# ---------------------------------------------------------------------------

def load_targets():
    files = sorted(LOG_DIR.glob("targets_*.json"))
    if not files:
        raise SystemExit("no targets file in %s - run alpaca_paper.py first"
                         % LOG_DIR)
    cur = json.loads(files[-1].read_text(encoding="utf-8"))
    prev = None
    if len(files) > 1:
        prev = json.loads(files[-2].read_text(encoding="utf-8"))
    return cur, prev


def load_prices():
    prices = pd.read_csv(ap.PRICE_CACHE, index_col=0, parse_dates=True)
    spy = prices["SPY"] if "SPY" in prices.columns else None
    universe = [t for t in bt_port.SP500_TICKERS
                if t in prices.columns and t != "SPY"]
    return prices, spy, universe


def rule_tags(prices, spy, universe, date):
    """Ticker -> rule label using the exact strategy selection logic."""
    closes = prices[universe].loc[:pd.Timestamp(date)]
    spy_closes = spy.loc[:pd.Timestamp(date)] if spy is not None else None
    dividends_df = None
    if ap.DIVIDENDS_LIVE.exists():
        dividends_df = pd.read_csv(ap.DIVIDENDS_LIVE, index_col=0,
                                   parse_dates=True)
    bt_port.CLOSES_MATRIX = closes
    bt_port.SPY_SERIES = spy_closes
    bt_port.DIVIDENDS_MATRIX = dividends_df
    bt_port.TOP_N = 5

    mom = set(bt_port.top_n_by_momentum(closes, 5))
    mc = set(bt_port.top_n_by_market_cap(closes, 5))
    lv = set(bt_port.top_n_by_low_volatility(closes, 5))
    dv = set(bt_port.top_n_by_dividend_yield(closes, 5))

    labels = {}
    for t in mom | mc:
        parts = []
        if t in mom:
            parts.append(MOM)
        if t in mc:
            parts.append(MCAP)
        labels[t] = "Growth - " + " + ".join(parts)
    for t in lv | dv:
        parts = []
        if t in lv:
            parts.append(LVOL)
        if t in dv:
            parts.append(DIV)
        labels[t] = "Defensive - " + " + ".join(parts)
    return labels


def load_kpi():
    if not KPI_PATH.exists():
        return None
    with open(KPI_PATH, encoding="utf-8") as f:
        d = json.load(f)
    return d


# ---------------------------------------------------------------------------
# Risk KPI section
# ---------------------------------------------------------------------------

def risk_section(kpi, state):
    """Returns (rows, flags) for the KPI table."""
    rows = []
    flags = []
    dates = pd.to_datetime(kpi["dates"])
    composite = pd.Series(kpi["composite"], index=dates)
    comp_now = float(composite.iloc[-1])
    comp_30d = float(composite.iloc[-60]) if len(composite) > 60 else None

    for label, key, weight, raw_key, unit in COMPONENT_WEIGHTS:
        norm = kpi["components"].get(key, [])
        raw = kpi["raw"].get(raw_key, [])
        norm_now = float(norm[-1]) if norm else None
        norm_prev_mail = state["components"].get(key) if state else None
        raw_now = raw[-1] if raw else None
        raw_30 = raw[-60] if len(raw) > 60 else None

        row = [label, "%.0f%%" % (weight * 100),
               "%.0f" % norm_now if norm_now is not None else "-",
               "%.2f" % raw_now if isinstance(raw_now, (int, float)) else "-",
               arrow(raw_now, raw_30)]
        rows.append(row)
        if norm_prev_mail is not None and norm_now is not None:
            if abs(norm_now - norm_prev_mail) >= 15:
                flags.append("%s moved %.0f pts since last email"
                             % (label, norm_now - norm_prev_mail))
    return rows, flags, comp_now, comp_30d


def arrow(now, prev):
    if not isinstance(now, (int, float)) or not isinstance(prev, (int, float)):
        return "-"
    d = now - prev
    if abs(d) < 1e-9:
        return "flat"
    return "up %.2f" % d if d > 0 else "down %.2f" % -d


# ---------------------------------------------------------------------------
# Email assembly
# ---------------------------------------------------------------------------

def build(force=False):
    ap.load_env()
    cur, prev = load_targets()
    prices, spy, universe = load_prices()
    today = cur.get("date", date.today().isoformat())
    tags = rule_tags(prices, spy, universe, today)

    broker = ap.AlpacaBroker(paper=True)
    positions = broker.positions()
    last_close = prices.iloc[-1].to_dict()
    equity = broker.equity()

    cur_set = set(cur["weights"])
    prev_set = set(prev["weights"]) if prev else set()
    first_run = prev is None
    added = sorted(cur_set - prev_set)
    removed = sorted(prev_set - cur_set)
    weight_shifts = sorted(
        t for t in cur_set & prev_set
        if abs(cur["weights"][t] - prev["weights"].get(t, 0)) >= 0.02)

    kpi = load_kpi()
    state = {}
    if STATE_FILE.exists():
        try:
            state = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        except Exception:
            state = {}

    kpi_rows, kpi_flags, comp_now, comp_30d = [], [], None, None
    if kpi:
        kpi_rows, kpi_flags, comp_now, comp_30d = risk_section(kpi, state)

    threshold_cross = False
    if kpi and state and state.get("composite") is not None:
        old, new = state["composite"], comp_now
        for t in (40, 60):
            if (old < t <= new) or (new < t <= old):
                threshold_cross = True

    # change detection is anchored on the LAST EMAIL (state file), not the
    # previous targets file: same holdings twice = no email needed
    first_email = not state
    holdings_changed = cur_set != set(state.get("holdings", []))
    changed = force or first_email or holdings_changed \
        or threshold_cross or bool(kpi_flags)

    # ---- holdings table rows ----
    rows = []
    for t in sorted(cur_set):
        qty = positions.get(t, 0)
        px = last_close.get(t)
        val = qty * px if qty and px and px == px else 0.0
        w = cur["weights"][t]
        change = ""
        if t in added:
            change = "ADDED"
        elif t in removed:
            change = "REMOVED (still held)"  # unreachable; kept for clarity
        elif t in weight_shifts:
            change = "weight %.0f%% -> %.0f%%" % (prev["weights"][t] * 100,
                                                  w * 100)
        rows.append([t, tags.get(t, "-"), "%.0f%%" % (w * 100),
                     "%.0f" % qty if qty else "-",
                     "$%s" % format(val, ",.0f") if val else "-", change])

    when = datetime.now().strftime("%Y-%m-%d %H:%M")
    subject = "Ult-Hybrid Update %s - %s" % (
        today, "Rebalanced" if (added or removed or weight_shifts)
        else "Risk alert" if (threshold_cross or kpi_flags) else "No change")
    SUBJECT_FILE.write_text(subject, encoding="utf-8")

    text = render_text(rows, cur, prev, first_run, added, removed,
                       weight_shifts, kpi_rows, kpi_flags, comp_now,
                       comp_30d, threshold_cross, tags, today, when, equity)
    html = render_html(text, rows, cur, prev, first_run, added, removed,
                       weight_shifts, kpi_rows, kpi_flags, comp_now,
                       comp_30d, threshold_cross, tags, today, when, equity)
    OUT_TXT.write_text(text, encoding="utf-8")
    OUT_HTML.write_text(html, encoding="utf-8")

    new_state = {"date": today, "targets": cur.get("date"),
                 "holdings": sorted(cur_set),
                 "composite": comp_now,
                 "components": {r[0]: float(r[2]) for r in kpi_rows
                                if r[2] not in ("-",)} if kpi_rows else {}}
    STATE_FILE.write_text(json.dumps(new_state, indent=2), encoding="utf-8")

    print("email content written to %s" % OUT_TXT)
    print("subject: %s" % subject)
    print("due: %s" % ("YES" if changed else "NO - no changes detected"))
    return 0 if changed else 2


def render_text(rows, cur, prev, first_run, added, removed, weight_shifts,
                kpi_rows, kpi_flags, comp_now, comp_30d, threshold_cross,
                tags, today, when, equity):
    L = []
    L.append("Ult-Hybrid Paper Portfolio - %s" % today)
    L.append("Generated %s | account equity $%s" %
             (when, format(equity, ",.0f")))
    L.append("Risk score used by strategy: %.1f | defensive allocation: %.0f%%"
             % (cur.get("score", 0), cur.get("defensive_pct", 0) * 100))
    L.append("")
    L.append("1) CURRENT HOLDINGS")
    L.append("%-6s %-38s %6s %6s %10s %s" %
             ("Ticker", "Rule", "Weight", "Qty", "Value", "Change"))
    L.append("-" * 78)
    for t, rule, w, qty, val, chg in rows:
        L.append("%-6s %-38s %6s %6s %10s %s" % (t, rule, w, qty, val, chg))
    L.append("")
    L.append("2) CHANGES SINCE LAST REBALANCE")
    if first_run:
        L.append("  First recorded rebalance - no previous holdings to "
                 "compare against.")
    else:
        L.append("  Added:   %s" % (", ".join(added) if added else "none"))
        L.append("  Removed: %s" % (", ".join(removed) if removed else "none"))
        if weight_shifts:
            L.append("  Weight shifts: %s" % ", ".join(weight_shifts))
    L.append("")
    L.append("3) RISK KPI (Consolidated Risk Score)")
    if comp_now is not None:
        L.append("  Composite: %.1f (%.1f 30d ago)%s" %
                 (comp_now, comp_30d if comp_30d is not None else comp_now,
                  "  ** crossed 40/60 threshold **" if threshold_cross else ""))
    if kpi_rows:
        L.append("%-28s %6s %7s %10s %12s" %
                 ("Component", "Weight", "Score", "Latest", "30d change"))
        L.append("-" * 70)
        for r in kpi_rows:
            L.append("%-28s %6s %7s %10s %12s" % tuple(r))
    if kpi_flags:
        L.append("  Significant moves since last email:")
        for f in kpi_flags:
            L.append("    * %s" % f)
    L.append("")
    L.append("Strategy: monthly rebalance of top-5 momentum + top-5 market "
             "cap (growth) vs top-5 low-vol + top-5 dividend (defensive), "
             "allocated by the Consolidated Risk Score with a 200-day SMA "
             "emergency brake.")
    return "\n".join(L)


def esc(s):
    return str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def render_html(text, rows, cur, prev, first_run, added, removed,
                weight_shifts, kpi_rows, kpi_flags, comp_now, comp_30d,
                threshold_cross, tags, today, when, equity):
    def hl(chg):
        if chg.startswith("ADDED"):
            return ' style="color:#16a34a;font-weight:bold"'
        if chg.startswith("REMOVED") or chg.startswith("weight"):
            return ' style="color:#dc2626"'
        return ""

    tr = "".join(
        "<tr><td><b>%s</b></td><td>%s</td><td align=right>%s</td>"
        "<td align=right>%s</td><td align=right>%s</td><td%s>%s</td></tr>"
        % (esc(t), esc(rule), w, qty, val, hl(chg), esc(chg))
        for t, rule, w, qty, val, chg in rows)

    if first_run:
        changes = "<p>First recorded rebalance - no previous holdings to " \
                  "compare against.</p>"
    else:
        parts = []
        if added:
            parts.append("<b>Added:</b> " + ", ".join(
                "<span style='color:#16a34a'>%s</span>" % esc(t)
                for t in added))
        if removed:
            parts.append("<b>Removed:</b> " + ", ".join(
                "<span style='color:#dc2626'>%s</span>" % esc(t)
                for t in removed))
        if weight_shifts:
            parts.append("<b>Weight shifts:</b> " + ", ".join(
                esc(t) for t in weight_shifts))
        if not parts:
            parts.append("No holdings changes.")
        changes = "<p>" + "<br>".join(parts) + "</p>"

    kpi_html = ""
    if kpi_rows:
        krows = "".join(
            "<tr><td>%s</td><td align=right>%s</td><td align=right>%s</td>"
            "<td align=right>%s</td><td align=right>%s</td></tr>"
            % tuple(esc(x) for x in r) for r in kpi_rows)
        kpi_html = ("<table><tr><th align=left>Component</th><th>Weight</th>"
                    "<th>Score</th><th>Latest</th><th>30d</th></tr>%s"
                    "</table>" % krows)
    flags_html = ""
    if kpi_flags:
        flags_html = "<p style='color:#dc2626'>" + "<br>".join(
            "&#9888; %s" % esc(f) for f in kpi_flags) + "</p>"

    return """<html><body style="font-family:Segoe UI,Arial,sans-serif;font-size:14px;color:#1f2937">
<h2 style="color:#0f172a">Ult-Hybrid Paper Portfolio - %s</h2>
<p style="color:#64748b">Generated %s | account equity <b>$%s</b> |
risk score <b>%.1f</b> | defensive allocation <b>%.0f%%</b></p>

<h3 style="color:#0ea5e9">1. Current holdings</h3>
<table border=1 cellspacing=0 cellpadding=5 style="border-collapse:collapse">
<tr><th align=left>Ticker</th><th align=left>Selection rule</th><th>Weight</th><th>Qty</th><th>Est. value</th><th>Change</th></tr>
%s</table>

<h3 style="color:#0ea5e9">2. Changes since the last rebalance</h3>
%s

<h3 style="color:#0ea5e9">3. Risk KPI (Consolidated Risk Score)</h3>
%s
%s
</body></html>""" % (esc(today), esc(when), format(equity, ",.0f"),
                     cur.get("score", 0), cur.get("defensive_pct", 0) * 100,
                     tr, changes, kpi_html, flags_html)


def main():
    parser = argparse.ArgumentParser(
        description="build the Ult-Hybrid email content")
    parser.add_argument("--force", action="store_true",
                        help="build even if nothing changed")
    args = parser.parse_args()
    sys.exit(build(force=args.force))


if __name__ == "__main__":
    main()
