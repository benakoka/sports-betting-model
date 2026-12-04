"""Render a backtest result dict as Markdown."""

from __future__ import annotations


def _f(x, nd=4):
    try:
        return f"{x:.{nd}f}"
    except (TypeError, ValueError):
        return "–"


def _pct(x, nd=1):
    try:
        return f"{100 * x:+.{nd}f}%"
    except (TypeError, ValueError):
        return "–"


def _bets_line(name: str, s: dict) -> str:
    if not s or not s.get("bets"):
        return f"| {name} | 0 | – | – | – |"
    return (f"| {name} | {s['bets']} | {_pct(s['roi'])} | [{_pct(s['roi_lo'])}, {_pct(s['roi_hi'])}] "
            f"| {_f(s['avg_price'], 2)} |")


def report_markdown(r: dict) -> str:
    L = [f"# Backtest: {r['model']} v{r['version']}", ""]
    L += [f"Features: `{', '.join(r['features'])}`", "",
          f"Design seasons (used to make choices): {r['dev_seasons'][0]}–{r['dev_seasons'][-1]}. "
          f"Holdout (looked at once): {', '.join(map(str, r['holdout_seasons']))}. "
          "Season N = the season ending in year N.", ""]

    L += ["## Log loss by season (lower is better)", "",
          "Kalshi close is on its own subset of games (count in brackets): Kalshi only "
          "listed NBA games from the 2025 playoffs on.", "",
          "| Season | Games | Model | Model + lineups | Elo | Book close | Kalshi close |",
          "|---|---|---|---|---|---|---|"]
    for s in r["by_season"]:
        L.append(f"| {s['season']} | {s['n']} | {_f(s['model'])} | {_f(s['model_tip'])} | {_f(s['elo'])} "
                 f"| {_f(s.get('book_close'))} | "
                 + (f"{_f(s['kalshi_close'])} ({s['n_kalshi']})" if s.get('kalshi_close') else "–") + " |")
    L.append("")
    for k, label in (("pooled_dev", "Design seasons"), ("pooled_holdout", "Holdout seasons")):
        p = r[k]
        d = p["model_minus_book"]
        L += [f"**{label}** ({p['n']} games with a closing line): model {_f(p['model']['log_loss'])}, "
              f"book close {_f(p['book_close']['log_loss'])}. Model minus book = {_f(d['diff'])} "
              f"(95% CI {_f(d['lo'])} to {_f(d['hi'])}). Model knowing who played: "
              f"{_f(p['model_tip']['log_loss'])}. Brier: model {_f(p['model']['brier'])}, "
              f"book {_f(p['book_close']['brier'])}. Calibration error (ECE): model "
              f"{_f(p['model']['ece'], 3)}, book {_f(p['book_close']['ece'], 3)}.", ""]

    b = r["blend"]
    L += ["## Does the model know anything the closing line doesn't?", "",
          f"Walk-forward fit of `outcome ~ a·logit(book) + b·logit(model)`: a = {_f(b['coef_market'], 3)}, "
          f"b = {_f(b['coef_model'], 3)} (last fit).", "",
          "| Season | Book | Model | Blend |", "|---|---|---|---|"]
    for s in b["by_season"]:
        L.append(f"| {s['season']} | {_f(s['ll_market'])} | {_f(s['ll_model'])} | {_f(s['ll_blend'])} |")
    L.append("")

    L += ["## Betting simulations: sportsbook", "",
          "Flat 1-unit bets at the listed odds when model EV clears the edge threshold, "
          "prices 0.15–0.95 only.", "",
          "| Strategy | Bets | ROI | 95% CI | Avg price |", "|---|---|---|---|---|"]
    for name, s in r["sims_sportsbook"].items():
        L.append(_bets_line(name, s))
    L.append("")

    k = r.get("kalshi") or {}
    if k.get("games"):
        kv = k["kalshi_vs_book"]
        L += ["## Kalshi", "",
              f"{k['games']} games with Kalshi prices (seasons {', '.join(map(str, k['seasons']))}). "
              f"Average bid-ask spread 5 min before tip: {_f(k['avg_spread_5m'], 3)}; cost of buying both "
              f"sides: {_pct(k['avg_overround_5m'], 2)} over $1.", "",
              f"Same {kv['n']} games, log loss: Kalshi mid 5 min before tip {_f(kv['kalshi_mid_ll'])}, "
              f"sportsbook close {_f(kv['book_close_ll'])}, model {_f(kv.get('model_ll'))}, model knowing "
              f"who played {_f(kv.get('model_tip_ll'))}. Mean |Kalshi - book| "
              f"{_f(kv['mean_abs_diff'], 3)}.", "",
              "| Strategy | Bets | ROI after fees | 95% CI | Avg price |", "|---|---|---|---|---|"]
        for name, s in k["sims"].items():
            L.append(_bets_line(name, s))
        L.append("")
        if k.get("calibration_5m"):
            L += ["Kalshi calibration (both sides of every game, price 5 min before tip):", "",
                  "| Price bucket | Contracts | Avg price | Won |", "|---|---|---|---|"]
            for c in k["calibration_5m"]:
                L.append(f"| {c['bucket']} | {c['n']} | {_f(c['avg_price'], 3)} | {_f(c['won'], 3)} |")
            L.append("")
    t = r.get("totals")
    if t:
        L += ["## Totals (over/under) vs the closing total", "",
              f"Mean absolute error on {t['n']} games: model {_f(t['mae_model'], 2)} points, "
              f"closing line {_f(t['mae_line'], 2)}. Bets at -110 need 52.4% to break even.", "",
              "| Model vs line gap | Bets | Win rate | ROI |", "|---|---|---|---|"]
        for k2, v in t["bets"].items():
            L.append(f"| ≥ {k2[3:]} pts | {v['bets']} | {_f(v['win_rate'], 3)} | {_pct(v['roi_at_-110'])} |")
        L.append("")
    return "\n".join(L)
