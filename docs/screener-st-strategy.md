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
   - **Stocks traded (`universe`, per book, default `picks`).** `picks` is the rule above.
     `top` uses the `top_n` stocks (1 to 50) with the strongest score, bullish or bearish, at each
     minute's scan. `all` uses every scored stock. With a ranking, a stock may trade from the
     minute after it first ranks, and only in the direction its score leans: CE / long above 0,
     PE / short below. The re-entry modes read "still a pick" as "still ranked". The screener
     keeps bars for the 10 best-ranked of every scan, besides the near-picks at |score| ≥ 40, so
     the simulator and the charts can replay a top-10 universe. `all` replays only the stocks
     with saved bars.
   - **Sector focus (`sector_top`, per book, 0 = off).** A CE / long entry needs the stock's sector
     among the `sector_top` strongest today, and a PE / short entry among the weakest. Strength
     is the mean change today of the sector's F&O stocks at the latest scan. A sector needs 3
     stocks to be ranked.
   - **F&O ban.** NSE publishes the stocks in the F&O ban period each evening for the next day:
     open interest past 95% of the market-wide limit, so no new F&O position may be opened, only
     closed. Prepare fetches the list (`fo_secban.csv`) and checks that it is for today. It adds
     any symbols in `runtime/screener_ban.txt` (one a line, `#` comments) and saves the day's
     list (table `fno_ban`), so rebuild and the simulator use it too. The **options book** opens
     no new position in a banned stock ("F&O ban: no new option positions"), while an open one
     still exits. The **equity book** is not restricted, because the ban does not cover the cash
     market. The pages tag banned stocks "F&O BAN" and list the day's ban in the status line.
     When NSE cannot be reached, or its file is for another day, only the manual list applies
     and the status line says so.
1. **Alignment.** The stock's 15m, 5m and 3m Supertrends must agree: all green selects
   CE, all red selects PE.
   - Each reading must be the latest bar that should have closed, and it must be from
     today. The first entry is therefore possible only after today's first 15m bar closes
     at 09:30, and a missing bar blocks entries.
   - The stock's 1m trend is shown for reference only.
   - **Futures confirmation (optional, `fut_confirm`, off by default).** The stock future's OI
     reading at the latest minute scan before the entry must back the trade. The reading is
     saved with every scan: the OI component of the score and the day's price/OI pattern.
     - `off`: the future is not read, which is the rules as before.
     - `agree`: the OI component, which blends the day's pattern with the last 15 minutes', must be
       above zero for a CE / long and below zero for a PE / short.
     - `buildup`: the day's pattern must be a fresh build-up the trade's way. That is long
       build-up for a CE / long and short build-up for a PE / short. Short covering and long
       unwinding do not count.
     - A failed check shows as the gate, for example "futures OI -0.40 (short build-up) does not
       back a CE". It also applies to a re-entry straight after a target. Each book has its own
       setting. The live paper books, rebuild, backfill and the simulator all read the same saved
       scans. The Zerodha executor copies the equity book, so it follows that book's setting.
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
   - One lot per trade by default (the exit settings below can change it).
   - **Live:** fills at the option's last traded price at +3 s after the minute.
   - **History rebuild:** fills at the open of the next 1m bar.
   - Neither fill includes the bid/ask spread. Charges are an NSE option round trip
     (`record.estimate_costs`).
   - **Capital** is the entry premium × lot size × lots, all an option buyer pays.
6. **Room for a new position:**
   - **Open-position limit** (`max_open`): 2 by default, 0 means no limit.
   - **Capital pool** (`capital`, ₹; 0 means no pool): a trade is taken only if its premium
     × lot size × lots fits in what is free. Free capital is the pool plus booked P&L, minus
     the capital that open positions tie up. With a pool set, the open-position limit can be
     "no limit", so the capital decides how many trades run.
   - **Order:** each minute, stocks already in a trade are checked first (their exits free
     room), then picked stocks in order of their pick time.
   - **Skipped signals:** a signal that finds no room is reported as *skipped*, with the
     reason ("2 positions open (max 2)", "needs ₹25,000, ₹15,000 free"). It is counted once
     even if it persists for several minutes.
7. **The high after entry** (and the low) of the option is logged on every paper trade,
   with its time and the points and rupees it would have made: the "High after entry"
   column.

Not included from N2: the index 1m entry check and retrace.

## Exit settings (`ExitConfig`)

Defaults are the plain rules above: 1 lot, no target, no stop, the 15m-adaptive trail,
re-entry whenever the entry rules align, at most 2 open, no capital pool.

