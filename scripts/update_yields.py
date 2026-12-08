#!/usr/bin/env python3
"""
TaxYield Pro — Unified Fixed Income Data Updater.

Consolidates the data pipelines from:
  - taxyield-pro & fixed-income-dashboard (Yahoo Finance fund yields + prices)
  - treasury-short-duration-scraper (AUM, expense ratios, Treasury.gov FiscalData rates)

Reads/writes data/funds.json. Never invents numbers:
  - Uses yfinance when installed (preferred in GitHub Actions / uv) for yield, price, AUM, ER.
  - Falls back gracefully to stdlib Yahoo v8 chart API for prices if yfinance is absent.
  - Preserves manual products (e.g. TSP G Fund) and keeps prior issuer print if yield is
    missing or outside a sensible bond-ETF band (0.5% - 15.0%).
  - Refreshes live Treasury curve benchmarks (^IRX, ^FVX, ^TNX, ^TYX) and official
    Treasury.gov FiscalData average interest rates so static deployments always stay rich.

Usage:
  python3 scripts/update_yields.py
  uv run --with yfinance python3 scripts/update_yields.py
  python3 scripts/update_yields.py --dry-run
"""

from __future__ import annotations

import argparse
import json
import math
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FUNDS_PATH = ROOT / "data" / "funds.json"

UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)

BENCHMARK_SYMBOLS = [
    ("^IRX", "13w T-Bill"),
    ("^FVX", "5y UST"),
    ("^TNX", "10y UST"),
    ("^TYX", "30y UST"),
]

TREASURY_GOV_SECURITIES = [
    "Treasury Bills",
    "Treasury Floating Rate Notes (FRN)",
    "Treasury Notes",
    "Treasury Bonds",
    "Treasury Inflation-Protected Securities (TIPS)",
    "Total Marketable",
]

try:
    import yfinance as yf  # type: ignore

    HAS_YFINANCE = True
except ImportError:
    yf = None
    HAS_YFINANCE = False


def utc_today() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def utc_now_iso() -> str:
    return (
        datetime.now(timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def format_aum(val) -> str | None:
    if val is None:
        return None
    try:
        n = float(val)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(n) or n <= 0:
        return None
    if n >= 1e12:
        return f"{n / 1e12:.1f}T"
    if n >= 1e9:
        return f"{n / 1e9:.1f}B"
    if n >= 1e6:
        return f"{n / 1e6:.0f}M"
    return f"{n:.0f}"


def normalize_yield_pct(raw, is_dividend_yield: bool = False) -> float | None:
    """
    Yahoo is inconsistent: sometimes 0.0385 (fraction), sometimes 3.85 (%).
    Return percent points in a sane bond-ETF band [0.5, 15.0], or None.
    """
    if raw is None:
        return None
    try:
        y = float(raw)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(y) or y <= 0:
        return None
    if is_dividend_yield and y > 0.25:
        pass  # already in percentage points
    elif 0 < y < 0.25:
        y *= 100.0
    if y < 0.5 or y > 15.0:
        return None
    return round(y, 2)


def normalize_expense_pct(raw) -> float | None:
    """Normalize Yahoo netExpenseRatio (often already percent like 0.09, or fraction like 0.0009)."""
    if raw is None:
        return None
    try:
        e = float(raw)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(e) or e <= 0:
        return None
    # Bond ETF ERs are typically 0.02% to 1.25%
    if e < 0.015:
        e *= 100.0
    if e < 0.01 or e > 2.0:
        return None
    return round(e, 3)


def fetch_yahoo_v8_chart(symbol: str) -> dict | None:
    """Zero-dependency Yahoo Finance v8 chart price fetch."""
    url = (
        f"https://query1.finance.yahoo.com/v8/finance/chart/"
        f"{urllib.parse.quote(symbol, safe='')}?interval=1d&range=5d"
    )
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=10) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
    result = (payload.get("chart") or {}).get("result") or []
    if not result:
        return None
    meta = result[0].get("meta") or {}
    last = meta.get("regularMarketPrice")
    prev = meta.get("chartPreviousClose") or meta.get("previousClose")
    if last is None:
        return None
    last_f = float(last)
    if not math.isfinite(last_f) or last_f <= 0:
        return None
    prev_f = float(prev) if prev is not None else None
    out: dict = {"last": round(last_f, 4)}
    if prev_f is not None and math.isfinite(prev_f) and prev_f > 0:
        chg = last_f - prev_f
        out["prev"] = round(prev_f, 4)
        out["chg"] = round(chg, 4)
        out["pct"] = round((chg / abs(prev_f)) * 100.0, 3)
    return out


def fetch_box_nav_yield(ticker: str) -> float | None:
    """
    For zero-dividend box-spread ETFs (e.g. BOXX), Yahoo reports 0/null dividend yield
    because return accrues in NAV price. Compute 90-day (~63 trading day) annualized
    price appreciation when zero dividends were paid in the period.
    """
    url = (
        f"https://query1.finance.yahoo.com/v8/finance/chart/"
        f"{urllib.parse.quote(ticker, safe='')}?interval=1d&range=6mo&events=div"
    )
    try:
        req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=10) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        res = (payload.get("chart") or {}).get("result") or []
        if not res:
            return None
        divs = ((res[0].get("events") or {}).get("dividends")) or {}
        if divs:
            return None  # only use pure NAV accrual when truly zero-dividend
        closes = [
            float(c)
            for c in ((res[0].get("indicators") or {}).get("quote") or [{}])[0].get("close", [])
            if c is not None and math.isfinite(float(c)) and float(c) > 0
        ]
        if len(closes) < 64:
            return None
        p_now, p_63 = closes[-1], closes[-64]
        ann = ((p_now / p_63) ** 4 - 1.0) * 100.0
        if not math.isfinite(ann) or ann < 0.5 or ann > 15.0:
            return None
        return round(ann, 2)
    except Exception:
        return None


