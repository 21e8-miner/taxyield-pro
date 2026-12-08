/**
 * TaxYield Pro — Cloudflare Worker (v3)
 * Serves static board assets + live Yahoo Finance quote proxy + Treasury.gov FiscalData proxy.
 */

const UA =
  "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36";

const quoteCache = new Map(); // symbol -> { ts, q }
const QUOTE_TTL_MS = 45_000;
const TREASURY_TTL_MS = 300_000;
let treasuryCache = { ts: 0, data: null };

const TREASURY_SECURITIES = [
  "Treasury Bills",
  "Treasury Floating Rate Notes (FRN)",
  "Treasury Notes",
  "Treasury Bonds",
  "Treasury Inflation-Protected Securities (TIPS)",
  "Total Marketable",
];

function json(data, status = 200) {
  return new Response(JSON.stringify(data), {
    status,
    headers: {
      "content-type": "application/json; charset=utf-8",
      "access-control-allow-origin": "*",
      "cache-control": "no-store",
    },
  });
}

function parseSymbols(raw) {
  if (!raw) return [];
  const out = [];
  const seen = new Set();
  for (const part of String(raw).split(",")) {
    const s = part.trim();
    if (!s || seen.has(s)) continue;
    if (!/^[A-Za-z0-9.^=-]{1,15}$/.test(s)) continue;
    seen.add(s);
    out.push(s);
  }
  return out;
}

async function yahooQuote(symbol) {
  const url = `https://query1.finance.yahoo.com/v8/finance/chart/${encodeURIComponent(
    symbol
  )}?interval=1d&range=5d`;
  const res = await fetch(url, {
    headers: { "User-Agent": UA, Accept: "application/json" },
    signal: AbortSignal.timeout(8_000),
  });
  if (!res.ok) throw new Error(`yahoo ${res.status}`);
  const data = await res.json();
  const meta = data?.chart?.result?.[0]?.meta;
  const last = Number(meta?.regularMarketPrice);
  if (!Number.isFinite(last) || last <= 0) throw new Error("no price");
  const prev = Number(meta?.chartPreviousClose || meta?.previousClose) || last;
  const chg = last - prev;
  const pct = prev ? (chg / Math.abs(prev)) * 100 : null;
  return { last, prev, chg, pct };
}

async function quotesFor(symbols) {
  const now = Date.now();
  const out = {};
  const missing = [];
  for (const s of symbols) {
    const hit = quoteCache.get(s);
    if (hit && now - hit.ts < QUOTE_TTL_MS) out[s] = hit.q;
    else missing.push(s);
  }
  const conc = 6;
  let i = 0;
  async function worker() {
    while (i < missing.length) {
      const idx = i++;
      const s = missing[idx];
      try {
        const q = await yahooQuote(s);
        quoteCache.set(s, { ts: Date.now(), q });
        out[s] = q;
      } catch (err) {
        console.warn(JSON.stringify({ event: "quote_miss", symbol: s, error: String(err) }));
      }
    }
  }
  await Promise.all(
    Array.from({ length: Math.min(conc, Math.max(1, missing.length)) }, () => worker())
  );
  return out;
}

async function fetchTreasuryRates() {
  const now = Date.now();
  if (treasuryCache.data && now - treasuryCache.ts < TREASURY_TTL_MS) {
    return { ...treasuryCache.data, cached: true };
  }
  const url =
    "https://api.fiscaldata.treasury.gov/services/api/fiscal_service/v2/accounting/od/avg_interest_rates?sort=-record_date&page[size]=50";
  const res = await fetch(url, {
    headers: { "User-Agent": UA, Accept: "application/json" },
    signal: AbortSignal.timeout(10_000),
  });
  if (!res.ok) throw new Error(`treasury.gov ${res.status}`);
  const payload = await res.json();
  const seen = new Set();
  const rates = [];
  let latestDate = null;
  for (const row of payload?.data || []) {
    const sec = row.security_desc || "";
    if (!TREASURY_SECURITIES.includes(sec) || seen.has(sec)) continue;
    const rate = Number(row.avg_interest_rate_amt);
    if (!Number.isFinite(rate)) continue;
    if (!latestDate && row.record_date) latestDate = row.record_date;
    seen.add(sec);
    rates.push({ security: sec, rate: Math.round(rate * 1000) / 1000, date: row.record_date });
  }
  rates.sort(
    (a, b) => TREASURY_SECURITIES.indexOf(a.security) - TREASURY_SECURITIES.indexOf(b.security)
  );
  const out = {
    source: "Treasury.gov FiscalData API",
    asOf: latestDate,
    rates,
    cached: false,
  };
  treasuryCache = { ts: Date.now(), data: out };
  return out;
}

export default {
  async fetch(request, env) {
    if (request.method === "OPTIONS") {
      return new Response(null, {
        headers: {
          "access-control-allow-origin": "*",
          "access-control-allow-methods": "GET,OPTIONS",
          "access-control-allow-headers": "*",
        },
      });
    }

    const url = new URL(request.url);

    if (url.pathname === "/api/health") {
      return json({
        ok: true,
        service: "taxyield-pro",
        version: "3.0.0",
        product: "TaxYield Pro",
        backend: "yahoo-edge",
        cache_size: quoteCache.size,
      });
    }

    if (url.pathname === "/api/quotes") {
      const symbols = parseSymbols(url.searchParams.get("symbols"));
      if (!symbols.length) return json({ quotes: {}, returned: 0 });
      try {
        const quotes = await quotesFor(symbols);
        return json({
          quotes,
          returned: Object.keys(quotes).length,
          source: "yahoo-edge",
          cached: true,
        });
      } catch (e) {
        console.error(JSON.stringify({ event: "quotes_error", error: e.message }));
        return json({ error: e.message, quotes: {} }, 502);
      }
    }

    if (url.pathname === "/api/quote") {
      const s = url.searchParams.get("s") || url.searchParams.get("symbol");
      const symbols = parseSymbols(s);
      if (!symbols.length) return json({ error: "symbol required" }, 400);
      const quotes = await quotesFor(symbols);
      return json({ quote: quotes[symbols[0]] || null, symbol: symbols[0] });
    }

    if (url.pathname === "/api/treasury-rates" || url.pathname === "/api/treasury-data") {
      try {
        const data = await fetchTreasuryRates();
        return json(data);
      } catch (e) {
        console.error(JSON.stringify({ event: "treasury_error", error: e.message }));
        return json({ error: e.message, rates: [] }, 502);
      }
    }

    if (env.ASSETS) return env.ASSETS.fetch(request);
    return new Response("TaxYield Pro — assets missing", { status: 500 });
  },
};
