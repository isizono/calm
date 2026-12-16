import re,statistics as st,sys
for f in sys.argv[1:]:
    d={}
    for l in open(f):
        w,i,*_=l.split(); m=re.search(r'median=([\d.]+)ms p95=([\d.]+)',l)
        if m: d[(w,int(i))]=(float(m[1]),float(m[2]))
    pairs=sorted({i for (w,i) in d if ('A',i) in d and ('B',i) in d})
    out=[f.split('/')[-1], f"n={len(pairs)}"]
    for k,name in ((0,'med'),(1,'p95')):
        diffs=[d[('B',i)][k]-d[('A',i)][k] for i in pairs]
        se=st.stdev(diffs)/len(diffs)**.5
        out.append(f"{name} A={st.mean(d[('A',i)][k] for i in pairs):.2f} diff={st.mean(diffs):+.2f}±{se:.2f}(se) [{', '.join(f'{x:+.1f}' for x in diffs)}]")
    print(' | '.join(out))
