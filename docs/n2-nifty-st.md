# N2 — Nifty ST

From 28 October 2026, N2 replaces the Nifty Three-Index Supertrend entry gate
with staged Nifty Supertrends (21,1): **5-minute direction, 3-minute arm, and
1-minute entry confirmation**. Bank Nifty and
Sensex have no role in this strategy. The short name remains N2 and the
internal strategy ID remains NIFTY_INDEX_CONSENSUS to preserve trade history,
saved settings and risk state.

- Nifty 5m green selects CALL direction and red selects PUT direction. Matching
  Nifty 3m arms it; mixed or stale readings block arming.
- The expandable entry table shows CALL/PUT rows for Nifty 5m direction, Nifty
  3m arm, Nifty 1m entry, selected-option 1m and opposite-option 1m: five checks.
- Entry requires the matching completed Nifty 1m plus selected-option green and
  opposite-option red on completed 1m candles.
- A valid 1m confirmation break followed by restoration on a later completed
  candle remains a fresh re-entry signal while the 5m direction and 3m arm stay aligned.
- First 5m bar spans 09:15–09:20. Incomplete or gapped groups are excluded;
  prior-session signals cannot arm today's entries before a fresh bar closes.
- The exit selector contains only Supertrend (21,1): Nifty index, held strike,
  or opposite strike, each on 1m, 3m, or 5m, plus the 15m-adaptive rule below.
  **The default is the 15m-adaptive trail** (since 20 Nov 2026): index 5m while the index
  15m Supertrend agrees with the position, index 3m while it does not. On that date every
  saved N2 / Sensex ST index 3m or 5m rule, live and paper, and the params of active
  deployments were switched to it once (`migrate_to_adaptive_exit`, logged as
  `EXIT_RULE_DEFAULT_MIGRATED`). Positions already open kept their own rule. Held- and
  opposite-strike choices were left alone, and any rule chosen afterwards is kept.
  Index exits oppose the position (CALL red, PUT green); held-strike exits use
  red for either long option; opposite-strike exits use green. A choice exits
  all remaining lots on its first fresh completed adverse candle. Removed
  legacy choices in saved settings migrate to the default; open legacy plans to index 3m. Existing open legacy plans migrate
  when evaluated; newly saved choices persist.
- SL, target, retrace, partials, lots and account risk checks remain in force.
- The partial exit's Supertrend option can be the index or held strike on 1m, 3m or **5m**
  completed candles (5m added 20 Nov 2026), alongside its price target.
- Retrace uses the high since the latest confirmed entry/add/reentry fill.
  A partial exit alone preserves that high. Fixed points or 10%/20% of that
  high remain active alongside the selected exit rule; the first observed
  full-exit trigger closes the remaining position, before reentry-leg exits.
  A new flat entry may proceed when entry conditions are met without requiring
  a signal break/restoration; entry windows, quote and account risk gates remain.
