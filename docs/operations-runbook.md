# Operations runbook

Run every command below from the project root:

```powershell
cd "C:\Users\frank\OneDrive\Documents\Trading\Algo\Nifty Quick Scalp bot"
```

## Run locally

### First-time setup or broken virtual environment

```powershell
.\scripts\ensure-venv.ps1 -InstallDependencies
```

If `.env` does not exist yet, create it once and add the current Dhan client ID
and access token:

```powershell
Copy-Item .env.example .env
```

Keep `TRADING_MODE=paper`. Leave `LIVE_TRADING_CONFIRM` empty unless live order
placement is deliberately required.

### Start the bot in paper mode

```powershell
.\.venv\Scripts\Activate.ps1
python -m quick_scalp_live preflight
python -m quick_scalp_live run --mode paper
```

Open <http://127.0.0.1:8700/>. Stop the local process with `Ctrl+C`.

If PowerShell prevents virtual-environment activation, run the interpreter
directly:

```powershell
.\.venv\Scripts\python.exe -m quick_scalp_live run --mode paper
```

## Test locally

```powershell
.\.venv\Scripts\python.exe -m pytest -q -p no:cacheprovider
node deployment\check_dashboard_syntax.cjs
node deployment\check_dashboard_views.cjs
```

## Deploy and restart AWS

The current Lightsail static IP is `13.127.32.7`. The deployment script's
default SSH key is:

```text
C:\Users\frank\Downloads\keys\LightsailDefaultKey-ap-south-1.pem
```

Deploy the current source and restart the service:

```powershell
.\deployment\deploy_to_lightsail.ps1 -LightsailIP 13.127.32.7
```

The script excludes `.env`, `.venv`, runtime state, and logs from replacement.
It packages the source, uploads it, validates it, synchronizes it to
`/opt/nifty-quick-scalp`, installs the package, restarts the service, and prints
the final systemd status.

If the SSH key moves:

```powershell
.\deployment\deploy_to_lightsail.ps1 `
  -LightsailIP 13.127.32.7 `
  -KeyPath "C:\path\to\LightsailDefaultKey-ap-south-1.pem"
```

## Check AWS status and logs

```powershell
ssh -i "C:\Users\frank\Downloads\keys\LightsailDefaultKey-ap-south-1.pem" ubuntu@13.127.32.7 "sudo systemctl status nifty-quick-scalp --no-pager"
```

```powershell
ssh -i "C:\Users\frank\Downloads\keys\LightsailDefaultKey-ap-south-1.pem" ubuntu@13.127.32.7 "sudo journalctl -u nifty-quick-scalp -n 100 --no-pager"
```

Restart without deploying code:

```powershell
ssh -i "C:\Users\frank\Downloads\keys\LightsailDefaultKey-ap-south-1.pem" ubuntu@13.127.32.7 "sudo systemctl restart nifty-quick-scalp && sudo systemctl status nifty-quick-scalp --no-pager"
```

## One stuck position: Reconcile

A live Dhan position on the dashboard has a **Reconcile** button. It reads **Stuck: reconcile** when an unconfirmed order is blocking the position. It compares the bot with fresh Dhan orders and quantities, shows what it found, and changes something only after you confirm. It never buys or sells.

| Dhan shows | What Reconcile does |
|---|---|
| The same quantity as the bot, no sell unaccounted for | Clears the block. The bot manages the position again, so its exit rules can sell at once. It warns if the open SL orders do not cover the whole quantity. |
| Flat, and the sells since entry (by SL, by the bot or by hand) add up to the position | Records the exit at the average price, closes the trade in the bot and cancels any SL left behind. |
| Anything else (part sold, extra quantity, an order still open, a hand-placed buy, another strategy on the contract) | Nothing. It says what does not match. |

