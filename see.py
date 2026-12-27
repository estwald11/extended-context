"""Pages that must be seen: drawings, scans, pages with pictures, photos. Finds them by fixed rules and makes their images."""
import collections
import math
import concurrent.futures as cf, hashlib, json, os
from pathlib import Path
from extract import CFG, DATA, INSIDE, ROOT, garbled, unsigned

SEEN, IMAGES = DATA / "seen.json", DATA / "images"
A4, SIDE = 595 * 842, 1500          # 1500 pixels: the most the model reads of one image without shrinking it
TOKENS = 2450                       # of one image of that size, measured
RULES = "6"


def tokens(s):
    """Estimate for the Haiku 5.5 tokenizer, fitted on 20 measured pieces chosen to be as unlike each other as possible."""
    upper, digits, small = sum("A" <= c <= "Z" for c in s), sum("0" <= c <= "9" for c in s), sum("a" <= c <= "z" for c in s)
    rare = sum(c > "\u024f" and not "\u2010" <= c <= "\u2122" for c in s)
    accent, blank, lines = sum(c > "\x7f" for c in s) - rare, s.count(" "), s.count("\n")
    n = (small, upper, digits, accent, rare, len(s) - small - upper - digits - accent - rare - blank - lines, lines)
    return int(sum(x * w for x, w in zip(n, CFG.get("token_weights", WEIGHTS))))


WEIGHTS = (0.41, 1.00, 0.70, 2.22, 1.00, 1.77, 0.00)  # small letter, capital, digit, accent, rare sign, punctuation, line end


def file(path, sha):
    """Where the document itself is: a file inside a mail or an archive was laid aside by extract.py; a signed one is taken out of its envelope once."""
    e = os.path.splitext(path)[1].lower()
    f = INSIDE / f"{sha}{e}" if "!/" in path else ROOT / path
    if e == ".p7m":
        g = INSIDE / f"{sha}.pdf"
        if not g.exists():
            INSIDE.mkdir(exist_ok=True)
            part = g.with_suffix(f".{os.getpid()}")
            part.write_bytes(unsigned(f.read_bytes()))
            os.replace(part, g)
        return g
    return f


def cost(page, side):
    """Tokens of a page as one image with this many pixels on its longer side (width x height / 750, measured)."""
    r, z = page.rect, side / max(page.rect.width, page.rect.height)
    return int(r.width * z * r.height * z / 750) + 20


def table(page):
    """A table whose columns are lost when its rows become lines: merged heads, empty cells, cells of several lines."""
    if len(page.get_drawings()) > 3000:
        return False
    for t in page.find_tables().tables:
        rows = t.extract()
        if len(rows) > 3 and len(rows[0]) > 3:
            cells = [c for r in rows for c in r]
            if sum(not (c or "").strip() for c in cells) > 0.12 * len(cells) or sum("\n" in (c or "").strip() for c in cells) > 0.15 * len(cells):
                return True
    return False


def figure(page, usual):
    """A picture or a drawn figure that the text alone would lose; logos and frames that come back on other pages do not count."""
    r = page.rect
    area = sum(max(0, b[2] - b[0]) * max(0, b[3] - b[1]) for i in page.get_image_info(xrefs=True) if i["xref"] not in usual["pictures"] or not i["xref"] for b in [i["bbox"]])
    return area > 0.06 * r.width * r.height or curves(page) > usual["curves"] + 60


def curves(page):
    return sum(i[0] in ("c", "qu") for d in page.get_drawings() for i in d["items"])


def judge(page, usual):
    """[kind, side, keeps its text, parts across, parts down]: the form that loses nothing for the fewest tokens.
    drawing; page = only an image holds it; table = its columns need an image; maybe = image or text, whichever is smaller; no = text."""
    r = page.rect
    text, longer = page.get_text(), max(r.width, r.height)
    n = len(text.strip())
    letters = sorted((s["size"], len(s["text"].strip())) for b in page.get_text("dict", flags=0)["blocks"] for l in b.get("lines", []) for s in l["spans"] if s["text"].strip())
    total = sum(c for _, c in letters)

    def reach(share):  # the size of letter that all but this share exceed
        count = 0
        for size, c in letters:
            count += c
            if count > share * total:
                return size
        return 0

    if r.width * r.height / A4 > 2.6:
        # as many parts as make the letters 8 pixels high, 12 at most and where the letters are only lines (50 of 56 labels right, 52 with always 12)
        size = reach(0.1) if total >= 400 else 0
        nx, ny = (max(1, math.ceil(x * 8 / size * 1.12 / SIDE)) for x in (longer, min(r.width, r.height))) if size else (4, 3)
        return ["drawing", SIDE, True, *((nx, ny) if nx * ny < 12 else (4, 3))]
    small = reach(0.03)
    side = min(SIDE, max(1050, int(8 * longer / small))) if small else SIDE
    clear = bool(small) and small * side / longer >= 7  # below 7 pixels figures were misread
    broken = garbled(text)
    if n < 20 and not page.get_image_info() and len(page.get_drawings()) <= 20:
        return ["maybe", 1050, False, 0, 0]  # an empty page
    if n < 200 or broken or figure(page, usual):
        return ["page", SIDE if n < 200 or broken else max(1250, side), n >= 20 and not clear and not broken, 0, 0]
    return ["table" if clear and table(page) else "maybe" if clear else "no", side, False, 0, 0]


