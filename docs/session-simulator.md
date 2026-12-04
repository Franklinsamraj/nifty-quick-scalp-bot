# Dashboard session simulator

Open **Session simulator** beside the dashboard title, or `/simulation`.
It uses the dashboard login and a separate, read-only historical data client.
No replay action calls a live trading control or writes a live position.

1. Select a completed trading day, underlying and the **actual contract expiry**.
   Choose **Load from Dhan**. Loading includes seven calendar days of indicator
   warm-up and all selected ATM/adjacent option pairs visited during the session.
2. Download the candle data to keep a reusable JSON archive. You can upload it
   later without broker requests. Expired contracts not returned by the active
   chain require a saved file; the simulator does not substitute another expiry.
3. Add up to four independent comparison cards. Nifty supports **N4** (Nifty
   3m arm) and **N2 / Nifty ST**: Nifty 5m decides direction, Nifty 3m arms,
   then Nifty 1m and the completed 1m selected-option green / opposite-option
   red confirm entry. Sensex supports **S2** (all three indices aligned on both
   5m and 3m, followed by option 1m confirmation).
4. Set entry lots, SL, target, partial lots, retrace, trailing rule, slippage and
   estimated charge per fill. Partial lots must be less than entry lots. Set zero
   partial lots for a full target, or zero target to disable the fixed target.
   SL is mandatory. SL-to-cost after a partial is optional.
   Trailing choices match the live N2/S2 ST (21,1) rules: respective index,
   held strike, or opposite strike at 1m, 3m, or 5m. Index 3m is the default.
5. Choose **Prepare replay**, then **Play**, **Next minute**, or **Next event**.
   Entry and partial/full exit pauses are independently selectable. All cards
   share the same replay clock; one card's event pauses all cards.
6. Scrub the timeline or restart. Change settings and prepare again to rerun.
   Export the full result JSON for event details and comparison settings.

## Interpretation

These are approximate research implementations, not execution of the live workers.
Other strategy cards, partial re-entry, immediate target re-entry, account-level
risk gates, broker rejections and available-funds constraints are not reproduced.
Each card gets one entry per fresh arm cycle and has independent capital.

Signals use only candles completed by the replay clock. Complete consecutive
1m groups produce 3m and 5m candles for both indices and option strikes. Gaps
cannot produce synthetic higher-timeframe signals. There is no entry before the
required fresh completed arm and confirmation candles are available.
The original 26 October CLI report predates this freshness check and same-bar
cost-stop handling; do not compare its totals as though its fill assumptions
were identical to this simulator. The CLI has been corrected for future runs.

Entry fills use the signal candle close plus slippage. Exits subtract slippage.
When one candle touches SL and target, SL wins. Gap-through stops fill at the
worse opening price. If a partial and newly moved cost SL are both touched,
the remaining position exits at cost under a conservative path assumption.
Retrace uses the previous candle's known high; the entry candle's pre-entry high
is excluded. Missing held-option bars produce an explicit warning. If data ends,
the position closes at the last known option close, labelled accordingly.

Charges are a user-entered estimate per fill, not an exchange tax calculation.
P&L includes those charges and chosen slippage. Zero values exclude them.
One background load/replay is allowed at a time across the dashboard. Data is
kept in memory until another session is loaded or the service restarts. Download
the file to retain it. Maximum upload: 32 MB / 200,000 candles / 100 series.

## Upload format

```json
{
  "version": 1,
  "date": "2026-10-26",
  "market": "NIFTY",
  "expiry": "2026-10-27",
  "lot_size": 65,
  "series": [{
    "key": "NIFTY",
    "candles": [{"timestamp": "2026-10-26T09:15:00+05:30",
                 "open": 22500, "high": 22510, "low": 22490,
                 "close": 22505, "volume": 0}]
  }]
}
```

Include NIFTY, BANKNIFTY and SENSEX indices for N2/S2. Option keys use
`NIFTY:22500:CALL`, `NIFTY:22500:PUT` or the SENSEX equivalent. Every candle is
1m, ordered, unique and timezone-aware. Include up to 14 prior calendar days
for warm-up. The example above illustrates the schema only, not a full dataset.