When it refuses on quantity, try **Exit** first. If that also fails, sell the position's remaining quantity in Dhan and press Reconcile again. Afterwards check the target and SL: a target whose sell failed may not be retried. Events: `MANUAL_RECONCILE_APPLIED` and `MANUAL_RECONCILE_REFUSED`.

## Emergency live-market recovery

Use **Emergency Halt** when repeated execution/reconciliation failures occur. It pauses all strategies, blocks entries, stops market and order WebSocket processing, discards queued Telegram notifications and mutes further automatic alerts. The dashboard stays available. It does not submit, cancel or modify a Dhan order and does not close a broker position.

Telegram live alerts with the same title are also limited to one every five minutes, so a recurring failure cannot flood the chat before Emergency Halt is applied.

Trade messages are sent only when a live exit books a loss after charges: a full exit or a partial exit whose net P/L is negative. Net is the gross P/L less the estimated charges for the exited quantity (one entry and one exit order, at the rates the record pages use), so a breakeven or small gross win that charges turn into a loss is sent. The message shows both gross and net. Entry fills, partials and target hits that stay profitable after charges, and other net-profitable exits, are not sent. Paper trades are never sent. To send entry fills again, set `ORDER_NOTIFY_ENTRIES = True` in `quick_scalp_live/telegram.py`.

After halting:

1. In Dhan, manually resolve every open position and active/pending order.
2. Confirm Dhan is completely flat.
3. Select **Clear bot state** and type `CLEAR BOT STATE` exactly.
4. The bot rechecks Dhan. If any quantity or active order remains, clearing is refused.
5. On success, SQLite is backed up and transient positions, pending executions, locks and signal state are cleared. Trade history, realized P/L, trade counts and strategy settings remain.
6. Select **Resume monitoring**. Feeds and Telegram restart, but every strategy remains paused. Review each card and explicitly select its mode before resuming entries.

Do not use Clear bot state as an exit mechanism. An unattributed manual exit cannot provide a reliable fill price automatically; preserve the broker contract note/order ID for later trade-history reconciliation.

## Open the AWS dashboard securely

Do not expose dashboard port 8700 publicly. Create an SSH tunnel:

```powershell
ssh -i "C:\Users\frank\Downloads\keys\LightsailDefaultKey-ap-south-1.pem" -N -L 8700:127.0.0.1:8700 ubuntu@13.127.32.7
```

Keep that terminal open and browse to <http://127.0.0.1:8700/>. Stop the tunnel
with `Ctrl+C`.

### Mobile access through Tailscale

The dashboard remains bound to `127.0.0.1:8700` on AWS and is not exposed by
the Lightsail public firewall. On the AWS instance, install/connect Tailscale
once and publish the local dashboard only to the tailnet:

```bash
curl -fsSL https://tailscale.com/install.sh | sh
sudo tailscale up
sudo tailscale serve --bg 8700
tailscale serve status
```

Install Tailscale on the phone, sign into the same tailnet, and open the HTTPS
URL shown by `tailscale serve status`. Do not enable Tailscale Funnel and do not
open TCP port 8700 in the Lightsail public firewall.

## Dhan access token

**Automatic renewal.** The service keeps a Dhan Web token alive with Dhan's
`RenewToken` API, which swaps a still-valid token for a new one valid for 24 h
(the old one stops working). It renews once 12 h or less remain, but never
between 09:00 and 15:40 IST, because renewal reconnects both feeds. In practice
that is about twice a day, outside market hours. The new token is saved to
`runtime/dhan_access_token` before it is applied. Each renewal logs
`DHAN_ACCESS_TOKEN_RENEWED` and sends a **"DHAN TOKEN | Dhan token renewed"**
Telegram message with the new validity. A failure logs `DHAN_TOKEN_RENEW_FAILED`
and is retried every 10 min. The failure message goes out on the first failure,
then at most hourly, and on every failure once less than an hour is left. Token
messages are sent even while an Emergency Halt mutes routine alerts. The classic
dashboard shows "auto-renews" or "auto-renew failing" next to the expiry.