- **Target / stop-loss / breakeven** in four units:
  - option points;
  - rupees per lot (÷ lot size);
  - **% of trade capital**: a share of what this trade deployed (entry premium × lot size ×
    lots), so 10% is entry premium × 1.1;
  - **% of total capital**: a share of the capital pool, in rupees, spread over the trade's
    units. 1% of ₹2,00,000 is ₹2,000 for any trade. It needs the pool set. They are checked on each completed 1-minute
  option bar. When both are touched in one bar, the stop is assumed first. A gap through a
  level fills at the bar's open. Breakeven moves the stop to the entry price from the bar
  after the gain is reached.
- **Book at the target:** all lots, or a share of them (½, ⅓, ¼, rounded up to at least
  1). The rest stays on the trail, or runs to 15:20 with the trail off.
- **Re-entry** on a stock already traded that day:
  - `signal` (default): whenever the entry rules align; the day's first pick is enough.
  - `aligned`: the entry rules align **and** the stock is still in the pick list. The latest
    scan must pass every pick gate in the same direction.
  - `picked`: straight after a trade in which a target was booked, at the current ATM
    strike, while the stock is still in the pick list. No other check applies.
- **Trail** (`trail`, `trail_tf`), on the stock's completed Supertrend (21,1):
  - **15m-adaptive** (default): 5m while the 15m agrees with the trade, otherwise 3m;
  - a fixed **5m** trail;
  - a fixed **3m** trail;
  - **off**: the trade runs to the target, the stop or 15:20.

  The exit reason names the trail that closed the trade ("· 5m trail", or "· 15m with the
  trade" for the adaptive one).
- **Strike** (`strike_offset`): ATM (default), 1 to 3 strikes in the money (CE a lower
  strike, PE a higher one, as in N2), or 1 out of the money. Both the 1m CE/PE confirmation
  and the trade use the chosen strikes; the ATM itself still follows the stock.

The live paper strategy reads these settings from `runtime/screener_st_config.json` every
minute. New entries use them; a position already open keeps the levels it was opened with.

## Two paper books: options and stocks

The live screener runs two paper books side by side on the same picks and signals:

- **Options book:** buys the CE / PE. Settings in `runtime/screener_st_config.json`, trades in
  the `st_trades` table.
- **Stocks book:** trades the stock itself intraday (below). Settings in
  `runtime/screener_st_stock_config.json`, trades in `st_stock_trades`. Until settings are
  applied it uses: Rs2,00,000, 1% risk a trade, stop on the 3m Supertrend, target 2R, 4x
  leverage, the 15m-adaptive trail, re-entry while still a pick.

Each book has its own capital pool, open positions and P&L; a restart restores both, and a
history rebuild replays both. The page's **Options | Stocks** switch (in the simulator and above
the completed trades) shows one book at a time: the paper summary, open positions, trades and
status column, the simulator form (saved separately for each book), the simulator's last result
for that book, and **Use for the paper strategy**, which applies to the book on show only.
The API takes `?book=option|stock` on `/api/screener/st-config`.

## Pages

- `/screener`: the research view, with the scan table and both books (an Options | Stocks switch).
- `/stock-options`: the options book only: its simulator, paper trades, and the F&O side of each pick.
- `/equity`: the equity book only: the Zerodha executor panel first (dry run or live), its
  simulator, paper trades, and the stock side of each pick.
- `/stock-options` and `/equity` show **picked stocks only**: no all-stocks scan table, and the
  Supertrend table always lists only picks (and stocks with an open trade).
- Each pick card shows the signals taken that day (distinct entry minutes, either book) and each
  book's trades and P&L, booked plus marked. Clicking a card opens its **chart**
  (`/api/screener/chart`, read-only). The chart shows the stock's candles (1m, 3m, 5m or 15m)
  with its 15m, 5m and 3m Supertrend (21,1). These are the strategy's own lines, computed by the
  engine from the same saved bars, warm-up included. Each candle shows the latest Supertrend
  bar that had closed by its end. The line breaks at a flip, as TradingView draws it. The chart
  marks the pick, the equity entries and exits (and partial fills), and the option entries and
  exits, coloured by result. Each traded option has its own tab with premium candles. Open
  trades show their entry, stop and target lines. A trade list below zooms the chart to a trade.
  Replaying a minute cuts the chart there. Bars are saved only for picked stocks.