def fetch_yahoo_fund(ticker: str, category: str = "") -> dict:
    """Return {yield_pct?, yield_field?, price?, aum?, expense_ratio?, error?}."""
    out: dict = {}

    if HAS_YFINANCE:
        t = yf.Ticker(ticker)
        try:
            info = t.info or {}
        except Exception as e:
            info = {}
            out["error"] = f"info: {e}"

        # Yield candidates in preference order
        for key in ("yield", "dividendYield", "trailingAnnualDividendYield"):
            raw = info.get(key)
            if raw in (None, 0, 0.0):
                continue
            y = normalize_yield_pct(raw, is_dividend_yield=(key == "dividendYield"))
            if y is not None:
                out["yield_pct"] = y
                out["yield_field"] = key
                break

        # Price
        price = None
        for key in ("regularMarketPrice", "navPrice", "previousClose"):
            if info.get(key) is not None:
                try:
                    p = float(info[key])
                    if math.isfinite(p) and p > 0:
                        price = p
                        break
                except (TypeError, ValueError):
                    pass
        if price is None:
            try:
                h = t.history(period="5d", auto_adjust=True)
                if h is not None and len(h):
                    p = float(h["Close"].iloc[-1])
                    if math.isfinite(p) and p > 0:
                        price = p
            except Exception:
                pass
        if price is not None:
            out["price"] = round(price, 4)

        # AUM
        aum = format_aum(info.get("totalAssets") or info.get("marketCap"))
        if aum:
            out["aum"] = aum

        # Expense ratio (Yahoo exposes netExpenseRatio on most ETFs)
        er = normalize_expense_pct(
            info.get("netExpenseRatio") or info.get("annualReportExpenseRatio")
        )
        if er is not None:
            out["expense_ratio"] = er

        # Box-spread ETFs (e.g. BOXX) accrue yield in NAV with 0 dividends
        if "yield_pct" not in out and category == "box":
            nav_y = fetch_box_nav_yield(ticker)
            if nav_y is not None:
                out["yield_pct"] = nav_y
                out["yield_field"] = "priceReturn90dAnn"
                out["yield_source_override"] = "nav-90d-ann"

        return out

    # Stdlib fallback when yfinance is not installed: price only (plus box NAV accrual)
    try:
        chart = fetch_yahoo_v8_chart(ticker)
        if chart and chart.get("last"):
            out["price"] = chart["last"]
    except Exception as e:
        out["error"] = f"chart: {e}"
    if category == "box":
        nav_y = fetch_box_nav_yield(ticker)
        if nav_y is not None:
            out["yield_pct"] = nav_y
            out["yield_field"] = "priceReturn90dAnn"
            out["yield_source_override"] = "nav-90d-ann"
    return out


def fetch_benchmarks() -> dict[str, dict]:
    out: dict[str, dict] = {}
    for sym, label in BENCHMARK_SYMBOLS:
        try:
            q = fetch_yahoo_v8_chart(sym)
            if not q:
                continue
            val = q["last"]
            # Yahoo occasionally scales index yields by 10
            if val > 25:
                val = round(val / 10.0, 3)
            out[sym] = {
                "label": label,
                "last": val,
                "prev": q.get("prev"),
                "chg": q.get("chg"),
                "pct": q.get("pct"),
                "asOf": utc_today(),
            }
            time.sleep(0.15)
        except Exception as e:
            print(f"  [benchmark] {sym}: {e}", flush=True)
    return out


