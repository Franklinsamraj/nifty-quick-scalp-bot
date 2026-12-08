# NIFTY and SENSEX Quick Scalp — Dhan bot

For copy-paste local run, AWS deployment, restart, log, tunnel, and token-update
commands, use the [operations runbook](docs/operations-runbook.md).

The same service runs three strategies for Nifty and three for Sensex.
Each has separate positions, settings and paper/live controls. Sensex uses
index security ID 51, BSE_FNO option contracts and exchange-provided lot sizes.

## Strategy rules

- **S1 Quick Scalp:** entry is available once the completed 09:15 option high
  and VWAP are available (normally from 09:16). There is no configurable entry
  start/end window. Option LTP must meet the opening high and projected VWAP;
  the existing index spot/VWAP bias applies when those values are available.
  Exit on a completed 1m option close below its session VWAP, fixed target,
  session square-off or manual exit. New S1 positions have no standard
  fixed-price SL or broker stop order. Strikes are ITM+1 from the 09:15 close,
  or, with an opt-in premium range (e.g. ₹200-400), the in-range strike with
  the most volume (or OI) at 09:16, falling back to ITM+1 when none qualifies.
  Deployments can pick **ATM ± offsets** instead of ITM+1 from the 09:15 close (4 Dec 2026).
- **S2 VWMA:** option closes versus rolling VWMA and index closes versus EMA,
  on both 1m and 3m. Index Supertrend (10,1) on 1m and (10,2) on 3m must agree.
- **S3 MA:** 9 EMA versus 14 SMA of HLC3 for index, call and put, on both
  1m and 3m. The same two index Supertrend confirmations apply.
- **N2 Nifty ST / Sensex ST:** completed index 5m + 3m Supertrend (21,1) arm,
  then selected-option green and opposite-option red on completed 1m candles.
  Sensex ST also requires Nifty 50 3m to agree before it arms; its exits use
  Sensex alone. A Sensex strike that stops ticking for 60 s is skipped and that
  side moves one strike ITM until a strike that trades is found. An opt-in adaptive exit trails the index 5m ST while the index
  15m ST agrees with the position, and the 3m ST otherwise. An index ST exit can
  reverse into the opposite side in the same minute once that side passes every
  entry check. A target exit (the fixed target, or a ladder level that sells the last lots)
  re-enters as soon as the exit fill is confirmed, checked on every tick for the rest of
  that minute. Other exits wait for the next minute. See [N2](docs/n2-nifty-st.md).
  Two optional checkboxes add completed-3m checks: the armed strike green and/or the
  opposite strike red (4 Dec 2026).
  The optional **Runner** checkbox (off by default, needs 2+ lots) books n−1 lots at +T,
  keeps one lot to the index ST reversal, re-enters the n−1 lots at once (own SL below
  their price) and aims each cycle at its own re-entry price + T (4 Dec 2026).
  An optional **profit lock** (N2 and Quick Scalp, off by default) exits at entry + M once
  the trade has been up N points; on N2 the immediate re-entry check follows, as after a
  target (4 Dec 2026).
  Optional, off by default (9 Dec 2026): a **limit on entries per 5m trend**, with a dashboard
  override for the current trend, and a **stop-loss set as a multiple** (3×) of the target or of
  the median best move of past trades.
- **Nifty ST 3m** (deployment type `ST3_NIFTY`, ids `NIFTY_ST3M<n>_INDEX_CONSENSUS`,
  3 Dec 2026): N2 without the 5m gate. Completed Nifty 3m Supertrend (21,1) arm, then the
  same option 1m pair. Exits, strikes, sizing and re-entries are N2's.

For a call entry, the index and call charts must be bullish and the put charts
bearish; reverse those directions for a put entry. These six chart checks plus
two index Supertrend checks give eight conditions. S2/S3 arm at 7/8 and enter
at 8/8 using completed, current, aligned candles. A green entry candle is not
required. After a full fixed-target exit, the next option tick can re-enter
using the still-valid completed-candle setup and the current option price.
Indicator warmup and existing feed, pause, session and global risk gates apply.
S2 retains its 09:31–14:59 entry window and 15:10 square-off; S1/S3 square off
at 15:15.

Default entry size is one lot. Targets default to 10 points for Nifty and
20 points for Sensex, including S1. Dashboard settings can override these
defaults; existing saved custom settings are preserved.

