"""Pull insider (SEC Form 4) and congressional trades into SQLite.

Usage:
  python ingest.py insiders --days 3      # last N business days of Form 4s
  python ingest.py congress               # via CONGRESS_API_URL (see README)
  python ingest.py house-index --year 2026  # free House Clerk PTR filing list (links only)
  python ingest.py export                 # write docs/data/*.json for the static site
"""
import argparse, datetime as dt, io, json, os, re, sqlite3, sys, time, urllib.parse, urllib.request, zipfile
import xml.etree.ElementTree as ET

DB = os.environ.get("DB_PATH", "data/trades.db")
os.makedirs(os.path.dirname(DB) or ".", exist_ok=True)
UA = os.environ.get("SEC_USER_AGENT", "CopyCongress you@example.com")  # SEC requires a real contact

def get(url, headers=None):
    req = urllib.request.Request(url, headers={"User-Agent": UA, **(headers or {})})
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.read()

TICKER_FIX = {"APPL": "AAPL", "SQ": "XYZ", "HCN": "WELL", "BRCM": "AVGO", "FB": "META", "ANTM": "ELV", "RTN": "RTX", "UTX": "RTX",
              "CBS": "PARA", "VIAC": "PARA", "TWTR": None, "ICAPITAL": None, "PCLN": "BKNG", "KORS": "CPRI", "ABC": "COR", "WLTW": "WTW"}
def fix_ticker(t):
    if not t: return t
    t = t.strip().upper()
    return TICKER_FIX.get(t, t) if t in TICKER_FIX else t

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
    CREATE TABLE IF NOT EXISTS member_info(name TEXT PRIMARY KEY, party TEXT, state TEXT, district TEXT, chamber TEXT);
    CREATE TABLE IF NOT EXISTS ticker_sic(ticker TEXT PRIMARY KEY, sic INT, sic_desc TEXT);
    CREATE TABLE IF NOT EXISTS house_filings(
      doc_id TEXT PRIMARY KEY, name TEXT, district TEXT, filed_date TEXT, url TEXT);
    """)
    for tbl, col in [("insider_trades", "owned_after REAL"), ("insider_trades", "filed_at TEXT"),
                     ("congress_trades", "agency TEXT"), ("congress_trades", "title TEXT"),
                     ("ticker_sic", "title TEXT"), ("fec_pac", "verified INT"), ("fec_pac", "who TEXT"),
                     ("member_info", "official TEXT"), ("ptr_done", "chars INT"), ("ptr_done", "hits INT")]:
        try: c.execute(f"ALTER TABLE {tbl} ADD COLUMN {col}")
        except sqlite3.OperationalError: pass
    c.execute("CREATE TABLE IF NOT EXISTS exec_filings(url TEXT PRIMARY KEY, name TEXT, done TEXT)")
    c.execute("CREATE TABLE IF NOT EXISTS ptr_done(doc_id TEXT PRIMARY KEY, n INT)")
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

def add_form4(c, url, acc, filed, filed_at=None):
    if c.execute("SELECT 1 FROM insider_trades WHERE accession=?", (acc,)).fetchone():
        if filed_at: c.execute("UPDATE insider_trades SET filed_at=? WHERE accession=? AND filed_at IS NULL", (filed_at, acc))
        return
    time.sleep(0.12)  # stay under SEC's 10 req/s
    try:
        raw = get(url).decode("utf-8", "ignore")
        m = re.search(r"<XML>\s*(.*?)\s*</XML>", raw, re.S)
        if m: c.executemany("INSERT OR IGNORE INTO insider_trades(accession,line,ticker,issuer,owner,role,code,direction,shares,price,value,trade_date,filed_date,url,owned_after,filed_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                            [r + (filed_at,) for r in parse_form4(m.group(1), acc, filed, url)])
    except Exception as e: print("err", url, e)

def ingest_live():
    """Latest Form 4s from EDGAR's real-time feed (for evening/overnight runs, 23/5 market)."""
    c, n = db(), 0
    for start in range(0, 400, 100):
        xml = get(f"https://www.sec.gov/cgi-bin/browse-edgar?action=getcurrent&type=4&owner=include&count=100&start={start}&output=atom").decode("utf-8", "ignore")
        ents = re.findall(r"<entry>(.*?)</entry>", xml, re.S)
        if not ents: break
        for e in ents:
            href = re.search(r'<link[^>]+href="([^"]+)"', e); upd = re.search(r"<updated>([^<]+)</updated>", e)
            if not href or "/Archives/" not in href.group(1): continue
            url = re.sub(r"-index\.html?$", ".txt", href.group(1))
            acc = url.rsplit("/", 1)[-1].replace(".txt", "")
            ts = upd.group(1) if upd else None
            add_form4(c, url, acc, (ts or dt.date.today().isoformat())[:10], ts); n += 1
        c.commit()
    print(n, "live Form 4 entries checked")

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
            add_form4(c, url, acc, d.isoformat())
        c.commit(); print("done", d)