**When Dhan rejects the token** (at startup, or after a failed reconnect):
- A "Dhan token rejected at startup" message is sent.
- Every 5 min the service re-checks the saved token file and the current token
  with Dhan. The check runs off the trading thread.
- The first token Dhan accepts is applied, and a "Dhan credentials restored"
  message follows.
- While nothing is accepted, a "Dhan token still rejected" message goes out at
  most hourly.

**From Telegram** (the configured chat only):

| Command | What it does |
|---|---|
| `/token` | Shows whether the token works, its expiry and time left, the last renewal and the last error. |
| `/renewtoken` | Starts a renewal now. Between 09:00 and 15:40 it asks for `/renewtoken confirm`, because a renewal reconnects both feeds and holds new entries until the backfill completes; open positions keep their broker stops. The result arrives as a token message. It refuses when the token has already expired or Dhan rejects it, since those cannot be renewed. |
| `/reloadtoken` | Re-initializes Dhan credentials. If the saved `runtime/dhan_access_token` holds a different token (the update script and renewals write it), that token is checked and applied live. If the current token already works, it reports that and changes nothing; `/reloadtoken force` re-validates it and reconnects both feeds anyway. |

An expired token cannot be renewed. If the service was stopped past the expiry,
or Dhan revoked the token (for example because a new one was generated on Dhan
Web), install a new token by hand.

**Manual update, either way:**

- Dashboard: paste the token under credentials. It is checked with Dhan and
  applied live, with no restart.
- From this PC, after putting it in the local `.env`:

  ```powershell
  .\deployment\update_lightsail_token.ps1 -LightsailIP 13.127.32.7
  ```

  This hands the token to the running service, which applies it live with no
  restart, and also updates `/etc/nifty-quick-scalp.env`. It restarts the
  service only if the service is not running; in that case it first checks the
  token with Dhan and writes both the env file and the runtime token file. The
  runtime file takes priority at startup; before 19 Nov 2026 the script wrote
  only the env file, so a token saved earlier from the dashboard kept winning.

## Stock options screener (Phase 1, display only)

> **Off since 1 Dec 2026 (13:20 IST).** The screener and the Zerodha stock executor are stopped
> and disabled, so that the live Nifty / Sensex QS and ST strategies have the host to themselves.
> On the 2-CPU, 911 MB host, measured over 14 minutes of a session: the screener wrote 193 MB and
> the executor 135 MB, against the bot's 4 MB. That is about 98% of the disk writes, made while
> the bot fsyncs every order intent (`synchronous=FULL`). Together they also used ~200 MB of RAM,
> and the bot already had pages in swap. Stopping them raised available memory from 244 MB to
> 404 MB. `deploy_to_lightsail.ps1` now leaves both off; pass `-WithScreener` to deploy and
> start them again. Their code is kept. `runtime/screener.sqlite3` (1.4 GB of scores and paper
> trades) was deleted at the user's request, so a restarted screener starts fresh. The pages are out
> of the nav, and `/updated` no longer polls `/api/stock-books`. Don't open `/screener`,
> `/stock-options` or `/equity` during market hours: those pages and the exit simulator run inside
> the trading process.
>
> **Disk housekeeping, same day:** the system journal is capped at 1 GB and 30 days
> (`/etc/systemd/journald.conf.d/size.conf`). The bot's own `logs/quick_scalp_live.log` duplicates
> the journal; it had grown to 1.76 GB unrotated, so it was emptied and is now rotated daily with
> 14 compressed copies (`/etc/logrotate.d/nifty-quick-scalp`, `copytruncate`). Old test copies and
> release tarballs in `/home/ubuntu` were removed. The pre-repair DB snapshots (in `/tmp`,
> `runtime/*.before-*`, `runtime/archives`, `~/quick-scalp-backups`) were kept. Disk use went from
> 14 GB to 6.8 GB.