## Partial exits and trailing

Allocate some lots to the fixed target and reserve others for indicator
trailing. Optional earlier partial exits have their own lot count and target.
With one entry lot, a partial exit is not possible.

- S1: completed 1m close below session VWAP; remaining lots continue under
  this rule after a partial exit.
- S2: optional strike 3m close below its 3m VWMA.
- S3: optional strike 3m close below its 3m 14 SMA.
- S2/S3: optional combined 1m Supertrend (10,1) reversal. For a call position,
  the index must be red and the opposite put green; for a put position,
  the index must be green and the opposite call green.

The reversal is also displayed in the open-position table independently of
the selected trailing rule. S2/S3 retain their configurable fixed stop and
optional option Supertrend trailing. Pending exits persist across restarts
and are not blindly submitted again.

## Execution and dashboard

Live entries and exits use ordinary orders routed to the contract's exchange:
NSE_FNO for Nifty options, BSE_FNO for Sensex options. S2/S3 use separate
broker-side STOP_LOSS protection; S1 relies on the bot's candle-close VWAP exit.
Paper mode uses market data without placing orders. Live mode still requires
the configured unlock phrase.

The dashboard shows all six strategies, their entry checks, shared open
positions, partial/trailing controls, trade history, order audit, global entry
policy and connection controls. Settings are editable while flat; open
positions have separate target, partial-exit and trailing controls.

Since 1 Dec 2026 the two setups, Quick Scalp (09:15 high + VWAP) and ST aligned (index
5m + 3m Supertrend), run as deployments created on the Strategies page. The built-in
Quick Scalp and N2 are parked templates that take no entries. Up to 5 deployments can
run live. A deployment's name is generated from its settings (for example `Nifty ST · 3L ·
ITM3 · T +10 all · trail 5m · no SL`) and follows every settings change. Each trade stores
the settings it was opened with and its lowest premium after entry. The create form shows
the median best move after entry by days to expiry, with the hit rate of the target you type.
Replay, the duplicate MA strategy and archived S5 have been removed.
Historical trade records are retained.

Since 2 Dec 2026, a live entry whose premium is more than the available balance is skipped
and may enter again from the next minute. No order is sent, and it no longer pauses until
Resume. Within 5 s of one of the bot's own sells, the entry instead retries on the next
balance read, because Dhan credits the sale a moment after the fill. A Dhan RMS rejection
still pauses. Resume and Pause commands are logged (`STRATEGY_RESUMED` / `STRATEGY_PAUSED`).

The dashboard daily and position P/L locks are trailing floors, not profit
targets. A new floor must be below the current running P/L. For example, at
₹6,000 a ₹5,000 floor is valid and exits if P/L falls back to ₹5,000; at
−₹1,000, a −₹1,500 floor is valid. A daily-floor exit pauses all strategies.

The automatic trailing profit floor (Global controls) watches today's live algo P&L,
booked plus open, before charges. Once the day's peak reaches ₹20,000 it keeps 60% of
the peak (both adjustable); if live P&L falls back to that level it closes the open
live positions and pauses the live strategies for the day. Paper trading is not
affected. The after-charges profit halt (default ₹20,000) halts everything at the
first flat moment above its level, so turn it off or raise it to let the floor trail.

Supertrend (21,1) reversal exits on completed 3m and 5m candles are available to every
strategy: N2 / Sensex ST through their exit rule and partial rule (index or held strike,
1m / 3m / 5m), and Quick Scalp through two opt-in settings, a final exit and a once-only
partial (index 3m / 5m, held option 1m / 3m / 5m), which must agree with the trade before a
reversal counts. Quick Scalp ladder levels can also fire on those Supertrend reversals instead
of a price; their lots are held back from the fixed target. All are off unless selected.

The stock-options screener (`/screener`, its own service, display only) also runs N2's
Supertrend entry as a paper strategy on the stocks its smart-money score picks, in the
pick's direction: the stock's 15m, 5m and 3m
Supertrends (21,1) aligned, then the ATM CE/PE pair on 1m, trailing on the stock's 5m
Supertrend while its 15m agrees and the 3m when it does not. An optional futures check (off by
default) also needs the stock future's OI to back the trade. Every minute is saved, and the page replays any saved day with play / pause.
Each pick card opens a chart with the Supertrend lines and the entries and exits marked. Each book can trade the smart-money picks, the top N stocks by score
or every scored stock, and can be limited to the day's strongest (or, for shorts, weakest) sectors. A **Smart
money today** panel ranks stocks by their average score over the day, grouped by NSE sector.
A past day's Supertrend part can be rebuilt from Dhan history. See
[Screener Supertrend strategy](docs/screener-st-strategy.md).

Detailed rules: [S1](docs/strategy-1-0915-quick-scalp-entry-exit.md),
[S2](docs/strategy-2-vwma-entry-exit.md), [S3](docs/ma-crossover-entry-exit.md).

### Dashboard connection and AWS service controls

In **Settings → Dhan credentials**, use **Verify Credentials & Reset WebSocket**
to validate the currently configured token and reconnect the market and order
feeds. The bot pauses new entries until its normal reconnect/backfill barrier is
complete; no positions are closed.

For the Lightsail deployment only, set the following in
`/etc/nifty-quick-scalp.env` and restart the service once manually:

```bash
DASHBOARD_ALLOW_SERVICE_RESTART=true
sudo systemctl restart nifty-quick-scalp
```

The **Settings → Operations → Restart AWS Service** button will then be enabled.
It is available only to an authenticated dashboard session and is blocked if any
strategy has an open position. The service exits cleanly and systemd starts its
replacement process; the dashboard reconnects after a few seconds.

Dashboard API:

- `GET /healthz` — small unauthenticated process check;
- `GET /api/status` — authenticated status;
- `PUT /api/settings` — flat-only runtime settings;
- `POST /api/pause` and `POST /api/resume`;
- `POST /api/kill` — closes only the bot-recorded position and pauses entries.

All state-changing requests are marshalled through a priority control queue and
executed by the single trading event-loop thread.

## Local setup (Windows, paper mode)

Use Python 3.11, 3.12, or 3.13 and keep the project in a short path if Windows
long-path support is disabled.

This project is maintained on Python 3.12. Run the bootstrap command below after
installing Python 3.12, whenever `.venv` fails to start, or after a Python update.
It validates the environment and recreates only the disposable `.venv` directory
when its interpreter is stale:

```powershell
.\scripts\ensure-venv.ps1 -InstallDependencies
```

```powershell
cd "C:\Users\frank\OneDrive\Documents\Nifty Quick Scalp"
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -e ".[dev]"
Copy-Item .env.example .env
```

Edit `.env` with the current Dhan Client ID and access token. Leave
`LIVE_TRADING_CONFIRM` empty. Then:

```powershell
python -m quick_scalp_live preflight
python -m quick_scalp_live run --mode paper
```

Open `http://127.0.0.1:8700/`. Stop with `Ctrl+C`.

