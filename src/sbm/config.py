"""Settings, read from environment variables (optionally a .env file)."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

KALSHI_HOSTS = {
    "prod": {
        "rest": "https://external-api.kalshi.com/trade-api/v2",
        "ws": "wss://external-api-ws.kalshi.com/trade-api/ws/v2",
    },
    "demo": {
        "rest": "https://external-api.demo.kalshi.co/trade-api/v2",
        "ws": "wss://external-api-ws.demo.kalshi.co/trade-api/ws/v2",
    },
}


def _load_dotenv(path: Path) -> None:
    """Minimal .env loader so we don't need python-dotenv. Real env wins."""
    if not path.exists():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def _env_float(name: str, default: float) -> float:
    return float(os.environ.get(name, default))


# Logged by default: game lines plus the main prop stats. Logging every prop
# series (steals, blocks, double-doubles...) roughly doubles disk growth on a
# 55 GB server. Set SBM_MARKET_KINDS to override ("prop_*" for all props, or an
# empty value for everything).
DEFAULT_MARKET_KINDS = "game,spread,total,prop_points,prop_rebounds,prop_assists,prop_threes,prop_pra"


@dataclass(slots=True)
class Settings:
    sports: list[str] = field(default_factory=lambda: ["nba"])
    # Market groups to log, by kind ("game", "prop_points") or prefix
    # ("prop_*"). Empty = every group in the sport registry.
    market_kinds: list[str] = field(default_factory=list)
    db_path: Path = Path("data/market_data.sqlite3")

    kalshi_env: str = "prod"
    kalshi_api_key_id: str | None = None
    kalshi_private_key_path: Path | None = None
    kalshi_private_key_pem: str | None = None

    # Only track markets whose game is within this many hours from now
    # (and games that started up to `lookback_hours` ago and are still open).
    lookahead_hours: float = 48.0
    lookback_hours: float = 6.0
    discovery_interval_s: float = 300.0  # re-scan for new / closed markets
    # Full order book written to disk at least this often per market. In
    # streaming mode deltas are stored too, so this is just a checkpoint.
    snapshot_interval_s: float = 60.0
    # Polling mode (no API key): how often each market's book is fetched.
    poll_interval_s: float = 10.0
    poll_trades_interval_s: float = 15.0
    max_requests_per_s: float = 8.0  # stay well under Kalshi's read limits

    @property
    def kalshi_rest_url(self) -> str:
        return KALSHI_HOSTS[self.kalshi_env]["rest"]

    @property
    def kalshi_ws_url(self) -> str:
        return KALSHI_HOSTS[self.kalshi_env]["ws"]

    @property
    def has_kalshi_credentials(self) -> bool:
        return bool(
            self.kalshi_api_key_id
            and (self.kalshi_private_key_path or self.kalshi_private_key_pem)
        )

    @classmethod
    def from_env(cls, dotenv: Path | None = Path(".env")) -> "Settings":
        if dotenv:
            _load_dotenv(dotenv)
        env = os.environ
        kalshi_env = env.get("KALSHI_ENV", "prod").lower()
        if kalshi_env not in KALSHI_HOSTS:
            raise ValueError(f"KALSHI_ENV must be one of {list(KALSHI_HOSTS)}")
        key_path = env.get("KALSHI_PRIVATE_KEY_PATH")
        return cls(
            sports=[s.strip().lower() for s in env.get("SBM_SPORTS", "nba").split(",") if s.strip()],
            market_kinds=[k.strip() for k in env.get("SBM_MARKET_KINDS", DEFAULT_MARKET_KINDS).split(",") if k.strip()],
            db_path=Path(env.get("SBM_DB_PATH", "data/market_data.sqlite3")),
            kalshi_env=kalshi_env,
            kalshi_api_key_id=env.get("KALSHI_API_KEY_ID") or None,
            kalshi_private_key_path=Path(key_path).expanduser() if key_path else None,
            kalshi_private_key_pem=env.get("KALSHI_PRIVATE_KEY") or None,
            lookahead_hours=_env_float("SBM_LOOKAHEAD_HOURS", 48.0),
            lookback_hours=_env_float("SBM_LOOKBACK_HOURS", 6.0),
            discovery_interval_s=_env_float("SBM_DISCOVERY_INTERVAL_S", 300.0),
            snapshot_interval_s=_env_float("SBM_SNAPSHOT_INTERVAL_S", 60.0),
            poll_interval_s=_env_float("SBM_POLL_INTERVAL_S", 10.0),
            poll_trades_interval_s=_env_float("SBM_POLL_TRADES_INTERVAL_S", 15.0),
            max_requests_per_s=_env_float("SBM_MAX_REQUESTS_PER_S", 8.0),
        )
