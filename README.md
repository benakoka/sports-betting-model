# sports-betting-model

The long-term goal is a system that trades sports markets automatically, with
a dashboard to watch and control it. Two pieces exist so far:

1. **Market data logger** (below): records Kalshi NBA order books and trades
   so we can backtest strategies, especially limit-order (maker) strategies.
2. **NBA prediction model** ([jump](#nba-prediction-model)): calibrated
   win probabilities for every game, a walk-forward backtest against
   sportsbook closing lines and Kalshi prices, and predictions written to the
   logger's database. Results: [docs/nba_model_report.md](docs/nba_model_report.md).
3. **NBA player prop model** ([jump](#nba-player-props)): P(stat >= N) for
   every Kalshi player prop, backtested against Kalshi's prices. Results:
   [docs/nba_props_report.md](docs/nba_props_report.md).

Why we need our own logger: Kalshi keeps past trades and price candles, but
not past order book depth. Without recorded books there's no honest way to
test whether a resting limit order would have filled.

There is **no order placement code** in this repo.

## What it records

For every NBA moneyline, spread, total and player prop market (points,
rebounds, assists, threes, points+rebounds+assists, steals, blocks,
double-double, triple-double) whose game is within the next 48 hours (or
finished less than 6 hours ago). Props add roughly 500-900 markets per game
night on top of ~190 game markets, so expect several times the disk use;
By default only game lines and the main prop stats are logged
(`game,spread,total,prop_points,prop_rebounds,prop_assists,prop_threes,prop_pra`)
to keep disk growth in check. `SBM_MARKET_KINDS` overrides it, e.g.
`SBM_MARKET_KINDS=game,spread,total` for game markets only, or `game,prop_*` for every prop.

| Table | Contents |
|---|---|
| `markets` | Market metadata: teams, line, status, result, times |
| `book_snapshots` | Full order book, every level, both sides |
| `book_deltas` | Every single book change (streaming mode only) |
| `trades` | Every public trade: price, size, which side was the taker |
| `top_of_book` | Best bid/ask, last price, volume (streaming mode only) |
| `lifecycle` | Market opened / closed / settled events (streaming mode only) |
| `collector_status` | Heartbeat and counters, for a dashboard health panel |

Everything lives in one SQLite file (`data/market_data.sqlite3`, WAL mode),
so a future API or dashboard can read it while the logger keeps writing.
Prices are YES-outcome dollars (0 to 1). A book is two lists of bids: YES bids
and NO bids. A NO bid at `p` is a YES offer at `1 - p`.

## Two modes

| | Polling (no API key) | Streaming (API key) |
|---|---|---|
| How | REST: each market's book every ~10s, trade feed every 15s | Websocket: every change as it happens |
| Books | Stored when changed, plus a checkpoint every 60s | Every delta, plus a full checkpoint every 60s |
| Gaps | Misses moves between polls | Sequence-checked; resyncs on gaps or reconnects |

Kalshi requires a signed connection for the websocket even for public data,
so streaming needs an API key. Polling works today with no account. With ~190
markets in the window, one polling pass takes about 30 seconds at the default
request rate, so in-game books are sampled every ~30s, not every 10s.

## Quick start

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -e '.[dev]'
cp .env.example .env          # optional: add Kalshi key for streaming

sbm markets                   # what would be tracked right now
sbm run                       # start logging (Ctrl-C to stop)
sbm run --duration 300        # or run for 5 minutes
sbm status                    # row counts + heartbeat
pytest                        # tests
```

### Adding a Kalshi API key (for streaming)

1. In Kalshi: Account settings → API keys → create a key. Save the private key
   file it gives you; Kalshi only shows it once.
2. Put it somewhere outside the repo, e.g. `~/.kalshi/private_key.pem`,
   `chmod 600` it.
3. In `.env`: `KALSHI_API_KEY_ID=<key id>` and
   `KALSHI_PRIVATE_KEY_PATH=~/.kalshi/private_key.pem`.

RSA and Ed25519 keys both work. The logger only reads market data with it.

## Layout

```
src/sbm/
  models.py          venue-neutral types (Market, BookSnapshot, Trade, ...)
  sports.py          sport registry: which series to log per sport
  config.py          settings from env vars / .env
  storage.py         SQLite schema + writes
  orderbook.py       rebuild a book from snapshot + deltas (also for backtests)
  collector.py       the logger loop (discovery, stream or poll, checkpoints)
  venues/base.py     Venue interface: everything venue-specific goes behind it
  venues/kalshi/     Kalshi adapter: auth, REST, websocket, payload parsing
  modeling/          prediction models and backtests (see NBA prediction model)
    nba/             NBA data loaders, features, pipeline, CLI
  news/              news watcher (see below)
  live/              live game feed: scores, box scores, play-by-play (see below)
deploy/              systemd units for an always-on server
```

**Adding a sport** = adding an entry to `sports.py` with the venue's series
tickers (check them against Kalshi's `/series` listing; don't guess).
**Adding a venue** = a new folder under `venues/` implementing `Venue`.

## Running it 24/7

It has to run continuously to be useful, so it belongs on a small always-on
Linux server, not a laptop. A 2 GB VPS is plenty (Hetzner, DigitalOcean or
Vultr, roughly $5–10/month). Budget ~40 GB of disk: a test run wrote about
25 MB per hour of live games in polling mode, and streaming writes more.
`deploy/sbm-logger.service` runs it under systemd with automatic restarts.

### Keeping the disk from filling (order book archive)

`sbm-archive.timer` runs `sbm archive run` at 4:15 AM Pacific. It copies
`book_deltas` from before today (Pacific), `book_snapshots` older than 7 days
and `top_of_book` older than 14 days to zstd Parquet under
`data/archive/<table>/<date>/`, reads each file back and compares every value
with SQLite, lists it in the `archive_files` table, and then deletes those rows
from SQLite (`SBM_ARCHIVE_PRUNE=0` turns the delete off). SQLite reuses the
freed pages, so the database file stays about the size of one game night plus
a week of snapshots, and disk use grows only by the compressed archive.
`sbm archive status` shows what's archived; `sbm archive run --dry-run` counts
what would go. Read the archive with
`pandas.read_parquet("data/archive/book_deltas")`. The app's "fills up in"
compares disk use right after two nightly cleanups, so in-game peaks don't
count as growth.

## Paper trading (fake money, real Kalshi prices)

`sbm paper run` (systemd unit `sbm-paper`) runs a paper account that starts
with $100 of fake money and "places" bets exactly as it would on Kalshi,
without ever sending an order (it uses no API key).

- **Prices**: taker orders walk the real order book (logged by `sbm-logger`,
  or Kalshi's public REST API when a market isn't logged). Maker orders rest
  at the best bid and fill only when Kalshi's real trade tape gets through the
  queue that was ahead of them.
- **Fees**: Kalshi's schedule: taker 0.07·C·P·(1−P); maker 0.0175·C·P·(1−P)
  on game/spread/total series, nothing on props; rounded up to $0.0001 per
  order. Nothing at settlement.
- **Strategies**: `game_model` (pre-game win probability, `sbm model predict`)
  and `prop_model` (`sbm model props-predict`). The service re-runs both on a
  schedule. Bets go in from 3 h to 2 min before tip-off; resting orders are
  pulled 1 min before tip.
- **Sizing**: quarter Kelly on the edge after fees, with the model's
  probability blended 50/50 with the market's; at most 5% of the bankroll per
  bet, 15% per game, 60% open in total; minimum edge 3c per contract; one bet
  per game (game model) or per player stat line (props); skips players the
  news watcher lists as out/doubtful/questionable, and "edges" over 20 points
  (usually news the model hasn't seen).
- **Risk**: stops new bets for the day (Pacific time) after a 20% loss.
- **Control**: the dashboard writes `data/paper_control.json`; from a shell,
  `sbm paper pause|resume|reset --cash 100|status`.
- **Replay**: `sbm paper replay --db COPY.sqlite3 --start T --end T` runs the
  same engine over logged data, never seeing anything stamped after its clock.

Backtests found no edge for either model against Kalshi, so expect this
account to drift down by roughly the fees. It exists to measure that for real
before any money goes in.

## NBA prediction model

`pip install -e '.[model]'` adds numpy, pandas, pyarrow and scikit-learn.

```bash
sbm model backtest            # download data, walk-forward backtest, write reports/
sbm model predict --days 2    # probabilities for upcoming games -> model_predictions table
```

The first run downloads about 60 MB and takes ~45 minutes, mostly fetching
Kalshi candles politely without an API key; later runs only fetch what's new.

### What it predicts

`P(home team wins)` for every game, plus the predicted margin and total
implied by the team ratings. Moneyline is the main target; totals are
evaluated too (see the report).

### Data (all free, no accounts)

| Source | What | Seasons |
|---|---|---|
| hoopR / sportsdataverse (ESPN data mirrored on GitHub) | team and player box scores, schedules | 2002 – today (lags ESPN ~1 day) |
| SportsbookReview scrape in kyleskom/NBA-Machine-Learning-Sports-Betting | one book's closing moneyline and total | 2007-08 – Jan 2026 |
| ESPN game pages (via hoopR raw JSON) | DraftKings open and close | most of 2025-26, 2026-27 |
| Kalshi public API | 1-minute candles of both team markets, 3 h before tip; hourly since listing | Apr 2025 – today |

### Model

Features, all computed only from games that finished before the one being
predicted (`modeling/nba/features.py`, tested in `tests/test_modeling.py`):

- **Ratings**: margin-of-victory Elo, and opponent-adjusted offence, defence
  and pace from a time-decayed ridge regression on points per 100
  possessions (refit every day). Hyperparameters tuned on 2010–2017 only.
- **Players**: each player's minutes and per-minute value (game score and
  plus-minus, exponentially weighted, shrunk to replacement level). Team
  strength = expected minutes x value for the recent rotation, and the
  change when someone who usually plays didn't play the previous game.
- **Schedule**: rest days, back-to-backs.

A standardised logistic regression combines them. Gradient boosting was
tried and was worse; with few strong features, the simple calibrated model
wins. It's refit at the start of every month on all earlier games
(walk-forward), and seasons 2025–2027 were held out until the design was
fixed.

### What the backtest says (honest version)

**The model does not beat the closing line, and it doesn't have an edge on
Kalshi.** Full numbers in [docs/nba_model_report.md](docs/nba_model_report.md);
the headline:

- Log loss, 2011–2024: model 0.607, sportsbook close 0.594. On the holdout
  seasons (2024-25 to now) the gap is similar: 0.603 vs 0.583. Both are far
  outside the noise.
- Combining model and market: the model gets a weight of ~0.07 and the blend
  is no better than the market alone. It adds no information the close
  doesn't already have.
- If the model knew who actually played (a stand-in for the final injury
  report), it would close 40–50% of the gap. Injury news is the biggest
  single thing the market knows that this model doesn't.
- Kalshi prices 5 minutes before tip are slightly more accurate than the
  sportsbook close, with a ~0.7 cent spread. Betting the model's
  disagreements with Kalshi loses ~5% after fees as a taker; maker results
  scatter around zero depending on fill assumptions, none significant.

That's the expected result for a model built only from public box scores, and
it's the baseline any future idea has to beat. Where an edge could plausibly
come from, in order of promise:

1. **Speed on injury news.** The tip-lineup experiment shows how much it
   moves prices. A live feed of the official injury report (e.g. the
   `nbainjuries` package, which parses NBA.com's PDFs), fed into the
   availability features before Kalshi reprices.
2. **Early prices.** Opening lines and Kalshi prices days before the game are
   softer than the close. The logger is now recording that.
3. **Maker execution.** Resting orders earn the spread instead of paying it,
   but fills are adversely selected; the logged order books will tell us how
   much.

## NBA player props

```bash
sbm model props-backtest      # Kalshi prop markets + prices, walk-forward model, report
sbm model props-predict       # price every open Kalshi prop -> prop_predictions table
```

The first backtest run downloads 1-minute candles for ~160k prop markets
(about 2.5 hours without an API key, mostly last season's markets, which
Kalshi serves one per request); later runs only fetch new markets.

**Markets.** Kalshi lists one YES/NO market per player per threshold
("Scoot Henderson: 30+ points"): points, rebounds, assists, threes,
points+rebounds+assists, steals, blocks, double/triple-double, plus
"protected" twins that barely trade. Thresholds sit on a fixed ladder, not at
a sportsbook-style median. A player who never enters the game settles at a
"fair price", so those markets are left out of scoring. Props are not on
Kalshi's maker-fee list.

**Model** (`modeling/nba/props.py`): expected minutes (gradient boosting on
recent minutes, starts, rest, teammates who missed the last game), then a
boosted Poisson model of the stat from projected minutes, recent per-minute
rates, the opponent's allowance for that stat, pace and home/away, then a
negative binomial around that mean (dispersion fitted per stat) for
P(stat >= N). Refit monthly on all earlier player-games (2019 on).

Tested and dropped because they didn't improve walk-forward log loss:
sportsbook game spread/total, position-vs-defense, the share of each team's
usual production that is missing, and a player's shrunk history vs the
opponent (`add_matchup_features`, kept in the code for reference).

**Result: no pre-game edge.** See [docs/nba_props_report.md](docs/nba_props_report.md).

### Where predictions go

`sbm model predict` appends to `model_predictions` in the logger's SQLite file
(game, tip time, `p_home`, predicted margin and total, Kalshi event and market
tickers, and the feature values), and `sbm model backtest` appends a summary to
`model_runs`. The dashboard and bot read them next to the live order books.

### Adding another sport

Sport-neutral parts live in `src/sbm/modeling/`: price and fee maths
(`odds.py`), ratings (`ratings.py`), metrics, walk-forward and bet simulation
(`backtest.py`), Kalshi history (`kalshi_history.py`) and storage
(`store.py`). A sport adds a folder like `modeling/nba/` with its data
loaders, features and pipeline.
## Phone dashboard

`sbm dashboard` serves a read-only phone web app (standard library only) that
you add to your home screen. It follows the phone's light or dark mode.

- **Tonight**: live games with score and clock, props close to hitting, best
  spots (only when a model has an edge after the price), latest injury news,
  games coming up and finals.
- **Games**: a day-by-day scoreboard (‹ › to switch days). Tap a game for its
  page: a strip of that day's games, a big scoreboard, and tabs for Plays
  (highlights or every play, with each player's running points), Props,
  Odds (win chance, price chart, spread and total) and each team's box score.
- **Players**: every prop line for the chosen day, one card per player with
  photo, live stat vs each line and Kalshi's price; filter by stat or search.
- **News**: injury and lineup changes. The status pill opens System (logger,
  live feed, storage, news sources, Kalshi key reminder, bot placeholder).

Data: the logger's books (game, spread, total), the live feed's tables
(`live_games`, `live_player_stats`, `live_plays`, `live_prop_progress`), the
news watcher's `news_events`, and optional `model_predictions` /
`prop_predictions`. Prop prices are polled from Kalshi's public `/markets`
endpoint by the dashboard itself (about one call a second, games that haven't
finished only). Team logos and player headshots come from the live feed's
Kalshi asset URLs (ESPN as fallback), cached under `data/img`.

### Private access with Tailscale

The dashboard listens on `127.0.0.1:8080` only. Tailscale publishes it over
HTTPS to your own devices, so nothing new is opened to the internet and the
public firewall stays SSH-only. Requests from outside localhost or Tailscale
addresses are refused as a second guard.

1. On your phone, install the **Tailscale** app and sign in (Google or Apple is fine).
2. On the server, after installing the new code with `setup_server.sh`, run
   `bash /opt/sports-betting-model/deploy/setup_dashboard.sh`. Open the login
   link it prints and sign in with the same account. If it prints a second
   link to enable HTTPS certificates, open that too and re-run the script.
3. It prints an address like `https://sbm-1.<your-tailnet>.ts.net`. Open it in
   Safari on your phone with Tailscale on, tap Share, then **Add to Home Screen**.

### PIN lock and public access (no VPN on the phone)

Every page and API call needs a 6-digit PIN (keypad screen, like the iPhone
lock screen). A correct PIN keeps that phone signed in for 90 days; "Lock app"
in the System sheet signs it out. Five wrong tries lock the PIN for 15
minutes, doubling on each further lockout (max one day). The PIN is stored as
a salted hash in `data/dashboard_auth.json`; delete that file to reset it.

1. Deploy, then open the link on your phone **while it is still Tailscale-only**
   and create the PIN. Creating a PIN is refused for requests that arrive
   through Funnel, so nobody else can claim it first.
2. Then make the link public: `tailscale serve reset && tailscale funnel --bg 8080`.
   If it prints a link to allow Funnel for your tailnet, open it and re-run.
   The address stays the same, the firewall stays SSH-only (Funnel traffic
   arrives through Tailscale), and the phone no longer needs the VPN.
3. To go back to private: `tailscale funnel reset && tailscale serve --bg 8080`.

Optional `.env`: `SBM_KALSHI_KEY_EXPIRES=2026-12-11T03:22:00Z` shows a
reminder two days before Kalshi's location check on the API key lapses.
## News watcher

`sbm news run` (systemd unit `sbm-news`) runs next to the logger and records
NBA injury, lineup and reporter news into the same SQLite file, with two
timestamps per row: when the source says it published (`ts_ms`) and when we
first saw it (`detected_ms`). The goal is to measure whether Kalshi game and
player prop prices reprice slowly after news. It never places orders.

| Source | What | How fast |
|---|---|---|
| `injury_report` | Official NBA injury report PDF | New file every 15 min, fetched ~4 s after it lands |
| `lineups` | nba.com starting lineups (expected, confirmed, inactive) | Polled every 10 s on game days, If-Modified-Since |
| `rotowire` | RotoWire player news with structured injury status, read from nba.com/stats/fantasynews | Polled every 20 s |
| `bluesky` | Reporter posts pushed live by Bluesky's Jetstream: Shams mirror, RotoWire NBA, Hoops Rumors, Scotto, Stein, Slater and others | About 1 s after the post |
| `espn` | ESPN injuries feed | Polled every 30 s |
| `realgm` | RealGM Wiretap RSS (trades, signings, longer injuries) | Polled every 60 s |

Each change is one row in `news_events` (a status that didn't change is not
repeated). The first run of a source stores its current state with
`is_baseline=1`, which analysis skips. Free-text posts are tagged with the
player and team they mention. `news_market_links` connects each event to the
Kalshi markets of that game, and marks player props on the same player.

```bash
sbm news status            # per-source health and row counts
sbm news recent -n 50      # latest events, with the source's publish-to-seen delay
sbm news race --hours 168  # which source reported each player status first
sbm news impact --hours 24 > impact.csv   # Kalshi mid moves around each event
sbm news link --hours 72   # re-link events after new markets (props) are discovered
```

Not included: X (paid API, pay-per-use), Unabated / Tabs (paid Discord
alerts), Reddit (needs OAuth), PrizePicks and Underdog (block scripts).
`sbm news race` is how we decide whether a paid feed would be worth it.

## Live game feed

`sbm live run` (systemd unit `sbm-live`) records live scores, player box
scores and play-by-play for every NBA game, from 20 minutes before tip until
45 minutes after the final, into the same SQLite file. Every row carries the
server receive time (`recv_ms`) so it lines up with the order book stream for
in-game backtests. It never places orders.

Sources:

- **Kalshi live data** (the feed the Kalshi app shows; provider TXOdds). One
  `GET /live_data/batch?include_player_stats=true` call per second covers every
  live game: score, period, clock, possession, last play, and a full player box
  score (points, rebounds, assists, 3s, steals, blocks, minutes, fouls, FG/FT).
  Player ids are the same ids prop markets use (`custom_strike.basketball_player`),
  so a stat line joins to its props with no name matching. When the last play
  id changes, `/live_data/milestone/{id}/game_stats` returns the play-by-play.
- **ESPN game summary** every 10 s, stored as source `espn`, as a cross-check.
  Kalshi settles props on ESPN / league numbers, and ESPN picks up official
  stat corrections that Kalshi's live box score may not (seen once in 588
  settled props checked).

| Table | Contents |
|---|---|
| `live_games` | One row per game (`game_key` = Kalshi key like `26DEC03UTAPOR`): latest score, period, clock, status |
| `live_game_updates` | Every change of score / clock / status, per source |
| `live_plays` | Play-by-play with the provider's timestamp (`wall_ms`) and ours (`recv_ms`) |
| `live_player_stats` | Latest box score line per player, per source |
| `live_stat_changes` | Every change of a player's stat, with receive time |
| `live_players`, `live_teams` | Names, jersey, headshot and logo URLs from Kalshi |
| `live_prop_lines` | Each prop market's player, stat and line (`YES` if stat >= line) |
| `live_prop_progress` (view) | Each prop line next to the player's current stat |

```bash
sbm live status                    # feed health and row counts
sbm live games                     # tracked games, score and clock
sbm live box 26DEC03UTAPOR         # box score (--source espn for ESPN's)
sbm live props 26DEC03UTAPOR       # every prop line vs the player's current stat
sbm live latency --hours 24        # feed lag and how fast prices react to baskets
sbm live run --track KXNBAGAME-26DEC03UTAPOR   # also backfill a game that just ended
```

**Speed matters more than anything here.** Kalshi's moneyline finishes most of
its reaction to a made basket within 1 to 2 seconds of the provider's own
timestamp for the play (measured on two games' trades, Dec 2026). A free feed
that reaches us a few seconds later is fine for showing the game, but a
strategy can't assume it sees plays before the market does. `sbm live latency`
measures this on our own data.
