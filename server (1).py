#!/usr/bin/env python3
"""
ÄngsmonMarket - lokal server.

Gör tre saker:
1. Serverar appen (angsmonmarket.html) till din webbläsare.
2. Proxar live-kurser (Finnhub för USA, Yahoo för svenska .ST-tickers)
   så att webbläsaren slipper CORS-problem och nycklar aldrig syns i
   sidans källkod.
3. Hämtar RIKTIGA fundamenta från SEC EDGAR och skickar dem till Claude
   för en AI-analys - AI:n får bara referera till siffror den fått,
   aldrig hitta på egna.

Använder bara Pythons inbyggda bibliotek - inget att installera.

Kör:  python server.py
Öppna sedan:  http://localhost:8000/angsmonmarket.html
"""
import http.server
import socketserver
import urllib.request
import urllib.parse
import json
import os

PORT = int(os.environ.get("PORT", 8000))
HOST = "0.0.0.0"
CONFIG_FILE = "config.json"
PORTFOLIO_FILE = "portfolio.json"
WATCHLIST_FILE = "watchlist.json"
SEC_CONTACT = "AngsmonMarket dev-test contact@example.com"  # SEC kräver kontaktinfo i User-Agent


def load_config():
    if os.path.exists(CONFIG_FILE):
        try:
            with open(CONFIG_FILE, "r") as f:
                return json.load(f)
        except Exception:
            return {}
    return {}


def save_config(cfg):
    with open(CONFIG_FILE, "w") as f:
        json.dump(cfg, f)


CONFIG = load_config()


def load_portfolio():
    if os.path.exists(PORTFOLIO_FILE):
        try:
            with open(PORTFOLIO_FILE, "r") as f:
                return json.load(f)
        except Exception:
            return []
    return []


def save_portfolio(positions):
    with open(PORTFOLIO_FILE, "w") as f:
        json.dump(positions, f)


PORTFOLIO = load_portfolio()


def load_watchlist():
    if os.path.exists(WATCHLIST_FILE):
        try:
            with open(WATCHLIST_FILE, "r") as f:
                return json.load(f)
        except Exception:
            return []
    return []


def save_watchlist(items):
    with open(WATCHLIST_FILE, "w") as f:
        json.dump(items, f)


WATCHLIST = load_watchlist()


# ===================== Fact Layer: SEC EDGAR =====================

REVENUE_TAGS = [
    "RevenueFromContractWithCustomerExcludingAssessedTax",
    "Revenues",
    "SalesRevenueNet",
]


def sec_get(url):
    req = urllib.request.Request(url, headers={"User-Agent": SEC_CONTACT})
    with urllib.request.urlopen(req, timeout=10) as resp:
        return json.loads(resp.read().decode())


def get_cik_for_ticker(ticker):
    data = sec_get("https://www.sec.gov/files/company_tickers.json")
    ticker_upper = ticker.upper()
    for entry in data.values():
        if entry["ticker"].upper() == ticker_upper:
            return str(entry["cik_str"]).zfill(10)
    return None


def pick_latest_annual(usd_entries):
    annual = [e for e in usd_entries if e.get("form") == "10-K"]
    by_end = {}
    for e in annual:
        existing = by_end.get(e["end"])
        if not existing or e["filed"] > existing["filed"]:
            by_end[e["end"]] = e
    return sorted(by_end.values(), key=lambda e: e["end"], reverse=True)


