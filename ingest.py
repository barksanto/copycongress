"""Pull insider (SEC Form 4) and congressional trades into SQLite.

Usage:
  python ingest.py insiders --days 3      # last N business days of Form 4s
  python ingest.py congress               # via CONGRESS_API_URL (see README)
  python ingest.py house-index --year 2026  # free House Clerk PTR filing list (links only)
  python ingest.py export                 # write docs/data/*.json for the static site
"""
import argparse, datetime as dt, io, json, os, re, sqlite3, sys, time, urllib.request, zipfile
import xml.etree.ElementTree as ET

DB = os.environ.get("DB_PATH", "data/trades.db")
os.makedirs(os.path.dirname(DB) or ".", exist_ok=True)
UA = os.environ.get("SEC_USER_AGENT", "CopyCongress you@example.com")  # SEC requires a real contact

def get(url, headers=None):
    req = urllib.request.Request(url, headers={"User-Agent": UA, **(headers or {})})
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.read()

def db():
    c = sqlite3.connect(DB)
    c.executescript("""
    CREATE TABLE IF NOT EXISTS insider_trades(
      accession TEXT, line INT, ticker TEXT, issuer TEXT, owner TEXT, role TEXT,
      code TEXT, direction TEXT, shares REAL, price REAL, value REAL,
      trade_date TEXT, filed_date TEXT, url TEXT, PRIMARY KEY(accession, line));
    CREATE TABLE IF NOT EXISTS congress_trades(id TEXT PRIMARY KEY, politician TEXT, party TEXT, chamber TEXT,
      ticker TEXT, asset TEXT, type TEXT, owner TEXT, amount_min REAL, amount_max REAL,
      trade_date TEXT, disclosed_date TEXT, url TEXT);
    CREATE TABLE IF NOT EXISTS member_committees(name TEXT, committee TEXT, PRIMARY KEY(name, committee));
    CREATE TABLE IF NOT EXISTS fec_candidates(name TEXT PRIMARY KEY, committee_id TEXT);
    CREATE TABLE IF NOT EXISTS fec_pac(name TEXT, ticker TEXT, total REAL, n INT, url TEXT, checked TEXT, PRIMARY KEY(name, ticker));
    CREATE TABLE IF NOT EXISTS px(ticker TEXT, date TEXT, close REAL, PRIMARY KEY(ticker, date));
    CREATE TABLE IF NOT EXISTS ticker_sic(ticker TEXT PRIMARY KEY, sic INT, sic_desc TEXT);
    CREATE TABLE IF NOT EXISTS house_filings(
      doc_id TEXT PRIMARY KEY, name TEXT, district TEXT, filed_date TEXT, url TEXT);
    """)
    try: c.execute("ALTER TABLE insider_trades ADD COLUMN owned_after REAL")
    except sqlite3.OperationalError: pass
    return c

# ---------- SEC Form 4 ----------
CODES = {"P": "buy", "S": "sell", "A": "award", "M": "option exercise", "F": "tax withholding", "G": "gift"}

def txt(el, path):
    n = el.find(path)
    return n.text.strip() if n is not None and n.text else None

def parse_form4(xml, accession, filed, url):
    root = ET.fromstring(xml)
    ticker = (txt(root, "issuer/issuerTradingSymbol") or "").upper()
    if ticker in ("NONE", "N/A", "NA", "-", ""): ticker = None
    issuer = txt(root, "issuer/issuerName")
    owner = txt(root, "reportingOwner/reportingOwnerId/rptOwnerName")
    rel = root.find("reportingOwner/reportingOwnerRelationship")
    roles = []
    if rel is not None:
        if txt(rel, "isDirector") in ("1", "true"): roles.append("Director")
        if txt(rel, "isOfficer") in ("1", "true"): roles.append(txt(rel, "officerTitle") or "Officer")
        if txt(rel, "isTenPercentOwner") in ("1", "true"): roles.append("10% Owner")
    rows = []
    for i, t in enumerate(root.findall("nonDerivativeTable/nonDerivativeTransaction")):
        code = txt(t, "transactionCoding/transactionCode")
        shares = float(txt(t, "transactionAmounts/transactionShares/value") or 0)
        price = float(txt(t, "transactionAmounts/transactionPricePerShare/value") or 0)
        after = txt(t, "postTransactionAmounts/sharesOwnedFollowingTransaction/value")
        rows.append((accession, i, ticker, issuer, owner, ", ".join(roles), code,
                     CODES.get(code, code), shares, price, shares * price,
                     txt(t, "transactionDate/value"), filed, url, float(after) if after else None))
    return rows