# ---------- Congress ----------
def ingest_congress():
    """Generic adapter for a congress-trades JSON API (list or {data:[...]}).
    Field names are matched against several common schemas (Eulerpool, FMP-style, etc.)."""
    url = os.environ.get("CONGRESS_API_URL")
    if not url: sys.exit("Set CONGRESS_API_URL (see README)")
    if "limit=" not in url: url += ("&" if "?" in url else "?") + "limit=1000"
    data = []
    for extra in ("", "&chamber=senate", "&chamber=Senate"):  # ask for Senate separately in case the feed is House-heavy
        try:
            d = json.loads(get(url + extra))
            d = d.get("data") or d.get("results") or [] if isinstance(d, dict) else d
            print(extra or "default", "->", len(d), "rows,", sum(1 for r in d if str(r.get("chamber", "")).lower() == "senate"), "Senate")
            data += d
        except Exception as e: print("congress fetch", extra, e)
    ids = {str(r.get("id")) for r in data}
    for param, first in (("offset", 500), ("page", 2), ("skip", 500)):  # does the API page? keep going while pages bring new rows
        v, got = first, 0
        for _ in range(20):
            try:
                d = json.loads(get(url + f"&{param}={v}")); d = d.get("data") or d.get("results") or [] if isinstance(d, dict) else d
            except Exception as e: print("congress page", param, v, e); break
            new = [r for r in d if str(r.get("id")) not in ids]
            if not new: break
            ids |= {str(r.get("id")) for r in new}; data += new; got += len(new)
            v += 1 if param == "page" else len(d)
        print(f"paging by {param}: +{got} new rows")
        if got: break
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
        c.execute("INSERT OR REPLACE INTO congress_trades(id,politician,party,chamber,ticker,asset,type,owner,amount_min,amount_max,trade_date,disclosed_date,url) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)", (
            rid, pick(r, "politician", "representative", "senator", "name"), pick(r, "party"),
            (pick(r, "chamber") or "").title() or None, fix_ticker(pick(r, "symbol", "ticker")),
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

# ---------- House PTR PDFs (official, full-year backfill) ----------
PTR = re.compile(r"(?:(?P<own>SP|JT|DC)\s+)?(?P<asset>[A-Z][^()\[\]]{2,120}?)\s*(?:\((?P<tk>[A-Z][A-Z.\-]{0,5})\)\s*)?\[(?P<at>[A-Z]{2})\]\s*"
                 r"(?P<type>P|S(?:\s*\(partial\))?|E)\s+(?P<td>\d\d/\d\d/\d{4})\s*(?P<nd>\d\d/\d\d/\d{4})\s*"
                 r"\$(?P<lo>[\d,]+)\s*-\s*\$(?P<hi>[\d,]+)", re.I)

def ingest_house_ptrs(max_docs=700):
    from pypdf import PdfReader
    import grid
    c, n_docs, n_rows = db(), 0, 0
    try: c.execute("ALTER TABLE ptr_done ADD COLUMN v INT")
    except sqlite3.OperationalError: pass
    docs = c.execute("SELECT h.doc_id, h.name, h.filed_date, h.url FROM house_filings h LEFT JOIN ptr_done d ON d.doc_id=h.doc_id "
                     "WHERE d.doc_id IS NULL OR (IFNULL(d.v,1)<2 AND (d.chars IS NULL OR d.chars>=200)) ORDER BY h.filed_date").fetchall()
    codes = {}
    samples, named, unnamed = [], 0, []
    titles = {v_["ticker"].upper(): v_["title"] for v_ in json.loads(get("https://www.sec.gov/files/company_tickers.json")).values()}
    match = grid.build_matcher(titles)
    NOT_STOCK = re.compile(r"\b(PUT|CALL|PFD|PREFERRED|PREF|HYBRID|PERPETUAL|NOTES?|BONDS?|DEBENTURES?|WARRANTS?|RIGHTS|UNITS?)\b|%", re.I)
    for doc, name, filed, url in docs[:max_docs]:
        time.sleep(0.25)
        try: text = " ".join(" ".join((p.extract_text() or "").split()) for p in PdfReader(io.BytesIO(get(url))).pages)
        except Exception as e: print("ptr err", doc, e); continue
        last = (norm(name) or [""])[-1]; k = 0; ms = list(PTR.finditer(text))
        c.execute("DELETE FROM congress_trades WHERE id LIKE ?", (f"house:{doc}#%",))  # re-parse replaces this filing's rows, never adds a second copy
        if not ms and len(text) >= 200 and len(samples) < 4: samples.append((doc, text[300:700]))
        for i, m in enumerate(ms):
            codes[m.group("at").upper()] = codes.get(m.group("at").upper(), 0) + 1
            if m.group("at").upper() not in ("ST", "OP", "EF"): continue  # stocks, options, ETFs
            tk = m.group("tk")
            if not tk:  # no ticker printed: accept only a strict, unique match of the company name to an SEC-listed company
                if m.group("at").upper() != "ST": continue
                nm_ = re.split(r"(?:Filing Status|Description|Subholding Of|Location|Comments?)\s*:.*?(?=[A-Z][a-z]|$)", m.group("asset"))[-1]
                nm_ = re.sub(r"^.*?\b(?:SP|JT|DC)\s+", "", nm_).strip()
                if NOT_STOCK.search(nm_): continue
                hit = match(nm_)[0]
                if not hit: unnamed.append(nm_[:50]); continue
                tk = hit[0]; named += 1
            td = dt.datetime.strptime(m.group("td"), "%m/%d/%Y").date().isoformat()
            typ = {"P": "purchase", "E": "exchange"}.get(m.group("type")[0].upper(), "sale (partial)" if "partial" in m.group("type").lower() else "sale")
            dup = [p for (p,) in c.execute("SELECT politician FROM congress_trades WHERE ticker=? AND trade_date=? AND substr(type,1,4)=? AND id NOT LIKE 'house:%'",
                                           (tk, td, typ[:4]))]
            if any((norm(p) or [""])[-1] == last for p in dup): continue  # already have it from the API
            lo, hi = (float(m.group(x).replace(",", "")) for x in ("lo", "hi"))
            asset = re.sub(r"^.*?(?:SP|JT|DC)\s+", "", m.group("asset")).strip()[-80:]
            c.execute("""INSERT OR REPLACE INTO congress_trades(id,politician,party,chamber,ticker,asset,type,owner,amount_min,amount_max,
                         trade_date,disclosed_date,url) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                      (f"house:{doc}#{i}", name, None, "House", fix_ticker(tk), asset + (" (options)" if m.group("at").upper() == "OP" else ""),
                       typ, {"SP": "spouse", "JT": "joint", "DC": "child"}.get((m.group("own") or (re.findall(r"\b(SP|JT|DC)\s+(?=[A-Z])", m.group("asset")) or [""])[-1]).upper(), "self"),
                       lo, hi, td, filed, url)); k += 1
        c.execute("INSERT OR REPLACE INTO ptr_done(doc_id,n,chars,hits,v) VALUES(?,?,?,?,2)", (doc, k, len(text), len(ms))); c.commit()
        n_docs += 1; n_rows += k
    z = c.execute("SELECT COUNT(*), SUM(chars<200), SUM(chars>=200) FROM ptr_done WHERE n=0 AND chars IS NOT NULL").fetchone()
    print(n_docs, "House PTRs parsed,", n_rows, "new trades | zero-trade docs:", z[0], "scanned/no text:", z[1], "has text:", z[2])
    z = c.execute("SELECT SUM(hits=0), SUM(hits>0) FROM ptr_done WHERE n=0 AND chars>=200").fetchone()
    print("  of those -> regex found nothing:", z[0], "| rows found but all funds/bonds or already from API:", z[1])
    for d_, t_ in samples: print("  unmatched sample", d_, "::", t_)
    print("  asset types seen (ST=stock, OP=option, GS=gov't bond, CS=corp bond, MF=mutual fund, EF=ETF...):", dict(sorted(codes.items(), key=lambda kv: -kv[1])))
    print(f"  ticker-less stock rows matched by company name: {named} | not matched (skipped): {len(unnamed)}", sorted(set(unnamed))[:25])

# ---------- Executive branch (OGE Form 278-T, text PDFs from Integrity.gov) ----------
OGE = "https://extapps2.oge.gov/201/Presiden.nsf/API.xsp/v3/rest"
TX = re.compile(r"(?:^|\s)\d{1,4}\s+(?P<desc>.+?)\s+(?P<type>Purchase|Sale(?:\s*\((?:Partial|Full)\))?|Exchange)\s+"
                r"(?P<date>\d{2}/\d{2}/\d{4})\s+(?:Yes|No)\s+(?:Spouse/DC\s+)?(?P<amt>\$[\d,]+\s*-\s*\$[\d,]+|Over\s+\$[\d,]+)", re.I)

# ---------- Senate eFD (official Senate PTRs, electronic filings) ----------
EFD = "https://efdsearch.senate.gov"
BANDS = {(1001, 15000), (15001, 50000), (50001, 100000), (100001, 250000), (250001, 500000), (500001, 1000000),
         (1000001, 5000000), (5000001, 25000000), (25000001, 50000000)}

def efd_session():
    import http.cookiejar
    jar = http.cookiejar.CookieJar()
    op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
    hdr = {"User-Agent": "Mozilla/5.0 (CopyCongress; " + UA + ")", "Referer": EFD + "/search/home/"}
    def req(path, form=None):
        data = urllib.parse.urlencode(form).encode() if form is not None else None
        with op.open(urllib.request.Request(EFD + path, data=data, headers=hdr), timeout=60) as r: return r.read().decode("utf-8", "replace")
    req.tok = lambda: next((k.value for k in jar if k.name == "csrftoken"), "")
    m = re.search(r'name="csrfmiddlewaretoken" value="([^"]+)"', req("/search/home/"))
    req("/search/home/", {"csrfmiddlewaretoken": m.group(1) if m else req.tok(), "prohibition_agreement": "1"})
    return req

def _clean(x):
    import html
    return " ".join(html.unescape(x).split())

def efd_rows_regex(page):
    """Reader A: regex over the HTML."""
    out = []
    for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", page, re.S | re.I):
        td = [_clean(re.sub(r"<[^>]+>", " ", x)) for x in re.findall(r"<td[^>]*>(.*?)</td>", tr, re.S | re.I)]
        if len(td) >= 8 and re.match(r"\d\d/\d\d/\d{4}$", td[1]): out.append(tuple(td[:8]))
    return out

def efd_rows_tree(page):
    """Reader B: a real HTML parser, built independently of reader A. Both must agree."""
    from html.parser import HTMLParser
    class P(HTMLParser):
        def __init__(s): super().__init__(convert_charrefs=False); s.rows, s.row, s.cell = [], None, None
        def handle_starttag(s, t, a):
            if t == "tr": s.row = []
            elif t == "td" and s.row is not None: s.cell = []
            elif s.cell is not None: s.cell.append(" ")  # a tag inside a cell separates words, like reader A
        def handle_endtag(s, t):
            if t == "td" and s.cell is not None: s.row.append("".join(s.cell)); s.cell = None
            elif s.cell is not None: s.cell.append(" ")
            elif t == "tr" and s.row is not None: s.rows.append(s.row); s.row = None
        def handle_data(s, d):
            if s.cell is not None: s.cell.append(d)
        def handle_entityref(s, n): s.handle_data(f"&{n};")
        def handle_charref(s, n): s.handle_data(f"&#{n};")
    p = P(); p.feed(page)
    return [tuple(_clean(c) for c in r[:8]) for r in p.rows if len(r) >= 8 and re.match(r"\d\d/\d\d/\d{4}$", _clean(r[1]))]

def efd_trade(td, filed):
    """Turn one table row into a trade, or return (None, reason). Every rule here is a sanity check."""
    _, tdate, owner, tk, asset, atype, typ, amt = td
    if atype not in ("Stock", "Stock Option"): return None, "not a stock"
    if not re.match(r"^[A-Z][A-Z.\-]{0,6}$", tk): return None, "no ticker"
    try: tdate = dt.datetime.strptime(tdate, "%m/%d/%Y").date().isoformat()
    except ValueError: return None, "bad trade date"
    if tdate > filed: return None, "trade date after filing date"
    if tdate < (dt.date.fromisoformat(filed) - dt.timedelta(days=1100)).isoformat(): return None, "trade over 3 years before filing"
    tl = typ.lower()
    if not tl.startswith(("purchase", "sale", "exchange")): return None, "unknown type " + typ
    typ = "purchase" if tl.startswith("purchase") else "exchange" if tl.startswith("exchange") else "sale (partial)" if "partial" in tl else "sale"
    am = [int(x.replace(",", "")) for x in re.findall(r"\$([\d,]+)", amt)]
    if len(am) == 2 and tuple(am) in BANDS: lo, hi = am
    elif len(am) == 1 and am[0] >= 1000000 and "over" in amt.lower(): lo, hi = am[0], None
    else: return None, "amount not an official band: " + amt
    tk = fix_ticker(tk if tk in ("BRK.B", "BF.B") else tk.replace(".", "-"))
    if not tk: return None, "retired ticker"
    asset = re.sub(r"\s*(Rate/Coupon|Matures|Option Type|Strike|Expires):.*$", "", asset).strip()[:80]
    own = {"spouse": "spouse", "joint": "joint", "child": "child", "dependent child": "child"}.get(owner.lower(), "self")
    return (tk, asset + (" (options)" if atype == "Stock Option" else ""), typ, own, lo, hi, tdate), None

def ingest_senate(since="01/01/2025", max_docs=600, budget_s=900):
    t0, c = time.time(), db()
    c.execute("CREATE TABLE IF NOT EXISTS senate_done(uid TEXT PRIMARY KEY, n INT)")
    c.execute("CREATE TABLE IF NOT EXISTS senate_review(uid TEXT, reason TEXT, detail TEXT, PRIMARY KEY(uid, reason, detail))")
    c.execute("CREATE TABLE IF NOT EXISTS senate_seen(last TEXT, ticker TEXT, trade_date TEXT, type4 TEXT, PRIMARY KEY(last, ticker, trade_date, type4))")
    # re-read reports that were held back or had rows rejected by rules we've since relaxed
    redo = [u for (u,) in c.execute("SELECT DISTINCT uid FROM senate_review WHERE reason IN ('trade over a year before filing', 'readers disagree')")]
    c.executemany("DELETE FROM senate_done WHERE uid=?", [(u,) for u in redo])
    c.execute("DELETE FROM senate_review WHERE reason IN ('trade over a year before filing', 'readers disagree')"); c.commit()
    req = efd_session()
    reports, start = [], 0
    while True:  # list every electronic PTR since `since`
        j = json.loads(req("/search/report/data/", {"start": start, "length": 100, "report_types": "[11]", "filer_types": "[1, 5]",
                       "submitted_start_date": since + " 00:00:00", "submitted_end_date": "", "candidate_state": "", "senator_state": "",
                       "office_id": "", "first_name": "", "last_name": "", "csrfmiddlewaretoken": req.tok()}))
        rows = j.get("data") or []
        reports += rows; start += len(rows)
        if not rows or start >= int(j.get("recordsFiltered") or 0): break
    print("office samples:", sorted({r[2] for r in reports})[:4])
    listed = {m.group(1) for r in reports if (m := re.search(r'/search/view/ptr/([^/"]+)/', r[3]))}
    if len(listed) >= 100:  # drop anything from filers no longer in the senators-only list (e.g. candidates)
        old_ids = [u for (u,) in c.execute("SELECT uid FROM senate_done") if u not in listed]
        for u in old_ids:
            c.execute("DELETE FROM congress_trades WHERE id LIKE ?", (f"senate:{u}#%",)); c.execute("DELETE FROM senate_done WHERE uid=?", (u,))
        print("removed", len(old_ids), "reports from non-senator filers")
    done = {u for (u,) in c.execute("SELECT uid FROM senate_done")}
    todo = []
    for first, last, _office, link, filed in reports:
        lm = re.search(r'href="(/search/view/ptr/([^/"]+)/)"', link)
        if not lm or lm.group(2) in done: continue  # paper (scanned) filings have no readable table
        todo.append((lm.group(1), lm.group(2), re.sub(r"\s+", " ", f"{first} {last}").strip(), dt.datetime.strptime(filed, "%m/%d/%Y").date().isoformat()))
    paper = sum(1 for r in reports if "/view/paper/" in r[3])
    c.execute("CREATE TABLE IF NOT EXISTS senate_paper(uid TEXT PRIMARY KEY, name TEXT, filed TEXT, path TEXT)")
    for first, last, _o, link, filed in reports:
        pm = re.search(r'href="(/search/view/paper/([^/"]+)/)"', link)
        if pm: c.execute("INSERT OR IGNORE INTO senate_paper VALUES(?,?,?,?)", (pm.group(2), re.sub(r"\s+", " ", f"{first} {last}").strip(),
                                                                              dt.datetime.strptime(filed, "%m/%d/%Y").date().isoformat(), pm.group(1)))
    c.commit()
    print(len(reports), "Senate PTRs listed,", paper, "paper (scanned, not readable),", len(todo), "new to read")
    st = {"read": 0, "trades": 0, "dup": 0, "disagree": 0, "empty": 0, "rejected": 0}
    for path, uid, name, filed in todo[:max_docs]:
        if time.time() - t0 > budget_s: print("Senate time budget reached; rest next run"); break
        time.sleep(0.4)
        try: page = req(path)
        except Exception as e: print("efd err", uid, e); continue
        a, b = efd_rows_regex(page), efd_rows_tree(page)
        if a != b:  # the two readers disagree: trust neither, hold the whole report for review, retry next run
            st["disagree"] += 1
            c.execute("INSERT OR IGNORE INTO senate_review VALUES(?,?,?)", (uid, "readers disagree", f"{name}: A={len(a)} rows, B={len(b)} rows; first diff A={next((x for x, y in zip(a, b) if x != y), None)} B={next((y for x, y in zip(a, b) if x != y), None)}"[:600]))
            c.commit(); continue
        if not a:
            st["empty"] += 1
            c.execute("INSERT OR IGNORE INTO senate_review VALUES(?,?,?)", (uid, "no rows in electronic report", name))
        last, k = (norm(name) or [""])[-1], 0
        for i, td in enumerate(a):
            t, why = efd_trade(td, filed)
            if not t:
                if why not in ("not a stock", "no ticker", "retired ticker"):
                    st["rejected"] += 1
                    c.execute("INSERT OR IGNORE INTO senate_review VALUES(?,?,?)", (uid, why, f"{name}: {' | '.join(td[1:])}"))
                continue
            tk, asset, typ, own, lo, hi, tdate = t
            c.execute("INSERT OR IGNORE INTO senate_seen VALUES(?,?,?,?)", (last, tk, tdate, typ[:4]))
            dup = [p for (p,) in c.execute("SELECT politician FROM congress_trades WHERE ticker=? AND trade_date=? AND substr(type,1,4)=? AND id NOT LIKE 'senate:%'", (tk, tdate, typ[:4]))]
            if any((norm(p) or [""])[-1] == last for p in dup): st["dup"] += 1; continue  # already have it from the API
            c.execute("""INSERT OR REPLACE INTO congress_trades(id,politician,party,chamber,ticker,asset,type,owner,amount_min,amount_max,
                         trade_date,disclosed_date,url) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                      (f"senate:{uid}#{i}", name, None, "Senate", tk, asset, typ, own, lo, hi, tdate, filed, EFD + path)); k += 1
        c.execute("INSERT OR REPLACE INTO senate_done(uid,n) VALUES(?,?)", (uid, k)); c.commit()
        st["read"] += 1; st["trades"] += k
    print(st["read"], "Senate PTRs read,", st["trades"], "new trades,", st["dup"], "already from API | readers disagreed on", st["disagree"],
          "reports (held back) | rows rejected by sanity checks:", st["rejected"], "| empty reports:", st["empty"])
    for r in c.execute("SELECT reason, COUNT(*), MIN(detail) FROM senate_review GROUP BY reason"): print("  review:", r)
    for (d,) in c.execute("SELECT detail FROM senate_review WHERE reason='readers disagree' LIMIT 3"): print("  diff:", d)
    st.update(listed=len(reports), paper=paper)
    json.dump(st, open("data/senate_last.json", "w"))

def senate_audit(sample=15, out="docs/data"):
    """Independent check after each run: re-download a random sample of stored Senate trades, re-read them with
    reader B only, and confirm every stored field matches. Also: do the API's own Senate trades show up in the official filings?"""
    import random
    c = db(); res = {"when": dt.datetime.utcnow().strftime("%Y-%m-%d %H:%M UTC")}
    try: res.update(json.load(open("data/senate_last.json")))
    except Exception: pass
    docs = {}
    for rid, pol, tk, typ, own, lo, hi, td, fd, url in c.execute("SELECT id,politician,ticker,type,owner,amount_min,amount_max,trade_date,disclosed_date,url FROM congress_trades WHERE id LIKE 'senate:%'"):
        docs.setdefault(url, []).append((rid, pol, tk, typ, own, lo, hi, td, fd))
    pick = random.sample(sorted(docs), min(sample, len(docs)))
    ok = bad = 0; fails = []
    if pick:
        req = efd_session()
        for url in pick:
            time.sleep(0.4)
            try: rows = efd_rows_tree(req(url.replace(EFD, "")))
            except Exception as e: print("audit fetch", url, e); continue
            for rid, pol, tk, typ, own, lo, hi, td, fd in docs[url]:
                i = int(rid.split("#")[1])
                t, _ = efd_trade(rows[i], fd) if i < len(rows) else (None, None)
                if t and t[0] == tk and t[2] == typ and t[3] == own and t[4] == lo and t[5] == hi and t[6] == td: ok += 1
                else: bad += 1; fails.append(f"{pol} {tk} {td}")
    api = c.execute("SELECT politician, ticker, trade_date, substr(type,1,4) FROM congress_trades WHERE chamber='Senate' AND id NOT LIKE 'senate:%' AND trade_date >= '2025-01-01' AND ticker IS NOT NULL").fetchall()
    seen = {tuple(r) for r in c.execute("SELECT last, ticker, trade_date, type4 FROM senate_seen")}
    found = sum(1 for p, tk, td, ty in api if ((norm(p) or [""])[-1], tk, td, ty) in seen)
    res.update(audit_checked=ok + bad, audit_matched=ok, audit_fails=fails[:10], api_senate=len(api), api_found_in_official=found,
               held_for_review=c.execute("SELECT COUNT(*) FROM senate_review").fetchone()[0])
    print(f"AUDIT: re-read {len(pick)} reports, {ok}/{ok + bad} stored trades match the official page exactly"
          f" | API Senate trades also found in official filings: {found}/{len(api)}" + (f" | MISMATCHES: {fails[:5]}" if bad else ""))
    os.makedirs(out, exist_ok=True); json.dump(res, open(f"{out}/checks.json", "w"), indent=1)

# ---------- OCR for scanned filings (House scanned PDFs + Senate paper filings) ----------
OCR_STOP = {"INC", "CORP", "CORPORATION", "CO", "COMPANY", "COMMON", "STOCK", "CLASS", "THE", "HOLDINGS", "GROUP", "LTD", "PLC", "ORD", "SHARES", "NEW", "DEL"}

def ocr_pages(images, dpi_pairs=(("6", ""), ("4", "-c preserve_interword_spaces=1"))):
    """Read the same page images twice with different Tesseract settings. Returns two texts."""
    import subprocess
    outs = []
    for psm, extra in dpi_pairs:
        t = []
        for img in images:
            r = subprocess.run(f"tesseract {img} - --psm {psm} {extra}".split(), capture_output=True, text=True, timeout=120)
            t.append(r.stdout)
        outs.append("\n".join(t))
    return outs

def ocr_trades(text, filed):
    """Strict row reader for OCR text. A row needs ticker, trade date, type and an official dollar band, all on one line."""
    out = set()
    for ln in text.splitlines():
        ln = " ".join(ln.replace("—", "-").replace("–", "-").split())
        am = re.search(r"\$\s?([\d,]{4,11})\s*-\s*\$\s?([\d,]{4,11})", ln)
        tk = re.search(r"\(([A-Z]{1,5}(?:\.[A-Z])?)\)", ln)
        dates = re.findall(r"\b(\d\d/\d\d/\d{4})\b", ln)
        ty = re.search(r"\]\s*(S\s*\(partial\)|P|S|E|Purchase|Sale|Exchange)(?=\s|$)", ln, re.I) or re.search(r"\b(Purchase|Sale|Exchange)\b", ln, re.I)
        if not (am and tk and dates and ty): continue
        try:
            lo, hi = int(am.group(1).replace(",", "")), int(am.group(2).replace(",", ""))
            td = dt.datetime.strptime(dates[0], "%m/%d/%Y").date().isoformat()
        except ValueError: continue
        if (lo, hi) not in BANDS or td > filed or td < (dt.date.fromisoformat(filed) - dt.timedelta(days=1100)).isoformat(): continue
        t = ty.group(1).lower()
        typ = "purchase" if t.startswith("p") else "exchange" if t.startswith("e") else "sale (partial)" if "partial" in t else "sale"
        asset = ln[:tk.start()].strip()
        asset = re.sub(r"^.*?\$200\?\s*", "", asset); asset = re.sub(r"^(?:(?:SP|JT|DC)\s+)+", "", asset).strip()[-80:]
        own = (re.match(r"^(SP|JT|DC)\b", ln) or [None, ""])[1]
        out.add((tk.group(1).replace(".", "-"), asset, typ, {"SP": "spouse", "JT": "joint", "DC": "child"}.get(own, "self"), lo, hi, td))
    return out

def ingest_ocr(max_pages=400, budget_s=1800):
    """Scanned paper filings (House hand-delivered PTRs + Senate paper PTRs), read by the checkbox-grid reader in grid.py.
    A trade is kept only if: two independent passes read the same row (date, type, amount, owner), both passes' company
    names map to the SAME SEC-listed ticker, dates are sane, and the trade isn't already in the data from a digital source."""
    import tempfile, subprocess, shutil, grid, cv2
    t0, c = time.time(), db()
    c.execute("CREATE TABLE IF NOT EXISTS scan_done(doc TEXT PRIMARY KEY, n INT, note TEXT)")
    ct = json.loads(get("https://www.sec.gov/files/company_tickers.json")).values()
    match = grid.build_matcher({v["ticker"].upper(): v["title"] for v in ct})
    done = {d for (d,) in c.execute("SELECT doc FROM scan_done")}
    todo = [("house", d, n, f, u) for d, n, f, u in c.execute("SELECT h.doc_id, h.name, h.filed_date, h.url FROM ptr_done p JOIN house_filings h ON h.doc_id=p.doc_id "
                                                              "WHERE p.n=0 AND p.chars<200 ORDER BY h.filed_date DESC") if "house:" + d not in done]
    try: todo += [("senate", u, n, f, p) for u, n, f, p in c.execute("SELECT uid, name, filed, path FROM senate_paper ORDER BY filed DESC") if "senate:" + u not in done]
    except sqlite3.OperationalError: pass
    print(len(todo), "scanned filings waiting")
    st = dict(docs=0, pages=0, rows_read=0, rows_agreed=0, trades=0, confirmed=0, no_ticker=0, ticker_differs=0, bad_date=0)
    req, pages_used = None, 0
    for kind, doc, name, filed, src in todo:
        if time.time() - t0 > budget_s or pages_used >= max_pages: print("scan budget reached; rest next run"); break
        tmp = tempfile.mkdtemp(); pages = []
        try:
            if kind == "house":
                open(f"{tmp}/a.pdf", "wb").write(get(src))
                subprocess.run(["pdftoppm", "-r", "200", "-gray", "-png", f"{tmp}/a.pdf", f"{tmp}/p"], check=True, timeout=300)
                files = sorted(f"{tmp}/{x}" for x in os.listdir(tmp) if x.endswith(".png")); url = src
            else:
                req = req or efd_session(); files = []
                for i, s_ in enumerate(x for x in re.findall(r'<img[^>]+src="([^"]+)"', req(src)) if "static" not in x):
                    open(f"{tmp}/{i:03}.img", "wb").write(get(s_ if s_.startswith("http") else EFD + s_)); files.append(f"{tmp}/{i:03}.img")
                url = EFD + src
            for f_ in files:
                g = grid.load_gray(f_)
                if g.shape[0] > 3000: g = cv2.resize(g, None, fx=2200 / g.shape[0], fy=2200 / g.shape[0], interpolation=cv2.INTER_AREA)
                pages.append(g)
            agreed, s2 = grid.read_doc(pages, kind, filed)
        except Exception as e:
            print("scan err", kind, doc, e); shutil.rmtree(tmp, ignore_errors=True); continue
        shutil.rmtree(tmp, ignore_errors=True)
        pages_used += len(pages); st["pages"] += len(pages); st["rows_read"] += s2["rows_a"]; st["rows_agreed"] += len(agreed)
        last, k = (norm(name) or [""])[-1], 0
        lo_ok = (dt.date.fromisoformat(filed) - dt.timedelta(days=1100)).isoformat()
        for i, (ra, rb) in enumerate(agreed):
            ma, mb = match(ra["asset"]), match(rb["asset"])
            if not (ma[0] and mb[0]): st["no_ticker"] += 1; continue  # bonds, private funds, handwriting, or an unsure name
            if ma[0][0] != mb[0][0]: st["ticker_differs"] += 1; continue
            tk, title = ma[0]; tk = fix_ticker(tk)
            if not tk: continue
            td, nd = ra["date"], ra.get("notified")
            if not (lo_ok <= td <= filed) or (nd and not (td <= nd <= filed)): st["bad_date"] += 1; continue
            lo, hi = ra["amount"]; typ = ra["type"]
            dup = [p for (p,) in c.execute("SELECT politician FROM congress_trades WHERE ticker=? AND trade_date=? AND substr(type,1,4)=? AND (id NOT LIKE 'ocr:%' OR id LIKE 'ocr:ai:%')", (tk, td, typ[:4]))]
            if any((norm(p) or [""])[-1] == last for p in dup): st["confirmed"] += 1; continue  # already have it (digital source or verified transcription)
            c.execute("""INSERT OR REPLACE INTO congress_trades(id,politician,party,chamber,ticker,asset,type,owner,amount_min,amount_max,
                         trade_date,disclosed_date,url) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                      (f"ocr:{kind}:{doc}#{i}", name, None, kind.title(), tk, title.title()[:80], typ, ra["owner"], lo, hi, td, filed, url)); k += 1
        c.execute("INSERT OR REPLACE INTO scan_done(doc,n,note) VALUES(?,?,?)", (f"{kind}:{doc}", k, json.dumps(s2))); c.commit()
        st["docs"] += 1; st["trades"] += k
        print(f"  {name} ({kind} {doc}): {len(pages)} pages, {s2['rows_a']} rows read, {len(agreed)} agreed, {k} trades added")
    print(f"SCANS: {st['docs']} filings / {st['pages']} pages -> {st['trades']} new trades | {st['confirmed']} matched trades we already had (independent check) | "
          f"dropped: {st['rows_read'] - st['rows_agreed']} rows the two passes didn't read identically, {st['no_ticker']} not a listed stock or unsure name, "
          f"{st['ticker_differs']} passes named different companies, {st['bad_date']} bad dates")
    try: chk = json.load(open("docs/data/checks.json"))
    except Exception: chk = {}
    chk["scans"] = {**st, "total_scan_trades": c.execute("SELECT COUNT(*) FROM congress_trades WHERE id LIKE 'ocr:%'").fetchone()[0],
                    "waiting": max(0, len(todo) - st["docs"])}
    chk.pop("ocr", None)
    os.makedirs("docs/data", exist_ok=True); json.dump(chk, open("docs/data/checks.json", "w"), indent=1)

AMT_TEXT = {"1,001": (1001, 15000), "15,001": (15001, 50000), "50,001": (50001, 100000), "100,001": (100001, 250000), "250,001": (250001, 500000),
            "500,001": (500001, 1000000), "1,000,001": (1000001, 5000000), "5,000,001": (5000001, 25000000), "25,000,001": (25000001, 50000000)}

def amount_from_text(t):
    t = (t or "").replace(" ", "")
    if "Spouse" in t or "DC" in t or t.lower().startswith("over$1,000,000"): return (1000001, None)
    if t.lower().startswith("over$50"): return (50000001, None)
    m = re.match(r"\$?([\d,]+)", t)
    return AMT_TEXT.get(m.group(1)) if m else None

def ingest_scans_import(path="data/scan_transcripts.json"):
    """Trades transcribed from scanned paper filings and VERIFIED by a second independent reader (machine grid reader or a
    second AI reading). Maps names to SEC tickers strictly, checks dates, skips anything we already have from a digital source."""
    import grid
    c = db()
    try: rows = json.load(open(path))
    except FileNotFoundError: print("no transcripts"); return
    ct = json.loads(get("https://www.sec.gov/files/company_tickers.json")).values()
    titles = {v["ticker"].upper(): v["title"] for v in ct}; match = grid.build_matcher(titles)
    st = dict(rows=len(rows), added=0, confirmed=0, not_stock=0, bad_date=0, bad_amount=0)
    NOT_STOCK = re.compile(r"\b(PUT|CALL|PFD|PREFERRED|PREF|HYBRID|PERPETUAL|NOTES?|BONDS?|DEBENTURES?|WARRANTS?|RIGHTS|UNITS?|FLEX|EXP)\b|%|\d+\.\d+", re.I)
    for r in rows:
        if NOT_STOCK.search(r.get("asset") or ""): st["not_stock"] += 1; continue  # options, preferreds, bonds: never count as the common stock
        tk = (r.get("ticker") or "").upper().replace(".", "-")
        if tk and tk in titles:
            m_ = match(f"{r['asset']} ({tk})")
        else: m_ = match(r["asset"])
        if not m_[0]: st["not_stock"] += 1; continue
        tk = fix_ticker(m_[0][0]); title = m_[0][1]
        if not tk: st["not_stock"] += 1; continue
        amt = amount_from_text(r.get("amount_col"))
        if not amt: st["bad_amount"] += 1; continue
        filed, td, nd = r["filed"], r["date"], r.get("notified") or ""
        lo_ok = (dt.date.fromisoformat(filed) - dt.timedelta(days=1100)).isoformat()
        if not (lo_ok <= td <= filed) or (nd and not (td <= nd <= filed)): st["bad_date"] += 1; continue
        typ = r["type"]; last = (norm(r["member"]) or [""])[-1]
        dups = [(i_, p) for i_, p in c.execute("SELECT id, politician FROM congress_trades WHERE ticker=? AND trade_date=? AND substr(type,1,4)=? AND id NOT LIKE 'ocr:ai:%'", (tk, td, typ[:4])) if (norm(p) or [""])[-1] == last]
        if any(not i_.startswith("ocr:") for i_, _ in dups): st["confirmed"] += 1; continue  # a digital source already has it
        for i_, _ in dups[:1]:  # the machine scan reader already added it: replace with the verified copy (never both)
            c.execute("DELETE FROM congress_trades WHERE id=?", (i_,)); st["replaced_machine"] = st.get("replaced_machine", 0) + 1
        own = {"SP": "spouse", "S": "spouse", "JT": "joint", "J": "joint", "DC": "child"}.get((r.get("owner") or "").upper(), "self")
        c.execute("""INSERT OR REPLACE INTO congress_trades(id,politician,party,chamber,ticker,asset,type,owner,amount_min,amount_max,
                     trade_date,disclosed_date,url) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                  (f"ocr:ai:{r['doc']}#{r['page_no']}-{r['row']}", r["member"], None, r["kind"].title(), tk, title.title()[:80], typ, own,
                   amt[0], amt[1], td, filed, r["url"]))
        st["added"] += 1
    c.commit()
    print(f"SCAN TRANSCRIPTS: {st['rows']} verified rows -> {st['added']} trades added | {st['confirmed']} already in our data (independent confirmation) | "
          f"skipped: {st['not_stock']} not a listed stock, {st['bad_date']} bad dates, {st['bad_amount']} unreadable amount")
    try: chk = json.load(open("docs/data/checks.json"))
    except Exception: chk = {}
    chk["scan_transcripts"] = st; json.dump(chk, open("docs/data/checks.json", "w"), indent=1)

# ---------- President Trump's OGE 278-T reports (scanned PDFs with an OCR text layer) ----------
TRUMP_ROW = re.compile(r"(?m)^\s*(\d{1,4})?\s*[.,;:]?\s*(.{3,240}?)\s+(\S{3,12})\s+(\d{1,2}\s?/\s?\d{1,2}\s?/\s?\d{4})\s+(\S{1,4})\s+[S$]?\s?([\d,. ]{4,14})\s*[-•·~—■]+\s*[S$]?\s?([\d,. ]{4,14})\s*$")
NOT_EQUITY = re.compile(r"(%|\bDue\b|B/E|\bRFDG\b|\bREV\b|\bCNTY\b|\bDIST\b|\bAUTH\b|\bBDS?\b|\bNT\b|\bNOTES?\b|\bFNMA\b|\bGNMA\b|\bFHLMC\b|\bTREAS|\bMONEY\b|\bMMF\b|\bPUT\b|\bCALL\b|\bPFD\b|\bPREF)", re.I)
BAND_LO = {1001: 15000, 15001: 50000, 50001: 100000, 100001: 250000, 250001: 500000, 500001: 1000000, 1000001: 5000000, 5000001: 25000000, 25000001: 50000000}
JUNK = re.compile(r"\b(UNSOLICITED|SOLICITED|SOLLCLTED|ORDER|DISCRETION|EXERCISED|YOUR BROKER ACTED AS AGENT|AVERAGE UNIT PRICE|TRANSACTION|COM|SHS|CL [A-C])\b.*$", re.I)

def trump_type(tok):
    t = re.sub(r"[^a-z5]", "", tok.lower())
    if re.search(r"urc|rch|rcha|unh|urch|pur|ourc", t): return "purchase"
    if re.fullmatch(r"[s5e]a[l1i]\w{0,2}", t) or t in ("sale", "salo", "ealo", "sate", "saie"): return "sale"
    if t.startswith("exch") or t.startswith("oxch"): return "exchange"
    return None

def parse_trump(text):
    """Yield (row_no, name, type, trade_date, lo, hi) for stock/ETF rows in a 278-T text layer. Anything that doesn't parse cleanly is dropped."""
    for i, m in enumerate(TRUMP_ROW.finditer(text)):
        no, name, ty, d, _yn, lo, hi = m.groups()
        if NOT_EQUITY.search(name): continue
        typ = trump_type(ty)
        if not typ: continue
        try: td = dt.datetime.strptime(re.sub(r"\s", "", d), "%m/%d/%Y").date().isoformat()
        except ValueError: continue
        lo_n = int(re.sub(r"\D", "", lo) or 0); hi_n = int(re.sub(r"\D", "", hi) or 0)
        if BAND_LO.get(lo_n) != hi_n: continue  # amount must be an exact official range
        name = JUNK.sub("", re.sub(r"\s+", " ", name)).strip(" ,.;:-|")
        name = re.sub(r"^[^A-Za-z0-9!]*(?:\d+[^A-Za-z0-9!]+)?", "", name)  # row numbers / stray marks glued to the front (keeps "3M")
        name = re.sub(r"(?<![A-Za-z])!", "I", name).replace("MSC!", "MSCI")  # OCR reads I as !
        yield int(no) if no else 10000 + i, name, typ, td, lo_n, hi_n

def ingest_trump():
    """Parse Trump's 278-T reports from the OGE text layer. Strict: official amount bands, valid dates, and a unique SEC company match."""
    import grid
    from pypdf import PdfReader
    c = db(); c.execute("CREATE TABLE IF NOT EXISTS trump_done(url TEXT PRIMARY KEY, n INT, note TEXT)")
    titles = {v["ticker"].upper(): v["title"] for v in json.loads(get("https://www.sec.gov/files/company_tickers.json")).values()}
    match = grid.build_matcher(titles)
    recs, start = [], 0
    while True:
        d = json.loads(get(f"{OGE}?start={start}&length=100", {"Accept": "application/json"}))
        page = d.get("data") or []; recs += page; start += len(page)
        if not page or start >= int(d.get("recordsTotal") or 0) or start > 20000: break
    st = dict(files=0, rows=0, added=0, unmatched=0, image_only=0); miss = []
    for r in recs:
        if not re.search(r"trump,\s*donald", r.get("name") or "", re.I): continue
        m = re.search(r'href=["\']([^"\']+\.pdf)["\']', r.get("type") or "", re.I)
        if not m or not re.search(r"278[\s-]*T", r.get("type") or "", re.I): continue
        url = m.group(1) if m.group(1).startswith("http") else "https://extapps2.oge.gov" + m.group(1)
        if c.execute("SELECT 1 FROM trump_done WHERE url=? AND note IN ('ok v2', 'image-only: needs OCR')", (url,)).fetchone(): continue
        c.execute("DELETE FROM congress_trades WHERE id LIKE ?", (f"ocr:trump:{url}#%",))  # re-read replaces, never duplicates
        try: when = dt.datetime.strptime((r.get("docDate") or "")[:10], "%m/%d/%Y").date().isoformat()
        except ValueError: when = (r.get("docDate") or "")[:10]
        try: text = "\n".join((p.extract_text() or "") for p in PdfReader(io.BytesIO(get(url.replace(" ", "%20")))).pages)
        except Exception as e: print("trump pdf err", url, e); continue
        if len(text) < 2000: st["image_only"] += 1; c.execute("INSERT OR REPLACE INTO trump_done VALUES(?,?,?)", (url, 0, "image-only: needs OCR")); c.commit(); continue
        k = 0
        for no, name, typ, td, lo, hi in parse_trump(text):
            st["rows"] += 1
            hit = match(name)[0]
            if not hit: st["unmatched"] += 1; miss.append(name[:40]); continue
            c.execute("""INSERT OR REPLACE INTO congress_trades(id,politician,party,chamber,ticker,asset,type,owner,amount_min,amount_max,
                         trade_date,disclosed_date,url,agency,title) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                      (f"ocr:trump:{url}#{no}", "Donald J. Trump", "Republican", "Executive", fix_ticker(hit[0]) or hit[0], hit[1].title()[:80], typ, "self",
                       lo, hi, td, when, url, "Executive Office of the President", "President of the United States")); k += 1
        c.execute("INSERT OR REPLACE INTO trump_done VALUES(?,?,?)", (url, k, "ok v2")); c.commit()
        st["files"] += 1; st["added"] += k; print(f"  {url.split('/')[-1]}: {k} stock/ETF trades")
    print(f"TRUMP: {st['files']} reports read -> {st['added']} stock/ETF trades | {st['rows']} equity rows parsed, {st['unmatched']} names not matched (skipped) | {st['image_only']} image-only reports need OCR")
    if miss: print("  unmatched sample:", sorted(set(miss))[:30])

# ---------- Trump sponsors: companies that donated to the Trump Vance Inaugural Committee (FEC Form 13) ----------
INAUGURAL = "C00894162"

def ingest_sponsors():
    import grid
    c = db(); c.execute("CREATE TABLE IF NOT EXISTS trump_sponsors(donor TEXT PRIMARY KEY, amount REAL, ticker TEXT, title TEXT)")
    key = os.environ.get("FEC_API_KEY", "DEMO_KEY")
    fl = json.loads(get(f"{FEC}filings/?committee_id={INAUGURAL}&form_type=F13&per_page=50&sort=-receipt_date&api_key={key}")).get("results") or []
    nums = []
    for f in fl:  # newest filing per report (amendments replace originals)
        n = f.get("file_number") or f.get("fec_file_id")
        if n and str(n).lstrip("FEC-").isdigit(): nums.append(int(str(n).lstrip("FEC-")))
    if not nums: print("sponsors: no Form 13 filings found"); return
    import csv
    orgs, used = {}, None
    for num in sorted(set(nums), reverse=True):  # newest filing that actually lists organization donors
        try: raw = get(f"https://docquery.fec.gov/dcdev/posted/{num}.fec").decode("latin-1")
        except Exception as e: print("sponsors: fetch", num, e); continue
        sep = "\x1c" if "\x1c" in raw else ","
        kinds = {}
        for f in csv.reader(raw.replace("\r\n", "\n").split("\n"), delimiter=sep):  # NOT splitlines(): it treats the \x1c field separator as a line break
            f = [x.strip() for x in f]
            if not f: continue
            kinds[f[0][:5].upper()] = kinds.get(f[0][:5].upper(), 0) + 1
            if not f[0].upper().startswith("F132"): continue
            up = [x.upper() for x in f[:8]]
            if "ORG" not in up: continue
            name = f[up.index("ORG") + 1]
            di = next((i for i in range(8, len(f)) if re.fullmatch(r"(19|20)\d{6}", f[i])), None)  # donation date (YYYYMMDD); the amount follows it
            try: amt = float(f[di + 1]) if di is not None else 0.0
            except (ValueError, IndexError): amt = 0.0
            if name: orgs[name.upper()] = orgs.get(name.upper(), 0) + amt
        print("sponsors: filing", num, "record types:", dict(sorted(kinds.items(), key=lambda kv: -kv[1])[:6]), "| org donors:", len(orgs))
        if orgs: used = num; break
        time.sleep(1)
    nums = [used or max(nums)]
    titles = {v["ticker"].upper(): v["title"] for v in json.loads(get("https://www.sec.gov/files/company_tickers.json")).values()}
    match = grid.build_matcher(titles)
    keys = {}
    for tk, ti in titles.items(): keys.setdefault(" ".join(grid.norm_name(ti)), []).append((tk, ti))
    def find(nm):
        h = match(nm)[0]
        if h: return h
        toks = list(grid.norm_name(nm))
        for n in range(len(toks) - 1, 0, -1):  # subsidiary names: "TOYOTA MOTOR NORTH AMERICA" -> "TOYOTA MOTOR"
            k = " ".join(toks[:n])
            if len(k) >= 4 and k in keys and len(keys[k]) <= 2: return keys[k][0]
        for n in range(len(toks), 0, -1):  # "COINBASE INC" -> Coinbase Global; "GOLDMAN SACHS & CO" -> Goldman Sachs Group
            if n == 1 and (len(toks) != 1 or len(toks[0]) < 5): continue  # one word only if it's the donor's whole name
            hits = {k for k in keys if k.split()[:n] == toks[:n]}
            if len(hits) == 1: return keys[hits.pop()][0]
        return None
    n = 0
    for nm, amt in orgs.items():
        h = find(nm)
        c.execute("INSERT OR REPLACE INTO trump_sponsors VALUES(?,?,?,?)", (nm, amt, h[0] if h else None, h[1] if h else None)); n += bool(h)
    c.commit()
    print(f"SPONSORS: {len(orgs)} organization donors (filing {max(nums)}) -> {n} matched to listed companies")

def ingest_exec(days=200, max_pdfs=60):
    from pypdf import PdfReader
    c, recs, start = db(), [], 0
    cutoff = (dt.date.today() - dt.timedelta(days=days))
    while True:
        d = json.loads(get(f"{OGE}?start={start}&length=100", {"Accept": "application/json"}))
        page = d.get("data") or []
        recs += page; start += len(page)
        if not page or start >= int(d.get("recordsTotal") or 0) or start > 20000: break
    todo = []
    for r in recs:
        m = re.search(r'href=["\']([^"\']+\.pdf)["\']', r.get("type") or "", re.I)
        if not m or not re.search(r"278[\s-]*T", r.get("type") or "", re.I): continue
        if re.search(r"trump,\s*donald", r.get("name") or "", re.I): continue  # scanned; handled separately later
        try: when = dt.datetime.strptime((r.get("docDate") or "")[:10], "%m/%d/%Y").date()
        except ValueError:
            try: when = dt.date.fromisoformat((r.get("docDate") or "")[:10])
            except ValueError: continue
        if when < cutoff: continue
        url = m.group(1) if m.group(1).startswith("http") else "https://extapps2.oge.gov" + m.group(1)
        if c.execute("SELECT 1 FROM exec_filings WHERE url=?", (url,)).fetchone(): continue
        todo.append((url, r, when))
    print(len(recs), "OGE records;", len(todo), "new 278-T filings")
    for url, r, when in todo[:max_pdfs]:
        time.sleep(0.5)
        try:
            text = " ".join(" ".join((pg.extract_text() or "").split()) for pg in PdfReader(io.BytesIO(get(url.replace(" ", "%20")))).pages)
        except Exception as e: print("pdf err", url, e); continue
        text = re.sub(r"#\s*DESCRIPTION.*?AMOUNT", " ", text, flags=re.S | re.I)
        last, _, first = (r.get("name") or "").partition(",")
        name = f"{first.split()[0] if first.split() else ''} {last}".strip()
        n = 0
        for i, m in enumerate(TX.finditer(text)):
            desc = m.group("desc").strip()
            if len(desc) > 160: desc = desc[-160:]
            tk = re.findall(r"\(([A-Z][A-Z.\-]{0,5})\)", desc)
            lo_hi = [float(x.replace(",", "")) for x in re.findall(r"\$([\d,]+)", m.group("amt"))]
            c.execute("""INSERT OR REPLACE INTO congress_trades(id,politician,party,chamber,ticker,asset,type,owner,amount_min,amount_max,
                         trade_date,disclosed_date,url,agency,title) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                      (f"{url}#{i}", name, None, "Executive", tk[-1] if tk else None, re.sub(r"\s*\([A-Z.\-]{1,6}\)\s*$", "", desc),
                       m.group("type").lower(), None, lo_hi[0] if lo_hi else None, lo_hi[-1] if len(lo_hi) > 1 else None,
                       dt.datetime.strptime(m.group("date"), "%m/%d/%Y").date().isoformat(), when.isoformat(), url,
                       r.get("agency"), r.get("title")))
            n += 1
        c.execute("INSERT OR REPLACE INTO exec_filings VALUES(?,?,date('now'))", (url, name))
        c.commit(); print(n, "trades:", name, "-", r.get("title"))

# ---------- Committees & industries ("trades what they regulate") ----------
LEG = "https://unitedstates.github.io/congress-legislators/"
norm = lambda n: [w for w in re.sub(r"[^a-z ]", "", re.sub(r"\b[a-z]\.? ", " ", re.sub(r",.*$", "", (n or "").lower()))).split() if w not in ("jr", "sr", "ii", "iii", "iv", "hon", "dr", "mr", "mrs", "ms")]

def ingest_committees():
    """Map each member (by several name spellings) to their current committees. Free, no key."""
    comms = {c["thomas_id"]: c["name"] for c in json.loads(get(LEG + "committees-current.json"))}
    members = json.loads(get(LEG + "committee-membership-current.json"))
    names, c = {}, db()
    c.execute("DELETE FROM member_committees")
    for l in json.loads(get(LEG + "legislators-current.json")):
        n, t = l["name"], l["terms"][-1]
        names[l["id"]["bioguide"]] = {n.get("official_full", ""), f'{n["first"]} {n["last"]}', f'{n.get("nickname", n["first"])} {n["last"]}'}
        for nm in names[l["id"]["bioguide"]]:
            if nm.strip():
                c.execute("INSERT OR REPLACE INTO member_info(name,party,state,district,chamber,official) VALUES(?,?,?,?,?,?)", (" ".join(norm(nm)), t.get("party"), t.get("state"),
                          f'{t["state"]}{int(t["district"]):02d}' if t.get("type") == "rep" and str(t.get("district", "")).lstrip("-").isdigit() else t.get("state"),
                          "House" if t.get("type") == "rep" else "Senate", n.get("official_full") or f'{n["first"]} {n["last"]}'))
    for cid, people in members.items():
        if cid not in comms: continue  # top-level committees only
        for m in people:
            for nm in names.get(m.get("bioguide"), {m.get("name", "")}):
                if nm.strip(): c.execute("INSERT OR IGNORE INTO member_committees VALUES(?,?)", (" ".join(norm(nm)), comms[cid]))
    c.commit(); print(c.execute("SELECT COUNT(DISTINCT committee) FROM member_committees").fetchone()[0], "committees")

def ingest_sectors():
    """SEC industry (SIC) code for each traded ticker, cached. Free, needs SEC_USER_AGENT."""
    c = db()
    ct = json.loads(get("https://www.sec.gov/files/company_tickers.json")).values()
    tick = {v["ticker"]: v["cik_str"] for v in ct}
    titles = {v["ticker"]: v["title"] for v in ct}
    for (t,) in c.execute("SELECT ticker FROM ticker_sic WHERE title IS NULL").fetchall():
        c.execute("UPDATE ticker_sic SET title=? WHERE ticker=?", (titles.get(t.upper().replace(".", "-")), t))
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
        c.execute("INSERT OR REPLACE INTO ticker_sic(ticker,sic,sic_desc,title) VALUES(?,?,?,?)", (t, sic, desc, titles.get(t.upper().replace(".", "-"))))
    c.commit(); print(len(todo), "tickers classified")

# ---------- Campaign money: did the company's PAC fund the member who traded it? ----------
FEC = "https://api.open.fec.gov/v1/"
SUFFIX = r"\b(inc|corp|corporation|co|company|plc|ltd|llc|lp|holdings?|group|the|class [a-z]|common stock|ordinary shares|adr|sa|nv|ag)\b\.?"

def fec(path, **q):
    from urllib.parse import urlencode
    time.sleep(0.4)  # 1,000 req/hour on a free key
    return json.loads(get(FEC + path + "?" + urlencode({**q, "api_key": os.environ["FEC_API_KEY"]}, doseq=True)))

CORP = r"\b(inc|incorporated|corp|corporation|co|company|companies|plc|ltd|llc|lp|holdings?|group|the|class [a-z]|common stock|ordinary shares|adr|sa|nv|ag|new|del|com)\b"
def core_name(t):
    t = re.sub(r"/[a-z]{2,3}/?", " ", (t or "").lower())
    t = re.sub(r"[^a-z0-9& ]", " ", t)
    t = re.sub(r"\s+", " ", re.sub(CORP, " ", t)).strip(" &")
    return t
NEXT_OK = {"inc", "incorporated", "corp", "corporation", "co", "company", "companies", "employees", "employee", "pac", "political", "good", "federal", "holdings", "group"}
AMBIG = {"progressive", "southern", "general", "united", "american", "national", "first", "liberty", "freedom", "patriot", "conservative",
         "democratic", "republican", "citizens", "future", "america", "common", "people", "peoples", "new", "western", "eastern", "northern", "pacific", "atlantic"}
def pac_match(core, contributor):
    """Contributor must START with the company's core name (PACs are named after the company);
    one-word names must be followed by a corporate/PAC word, so 'Progressive' != 'Progressive Caucus PAC'."""
    c = re.sub(r"\s+", " ", re.sub(r"[^a-z0-9& ]", " ", (contributor or "").lower())).strip()
    c = re.sub(r"^the ", "", c)
    if not c.startswith(core + " ") and c != core: return False
    if len(core.split()) == 1:
        nxt = c[len(core):].split()[:1]
        if core in AMBIG: return bool(nxt) and nxt[0] in NEXT_OK - {"pac", "political", "good", "federal"}  # 'Progressive PAC' could be ideological
        return bool(nxt) and nxt[0] in NEXT_OK
    return True

def ingest_fec(max_calls=500, budget_s=600):
    if not os.environ.get("FEC_API_KEY"): sys.exit("Set FEC_API_KEY")
    c, calls, t0 = db(), 0, time.time()
    titles = {t: ti for t, ti in c.execute("SELECT ticker, title FROM ticker_sic WHERE title IS NOT NULL")}
    for nm, tk, who in c.execute("SELECT name, ticker, who FROM fec_pac WHERE n>0 AND verified=1").fetchall():
        core = core_name(titles.get(tk) or "")  # re-check stored matches whenever the rules get stricter
        if core and not any(pac_match(core, w) for w in (who or "").split("; ")):
            c.execute("UPDATE fec_pac SET verified=NULL WHERE name=? AND ticker=?", (nm, tk))
    c.commit()
    pairs = c.execute("""SELECT DISTINCT t.politician, t.chamber, t.ticker, t.asset, COALESCE(f.n,0) FROM congress_trades t
                         LEFT JOIN fec_pac f ON f.name=t.politician AND f.ticker=t.ticker
                         WHERE t.ticker IS NOT NULL AND (f.name IS NULL OR f.verified IS NULL)
                         AND COALESCE(t.chamber,'') != 'Executive' ORDER BY COALESCE(f.n,0) DESC""").fetchall()
    for name, chamber, ticker, asset, _ in pairs:
        if calls >= max_calls or time.time() - t0 > budget_s: break  # rest continues next run
        cid = c.execute("SELECT committee_id FROM fec_candidates WHERE name=?", (name,)).fetchone()
        if cid is None:
            parts = norm(name); last = parts[-1].upper() if parts else ""
            try:
                r = fec("candidates/search/", q=" ".join(parts), office="S" if (chamber or "").lower() == "senate" else "H", per_page=20); calls += 1
            except Exception as e: print("fec err", name, e); calls += 1; continue
            hits = [x for x in r.get("results", []) if last and last in x["name"] and x.get("principal_committees")]
            hit = max(hits, key=lambda x: max(x.get("cycles") or [0]), default=None)
            cid = (hit["principal_committees"][0]["committee_id"],) if hit else ("",)
            c.execute("INSERT OR REPLACE INTO fec_candidates VALUES(?,?)", (name, cid[0]))
        total, n, url, who = 0, 0, None, None
        core = core_name(titles.get(ticker) or asset)
        if cid[0] and len(core) >= 3:
            try:
                r = fec("schedules/schedule_a/", committee_id=cid[0], contributor_name=core, is_individual="false",
                        min_date="2023-01-01", per_page=100, sort="-contribution_receipt_date"); calls += 1
            except Exception as e: print("fec err", name, ticker, e); calls += 1; continue
            rows = [x for x in r.get("results", []) if x.get("entity_type") in ("PAC", "ORG", "COM", "CCM") and pac_match(core, x.get("contributor_name"))]
            total, n = sum(x.get("contribution_receipt_amount") or 0 for x in rows), len(rows)
            who = "; ".join(sorted({x.get("contributor_name") for x in rows}))[:300] or None
            if n: url = f"https://www.fec.gov/data/receipts/?committee_id={cid[0]}&contributor_name={core.replace(' ', '+').replace('&', '%26')}&is_individual=false"
        c.execute("INSERT OR REPLACE INTO fec_pac(name,ticker,total,n,url,checked,verified,who) VALUES(?,?,?,?,?,date('now'),1,?)", (name, ticker, total, n, url, who))
        c.commit()
    print(calls, "FEC calls;", c.execute("SELECT COUNT(*) FROM fec_pac WHERE n>0 AND verified=1").fetchone()[0], "verified PAC links;",
          c.execute("SELECT COUNT(*) FROM fec_pac WHERE verified IS NULL").fetchone()[0], "awaiting re-check")

# ---------- Prices: return since each trade (free Yahoo chart API, Stooq fallback) ----------
def sane(ser):
    """Reject series with an impossible one-day jump (unadjusted split or bad data) instead of reporting fake returns."""
    v = [ser[k] for k in sorted(ser)]
    if any(b / a > 1.75 or b / a < 0.55 for a, b in zip(v, v[1:]) if a): return {}  # catches unadjusted splits (≈0.5 / 2.0)
    return ser

def series(t):
    """Daily closes {YYYY-MM-DD: close} for ~2 years."""
    try:
        d = json.loads(get(f"https://query1.finance.yahoo.com/v8/finance/chart/{t.replace('.', '-')}?range=2y&interval=1d",
                           {"User-Agent": "Mozilla/5.0"}))["chart"]["result"][0]
        closes = ((d["indicators"].get("adjclose") or [{}])[0].get("adjclose")) or d["indicators"]["quote"][0]["close"]  # split-adjusted
        out = {dt.datetime.utcfromtimestamp(ts).date().isoformat(): c for ts, c in zip(d["timestamp"], closes) if c}
        return sane(out)
    except Exception:
        try:
            rows = get(f"https://stooq.com/q/d/l/?s={t.lower().replace('.', '-')}.us&i=d").decode().splitlines()[1:]
            return sane({r.split(",")[0]: float(r.split(",")[4]) for r in rows[-520:] if r.count(",") >= 4})
        except Exception: return {}

def ingest_prices():
    c = db()
    need = {}
    for t, d, dd in c.execute("SELECT ticker, trade_date, disclosed_date FROM congress_trades WHERE ticker IS NOT NULL AND trade_date IS NOT NULL"):
        need.setdefault(t, set()).add(d)
        if dd: need[t].add(dd)
    try:
        for (t,) in c.execute("SELECT DISTINCT ticker FROM trump_sponsors WHERE ticker IS NOT NULL"): need.setdefault(t, set()).add("2025-01-20")
    except sqlite3.OperationalError: pass
    need.setdefault("SPY", set()).update(d for s_ in need.values() for d in s_)
    ok = 0
    os.makedirs("docs/data/px", exist_ok=True)
    for t, dates in need.items():
        time.sleep(0.3)
        ser = series(t)
        if not ser:
            c.execute("DELETE FROM px WHERE ticker=?", (t,))
            f = f"docs/data/px/{re.sub(r'[^A-Z0-9.-]', '', t.upper())}.json"
            if os.path.exists(f): os.remove(f)  # no stale chart/calculator data for rejected series
            continue
        days = sorted(ser); ok += 1
        keep = [d for d in days if d >= f"{dt.date.today().year - 1}-01-01"]
        if keep:
            d0 = dt.date.fromisoformat(keep[0])
            json.dump({"s": keep[0], "d": [(dt.date.fromisoformat(d) - d0).days for d in keep], "c": [round(ser[d], 2) for d in keep]},
                      open(f"docs/data/px/{re.sub(r'[^A-Z0-9.-]', '', t.upper())}.json", "w"), separators=(",", ":"))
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
    ("natural resources", [(1000, 1499), (2400, 2499)]), ("environment", [(1300, 1399), (2800, 2829), (2840, 2899), (4900, 4991)]),
    ("energy and commerce", [(2830, 2836), (3840, 3851), (8000, 8099), (6324, 6324), (4800, 4899), (7370, 7379)]),
    ("health, education, labor", [(2830, 2836), (3840, 3851), (8000, 8099), (6324, 6324), (8200, 8299)]),
    ("agriculture", [(100, 999), (2000, 2099), (2870, 2879), (5140, 5159)]),
    ("transportation", [(3710, 3716), (3720, 3729), (4000, 4799)]),
    ("commerce, science", [(3710, 3716), (4000, 4799), (4800, 4899), (7370, 7379), (3670, 3679)]),
    ("science, space", [(3760, 3769), (3670, 3679), (7370, 7379)]),
    ("veterans", [(8000, 8099), (2830, 2836)]),
    ("judiciary", [(7370, 7379)]),
    ("defense", [(3480, 3489), (3720, 3729), (3760, 3769), (3795, 3795), (3812, 3812), (3730, 3732), (8711, 8711)]),
    ("treasury", [(6000, 6799)]), ("securities and exchange", [(6000, 6799)]), ("federal reserve", [(6000, 6799)]),
    ("health and human", [(2830, 2836), (3840, 3851), (8000, 8099), (6324, 6324)]), ("food and drug", [(2830, 2836), (3840, 3851), (2000, 2099)]),
    ("interior", [(1000, 1499), (2400, 2499)]), ("environmental protection", [(1300, 1399), (2800, 2829), (2840, 2899), (2900, 2999), (4900, 4991)]),
    ("aeronautics", [(3720, 3729), (3760, 3769), (3812, 3812)]), ("communications commission", [(4800, 4899)]),
    ("department of commerce", [(3670, 3679), (7370, 7379), (4800, 4899), (3570, 3579)]),
]

def oversight(committees, sic):
    if not sic: return []
    return sorted({cm for cm in committees for kw, rs in OVERSIGHT
                   if kw in cm.lower() and any(a <= sic <= b for a, b in rs)})

# ---------- Export for GitHub Pages ----------
QUERIES = {
    "insiders": ("SELECT ticker,issuer,owner,role,direction,shares,price,value,trade_date,filed_date,url,owned_after,filed_at "
                 "FROM insider_trades WHERE direction IN ('buy','sell') ORDER BY filed_date DESC, value DESC LIMIT 3000"),
    "top-buys": ("SELECT ticker,issuer,COUNT(DISTINCT owner) insiders,SUM(value) total FROM insider_trades "
                 "WHERE direction='buy' AND value < 1e9 AND price <= 5000 AND ticker IS NOT NULL AND ticker NOT IN ('NONE','N/A','NA') GROUP BY ticker ORDER BY insiders DESC,total DESC LIMIT 50"),
    "congress": ("SELECT id,politician,party,chamber,ticker,asset,type,owner,amount_min,amount_max,trade_date,disclosed_date,url,agency,title "
                 "FROM congress_trades ORDER BY disclosed_date DESC, trade_date DESC LIMIT 15000"),
    "house-filings": "SELECT name,district,filed_date,url FROM house_filings ORDER BY filed_date DESC LIMIT 1000",
}

# ---------- Phone alerts (ntfy.sh push): new Watchdog items + members/stocks you follow ----------
SITE = "https://barksanto.github.io/copycongress/"

def alerts(data="docs/data/congress.json", watch="watch.json", seen_path="data/alert_seen.json"):
    rows = json.load(open(data))
    try: W = json.load(open(watch))
    except Exception: W = {}
    wm = [norm(m) for m in W.get("members", [])]; wt = {t.upper() for t in W.get("tickers", [])}
    key = lambda x: "|".join(str(x.get(k) or "") for k in ("politician", "ticker", "trade_date", "type", "amount_min", "owner", "disclosed_date"))
    try: seen = set(json.load(open(seen_path)))
    except Exception: seen = None
    keys = {key(x) for x in rows}
    topic = os.environ.get("NTFY_TOPIC", "").strip()
    if not topic and seen is None: print("alerts: NTFY_TOPIC secret not set yet; skipping"); return
    def send(title, body, tags):
        if not topic: print("alerts: NTFY_TOPIC not set; would send:", title, "|", body[:300]); return
        req = urllib.request.Request("https://ntfy.sh/" + topic, data=body.encode(), method="POST",
                                     headers={"Title": title.encode("ascii", "ignore").decode(), "Tags": tags, "Click": SITE, "Priority": "default"})
        urllib.request.urlopen(req, timeout=30); print("alert sent:", title)
    if seen is None:  # first run: remember everything, don't flood
        json.dump(sorted(keys), open(seen_path, "w"))
        send("CopyCongress alerts are on", "You'll get a push when new late filings, conflict trades, PAC-linked buys, or trades by members/stocks you follow appear.", "white_check_mark")
        return
    new = [x for x in rows if key(x) not in seen]
    def follows(x):
        n = norm(x["politician"])
        return (x.get("ticker") or "").upper() in wt or any(m and m[-1] == (n or [""])[-1] and (len(m) < 2 or m[0] == (n or [""])[0]) for m in wm)
    cong = lambda x: x.get("chamber") in ("House", "Senate")
    # top performers: members whose buys most reliably beat the S&P (Wilson lower bound on beat rate, 8+ scored buys)
    perf = {}
    for x in rows:
        if cong(x) and (x.get("type") or "").lower().startswith("purc") and x.get("ret_d") is not None and x.get("spy_d") is not None:
            p = perf.setdefault(x["politician"], [0, 0]); p[0] += 1; p[1] += x["ret_d"] > x["spy_d"]
    def wilson(n, k, z=1.28):
        if not n: return 0
        ph = k / n; return (ph + z * z / (2 * n) - z * ((ph * (1 - ph) + z * z / (4 * n)) / n) ** .5) / (1 + z * z / n)
    top = sorted(((wilson(n, k), m, n, k) for m, (n, k) in perf.items() if n >= 8), reverse=True)[:10]
    topset = {m: f"beat S&P on {k}/{n} buys" for _, m, n, k in top}
    print("alerts: top performers:", ", ".join(f"{m} ({v})" for m, v in topset.items()))
    lag = lambda x: (dt.date.fromisoformat(x["disclosed_date"]) - dt.date.fromisoformat(x["trade_date"])).days if x.get("trade_date") and x.get("disclosed_date") else 0
    buy = lambda x: (x.get("type") or "").lower().startswith("purc")
    tb = sorted([x for x in new if x["politician"] == "Donald J. Trump" and buy(x)], key=lambda x: -(x.get("amount_min") or 0))
    if tb:  # one push per new Trump report: his biggest buys, ⚡ = filed within 45 days (fast for him)
        fast = sum(1 for x in tb if lag(x) <= 45)
        body = "\n".join(f"• {'⚡ ' if lag(x) <= 45 else ''}{x['ticker']} ${(x.get('amount_min') or 0)/1000:,.0f}K+ (bought {x['trade_date'][5:]}, filed in {lag(x)}d)" for x in tb[:8])
        try: send(f"Trump bought {len(tb)} stocks ({fast} filed fast)", body + (f"\n+{len(tb) - 8} more" if len(tb) > 8 else ""), "us")
        except Exception as e: print("trump alert failed:", e); return
    groups = [("⭐ Top performer filed", [x for x in new if x["politician"] in topset]), ("👀 Followed", [x for x in new if follows(x) and x["politician"] not in topset]), ("⏰ Late (45d+)", [x for x in new if cong(x) and lag(x) > 45]),
              ("⚖️ Conflict", [x for x in new if x.get("oversees")]), ("💰 PAC-linked buy", [x for x in new if x.get("pac_total") and buy(x)])]
    line = lambda x: (("⚡ " if 0 < lag(x) <= 10 else "") + f"{x['politician']} {'bought' if buy(x) else 'sold'} {x.get('ticker') or (x.get('asset') or '')[:20]}"
                      + (f" ({lag(x)}d late)" if lag(x) > 45 else f" (filed in {lag(x)}d)" if 0 < lag(x) <= 10 else "") + (f" [{topset[x['politician']]}]" if x["politician"] in topset else ""))
    parts, total = [], 0
    for lab, xs in groups:
        if not xs: continue
        total += len(xs); uniq = list(dict.fromkeys(line(x) for x in xs))
        parts.append(f"{lab} ({len(xs)}):\n" + "\n".join("• " + u for u in uniq[:5]) + (f"\n  +{len(uniq) - 5} more" if len(uniq) > 5 else ""))
    if parts:
        try: send(f"CopyCongress: {total} new watchdog item{'s' if total != 1 else ''}", "\n\n".join(parts), "rotating_light")
        except Exception as e: print("alert send failed (will retry next run):", e); return
    else: print("alerts: nothing new to report (", len(new), "new rows )")
    json.dump(sorted(seen | keys), open(seen_path, "w"))

# ---------- Paper-trading log: fixed rules written in advance, scored only going forward ----------
PAPER_RULES = {
    "cluster": "3+ members bought the same stock within 30 days (newest disclosure in the last 7 days)",
    "fast": "A member bought and disclosed it within 10 days (disclosed in the last 7 days)",
    "all": "Every congressional buy disclosed in the last 7 days (the baseline to beat)",
}

def paper_log(out="docs/data"):
    """Once per day, record which stocks each fixed rule flags and today's price. Later runs score them vs SPY.
    Nothing is back-filled: the log only starts the day this runs, so it can't be tuned with hindsight."""
    c = db()
    c.execute("CREATE TABLE IF NOT EXISTS paper_picks(day TEXT, rule TEXT, ticker TEXT, entry REAL, spy_entry REAL, PRIMARY KEY(day, rule, ticker))")
    last_px = lambda t: c.execute("SELECT close, date FROM px WHERE ticker=? ORDER BY date DESC LIMIT 1", (t,)).fetchone()
    today = dt.date.today().isoformat(); wk = (dt.date.today() - dt.timedelta(days=7)).isoformat(); mo = (dt.date.today() - dt.timedelta(days=37)).isoformat()
    spy = last_px("SPY")
    if spy and not c.execute("SELECT 1 FROM paper_picks WHERE day=? LIMIT 1", (today,)).fetchone():
        buys = c.execute("SELECT politician, ticker, trade_date, disclosed_date FROM congress_trades WHERE ticker IS NOT NULL AND type LIKE 'purc%' AND disclosed_date>=?", (mo,)).fetchall()
        picks = {"all": set(), "fast": set(), "cluster": set()}
        by = {}
        for p, tk, td, dd in buys:
            if dd >= wk:
                picks["all"].add(tk)
                try:
                    if (dt.date.fromisoformat(dd) - dt.date.fromisoformat(td)).days <= 10: picks["fast"].add(tk)
                except Exception: pass
            by.setdefault(tk, []).append(((norm(p) or [""])[-1], td, dd))
        for tk, v in by.items():
            v.sort(key=lambda x: x[1])
            for x in v:
                win = {w[0] for w in v if 0 <= (dt.date.fromisoformat(w[1]) - dt.date.fromisoformat(x[1])).days <= 30}
                if len(win) >= 3 and max(w[2] for w in v) >= wk: picks["cluster"].add(tk); break
        n = 0
        for rule, tks in picks.items():
            for tk in tks:
                p = last_px(tk)
                if p: c.execute("INSERT OR IGNORE INTO paper_picks VALUES(?,?,?,?,?)", (today, rule, tk, p[0], spy[0])); n += 1
        c.commit(); print("paper log:", n, "picks recorded for", today)
    res = {"rules": PAPER_RULES, "started": (c.execute("SELECT MIN(day) FROM paper_picks").fetchone() or [None])[0], "by_rule": {}}
    spy_now = spy[0] if spy else None
    for rule in PAPER_RULES:
        rows = c.execute("SELECT day, ticker, entry, spy_entry FROM paper_picks WHERE rule=?", (rule,)).fetchall()
        ex = []
        for day, tk, e, se in rows:
            p = last_px(tk)
            if p and e and se and spy_now and day < today: ex.append((p[0] / e - 1) - (spy_now / se - 1))
        ex.sort()
        res["by_rule"][rule] = {"picks": len(rows), "scored": len(ex), "avg_vs_spy": round(sum(ex) / len(ex), 4) if ex else None,
                                "median_vs_spy": round(ex[len(ex) // 2], 4) if ex else None, "beat_rate": round(sum(x > 0 for x in ex) / len(ex), 3) if ex else None,
                                "days": len({r[0] for r in rows})}
    json.dump(res, open(f"{out}/paperlog.json", "w"), indent=1)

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
        if name == "insiders":
            for r in rows:
                if r["value"] >= 1e9 or r["price"] > 5000: r["suspect"] = 1
            seen = set(); rows[:] = [r for r in rows if not ((k := (r["owner"], r["ticker"], r["trade_date"], r["shares"], r["price"], r["direction"])) in seen or seen.add(k))]
        info = {n: (pa, st, di, ch, of) for n, pa, st, di, ch, of in c.execute("SELECT name, party, state, district, chamber, official FROM member_info")}
        bylast = {}
        for k, v in info.items(): bylast.setdefault((k.split()[-1] if k else "", v[3]), set()).add(v)
        def member(nm, chamber=None):
            p_ = norm(nm)
            if not p_: return None
            for key in (" ".join(p_), f"{p_[0]} {p_[-1]}"):
                if key in info: return info[key]
            cands = {v for (ln, ch), vs in bylast.items() if ln == p_[-1] and (not chamber or ch == chamber) for v in vs}
            return next(iter(cands)) if len({v[4] for v in cands}) == 1 else None
        if name == "house-filings":
            for r in rows:
                i = member(r["name"], "House")
                r["state"] = (r.get("district") or "")[:2] or None
                r["party"] = i[0] if i else None
        if name == "congress":
            clean = {t: a for t, a in c.execute("SELECT ticker, asset FROM congress_trades WHERE id NOT LIKE 'house:%' AND ticker IS NOT NULL AND asset IS NOT NULL")}
            clean.update({t: ti.title() for t, ti in c.execute("SELECT ticker, title FROM ticker_sic WHERE title IS NOT NULL")})
            today = dt.date.today().isoformat()
            rows[:] = [r for r in rows if not (r.get("trade_date") and (r["trade_date"] > today or (r.get("disclosed_date") and r["disclosed_date"] < r["trade_date"])))]
            for r in rows:
                a = r.get("asset") or ""
                opt = a.endswith(" (options)")
                if r["ticker"] in clean: a = clean[r["ticker"]]
                else:
                    a = re.sub(r"^.*?\$200\?\s*", "", a.replace(" (options)", ""))
                    a = re.sub(r"^(?:(?:SP|JT|DC)\s+)+", "", a).strip()
                a = re.sub(r"[\x00-\x1f]", "", a)
                if " > " in a: a = a.split(" > ")[-1]  # sub-account path ("O : Trust > Broker Asset")
                r["asset"] = a.strip() + (" (options)" if opt and not a.endswith("(options)") else "")
            seen, keep = {}, []
            for r in rows:
                rid = r.pop("id", "") or ""
                if rid.startswith("ocr:"): r["ocr"] = 1
            rows.sort(key=lambda r: 2 if r.get("ocr") else 1 if any(x in (r.get("url") or "") for x in ("ptr-pdfs", "efdsearch")) else 0)  # API, then official digital docs, then OCR
            for r in rows:  # same trade from another document (amended filing, or API + House PDF): keep the first
                nm = norm(r["politician"])
                k = (nm[-1] if nm else r["politician"].lower(), r.get("ticker") or r.get("asset"), r.get("trade_date"), (r.get("type") or "")[:4], r.get("amount_min"), r.get("amount_max"))
                u = seen.setdefault(k, r.get("url"))
                if u != r.get("url"): continue
                keep.append(r)
            rows[:] = keep
            for r in rows:
                if r.get("chamber") == "Executive": continue
                i = member(r["politician"], r.get("chamber"))
                if i:
                    r["party"], r["state"], r["district"] = r.get("party") or i[0], i[1], i[2]
                    if i[4]: r["_official"] = i[4]
            mc, sics = {}, {t: (s, d) for t, s, d in c.execute("SELECT ticker, sic, sic_desc FROM ticker_sic")}
            for n, cm in c.execute("SELECT name, committee FROM member_committees"): mc.setdefault(n, []).append(cm)
            pac = {(n, t): (tot, k, u) for n, t, tot, k, u in c.execute("SELECT name,ticker,total,n,url FROM fec_pac WHERE n>0 AND verified=1")}
            P = {(t, d): v for t, d, v in c.execute("SELECT ticker, date, close FROM px")}
            for r in rows:
                a, b = P.get((r["ticker"], r["trade_date"])), P.get((r["ticker"], "latest"))
                sa, sb = P.get(("SPY", r["trade_date"])), P.get(("SPY", "latest"))
                if a and b: r["ret"] = round(b / a - 1, 4)
                da, sda = P.get((r["ticker"], r.get("disclosed_date"))), P.get(("SPY", r.get("disclosed_date")))
                if da and b: r["ret_d"] = round(b / da - 1, 4)
                if sda and sb: r["spy_d"] = round(sb / sda - 1, 4)
                if sa and sb: r["spy_ret"] = round(sb / sa - 1, 4)
                if (r["politician"], r["ticker"]) in pac:
                    r["pac_total"], r["pac_n"], r["pac_url"] = pac[(r["politician"], r["ticker"])]
                cms = [r["agency"]] if r.get("chamber") == "Executive" and r.get("agency") else (mc.get(" ".join(norm(r.get("_official") or r["politician"]))) or mc.get(" ".join(norm(r["politician"])), []))
                sic, desc = sics.get(r["ticker"], (None, None))
                r["committees"], r["industry"] = cms, desc
                r["oversees"] = oversight(cms, sic)
            for r in rows:  # one display name per person across sources (official Congress name)
                if r.get("_official"): r["politician"] = r.pop("_official")
        json.dump(rows, open(f"{out}/{name}.json", "w"), separators=(",", ":"))
    try:  # Trump inaugural sponsors that are listed companies, with stock return since Inauguration Day vs the S&P 500
        px0 = lambda t: c.execute("SELECT close FROM px WHERE ticker=? AND date>='2025-01-20' ORDER BY date LIMIT 1", (t,)).fetchone()
        pxn = lambda t: c.execute("SELECT close FROM px WHERE ticker=? ORDER BY date DESC LIMIT 1", (t,)).fetchone()
        s0, sn = px0("SPY"), pxn("SPY"); sp = []
        for donor, amt, tk, title in c.execute("SELECT donor, amount, ticker, title FROM trump_sponsors WHERE ticker IS NOT NULL ORDER BY amount DESC"):
            a, b_ = px0(tk), pxn(tk)
            sp.append({"donor": donor, "amount": amt, "ticker": tk, "company": title, "ret": round(b_[0] / a[0] - 1, 4) if a and b_ else None,
                       "spy": round(sn[0] / s0[0] - 1, 4) if s0 and sn else None})
        json.dump({"since": "2025-01-20", "committee": "Trump Vance Inaugural Committee (FEC C00894162)", "sponsors": sp}, open(f"{out}/sponsors.json", "w"))
    except Exception as e: print("sponsors export err", e)
    try: paper_log(out)
    except Exception as e: print("paper log err", e)
    json.dump({"updated": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%MZ")}, open(f"{out}/meta.json", "w"))
    print("exported")

if __name__ == "__main__":
    p = argparse.ArgumentParser(); s = p.add_subparsers(dest="cmd", required=True)
    s.add_parser("insiders").add_argument("--days", type=int, default=3)
    s.add_parser("congress"); s.add_parser("export"); s.add_parser("committees"); s.add_parser("sectors"); s.add_parser("fec"); s.add_parser("prices"); s.add_parser("executive"); s.add_parser("live"); s.add_parser("house-ptrs"); s.add_parser("senate"); s.add_parser("senate-audit"); s.add_parser("ocr"); s.add_parser("scans-import"); s.add_parser("alerts"); s.add_parser("trump"); s.add_parser("sponsors")
    s.add_parser("house-index").add_argument("--year", type=int, default=dt.date.today().year)
    a = p.parse_args()
    {"insiders": lambda: ingest_insiders(a.days), "congress": ingest_congress, "export": export, "committees": ingest_committees, "sectors": ingest_sectors, "fec": ingest_fec, "prices": ingest_prices, "executive": ingest_exec, "house-ptrs": ingest_house_ptrs, "senate": ingest_senate, "senate-audit": senate_audit, "ocr": ingest_ocr, "scans-import": ingest_scans_import, "alerts": alerts, "trump": ingest_trump, "sponsors": ingest_sponsors, "live": ingest_live,
     "house-index": lambda: ingest_house_index(a.year)}[a.cmd]()
