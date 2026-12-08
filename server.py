#!/usr/bin/env python3
"""
TaxYield Pro — unified local quote & Treasury.gov backend.

Serves the TaxYield Pro board, proxies live Yahoo Finance marks (using yfinance when
installed, or fast concurrent stdlib Yahoo v8 chart API with zero dependencies), and
serves official Treasury.gov FiscalData average interest rates.

Usage:
  python3 server.py            # http://127.0.0.1:8775/ (auto-opens browser)
  python3 server.py 8775 --no-open

Endpoints:
  GET /                       -> index.html
  GET /data/<file>            -> static fund book JSON (e.g. data/funds.json)
  GET /api/health             -> {ok, service, backend, cache_size}
  GET /api/quotes?symbols=... -> {quotes: {SYM: {last, prev, chg, pct}}, source, ...}
  GET /api/quote?s=SGOV       -> single-symbol quote
  GET /api/treasury-rates     -> Treasury.gov FiscalData average interest rates
"""

from __future__ import annotations

import concurrent.futures
import json
import math
import sys
import threading
import time
import urllib.parse
import urllib.request
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
HTML_FILE = BASE_DIR / "index.html"
CASH_HTML_FILE = BASE_DIR / "cash.html"
PORT = 8775
CACHE_TTL = 45.0        # seconds — desk board quotes
TREASURY_TTL = 300.0    # seconds — Treasury.gov FiscalData rates

USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)

TREASURY_GOV_SECURITIES = [
    "Treasury Bills",
    "Treasury Floating Rate Notes (FRN)",
    "Treasury Notes",
    "Treasury Bonds",
    "Treasury Inflation-Protected Securities (TIPS)",
    "Total Marketable",
]

_CACHE: dict[str, dict] = {}
_CACHE_LOCK = threading.Lock()
_FETCH_LOCK = threading.Lock()
_TREASURY_CACHE: dict = {"ts": 0.0, "data": None}
_TREASURY_LOCK = threading.Lock()

try:
    import yfinance as yf  # type: ignore
    import pandas as pd  # type: ignore

    HAS_YFINANCE = True
except ImportError:
    yf = None
    pd = None
    HAS_YFINANCE = False


def _parse_symbols(raw: str | None) -> list[str]:
    if not raw:
        return []
    out: list[str] = []
    seen: set[str] = set()
    for part in raw.split(","):
        s = part.strip()
        if not s or s in seen or len(s) > 15:
            continue
        seen.add(s)
        out.append(s)
    return out


def _yahoo_v8_one(symbol: str) -> tuple[str, dict | None]:
    url = (
        f"https://query1.finance.yahoo.com/v8/finance/chart/"
        f"{urllib.parse.quote(symbol, safe='')}?interval=1d&range=5d"
    )
    try:
        req = urllib.request.Request(
            url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"}
        )
        with urllib.request.urlopen(req, timeout=8) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        res = (payload.get("chart") or {}).get("result") or []
        if not res:
            return symbol, None
        meta = res[0].get("meta") or {}
        last = meta.get("regularMarketPrice")
        if last is None:
            return symbol, None
        last_f = float(last)
        if not math.isfinite(last_f) or last_f <= 0:
            return symbol, None
        prev = meta.get("chartPreviousClose") or meta.get("previousClose")
        prev_f = float(prev) if prev is not None else None
        out: dict = {"last": last_f, "prev": prev_f}
        if prev_f is not None and math.isfinite(prev_f) and prev_f != 0:
            chg = last_f - prev_f
            out["chg"] = chg
            out["pct"] = (chg / abs(prev_f)) * 100.0
        return symbol, out
    except Exception:
        return symbol, None


def _pull_yahoo_v8(symbols: list[str]) -> dict[str, dict]:
    out: dict[str, dict] = {}
    if not symbols:
        return out
    workers = min(8, len(symbols))
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as ex:
        for sym, q in ex.map(_yahoo_v8_one, symbols):
            if q:
                out[sym] = q
    return out


def _from_closes(closes) -> dict | None:
    closes = closes.dropna()
    if len(closes) == 0:
        return None
    last = float(closes.iloc[-1])
    prev = float(closes.iloc[-2]) if len(closes) > 1 else None
    if not math.isfinite(last):
        return None
    out: dict = {"last": last, "prev": prev}
    if prev is not None and math.isfinite(prev) and prev != 0:
        out["chg"] = last - prev
        out["pct"] = (out["chg"] / abs(prev)) * 100.0
    return out