The screener runs as its **own systemd service**, `nifty-quick-scalp-screener`. It never
places, modifies or cancels an order. It is a separate process with low CPU and IO priority
(`Nice=15`, `CPUWeight=10`) and a 450 MB memory cap, so it can't hold up the trading service.
The deploy script installs and restarts it after the bot.

**Daily schedule (IST, Monday to Friday):**
- **08:15 prepare** (early, because the universe is every F&O stock):
  - the NSE F&O instrument list;
  - **every F&O stock** with a quoted future, about 200–215, ranked by OI value and turnover
    (until 20 Nov 2026 it was the 40 most liquid);
  - each stock's option expiry (rolled to the next month within 3 days) and a strike ladder;
  - 20-session volume curves from 15-minute equity candles, fetched only before 09:10 and never during the session;
  - today's corporate events from NSE's event calendar.
- **09:17–15:30 scan:** a minute at second 35, `/marketfeed/quote` in requests of at most
  1,000 instruments, 1.1 s apart. That is about 4,300 instruments in 4–5 requests, on the
  screener's own Dhan session. The bot uses the quote endpoint only for a manual buy's
  fresh bid.
- **Warm-up after the prepare** (paced 1.5 s apart): 1m history for every stock and its
  opening ATM pair, roughly 08:20–08:45.
- **Data kept:** scans 20 days, Supertrend states and simulator bars 10 days. Simulator bars
  are kept only for candidates, stocks reaching a score of ±40 at a scan, which includes the
  picks.

**Where things live:**
- **Data:** `runtime/screener.sqlite3`, read by the dashboard at `/screener` and `/api/screener`.
- **Dhan token:** read from `runtime/dhan_access_token`, so it follows renewals automatically.
- **Manual event skips:** if NSE's calendar is unreachable, or to skip a stock by hand, add lines like
  `TCS Financial Results` to `runtime/screener_events.txt`.

```bash
sudo systemctl status nifty-quick-scalp-screener --no-pager
sudo journalctl -u nifty-quick-scalp-screener --since today --no-pager | tail -50
sudo systemctl stop nifty-quick-scalp-screener      # stop it; the bot is unaffected
sudo systemctl disable --now nifty-quick-scalp-screener   # keep it off across reboots
```

**Supertrend strategy and replay (paper).**
- The screener also runs N2's staged Supertrend entry, as a paper strategy, on each stock it
  has picked that day, in the pick's direction.
- It takes candles from its **own** Dhan WebSocket. This is a second market-data
  connection; Dhan allows five.
- Warm-up history is paced at least 1.5 s apart and, during the session, only at seconds
  10–29 and 40–57.
- Every minute is saved for the page's replay bar.
- To rebuild a past day's Supertrend part from Dhan history (about 5–10 minutes; never
  places orders):

```bash
cd /opt/nifty-quick-scalp && sudo -u ubuntu .venv/bin/python -m quick_scalp_live screener-rebuild --day 2026-11-19
```

Rules and data details are in [screener-st-strategy.md](screener-st-strategy.md).

The next phase (paper-tracking the logged picks) is a separate step and needs the user's go-ahead.

## Safety notes

- Never commit or upload `.env` or the SSH private key.
- Confirm the dashboard shows all strategies flat before a manual restart.
- New deployments preserve `/opt/nifty-quick-scalp/runtime`, logs, `.env`, and
  the protected `/etc/nifty-quick-scalp.env` file.
- All strategies start in paper mode. Switching an individual card to Live
  remains an explicit dashboard action and requires the live confirmation
  phrase on the host.

## Alternating-loss strategy pause

