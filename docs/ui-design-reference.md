# UI design reference

This file records the layouts, components and metric definitions taken from
screenshots of another trading console ("Phoenix"), shared on 19 Nov 2026 as the
target look for this bot's dashboard. Use it as a specification. We copy the
layout, density and the information each screen shows, but not that product's
name, logo or branding.

Each section maps the reference to this project's data (`trades` table, status
JSON, 1m candles from the history service). **Status** says what is built here:

- **Done**: built and in the dashboard.
- **Backend done**: the server computes it; the UI still needs building.
- **Planned**: not built yet.

More screenshots will be added as new sections at the end.

---

## 1. Visual language

| Element | Reference | Here |
|---|---|---|
| Background | Near-black (`#08090e`-ish) with a faint violet glow top-right and cyan glow bottom-left | Done (dark theme, `updated_dashboard.html`) |
| Panels | Slightly lighter (`#0f121a`), 1px border `#1d2232`, 10–14px radius, subtle inner highlight | Done |
| Labels | Small **monospace UPPERCASE** with wide letter spacing (10–11px), muted grey | Done for stat labels, section heads, chips, table headers |
| Numbers | Large, bold, tabular; green `#2ee59d` profit, red `#ff5c6c` loss, amber for "given back" | Done (tokens `--up`, `--down`, `--warn`) |
| Chips | Rounded rectangles with tinted background and coloured border: index (NIFTY blue, SENSEX amber), mode (LIVE red, PAPER outline), state (RUNNING green), setting tags | Done (`.chip`) |
| Accent | Violet `#a78bfa` for active nav, primary buttons and selection | Done (`--accent` in dark) |
| Density | Compact: everything important visible without expanding; detail in drawers or modals | In progress |
| Tone of copy | Plain, short, slightly playful headings ("The record", "How far each trade ran", "What ended them") | Use for new sections |

## 2. Application shell

### 2.1 Top bar (reference)
- App name with date and live clock (`FRI 06 Nov 2026 10:43:12`), environment badge (`DEV`).
- Module tabs: Menu, Aurith, Chronicle, Index, Ultimatum, Zone, broker status chip (green dot = connected), API, user, Admin.
- Right side: counters, labels toggle, font size, theme (`MONO DARK`), focus and logout icons.

**Here:** page header with Live/Paper switch, feed status pill, Deploy, Theme. *Planned:* live IST clock, broker-connected chip, token-expiry chip.

### 2.2 Left navigation (Done)
- Collapsed: an icon rail (about 64px). Hovering an icon shows its label.
- Expanded: labelled groups. The reference has a "Favorites" star group plus one item per desk and tool: Index Options, Ultimatum, Zone, Options Archive, Prebuilt, Analytics, Options Edge, Time Machine, Market Weather, Money Left, The Clock, Rulebook Lab, Strike Lab, Signal Funnel, Desk Orchestra, Chart Desk. It has a "Pin open" control.
- **Here:** `static/nav.js` has groups Trading (Dashboard, Strategies, Trade log), Research (Simulator) and System (Classic controls, Admin). A Collapse/Expand toggle and the `[` key switch the rail, and the state is remembered per browser. On mobile it becomes a top bar with a menu.

## 3. Home ("desk") screen

### 3.1 Hero P&L widget
- Mood line ("clean slate. the market's talking — we're listening.").
- Status badge (`ON FIRE ✓✓`).
- Big day P&L (`+₹3,71,203`) and a grade letter in a circle (`A`).
- Sub-line: `booked +₹11,661 · floating +₹3,59,542 · peak +₹4,54,540 · low ₹0`.

**Here:** the summary tiles show Today, Booked (with peak), Floating (with peak), P&L after charges (with peak), Charges and Dhan P&L. *Planned:* a hero widget with day low and a grade. The grade rule needs defining; one option is win rate and kept-of-peak.

### 3.2 Open position cards (left column)
Each card shows:
- Symbol and chips: index, CE/PE, mode.
- Live P&L.
- The desk that opened it.
- `qty 60 · held 23h 43m · exp 12 nov`.
- `in ₹265.65 → now ₹806.8 · peak ₹912.7 (best +₹38,823)`.
- `holding 84% of it` (current profit ÷ best profit).
- `low ₹261.4`.
- A progress bar from low to peak with the current price marked.

