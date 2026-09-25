# S3 MA — Nifty and Sensex

There is one MA strategy per index. Each of the index, call and put charts
uses 9-period EMA versus 14-period SMA of HLC3 on 1m and 3m. EMA above SMA
is UP; EMA below SMA is DOWN; equality or missing warmup is neutral.

For CALL, index and call trends must be UP and put trends DOWN; for PUT,
index and call trends must be DOWN and put trends UP. Index Supertrend (10,1)
on 1m and (10,2) on 3m must both be UP for CALL or DOWN for PUT.

The six chart conditions and two index Supertrend conditions are counted
individually. 7/8 arms the side; 8/8 triggers entry. A green option candle and
a fresh post-exit candle are not required. After a full fixed-target exit,
re-entry may occur on the next option tick if the completed-candle setup
still passes. The tick price is the re-entry reference.

Only completed candles are used. All three 1m timestamps must agree and be
current; all three 3m timestamps must equal the latest completed exchange
bucket for that 1m close. Missing, stale and misaligned bars block entry.
The 1m candle completing a 3m bucket may also trigger entry at that close.

Defaults: one lot, 10-point target for Nifty, 20-point target for Sensex.
Saved UI settings can override defaults. Partial exits require multiple lots;
indicator-trailing lots are reserved from the fixed target.

The optional combined Supertrend reversal uses (10,1) on both the 1m index
and opposite option. CALL reversal = index DOWN and put UP. PUT reversal =
index UP and call UP. Both bars must be completed, current and aligned.
The dashboard displays this reversal even if another trailing option is selected.

Strike 3m close below its 3m 14 SMA is an optional trailing exit for allocated
lots. Fixed SL, optional option Supertrend (10,2), fixed target, manual and
session exits remain available. Mandatory square-off is 15:15 IST.
Automatic strike selection retains the existing buffered straddle rule.
