# Strategy 3 - EMA9 / SMA14 Multi-Timeframe Crossover

Canonical entry/exit specification. Nifty and Sensex use merged MA + Supertrend strategies. Nifty additionally retains the index 1-minute and 3-minute MA direction checks.

## Nifty merged MA + Supertrend signal

Nifty requires all ten aligned, completed-candle checks for the selected side: Nifty index EMA9/SMA14 direction on 1 minute and 3 minutes; selected and opposite option EMA9/SMA14 direction on 1 minute and 3 minutes; and selected and opposite option Supertrend (10,1) direction on 1 minute and 3 minutes. CALL requires the index and selected option to be UP and the opposite option to be DOWN. PUT uses the inverse index direction while still requiring the selected PUT to be UP and the opposite CALL to be DOWN. Nifty VWMA and the separate Nifty Supertrend strategy are retired.

## Sensex merged MA + Supertrend signal

Sensex does not use index 1-minute or 3-minute conditions. Entry requires all eight current option conditions:

- Selected option EMA9/SMA14: UP on completed 1-minute and 3-minute candles.
- Opposite option EMA9/SMA14: DOWN on completed 1-minute and 3-minute candles.
- Selected option Supertrend (10, 1): UP on completed 1-minute and 3-minute candles.
- Opposite option Supertrend (10, 1): DOWN on completed 1-minute and 3-minute candles.

For a PUT entry, PUT is selected and CALL is opposite. For a CALL entry, CALL is selected and PUT is opposite. The CALL and PUT candles must be fresh and aligned; no Sensex index reading can block or satisfy entry.

The sections below describe the unchanged Nifty MA strategy.

## Indicators and aligned data

- Index, CALL, and PUT use EMA9 and SMA14 of HLC3 on completed 1-minute and 3-minute candles. `UP` means EMA9 is strictly above SMA14; `DOWN` means strictly below.
- Index confirmation uses Supertrend (10, 1) on 1-minute and (10, 2) on 3-minute candles. Equality, missing values, and warm-up gaps are neutral.
- Latest completed index/CALL/PUT 1-minute candles must be timestamp-aligned and fresh (within 60 seconds). Latest 3-minute candles must match the expected exchange bucket.
- Entry is available after preparation/warm-up until mandatory exit (15:15 by default), subject to feed/backfill, resume, emergency, global policy, P/L lock, position, and live-funds gates.
- Buffered straddle strikes are dynamically selected and not switched during an open position.

## CALL signal (8/8 required)

1. Index 1m EMA9/SMA14 UP.
2. Index 3m UP.
3. CALL 1m UP.
4. CALL 3m UP.
5. PUT 1m DOWN.
6. PUT 3m DOWN.
7. Index 1m Supertrend UP.
8. Index 3m Supertrend UP.

## PUT signal (8/8 required)

1. Index 1m EMA9/SMA14 DOWN.
2. Index 3m DOWN.
3. PUT 1m UP.
4. PUT 3m UP.
5. CALL 1m DOWN.
6. CALL 3m DOWN.
7. Index 1m Supertrend DOWN.
8. Index 3m Supertrend DOWN.

Seven of eight only arms a candidate. Candle colour, option Supertrend, ORB, and a separate crossover event are not additional requirements.

## Signal cycle and trade distances

| Stage | Lots | Target multiplier |
| --- | ---: | ---: |
| Fresh signal | configured `N` | configured `M` |
| First re-entry | `max(1, N - 1)` | `max(1.00, M - 0.25)` |
| Second re-entry | `max(1, N - 2)` | `max(1.00, M - 0.50)` |

- Re-entry is unlimited while the complete current entry signal remains valid. Every **Fixed Target Hit** permits the next trade and resets the re-entry SL streak. After the first re-entry SL hit, one further re-entry is allowed if the full signal is still valid; two consecutive re-entry SL hits lock that signal cycle until a fresh/opposite signal resets it.
- SL points remain fixed. Target distance is `stage multiplier x SL points`, with a 1x SL minimum.
- Settings are snapshotted at entry.

## Exits

- **SL-only retrace:** exits all remaining quantity when pullback from the post-entry high reaches `retrace multiplier x original SL points`; target is excluded.
- **Open-position override:** Live Open Positions shows the effective retrace-exit point threshold and allows it to be updated for that trade only.
- **Fixed SL:** covers all remaining lots and has a buffered broker stop-limit in live mode. Original-stop execution is **Fixed SL Hit**; **Trailing SL Hit** requires a genuinely raised hard stop.
- **Fixed target:** exits everything unless configured trailing lots are reserved.
- **SMA14_3M trail:** a fresh completed held-option 3-minute close below SMA14 exits reserved trailing lots.
- **SUPERTREND trail:** a fresh completed held-option 1-minute Supertrend (10, 1) green-to-red reversal exits reserved trailing lots.
- **OFF:** disables indicator trailing; fixed SL and retrace remain active.
- Manual partial/full exit, position target/SL edit, P/L lock, Exit All, Emergency Halt, reconciliation, and mandatory square-off are supported.

Automatic percentage partial exits are disabled; manual partial exit remains available. Trail modes act only on reserved trailing lots.

## Operations

- Paper/live is selected per card; live requires confirmation. Restart retains persisted state but pauses entries until resumed.
- Today's Trades records Fresh signal/First re-entry/Second re-entry, duration, and resolved exit reason.
