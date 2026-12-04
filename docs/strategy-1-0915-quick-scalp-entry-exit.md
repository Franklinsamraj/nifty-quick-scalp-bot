# Strategy 1 - 09:15 Quick Scalp

Canonical entry/exit specification. Nifty and Sensex cards keep independent settings, state, positions, and P/L.

## Preparation and entry gates

- Uses the configured weekly expiry and the ITM+1 CALL/PUT pair selected from the exact completed 09:15 index close.
- **Strike rule (deployment setting, 4 Dec 2026):** *Strike from the 09:15 close* = **ITM+1** (default, the rule above) or **ATM**: the strike nearest the 09:15 close (the price at 09:16:00), moved by *CE / PE strike offset* (1 = one strike ITM, -1 = one strike OTM, 0 = ATM), as on the Nifty ST deployments. Picked once at the 09:16 prepare; a change applies from the next prepare. A premium range below, when set, overrides it.
- **Strike by premium range (opt-in, off by default):** set *Strike premium from / to* (e.g. ₹200 to ₹400) and *Pick the in-range strike by* (Volume, the default, or OI). At the 09:16 prepare the bot reads the live option chain once. For each side it trades the strike whose last price is inside the range and that has the most volume today (or the most open interest). Strikes with no volume today, or whose last price is far outside the bid/ask, are skipped as stale. Ties go to the premium nearest the middle of the range. A side with no such strike, or a failed chain read, falls back to its ITM+1 strike and logs `STRIKE_RANGE_FALLBACK`. The pick is saved with the day's state: a restart keeps the same contracts, and a saved open position always keeps its own strike. The 09:15 high and VWAP entry rules then apply to the picked strikes unchanged. The aim is to avoid a thinly traded ITM+1 Sensex strike whose ticks go stale. 0 and 0 keeps the ITM+1 rule. Set it on the Classic controls card or in the deployment form; it applies from the next prepare (next day, or after a restart when nothing was picked yet today).
- Entries start at 09:16 and stop at the configured square-off time (15:15 by default).
  The 09:16 prepare covers every strategy. Other strategies' finalized 09:15
  candles usually load in the background, so the first attempt can fail; it
  is retried every second (for up to 30 s) and Quick Scalp's finished prepare
  is kept between attempts. Before 19 Nov 2026 the retry was every 10 s, which
  held Quick Scalp entries until about 09:16:33 on most mornings. Until 2 Dec 2026
  the shared entry gate also refused these early signals (`FEED_RECOVERY_OR_STALE_DATA`)
  until the whole prepare and its backfill finished. The built-in Quick Scalp now
  passes that check on a connected feed while the rest of the prepare runs. Quick
  Scalp deployments are prepared after the full 09:16 setup.
- A live entry whose estimated premium is more than the available balance is skipped,
  not paused: no order is sent and the side may enter again from the next minute.
  Within 5 s of one of the bot's own sells it retries on the next balance read
  instead, because Dhan credits the sale a moment after the fill. A Dhan RMS
  rejection still pauses the card until Resume.
- The worker must be prepared, resumed, and supplied by healthy/backfilled feeds. Emergency halt, global entry policy, P/L locks, position-conflict policy, and live funds checks must permit entry.
- A selected strike is not changed while its position is open. A new entry is not allowed in the same clock minute as the preceding exit.

## CALL entry

All conditions are required:

1. CALL LTP is at or above its completed 09:15 candle high.
2. CALL LTP is at or above its projected running session VWAP.
3. If both are available, index spot is above index VWAP.
4. After the first filled Quick Scalp trade of the day, `CALL LTP - CALL VWAP` is strictly greater than the configured **Fixed SL / re-entry VWAP gap points**, but not more than 20 points for Nifty or 60 points for Sensex.

## PUT entry

All conditions are required:

1. PUT LTP is at or above its completed 09:15 candle high.
2. PUT LTP is at or above its projected running session VWAP.
3. If both are available, index spot is below index VWAP.
4. After the first filled Quick Scalp trade of the day, `PUT LTP - PUT VWAP` is strictly greater than the configured **Fixed SL / re-entry VWAP gap points**, but not more than 20 points for Nifty or 60 points for Sensex.

The first filled trade of the day is exempt from the LTP/VWAP gap test. The existing gap requirement still applies to the other side's entry after that first trade. VWAP uses HLC3 and volume and includes the running option candle for entry evaluation. Supertrend, candle colour, ORB, and the non-Quick-Scalp retrace rule are not entry requirements.

## Position created at entry

