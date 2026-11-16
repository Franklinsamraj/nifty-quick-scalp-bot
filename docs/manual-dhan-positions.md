# Manual Dhan positions

The separate manual table discovers filled, bought index-option positions in
NSE_FNO/BSE_FNO. Stocks, futures, short options and pending entry orders are not
managed. Instrument-master metadata determines whether the contract is an index
option and supplies its lot and tick size.

Filled manual index-option entries are automatically adopted with their own
underlying's 3m Supertrend (21,1) exit active for all remaining lots. Nifty,
Bank Nifty and Sensex use their respective index. Entry discovery itself places
no order; a fresh completed reversal can subsequently trigger an API sell.
Save an exit plan to customize targets, an absolute
broker SL, a partial target, retrace points and selected trailing lots. Zero
disables optional targets/retrace/partial lots. Partial exits must leave at least
one complete lot. The separate Partial now and Exit manual position buttons
submit explicit market exits for the manual quantity.

Trailing choices are 1m VWAP, 1m Supertrend (10,1), 1m Supertrend (10,2), 3m
Supertrend (10,2), 1m EMA9/SMA14 crossover, 3m VWMA20, 3m SMA14, held-option
Supertrend (21,1), and one- or two-index opposing Supertrend (21,1) signals.
Indicator histories are backfilled and only fresh completed bars can trigger.
Selected trailing lots bypass the fixed target; broker SL and retrace apply to
all remaining lots. The target is evaluated before retrace and a partial target
on an option tick. Broker SL executions are reconciled from the broker book.

Broker SL orders survive a stopped bot. Other exits require the bot, a healthy
market feed and current option quotes. Safe active plans survive a restart and
recover candle data before evaluation. Emergency Halt suspends software exits
until reviewed and reactivated. Changing an active broker SL to zero is deliberately rejected; changing
its positive price is supported.

When an algo holds the same security/product, only the residual quantity is
shown and sold by the manual table. Dhan's average is blended in this case, so
manual open and closed P/L is approximate. Manual records and P/L are stored
separately from algo trade/performance totals. The account-level after-charges
profit halt still includes the entire Dhan account and waits until it is flat.
The existing Exit all algo positions button does not exit manual positions.

Every action refreshes broker ownership. Safe additions extend an all-lots exit;
other quantity changes reset to the default active index exit. Existing broker
stops requiring resizing still need reconciliation. External SELL SL/target
orders remain monitored until a dashboard risk exit triggers. The manager
cancels those exact-contract orders, waits for confirmed cancellation, rereads
the broker quantity, and sells only the remaining manual quantity. If the order
filled during cancellation, a second full-quantity sell is withheld. Pending
cancellations are monitored again on fresh option ticks. Active external BUY
orders still require review. Unknown dashboard sell outcomes are
persisted and never resubmitted automatically. Reconcile checks the original
order's broker status before clearing the pending state.

The dashboard refreshes discovery approximately every ten seconds. Its table
shows average, LTP, high since detection, retrace, manual quantity, open P/L,
management status and recent confirmed exits. A stale row cannot act on a new
position: every control includes the displayed position's unique ID.
# Index-based 3-minute trailing exits

New manual positions default to the matching **3m index Supertrend (21,1)
reversal**, automatically active for all remaining lots.

In the manual position's exit configuration, select **Nifty index 3m
Supertrend (21,1) reversal** for a Nifty option, or **Sensex index 3m
Supertrend (21,1) reversal** for a Sensex option. Set **Trailing lots** to
the number to exit (all remaining lots for a full-position exit), then save
the exit plan. The existing SL and retrace exits remain active.

The selected index supplies completed 3-minute candles, aggregated only from
complete consecutive 1-minute candles. CALL positions exit on a red/DOWN
index Supertrend; PUT positions exit on green/UP. Only candles closing after
activation can trigger, with stale/forming/neutral readings ignored and
duplicate decisions suppressed. The option itself does not need a completed
3-minute candle, but a fresh option price is still required for execution.

## Exit handover at 15:15 IST

Any manual or algo position still open at 15:15 switches to all-quantity option
exits: a completed held-option 1m close below its ST (21,1), or a completed
opposite-option 1m close above its ST (21,1), whichever is observed first. Either
leg may trigger independently. Forming candles, stale closes, and closes before
15:15 cannot trigger this rule. Existing broker hard stops remain in force.
Targets, partial targets, retrace and the previous indicator exit no longer
drive software exits after handover. Scheduled square-offs at or after 15:15
are replaced; earlier scheduled exits still apply before handover.

Manual positions resolve the opposite option at the same strike and expiry and
verify that the lookup matches the held contract. If opposite history is
temporarily unavailable, the held-leg exit still operates while recovery is
retried. Algo positions use their configured held/opposite contract pair.

