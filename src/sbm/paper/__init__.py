"""Paper trading: a fake-money account that "places" bets exactly as it would
on Kalshi (same order books, same fees), without sending any real order.

  schema.py      paper_* tables (the dashboard reads them)
  fees.py        Kalshi's fee schedule and rounding
  market.py      market data: order books, trades, results (DB replay or live REST)
  fills.py       taker fills by walking the book; maker fills from the trade tape
  sizing.py      fractional Kelly with caps
  strategies.py  bet candidates from the game model and the prop model
  engine.py      one cycle: settle, fill resting orders, mark, decide, record
  service.py     `sbm paper run`: the loop, control file, prediction refresh
  replay.py      `sbm paper replay`: run the engine over logged data
"""
