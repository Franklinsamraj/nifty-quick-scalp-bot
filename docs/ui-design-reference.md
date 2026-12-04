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

## 3. Home ("desk") screen — Mostly done (on `/updated`)

### 3.0 Layout: one screen, one row per strategy (26 Nov 2026)
The user found the card layout needed too much scrolling: each strategy card was about a screen tall. The page is now laid out to fit one 1080p screen down to the top of the charts:
- **Top band** (slimmed further later on 26 Nov): only two figures are large, **P&L after charges** (P&L today on Paper) and **Next entry margin** (CE / PE). Everything else is small text beside them: before charges, charges, peak, booked, floating, the day's high and low, kept % with its grade, the running counts, and funds available and used. The three stock books (Stock options, Equity, Zerodha) are one short line each in a small panel. The band wraps to two rows under 1250px and one column on phones. The insight notes are one line each, with the full text on hover.
- **No charts section** (removed 26 Nov at the user's request). The market clock moved to the top bar. A contract's own chart is still one click away through the strike popup (3.0a). The trade-detail popup also still charts.
- **Strategies table** (`#stratSec`, `renderTable`): one row per strategy of the current view (Live / Paper) that is not in a trade: strategies waiting for a signal, then paused ones. Open positions are in the In trade section above it.
  - **Columns:** name with index and type chips plus its settings line; mode and state; today's P&L and W/L; then "Now". "Now" shows the contract, lots, P&L, entry → LTP, target and stop for a position, or the CE/PE entry-check counts and the blocking reason for a waiting strategy.
  - **Actions on the row:** Start / Pause. A waiting row's CE / PE counts list each entry check on hover.
- **In trade section** (`#tradeSec`, `renderOpenTrades`, 1 Dec 2026, at the user's request): open positions are no longer rows in the table. They sit in their own highlighted section above it, one panel each (`.tpanel`), tinted green or red by floating P&L. The section header gives the count, open lots and total floating P&L.
  - **Panel:** strategy name, index and type chips, mode, "entries paused" when paused, time in and held for, and the strategy's day P&L; large floating P&L with points and %; CE/PE, the contract (opens the strike popup), lots and qty, and the index tick; six boxes: entry, LTP, stop, target (or next ladder), high since entry, retrace exit; the range bar; the exit rule; ladder chips.
  - **Controls:** Exit position (two-step confirm), Pause entries / Start, and Manage exit (the strike popup with the card's exit forms). All of these use the existing handlers and endpoints.
  - A lone panel is capped at 900px; panels narrower than 600px show the boxes in two rows of three.
- **Waiting card layout** (1 Dec 2026): on screens wider than 1000px an expanded waiting card is a grid: P&L and monitoring | entry conditions with CE and PE side by side | controls.
- **Parked built-ins** (1 Dec 2026): `/updated` lists a built-in strategy only if it is not in `status.parked_builtins`, or while it holds a position. On the Strategies page, the name field is a read-only preview from `/api/deployments/name-preview`. A **move reference** table (`#moveRef`, from `/api/move-reference`) shows the best move after entry by days to expiry and the hit rate of the typed target. A **Built-in strategies** box parks and unparks the three built-ins.
- **Expanded open trade** (2 Dec 2026, at the user's request): ▾ Card turns the trade into one full-width block (`.tpexp`, placed first): its panel | entry conditions | exit watch (nearest exit, next profit booking), then the controls bar, Manage exit / Exit plan, the OI strip and today's trades. The card's own P&L line, held-strike chart and position box repeat the panel, so they are hidden, and `renderMini` does not draw the chart. The card's table wrappers are `display:contents`, so its parts are items of the block's grid. Collapsed panels stay side by side. At 1400px or less the exit watch and the conditions stack beside the panel; at 900px or less everything is one column.
- **In-trade card layout** (1 Dec 2026): P&L and entry checks | held strike chart | position | exit watch, then a full-width controls bar (Exit, Pause, Record, Run copy in PAPER, Settings), then Manage exit and the exit plan / ladder at full width, side by side when both are open. The forms used to sit in a narrow fifth column, where an open ladder spilled past the card edge and stretched the whole row. The expanded row's cell sets `white-space:normal`: the global `td{white-space:nowrap}` stopped the forms' text wrapping and pushed the controls off the right edge of the screen.
- **Open trade as one row** (4 Dec 2026, at the user's request): each open position is a single row (`.tpanel`): name, index / type chips, mode and contract with lots and time in | floating P&L, points and the strategy's day | the range bar | nearest exit and next profit booking (from `exitWatchRows`) with the exit rule | Exit, Manage exit, ▸ Details. The bar carries every level: SL, entry, target and retrace labelled above the track; LTP, high and low below; a label that would overprint an earlier one in its row is left out (its marker keeps the tooltip). The six boxes (entry, LTP, stop, target, high, retrace) and the exit-rule line are gone. **Details** opens the card under the row (entry conditions | exit watch, controls, exit forms, OI, today's trades); the choice is kept per strategy in the browser (`dash-trade-open`). Below 1350px the row wraps to id + P&L / bar / nearest exit + buttons.
- **Strategies page: new deployment in a dialog** (4 Dec 2026, at the user's request): the form no longer sits in a left column. The deployment list takes the full width, and **+ New deployment** (Deployments header, and the empty state) opens a centred dialog (`#newDlg`): 1 Strategy (type cards across), 2 Book and name (generated name, Paper / Live, move reference), 3 Size, target and exits (a grid of up to four columns), with Reset / Cancel / Deploy in a footer that stays visible. Esc, ×, Cancel or a click on the backdrop close it; the form keeps its values until Reset. A successful deploy closes it and confirms above the list. Portrait / Landscape now only switch the list between one card per row and a grid. The dialog uses up to 1480 px: the five types in one row, name and mode beside the move reference. Settings are **grouped into sections** (`FIELD_GROUPS`, `groupedFields`): Size, Strike, Entry checks, Profit booking, Stop and exits (and Other for any new key), laid out side by side newspaper style (CSS columns: up to three, two on a medium screen, one on a narrow card), each a box with its heading on top and its fields two to a row; the same sections are used in the card and table Edit forms. Long help texts show two lines (full text on hover or while the field has focus). In Landscape the table view and a card being edited span the full width.
- **Rows only, cards for open positions** (3 Dec 2026, at the user's request): the ▾ expand / collapse is gone. An open position always shows as its full block in In trade (panel, entry conditions, exit watch, controls, exit plan, OI strip, today's trades). A strategy that is waiting or paused is one compact row with no card: a full card under every row made the page a screen tall per strategy. Today's trades for a flat strategy are on the Trades page and its Record. `renderTable` drops any card that is not an open position's; the old `dash-open-rows` choice is cleared from the browser.
- On phones each row stacks as a block, so an opened card fits the screen.

### 3.0a Strike popup: contract + index charts, Supertrend, trades, exit controls (26 Nov 2026)
- **Opens from** any strike or index tick: a contract name (row, card, trade list), a monitored strike (card chips, and the strike line under a waiting row), the index price on a row, the index chip on a row or card, and the NIFTY / SENSEX ticks in the top bar (these pick the first strategy on that index, open positions first). An index tick opens the strategy's held contract, else its first monitored strike, with the index chart on the left.
- **Header:** contract, Open position / Watching, strategy and mode, P&L or LTP, and the timeframe (1m / 3m / 5m / 15m, remembered as `dash-strike-tf`). A **Contract** row switches between the held contract and the monitored strikes.
- **Charts:** the contract and its index side by side. Each has a legend of the strategy's own Supertrend (N2 ST(21,1); Quick Scalp ST(10,1) or (10,2)) on 1m, 3m, 5m and 15m, with value and ▲/▼ (hover: the last closed candle's value). Clicking a chip draws that timeframe as a line on both charts, coloured by trend (1m dotted, 3m solid, 5m dashed, 15m long dash), with an axis label. The choice is remembered (`dash-strike-st-lines`); until then the chart's own timeframe is drawn. On a chart of another timeframe each bar shows the value of the last candle of that timeframe that had closed by the bar's close, as the exits see it. Entry, stop, target, ladder, high / low and retrace lines are unchanged.
- **Trades:** arrows for this contract's trades on the option chart and for every trade of the strategy on the index chart (CE/PE In, Out with P&L), plus a "Trades today" list whose contract names switch the popup.
- **Manage this trade** (an open position on this contract): the card's own Manage exit (target & stop, trail / exit rule, retrace, partial, Supertrend exits) and Exit plan · ladder forms, with the same savers and endpoints, and Exit position (two-step confirm). Nothing new reaches the order path. A position on another contract shows a link to it.
- **Data:** one `/api/candles?...&st_tfs=1,3,5,15` call per chart every 3 s returns the candles and `st_multi` (each timeframe's series, value and closed value) from a single history read on the web thread. `tf=15` is also accepted.
- Strike and index buttons inside rows are re-rendered as prices tick, so a press-and-release on the same tick opens the popup even if the button was swapped in between.

### 3.1 Hero P&L widget
- Mood line ("clean slate. the market's talking — we're listening.").
- Status badge (`ON FIRE ✓✓`).
- Big day P&L (`+₹3,71,203`) and a grade letter in a circle (`A`).
- Sub-line: `booked +₹11,661 · floating +₹3,59,542 · peak +₹4,54,540 · low ₹0`.

**Here (Done):** a hero above the summary tiles shows:
- a mood line;
- a badge (CLEAN SLATE / IN FORM / IN THE GREEN / IN THE RED / FLAT);
- today's P&L;
- booked · floating · ▲ day high with time · ▼ day low with time · kept %;
- a grade based on kept % of the day's high: A ≥80%, B ≥60%, C ≥40%, D ≥20%, otherwise E.

The server tracks the day high and low of booked + floating with their times (`pnl_by_mode[mode].total_pnl_high/_low/_at`), and they survive a restart.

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

**Here (Done):** "The register" sits in the Today band, with one row per strategy showing name, `Nt · No · W/L`, net, ▲ peak · ▼ low, and a bar. *Planned:* the time of each strategy's peak.

### 3.4 "Ask the desk" (AI assistant panel)
Free-text Q&A over the trading data. Example: "Explain this trade like an autopsy … pull the trade from the DB, read the engine log around the exit, fetch the 1-minute candles … tell me what really happened and whether the exit followed the rules." It shows "thinking… 38s".

**Here:** *Not planned.* The trade autopsy (§6) supplies the data such an assistant would read.

### 3.5 Insight cards
- **Wrong side:** for example, "09:18–09:50 Nifty 24500/24550 put shorts lost about ₹19,400 over 7 stops. Nifty ran from 23,222 to 24,646. Selling puts into a rally pays little."
- **Tape signals · the read:** for example, "AI·TRAP: short puts re-entered at 10:00 after 09:35–09:50 stops…"

**Here (Done):** rule-based insight cards, shown only when their pattern is present:
- **Wrong side:** 3 or more losses on one side while the index moved against that side;
- **Re-entry trap:** 2 or more re-entries within 5 minutes of a losing exit that also lost;
- **Gave back:** a day high of ₹2,000 or more with under 50% kept;
- **Best and worst** strategy today.

### 3.6 "The medal shelf · big to small"
Today's trades ranked by P&L, each with chips and its peak (`peak +₹1,623`).

**Here (Done):** today's closed trades ranked by P&L, with strategy and points. Click one for its autopsy.

### 3.7 "Banked today · N" (closed trades list)
Header: count, list/index toggle, charges and total.

Each row shows:
- symbol, chips and P&L;
- desk, qty, held time and expiry;
- `in 09:35 → out 09:37:50 · ₹200.65 → ₹200.55 · pts -0.1`;
- `peak ₹225.5 · peak profit +₹1,615 (+24.85 pts)`;
- `out because: LONG · OPTION GIVE-BACK @ ₹200.65 (+0.0 PTS)`, or `SHORT · INDEX RULE STRUCTURAL STOP`;
- a `CARRIED` chip for overnight trades.

**Here (Done):** the "Banked today" column shows symbol, side, P&L, strategy, qty, held time, `in → out · prices · pts`, and OUT BECAUSE (the exit reason). Click a row for its autopsy. *Planned:* peak profit per row.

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

**Here (Done, on `/strategy`):** the deployments list now has:
- **Quick chips with counts:** Book (All, Live, Paper) and State (Any, Running, In trade, Paused). Each count is worked out with the other filters applied.
- **A Cards / Table switch,** remembered per browser.
- **Refine dropdowns:** Index, Type, Strike (ATM / ATM ±n / ≈₹premium / Δdelta / 09:15 strike), Size (lots or funds %), and Exit (exit rule or trail). Their options come from the deployments.
- **A search box** for name or id.
- **An active-filter chip row** (`BOOK Live ×`), with "Clear all" and a count (`2 of 5 deployments`).

The table has columns for Deployment, Book, State, Type, Strike, Size, Target / SL, Exit, Booked, Position and Actions (Start or Pause, Edit, Exit, Copy, Retire).
- **Edit** opens the same parameter form in a row under it.
- **Exit and Retire** still need a second, confirming click.

*Not built:* weekend toggles, timeframe, premium and expiry dropdowns (our deployments don't vary on those), and a Strip view.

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

**Done (20 Nov 2026):**
- **Session strip** above the charts, for the charted strategy:
  - a lead line ("1 option open on NIFTY", "Flat on NIFTY · waiting for a signal", "Paused · not taking entries");
  - chips for state, mode and the first three setting tags;
  - five boxes: OPEN NOW (₹, qty and symbol), BOOKED TODAY (₹, closed, W/L), DAY HIGH (₹, low), the index level (in at and the move while in a trade), and NET TODAY (large, open + booked).
- **Market clock** in the chart header: "Market open · closes in 5h 28m", "Pre-open · opens in 9:12", or "Closed · opens Mon 09:15 (in 1d 21h)". It uses IST wall time and has no exchange holiday calendar.
- **Candle countdown** on each chart header, for the chosen timeframe: `3m · 1:29`. Candles count from 09:15 and the last one ends at 15:30. It turns amber in the last 10 s and is hidden outside the session.

*Planned:*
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

## 11. The setups — "every setup, judged in points" — Done (`/setups`)

Seen 19 Nov 2026. A ranking of every strategy configuration ("setup") by results.

- **Header:** `THE SETUPS · 10 SHOWN`.
- **Views:** Cards, Archive cards, Table, Form.
- **Rank by:** Verdict, Points / leg, Total points, P&L ₹, Profit factor, Win %, Legs, Recent form, Form rating.
- **Search:** "find a setup by name or setting".
- **Toggles:** `hide setups with no legs`, `only KEEP ×`.
- **Card:**
  1. **Verdict chip:** `✓ KEEP` (green). Other verdicts are implied.
  2. **Desk chip** (Zone / Index Options / Ultimatum).
  3. **Name**, with `+3` for variants that ran under the same settings.
  4. **P&L** large, with total points below (`+4620.8 PTS`).
  5. **Settings line:** rule · timeframe · premium · sides · rule parameters · ladder · cap · end time.
  6. **Sparkline** of the cumulative P&L, filled green or red.
  7. **Four tiles:**
     - PER LEG: mean option points per leg;
     - PF: profit factor, as `1.9×`;
     - WIN: win %;
     - DIP: max drawdown in points.
  8. **Footer:** `146 legs · 13 sessions · Fri, 25 Sept → Fri, 06 Nov`, form chips (`↗ improving lately`), and a per-book note (`paper +31.6 /leg · 146`).
- **Verdict (inferred):** KEEP needs enough legs, a positive points-per-leg and a profit factor above 1. Under 20 legs there is no verdict (the Rulebook page uses the same threshold). Recent form compares the latest legs with earlier ones.
**Here (Done):** `/setups`, served by `GET /api/setups` from [setups.py](../quick_scalp_live/setups.py). It is read-only.
- **What a setup is:** one strategy id (a built-in or a deployment) and its closed legs from `trade_log`. The settings line is built from its current saved controls, using the same tags as the dashboard cards.
  - The bot keeps no history of parameter changes, so variants are not split.
- **Measures:**
  - points per leg = mean(exit − entry), in option points, so lot size doesn't change it;
  - total points;
  - P&L and profit factor, in ₹;
  - win %;
  - DIP = the max drawdown of cumulative points.
- **Verdict:** under 20 legs there is none, and the card shows `12 / 20 legs`.
  - KEEP: points per leg > 0 and PF > 1.
  - DROP: both below.
  - WATCH: in between.
- **Form:** the latest quarter of legs (at least 10) against the legs before. It reads improving or fading when the difference passes max(1 pt, 25% of the overall points per leg); otherwise steady. The last 10 legs are shown as W/L dots.
- **Views:**
  - Cards: running setups, meaning a non-retired deployment, or a known strategy traded in the last 14 days;
  - Archive cards: everything else, including retired deployments and the unused workers;
  - Table: sortable by its headers;
  - Form: earlier against recent points per leg.
- **Rank by:** verdict, points/leg, total points, P&L, PF, win %, legs, recent form, form rating.
- **Other controls:** search by name, id, desk or setting; the toggles "hide setups with no legs" and "only KEEP"; filters for When, Index and Book.
- **First run on production** (all books, all time):
  - Sensex Quick Scalp is KEEP: +12.0 pts/leg, PF 2.16, 78% win, 69 legs.
  - N2 is KEEP at +0.28 pts/leg and PF 1.40 (+₹62.8k): its winners carried bigger size.
  - Nifty Quick Scalp is WATCH: +0.25 pts/leg, PF 0.96.
  - The retired Nifty VWMA, MA and Supertrend workers are DROP.
  - Most of this week's N2 and Sensex ST deployments are still under 20 legs.

## 12. Career overview — Done (`/overview`)

A dashboard of all-time totals.

**Hero:** `+₹16,01,950 · since 17 Aug 26 · 3448 trades · 32% win · 57 days · avg +₹24,402/day · today +₹3,42,937 (booked …, floating …) · 25 open`.

**Period tiles:**

| Tile | Content |
|---|---|
| CAREER | total, since, trades, win %, avg/day, booked + floating, sparkline |
| TODAY | net; booked, floating, open, trades, win %; `▲ +₹4,54,540 10:30 · ▼ ₹0 · kept 75%` |
| THIS WEEK | net, trades, `↑ ₹15,65,786 vs last`, booked/floating, Mon–Fri day bars |
| THIS MONTH | net, trades, vs last month, booked/floating, a bar per week |

**Stat tiles:**
- **WIN RATE:** trades all-time.
- **STREAK:** current, e.g. `1 L`, with best run and worst run.
- **AVG DAY:** over N trading days.
- **MAX LOSS:** the worst single trade, with symbol and date.
- **BEST DAY and WORST DAY:** with dates.
- **DEEPEST DIP:** from a high water.
- **CE / PE:** calls net with puts net below.
- **HIGH WATER:** career peak and date.
- **LOWEST:** career low and date.
- **PROFIT FACTOR:** with expectancy per trade.
- **W / L:** counts, with avg win / avg loss.
- **COSTS ≈:** estimated charges, `≈₹79/trade`.
- **NET AFTER COSTS.**

A "THE DAYS · LAST 30" bar chart follows.

**Here:** the `/overview` page uses `GET /api/record` with its `periods` block (today, this week vs last, this month vs last, current streak, worst trade, last 30 days, career high and low dates). Costs use a flat per-order estimate of brokerage and taxes, labelled as an estimate. The dashboard's tile shows the Dhan trade-book estimate for today only.

## 13. The Clock — "when the money is made" — Done (`/clock`)

- **Filters:** WHEN (30 days, 90 days, 180 days, 1 year, All time); INDEX (NIFTY + SENSEX, NIFTY, SENSEX, Everything); BOOK (All, Paper, Live); a count (`3448 legs · 57 trading days`); TIME BY (Entry time / Exit time); DESK (All desks / each desk).
- **Radial dial:** half-hour slots from 09:15 to 15:30 arranged around a clock face. Each slot's colour and length show its P&L (green or red). The centre shows the hovered slot: `09:45–10:15 · +₹2,06,526 · 260 legs · 39% green`.
- **Insight lines:**
  - "Your best half-hour is 09:15–09:45: legs entered then made +₹7,29,259 on 424 legs, 44% green."
  - "Your worst is 13:15–13:45: −₹2,19,873 on 269 legs, 20% green."
  - "Entered before 12:15: +₹10,99,923 on 1680 legs · after: +₹1,68,799 on 1736 legs." (the split at the median entry time)
  - "553 legs were held overnight: +₹13,72,779."
  - "32 legs entered outside 09:15–15:30 (+₹1,22,217) are not on the dial."
- **"If you stopped entering at…":** a curve of what you'd have ended on with no new trades from each time. Legs already open are kept as they closed.
**Here (Done):** `/clock`, served by `GET /api/clock` from [clock.py](../quick_scalp_live/clock.py). It is read-only and covers closed trades from `trade_log`.
- **Filters:** WHEN (30D, 90D, 180D, 1Y, All); INDEX (Both, Nifty, Sensex), taken from the symbol; BOOK (All, Live, Paper); TIME BY (Entry, Exit); DESK.
  - The default is Live, 90D, by entry.
  - A count line shows legs, trading days, and how many open legs are not counted.
- **Dial:** 13 slots from 09:15 to 15:30; the last, 15:15–15:30, is 15 minutes.
  - Each wedge's length shows the slot's P&L, coloured green or red.
  - Hovering or focusing a wedge shows its range, net, legs and % green in the centre. By default the centre shows the best slot.
- **Insight lines:**
  - the best and worst slot, including how many days that slot was green;
  - before and after the median entry time, rounded to the quarter hour;
  - the best "stop entering" time, against what was actually made;
  - overnight legs;
  - legs outside the session.
- **"If you stopped entering at…":** a curve in 15-minute steps, where each point is the net of the legs entered before that time, as they closed. A dashed line marks what was made.
- **Extras:**
  - a weekday × half-hour heatmap of net and legs;
  - the slot list, with green days per slot.
- **First run on production** (live, all time, 1,740 legs over 45 days):
  - 09:15–09:45 entries made +₹42,924, and 14:45–15:15 entries lost ₹20,999.
  - Stopping new entries at 14:15 would have ended at +₹96,593, against the +₹61,627 actually made.

## 14. Rulebook Lab — "what if you had followed a rule?" — Done (`/rulebook`)

Real P&L replayed under rules you switch on.

- **Filters:** WHEN / INDEX / BOOK, as on The Clock.
- **Presets ("START FROM"):** As traded, No entries from 13:30, Book a leg at +₹10k, Morning only, Day stop −₹15k, 3 legs a day, Tilt guard, Combined, Your rulebook.
- **The rulebook (toggles):**
  - WHAT RUNS: Desks;
  - WHEN: No entries before, No new entries from, Skip weekdays;
  - KNOWN AT 09:15: Skip days that open (with a gap), Skip expiry days;
  - HOW MUCH: Max legs a day, Stop for the day at a booked loss of …, a day target, a tilt stop (after N losses), a cool-down.
- **The result:**
  - the P&L under the rulebook vs as traded, with a `no change` chip and `0 of 3451 legs skipped · over 57 trading days`;
  - a cumulative chart of as traded (dashed) vs the rulebook (solid), with the difference shaded;
  - tiles of P&L, legs, win rate, worst day, deepest dip and green days, each as "as traded → rulebook".
- **Every setting:** a table with SETTING (and the names it ran under), BOOK, LEGS KEPT, AS TRADED, RULEBOOK, CHANGE, DAY TEST and HALVES.
  - **REPLAY:** "Each setting alone" (as if the rule ran on that session only) or "Inside the whole book" (the combined replay, sliced).
  - **Footnote:** "a setting = every session that ran with the same settings (size and expiry aside), live and paper apart… Day test: the share of reshuffled day sets the rulebook stays ahead; halves: ✓ helped · ✗ hurt, older then newer. Under 20 legs there is no verdict."
**Here (Done):** `/rulebook`, served by `GET /api/rulebook` from [rulebook.py](../quick_scalp_live/rulebook.py). It is display only and replays closed legs from `trade_log`.
- **Rules:**
  - desks;
  - no entries before, no new entries from;
  - skip weekdays;
  - skip expiry days (the contract expires that day, taken from the symbol);
  - max legs a day;
  - a day stop and a day target on booked P&L;
  - book a leg at +₹X;
  - a tilt stop after N losses in a row;
  - a cool-down for N minutes after a loss.

  "Book a leg at +₹X" uses the recorded `highest_price`, so legs without one stay as traded. **Gap-open days are not built yet**, because the store has no index 09:15 open or previous close.
- **How the day rules replay:** each day is walked in entry order, and a rule only sees exits of kept legs that happened before the entry. A leg already open when a stop triggers is kept as it closed. Days are kept per book (live and paper apart).
- **Presets:** As traded, No entries from 13:30, Book a leg at +₹10k, Morning only (to 12:00), Day stop −₹15k, 3 legs a day, Tilt guard (3 in a row plus a 10-minute cool-down), Combined, and Your rulebook (saved per browser).
- **The result:**
  - the P&L and a change tag;
  - skipped legs and trading days;
  - the day test and halves;
  - a cumulative chart of as traded (dashed) against the rulebook, with the difference shaded;
  - six tiles, each shown as "as traded → rulebook".
- **Every setting:** one row per desk and book. The bot keeps no history of parameter changes, so a desk whose settings changed is still one row.
  - The replay can run each setting alone or inside the whole book.
  - **Day test:** a bootstrap of 400 resampled day sets, giving the share on which the rulebook stays ahead.
  - **Halves:** older days, then newer, marked ✓ or ✗.
  - Under 20 legs there is no verdict.
- **First run on production** (live, all time, the 15 desks in use, 592 legs, +₹91,546 as traded):
  - **Tilt guard:** +₹1,07,668, with the deepest dip falling from ₹31.3k to ₹12.6k, but only 278 legs kept.
  - **No entries from 13:30:** +₹1,02,636.
  - **Book a leg at +₹10k:** +₹1,02,653.
  - **Skip expiry days:** +₹74,746, which hurt.

## 15. Signal Funnel — "what became of every signal" — Done (`/funnel`)

- **Funnel bars:**

  | Stage | Count | Leaks to the next stage |
  |---|---|---|
  | Rule fired | 3754 (100%) | −14 skipped (side busy), −255 missed |
  | Raised an entry | 3485 (93%) | −19 raised, no leg |
  | Became a leg | 3466 (92%) | −24 still open |
  | Closed | 3442 (92%) | −2348 closed red |
  | Closed green | 1094 (29%) | |

- **Tiles:**
  - SIGNAL → LEG 92%;
  - SIGNAL → GREEN 29% ("the legs booked +₹13,55,156");
  - BIGGEST LEAK BEFORE A LEG (`255 missed`: the rule entered but no order was raised);
  - SIGNAL TO FILL (`2 s` median, `9 in 10 within 8 s`).
- **Desk by desk:** a stacked bar per desk (closed green, closed red, still open, raised no leg, missed, skipped side busy, refused), with counts and P&L.
- **Matching rule:** "A raised signal became the leg of the same session and side whose own signal time is within a minute of it … else the first that went in within 2 minutes."
**Here (Done):** `/funnel`, served by `GET /api/funnel` from [funnel.py](../quick_scalp_live/funnel.py). It is read-only.
- **What a signal is:** one entry attempt for a strategy and side. It is made of:
  - its `order_intents` with role ENTRY;
  - bot-side blocks with no intent: `ENTRY_BLOCKED_POLICY` and `PREMIUM_STRIKE_ENTRY_SKIPPED`;
  - `LIVE_ENTRY_FAILED` / `ENTRY_FAILED` events, but only when no intent sits within 3 s of them.

  Attempts on the same strategy, side and mode within 20 s count once, so the N2 +3 s and +6 s attempts are one signal. A filled attempt closes the signal.
- **Stages, furthest reached:**
  - **blocked:** the bot's gate stopped it before any order was prepared;
  - **refused:** an intent was recorded, but the bot did not send it (margin estimate, funds pre-check, quantity mismatch);
  - **sent, no fill:** the order reached the broker but nothing filled (RMS reject, partial fill, protective stop not accepted);
  - **leg:** a trade exists, joined on trade id = the intent's correlation id. It is then open, green (P&L > 0) or red.
- **Funnel stages:** Signal fired → Passed the bot's gates → Order sent → Became a leg → Closed → Closed green. Each stage shows its leak count.
- **Tiles:**
  - signal → leg;
  - signal → green, with the legs' P&L;
  - the biggest leak before a leg;
  - signal to fill: the median and 90th percentile from the first attempt to the trade's `entry_time`;
  - signals that needed a retry;
  - signals lost before a leg.
- **Panels:**
  - desk by desk: one stacked bar per strategy, with P&L;
  - the leak table: stage, reason, signal count, strategies, last seen;
  - "got past on a retry": failed attempts inside signals that still filled;
  - signals by day;
  - recent misses.
- **Filters:** Today, 7D, 30D or All (400 days), strategy, Live or Paper.
- **Event mode:** events carry no mode, so a block takes the mode of that strategy's intents on the same day, and otherwise its current mode.
- **First run on production** (13–19 Nov, live): 156 signals, 96 legs and 35 signals lost to "margin estimate refreshing". That is the slow-entry problem fixed on 18 Nov. In the same week, 200 failed attempts were rescued by a retry.

## 16. Chart Desk — manual trading from the chart — Not planned without approval

- **Session tabs:** `NIFTY 24550 CE 5m PAPER`, `SENSEX 82300 CE 5m PAPER`, and `+ NEW SESSION`.
- **Header:** contract, LTP and day change, day range bar, OPEN P&L, BOOKED TODAY, FEED LIVE, `AUTO SQ-OFF 03:15 PM`, STOP.
- **Chart:** a candle-close countdown (`5m 04:50`) and draggable lines: TARGET (`250.39 · +44.94 · +21.87% · +₹2,921.10`), ENTRY (`205.45 · R:R 1 : 1.28 · 65 QTY`), STOP (`170.35 · −35.10 · −17.08% · −₹2,281.50`). A shaded risk/reward box sits between the lines.
- **SETUPS panel (draft):**
  - an R:R slider;
  - TARGET / ENTRY / STOP steppers with ₹ outcomes;
  - QUANTITY;
  - STOP EXITS ON: Touch / Candle close;
  - ENTER WITH: Market / Limit / Both / Now;
  - `ARM — WATCH FOR ENTRY`.
- **Ledger strip:** NET, W·L, WIN RATE, PROFIT FACTOR, AVG WIN·LOSS, BEST·WORST.
- **Here:** this places orders. CLAUDE.md requires approval before adding or changing live order paths, so it is recorded for reference only. The candle-close countdown and the price-line labels with ₹ outcomes can be reused on our charts without order placement.

## 17. Atlas — page directory and command palette — Done (in `nav.js`)

Seen 19 Nov 2026. A full-screen directory of every page.

- **Header:** `ATLAS · 112 pages · 8 sections`.
- **Search box:** "Find a page — search names and what they do", with `↑ ↓ · ↵ open · Esc`.
- **Views:** COLUMNS / TILES / MAP. Close with ×.
- **Section chips with counts:** ALL 112, LIVE 11, OPTIONS 6, INSIGHTS 33, SCANNERS 6, BACKTEST 19, STUDY 21, BOTS 6, SETUP 10. Each has its own colour, and clicking one opens only that section.
- **"FRESH · 29 pages added in the last 3 weeks":** a carousel of `NEW` tiles, each with an icon, name, a one-line question ("Did a rule earn its keep?") and `INSIGHTS · 2 days ago`.
- **Columns:** one per section, with a coloured icon, the section name, a one-line purpose ("Watch and run today", "Learn from what already…") and a count. Each page row has:
  - an icon, the name, and a `NEW` or `HERE` badge;
  - a one-line description;
  - a star that pins the page.
- **Footer:** "★ pins a page to the top of this menu and the left rail · click a colour above to open one section".
- **Page ideas seen**, kept here for later:
  - Live: Mission Control, Positions, Broker Book, Signals, Notifications;
  - Insights: Profit Plan, Pair Lab, Twin Lab, Time Machine, Market Weather, Money Left, The Clock, Rulebook Lab, What-If Lab, Edge Health, Tilt Monitor, Twin Gap, Loss Autopsy, Signal Scorecard, Stop × Target, First-Hour Oracle, Desk Orchestra, Sizing Lab, Today's Playbook, Recovery Lab, Expiry Day Lab, Carry Overnight Lab, Event Days, VIX Fit;
  - Setup: Tags, Symbols, Instruments, Data Manager, Backtest Baskets, Brokers, Telegram, Diagnostics, AI Desk, Docs;
  - plus Scanners, Backtests, Study and Bots pages.

**Here (Done):**
- **Opening it:** the nav rail's search button, `Ctrl+K` / `⌘K`, or `/`.
- **The palette:** searches page names and descriptions, with section chips (Trading, Research, System) and column groups. ↑ ↓ and ↵ open a page and Esc closes it.
- **Stars:** a star pins a page to a "Pinned" group at the top of the rail, remembered per browser.
- **Not built:** Tiles, Map and the Fresh carousel, which only make sense with many more pages.

## 9. Build order agreed so far
1. Nav rail, dark theme, compact cards, chart conditions (**done**, commit `7f03d2c`).
2. Trade autopsy: endpoint and modal (**done**).
3. "The record" per strategy (§7), with the options-edge cuts (§10) (**done**).
4. Home extras: hero widget, register, medal shelf, banked-today list, insight cards (§3), and the career overview (§12) (**done**).
5. Desk filters and cards/table view (§4.2), session-detail header and countdown (§5).
6. Then, by value: Signal funnel (§15), The Clock (§13), Rulebook Lab (§14), Setups ranking (§11). Chart Desk (§16) only with explicit approval, because it places orders.
