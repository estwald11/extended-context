"""Read the original project files into text by page. Needs no index: every text is cached under the hash of its file.

  python extract.py [--only "part of a path"] [--jobs 6]
"""
import argparse, collections, concurrent.futures as cf, datetime, hashlib, io, json, os, re, subprocess, sys, time, zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
if not (HERE / "config.json").exists():  # which project this copy holds: said once with "python agents.py setup folder"; as _project_agents inside a project it is that one
    _r = Path(sys.argv[2]).expanduser().resolve() if sys.argv[1:2] == ["setup"] and len(sys.argv) > 2 else HERE.parent if HERE.name == "_project_agents" else None
    if not _r or not _r.is_dir():
        sys.exit("Say first which project this copy is to hold: python agents.py setup \"C:\\path\\of the project\"")
    _c = json.loads((HERE / "config.example.json").read_text(encoding="utf8"))
    _c.update(project=_r.name, root=str(_r), data_dir="~/.extended-context/" + re.sub(r"\W+", "-", _r.name).strip("-").lower(), skip_folders=sorted({"_project_agents", HERE.name}))
    (HERE / "config.json").write_text(json.dumps(_c, ensure_ascii=False, indent=2), encoding="utf8")
CFG = json.loads((HERE / "config.json").read_text(encoding="utf8"))
ROOT, DATA = (HERE / CFG["root"]).resolve(), Path(CFG["data_dir"]).expanduser()
TEXT, INSIDE = DATA / "text", DATA / "inside"
VERSIONS = {".msg": "5", ".docx": "6", ".xlsx": "8", ".xlsm": "8", ".xls": "8", ".zip": "4", ".pptx": "5", ".doc": "4", ".dot": "4", "": "3"}  # raise one when that reader changes: only files of that type are read again


def version(name):
    e = os.path.splitext(name.lower().removesuffix(".p7m"))[1]
    return VERSIONS.get(e, VERSIONS[""])


def garbled(t):
    """The PDF draws the right letters but its text layer holds wrong ones (fonts without a proper letter table)."""
    s = re.sub(r"\s", "", t)
    letters = [c for c in s.lower() if c.isalpha()]
    if len(s) < 150 or sum(c > "\u2e80" and c < "\ud800" for c in letters) > 0.3 * len(s):
        return False
    odd = sum(c == "\ufffd" or "\ue000" <= c <= "\uf8ff" or c < " " or "\x7f" <= c <= "\x9f" for c in s)
    vowels = sum(c in "aeiouyàèéìòùäöü" for c in letters)
    return odd > 0.03 * len(s) or (len(letters) > 200 and vowels < 0.2 * len(letters)) or sum(c.isalnum() for c in s) < 0.4 * len(s)


def recognise(page, always=False):
    """Text of a scanned page or of a drawing whose letters are lines (tesseract, on this computer)."""
    if not always and not page.get_images() and len(page.get_drawings()) < 20:
        return ""
    big = page.rect.width * page.rect.height > 4 * 595 * 842
    pix = page.get_pixmap(dpi=min(200 if big else 250, int(9000 * 72 / max(page.rect.width, page.rect.height))), colorspace="gray")
    r = subprocess.run(["tesseract", "-", "-", "-l", CFG.get("ocr_language", "eng"), "--psm", "11" if big else "3"], input=pix.tobytes("png"), capture_output=True, env={**os.environ, "OMP_THREAD_LIMIT": "1"}, timeout=400)
    t = "\n".join(l for l in r.stdout.decode("utf8", "replace").splitlines() if len(re.sub(r"\W", "", l)) > 1)
    return "(text recognised from an image: letters and figures can be wrong)\n" + t if len(t) > 20 else ""