def fetch_factpack(ticker):
    cik = get_cik_for_ticker(ticker)
    if not cik:
        return {"error": f"Ticker {ticker} hittades inte hos SEC (endast amerikanska bolag)."}

    facts = sec_get(f"https://data.sec.gov/api/xbrl/companyfacts/CIK{cik}.json")
    us_gaap = facts.get("facts", {}).get("us-gaap", {})

    revenue_tag = None
    for tag in REVENUE_TAGS:
        if tag in us_gaap:
            revenue_tag = tag
            break
    if not revenue_tag:
        return {"error": "Ingen känd revenue-tagg hittades för bolaget."}

    annual = pick_latest_annual(us_gaap[revenue_tag]["units"]["USD"])
    if not annual:
        return {"error": "Ingen årsrapport-data hittades."}

    latest = annual[0]
    prior = annual[1] if len(annual) > 1 else None

    growth = None
    if prior and prior["val"]:
        growth = round(((latest["val"] - prior["val"]) / prior["val"]) * 100, 2)

    return {
        "ticker": ticker.upper(),
        "entity_name": facts.get("entityName"),
        "revenue": {
            "value": latest["val"],
            "period_end": latest["end"],
            "source": {"form": latest["form"], "accession": latest["accn"], "filed": latest["filed"]},
        },
        "revenue_prior_year": (
            {"value": prior["val"], "period_end": prior["end"],
             "source": {"form": prior["form"], "accession": prior["accn"], "filed": prior["filed"]}}
            if prior else None
        ),
        "revenue_growth_yoy_pct": growth,
        "gross_margin_pct": "data_saknas",
        "operating_margin_pct": "data_saknas",
        "free_cash_flow": "data_saknas",
        "debt_to_ebitda": "data_saknas",
        "technical_levels": "data_saknas - ingen historisk prisdata inkopplad än",
    }


# ===================== Live quotes =====================

def fetch_quote_finnhub(symbol):
    key = CONFIG.get("finnhub_key")
    if not key:
        return {"error": "ingen API-nyckel sparad"}
    url = (
        "https://finnhub.io/api/v1/quote?"
        f"symbol={urllib.parse.quote(symbol)}&token={urllib.parse.quote(key)}"
    )
    req = urllib.request.Request(url, headers={"User-Agent": "AngsmonMarket/0.1"})
    with urllib.request.urlopen(req, timeout=8) as resp:
        return json.loads(resp.read().decode())


def fetch_quote_yahoo(symbol):
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(symbol)}"
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"})
    with urllib.request.urlopen(req, timeout=8) as resp:
        data = json.loads(resp.read().decode())
    result = (data.get("chart") or {}).get("result")
    if not result:
        return {"error": "ingen data för symbolen (Yahoo)"}
    meta = result[0].get("meta", {})
    price = meta.get("regularMarketPrice")
    prev = meta.get("previousClose") or meta.get("chartPreviousClose")
    if price is None or prev is None:
        return {"error": "ofullständig data från Yahoo"}
    change = price - prev
    change_pct = (change / prev) * 100 if prev else 0
    return {"c": price, "d": change, "dp": change_pct, "pc": prev}


def fetch_quote(symbol):
    try:
        if symbol.upper().endswith(".ST"):
            return fetch_quote_yahoo(symbol)
        return fetch_quote_finnhub(symbol)
    except Exception as e:
        return {"error": str(e)}


# ===================== Sök, historik & nyckeltal (Yahoo) =====================

YAHOO_UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"}


def yahoo_get(url):
    req = urllib.request.Request(url, headers=YAHOO_UA)
    with urllib.request.urlopen(req, timeout=10) as resp:
        return json.loads(resp.read().decode())


def search_symbols(query):
    url = f"https://query1.finance.yahoo.com/v1/finance/search?q={urllib.parse.quote(query)}&quotesCount=8&newsCount=0"
    data = yahoo_get(url)
    matches = []
    for q in data.get("quotes", []):
        if not q.get("symbol"):
            continue
        matches.append({
            "symbol": q.get("symbol"),
            "name": q.get("shortname") or q.get("longname") or "",
            "exchange": q.get("exchDisp") or q.get("exchange") or "",
        })
    return matches


