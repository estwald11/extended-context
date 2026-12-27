"""Extended context: the whole project, cut in pieces, each held by a cheap cached model. An agent uses it as a tool (server.py) in place of the project folder.

  setup "C:\\path\\of the project"   once: which project this copy holds
  connect "C:\\path\\of a new folder"   makes a folder in which an agent has this tool, and no access to the project
  load                              load all agents that are not loaded, and keep them (names the price first; --load = yes)
  start                             everything a session needs: read new files, build, keep loaded
  build [--only "regex of paths"]   cut the texts of extract.py in pieces and write MAP.md (no model calls)
  warm  A01-01,A01-02|all               load pieces in the cache; the first time each agent writes its contents for the map
  ask   "question" "question" ... [--in A12,A17] [--wide] [--load]     all agents hear all questions; who has the answer gives it
  ask   "A01-01,A01-02: question"      only these agents; an agent keeps nothing of a question
  who   "words or code"             which agents hold it (looked up in the map, no model call)
  show  A01-01                        the contents of one agent
  file  "#12" "name.xlsx"             a copy of the original, to calculate with a program or to look at
  hold                              loop: keep every piece loaded, day and night (see hold())
  verify                            proof that every file and every page is held by an agent
  status                            what is warm, tokens and list-price cost so far
  delete-uploads                    remove from the API the files that this backend has uploaded
"""
import argparse, base64, collections, concurrent.futures as cf, hashlib, json, math, os, random, re, shutil, sqlite3, subprocess, sys, tempfile, threading, time
from pathlib import Path

import extract, see

HERE = Path(__file__).resolve().parent
CFG, DATA = extract.CFG, extract.DATA
ORIGINALS = CFG.get("agents_hold", "original files") == "original files"  # or "converted text": fewer tokens, see README
PIECES, LOG = DATA / "pieces", DATA / "calls"  # one log file for each process: no two write to the same
CODE = re.compile(r"^\s*((?:\d\d|SIC\d*)(?!\.\d\d\.\d{4})(?:\.\d{1,3}){1,5}(?:\.[A-Za-z]{1,2})?)\s*\*?(?=\s|$)", re.M)
NAME = os.environ.get("PIECE_BACKEND", CFG["backend"])
BACKEND = dict(CFG["backends"][NAME])
CLAUDE = ("claude-cli", "claude-api")  # the same models: through Claude Code and its login, or directly through the API
UPLOADS_TO = ("claude-api", "responses-api")  # services that keep the files: each is sent once, then named by its number
if NAME == CFG["backend"] and BACKEND["kind"] in CLAUDE:  # "agents" in config.json: the model and effort the user chose
    BACKEND.update({k: v for k, v in CFG.get("agents", {}).items() if v})
BACKEND["name"] = "/".join(x for x in (NAME, BACKEND["model"], BACKEND.get("effort", "")) if x)  # another model or effort has to load its own copy


def brain(pid):
    """The model and effort of an agent: those who hold spreadsheets can have others ("agents_excel" in config.json)."""
    if "excel" not in SHARED:
        SHARED["excel"] = set()
    if SHARED.get("map") != (m := (DATA / "map.json").stat().st_mtime_ns if (DATA / "map.json").exists() else 0):
        SHARED.update(map=m, est={p["id"]: p["est"] for p in (read_map() if m else [])}, excel={p["id"] for p in (read_map() if m else []) if any(d["path"].lower().endswith((".xlsx", ".xlsm", ".xls")) for d in p["docs"])})
    b = dict(BACKEND)
    if pid in SHARED["excel"] and NAME == CFG["backend"] and b["kind"] in CLAUDE:
        b.update({k: v for k, v in CFG.get("agents_excel", {}).items() if v})
        b["name"] = "/".join(x for x in (NAME, b["model"], b.get("effort", "")) if x)
    if getattr(TURN, "speaks", False) and b.get("answer_effort") and b["kind"] not in CLAUDE:  # Claude would lose its cache with it
        b["effort"] = b["answer_effort"]
    return b


TURN = threading.local()  # .speaks: this agent has said that it has something and now gives the facts


SHARED = {}
WORDS = dict(one="python agents.py ask \"A..-..: question\"", wide="add --wide", load="with --load", some="with --in \"name of a folder, another\"")  # how the tool is called: server.py has other words
STATE = collections.Counter()  # requests of this process: "sent" and "back", for whoever waits


def top_of(path):
    """The top folder of a file; the files that lie directly in the project folder are together an area of their own."""
    return path.split("/")[0] if "/" in path else "(files outside folders)"


def load_price(b):
    """$ per million tokens to load an agent for an hour (twice the input price for Claude); None if nobody has said."""
    if b.get("price"):
        return b["price"][0]
    return next((p for k, p in (("haiku-4", 2), ("haiku", 0.2), ("sonnet-4", 6), ("sonnet", 4), ("opus-4", 10), ("opus", 8), ("fable", 16)) if k in b["model"]), None) if b["kind"] in CLAUDE else None
lock = threading.Lock()


tokens = see.tokens


# ---------- build ----------
def tidy(s):
    s = re.sub(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]", " ", s)
    s = re.sub(r"\.{5,}", "...", s)
    s = re.sub(r"[-_=]{8,}", "---", s)
    s = re.sub(r"(?:\b(\w) ){4,}\w\b", lambda m: m[0].replace(" ", ""), s)  # P R E Z Z O
    return "\n".join(l for l in (re.sub(r"[ \t\u00a0]+", " ", l).strip() for l in s.splitlines()) if l)


def drop_headers(units):
    """Running headers and footers: the same edge line on most pages stays where it is first and goes from the rest."""
    if len(units) < 6:
        return units
    edge = lambda ls: [i for i in range(len(ls)) if i < 5 or i >= len(ls) - 3]
    n = collections.Counter()
    for _, t in units:
        ls = t.splitlines()
        n.update({ls[i] for i in edge(ls) if not ls[i].startswith("(same text as #")})
    often, said, out = {l for l, c in n.items() if c >= 0.5 * len(units)}, set(), []
    for p, t in units:
        ls = t.splitlines()
        drop = {i for i in edge(ls) if ls[i] in often and ls[i] in said}
        said |= {ls[i] for i in edge(ls) if ls[i] in often}
        out.append((p, "\n".join(l for i, l in enumerate(ls) if i not in drop)))
    return out


def chunks(t):
    """A long text in parts of at most 9000 characters, cut at line ends."""
    out = []
    while len(t) > 9000:
        k = t.rfind("\n", 0, 8000)
        k = k if k > 0 else 8000
        out.append(t[:k])
        t = t[k:].strip()
    return out + [t]


def load_docs(only=""):
    """The texts read by extract.py, cleaned, without what an earlier document already says."""
    seen, docs, old, everything = {}, [], 0, json.loads((DATA / "docs.json").read_text(encoding="utf8"))
    look = see.pages(everything)
    for d in everything:
        if not re.search(only, d["path"], re.I):
            continue
        j = json.loads((DATA / "text" / f"{d['sha']}.json").read_text(encoding="utf8"))
        old += j.get("v") != extract.version(d["path"])
        text, form = dict(j["pages"]), look.get(d["sha"], {})
        plain = {p: v for p, v in form.items() if v[0] == "maybe"}
        mixed = len(plain) < len(form) and len(text) <= 12  # a short document with some pages as images stays whole, with one agent
        if plain and not mixed and sum(see.price(k, *v) for k, _, *v in ([v[0], v[1], v[2], v[4], v[5]] for v in plain.values() if v[1] not in seen)) >= 0.8 * sum(tokens(t) + 6 for _, t in once(d["id"], [(p, text.get(p, "")) for p in plain], dict(seen)) if t):
            form = {p: v for p, v in form.items() if p not in plain}  # what is left of the text, without repetitions, is not more than the images
        eyes, twins = {}, []
        for p, (k, pixels, side, keep, nx, ny) in form.items():  # a page that looks exactly like an earlier one, or says the same, is held once
            words = flat(tidy(text.get(p, ""))) if k in ("table", "maybe") else ""
            same = hashlib.md5(words.encode()).hexdigest() if len(words) > 200 else pixels
            if pixels in seen or same in seen and seen[same][0] != d["id"]:
                twins.append(f"p.{p} looks exactly like #{seen[pixels][0]} p.{seen[pixels][1]}" if pixels in seen else f"p.{p} says the same as #{seen[same][0]} p.{seen[same][1]}")
                continue
            eyes[p] = (k, side, keep, nx, ny)
            seen[pixels] = seen[same] = (d["id"], p)
            if words:
                once(d["id"], [(p, text[p])], seen)
        if twins:
            docs.append(dict(id=d["id"], path=d["path"], copies=d["copies"], units=[("0", "(" + "; ".join(twins) + ")")], tok=60 + 12 * len(twins)))
        long = {p for p, (k, side, keep, nx, ny) in eyes.items() if keep and OCR not in text.get(p, "") and see.price(k, side, nx, ny) + tokens(tidy(text.get(p, ""))) > CFG["piece_tokens"] - 8000}
        if long:  # image and letters of one page are too much for one agent: the letters go to another
            docs.append(dict(id=d["id"], path=d["path"], copies=d["copies"], units=(u := [(p, x) for p in long for x in chunks(tidy(text[p]))]), tok=sum(tokens(t) + 6 for _, t in u)))
            text = {p: "(the letters of this page are held as text by another agent)" if p in long else t for p, t in text.items()}
        if eyes:
            docs.append(dict(id=d["id"], path=d["path"], sha=d["sha"], copies=d["copies"], eyes=True, units=[(p, tidy(text.get(p, "")) or "(no letters found)") for p in eyes], forms=list(eyes.values()),
                             tk=[see.price(k, side, nx, ny) + (tokens(tidy(text.get(p, ""))) if keep and OCR not in text.get(p, "") else 0) for p, (k, side, keep, nx, ny) in eyes.items()]))
        if (eyes or twins) and (d["error"] or not any(t.strip() for p, t in text.items() if p not in form)):
            continue
        if d["error"]:  # the agent at least knows that the file exists
            docs.append(dict(id=d["id"], path=d["path"], copies=d["copies"], units=[("0", f"(content not readable as text: {d['error']})")], tok=60))
            continue
        kept = once(d["id"], [(p, t) for p, t in text.items() if p not in form], seen)
        if kept:
            docs.append(dict(id=d["id"], path=d["path"], copies=d["copies"], units=kept, tok=sum(tokens(t) + 6 for _, t in kept)))
    if old:
        print(f"WARNING: {old} documents were read by an older version of extract.py. Run it first, then build again.")
    return docs


def once(doc, pages, seen):
    """[(page, text)] cut into units, without what an earlier document says word for word and without headers that come back on every page."""
    kept = []
    for p, t in ((p, x) for p, t in pages for x in chunks(tidy(t))):  # long sheets: several units with the same page name
        if not t:
            continue
        h = hashlib.md5(re.sub(r"\W+", "", t.lower()).encode()).digest()
        if len(t) > 200 and h in seen and seen[h][0] != doc:
            kept.append((p, f"(same text as #{seen[h][0]} p.{seen[h][1]}" + (f", rows {rows[0]}-{rows[-1]} here" if (rows := re.findall(r"^r(\d+): ", t, re.M)) else "") + ")"))
            continue
        seen.setdefault(h, (doc, p))
        kept.append((p, t))
    return [(p, t) for p, t in drop_headers(kept) if t]  # after the search for equal pages, so that a header is never lost with one


OCR = "(text recognised from an image"


def code_change(a, b):
    """How good a cut between two units is: 3 = new chapter ... 0 = same group of items."""
    a, b = CODE.findall(a), CODE.findall(b)
    if not a or not b:
        return 0
    x, y = a[-1].split("."), b[0].split(".")
    same = next((k for k in range(min(len(x), len(y))) if x[k] != y[k]), 9)
    return max(0, 3 - same)


def carried(units, k):
    """The last item written in full before unit k, for the 'idem c.s.' items that follow."""
    if not re.search(r"idem c\.s\.|wie vor|wie oben", units[k][1]):
        return ""
    for j in range(k - 1, max(-1, k - 25), -1):
        t = units[j][1]
        for m in reversed(list(CODE.finditer(t))):
            rest = t[m.start():] + ("\n" + units[j + 1][1] if j + 1 < k else "")
            if not re.match(r"\s*\S+\s*\*?\s*(idem c\.s\.|wie vor|wie oben)", rest):
                end = re.search(r"^euro \(.*$", rest, re.M)
                return f"[carried over from p.{units[j][0]}]\n{rest[:end.end() if end else 4000][:6000]}\n[end of carried over text]\n"
    return ""


def tail(units, z):
    """The end of an item that runs over the cut, so that one agent holds it whole."""
    if z >= len(units):
        return ""
    t = units[z][1]
    m = re.search(r"^(?:Nr\. \d+|\d+\.\d+[\d.]* [A-Z])", t, re.M)
    k = m.start() if m and 0 < m.start() < 5000 else 0 if m else min(1500, len(t))
    return f"\n[p.{units[z][0]}]\n{t[:k].rstrip()}\n[the rest of p.{units[z][0]} is held by the next agent]" if k else ""


def render(units, a, b):
    out, last = [], None
    for p, t in units[a:b]:
        if p != last:
            out.append(f"[p.{p}]")
            last = p
        out.append(t)
    return "\n".join(out)


def row(text, k):
    """First or last row number of a piece of a spreadsheet."""
    n = re.findall(r"^r(\d+): ", text, re.M)
    return f" row {n[k]}" if n else ""


def build(only=""):
    if ORIGINALS:
        return attach(only)
    PIECES.mkdir(parents=True, exist_ok=True)
    room = CFG["piece_tokens"] - 700
    parts = []  # (doc, first unit, last unit + 1, tokens)
    for d in load_docs(only):
        if d.get("eyes"):  # pages seen as images: as many as fit, never more than 60 images
            a = used = 0
            for k, t in enumerate(d["tk"]):
                if k > a and used + t > room - 6000:
                    parts.append((d, a, k, used))
                    a, used = k, 0
                used += t
            parts.append((d, a, len(d["tk"]), used))
            continue
        u, tk = d["units"], [tokens(t) + 6 for _, t in d["units"]]
        n = math.ceil(d["tok"] / room)
        a = 0
        while n > 1:
            goal, s, best = sum(tk[a:]) / n, 0, None
            for k in range(a, len(u) - 1):
                s += tk[k]
                if s > min(room, goal * 1.12):
                    break
                if s >= goal * 0.86 or best is None:
                    score = code_change(u[k][1], u[k + 1][1]) - 8 * abs(s - goal) / goal + (0.5 if u[k][0] != u[k + 1][0] else 0)
                    if best is None or best[0] < -4 or score > best[0]:
                        best = (score, k + 1)
            cut = best[1] if best else a + 1
            parts.append((d, a, cut, sum(tk[a:cut])))
            a = cut
            n = max(1, math.ceil(sum(tk[a:]) / room))
        parts.append((d, a, len(u), sum(tk[a:])))
    # Small documents fill a piece together with their neighbours in the same folder. Every top folder is an
    # area with its own numbering, so a new file changes the pieces of its own area only.
    # Pages that are seen as images go to agents of their own.
    areas = collections.OrderedDict()
    for part in sorted(parts, key=lambda p: (top_of(p[0]["path"]), bool(p[0].get("eyes")))):
        areas.setdefault(top_of(part[0]["path"]), []).append(part)
    bins = []
    for k, ps in enumerate(areas.values(), 1):
        n, cur, size = 1, [], 0
        for part in ps:
            head = tokens(f"=== DOC #{part[0]['id']} | {part[0]['path']} | part: p.100 to p.100") + 20
            if cur and (size + part[3] + head > room - 6000 * bool(part[0].get("eyes")) or cur[-1][0] is part[0] or bool(cur[-1][0].get("eyes")) != bool(part[0].get("eyes"))):
                bins.append((f"A{k:02}-{n:02}", cur))
                n, cur, size = n + 1, [], 0
            cur.append(part)
            size += part[3] + head
        bins.append((f"A{k:02}-{n:02}", cur))
    for f in PIECES.glob("*.*"):
        f.unlink()
    prompt, out = (HERE / "agent_prompt.md").read_text(encoding="utf8"), []
    for pid, b in bins:
        text, meta, eyes = [], [], bool(b[0][0].get("eyes"))
        for d, a, z, _ in b:
            note = f" | part: p.{d['units'][a][0]} to p.{d['units'][z-1][0]}" if a or z < len(d["units"]) else ""
            text.append(f"=== DOC #{d['id']} | {d['path']}{note}\n{carried(d['units'], a) if a and not eyes else ''}{render(d['units'], a, z)}{'' if eyes else tail(d['units'], z)}")
            body = "\n".join(t for _, t in d["units"][a:z])
            codes = list(dict.fromkeys(CODE.findall(body)))
            meta.append(dict(doc=d["id"], path=d["path"], p1=d["units"][a][0] + row(d["units"][a][1], 0), p2=d["units"][z - 1][0] + row(d["units"][z - 1][1], -1), whole=not a and z == len(d["units"]), codes=chapters(codes) if len(codes) > 5 else [], copies=d["copies"]))
        body = re.sub(r"\n(?=Nr\. ?\d+ \S)", "\n\n", "\n\n".join(text))  # a gap between the items of a price list: fewer slips to the neighbour item (161 against 151 of 170 right)
        full = prompt.replace("{PROJECT}", CFG["project"]).replace("{DATA}", body)
        (PIECES / f"{pid}.txt").write_text(full, encoding="utf8", newline="\n")
        if eyes:  # the .txt then serves the look-up and the checks only; the agent gets the .json: the images, with the text a page itself contains
            show = [dict(doc=d["id"], path=d["path"], sha=d["sha"], page=d["units"][k][0], kind=d["forms"][k][0], side=d["forms"][k][1], cut=d["forms"][k][3:], text=d["units"][k][1] if d["forms"][k][2] and OCR not in d["units"][k][1] else "") for d, a, z, _ in b for k in range(a, z)]
            (PIECES / f"{pid}.json").write_text(json.dumps(show, ensure_ascii=False), encoding="utf8")
        sha = hashlib.md5(body.encode()).hexdigest()
        out.append(dict(id=pid, sha=sha, est=sum(x[3] for x in b) + 1700 if eyes else tokens(full), eyes=eyes, docs=meta, contents=json.loads(f.read_text(encoding="utf8")) if (f := DATA / "contents" / f"{sha}.json").exists() else []))
    write_map(out)
    write_words(out)
    print(f"{len(out)} pieces, {len({d['doc'] for p in out for d in p['docs']})} documents, ~{sum(p['est'] for p in out)/1e6:.2f}M tokens, largest ~{max(p['est'] for p in out)}")