def pdf(b):
    import fitz
    fitz.TOOLS.mupdf_display_errors(False)
    out = []
    with fitz.open(stream=b, filetype="pdf") as d:
        for n, p in enumerate(d, 1):
            rows = []
            for w in sorted(p.get_text("words"), key=lambda w: ((w[1] + w[3]) / 2, w[0])):
                y = (w[1] + w[3]) / 2
                if rows and abs(rows[-1][0] - y) < 3:
                    rows[-1][1].append((w[0], w[4]))
                else:
                    rows.append([y, [(w[0], w[4])]])
            text = "\n".join(" ".join(t for _, t in sorted(r[1])) for r in rows)
            broken = garbled(text)
            if (broken or len(text.strip()) < 20) and CFG.get("ocr_language"):
                try:
                    text = recognise(p, broken) or text
                except subprocess.TimeoutExpired:
                    pass
            out.append([str(n), text])
    return out


def cell(v):
    if v is None or v == "":
        return ""
    if isinstance(v, float):
        return f"{v:.4f}".rstrip("0").rstrip(".")
    if isinstance(v, datetime.datetime):
        return v.strftime("%Y-%m-%d")
    return re.sub(r"\s+", " ", str(v)).strip()


def column(i):
    return (column(i // 26 - 1) if i > 25 else "") + chr(65 + i % 26)


def sheet(name, rows):
    lines = []
    for n, r in enumerate(rows, 1):
        r = [cell(v) for v in r]
        while r and not r[-1]:
            r.pop()
        if any(r):  # empty cells are left out; the cell after a gap names its column
            full = [(i, v) for i, v in enumerate(r) if v]
            lines.append(f"r{n}: " + " | ".join(v if i == (full[k - 1][0] + 1 if k else 0) else f"{column(i)}: {v}" for k, (i, v) in enumerate(full)))
    return [name, "\n".join(lines)]


def xlsx(b):
    import openpyxl
    w = openpyxl.load_workbook(io.BytesIO(b), data_only=True, read_only=True)
    return marked([sheet(s.title, s.iter_rows(values_only=True)) for s in w.worksheets], b)


def xls(b):
    import xlrd
    if b[:2] == b"PK":
        return xlsx(b)
    w = xlrd.open_workbook(file_contents=b)
    out = [sheet(s.name, (s.row_values(i) for i in range(s.nrows))) for s in w.sheets()]
    try:  # its values come from the file itself; formulas and colours by way of the Excel of this computer
        return marked(out, office(b, "xls"))
    except Exception:
        return out


COLOURS = dict(rosso=(255, 0, 0), arancione=(255, 165, 0), giallo=(255, 255, 0), verde=(0, 176, 80), azzurro=(0, 176, 240), blu=(0, 0, 255), viola=(112, 48, 160), rosa=(255, 153, 204), marrone=(150, 80, 30), grigio=(160, 160, 160), nero=(0, 0, 0), bianco=(255, 255, 255))
COLOURS |= {"verde chiaro": (198, 239, 206), "azzurro chiaro": (200, 225, 245), "giallo chiaro": (255, 242, 204), "arancione chiaro": (252, 228, 214), "grigio chiaro": (217, 217, 217), "rosso chiaro": (255, 199, 206)}


def colour(c, theme):
    """The name of a colour of a cell or of its letters; "" = none, black or white."""
    if c is None:
        return ""
    try:
        if c.type == "theme":
            v = theme[c.theme]
        elif c.type == "indexed":
            from openpyxl.styles.colors import COLOR_INDEX
            v = COLOR_INDEX[c.indexed][-6:]
        else:
            v = c.rgb[-6:]
        rgb = [int(v[i:i + 2], 16) for i in (0, 2, 4)]
    except (IndexError, TypeError, ValueError, AttributeError):
        return ""
    t = c.tint or 0
    rgb = [x * (1 + t) if t < 0 else x + (255 - x) * t for x in rgb]
    name = min(COLOURS, key=lambda n: sum((a - b) ** 2 for a, b in zip(COLOURS[n], rgb)))
    return "" if name in ("nero", "bianco") else name


def areas(cells, same=lambda a, b, down, right: a == b):
    """{(row, column): value} -> [(first cell, last cell, value)]: equal neighbours become one area, first down, then to the right."""
    runs, done = [], set()
    for r, c in sorted(cells, key=lambda k: (k[1], k[0])):
        if (r, c) in done:
            continue
        z = r
        while (z + 1, c) in cells and same(cells[r, c], cells[z + 1, c], z + 1 - r, 0):
            z += 1
        done |= {(k, c) for k in range(r, z + 1)}
        for x in runs:
            if x[0] == r and x[2] == z and x[3] == c - 1 and same(cells[r, x[1]], cells[r, c], 0, c - x[1]):
                x[3] = c
                break
        else:
            runs.append([r, c, z, c])
    return [(r, c, z, d, cells[r, c]) for r, c, z, d in sorted(runs)]


def marked(pages, b, block=60):
    """Adds to the rows what their values do not show: formulas, colours, struck-out and hidden cells, per cent, merged cells.
    Written for areas, after every 60 rows, so that they stay with the agent that holds the rows."""
    import openpyxl
    from openpyxl.formula.translate import Translator
    from openpyxl.utils import get_column_letter as L
    from lxml import etree
    w = openpyxl.load_workbook(io.BytesIO(b))
    theme = []
    if w.loaded_theme:
        s = etree.fromstring(w.loaded_theme).find(".//{*}clrScheme")
        theme = [(k[0].get("lastClr") or k[0].get("val")) for k in s]
        theme[0:4] = [theme[1], theme[0], theme[3], theme[2]]  # the order in which cells count them
    at = lambda r, c, z, d: f"{L(c)}{r}" + (f":{L(d)}{z}" if (r, c) != (z, d) else "")
    moved = {}

    def follows(a, b, down, right):
        if a[0] == b[0]:
            return True
        k = (a, down, right)
        if k not in moved:
            try:
                moved[k] = Translator(a[0], origin=a[1]).translate_formula(row_delta=down, col_delta=right)
            except Exception:
                moved[k] = None
        return moved[k] == b[0]

    out = []
    for title, text in pages:
        s = w[title] if title in w.sheetnames else None
        if s is None or not hasattr(s, "iter_rows"):
            out.append([title, text])
            continue
        kinds = {k: collections.defaultdict(dict) for k in ("Formule", "Sfondo", "Caratteri colorati", "Barrato", "Formato %")}
        for row in s.iter_rows():
            for x in row:
                n, k = (x.row - 1) // block, (x.row, x.column)
                if x.fill is not None and x.fill.fill_type == "solid" and (v := colour(x.fill.fgColor, theme)):
                    kinds["Sfondo"][n][k] = v
                if x.value is None:
                    continue
                if x.data_type == "f":
                    f = getattr(x.value, "text", x.value)
                    if isinstance(f, str):
                        kinds["Formule"][n][k] = ("=" + f.lstrip("="), x.coordinate)
                if x.font is not None:
                    if v := colour(x.font.color, theme):
                        kinds["Caratteri colorati"][n][k] = v
                    if x.font.strike:
                        kinds["Barrato"][n][k] = ""
                if isinstance(x.number_format, str) and "%" in x.number_format:
                    kinds["Formato %"][n][k] = ""
        notes = collections.defaultdict(list)
        for kind, blocks in kinds.items():
            for n, cells in blocks.items():
                if kind == "Formule":
                    notes[n].append(kind + ": " + "; ".join(f"{at(*a)} {v[0]}" for *a, v in areas(cells, follows)))
                else:
                    by = collections.defaultdict(list)
                    for *a, v in areas(cells):
                        by[v].append(at(*a))
                    notes[n] += [f"{kind}{' ' + v if v else ''}: {' '.join(x)}" for v, x in by.items()]
        for m in s.merged_cells.ranges:
            notes[(m.min_row - 1) // block, "u"].append(m.coord)
        for (n, _), x in [(k, notes.pop(k)) for k in [k for k in notes if isinstance(k, tuple)]]:
            notes[n].append("Celle unite: " + " ".join(x))
        for r, d in s.row_dimensions.items():
            if d.hidden:
                kinds.setdefault("h", collections.defaultdict(dict))[(r - 1) // block][r, 1] = ""
        for n, cells in kinds.get("h", {}).items():
            notes[n].append("Righe nascoste: " + " ".join(f"{r}-{z}" if z > r else str(r) for r, _, z, _, _ in areas(cells)))
        head = [f"Foglio nascosto"] if s.sheet_state != "visible" else []
        if cols := [f"{L(d.min)}-{L(min(d.max, s.max_column))}" if d.max > d.min else L(d.min) for d in s.column_dimensions.values() if d.hidden and d.min and d.min <= s.max_column]:
            head.append("Colonne nascoste: " + " ".join(cols))
        lines, new, now = text.split("\n"), head, None
        rows = lambda n: [f"[r{n * block + 1}-{(n + 1) * block}] {x}" for x in notes.pop(n, [])]
        for l in lines:
            if m := re.match(r"r(\d+): ", l):
                n = (int(m[1]) - 1) // block
                if now is not None and n != now:
                    new += rows(now)
                now = n
            new.append(l)
        if now is not None:
            new += rows(now)
        for n in sorted(notes):
            new += rows(n)
        out.append([title, "\n".join(new)])
    return out


def docx(b):
    import docx as D
    from docx.table import Table
    from docx.text.paragraph import Paragraph
    from lxml import etree
    W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
    words = lambda e: re.sub(r"\s+", " ", " ".join("".join(t.text or "" for t in p.iter("{%s}t" % W)) for p in e.iter("{%s}p" % W))).strip()
    d, out = D.Document(io.BytesIO(b)), []
    for e in d.element.body.iterchildren():
        if e.tag.endswith("}p"):
            out.append(Paragraph(e, d).text)
        elif e.tag.endswith("}tbl"):
            for r in Table(e, d).rows:
                out.append(" | ".join(dict.fromkeys(cell(c.text) for c in r.cells)))
        for t in e.iter("{%s}txbxContent" % W):  # text boxes
            out.append(words(t))
    with zipfile.ZipFile(io.BytesIO(b)) as z:
        for part, title in (("word/header", "Intestazione"), ("word/footer", "Piè di pagina"), ("word/footnotes", "Note a piè di pagina"), ("word/endnotes", "Note di chiusura")):
            notes = [f"{i}. {t}" if "notes" in part else t for f in sorted(z.namelist()) if f.startswith(part) for i, t in enumerate((words(n) for n in etree.fromstring(z.read(f)) if n.get("{%s}type" % W) is None), 1) if t]
            if notes:
                out += [f"[{title}]", *dict.fromkeys(notes)]
    text = "\n".join(out)
    return [[str(i // 6000 + 1), text[i:i + 6000]] for i in range(0, len(text), 6000)]


def pptx(b):
    import pptx as P
    return [[str(n), "\n".join(s.text_frame.text for s in p.shapes if s.has_text_frame)] for n, p in enumerate(P.Presentation(io.BytesIO(b)).slides, 1)]


def unsigned(b):
    r = subprocess.run(["openssl", "cms", "-verify", "-noverify", "-inform", "DER", "-binary"], input=b, capture_output=True)
    if not r.stdout:
        r = subprocess.run(["openssl", "cms", "-verify", "-noverify", "-inform", "PEM", "-binary"], input=b, capture_output=True)
    if not r.stdout:
        raise ValueError("signature envelope not readable")
    return r.stdout


def p7m(b, name):
    return read(unsigned(b), name[:-4])


def msg(b):
    import extract_msg
    m = extract_msg.openMsg(b)
    head = "\n".join(f"{k}: {v}" for k, v in (("Da", m.sender), ("A", m.to), ("Cc", m.cc), ("Data", m.date), ("Oggetto", m.subject)) if v)
    inside, seen = [], []
    for a in m.attachments:
        n = a.longFilename or a.shortFilename or "allegato"
        if isinstance(a.data, bytes) and not re.search(r"\.(png|jpe?g|gif|ics|vcf)$", n, re.I):
            inside.append((n, a.data))
        elif isinstance(a.data, bytes) and worth(a.data):
            seen.append((n, a.data))
    names = ("\nAllegati: " + "; ".join(n for n, _ in inside) if inside else "") + ("\nImmagini nel messaggio (tenute come documenti a parte): " + "; ".join(n for n, _ in seen) if seen else "")
    return [["1", head + names + "\n\n" + (m.body or "")]], inside + seen


def worth(b):
    """A picture that can hold information: no icon, line or small logo. Equal ones (signatures) are held once by their hash."""
    from PIL import Image
    try:
        w, h = Image.open(io.BytesIO(b)).size
    except Exception:
        return False
    return min(w, h) >= 60 and w * h >= 40000


def zipped(b):
    z = zipfile.ZipFile(io.BytesIO(b))
    names = [i for i in z.infolist() if not i.is_dir()]
    return [["1", "\n".join(f"{i.filename} ({i.file_size} bytes)" for i in names)]], [(i.filename, z.read(i)) for i in names if i.file_size < 300e6]


def read(b, name):
    """-> pages, files inside"""
    e = os.path.splitext(name)[1].lower()
    if e == ".p7m":
        return p7m(b, name)
    if e in (".msg", ".zip"):
        return {".msg": msg, ".zip": zipped}[e](b)
    f = {".pdf": pdf, ".xlsx": xlsx, ".xlsm": xlsx, ".xls": xls, ".docx": docx, ".doc": doc, ".dot": doc, ".pptx": pptx, ".txt": lambda b: [["1", b.decode("utf8", "replace")]], ".xml": lambda b: [["1", b.decode("utf8", "replace")]]}.get(e)
    if not f and b[:5] == b"%PDF-":
        f = pdf
    if not f:
        raise ValueError("no text reader for " + (e or "this file"))
    return (f(b), []) if b[:2] != b"PK" or e == ".pdf" else (f(b) + remarks(b), pictures(b))


def pictures(b):
    """The pictures of a Word, Excel or PowerPoint file, without lines, dots and small logos; equal ones are held once by their hash."""
    out = []
    with zipfile.ZipFile(io.BytesIO(b)) as z:
        for n in sorted(z.namelist()):
            if "/media/" in n and n.lower().endswith((".png", ".jpg", ".jpeg")):
                if worth(z.read(n)):
                    out.append((n.split("/")[-1], z.read(n)))
    return out


def remarks(b):
    """Comments of a spreadsheet: [cell] text."""
    from lxml import etree
    out = []
    with zipfile.ZipFile(io.BytesIO(b)) as z:
        for n in sorted(z.namelist()):
            if re.search(r"xl/(threadedComments/|comments)[^/]*\.xml$", n):
                out += [f"[{c.get('ref')}] " + " ".join("".join(c.itertext()).split()) for c in etree.fromstring(z.read(n)).iter() if c.get("ref")]
    return [["Commenti", "\n".join(out)]] if out else []


def office(b, e):
    """An old Word or Excel file in its new form, made by the Word or Excel of this computer from a copy."""
    import tempfile
    with tempfile.TemporaryDirectory() as t:
        a, z = Path(t) / f"a.{e}", Path(t) / f"z.{e}x"
        a.write_bytes(b)
        do = {"doc": f"$w=New-Object -ComObject Word.Application; $w.DisplayAlerts=0; $w.AutomationSecurity=3; try {{$d=$w.Documents.Open('{a}',$false,$true); $d.SaveAs2('{z}',16); $d.Close(0)}} finally {{$w.Quit()}}",
              "xls": f"$w=New-Object -ComObject Excel.Application; $w.DisplayAlerts=$false; $w.AutomationSecurity=3; $w.EnableEvents=$false; try {{$d=$w.Workbooks.Open('{a}',0,$true); $d.SaveAs('{z}',51); $d.Close($false)}} finally {{$w.Quit()}}"}[e]
        subprocess.run(["powershell", "-NoProfile", "-Command", do], capture_output=True, timeout=300)
        if not z.exists():
            raise ValueError(f"old .{e} file, not converted")
        return z.read_bytes()


def doc(b):
    """Old Word files; without Word on this computer only their name is known."""
    return docx(office(b, "doc"))


SKIP = {".bak", ".db", ".log", ".lnk", ".dat", ".pc3", ".tmp", ".err", ".ctb", ".ini", ".sqlite"}


def one(path, b=None, name=None, depth=0):
    """Read one file and what is inside it. Returns the entries for the list of documents."""
    name = name or path
    if os.path.splitext(name)[1].lower() in SKIP:
        return []
    b = b if b is not None else (ROOT / path).read_bytes()
    sha = hashlib.sha1(b).hexdigest()[:16]
    if depth:  # see.py and "agents.py file" need the file itself
        INSIDE.mkdir(exist_ok=True)
        if not (g := INSIDE / f"{sha}{os.path.splitext(name)[1].lower()}").exists():
            g.write_bytes(b)
    f, entry = TEXT / f"{sha}.json", dict(path=name, sha=sha, size=len(b))
    if f.exists() and (j := json.loads(f.read_text(encoding="utf8"))).get("v") == version(name) and not j["inside"]:
        return [dict(entry, chars=j["chars"], error=j["error"])]
    inside, error, pages = [], "", []
    try:
        pages, inside = read(b, name)
        if not sum(len(t.strip()) for _, t in pages):
            error = "no text in the file (scan or drawing)"
    except Exception as x:
        error = str(x)[:150] or type(x).__name__
    chars = sum(len(t) for _, t in pages)
    part = f.with_suffix(f".{os.getpid()}")  # two workers can hold copies of the same file
    part.write_text(json.dumps(dict(v=version(name), pages=pages, inside=[n for n, _ in inside], chars=chars, error=error), ensure_ascii=False), encoding="utf8")
    try:
        os.replace(part, f)
    except PermissionError:
        part.unlink()
    out = [dict(entry, chars=chars, error=error)]
    if depth < 3:
        for n, data in inside:
            out += one(path, data, f"{name}!/{n}", depth + 1)
    return out


def safe(path):
    try:
        return path, one(path), None
    except Exception as x:
        return path, [], f"{type(x).__name__}: {x}"


def main(only, jobs):
    TEXT.mkdir(parents=True, exist_ok=True)
    todo, skip = [], set(CFG["skip_folders"])
    for r, ds, fs in os.walk(ROOT):
        if Path(r) == ROOT:
            ds[:] = [d for d in ds if d not in skip]
        todo += [os.path.relpath(os.path.join(r, f), ROOT).replace("\\", "/") for f in fs if not f.startswith("~$")]
    todo = [p for p in todo if not only or only.lower() in p.lower()]
    todo.sort(key=lambda p: -(ROOT / p).stat().st_size)
    start, found, failed = time.time(), [], []
    with cf.ProcessPoolExecutor(jobs) as ex:
        for k, (p, es, err) in enumerate(ex.map(safe, todo), 1):
            found += es
            if err:
                failed.append((p, err))
            if k % 300 == 0:
                print(f"{k}/{len(todo)} {time.time()-start:.0f}s", flush=True)
    # One entry per content; other places of the same content are copies. Ids stay the same between runs.
    f = DATA / "docs.json"
    old = json.loads(f.read_text(encoding="utf8")) if f.exists() else []
    ids = {d["sha"]: d["id"] for d in old}
    docs = {}
    for e in sorted(found, key=lambda e: ("!/" in e["path"], e["path"])):
        if e["sha"] in docs:
            docs[e["sha"]]["copies"].append(e["path"])
        else:
            docs[e["sha"]] = dict(e, copies=[])
    if only:
        docs = {**{d["sha"]: d for d in old}, **docs}
    n = max(ids.values(), default=0)
    for d in docs.values():
        if d["sha"] not in ids:
            n += 1
            ids[d["sha"]] = n
        d["id"] = ids[d["sha"]]
    f.write_text(json.dumps(sorted(docs.values(), key=lambda d: d["path"]), ensure_ascii=False, indent=0), encoding="utf8")
    good = [d for d in docs.values() if not d["error"]]
    print(f"{len(todo)} files, {len(docs)} different documents, {len(good)} with text ({sum(d['chars'] for d in good)/1e6:.1f}M characters), {len(failed)} failed, {time.time()-start:.0f}s")
    for x in failed[:10]:
        print("  failed:", *x)


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf8")
    a = argparse.ArgumentParser()
    a.add_argument("--only", default="")
    a.add_argument("--jobs", type=int, default=6)
    o = a.parse_args()
    main(o.only, o.jobs)