**Here:** the open-position card has entry, LTP, stop, target, high/low since entry, retrace exit and a range bar. *Planned:* "held for", "holding x% of best" and "best +₹".

### 3.3 "The register" (desk summaries)
One row per desk: name, LIVE chip, trades and open count (`13t · 14o`), P&L, `peak +₹2,64,641 at 10:30`, `low ₹0`, and a progress bar.

**Here:** *Planned.* It maps to one row per strategy: day net, peak with time, and low. A peak time needs the per-strategy peak tracked over time, which the server's peak tracking can be extended to do.

### 3.4 "Ask the desk" (AI assistant panel)
Free-text Q&A over the trading data. Example: "Explain this trade like an autopsy … pull the trade from the DB, read the engine log around the exit, fetch the 1-minute candles … tell me what really happened and whether the exit followed the rules." It shows "thinking… 38s".

**Here:** *Planned / optional.* The trade autopsy (§6) supplies the data such an assistant would read.

### 3.5 Insight cards
- **Wrong side:** for example, "09:18–09:50 Nifty 24500/24550 put shorts lost about ₹19,400 over 7 stops. Nifty ran from 23,222 to 24,646. Selling puts into a rally pays little."
- **Tape signals · the read:** for example, "AI·TRAP: short puts re-entered at 10:00 after 09:35–09:50 stops…"

**Here:** *Planned.* Rule-based versions are possible, for example:
- several losses on one side while the index moved the other way;
- re-entries straight after stops.

### 3.6 "The medal shelf · big to small"
Today's trades ranked by P&L, each with chips and its peak (`peak +₹1,623`).

**Here:** *Planned.* Sort today's trades by `profit_loss` and show the option peak from §6.

### 3.7 "Banked today · N" (closed trades list)
Header: count, list/index toggle, charges and total.

Each row shows:
- symbol, chips and P&L;
- desk, qty, held time and expiry;
- `in 09:35 → out 09:37:50 · ₹200.65 → ₹200.55 · pts -0.1`;
- `peak ₹225.5 · peak profit +₹1,615 (+24.85 pts)`;
- `out because: LONG · OPTION GIVE-BACK @ ₹200.65 (+0.0 PTS)`, or `SHORT · INDEX RULE STRUCTURAL STOP`;
- a `CARRIED` chip for overnight trades.

**Here:** today's-trades tables on the cards and the Trade log page. *Planned:* peak and peak profit per row (§6) and the exit-reason line.

## 4. Desk page (strategy list)

### 4.1 Header
Section label (`OPTIONS`), title (`Index Options Desk`), and a one-line rule description ("A BUY signal buys a CE and a SELL signal buys a PE, near your premium target.").

Actions: New session, Prebuilt & schedules, Archive, Options edge, Desk PDF, refresh.

### 4.2 Filters
- Quick chips: `ALL 9 · LIVE 0 · PAPER 9 · ANY STATE · ACTIVE 9 · STOPPED 0`.
- Weekend toggles.
- View switch: Cards / Strip / Table.
- Refine dropdowns: Index, Timeframe, Premium, Qty, Expiry, Setup, Settings.
- An active-filter chip row (`BOOK Paper ×`), "Clear all", and a count (`9 of 9 sessions`).

**Here:** the Strategies page has deployments with a portrait/landscape layout. *Planned:* filter chips and a cards/table switch.

### 4.3 Session card (Done in compact form)
Top to bottom:
1. **Chips:** status dot, index (NIFTY50 / SENSEX), mode (PAPER/LIVE), state (RUNNING).
2. **Name.**
3. **Setting tags:** timeframe (`M5`, `M15`), sides (`CE+PE`), premium (`₹200`), qty (`65q`), rule parameters (`L5·E34`, `F5·L3`), `re-entry on`, `ignition on`, ladder (`20 rungs 8–340`), max loss (`ML 40`), trail (`ratchet trail · stop on close`), `trend gate off`, `give-back off`, expiry (`9 Nov (pinned)` / `this wk`), and a session end (`ends in 3d 4h · 11-09@15:10`).
4. **NET:** large, with the label `NET`.
5. **Boxes:** BOOKED (₹, `n closed`) | OPEN (₹, `1 leg` / `flat`).
6. **Peak/low line:** `▲ peak ₹39,211.25 · ▼ low -₹4,306.25`.
7. **Win/loss bar:** green and red split by count, with `0W / 4L · 0% win · 4 trades`.
8. **Footer, three cells:** TODAY (₹, `W/L`), previous trading day (₹, `W/L`), PER TRADE (booked average).
9. **Since stamp:** `since Tue 3 Nov 09:17:00`.
10. **Actions (Ultimatum desk):** PDF, Pause, Resume, Stop, Archive.

