"""Checkbox-grid reader for scanned House/Senate paper PTRs.
Finds the table's column dividers, finds each trade row by its date, then measures ink in each type/amount box.
Returns only rows where exactly one type box and exactly one amount box are clearly marked."""
import re, subprocess, tempfile, os
try: import numpy as np, cv2  # only the scanned-page reader needs these; name matching works without them
except ImportError: np = cv2 = None

HOUSE_AMT = [(1001, 15000), (15001, 50000), (50001, 100000), (100001, 250000), (250001, 500000), (500001, 1000000),
             (1000001, 5000000), (5000001, 25000000), (25000001, 50000000), (50000001, None), (1000001, None)]
SENATE_AMT = [(1001, 15000), (15001, 50000), (50001, 100000), (100001, 250000), (250001, 500000), (500001, 1000000),
              (1000001, None), (1000001, 5000000), (5000001, 25000000), (25000001, 50000000), (50000001, None)]
HOUSE_TYPE = ["purchase", "sale", "sale (partial)", "exchange"]
SENATE_TYPE = ["purchase", "sale", "exchange"]

def tess(img, psm=7, extra=()):
    fd, p = tempfile.mkstemp(suffix=".png"); os.close(fd); cv2.imwrite(p, img)
    try: return subprocess.run(["tesseract", p, "-", "--psm", str(psm), *extra], capture_output=True, text=True, timeout=60).stdout
    finally: os.remove(p)

def tess_tsv(img, psm=6):
    fd, p = tempfile.mkstemp(suffix=".png"); os.close(fd); cv2.imwrite(p, img)
    try: out = subprocess.run(["tesseract", p, "-", "--psm", str(psm), "tsv"], capture_output=True, text=True, timeout=120).stdout
    finally: os.remove(p)
    rows = []
    for ln in out.splitlines()[1:]:
        f = ln.split("\t")
        if len(f) == 12 and f[11].strip(): rows.append((int(f[6]), int(f[7]), int(f[8]), int(f[9]), f[11].strip()))
    return rows  # x, y, w, h, text

