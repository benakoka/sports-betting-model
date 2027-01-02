"""HTTP server for the dashboard (standard library only).

  GET /                 the phone app (static files in ./static)
  GET /api/summary      everything the home screen needs in one call
  GET /api/health       logger, storage and news-source health
  GET /api/games        games with lines and model predictions
  GET /api/props        player prop markets with prop predictions
  GET /api/news         latest news events
  GET /api/history?ticker=...&hours=24   price history for one market
  GET /api/bot          trading state (placeholder until the bot exists)
  GET /api/app          everything the phone app shows (games, props, news, paper account)
  GET /api/paper        paper-trading account;  POST /api/paper {"action": pause|resume|reset}
  GET /img/team/<KALSHI_CODE>.png     team logo (cached from ESPN, monogram fallback)
  GET /img/player/<ESPN_ID>.png?i=AB  player headshot (cached, initials fallback)
  GET /api/ping         is everything working (data ages, problems, outages; no bets or money)
  GET  /api/auth        PIN lock state;  POST /api/setup, /api/login, /api/logout

Everything except the PIN screen, icons and manifest (and /api/ping if PING_PUBLIC) needs the session cookie
from a correct 6-digit PIN (see auth.py), so the site can be published with
`tailscale funnel` without a VPN on the phone. The PIN can only be created
when the request did not come through Funnel.

Binds to 127.0.0.1 by default. `tailscale serve` publishes it over HTTPS to
the tailnet only. As a second guard, requests from anything other than
localhost or a Tailscale address (100.64.0.0/10, fd7a:115c:a1e0::/48) are
refused, so a firewall mistake can't expose it to the internet.
"""

from __future__ import annotations

import gzip
import ipaddress
import json
import logging
import mimetypes
import sqlite3
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from . import auth as pin_auth
from .. import watch
from . import data, live_view, paper, spots
from .teams import ImageCache

log = logging.getLogger(__name__)
STATIC = Path(__file__).parent / "static"
ALLOWED_NETS = [
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("100.64.0.0/10"),  # Tailscale IPv4
    ipaddress.ip_network("fd7a:115c:a1e0::/48"),  # Tailscale IPv6
]
mimetypes.add_type("application/manifest+json", ".webmanifest")
COMPRESSIBLE = {"application/json", "text/html", "text/css", "text/javascript", "application/javascript",
                "image/svg+xml", "application/manifest+json"}
PUBLIC = {"/login.html", "/manifest.webmanifest", "/icon-180.png", "/icon-192.png", "/icon-512.png", "/sw.js"}


# /api/ping answers without the PIN, for a daily check from outside (Ben OK'd it
# Jan 2, 2027). Keep money and bets out of it.
PING_PUBLIC = True


def client_allowed(addr: str) -> bool:
    try:
        ip = ipaddress.ip_address(addr.split("%")[0])
    except ValueError:
        return False
    if getattr(ip, "ipv4_mapped", None):
        ip = ip.ipv4_mapped
    return any(ip in net for net in ALLOWED_NETS)


