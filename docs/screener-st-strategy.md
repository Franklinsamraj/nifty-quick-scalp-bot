# Screener: Supertrend strategy and day replay

The stock-options screener (`/screener`) runs N2's staged Supertrend entry on the stocks
its smart-money score picks, as a **paper** strategy. It never places an order. Every minute's state and
every paper trade are saved, so any saved day can be replayed minute by minute.

## Rules (`quick_scalp_live/screener_st.py`)

All Supertrends are (21,1) on completed candles, aligned to 09:15.

0. **The smart-money pick comes first.** A stock is traded only after the momentum screener
   has picked it that day (score ±60, 4 of 6 components agreeing, liquid ATM option, no
   corporate event), from the minute after the pick, and only in the pick's direction: a
   CE pick allows CE trades, a PE pick PE trades. The rules below then decide every entry and
   exit for the rest of the day, re-entries included. Unpicked stocks show "no smart-money
   pick yet"; a picked stock aligned the other way shows "Supertrend says CE, the pick was PE".
   A rebuilt day uses that day's saved picks, so a day with no saved scans has no trades.
1. **Alignment.** The stock's 15m, 5m and 3m Supertrends must agree: all green selects
   CE, all red selects PE.
   - Each reading must be the latest bar that should have closed, and it must be from
     today. The first entry is therefore possible only after today's first 15m bar closes
     at 09:30, and a missing bar blocks entries.
   - The stock's 1m trend is shown for reference only.
2. **1m option confirmation.** The ATM pair on completed 1m candles. The chosen side's
   option must be green and the other side's red, and both must have traded in the last
   3 minutes.
   - The ATM strike follows the stock, with a 20%-of-a-step buffer so it does not flip
     back and forth at the midpoint.
3. **Exit: the 15m-adaptive trail (N2's default), on the stock.** While the stock's latest
   completed 15m Supertrend agrees with the trade, the first completed 5m candle against it
   closes the trade; while the 15m is against it, the first completed 3m candle. The choice
   is re-made every minute, so if the 15m turns while the 3m has already reversed, the trade
   exits at once. Or the 15:20 square-off.
   - The other side can be entered in the same check when it passes every condition
     (N2's reversal rule).
   - No new entries from 15:00.
4. **Skips.** Stocks with a corporate event today are skipped (live only; the history
   rebuild does not have the event calendar).
5. **Sizing and fills.**
   - One lot per trade.
   - **Live:** fills at the option's last traded price at +3 s after the minute.
   - **History rebuild:** fills at the open of the next 1m bar.
   - Neither fill includes the bid/ask spread. Charges are an NSE option round trip
     (`record.estimate_costs`).

Not included from N2: SL, target, retrace, partials and the index 1m entry check.

## Data

**Live candles.** The screener service opens its **own** Dhan market-data WebSocket in
ticker mode. It subscribes the 40 stocks and their ±4 strike ladders (about 760
instruments, sent 100 per message) and builds 1-minute bars itself.
- The trading bot's feed, threads and pacing are not shared.
- The minute in which the feed connects is dropped, because that bar would be partial.

**Warm-up history.** 1m bars are fetched one call at a time:
- 7 days for each stock.
- 4 days for the opening ATM pair ±1 strike, and for any newly chosen ATM pair. Options
  keep at most 400 bars from before today.

Calls are spaced at least 1.5 s apart. During the session they are made only at seconds
10–29 and 40–57, which keeps them away from the bot's +3/+6 s checks, this strategy's
+3 s check and the :35 scan.

**Restarts.** After a restart, open paper trades are restored from `st_trades`, and the
warm-up queue rebuilds the bars within a few minutes.

**Storage.** Data is kept in `runtime/screener.sqlite3`:
- `st_states`: one row per stock per minute, kept 20 days.
- `st_trades`: kept 45 days.

## Replay

`/api/screener?day=YYYY-MM-DD&at=HH:MM` returns everything as of that minute:
- the latest scan at or before it;
- picks first seen by then;
- the Supertrend states;
- paper trades entered by then. A trade that closed later is shown as open, marked at
  that minute's price.

Without parameters it returns the live view.

The page has a replay bar:
- **Day buttons** for up to five saved days.
- **Play / Pause**, with speeds of 1×, 2×, 5× and 10× minutes per second.
- **◀ / ▶** to step one minute. The arrow keys and space also work.
- **A time slider.**
- **Back to live.**

A past day opens at its first minute. Reaching the end of today's timeline returns to live.

## A day with no saved data

The momentum score cannot be rebuilt, because it needs live quotes: futures OI, depth and
option flow. The Supertrend part can be rebuilt from Dhan history:

```bash
cd /opt/nifty-quick-scalp
sudo -u ubuntu .venv/bin/python -m quick_scalp_live screener-rebuild --day 2026-11-19
```

- **Universe:** it uses the universe saved for that day, else the latest saved one.
- **Option contracts:** they come from the current instrument list, so only days whose
  option expiry is still listed can be rebuilt.
- **Run time:** about 40 stock calls plus 2 calls for each ATM strike used, at 1.5 s each:
  typically 5–10 minutes.
- **Overwrites:** it replaces that day's Supertrend rows.
- **Today:** it refuses today before 15:31, while the live run is still writing it.