def look(job):
    """The pages a to z of a file, each with the hash of its pixels in second place."""
    path, sha, a, z = job
    if path.lower().endswith((".jpg", ".jpeg", ".png")):
        from PIL import Image
        return sha, {"1": ["page", sha, min(SIDE, max(Image.open(file(path, sha)).size)), False, 0, 0]}
    import fitz
    fitz.TOOLS.mupdf_display_errors(False)
    out = {}
    try:
        with fitz.open(file(path, sha)) as d:
            some = range(0, len(d), max(1, len(d) // 12))
            on = collections.Counter(x for k in some for x in {i["xref"] for i in d[k].get_image_info(xrefs=True)})
            bends = sorted(curves(d[k]) for k in some) if len(d) > 2 else [0]
            usual = dict(pictures={x for x, c in on.items() if c > 2 and c > 0.3 * len(some)}, curves=bends[len(bends) // 2])
            for k in range(a, min(z, len(d))):
                j = judge(d[k], usual)
                out[str(k + 1)] = [j[0], hashlib.md5(d[k].get_pixmap(dpi=100, colorspace="gray").samples).hexdigest() if j[0] != "no" else "", *j[1:]]
    except Exception:
        pass
    return sha, out


def pages(docs):
    """{sha: {page: [kind, hash of its pixels, longer side in pixels, whether the agent also gets its text, parts across, parts down]}}, remembered under the hash of the file."""
    old = json.loads(SEEN.read_text()) if SEEN.exists() else {}
    known = old.get("pages", {}) if old.get("rules") == RULES else {}
    todo = []
    for d in docs:
        if d["sha"] not in known and d["path"].lower().endswith((".pdf", ".pdf.p7m", ".jpg", ".jpeg", ".png")):
            n = max([int(p) for p, _ in json.loads((DATA / "text" / f"{d['sha']}.json").read_text(encoding="utf8"))["pages"] if p.isdigit()] or [1])
            todo += [(d["path"], d["sha"], a, a + 40 if a + 40 < n else 10**6) for a in range(0, n, 40)]
    if todo:
        with cf.ProcessPoolExecutor(10) as ex:
            for sha, p in ex.map(look, todo, chunksize=2):
                known.setdefault(sha, {}).update(p)
        SEEN.write_text(json.dumps(dict(rules=RULES, pages=known)))
    # plain pages share one form, so that nothing that runs over a page is torn between two agents: one that cannot be an image makes all of them text
    return {sha: {k: v for k, v in p.items() if v[0] in ("drawing", "page", "table") or v[0] == "maybe" and all(x[0] != "no" for x in p.values())} for sha, p in known.items()}


def price(kind, side, nx, ny):
    """Tokens of the images of a page."""
    return TOKENS * (1 + nx * ny * (nx * ny > 1)) + 40 if kind == "drawing" else int(TOKENS * 0.87 * (side / SIDE) ** 2) + 40


SHARP, LAP = 2000, 0.06   # the longer side of the largest image the model gets unshrunk, measured; how much the parts of a sheet overlap


def upright(p, kind):
    """Turns a page so that most of its letters stand upright."""
    ways = collections.Counter(tuple(round(x) for x in l["dir"]) for b in p.get_text("dict")["blocks"] for l in b.get("lines", []))
    turned = max(ways, key=ways.get) if ways else (1, 0)
    if not ways and kind == "drawing" and p.rect.height > p.rect.width * 1.2:
        turned = (0, 1)  # a sheet is wider than high: its letters are lines, so only its shape tells
    p.set_rotation((p.rotation + {(0, -1): 90, (0, 1): 270, (-1, 0): 180}.get(turned, 0)) % 360)
    return p


def grid(p, kind):
    """(pixels for a point, parts across, parts down) of a sheet. 1.15 pixels: 63 of 69 values of three sheets right, 1.7 gives 67 for twice the tokens, the PDF gave none.
    More where most letters would be lower than 8 pixels."""
    if kind != "drawing":
        return SHARP / max(p.rect.width, p.rect.height), 1, 1
    sizes, count, small = sorted((s["size"], len(s["text"].strip())) for b in p.get_text("dict", flags=0)["blocks"] for l in b.get("lines", []) for s in l["spans"] if s["text"].strip()), 0, 0
    for size, c in sizes:
        count += c
        if count > 0.1 * sum(c for _, c in sizes) and not small:
            small = size
    z = min(1.7, max(1.15, 8 / small)) if small and count >= 400 else 1.15
    return z, *(max(1, math.ceil(x * z * (1 + LAP) / SHARP)) for x in (p.rect.width, p.rect.height))


def sharp_tokens(p, kind):
    """Tokens and number of the images that sharp() makes of a page (width x height / 750, measured)."""
    r, (z, nx, ny) = p.rect, grid(p, kind)
    whole = r.width * r.height * (SHARP / max(r.width, r.height)) ** 2 / 750
    return int(whole + (r.width * r.height * z * z * (1 + LAP) ** 2 / 750 if nx * ny > 1 else 0)) + 60, 1 + nx * ny * (nx * ny > 1)


def made(sha, page):
    """The sharp images of a page, if all of them are there."""
    done = sorted(IMAGES.glob(f"{sha}_{page}_sharp_*.webp"))
    return done if done and len(done) == int(done[0].stem.split("_")[-1]) else []


def sharp(path, sha, page, kind):
    """The images of a page that is hard to read as a PDF, made once: the whole page, and of a large sheet also its parts, left to right and top to bottom."""
    import io
    from PIL import Image, ImageOps
    if done := made(sha, page):
        return done
    IMAGES.mkdir(exist_ok=True)
    if path.lower().endswith((".jpg", ".jpeg", ".png")):
        im = ImageOps.exif_transpose(Image.open(file(path, sha))).convert("RGB")
        im.thumbnail((SHARP, SHARP))
        shots = [im]
    else:
        import fitz
        fitz.TOOLS.mupdf_display_errors(False)
        with fitz.open(file(path, sha)) as d:
            p = upright(d[int(page) - 1], kind)
            r, (z, nx, ny) = p.rect, grid(p, kind)
            clips = [(r, SHARP / max(r.width, r.height))]
            if nx * ny > 1:
                w, h, o = r.width / nx, r.height / ny, LAP / 2
                clips += [(fitz.Rect(max(0, (i - o) * w), max(0, (j - o) * h), min(r.width, (i + 1 + o) * w), min(r.height, (j + 1 + o) * h)), z) for j in range(ny) for i in range(nx)]
            shots = [Image.open(io.BytesIO(p.get_pixmap(matrix=fitz.Matrix(z, z), clip=c, alpha=False).tobytes("png"))).convert("RGB") for c, z in clips]
    names = [IMAGES / f"{sha}_{page}_sharp_{k:02}_{len(shots):02}.webp" for k in range(len(shots))]
    for f, im in zip(names, shots):
        part = f.with_suffix(f".{os.getpid()}")
        im.save(part, "WEBP", quality=80, method=4)
        os.replace(part, f)
    return names


def make(job):
    try:
        sharp(*job)
    except Exception as x:
        return f"{job[0]} p.{job[2]}: {x}"


def images(path, sha, page, kind, side=SIDE, nx=4, ny=3):
    """The image files of a page, made once: upright, the whole first, then the parts from left to right and top to bottom."""
    import fitz
    fitz.TOOLS.mupdf_display_errors(False)
    cut = kind == "drawing" and nx * ny > 1
    names = [IMAGES / f"{sha}_{page}_{f'{nx}x{ny}' if cut else side}_{k}.jpg" for k in range(1 + nx * ny if cut else 1)]
    if all(f.exists() for f in names):
        return names
    IMAGES.mkdir(exist_ok=True)
    if path.lower().endswith((".jpg", ".jpeg", ".png")):
        from PIL import Image, ImageOps
        im = ImageOps.exif_transpose(Image.open(file(path, sha))).convert("RGB")
        im.thumbnail((SIDE, SIDE))
        im.save(names[0], quality=88)
        return names
    with fitz.open(file(path, sha)) as d:
        p = d[int(page) - 1]
        ways = {}
        for b in p.get_text("dict")["blocks"]:
            for l in b.get("lines", []):
                ways[tuple(round(x) for x in l["dir"])] = ways.get(tuple(round(x) for x in l["dir"]), 0) + 1
        turned = max(ways, key=ways.get) if ways else (1, 0)
        if not ways and kind == "drawing" and p.rect.height > p.rect.width * 1.2:
            turned = (0, 1)  # a sheet is wider than high: its letters are lines, so only its shape tells
        p.set_rotation((p.rotation + {(0, -1): 90, (0, 1): 270, (-1, 0): 180}.get(turned, 0)) % 360)
        r = p.rect
        clips = [r]
        if cut:
            nx, ny = (nx, ny) if r.width >= r.height else (ny, nx)
            w, h = r.width / nx, r.height / ny
            clips += [fitz.Rect(max(0, (i - .08) * w), max(0, (j - .08) * h), min(r.width, (i + 1.08) * w), min(r.height, (j + 1.08) * h)) for j in range(ny) for i in range(nx)]
        for f, c in zip(names, clips):
            z = side / max(c.width, c.height)
            f.write_bytes(p.get_pixmap(matrix=fitz.Matrix(z, z), clip=c, alpha=False).tobytes("jpg", jpg_quality=88))
    return names
