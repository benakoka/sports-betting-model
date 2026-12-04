import pandas as pd, numpy as np
from sbm.modeling.nba import prop_pipeline as PP, props as P, data as D, availability as AV
season = D.current_season()
box = P.load_box(list(range(2020, season + 1)))
now = pd.Timestamp.now(tz="UTC")
up = D.load_upcoming(season); up = up[(up.tip_utc > now - pd.Timedelta(hours=1)) & (up.tip_utc < now + pd.Timedelta(days=1))]
up_rows = PP.upcoming_player_rows(box, up, {})
box["upcoming"] = False
allrows = pd.concat([box, up_rows], ignore_index=True)
allrows["played"] = allrows.played.astype(bool); allrows["minutes"] = allrows.minutes.fillna(0.0)
for c in P.BASE_STATS: allrows[c] = allrows[c].fillna(0.0)
feat = P.add_matchup_features(P.build_features(allrows))
hist = feat[~feat.upcoming.astype(bool) & (feat.season >= 2021)]
fut = feat[feat.upcoming.astype(bool)].copy()
m = P.PropModel(["points"], oracle=True, matchup=PP.LIVE_MATCHUP).fit(hist)
names = ["Tyrese Maxey", "Jalen Johnson", "Dominick Barlow", "Joel Embiid"]
x0 = fut[fut.athlete_display_name.isin(names)].copy()
print(x0[["athlete_display_name","team_out_tonight","team_newly_out","team_back_in","min_ewm10","played_last"]].to_string(index=False))
def show(tag, x):
    mins = m.min_model.predict(m._prep(x)[m._min_feats()].values); mu = m.predict_mean(x, "points")
    print(tag, dict(zip(x.athlete_display_name, [f"{a:.1f}min {b:.1f}pts" for a, b in zip(mins, mu)])))
show("base            ", x0)
for col, v in (("team_back_in", 30), ("team_back_in", 60), ("team_newly_out", 30), ("team_out_tonight", 60), ( 0)):
    x = x0.copy(); x[col] = v; show(f"{col}={v:<4}", x)