- **Reversal after an index ST exit.** After any exit a new entry normally waits
  for the next minute. An index Supertrend exit (`INDEX_ST_1M/3M/5M`, and the
  adaptive rule's 3m/5m choice) is the exception: it arms the **opposite** side
  for the rest of the exit minute. The entry is checked straight after the exit
  fill and again on every later check in that minute, so the reversal is taken
  as soon as the opposite side passes every entry check (index alignment, option
  1m pair, re-entry lock, shared entry gate). Held- and opposite-strike ST exits,
  SL, retrace and manual exits still wait for the next minute.
- **Re-entry after a target exit** (26 Nov 2026). After the fixed target ("Fixed Target
  Hit") or a ladder level that sells the last lots ("Ladder Tn Target"), the entry
  conditions usually still hold, so N2 does not wait for the next candle close. The entry
  is checked straight after the exit fill is confirmed, and again on every tick for the
  rest of the exit minute, until one passes every entry check (index alignment, option 1m
  pair, quotes, shared entry gate). Lots, stop and target are the same as for any entry.
  If the minute ends without an entry, `TARGET_REENTRY_WINDOW_ENDED` is logged with the
  last blocking reason and the usual candle-close check (+3 s / +6 s) takes over. A ladder
  level that leaves lots open does not arm it. Live deployments still in their own target
  window can join a combined entry. Before this, only "Fixed Target Hit" tried once, on
  the exit tick, and most target exits waited 30–120 s for the next candle.

## Optional strike 3m ST entry checks (4 Dec 2026)

Two checkboxes on the deployment form, both off by default, on N2, Sensex ST and Nifty ST 3m.
Tick either one or both:

- **Armed strike 3m ST** (`option_3m_selected`): the strike to buy must be **green** on the
  Supertrend (21,1) of its latest completed 3m candle.
- **Opposite strike 3m ST** (`option_3m_opposite`): the opposite strike must be **red** on its
  latest completed 3m candle.

They are checked after the index gates and the 1m pair. With N2 and both ticked, an entry
needs index 5m and 3m in the trade's direction, the strike 1m pair and the strike 3m pair.

- 3m candles are 09:15-aligned and built from the option's 1m candles. The candle must be the
  one that closed most recently: an option that missed a minute has no 3m candle for that
  group, and the check waits (`WAITING_FOR_FRESH_SELECTED_OPTION_3M_SUPERTREND` /
  `..._OPPOSITE_...`).
- Other reasons: `WAITING_FOR_SELECTED_OPTION_3M_GREEN`, `WAITING_FOR_OPPOSITE_OPTION_3M_RED`.
  The entry table shows a row per ticked check (CE / PE 3m ST green / red).
- They apply to every entry: new, target and reversal re-entries, combined entries (only
  deployments with the same boxes share an order). A partial-exit re-entry checks only the
  strike to buy, so it also needs that strike's 3m green when the first box is ticked.
- The generated name gains `3m strike`, `3m opp` or `3m pair`.

## Book n−1 lots at the target, keep one runner (4 Dec 2026)

A deployment checkbox, **Runner: book n-1 lots at the target, 1 lot rides**, off by default
(`runner` in the controls; the generated name gains `runner`). Tick it with 2+ lots, Final
target (points) = T and, usually, an SL and the 15m-adaptive trail. It cannot be combined with
target %, the single partial exit or the ladder, and a fixed 1-lot deployment refuses it. With
funds sizing, an entry that comes to one lot takes the plain target T instead. Then:

1. At entry + T the partial exit sells n−1 lots (worked out from the lots actually filled). The last lot has no fixed target; it rides
   until the index 5m / 3m Supertrend reversal (adaptive rule), the SL, or the retrace.
2. The n−1 lots are bought back straight away when the Nifty 3m trend still matches the side,
   the held strike's 1m Supertrend is green, its quote is fresh and the shared entry gate
   allows it. If not, it is retried on each new completed 1m bar.
3. The re-entered lots are protected by **their own stop, SL points below their price** (no
   extra retrace). If it is hit only they exit; the runner keeps going and no more cycles run
   in that trade.
4. **The next partial target is the re-entered lots' own price + T**, so each cycle aims for
   the full T. When it is hit the cycle repeats.

A full exit (ST reversal, the position SL, retrace, manual) closes the runner and any
re-entered lots together and cancels the re-entered lots' broker stop. Without an SL setting,
re-entered lots keep the older protection: a stop and retrace of half the points captured.

Unticked, a hand-set partial exit keeps the earlier behaviour: re-entered lots get a stop and
retrace of half the points captured, and the next partial target is the position's average
entry + the partial points. The cycle fix below applies either way.

Before 4 Dec the recurring cycle never ran in N2: the re-entry happens on the same tick as
the partial sell, and the cycle settings were attached only after it had completed, so the
target did not re-arm. The next target was also measured from the position's average entry,
so re-entered lots aimed for less than T.

A bought-back lot's broker stop is also booked as soon as Dhan shows it filled (`REENTRY_STOP_BOOKED`),
not only when the bot sees a tick at that price. On 8 Dec 2026 that tick came 11 minutes later and
the dashboard showed 3 lots while 1 was held.

## Entry limit per 5m trend (9 Dec 2026)

**Max entries per 5m trend** (`max_trend_entries`), 0 = off (default). 3 = the first entry and two
re-entries on the same side. The next one is refused (`TREND_LIMIT_3_OF_3_WAITING_FOR_A_NEW_5M_TREND`)
until the index 5m Supertrend (21,1) turns; the count starts again at the close of the 5m candle
that turned it. All N2-family types have it, Nifty ST 3m and Sensex ST included.

- Entries are counted from the trade records, so a restart keeps the count. Lots a Runner buys
  back belong to their position and are not counted. Each deployment has its own count.
- **Allow more** on the dashboard asks how many extra entries to allow. They last until the next
  5m trend. Events: `TREND_ENTRY_LIMIT_REACHED`, `TREND_ENTRIES_ALLOWED`.
- The name gains `max 3/trend`.

## Stop-loss from the target or the usual move (9 Dec 2026)

**Stop-loss from** (`sl_rule`) decides how the stop distance is set; the order path is unchanged.

| Choice | Stop distance |
|---|---|
| `POINTS` (default) | the typed points, 0 = no stop |
| `TARGET` | multiple × Final target (points): +9 with 3 = 27 |
| `MEDIAN_MOVE` | multiple × the median best move of closed live ST trades with the same days to expiry, last 30 days |

The multiple (`sl_multiple`) is 3 by default. `TARGET` follows a later target change. `MEDIAN_MOVE`
needs 20 trades for those days to expiry, else it uses all of them together, else it is refused. It
is worked out again each trading day while flat (`SL_FROM_DATA_UPDATED`); without enough data the
last stop stays (`SL_FROM_DATA_KEPT`). The best move of a trade that was closed at its target stops
there, so the median is close to the targets used. The name shows the result: `SL 27 (3×T)`.

Quick Scalp does not have this: its re-entry rule uses the SL points as the minimum gap to VWAP,
so a wide stop would block every re-entry.

## Nifty ST 3m (no 5m gate)

Added 3 Dec 2026 as its own deployment type, `ST3_NIFTY` ("Nifty ST 3m (no 5m gate)" on
the Strategies page). Ids are `NIFTY_ST3M<n>_INDEX_CONSENSUS` and names start "Nifty ST 3m".
It is N2 with one change: **the Nifty 5m direction is not an entry check**. An entry needs
the completed Nifty 3m Supertrend (21,1) in the trade's direction (green for CALL, red for
PUT), then the selected option green and the opposite option red on completed 1m candles.
The entry table shows three checks per side instead of four.

Everything else is N2's: the exit rules (the 15m-adaptive default still trails the index 5m
ST while 15m agrees), the target and reversal re-entries, partial-exit re-entries (already
3m only), strike selection, funds sizing and the shared entry gate. Live ST 3m deployments
never share a combined entry order with N2, because their entry signature differs.

