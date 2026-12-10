"""Render every scanned filing (House hand-delivered PTRs + Senate paper PTRs) to page images + a manifest, for transcription."""
import json, os, re, sqlite3, subprocess, sys
sys.path.insert(0, ".")
import ingest as I
from PIL import Image
out = "scan_pages"; os.makedirs(out, exist_ok=True)
c = sqlite3.connect("data/trades.db"); man = []
for d, n, f, u in c.execute("SELECT h.doc_id, h.name, h.filed_date, h.url FROM ptr_done p JOIN house_filings h ON h.doc_id=p.doc_id WHERE p.n=0 AND p.chars<200"):
    try:
        open("/tmp/a.pdf", "wb").write(I.get(u))
        subprocess.run(["pdftoppm", "-r", "170", "-gray", "-jpeg", "-jpegopt", "quality=80", "/tmp/a.pdf", f"{out}/house_{d}"], check=True, timeout=300)
        pg = sorted(x for x in os.listdir(out) if x.startswith(f"house_{d}-"))
        man.append({"doc": f"house:{d}", "name": n, "filed": f, "url": u, "pages": pg}); print("house", n, len(pg))
    except Exception as e: print("err", d, e)
req = I.efd_session()
for uid, n, f, p in c.execute("SELECT uid, name, filed, path FROM senate_paper"):
    try:
        pg = []
        for i, s in enumerate(x for x in re.findall(r'<img[^>]+src="([^"]+)"', req(p)) if "static" not in x):
            open("/tmp/x.img", "wb").write(I.get(s if s.startswith("http") else I.EFD + s))
            im = Image.open("/tmp/x.img").convert("L"); r = 2200 / max(im.size)
            if r < 1: im = im.resize((int(im.width * r), int(im.height * r)))
            fn = f"senate_{uid}-{i:02}.jpg"; im.save(f"{out}/{fn}", quality=80); pg.append(fn)
        man.append({"doc": f"senate:{uid}", "name": n, "filed": f, "url": I.EFD + p, "pages": pg}); print("senate", n, len(pg))
    except Exception as e: print("err", uid, e)
json.dump(man, open(f"{out}/manifest.json", "w"), indent=1)
