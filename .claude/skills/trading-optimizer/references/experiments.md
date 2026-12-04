# Paper-first experiments

A recommendation is a hypothesis until a paper copy has traded it. Paper deployments use
live market data with simulated fills and never place orders, so they are the safe way to
test a changed target, stop, retrace, ladder, strike or size beside the live version.

## Rules (from CLAUDE.md and the deployment manager)

- **No live order-path changes without the user's explicit go-ahead.** That covers entry
  and exit submission, stop orders, position recovery and sizing. Changing a **live**
  deployment's parameters counts too. Propose it, show the evidence, and wait.
- **Creating paper deployments is safe**, but tell the user what you are creating and why
  before doing it. Every deployment starts paused, and someone must press Start.
- **Caps:** at most 6 active deployments, 3 of them live, 10 lots per live deployment and
  30 lots per combined order. Check `GET /api/deployments` for room (`max_active`, the
  active count) before proposing more variants. If there's no room, suggest which idle or
  losing variant to retire, using the setups verdicts.
- **Ids are load-bearing.** The manager assigns them (`NIFTY_N2<n>_INDEX_CONSENSUS`,
  `SENSEX_ST<n>_INDEX_CONSENSUS`, `NIFTY_QS<n>_EXISTING`, …). Never invent or rename one.

## Creating a variant

Control endpoints need the header `X-Requested-With: quick-scalp-dashboard` and basic
auth, which is read on the host and never printed. Run them on the host, the same way
`scripts/remote.sh api` does, but with `-X POST`/`PUT` and a JSON body.

| Action | Call |
|---|---|
| Copy an existing deployment into paper | `POST /api/deployments/<id>/clone` with `{"mode": "paper"}` |
| Change the copy's parameters | `PUT /api/deployments/<new id>` with `{"params": {...}}` |
| Create a new deployment | `POST /api/deployments` with `{"type": "N2", "name": "...", "mode": "paper", "params": {...}}` |
| Start / pause / retire | `POST /api/deployments/<id>/start` (or `pause`, `retire`) |

Types: `QS_NIFTY`, `QS_SENSEX`, `N2`, `ST_SENSEX`. Parameter keys come from
`GET /api/deployments` → `params[type]`. The keys as of Nov 2026:

- **QS:** `entry_lots, funds_percent, target_points, target_percent, sl_points, exit_ladder, trailing_mode, trailing_lots, retrace_multiplier, retrace_percent`.
- **N2 / ST_SENSEX:** `entry_lots, funds_percent, target_points, target_percent, sl_points, exit_rule, exit_ladder, partial_exit_lots, partial_exit_price, partial_exit_rule, retrace_points, retrace_percent, strike_mode, call_strike_offset, put_strike_offset, target_premium, target_delta, premium_use`.

The server validates every value. Read the 422 error text rather than guessing ranges.

Name variants so the setups page reads well. Say what changed, for example
`N2 · T20 · paper` or `Sensex ST · SL 25 · paper`.

## Designing the test

1. **Change one thing.** Copy the live variant and change only the parameter being tested,
   so any difference can be attributed.
2. **Write the success criterion down first.** For example: "after 20+ legs, net
   expectancy per leg beats the live twin by 1 pt and the deepest dip is not worse."
   Without this, any result looks like a win.
3. **Size the sample.** Fewer than 20 legs gives no verdict, which is the setups and
   rulebook threshold. At 10–20 legs a day for a variant, that is 1–3 sessions; at 2–3
   legs a day it is 1–2 weeks.
4. **Compare like with like.** The paper copy and the live twin see the same signals. Paper
   fills are idealised, so live slippage is not in the paper numbers. Paper P&L is
   therefore an upper bound, and charges must be subtracted
   (`analyze.py --mode paper --strategy '<id>'`).
5. **Report.** Show the twin against the variant: legs, net ₹, net expectancy in points,
   win %, worst day and halves. Then recommend promoting the variant, keeping it running or
   retiring it. Promoting to live is the user's call.

## What the data can and cannot answer

| Question | Tool |
|---|---|
| Stop entering after a time, skip weekdays or expiry days, max legs, day stop or target, tilt, cool-down | **Rulebook lab** (`/api/rulebook`): a replay over real legs, with a day test and halves |
| Which variants are worth keeping | **Setups** (`/api/setups`): verdicts in points, form |
| Which time of day pays | **The clock** (`/api/clock`) |
| Signals lost before a fill (margin, funds, policy) | **Signal funnel** (`/api/funnel`) |
| Bigger or smaller targets, tighter or looser stops, retrace thresholds | **Not answerable from closed trades**: the path after the exit is unknown. Use a paper copy, or the Simulator (`/simulation`) for a replay. `highest_price` covers only some legs and only up to the exit. |
| Charges, scratch exits, re-entries, size effects | `scripts/analyze.py` |

Be explicit when a number is hindsight (rulebook and clock replays) and when it is tested
(paper or live results).
