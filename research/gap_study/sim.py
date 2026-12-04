import numpy as np, pandas as pd, sys
from sbm.modeling.odds import kalshi_fee
r = pd.read_pickle("rows_2027.pkl")
def sim(P, T, shrink, cap, ladder_cap=False, min_edge=.03):
    d = r.dropna(subset=[P, f"mid_{T}", f"bid_{T}", f"ask_{T}"]).copy()
    d["mid"]=d[f"mid_{T}"]; d["gap"]=d[P]-d.mid
    d["grp"]=d.game_id.astype(str)+"|"+d.athlete_id.astype(str)+"|"+d.stat
    if ladder_cap:
        gmax=d.groupby("grp").gap.apply(lambda x:x.abs().max()); d=d[d.grp.map(gmax)<=cap]
    else:
        d=d[d.gap.abs()<=cap]
    out=[]
    for side in ("yes","no"):
        ps = d[P] if side=="yes" else 1-d[P]
        ms = d.mid if side=="yes" else 1-d.mid
        price = d[f"ask_{T}"] if side=="yes" else 1-d[f"bid_{T}"]
        peff = ms + shrink*(ps-ms)
        fee = np.ceil(0.07*price*(1-price)*100)/100/1  # per contract rounded up for 1 contract is harsh; use 100-lot
        fee = 0.07*price*(1-price)
        e = peff-price-fee
        ok = (price>=.05)&(price<=.95)&(e>=min_edge)
        x = d[ok].assign(side=side, edge=e[ok], price=price[ok], fee=fee[ok], won=(d.y[ok]==1) if side=="yes" else (d.y[ok]==0))
        out.append(x)
    b = pd.concat(out)
    b = b.sort_values("edge", ascending=False).drop_duplicates("grp")
    if b.empty: return dict(bets=0)
    cost=b.price+b.fee; b["roi"]=(b.won.astype(float)-cost)/cost
    gs=b.groupby("game_id").agg(s=("roi","sum"),c=("roi","size")); rng=np.random.default_rng(1)
    bo=[ (lambda i: gs.s.values[i].sum()/gs.c.values[i].sum())(rng.integers(0,len(gs),len(gs))) for _ in range(500)]
    return dict(bets=len(b), roi=round(b.roi.mean(),3), lo=round(np.percentile(bo,2.5),3), hi=round(np.percentile(bo,97.5),3),
                claimed=round((b.edge/(b.price+b.fee)).mean(),3), avg_price=round(b.price.mean(),2))
rows=[]
for P in ("p_live","p_pre"):
  for T in ("t180","t60","t5"):
    for shrink in (0.15,0.3,0.5):
      for cap,lad in ((1,False),(.2,False),(.15,False),(.1,False),(.2,True)):
        rows.append(dict(model=P,T=T,shrink=shrink,cap=("none" if cap==1 else f"{int(cap*100)}c")+(" ladder" if lad else ""),**sim(P,T,shrink,cap,lad)))
pd.set_option("display.width",200)
print(pd.DataFrame(rows).to_string(index=False))
