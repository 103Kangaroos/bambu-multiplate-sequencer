#!/usr/bin/env python3
"""rib_overlap.py - make slit-fed ribs in a Bambu Studio single-wall / vase G-code bond by overlapping them.

    py rib_overlap.py part.gcode.3mf                  (uses rib_overlap_settings.json, writes part_ribs.gcode.3mf)
    py rib_overlap.py part.gcode --overlap 25         (one overlap for every join)
    py rib_overlap.py part.gcode --tip 30 --legs 15   (separate overlaps)
    py rib_overlap.py part.gcode --report             (only measure, write nothing)

Overlap is a % of the line width: 0 % = the two lines just touch, 25 % = they run a quarter of a line into each other.
  legs  the out and the back line of one rib, including where they leave the skin (closes the slit in the skin)
  tip   the end of the rib against the opposite wall
Lines are only ever moved together, never apart. Only rib lines move; the skin stays on the model surface.
"""
import argparse,hashlib,json,math,os,re,sys,zipfile

DEFAULTS=dict(overlap=20,tip=None,legs=None,join_flow=100,max_leg_gap=0.8,max_tip_move=1.0,first_layer=1)
HELP=dict(overlap='overlap %% for every join',tip='overlap %% at the rib tip (default: overlap)',legs='overlap %% between the two lines of a rib (default: overlap)',
    join_flow='flow %% on the rib lines',max_leg_gap='mm: lines further apart than this are not a rib',max_tip_move='mm: a tip needing a longer reach is left alone and reported',first_layer='first layer to change')
WALLS=('Outer wall','Overhang wall','Inner wall')
NUM=re.compile(r'([XYZEF])(-?\d*\.?\d+)')
CELL=2.0

def sub(a,b): return (a[0]-b[0],a[1]-b[1])
def dot(a,b): return a[0]*b[0]+a[1]*b[1]
def crs(a,b): return a[0]*b[1]-a[1]*b[0]
def unit(a):
    l=math.hypot(*a); return (a[0]/l,a[1]/l) if l>1e-9 else (0.,0.)
def nearest(p,a,b):
    d=sub(b,a); q=dot(d,d); t=max(0.,min(1.,dot(sub(p,a),d)/q)) if q>1e-12 else 0.; c=(a[0]+d[0]*t,a[1]+d[1]*t)
    return math.hypot(p[0]-c[0],p[1]-c[1]),c

class Loop:
    """one closed wall loop of one layer: points P, segment i runs P[i-1] -> P[i] and is G-code line ln[i]"""
    def __init__(s,layer,z,w): s.layer=layer; s.z=z; s.w=w; s.P=[]; s.ln=[]; s.start=None

def parse(lines):
    loops=[];layer=0;z=0.;w=.42;ty='';x=y=0.;cur=None
    def close():
        nonlocal cur
        if cur and len(cur.P)>8: loops.append(cur)
        cur=None
    for i,l in enumerate(lines):
        if l[0:1]==';':
            if l.startswith('; CHANGE_LAYER'): close(); layer+=1
            elif l.startswith('; Z_HEIGHT:'): z=float(l.split(':')[1])
            elif l.startswith('; FEATURE:'):
                t=l.split(':')[1].strip()
                if not(t in WALLS and ty in WALLS): close()
                ty=t
            elif l.startswith('; LINE_WIDTH:'): w=float(l.split(':')[1])
        elif l[:3] in('G0 ','G1 ','G2 ','G3 '):
            m=dict(NUM.findall(l.split(';')[0])); nx=float(m.get('X',x)); ny=float(m.get('Y',y))
            if nx!=x or ny!=y:
                if float(m.get('E',0))>0 and ty in WALLS and l[1]=='1':
                    if cur is None: cur=Loop(layer,z,w); cur.start=(x,y)
                    cur.P.append((nx,ny)); cur.ln.append(i)
                else: close()
            x,y=nx,ny
    close(); return loops

