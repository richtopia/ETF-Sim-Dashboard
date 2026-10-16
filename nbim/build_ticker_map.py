"""
Build the NBIM company-name -> Yahoo Finance ticker map.

NBIM's published holdings identify companies by NAME + COUNTRY only (no ISIN,
no ticker), so the mapping has to be constructed and then *verified*.

Verification uses NBIM's own disclosure: the fund reports its ownership stake,
so
    implied_company_cap_usd = market_value_usd / (ownership_pct / 100)
and a correctly resolved symbol has a market cap close to that value.  A wrong
company (e.g. General Electric -> Portland General Electric) is normally off by
orders of magnitude.

Two details make the check trustworthy:

* We compare against the company's *most recent* appearance in the archive
  against today's market cap.  Comparing a 2000-era peak value with a 2026 cap
  produces meaningless ratios for long-lived names.
* When the best-scoring candidate fails the check we try the runner-up
  candidates, so the validator *selects* the ticker rather than only rejecting.

Names that only ever appeared in older reports and companies renamed or merged
since (Bpamoco, Glaxo Wellcome, Total Fina Elf, ...) are picked up by the
curated table in ``ticker_overrides.json``.

Outputs
    nbim/ticker_map.json     { "<name>|<country>": {...} }
    nbim/ticker_review.csv   audit trail: every name with score/ratio/verdict

Usage
    python nbim/build_ticker_map.py --top 250
    python nbim/build_ticker_map.py --report
"""

import argparse
import csv
import json
import re
import sys
import time
from datetime import date
from pathlib import Path

import yfinance as yf

ROOT = Path(__file__).resolve().parent
HOLDINGS = ROOT / "cache" / "holdings"
CACHE = ROOT / "cache" / "resolve_cache.json"
CAPCACHE = ROOT / "cache" / "cap_cache.json"
OVERRIDES = ROOT / "ticker_overrides.json"
MAP_OUT = ROOT / "ticker_map.json"
REVIEW_OUT = ROOT / "ticker_review.csv"
INDEX = ROOT / "holdings_index.json"

RATIO_MIN, RATIO_MAX = 0.3, 2.5
# A name last seen this many years ago cannot be checked against a live market
# cap (the company may have merged, split or been renamed).
RECENT_YEARS = 2

LEGAL = (r"\b(inc|incorporated|corp|corporation|co|company|ltd|limited|plc|nv|sa|ag|se|as|"
         r"ab|oyj|spa|group|holdings?|the|publ|asa|oy|kk|kgaa|sca|sicav|trust|reit)\b")

PRIMARY = {
    "United States": ("",), "United Kingdom": (".L",), "Japan": (".T",),
    "Germany": (".DE",), "France": (".PA",), "Switzerland": (".SW",),
    "Netherlands": (".AS",), "Italy": (".MI",), "Spain": (".MC",),
    "Sweden": (".ST",), "Denmark": (".CO",), "Norway": (".OL",),
    "Finland": (".HE",), "Belgium": (".BR",), "Austria": (".VI",),
    "Ireland": (".IR",), "Portugal": (".LS",), "Poland": (".WA",),
    "Turkey": (".IS",), "Israel": (".TA",), "Canada": (".TO",),
    "Australia": (".AX",), "New Zealand": (".NZ",), "Hong Kong": (".HK",),
    "China": (".SS", ".SZ"), "Taiwan": (".TW",), "South Korea": (".KS",),
    "India": (".NS",), "Singapore": (".SI",), "Malaysia": (".KL",),
    "Thailand": (".BK",), "Indonesia": (".JK",), "Philippines": (".PS",),
    "Vietnam": (".VN",), "Brazil": (".SA",), "Mexico": (".MX",),
    "Chile": (".SN",), "Colombia": (".CL",), "Peru": (".LM",),
    "Argentina": (".BA",), "South Africa": (".JO",), "Egypt": (".CA",),
    "Kenya": (".NR",), "Morocco": (".CS",), "Saudi Arabia": (".SR",),
    "United Arab Emirates": (".AE",), "Qatar": (".QA",), "Kuwait": (".KW",),
    "Greece": (".AT",), "Czech Republic": (".PR",), "Hungary": (".BD",),
    "Romania": (".RO",), "Iceland": (".IC",), "Luxembourg": (".LU",),
    "Bermuda": (), "Cayman Islands": (), "Jersey": (), "Guernsey": (),
    "Liberia": (), "Curacao": (), "Panama": (), "Jordan": (".AM",),
}

