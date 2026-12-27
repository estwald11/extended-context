"""Which model for the subagents: the same questions with known answers to each, through the real prompt of a round.
   python bench_models.py ember-minimal ember-low ember-high            names of "backends" in config.json; says the price and asks nothing
   python bench_models.py ember-minimal ember-low ember-high --go       does it          [--only regex] [--show]
The questions are in bench_models.json in the data folder: [{"id", "kind", "doc", "pages", "q", "want": [regex], "absent": regex}]. Each goes to the agents that hold the page and to three that do not."""
import argparse, collections, concurrent.futures as cf, json, os, re, statistics as st, subprocess, sys, time

sys.stdout.reconfigure(encoding="utf8")
o = argparse.ArgumentParser()
o.add_argument("models", nargs="+"); o.add_argument("--go", action="store_true"); o.add_argument("--only", default=""); o.add_argument("--show", action="store_true"); o.add_argument("--one", action="store_true")
o = o.parse_args()
if o.one:
    os.environ["PIECE_BACKEND"] = o.models[0]
import agents as A

Q = [q for q in json.loads((A.DATA / "bench_models.json").read_text(encoding="utf8")) if re.search(o.only, q["id"])]
M = A.read_map()
OUT = A.DATA / "bench_models"


def holders(q):
    """The agents that hold a page asked about; for something that is nowhere all agents of that document."""
    inside = lambda d: not q.get("pages") or not d["p1"].isdigit() or any(int(d["p1"]) <= p <= int(d["p2"]) for p in q["pages"])
    return [p["id"] for p in M if any(d["doc"] == q["doc"] and inside(d) for d in p["docs"])]


USED = sorted({h for q in Q for h in holders(q)})
narrow = lambda s: re.sub(r"(?<=\d)[´'’.](?=\d{3}\b)", "", s.lower().replace("×", "x").replace("*", "x")).replace(" ", "")
plain = lambda s: re.sub(r"(?<=\d)[´'’., ](?=\d{3}\b)", "", s.lower())


def others(n, own):
    free = [p for p in USED if p not in own]
    return [free[(n * 3 + k) % len(free)] for k in range(min(3, len(free)))]


def one(name):
    A.ready_to_send()
    est = {p["id"]: p["est"] for p in M}
    print(f"{A.BACKEND['name']}: loading {len(USED)} agents", flush=True)
    start = time.time()
    with cf.ThreadPoolExecutor(len(USED)) as ex:
        first = list(ex.map(lambda p: A.call(p, "Reply only: ok", "warm"), USED))
    if bad := [r for r in first if not r["ok"]]:
        sys.exit(f"{len(bad)} agents could not be loaded: {bad[0]['text']}")
    load = dict(sec=time.time() - start, cost=sum(r["cost"] for r in first), tokens=sum(r["usage"]["prompt"] for r in first), guess=sum(est[p] for p in USED))
    rows, limits = [], []
    for n, q in enumerate(Q):
        own = holders(q)
        ask = own + (others(n, own) if not q.get("absent") else [])
        with cf.ThreadPoolExecutor(len(ask)) as ex:
            res = list(ex.map(lambda p: A.hear(p, [q["q"]]), ask))
        facts, flagged, lost = [], 0, []
        for p, r in zip(ask, res):
            a, words = A.lines_of(r["text"], 1)[1] if r["ok"] else ("ERROR", r["text"])
            if a in ("YES", "UNCLEAR") and A.has_facts(words or r["text"]):
                facts.append((p, words or r["text"]))
                flagged += bool(A.check(p, words, q["q"])[1])
            elif p in own:
                lost.append(f"{p} {a}" + (" when it was to give facts" if r.get("heard", {}).get(1, "NO") != "NO" else ""))
        said = "\n".join(w for _, w in facts)
        right = not re.search(q["absent"], said) if q.get("absent") else all(re.search(narrow(x) if "\\" not in x else x, narrow(said)) or re.search(x, plain(said)) for x in q["want"])
        rows.append(dict(id=q["id"], kind=q["kind"], right=bool(right), lost=lost if not q.get("absent") else [], flagged=flagged, extra=sum(p not in own for p, _ in facts), errors=sum(not r["ok"] for r in res), sec=[r["sec"] for r in res], spoke=[r["heard"][1] != "NO" for r in res if "heard" in r],
                         out=[r["usage"].get("out", 0) for r in res], prompt=sum(r["usage"].get("prompt", 0) for r in res), read=sum(r["usage"].get("read", 0) for r in res), cost=sum(r["cost"] for r in res), said=facts, all=[(p, r["text"]) for p, r in zip(ask, res)]))
        if o.show or not right:
            print(f"\n--- {q['id']} {'ok' if right else 'MISSED'}\n" + "\n".join(f"{p}: {r['text'][:500]}" for p, r in zip(ask, res) if p in own or r["text"][:40].upper().count("YES")), flush=True)
    start = time.time()  # everybody at the same instant, as in a round
    with cf.ThreadPoolExecutor(len(USED)) as ex:
        burst = list(ex.map(lambda p: A.hear(p, [Q[0]["q"]]), USED))
    left = [x for x in A.API.get("left", []) if x[1]]
    OUT.mkdir(exist_ok=True)
    (OUT / f"{name}.json").write_text(json.dumps(dict(name=A.BACKEND["name"], when=time.strftime("%Y-%m-%d %H:%M"), load=load, rows=rows, burst=dict(sec=time.time() - start, all=[r["sec"] for r in burst], read=sum(r["usage"].get("read", 0) for r in burst), prompt=sum(r["usage"].get("prompt", 0) for r in burst)),
                                                      thought=list(A.API.get("thought", {}).values()), busy=A.API.get("busy", 0), busy_words=A.API.get("busy_words", ""), left=left), ensure_ascii=False, indent=1), encoding="utf8")


