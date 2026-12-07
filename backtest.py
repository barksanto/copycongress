"""Copy-trade backtest for one House member from their official PTR PDFs.
Usage: python backtest.py "Pelosi" 2026 1000"""
import io, json, re, sys, sqlite3, datetime as dt
from pypdf import PdfReader
from ingest import get, series

name, year, stake = sys.argv[1], sys.argv[2], float(sys.argv[3])
c = sqlite3.connect("data/trades.db")
docs = c.execute("SELECT doc_id, filed_date, url FROM house_filings WHERE name LIKE ? AND filed_date LIKE ? ORDER BY filed_date",
                 (f"%{name}%", f"{year}%")).fetchall()
ROW = re.compile(r"(?P<asset>[A-Z][^()\[\]]{2,120}?)\s*\((?P<tk>[A-Z][A-Z.\-]{0,5})\)\s*\[(?P<at>[A-Z]{2})\]\s*"
                 r"(?P<type>P|S(?:\s*\(partial\))?|E)\s+(?P<td>\d\d/\d\d/\d{4})\s*(?P<nd>\d\d/\d\d/\d{4})\s*"
                 r"\$(?P<lo>[\d,]+)\s*-\s*\$(?P<hi>[\d,]+)", re.I)
trades = []
for doc, filed, url in docs:
    text = " ".join(" ".join((p.extract_text() or "").split()) for p in PdfReader(io.BytesIO(get(url))).pages)
    for m in ROW.finditer(text):
        lo, hi = (float(m.group(k).replace(",", "")) for k in ("lo", "hi"))
        trades.append(dict(tk=m.group("tk"), at=m.group("at"), type=m.group("type")[0].upper(),
                           td=dt.datetime.strptime(m.group("td"), "%m/%d/%Y").date().isoformat(), filed=filed,
                           mid=(lo + hi) / 2, rng=f"${lo:,.0f}-${hi:,.0f}", asset=m.group("asset").strip()[-60:]))
trades = [t for t in trades if t["td"].startswith(year)]
print(f"{len(docs)} filings, {len(trades)} transactions dated {year}")
for t in trades: print(" ", t["td"], t["type"], t["tk"], t["at"], t["rng"], "filed", t["filed"], "|", t["asset"])

px = {}
def close(tk, d):
    s = px.setdefault(tk, series(tk))
    days = sorted(k for k in s if k >= d)
    return (s[days[0]], days[0]) if days else (None, None)
def last(tk):
    s = px.setdefault(tk, series(tk)); return s[max(s)] if s else None

def run(entry_key):
    """Each purchase gets a slice of the stake proportional to its reported midpoint; it's sold
    when she discloses a sale of that ticker (on the same date basis), else held to today."""
    buys = [t for t in trades if t["type"] == "P"]
    tot = sum(t["mid"] for t in buys)
    val = spy = 0; lines = []
    for b in buys:
        w = stake * b["mid"] / tot
        e, ed = close(b["tk"], b[entry_key]); se, _ = close("SPY", b[entry_key])
        sale = next((s for s in trades if s["type"] == "S" and s["tk"] == b["tk"] and s["td"] >= b["td"]), None)
        if sale: x, xd = close(b["tk"], sale[entry_key]); sx, _ = close("SPY", sale[entry_key])
        else: x, xd, sx = last(b["tk"]), "today", last("SPY")
        if not e or not x: lines.append(f"  {b['tk']}: no price data, kept as cash"); val += w; spy += w; continue
        val += w * x / e; spy += w * sx / se
        lines.append(f"  {b['tk']:6} ${w:7.2f} in {ed} @ {e:.2f} -> {xd} @ {x:.2f}  {x/e-1:+.1%}")
    return val, spy, lines

for key, label in [("td", "ON HER TRADE DATES (hypothetical, you couldn't know yet)"), ("filed", "ON DISCLOSURE DATES (what a copier could actually do)")]:
    v, s, lines = run(key)
    print(f"\n== {label} ==\n" + "\n".join(lines))
    print(f"RESULT {key}: ${stake:,.0f} -> ${v:,.2f} ({v/stake-1:+.1%}) | same dates in S&P 500 (SPY): ${s:,.2f} ({s/stake-1:+.1%})")
