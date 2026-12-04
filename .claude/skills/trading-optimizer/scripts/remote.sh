#!/usr/bin/env bash
# Run a read-only helper against the production host.
#
#   bash remote.sh analyze --since 2026-11-01 --sections summary,exits
#   bash remote.sh api '/api/setups?execution_mode=live'          # GET a dashboard API as JSON
#   bash remote.sh api '/api/rulebook?execution_mode=live&days=30&stop_from=13:30'
#
# LIGHTSAIL_IP and LIGHTSAIL_KEY override the defaults. Dashboard credentials are read on
# the host from /etc/nifty-quick-scalp.env and never printed or copied off it.
set -euo pipefail
IP="${LIGHTSAIL_IP:-13.127.32.7}"
KEY="${LIGHTSAIL_KEY:-C:/Users/frank/Downloads/keys/LightsailDefaultKey-ap-south-1.pem}"
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SSH=(ssh -o StrictHostKeyChecking=no -i "$KEY" "ubuntu@$IP")
cmd="${1:-}"; shift || true
case "$cmd" in
  analyze)
    scp -q -o StrictHostKeyChecking=no -i "$KEY" "$HERE/analyze.py" "ubuntu@$IP:/tmp/qs_analyze.py"
    args=""; for a in "$@"; do args+=" $(printf '%q' "$a")"; done
    "${SSH[@]}" "sudo python3 /tmp/qs_analyze.py$args; rm -f /tmp/qs_analyze.py"
    ;;
  api)
    path="${1:?usage: remote.sh api '/api/...'}"
    "${SSH[@]}" "U=\$(sudo sed -n 's/^DASHBOARD_USERNAME=//p' /etc/nifty-quick-scalp.env); P=\$(sudo sed -n 's/^DASHBOARD_PASSWORD=//p' /etc/nifty-quick-scalp.env); curl -s -u \"\$U:\$P\" 'http://127.0.0.1:8700$path'"
    ;;
  *)
    echo "usage: remote.sh analyze [analyze.py args] | remote.sh api '/api/path?query'" >&2; exit 2 ;;
esac