**Here:** cards on `/updated` show chips, settings tags (rule, strike mode, lots or funds %, target, SL, exit rule, trail, retrace, ladder), the headline (NET, or THIS TRADE in a position), Day/Booked/Open boxes, peak/low, the win/loss bar, and a Best/Worst/Per-trade footer.

*Planned:*
- the previous-day cell;
- a "since" stamp;
- a status dot.

Our card is per day, while a reference session spans several days.

## 5. Session detail / chart

### 5.1 Header strip
- `1 option open on NIFTY50`, chips (RUNNING, PAPER, rule · timeframe · qty).
- OPEN NOW (₹, legs), BOOKED TODAY (₹, closed), DAY HIGH (₹, low), index level (`buys near ₹205`), and NET TODAY (large, `open + booked`).

### 5.2 View controls
Hide chart, Flip, Push, Labels on, Settings, Jump to.

### 5.3 Chart
- Index candles with a bar count and timeframe, the contract name, and a live countdown to the candle close (`0:15`, `0:18`).
- **Rule annotations on the chart:**
  - signal labels at the bar (`PUSH`, `CE`, `PE`, `PE out`, `PE LIVE`);
  - the levels the rule uses, drawn as dotted lines with text (`CE ULT > 24676.35`, `PE ULT < 24655.8`);
  - circles where a level was crossed;
  - arrows for entries and exits.

**Here (Done):**
- **Condition strip:** a strip above the three charts lists the charted strategy's entry conditions (✓/✗ with values) and the blocking reason. In a trade it shows the exit rule, retrace exit and stop.
- **Quick Scalp levels:** the 09:15 high and option VWAP on the CE/PE charts, and VWAP on the index chart.
- **N2 / Sensex ST levels:** the strategy's own Supertrend line on every chart, plus the index 15m ST.
- **Trade lines:** entry and exit arrows with P&L, and entry/stop/target/high/low/retrace lines.

*Planned:*
- a countdown to the candle close;
- signal labels at the bar where each condition turned true;
- markers where a level was crossed.

### 5.4 Position side panel
Symbol and P&L, `₹285.95 → ₹914`, then a bar from bought to best.

| Label | Meaning |
|---|---|
| peak profit | (peak premium − entry) × qty |
| given back | (peak − now) × qty |
| peak premium | highest option price since entry |
| kept of peak | current profit ÷ peak profit |
| lowest prem | lowest option price since entry |
| books at | the target, or `off` |
| hard stop | price, or `off` |
| rule stop | the rule's stop level |
| NIFTY50 in / idx now / idx peak / idx low | index level at entry, now, and its high/low since entry |
| prem / idx pt | premium moved per index point |
| qty, in at, expiry | as named (`expires in 3 days`) |
| CLOSE POSITION | button |

**Here:** the position box has most of these. *Planned:* kept of peak, index peak/low, prem/idx pt, in at, and days to expiry. The autopsy endpoint (§6) already returns them for open trades.

## 6. Trade autopsy (modal) — Done

Opened from any trade row. The header shows the side chip, strike, `₹197.5 → ₹166.1`, entry and exit time, held time, P&L and a close button.

Endpoint: `GET /api/trades/{trade_id}/autopsy` ([trade_autopsy.py](../quick_scalp_live/trade_autopsy.py), `TradingBot.trade_autopsy`). It returns 202 while the candles load.

The window is entry minute → exit minute (now, for an open trade). `qty` is the trade's quantity. The side sign is +1 for a CE and −1 for a PE.