- **Smart money today** (all three pages): sector tiles, ranked by today's mean change, with the
  three strongest and weakest marked. Then a ranking of every scored stock by **day flow**: its
  average score over every scan so far, so money that keeps flowing in ranks above one strong
  minute. Each row also shows strong minutes (scans at ±40 or beyond, bullish / bearish), the
  score now, the change, the futures OI pattern and change, relative volume, and its trades
  today in both books. Click a sector to filter. Click a row to open its trades, with a button
  for its chart. The table can show inflow or outflow only, or traded stocks only.
- **Sectors** come from NSE's index lists. Each morning's prepare fetches the Nifty 500 (its
  Industry column) and the Nifty Bank and PSU Bank lists, which split banks out of financial
  services. The map is cached in `runtime/screener_sectors.json` for days NSE is unreachable.
  Every scan row records its sector, and a stock outside the Nifty 500 is "Other".
- The main dashboard (`/updated`) shows a **Stock books** row: each paper book's booked and open
  P&L, and the executor's mode, entries, Kite login and live P&L (`/api/stock-books`).

## F&O sizing (options book)

F&O has its own sizing, separate from the stock settings:

- **Fixed lots** (`fo_sizing: "lots"`, the default): `lots` a trade.
- **% of available F&O capital** (`fo_sizing: "pct"`): as many lots as `fo_alloc_pct` % of the F&O
  capital still free at entry pays for, at premium × lot size each, rounded down (at most 50).
  Free capital is the F&O capital plus booked P&L, less what open option trades deployed. When not
  even one lot fits, the signal is a capital skip. Levels in % of total capital are spread over the
  lots actually bought.

The pick cards and the plan column size the F&O plan the same way.

## Stock intraday mode (`instrument: "stock"`)

The same pick and Supertrend entry can trade the stock itself instead of the option, intraday,
paper only: **long** on a CE signal and **short** on a PE signal. The 1m CE/PE confirmation
still has to pass.

- **Stop:** the stock's 5m or 3m Supertrend (21,1) at entry (`stop_tf`). A price on the wrong
  side of it blocks the entry.
- **Target:** `reward_r` times the entry-to-stop distance (2 = 1:2). 0 means no target; the
  trail or 15:20 exits. Book at the target and the trail work as for options, on shares.
- **Sizing:** three choices.
  - `risk`: shares so that the stop loses `risk_pct` % of the capital plus booked P&L.
  - `fixed`: deploy `per_trade_capital` rupees of margin a trade, e.g. 10,000; the position is that
    margin times the leverage.
  - `pct`: deploy `alloc_pct` % of the capital still free at entry (capital plus booked P&L, less
    the margin open trades use) as margin, e.g. 25%. With nothing free the signal is a capital skip.
- **Exit on the reversal:** the trail setting (5m or 3m Supertrend reversal, or 15m-adaptive)
  closes the trade on the first completed candle against it. A target of 0 leaves only the
  reversal, the stop and 15:20.
- **Leverage** 1x to 5x: a trade ties up its value / leverage as margin. When the margin does
  not fit in the free capital the trade is cut to what fits; with nothing free it is skipped.
  P&L and risk are on the full position.
- **Charges:** NSE intraday equity (brokerage Rs20 or 0.03% an order, STT 0.025% of the sell,
  exchange, SEBI, stamp, GST).
- Option-only settings (strike, lots, target / stop / breakeven units) do not apply.

Re-entry has a fourth choice for both modes: **first alignment only**, one trade a stock a day.
Each pick card under **Today's picks**, and the plan column of the strategy table, show both
trades: the F&O trade (strike, premium, lots, capital deployed, target and stop) and the equity
trade (long or short, shares, margin and position value at the leverage, the Supertrend stop, the
target and the rupees at risk). Once a book has traded the stock, its card line shows the actual
trade and its P&L instead of the plan.

Trade cards show LONG / SHORT, shares, margin, the R multiple, and best / worst after entry in
the trade's favour. The simulator's grid for stocks compares the target in R against a 5m or 3m
stop. Without a capital limit, the every-signal re-run now sizes from the same capital.

## Trade detail

Each paper and simulated trade records, and the trade card's **Details** shows:

- **Entry and exit:** time, option premium, stock price, IV, delta and days to expiry.
  IV and delta are Black-Scholes estimates (`option_math.py`) from the premium, the stock
  price, the strike and the time to 15:30 on expiry day, with a 6.5% rate and no
  dividends. They are close estimates, not the broker's figures.
