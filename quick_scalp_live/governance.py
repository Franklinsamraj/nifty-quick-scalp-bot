"""Validated operational policy and verifiable diagnostic archival."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path
from threading import RLock
from zoneinfo import ZoneInfo
import gzip
import hashlib
import json
import os
import sqlite3
from uuid import uuid4

IST = ZoneInfo('Asia/Kolkata')
DEFAULTS = dict(diagnostic_retention_days=2, consumer_lag_limit_seconds=10,
                history_overlap_minutes=2, entry_retry_seconds=3,
                entry_retry_limit=10, reentry_index_minutes=3,
                retrace_after_1515=True)
LIMITS = dict(diagnostic_retention_days=(1, 365), consumer_lag_limit_seconds=(2, 10),
              history_overlap_minutes=(1, 5), entry_retry_seconds=(3, 30),
              entry_retry_limit=(2, 20), reentry_index_minutes=(3, 3))
DIAGNOSTICS = ('EVENT_QUEUE_FULL', 'MARKET_FEED_ERROR', 'MARKET_FEED_DISCONNECTED',
               'MARKET_FEED_CONNECTED', 'INDEX_FINAL_CANDLE_REFRESH_FAILED',
               'OPTION_FINAL_CANDLE_REFRESH_FAILED', 'PREPARE_RETRY',
               'QUICK_SCALP_PREWARM_RETRY', 'MARKET_FEED_STALE',
               'MARKET_DATA_DEGRADED', 'MARKET_DATA_RECOVERED',
               'MARKET_INSTRUMENTS_RESUBSCRIBED', 'ENTRY_DECISION')


def validate_policy(values, previous=None):
    if not isinstance(values, dict) or set(values) - set(DEFAULTS):
        raise ValueError('Unknown governance setting')
    result = {**DEFAULTS, **(previous or {})}
    for key, value in values.items():
        if key == 'retrace_after_1515':
            if not isinstance(value, bool):
                raise ValueError('Retrace policy must be true or false')
        else:
            low, high = LIMITS[key]
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not low <= value <= high or int(value) != value:
                raise ValueError(f'{key} must be a whole number between {low} and {high}')
            value = int(value)
        result[key] = value
    return result


def archive_diagnostics(database, directory, before, *, apply=False):
    """Export, re-read and hash every eligible row before transactional deletion."""
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(database, timeout=30)
    db.row_factory = sqlite3.Row
    placeholders = ','.join('?' for _ in DIAGNOSTICS)
    clause = f'timestamp < ? AND event IN ({placeholders})'
    arguments = (before, *DIAGNOSTICS)
    count, maximum = db.execute(f'SELECT COUNT(*),MAX(id) FROM events WHERE {clause}', arguments).fetchone()
    if not apply or not count:
        db.close()
        return dict(eligible_rows=count, before=before, applied=False,
                    preserved='All trades, fills, order intents and non-diagnostic audit events')
    stamp = datetime.now(IST).strftime('%Y%m%d-%H%M%S') + '-' + uuid4().hex[:6]
    archive = directory / f'diagnostics-{stamp}.jsonl.gz'
    temporary = archive.with_suffix(archive.suffix + '.partial')
    digest = hashlib.sha256()
    exported = 0
    try:
        with gzip.open(temporary, 'wb') as stream:
            for row in db.execute(f'SELECT * FROM events WHERE {clause} AND id<=? ORDER BY id', (*arguments, maximum)):
                line = (json.dumps(dict(row), sort_keys=True, separators=(',', ':')) + '\n').encode()
                stream.write(line)
                digest.update(line)
                exported += 1
        with temporary.open('r+b') as stream:
            os.fsync(stream.fileno())
        verified, check = 0, hashlib.sha256()
        with gzip.open(temporary, 'rb') as stream:
            for line in stream:
                json.loads(line)
                check.update(line)
                verified += 1
        if exported != count or verified != count or check.digest() != digest.digest():
            raise ValueError('Archive verification failed; live rows were not removed')
        temporary.replace(archive)
        manifest = dict(rows=count, max_id=maximum, before=before,
                        sha256_uncompressed=digest.hexdigest(), archive=archive.name,
                        deletion_committed=False)
        manifest_path = archive.with_suffix('.manifest.json')
        manifest_path.write_text(json.dumps(manifest, indent=2), encoding='utf-8')
        db.execute('BEGIN IMMEDIATE')
        current = db.execute(f'SELECT COUNT(*) FROM events WHERE {clause} AND id<=?', (*arguments, maximum)).fetchone()[0]
        if current != count:
            raise ValueError('Eligible rows changed; archive preserved but deletion cancelled')
        db.execute(f'DELETE FROM events WHERE {clause} AND id<=?', (*arguments, maximum))
        db.commit()
        manifest['deletion_committed'] = True
        manifest_path.write_text(json.dumps(manifest, indent=2), encoding='utf-8')
        return dict(applied=True, archived_rows=count, archive=archive.name,
                    sha256_uncompressed=digest.hexdigest(), before=before)
    finally:
        db.close()


class Governance:
    def __init__(self, bot):
        self.bot = bot
        saved = bot.store.load_runtime_settings('global', 'GOVERNANCE') or {}
        self.policy = validate_policy(saved)
        self.lock = RLock()
        self.jobs = []
        self.files = []
        self._last_action_at = None
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='governance')
        self._refresh_files()

    def apply(self):
        worker = self.bot.index_consensus_worker
        worker.partial_reentry_timeframes = (self.policy['reentry_index_minutes'],)
        worker.retrace_after_1515 = self.policy['retrace_after_1515']
        worker.finalized_retry_seconds = self.policy['entry_retry_seconds']
        worker.finalized_retry_limit = self.policy['entry_retry_limit']
        worker.decision_trace_enabled = True
        service = getattr(self.bot.rest, '_history_service', None)
        if service is not None:
            service.overlap_minutes = self.policy['history_overlap_minutes']

    def _refresh_files(self):
        directory = self.bot.store.path.parent / 'archives'
        files = []
        if directory.is_dir():
            files = [dict(name=path.name, bytes=path.stat().st_size) for path in
                     sorted(directory.iterdir(), key=lambda path: path.name, reverse=True)
                     if path.is_file() and path.name.endswith(('.sqlite3', '.jsonl.gz', '.manifest.json'))][:20]
        with self.lock:
            self.files = files

    def status(self):
        with self.lock:
            return dict(settings=dict(self.policy), jobs=[dict(job) for job in self.jobs[-20:]],
                        files=[dict(row) for row in self.files],
                        allowed_actions=['backup', 'archive_preview', 'archive_apply',
                                         'validate_credentials', 'refresh_candles', 'reconnect_feed', 'check_positions'])

    def save(self, values):
        policy = validate_policy(values, self.policy)
        self.bot.store.save_runtime_settings('global', policy, 'GOVERNANCE')
        self.policy = policy
        self.apply()
        self.bot.store.event('INFO', 'GOVERNANCE_SETTINGS_SAVED', settings=policy)
        return dict(ok=True, message='Governance settings saved', settings=policy)

    def submit(self, action):
        if action not in self.status()['allowed_actions']:
            raise ValueError('Unknown administrative action')
        with self.lock:
            if action in ('backup', 'archive_preview', 'archive_apply'):
                self._require_maintenance_window()
            now = datetime.now(IST)
            if self._last_action_at is not None and (now - self._last_action_at).total_seconds() < 5:
                raise ValueError('Wait five seconds between administrative actions')
            if any(job['state'] in ('queued', 'running') for job in self.jobs):
                raise ValueError('An administrative job is already running')
            self._last_action_at = now
            job = dict(id=uuid4().hex[:12], action=action, state='queued',
                       requested_at=datetime.now(IST).isoformat())
            self.jobs.append(job)
        def execute():
            with self.lock:
                job['state'] = 'running'
            try:
                result = self._execute(action)
                with self.lock:
                    job.update(state='complete', result=result)
            except Exception as exc:
                with self.lock:
                    job.update(state='failed', error=str(exc))
            self.bot.store.event('INFO' if job['state'] == 'complete' else 'WARNING',
                                 'GOVERNANCE_ACTION', action=action, job_id=job['id'],
                                 state=job['state'], error=job.get('error'))
            self._refresh_files()
        self.executor.submit(execute)
        return dict(ok=True, message='Administrative job queued', job_id=job['id'])

    def _require_maintenance_window(self):
        if not self.bot.operational_halted or datetime.now(IST).time().isoformat() < '15:30:00':
            raise ValueError('Backup and archival require operational halt after 15:30 IST')

    def maintenance_running(self):
        with self.lock:
            return any(job['action'] in ('backup', 'archive_preview', 'archive_apply')
                       and job['state'] in ('queued', 'running') for job in self.jobs)

    def _execute(self, action):
        bot = self.bot
        if action in ('backup', 'archive_preview', 'archive_apply'):
            self._require_maintenance_window()
            directory = bot.store.path.parent / 'archives'
            if action == 'backup' or action == 'archive_apply':
                directory.mkdir(exist_ok=True)
                backup = directory / ('state-' + datetime.now(IST).strftime('%Y%m%d-%H%M%S') + '-' + uuid4().hex[:6] + '.sqlite3')
                with sqlite3.connect(bot.store.path) as source, sqlite3.connect(backup) as target:
                    source.backup(target)
                if action == 'backup':
                    return dict(backup=backup.name, bytes=backup.stat().st_size)
            before = (datetime.now(IST) - timedelta(days=self.policy['diagnostic_retention_days'])).isoformat()
            return archive_diagnostics(bot.store.path, directory, before, apply=action == 'archive_apply')
        if action == 'validate_credentials':
            from .marketdata import DhanRestClient
            client = DhanRestClient(bot.rest.client_id, bot.rest.access_token, bot.rest.base_url, 5)
            profile = client.profile()
            return dict(valid=True, token_validity=profile.get('tokenValidity'))
        if action == 'check_positions':
            from .marketdata import DhanRestClient
            client = DhanRestClient(bot.rest.client_id, bot.rest.access_token, bot.rest.base_url, 5)
            broker = {(str(row.get('securityId')), str(row.get('productType', '')).upper()):
                      int(float(row.get('netQty') or 0)) for row in client.positions()}
            local = {}
            for worker in bot._all_workers():
                position = worker.position
                if position and worker.mode == 'live':
                    key = position.security_id, position.product_type.upper()
                    local[key] = local.get(key, 0) + int(position.remaining_quantity or 0)
            for record in list(bot.manual_positions.records.values()):
                position = record['position']
                key = position['security_id'], position['product_type'].upper()
                local[key] = local.get(key, 0) + int(position.get('remaining_quantity') or 0)
            differences = [dict(security_id=key[0], product=key[1], broker_quantity=broker.get(key, 0),
                                tracked_quantity=local.get(key, 0)) for key in broker.keys() | local.keys()
                           if broker.get(key, 0) != local.get(key, 0)]
            return dict(matched=not differences, differences=differences,
                        message='Read-only check; no orders or position state changed')
        if bot.operational_halted:
            raise ValueError('Operational halt is active; resume monitoring from the dashboard first')
        if action == 'reconnect_feed':
            return bot.control('reset_dhan_connections', {})
        if action == 'refresh_candles':
            return bot.control('governance_refresh_candles', {})