## Adaptive 15m trailing exit (opt-in)

Exit rule `INDEX_ST_ADAPTIVE_15M` ("Adaptive: 5m ST while 15m agrees, else 3m")
is available on N2 and Sensex ST: on the strategy/deployment form, on Classic
(N2) and in the Dashboard's open-position Manage panel. It always uses the
strategy's own index (Nifty for N2, Sensex for Sensex ST):

| Index 15m ST (21,1) | Index 5m | Index 3m | Trailing exit |
|---|---|---|---|
| agrees with the position | aligned | aligned | index **5m** ST reversal |
| does not agree (or no reading yet) | aligned | aligned | index **3m** ST reversal |

"Agrees" means green for a CALL, red for a PUT, on the latest completed 15m bar
(09:15–09:30, 09:30–09:45, … built from 1m candles with the 7-day warm-up). The
choice is re-made at every exit check, both ways: it tightens to 3m when 15m
turns against the position and loosens back to 5m when 15m agrees again. If it
tightens while the latest completed 3m bar has already reversed, the position
exits at once. Each switch is logged as `ADAPTIVE_EXIT_SWITCHED`; the active
choice and the 15m trend are shown on the position. Retrace, target, partials
and SL keep working alongside it. The index 15m ST is also shown on N2/Sensex ST
cards; it is not an entry check.

## Sensex ST

Sensex ST (deployment type `ST_SENSEX`, ids `SENSEX_ST<n>_INDEX_CONSENSUS`)
runs N2's rules on Sensex weekly options (BSE_FNO, 100-point strikes), with
one extra entry gate: **Nifty 50 completed 3m Supertrend (21,1) must agree
with the Sensex 5m and 3m direction** (green for CALL, red for PUT). Nifty 5m
and Bank Nifty are not checked. The entry table therefore shows three index checks (Sensex
5m, Sensex 3m, Nifty 3m) before the option 1m pair. A partial-exit
re-entry also needs Sensex 3m and Nifty 3m aligned. Exits are unchanged:
the index exit rules follow the Sensex index only.

**Stale strike → one strike ITM.** While flat, Sensex ST watches every
contract it monitors or would order. If one has not ticked for 60 s while the
Sensex index and at least one of its other option contracts ticked within the
last 10 s, that strike is marked stale for the rest of the day. That side then
moves one strike in the money (CALL 100 points lower, PUT 100 points higher),
and its 1m history is loaded at once. If the new strike is also quiet after its
own 60 s, the side moves another strike ITM, up to 5 strikes. This applies in
ATM, premium and delta modes and to order-only contracts. The rule is skipped
when every option is quiet (a feed problem, not a strike problem), when the
index feed is not live, outside 09:16–15:30, and while a position is open, so a
held contract is never changed. Each move logs `STALE_STRIKE_MOVED_ITM`, and the
card's Monitoring row lists the skipped strikes. Nifty ST is unchanged.

Sensex S2 now requires all three indices on both 5m and 3m. N4 retains its Nifty 3m arm.
The session simulator's N2 preset uses Nifty 5m direction, Nifty 3m arming, and Nifty 1m plus the option-pair 1m confirmation; its documented
approximate fill and re-entry limitations still apply.

## Premium and delta strike selection