Command-line overrides are optional:

```powershell
python -m quick_scalp_live run --mode paper
```

The dashboard's persisted runtime values take precedence on later starts. Use
Reset defaults in the dashboard to return to the config/environment values.

### Daily local run workflow

From the project root, activate the virtual environment and start the service:

```powershell
cd "C:\Users\frank\OneDrive\Documents\Trading\Algo\Nifty Quick Scalp bot"
.\.venv\Scripts\Activate.ps1
python -m quick_scalp_live run --mode paper
```

Open `http://127.0.0.1:8700/` and use the dashboard to review feed health,
NIFTY ticks, strategy state, positions, orders, and API Audit records. Stop the
local process with `Ctrl+C`.

Before switching any local strategy to live mode, confirm that `.env` contains
the exact acknowledgement below. Keep `TRADING_MODE=paper` unless you intend
to use the dashboard's strategy-level Live Mode control.

```dotenv
LIVE_TRADING_CONFIRM=I_UNDERSTAND_REAL_ORDERS
```

Never commit or upload `.env`; it contains the Dhan access token.

## AWS Lightsail Ubuntu deployment

### 1. Create and secure the instance

1. Create an Ubuntu 24.04 LTS Lightsail instance. A 1 GB instance is adequate
   for this single-process service; monitor memory during paper validation.
2. Attach a Lightsail static IPv4 address and note it.
3. In the Lightsail firewall, keep SSH (TCP 22) restricted to your home/public
   administration IP when practical. Do **not** open port 8700 publicly.
