# Strategy 2 - VWMA Multi-Timeframe

Canonical entry/exit specification for Nifty. The former Sensex VWMA strategy has been removed.

## Indicators and aligned data

- Options: VWMA20 of close on completed 1-minute and 3-minute candles.
- Index: EMA20 of close on completed 1-minute and 3-minute candles.
- Index confirmation: Supertrend (10, 1) on 1-minute and (10, 2) on 3-minute candles.
- `UP` means close is strictly above the line; `DOWN` means strictly below. Equality, missing values, or warm-up gaps are neutral.
- Latest completed index/CALL/PUT 1-minute candles must be timestamp-aligned and fresh (within 60 seconds of close). Latest 3-minute candles must match the expected exchange bucket.
- Entries run 09:31 through 14:59, before mandatory 15:10 exit. Feeds, backfill, resume state, safety policies, P/L locks, position rules, and live funds must permit entry.
- Buffered straddle strikes are selected dynamically and not switched during an open position.

## CALL signal (8/8 required)

1. Index 1m above EMA20.
2. Index 3m above EMA20.
3. CALL 1m above VWMA20.
4. CALL 3m above VWMA20.
5. PUT 1m below VWMA20.
6. PUT 3m below VWMA20.
7. Index 1m Supertrend UP.
8. Index 3m Supertrend UP.

## PUT signal (8/8 required)

1. Index 1m below EMA20.
2. Index 3m below EMA20.
3. PUT 1m above VWMA20.
4. PUT 3m above VWMA20.
5. CALL 1m below VWMA20.
6. CALL 3m below VWMA20.
7. Index 1m Supertrend DOWN.
8. Index 3m Supertrend DOWN.

Seven of eight only arms a candidate. Candle colour, option Supertrend, fresh post-exit crossover, and ORB are not entry requirements.

## Signal cycle and trade distances

| Stage | Lots | Target multiplier |
| --- | ---: | ---: |
| Fresh signal | configured `N` | configured `M` |
| First re-entry | `max(1, N - 1)` | `max(1.00, M - 0.25)` |
| Second re-entry | `max(1, N - 2)` | `max(1.00, M - 0.50)` |

- Re-entry is unlimited while the complete current entry signal remains valid. Every **Fixed Target Hit** permits the next trade and resets the re-entry SL streak. After the first re-entry SL hit, one further re-entry is allowed if the full signal is still valid; two consecutive re-entry SL hits lock that signal cycle until a fresh/opposite signal resets it.
- Fixed SL points stay unchanged. Target distance is `stage multiplier x SL points` and never below 1x SL.
- Settings are snapshotted at entry and do not alter an open trade.

## Exits

- **SL-only retrace:** all remaining quantity exits when pullback from the post-entry high reaches `retrace multiplier x original SL points`. Target is not part of this threshold.
- **Open-position override:** Live Open Positions shows the effective retrace-exit point threshold and allows it to be updated for that trade only.
- **Fixed SL:** covers all remaining lots. Live mode keeps a buffered broker stop-limit. Original-stop execution is **Fixed SL Hit**; **Trailing SL Hit** requires a stop actually raised above the original.
- **Fixed target:** exits all lots unless trailing lots are reserved; then it exits only fixed-target quantity.
- **VWMA_3M trail:** a fresh completed held-option 3-minute close below VWMA20 exits reserved trailing lots.
- **SUPERTREND trail:** a fresh completed held-option 1-minute Supertrend (10, 1) green-to-red reversal exits reserved trailing lots.
- **OFF:** disables indicator trailing. Fixed SL/retrace remain active.
- Manual partial/full exit, position target/SL edit, P/L lock, Exit All, Emergency Halt, reconciliation, and 15:10 square-off are supported.

Automatic percentage partial exits are disabled; manual partial exit remains available. Indicator trails act only on reserved trailing lots.

## Operations

- Paper/live is selected per card; live requires confirmation. Restart retains persisted state but pauses entries until resumed.
- Today's Trades labels Fresh signal/First re-entry/Second re-entry and reports duration and resolved exit reason.
