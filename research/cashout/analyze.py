import sys, numpy as np, pandas as pd
D="data/cashout"; tag=sys.argv[1]; maker_fee_series = tag=="KXNBAGAME"
c=pd.read_parquet(f"{D}/candles_{tag}.parquet"); m=pd.read_parquet(f"{D}/markets_{tag}.parquet")
ge=pd.read_parquet(f"{D}/game_end.parquet")
m=m[m.result.isin(["yes","no"])].merge(ge,on="game")
m["y"]=(m.result=="yes").astype(float)
c=c.merge(m[["ticker","game","y","end"]],on="ticker")
c=c[(c.yes_bid.notna())&(c.yes_ask.notna())].sort_values(["ticker","ts"])
c["t_left"]=(c.end.map(lambda x: x.timestamp()) - c.ts)/60  # minutes before settlement
c=c[(c.t_left>1.5)&~((c.yes_bid<=0.0)&(c.yes_ask>=0.99))]
fee=lambda p: 0.07*p*(1-p)
rng=np.random.default_rng(0)
def boot(df, col, B=2000):
    g=df.groupby("game")[col].agg(["sum","count"]); s=g["sum"].values; n=g["count"].values
    idx=rng.integers(0,len(g),(B,len(g))); est=s[idx].sum(1)/n[idx].sum(1)
    return df[col].mean(), *np.percentile(est,[2.5,97.5])
print(f"== {tag}: {m.ticker.nunique()} markets, {m.game.nunique()} games, {len(c)} minute rows")
# --- 1. Is the in-game bid a fair (or cheap) estimate? Selling at the bid gives up E[y]-bid, plus a fee.
ing=c[(c.t_left<140)&(c.t_left>1)&(c.yes_ask-c.yes_bid<=0.05)].copy()
ing["edge_hold_vs_sell"]=ing.y-ing.yes_bid           # what holding earns over selling, before fee
ing["b"]=pd.cut(ing.yes_bid,[0,.1,.3,.5,.6,.7,.8,.9,.95,1.0])
print("\n1) In-game, spread<=5c: settle rate minus the YES bid (positive = selling at the bid gives away value)")
rows=[]
for b,g in ing.groupby("b",observed=True):
    mu,lo,hi=boot(g,"edge_hold_vs_sell"); rows.append((str(b),len(g),g.game.nunique(),round(g.yes_bid.mean(),3),round(g.y.mean(),3),round(mu*100,2),round(lo*100,2),round(hi*100,2),round(fee(g.yes_bid).mean()*100,2),round((g.yes_ask-g.yes_bid).mean()*100,2)))
print(pd.DataFrame(rows,columns=["bid","n_min","games","avg_bid","win_rate","hold-sell c","lo","hi","exit fee c","spread c"]).to_string(index=False))
# --- 2. Strategy simulation: buy YES at ask at ~tip, then exit rules vs hold
def sim(entry_tleft=135, lag=1, both_sides=False):
    res=[]
    rules={"tp+10c":(1,.10,0),"tp+20c":(1,.20,0),"tp+30c":(1,.30,0),"tp+50%":(2,1.5,0),"tp+100%":(2,2.0,0),
           "lock>=90c":(3,.90,0),"lock>=95c":(3,.95,0),"stop-10c":(4,.10,0),"stop-20c":(4,.20,0)}
    cc=c[c.t_left<=entry_tleft]
    for tk,g in cc.groupby("ticker",sort=False):
        if len(g)<20: continue
        B=g.yes_bid.values; A=g.yes_ask.values; y=g.y.values[0]
        sides=[(B,A,y)] + ([(1-A,1-B,1-y)] if both_sides else [])
        for bids,asks,yy in sides:
            a=asks[0]
            if not (0.15<=a<=0.85) or a-bids[0]>0.04: continue
            b=bids[1:]; out=dict(ticker=tk,game=g.game.values[0],entry=a,hold=yy-a)
            for name,(kind,x,_) in rules.items():
                if kind==1: m=b>=a+x
                elif kind==2: m=b>=min(a*x,.97)
                elif kind==3: m=b>=x
                else: m=b<=a-x
                i=np.argmax(m) if m.any() else -1
                if i>=0 and i+lag<len(b):
                    s=b[i+lag]; out[name]=s-fee(s)-a; out[name+"_fired"]=1
                else:
                    out[name]=out["hold"]; out[name+"_fired"]=0
            res.append(out)
    return pd.DataFrame(res)
for lag in (1,):
    r=sim(lag=lag, both_sides=(tag!='KXNBAGAME'))
    print(f"\n2) Buy YES at ask near tip (15-85c), n={len(r)} markets, {r.game.nunique()} games; sell lag {lag} min.  P&L per contract in cents, vs hold")
    rows=[]
    for k in ["tp+10c","tp+20c","tp+30c","tp+50%","tp+100%","lock>=90c","lock>=95c","stop-10c","stop-20c"]:
        r["d"]=r[k]-r["hold"]; mu,lo,hi=boot(r,"d")
        f=r[k+"_fired"].astype(bool)
        rows.append((k,round(f.mean()*100),round(r[k].mean()*100,2),round(r[k].std()*100,1),round(mu*100,2),round(lo*100,2),round(hi*100,2),
                     round(r.loc[f,"d"].mean()*100,2) if f.any() else None))
    print(f"hold: mean {r.hold.mean()*100:.2f}c sd {r.hold.std()*100:.1f}c")
    print(pd.DataFrame(rows,columns=["rule","fired%","mean c","sd c","vs hold c","lo","hi","vs hold when fired"]).to_string(index=False))
