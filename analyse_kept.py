#!/usr/bin/env python3
"""Tasks proven by the kept configuration of the segmented method and by the two baselines.

The kept configuration is ``--block auto --static-merges probe --refine-share
auto``. It differs from the runs without the probe only in Gripper and from
the runs without the refinement only in Blocks World, so the table is put
together from these runs in segmented-output/: auto-* and probe-* (all
domains), rq-* and fin-blocks-* (Blocks World), fin-gripper-* (Gripper), and
paper-scale* (the baselines and the segmented method of the overnight run).
It also checks that no two methods disagree on an optimal cost.
"""
import json,glob,collections,sys
END_TO_END='--end-to-end' in sys.argv  # read one run of all the options together
TAG=next((a.split('=')[1] for a in sys.argv if a.startswith('--tag=')),'kept')  # rest: with the time left reused
def recs(tag):
    return {(r['domain'],r['task']):r for r in json.load(open('segmented-output/%s.json'%tag))['records'] if not r.get('error')}
tot=collections.defaultdict(collections.Counter); per=collections.defaultdict(collections.Counter); flags=collections.Counter()
for L in ('0.3','0.5','1.0'):
    for S in ('0','1'):
        base=recs('probe-o%s-s1'%L) if (S=='1' and L!='1.0') else recs('auto-o%s-s%s'%(L,S))
        new=dict(base)
        blocks=recs(('rq-o%s-s%s' if L!='1.0' else 'fin-blocks-o%s-s%s')%(L,S))
        new.update(blocks)
        if not (S=='1' and L!='1.0'): new.update(recs('fin-gripper-o%s-s%s'%(L,S)))
        if END_TO_END: new=recs('%s-o%s-s%s'%(TAG,L,S))
        old={}; oc={}
        for p in glob.glob('segmented-output/paper-scale*-o%s-s%s-*.json'%(L,S)):
            for r in json.load(open(p))['records']:
                (oc if 'scaleoc' in p else old)[(r['domain'],r['task'])]=r
        for k,r in new.items():
            o=old.get(k)
            if o is None or 'segmented' not in o: flags['no old']+=1; continue
            if o['injected']!=r['injected']: flags['different task']+=1; continue
            n=r['segmented']; lm=o.get('compiled',{}); c=oc.get(k,{}).get('compiled',{})
            best=[x['cost'] for x in (lm,c) if x.get('status')=='solved']
            if len(set(best))>1: flags['baselines disagree']+=1
            if best and n['status']=='solved' and n['penalised_cost']!=best[0]: flags['COST MISMATCH']+=1
            if best and n.get('lower_bound') is not None and n['lower_bound']>best[0]: flags['BOUND ABOVE']+=1
            if best and n.get('penalised_cost') is not None and n['penalised_cost']<best[0]: flags['PLAN BELOW']+=1
            for t in (tot[L],per[(L,k[0])]):
                t['n']+=1; t['before']+=o['segmented']['status']=='solved'; t['now']+=n['status']=='solved'
                t['lmcut']+=lm.get('status')=='solved'; t['oc']+=c.get('status')=='solved'
                t['plan']+=n.get('penalised_cost') is not None
for L in tot: print(L,dict(tot[L]))
for d in sorted({k[1] for k in per}): print(d,[(per[(L,d)]['now'],per[(L,d)]['lmcut'],per[(L,d)]['oc'],per[(L,d)]['n']) for L in ('0.3','0.5','1.0')])
print(dict(flags))