def fmt_large(n):
    if n is None:
        return None
    try:
        n = float(n)
    except Exception:
        return None
    if abs(n) >= 1e12:
        return f"{n/1e12:.2f}T"
    if abs(n) >= 1e9:
        return f"{n/1e9:.2f}B"
    if abs(n) >= 1e6:
        return f"{n/1e6:.2f}M"
    return f"{n:.0f}"


# ===================== Discovery (kurerat universum, ej hela marknaden) =====================

DISCOVERY_UNIVERSE = [
    # Blandade storlekar, medvetet inte bara mega-caps
    "AAPL", "MSFT", "NVDA", "GOOGL", "AMZN",           # large
    "SOFI", "PLTR", "RKLB", "U", "PATH", "AI", "IONQ",  # mid/small, mer volatila
    "ASTS", "JOBY", "ACHR", "LUNR", "RDW", "BBAI",      # small, högre risk
    "CRWD", "DDOG", "NET", "SNOW", "MDB",                # mid, kvalitetstillväxt
    "ENPH", "PLUG", "FCEL",                              # small, energi/cyklisk
]


def classify_cap(market_cap):
    if not market_cap:
        return None
    if market_cap >= 10e9:
        return "large"
    if market_cap >= 2e9:
        return "mid"
    return "small"


def classify_risk(beta):
    if beta is None:
        return None
    if beta < 0.9:
        return "low"
    if beta < 1.5:
        return "medium"
    return "high"


def screen_stock(symbol):
    try:
        stats = fetch_stats_finnhub(symbol)
        quote = fetch_quote(symbol)
        if not stats or not quote or quote.get("error"):
            return None
        market_cap_raw = None
        # fetch_stats_finnhub formaterar redan marketCapFmt, hämta rått värde separat
        key = CONFIG.get("finnhub_key")
        if key:
            url = f"https://finnhub.io/api/v1/stock/metric?symbol={symbol}&metric=all&token={key}"
            req = urllib.request.Request(url, headers={"User-Agent": "AngsmonMarket/0.1"})
            with urllib.request.urlopen(req, timeout=8) as resp:
                raw = json.loads(resp.read().decode()).get("metric", {})
            market_cap_raw = raw.get("marketCapitalization")
            market_cap_raw = market_cap_raw * 1e6 if market_cap_raw else None

        return {
            "ticker": symbol,
            "price": quote.get("c"),
            "changePct": quote.get("dp"),
            "marketCap": market_cap_raw,
            "capBucket": classify_cap(market_cap_raw),
            "pe": stats.get("trailingPE"),
            "beta": stats.get("beta"),
            "riskBucket": classify_risk(stats.get("beta")),
        }
    except Exception:
        return None


def run_screen(cap_filter, risk_filter):
    results = []
    for symbol in DISCOVERY_UNIVERSE:
        row = screen_stock(symbol)
        if not row:
            continue
        if cap_filter != "all" and row["capBucket"] != cap_filter:
            continue
        if risk_filter != "all" and row["riskBucket"] != risk_filter:
            continue
        results.append(row)
    return results


def fetch_stats_finnhub(symbol):
    key = CONFIG.get("finnhub_key")
    if not key:
        return None
    url = f"https://finnhub.io/api/v1/stock/metric?symbol={urllib.parse.quote(symbol)}&metric=all&token={urllib.parse.quote(key)}"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "AngsmonMarket/0.1"})
        with urllib.request.urlopen(req, timeout=8) as resp:
            data = json.loads(resp.read().decode())
        m = data.get("metric") or {}
        if not m:
            return None
        market_cap = m.get("marketCapitalization")
        market_cap = market_cap * 1e6 if market_cap else None  # Finnhub anger i miljoner
        volume = m.get("10DayAverageTradingVolume")
        volume = volume * 1e6 if volume else None
        div_yield = m.get("dividendYieldIndicatedAnnual") or m.get("currentDividendYieldTTM")
        return {
            "trailingPE": m.get("peTTM") or m.get("peExclExtraTTM"),
            "forwardPE": m.get("forwardPE") or "data_saknas",
            "marketCapFmt": fmt_large(market_cap),
            "fiftyTwoWeekHigh": m.get("52WeekHigh"),
            "fiftyTwoWeekLow": m.get("52WeekLow"),
            "volumeFmt": fmt_large(volume),
            "dividendYieldFmt": f"{div_yield:.2f}%" if div_yield else None,
            "beta": m.get("beta"),
        }
    except Exception:
        return None