class App:
    def __init__(self, db_path: Path, sport: str = "nba", kalshi_key_expires_ms: int | None = None,
                 sample_growth: bool = True):
        self.db_path = Path(db_path)
        self.sport = sport
        self.kalshi_key_expires_ms = kalshi_key_expires_ms
        self.growth = data.GrowthTracker(self.db_path)
        self.images = ImageCache(self.db_path.parent / "img")
        self.prices = live_view.PropPrices(self.db_path)
        self.auth = pin_auth.PinAuth(self.db_path.parent / "dashboard_auth.json")
        # /api/app takes seconds to build on the small server (more while a model
        # refresh hogs the CPU), and the phone gives up after 15 s. A background
        # thread keeps a fresh copy so requests answer at once.
        self._app_cache: tuple[float, object] | None = None
        self._app_lock = threading.Lock()
        self._app_wake = threading.Event()
        self._app_stop = threading.Event()
        self._app_cached = bool(sample_growth)  # tests build fresh every call
        self._app_last_request = 0.0
        # The first build after a restart (every deploy) can take minutes on a busy
        # server, so show the last copy saved by the previous run until it's done.
        self._app_build = threading.Lock()
        self._app_scores: tuple[float, object, object] = (0.0, None, None)
        self._app_saved_at = 0.0
        self._app_file = self.db_path.parent / "app_cache.json"
        if self._app_cached:
            self._load_app_cache()
        if sample_growth:
            self.prices.start()
        if sample_growth:
            self.growth.start()
            threading.Thread(target=self._app_loop, name="app-cache", daemon=True).start()

    APP_REFRESH_S = 15.0   # while someone has the app open
    APP_IDLE_S = 300.0     # no request for this long: rebuild slowly instead
    APP_IDLE_REFRESH_S = 120.0  # so the first open after a while is at most ~2 min old

    def _app_loop(self) -> None:
        last_build = took = 0.0
        while not self._app_stop.is_set():
            idle = time.monotonic() - self._app_last_request > self.APP_IDLE_S
            every = self.APP_IDLE_REFRESH_S if idle else self.APP_REFRESH_S
            # When builds are slow the server is short of CPU: leave most of it to the price feed.
            every = max(every, min(2 * took, 60.0))
            if last_build == 0.0 or time.monotonic() - last_build >= every or self._app_wake.is_set():
                self._app_wake.clear()
                started = time.monotonic()
                try:
                    with self._app_build:
                        self.refresh_app()
                except Exception:
                    log.exception("app cache refresh failed")
                last_build = time.monotonic()
                took = last_build - started
            self._app_wake.wait(min(every, self.APP_REFRESH_S))

    APP_SAVE_S = 60.0
    APP_SAVED_MAX_AGE_S = 1800.0

    def _load_app_cache(self) -> None:
        try:
            out = json.loads(self._app_file.read_text())
            age = data.now_ms() - out["now_ms"]
        except (OSError, ValueError, KeyError, TypeError):
            return
        if 0 <= age < self.APP_SAVED_MAX_AGE_S * 1000:
            self._app_cache = (time.monotonic(), out)

    def _save_app_cache(self, out: object) -> None:
        if time.monotonic() - self._app_saved_at < self.APP_SAVE_S and self._app_saved_at:
            return
        self._app_saved_at = time.monotonic()
        try:
            tmp = self._app_file.with_suffix(".tmp")
            tmp.write_text(json.dumps(out, default=str))
            tmp.replace(self._app_file)
        except OSError as e:
            log.info("Could not save the app copy: %s", e)

    def refresh_app(self) -> object:
        con = data.connect_ro(self.db_path)
        try:
            out = self._build_app(con)
        finally:
            con.close()
        with self._app_lock:
            self._app_cache = (time.monotonic(), out)
        if self._app_cached:
            self._save_app_cache(out)
        return out

    def invalidate_app(self) -> None:
        """Rebuild soon (after a command from the app), without blocking."""
        self._app_wake.set()

    def cached_app(self) -> object:
        """The latest built copy, however old (the phone gives up at 15 s, so
        never make a request wait for a build when there's anything to show);
        a request after an idle spell wakes the faster rebuilds."""
        idle = time.monotonic() - self._app_last_request > self.APP_IDLE_S
        self._app_last_request = time.monotonic()
        with self._app_lock:
            c = self._app_cache if self._app_cached else None
        if c is None:
            # One build at a time: each waiting phone starting its own only slows them all.
            with self._app_build:
                with self._app_lock:
                    c = self._app_cache if self._app_cached else None
                return c[1] if c else self.refresh_app()
        if idle:
            self._app_wake.set()
        return c[1]

    SCORES_REFRESH_S = 3.0

    def _fresh_app(self, con: sqlite3.Connection) -> object:
        """The cached copy with up-to-the-second scores."""
        out = self.cached_app()
        at, src, fresh = self._app_scores
        if src is out and time.monotonic() - at < self.SCORES_REFRESH_S:
            return fresh
        try:
            games = live_view.with_fresh_scores(con, out["games"])
        except (sqlite3.Error, KeyError, TypeError):  # keep the slightly older scores
            log.exception("score refresh failed")
            return out
        if all(a is b for a, b in zip(games, out["games"])):
            fresh = out
        else:
            fresh = {**out, "games": games}
        self._app_scores = (time.monotonic(), out, fresh)
        return fresh

    def route(self, path: str, query: dict[str, list[str]]) -> object:
        con = data.connect_ro(self.db_path)
        try:
            if path == "/api/health":
                return self._health(con)
            if path == "/api/games":
                return data.games(con, self.sport)
            if path == "/api/props":
                return data.props(con, self.sport)
            if path == "/api/news":
                return data.news(con, self.sport)
            if path == "/api/bot":
                return data.bot(con)
            if path == "/api/history":
                ticker = (query.get("ticker") or [""])[0]
                hours = float((query.get("hours") or ["24"])[0])
                return data.history(con, ticker, hours=min(max(hours, 0.5), 168))
            if path == "/api/game":
                return live_view.game_detail(con, (query.get("key") or [""])[0])
            if path == "/api/app":
                return self._fresh_app(con)
            if path == "/api/paper":
                return paper.view(con, self.db_path.parent, live_view.board(con, self.sport))
            if path == "/api/summary":
                return {
                    "health": self._health(con),
                    "games": data.games(con, self.sport),
                    "props": data.props(con, self.sport),
                    "news": data.news(con, self.sport),
                    "bot": data.bot(con),
                }
        finally:
            con.close()
        raise KeyError(path)

    def _build_app(self, con: sqlite3.Connection) -> dict:
        games = live_view.board(con, self.sport)
        health = self._health(con)
        pv = paper.view(con, self.db_path.parent, games)
        health["alerts"] += paper.alerts(pv, data.now_ms())
        props = live_view.props(con, self.prices, self.sport)
        try:
            self._order_history(con, pv, props, games)
        except Exception:  # the last-5 bars are a nice-to-have
            log.exception("order history failed")
        try:
            best = spots.spots(con, games, props, pv, data.now_ms())
        except Exception:  # never let the spots panel take the app down
            log.exception("best spots failed")
            best = []
        return {
            "now_ms": data.now_ms(),
            "health": health,
            "games": games,
            "props": props,
            "news": data.news(con, self.sport, limit=40),
            "paper": pv,
            "spots": best,
        }

    def _order_history(self, con: sqlite3.Connection, pv: dict, props: list[dict], games: list[dict]) -> None:
        """For each waiting order: the last 5 games of its player stat (or team
        margin), the line, and what buying now at Kalshi's ask would cost."""
        from ..paper import fees as F
        from ..paper.market import DbMarketData
        from . import history

        if not pv or not pv.get("exists"):
            return
        by_ticker = {p["ticker"]: p for p in props}
        md = DbMarketData(con)
        md.now_ms = data.now_ms()
        cmds = {c.get("order_id"): c.get("action") for c in paper.read_commands(self.db_path.parent)
                if data.now_ms() - int(c.get("ms") or 0) < 600_000}
        sells = {c.get("position_id") for c in paper.read_commands(self.db_path.parent)
                 if c.get("action") == "sell" and data.now_ms() - int(c.get("ms") or 0) < 600_000}
        for p in pv.get("open") or []:
            # Cash out now: walk our side's bids (same rule as the engine), taker fee.
            p["pending"] = "sell" if p.get("id") in sells else None
            tk, side, n = p.get("ticker") or "", p.get("side") or "yes", p.get("count") or 0
            book = md.book(tk)
            bids = book.bids(side) if book else []
            if bids and n:
                left, levels = n, []
                for price, size in bids:
                    if price < bids[0][0] - 0.02 - 1e-9 or left <= 0:
                        break
                    q = min(left, int(size + 1e-9))
                    if q > 0:
                        levels.append((price, q))
                        left -= q
                if levels:
                    gross = sum(a * b for a, b in levels)
                    fee = F.order_fee(levels, maker=False, maker_fee_series=F.has_maker_fee(tk))
                    sold = n - left
                    p["sell_now"] = {"count": sold, "price": round(gross / sold, 4), "gross": round(gross, 2),
                                     "fee": round(fee, 2), "net": round(gross - fee, 2),
                                     "pnl": round(gross - fee - (p.get("cost") or 0) * sold / n
                                                  - (p.get("fees") or 0) * sold / n, 2)}
            if book is not None:
                b, a = book.best_bid(side), book.best_ask(side)
                if b is not None and a is not None:
                    p["hold_value"] = round((b + a) / 2 * n, 2)
        for o in pv.get("orders") or []:
            o["pending"] = cmds.get(o.get("id"))
            tk = o.get("ticker") or ""
            stat = paper.prop_stat(o)
            pr = by_ticker.get(tk) or {}
            if stat:
                line = pr.get("line") if pr.get("line") is not None else paper.prop_line(con, o)
                o["hist"] = {"kind": "prop", "stat": stat, "label": live_view.STAT_LABEL.get(stat, stat),
                             "line": line, "games": history.player_games(
                                 con, o.get("player_name") or pr.get("player"), o.get("player_id"), stat,
                                 before=o.get("game_day"))}
            else:
                code = tk.rsplit("-", 1)[-1]
                o["hist"] = {"kind": "game", "stat": "margin", "label": "margin", "line": 0,
                             "games": history.team_games(con, code)}
            book = md.book(tk)
            ask = book.best_ask(o.get("side") or "yes") if book else None
            o["ask_now"] = ask
            left = o.get("left") or 0
            if ask is not None and left:
                fee = F.order_fee([(ask, left)], maker=False, maker_fee_series=F.has_maker_fee(tk))
                o["cost_now"] = round(ask * left + fee, 2)

    def _health(self, con: sqlite3.Connection) -> dict:
        h = data.health(con, self.db_path, self.growth, self.kalshi_key_expires_ms)
        h["live_feed"] = live_view.feed_status(con)
        h["alerts"] += live_view.feed_alerts(
            h["live_feed"], any(g["state"] == "live" for g in live_view.live_games(con).values()), data.now_ms())
        h["prop_prices"] = {"markets": len(self.prices.markets), "last_ok_ms": self.prices.last_ok_ms,
                            "last_error": self.prices.last_error, "players": len(self.prices.players)}
        recent = [t for t in self.prices._player_failed.values() if time.time() - t < 3600]
        if len(recent) >= 5:  # photos/names would fall back to initials: say so instead of failing quietly
            h.setdefault("alerts", []).append(
                {"level": "warn", "text": f"Couldn't load {len(recent)} player photos from Kalshi in the last hour."})
        return h

    def image(self, kind: str, name: str, initials: str) -> tuple[bytes, str]:
        con = data.connect_ro(self.db_path)
        try:
            if kind == "team":
                return self.images.team_logo(name, live_view.team_logo_url(con, name))
            url = live_view.player_image_url(con, name, self.prices)
            if not url:  # not looked up yet (e.g. just after a restart): ask Kalshi now
                url = (self.prices.lookup_player(name) or {}).get("image_url")
            return self.images.player_headshot(name, initials, url)
        finally:
            con.close()