| Reference tile | Definition | Field |
|---|---|---|
| Points | exit − entry (premium points per unit) | `points` |
| Peak profit | (peak premium − entry) × qty, with the time of the peak | `option.peak_profit`, `option.peak_at` |
| Given back | (peak − exit) × qty; "kept x% of best" = points ÷ (peak − entry) | `option.given_back`, `option.kept_pct` |
| Booked | booked P&L (includes partial exits); qty | `pnl` |
| How far each one travelled (% of its own entry) | option: (high − low) ÷ entry; index: (high − low) ÷ index entry | `option.travel_pct`, `index.travel_pct` |
| "premium moved 83× as far as the index" | option % ÷ index % | `tracking.travel_ratio` |
| Range bar | low · bought · out · peak | `option.low`, `entry_price`, `exit_price`, `option.peak` |
| Peak premium | highest option price in the window, points above entry, time | `option.peak`, `option.peak_at` |
| Lowest premium | lowest option price; "worth −₹x there" = (low − entry) × qty | `option.low`, `option.low_worth` |
| Given back from peak | as above, with kept % | `option.given_back`, `option.kept_pct` |
| Index at entry | index level at entry ("left at" = at exit) | `index.entry`, `index.exit` |
| Peak index reached | best index level in the trade's direction (high for a CE, low for a PE), points from entry, time | `index.favour_peak_level`, `index.favour_peak`, `index.favour_peak_at` |
| Lowest index reached | worst index level against the trade, points from entry, time | `index.favour_low_level`, `index.favour_low`, `index.favour_low_at` |
| Index points captured | signed, entry → exit (a PE wants the index to fall) | `index.captured` |
| Capture | premium points ÷ index points captured | `tracking.capture` |
| Premium travelled | option high − low while the trade was open | `option.travel` |
| Index travelled | index high − low over the same window | `index.travel` |
| Premium per index | premium travelled ÷ index travelled (effective delta over the trade) | `tracking.premium_per_index` |
| Moneyness at entry | CE: index − strike; PE: strike − index; positive = ITM | `tracking.moneyness` |
| Days to expiry | expiry date (parsed from the symbol) − entry date | `tracking.days_to_expiry`, `tracking.expiry` |
| Entered / Exited | times; "carried overnight" if the dates differ | `trade.entry_time`, `trade.exit_time` |
| Held for | duration, and the number of 1m candles | `held_seconds`, `candles` |
| Quantity | quantity and entry type | `trade.quantity` |
| Footer | contract ids and session id | `trade.security_id`, `trade.trade_id` |

The response also includes 1m `chart.option` and `chart.index` candles, from 20 minutes before entry to 20 minutes after exit, for the modal's mini chart. **UI (Done):** on `/updated`, clicking any row in a card's "Today's trades" opens the modal. It retries while candles load, and Escape or × closes it. *Planned:* open it from the Trade log page too.

## 7. "The record" (per-strategy, multi-day) — Done

Header: index, name, `since 2026-11-03 09:17:00 · 3 trading days`, `4 trades · 0% win · booked … + open …`, PDF, and NET NOW.

### 7.1 Tiles

| Tile | Lines |
|---|---|
| **Session** (`3d`, "traded since") | started, running for (calendar days), traded on (days with trades), rule, mode / candle, qty / premium |
| **Result** (net, `booked + n open legs`) | booked (closed trades), open (n legs), net, trades (W/L), win rate, **profit factor** = gross wins ÷ gross losses, **expectancy / trade** = booked ÷ trades, avg win / avg loss, best / worst trade, avg hold (bars), **longest win / loss run** |
| **CE vs PE** (`0 / 4`) | per side: trades (W/L), win rate, net |
| **High / Low** (headline = max drawdown, "worst fall from a peak") | peak equity, trough equity (of the running booked total), max drawdown, best day, worst day, best intraday high, worst intraday low, green / red days |
| **Capital** (headline = peak deployed, "most ever in the market at once") | peak deployed (max of the sum of entry premium × qty over overlapping open trades), return on that (net ÷ peak deployed), avg per leg (mean entry premium × qty), turnover (sum of entry premium × qty) |

### 7.2 Equity curve
The running total after each closed trade, with green peak and red trough markers and the caption `peak -₹949 trade 1 · trough -₹12,454 trade 4 · now … after 4 trades`.

### 7.3 How far each trade ran
Summary:
- **available at peak** = sum of every trade's peak profit;
- **actually booked**;
- **given back** = available − booked;
- **worst point in a trade** = the most negative `low_worth`.

Each trade gets one horizontal bar from worst point ← entry → best point, with a tick where it closed. For example, `PE1 … -₹949`. Per-trade peaks come from §6.

### 7.4 When it made money — by entry hour
One bar per entry hour (`10:00`, `11:00`, `14:00`), labelled with P&L and `2T · 0W`.