Strike selection can be ATM ± offset, the strike trading nearest a target
premium (e.g. ₹200), or the strike whose |delta| is nearest a target. With
"order only", signals stay on the ATM/offset pair and only the order uses the
picked strike; with "monitor and trade", the picked pair is also watched for the
1m confirmation. The pick refreshes from the option chain every 60 s while flat
and keeps the current strike while it stays within 25% of the premium target (or
0.05 of the delta target).

Only strikes that are actually trading are considered: a row with zero volume
today, or a last price more than 1.5× outside its live bid/ask, is skipped. Far
out-of-the-money strikes otherwise keep an old reference price. On 18 Nov 2026
the Sensex 67500 PE showed 198.45 with no trades and a 0.25/3.95 quote, and was
picked as the "₹200 PUT"; it never ticked, so every PUT entry was skipped on a
stale quote. A picked strike that stops trading is replaced on the next refresh;
on Sensex ST a picked strike that stops ticking also moves ITM (see above).

## Available-funds sizing and strike offsets

N2 entry settings support fixed lots (the existing default), or maximum whole
lots within any whole percentage from 1% to 100% of the execution broker's
current available funds. Enter 0 to use fixed lots.
CALL and PUT use their own premiums and lot sizes. The estimate reserves Rs.50
per order plus a 1% premium buffer; insufficient budget blocks the entry rather
than forcing one lot. Live orders still pass the broker's existing balance and
ownership checks. Missing/stale funds or prices block percentage sizing.

N2 and Sensex ST (all `*_INDEX_CONSENSUS` ids, deployments included) do not use
Dhan's `/margincalculator`, the same as Quick Scalp. A live BUY is sent when
premium × quantity is within the available balance. Entries are evaluated at
+3 s after the minute and retried once at +6 s. A cold margin estimate used to
refuse the +3 s attempt, so orders went at +6 s, and when the estimate was still
pending, not at all that minute (45 refusals on 18 Nov 2026). Dhan's RMS still
rejects an order the account cannot fund.

When premium × quantity is more than the balance, no order is sent. Since 2 Dec 2026
that signal is skipped and the deployment may enter again from the next minute. It no
longer pauses until Resume (`FUNDS_ENTRY_SKIPPED`; first skip alerted, then at most
once per 15 min). A target re-entry right after an exit waits for a balance read
taken after its sell. Within 5 s of the sell, a still-short balance is retried on the
next read, because Dhan credits the sale a moment after the fill. On 2 Dec those
re-entries had paused (12:38:20, ₹5,649 shown available) and needed a manual Resume.
A Dhan RMS rejection still pauses.

After a partial exit, percentage mode restores at most the original filled lot
count. Each add is capped by the selected percentage of funds currently
available. A full-close reentry sizes a new position from current funds. Fixed
mode continues to restore the latest configured fixed entry lots. Automatic
reentries still require the existing entry window and signal conditions.

Strike offset 0 selects the nearest dynamic ATM for both legs. +1 ITM moves
the CALL down one strike step and PUT up one step from ATM. -1 moves the CALL
up and PUT down one step from ATM. While flat, the pair follows completed Nifty
1m closes, including while the index entry is armed, with the existing 10-point
boundary buffer. Offsets apply only when flat; an open position keeps
its exact contract and exit data. These sizing/offset settings apply only to N2.

While a trade is open, the monitored pair stays frozen, but the pair the market
has moved to is fetched in the background and kept subscribed. When the trade
closes and that pair is still the right one, the switch is immediate
(`STRIKE_SWITCH_PREWARMED`). The re-entry does not wait for a contract refresh
(`WAITING_FOR_CONTRACT_REFRESH`). On 3 Dec 2026 that wait was 2–8 s on most re-entries
after a strike move.

## Profit lock (4 Dec 2026)

Two deployment fields, off by default: **Profit lock: after (points up)** and **keep (points
above entry)**, e.g. 6 and 1. Once the held option is up 6 points from entry, the trade exits
if it falls back to entry + 1 (exit reason `Profit Lock Exit`, event `PROFIT_LOCK_ARMED` when
it arms). The trigger must be below the target. The target, the fixed SL and the ST exit
still apply; the lock sits between them. It is checked by the bot on each held-option tick;
the broker's protective stop stays at the original SL.

A lock exit counts as a profit exit: like a target exit, it opens the immediate re-entry
check for the rest of that minute, with every entry gate still applied. With Runner on, the
lock follows the position's average entry: after a buy-back changes it, the lock re-arms from
the new entry.

Why: since 2 Nov, 71 live Nifty losers had first been up 6+ points; they lost Rs 1.5 lakh
gross, falling 28 points from their high on average. The lock would have closed them near
+1. That is an upper bound: some trades that later hit the target first dipped back to +1,
and the trade record cannot say which, so test it on paper first.
