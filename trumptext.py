"""One-off: save the embedded text layer of every Trump OGE 278-T PDF (for building a tolerant parser)."""
import io, json, os, re, sys
sys.path.insert(0, "."); import ingest as I
from pypdf import PdfReader
os.makedirs("trump_text", exist_ok=True)
recs, start = [], 0
while True:
    d = json.loads(I.get(f"{I.OGE}?start={start}&length=100", {"Accept": "application/json"}))
    page = d.get("data") or []; recs += page; start += len(page)
    if not page or start >= int(d.get("recordsTotal") or 0) or start > 20000: break
man = []
for r in recs:
    if not re.search(r"trump,\s*donald", r.get("name") or "", re.I): continue
    m = re.search(r'href=["\']([^"\']+\.pdf)["\']', r.get("type") or "", re.I)
    if not m: continue
    url = m.group(1) if m.group(1).startswith("http") else "https://extapps2.oge.gov" + m.group(1)
    try:
        pages = PdfReader(io.BytesIO(I.get(url.replace(" ", "%20")))).pages
        txt = "\n\f\n".join((p.extract_text() or "") for p in pages)
    except Exception as e: print("err", url, e); continue
    fn = re.sub(r"[^A-Za-z0-9.]+", "_", url.split("/")[-1])[:80] + ".txt"
    open("trump_text/" + fn, "w").write(txt)
    man.append({"file": fn, "url": url, "type": re.sub(r"<[^>]+>", "", r.get("type") or "")[:80], "docDate": r.get("docDate"), "pages": len(pages), "chars": len(txt)})
    print(fn, len(pages), "pages", len(txt), "chars")
json.dump(man, open("trump_text/manifest.json", "w"), indent=1)
