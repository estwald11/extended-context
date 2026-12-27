"""Measure precision, time and cost on questions with known answers.   python bench.py [--only regex] [--runs 3] [--show]   (another model: PIECE_BACKEND=name)"""
import argparse, json, re, statistics as st, sys
import agents as A

sys.stdout.reconfigure(encoding="utf8")
a = argparse.ArgumentParser()
a.add_argument("--only", default=""); a.add_argument("--runs", type=int, default=1); a.add_argument("--show", action="store_true")
o = a.parse_args()
Q = [q for q in json.loads((A.HERE / "bench.json").read_text(encoding="utf8")) if re.search(o.only, q["id"])]
m = A.read_map()


def holder(page):
    return next(p["id"] for p in m for d in p["docs"] if A.CFG["bench_document"] in d["path"] and int(d["p1"]) <= page <= int(d["p2"]))


norm = lambda s: re.sub(r"(?<=\d)[´'’.](?=\d{3}\b)", "", s.lower().replace("×", "x").replace("*", "x")).replace(" ", "")
jobs, meta, first, second = [], [], 0, 0
for q in Q:
    gold = [holder(p) for p in q["pages"]] if q["pages"] else sorted(p["id"] for p in m if any(A.CFG["bench_document"] in d["path"] for d in p["docs"]))[:2]
    if q["pages"]:
        r = [x[0] for x in A.who(q["q"], 3)]
        first += r[0] == gold[0]
        second += set(gold) <= set(r[:3])
        if not set(gold) <= set(r[:3]):
            print("routing miss", q["id"], gold, A.who(q["q"], 4))
    for _ in range(o.runs):
        for g in dict.fromkeys(gold):
            jobs.append(f"{g}: {q['q']}"); meta.append((q, g))
work, res, wall = A.ask(jobs, quiet=True, fresh=True)
ok = quotes = wrong = 0
score = {}
for (q, g), r in zip(meta, res):
    t = norm(r["text"])
    good, bad = (r["good"], r["bad"]) if r["ok"] else (0, [])
    quotes += good; wrong += len(bad)
    if q.get("absent"):
        hit = r["ok"] and re.match(r"\W*(not in piece|partial.*\bnon\b)", r["text"].lower(), re.S)  # it may name the nearest thing it has
    else:
        hit = all(re.search(norm(x) if "\\" not in x else x, t) for x in (q["want"] if isinstance(q["want"], list) else q["want"][str(q["pages"][list(dict.fromkeys(map(holder, q["pages"]))).index(g)])]))
    score.setdefault(q["id"], []).append(bool(hit))
    if not hit or bad or o.show:
        print(f"\n--- {q['id']} {g} {'ok' if hit else 'MISS'} {r['sec']:.1f}s\n{r['text'][:1500]}" + "".join("\n  CHECK FAILED " + b for b in bad))
secs = [r["sec"] for r in res]
n = sum(map(len, score.values()))
u = [r["usage"] for r in res if r["usage"]]
print(f"\n{A.BACKEND['name']}: {sum(map(sum, score.values()))}/{n} right; quotes and figures {quotes} found, {wrong} not; routing first {first}, in top 3 {second} of {sum(bool(q['pages']) for q in Q)}")
print(f"time {st.median(secs):.1f}s median, {max(secs):.1f}s max, {wall:.1f}s for all {len(res)} in parallel; output {st.mean(x['out'] for x in u):.0f} tokens mean; cached {sum(x['read'] for x in u)/sum(x['prompt'] for x in u):.0%}; ${sum(r['cost'] for r in res):.4f}, ${sum(r['cost'] for r in res)/len(res):.5f} each")
