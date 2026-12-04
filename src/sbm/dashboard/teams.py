"""NBA team reference data and logo/headshot images for the dashboard.

Kalshi identifies teams by a three-letter code inside each ticker
(KXNBAGAME-26DEC04LALBOS-LAL). This maps those codes to full names, colours
and ESPN's image slugs. Images are fetched from ESPN's CDN by the server the
first time they're needed, cached on disk under data/img, and served from
there, so the phone never talks to ESPN and pictures still load if ESPN is
slow. If a download fails, a monogram badge in team colours is served instead.

Only ids that pass strict validation (a known team code, or a numeric ESPN
player id) ever become URLs, so the image route can't be used to make the
server fetch arbitrary addresses.
"""

from __future__ import annotations

import logging
import re
import time
import urllib.request
from pathlib import Path

log = logging.getLogger(__name__)

# code: (city/short name, nickname, ESPN slug, primary colour, secondary colour)
NBA_TEAMS: dict[str, tuple[str, str, str, str, str]] = {
    "ATL": ("Atlanta", "Hawks", "atl", "#E03A3E", "#26282A"),
    "BKN": ("Brooklyn", "Nets", "bkn", "#000000", "#FFFFFF"),
    "BOS": ("Boston", "Celtics", "bos", "#007A33", "#BA9653"),
    "CHA": ("Charlotte", "Hornets", "cha", "#1D1160", "#00788C"),
    "CHI": ("Chicago", "Bulls", "chi", "#CE1141", "#000000"),
    "CLE": ("Cleveland", "Cavaliers", "cle", "#860038", "#FDBB30"),
    "DAL": ("Dallas", "Mavericks", "dal", "#00538C", "#B8C4CA"),
    "DEN": ("Denver", "Nuggets", "den", "#0E2240", "#FEC524"),
    "DET": ("Detroit", "Pistons", "det", "#C8102E", "#1D42BA"),
    "GSW": ("Golden State", "Warriors", "gs", "#1D428A", "#FFC72C"),
    "HOU": ("Houston", "Rockets", "hou", "#CE1141", "#000000"),
    "IND": ("Indiana", "Pacers", "ind", "#002D62", "#FDBB30"),
    "LAC": ("LA", "Clippers", "lac", "#C8102E", "#1D428A"),
    "LAL": ("Los Angeles", "Lakers", "lal", "#552583", "#FDB927"),
    "MEM": ("Memphis", "Grizzlies", "mem", "#5D76A9", "#12173F"),
    "MIA": ("Miami", "Heat", "mia", "#98002E", "#F9A01B"),
    "MIL": ("Milwaukee", "Bucks", "mil", "#00471B", "#EEE1C6"),
    "MIN": ("Minnesota", "Timberwolves", "min", "#0C2340", "#78BE20"),
    "NOP": ("New Orleans", "Pelicans", "no", "#0C2340", "#C8102E"),
    "NYK": ("New York", "Knicks", "ny", "#006BB6", "#F58426"),
    "OKC": ("Oklahoma City", "Thunder", "okc", "#007AC1", "#EF3B24"),
    "ORL": ("Orlando", "Magic", "orl", "#0077C0", "#C4CED4"),
    "PHI": ("Philadelphia", "76ers", "phi", "#006BB6", "#ED174C"),
    "PHX": ("Phoenix", "Suns", "phx", "#1D1160", "#E56020"),
    "POR": ("Portland", "Trail Blazers", "por", "#E03A3E", "#000000"),
    "SAC": ("Sacramento", "Kings", "sac", "#5A2D81", "#63727A"),
    "SAS": ("San Antonio", "Spurs", "sa", "#C4CED4", "#000000"),
    "TOR": ("Toronto", "Raptors", "tor", "#CE1141", "#000000"),
    "UTA": ("Utah", "Jazz", "utah", "#002B5C", "#F9A01B"),
    "WAS": ("Washington", "Wizards", "wsh", "#002B5C", "#E31837"),
}

TEAM_LOGO_URL = "https://a.espncdn.com/i/teamlogos/nba/500/{slug}.png"
# Official logos and headshots hosted by Kalshi; URLs come from the live feed's
# live_teams / live_players tables and must stay on this host.
KALSHI_ASSETS = "https://assets.kalshi.com/"
PLAYER_HEADSHOT_URL = "https://a.espncdn.com/i/headshots/nba/players/full/{id}.png"
RETRY_AFTER_S = 6 * 3600  # don't hammer ESPN for an image that failed recently
MAX_BYTES = 2_000_000
_PLAYER_ID = re.compile(r"^\d{1,12}$")
_UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")