def fetch_stats(symbol):
    # Amerikanska tickrar: Finnhub (mer pålitlig gratisnivå för nyckeltal)
    if not symbol.upper().endswith(".ST"):
        fh = fetch_stats_finnhub(symbol)
        if fh:
            return fh

    url = (
        f"https://query1.finance.yahoo.com/v10/finance/quoteSummary/{urllib.parse.quote(symbol)}"
        "?modules=summaryDetail,price,defaultKeyStatistics"
    )
    try:
        data = yahoo_get(url)
        result = (data.get("quoteSummary") or {}).get("result")
        if not result:
            return {"error": "ingen data hittad"}
        r = result[0]
        summary = r.get("summaryDetail", {}) or {}
        price = r.get("price", {}) or {}
        keystats = r.get("defaultKeyStatistics", {}) or {}

        def raw(field_dict, key):
            v = field_dict.get(key)
            if isinstance(v, dict):
                return v.get("raw")
            return v

        market_cap = raw(price, "marketCap") or raw(summary, "marketCap")
        volume = raw(summary, "volume")
        div_yield = raw(summary, "dividendYield")

        return {
            "longName": price.get("longName") or price.get("shortName"),
            "exchange": price.get("exchangeName"),
            "currency": price.get("currency"),
            "trailingPE": raw(summary, "trailingPE"),
            "forwardPE": raw(summary, "forwardPE"),
            "marketCapFmt": fmt_large(market_cap),
            "fiftyTwoWeekHigh": raw(summary, "fiftyTwoWeekHigh"),
            "fiftyTwoWeekLow": raw(summary, "fiftyTwoWeekLow"),
            "volumeFmt": fmt_large(volume),
            "dividendYieldFmt": f"{div_yield*100:.2f}%" if div_yield else None,
            "beta": raw(keystats, "beta"),
        }
    except Exception as e:
        return {"error": str(e)}


def fetch_history(symbol, range_, interval):
    url = (
        f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(symbol)}"
        f"?range={range_}&interval={interval}"
    )
    try:
        data = yahoo_get(url)
        result = (data.get("chart") or {}).get("result")
        if not result:
            return {"error": "ingen historik hittad"}
        r = result[0]
        timestamps = r.get("timestamp") or []
        quote = (r.get("indicators", {}).get("quote") or [{}])[0]
        opens = quote.get("open") or []
        highs = quote.get("high") or []
        lows = quote.get("low") or []
        closes = quote.get("close") or []

        candles = []
        for i, t in enumerate(timestamps):
            if i >= len(opens) or opens[i] is None or closes[i] is None:
                continue
            candles.append({
                "time": t,
                "open": round(opens[i], 4),
                "high": round(highs[i], 4),
                "low": round(lows[i], 4),
                "close": round(closes[i], 4),
            })
        return {"candles": candles}
    except Exception as e:
        return {"error": str(e)}


# ===================== Claude API (AI-analys) =====================

ANALYSIS_SYSTEM_PROMPT = """Du är en AI equity research-analytiker i systemet ÄngsmonMarket.

STRIKT REGEL: Du får ENDAST referera till siffror som finns i FACTS-blocket du får.
Om ett fält är "data_saknas" ska du INTE gissa eller uppskatta ett värde - skriv
tydligt att det saknas underlag. Hitta aldrig på siffror.
"""

