# AWS SSH operations cheat sheet

Run these commands from **Windows PowerShell** in the project directory.

## Connection details

```powershell
$Key = 'C:\Users\frank\Downloads\keys\LightsailDefaultKey-ap-south-1.pem'
$HostName = 'ubuntu@13.127.32.7'
$App = '/opt/nifty-quick-scalp'
```

Open an SSH session:

```powershell
ssh -i $Key $HostName
```

Inside the server, move to the application:

```bash
cd /opt/nifty-quick-scalp
```

## Service health

Check whether the bot is running:

```powershell
ssh -i $Key $HostName "sudo systemctl is-active nifty-quick-scalp"
```

Show service status:

```powershell
ssh -i $Key $HostName "sudo systemctl --no-pager --full status nifty-quick-scalp"
```

Show the latest logs:

```powershell
ssh -i $Key $HostName "sudo journalctl -u nifty-quick-scalp -n 100 --no-pager"
```

Follow logs live; press `Ctrl+C` to stop:

```powershell
ssh -t -i $Key $HostName "sudo journalctl -u nifty-quick-scalp -f"
```

Show logs from the last 30 minutes:

```powershell
ssh -i $Key $HostName "sudo journalctl -u nifty-quick-scalp --since '30 minutes ago' --no-pager"
```

## Check positions before restarting

This reads stored bot state and trade history. Confirm that no trade has `OPEN` status or a positive `remaining_quantity` before restarting during market hours.

```powershell
ssh -i $Key $HostName "cd /opt/nifty-quick-scalp && sudo .venv/bin/python -m quick_scalp_live status --config config.yaml"
```

Restart only when positions are flat:

```powershell
ssh -i $Key $HostName "sudo systemctl restart nifty-quick-scalp && sudo systemctl is-active nifty-quick-scalp"
```

Stop and start separately:

```powershell
ssh -i $Key $HostName "sudo systemctl stop nifty-quick-scalp"
ssh -i $Key $HostName "sudo systemctl start nifty-quick-scalp"
```

Reboot the AWS server only when the market is closed and positions are flat:

```powershell
ssh -i $Key $HostName "sudo reboot"
```

After approximately one minute:

```powershell
ssh -i $Key $HostName "sudo systemctl is-active nifty-quick-scalp"
```

## Network and Dhan diagnostics

Check the server's outbound IPv4 address. This should match the IP registered with Dhan:

```powershell
ssh -i $Key $HostName "curl -4 https://api.ipify.org"
```

Check outbound IPv6:

```powershell
ssh -i $Key $HostName "curl -6 https://api64.ipify.org"
```

Show the local and remote addresses used to reach Dhan:

```powershell
ssh -i $Key $HostName "curl -sS -o /dev/null -w 'Local IP: %{local_ip}\nRemote IP: %{remote_ip}\nHTTP: %{http_code}\n' https://api.dhan.co/v2/profile"
```

Check DNS and HTTPS reachability:

```powershell
ssh -i $Key $HostName "getent hosts api.dhan.co && curl -I https://api.dhan.co"
```

Look for Dhan, authentication, rate-limit, and WebSocket errors:

```powershell
ssh -i $Key $HostName "sudo journalctl -u nifty-quick-scalp -n 300 --no-pager | grep -Ei 'dhan|401|400|403|429|token|websocket|error|failed'"
```

## Safe deployment

Create a production backup before copying files:

```powershell
ssh -i $Key $HostName "sudo tar -C /opt/nifty-quick-scalp -czf /tmp/nifty-quick-scalp-before-change.tar.gz quick_scalp_live dashboard_ui.html config.yaml"
```

Copy one changed file to the server's temporary directory:

```powershell
scp -i $Key quick_scalp_live/index_consensus_worker.py ${HostName}:/tmp/index_consensus_worker.py
```

Install that file into production:

```powershell
ssh -i $Key $HostName "sudo cp /tmp/index_consensus_worker.py /opt/nifty-quick-scalp/quick_scalp_live/index_consensus_worker.py && sudo chown root:root /opt/nifty-quick-scalp/quick_scalp_live/index_consensus_worker.py"
```

Deploy both dashboard files:

```powershell
scp -i $Key quick_scalp_live/dashboard.html dashboard_ui.html ${HostName}:/tmp/
ssh -i $Key $HostName "sudo cp /tmp/dashboard.html /opt/nifty-quick-scalp/quick_scalp_live/dashboard.html && sudo cp /tmp/dashboard_ui.html /opt/nifty-quick-scalp/dashboard_ui.html && sudo chown root:root /opt/nifty-quick-scalp/quick_scalp_live/dashboard.html /opt/nifty-quick-scalp/dashboard_ui.html"
```

Dashboard HTML is loaded when the service starts. Restart the service after confirming positions are flat, then use `Ctrl+F5` in the browser.

## Tests

Run the focused Three-Index tests in the isolated AWS test checkout:

```powershell
scp -i $Key quick_scalp_live/index_consensus_worker.py tests/test_index_consensus.py ${HostName}:/tmp/
ssh -i $Key $HostName "cp /tmp/index_consensus_worker.py /tmp/nqs-partial-check/quick_scalp_live/index_consensus_worker.py && cp /tmp/test_index_consensus.py /tmp/nqs-partial-check/tests/test_index_consensus.py && cd /tmp/nqs-partial-check && .venv/bin/python -m pytest tests/test_index_consensus.py -q --tb=short"
```

Run the main broker and runner tests:

```powershell
ssh -i $Key $HostName "cd /tmp/nqs-partial-check && .venv/bin/python -m pytest tests/test_broker.py tests/test_runner.py tests/test_dual_workers.py tests/test_dashboard.py tests/test_manual_positions.py tests/test_index_consensus.py -q --tb=short"
```

Run dashboard checks locally:

```powershell
node deployment/check_dashboard_syntax.cjs
node deployment/check_dashboard_views.cjs
git diff --check
```

## Rollback

List available backups:

```powershell
ssh -i $Key $HostName "ls -lh /tmp/*.tar.gz"
```

Inspect a backup before restoring it:

```powershell
ssh -i $Key $HostName "tar -tzf /tmp/nifty-quick-scalp-before-change.tar.gz"
```

Restore the named backup and restart only after confirming positions are flat:

```powershell
ssh -i $Key $HostName "sudo tar -C /opt/nifty-quick-scalp -xzf /tmp/nifty-quick-scalp-before-change.tar.gz && sudo systemctl restart nifty-quick-scalp && sudo systemctl is-active nifty-quick-scalp"
```

## Server checks

Check disk, memory, uptime, and system load:

```powershell
ssh -i $Key $HostName "df -h / /opt; free -h; uptime"
```

Check recent system boot and service failures:

```powershell
ssh -i $Key $HostName "who -b; systemctl --failed --no-pager"
```

## Fast incident sequence

Use these in order when the dashboard or orders appear stale:

```powershell
ssh -i $Key $HostName "sudo systemctl is-active nifty-quick-scalp"
ssh -i $Key $HostName "sudo journalctl -u nifty-quick-scalp -n 100 --no-pager"
ssh -i $Key $HostName "curl -4 https://api.ipify.org"
ssh -i $Key $HostName "cd /opt/nifty-quick-scalp && sudo .venv/bin/python -m quick_scalp_live status --config config.yaml"
```

If positions are flat and the fault remains:

```powershell
ssh -i $Key $HostName "sudo systemctl restart nifty-quick-scalp && sudo systemctl is-active nifty-quick-scalp"
ssh -i $Key $HostName "sudo journalctl -u nifty-quick-scalp -n 60 --no-pager"
```

Never paste Dhan or Zerodha access tokens directly into commands because PowerShell and SSH history may retain them. Update credentials through the authenticated dashboard or the server's protected environment file workflow.