SECONDARY = {".F", ".SG", ".MU", ".HM", ".HA", ".DU", ".BE", ".XC", ".XD",
             ".NE", ".OQ", ".PQ", ".VX", ".TG", ".STU", ".IL", ".TI", ".PZ"}

CURRENCIES = ["EUR", "GBP", "JPY", "CHF", "SEK", "NOK", "DKK", "CAD", "AUD",
              "NZD", "HKD", "KRW", "TWD", "INR", "BRL", "MXN", "ZAR", "SGD",
              "CNY", "PLN", "TRY", "ILS", "AED", "SAR", "THB", "IDR", "MYR",
              "PHP", "CLP", "COP", "PEN", "CZK", "HUF", "RON", "ISK"]


# ---------------------------------------------------------------------------
# name normalisation / candidate ranking
# ---------------------------------------------------------------------------

def norm(value: str) -> str:
    value = (value or "").lower().replace("/the", " ").replace("&", " and ")
    value = re.sub(r"[^a-z0-9 ]", " ", value)
    value = re.sub(LEGAL, " ", value)
    return re.sub(r"\s+", " ", value).strip()


def similarity(a: str, b: str) -> float:
    ta, tb = set(norm(a).split()), set(norm(b).split())
    if not ta or not tb:
        return 0.0
    inter = len(ta & tb)
    return inter / len(ta | tb) if inter else 0.0


def suffix_of(symbol: str) -> str:
    return "." + symbol.rsplit(".", 1)[1] if "." in symbol else ""


def search_candidates(name: str):
    queries = [name]
    stripped = name.replace("/The", "").replace("/the", "").strip()
    if stripped and stripped != name:
        queries.append(stripped)
    simplified = re.sub(LEGAL, " ", name.lower()).strip()
    if simplified and simplified not in {q.lower() for q in queries}:
        queries.append(simplified)

    found, seen = [], set()
    for query in queries:
        try:
            quotes = yf.Search(query, max_results=10).quotes or []
        except Exception:  # noqa: BLE001 - flaky upstream
            time.sleep(1.0)
            continue
        for q in quotes:
            symbol = q.get("symbol") or ""
            if q.get("quoteType") != "EQUITY" or not symbol or symbol in seen:
                continue
            seen.add(symbol)
            found.append({"symbol": symbol,
                          "longname": q.get("longname") or q.get("shortname") or "",
                          "exch": q.get("exchDisp") or ""})
        if len(found) >= 5:
            break
        time.sleep(0.2)
    return found


def rank_candidates(name: str, country: str, candidates):
    preferred = PRIMARY.get(country, ())
    out = []
    for c in candidates:
        symbol = c["symbol"]
        suf = suffix_of(symbol)
        score = similarity(name, c["longname"]) * 3.0 + similarity(name, symbol) * 1.0
        if country == "United States":
            score += 2.0 if suf == "" else -1.5
        elif suf in preferred:
            score += 2.0
        elif suf in SECONDARY:
            score -= 1.5
        if country == "United States" and c["exch"] in ("NASDAQ", "NYSE", "NYSEArca", "NYSE American"):
            score += 0.6
        out.append({**c, "score": round(score, 3)})
    out.sort(key=lambda c: -c["score"])
    return out


# ---------------------------------------------------------------------------
# market caps + FX
# ---------------------------------------------------------------------------

