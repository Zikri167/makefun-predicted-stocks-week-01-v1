# Strategy design — predicted-stocks-week-01

## Objective

Five NYSE sessions (23, 24, 28, 29, 30 December 2026) of US equities
paper trading on predicted.gg with $100k starting equity, scored by
annualised MPPM at gamma = 10 over the five daily equity splits. MPPM
must be positive to be paid at all.

Gamma = 10 is extremely risk-averse. In MPPM terms, variance is taxed
at roughly gamma/2 times the variance of daily returns, annualised, so
a strategy that swings 1% a day gives back on the order of 12% a year
of score to variance alone, and a single -2% day is very hard to earn
back. The optimal posture is therefore small gross exposure, diversified
across a handful of liquid names, with drawdown brakes that trigger
early. Profit is secondary; not digging a hole is primary.

## Universe and eligibility

SPY, QQQ, AAPL, MSFT, NVDA, AMZN, META, GOOGL, AVGO, JPM, COST, LLY,
MA, UNH, HD, WMT, XOM, NFLX, AMD, CRM.

Before any order, the bot reads the full instruments list from the API
(following pagination) and only trades universe symbols that appear
there with asset class stock and tradable status. Crypto positions, if
any ever appeared, are reported but never ordered against. All orders
are market, day time-in-force, stock only, with quantities and notionals
sent as decimal strings as the API requires.

## Signal

For each universe symbol, three months of daily closes come from Yahoo's
public chart endpoint (no key). A symbol whose fetch fails is skipped
for that cycle; the cycle continues with the rest. From the closes:

- momentum: 5-day, 20-day and 60-day returns;
- trend: price distance from the 20-day and 50-day simple moving
  averages;
- risk: 20-day realised volatility of log returns, annualised, floored
  at 8% and capped at 100%.

Score is a weighted blend of the momentum and trend terms (roughly in
percent units) minus a small volatility tax. Candidates must have a
positive score and sit above their 50-day average, unless the SPY regime
is positive, in which case a strong scorer slightly below its average
may still qualify. The top six candidates are held.

## Regime and sizing

Breadth is the share of the universe above its 50-day average with a
positive score. Combined with SPY's own trend:

- strong regime (SPY up and breadth at least 55%): gross target 25% of
  equity;
- mixed: 16%;
- weak: 10%.

Weights are inverse-volatility within the gross budget, water-filled so
no name exceeds 6% of equity. If the picked names are unusually jumpy
(average realised volatility above 35% annualised), the whole gross
budget shrinks in proportion, to a floor of 60% of the regime budget,
because inverse-vol weights alone do not stop a wild book from swinging
harder than a gamma = 10 score can afford. Even in the strongest tape, three quarters
of the account stays in cash. A 1% down day in the held names therefore
costs roughly 0.25% of equity, which gamma = 10 can tolerate; a fully
invested book could not say that.

## Execution rhythm

The bot is run as `--once` cycles every 30-40 minutes during the
session. Each cycle moves every name at most halfway from its current
market value to its target, and ignores drifts inside a deadband of
0.35% of equity. Consequences:

- entry is spread over the first day in several slices per name instead
  of one print, averaging intraday noise;
- daily signal changes rebalance gradually rather than flipping the
  book, which keeps turnover and slippage low;
- fills accumulate naturally: six names times several slices plus
  rebalances clears the ten-fill minimum without any artificial trades.

Sells are sent before buys, and buys are capped by available cash.

## Risk brakes

Peak equity is persisted in the state file across cycles.

- Drawdown beyond 1.2% from peak: gross target halved.
- Beyond 2%: flatten everything, halt for the rest of that day.
- Beyond 3%: flatten everything, halt permanently (persisted flag;
  later cycles only clear residuals).
- Per-name stop: a position more than 6% below average cost is sold in
  full and excluded from candidates for the rest of that day.

If the account or positions read fails, the cycle aborts with no orders
at all. Trading against an assumed-flat book after a failed read is how
small bots blow up; this one would rather miss a cycle.

## Calendar

Orders are placed only while the NYSE is open: Monday to Friday,
09:30-16:00 America/New_York, with the 24 December early close at
13:00 ET and 25 December closed. Outside the session, `--once` prints
status and sends nothing. On the final day, 30 December, flattening
starts in stages at 15:30 ET (half of each position per cycle) and any
remainder is sold from 15:50 ET, so the book is flat before the 16:00
close and long before the 22:13 UTC deadline. `BOT_FLATTEN=1` or the
`--flatten` mode forces a full flatten during session hours; if the
market is shut, remaining positions are reported instead of ordered.

## Fill and tagging gates

Hard gates: at least ten fills in the window, and at least 80% of orders
tagged with the race client-order-id format. Every order this bot sends
carries such an id, built from the race commit tag plus a monotonic
counter. The counter is incremented and written to the state file
*before* the order request is sent, so a timeout or ambiguous error can
never cause an id to be reused. As insurance, if the order count is
still below fourteen on 29 December, the deadband relaxes to 0.10% of
equity and one small alternating SPY/QQQ slice (inside the per-name
cap) is added per cycle, guaranteeing the fill count well before the
final close.

## Modes

- `--once`: one trading cycle (the scheduled mode).
- `--flatten`: sell all stock positions, session hours only.
- `--status`: account, positions and persisted state as JSON.
- `--dry-run`: signals and targets from public prices only; no API key,
  no orders, no state changes. This is the rehearsal and sanity check.

## What could still go wrong

A gap down across the whole universe on day one would cost roughly a
quarter of the market move before brakes engage; the brakes then keep
the loss near 1-2% rather than letting it compound. Yahoo data can be
stale or briefly unavailable, in which case symbols are skipped or the
cycle aborts. Five sessions is a tiny sample: the realistic outcome
range is a small gain or a small loss, and the design simply maximises
the chance that the MPPM of that outcome is positive.