def make_handler(app: App) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        server_version = "sbm-dashboard"

        def log_message(self, fmt: str, *args) -> None:  # route to logging, not stderr
            log.debug("%s " + fmt, self.client_address[0], *args)

        def _send(self, code: int, body: bytes, ctype: str, cache: str = "no-store",
                  cookie: str | None = None) -> None:
            # /api/app is ~0.5-1 MB of JSON every 10 s while a game is live; gzip cuts it ~10x.
            if (len(body) > 1024 and "gzip" in (self.headers.get("Accept-Encoding") or "")
                    and ctype.split(";")[0] in COMPRESSIBLE):
                body = gzip.compress(body, compresslevel=5)
                gz = True
            else:
                gz = False
            self.send_response(code)
            if cookie:
                self.send_header("Set-Cookie", cookie)
            if gz:
                self.send_header("Content-Encoding", "gzip")
                self.send_header("Vary", "Accept-Encoding")
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", cache)
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("X-Frame-Options", "DENY")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, code: int, obj: object, cookie: str | None = None) -> None:
            self._send(code, json.dumps(obj, default=str).encode(), "application/json", cookie=cookie)

        def _token(self) -> str | None:
            return pin_auth.token_from(self.headers.get("Cookie"))

        def _static(self, name: str) -> None:
            target = (STATIC / name).resolve()
            if STATIC.resolve() not in target.parents or not target.is_file():
                self._send(404, b"not found", "text/plain")
                return
            ctype = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
            cache = "no-cache" if target.suffix in (".html", ".js", ".webmanifest") else "max-age=86400"
            self._send(200, target.read_bytes(), ctype, cache)

        def do_POST(self) -> None:  # noqa: N802
            if not client_allowed(self.client_address[0]):
                self._send(403, b"forbidden", "text/plain")
                return
            path = urlparse(self.path).path
            try:
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(n)) if 0 < n <= 1024 else {}
                if self.headers.get("Content-Type", "").split(";")[0] != "application/json" or not isinstance(body, dict):
                    raise ValueError("bad request")
            except ValueError:
                self._json(400, {"error": "bad request"})
                return
            pin = body.get("pin")
            if path == "/api/setup":
                if self.headers.get("Tailscale-Funnel-Request"):
                    self._json(403, {"error": "Set the PIN from a device on your Tailscale network"})
                    return
                try:
                    tok = app.auth.setup(pin)
                except PermissionError:
                    self._json(409, {"error": "PIN already set"})
                    return
                except ValueError as e:
                    self._json(400, {"error": str(e)})
                    return
                log.warning("Dashboard PIN created")
                self._json(200, {"ok": True}, cookie=pin_auth.cookie_header(tok))
            elif path == "/api/login":
                tok, st = app.auth.login(pin)
                if tok:
                    self._json(200, {"ok": True}, cookie=pin_auth.cookie_header(tok))
                else:
                    log.warning("Dashboard: wrong PIN (%s)", st)
                    self._json(401, {"ok": False, **st})
            elif path == "/api/paper":
                if not app.auth.check(self._token()):
                    self._json(401, {"error": "locked"})
                    return
                try:
                    if str(body.get("action")) in ("take", "veto", "sell"):
                        cmd = paper.write_command(app.db_path.parent, str(body.get("action")),
                                                  body.get("position_id") if body.get("action") == "sell"
                                                  else body.get("order_id"))
                        log.warning("Paper order command: %s", cmd)
                        app.invalidate_app()
                        self._json(200, {"ok": True, "command": cmd})
                        return
                    acct = (app.route("/api/paper", {}).get("account") or {}).get("id")
                    body_out = paper.write_control(app.db_path.parent, str(body.get("action")), acct,
                                                   float(body.get("start_cash") or 100))
                except (ValueError, TypeError, sqlite3.Error) as e:
                    self._json(400, {"error": str(e)})
                    return
                log.warning("Paper control: %s", body_out)
                app.invalidate_app()
                self._json(200, {"ok": True, "control": body_out})
            elif path == "/api/logout":
                app.auth.logout(self._token())
                self._json(200, {"ok": True}, cookie=pin_auth.cookie_header("", 0))
            else:
                self._json(404, {"error": "not found"})

        def _image(self, url) -> None:
            parts = url.path.split("/")  # ['', 'img', kind, name]
            name = parts[3].rsplit(".", 1)[0] if len(parts) == 4 else ""
            if len(parts) == 4 and parts[2] in ("team", "player"):
                initials = (parse_qs(url.query).get("i") or [""])[0]
                try:
                    body, ctype = app.image(parts[2], name, initials)
                except sqlite3.Error:
                    body, ctype = app.images.team_logo(name) if parts[2] == "team" else \
                        app.images.player_headshot(name, initials)
            else:
                self._send(404, b"not found", "text/plain")
                return
            # Real images are immutable; fallbacks are retried after a while.
            # Initials stand-ins are re-asked soon so a real photo replaces them quickly.
            cache = "max-age=300" if ctype == "image/svg+xml" else "max-age=604800"
            self._send(200, body, ctype, cache)

        def do_GET(self) -> None:  # noqa: N802
            if not client_allowed(self.client_address[0]):
                self._send(403, b"forbidden", "text/plain")
                return
            url = urlparse(self.path)
            if url.path == "/api/auth":
                self._json(200, {**app.auth.status(), "signed_in": app.auth.check(self._token())})
                return
            if url.path == "/api/ping" and (PING_PUBLIC or app.auth.check(self._token())):  # a file written every 5 min, so strangers can't cause load
                out = watch.ping(app.db_path.parent)
                self._json(200 if out else 503, out or {"error": "no check yet"})
                return
            if not app.auth.check(self._token()):
                if url.path in PUBLIC:
                    self._static(url.path.lstrip("/"))
                elif url.path in ("", "/", "/index.html"):
                    self._static("login.html")
                else:
                    self._json(401, {"error": "locked"})
                return
            if url.path.startswith("/img/"):
                self._image(url)
                return
            if url.path.startswith("/api/"):
                try:
                    self._json(200, app.route(url.path, parse_qs(url.query)))
                except KeyError:
                    self._json(404, {"error": "not found"})
                except (sqlite3.Error, ValueError) as e:
                    log.exception("API error on %s", url.path)
                    self._json(503, {"error": str(e)})
                return
            self._static("index.html" if url.path in ("", "/") else url.path.lstrip("/"))

    return Handler


def serve(db_path: Path, host: str = "127.0.0.1", port: int = 8080, sport: str = "nba",
          kalshi_key_expires_ms: int | None = None) -> None:
    app = App(db_path, sport, kalshi_key_expires_ms)
    httpd = ThreadingHTTPServer((host, port), make_handler(app))
    log.info("Dashboard on http://%s:%d (db %s)", host, port, db_path)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        app.growth.stop()
        app.prices.stop()
        httpd.server_close()


def serve_demo(host: str = "127.0.0.1", port: int = 8080) -> None:
    """Serve a fake database (see demo.py) to preview every screen. PIN 123456."""
    import tempfile

    from . import demo

    tmp = Path(tempfile.mkdtemp(prefix="sbm-demo-"))
    built = demo.build(tmp / "market_data.sqlite3")
    app = App(tmp / "market_data.sqlite3", sample_growth=False)
    app.prices.markets.update(built["prices"])
    app.prices.last_ok_ms = data.now_ms()
    app.auth.setup("123456")
    httpd = ThreadingHTTPServer((host, port), make_handler(app))
    log.warning("Demo dashboard on http://%s:%d  (PIN 123456, data in %s)", host, port, tmp)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
