"""Live game feed: scores, player box scores and play-by-play during games.

Source of truth is Kalshi's own live data (the same feed the Kalshi app
shows): GET /live_data/batch?include_player_stats=true for score, clock and
the player box score, and /live_data/milestone/{id}/game_stats for
play-by-play. ESPN's game summary is polled as a cross-check where reachable.
Every row carries the server receive time so it can be joined with the order
book stream for in-game backtests.
"""
