"""News event type. One row in `news_events` = one change seen in a source."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(slots=True)
class NewsEvent:
    sport: str
    source: str  # nba_injury_report | nba_lineups | espn_injuries | bluesky
    kind: str  # injury | lineup | team_report | social
    detected_ms: int  # when our watcher first saw it (server clock, NTP synced)
    ts_ms: int | None = None  # when the source says it was published, if known
    event_key: str = ""  # stable id of the thing that changed (game|team|player)
    team: str | None = None  # NBA tricode (same codes Kalshi uses)
    player: str | None = None  # display name, "First Last"
    player_id: str | None = None  # NBA personId when known
    game_id: str | None = None  # NBA gameId when known
    game_date: str | None = None  # YYYY-MM-DD, US Eastern (matches Kalshi tickers)
    matchup: str | None = None  # "AWY@HOM"
    status: str | None = None  # out, doubtful, questionable, probable, available, starting, bench, inactive, removed, ...
    prev_status: str | None = None
    detail: str | None = None  # reason / expected vs confirmed / comment
    headline: str = ""
    url: str | None = None
    is_baseline: bool = False  # first sight of this source's state, not a real change
    raw: dict = field(default_factory=dict)