Each strategy pauses new entries after its last three completed trades are losses
in the sequence CALL → PUT → CALL or PUT → CALL → PUT. This is evaluated separately
for each strategy, index, execution mode and trading day. The loss calculation uses
the trade's total booked P/L, including partial exits, before estimated charges.
A profitable or breakeven trade breaks the streak; three same-side losses do not
trigger this rule. The pause is persisted and requires explicit Resume. Resume
acknowledges the triggering sequence; a new qualifying sequence can pause it again.
Manual Dhan trades are excluded. Existing exit protection remains active.

## Automatic after-charges profit halt

When the Dhan account and tracked live strategies are flat, Approx. P/L after
charges strictly above Rs20,000 triggers Emergency Halt. The engine checks
its account snapshot on the timer and refreshes it before allowing a new live
entry. Missing, non-finite or failed account data does not trigger this rule.
The calculation uses the same estimated charges as the dashboard, not final
broker contract-note charges. Emergency Halt pauses all strategies and stops
feeds and alerts; it does not liquidate open positions. Its state persists
across restarts. Resuming while the qualifying profit remains above Rs20,000
will halt again.

The halt never closes a trade. It only checks when everything is flat, so an
open trade always runs to its own exit; the halt can only stop the next entry.
On a trending day it ends trading at the first flat moment above the level.
To keep trading and protect the gains instead, turn the profit halt off (or
raise it) and use the trailing profit floor below.

## Trailing profit floor (live)

Set under Global controls → Trailing profit floor. Default: arms at Rs20,000,
keeps 60% of the day's peak.

- **What it watches:** today's live algo P&L before charges: booked live trades
  plus open live positions, including live deployments. Paper strategies,
  paper deployments and manual Dhan trades never count.
- **Arming:** once the day's peak reaches the activation level, the floor is
  the keep share of the peak (Rs20,000 peak → Rs12,000 floor) and rises with
  every new peak (Rs35,000 → Rs21,000). It never moves down.
- **Trigger:** when live P&L falls to the floor, every live strategy is paused
  and each open live position is closed with reason "Trailing Profit Floor".
  Paper strategies keep running. Feeds and alerts stay on; this is not an
  Emergency Halt.
- **Once a day:** after a trigger it stays off for the rest of the day. Saving
  the setting again re-arms it, measuring the peak from the current P&L;
  strategies still have to be started by hand.
- **Persistence:** the settings, the day's peak (saved each Rs100 it rises
  once armed) and the trigger survive a restart on the same day. A new
  trading day starts with no peak.
- **Saving** is refused if the new keep share would fire at once.
- Blank activation turns it off. Events: `TRAILING_PROFIT_FLOOR_ARMED`,
  `TRAILING_PROFIT_FLOOR_TRIGGERED`, `TRAILING_PROFIT_FLOOR_SET`.

The separate Daily P&L floor is a fixed level you raise by hand. It counts the booked live P/L of
deployments retired today too. Until 9 Dec 2026 retiring one dropped its profit from the total, which
fired the floor by mistake on 8 Dec.

## Levels ahead of an open trade

Each open trade's row shows the next level in front of it, for the index (above for a CALL, below
for a PUT) and for the strike (its own earlier highs). It uses the previous day's high, low and close, the
high and low of the last sessions, today's high and low (made more than 5 minutes ago), the first 15 minutes,
round numbers, and the strikes with the most call or put OI. The line turns amber within 0.06% of the
index (about 16 Nifty or 50 Sensex points) or 3% of the premium (at least 3 points). It is
display only: no exit uses it.

## No-trade zones (4 Dec 2026)

Set under Global controls → No-trade zones, one field per index, for example
`23755-24000` for Nifty. Several zones go in one field, separated by commas; a blank field
clears that index. While the index price (Nifty 50 for Nifty strategies, Sensex for Sensex
ones) is inside a zone, edges included, the shared entry gate `check_can_enter` refuses every
entry and re-entry of that index's strategies, live and paper. That covers new entries, target
and reversal re-entries, partial re-entries and combined entries. The card shows
`No trade zone nifty 23755-24000`. Open positions keep all their exits. If a zone is set and
the index price is unknown, entries wait (`NO_TRADE_ZONE_<INDEX>_PRICE_UNKNOWN`).

