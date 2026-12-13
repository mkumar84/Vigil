import json, copy, sys
from pathlib import Path
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from vigil.simulator import load
from vigil.features import build_all
from vigil.rules import RulePack
from vigil.scorer import score
data = Path(__file__).resolve().parents[1] / 'data'
claims, docs, truth, gold = load(data)
F = build_all(claims, docs)
final = json.load(open(Path(__file__).resolve().parents[1] / 'runs' / 'replay.json'))['packs'][-1]
def pack_from(d):
    return RulePack.from_dict(d) if hasattr(RulePack,'from_dict') else RulePack(**{k:d[k] for k in ('version','rules')})
splits = {s: [g['claim_id'] for g in gold if g['split']==s] for s in ('dev','sealed')}
allc = [c['claim_id'] for c in claims]
def ev(d, ids):
    p = pack_from(d); tp=fp=fn=0; dec=decf=0; kinds={}; fired_fp={}
    for cid in ids:
        f, e = F[cid]; r = score(f, e, p); y = truth[cid]['is_fraud']; ref = r['refer']
        if y and ref: tp+=1
        elif ref: fp+=1
        elif y: fn+=1
        if truth[cid]['is_decoy']:
            dec+=1; decf+=int(ref)
            k = truth[cid].get('decoy_kind') or truth[cid].get('decoy') or truth[cid].get('pattern')
            kinds.setdefault(k,[0,0]); kinds[k][0]+=1; kinds[k][1]+=int(ref)
    return dict(prec=round(tp/(tp+fp),3) if tp+fp else 0, rec=round(tp/(tp+fn),3) if tp+fn else 0, tp=tp, fp=fp, fn=fn,
                decoys=f"{decf}/{dec}", by_kind=kinds)
def variant(fn):
    d = copy.deepcopy(final); fn(d['rules']); return d
R = lambda rules, i: next(r for r in rules if r['id']==i)
opts = {
 'A keep v9': variant(lambda rs: None),
 'B retire R-002': variant(lambda rs: rs.remove(R(rs,'R-002'))),
 'C R-002 weight 0.3 (needs a 2nd signal)': variant(lambda rs: R(rs,'R-002').update(weight=0.3)),
 'D R-002 volume >= 3.0': variant(lambda rs: R(rs,'R-002')['when']['all'][0].update(value=3.0)),
}
for k,d in opts.items():
    print(k); [print('  ',s, ev(d, ids)) for s,ids in (('dev',splits['dev']),('sealed',splits['sealed']),('all 3000',allc))]
print('---- lost fraud if R-002 retired')
A=pack_from(opts['A keep v9']); B=pack_from(opts['B retire R-002'])
for cid in allc:
    if truth[cid]['is_fraud'] and score(*F[cid],A)['refer'] and not score(*F[cid],B)['refer']:
        r=score(*F[cid],A); split=next((g['split'] for g in gold if g['claim_id']==cid),'-')
        print(cid, truth[cid]['pattern'], 'day', next(c['day'] for c in claims if c['claim_id']==cid), split, [f['rule_id'] for f in r['fired']])
