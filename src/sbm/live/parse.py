"""Pure parsers for Kalshi live data, play-by-play and prop markets.

Field names were read from live responses on 2026-12-04 (Jazz at Blazers,
Wolves at Blazers). Kalshi documents `details` as free-form, so every field
is read defensively.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

# Kalshi live player_stats key -> our column name.
STAT_FIELDS = {
    "points": "points",
    "rebounds": "rebounds",
    "assists": "assists",
    "three_points_made": "threes",
    "three_points_attempted": "threes_att",
    "steals": "steals",
    "blocks": "blocks",
    "turnovers": "turnovers",
    "personal_fouls": "fouls",
    "field_goals_made": "fgm",
    "field_goals_attempted": "fga",
    "free_throws_made": "ftm",
    "minutes": "minutes",
}
STAT_COLUMNS = tuple(STAT_FIELDS.values()) + ("pra",)

# Prop series -> the stat column it settles on. Kalshi's own live data also
# returns this map (details.series_stats) for the basic six; PRA and the
# double/triple-double series are added here. *PROT twins settle the same way.
PROP_SERIES_STAT = {
    "KXNBAPTS": "points",
    "KXNBAREB": "rebounds",
    "KXNBAAST": "assists",
    "KXNBA3PT": "threes",
    "KXNBASTL": "steals",
    "KXNBABLK": "blocks",
    "KXNBAPRA": "pra",
    "KXNBA2D": "double_double",
    "KXNBA3D": "triple_double",
}


def prop_stat_for_series(series: str) -> str | None:
    base = series[:-4] if series.endswith("PROT") else series
    return PROP_SERIES_STAT.get(base)


@dataclass(slots=True)
class GameRef:
    sport: str
    game_key: str       # Kalshi game key, e.g. 26DEC03UTAPOR (ET date, away, home)
    event_ticker: str   # KXNBAGAME-26DEC03UTAPOR
    away: str
    home: str


def parse_game_ticker(event_ticker: str, sport: str = "nba") -> GameRef | None:
    """KXNBAGAME-26DEC03UTAPOR -> key 26DEC03UTAPOR, away UTA, home POR."""
    m = re.fullmatch(r"[A-Z0-9]+-(\d{2}[A-Z]{3}\d{2})([A-Z]{3})([A-Z]{3})", event_ticker or "")
    if not m:
        return None
    return GameRef(sport, m.group(1) + m.group(2) + m.group(3), event_ticker, m.group(2), m.group(3))


def _int(v) -> int | None:
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


@dataclass(slots=True)
class GameState:
    milestone_id: str
    status: str | None
    period: int | None
    clock: str | None
    away_score: int | None
    home_score: int | None
    possession: str | None
    last_play: str | None
    provider: str | None
    delayed: bool
    winner: str | None
    src_updated_ms: int | None       # details.last_updated_ts
    src_event_ms: int | None         # details.last_event_created_ts
    src_score_ms: int | None         # details.score_last_updated_ts
    last_play_id: str | None         # txodds_last_play_id (changes -> new pbp)
    seq: int | None                  # txodds_seq
    player_stats: dict[str, dict] = field(default_factory=dict)

    def score_tuple(self) -> tuple:
        return (self.status, self.period, self.clock, self.away_score, self.home_score,
                self.possession, self.last_play)


def _sec_to_ms(v) -> int | None:
    i = _int(v)
    return i * 1000 if i else None


def parse_live(entry: dict) -> GameState:
    """One element of /live_data/batch `live_datas` (or /live_data/milestone `live_data`)."""
    d = entry.get("details") or {}
    stats = {}
    for pid, raw in (d.get("player_stats") or {}).items():
        stats[pid] = player_line(raw)
    return GameState(
        milestone_id=entry.get("milestone_id"),
        status=d.get("status"),
        period=_int(d.get("period")),
        clock=d.get("period_remaining_time"),
        away_score=_int(d.get("away_points")),
        home_score=_int(d.get("home_points")),
        possession=d.get("possession"),
        last_play=d.get("last_play"),
        provider=d.get("provider"),
        delayed=bool(d.get("live_data_delayed")),
        winner=d.get("winner") or None,
        src_updated_ms=_sec_to_ms(d.get("last_updated_ts")),
        src_event_ms=_sec_to_ms(d.get("last_event_created_ts")),
        src_score_ms=_sec_to_ms(d.get("score_last_updated_ts")),
        last_play_id=str(d["txodds_last_play_id"]) if d.get("txodds_last_play_id") is not None else None,
        seq=_int(d.get("txodds_seq")),
        player_stats=stats,
    )


def player_line(raw: dict) -> dict:
    out: dict = {col: _int(raw.get(k)) for k, col in STAT_FIELDS.items()}
    for col in STAT_FIELDS.values():
        if out[col] is None:
            out[col] = 0
    out["pra"] = out["points"] + out["rebounds"] + out["assists"]
    out["starter"] = 1 if raw.get("starter") else 0
    return out


def double_digit_cats(line: dict) -> int:
    return sum(1 for k in ("points", "rebounds", "assists", "steals", "blocks") if (line.get(k) or 0) >= 10)


def stat_value(line: dict, stat: str) -> int:
    if stat == "double_double":
        return 1 if double_digit_cats(line) >= 2 else 0
    if stat == "triple_double":
        return 1 if double_digit_cats(line) >= 3 else 0
    return int(line.get(stat) or 0)


FINAL_STATUSES = {"closed", "complete", "completed", "final", "finished", "ended"}


def is_final(status: str | None) -> bool:
    return (status or "").lower() in FINAL_STATUSES


# -- play-by-play -------------------------------------------------------------

@dataclass(slots=True)
class Play:
    play_id: str
    seq: int | None
    period: int | None
    clock: str | None
    event_type: str | None
    team_id: str | None
    description: str | None
    away_score: int | None
    home_score: int | None
    wall_ms: int | None
    player: str | None      # abbreviated name as printed ("T.Camara"), first actor


# First-named player in the description: "T.Camara makes ...", "Defensive
# rebound by S.Cissoko.", "Shooting foul on J.Morant.", "J.Jackson Jr. makes".
_ACTOR = re.compile(
    r"^(?:(?:Defensive|Offensive) rebound by |(?:Personal|Shooting|Offensive|Technical|Flagrant) foul on )?"
    r"([A-Z][A-Za-z'\-]*\.[A-Z][^ ,()]*(?: (?:Jr|Sr|II|III|IV)\.?)?)"
)


def actor(description: str | None) -> str | None:
    if not description:
        return None
    m = _ACTOR.match(description)
    if not m:
        return None
    name = m.group(1)
    if name.endswith(".") and not name.endswith(("Jr.", "Sr.")) or name.endswith(".."):
        name = name[:-1]  # sentence-ending period
    return name


def parse_pbp(game_stats: dict | None) -> list[Play]:
    out: list[Play] = []
    periods = ((game_stats or {}).get("pbp") or {}).get("periods") or []
    for p in periods:
        pn = _int(p.get("period_number"))
        for e in p.get("events") or []:
            pid = e.get("play_id")
            if pid is None:
                continue
            out.append(Play(
                play_id=str(pid),
                seq=_int(e.get("sequence")),
                period=pn,
                clock=e.get("clock"),
                event_type=e.get("event_type"),
                team_id=e.get("attribution") or None,
                description=e.get("description"),
                away_score=_int(e.get("away_points")),
                home_score=_int(e.get("home_points")),
                wall_ms=_sec_to_ms(e.get("wall_clock")),
                player=actor(e.get("description")),
            ))
    out.sort(key=lambda x: (x.seq is None, x.seq or 0))
    return out


# -- prop markets -------------------------------------------------------------

@dataclass(slots=True)
class PropLine:
    ticker: str
    event_ticker: str
    series: str
    stat: str
    player_id: str | None
    team_id: str | None
    player_name: str | None
    line: int | None          # N in "N+" (market resolves YES at >= N)
    title: str | None
    status: str | None


def parse_prop_market(m: dict, series: str) -> PropLine | None:
    stat = prop_stat_for_series(series)
    if not stat:
        return None
    cs = m.get("custom_strike") or {}
    title = m.get("title") or ""
    name = (m.get("yes_sub_title") or title).split(":")[0].strip() or None
    line = None
    fs = m.get("floor_strike")
    if fs is not None:
        try:
            line = int(float(fs) + 0.5)
        except (TypeError, ValueError):
            line = None
    if line is None:
        mm = re.search(r"(\d+)\+", title)
        line = int(mm.group(1)) if mm else (1 if stat in ("double_double", "triple_double") else None)
    return PropLine(
        ticker=m["ticker"], event_ticker=m.get("event_ticker", ""), series=series, stat=stat,
        player_id=cs.get("basketball_player"), team_id=cs.get("basketball_team"),
        player_name=name, line=line, title=title or None, status=m.get("status"),
    )