def columns(bw):
    """x-boundaries of the table columns, taken where the most vertical dividers run side by side (the header label row)."""
    H, W = bw.shape
    vert = cv2.morphologyEx(bw, cv2.MORPH_OPEN, cv2.getStructuringElement(cv2.MORPH_RECT, (1, max(90, H // 18))))
    best, by = [], 0
    for y in range(0, H, 4):
        xs = np.where(vert[y] > 0)[0]
        if not len(xs): continue
        grp = np.split(xs, np.where(np.diff(xs) > 6)[0] + 1)
        cs = [int(g.mean()) for g in grp]
        if len(cs) > len(best): best, by = cs, y
    return best, by, vert

def read_page(gray, kind, scale=1.0, thresh="otsu"):
    if scale != 1.0: gray = cv2.resize(gray, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
    if thresh == "otsu": bw = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY_INV + cv2.THRESH_OTSU)[1]
    else: bw = cv2.adaptiveThreshold(gray, 255, cv2.ADAPTIVE_THRESH_MEAN_C, cv2.THRESH_BINARY_INV, 31, 15)
    xs, hy, vert = columns(bw)
    amts = HOUSE_AMT if kind == "house" else SENATE_AMT
    cols = [c for c in zip(xs[:-1], xs[1:]) if c[1] - c[0] >= 14]
    if len(cols) < 16: return [], f"only {len(cols)} columns found"
    amt_c = cols[-11:]
    aw = float(np.median([b - a for a, b in amt_c]))
    i = len(cols) - 12; date_c = []
    while i >= 0 and cols[i][1] - cols[i][0] > 1.45 * aw and len(date_c) < 2: date_c.insert(0, cols[i]); i -= 1
    type_c = []
    while i >= 0 and cols[i][1] - cols[i][0] <= 1.45 * aw and len(type_c) < 5: type_c.insert(0, cols[i]); i -= 1
    if not date_c or len(type_c) not in (3, 4, 5): return [], f"layout not recognized ({len(date_c)} date cols, {len(type_c)} type cols)"
    ndate, nt = len(date_c), len(type_c)
    types = HOUSE_TYPE if nt == 4 else SENATE_TYPE
    partial_c = None
    if nt == 5:  # attachment layout: Purchase | Sale | Exchange | Cap gains > $200 | Partial transaction
        partial_c = type_c[4]; type_c = type_c[:3]
    left = (xs[0], type_c[0][0])  # owner + asset text lives left of the type boxes
    # header bottom: first strong horizontal line below the label row
    horiz = cv2.morphologyEx(bw, cv2.MORPH_OPEN, cv2.getStructuringElement(cv2.MORPH_RECT, (max(40, bw.shape[1] // 25), 1)))
    lefts = cols[:-11 - ndate - nt]
    if kind == "house":
        ai_ = max(range(len(lefts)), key=lambda i: lefts[i][1] - lefts[i][0])
        asset_c = lefts[ai_]; own_c = lefts[ai_ - 1] if ai_ >= 1 and lefts[ai_ - 1][1] - lefts[ai_ - 1][0] < 160 * gray.shape[1] / 2200 else None
    else: asset_c, own_c = (cols[0][0] + 45, type_c[0][0]), None
    # trade rows: text lines in the trade-date column (ink profile), each read with a digits-only OCR
    dx0, dx1 = date_c[0]
    dbw = bw[hy:, dx0 + 4:dx1 - 4].copy(); dbw[vert[hy:, dx0 + 4:dx1 - 4] > 0] = 0; dbw[horiz[hy:, dx0 + 4:dx1 - 4] > 0] = 0
    prof = (dbw > 0).sum(1) > 2
    lines, y = [], 0
    while y < len(prof):
        if prof[y]:
            y2 = y
            while y2 < len(prof) and prof[y2]: y2 += 1
            if y2 - y >= 10: lines.append((hy + y, hy + y2))
            y = y2
        else: y += 1
    digits = ("-c", "tessedit_char_whitelist=0123456789/")
    def rd(c, y0, y1):
        a_, b_ = c
        crop = gray[max(0, y0 - 8):y1 + 8, a_ + 8:b_ - 6]
        votes = []
        for f in (3, 4):
            im = cv2.GaussianBlur(cv2.resize(crop, None, fx=f, fy=f, interpolation=cv2.INTER_CUBIC), (3, 3), 0)
            im = cv2.threshold(im, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)[1]
            for p in (7, 13):
                t = tess(cv2.copyMakeBorder(im, 30, 30, 30, 30, cv2.BORDER_CONSTANT, value=255), p, digits).strip()
                m = re.fullmatch(r"(\d{1,2})/(\d{1,2})/(\d{2}|\d{4})", t)
                if not m: continue
                mo, da, yr = map(int, m.groups()); yr = yr + 2000 if yr < 100 else yr
                if 1 <= mo <= 12 and 1 <= da <= 31: votes.append(f"{yr:04d}-{mo:02d}-{da:02d}")
        best = max(set(votes), key=votes.count, default=None)
        return best if best and votes.count(best) >= 2 and votes.count(best) > len(votes) - votes.count(best) else None  # a clear majority of 4 readings
    def ink(c, y0, y1):
        a_, b_ = c
        cell = bw[y0:y1, a_ + 2:b_ - 2]
        cnts = cv2.findContours(cell, cv2.RETR_LIST, cv2.CHAIN_APPROX_SIMPLE)[0]
        box = max((cv2.boundingRect(k) for k in cnts), key=lambda r: r[2] * r[3], default=None)
        if box and box[2] >= 0.5 * (b_ - a_) and 0.6 <= box[2] / max(box[3], 1) <= 1.6:  # a drawn checkbox: look only inside it
            x, y_, w, h = box; mx, my = int(w * 0.22), int(h * 0.22)
            inner = cell[y_ + my:y_ + h - my, x + mx:x + w - mx].copy()
            if inner.size:
                L = max(6, int(min(inner.shape) * 0.6))
                for k in ((1, L), (L, 1)):
                    inner[cv2.morphologyEx(inner, cv2.MORPH_OPEN, cv2.getStructuringElement(cv2.MORPH_RECT, k)) > 0] = 0
        else:  # grid cell: drop ruling lines, keep the middle
            inner = cell.copy(); inner[vert[y0:y1, a_ + 2:b_ - 2] > 0] = 0; inner[horiz[y0:y1, a_ + 2:b_ - 2] > 0] = 0
            p = max(2, (b_ - a_) // 8); inner = inner[:, p:-p]
        return float((inner > 0).mean()) if inner.size else 0.0
    def pick(cs, y0, y1):
        v = [ink(c, y0, y1) for c in cs]; s = sorted(range(len(v)), key=lambda i: -v[i]); base = float(np.median(v))
        top, sec = v[s[0]] - base, v[s[1]] - base
        return (s[0] if top >= 0.012 and sec <= 0.3 * top else None), v
    out = []
    hts = [y1 - y0 for y0, y1 in lines]; th = int(np.median(hts)) if hts else 20
    cs_ = [(a + b) / 2 for a, b in lines]; pitch = float(np.median(np.diff(cs_))) if len(cs_) > 2 else 4 * th
    for ly0, ly1 in lines:
        cy = (ly0 + ly1) // 2; half = max(min(int(th * 1.1), int(pitch * 0.46)), 12)
        y0, y1 = cy - half, cy + half
        tdate = rd(date_c[0], ly0, ly1)
        if not tdate: continue
        ndate_ = rd(date_c[1], ly0, ly1) if ndate == 2 else None
        ti, tv = pick(type_c, y0, y1); ai, av = pick(amt_c, y0, y1)
        if partial_c is not None and ti == 1 and ink(partial_c, y0, y1) - float(np.median(tv)) >= 0.012: ti = 2  # partial sale
        crop = lambda c: cv2.copyMakeBorder(gray[max(y0, ly0 - 8):min(y1, ly1 + 8), c[0] + 4:c[1] - 4], 8, 8, 8, 8, cv2.BORDER_CONSTANT, value=255)
        txt = " ".join(tess(crop(asset_c), 7).split())
        own = ""
        if own_c:
            reads = []
            for f in (3, 4):
                im = cv2.GaussianBlur(cv2.resize(gray[ly0 - 5:ly1 + 5, own_c[0] + 6:own_c[1] - 6], None, fx=f, fy=f, interpolation=cv2.INTER_CUBIC), (3, 3), 0)
                im = cv2.threshold(im, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)[1]
                reads.append(re.sub(r"[^A-Z]", "", tess(cv2.copyMakeBorder(im, 30, 30, 30, 30, cv2.BORDER_CONSTANT, value=255), 7, ("-c", "tessedit_char_whitelist=SPDCJT")).upper()))
            ink_own = float((bw[ly0 - 3:ly1 + 3, own_c[0] + 6:own_c[1] - 6] > 0).mean())
            own = reads[0] if reads[0] == reads[1] and reads[0] in ("SP", "DC", "JT") else ("" if ink_own < 0.01 else "?")
        if kind == "senate":
            txt = re.sub(r"^[\W\d]*(?=\()", "", txt); m = re.match(r"^\((S|J|DC)\)\s*", txt); own = m.group(1) if m else ""; txt = txt[m.end():] if m else txt
        own = {"SP": "spouse", "S": "spouse", "JT": "joint", "J": "joint", "DC": "child", "": "self"}.get(own)  # None = unreadable owner
        out.append({"y": cy / scale, "rowh": th * 2.2 / scale, "date": tdate, "notified": ndate_, "type": (HOUSE_TYPE[2] if partial_c is not None and ti == 2 else types[ti]) if ti is not None else None, "amount": amts[ai] if ai is not None else None,
                    "asset": txt, "owner": own,
                    "why": "owner unreadable" if own is None else None if ti is not None and ai is not None else f"unclear marks type={[round(x,3) for x in tv]} amt={[round(x,3) for x in av]}"})
    return out, f"{len(cols)} cols, {len(lines)} text lines, {len(out)} dated rows"

ABBR = {"SYS": "SYSTEMS", "INDS": "INDUSTRIES", "IND": "INDUSTRIES", "HLDGS": "HOLDINGS", "HLDG": "HOLDINGS", "CAP": "CAPITAL", "TECH": "TECHNOLOGY",
        "TECHNOLOGIES": "TECHNOLOGY", "INTL": "INTERNATIONAL", "FINL": "FINANCIAL", "GRP": "GROUP", "SVCS": "SERVICES", "SVC": "SERVICES",
        "MGMT": "MANAGEMENT", "PHARMACEUTICAL": "PHARMACEUTICALS", "PHARMA": "PHARMACEUTICALS", "COMMUNICATIONS": "COMMUNICATIONS", "COMMS": "COMMUNICATIONS",
        "BANCORPORATION": "BANCORP", "NATL": "NATIONAL", "AMER": "AMERICA", "AMERN": "AMERICAN", "LABS": "LABORATORIES", "MFG": "MANUFACTURING",
        "ING": "INC", "PTS": "PARTS", "COS": "COMPANIES", "RUBR": "RUBBER", "HL": "HOLDINGS", "HLDG": "HOLDINGS", "INTL": "INTERNATIONAL", "MTRS": "MOTORS", "PHARMACEUTICA": "PHARMACEUTICALS", "SVC": "SERVICES", "BANCSHARES": "BANCSHARES", "CORPORATIO": "CORPORATION", "SYS": "SYSTEMS", "INC.": "INC", "&": "AND", "SOLNS": "SOLUTIONS", "ENTMT": "ENTERTAINMENT", "PPTYS": "PROPERTIES", "RES": "RESOURCES"}
DROP = {"INCORPORATED", "INC", "CORP", "CORPORATION", "CO", "COMPANY", "CLASS", "CL", "A", "B", "C", "COMMON", "STOCK", "SHS", "SHARES", "ORD", "LTD", "PLC", "THE",
        "NEW", "DEL", "COM", "N", "V", "NV", "CLA", "CLB", "CLC", "CO.", "SA", "AG", "SE", "LP", "LLC", "ADR", "SPONSORED", "CMN", "OF"}

def norm_name(x):
    x = re.sub(r"[^A-Z0-9& ]", " ", x.upper().replace(".COM", " COM"))
    toks = [ABBR.get(t, t) for t in x.split()]
    return tuple(t for t in toks if t not in DROP and len(t) > 0)

def build_matcher(titles):
    """titles: {ticker: company title}. Returns match(text) -> (ticker, title) or (None, reason)."""
    import difflib
    by = {}
    for tk, ti in titles.items():
        k = norm_name(ti)
        if k: by.setdefault(" ".join(k), []).append((tk, ti))
    keys = list(by)
    def match(text):
        pt = re.search(r"\(([A-Z]{1,5}(?:[.\-][A-Z])?)\)", text)
        if pt and pt.group(1).replace(".", "-") in titles:
            tk = pt.group(1).replace(".", "-"); nm = set(norm_name(text[:pt.start()])); tt = set(norm_name(titles[tk]))
            if nm & tt or difflib.SequenceMatcher(None, " ".join(norm_name(text[:pt.start()])), " ".join(norm_name(titles[tk]))).ratio() >= 0.8:
                return (tk, titles[tk]), None
            return None, f"ticker {tk} doesn't fit name"
        text = re.sub(r"\(.*?\)", " ", text)
        k = " ".join(norm_name(text))
        if not k or len(k) < 3: return None, "no name"
        if k in by: return by[k][0], None
        toks = k.split()
        if len(toks) >= 2 and len(toks[-1]) >= 1:  # name cut off mid-word ("BRIGHT HORIZONS FAMILY S"): unique prefix match only
            pre = [kk for kk in keys if kk.split()[:len(toks) - 1] == toks[:-1] and len(kk.split()) >= len(toks) and kk.split()[len(toks) - 1].startswith(toks[-1])]
            if len(pre) == 1 and len(" ".join(toks)) >= 8: return by[pre[0]][0], None
        cand = difflib.get_close_matches(k, keys, n=2, cutoff=0.86)
        if not cand: return None, "no company match"
        r1 = difflib.SequenceMatcher(None, k, cand[0]).ratio()
        r2 = difflib.SequenceMatcher(None, k, cand[1]).ratio() if len(cand) > 1 else 0
        if r1 >= 0.92 and r2 < 0.86: return by[cand[0]][0], None
        return None, f"unsure match ({cand[0]} {r1:.2f})"
    return match

def load_gray(path):
    from PIL import Image
    return np.array(Image.open(path).convert("L"))

def read_doc(pages, kind, filed):
    """pages: list of grayscale images (~200 dpi). Two independent passes (different scale + threshold); keep rows both read identically."""
    passes = []
    live = set(range(len(pages)))
    for scale, th in ((1.0, "otsu"), (1.3, "adaptive")):
        rows = []
        for pi, g in enumerate(pages):
            if pi not in live: continue
            try: r, _ = read_page(g, kind, scale, th)
            except Exception: r = []
            rows += [dict(x, page=pi) for x in r]
        passes.append(rows)
        live = {r["page"] for r in rows if not r["why"]}
    stats = {"rows_a": len(passes[0]), "rows_b": len(passes[1])}
    agreed, taken = [], set()
    for r in passes[1]:
        if r["why"]: continue
        for j, q in enumerate(passes[0]):
            if j in taken or q["why"] or q["page"] != r["page"] or abs(q["y"] - r["y"]) > 0.5 * q["rowh"]: continue
            if (q["date"], q["notified"], q["type"], q["amount"], q["owner"]) == (r["date"], r["notified"], r["type"], r["amount"], r["owner"]):
                taken.add(j); agreed.append((q, r)); break
    stats["agreed"] = len(agreed)
    return agreed, stats