def _pull_yfinance(symbols: list[str]) -> dict[str, dict]:
    out: dict[str, dict] = {}
    if not symbols or not HAS_YFINANCE:
        return out
    try:
        data = yf.download(
            symbols,
            period="5d",
            interval="1d",
            group_by="ticker",
            threads=True,
            progress=False,
            auto_adjust=True,
        )
        for sym in symbols:
            try:
                if isinstance(data.columns, pd.MultiIndex):
                    if sym not in data.columns.get_level_values(0):
                        continue
                    closes = data[sym]["Close"]
                else:
                    closes = data["Close"]
                q = _from_closes(closes)
                if q:
                    out[sym] = q
            except Exception:
                continue
    except Exception as e:
        print(f"[quotes] yfinance batch failed: {e}", flush=True)

    missing = [s for s in symbols if s not in out]
    if missing:
        out.update(_pull_yahoo_v8(missing))
    return out


def fetch_quotes(symbols: list[str]) -> tuple[dict[str, dict], str]:
    """Return ({sym: quote}, source_label) using short TTL cache."""
    if not symbols:
        return {}, "empty"

    now = time.time()
    result: dict[str, dict] = {}
    missing: list[str] = []

    with _CACHE_LOCK:
        for s in symbols:
            hit = _CACHE.get(s)
            if hit and now - hit["ts"] <= CACHE_TTL:
                result[s] = dict(hit["q"])
            else:
                missing.append(s)

    if not missing:
        return result, "cache"

    with _FETCH_LOCK:
        now = time.time()
        still: list[str] = []
        with _CACHE_LOCK:
            for s in missing:
                hit = _CACHE.get(s)
                if hit and now - hit["ts"] <= CACHE_TTL:
                    result[s] = dict(hit["q"])
                else:
                    still.append(s)
        if still:
            fresh = _pull_yfinance(still) if HAS_YFINANCE else _pull_yahoo_v8(still)
            ts = time.time()
            with _CACHE_LOCK:
                for s, q in fresh.items():
                    _CACHE[s] = {"ts": ts, "q": q}
                    result[s] = dict(q)

    return result, ("yfinance" if HAS_YFINANCE else "yahoo-v8")


def fetch_treasury_gov_rates() -> dict:
    """Fetch official U.S. Treasury average interest rates from FiscalData API (5m cache)."""
    now = time.time()
    with _TREASURY_LOCK:
        if _TREASURY_CACHE["data"] and now - _TREASURY_CACHE["ts"] <= TREASURY_TTL:
            return dict(_TREASURY_CACHE["data"], cached=True)

    url = (
        "https://api.fiscaldata.treasury.gov/services/api/fiscal_service/v2/"
        "accounting/od/avg_interest_rates?sort=-record_date&page[size]=50"
    )
    req = urllib.request.Request(
        url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"}
    )
    with urllib.request.urlopen(req, timeout=10) as resp:
        payload = json.loads(resp.read().decode("utf-8"))

    seen: set[str] = set()
    rates: list[dict] = []
    latest_date = None
    for row in payload.get("data") or []:
        sec = row.get("security_desc") or ""
        if sec not in TREASURY_GOV_SECURITIES or sec in seen:
            continue
        try:
            rate_val = round(float(row.get("avg_interest_rate_amt")), 3)
        except (TypeError, ValueError):
            continue
        rec_date = row.get("record_date")
        if latest_date is None and rec_date:
            latest_date = rec_date
        seen.add(sec)
        rates.append({"security": sec, "rate": rate_val, "date": rec_date})

    order = {name: i for i, name in enumerate(TREASURY_GOV_SECURITIES)}
    rates.sort(key=lambda r: order.get(r["security"], 99))

    out = {
        "source": "Treasury.gov FiscalData API",
        "asOf": latest_date,
        "rates": rates,
        "cached": False,
    }
    with _TREASURY_LOCK:
        _TREASURY_CACHE["ts"] = time.time()
        _TREASURY_CACHE["data"] = out
    return out


