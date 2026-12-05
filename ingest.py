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
    CREATE TABLE IF NOT EXISTS congress_trades(
      id TEXT PRIMARY KEY, politician TEXT, chamber TEXT, ticker TEXT, type TEXT,
      amount_min REAL, amount_max REAL, trade_date TEXT, disclosed_date TEXT, source TEXT);
    CREATE TABLE IF NOT EXISTS house_filings(
      doc_id TEXT PRIMARY KEY, name TEXT, district TEXT, filed_date TEXT, url TEXT);
    """)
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
        rows.append((accession, i, ticker, issuer, owner, ", ".join(roles), code,
                     CODES.get(code, code), shares, price, shares * price,
                     txt(t, "transactionDate/value"), filed, url))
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
                if m: c.executemany("INSERT OR IGNORE INTO insider_trades VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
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

# ---------- Export for GitHub Pages ----------
QUERIES = {
    "insiders": ("SELECT ticker,issuer,owner,role,direction,shares,price,value,trade_date,filed_date,url "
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
        json.dump(rows, open(f"{out}/{name}.json", "w"), separators=(",", ":"))
    json.dump({"updated": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%MZ")}, open(f"{out}/meta.json", "w"))
    print("exported")

if __name__ == "__main__":
    p = argparse.ArgumentParser(); s = p.add_subparsers(dest="cmd", required=True)
    s.add_parser("insiders").add_argument("--days", type=int, default=3)
    s.add_parser("congress"); s.add_parser("export")
    s.add_parser("house-index").add_argument("--year", type=int, default=dt.date.today().year)
    a = p.parse_args()
    {"insiders": lambda: ingest_insiders(a.days), "congress": ingest_congress, "export": export,
     "house-index": lambda: ingest_house_index(a.year)}[a.cmd]()
