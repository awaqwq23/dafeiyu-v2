import io
import json
import tarfile
from unittest.mock import Mock

import pytest
from tools import dependency_updater as updater


@pytest.fixture
def environment(tmp_path, monkeypatch):
    monkeypatch.setattr(updater, 'ROOT', tmp_path)
    state = tmp_path / '.dependency-updater'
    state.mkdir(parents=True)
    monkeypatch.setattr(updater, 'STATE', state)
    service = tmp_path / 'data/astrbot'
    service.mkdir(parents=True)
    (service / 'account.json').write_text('original-account')
    monkeypatch.setattr(updater.time, 'sleep', lambda _: None)
    def run(*args, **kwargs):
        if '{{json .}}' in args:
            return json.dumps({'Image': 'same-image', 'State': {'Running': True, 'StartedAt': '2026-12-05T00:00:00Z'}})
        return 'same-image'
    monkeypatch.setattr(updater, 'run', run)
    return tmp_path


def test_equal_version_never_pulls_or_restarts(environment, monkeypatch):
    monkeypatch.setattr(updater, 'current', lambda _: ('4.30.3', 'old-image'))
    monkeypatch.setattr(updater, 'fetch', lambda _: json.dumps({'tag_name': 'v4.30.3'}).encode())
    candidate = Mock()
    monkeypatch.setattr(updater, 'candidate', candidate)
    assert updater.check() == {'astrbot': '4.30.3', 'neronet': '4.30.3'}
    candidate.assert_not_called()


def test_success_preserves_account_and_verified_rollback_copy(environment, monkeypatch):
    calls = []
    monkeypatch.setattr(updater, 'compose', lambda *args: calls.append(args))
    monkeypatch.setattr(updater, 'healthy', lambda _: True)
    updater.deploy('astrbot', 'candidate-image', 'old-image')
    assert (updater.STATE / 'rollback-astrbot/astrbot/account.json').read_text() == 'original-account'
    assert json.loads((updater.STATE / 'compose.json').read_text())['services']['astrbot']['image'] == 'candidate-image'
    assert not (updater.STATE / 'pending.json').exists()


def test_failed_update_restores_image_and_modified_account(environment, monkeypatch):
    def compose(*args):
        if args[0] == 'up' and json.loads((updater.STATE / 'compose.json').read_text())['services']['astrbot']['image'] == 'candidate-image':
            (environment / 'data/astrbot/account.json').write_text('candidate-migrated-account')
    monkeypatch.setattr(updater, 'compose', compose)
    health = iter([False] * 36 + [True])
    monkeypatch.setattr(updater, 'healthy', lambda _: next(health))
    with pytest.raises(RuntimeError, match='restored'):
        updater.deploy('astrbot', 'candidate-image', 'old-image')
    assert (environment / 'data/astrbot/account.json').read_text() == 'original-account'
    assert json.loads((updater.STATE / 'compose.json').read_text())['services']['astrbot']['image'] == 'dafeiyu-astrbot-rollback:previous'


def test_archive_rejects_traversal(environment):
    archive = environment / 'bad.tar.gz'
    with tarfile.open(archive, 'w:gz') as bundle:
        item = tarfile.TarInfo('NeroNet-2.1.2-linux-x64/../../outside')
        item.size = 1
        bundle.addfile(item, io.BytesIO(b'x'))
    with pytest.raises(ValueError):
        updater.validate_archive(archive, '2.1.2', environment / 'extract')


@pytest.mark.parametrize('tag', ['v4.30.3-beta', 'latest', 'v4.30', '../4.30.3'])
def test_stable_version_only(tag):
    with pytest.raises(ValueError):
        updater.version(tag)