def image_type(body: bytes) -> str | None:
    if body.startswith(b"\x89PNG"):
        return "image/png"
    if body[:4] == b"RIFF" and body[8:12] == b"WEBP":
        return "image/webp"
    if body.startswith(b"\xff\xd8"):
        return "image/jpeg"
    return None


def team_info(code: str | None) -> dict | None:
    if not code or code.upper() not in NBA_TEAMS:
        return None
    city, nick, _slug, c1, c2 = NBA_TEAMS[code.upper()]
    return {"code": code.upper(), "city": city, "name": nick, "full_name": f"{city} {nick}",
            "color": c1, "color2": c2, "logo": f"/img/team/{code.upper()}.png"}


def team_from_ticker(ticker: str) -> dict | None:
    """KXNBAGAME-26DEC04LALBOS-LAL -> Lakers."""
    return team_info(ticker.rsplit("-", 1)[-1]) if "-" in ticker else None


def teams_from_game_key(key: str) -> tuple[dict | None, dict | None]:
    """26DEC04LALBOS -> (away, home)."""
    codes = key[7:]
    return team_info(codes[:3]), team_info(codes[3:6])


def monogram_svg(label: str, color: str = "#334155", color2: str = "#ffffff") -> bytes:
    label = re.sub(r"[^A-Za-z0-9]", "", label)[:3].upper() or "?"
    return (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 100 100">'
        f'<circle cx="50" cy="50" r="48" fill="{color}"/>'
        f'<text x="50" y="50" dy=".35em" text-anchor="middle" font-family="-apple-system,Helvetica,Arial"'
        f' font-weight="700" font-size="{34 if len(label) > 2 else 40}" fill="{color2}">{label}</text></svg>'
    ).encode()


class ImageCache:
    """Disk cache for team logos and player headshots."""

    def __init__(self, root: Path, fetch=None):
        self.root = Path(root)
        self._fetch = fetch or self._download

    @staticmethod
    def _download(url: str) -> bytes:
        req = urllib.request.Request(url, headers={"User-Agent": "sbm-dashboard/0.1"})
        with urllib.request.urlopen(req, timeout=8) as r:
            if r.status != 200 or not r.headers.get("Content-Type", "").startswith("image/"):
                raise OSError(f"bad response {r.status}")
            return r.read(MAX_BYTES + 1)

    def _get(self, kind: str, key: str, url: str) -> bytes | None:
        path = self.root / kind / f"{key}.img"
        failed = path.with_suffix(".failed")
        if path.exists():
            return path.read_bytes()
        if failed.exists() and time.time() - failed.stat().st_mtime < RETRY_AFTER_S:
            return None
        try:
            body = self._fetch(url)
            if not body or len(body) > MAX_BYTES or not image_type(body):
                raise OSError("not an image")
        except Exception as e:  # network, HTTP, or bad content: fall back
            log.info("Image fetch failed for %s: %s", url, e)
            path.parent.mkdir(parents=True, exist_ok=True)
            failed.touch()
            return None
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_bytes(body)
        tmp.replace(path)
        failed.unlink(missing_ok=True)
        return body

    def team_logo(self, code: str, kalshi_url: str | None = None) -> tuple[bytes, str]:
        """Kalshi's official logo when the live feed knows it, else ESPN's."""
        code = code.upper()
        if code not in NBA_TEAMS:
            return monogram_svg(code), "image/svg+xml"
        city, nick, slug, c1, c2 = NBA_TEAMS[code]
        body = None
        if kalshi_url and kalshi_url.startswith(KALSHI_ASSETS):
            body = self._get("team", f"k-{code}", kalshi_url)
        if body is None:
            body = self._get("team", code, TEAM_LOGO_URL.format(slug=slug))
        return (body, image_type(body)) if body else (monogram_svg(code, c1, "#ffffff"), "image/svg+xml")

    def player_headshot(self, player_id: str, initials: str = "", kalshi_url: str | None = None
                        ) -> tuple[bytes, str]:
        """Kalshi headshot (player uuid) or ESPN headshot (numeric id)."""
        body = None
        if _UUID.match(player_id) and kalshi_url and kalshi_url.startswith(KALSHI_ASSETS):
            body = self._get("player", player_id, kalshi_url)
        elif _PLAYER_ID.match(player_id):
            body = self._get("player", player_id, PLAYER_HEADSHOT_URL.format(id=player_id))
        if body:
            return body, image_type(body)
        return monogram_svg(initials or "?"), "image/svg+xml"