Zones are saved with the global policy (`runtime_settings` global / `GLOBAL`, key
`no_trade_zones`), survive restarts and stay until changed. Each change logs
`NO_TRADE_ZONES_SET` with before and after. API: `PUT /risk/no-trade-zones` with
`{"zones": {"NIFTY": [[23755, 24000]], "SENSEX": []}}`; an index left out is unchanged.

## Zerodha stock executor

The unit `nifty-quick-scalp-stock-executor` copies the screener's stocks paper book to Zerodha.
It is installed by the deploy script and starts in mode `off`, with entries paused. Setup, the
daily Kite login, the live switch and its safety rules are in
[stock-executor.md](stock-executor.md).

```powershell
ssh -i "C:\Users\frank\Downloads\keys\LightsailDefaultKey-ap-south-1.pem" ubuntu@13.127.32.7 "sudo journalctl -u nifty-quick-scalp-stock-executor -n 100 --no-pager"
```

## Screener F&O ban list

The screener fetches NSE's F&O ban list at its 08:15 prepare. The options paper book then opens
no new position in a banned stock, and the equity book and the Zerodha executor are not affected.
If the status line shows "NSE F&O ban list unavailable", add the day's banned symbols to
`/opt/nifty-quick-scalp/runtime/screener_ban.txt`, one per line, then restart the screener:

```bash
sudo systemctl restart nifty-quick-scalp-screener
```


## Dashboard tunnel on the Windows PC

`deployment\dashboard_tunnel.ps1` keeps the `localhost:8700` tunnel to the dashboard open. It
sends SSH keepalives every 15 seconds and reconnects within seconds when the tunnel drops
(Wi-Fi change, sleep or a server restart). A tunnel opened by hand keeps the port, and the
keeper takes over when it closes. `deployment\install_dashboard_tunnel.ps1` adds a Startup-folder
shortcut so the keeper runs hidden at every logon, and starts it now. `-Remove` takes it out
and stops it. The log is in `%LOCALAPPDATA%\nifty-quick-scalp\dashboard_tunnel.log`.

**Desktop icon.** `deployment\install_dashboard_shortcut.ps1` puts an "AWS Bot Dashboard" icon on
the desktop and draws its icon file into `%LOCALAPPDATA%\nifty-quick-scalp\`. Double-clicking it
runs `dashboard_connect.ps1`:

- If the dashboard does not answer, it restarts the keeper (so there's no wait for its retry
  back-off of up to 60 s) and opens `http://127.0.0.1:8700/updated` once it answers.
- If the dashboard is already up, a small window offers Open dashboard, Disconnect or Close.
  Disconnect also stops a tunnel opened by hand.
- "Connected" means the dashboard answered through the tunnel, not only that the port is open.
- `-Remove` takes the icon away.

## Fresh ticks for entries and targets

Ticks wait in the trading thread's queue, so after the thread is busy they can be seconds old.
On 26 Nov 2026, Sensex expiry day, the 09:16 prepare held the thread for about 13 seconds.
Queued ticks then showed the Sensex Quick Scalp PUT above its trigger and its target. The bot
bought at 333.45, then sold 0.2 seconds later as "Fixed Target Hit" at 334.95 against a 368.45
target.

Since then the following rules apply:

- **Entries** need a tick that waited under 2 seconds (`tick_age.FRESH_TICK_SECONDS`). The
  `consumer_lag_limit_seconds` policy can lower this limit but not raise it. A blocked entry
  shows as `MARKET_EVENT_CONSUMER_BEHIND`.
- **Profit-taking exits** wait for a fresh tick. These are the fixed target, ladder levels and
  partial targets. Each wait logs "Target reached on a tick N s old; waiting for a fresh tick".