class Handler(BaseHTTPRequestHandler):
    server_version = "TaxYieldPro/3.0"

    def log_message(self, fmt, *args):
        if args and str(args[0]).startswith(("4", "5")):
            super().log_message(fmt, *args)

    def _cors(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Accept")
        self.send_header("Cache-Control", "no-store")

    def do_OPTIONS(self):
        self.send_response(204)
        self._cors()
        self.end_headers()

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)

        if path in ("/api/health", "/health", "/status"):
            with _CACHE_LOCK:
                n = len(_CACHE)
            self._json(
                {
                    "ok": True,
                    "status": "ok",
                    "service": "taxyield-pro",
                    "version": "3.0.0",
                    "port": self.server.server_address[1],
                    "backend": "yfinance" if HAS_YFINANCE else "yahoo-v8",
                    "cache_size": n,
                    "cache_ttl_s": CACHE_TTL,
                }
            )
            return

        if path in ("/api/quotes", "/quotes"):
            symbols = _parse_symbols((qs.get("symbols") or qs.get("s") or [""])[0])
            if not symbols:
                self._json({"error": "missing symbols"}, status=400)
                return
            t0 = time.time()
            quotes, source = fetch_quotes(symbols)
            self._json(
                {
                    "quotes": quotes,
                    "source": source,
                    "requested": len(symbols),
                    "returned": len(quotes),
                    "missing": [s for s in symbols if s not in quotes],
                    "elapsed_ms": int((time.time() - t0) * 1000),
                    "ts": time.time(),
                }
            )
            return

        if path in ("/api/quote", "/quote"):
            sym = (qs.get("s") or qs.get("symbol") or [""])[0].strip()
            if not sym:
                self._json({"error": "missing s"}, status=400)
                return
            quotes, source = fetch_quotes([sym])
            q = quotes.get(sym)
            if not q:
                self._json({"error": "not found", "symbol": sym, "source": source}, status=404)
                return
            self._json({"symbol": sym, "source": source, **q})
            return

        if path in ("/api/treasury-rates", "/api/treasury-data"):
            try:
                self._json(fetch_treasury_gov_rates())
            except Exception as e:
                self._json({"error": str(e), "rates": []}, status=502)
            return

        if path.startswith("/data/"):
            rel = path.lstrip("/")
            target = (BASE_DIR / rel).resolve()
            if not str(target).startswith(str(BASE_DIR.resolve())):
                self.send_error(403)
                return
            if target.is_file():
                body = target.read_bytes()
                ctype = (
                    "application/json; charset=utf-8"
                    if target.suffix == ".json"
                    else "application/octet-stream"
                )
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self._cors()
                self.end_headers()
                self.wfile.write(body)
                return
            self.send_error(404)
            return

        if path in ("/cash", "/cash/", "/cash.html"):
            if not CASH_HTML_FILE.exists():
                self.send_error(404, "cash.html not found")
                return
            body = CASH_HTML_FILE.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self._cors()
            self.end_headers()
            self.wfile.write(body)
            return

        if path in ("/", "/index.html"):
            if not HTML_FILE.exists():
                self.send_error(404, "index.html not found")
                return
            body = HTML_FILE.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self._cors()
            self.end_headers()
            self.wfile.write(body)
            return

        if path == "/favicon.ico":
            self.send_response(204)
            self.end_headers()
            return

        self.send_error(404)

    def _json(self, obj, status=200):
        body = json.dumps(obj, separators=(",", ":")).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self._cors()
        self.end_headers()
        self.wfile.write(body)


def main():
    port = PORT
    for arg in sys.argv[1:]:
        if arg.startswith("-"):
            continue
        try:
            port = int(arg)
            break
        except ValueError:
            pass

    try:
        httpd = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    except OSError:
        port = PORT + 1
        httpd = ThreadingHTTPServer(("127.0.0.1", port), Handler)

    url = f"http://127.0.0.1:{port}/"
    mode = "yfinance" if HAS_YFINANCE else "yahoo-v8 (zero-dep)"
    print("=" * 60)
    print(f"  TaxYield Pro v3 — local desk server ({mode})")
    print(f"  board     {url}")
    print(f"  cash mgmt {url}cash")
    print(f"  health    {url}api/health")
    print(f"  quotes    {url}api/quotes?symbols=SGOV,JAAA,TLT,^TNX")
    print(f"  treasury  {url}api/treasury-rates")
    print("=" * 60, flush=True)

    if "--no-open" not in sys.argv:
        try:
            webbrowser.open(url)
        except Exception:
            pass

    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n[server] stopped")
        httpd.server_close()


if __name__ == "__main__":
    main()