4. In DhanHQ, whitelist the attached Lightsail static IPv4 address. Run
   preflight from the instance to verify what Dhan reports.

### 2. Upload and install

From Windows PowerShell, upload the project directory:

```powershell
scp -i C:\Keys\LightsailDefaultKey-ap-south-1.pem -r "C:\Users\frank\OneDrive\Documents\Nifty Quick Scalp" ubuntu@YOUR_STATIC_IP:/home/ubuntu/
ssh -i C:\Keys\LightsailDefaultKey-ap-south-1.pem ubuntu@YOUR_STATIC_IP
```

On Ubuntu:

```bash
cd "/home/ubuntu/Nifty Quick Scalp"
sudo bash deployment/install_ubuntu.sh
sudo nano /etc/nifty-quick-scalp.env
```

Initially use:

```dotenv
DHAN_CLIENT_ID=your_client_id
DHAN_ACCESS_TOKEN=your_current_token
TRADING_MODE=paper
TRADING_LOTS=1
LIVE_TRADING_CONFIRM=
DASHBOARD_USERNAME=
DASHBOARD_PASSWORD=
```

Preflight and start:

```bash
sudo -u ubuntu bash -lc 'set -a; source /etc/nifty-quick-scalp.env; set +a; cd /opt/nifty-quick-scalp; .venv/bin/python -m quick_scalp_live preflight'
sudo systemctl start nifty-quick-scalp
sudo systemctl status nifty-quick-scalp --no-pager
sudo journalctl -u nifty-quick-scalp -f
```

### 3. Private dashboard access

The safest quick option is an SSH tunnel from a laptop:

```powershell
ssh -i C:\Keys\LightsailDefaultKey-ap-south-1.pem -N -L 8700:127.0.0.1:8700 ubuntu@YOUR_STATIC_IP
```

Open `http://127.0.0.1:8700/` while the tunnel is connected.

For phone and laptop access, install Tailscale on the instance and join the
same tailnet as your devices:

```bash
curl -fsSL https://tailscale.com/install.sh | sh
sudo tailscale up
sudo tailscale serve --bg 8700
tailscale serve status
```

Open the HTTPS address printed by Tailscale from an authenticated tailnet
device. Keep `dashboard_host: 127.0.0.1`, do not enable Tailscale Funnel, and do
not add a Lightsail firewall rule for 8700. Tailnet access is the outer access
control; optional dashboard Basic Auth can be configured in the environment as
an additional layer.

### 4. Push a code update from Windows to AWS

The repository includes `deployment/deploy_to_lightsail.ps1`. It packages the
current source while excluding `.env`, `.venv`, `runtime`, and logs; uploads the
package; synchronizes it to `/opt/nifty-quick-scalp`; reinstalls the editable
package; and restarts `nifty-quick-scalp`.

Before deploying, save the code changes locally and ensure the local virtual
environment exists. From PowerShell in the project root, run:

```powershell
.\deployment\deploy_to_lightsail.ps1 -LightsailIP YOUR_LIGHTSAIL_STATIC_IP
```

If the Lightsail SSH key is in a different location, provide it explicitly:

```powershell
.\deployment\deploy_to_lightsail.ps1 `
  -LightsailIP YOUR_LIGHTSAIL_STATIC_IP `
  -KeyPath "C:\Keys\LightsailDefaultKey-ap-south-1.pem"
```

The script ends by showing the `systemctl` service status. If deployment is
successful, access the dashboard through the SSH tunnel:

```powershell
ssh -i "C:\Keys\LightsailDefaultKey-ap-south-1.pem" -N -L 8700:127.0.0.1:8700 ubuntu@YOUR_LIGHTSAIL_STATIC_IP
```

Then open `http://127.0.0.1:8700/`. The AWS credentials remain in
`/etc/nifty-quick-scalp.env`; deployment deliberately does not overwrite them.

### Update the AWS access token from Windows

After replacing `DHAN_ACCESS_TOKEN` in your local `.env`, run this from the
project root in PowerShell:

```powershell
.\deployment\update_lightsail_token.ps1 -LightsailIP YOUR_LIGHTSAIL_STATIC_IP
```

If your SSH key is elsewhere, add `-KeyPath "C:\path\to\key.pem"`. The command
sends only the access token over SSH, updates its entry in the protected AWS
environment file, restarts the service, and displays its status. It does not
deploy code or change the other AWS environment settings. SSH access must be
configured for the `ubuntu` account, including passwordless `sudo` as on the
standard Lightsail Ubuntu image.