- **Protective exits** still act on any tick. These are the stop, retrace and square-off.
- **Prepare works in slices.** Each worker prepares as its own step: Nifty Quick Scalp, then
  Sensex Quick Scalp, then the others. After any step longer than 0.5 seconds, the loop drains
  the tick queue before the next step. A finished step is kept for the day, so a retry doesn't
  redo it. Each pause logs "Prepare paused after ... to drain ticks".
- **No sleeping on the option chain.** With a premium range set, each Quick Scalp prepare reads
  the live option chain, and Dhan needs about 3 seconds between chain calls (Nifty and Sensex
  share that clock). A Quick Scalp step that would wait for that gap is skipped until a later
  timer pass instead of sleeping on the trading thread. It logs "Prepare of ... waits N s for
  Dhan's option-chain spacing".

## Deployments: generated names and parked built-ins (1 Dec 2026)

The trader runs two setups: Quick Scalp (09:15 high + VWAP) and ST aligned (index 5m + 3m
Supertrend), for Nifty and Sensex. They now all run as deployments.

- **Built-ins parked.** `EXISTING`, `SENSEX_EXISTING` and `NIFTY_INDEX_CONSENSUS` are parked
  templates. The first start with this code parks all three and saves the choice in
  `runtime_settings` (`system`, `PARKED_BUILTINS`). A parked built-in takes no entries
  (`check_can_enter` returns `BUILTIN_PARKED`) and is hidden on `/updated`, unless it still holds
  a position. A parked built-in with a position keeps managing it until flat. To bring one back,
  use Strategies → Built-in strategies → Unpark. It comes back paused.
- **Live cap 5** (was 3), 10 active in all. The 10 lots per deployment and 30 lots per combined
  order caps are unchanged.
- **After the first deploy with this change**, create the Quick Scalp and N2 setups you want as
  deployments (paper first, then a live copy). Then press Start: deployments, like everything
  else, start paused after a restart.
- **Names are generated** from the settings and follow every change. The first start renames
  existing deployments once, and the typed name is kept in the spec's `previous_names`. Every
  settings save logs `DEPLOYMENT_UPDATED` with before/after values. Every rename logs
  `DEPLOYMENT_RENAMED`.
- **Per-trade review data:** `trades.entry_config_json` (the settings at entry) and
  `trades.lowest_price` (the lowest premium since entry, written at exit).

```bash
# settings each trade was opened with, today
sqlite3 -readonly /opt/nifty-quick-scalp/runtime/quick_scalp_live.sqlite3 \
  "select strategy_id, substr(entry_time,12,8), json_extract(entry_config_json,'$.name') from trades where trading_date=date('now','localtime')"
```

## Entry delays: 09:16 fast path, funds after an exit, Resume log (2 Dec 2026)

A review of 2 Dec 2026 found no feed problem in market hours. All three disconnects were before
09:00. Entries were held back by the bot itself:

- **Quick Scalp 09:16 fast path.** Built-in Quick Scalp prepares first so it can trade the first
  tick after 09:16 while the other strategies finish. Until then, the shared entry gate refused it
  with `FEED_RECOVERY_OR_STALE_DATA`, because the bot-wide feed flags stay unsafe until the full
  prepare and its backfill finish. That happened most mornings (19, 25, 27, 30 Nov; 1 and 2 Dec),
  for 5–15 s. The fast path now passes that one check when the feed is connected and the bot is
  not yet prepared (`_check_can_enter_before_prepare`). Every other gate still applies: halt,
  token, tick age, funds, positions. A reconnect still waits for the next minute
  (`entry_resume_at`). Quick Scalp *deployments* are prepared after the full 09:16 setup, as
  before.
