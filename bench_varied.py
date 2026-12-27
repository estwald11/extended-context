"""Known answers on very different documents.   python bench_varied.py 3   (load their agents first)"""
import json, re, statistics as st, sys
sys.stdout.reconfigure(encoding='utf8')
import agents as A
Q=json.load(open('bench_varied.json',encoding='utf8'));N=int(sys.argv[1]) if len(sys.argv)>1 else 1;m=A.read_map()
def holders(i): return [p['id'] for p in m if any(str(d['doc'])==str(i) for d in p['docs'])]
jobs=[];meta=[];r1=r3=0
for q in Q:
    h=holders(q['doc']);t=[x[0] for x in A.who(q['q'],3)];r1+=t[:1]!=[] and t[0] in h;r3+=bool(set(t)&set(h))
    if not set(t[:1])&set(h): print('routing',q['id'],'holds',h,'search gave',A.who(q['q'],3))
    # the holder of the page: images of a pdf and its text can be with two agents; ask those the search names, else all holders
    to=[x for x in t if x in h] or h
    if q.get('all_holders'): to=h
    if q.get('first_holder'): to=h[:1]
    for _ in range(N):
        for x in to: jobs.append(f"{x}: {q['q']}");meta.append((q,x))
w,res,t=A.ask(jobs,quiet=True,fresh=True);S={}
for (q,x),r in zip(meta,res): S.setdefault((q['id'],x),[]).append((q,r))
norm=lambda s:re.sub(r"(?<=\d)[´'’., ](?=\d{3}\b)","",s.lower())
def good(q,r):
    if q.get('absent'): return bool(re.match(r'\W*(not in piece|partial)',r['text'].lower())) or bool(re.search(r"\bnon (c'è|si vede|si vedono|è (visibile|indicat|riportat|present)|compare|visibil)|nessun",r['text'].lower()))
    return all(re.search(x,norm(r['text'])) for x in q['want'])
ok=n=0
for (i,x),v in S.items():
    g=[good(q,r) for q,r in v];ok+=sum(g);n+=len(g)
    print(f"{i:22}{x}  {sum(g)}/{len(g)}  {st.median(r['sec'] for _,r in v):.1f}s  flagged {sum(bool(r.get('bad')) for _,r in v)} unsure {sum(bool(r.get('unsure')) for _,r in v)}")
    for (q,r),k in list(zip(v,g)):
        if not k: print('      ✗',r['text'][:330].replace('\n',' / '));break
print(f"{ok}/{n}; routing first {r1}, top 3 {r3} of {len(Q)}; {t:.0f}s; ${sum(r['cost'] for r in res):.3f}; failed {sum(not r['ok'] for r in res)}")