def fx_rates():
    path = ROOT / "cache" / "fx.json"
    if path.exists():
        return json.loads(path.read_text())
    rates = {"USD": 1.0}
    for cur in CURRENCIES:
        try:
            rate = yf.Ticker(f"{cur}USD=X").fast_info.get("lastPrice")
            if rate:
                rates[cur] = float(rate)
        except Exception:  # noqa: BLE001
            pass
        time.sleep(0.1)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(rates, indent=1))
    return rates


def market_cap_usd(symbol: str, rates: dict, caps: dict, refresh=False):
    """Cached market cap in USD for a symbol."""
    if symbol in caps and not refresh:
        return caps[symbol]["cap"], caps[symbol]["note"]
    cap_usd, note = None, "no data"
    try:
        info = yf.Ticker(symbol)
        fast = info.fast_info
        cap = fast.get("marketCap")
        cur = fast.get("currency")
        if not cap or not cur:
            full = info.info or {}
            cap = cap or full.get("marketCap")
            cur = cur or full.get("currency")
        if cap and cur:
            # London quotes come back in pence (GBp/GBX).
            rate = rates.get("GBP", 0.0) / 100.0 if cur in ("GBp", "GBX") else rates.get(str(cur))
            if rate:
                cap_usd, note = float(cap) * rate, str(cur)
            else:
                note = f"no fx {cur}"
    except Exception as exc:  # noqa: BLE001
        note = type(exc).__name__
    caps[symbol] = {"cap": cap_usd, "note": note}
    return cap_usd, note


# ---------------------------------------------------------------------------
# archive walking
# ---------------------------------------------------------------------------

def collect_names(top_n: int):
    """Per (name,country): best rank, largest value, and most recent report."""
    wanted = {}
    for csvfile in sorted(HOLDINGS.glob("eq_*.csv")):
        snapshot = csvfile.stem.replace("eq_", "")
        with csvfile.open(encoding="utf-8") as fh:
            rows = list(csv.DictReader(fh))
        for rank, row in enumerate(rows[:top_n], 1):
            key = f"{row['name']}|{row['country']}"
            usd = float(row["usd_value"])
            own = float(row["ownership_pct"] or 0)
            entry = wanted.setdefault(key, {
                "name": row["name"], "country": row["country"],
                "usd_value": usd, "best_rank": rank, "first_seen": snapshot,
                "latest_date": snapshot, "latest_usd": usd, "latest_ownership": own})
            if rank < entry["best_rank"]:
                entry["best_rank"] = rank
            if usd > entry["usd_value"]:
                entry["usd_value"] = usd
            if snapshot > entry["latest_date"]:
                entry["latest_date"] = snapshot
                entry["latest_usd"] = usd
                entry["latest_ownership"] = own
    return wanted


def implied_cap(entry: dict):
    own = float(entry.get("latest_ownership") or 0)
    if own <= 0:
        return None
    return entry["latest_usd"] / (own / 100.0)


def is_recent(snapshot: str) -> bool:
    return int(snapshot[:4]) >= date.today().year - RECENT_YEARS


def load_json(path, default):
    return json.loads(path.read_text()) if path.exists() else default


def save_json(path, payload):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=1, sort_keys=True))


# ---------------------------------------------------------------------------

