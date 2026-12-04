import numpy as np, pandas as pd
r = pd.read_pickle("rows_2027.pkl")
T="t60"
d = r.dropna(subset=["p_live","p_pre",f"mid_{T}"]).copy()
d["mid"]=d[f"mid_{T}"]; d["gl"]=d.p_live-d.mid; d["gp"]=d.p_pre-d.mid
print("n",len(d))
# sign symmetry
for c in ["gl","gp"]:
    big=d[d[c].abs()>=.15]
    print(c,"share model below market among |gap|>=15c:", round((big[c]<0).mean(),3), "n",len(big), " overall mean signed gap c", round(100*d[c].mean(),2))
# projection bias mu - actual
for c in ["mu_live","mu_pre"]:
    x=d.drop_duplicates(["game_id","athlete_id","stat"])
    print(c, "mean(mu-actual) by stat:", x.assign(e=x[c]-x.actual).groupby("stat").e.mean().round(2).to_dict())
# decomposition: big live gaps, does pre model also see it?
d["lineup_part"]=d.gl-d.gp
big=d[d.gl.abs()>=.15].copy()
big["kind"]=np.where(big.gp.abs()>=.10,"pre model also far (model view)", "only lineup-aware model far (lineup info)")
for k,g in big.groupby("kind"):
    s=np.sign(g.gl); real=(np.where(s>0,g.y,1-g.y)-np.where(s>0,g.mid,1-g.mid))
    print(k, len(g), "claimed",round(100*g.gl.abs().mean(),1),"real",round(100*real.mean(),1))
# among small/medium gaps too
for lo,hi in [(.03,.06),(.06,.1),(.1,.15),(.15,.2),(.2,1)]:
    g=d[(d.gl.abs()>=lo)&(d.gl.abs()<hi)]
    print(f"[{lo},{hi}) n={len(g)} share where a teammate/opp newly out or back (team_newly_out|team_back_in>0):",
          round(((g.team_newly_out.fillna(0)>0)|(g.team_back_in.fillna(0)>0)).mean(),3) if "team_newly_out" in g else None)
