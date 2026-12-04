"""News watcher: injury reports, lineups and other public news, timestamped.

Runs as its own process (`sbm news run`, systemd unit sbm-news) next to the
market data logger and writes to the same SQLite file. Every row records when
the source says the news was published (`ts_ms`) and when we first saw it
(`detected_ms`), so later analysis can measure how fast Kalshi prices react.
"""