- Quantity is configured lots multiplied by exchange lot size.
- Target is entry plus configured target points.
- If configured SL points are greater than zero, SL is entry minus those points and live mode maintains a broker protective stop. Zero disables fixed/protective SL, not the other exits.
- Settings are snapshotted at entry; later entry-setting changes affect only the next trade.
- Only one filled CALL entry and one filled PUT entry are allowed per day for each index. No same-side re-entry is allowed after any exit.

## Exits

- **Fixed target:** evaluated on ticks. With no trailing lots it closes everything; otherwise it closes the fixed-target quantity and reserves configured trailing lots for VWAP exit.
- **Fixed SL:** applies to all remaining lots. An original-stop fill is **Fixed SL Hit**. **Trailing SL Hit** is used only when the hard stop was actually raised above its original level.
- **VWAP trail:** a newly completed 1-minute held-option candle must close below session VWAP. A tick below VWAP is insufficient. This closes the reserved trailing lots.
- **Manual SL override:** setting an absolute SL on the open position disables its VWAP candle exit. Selecting VWAP trail again restores it. The open-position target is also editable.
- **Retrace safety:** the default pullback threshold is 1.5 times configured SL points from the highest premium seen after entry. The open-position threshold is shown and can be changed in points from Live Open Positions.
- **Supertrend reversal exits (opt-in, off by default):** a final exit (all remaining lots) and/or a once-only partial exit (set lots, at least one stays open) on a completed-candle Supertrend (21,1) reversal. Choices: the strategy's own index (Nifty or Sensex) 3m or 5m, or the held option 1m, 3m or 5m. The Supertrend must first agree with the trade on a completed candle after entry (CALL: green index / green option; PUT: red index / green option), then a later completed candle must close across it the other way. Readings come from Dhan's finalized 1m candles with a 7-day warm-up, so an exit fires a few seconds after the candle closes. They run alongside the trail, target, stop and retrace; the first to trigger wins. Set them in the strategy settings (Classic controls, deployment form) or on the open position (Manage exit → Supertrend reversal exits).
- **Profit-booking ladder:** up to three levels (T1-T3), each closing a number of lots or a % of the open lots. A level fires on a price (+ points, + % of the entry premium, or a ₹ price on the open position), or on a completed-candle Supertrend (21,1) reversal: index 3m / 5m or held strike 1m / 3m / 5m, with the same agree-then-reverse rule as above. Each level fires once. Price levels sell on a fresh tick. Supertrend levels are checked on the 250 ms timer, as the reversal exits are. Lots waiting for a pending Supertrend level are held back from the fixed target, so the target closes only the other lots; stop, retrace, VWAP trail and square-off still apply to every lot. Set the ladder for the next entry on the Nifty or Sensex Quick Scalp card (Classic controls) or in the deployment form, or on the open position (Exit plan · ladder).
- **Other exits:** manual partial/full exit, Exit All, Emergency Halt, daily P/L lock, reconciliation safeguards, and mandatory square-off.

Automatic percentage partial exits are disabled; manual partial exit remains available.

## Profit lock (4 Dec 2026)

Optional deployment fields, off by default: once the option is up **after** points (e.g. 6),
the trade exits if it falls back to entry + **keep** points (e.g. 1), exit reason
`Profit Lock Exit`. The trigger must be below the target; the target, SL and VWAP exit still
apply. Quick Scalp takes one trade per side per day, so no re-entry follows a lock exit.

## Re-entry and operations

- Each selected strike may have one filled entry per day: one CALL and one PUT maximum. Failed entry attempts do not consume the allowance. Exit, pause/resume, and restart do not restore an already filled side's allowance. The next trading day resets it.
- Entry uses the completed 09:15 candle high; no moving-high calculation or same-side re-entry is used. Position highs remain tracked for the trade log and retrace exits.
- Paper/live mode is selected per card and live requires confirmation.
- Restart retains persisted settings/positions but pauses entries until explicitly resumed.
- Today's Trades reports entry/re-entry stage, duration, and the actual fixed-versus-trailed SL reason.
# Open-position indicator trailing

The open-position Trailing column supports the held option's completed 1-minute Supertrend (10,2) and EMA9/SMA14 MA crossover. Set the number of lots and Apply. Allocated lots bypass the fixed target and exit on a bearish Supertrend reading or EMA9 below SMA14 on a newly completed candle after activation. Unallocated lots retain their target. Applying a rule records its current option-price exit line and ratchets the SL to that line when it safely tightens the existing stop; a stop is never loosened or moved above the current premium. Fixed SL, retrace protection, and mandatory session exits remain active.
