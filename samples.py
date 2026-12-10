"""One-off: save page images of a few scanned filings so the checkbox reader can be built against real pages."""
import os, re, subprocess, sqlite3, tempfile, shutil, sys
sys.path.insert(0, ".")
import ingest as I
out = "data/ocr_samples"; os.makedirs(out, exist_ok=True)
c = sqlite3.connect("data/trades.db")
docs = c.execute("""SELECT h.name, h.doc_id, h.url FROM ptr_done p JOIN house_filings h ON h.doc_id=p.doc_id
                    WHERE p.n=0 AND p.chars<200 ORDER BY h.filed_date DESC""").fetchall()
seen = {}
for name, doc, url in docs:
    if seen.get(name, 0) >= (2 if "Harshbarger" in name or "Khanna" in name else 1): continue
    seen[name] = seen.get(name, 0) + 1
    tmp = tempfile.mkdtemp(); open(f"{tmp}/a.pdf", "wb").write(I.get(url))
    subprocess.run(["pdftoppm", "-r", "200", "-gray", "-png", "-l", "3", f"{tmp}/a.pdf", f"{out}/house_{doc}"], check=True)
    shutil.rmtree(tmp); print("saved", name, doc)
try:
    req = I.efd_session()
    for uid, name, filed, path in c.execute("SELECT uid, name, filed, path FROM senate_paper ORDER BY filed DESC LIMIT 3"):
        imgs = [s for s in re.findall(r'<img[^>]+src="([^"]+)"', req(path)) if "static" not in s][:2]
        for i, s in enumerate(imgs):
            open(f"{out}/senate_{uid[:8]}_{i}.img", "wb").write(I.get(s if s.startswith("http") else I.EFD + s))
        print("saved senate", name, len(imgs), "pages")
except Exception as e: print("senate samples:", e)
