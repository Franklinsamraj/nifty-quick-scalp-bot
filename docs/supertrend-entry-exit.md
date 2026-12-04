# Retired standalone Supertrend strategy

The standalone Nifty and Sensex Supertrend strategies are retired. Their option Supertrend checks are merged into the corresponding MA + Supertrend strategies documented in `ma-crossover-entry-exit.md`. The rules below are retained only as historical reference.

## Indicators and aligned data

- Index, CALL, and PUT use Supertrend (10, 1) on completed 1-minute and 3-minute candles.
- Latest completed 1-minute candles for all three instruments must align and be fresh (within 60 seconds); latest 3-minute candles must match the expected exchange bucket.
- Missing, stale, unaligned, or insufficiently warmed data blocks entry.
- Entry is available after preparation/warm-up until mandatory exit (15:15 by default), subject to feed/backfill, resume, emergency, policy, P/L lock, position, and live-funds gates.
- Buffered straddle strikes are dynamically selected and not switched during an open position.

## CALL signal (6/6 required)

1. Index 1m UP.
2. Index 3m UP.
3. CALL 1m UP.
4. CALL 3m UP.
5. PUT 1m DOWN.
6. PUT 3m DOWN.

## PUT signal (6/6 required)

1. Index 1m DOWN.
2. Index 3m DOWN.
3. PUT 1m UP.
4. PUT 3m UP.
5. CALL 1m DOWN.
6. CALL 3m DOWN.

Five of six only arms a candidate; all six are required to enter.

## Signal cycle and trade distances

| Stage | Lots | Target multiplier |
| --- | ---: | ---: |
| Fresh signal | configured `N` | configured `M` |
| First re-entry | `max(1, N - 1)` | `max(1.00, M - 0.25)` |
| Second re-entry | `max(1, N - 2)` | `max(1.00, M - 0.50)` |

- Re-entry is unlimited while all six current entry conditions remain valid. Every **Fixed Target Hit** permits the next trade and resets the re-entry SL streak. After the first re-entry SL hit, one further re-entry is allowed if the full signal is still valid; two consecutive re-entry SL hits lock that signal cycle until a fresh/opposite signal resets it.
- SL points stay fixed. Target distance is `stage multiplier x SL points`, never below 1x SL.
- Settings are snapshotted at entry.

## Exits

- **SL-only retrace:** exits all remaining quantity when pullback from the post-entry high reaches `retrace multiplier x original SL points`; target is excluded.
- **Open-position override:** Live Open Positions shows the effective retrace-exit point threshold and allows it to be updated for that trade only.
- **Fixed SL:** covers all remaining lots and uses a buffered broker stop-limit live. An original-stop fill is **Fixed SL Hit**; **Trailing SL Hit** requires an actually raised hard stop.
- **Fixed target:** exits all quantity unless trailing lots are reserved.
- **SUPERTREND_INVALIDATION:** selectable completed 1-minute or 30-second confirmation. CALL invalidation requires index DOWN and held CALL DOWN; PUT invalidation requires index UP and held PUT DOWN. Fresh aligned confirmation candles are required, and only reserved trailing lots exit.
- **OFF:** disables invalidation trailing. Zero trailing lots also makes invalidation ineffective.
- Manual partial/full exit, position target/SL edit, P/L lock, Exit All, Emergency Halt, reconciliation, and mandatory square-off are supported.

Automatic percentage partial exits are disabled; manual partial exit remains available. Fixed SL/retrace cover all remaining quantity even when a trail is configured.

## Operations

- Paper/live is selected per card; live requires confirmation. Restart retains persisted state but pauses entries until resumed.
- Today's Trades records Fresh signal/First re-entry/Second re-entry, duration, and resolved exit reason.