def main():
    ap = argparse.ArgumentParser(description="Build NBIM ticker map")
    ap.add_argument("--top", type=int, default=250,
                    help="mirror the top-N holdings of each snapshot (default 250)")
    ap.add_argument("--report", action="store_true")
    ap.add_argument("--refresh-caps", action="store_true")
    args = ap.parse_args()

    if not INDEX.exists():
        sys.exit("run nbim/fetch_holdings.py first (no holdings_index.json)")

    if args.report:
        mapping = load_json(MAP_OUT, {})
        good = sum(1 for v in mapping.values() if v.get("verified") is True)
        print(f"ticker_map entries: {len(mapping)} ({good} verified)")
        return

    overrides = load_json(OVERRIDES, {})
    wanted = collect_names(args.top)
    print(f"distinct (name,country) pairs in the union of top-{args.top}: {len(wanted)}")

    rates = fx_rates()
    caps = load_json(CAPCACHE, {})
    cache = load_json(CACHE, {})
    rows = []

    for i, (key, meta) in enumerate(sorted(wanted.items(), key=lambda kv: kv[1]["best_rank"]), 1):
        entry = cache.get(key)
        if entry is None or (key in overrides and entry.get("source") != "override"):
            if key in overrides:
                entry = {"symbol": overrides[key], "longname": "", "exch": "",
                         "score": None, "source": "override", "alts": []}
            else:
                cands = rank_candidates(meta["name"], meta["country"],
                                        search_candidates(meta["name"]))
                entry = ({"symbol": cands[0]["symbol"], "longname": cands[0]["longname"],
                          "exch": cands[0]["exch"], "score": cands[0]["score"],
                          "source": "search", "alts": [c["symbol"] for c in cands[1:4]]}
                         if cands else {"symbol": None, "source": "unresolved", "alts": []})
            cache[key] = entry
            if i % 50 == 0:
                save_json(CACHE, cache)
                print(f"  resolved {i}/{len(wanted)}")

        # ---- verification (always recomputed; not cached) -------------------
        verdict = {"verified": None, "ratio": None, "cap_note": "", "implied_cap_usd": None}
        implied = implied_cap(meta)
        if entry.get("source") == "override":
            verdict["verified"] = True
            verdict["cap_note"] = "curated override"
        elif entry.get("symbol") and implied and is_recent(meta["latest_date"]):
            verdict["implied_cap_usd"] = implied
            order = [entry["symbol"]] + list(entry.get("alts") or [])
            for sym in order:
                cap, note = market_cap_usd(sym, rates, caps, args.refresh_caps)
                if not cap:
                    continue
                ratio = cap / implied
                if RATIO_MIN <= ratio <= RATIO_MAX:
                    # the first candidate that passes becomes the choice
                    entry["symbol"], verdict["ratio"], verdict["cap_note"] = sym, round(ratio, 3), note
                    verdict["verified"] = True
                    break
                if sym == entry["symbol"]:
                    entry["symbol"] = sym
                    verdict["ratio"], verdict["cap_note"] = round(ratio, 3), note
            else:
                verdict["verified"] = False
            if verdict["verified"] is False and entry.get("symbol"):
                cap, note = market_cap_usd(entry["symbol"], rates, caps, args.refresh_caps)
                verdict["cap_note"] = note

        rows.append({**meta, "key": key, **entry, **verdict})
        if i % 100 == 0:
            save_json(CAPCACHE, caps)
            print(f"  verified {i}/{len(wanted)}")

    save_json(CACHE, cache)
    save_json(CAPCACHE, caps)

    mapping = {}
    for row in rows:
        if row.get("symbol"):
            mapping[row["key"]] = {
                "symbol": row["symbol"],
                "verified": row.get("verified"),
                "ratio": row.get("ratio"),
                "source": row.get("source"),
            }
    MAP_OUT.write_text(json.dumps(mapping, indent=1, sort_keys=True) + "\n", encoding="utf-8")

    cols = ["key", "name", "country", "best_rank", "usd_value", "latest_date",
            "latest_usd", "latest_ownership", "symbol", "source", "verified",
            "ratio", "cap_note", "alts"]
    with REVIEW_OUT.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=cols, extrasaction="ignore")
        writer.writeheader()
        for row in sorted(rows, key=lambda r: r["best_rank"]):
            writer.writerow(row)

    resolved = [r for r in rows if r.get("symbol")]
    verified = [r for r in rows if r.get("verified") is True]
    print(f"\nresolved {len(resolved)}/{len(rows)}  verified {len(verified)}")
    print(f"wrote {MAP_OUT} and {REVIEW_OUT}")


if __name__ == "__main__":
    main()
