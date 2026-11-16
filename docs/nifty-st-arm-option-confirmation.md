# Nifty ST Arm + Option Confirmation (N4)

N4 is an independent Nifty strategy. A completed Nifty 3-minute Supertrend
(21,1) arms CALL when green and PUT when red. Entry requires fresh, aligned,
completed 1-minute option Supertrends (21,1): the selected ATM option must be
green and the opposite ATM option red. CALL and PUT use the same nearest ATM
strike. The selected pair is locked while a position is open.

The defaults are two lots, a 10-point mandatory broker SL, and a 10-point
partial target. The partial target exits `ceil(lots / 2)`, so three lots exit
two and leave one. Only a confirmed partial fill moves the remaining broker SL
to the filled average entry price. A rejected or uncertain partial does not
move the stop or retry on every tick.

All remaining quantity exits on the first fresh completed signal among:

- held option 1-minute Supertrend turning red;
- opposite option 1-minute Supertrend turning green;
- Nifty 3-minute Supertrend reversing against the position;
- broker SL or mandatory session exit.

The dashboard provides CALL and PUT market-entry buttons beside the monitored
contracts. A dashboard entry uses the configured lots and mandatory SL but has
no automatic partial target. It uses the same three Supertrend exits. Both
automatic and dashboard entries pass the normal account, position-conflict,
feed-safety and global-risk gates. After an SL or Supertrend exit, another
automatic entry requires a fresh Nifty 3-minute arm cycle.
# Retrace from post-entry high

Dashboard CALL/PUT buttons now request a fresh best-bid snapshot on click and
submit a buy LIMIT at that bid (rounded down to the contract tick). The order
may not fill; the existing broker fill timeout and cancellation/reconciliation
path apply, without conversion to MARKET. Missing or stale bid data rejects
the request. N4 must be resumed and flat; existing account entry gates apply.
Paper mode assumes a fill at the bid and does not simulate queue priority.
Protective SL distance is based on the confirmed fill price. Automatic signal
entries retain their existing market-order behavior.

N4 entry settings support fixed retrace points (0 disables) or 10% of the
highest option premium recorded after entry. A high of 120 with an 8-point
retrace exits at 112; 10% mode exits at 108. Settings are saved for future
automatic and dashboard entries. Open-position retrace controls update the
current position separately.

Retrace closes all remaining lots and stays active after a partial target.
The fixed SL, cost SL after a partial, and Supertrend exits remain active.
The first observed trigger exits; if SL and retrace trigger on the same tick,
SL takes priority. Dashboard entries still do not have a partial target.

