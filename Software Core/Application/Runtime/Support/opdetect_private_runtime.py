"""Pinned OpDetect execution assets; distribution approval is a separate decision."""
import hashlib
import json
from pathlib import Path
import stat

from runtime_file_bridge import managed_path

CONTRACT_SHA256 = '69fce885dc3419ba44d9d01d37b44fd3f0bf12d4444a0f4c2029acb68683d500'
RELEASE_CONTRACT_SHA256 = 'd1f544d23f7ae3e9597ba3ea281001d0ff46153a710314ea48f213a723f9f00a'
COMMIT = 'af2c0881552cf9df959a8cac67495284b7c7cec7'
REPOSITORY = Path('/home/bra/work/files/opdetect-private')


def verify_repository(root, contract, source):
    root = managed_path(root)
    contract = managed_path(contract)
    source = managed_path(source)
    digest = hashlib.sha256(contract.read_bytes()).hexdigest()
    if digest not in {CONTRACT_SHA256, RELEASE_CONTRACT_SHA256}:
        raise ValueError('OpDetect execution contract identity changed')
    expected = json.loads(contract.read_bytes())
    private = digest == CONTRACT_SHA256
    if (expected.get('commit') != COMMIT or expected.get('development_only') is not private
            or (private and expected.get('redistribution_approved') is not False)
            or (not private and (expected.get('execution_approved') is not True
                or expected.get('contract_kind') != 'qualified-release-execution'))):
        raise ValueError('Only the pinned qualified OpDetect execution asset')
    rows = expected['files']
    names = {row['path'] for row in rows}
    wanted = {'4_data_process/integrate.py', '5_train/model.py',
              '5_train/attention_layer.py', '5_train/hyp.json'}
    wanted.update(f'0_data/models/versions/OpDetect_best_model__fold_{i}.keras' for i in range(10))
    if names != wanted or len(rows) != len(wanted):
        raise ValueError('Only the pinned upstream code and all ten model folds')
    actual = set()
    for path in root.rglob('*'):
        info = path.lstat()
        if stat.S_ISDIR(info.st_mode):
            continue
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError('No linked or special private model assets')
        actual.add(path.relative_to(root).as_posix())
    if actual != names:
        raise ValueError('Private model inventory changed')
    for row in rows:
        path = root / row['path']
        if path.stat().st_size != row['bytes'] or hashlib.sha256(path.read_bytes()).hexdigest() != row['sha256']:
            raise ValueError('Private model digest mismatch: ' + row['path'])
    if hashlib.sha256(source.read_bytes()).hexdigest() != expected['native_pipeline_sha256']:
        raise ValueError('Native no-download pipeline identity changed')
    return root


def repository(source):
    release = Path(__file__).with_name('opdetect-release-contract.json')
    contract = release if release.exists() else Path(__file__).with_name('opdetect-private-contract.json')
    return verify_repository(REPOSITORY, contract, source)