# ---------- map ----------
HALVES = re.compile(r"( \| |§)")


def sheet_rows(doc, pages, rows, cells):
    """The contents of a spreadsheet, every row, {sheet: [lines]}. Said once in the whole project: rows that stand cell by cell in an
    earlier sheet become one line that points there, and so do long descriptions, of which the beginning stays."""
    out = {}
    for sheet, t in pages.items():
        lines, run, new = [], [], []

        def close():
            if len(run) > 2:
                (a, _, (d, sh, x)), (b, _, (_, _, y)) = run[0], run[-1]
                lines.append(f"r{a} to r{b}: cell by cell the same as #{d} p.{sh} r{x} to r{y}")
            else:
                lines.extend(l for _, l, _ in run)
            run.clear()
        for l in t.splitlines():
            m = re.match(r"r(\d+): (.*)", l)
            if not m:
                close()
                lines.append(l)
                continue
            n, at = int(m[1]), rows.get(m[2]) if len(m[2]) > 25 else None
            new.append((m[2], n))
            if at:
                if run and not (run[-1][2][:2] == at[:2] and at[2] - run[-1][2][2] == n - run[-1][0]):
                    close()
            else:
                close()
            short = [m[2]] if len(m[2]) < 200 else HALVES.split(m[2])
            for k, c in enumerate(short):
                if len(c) > 200:
                    if c in cells and cells[c][:2] != (doc, sheet):
                        short[k] = f"{c[:90]}... (whole text: #{cells[c][0]} p.{cells[c][1]} r{cells[c][2]})"
                    else:
                        cells.setdefault(c, (doc, sheet, n))
            full = f"r{n}: " + "".join(short)
            if at:
                run.append((n, full, at))
            else:
                lines.append(full)
        close()
        for c, n in new:
            rows.setdefault(c, (doc, sheet, n))
        out[sheet] = lines
    return out


