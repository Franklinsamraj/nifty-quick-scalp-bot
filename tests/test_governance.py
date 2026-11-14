from datetime import datetime, timedelta
import gzip
import hashlib
import json
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient

from quick_scalp_live.dashboard import DashboardServer
from quick_scalp_live.governance import DEFAULTS, archive_diagnostics, validate_policy
from quick_scalp_live.governance import Governance
from quick_scalp_live.store import StateStore


@pytest.mark.parametrize('value', [-1, 0, 366, 1.5, True, float('nan')])
def test_governance_rejects_invalid_retention(value):
    with pytest.raises(ValueError):
        validate_policy({'diagnostic_retention_days': value})


def test_governance_preserves_approved_defaults_and_rejects_unknowns():
    assert DEFAULTS['diagnostic_retention_days'] == 2
    assert DEFAULTS['retrace_after_1515']
    assert DEFAULTS['reentry_index_minutes'] == 3
    with pytest.raises(ValueError):
        validate_policy({'disable_risk_checks': True})


def test_archive_verifies_export_and_preserves_all_order_and_trade_events(tmp_path):
    store = StateStore(tmp_path / 'state.sqlite3')
    for event in ('EVENT_QUEUE_FULL', 'BROKER_ORDER_OBSERVED', 'PARTIAL_EXIT_FILLED'):
        store.event('INFO', event, marker=event)
    before = (datetime.now(ZoneInfo('Asia/Kolkata')) + timedelta(days=1)).isoformat()
    preview = archive_diagnostics(store.path, tmp_path / 'archives', before)
    assert preview['eligible_rows'] == 1
    with store._connect() as db:
        assert db.execute('SELECT COUNT(*) FROM events').fetchone()[0] == 3
    result = archive_diagnostics(store.path, tmp_path / 'archives', before, apply=True)
    raw = gzip.decompress((tmp_path / 'archives' / result['archive']).read_bytes())
    assert hashlib.sha256(raw).hexdigest() == result['sha256_uncompressed']
    assert json.loads(raw)['event'] == 'EVENT_QUEUE_FULL'
    with store._connect() as db:
        assert {row[0] for row in db.execute('SELECT event FROM events')} == {'BROKER_ORDER_OBSERVED', 'PARTIAL_EXIT_FILLED'}
    manifest = json.loads(next((tmp_path / 'archives').glob('*.manifest.json')).read_text())
    assert manifest['deletion_committed'] and manifest['rows'] == 1


def test_admin_routes_require_auth_and_control_header(tmp_path):
    calls = []
    store = StateStore(tmp_path / 'state.sqlite3')
    server = DashboardServer('127.0.0.1', 8700, 'user', 'password',
                             lambda: dict(governance={'settings': DEFAULTS}, pending_market_events=3),
                             lambda action, payload: calls.append((action, payload)) or {'ok': True},
                             store=store)
    client = TestClient(server.app)
    assert client.get('/admin').status_code == 401
    auth = ('user', 'password')
    assert 'Admin & Governance' in client.get('/admin', auth=auth).text
    assert client.get('/api/admin/status', auth=auth).json()['pending_market_events'] == 3
    assert client.post('/api/admin/actions/backup', auth=auth).status_code == 403
    headers = {'X-Requested-With': 'quick-scalp-dashboard'}
    assert client.post('/api/admin/actions/backup', auth=auth, headers=headers).status_code == 200
    assert calls[-1] == ('governance_action', {'action': 'backup'})
    assert client.post('/api/admin/actions/delete-trades', auth=auth, headers=headers).status_code == 404
    assert client.put('/api/admin/settings', auth=auth, headers=headers, json=[]).status_code == 400
    assert client.get('/api/admin/files/.env', auth=auth).status_code == 404


def test_snapshot_status_never_evaluates_trading_state():
    from quick_scalp_live.runner import TradingBot
    bot = object.__new__(TradingBot)
    bot._snapshot_only = True
    bot._published_status = dict(phase='MONITORING', nested={'value': 1})
    bot._build_status = lambda: pytest.fail('GET must not calculate or fetch')
    for _ in range(1000):
        result = bot.status()
        result['nested']['value'] = 2
    assert bot.status()['nested']['value'] == 1


@pytest.mark.parametrize('action', ['backup', 'archive_preview', 'archive_apply'])
def test_heavy_admin_actions_cannot_run_while_monitoring_is_active(tmp_path, action):
    store = StateStore(tmp_path / 'state.sqlite3')
    governance = Governance(SimpleNamespace(store=store, operational_halted=False))
    try:
        with pytest.raises(ValueError, match='operational halt'):
            governance.submit(action)
        assert governance.jobs == []
    finally:
        governance.executor.shutdown()


def test_monitoring_cannot_resume_during_database_maintenance():
    from quick_scalp_live.runner import TradingBot
    bot = object.__new__(TradingBot)
    bot.governance = SimpleNamespace(maintenance_running=lambda: True)
    assert bot._resume_monitoring()['status_code'] == 409