def table(names):
    all_ = [(n, json.loads((OUT / f"{n}.json").read_text(encoding="utf8"))) for n in names if (OUT / f"{n}.json").exists()]
    kinds = list(dict.fromkeys(q["kind"] for q in Q))
    show = lambda t, f: print(f"{t:34}" + "".join(f"{f(d):>18}" for _, d in all_))
    print("\n" + " " * 34 + "".join(f"{n:>18}" for n, _ in all_))
    show("right", lambda d: f"{sum(r['right'] for r in d['rows'])}/{len(d['rows'])}")
    for k in kinds:
        show("  " + k, lambda d: f"{sum(r['right'] for r in d['rows'] if r['kind'] == k)}/{sum(r['kind'] == k for r in d['rows'])}")
    show("holder said NO", lambda d: sum(bool(r["lost"]) for r in d["rows"]))
    show("  of these already while listening", lambda d: sum(any("facts" not in x for x in r["lost"]) for r in d["rows"]))
    show("said YES while listening", lambda d: f"{sum(sum(r.get('spoke', [])) for r in d['rows'])}/{sum(len(r.get('spoke', [])) for r in d['rows'])}")
    show("figures the script did not find", lambda d: sum(r["flagged"] for r in d["rows"]))
    show("facts from agents without the page", lambda d: sum(r["extra"] for r in d["rows"]))
    show("errors", lambda d: sum(r["errors"] for r in d["rows"]))
    show("seconds of a reply, median", lambda d: f"{st.median(s for r in d['rows'] for s in r['sec']):.1f}")
    show("  the slowest", lambda d: f"{max(s for r in d['rows'] for s in r['sec']):.1f}")
    show("all at the same instant, s", lambda d: f"{d['burst']['sec']:.1f}")
    show("tokens written, mean", lambda d: f"{st.mean(x for r in d['rows'] for x in r['out']):.0f}")
    show("from the cache", lambda d: f"{sum(r['read'] for r in d['rows']) / max(1, sum(r['prompt'] for r in d['rows'])):.0%}")
    whole = sum(p["est"] for p in M)
    def round_(d):  # this many agents, their tokens, the share that came from the cache here
        n, p = sum(len(r["out"]) for r in d["rows"]), sum(r["prompt"] for r in d["rows"])
        return sum(r["cost"] for r in d["rows"]) / n * len(M) * (whole / len(M)) / (p / n) * d["load"]["tokens"] / d["load"]["guess"]
    show("whole project: load $", lambda d: f"{d['load']['cost'] * whole / d['load']['guess']:.2f}")
    show("whole project: a round $", lambda d: f"{round_(d):.2f}")
    show("spent here $", lambda d: f"{d['load']['cost'] + sum(r['cost'] for r in d['rows']):.2f}")
    show("told to wait (429)", lambda d: d["busy"])
    for n, d in all_:
        if d["busy_words"]:
            print(f"{n} was told to wait: {d['busy_words']}")
        seen = [(int(b), int(c)) for _, b, c in d["left"] if str(b).isdigit() and str(c).isdigit()]
        if seen:
            print(f"{n}: limit {seen[-1][0]:,} tokens a minute, fewest left {min(c for _, c in seen):,}")
    missed = collections.defaultdict(list)
    for n, d in all_:
        for r in d["rows"]:
            if not r["right"]:
                missed[r["id"]].append(n)
    for k, v in missed.items():
        print(f"missed {k}: {', '.join(v)}")


if o.one:
    one(o.models[0])
elif not o.go:
    for n in o.models:
        b = A.CFG["backends"][n]
        p = b.get("price") or ([100 * A.list_price(b["model"], *x) for x in ((0, 0, 1e4, 0), (0, 1e4, 0, 0), (0, 0, 0, 1e4))] if b["kind"] in A.CLAUDE else [0, 0, 0])
        size = sum(x["est"] for x in M if x["id"] in USED)
        calls = (sum(len(holders(q)) + (0 if q.get("absent") else 3) for q in Q) + len(USED)) * (2 if b.get("listen") else 1)
        print(f"{n}: {len(Q)} questions, {len(USED)} agents ({size / 1e6:.1f}M tokens), {calls} requests: about ${size * p[0] / 1e6 + calls * (size / len(USED) * p[1] + (750 if b.get("listen") else 1500) * p[2]) / 1e6:.2f}; if nothing came from the cache ${(calls + len(USED)) * size / len(USED) * p[0] / 1e6:.2f}")
    print("Nothing was asked. To do it: --go")
else:
    for n in o.models:  # one after the other: they share the limit for a minute
        if subprocess.run([sys.executable, __file__, n, "--one", "--only", o.only, *(["--show"] if o.show else [])]).returncode:
            sys.exit(1)
    table(o.models)