def fetch_treasury_gov_rates() -> dict | None:
    """Fetch official U.S. Treasury average interest rates from FiscalData API."""
    url = (
        "https://api.fiscaldata.treasury.gov/services/api/fiscal_service/v2/"
        "accounting/od/avg_interest_rates?sort=-record_date&page[size]=50"
    )
    try:
        req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=12) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        rows = payload.get("data") or []
        seen: set[str] = set()
        rates: list[dict] = []
        latest_date = None
        for row in rows:
            sec = row.get("security_desc") or ""
            if sec not in TREASURY_GOV_SECURITIES or sec in seen:
                continue
            rate_raw = row.get("avg_interest_rate_amt")
            try:
                rate_val = round(float(rate_raw), 3)
            except (TypeError, ValueError):
                continue
            rec_date = row.get("record_date")
            if latest_date is None and rec_date:
                latest_date = rec_date
            seen.add(sec)
            rates.append({"security": sec, "rate": rate_val, "date": rec_date})
        # Order cleanly by TREASURY_GOV_SECURITIES
        order = {name: idx for idx, name in enumerate(TREASURY_GOV_SECURITIES)}
        rates.sort(key=lambda r: order.get(r["security"], 99))
        if not rates:
            return None
        return {
            "source": "Treasury.gov FiscalData API",
            "asOf": latest_date,
            "rates": rates,
        }
    except Exception as e:
        print(f"  [treasury.gov] failed: {e}", flush=True)
        return None


def update_funds(data: dict) -> dict:
    funds = data.get("funds") or []
    today = utc_today()
    stats = {
        "backend": "yfinance" if HAS_YFINANCE else "yahoo-v8-price-only",
        "yield_updated": 0,
        "yield_kept": 0,
        "price_updated": 0,
        "aum_updated": 0,
        "manual_skipped": 0,
        "failed": 0,
        "details": [],
    }

    for f in funds:
        ticker = f.get("ticker")
        if not ticker:
            continue
        if f.get("manual"):
            stats["manual_skipped"] += 1
            stats["details"].append(f"{ticker}: manual (kept)")
            continue

        try:
            yq = fetch_yahoo_fund(ticker, category=str(f.get("category") or ""))
            time.sleep(0.25)  # polite pacing
        except Exception as e:
            stats["failed"] += 1
            stats["details"].append(f"{ticker}: FAIL {e}")
            continue

        detail = f"{ticker:5s}:"
        if yq.get("price") is not None:
            prev_px = f.get("price")
            f["price"] = yq["price"]
            f["priceAsOf"] = today
            stats["price_updated"] += 1
            detail += f" px={yq['price']}"
            if prev_px is not None and abs(float(prev_px) - float(yq["price"])) > 1e-6:
                detail += f" (was {prev_px})"

        if yq.get("aum"):
            f["aum"] = yq["aum"]
            stats["aum_updated"] += 1
            detail += f" aum={yq['aum']}"

        if yq.get("expense_ratio") is not None:
            f["expenseRatio"] = yq["expense_ratio"]

        y = yq.get("yield_pct")
        if y is not None:
            prev = f.get("statedYield")
            f["statedYield"] = y
            f["asOf"] = today
            f["yieldSource"] = yq.get("yield_source_override") or "yahoo"
            f["yieldField"] = yq.get("yield_field")
            stats["yield_updated"] += 1
            detail += f" yld={y}% (was {prev})"
        else:
            stats["yield_kept"] += 1
            detail += " yld=kept"
            if yq.get("error"):
                detail += f" [{yq['error']}]"

        stats["details"].append(detail)

    benchmarks = fetch_benchmarks()
    if benchmarks:
        data["benchmarks"] = benchmarks

    tgov = fetch_treasury_gov_rates()
    if tgov:
        data["treasuryGov"] = tgov

    data["updatedAt"] = utc_now_iso()
    data["lastRunStats"] = {
        "backend": stats["backend"],
        "yield_updated": stats["yield_updated"],
        "yield_kept": stats["yield_kept"],
        "price_updated": stats["price_updated"],
        "aum_updated": stats["aum_updated"],
        "manual_skipped": stats["manual_skipped"],
        "failed": stats["failed"],
    }
    return stats


def main() -> int:
    ap = argparse.ArgumentParser(description="Refresh TaxYield Pro unified fund book.")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--path", type=Path, default=FUNDS_PATH)
    args = ap.parse_args()

    if not args.path.exists():
        print(f"missing {args.path}", file=sys.stderr)
        return 1

    data = json.loads(args.path.read_text(encoding="utf-8"))
    stats = update_funds(data)

    print(f"=== TaxYield Pro update_yields ({stats['backend']}) ===")
    for line in stats["details"]:
        print(" ", line)
    print(
        f"yields updated={stats['yield_updated']} kept={stats['yield_kept']} "
        f"prices={stats['price_updated']} aum={stats['aum_updated']} "
        f"manual={stats['manual_skipped']} failed={stats['failed']}"
    )
    if data.get("benchmarks"):
        b_summary = ", ".join(f"{k}={v['last']}%" for k, v in data["benchmarks"].items())
        print(f"benchmarks: {b_summary}")
    if (data.get("treasuryGov") or {}).get("rates"):
        print(
            f"treasury.gov: {len(data['treasuryGov']['rates'])} official rates "
            f"(as of {data['treasuryGov'].get('asOf')})"
        )

    if args.dry_run:
        print("dry-run: not writing")
        return 0

    args.path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    print(f"wrote {args.path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