### 5. AWS service operations and troubleshooting

Use these commands after connecting to the instance with SSH:

```bash
sudo systemctl status nifty-quick-scalp --no-pager
sudo systemctl restart nifty-quick-scalp
sudo journalctl -u nifty-quick-scalp -f
```

To view recent logs without following them continuously:

```bash
sudo journalctl -u nifty-quick-scalp --since "30 minutes ago" --no-pager
```

The service environment is protected and normally readable only by root. Load
it through `sudo bash -lc` when a diagnostic needs Dhan credentials; do not use
`sudo -u ubuntu source /etc/nifty-quick-scalp.env`, which will fail with
permission denied.

### 6. Monday paper validation

Start before 09:15 IST. If the service is first started after the entry window
has begun without same-day state, it locks new entries to prevent an accidental
duplicate trade. Validate at least:

- the selected ITM+1 strikes and exact 09:15 option highs;
- VWAP versus a Dhan one-minute chart using the same HLC3/session inputs;
- live-feed reconnect/backfill behaviour;
- lots, exchange lot size, target, and per-trade stop calculations;
- paper entries/exits and P/L for full quantity;
- pause/resume, persisted settings, and emergency exit while in paper mode;
- service restart recovery and the daily token update procedure.

### 7. Explicit live enablement

Only after paper validation, edit `/etc/nifty-quick-scalp.env`:

```dotenv
TRADING_MODE=live
LIVE_TRADING_CONFIRM=I_UNDERSTAND_REAL_ORDERS
```

Then restart and watch the logs/dashboard:

```bash
sudo systemctl restart nifty-quick-scalp
sudo journalctl -u nifty-quick-scalp -f
```

Before every session, verify the current access token, static-IP result,
available margin, selected expiry/strikes, entry state, and that the account is
flat in those selected contracts. Begin with one lot.

## Operations

```bash
sudo systemctl status nifty-quick-scalp --no-pager
sudo systemctl restart nifty-quick-scalp
sudo systemctl stop nifty-quick-scalp
sudo journalctl -u nifty-quick-scalp -n 200 --no-pager
sudo -u ubuntu /opt/nifty-quick-scalp/.venv/bin/python -m quick_scalp_live status --config /opt/nifty-quick-scalp/config.yaml
```

Persistent files:

- `/opt/nifty-quick-scalp/runtime/quick_scalp_live.sqlite3`;
- `/opt/nifty-quick-scalp/logs/quick_scalp_live.log`;
- `/etc/nifty-quick-scalp.env` (mode and secrets, permission `0600`).

The dashboard keeps LIVE and PAPER results separate. Its top cards show each
mode's realized and open P/L, and the order book and API audit use LIVE/PAPER
tabs. The dashboard's overall daily loss limit applies only to combined
realized P/L from LIVE strategies. Paper losses never stop paper entries or
affect live trading. Cross-strategy checks remain isolated by execution mode.

Back up the SQLite database while the service is stopped. Never commit `.env`
or paste access tokens into screenshots/logs.

## Project map

- `quick_scalp_live/strategy.py` — strike, VWAP, entry/exit, and per-trade risk;
- `quick_scalp_live/marketdata.py` — Dhan REST and reconnecting WebSockets;
- `quick_scalp_live/broker.py` — ordinary INTRADAY orders and protective SLM;
- `quick_scalp_live/runner.py` — serialized engine, recovery, and controls;
- `quick_scalp_live/dashboard.py` — responsive FastAPI dashboard/API;
- `quick_scalp_live/store.py` — SQLite state, trades, settings, and events;
- `docs/strategy-1-0915-quick-scalp-entry-exit.md` — Strategy 1 entry, re-entry, and exit rules;
- `docs/strategy-2-vwma-entry-exit.md` — Strategy 2 entry, re-entry, and exit rules;
- `docs/ma-crossover-entry-exit.md` — Strategy 3 entry, re-entry, and exit rules;
- `deployment/` — Ubuntu installer, environment template, and systemd unit;
- `tests/` — strategy, feed parser, broker, dashboard, and persistence tests.

This software is operational tooling, not a guarantee of profit or investment
advice. Use paper mode first and supervise the initial live sessions.
