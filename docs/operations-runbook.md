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

## Emergency live-market recovery

Use **Emergency Halt** when repeated execution/reconciliation failures occur. It pauses all strategies, blocks entries, stops market and order WebSocket processing, discards queued Telegram notifications and mutes further automatic alerts. The dashboard stays available. It does not submit, cancel or modify a Dhan order and does not close a broker position.

Telegram live alerts with the same title are also limited to one every five minutes, so a recurring failure cannot flood the chat before Emergency Halt is applied.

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

## Update only the AWS Dhan token

After updating the token in the local `.env`, run:

```powershell
.\deployment\update_lightsail_token.ps1 -LightsailIP 13.127.32.7
```

This updates the protected AWS environment file and restarts the service. It
does not deploy source code or copy the rest of the local `.env`.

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
