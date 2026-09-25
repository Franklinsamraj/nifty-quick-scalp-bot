# S1 Quick Scalp — Nifty and Sensex

Entry becomes available after the completed 09:15 option candle and VWAP
are loaded, normally from 09:16. The old start/end entry settings are ignored.
The session square-off remains 15:15; new entries are blocked at square-off.

Option LTP must be at or above both its 09:15 high and its running session
VWAP. VWAP uses HLC3 and volume from 1m candles, including the current partial
bar for entry. The existing index spot/VWAP directional check remains when
both values are available. No Supertrend is required for S1 entry.

Default entry size: one exchange lot. Fixed target: 10 Nifty points or
20 Sensex points, editable through the dashboard.

New positions have no standard fixed stop or broker protective stop.
A completed 1m option close below the updated session VWAP exits the remaining
position. A live tick below VWAP alone does not exit. Fixed-target, manual and
session exits also apply.

For multiple entry lots, configure an early partial exit and/or reserve lots
for VWAP trailing. Unreserved lots exit at the fixed target. Reserved lots
remain until the candle-close VWAP exit. One lot cannot be partially exited.

Each index has independent settings and positions. Feed recovery, pause,
cross-strategy policy and session gates still apply. Existing S1 re-entry
debouncing prevents reusing the same running minute after an exit.
