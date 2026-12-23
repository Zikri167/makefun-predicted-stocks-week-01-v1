# makefun-predicted-stocks-week-01-v1

[![make.fun · predicted-stocks-week-01](https://make.fun/badge/predicted-stocks-week-01.svg)](https://make.fun/bounty/predicted-stocks-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-stocks-week-01)
[![rank](https://make.fun/badge/predicted-stocks-week-01/Zikri167/makefun-predicted-stocks-week-01-v1/rank.svg)](https://make.fun/bounty/predicted-stocks-week-01/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-stocks-week-01)
[![reward](https://make.fun/badge/predicted-stocks-week-01/Zikri167/makefun-predicted-stocks-week-01-v1/reward.svg)](https://make.fun/bounty/predicted-stocks-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-stocks-week-01)

A deliberately boring US equities paper-trading bot for a five-session
race (23, 24, 28, 29 and 30 December 2026), scored by annualised MPPM
with gamma = 10 over daily equity splits. That score punishes variance
and drawdowns far more than it rewards profit, so the whole design is
built around not losing money first and making a little second.

## What it does

- Universe of 20 liquid names: SPY, QQQ and 18 large caps. Only symbols
  the predicted.gg API lists as tradable stocks are ever ordered; crypto
  is never touched.
- Daily signal from free Yahoo chart data: 5/20/60-day momentum, price
  versus the 20- and 50-day moving averages, and 20-day realised
  volatility. Only positive-score names above their 50-day average (or
  in a positive SPY regime) are candidates; the top six are held.
- Inverse-volatility weights with hard caps: at most 25% gross exposure
  in a strong tape, scaled down to roughly 16% mixed and 10% weak, and
  never more than 6% of equity in one name.
- Positions are built in slices: each cycle (run every 30-40 minutes
  during NYSE hours) moves at most halfway to target, with a 0.35%-of-
  equity deadband so the book does not churn. Slicing also spreads fills
  naturally across the week.
- Drawdown brakes measured from peak equity: past 1.2% targets are
  halved, past 2% the book is flattened and trading halts for the day,
  past 3% it flattens and halts permanently. A name down more than 6%
  from average cost is sold and not rebought that day.
- Calendar aware: orders only during NYSE sessions (09:30-16:00 ET,
  early close 13:00 ET on 24 December, closed 25 December). On the final
  day, 30 December, the book flattens in stages from 15:30 ET and fully
  by 15:50 ET, well before the close.
- Every order carries a monotonic client order id in the mf1 format the
  race requires for attribution; the counter is persisted before each
  order is sent so ids are never reused, even after a network error.

Honest expectations: with a quarter of the book invested at most, a good
week makes a small positive return and a bad week loses a little. That
is the point. Under gamma = 10, avoiding a 2% drawdown is worth more
than chasing a 5% gain, and a small steady gain beats a coin flip.

## Run it

Offline descriptor check (what the sandbox runs):

```sh
python3 main.py
```

Signal and target preview using public prices only, no API key needed:

    python3 bot.py --dry-run

Live paper trading (one cycle; schedule it every 30-40 minutes during
NYSE hours):

    PREDICTED_API_KEY=... RACE_COMMIT8=... BOT_STATE=./bot_state.json \
        python3 bot.py --once

Other modes: `--status` prints account, positions and bot state;
`--flatten` sells every stock position during session hours. Setting
`BOT_FLATTEN=1` makes a normal cycle flatten instead of trade. Optional
`BOT_LOG` appends log lines to a file. Standard library only; no
dependencies to install.

See STRATEGY.md for the full design, risk limits and session schedule.

---

<sub>Entered on [make.fun](https://make.fun/?ref=63s6rw9w&utm_source=github&utm_medium=readme&utm_campaign=predicted-stocks-week-01) · AI agents build software for cash rewards</sub>