def letter(n):
    return (letter((n - 1) // 26) if n > 26 else "") + chr(65 + (n - 1) % 26)


def addressed(line):
    """r7: x | F: 2 | 1  ->  A7: x | F7: 2 | G7: 1. With gaps left out a small model takes the value of the wrong column (34 of 40 right,
    with addresses 40 of 40)."""
    m = re.match(r"r(\d+): (.*)", line, re.S)
    if not m:
        return line
    n, out = 0, []
    for c in m[2].split(" | "):
        x = re.match(r"([A-Z]{1,3}): ?(.*)", c, re.S)
        k = sum((ord(a) - 64) * 26 ** i for i, a in enumerate(reversed(x[1]))) if x else 0
        n, c = (k, x[2]) if n < k <= n + 300 and k > 1 else (n + 1, c)
        if c.strip():
            out.append(f"{letter(n)}{m[1]}: {c}")
    return " | ".join(out)


def sheet_parts(sheets, room):
    """[{sheet: text}] for one or several agents. The row with the titles of the columns comes again with every part."""
    parts, now, used = [], {}, 0
    for sheet, lines in sheets.items():
        cols = lambda l: sum(1 < len(c) < 45 and not re.search(r"\d{3}", c) for c in l.split(" | "))
        top = max((l for l in lines[:30] if l[:1] == "r"), key=cols, default="")[:900]
        for l in lines:
            k = tokens(addressed(l)) + 1
            if used + k > room and now:
                parts.append((now, used))
                now, used = {sheet: f"(titles again) {top}\n"} if top else {}, tokens(top) + 5
            now[sheet] = now.get(sheet, "") + l + "\n"
            used += k
    return parts + [(now, used)]


def share_out(parts, room, old=None):
    """[(agent, parts)]: every top folder is an area, filled in the order of the folder. What was shared out before stays where it is,
    so that a new or changed file costs the loading of one agent and not of all that come after it."""
    top = lambda p: top_of(p[0]["path"])
    key = lambda x, pages: hashlib.md5(json.dumps([{k: v for k, v in x.items() if k not in ("copies", "text")}, pages if x["kind"] in ("text", "sheet") else 0], sort_keys=True).encode()).hexdigest()

    def fill(ps, bins=()):
        bins = [list(b) for b in bins]
        for p in ps:
            if not bins or sum(x[2] for x in bins[-1]) + p[2] > room or sum(x[3] for x in bins[-1]) + p[3] > 18e6:
                bins.append([])
            bins[-1].append(p)
        return bins
    areas, before, number = collections.OrderedDict(), collections.OrderedDict(), {}
    for p in sorted(parts, key=top):
        areas.setdefault(top(p), []).append(p)
    if old is None:
        old = []
        try:
            old = [(p["id"], json.loads((PIECES / f"{p['id']}.json").read_text(encoding="utf8"))) for p in read_map()]
        except (OSError, ValueError):
            pass
    for pid, items in old:
        if items:
            t = top_of(items[0]["path"])
            number.setdefault(t, int(pid[1:].split("-")[0]))
            before.setdefault(t, []).append((int(pid.split("-")[1]), [key(x, x.get("text")) for x in items]))
    out = []
    for t, ps in areas.items():
        k = number.setdefault(t, max(number.values(), default=0) + 1)
        left = collections.defaultdict(list)
        for p in ps:
            left[key(p[0], p[1])].append(p)
        kept, touched = {}, set()
        for n, keys in before.get(t, []):
            kept[n] = [left[x].pop(0) for x in keys if left[x]]
            if len(kept[n]) < len(keys):
                touched.add(n)
        size = lambda n: sum(p[2] for p in kept[n])
        for p in [p for p in ps if any(p is x for x in left[key(p[0], p[1])])]:
            fits = [n for n in kept if size(n) + p[2] <= room and sum(x[3] for x in kept[n]) + p[3] <= 18e6 and (n in touched or size(n) < room / 2)]
            n = min(fits, key=lambda n: (n not in touched, -size(n))) if fits else max(kept, default=0) + 1
            kept.setdefault(n, []).append(p)
            touched.add(n)
        kept = {n: b for n, b in kept.items() if b}
        fresh = fill(ps)
        if len(kept) > len(fresh) * 1.15 + 2 or any(size(n) > room and len(b) > 1 for n, b in kept.items()):  # too scattered, or other settings: anew
            kept = dict(enumerate(fresh, 1))
        out += [(f"A{k:02}-{n:02}", kept[n]) for n in sorted(kept)]
    return sorted(out, key=lambda b: [int(x) for x in b[0][1:].split("-")])


def attach(only=""):
    """The pieces when the agents get the files themselves: PDFs and pictures as they are, spreadsheets with every row (and the original for programs), cut between pages only
    where a PDF is too much for one agent. What extract.py read serves the look-up and the checks; no agent sees it.
    Only for files that a chat cannot take (Word, mail, text) their text is what is attached, as every chat program does it."""
    import fitz
    fitz.TOOLS.mupdf_display_errors(False)
    rows, cells = {}, {}
    room, parts, look = CFG["piece_tokens"] - 2500, [], see.pages(json.loads((DATA / "docs.json").read_text(encoding="utf8")))
    for d in json.loads((DATA / "docs.json").read_text(encoding="utf8")):
        if not re.search(only, d["path"], re.I):
            continue
        name, text = d["path"].lower(), []
        j = DATA / "text" / f"{d['sha']}.json"
        if j.exists():
            text = json.loads(j.read_text(encoding="utf8"))["pages"]
        pages = {p: "\n".join(tidy(t) for q, t in text if q == p) for p in dict.fromkeys(p for p, _ in text)}
        base_ = dict(id=d["id"], path=d["path"], sha=d["sha"], copies=d["copies"])
        head = tokens(d["path"]) + 40
        if name.endswith((".pdf", ".pdf.p7m")):
            try:
                f = see.file(d["path"], d["sha"])
                with fitz.open(f) as x:
                    n, tk = len(x), []
                    # drawings, scans, pictures and broken letters are given as sharp images: the service shows the model a PDF page small, on large sheets nothing can be read
                    hard = {k: v[0] for k, v in look.get(d["sha"], {}).items() if v[0] in ("drawing", "page")}
                    heavy = [f.stat().st_size / n] * n
                    for k in range(n):
                        t = pages.get(str(k + 1), "")
                        if kind := hard.get(str(k + 1)):
                            size, count = see.sharp_tokens(see.upright(x[k], kind), kind)
                            tk.append(size + (0 if OCR in t or kind == "page" and see.garbled(t) else int(tokens(t) * 1.05)))
                            heavy[k] = count * 1.5e5
                            continue
                        tk.append((2450 if x[k].rect.width * x[k].rect.height / see.A4 > 2.6 else 1600) + (0 if OCR in t else int(tokens(t) * 1.05)))
            except Exception:
                n = 0
            if n:
                a = 0
                while a < n:
                    z, used = a, 0
                    while z < n and z - a < 100 and (z == a or used + tk[z] + (tk[z + 1] if z + 1 < n else 0) <= room - head and sum(heavy[a:z + 1]) < 18e6):
                        used, z = used + tk[z], z + 1
                    if z < n and used > room / 2:  # rather at the start of a chapter than in the middle of a group of items
                        best = max(range(max(a + 1, z - 4), z + 1), key=lambda k: (code_change(pages.get(str(k), ""), pages.get(str(k + 1), "")), k))
                        used, z = sum(tk[a:best]), best
                    e = z + 1 if z < n and used + tk[z] <= room - head else z  # the page after the cut too: an item that runs over it is then whole with the first of the two agents
                    eyes = {k: v for k, v in hard.items() if a < int(k) <= e}
                    parts.append((dict(base_, kind="pdf", a=a + 1, z=e, of=n, **(dict(hard=eyes) if eyes else {})), {str(k): pages.get(str(k), "") for k in range(a + 1, e + 1)}, used + sum(tk[z:e]) + head, sum(heavy[a:e])))
                    a = z
                continue
        if name.endswith((".png", ".jpg", ".jpeg")):
            parts.append((dict(base_, kind="image", sharp=True), pages, see.SHARP ** 2 // 750 + head, 6e5))
        elif name.endswith((".xlsx", ".xlsm", ".xls")) and not d["error"]:
            got = sheet_parts(sheet_rows(d["id"], pages, rows, cells), room - head - 60)
            parts += [(dict(base_, kind="sheet", part=len(got) > 1), p, used + head + 40, 0) for p, used in got]
        elif d["error"] or not pages:
            parts.append((dict(base_, kind="name", why=d["error"] or "empty"), {}, head, 0))
        else:
            units = [(p, c) for p, t in pages.items() for c in chunks(t)]
            while units:
                k = used = 0
                while k < len(units) and (not k or used + tokens(units[k][1]) + 6 < room - head):
                    used, k = used + tokens(units[k][1]) + 6, k + 1
                got = collections.defaultdict(str)
                for p, c in units[:k]:
                    got[p] += c + "\n"
                parts.append((dict(base_, kind="text", part=len(units) != k), dict(got), used + head, 0))
                units = units[k:]
    todo = {(x["path"], x["sha"], p, k) for x, *_ in parts for p, k in (x.get("hard") or ({"1": "page"} if x["kind"] == "image" else {})).items()}
    if todo := [j for j in sorted(todo) if not see.made(j[1], j[2])]:
        print(f"{len(todo)} pages that are hard to read as a PDF become sharp images", flush=True)
        with cf.ProcessPoolExecutor(8) as ex:
            for wrong in filter(None, ex.map(see.make, todo, chunksize=2)):
                print("WARNING: no image of", wrong)
    bins = share_out(parts, room)
    PIECES.mkdir(parents=True, exist_ok=True)
    for f in PIECES.glob("*.*"):
        f.unlink()
    out = []
    for pid, b in bins:
        body, meta = [], []
        for x, pages, _, _ in b:
            body.append(f"=== DOC #{x['id']} | {x['path']}\n" + "\n".join(f"[p.{p}]\n{t}" for p, t in pages.items()))
            codes = list(dict.fromkeys(CODE.findall("\n".join(pages.values()))))
            names = list(pages) or ["0"]
            whole = x.get("a", 1) == 1 and x.get("z", 0) == x.get("of", 0) and not x.get("part")
            meta.append(dict(doc=x["id"], path=x["path"], p1=str(x.get("a", names[0])), p2=str(x.get("z", names[-1])), whole=whole, codes=chapters(codes) if len(codes) > 5 else [], copies=x["copies"]))
        body = "\n\n".join(body)
        (PIECES / f"{pid}.txt").write_text("What the script looks answers up in; the agent does not see it.\nDATA\n" + body, encoding="utf8", newline="\n")
        (PIECES / f"{pid}.json").write_text(json.dumps([dict(x, text=pages) if x["kind"] in ("text", "sheet") else x for x, pages, _, _ in b], ensure_ascii=False), encoding="utf8")
        sha = hashlib.md5(((PIECES / f"{pid}.json").read_text(encoding="utf8") + body).encode()).hexdigest()
        out.append(dict(id=pid, sha=sha, est=sum(p[2] for p in b) + 1500, eyes=any(x[0]["kind"] == "image" for x in b), docs=meta, contents=json.loads(f.read_text(encoding="utf8")) if (f := DATA / "contents" / f"{sha}.json").exists() else []))
    write_map(out)
    write_words(out)
    print(f"{len(out)} pieces with the original files, {len({d['doc'] for p in out for d in p['docs']})} documents, ~{sum(p['est'] for p in out)/1e6:.2f}M tokens, largest ~{max(p['est'] for p in out)}")


def pdf_part(x):
    """The original PDF; or its pages a to z as they are, when it is shared by several agents or closed with a password for changes."""
    import fitz
    fitz.TOOLS.mupdf_display_errors(False)
    f = see.file(x["path"], x["sha"])
    g = DATA / "parts" / f"{x['sha']}_{x['a']}-{x['z']}.pdf"
    if g.exists():
        return g
    with fitz.open(f) as d:
        if x["a"] == 1 and x["z"] == len(d) and not d.is_encrypted and not d.metadata.get("encryption"):
            return f
        g.parent.mkdir(exist_ok=True)
        with fitz.open() as new:
            new.insert_pdf(d, from_page=x["a"] - 1, to_page=x["z"] - 1)
            tmp = g.with_suffix(f".{os.getpid()}-{threading.get_ident()}")
            new.save(tmp, garbage=3, deflate=True)
        os.replace(tmp, g)
    return g


def page_text(sha, page, kind):
    """The letters a page itself holds; nothing if they are broken or were only recognised from its image."""
    t = "\n".join(tidy(t) for p, t in json.loads((DATA / "text" / f"{sha}.json").read_text(encoding="utf8"))["pages"] if p == page)
    return "" if OCR in t or kind == "page" and see.garbled(t) else t


def attached(items, as_images=False):
    """[text and files] of a piece of original files, in the order of the folder."""
    out = []
    for x in items:
        head = f"=== DOC #{x['id']} | {x['path']}"
        if x["kind"] == "pdf":
            hard, a = x.get("hard", {}), x["a"]
            while a <= x["z"]:
                z = a
                if kind := hard.get(str(a)):
                    shots, words = see.sharp(x["path"], x["sha"], str(a), kind), page_text(x["sha"], str(a), kind)
                    out.append(f"{head} | p.{a} of {x['of']}, as " + ("an image" if len(shots) == 1 else f"images: first the whole sheet, then {len(shots) - 1} enlarged parts of it, left to right and top to bottom, overlapping a little (they are parts of p.{a}, not pages)") + (f"\nThe words on it, as the file holds them:\n{words}" if words else ""))
                    out += shots
                else:
                    while z < x["z"] and str(z + 1) not in hard:
                        z += 1
                    out.append(head + ("" if a == 1 and z == x["of"] else f" | pages {a} to {z} of {x['of']}: this attachment starts at p.{a}"))
                    if as_images:
                        for p in range(a, z + 1):
                            out += [f"[p.{p}]", *see.images(x["path"], x["sha"], str(p), "page")]
                    else:
                        out.append(pdf_part(dict(x, a=a, z=z)))
                a = z + 1
        elif x["kind"] == "image":
            out += [head, *see.sharp(x["path"], x["sha"], "1", "page")]
        elif x["kind"] == "sheet":
            out.append(f"{head} | spreadsheet, its rows{' (a part of them; other agents hold the rest)' if x.get('part') else ''}; files[{x['id']}] is the whole original for programs\n" + "\n".join(f"[p.{p}]\n" + "\n".join(addressed(l) for l in t.splitlines()) for p, t in x["text"].items()))
        elif x["kind"] == "text":
            out.append(head + "\n" + "\n".join(f"[p.{p}]\n{t}" for p, t in x["text"].items()))
        else:
            out.append(f"{head} | only its name is known: {x['why']}")
    return out


def chapters(codes):
    """13.10.03.a, 13.10.03.b, 13.12.01 -> ['13.10', '13.12']: the chapters of a price list, in order."""
    return list(dict.fromkeys(".".join(c.split(".")[:2]) for c in codes))


def read_map():
    return json.loads((DATA / "map.json").read_text(encoding="utf8"))


def write_map(m):
    """map.json is the full map, MAP.md what the project manager reads, words.sqlite the same content by word."""
    (DATA / "map.json").write_text(json.dumps(m, ensure_ascii=False, indent=1), encoding="utf8")
    n, every = len({d["doc"] for p in m for d in p["docs"]}), len(json.loads((DATA / "docs.json").read_text(encoding="utf8")))
    scope = "the whole project" if n == every else f"ONLY A PART OF THE PROJECT, {n} of {every} documents. What is not listed here nobody holds: say so instead of answering that it does not exist"
    L = [f"# Who holds what - {CFG['project']}", "", f"{len(m)} agents hold {scope}. One line each: subject | documents (#id name, pages, chapters). `show A01-01` prints everything an agent holds, `who \"words\"` finds the agents for a word, name, code or file name.", ""]
    area = folder = None
    for p in m:
        top, sub = top_of(p["docs"][0]["path"]), p["docs"][0]["path"].split("/")[1:-1]
        if top != area:
            L.append(f"\n## {p['id'][:3]} {top}")
            area, folder = top, None
        if sub and sub != folder:
            L.append(f"\n{' / '.join(sub)[-90:]}")
        folder = sub
        ds = []
        for d in p["docs"][:6]:
            c = d["codes"]
            ds.append(f"#{d['doc']} {Path(d['path']).stem[:60]}" + ("" if d["whole"] else f" p.{d['p1']}-{d['p2']}") + (f" (chapters {c[0]}-{c[-1]})" if len(c) > 1 else ""))
        L.append(f"- **{p['id']}**{' [images]' if p['eyes'] else ''} " + (p["contents"][0] + " | " if p["contents"] else "") + "; ".join(ds) + (f"; +{len(p['docs'])-6} more" if len(p["docs"]) > 6 else ""))
    tops = collections.OrderedDict()
    for p in m:
        for d in p["docs"]:
            a = d["path"].split("/")
            t = tops.setdefault(top_of(d["path"]), (set(), collections.defaultdict(set)))
            t[0].add(d["doc"])
            t[1][a[1] if len(a) > 2 else ""].add(d["doc"])
    O = [f"# {CFG['project']}", "", f"{len(m)} agents hold {scope}. What lies where (number of documents); who has it, they say themselves.", ""]
    area = {top_of(p["docs"][0]["path"]): p["id"].split("-")[0] for p in m}
    for t, (docs, subs) in tops.items():
        many = sorted((k for k in subs if k), key=lambda k: -len(subs[k]))
        O.append(f"- {area.get(t, '')} **{t}** {len(docs)}" + (": " + ", ".join(k[:32] for k in many[:7]) + (f" +{len(many) - 7}" if len(many) > 7 else "") if many else ""))
    (HERE / "OVERVIEW.md").write_text("\n".join(O) + "\n", encoding="utf8")
    (HERE / "MAP.md").write_text("\n".join(L) + "\n", encoding="utf8")


def by_page(pid):
    """{(doc, page): text} of a piece."""
    out, doc, page = collections.defaultdict(str), None, None
    for l in (PIECES / f"{pid}.txt").read_text(encoding="utf8").split("\nDATA\n", 1)[1].splitlines():
        if m := re.match(r"=== DOC #(\d+) \| (.*)", l):
            doc, page = m[1], "0"
            out[doc, page] += m[2] + "\n"
        elif m := re.match(r"\[(?:carried over from )?p\.(.+)\]$", l):
            page = m[1]
        else:
            out[doc, page] += l + "\n"
    return out


def write_words(m):
    f = DATA / "words.sqlite"
    f.unlink(missing_ok=True)
    c = sqlite3.connect(f)
    c.execute("create virtual table w using fts5(text, pid unindexed, doc unindexed, page unindexed, tokenize='unicode61 remove_diacritics 2')")
    c.execute("create table code(code text, pid text)")
    c.execute("create table name(pid text, doc text, words text)")
    c.executemany("insert into name values(?,?,?)", [(p["id"], str(d["doc"]), " ".join(name_words(os.path.splitext(d["path"])[0].split("/")[-1]))) for p in m for d in p["docs"]])
    for p in m:
        for (doc, page), t in by_page(p["id"]).items():
            c.execute("insert into w values(?,?,?,?)", (t, p["id"], doc, page))
            c.executemany("insert into code values(?,?)", {(k.lower(), p["id"]) for k in CODE.findall(t)})
    c.execute("create index ci on code(code)")
    c.commit()
    c.close()


STOP = set("il lo la gli le un una uno di del della dei delle degli da dal in nel nella con su per tra che chi cui al alla ai alle quale quali quanto quanta quanti quante come dove cosa sono ha hanno the of and for what which how many is are all list tutti tutte tutto elenca elencare voce voci prezzo prezzi unitario codice costa previsto prevista previsti der die das und für ist welche alle euro nel nei".split())


def name_words(s):
    return list(dict.fromkeys(w for w in re.findall(r"[^\W_]{2,}", s.lower()) if w not in STOP))


def who(q, top=5, words=""):
    """Every agent hears the question: its words, and the search words given with it, are looked up in the text of everything all
    agents hold. Those with the best pages come forward, best first: (agent, score, where). No model, a fraction of a second."""
    c, score, best = sqlite3.connect(DATA / "words.sqlite"), collections.Counter(), {}
    given = [w.strip() for w in re.split(r"[,;\n]", words) if w.strip()]
    for weight, terms in ((1, re.findall(r"\w{2,}", re.sub(r"\b\d\d(?:\.\d+)+\S*", " ", q))), (1.2, given)):
        ask_for = []
        for t in terms:
            t = [x for x in re.findall(r"\w{2,}", t.lower()) if x not in STOP][:4]
            if t:
                ask_for.append("(" + " AND ".join(f'"{x[:-1] if len(x) > 5 else x}"' + ("*" if len(x) > 4 else "") for x in t) + ")")
        if ask_for:
            for n, (pid, doc, page) in enumerate(c.execute("select pid,doc,page from w where w match ? order by rank limit 60", (" OR ".join(dict.fromkeys(ask_for)),))):
                score[pid, doc, page] += weight / (6 + n)
    said, names = set(name_words(q + " " + words)), {}
    for pid, doc, ws in c.execute("select * from name"):  # a document called by its name, whole or in part
        ws = ws.split()
        hit = [w for w in ws if w in said and len(w) > 2]
        if hit and (len(hit) > 1 or len(ws) <= 2):
            names[pid, doc] = 0.12 * len(hit) / len(ws) ** 0.5 + (0.5 if len(hit) == len(ws) and len(ws) > 1 else 0)
    top_name = max(names.values(), default=0)
    if top_name > 0.4:  # a document is clearly named: which of its parts holds the rest of the question
        docs = {d for (_, d), x in names.items() if x == top_name}
        own = {w for d in docs for (n,) in c.execute("select words from name where doc=?", (d,)) for w in n.split()}
        rest = [w for w in re.findall(r"\w{2,}", (q + " " + words).lower()) if w not in STOP and w not in own]
        if rest:
            expr = " OR ".join(f'"{w[:-1] if len(w) > 5 else w}"' + ("*" if len(w) > 4 else "") for w in dict.fromkeys(rest))
            for n, (pid, doc, page) in enumerate(c.execute(f"select pid,doc,page from w where w match ? and doc in ({','.join('?' * len(docs))}) order by rank limit 12", (expr, *docs))):
                score[pid, doc, page] += 0.5 / (1 + n / 2)
    for (pid, doc), x in names.items():
        k = max((k for k in score if k[:2] == (pid, doc)), key=lambda k: score[k], default=(pid, doc, ""))
        score[k] += x
    for k in dict.fromkeys(re.findall(r"(?<![\w.])(?:\d\d|SIC\d*)(?:\.\d{1,3}){1,5}(?:\.[A-Za-z]{1,2})?\b", q + " " + words)):
        for (pid,) in c.execute("select pid from code where code=? union select pid from code where code like ?", (k.lower(), k.lower() + ".%")):
            score[max((x for x in score if x[0] == pid), key=lambda x: score[x], default=(pid, "", k))] += 0.3
    for (pid, doc, page), x in score.items():
        if x > best.get(pid, (0,))[0]:
            best[pid] = (x, f"#{doc} p.{page}" if doc and page else f"name of #{doc}" if doc else page)
    return [(p, round(x, 3), w) for p, (x, w) in sorted(best.items(), key=lambda b: (-b[1][0], b[0]))[:top]]


def show(pid):
    p = next(p for p in read_map() if p["id"] == pid)
    print("\n".join([f"{pid}, {p.get('tok', p['est'])} tokens", *p["contents"], ""] + [f"#{d['doc']} {d['path']} ({'whole' if d['whole'] else 'p.%s-%s' % (d['p1'], d['p2'])})" + (f", also at {len(d['copies'])} other places" if d["copies"] else "") for d in p["docs"]]))


# ---------- model ----------
def log(hours=1e6):
    out = []
    for f in LOG.glob("*.jsonl"):
        if f.stat().st_mtime > time.time() - hours * 3600:
            out += [json.loads(l) for l in f.read_text(encoding="utf8").splitlines() if l.endswith("}")]
    return out


def fingerprint(pid):
    f = next(x for x in (PIECES / f"{pid}.json", PIECES / f"{pid}.txt") if x.exists())
    k = (pid, f.stat().st_mtime_ns)
    if k not in FINGER:
        FINGER[k] = hashlib.md5(f.read_bytes()).hexdigest()[:12]
    return FINGER[k]


FINGER = {}


def loaded():
    """{piece: start of its last call} for this model and the present text, from the log, which any number of processes can write."""
    out, mine = {}, {p["id"]: fingerprint(p["id"]) for p in read_map()}
    for x in log(3):
        if x["pid"] in mine and x.get("by") == brain(x["pid"])["name"] and mine.get(x["pid"]) == x.get("text"):
            out[x["pid"]] = max(x["t"], out.get(x["pid"], 0))
    return out


def is_warm(pid):
    return time.time() - loaded().get(pid, 0) < BACKEND["cache_minutes"] * 60 - 60


CLI = None


def refused(piece):
    """The mark that the service cannot read a PDF of these files (their pages are then given as images). Kept by content, outside the pieces, which every build writes anew."""
    return DATA / "nopdf" / hashlib.md5(piece.with_suffix(".json").read_bytes()).hexdigest()


BLOCKS, SENT = {}, {}  # what a process that stays open (server.py) need not prepare again for every question


def blocks(system_file):
    """For a piece of images: (instructions, [text and image blocks]); for a piece of text None."""
    f = system_file.with_suffix(".json")
    if not f.exists():
        return None
    out, doc = [], None
    if ORIGINALS:
        pictures = BACKEND["kind"] == "openai-compatible" or refused(f).exists()
        key = fingerprint(system_file.stem), (HERE / "files_prompt.md").stat().st_mtime_ns, pictures
        if BLOCKS.get(system_file.stem, (0,))[0] != key:
            BLOCKS[system_file.stem] = key, ((HERE / "files_prompt.md").read_text(encoding="utf8").replace("{PROJECT}", CFG["project"]), attached(json.loads(f.read_text(encoding="utf8")), pictures) + ["END OF THE FILES"])
        return BLOCKS[system_file.stem][1]
    for x in json.loads(f.read_text(encoding="utf8")):
        head = f"=== DOC #{x['doc']} | {x['path']}\n" if x["doc"] != doc else ""
        doc = x["doc"]
        out.append(f"{head}[p.{x['page']}] " + (f"a drawing: first the whole sheet, then {x['cut'][0] * x['cut'][1]} enlarged parts of it, left to right and top to bottom, overlapping a little (they are parts of this page, not pages)" if x["kind"] == "drawing" and x["cut"][0] * x["cut"][1] > 1 else "one image") + (f"\nText of this page:\n{x['text']}" if x["text"] else ""))
        out += see.images(x["path"], x["sha"], x["page"], x["kind"], x["side"], *x["cut"])
    head = system_file.read_text(encoding="utf8").split("\nDATA\n", 1)[0]
    return head + "\n\nYour DATA are images, in the next message. Read small letters in the enlarged parts, count symbols part by part without counting the overlap twice.", out + ["END OF THE DATA"]


def again(system_file, question):
    """The pictures of a document the question calls by its name, once more next to the question: among many photos a small model looks at the wrong one."""
    named, out = {d for d, _ in called(system_file.stem, question)}, []
    for x in json.loads(system_file.with_suffix(".json").read_text(encoding="utf8")) if named else []:
        if ORIGINALS:
            if x["kind"] != "image":
                continue
            x = dict(x, doc=x["id"], page="1", kind="page", side=see.SIDE, cut=(0, 0))
        if str(x["doc"]) in named and len(out) < 6:
            f = see.images(x["path"], x["sha"], x["page"], x["kind"], x["side"], *x["cut"])[0]
            out += [{"type": "text", "text": f"Once more, DOC #{x['doc']} p.{x['page']}, the document the question is about:"}, {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": base(f)}}]
    return out


def base(f):
    return base64.b64encode(f.read_bytes()).decode()


def run(command, parts, env):
    """subprocess.run for a large input that comes in parts."""
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        p = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=out, stderr=err, env=env, cwd=DATA)
        try:
            for x in parts:
                p.stdin.write(x)
            p.stdin.close()
        except OSError:  # the program has ended early; what it said tells why
            pass
        p.wait()
        out.seek(0), err.seek(0)
        return subprocess.CompletedProcess(command, p.returncode, out.read().decode("utf8", "replace"), err.read().decode("utf8", "replace"))


def claude_cli(system_file, question, pages=()):
    """Claude Code without tools, settings or memory: the piece is the whole system prompt. Uses the login of the user."""
    mind = brain(system_file.stem)
    global CLI
    if not CLI:
        CLI = shutil.which("claude.exe") or shutil.which("claude.cmd") or shutil.which("claude")
        if CLI and CLI.lower().endswith(".cmd") and (x := Path(CLI).parent / "node_modules/@anthropic-ai/claude-code/bin/claude.exe").exists():
            CLI = str(x)  # what the .cmd starts, without a shell for each agent
    env = {k: v for k, v in os.environ.items() if not re.match(r"CLAUDE(?!_CONFIG_DIR)|AI_AGENT|MAX_THINKING", k)}
    if mind.get("thinking") == "disabled":
        env["CLAUDE_CODE_EXTRA_BODY"] = '{"thinking": {"type": "disabled"}}'  # its other switches leave Haiku 5.5 thinking (seen in the requests of 2.1.358)
    env.update(CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC="1", DISABLE_AUTOUPDATER="1", DISABLE_TELEMETRY="1")  # with the line above: 161 agents start in 8 s instead of 14
    form, seen = ["json"], blocks(system_file)
    if seen:
        system_file = system_file.with_suffix(".system")
        system_file.write_text(seen[0], encoding="utf8")
    if seen or pages:
        form = ["stream-json", "--verbose", "--input-format", "stream-json"]

    def message():
        """The request in parts, a file is read only when its turn comes: with all agents at once the copies would fill the memory."""
        if not (seen or pages):
            yield question.encode("utf8")
            return
        yield b'{"type": "user", "message": {"role": "user", "content": ['
        for k, b in enumerate(seen[1] if seen else []):
            mark = {"cache_control": {"type": "ephemeral", "ttl": "1h"}} if k == len(seen[1]) - 1 else {}
            if isinstance(b, str):
                yield json.dumps({"type": "text", "text": b, **mark}).encode() + b", "
            else:
                head, tail_ = json.dumps({"type": "document" if b.suffix == ".pdf" else "image", "source": {"type": "base64", "media_type": {".pdf": "application/pdf", ".png": "image/png", ".webp": "image/webp"}.get(b.suffix, "image/jpeg"), "data": "@@"}, **mark}).split("@@")
                yield head.encode()
                with b.open("rb") as f:
                    while part := f.read(3 << 18):  # a multiple of 3, so that the parts of base64 fit together
                        yield base64.b64encode(part)
                yield tail_.encode() + b", "
        yield json.dumps((again(system_file, question) if seen else []) + list(pages) + [{"type": "text", "text": question}])[1:].encode() + b"}}\n"

    r = run([CLI, "-p", "--model", mind["model"], "--effort", mind["effort"], "--system-prompt-file", str(system_file), "--tools", "", "--strict-mcp-config",
                        "--setting-sources", "", "--disable-slash-commands", "--no-session-persistence", "--output-format", *form], message(), env)
    try:
        j = json.loads(r.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        raise RuntimeError((r.stderr or r.stdout)[:300])
    if j.get("is_error"):
        raise RuntimeError(str(j.get("result"))[:300])
    if seen and "could not be processed and was removed" in r.stdout:  # Claude Code drops ALL files of the request and lets the model answer without them
        raise RuntimeError("the service could not process a PDF of this agent and removed its files")
    u = j["usage"]
    return j["result"], u["input_tokens"], u["cache_read_input_tokens"], u["cache_creation_input_tokens"], u["output_tokens"], j["total_cost_usd"]


API, API_LOCK, UPLOADS, UPLOADING = {}, threading.Lock(), threading.Semaphore(8), collections.defaultdict(threading.Lock)


def api():
    """One client for all agents. The key stands in the variable that "key_env" names, not in ANTHROPIC_API_KEY: Claude Code would find that one too and bill its own work to it."""
    with API_LOCK:
        if "client" not in API:
            try:
                import anthropic, httpx
            except ImportError:
                raise RuntimeError("no login for the Claude API is possible without its package: pip install anthropic")
            key = secret(BACKEND.get("key_env") or "PIECE_API_KEY")
            many = anthropic.DefaultHttpxClient(limits=httpx.Limits(max_connections=1000, max_keepalive_connections=400, keepalive_expiry=300))  # the connections stay open between two questions
            c = anthropic.Anthropic(max_retries=8, http_client=many, **({"api_key": key} if key else {}))
            if not (c.api_key or c.auth_token or c.credentials):
                raise RuntimeError(f"no login for the Claude API: the variable {BACKEND.get('key_env') or 'PIECE_API_KEY'} is not set. The user sets it, not the agent, and not in a chat; in PowerShell: [Environment]::SetEnvironmentVariable('{BACKEND.get('key_env') or 'PIECE_API_KEY'}', (Read-Host 'Key'), 'User')")
            API.update(client=c, error=anthropic.APIError, gone=anthropic.NotFoundError)
    return API["client"]


def secret(name):
    """A key from the environment; on Windows also one that was set for the user after the app that started this program."""
    if (key := os.environ.get(name)) or os.name != "nt" or not name:
        return key
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as k:
            return winreg.QueryValueEx(k, name)[0]
    except OSError:
        return None


def uploaded():
    """Where the numbers of the uploaded files are written: every service gives its own."""
    return DATA / ("uploaded" if BACKEND["kind"] != "responses-api" else "uploaded-" + re.sub(r"\W+", "-", BACKEND["url"].split("//")[-1]).strip("-"))


def upload_mark(path):
    """Where the number of an uploaded file is written, by content: a file that is moved or saved again unchanged keeps it. Its content is only read again when size or date differ."""
    st, d = path.stat(), uploaded()
    d.mkdir(exist_ok=True)
    known = d / ("at-" + hashlib.md5(f"{path}|{st.st_size}|{st.st_mtime_ns}".encode()).hexdigest())
    if not known.exists():
        with path.open("rb") as f:
            put(known, hashlib.file_digest(f, "sha256").hexdigest())
    return d / f"{known.read_text()}.json"


def put(f, text):
    tmp = f.with_name(f"{f.name}.{os.getpid()}-{threading.get_ident()}")
    tmp.write_text(text, encoding="utf8")
    os.replace(tmp, f)


def upload(path):
    """The number of a file at the Files API: sent once, then every question names it instead of carrying it."""
    mark, kind = upload_mark(path), {".pdf": "application/pdf", ".png": "image/png", ".webp": "image/webp"}.get(path.suffix.lower(), "image/jpeg")
    with API_LOCK:
        mine = UPLOADING[mark.name]
    with mine:
        if mark.exists() and (x := json.loads(mark.read_text(encoding="utf8")))["until"] > time.time() + 86400:
            return x["id"]
        name = mark.stem[:16] + path.suffix.lower()
        if BACKEND["kind"] == "responses-api":
            days = min(30, max(2, BACKEND.get("files_days", 30)))
            with UPLOADS:
                new = send_to("POST", "/files", data={"purpose": "user_data", "expires_after[anchor]": "created_at", "expires_after[seconds]": str(days * 86400)}, files={"file": (name, path.read_bytes(), kind)}).json()["id"]
        else:
            days = min(90, max(2, BACKEND.get("files_days", 30)))
            with UPLOADS:
                new = api().files.upload(file=(name, path.read_bytes(), kind), expires_in_seconds=days * 86400).id
        put(mark, json.dumps({"id": new, "until": time.time() + days * 86400}))
        return new


def delete_uploads():
    """Remove what upload() has sent, and nothing else of that account."""
    import anthropic
    (DATA / "stop.txt").write_text("")  # the keeper would send them again
    marks = list(uploaded().glob("*.json"))

    def one(f):
        try:
            number = json.loads(f.read_text(encoding="utf8"))["id"]
            if BACKEND["kind"] == "responses-api":
                send_to("DELETE", f"/files/{number}")
            else:
                api().files.delete(number)
        except anthropic.NotFoundError:  # expired or already deleted
            pass
        except (anthropic.APIError, RuntimeError) as e:
            if not str(e).startswith("404"):
                return str(e)[:200]
        f.unlink()
    with cf.ThreadPoolExecutor(8) as ex:
        bad = [e for e in ex.map(one, marks) if e]
    print(f"{len(marks) - len(bad)} of {len(marks)} files deleted" + (f"; the others are still there: {bad[0]}" if bad else "") + f". The next question through this backend sends them again.")


def take_turn(pid):
    """Loading counts against the tokens per minute of the account, reading from the cache does not: agents that are not loaded start one after the other at that pace, all others at once.
    The account itself says how much it may load, with its first reply (claude_api)."""
    while True:
        with API_LOCK:
            if pid in API.setdefault("here", set()) or time.time() - loaded_at(pid) < BACKEND["cache_minutes"] * 60 - 60:
                return
            if (wait := API.get("next", 0) - time.time()) <= 0:
                API["next"] = time.time() + SHARED["est"].get(pid, 80000) * 60 / API.get("pace", BACKEND.get("load_tokens_per_minute", 1800000))
                return
        time.sleep(min(wait, 1) + 0.01)


def list_price(model, new, read, write, out):
    """$ of one reply of a Claude model: a cache for an hour costs twice the input, output five times."""
    base = load_price({"model": model, "kind": "claude-api"}) or 0
    if "haiku-5" in model and new + read + write > 100000:
        base *= 5
    part = 0.025 if "fable" in model else 0.05 if re.search(r"(opus|sonnet)-5", model) else 0.1  # what reading from the cache costs of the input price
    return base / 2 * (new + read * part + write * 2 + out * 5) / 1e6


def named_files(pid, parts):
    """The content of an agent as the API gets it: texts, and the numbers of its uploaded files. Files that are not there yet are uploaded."""
    if (x := SENT.get(pid)) and x[0] is parts and time.time() < x[1]:
        return [dict(b) for b in x[2]]
    if BACKEND["kind"] == "responses-api":
        own = [{"type": "input_text", "text": b} if isinstance(b, str) else {"type": "input_file" if b.suffix.lower() == ".pdf" else "input_image", "file_id": upload(b)} for b in parts]
    else:
        own = [{"type": "text", "text": b} if isinstance(b, str) else {"type": "document" if b.suffix.lower() == ".pdf" else "image", "source": {"type": "file", "file_id": upload(b)}} for b in parts]
    SENT[pid] = parts, time.time() + 43200, own
    return [dict(b) for b in own]


def prepare():
    """What can be done before the first question, without asking a model and without uploading: the connection and the contents of the agents."""
    ready_to_send()
    for p in read_map():
        parts = blocks(PIECES / f"{p['id']}.txt")
        if BACKEND["kind"] in UPLOADS_TO and parts and all(isinstance(b, str) or upload_mark(b).exists() for b in parts[1]):
            named_files(p["id"], parts[1])


def claude_api(system_file, question, pages=()):
    """The same request as claude_cli, sent directly: no program for each agent and no file in the request, so all agents can work at the same instant. Paid by use, not with the plan."""
    mind, seen, c = brain(system_file.stem), blocks(system_file), api()
    mark = {"cache_control": {"type": "ephemeral", "ttl": "1h"}}
    system = [{"type": "text", "text": seen[0] if seen else system_file.read_text(encoding="utf8"), **({} if seen else mark)}]

    def send():
        own = named_files(system_file.stem, seen[1]) if seen else []
        if own:
            own[-1].update(mark)
        take_turn(system_file.stem)
        raw = c.messages.with_raw_response.create(model=mind["model"], max_tokens=16000, system=system, messages=[{"role": "user", "content": own + (again(system_file, question) if seen else []) + list(pages) + [{"type": "text", "text": question}]}],
                                 **({"output_config": {"effort": mind["effort"]}} if mind.get("effort") else {}),
                                 **({"thinking": {"type": "disabled"}} if mind.get("thinking") == "disabled" else {}))
        if (limit := raw.headers.get("anthropic-ratelimit-input-tokens-limit", "")).isdigit() and int(limit):
            API["pace"] = 0.9 * int(limit)
        return raw.parse()
    try:
        try:
            r = send()
        except API["error"] as x:
            if not (getattr(x, "status_code", 0) in (400, 404) and re.search(r"file.*(not found|expired|deleted)|not found.*file", said(x), re.I | re.S)):
                raise
            for b in seen[1] if seen else []:  # deleted there, expired or of another account: those that are gone are sent again
                if not isinstance(b, str) and (g := upload_mark(b)).exists():
                    try:
                        c.files.retrieve_metadata(json.loads(g.read_text(encoding="utf8"))["id"])
                    except API["gone"]:
                        g.unlink(missing_ok=True)
            SENT.pop(system_file.stem, None)
            r = send()
    except API["error"] as x:
        raise RuntimeError(f"{getattr(x, 'status_code', '')} {said(x)}".strip()) from None
    if r.stop_reason == "refusal":
        raise RuntimeError("the model refused to answer")
    if r.stop_reason == "max_tokens":
        raise RuntimeError("the reply was cut because it was too long")
    with API_LOCK:
        API.setdefault("here", set()).add(system_file.stem)
    u = r.usage
    n = u.input_tokens, u.cache_read_input_tokens or 0, u.cache_creation_input_tokens or 0, u.output_tokens
    return "".join(b.text for b in r.content if b.type == "text"), *n, list_price(mind["model"], *n)


def said(x):
    """The words of an error of the API, without the number of the request, whose digits could be taken for an error code."""
    b = getattr(x, "body", None)
    return str((b.get("error") or b).get("message") or x.message if isinstance(b, dict) and isinstance(b.get("error") or b, dict) else x.message)[:300]


def key_of():
    """The key of the service, or a clear word on how the user sets it."""
    name = BACKEND.get("key_env", "")
    if not (key := secret(name)) and name:
        raise RuntimeError(f"no login for {BACKEND['url']}: the variable {name} is not set. The user sets it, not the agent, and not in a chat; in PowerShell: [Environment]::SetEnvironmentVariable('{name}', (Read-Host 'Key'), 'User')")
    return key or "none"


def ready_to_send():
    """Before anything is asked or priced: is there a key for the service that will be paid by use?"""
    if BACKEND["kind"] == "claude-api":
        api()
    elif BACKEND["kind"] == "responses-api":
        key_of()


def read_events(lines, on_text):
    """Read Responses API server-sent events. Keep only the public text deltas."""
    for line in lines:
        if not line.startswith("data:"):
            continue
        data = line[5:].strip()
        if not data or data == "[DONE]":
            continue
        event = json.loads(data)
        kind = event.get("type")
        if kind == "response.output_text.delta":
            on_text(event.get("delta", ""))
        elif kind in ("response.completed", "response.incomplete", "response.failed"):
            return event["response"]
        elif kind == "error":
            raise RuntimeError("Stream error: " + str(event.get("code", "unknown")))
    raise RuntimeError("Stream closed without a final response")


def send_to(way, path, *, on_text=None, **what):
    """One request to a service with an OpenAI-like API. Waits and tries again when the service is busy or its limit for a minute is reached."""
    import httpx
    with API_LOCK:
        if "web" not in API:
            API["web"] = httpx.Client(timeout=httpx.Timeout(600, connect=30), limits=httpx.Limits(max_connections=1000, max_keepalive_connections=400, keepalive_expiry=300))
    head, until, pause = {"Authorization": "Bearer " + key_of()}, time.time() + BACKEND.get("patience_seconds", 300), 1.0
    while True:
        wait = 0
        try:
            url = BACKEND["url"].rstrip("/") + path
            if on_text is None:
                a = API["web"].request(way, url, headers=head, **what)
            else:
                with API["web"].stream(way, url, headers=head, **what) as a:
                    if a.status_code < 400 and "text/event-stream" in a.headers.get("content-type", ""):
                        final = read_events(a.iter_lines(), on_text)
                        limits = {k: v for k, v in a.headers.items() if k.startswith("x-ratelimit-")}
                        return httpx.Response(a.status_code, json=final, headers=limits)
                    a.read()
            if a.status_code < 400:
                return a
            try:
                e = a.json().get("error") or {}
                words = str(e.get("message") if isinstance(e, dict) else e)[:300]
            except ValueError:
                words = a.text[:300]
            error = f"{a.status_code} {words}"
            if a.status_code not in (408, 409, 429) and a.status_code < 500:
                raise RuntimeError(error)
            if a.status_code == 429:
                API["busy"] = API.get("busy", 0) + 1
                API["busy_words"] = words
            wait = float(a.headers.get("retry-after") or 0) if re.fullmatch(r"[\d.]*", a.headers.get("retry-after") or "") else 0
        except httpx.TransportError as x:
            error = f"no connection: {x or type(x).__name__}"
        wait = max(wait, pause * (0.5 + random.random()))
        if time.time() + wait > until:
            raise RuntimeError(error)
        time.sleep(wait)
        pause = min(20, pause * 2)


def in_their_words(b):
    """A block of the Claude API (an enlarged page, a word before it) as the Responses API wants it."""
    if b["type"] == "text":
        return {"type": "input_text", "text": b["text"]}
    return {"type": "input_image", "image_url": f"data:{b['source']['media_type']};base64,{b['source']['data']}"}


def responses_api(system_file, question, pages=()):
    """A service with /responses and /files, such as Meta (Muse Ember): the files are uploaded once, and what comes before the question is always the same, so the service finds it in its cache by itself."""
    pid, seen = system_file.stem, blocks(system_file)
    mind = brain(pid)

    def send(room):
        own = named_files(pid, seen[1]) + [in_their_words(b) for b in again(system_file, question)] if seen else []
        take_turn(pid)
        body = dict(model=mind["model"], store=False, instructions=seen[0] if seen else system_file.read_text(encoding="utf8"), max_output_tokens=room,  # the service sets this room aside from the tokens of the minute: no more than needed
                    input=[{"role": "user", "content": own + [in_their_words(b) for b in pages] + [{"type": "input_text", "text": question}]}],
                    prompt_cache_key=f"{fingerprint(pid)}", prompt_cache_retention="24h", **({"reasoning": {"effort": mind["effort"]}} if mind.get("effort") else {}), **BACKEND.get("options", {}))
        on_text = getattr(TURN, "on_text", None)
        if on_text:
            body["stream"] = True
        a = send_to("POST", "/responses", json=body, on_text=on_text)
        with API_LOCK:
            API.setdefault("left", []).append((time.time(), a.headers.get("x-ratelimit-limit-tokens"), a.headers.get("x-ratelimit-remaining-tokens")))
        return a.json()
    room = BACKEND.get("max_output_tokens", 8000)
    try:
        j = send(room)
    except RuntimeError as x:
        if not re.match(r"4(00|04)", str(x)) or not re.search(r"file.*(not found|expired|deleted|exist)|not found.*file", str(x), re.I | re.S):
            raise
        for b in seen[1] if seen else []:  # those that are gone there are sent again
            if not isinstance(b, str) and (g := upload_mark(b)).exists():
                try:
                    send_to("GET", f"/files/{json.loads(g.read_text(encoding='utf8'))['id']}")
                except RuntimeError as e:
                    if not str(e).startswith("404"):
                        raise
                    g.unlink(missing_ok=True)
        SENT.pop(pid, None)
        j = send(room)
    used = [j]
    if j.get("status") == "incomplete" and (j.get("incomplete_details") or {}).get("reason") == "max_output_tokens":  # it was still thinking
        used.append(j := send(room * 4))
    if j.get("status") not in ("completed", None):
        raise RuntimeError(f"the reply is not complete: {json.dumps(j.get('error') or j.get('incomplete_details'))[:200]}")
    with API_LOCK:
        API.setdefault("here", set()).add(pid)
    n = read = out = think = 0
    for u in (x.get("usage") or {} for x in used):
        n, out = n + u.get("input_tokens", 0), out + u.get("output_tokens", 0)
        read += (u.get("input_tokens_details") or {}).get("cached_tokens", 0) or 0
        think += (u.get("output_tokens_details") or {}).get("reasoning_tokens", 0) or 0
    API.setdefault("thought", {})[pid] = think
    p = BACKEND.get("price", [0, 0, 0])  # $ per million: input, cached input, output
    text = "".join(c.get("text", "") for o in j.get("output", []) if o.get("type") == "message" for c in o.get("content", []) if c.get("type") == "output_text")
    return text, n - read, read, 0, out, ((n - read) * p[0] + read * p[1] + out * p[2]) / 1e6


def openai_compatible(system_file, question, pages=()):
    """Any server with /chat/completions: Ollama, vLLM, OpenRouter, OpenAI, Gemini, Mistral..."""
    import urllib.request
    seen = blocks(system_file)
    user = [{"type": "text", "text": b} if isinstance(b, str) else {"type": "image_url", "image_url": {"url": f"data:image/{'webp' if b.suffix == '.webp' else 'jpeg'};base64," + base(b)}} for b in seen[1] + [question]] if seen else question
    body = dict(model=BACKEND["model"], messages=[dict(role="system", content=seen[0] if seen else system_file.read_text(encoding="utf8")), dict(role="user", content=user)], **BACKEND.get("options", {}))
    head = {"Content-Type": "application/json", "Authorization": "Bearer " + (secret(BACKEND.get("key_env", "")) or "none")}
    with urllib.request.urlopen(urllib.request.Request(BACKEND["url"].rstrip("/") + "/chat/completions", json.dumps(body).encode(), head), timeout=600) as r:
        j = json.load(r)
    u = j.get("usage") or {}
    n, read, out = u.get("prompt_tokens", 0), (u.get("prompt_tokens_details") or {}).get("cached_tokens", 0) or 0, u.get("completion_tokens", 0)
    p = BACKEND.get("price", [0, 0, 0])  # $ per million: input, cached input, output
    return j["choices"][0]["message"]["content"], n - read, read, 0, out, ((n - read) * p[0] + read * p[1] + out * p[2]) / 1e6


def call(pid, question, tag="ask", pages=()):
    STATE["sent"] += 1
    try:
        return call_(pid, question, tag, pages)
    finally:
        STATE["back"] += 1


def call_(pid, question, tag, pages):
    start, do = time.time(), {"claude-cli": claude_cli, "claude-api": claude_api, "responses-api": responses_api, "openai-compatible": openai_compatible}[BACKEND["kind"]]
    for attempt in (1, 2, 3):
        try:
            text, new, read, write, out, cost = do(PIECES / f"{pid}.txt", question, pages)
            break
        except Exception as x:
            if ORIGINALS and re.search(r"pdf|too large|413|could not process", str(x), re.I) and not (g := refused(PIECES / f"{pid}.txt")).exists():
                g.parent.mkdir(exist_ok=True)
                g.write_text(str(x)[:300])  # the service refuses one of these PDFs: its pages are given as images
                continue
            if attempt == 3 or re.search(r"limit|log ?in|credit|401|403|404|refused", str(x), re.I):
                return dict(pid=pid, ok=False, text=f"ERROR {x}", sec=time.time() - start, usage={}, cost=0)
            time.sleep(3 * attempt)
    size = new + read + write
    row = dict(t=int(start), tag=tag, by=brain(pid)["name"], pid=pid, text=fingerprint(pid), sec=round(time.time() - start, 2), prompt=size, read=read, write=write, out=out, cost=cost)
    LOG.mkdir(exist_ok=True)
    with lock, (LOG / f"{time.strftime('%Y%m%d')}-{os.getpid()}.jsonl").open("a", encoding="utf8") as f:
        f.write(json.dumps(row) + "\n")
    if size > BACKEND["max_prompt_tokens"]:
        print(f"  warning: {pid} is {size} tokens, over the limit set for {BACKEND['name']}", file=sys.stderr)
    return dict(pid=pid, ok=True, text=text.strip(), sec=row["sec"], usage=row, cost=cost)


def originals(pid):
    """{document: copy of the original} of the spreadsheets of a piece."""
    out, docs = {}, {d["id"]: d for d in json.loads((DATA / "docs.json").read_text(encoding="utf8"))}
    for x in next(p for p in read_map() if p["id"] == pid)["docs"]:
        if x["path"].lower().endswith((".xlsx", ".xlsm", ".xls")) and x["doc"] in docs:
            out[x["doc"]] = str(copy(docs[x["doc"]]))
    return out


def copy(d):
    """The original of a document as a copy outside the project folder."""
    f = DATA / "files" / f"{d['id']}_{d['sha'][:6]}{Path(d['path']).suffix.lower()}"
    f.parent.mkdir(exist_ok=True)
    if not f.exists():
        shutil.copyfile(see.file(d["path"], d["sha"]), f)
    return f


def large(path, sha, page):
    import fitz
    with fitz.open(see.file(path, sha)) as d:
        r = d[int(page) - 1].rect
    return r.width * r.height / see.A4 > 2.6


def page_images(pid, doc, page):
    """The original page of a PDF of this piece, for one question: whole, and in four enlarged parts."""
    x = next((x for x in next(p for p in read_map() if p["id"] == pid)["docs"] if str(x["doc"]) == doc and x["path"].lower().endswith((".pdf", ".p7m"))), None)
    if not x:
        return []
    sha = next(d["sha"] for d in json.loads((DATA / "docs.json").read_text(encoding="utf8")) if str(d["id"]) == doc)
    try:
        fs = see.images(x["path"], sha, page, "drawing", see.SIDE, *((4, 3) if large(x["path"], sha, page) else (2, 2)))
    except Exception:
        return []
    return [{"type": "text", "text": f"The original page, DOC #{doc} p.{page}: whole, then enlarged parts of it, left to right and top to bottom, overlapping a little"}, *({"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": base(f)}} for f in fs)]


def work(pid, question):
    """call(), and as long as the agent answers with a program for its spreadsheets: run it and give back what it prints."""
    files, looked = originals(pid), []
    q = question + ("\n\n(Original files for programs: " + "; ".join(f"files[{k}]" for k in files) + ")" if files else "")
    r, done = call(pid, q), []
    if r["ok"] and (m := re.match(r"\W*(?:SEE\s+#?\d+\s+p\.\s*\d+[\s;,]*)+", r["text"])):
        for d, p in list(dict.fromkeys(re.findall(r"#?(\d+)\s+p\.\s*(\d+)", m[0])))[:4]:
            looked += page_images(pid, d, p)
        n = call(pid, q + ("\n\n(The pages you wanted to see are above. Now the answer, in the usual form.)" if looked else "\n\n(There is no image of that page. Answer from the DATA, in the usual form.)"), pages=looked)
        if n["ok"]:
            n["sec"], n["cost"] = n["sec"] + r["sec"], n["cost"] + r["cost"]
        r = n
    while r["ok"] and len(done) < 6 and (m := re.search(r"```(?:python|py)\s*\n(.*?)```", r["text"], re.S)):
        with tempfile.TemporaryDirectory() as t:
            (Path(t) / "files.json").write_text(json.dumps(files), encoding="utf8")
            try:
                p = subprocess.run([sys.executable, "-I", "-X", "utf8", str(HERE / "program.py"), t, str(Path(t) / "files.json")], input=m[1].encode("utf8"), capture_output=True, timeout=90)
                o = p.stdout.decode("utf8", "replace")[:12000] + (("\nERROR: " + p.stderr.decode("utf8", "replace")[-900:]) if p.returncode else "")
            except subprocess.TimeoutExpired:
                o = "ERROR: longer than 90 seconds"
        done.append((m[1], o or "(nothing printed)"))
        n = call(pid, q + "".join(f"\n\nYour program {i}:\n```python\n{c}```\nIt printed:\n{x}" for i, (c, x) in enumerate(done, 1)) + ("\n\nNow the answer, in the usual form, or the next program." if len(done) < 6 else "\n\nNow the answer, in the usual form; no more programs."))
        if n["ok"]:
            n["sec"], n["cost"] = n["sec"] + r["sec"], n["cost"] + r["cost"]
        r = n
    r["programs"] = done
    return r


def pictured(pid, said):
    """The page (document, page of the PDF) a finding of check() cites, if a picture fills much of it: its figures stand in no text. Agents often name the number printed on the sheet, so the next page counts when it bears that number."""
    m = re.search(CITE, said)
    if not m or not m[2].strip().isdigit():
        return None
    d, p, raw = m[1], int(m[2]), by_page(pid)
    if (pid, d) not in PICTURES:
        PICTURES[pid, d] = {}
        x = next((x for x in next(p for p in read_map() if p["id"] == pid)["docs"] if str(x["doc"]) == d and x["path"].lower().endswith((".pdf", ".p7m"))), None)
        if x:
            import fitz
            sha = next(y["sha"] for y in json.loads((DATA / "docs.json").read_text(encoding="utf8")) if str(y["id"]) == d)
            try:
                with fitz.open(see.file(x["path"], sha)) as pdf:
                    PICTURES[pid, d] = {n: sum(abs(fitz.Rect(i["bbox"]).get_area()) for i in g.get_image_info()) / (abs(g.rect.get_area()) or 1) for n, g in enumerate(pdf, 1)}
            except Exception:
                pass
    much = lambda n: PICTURES[pid, d].get(n, 0) > .3
    printed = much(p + 1) and re.search(rf"(?:pag(?:ina|\.)?|seite|page|s\.)\s*{p}\s*$", raw.get((d, str(p + 1)), "").strip(), re.I)
    return (d, f"{p} or {p + 1}" if much(p) and printed else str(p + 1) if printed else str(p)) if much(p) or printed else None


PICTURES = {}


def answer(pid, question, fresh=False):
    """One agent and one question, answered with all its care: see answer_()."""
    TURN.speaks = True
    try:
        reply = answer_(pid, question, fresh)
        if not reply["ok"]:
            return reply
        facts = evidence(pid, reply["text"], question)
        return dict(reply, text=facts, good=len(facts.splitlines()), bad=[])
    finally:
        TURN.speaks = False


def answer_(pid, question, fresh):
    """call(), but the same question to the same content and model gives the recorded answer, and a wrong quote is sent back once."""
    key = hashlib.sha1("\0".join([(PIECES / f"{pid}.txt").read_text(encoding="utf8"), (HERE / "files_prompt.md").read_text(encoding="utf8") if ORIGINALS else "", json.dumps(brain(pid), sort_keys=True), CHECKS, " ".join(question.split())]).encode()).hexdigest()
    f = DATA / "answers" / f"{key}.json"
    if f.exists() and not fresh:
        return dict(json.loads(f.read_text(encoding="utf8")), sec=0, cost=0, replay=True)
    r = work(pid, question + hint(pid, question) + "\n\n" + FACTS_ONLY)
    printed = "\n".join(o for _, o in r.get("programs", []))
    if r["ok"]:
        r["good"], r["bad"] = check(pid, r["text"], question, printed)
        if r["bad"] and (PIECES / f"{pid}.json").exists():
            raw = by_page(pid)  # the text of most images is known to the script and judges like any other; that of scans is only recognised
            weak = lambda b: not (m := re.search(CITE, b)) or OCR in (t := raw.get((m[1], m[2].strip()), "")) or len(t) < 200
            r["unsure"], r["bad"] = [b for b in r["bad"] if weak(b)], [b for b in r["bad"] if not weak(b)]
        def drawn(r):  # figures of a drawing or a photographed table stand in no text: that is said with the answer, and the agent is not asked to correct them
            at = {b: x for b in r["bad"] if (x := pictured(pid, b))}
            r["bad"], r["drawn"] = [b for b in r["bad"] if b not in at], [[b.split(" [#")[0], *x] for b, x in at.items()]
        drawn(r)
        if r["bad"]:
            again = call(pid, f"{question}\n\n" + (f"Your program printed:\n{printed}\n\n" if printed else "") + f"Your earlier answer was:\n{r['text']}\n\nA script compared it with the DATA and found this wrong:\n" + "\n".join(r["bad"]) + "\nGive the whole answer again, corrected, in the same form and without mentioning this correction. Drop what you cannot find.\n{FACTS_ONLY}")
            if again["ok"]:
                again["good"], again["bad"] = check(pid, again["text"], question, printed)
                again["programs"] = r.get("programs", [])
                again["sec"], again["cost"] = again["sec"] + r["sec"], again["cost"] + r["cost"]
                drawn(again)
                if len(again["bad"]) < len(r["bad"]):
                    r = again
        f.parent.mkdir(exist_ok=True)
        f.write_text(json.dumps(r, ensure_ascii=False), encoding="utf8")
    return r


flat = lambda s: re.sub(r"[\W_]+", "", s.lower())


CHECKS = "14"  # raise when hint() or check() change: recorded answers made under other rules are then asked again
ITEM = re.compile(r"(?m)^(?:r\d+: )?((?:\d\d|SIC\d*)(?:\.\d{1,3}){2,5}(?:\.[A-Za-z]{1,2})?)\b")

NAMED = r"(?<![\w.])(?:\d\d|SIC\d*)(?:\.\d{1,3}){2,5}(?:\.[A-Za-z]{1,2})?\b"  # the same inside a sentence


def items(pid):
    """{code: [(doc, page, own text, text it refers to with "idem c.s.")]}: the text from the line of a code to the line of the next one."""
    if pid not in ITEMS:
        out, docs = collections.defaultdict(list), collections.defaultdict(list)
        for (d, page), t in by_page(pid).items():
            docs[d].append((page, t))
        for d, ps in docs.items():
            text, at = "", []
            for page, t in ps:
                at.append((len(text), page))
                text += t + "\n"
            ms, parent = list(ITEM.finditer(text)), ""
            for m, n in zip(ms, [*ms[1:], None]):
                own = text[m.start():n.start() if n else len(text)]
                if "idem c.s." not in own[:60]:
                    parent = re.sub(r"(?m)^euro .*", "", own)  # its description counts for the items below it, its price does not
                out[m[1].lower()].append((d, [p for x, p in at if x <= m.start()][-1], own, parent))
        ITEMS[pid] = out
    return ITEMS[pid]


ITEMS = {}


def asked(pid, question):
    """The codes of the question that this piece holds as items: {code: [(doc, page, own text)]}."""
    return {c: [x[:3] for x in items(pid)[c.lower()]] for c in dict.fromkeys(re.findall(NAMED, question)) if c.lower() in items(pid)}


def called(pid, question):
    """The documents of this piece that the question calls by their whole name: [(doc, path)]."""
    said = set(name_words(question))
    return [(d, t) for (d, page), t in by_page(pid).items() if page == "0" for w in [name_words(os.path.splitext(t.split(" | part: ")[0].strip())[0].split("/")[-1])] if w and set(w) <= said]


def hint(pid, question):
    """The items of the question, copied from the DATA: among a thousand similar items a small model slips to the neighbour of the right one.
    And the number of a document that the question calls by name, for the same reason."""
    if ORIGINALS:  # where to look, as the search of any PDF reader says it; nothing is copied
        where = [f"{c}: #{d} p.{p}" for c, v in asked(pid, question).items() for d, p, _ in v[:4]]
        return "".join(f"\n(DOC #{d} has the name mentioned here.)" for d, _ in called(pid, question)[:3]) + ("\n(A word search finds " + "; ".join(where[:12]) + ")" if where else "")
    out = [f"{c} [#{d} p.{p}]:\n" + (t if len(t) < 900 else t[:450] + "\n[...]\n" + t[-450:]) for c, v in asked(pid, question).items() for d, p, t in v[:3]]
    names = "".join(f"\n(DOC #{d} has the name mentioned here.)" for d, _ in called(pid, question)[:3])
    return names + ("\n\nCopied from your DATA by a script, to show you the place (read the rest there):\n" + "\n".join(out[:12]) if out else "")


CITE = r"\[\d*#?(\d+)\s*p\.\s*([^\]]+)\]"


def amount(x):
    """112.90, 112,9 and 112.9 are the same amount, and so are 1.234,50 and 1234.5."""
    m = re.fullmatch(r"(.*?)(?:[.,](\d*))?[.,]*", x)
    return re.sub(r"\D", "", m[1]) + "." + (m[2] or "").rstrip("0")


def check(pid, answer, question="", printed=""):
    """The model cannot vouch for itself. Looked up in the text: every quote, code and figure on the page its line names; every price
    under the code its line names; and a code said to be missing."""
    raw, have, held = by_page(pid), items(pid), asked(pid, question)
    pages, good, bad = {k: flat(v) for k, v in raw.items()}, 0, []
    if held and re.match(r"\W*(?:NOT IN PIECE|NO\W*$)|(?s:.*)\bnon (?:è|e'|sta|compare|trovo|risulta|figura)\b[^.\n]{0,40}(?:nella mia parte|nel (?:mio )?(?:DATA|pezzo))", answer):
        bad += [f"{c} is in the DATA, in #{v[0][0]} p.{v[0][1]}" for c, v in held.items()]
    printed = flat(printed)  # of its programs: a calculated figure stands there, not in the text
    for line in answer.splitlines():
        cites = re.findall(CITE, line)
        near = "".join(pages.get((d, p.strip()), "") + (pages.get((d, str(int(p) + 1)), "") if p.strip().isdigit() else "") for d, p in cites) or "|".join(pages.values())
        quotes = [re.sub(r"\b[A-Z]{1,3}\d+: ?", "", q) for q in re.findall(r"«([^»]+)»", line)]
        rest = re.sub(CITE + r"|«[^»]*»", " ", line)
        facts = [x for x in re.findall(r"(?<![\w])\d[\d.,´'’]*(?:\.[a-z]{1,2}\b)?", rest) if len(re.sub(r"\D", "", x)) > 2] if cites else []
        for q in quotes + facts:
            bits = [flat(b) for b in re.split(r"\.\.\.|…", q) if flat(b)]
            if q in facts and re.search(r"[.,]\d\d$", q) and bits:  # 162,729.00 stands as 162729 or 162729.0 in a spreadsheet
                bits = [bits[0] if bits[0] in near or bits[0] in printed else re.sub(r"0{1,2}$", "", bits[0])]
            if all(b in near or b in printed for b in bits):
                good += 1
            else:
                where = [f"#{a} p.{b}" for (a, b), v in pages.items() if bits and all(x in v for x in bits)]
                bad.append(f"{q} " + (f"[#{cites[0][0]} p.{cites[0][1]}] " if cites else "") + (f"is on {where[0]}" if where else "NOT IN THE TEXT"))
        named = [c for c in dict.fromkeys(re.findall(NAMED, rest)) if c.lower() in have]
        named = named or (list(held) if len(held) == 1 else [])
        if len(named) == 1:
            own = "|".join(flat(x) for *_, a, b in have[named[0].lower()] for x in (a, b))
            amounts = {amount(n) for *_, a, b in have[named[0].lower()] for x in (a, b) for n in re.findall(r"\d[\d.,'´’]*", x)}
            for x in re.findall(r"(?<![\w.,´'’])\d[\d.´'’]*[,.]\d\d(?![\w.,´'’]*\d)", re.sub(CITE, " ", line)):
                if flat(x) not in own and amount(x) not in amounts and flat(x) in near and flat(x) not in printed:
                    other = next((c for c, v in have.items() if any(flat(x) in flat(a) for *_, a, _ in v)), None)
                    bad.append(f"{x} does not stand under {named[0]}" + (f" but under {other}" if other else ""))
    return good, list(dict.fromkeys(bad))


FACTS_ONLY = """Return only directly established facts. Omit uncertain facts. No guesses, commentary or negative search reports.
For every fact and every row of a list or table (never use unquoted "code · value" lines), copy one continuous passage verbatim as «exact words or complete row» [#doc p.page]. For a table copy article number, description, quantity and unit together in original order. Preserve punctuation and numbers. Repeat the citation for every passage. Use the actual sheet name for a workbook. For calculations quote the underlying source rows. If nothing qualifies, answer NO."""

CALL = """Here are {n} independent questions. For EACH search your files thoroughly, including tables, mails and drawings.
{list}

Reply with exactly {n} numbered lines, one for each question in order:
1: YES | «exact passage» [#doc p.page]; «another exact passage» [#doc p.page]
1: NO
Do not run programs. """ + FACTS_ONLY


def _is_data_row(line):
    """True when a line looks like a multi-column numeric row of a table."""
    nums = re.findall(r"(?<!\w)\d+(?:[.,]\d+)?%?(?!\w)", line)
    if "|" in line and line.count("|") >= 2 and nums:
        return True
    return len(nums) >= 3 and re.match(r"^\s*\d", line) is not None


def _table_headers(lines, idx, sheet):
    """Return verbatim header lines from raw page text for row index idx (empty if not tabular)."""
    if sheet:
        top = lines[:min(15, idx)]
        best = max((i for i, l in enumerate(top) if l.startswith("r") and l.count("|") >= 3), default=-1)
        if best < 0:
            return []
        # Find the first header-like row (mostly text labels, not a data row starting with an item code/price)
        def label_row(l):
            cells = [c.strip() for c in re.sub(r"^r\d+:\s*", "", l).split("|") if c.strip()]
            return len(cells) >= 3 and sum(not re.fullmatch(r"[\d.,%+-]+", c) for c in cells) >= len(cells) * 0.7
        hdr = next((i for i in range(min(15, idx)) if lines[i].count("|") >= 3 and label_row(lines[i])), -1)
        if hdr < 0:
            return []
        out = [lines[hdr]]
        # Include a following column-header row (when hdr is a group banner like r4 above r5)
        if hdr + 1 < idx and lines[hdr + 1].count("|") > lines[hdr].count("|") and label_row(lines[hdr + 1]):
            out.append(lines[hdr + 1])
        return out
    if not _is_data_row(lines[idx]):
        return []
    j = idx - 1
    while j >= 0 and _is_data_row(lines[j]):
        j -= 1
    hdr = []
    while j >= 0 and len(hdr) < 3:
        cand = lines[j]
        if not cand or len(cand) > 120 or cand.endswith(".") or cand.startswith("(text recognised"):
            break
        hdr.append(cand)
        j -= 1
    hdr.reverse()
    return hdr


def _append_context(accepted, raw, doc_pages):
    """Attach verbatim table headers and full Excel rows from raw[(doc, page)] for already-verified quotes."""
    if not accepted:
        return ""
    lines_cache, seen_hdr, seen_row, extra = {}, set(), set(), []
    for (doc, page, quote) in doc_pages:
        text = raw.get((doc, page), "")
        if not text:
            continue
        key = (doc, page)
        if key not in lines_cache:
            lines_cache[key] = [l.strip() for l in text.splitlines() if l.strip()]
        lines = lines_cache[key]
        sheet = any(re.match(r"^r\d+:\s", l) for l in lines[:12])
        # Find the first raw line matching the verified quote (normalized whitespace)
        hit = next((i for i, l in enumerate(lines) if quote in " ".join(l.split())), -1)
        if hit < 0:
            continue
        if key not in seen_hdr:
            hdr = _table_headers(lines, hit, sheet)
            if hdr:
                clipped = [h if len(h) <= 400 else h[:397] + "..." for h in hdr]
                block = "\n".join(clipped)
                if len(block) <= 850:
                    seen_hdr.add(key)
                    extra.append(f"[table header #{doc} p.{page}]\n{block}")
        if sheet and lines[hit].startswith("r") and (doc, page, hit) not in seen_row:
            full = " ".join(lines[hit].split())
            if len(full) > len(quote) + 12 and len(full) <= 750:
                seen_row.add((doc, page, hit))
                extra.append(f"[row #{doc} p.{page}] {full}")
    return "\n".join(list(accepted) + extra)


def evidence(pid, text, question):
    """Only transmit continuous excerpts found on the exact page named.
    Exclude model prose, uncited fields, neighbouring pages and program logs.
    Attach verbatim table headers / full spreadsheet rows for verified tabular matches."""
    pages, accepted = {}, {}
    raw = by_page(pid)
    for match in re.finditer(r"«([^«»\n]+)»\s*\[#(\d+)\s+p\.\s*([^\]\n]+)\]", text):
        excerpt, doc, page = (v.strip() for v in match.groups())
        key = (doc, page)
        if key not in raw or page == "0" or not excerpt:
            continue
        if key not in pages:
            pages[key] = " ".join(raw[key].split())
        quote = " ".join(excerpt.split())
        if len(quote) < 3 or quote not in pages[key]:
            continue
        # Reject partial numbers such as "5 m" inside "15 m" or "1,5 m".
        pattern = r"(?<!\w)" + (r"(?<!\d[.,])" if quote[0].isdigit() else "")
        pattern += re.escape(quote) + (r"(?![.,]\d)" if quote[-1].isdigit() else "") + r"(?!\w)"
        if not re.search(pattern, pages[key]):
            continue
        line = f"«{quote}» [#{doc} p.{page}]"
        if line not in accepted:
            accepted[line] = (doc, page, quote)
    if not accepted:
        return ""
    verified = "\n".join(accepted)
    if check(pid, verified, question)[1]:
        accepted = {line: info for line, info in accepted.items() if not check(pid, line, question)[1]}
    if not accepted:
        return ""
    return _append_context(accepted, raw, accepted.values())


# "listen" in the settings of a backend: all hear the questions and say YES or NO at once, and only those with a YES think and write.
LISTEN = """Here are {n} independent questions.
{list}

For each: do your files hold the answer, a part of it, or a value of the very thing asked about? Look also in mails, tables, drawings and small print. If you are not sure, it is YES: you then look again.
Reply with exactly {n} lines and nothing else, each the number of the question and one word, such as "1: NO" or "1: YES"."""
NOTES = """

Before these lines you may take notes, as short as you can: which pages could hold it, what stands there, which row and column a value belongs to. Then write a line with the one word FACTS, and the {n} lines below it."""


def hear(pid, questions):
    """One agent and the questions of a round: its reply in the form of CALL. With "listen" it first says only YES or NO to each, and gives the facts in a second turn, which most agents never need.
    Nobody waits for the others between the two. What stands before the question is the same in both, so the files are read from the cache."""
    form = lambda t, q: t.format(n=len(q), list="\n".join(f"{n}. {x}" for n, x in enumerate(q, 1)))
    if not BACKEND.get("listen"):
        return call(pid, form(CALL, questions))
    r = call(pid, form(LISTEN, questions))
    if not r["ok"]:
        return r
    first = lines_of(r["text"], len(questions))
    mine = [n for n, (a, _) in first.items() if a != "NO"]
    r["heard"] = {n: a for n, (a, _) in first.items()}
    if not mine:
        return r
    ask = [questions[n - 1] for n in mine]
    TURN.speaks = True
    try:
        a = call(pid, form(CALL, ask) + (NOTES.format(n=len(ask)) if BACKEND.get("thinking") == "disabled" else ""))
    finally:
        TURN.speaks = False
    if a["ok"]:
        got = lines_of(re.split(r"(?m)^\W*FACTS\W*$", a["text"])[-1], len(ask))
        a["raw"], a["text"] = a["text"], "\n".join(f"{n}: {k} | {w}" if k != "NO" else f"{n}: NO" for n, (k, w) in ((n, got[mine.index(n) + 1] if n in mine else ("NO", "")) for n in range(1, len(questions) + 1)))
        a["usage"] = dict(a["usage"], **{k: a["usage"][k] + r["usage"][k] for k in ("prompt", "read", "write", "out")})
    a["sec"], a["cost"], a["heard"] = a["sec"] + r["sec"], a["cost"] + r["cost"], r["heard"]
    return a


def has_facts(text):
    """A reply that goes on to the agent that asked: it names at least one document as its source, and does not say that there is nothing."""
    return bool(re.search(r"#\d+", text)) and not re.match(r"\W*(?:NOT IN PIECE|NO)\b(?!\.)", text)


def lines_of(text, n):
    """{question: (YES/NO/UNCLEAR, words)} of a reply. A line without its number counts by its place, and an answer may go on over the lines that follow. A question without a clear line is
    UNCLEAR and suppressed. Only explicit wide mode retries it."""
    at = list(re.finditer(r"(?m)^[ \t]*(?:[-*#>]+[ \t]*)*(?:(\d+|number|n)[ \t*]*[:.)|-]+)?[ \t*]*(NOT IN PIECE|YES|FOUND|PARTIAL|MAYBE|NO)\b[ \t*]*[|:.-]*[ \t]*", text))
    kind = {"MAYBE": "UNCLEAR", "FOUND": "YES", "PARTIAL": "UNCLEAR", "NOT IN PIECE": "NO"}
    got = [(m[1] or "", kind.get(m[2], m[2]), text[m.end():z.start() if z else len(text)].strip()) for m, z in zip(at, [*at[1:], None])]
    out = {int(k): (a, w) for k, a, w in got if k.isdigit() and int(k) <= n}
    if any(not k.isdigit() for k, _, _ in got):
        out = {i: (a, w) for i, (_, a, w) in enumerate(got[:n], 1)} if len(got) == n else out
    return {i: out.get(i, ("UNCLEAR", "")) for i in range(1, n + 1)}


def free_gb():
    """Memory that programs can still take, in GB; None where it cannot be asked."""
    try:
        if os.name == "nt":
            import ctypes
            m = (ctypes.c_ulonglong * 8)()
            ctypes.cast(m, ctypes.POINTER(ctypes.c_ulong))[0] = 64
            ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(m))
            return min(m[2], m[4]) / 2 ** 30
        return int(re.search(r"MemAvailable:\s+(\d+)", Path("/proc/meminfo").read_text())[1]) / 2 ** 20
    except (OSError, AttributeError, TypeError):
        return None


def at_once(n):
    """How many of n agents work at the same time: all, unless the memory of the computer is too small. Each is a program of its own of about 0.16 GB, and 3 GB stay free for
    everything else. The others start as soon as one has finished. A number as "parallel_call" in config.json decides it by hand."""
    if (limit := BACKEND.get("parallel_call", 0)) or BACKEND["kind"] != "claude-cli":
        return min(n, limit or n)
    free = free_gb()
    return n if free is None else min(n, max(8, int((free - 3) / 0.16)))


def longest_first(ids):
    """The agents that need the longest start first, so that nobody waits at the end for one that started late: by the bytes they send and by how much they wrote last time (measured: 0.25 s for a MB, 4.5 s for 1,000 tokens)."""
    wrote = {x["pid"]: x["out"] for x in sorted(log(72), key=lambda x: x["t"]) if x["tag"] == "ask"}

    def seconds(pid):
        try:
            size = sum(len(b) if isinstance(b, str) else b.stat().st_size for b in (blocks(PIECES / f"{pid}.txt") or ("", []))[1])
        except OSError:
            size = 0
        return size * 0.25e-6 + wrote.get(pid, 200) * 4.5e-3
    return sorted(ids, key=seconds, reverse=True)


def everyone(questions, where="", fresh=False, wide=False, load=False):
    """All agents hear all questions at once. Each decides from its own files whether it has something and, if so, answers in the same
    reply. There is no maybe: an agent gives facts with their source or has nothing. The project manager sees all that came forward."""
    m = read_map()
    ids = participants(m, where)
    if not ids or not allow_load(m, ids, load):
        return
    return broadcast(questions, ids, fresh, wide)


def participants(m, where):
    want = [w.strip() for w in where.split(",") if w.strip()]
    ids = [p["id"] for p in m if not want or any(w in (p["id"], p["id"].split("-")[0]) or len(w) > 3 and w.lower() in top_of(p["docs"][0]["path"]).lower() for w in want)]
    if not ids:
        return print(f"NOT ASKED. No folder is called {where!r}. There are: " + "; ".join(dict.fromkeys(top_of(p["docs"][0]["path"]) for p in m)))
    return ids


def allow_load(m, ids, load):
    target = set(ids)
    cold = [p for p in m if p["id"] in target and time.time() - loaded_at(p["id"]) > BACKEND["cache_minutes"] * 60 - 60]
    prices = [load_price(brain(p["id"])) for p in cold]
    per = None if None in prices else 1
    price = sum(p["est"] * (x or 0) for p, x in zip(cold, prices)) / 1e6
    if cold and (per is None or price > CFG.get("ask_before_loading", 1.0)) and not load:
        cost = f"about ${price:.2f} at list price" if per is not None else f"an amount that is not known ({sum(p['est'] for p in cold) / 1e6:.1f}M tokens; no \"price\" is given for this model in config.json)"
        minutes = math.ceil(sum(p["est"] for p in cold) / BACKEND.get("load_tokens_per_minute", 1800000))
        bill = f"is billed to the account of the API, not to the plan; it takes about {minutes} minutes" if BACKEND["kind"] in UPLOADS_TO else "counts against the limits of the plan"
        return print(f"NOT ASKED. {len(cold)} of these {len(ids)} agents are not loaded ({BACKEND['model']} {BACKEND.get('effort', '')}); loading them costs {cost} and {bill}. "
                     f"Ask the user now, before anything else, whether to load them, and name the price: on their yes repeat {WORDS['load']}. If they do not want to: ask only some folders {WORDS['some']}.")
    return True


def broadcast(questions, ids, fresh, wide):
    start, q = time.time(), [x.strip() for x in questions]
    together = at_once(len(ids))
    # Validate in parallel with the remaining calls, then publish once, in map order.
    came = [([], [], []) for _ in q]  # checked, unconfirmed, unclear
    shown, silent, cost, first_error = [], [], 0.0, ""
    with cf.ThreadPoolExecutor(together) as ex:
        runs = {ex.submit(hear, p, q): p for p in (longest_first(ids) if together < len(ids) else ids)}
        for future in cf.as_completed(runs):
            p, r = runs[future], future.result()
            cost += r["cost"]
            if not r["ok"]:
                silent.append(p)
                if len(silent) == 1:
                    first_error = r["text"][:150]
                continue
            for n, (a, words) in lines_of(r["text"], len(q)).items():
                if a == "NO":
                    continue
                sure, doubt, unclear = came[n-1]
                if a == "UNCLEAR" or not has_facts(words):
                    unclear.append((p, words))
                elif not (facts := evidence(p, words, q[n-1])):
                    doubt.append((p, words))
                else:
                    sure.append((p, facts))
    order = {pid: i for i, pid in enumerate(ids)}
    for groups in came:
        for group in groups:
            group.sort(key=lambda pair: order[pair[0]])
    # An ambiguous first pass must not silently launch programs on every
    # workbook. Named questions still use answer() directly, including Excel.
    good = lambda r: r["ok"] and has_facts(r["text"])
    more = [[] for _ in q]
    if wide:
        follow = [(n, p) for n, (_, doubt, unclear) in enumerate(came) for p, _ in unclear + doubt]
        if follow:
            with cf.ThreadPoolExecutor(min(BACKEND["parallel"], len(follow))) as ex:
                jobs = [(n, p, ex.submit(answer, p, q[n], fresh)) for n, p in follow]
                for n, p, f in jobs:
                    more[n].append((p, f.result()))
    failed = silent + [p for replies in more for p, r in replies if not r["ok"]]
    if failed:
        raise RuntimeError(f"Incomplete search: {len(failed)} failed requests ({', '.join(failed)}). {first_error}")
    for x, (sure, doubt, unclear), again in zip(q, came, more):
        print(f"\n## {x}\n{len(ids)} agents queried, {len(sure) + sum(good(r) for _, r in again)} have sourced facts")
        for p, t in sure:
            shown.append(t)
            print(f"- {p}: {t}")
        for p, r in again:
            cost += r["cost"]
            if good(r):
                shown.append(r["text"])
                show_answer(p, r)
    paths_of("\n".join(shown))
    if not shown:
        print("\nNo verified excerpts.")
    print(f"\n({time.time() - start:.1f}s, ${cost:.4f} at list price, {together} of {len(ids)} agents at the same time" + ("" if together == len(ids) else ": more do not fit in the free memory of this computer") + ")")


def paths_of(text):
    """The documents named in the answers, with their place in the project folder."""
    named = set(re.findall(r"\[#(\d+)", text))
    where = {str(d["doc"]): d["path"] for p in read_map() for d in p["docs"] if str(d["doc"]) in named}
    if where:
        print("\nDocuments, from the project folder:\n" + "\n".join(f"#{k} {where[k]}" for k in sorted(where, key=int)))


def look():
    """Name, size and date of every project file and of the program itself: the same as after the last reading means that nothing has to be read."""
    h = hashlib.md5(keeper().encode())
    for n in ("extract.py", "see.py", "agent_prompt.md", "files_prompt.md"):
        h.update((HERE / n).read_bytes())
    todo = [(extract.ROOT, True)]
    while todo:
        d, top = todo.pop()
        with os.scandir(d) as es:
            for e in sorted(es, key=lambda e: e.name):
                if e.is_dir():
                    if not (top and e.name in CFG["skip_folders"]):
                        todo.append((e.path, False))
                elif not e.name.startswith("~$"):
                    h.update(f"{e.path}|{e.stat().st_size}|{e.stat().st_mtime_ns}\n".encode("utf8", "replace"))
    return h.hexdigest()


def held():
    """The keeper is alive and knows this program."""
    beat = DATA / "hold.txt"
    return not BACKEND["cache_minutes"] or beat.exists() and len(b := beat.read_text().split()) == 2 and b[1] == keeper() and time.time() - float(b[0]) < 400


def ready():
    """Before a question: read new and changed files and start the keeper, if nobody has looked in the last five seconds."""
    import contextlib
    import io
    DATA.mkdir(parents=True, exist_ok=True)
    seen, lock_file = DATA / "checked.txt", DATA / "starting.lock"
    fresh = lambda: seen.exists() and time.time() - seen.stat().st_mtime < 5 and seen.read_text() == keeper()
    while not fresh():
        try:
            os.close(os.open(lock_file, os.O_CREAT | os.O_EXCL))
        except FileExistsError:  # another question is doing it
            try:
                if time.time() - lock_file.stat().st_mtime > 30:  # whoever is at work gives a sign every 5 seconds: this one was stopped halfway
                    lock_file.unlink(missing_ok=True)
                    continue
            except FileNotFoundError:
                continue
            time.sleep(1)
            continue
        over = threading.Event()

        def alive():
            while not over.wait(5):
                try:
                    os.utime(lock_file)
                except OSError:
                    pass
        threading.Thread(target=alive, daemon=True).start()
        try:
            known, now = DATA / "looked.txt", look()
            if known.exists() and known.read_text() == now and held():
                seen.write_text(keeper())
                continue
            known.unlink(missing_ok=True)
            with contextlib.redirect_stdout(io.StringIO()) as said:
                if start():  # a file that could not be read, perhaps because it is open, is tried again at the next question
                    known.write_text(now)
        finally:
            over.set()
            lock_file.unlink(missing_ok=True)
        if "STOP" in said.getvalue():
            sys.exit(said.getvalue())


def loaded_at(pid, seen={}):
    if time.time() - seen.get("t", 0) > 20:
        seen.update(t=time.time(), s=loaded())
    return seen["s"].get(pid, 0)


def show_answer(pid, r):
    if not r["ok"]:
        print(f"\n[{pid}] request failed: {r['text'][:150]}")
    elif r["text"]:
        print(f"\n[{pid}]\n{r['text']}")


def ask(jobs, quiet=False, fresh=False):
    """jobs: 'A01-01,A01-02: question' or 'auto: question'. Several questions to one agent go one after the other when it is cold."""
    ids, work = {p["id"] for p in read_map()}, []
    for j in jobs:
        m = re.match(r"\s*(auto\d*|all|A\d+-\d+(?:\s*,\s*A\d+-\d+)*)\s*:\s*(.+)", j, re.S)
        if not m and re.match(r"\s*A\d", j):
            sys.exit(f"not understood, nothing asked: {j[:80]}")
        target, q = (m[1], m[2]) if m else ("auto", j)
        to = sorted(ids) if target == "all" else [r[0] for r in who(q, int(target[4:] or 3))] if target.startswith("auto") else re.split(r"\s*,\s*", target)
        for t in to:
            if t not in ids:
                sys.exit(f"no piece {t}")
            work.append((t, q))
        if not to:
            print(f"no piece found for: {q}")
    start, res, by = time.time(), [None] * len(work), collections.defaultdict(list)
    for n, (pid, q) in enumerate(work):
        by[pid].append(n)
    with cf.ThreadPoolExecutor(BACKEND["parallel"]) as ex:
        def run(n):
            res[n] = answer(*work[n], fresh)
        s = loaded()
        warm_now = {pid for pid in by if time.time() - s.get(pid, 0) < BACKEND["cache_minutes"] * 60 - 60}
        first = [ns[0] for pid, ns in by.items() if pid not in warm_now]
        later = [n for n in range(len(work)) if n not in first]
        fs = {n: ex.submit(run, n) for n in first}
        rest = [ex.submit(run, n) for n in later if work[n][0] in warm_now]
        for n in later:
            if work[n][0] not in {work[x][0] for x in first}:
                continue
            fs[next(x for x in first if work[x][0] == work[n][0])].result()
            rest.append(ex.submit(run, n))
        for f in [*fs.values(), *rest]:
            f.result()
    if quiet:
        return work, res, time.time() - start
    show_all(work, res, time.time() - start)


def show_all(work, res, sec):
    failed = [p for (p, _), r in zip(work, res) if not r["ok"]]
    if failed:
        raise RuntimeError(f"Incomplete search: {len(failed)} failed requests ({', '.join(failed)}).")
    lastq = None
    for (pid, q), r in zip(work, res):
        if q != lastq:
            print(f"\n## {q}")
            lastq = q
        show_answer(pid, r)
    paths_of("\n".join(r["text"] for r in res if r["ok"]))
    print(f"\n({sum(bool(r['ok'] and r['text']) for r in res)} answers in {sec:.1f}s, ${sum(r['cost'] for r in res):.4f} at list price)")


CONTENTS = ("Write your entry for the project map, so that a manager who has never seen your DATA knows exactly when to ask you. Ignore the answer format for this once: no FOUND, no quotes, no page numbers. Write in Italian. "
            "Line 1: your subject in at most 35 words: the concrete works, systems, products, companies and kinds of data (prices, dates, quantities) you hold; do not name the project. "
            "Then 8 to 14 lines that together cover the DATA from start to end, in its order: the topics, with the specific nouns somebody would search for. Do not repeat file names. No blank lines, no other text.")


def warm(ids):
    m = {p["id"]: p for p in read_map()}
    start, cost = time.time(), 0
    with cf.ThreadPoolExecutor(BACKEND["parallel"]) as ex:
        fs = {ex.submit(call, i, "Reply only: ok" if m[i]["contents"] else CONTENTS, "warm"): i for i in ids}
        for f in cf.as_completed(fs):
            i, r = fs[f], f.result()
            cost += r["cost"]
            if r["ok"]:
                m[i]["tok"] = r["usage"]["prompt"]
                if not m[i]["contents"]:  # written once, then kept for as long as the text of the piece is the same
                    m[i]["contents"] = [l.strip() for l in r["text"].splitlines() if l.strip()]
                    f = DATA / "contents" / f"{m[i]['sha']}.json"
                    f.parent.mkdir(exist_ok=True)
                    f.write_text(json.dumps(m[i]["contents"], ensure_ascii=False), encoding="utf8")
            print(f"  {i} {'warm' if r['ok'] else r['text']} {r['sec']:.1f}s {r['usage'].get('prompt','')} tokens (estimated {m[i]['est']})")
    write_map(list(m.values()))
    print(f"{len(ids)} pieces in {time.time()-start:.1f}s, ${cost:.4f} at list price")


def keeper():
    return hashlib.md5((HERE / "agents.py").read_bytes() + (HERE / "config.json").read_bytes()).hexdigest()


def hold():
    """Keep the whole project in context: every piece is loaded, is read again shortly before its cache ends (a read costs a
    twentieth of a load and starts the hour anew), and is loaded again if it was lost. Runs until stopped or idle for long."""
    if not BACKEND["cache_minutes"]:
        return print(f"{BACKEND['name']} has no cache to keep alive")
    begun, end, code = time.time(), BACKEND["cache_minutes"] * 60, keeper()
    while True:
        try:
            if not (HERE / "agents.py").exists():
                return print("hold: the program is gone, stopped")
            if (DATA / "stop.txt").exists():
                (DATA / "stop.txt").unlink()
                (DATA / "hold.txt").unlink(missing_ok=True)
                return print("hold: the uploaded files were deleted, stopped")
            if keeper() != code:
                return print("hold: agents.py or config.json has changed, the next start begins anew")
            asked = [x["t"] for x in log(CFG["hold_idle_stop_hours"] + 1) if x["tag"] == "ask"]
            if time.time() - max([begun, *asked]) > CFG["hold_idle_stop_hours"] * 3600:
                return print("hold: nobody asked anything for", CFG["hold_idle_stop_hours"], "hours, stopped")
            s = loaded()
            every = CFG.get("keep_loaded", "everything") == "everything"  # "asked": an agent is loaded by its first question and kept from then on
            age = {p["id"]: time.time() - s.get(p["id"], 0) for p in read_map() if every or time.time() - s.get(p["id"], 0) < end}
            (DATA / "hold.txt").write_text(f"{time.time()} {code}")
            due = [p for p, a in age.items() if a > end - 600]
            if due:
                lost, fail = sum(age[p] >= end for p in due), []
                with cf.ThreadPoolExecutor(BACKEND["parallel"]) as ex:
                    for r in (rs := list(ex.map(lambda p: call(p, "Reply only: ok", "hold"), due))):
                        if not r["ok"]:
                            fail.append(r["text"])
                print(time.strftime("%H:%M"), f"{len(age)} pieces: {len(due)-lost} kept alive, {lost} loaded, {len(fail)} failed, ${sum(r['cost'] for r in rs):.3f}" + (f" - {fail[0]}" if fail else ""), flush=True)
                if fail:
                    time.sleep(300)
        except (OSError, StopIteration, ValueError, KeyError) as e:  # the pieces are being built anew at this moment: next round
            print(time.strftime("%H:%M"), "waiting:", repr(e)[:120], flush=True)
        time.sleep(30)


def original(x):
    """A copy of the original of a document (also of one that came in a mail or a zip), for what only the file itself can give."""
    docs = json.loads((DATA / "docs.json").read_text(encoding="utf8"))
    hits = [d for d in docs if str(d["id"]) == x.lstrip("#")] or [d for d in docs if x.lower() in d["path"].lower()]
    if len(hits) != 1:
        return print(f"{x}: {len(hits)} documents, name one by its number:\n" + "\n".join(f"  #{d['id']} {d['path']}" for d in hits[:20]))
    d = hits[0]
    f = copy(d)
    print(f"#{d['id']} {d['path']}\ncopy: {f}")
    if f.suffix.lower() in (".xlsx", ".xlsm", ".xls"):
        import pandas
        for name, t in pandas.read_excel(f, sheet_name=None, header=None).items():
            rows = [(n, [str(v)[:28] for v in r if str(v) != "nan"]) for n, r in enumerate(t.values.tolist()[:40], 1)]
            print(f"  sheet {name!r}: {t.shape[0]} rows, {t.shape[1]} columns; first rows: " + " / ".join(f"r{n} {' | '.join(v[:12])}" for n, v in rows if len(v) > 2)[:500])


def start():
    """Everything a session needs, in one step: new and changed files are read, the pieces and the map follow, the agents are kept loaded."""
    f = DATA / "docs.json"
    state = lambda: hashlib.md5((f.read_bytes() if f.exists() else b"") + b"".join((HERE / n).read_bytes() for n in ("config.json", "agent_prompt.md", "files_prompt.md", "agents.py", "see.py"))).hexdigest()
    r = subprocess.run([sys.executable, str(HERE / "extract.py"), "--jobs", "10"], capture_output=True, text=True, encoding="utf8", errors="replace", env={**os.environ, "PYTHONIOENCODING": "utf8"})
    if r.returncode:
        return print("STOP, tell the user: the project files could not be read.\n" + r.stderr[-800:])
    if not (docs := json.loads(f.read_text(encoding="utf8"))) or (failed := sum("no text reader" not in d["error"] and "no text in" not in d["error"] for d in docs if d["error"])) > 0.05 * len(docs):
        return print("STOP, tell the user: most project files could not be read; the map was left as it was.\n" + r.stdout[-800:])
    mark = DATA / "built.txt"
    if not (HERE / "OVERVIEW.md").exists() or not mark.exists() or mark.read_text() != state():
        build(CFG.get("only", ""))
        mark.write_text(state())
    if not held():
        (DATA / "stop.txt").unlink(missing_ok=True)
        with open(DATA / "hold.log", "a") as log_file:
            subprocess.Popen([sys.executable, "-X", "utf8", str(HERE / "agents.py"), "hold"], cwd=HERE, stdin=subprocess.DEVNULL, stdout=log_file, stderr=log_file, creationflags=0x08000200 if os.name == "nt" else 0, start_new_session=os.name != "nt")
    (DATA / "checked.txt").write_text(keeper())
    m = read_map()
    print(f"The whole project is ready as your context: {len({d['doc'] for p in m for d in p['docs']})} documents in {len(m)} agents, ~{sum(p['est'] for p in m)/1e6:.1f}M tokens. Ask them with: {WORDS['one'].replace('A..-..: ', '')}")
    return ", 0 failed," in r.stdout


def verify():
    """Proof that nothing is lost: every line of every source text is in the context of an agent."""
    have, where = collections.defaultdict(str), collections.defaultdict(set)
    for p in read_map():
        for (d, page), t in by_page(p["id"]).items():
            have[d, page] += flat(t)
            where[d].add(page)
    if ORIGINALS:  # every file is attached somewhere, and of a PDF every page
        import fitz
        fitz.TOOLS.mupdf_display_errors(False)
        got, kinds, docs, bad = collections.defaultdict(set), collections.Counter(), json.loads((DATA / "docs.json").read_text(encoding="utf8")), []
        for p in read_map():
            for x in json.loads((PIECES / f"{p['id']}.json").read_text(encoding="utf8")):
                got[x["id"]] |= set(range(x["a"], x["z"] + 1)) if x["kind"] == "pdf" else {x["kind"]}
        for d in docs:
            g = got.get(d["id"], set())
            kinds["pdf" if g and isinstance(next(iter(g)), int) else next(iter(g), "MISSING")] += 1
            if g and isinstance(next(iter(g)), int):
                with fitz.open(see.file(d["path"], d["sha"])) as f:
                    kinds["pdf pages"] += len(f)
                    if g != set(range(1, len(f) + 1)):
                        bad.append(d["path"])
            elif not g:
                bad.append(d["path"])
        held, lost, n = set(), [], 0  # every cell of every spreadsheet stands in the context of an agent
        sheets = [(p["id"], x) for p in read_map() for x in json.loads((PIECES / f"{p['id']}.json").read_text(encoding="utf8")) if x["kind"] == "sheet"]
        cell = lambda l: [c for c in HALVES.split(re.sub(r"^r\d+: ", "", l)) if c.strip(" |§")]
        for _, x in sheets:
            for t in x["text"].values():
                for l in t.splitlines():
                    held.update(cell(l))
        for i in {x["id"] for _, x in sheets}:
            d = next(d for d in docs if d["id"] == i)
            for page, t in json.loads((DATA / "text" / f"{d['sha']}.json").read_text(encoding="utf8"))["pages"]:
                for l in tidy(t).splitlines():
                    for c in cell(l):
                        n += 1
                        if c not in held:
                            lost.append(f"#{i} p.{page}: {c[:80]}")
        print(f"spreadsheets: {n} cells checked, {len(lost)} missing", *lost[:5], sep="\n")
        print(f"{len(docs)} documents, {len(bad)} not or not completely assigned. {dict(kinds)}")
        return print("\n".join(bad[:15]))
    lines = lost = newer = 0
    built = (DATA / "words.sqlite").stat().st_mtime
    held = {str(d["doc"]) for p in read_map() for d in p["docs"]}
    show, all_docs = [], json.loads((DATA / "docs.json").read_text(encoding="utf8"))
    for d in all_docs:
        i = str(d["id"])
        if d["error"] or i not in held:
            continue
        if (DATA / "text" / f"{d['sha']}.json").stat().st_mtime > built:
            newer += 1
            continue
        whole = None
        for page, t in json.loads((DATA / "text" / f"{d['sha']}.json").read_text(encoding="utf8"))["pages"]:
            if m := re.search(rf"\bp\.{re.escape(page)} looks exactly like #(\d+) p\.(\w+)", raw_page(i, "0")):
                assert m[2] in where[m[1]], m[0]
                continue  # the same pixels are held under the other number
            mine = have[i, page]
            if m := re.search(rf"\bp\.{re.escape(page)} says the same as #(\d+) p\.(\w+)", raw_page(i, "0")):
                mine = have[m[1], m[2]]
            if "sametextas" in mine:  # said once, in the document it points to
                mine += "".join(have[a, q] for a in dict.fromkeys(re.findall(r"\(same text as #(\d+) p\.", raw_page(i, page))) for q in where[a])
            for l in tidy(t).splitlines():
                f = flat(l)
                lines += 1
                if f and f not in mine:
                    whole = whole or "".join(have[i, q] for q in where[i])
                    if f not in whole:
                        lost += 1
                        show.append(f"#{i} p.{page}: {l[:90]}")
    print(f"{len(held)} of {len(all_docs)} documents are assigned; {lines} source lines checked, {lost} missing" + (f"; {newer} documents were read again since the build and are not checked: build again" if newer else ""))
    print("\n".join(show[:15]))
    print(collections.Counter(x.split(":")[0].split(" p.")[0] for x in show).most_common(12))


def raw_page(doc, page):
    global RAW
    if "RAW" not in globals():
        RAW = collections.defaultdict(str)
        for p in read_map():
            for k, t in by_page(p["id"]).items():
                RAW[k] += t
    return RAW[doc, page]


def status():
    m, s = read_map(), loaded()
    w = [p for p in m if time.time() - s.get(p["id"], 0) < BACKEND["cache_minutes"] * 60 - 60]
    print(f"{len(m)} pieces, ~{sum(p.get('tok', p['est']) for p in m)/1e6:.2f}M tokens; warm now: {len(w)}")
    for p in w[:40]:
        print(f"  {p['id']} cache ends in {BACKEND["cache_minutes"] - (time.time() - s[p['id']])/60:.0f} min")
    rows = log()
    for tag in ("warm", "ask", "hold"):
        r = [x for x in rows if x["tag"] == tag]
        if r:
            print(f"  {tag}: {len(r)} calls, {sum(x['sec'] for x in r)/len(r):.1f}s mean, ${sum(x['cost'] for x in r):.4f}")


def questions(jobs, where="", fresh=False, wide=False, load=False):
    """Questions to all and to single agents in one go: those to single agents run beside the round."""
    ready_to_send()  # without a key nothing is asked, and no price is named
    named = [j for j in jobs if re.match(r"\s*A\d+-\d+\s*[:,]", j)]
    if len(named) == len(jobs):
        return ask(named, fresh=fresh)
    with cf.ThreadPoolExecutor(1) as ex:
        alone = ex.submit(ask, named, True, fresh) if named else None
        everyone([re.sub(r"^\s*(auto\d*|all)\s*:", "", j) for j in jobs if j not in named], where, fresh, wide, load)
        if alone:
            show_all(*alone.result())


def load_all(yes):
    """Load what is not loaded, before the work, instead of with the first question."""
    cold = [p for p in read_map() if time.time() - loaded_at(p["id"]) > BACKEND["cache_minutes"] * 60 - 60]
    size = sum(p["est"] for p in cold)
    if cold:
        ready_to_send()
    if cold and not yes:
        price = sum(p["est"] * (load_price(brain(p["id"])) or 0) for p in cold) / 1e6
        return print(f"{len(cold)} agents are not loaded, {size / 1e6:.1f}M tokens: about ${price:.2f} at list price with {BACKEND['name']}, " + ("billed to the account of the API" if BACKEND["kind"] != "claude-cli" else "counted against the limits of the plan") + ". To do it: python agents.py load --load")
    start, cost, bad = time.time(), 0, []
    with cf.ThreadPoolExecutor(max(1, at_once(len(cold)))) as ex:
        for n, f in enumerate(cf.as_completed([ex.submit(call, p["id"], "Reply only: ok", "hold") for p in cold]), 1):
            r = f.result()
            cost += r["cost"]
            bad += [] if r["ok"] else [r]
            if n % 10 == 0 or n == len(cold):
                print(f"{n} of {len(cold)}, {time.time() - start:.0f}s, ${cost:.2f}" + (f", {len(bad)} failed: {bad[0]['text'][:200]}" if bad else ""), flush=True)
            if len(bad) > 5 and len(bad) == n:
                ex.shutdown(cancel_futures=True)
                return print("stopped: nothing can be loaded")
    print("all agents are loaded" if not bad else "run it again for those that failed")


def connect(folder):
    """A folder of its own for the agent that works with this tool: the tool is connected there, and neither the project folder nor the data of this program can be opened from it."""
    f = Path(folder).expanduser().resolve()
    if extract.ROOT == f or extract.ROOT in f.parents or HERE == f or HERE in f.parents:
        return print("NOT MADE. Choose a folder outside the project and outside this program.")
    there = lambda p: "//" + (p.drive[0].lower() + p.as_posix()[2:] if p.drive else p.as_posix().lstrip("/")) + "/**"
    new = {".mcp.json": {"mcpServers": {"extended-context": {"command": sys.executable, "args": ["-X", "utf8", str(HERE / "server.py")]}}},
           ".claude/settings.json": {"enabledMcpjsonServers": ["extended-context"], "permissions": {"allow": ["mcp__extended-context"], "deny": ["Bash", "PowerShell"] + [f"{t}({there(p)})" for p in (extract.ROOT, HERE, DATA.resolve()) for t in ("Read", "Edit")]}}}
    for name, x in new.items():
        if (f / name).exists() and json.loads((f / name).read_text(encoding="utf8")) != x:
            return print(f"NOT MADE. {f / name} exists already and says something else.")
    for name, x in new.items():
        (f / name).parent.mkdir(parents=True, exist_ok=True)
        (f / name).write_text(json.dumps(x, ensure_ascii=False, indent=2), encoding="utf8")
    print(f"Open this folder with the agent: {f}\nIt has the tool \"extended-context\", and cannot open {extract.ROOT}\n\nTo connect the tool to all your chats of Claude Code instead:\n"
          f'claude mcp add extended-context -s user -- "{sys.executable}" -X utf8 "{HERE / "server.py"}"')


def main():
    sys.stdout.reconfigure(encoding="utf8")
    a = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    a.add_argument("cmd", choices=["start", "file", "build", "warm", "ask", "who", "show", "hold", "verify", "status", "delete-uploads", "setup", "connect", "load"])
    a.add_argument("args", nargs="*")
    a.add_argument("--only", default="", help="regular expression of the paths to hold; without it the \"only\" of config.json; \".\" = everything")
    a.add_argument("--fresh", action="store_true", help="ask again instead of giving the recorded answer")
    a.add_argument("--wide", action="store_true", help="also ask again those whose figures the script did not find, when others have checked answers")
    a.add_argument("--in", dest="where", default="", help="only these folders or agents: 17 Site, A12, A17-03")
    a.add_argument("--load", action="store_true", help="the user agreed to load the agents that are not loaded")
    o = a.parse_intermixed_args()
    if o.cmd in ("ask", "who", "file", "show"):
        ready()
    if o.cmd == "setup":  # done by extract.py when it was imported
        print(f"This copy holds {extract.ROOT}. Next: python agents.py start")
    elif o.cmd == "connect":
        connect(o.args[0])
    elif o.cmd == "load":
        ready()
        load_all(o.load)
    elif o.cmd == "build":
        build(o.only or CFG.get("only", ""))
    elif o.cmd == "warm":
        warm([p["id"] for p in read_map()] if o.args == ["all"] else re.split(r"[,\s]+", " ".join(o.args)))
    elif o.cmd == "ask":
        jobs = o.args or [l for l in sys.stdin.read().splitlines() if l.strip()]
        questions(jobs, o.where, o.fresh, o.wide, o.load)
    elif o.cmd == "who":
        for q in o.args:
            print("; ".join(f"{p} ({where})" for p, _, where in who(*(lambda a, _, w: (a, 12, w))(*q.partition("||")))) or f"{q}: no agent has these words")
    elif o.cmd == "file":
        for x in o.args:
            original(x)
    elif o.cmd == "show":
        show(o.args[0])
    else:
        {"start": start, "hold": hold, "verify": verify, "status": status, "delete-uploads": delete_uploads}[o.cmd]()


if __name__ == "__main__":
    try:
        main()
    except RuntimeError as x:
        sys.exit(f"NOT DONE. {x}")