- **After entry:** the option's high and low with points, rupees and times; the stock's high
  and low with % from the entry price and times.
- **Derived:** capital and return on it, charges, minutes held, the share of the best move
  captured, the IV change, option points per stock point (delta in practice), and how far
  the stock sat from its 15m, 5m and 3m Supertrends at entry.

The simulator's saved ladders keep each option's expiry from 23 Nov 2026; days saved
before that have no IV or delta.

## Exit simulator (`/screener`, `screener_sim.py`)

The simulator re-runs a saved day of the picked stocks through the same engine with any
exit settings. The page compares the result with the plain rules: trades, wins, net
after charges, charges, the total at the highs after entry, skipped signals and the peak
capital. Two more tools:

- **Compare targets × stops** runs a 6 × 6 grid in the chosen units. Clicking a cell loads
  those settings.
- **Use for the paper strategy** saves the settings for the live paper strategy.
- **Pick criteria** re-derive the day's picks from each minute's saved scan. The criteria
  are: the score threshold, how many of the 6 components must agree, the strength from
  which a component counts, the maximum ATM spread, the minimum option lots traded,
  whether corporate-event stocks are skipped, and the six component weights. At the live
  screener's values, the actual picks are used. A stock whose lean flips under new weights
  has no saved quote for the other side, so it is not picked. The criteria apply only to
  the simulation; the live screener's gates are unchanged.
- **The pool** is shown in the results as the capital at the end, the return % and the
  lowest free capital.
- **Capital to go live** (under the comparison, for these settings):
  - per trade: the average and the range of premium × lot size × lots (each trade card
    also shows what it deployed);
  - most at once: the capital the open trades tied up together;
  - needed to run the day live: at every entry and exit, the capital open trades tie up
    plus the booked losses so far. Booked profit is not counted on, so this is on the
    safe side. The page says whether the pool covers it;
  - if the pool skipped signals for want of capital, the same day re-run without the pool
    (the open-position limit stays) gives the capital needed to take those too, with its
    trades and net. Settings with levels in % of total capital cannot be re-run without the
    pool. The target × stop grid does not do this re-run.

Inputs are stored in `st_bars` and `st_meta`, kept 10 days, for every **candidate**: a stock
whose score reached ±40 (`CANDIDATE_SCORE`) at some scan, which includes the picks. For each
candidate the store holds its 1-minute bars with warm-up history, its strike ladder, and the
bars of every strike from 1 OTM to 3 ITM (CE and PE) around each strike that was ATM. A
candidate's earlier bars are saved when it qualifies. With these the simulator can try any
strike choice, and pick criteria down to ±40. The simulator process loads only the stocks
picked under the criteria, to stay small. They are saved live and by a rebuild. The dashboard runs
`python -m quick_scalp_live.screener_sim` as a separate process at nice 15, one run at a
time (timeout 90 s), so a simulation never holds the trading process's interpreter.

Re-entries and skipped signals follow from the settings, because the whole engine re-runs;
this is not a replay of fixed entries. Fills use the next 1-minute bar's open, so the
bid/ask spread is not included.

## Data

**Live candles.** The screener service opens its **own** Dhan market-data WebSocket in
ticker mode. It subscribes every F&O stock and its ±4 strike ladder (about 4,100
instruments, under Dhan's 5,000 per connection, sent 100 per message) and builds 1-minute
bars itself.
- The trading bot's feed, threads and pacing are not shared.
- The minute in which the feed connects is dropped, because that bar would be partial.

**Warm-up history.** 1m bars are fetched one call at a time:
- 5 calendar days for each stock.
- 4 days for the opening ATM pair, and for any newly chosen pair. Options keep at most 400
  bars from before today.

Calls are spaced at least 1.5 s apart. During the session they are made only at seconds
10–29 and 40–57, which keeps them away from the bot's +3/+6 s checks, this strategy's
+3 s check and the :35 scan.

**Restarts.** After a restart, open paper trades are restored from `st_trades`, and the
warm-up queue rebuilds the bars within a few minutes.

**Storage.** Data is kept in `runtime/screener.sqlite3`:
- `st_states`: one row per stock per minute, kept 10 days.
- `st_trades` and the scans: kept 20 days.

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
- **Run time:** one call per stock (about 215), plus option history for the candidates'
  strikes (1 OTM to 3 ITM around each ATM used), at 1.5 s each. Expect 15–40 minutes.
- **Overwrites:** it replaces that day's Supertrend rows.
- **Today:** it refuses today before 15:31, while the live run is still writing it.
