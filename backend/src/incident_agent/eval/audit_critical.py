"""Replay earlier critical swaps and remove the Phase 3 time penalty for diagnosis."""
import json
from collections import Counter

from incident_agent.eval import eval_priority as p

if __name__ == "__main__":
    runs=json.loads((p.OUT/'results.json').read_bytes())['seeds']
    out={k:Counter() for k in ('top3','top5')}
    for seed in p.SEEDS:
     prefix,held=p.windows(seed)
     key,m,h,prior=p.fit(prefix)
     weights=runs[str(seed)]['weights']
     for c,it,vals in p.prepare(prefix,held,m,h,prior):
      if c['incident_severity']!='critical':
          continue
      truth={r['test_id'] for r in c['runs'] if r['regression_relevant']}
      for k,z in out.items():
       limits=p.LIMITS[k]
       ref=p.reference(it,vals['phase2'],**limits)
       plan=set(p.policy(it,vals,limits,weights).selected)
       nocost=set(p.policy(it,vals,limits,(weights[0],0)).selected)
       z.update(dict(truth=len(truth),p2=len(truth-ref),p3=len(truth-plan),lost=len((ref-plan)&truth),gained=len((plan-ref)&truth),no_cost_misses=len(truth-nocost)))
       if (ref^plan)&truth:
        print(seed,c['index'],k,[(t.test_id.split('/')[-1],t.duration_ms,t.protected,round(vals['phase2'][t.test_id],3),t.test_id in truth,t.test_id in ref) for t in it if t.test_id in ref^plan])
    print(out)