def ingest_insiders(days):
    c, d, done = db(), dt.date.today(), 0
    while done < days:
        d -= dt.timedelta(days=1)
        if d.weekday() >= 5: continue
        done += 1
        q = (d.month - 1) // 3 + 1
        idx = f"https://www.sec.gov/Archives/edgar/daily-index/{d.year}/QTR{q}/form.{d:%Y%m%d}.idx"
        try: lines = get(idx).decode("latin-1").splitlines()
        except Exception as e: print("skip", d, e); continue
        for ln in lines:
            if not ln.startswith("4 "): continue
            path = re.split(r"\s{2,}", ln.strip())[-1]
            url = "https://www.sec.gov/Archives/" + path
            acc = path.rsplit("/", 1)[-1].replace(".txt", "")
            if c.execute("SELECT 1 FROM insider_trades WHERE accession=?", (acc,)).fetchone(): continue
            time.sleep(0.12)  # stay under SEC's 10 req/s
            try:
                raw = get(url).decode("utf-8", "ignore")
                m = re.search(r"<XML>\s*(.*?)\s*</XML>", raw, re.S)
                if m: c.executemany("INSERT OR IGNORE INTO insider_trades(accession,line,ticker,issuer,owner,role,code,direction,shares,price,value,trade_date,filed_date,url,owned_after) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                                    parse_form4(m.group(1), acc, d.isoformat(), url))
            except Exception as e: print("err", url, e)
        c.commit(); print("done", d)

# ---------- Congress ----------
def ingest_congress():
    """Generic adapter for a congress-trades JSON API (list or {data:[...]}).
    Field names are matched against several common schemas (Eulerpool, FMP-style, etc.)."""
    url = os.environ.get("CONGRESS_API_URL")
    if not url: sys.exit("Set CONGRESS_API_URL (see README)")
    if "limit=" not in url: url += ("&" if "?" in url else "?") + "limit=1000"
    data = json.loads(get(url))
    if isinstance(data, dict): data = data.get("data") or data.get("results") or []
    pick = lambda r, *ks: next((r[k] for k in ks if r.get(k) not in (None, "")), None)
    num = lambda v: float(v) if v not in (None, "") else None
    c = db()
    cols = [x[1] for x in c.execute("PRAGMA table_info(congress_trades)")]
    if "party" not in cols:
        c.execute("DROP TABLE congress_trades")
        c.execute("""CREATE TABLE congress_trades(id TEXT PRIMARY KEY, politician TEXT, party TEXT, chamber TEXT,
                     ticker TEXT, asset TEXT, type TEXT, owner TEXT, amount_min REAL, amount_max REAL,
                     trade_date TEXT, disclosed_date TEXT, url TEXT)""")
    for r in data:
        rid = str(pick(r, "id", "source_id") or "|".join(str(r.get(k)) for k in sorted(r)))
        c.execute("INSERT OR REPLACE INTO congress_trades VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)", (
            rid, pick(r, "politician", "representative", "senator", "name"), pick(r, "party"),
            (pick(r, "chamber") or "").title() or None, pick(r, "symbol", "ticker"),
            pick(r, "asset_description", "assetDescription", "asset"),
            (pick(r, "tx_type", "type", "transactionType") or "").lower() or None, pick(r, "owner"),
            num(pick(r, "tx_amount_low", "amountMin", "amount_min")), num(pick(r, "tx_amount_high", "amountMax", "amount_max")),
            pick(r, "tx_date", "transactionDate", "transaction_date"), pick(r, "filing_date", "disclosureDate", "disclosure_date"),
            pick(r, "source_url", "link", "url")))
    c.commit(); print(len(data), "congress rows")

def ingest_house_index(year):
    """Free, official: list of House PTR filings with PDF links (no per-trade rows)."""
    z = zipfile.ZipFile(io.BytesIO(get(f"https://disclosures-clerk.house.gov/public_disc/financial-pdfs/{year}FD.zip")))
    root = ET.fromstring(z.read(f"{year}FD.xml"))
    c, n = db(), 0
    for m in root.findall("Member"):
        if txt(m, "FilingType") != "P": continue
        doc = txt(m, "DocID")
        name = " ".join(filter(None, [txt(m, "First"), txt(m, "Last")]))
        fd = txt(m, "FilingDate") or ""
        try: fd = dt.datetime.strptime(fd, "%m/%d/%Y").date().isoformat()
        except ValueError: pass
        c.execute("INSERT OR IGNORE INTO house_filings VALUES(?,?,?,?,?)",
                  (doc, name, txt(m, "StateDst"), fd,
                   f"https://disclosures-clerk.house.gov/public_disc/ptr-pdfs/{year}/{doc}.pdf"))
        n += 1
    c.commit(); print(n, "House PTR filings")

# ---------- Committees & industries ("trades what they regulate") ----------
LEG = "https://unitedstates.github.io/congress-legislators/"
norm = lambda n: re.sub(r"[^a-z ]", "", re.sub(r"\b[a-z]\.? ", " ", (n or "").lower())).split()

def ingest_committees():
    """Map each member (by several name spellings) to their current committees. Free, no key."""
    comms = {c["thomas_id"]: c["name"] for c in json.loads(get(LEG + "committees-current.json"))}
    members = json.loads(get(LEG + "committee-membership-current.json"))
    names = {}
    for l in json.loads(get(LEG + "legislators-current.json")):
        n = l["name"]
        names[l["id"]["bioguide"]] = {n.get("official_full", ""), f'{n["first"]} {n["last"]}', f'{n.get("nickname", n["first"])} {n["last"]}'}
    c = db(); c.execute("DELETE FROM member_committees")
    for cid, people in members.items():
        if cid not in comms: continue  # top-level committees only
        for m in people:
            for nm in names.get(m.get("bioguide"), {m.get("name", "")}):
                if nm.strip(): c.execute("INSERT OR IGNORE INTO member_committees VALUES(?,?)", (" ".join(norm(nm)), comms[cid]))
    c.commit(); print(c.execute("SELECT COUNT(DISTINCT committee) FROM member_committees").fetchone()[0], "committees")

def ingest_sectors():
    """SEC industry (SIC) code for each traded ticker, cached. Free, needs SEC_USER_AGENT."""
    c = db()
    tick = {v["ticker"]: v["cik_str"] for v in json.loads(get("https://www.sec.gov/files/company_tickers.json")).values()}
    todo = [t for (t,) in c.execute("SELECT DISTINCT ticker FROM congress_trades WHERE ticker IS NOT NULL "
                                    "AND ticker NOT IN (SELECT ticker FROM ticker_sic)")]
    for t in todo:
        cik = tick.get(t.upper().replace(".", "-"))
        sic, desc = None, None
        if cik:
            time.sleep(0.12)
            try:
                d = json.loads(get(f"https://data.sec.gov/submissions/CIK{cik:010d}.json"))
                sic, desc = int(d.get("sic") or 0) or None, d.get("sicDescription")
            except Exception as e: print("sic err", t, e)
        c.execute("INSERT OR REPLACE INTO ticker_sic VALUES(?,?,?)", (t, sic, desc))
    c.commit(); print(len(todo), "tickers classified")

# ---------- Campaign money: did the company's PAC fund the member who traded it? ----------
FEC = "https://api.open.fec.gov/v1/"
SUFFIX = r"\b(inc|corp|corporation|co|company|plc|ltd|llc|lp|holdings?|group|the|class [a-z]|common stock|ordinary shares|adr|sa|nv|ag)\b\.?"

def fec(path, **q):
    from urllib.parse import urlencode
    time.sleep(0.4)  # 1,000 req/hour on a free key
    return json.loads(get(FEC + path + "?" + urlencode({**q, "api_key": os.environ["FEC_API_KEY"]}, doseq=True)))

def ingest_fec(max_calls=500):
    if not os.environ.get("FEC_API_KEY"): sys.exit("Set FEC_API_KEY")
    c, calls = db(), 0
    pairs = c.execute("""SELECT DISTINCT t.politician, t.chamber, t.ticker, t.asset FROM congress_trades t
                         LEFT JOIN fec_pac f ON f.name=t.politician AND f.ticker=t.ticker
                         WHERE t.ticker IS NOT NULL AND t.asset IS NOT NULL AND f.name IS NULL""").fetchall()
    for name, chamber, ticker, asset in pairs:
        if calls >= max_calls: break
        cid = c.execute("SELECT committee_id FROM fec_candidates WHERE name=?", (name,)).fetchone()
        if cid is None:
            parts = norm(name); last = parts[-1].upper() if parts else ""
            try:
                r = fec("candidates/search/", q=" ".join(parts), office="S" if (chamber or "").lower() == "senate" else "H",
                        per_page=20); calls += 1
            except Exception as e: print("fec err", name, e); calls += 1; continue
            hits = [x for x in r.get("results", []) if last and last in x["name"] and x.get("principal_committees")]
            hit = max(hits, key=lambda x: max(x.get("cycles") or [0]), default=None)
            cid = (hit["principal_committees"][0]["committee_id"],) if hit else ("",)
            c.execute("INSERT OR REPLACE INTO fec_candidates VALUES(?,?)", (name, cid[0]))
        total, n, url = 0, 0, None
        company = re.sub(r"\s+", " ", re.sub(SUFFIX, "", re.sub(r"[^\w\s&-]", " ", asset.lower()))).strip()
        if cid[0] and len(company) >= 3:
            try:
                r = fec("schedules/schedule_a/", committee_id=cid[0], contributor_name=company, is_individual="false",
                        min_date="2023-01-01", per_page=100, sort="-contribution_receipt_date"); calls += 1
            except Exception as e: print("fec err", name, ticker, e); calls += 1; continue
            rows = [x for x in r.get("results", []) if x.get("entity_type") in ("PAC", "ORG", "COM", "CCM")]
            total, n = sum(x.get("contribution_receipt_amount") or 0 for x in rows), len(rows)
            if n: url = f"https://www.fec.gov/data/receipts/?committee_id={cid[0]}&contributor_name={company.replace(' ', '+')}&is_individual=false"
        c.execute("INSERT OR REPLACE INTO fec_pac VALUES(?,?,?,?,?,date('now'))", (name, ticker, total, n, url))
        c.commit()
    print(calls, "FEC calls;", c.execute("SELECT COUNT(*) FROM fec_pac WHERE n>0").fetchone()[0], "PAC links found")

# ---------- Prices: return since each trade (free Yahoo chart API, Stooq fallback) ----------
def series(t):
    """Daily closes {YYYY-MM-DD: close} for ~2 years."""
    try:
        d = json.loads(get(f"https://query1.finance.yahoo.com/v8/finance/chart/{t.replace('.', '-')}?range=2y&interval=1d",
                           {"User-Agent": "Mozilla/5.0"}))["chart"]["result"][0]
        return {dt.datetime.utcfromtimestamp(ts).date().isoformat(): c
                for ts, c in zip(d["timestamp"], d["indicators"]["quote"][0]["close"]) if c}
    except Exception:
        try:
            rows = get(f"https://stooq.com/q/d/l/?s={t.lower().replace('.', '-')}.us&i=d").decode().splitlines()[1:]
            return {r.split(",")[0]: float(r.split(",")[4]) for r in rows[-520:] if r.count(",") >= 4}
        except Exception: return {}

def ingest_prices():
    c = db()
    need = {}
    for t, d in c.execute("SELECT ticker, trade_date FROM congress_trades WHERE ticker IS NOT NULL AND trade_date IS NOT NULL"):
        need.setdefault(t, set()).add(d)
    need.setdefault("SPY", set()).update(d for s_ in need.values() for d in s_)
    ok = 0
    for t, dates in need.items():
        time.sleep(0.3)
        ser = series(t)
        if not ser: continue
        days = sorted(ser); ok += 1
        def at(d):  # last close on or before d
            prev = [x for x in days if x <= d]
            return (prev[-1], ser[prev[-1]]) if prev else None
        for d in dates:
            hit = at(d)
            if hit: c.execute("INSERT OR REPLACE INTO px VALUES(?,?,?)", (t, d, hit[1]))
        c.execute("INSERT OR REPLACE INTO px VALUES(?,?,?)", (t, "latest", ser[days[-1]]))
    c.commit(); print(ok, "of", len(need), "tickers priced")

# committee keyword -> SIC ranges it oversees
OVERSIGHT = [
    ("armed services", [(3480, 3489), (3720, 3729), (3760, 3769), (3795, 3795), (3812, 3812), (3730, 3732)]),
    ("intelligence", [(3812, 3812), (7370, 7379), (3760, 3769)]),
    ("homeland security", [(3812, 3812), (7370, 7379), (3720, 3729)]),
    ("financial services", [(6000, 6799)]), ("banking", [(6000, 6799)]),
    ("energy", [(1000, 1499), (2900, 2999), (4900, 4991)]),
    ("natural resources", [(1000, 1499), (2400, 2499)]), ("environment", [(1300, 1399), (2800, 2899), (4900, 4991)]),
    ("energy and commerce", [(2830, 2836), (3840, 3851), (8000, 8099), (6324, 6324), (4800, 4899), (7370, 7379)]),
    ("health, education, labor", [(2830, 2836), (3840, 3851), (8000, 8099), (6324, 6324), (8200, 8299)]),
    ("agriculture", [(100, 999), (2000, 2099), (2870, 2879), (5140, 5159)]),
    ("transportation", [(3710, 3716), (3720, 3729), (4000, 4799)]),
    ("commerce, science", [(3710, 3716), (4000, 4799), (4800, 4899), (7370, 7379), (3670, 3679)]),
    ("science, space", [(3760, 3769), (3670, 3679), (7370, 7379)]),
    ("veterans", [(8000, 8099), (2830, 2836)]),
    ("judiciary", [(7370, 7379)]),
]

def oversight(committees, sic):
    if not sic: return []
    return sorted({cm for cm in committees for kw, rs in OVERSIGHT
                   if kw in cm.lower() and any(a <= sic <= b for a, b in rs)})

# ---------- Export for GitHub Pages ----------
QUERIES = {
    "insiders": ("SELECT ticker,issuer,owner,role,direction,shares,price,value,trade_date,filed_date,url,owned_after "
                 "FROM insider_trades WHERE direction IN ('buy','sell') ORDER BY filed_date DESC, value DESC LIMIT 3000"),
    "top-buys": ("SELECT ticker,issuer,COUNT(DISTINCT owner) insiders,SUM(value) total FROM insider_trades "
                 "WHERE direction='buy' AND ticker IS NOT NULL AND ticker NOT IN ('NONE','N/A','NA') GROUP BY ticker ORDER BY insiders DESC,total DESC LIMIT 50"),
    "congress": ("SELECT politician,party,chamber,ticker,asset,type,owner,amount_min,amount_max,trade_date,disclosed_date,url "
                 "FROM congress_trades ORDER BY disclosed_date DESC, trade_date DESC LIMIT 3000"),
    "house-filings": "SELECT name,district,filed_date,url FROM house_filings ORDER BY filed_date DESC LIMIT 1000",
}

def export(out="docs/data", keep_days=90):
    c = db(); c.row_factory = sqlite3.Row
    cutoff = (dt.date.today() - dt.timedelta(days=keep_days)).isoformat()
    c.execute("DELETE FROM insider_trades WHERE filed_date < ?", (cutoff,)); c.commit()
    for doc, fd in c.execute("SELECT doc_id, filed_date FROM house_filings WHERE filed_date LIKE '%/%'").fetchall():
        c.execute("UPDATE house_filings SET filed_date=? WHERE doc_id=?",
                  (dt.datetime.strptime(fd, "%m/%d/%Y").date().isoformat(), doc))
    c.commit()
    os.makedirs(out, exist_ok=True)
    for name, sql in QUERIES.items():
        rows = [dict(r) for r in c.execute(sql)]
        if name == "congress":
            mc, sics = {}, {t: (s, d) for t, s, d in c.execute("SELECT * FROM ticker_sic")}
            for n, cm in c.execute("SELECT * FROM member_committees"): mc.setdefault(n, []).append(cm)
            pac = {(n, t): (tot, k, u) for n, t, tot, k, u in c.execute("SELECT name,ticker,total,n,url FROM fec_pac WHERE n>0")}
            P = {(t, d): v for t, d, v in c.execute("SELECT * FROM px")}
            for r in rows:
                a, b = P.get((r["ticker"], r["trade_date"])), P.get((r["ticker"], "latest"))
                sa, sb = P.get(("SPY", r["trade_date"])), P.get(("SPY", "latest"))
                if a and b: r["ret"] = round(b / a - 1, 4)
                if sa and sb: r["spy_ret"] = round(sb / sa - 1, 4)
                if (r["politician"], r["ticker"]) in pac:
                    r["pac_total"], r["pac_n"], r["pac_url"] = pac[(r["politician"], r["ticker"])]
                cms = mc.get(" ".join(norm(r["politician"])), [])
                sic, desc = sics.get(r["ticker"], (None, None))
                r["committees"], r["industry"] = cms, desc
                r["oversees"] = oversight(cms, sic)
        json.dump(rows, open(f"{out}/{name}.json", "w"), separators=(",", ":"))
    json.dump({"updated": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%MZ")}, open(f"{out}/meta.json", "w"))
    print("exported")

if __name__ == "__main__":
    p = argparse.ArgumentParser(); s = p.add_subparsers(dest="cmd", required=True)
    s.add_parser("insiders").add_argument("--days", type=int, default=3)
    s.add_parser("congress"); s.add_parser("export"); s.add_parser("committees"); s.add_parser("sectors"); s.add_parser("fec"); s.add_parser("prices")
    s.add_parser("house-index").add_argument("--year", type=int, default=dt.date.today().year)
    a = p.parse_args()
    {"insiders": lambda: ingest_insiders(a.days), "congress": ingest_congress, "export": export, "committees": ingest_committees, "sectors": ingest_sectors, "fec": ingest_fec, "prices": ingest_prices,
     "house-index": lambda: ingest_house_index(a.year)}[a.cmd]()