### 7.5 Day by day
One card per trading day:
- date and first–last trade time;
- `2T 0W / 2L 0%`, the day's P&L, and the cumulative total;
- a bar from low to high;
- `low`, `gave back`, `high` (the day's intraday low, given back and high of the running P&L).

### 7.6 What ended them
Exit reasons grouped (`SHORT · Index rule structural stop · 4 trades · 0W`) with P&L and a full-width bar.

### 7.7 Today on {index}
Today's trade list for that strategy:
- time and status (`● STILL OPEN`);
- side chip and symbol;
- `₹205.95 → ₹937.35`;
- P&L.

It also has Flip / Push / Labels toggles.

**Here (Done):** the `/record` page, from the nav or a card's **Record** button. It reads `GET /api/record?execution_mode=&strategy_id=&start=&end=` ([record.py](../quick_scalp_live/record.py)) and offers a strategy picker (or all strategies), Live/Paper, Today / 7D / 30D / All, and PDF (print).

Differences from the reference:
- **Session tile:** shows mode and last trading day instead of rule / candle / qty.
- **How far each trade ran:** uses the recorded option high (`trades.highest_price`, on about a third of trades) for each trade's peak. A trade's low is not stored, so it shows the closed loss instead; each trade's autopsy has its low.
- **Panel length:** the latest 15 trades show, and older ones fold away.
- **Capital:** peak deployed is the maximum, over time, of the summed entry premium × qty of overlapping trades.

## 8. Other desks seen (same components)
- **Ultimatum Options:** "the same options desk, driven by the Ultimatum Breakout rule". Same cards and session detail. Rule tags: ratchet trail · stop on close, re-entry ref open, give-back off.
- **Zone Options:** "driven by the LURE / TAP ZONE rule. The index closing above the newest zone buys a CE, closing below it buys a PE; a close through the other edge is the stop and the other side's entry." Rule tags: F5·L3 or F35·L3, trend gate off/on, re-entry on.

The lesson for this bot: one card, detail page and record design serves every strategy type. Only the rule tags and chart annotations change per rule.

## 10. Options edge (cross-strategy analytics) — Done (on the record page)

Seen 19 Nov 2026. These sections cut every trade with both legs recorded (`3414 trades with both legs recorded`).

### 10.1 Leverage — premium vs index
- **Headline:** **avg move multiplier** (`164×`, "premium % per index %").
- **Two bars:** INDEX `+0.014%` and PREMIUM `+3.45%`.
- **Caption:** "The index moving 0.014% moved the premium 3.45%. That multiplier is what you are buying — and it cuts both ways on the losers."
- **Definition:**
  - premium % = mean of (exit − entry) ÷ entry;
  - index % = mean of the signed index move (exit − entry) ÷ index at entry;
  - **here:** the multiplier = mean |premium %| ÷ mean |index %|. Signed means nearly cancel out across CE and PE, so the page shows the signed values in the caption instead.

  Both use only trades whose entry and exit index levels were recorded (`entry_index_price`, `exit_index_price`; here since 17 Nov 2026).

### 10.2 By entry premium (6 bands)
- **Bands:** ₹0–50, 50–100, 100–150, 150–200, 200–300, 300+, bucketed by what was paid for the contract.
- **Each band card:**
  - net P&L, with a coloured left border (green or red) and a small bar showing its share of the best band;
  - TRADES, WIN %, PER TRADE;
  - a CE/PE count split bar, with CE ₹ and PE ₹ chips;
  - `capture` (mean premium points ÷ signed index points);
  - `prem/pt` (mean |premium move| ÷ |index move|, entry → exit).
- **Footnote:** "A ₹40 option is mostly time value and decays fast; a ₹300 one barely moves in percentage terms. This is the most options-native cut of the record, and no P&L total shows it."

### 10.3 By symbol
NIFTY and SENSEX cards with the same fields as the premium bands.

**Data here:** `trades.entry_price`, `side`, `profit_loss`, `symbol`, `entry_index_price` and `exit_index_price`. Capture and prem/pt cover only trades with index levels, and each card shows how many trades that is.

## 9. Build order agreed so far
1. Nav rail, dark theme, compact cards, chart conditions (**done**, commit `7f03d2c`).
2. Trade autopsy: endpoint and modal (**done**).
3. "The record" per strategy (§7), with the options-edge cuts (§10) (**done**).
4. Home extras: hero widget, register, medal shelf, banked-today list, insight cards (§3).
5. Desk filters and cards/table view (§4.2), session-detail header and countdown (§5).