def solve(L,o):
    """-> (new points, list of joins) ; a join is (kind, gap before, gap after)"""
    P=L.P; n=len(P); w=L.w; J=[]
    if math.hypot(P[-1][0]-L.start[0],P[-1][1]-L.start[1])>2 : return P,J,set()      # not a closed loop
    A=sum(crs(P[i-1],P[i]) for i in range(n)); s=1 if A>0 else -1                     # s: +1 = material on the left
    D=[unit(sub(P[i],P[i-1])) for i in range(n)]; LEN=[math.hypot(*sub(P[i],P[i-1])) for i in range(n)]
    grid={}
    for i in range(n):
        a,b=P[i-1],P[i]
        for gx in range(int(min(a[0],b[0])//CELL),int(max(a[0],b[0])//CELL)+1):
            for gy in range(int(min(a[1],b[1])//CELL),int(max(a[1],b[1])//CELL)+1): grid.setdefault((gx,gy),[]).append(i)
    def near(p,r):
        S=set()
        for gx in range(int((p[0]-r)//CELL),int((p[0]+r)//CELL)+1):
            for gy in range(int((p[1]-r)//CELL),int((p[1]+r)//CELL)+1): S.update(grid.get((gx,gy),()))
        return S
    def partner(p,i):
        """closest line running the other way next to segment i, with the slit (no material) between them"""
        d=D[i]; best=None
        for j in near(p,o.max_leg_gap):
            if j==i or dot(d,D[j])>-.94 or LEN[j]<.3: continue
            g,c=nearest(p,P[j-1],P[j])
            if g<.02 or g>o.max_leg_gap: continue
            v=sub(c,p)
            if abs(dot(v,d))>.35*g+.02 or crs(d,v)*s>0: continue                       # must be beside us, on the empty side
            if best is None or g<best[0]: best=(g,c,j)
        return best
    leg={}                                                                             # segment -> [partner at its start, at its end]
    for i in range(n):
        if LEN[i]<.3: continue
        a,b=P[i-1],P[i]; mid=((a[0]+b[0])/2,(a[1]+b[1])/2); e=min(.05/LEN[i],.2)
        q=[partner((a[0]+(b[0]-a[0])*t,a[1]+(b[1]-a[1])*t),i) for t in(e,.5,1-e)]
        if sum(k is not None for k in q)>=2: leg[i]=q
    T=w*(1-o.legs/100); Q=list(P); moved=set()
    for i in range(n):                                                                 # vertex i sits between segment i and i+1
        k=(i+1)%n; c=[]
        if i in leg: c.append((i,leg[i][2] or leg[i][1]))
        if k in leg: c.append((k,leg[k][0] or leg[k][1]))
        if not c: continue
        seg,(g,_,_)=c[0]; J.append(('legs',g,min(g,T)))
        m=(g-T)/2
        if m<=0: continue
        d=D[seg]; nrm=(d[1]*s,-d[0]*s)                                                 # towards the partner
        other=k if seg==i else i
        if len(c)==1 and LEN[other]>1e-6:                                              # rib meets skin / tube / tip: slide along that line
            t=D[other]; h=dot(t,nrm)
            if abs(h)>.35: Q[i]=(P[i][0]+t[0]*m/h,P[i][1]+t[1]*m/h); moved.add(seg); continue
        Q[i]=(P[i][0]+nrm[0]*m,P[i][1]+nrm[1]*m); moved.add(seg)
    T=w*(1-o.tip/100)
    for i in leg:                                                                      # tips: leg, short cap, leg back
        k=(i+1)%n; cap=[]
        while k not in leg and sum(LEN[c] for c in cap)+LEN[k]<=1.5*o.max_leg_gap and len(cap)<8: cap.append(k); k=(k+1)%n
        if not cap or k not in leg or dot(D[i],D[k])>-.9: continue
        d=D[i]; V=[i]+cap; best=None; skip={i,k,*cap}
        for v in V:
            for j in near(P[v],o.max_tip_move+w):
                if j in skip or j in leg: continue
                a=sub(P[j-1],P[v]); r=sub(P[j],P[j-1]); q=crs(d,r)
                if abs(q)<.25*LEN[j] or LEN[j]<1e-6: continue
                t=crs(a,r)/q; u=crs(a,d)/q; sn=abs(q)/LEN[j]
                if t>0 and -1e-6<=u<=1+1e-6 and (best is None or t*sn<best[0]): best=(t*sn,sn)
        if best is None: J.append(('tip-free',0,0)); continue
        g,sn=best; mv=(g-T)/sn
        if mv>o.max_tip_move: J.append(('tip-free',g,g)); continue
        J.append(('tip',g,min(g,T)))
        if mv<=0: continue
        for v in V: Q[v]=(Q[v][0]+d[0]*mv,Q[v][1]+d[1]*mv)
        moved.update(V); moved.add(k)
    return Q,J,moved

def process(text,o):
    nl='\r\n' if '\r\n' in text[:5000] else '\n'; lines=text.split(nl); loops=parse(lines); allJ=[]; changed=0; dE=0.
    for L in loops:
        if L.layer<o.first_layer: continue
        Q,J,moved=solve(L,o); allJ+=[(L.layer,L.w)+j for j in J]
        if not moved: continue
        p0=L.start; q0=L.start
        # the nozzle enters this loop from the end of the previous one, so its own start point stays where that line ended
        for v,(p,q,i) in enumerate(zip(L.P,Q,L.ln)):
            if p!=q or q0!=p0 or (v in moved and o.join_flow!=100):
                a=math.hypot(p[0]-p0[0],p[1]-p0[1]); b=math.hypot(q[0]-q0[0],q[1]-q0[1]); m=dict(NUM.findall(lines[i].split(';')[0])); e=float(m['E'])
                f=min(b/a,3) if a>.02 else 1; f*=o.join_flow/100 if v in moved else 1
                s=re.sub(r'X-?[\d.]+','X%.3f'%q[0],lines[i],count=1) if 'X' in m else lines[i].replace('G1 ','G1 X%.3f '%q[0],1)
                s=re.sub(r'Y-?[\d.]+','Y%.3f'%q[1],s,count=1) if 'Y' in m else re.sub(r'(X-?[\d.]+)',r'\1 Y%.3f'%q[1],s,count=1)
                lines[i]=re.sub(r'E-?[\d.]+','E%.5f'%(e*f),s,count=1); dE+=e*(f-1); changed+=1
            p0,q0=p,q
    if changed: lines.insert(next((i+1 for i,l in enumerate(lines) if 'HEADER_BLOCK_END' in l),0),'; rib_overlap: legs %g%% tip %g%% join flow %g%%'%(o.legs,o.tip,o.join_flow))
    return nl.join(lines),allJ,changed,dE,loops

def pct(v,q): v=sorted(v); return v[min(len(v)-1,int(q*len(v)))]
def report(J,changed,dE,loops):
    print('%d wall loops, %d G-code lines changed, filament %+.1f mm'%(len(loops),changed,dE))
    for k,t in(('legs','rib lines side by side'),('tip','rib tip to opposite wall')):
        r=[j for j in J if j[2]==k]
        if not r: print('  %s: none found'%t); continue
        ov=lambda c:[100*(1-j[c]/j[1]) for j in r]; b,a=ov(3),ov(4)
        print('  %s: %d places in %d layers; overlap before %.0f%% (worst %.0f%%), after %.0f%% (worst %.0f%%)'%(t,len(r),len({j[0] for j in r}),pct(b,.5),min(b),pct(a,.5),min(a)))
    f=[j for j in J if j[2]=='tip-free']
    if f: print('  %d rib ends have no wall within reach, left alone (layers %d-%d)'%(len(f),min(j[0] for j in f),max(j[0] for j in f)))

def main():
    here=os.path.dirname(os.path.abspath(__file__)); cfg=dict(DEFAULTS); sf=os.path.join(here,'rib_overlap_settings.json')
    if os.path.exists(sf):
        u=json.load(open(sf,encoding='utf-8')); bad=set(u)-set(cfg)
        if bad: sys.exit('unknown setting in %s: %s'%(sf,', '.join(sorted(bad))))
        cfg.update(u)
    a=argparse.ArgumentParser(description=__doc__,formatter_class=argparse.RawDescriptionHelpFormatter); a.add_argument('file'); a.add_argument('-o','--out'); a.add_argument('--report',action='store_true')
    for k,v in HELP.items(): a.add_argument('--'+k.replace('_','-'),type=int if k=='first_layer' else float,help=v)
    c=a.parse_args()
    if c.overlap is not None: cfg.update(tip=None,legs=None)
    for k in HELP:
        if getattr(c,k) is None: setattr(c,k,cfg[k])
    if c.tip is None: c.tip=c.overlap
    if c.legs is None: c.legs=c.overlap
    for k in('tip','legs'):
        if not 0<=getattr(c,k)<=80: sys.exit('%s overlap must be between 0 and 80 %%'%k)
    m=re.match(r'(.*?)(\.gcode\.3mf|\.3mf|\.gcode)$',c.file,re.I)
    if not m: sys.exit('give a .gcode or a .gcode.3mf file')
    out=c.out or m.group(1)+'_ribs'+m.group(2)
    if os.path.abspath(out)==os.path.abspath(c.file): sys.exit('output would overwrite the input')
    print('overlap: legs %g%%, tip %g%%, join flow %g%%'%(c.legs,c.tip,c.join_flow)); total=0
    if m.group(2).lower()=='.gcode':
        t=open(c.file,encoding='utf-8',newline='').read(); n,J,ch,dE,lo=process(t,c); report(J,ch,dE,lo); total=ch
        if ch and not c.report: open(out,'w',encoding='utf-8',newline='').write(n)
    else:
        zi=zipfile.ZipFile(c.file); new={}
        for g in [x for x in zi.namelist() if re.fullmatch(r'Metadata/plate_\d+\.gcode',x)]:
            print(g); n,J,ch,dE,lo=process(zi.read(g).decode('utf-8'),c); report(J,ch,dE,lo); total+=ch
            if ch: new[g]=n.encode(); new[g+'.md5']=hashlib.md5(new[g]).hexdigest().upper().encode()
        if new and not c.report:
            with zipfile.ZipFile(out,'w',zipfile.ZIP_DEFLATED) as zo:
                for x in zi.infolist(): zo.writestr(x.filename,new.get(x.filename,zi.read(x.filename)))
    if c.report: return
    if not total: sys.exit('NO RIB JOINS CHANGED - nothing written')
    print('wrote',out)
if __name__=='__main__': main()
