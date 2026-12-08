# TaxYield Pro

Unified after-tax fixed-income desk — **stated yield · after-tax yield · tax-equivalent yield (TEY) · duration · expense ratio · AUM · live marks**.

**→ [Open TaxYield Pro](https://21e8-miner.github.io/taxyield-pro/)**

This is the **single canonical version** consolidating all three repositories:

| Source repo | What was merged & upgraded |
|-------------|----------------------------|
| **`taxyield-pro`** | Canonical product, full curve book (0y T-bills → 25y ZROZ), live quote relay (`server.py`), Cloudflare Worker (`edge/`), weekday GitHub Action, stale-yield (>45d) indicator |
| **`fixed-income-dashboard`** | Live Treasury curve tape (`^IRX`, `^FVX`, `^TNX`, `^TYX`, `SGOV`, `JAAA`, `TLT`), hybrid overnight + live feed, insights bar, duration ladder |
| **`treasury-short-duration-scraper`** | Expanded short-duration & credit universe (BIL, SHV, SCHO, FTSD, TFLO, FLRN, FLOT, JPST, MINT, ICSH, GSY, NEAR, FTSM, VUSB, JAAA, CLOA, JBBB, TSP `GFUND`), Expense Ratios, AUM, Category badges, Yield Ranking bar chart, State TEY Matrix, and official **Treasury.gov FiscalData API** integration |

## Key Fixes Over Previous Versions

- **Corrected Tax Math**: Fixed the `taxSavings` bug where total tax paid was previously displayed as "tax savings". TaxYield Pro now separates **After-Tax Yield**, **Tax-Equivalent Yield (TEY)** (properly accounting for federal + state SALT-cap interaction), and **State-Exemption Pickup (bps)**.
- **Configurable Federal Bracket + Optional 3.8% NIIT + BOXX Tax Regimes (STCG / LTCG / 60-40 / Loss Offset)**: No longer hardcoded to 37% federal. Choose `22%–37%`, optional `+3.8% NIIT`, state presets (`0% TX/FL` → `14.8% NYC`), and model **BOXX** across `STCG (≤1y)`, `LTCG (>1y)`, `60/40 (§1256)`, or `Cap-Loss Offset (0%)`.
- **No Double-Counting Expense Ratios**: SEC / Yahoo fund yields are already net of fees; Expense Ratios are displayed transparently rather than subtracted a second time.
- **Data Accuracy Fixes**: Replaced mislabeled `FPA` (Asia-Pacific equity ETF) with `FPNIX` (FPA New Income), corrected `AGG` from 100% exempt to `Partial (44%)`, and corrected `FTSD` to `Partial (55%)`.
- **Zero-Dependency Local Server**: `python3 server.py` works immediately with Python 3 stdlib (concurrent Yahoo v8 chart + Treasury.gov FiscalData proxy) and automatically uses `yfinance` when installed.

## Views

| Tab | What you get |
|-----|--------------|
| **Scatter** | Interactive Yield vs Duration canvas with smart non-overlapping labels, Y-axis switch (`After-Tax` / `TEY` / `Stated`), color by Category or State-Tax status, hover details |
| **Yield Ranking** | Ranked horizontal bar chart comparing After-Tax Yield, TEY, and Stated Yield across the filtered book |
| **Full Book** | Accessible sortable table with search, live prices + daily % change, Stated Yield, After-Tax, TEY, State Pickup (bps), Expense Ratio, Duration, Tax status, AUM, and As-Of freshness |
| **State TEY & Compare** | Multi-state Tax-Equivalent Yield matrix + **Head-to-Head Fund Comparator** with exact breakeven state tax rate calculation |
| **Duration Ladder** | 5-bucket positioning breakdown (`0–0.5y`, `0.5–2y`, `2–5y`, `5–10y`, `10y+`) + official Treasury.gov FiscalData average interest rates |

## Quickstart

```bash
cd taxyield-pro

# Run local live-quote desk server (works with zero external packages)
python3 server.py                 # http://127.0.0.1:8775/

# Refresh data/funds.json (uses yfinance if available, or stdlib price-only fallback)
python3 scripts/update_yields.py
# Or with uv:
uv run --with yfinance --with pandas python3 scripts/update_yields.py

# Optional Cloudflare Worker edge server
npm install && npm run dev:edge
```

### API Endpoints (`server.py` & `edge/worker.js`)

```bash
curl -s http://127.0.0.1:8775/api/health
curl -s 'http://127.0.0.1:8775/api/quotes?symbols=SGOV,JAAA,TLT,^TNX' | python3 -m json.tool
curl -s http://127.0.0.1:8775/api/treasury-rates | python3 -m json.tool
```

## Disclaimer

Not investment advice. Internal research and client discussion only. Confirm yields, expense ratios, and state-tax exemption percentages against official issuer disclosures and your tax advisor. Past performance does not guarantee future results.