FUNDAMENTAL_PROMPT = ANALYSIS_SYSTEM_PROMPT + """
Du är FUNDAMENTAL-ANALYTIKERN. Läs FACTS och LIVE QUOTE och skriv ett kort
första utkast (3-5 meningar, svenska) om bolagets fundamentala läge. Var
tydlig med vilka fält som saknas underlag. Svara med ren text, ingen JSON.
"""

BULL_PROMPT = ANALYSIS_SYSTEM_PROMPT + """
Du är BULL-ANALYTIKERN. Bygg det starkast möjliga caset FÖR att äga aktien,
men ENDAST baserat på FACTS och det fundamentala utkastet du får. Om
underlaget är svagt, säg det - hitta inte på styrka som inte finns. Svara
med ren text (3-5 meningar), ingen JSON.
"""

BEAR_PROMPT = ANALYSIS_SYSTEM_PROMPT + """
Du är BEAR-ANALYTIKERN (skeptikern). Din uppgift är att aktivt leta efter
svagheter - både i bull-caset du får och i själva FACTS. Var extra
uppmärksam på: saknade nyckeltal som göms bakom en stark rubrik, tecken på
att caset bygger på hype snarare än fundamenta, och möjliga value traps.
Svara med ren text (3-5 meningar), ingen JSON.
"""

FACTCHECK_PROMPT = ANALYSIS_SYSTEM_PROMPT + """
Du är FACT CHECKER. Du får FACTS samt Bull- och Bear-analytikernas texter.
Din enda uppgift: identifiera om Bull eller Bear har nämnt någon siffra
(procent, belopp, kvot) som INTE går att spåra till FACTS. Lista sådana
i så fall kort. Om inga problem hittas, svara exakt: "Inga problem hittade."
Svara med ren text, ingen JSON.
"""

FINAL_PROMPT = ANALYSIS_SYSTEM_PROMPT + """
Du är FINAL ANALYST (domaren). Du får FACTS, LIVE QUOTE, det fundamentala
utkastet, Bull-caset, Bear-caset och Fact Checkerns anmärkningar. Väg ihop
allt till ett slutgiltigt beslut. Om Fact Checker flaggat ett problem ska
du bortse från den siffran i ditt svar.

Svara ENDAST med ett giltigt JSON-objekt (ingen markdown, inga ```-block,
ingen text före eller efter), med exakt dessa fält:

{
  "verdict": "LONG" | "HOLD" | "SHORT",
  "confidence": "Low" | "Medium" | "High",
  "summary": "Kort sammanfattning på svenska, 2-4 meningar.",
  "time_horizon": "t.ex. 3-6 månader",
  "stop_loss": "Ange ENDAST om underlag finns, annars 'Data saknas - kräver teknisk analys (ej inkopplat än)'",
  "main_catalyst": "Kort text eller 'Data saknas'",
  "main_risk": "Kort text",
  "what_would_change_my_mind": "Kort text",
  "fundamental_analysis": "Några meningar baserat ENDAST på FACTS.",
  "bull_case": "Sammanfattad bull-tes efter fact-check.",
  "bear_case": "Sammanfattad bear-tes efter fact-check.",
  "debate_notes": "1-2 meningar om vad Fact Checker flaggade, eller 'Inga problem hittade.'",
  "caveats": "Var tydlig med att detta är en begränsad analys pga ofullständig datatäckning."
}
"""


