# sports-betting-model

The long-term goal is a system that trades sports markets automatically, with
a dashboard to watch and control it. This first piece is the **market data
logger**: it records Kalshi NBA order books and trades so we can backtest
strategies later, especially limit-order (maker) strategies.

Why we need our own logger: Kalshi keeps past trades and price candles, but
not past order book depth. Without recorded books there's no honest way to
test whether a resting limit order would have filled.

There is **no order placement code** in this repo yet.

## What it records

For every NBA moneyline, spread and total market whose game is within the
next 48 hours (or finished less than 6 hours ago):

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
deploy/              systemd unit for an always-on server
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