- **Funds right after an exit.** A target re-entry fires within half a second of its exit. Dhan
  updates the positions first and credits the money a moment later. The re-entry saw the old
  balance (₹5,649 at 12:38:20), failed "Insufficient funds", and paused until a manual Resume.
  Now:
  - An entry never reads a balance whose request started before the bot's own last fill
    (`ENTRY_SAFETY_SNAPSHOT_STALE`, about 0.5 s).
  - If the balance is still short within 5 s of one of the bot's own sells, the entry retries on
    the next balance read with no order sent and no pause. It is logged "Funds still settling
    after an exit".
- **A real shortfall skips; it does not pause.** When the bot's own premium-vs-balance check
  finds funds short (no order sent), that signal is skipped. The strategy may enter again from
  the next minute (`FUNDS_ENTRY_SKIPPED`, gate reason `FUNDS_SHORT_RETRY_NEXT_MINUTE`). Telegram
  alerts the first skip and then at most once per 15 minutes. A Dhan RMS rejection of an order
  actually sent, or a balance that cannot be read, still pauses with `FUNDS_ENTRY_PAUSED`.
  Fix those by lowering lots or adding funds, then press Resume.
- **Resume and Pause are logged.** Every dashboard or Telegram command that starts or stops a
  strategy logs `STRATEGY_RESUMED` / `STRATEGY_PAUSED` with the command. Reviews can now time
  how long an entry waited for a person.

```bash
# today's funds skips, settling retries and resumes
sqlite3 -readonly /opt/nifty-quick-scalp/runtime/quick_scalp_live.sqlite3 \
  "select substr(timestamp,12,8), event, strategy_id from events where timestamp >= date('now','localtime') and event in ('FUNDS_ENTRY_SKIPPED','FUNDS_ENTRY_PAUSED','STRATEGY_RESUMED','STRATEGY_PAUSED')"
```

## Re-entry delays: contract refresh after an exit (3 Dec 2026)

On 3 Dec, N2 re-entries on the same strike pair went out 0.3–0.8 s after the exit. Re-entries on
a new pair took 2–8 s, for example N230 at 10:03:58 → 10:04:06. The dashboard showed
`WAITING_FOR_CONTRACT_REFRESH`. There were three causes:

- **Strikes are frozen while a trade is open**, so in a trending market the pair was already out
  of date at the exit and the refresh only started then. Now the pair the market has moved to is
  fetched in the background during the trade and kept subscribed. If it is still right at the
  exit, the switch is instant (`STRIKE_SWITCH_PREWARMED`). During a trade the bot starts at most one
  new fetch every 10 s, and never fetches on the tick thread. A failure logs
  `STRIKE_PREWARM_FAILED` and falls back to the old refresh at the exit.
- **Each refresh re-parsed the whole F&O instrument master** to find two lot sizes (about 0.8 s
  of CPU per 100k rows on the dev PC, more on the server). The master is now indexed once a day
  (`InstrumentIndex`). A contract listed later in the day still triggers one reload.
- **Each refresh downloaded 7 days of 1m history for both options**, queued behind every other
  history call. It now uses the shared candle cache when that already holds the contract within the
  last 2 minutes, for example a strike another deployment watched. Otherwise it downloads as before.

The balance re-read after a fill (2 Dec) now starts as soon as the fill is confirmed instead of on
the reader's next 0.5 s cycle. Reconcile no longer logs `RECONCILE_FAILED` "entry safety snapshot
is stale" in the first seconds after the bot's own fill. That was the read in flight, not a
fault, and it is now retried quietly. A failed balance read, or one missing for more than 5 s, is
still logged.

```bash
# how quickly re-entries followed exits today (prewarmed swaps, refresh failures)
sqlite3 -readonly /opt/nifty-quick-scalp/runtime/quick_scalp_live.sqlite3 \
  "select substr(timestamp,12,8), event, strategy_id from events where timestamp >= date('now','localtime') and event in ('STRIKE_SWITCH_PREWARMED','STRIKE_PREWARM_FAILED','STRIKE_REFRESH_FAILED')"
```