def claude_text(api_key, system, content, max_tokens=500):
    payload = {
        "model": "claude-sonnet-5",
        "max_tokens": max_tokens,
        "system": system,
        "messages": [{"role": "user", "content": content}],
    }
    req = urllib.request.Request(
        "https://api.anthropic.com/v1/messages",
        data=json.dumps(payload).encode(),
        headers={
            "Content-Type": "application/json",
            "x-api-key": api_key,
            "anthropic-version": "2023-06-01",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=45) as resp:
        data = json.loads(resp.read().decode())
    return "".join(b["text"] for b in data.get("content", []) if b.get("type") == "text").strip()


def call_claude(api_key, facts, quote, user_criteria=None):
    facts_block = (
        "FACTS (verifierad data, källa SEC EDGAR + live marknadsdata):\n"
        + json.dumps(facts, ensure_ascii=False, indent=2)
        + "\n\nLIVE QUOTE:\n"
        + json.dumps(quote, ensure_ascii=False, indent=2)
    )
    criteria_block = f"\n\nANVÄNDARENS KRITERIER: {user_criteria}" if user_criteria else ""

    # Agent 1: Fundamental Analyst
    fundamental = claude_text(api_key, FUNDAMENTAL_PROMPT, facts_block + criteria_block)

    # Agent 2: Bull Analyst
    bull = claude_text(
        api_key, BULL_PROMPT,
        facts_block + criteria_block + f"\n\nFUNDAMENTALT UTKAST:\n{fundamental}"
    )

    # Agent 3: Bear Analyst
    bear = claude_text(
        api_key, BEAR_PROMPT,
        facts_block + criteria_block + f"\n\nBULL-CASE ATT UTMANA:\n{bull}"
    )

    # Agent 4: Fact Checker
    factcheck = claude_text(
        api_key, FACTCHECK_PROMPT,
        facts_block + f"\n\nBULL-CASE:\n{bull}\n\nBEAR-CASE:\n{bear}",
        max_tokens=300,
    )

    # Agent 5: Final Analyst (domare) - enda som svarar i JSON
    final_raw = claude_text(
        api_key, FINAL_PROMPT,
        facts_block + criteria_block
        + f"\n\nFUNDAMENTALT UTKAST:\n{fundamental}"
        + f"\n\nBULL-CASE:\n{bull}\n\nBEAR-CASE:\n{bear}"
        + f"\n\nFACT CHECKER:\n{factcheck}",
        max_tokens=1200,
    )
    raw = final_raw
    if raw.startswith("```"):
        raw = raw.strip("`")
        if raw.lower().startswith("json"):
            raw = raw[4:]
    return json.loads(raw)


# ===================== HTTP handler =====================

class Handler(http.server.SimpleHTTPRequestHandler):
    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path == "/api/quote":
            self.handle_quote(parsed)
        elif parsed.path == "/api/status":
            self.handle_status()
        elif parsed.path == "/api/search":
            self.handle_search(parsed)
        elif parsed.path == "/api/stats":
            self.handle_stats(parsed)
        elif parsed.path == "/api/history":
            self.handle_history(parsed)
        elif parsed.path == "/api/portfolio":
            self.send_json({"positions": PORTFOLIO})
        elif parsed.path == "/api/watchlist":
            self.send_json({"items": WATCHLIST})
        elif parsed.path == "/api/screen":
            self.handle_screen(parsed)
        else:
            super().do_GET()

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path == "/api/save-key":
            self.handle_save_key()
        elif parsed.path == "/api/analyze":
            self.handle_analyze()
        elif parsed.path == "/api/discover":
            self.handle_discover()
        elif parsed.path == "/api/portfolio/add":
            self.handle_portfolio_add()
        elif parsed.path == "/api/portfolio/remove":
            self.handle_portfolio_remove()
        elif parsed.path == "/api/watchlist/add":
            self.handle_watchlist_add()
        elif parsed.path == "/api/watchlist/remove":
            self.handle_watchlist_remove()
        else:
            self.send_json({"error": "unknown endpoint"}, status=404)

    def handle_watchlist_add(self):
        length = int(self.headers.get("Content-Length", 0))
        try:
            body = json.loads(self.rfile.read(length).decode())
            ticker = (body.get("ticker") or "").strip().upper()
            if not ticker:
                self.send_json({"error": "ticker krävs"}, status=400)
                return
            if any(i["ticker"] == ticker for i in WATCHLIST):
                self.send_json({"error": f"{ticker} bevakas redan"}, status=400)
                return
            new_id = (max([i["id"] for i in WATCHLIST], default=0)) + 1
            WATCHLIST.append({"id": new_id, "ticker": ticker})
            save_watchlist(WATCHLIST)
            self.send_json({"items": WATCHLIST})
        except Exception as e:
            self.send_json({"error": str(e)}, status=400)

    def handle_watchlist_remove(self):
        length = int(self.headers.get("Content-Length", 0))
        try:
            body = json.loads(self.rfile.read(length).decode())
            item_id = int(body.get("id"))
            global WATCHLIST
            WATCHLIST[:] = [i for i in WATCHLIST if i["id"] != item_id]
            save_watchlist(WATCHLIST)
            self.send_json({"items": WATCHLIST})
        except Exception as e:
            self.send_json({"error": str(e)}, status=400)

    def handle_discover(self):
        length = int(self.headers.get("Content-Length", 0))
        try:
            body = json.loads(self.rfile.read(length).decode())
            cap_filter = body.get("cap", "all")
            risk_filter = body.get("risk", "all")
            criteria = (body.get("criteria") or "").strip()

            api_key = CONFIG.get("anthropic_key")
            if not api_key:
                self.send_json({"error": "ingen Anthropic-nyckel sparad"}, status=400)
                return

            candidates = run_screen(cap_filter, risk_filter)
            if not candidates:
                self.send_json({"results": [], "note": "inga träffar i det kurerade universumet med dessa filter"})
                return

            # Sortera på absolut dagsrörelse som enkel "vad är intressant just nu"-proxy,
            # ta topp 3 - vi kör INTE dyr AI-analys på alla 30 för att hålla nere kostnad.
            candidates.sort(key=lambda r: abs(r.get("changePct") or 0), reverse=True)
            top = candidates[:3]

            results = []
            for c in top:
                facts = fetch_factpack(c["ticker"])
                if "error" in facts:
                    results.append({"ticker": c["ticker"], "error": facts["error"]})
                    continue
                quote = fetch_quote(c["ticker"])
                try:
                    analysis = call_claude(api_key, facts, quote, user_criteria=criteria)
                    results.append({"ticker": c["ticker"], "facts": facts, "quote": quote, "analysis": analysis})
                except Exception as e:
                    results.append({"ticker": c["ticker"], "error": str(e)})

            self.send_json({"results": results})
        except Exception as e:
            self.send_json({"error": str(e)}, status=500)

    def handle_portfolio_add(self):
        length = int(self.headers.get("Content-Length", 0))
        try:
            body = json.loads(self.rfile.read(length).decode())
            ticker = (body.get("ticker") or "").strip().upper()
            quantity = float(body.get("quantity"))
            avg_price = float(body.get("avgPrice"))
            if not ticker or quantity <= 0 or avg_price <= 0:
                self.send_json({"error": "ogiltiga värden"}, status=400)
                return
            new_id = (max([p["id"] for p in PORTFOLIO], default=0)) + 1
            PORTFOLIO.append({"id": new_id, "ticker": ticker, "quantity": quantity, "avgPrice": avg_price})
            save_portfolio(PORTFOLIO)
            self.send_json({"positions": PORTFOLIO})
        except Exception as e:
            self.send_json({"error": str(e)}, status=400)

    def handle_portfolio_remove(self):
        length = int(self.headers.get("Content-Length", 0))
        try:
            body = json.loads(self.rfile.read(length).decode())
            pos_id = int(body.get("id"))
            global PORTFOLIO
            PORTFOLIO[:] = [p for p in PORTFOLIO if p["id"] != pos_id]
            save_portfolio(PORTFOLIO)
            self.send_json({"positions": PORTFOLIO})
        except Exception as e:
            self.send_json({"error": str(e)}, status=400)

    def handle_status(self):
        self.send_json({
            "hasFinnhubKey": bool(CONFIG.get("finnhub_key")),
            "hasAnthropicKey": bool(CONFIG.get("anthropic_key")),
        })

    def handle_save_key(self):
        length = int(self.headers.get("Content-Length", 0))
        try:
            body = json.loads(self.rfile.read(length).decode())
            key_type = body.get("type", "finnhub")
            key = (body.get("key") or "").strip()
            if not key:
                self.send_json({"error": "tom nyckel"}, status=400)
                return
            field = "anthropic_key" if key_type == "anthropic" else "finnhub_key"
            CONFIG[field] = key
            save_config(CONFIG)
            self.send_json({"ok": True})
        except Exception as e:
            self.send_json({"error": str(e)}, status=400)

    def handle_quote(self, parsed):
        params = urllib.parse.parse_qs(parsed.query)
        symbol = params.get("symbol", [None])[0]
        if not symbol:
            self.send_json({"error": "symbol krävs"}, status=400)
            return
        self.send_json(fetch_quote(symbol))

    def handle_search(self, parsed):
        params = urllib.parse.parse_qs(parsed.query)
        q = params.get("q", [None])[0]
        if not q:
            self.send_json({"matches": []})
            return
        try:
            self.send_json({"matches": search_symbols(q)})
        except Exception as e:
            self.send_json({"error": str(e)}, status=502)

    def handle_stats(self, parsed):
        params = urllib.parse.parse_qs(parsed.query)
        symbol = params.get("symbol", [None])[0]
        if not symbol:
            self.send_json({"error": "symbol krävs"}, status=400)
            return
        self.send_json(fetch_stats(symbol))

    def handle_history(self, parsed):
        params = urllib.parse.parse_qs(parsed.query)
        symbol = params.get("symbol", [None])[0]
        range_ = params.get("range", ["6mo"])[0]
        interval = params.get("interval", ["1d"])[0]
        if not symbol:
            self.send_json({"error": "symbol krävs"}, status=400)
            return
        self.send_json(fetch_history(symbol, range_, interval))

    def handle_screen(self, parsed):
        params = urllib.parse.parse_qs(parsed.query)
        cap_filter = params.get("cap", ["all"])[0]
        risk_filter = params.get("risk", ["all"])[0]
        if not CONFIG.get("finnhub_key"):
            self.send_json({"error": "ingen Finnhub-nyckel sparad - krävs för screening"}, status=400)
            return
        try:
            self.send_json({"results": run_screen(cap_filter, risk_filter)})
        except Exception as e:
            self.send_json({"error": str(e)}, status=500)

    def handle_analyze(self):
        length = int(self.headers.get("Content-Length", 0))
        try:
            body = json.loads(self.rfile.read(length).decode())
            ticker = (body.get("ticker") or "").strip().upper()
            if not ticker:
                self.send_json({"error": "ticker krävs"}, status=400)
                return

            api_key = CONFIG.get("anthropic_key")
            if not api_key:
                self.send_json({"error": "ingen Anthropic-nyckel sparad"}, status=400)
                return

            facts = fetch_factpack(ticker)
            if "error" in facts:
                self.send_json({"error": facts["error"]}, status=502)
                return

            quote = fetch_quote(ticker)

            analysis = call_claude(api_key, facts, quote)
            self.send_json({"facts": facts, "quote": quote, "analysis": analysis})
        except urllib.error.HTTPError as e:
            body = e.read().decode(errors="ignore")
            self.send_json({"error": f"Claude API-fel ({e.code}): {body[:300]}"}, status=502)
        except Exception as e:
            self.send_json({"error": str(e)}, status=500)

    def send_json(self, obj, status=200):
        body = json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *args):
        pass

    def end_headers(self):
        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
        super().end_headers()


class ThreadingHTTPServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
    daemon_threads = True
    allow_reuse_address = True


with ThreadingHTTPServer((HOST, PORT), Handler) as httpd:
    print(f"ÄngsmonMarket körs på port {PORT}")
    print("Tryck Ctrl+C för att stänga av.")
    httpd.serve_forever()
