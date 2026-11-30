import sys,glob,os,time
sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import call_rubric as c
base,anc,n_adj=[],[],0
root = os.path.expanduser('~/.local/share/z0live/voice-traces')
profile = c.configured_profile(root)
for p in glob.glob(os.path.join(root, '*', '*.jsonl')):
    if os.path.getmtime(p)<time.time()-7*86400: continue
    ev=c.load(p)
    if not ev or ev[0].get('ev')!='call.created' or ev[0].get('profile')!=profile: continue
    users=[e for e in ev if e.get('ev')=='rx' and e.get('type')=='turn.done' and e.get('event',{}).get('turn',{}).get('role')=='user']
    out=[e['wall'] for e in ev if e.get('ev')=='audio.on' and e.get('dir')=='output']
    inp=[e['wall'] for e in ev if e.get('ev')=='audio.on' and e.get('dir')=='input']
    for i,u in enumerate(users):
        w0=u['wall'];w1=users[i+1]['wall'] if i+1<len(users) else 1e18
        n=[a for a in out if w0<=a<w1]
        if not n: continue
        a=n[0];base.append(a-w0)
        ins=[x for x in inp if w0<x<a]
        w=max(ins) if ins else w0
        if ins:n_adj+=1
        anc.append(a-w)
print(len(base),n_adj)
for nm,x in(('base',base),('anch',anc)):print(nm,c.pct(x,50),c.pct(x,90),sum(1 for v in x if v>2.5))
