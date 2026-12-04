"""Build a narrow source release plus its isolated regression-test payload."""
from pathlib import Path
import hashlib
import json
import tarfile

root = Path(__file__).resolve().parents[1]
files = [f'quick_scalp_live/{name}' for name in (
    'runner.py', 'index_consensus_worker.py', 'nifty_st_worker.py', 'ma_worker.py',
    'marketdata.py', 'store.py', 'broker.py', 'manual_positions.py', 'order_audit.py',
    'dashboard.py', 'dashboard.html', 'admin.html', 'history_service.py',
    'execution_budget.py', 'governance.py')]
files.append('pyproject.toml')
out = root / 'artifacts'
out.mkdir(exist_ok=True)
manifest = {name: hashlib.sha256((root / name).read_bytes()).hexdigest() for name in files}
(out / 'governance-release-manifest.json').write_text(json.dumps(manifest, indent=2), encoding='utf-8')
with tarfile.open(out / 'governance-release-20261106.tar.gz', 'w:gz') as archive:
    for name in files:
        archive.add(root / name, arcname=name)
with tarfile.open(out / 'governance-tests-20261106.tar.gz', 'w:gz') as archive:
    for path in (root / 'tests').rglob('*.py'):
        archive.add(path, arcname=path.relative_to(root))
print(f'Packaged {len(files)} release files and regression tests')
