"""Host-only stable-release updater. No scheduler, container socket mount or chat sends."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import tarfile
import tempfile
import time
import urllib.request
from datetime import datetime

ROOT = Path(__file__).resolve().parents[1]
STATE = ROOT / '.dependency-updater'
REPOS = {'astrbot': 'AstrBotDevs/AstrBot', 'neronet': 'RinkaSK/NeroNet'}
DATA_PATHS = {'astrbot': ['astrbot'], 'neronet': ['neronet', 'neronet-qq-config']}


def run(*args, timeout=300):
    return subprocess.check_output(args, cwd=ROOT, stderr=subprocess.STDOUT,
                                   text=True, encoding='utf-8', errors='replace', timeout=timeout).strip()


def fetch(url):
    request = urllib.request.Request(url, headers={'User-Agent': 'Dafeiyu-host-updater'})
    with urllib.request.urlopen(request, timeout=45) as response:
        return response.read()


def version(tag):
    match = re.fullmatch(r'v?(\d+)\.(\d+)\.(\d+)', tag)
    if not match:
        raise ValueError('Only stable numeric releases are supported')
    return tuple(map(int, match.groups()))


def current(service):
    image = run('docker', 'inspect', '-f', '{{.Image}}', 'dafeiyu-' + service)
    if service == 'astrbot':
        probe = "import importlib.metadata; print(importlib.metadata.version('astrbot'))"
        # Official images use the source tree, not an installed astrbot distribution.
        probe = "import tomllib; print(tomllib.load(open('/AstrBot/pyproject.toml','rb'))['project']['version'])"
        value = run('docker', 'run', '--rm', '--network', 'none', '--entrypoint', 'python', image, '-c', probe)
    else:
        probe = 'const fs=require("fs");const s=fs.readFileSync("/opt/neronet/app/index.mjs","utf8");const m=s.match(/name: "NeroNet",\\s*version: "([0-9.]+)"/);if(!m)process.exit(2);console.log(m[1])'
        value = run('docker', 'run', '--rm', '--network', 'none', '--entrypoint', '/opt/node/bin/node', image, '-e', probe)
    version(value)
    return value, image


def validate_archive(path, expected, destination):
    with tarfile.open(path) as archive:
        members = archive.getmembers()
        roots = {m.name.split('/')[0] for m in members}
        if roots != {f'NeroNet-{expected}-linux-x64'}:
            raise ValueError('Unexpected NeroNet archive root')
        if any(m.issym() or m.islnk() or not (m.isfile() or m.isdir())
               or '..' in Path(m.name).parts or m.name.startswith('/') for m in members):
            raise ValueError('Unsafe archive member')
        archive.extractall(destination, filter='data')
    root = destination / next(iter(roots))
    script = (root / 'app/index.mjs').read_text(encoding='utf-8')
    if not re.search(r'name: "NeroNet",\s*version: "' + re.escape(expected) + '"', script):
        raise ValueError('NeroNet bundled product version mismatch')
    for name in ('start.sh', 'stop.sh', 'integrations/astrbot/connect-astrbot.mjs'):
        if not (root / name).is_file():
            raise ValueError('Missing NeroNet integration')
    return root


def candidate(service, release, old_image):
    tag = release['tag_name']
    value = '.'.join(map(str, version(tag)))
    if service == 'astrbot':
        image = 'soulter/astrbot:' + tag
        run('docker', 'pull', image, timeout=900)
        image_id = run('docker', 'image', 'inspect', '-f', '{{.Id}}', image)
        image = 'dafeiyu-astrbot-verified:' + value
        run('docker', 'tag', image_id, image)
        plugin = str(ROOT / 'bridges/astrbot_plugin') + ':/probe:ro'
        probe = ("import tomllib,sys,json,asyncio; "
                 f"assert tomllib.load(open('/AstrBot/pyproject.toml','rb'))['project']['version']=='{value}'; "
                 "sys.path.insert(0,'/probe'); import main as bridge; "
                 "from astrbot.api.message_components import Plain,Reply,At; "
                 "from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_message_event import AiocqhttpMessageEvent; "
                 "assert bridge.parse_core_reply({'should_reply':True,'bubbles':['probe'],'delay_ms':[0]})[0]==[('probe',0)]; "
                 "from astrbot.api.event import MessageChain; "
                 "segments=asyncio.run(AiocqhttpMessageEvent._parse_onebot_json(MessageChain([Reply(id='123'),Plain('probe')]))); "
                 "assert segments==[{'type':'reply','data':{'id':'123'}},{'type':'text','data':{'text':'probe'}}]")
        run('docker', 'run', '--rm', '--network', 'none', '-v', plugin,
            '--entrypoint', 'python', image, '-c', probe)
        return image
    asset_name = f'NeroNet-{value}-linux-x64.tar.gz'
    asset = next(a for a in release['assets'] if a['name'] == asset_name)
    url = asset['browser_download_url']
    if not url.startswith('https://github.com/RinkaSK/NeroNet/releases/download/' + tag + '/'):
        raise ValueError('Unexpected upstream asset URL')
    digest = asset.get('digest', '')
    if not re.fullmatch(r'sha256:[0-9a-f]{64}', digest):
        raise ValueError('Upstream SHA256 digest missing')
    with tempfile.TemporaryDirectory(dir=STATE) as temporary:
        folder = Path(temporary)
        payload = fetch(url)
        if 'sha256:' + hashlib.sha256(payload).hexdigest() != digest:
            raise ValueError('Upstream SHA256 mismatch')
        archive = folder / 'neronet.tar.gz'
        archive.write_bytes(payload)
        validate_archive(archive, value, folder)
        base = 'dafeiyu-neronet-base:' + value
        run('docker', 'tag', old_image, base)
        (folder / 'Dockerfile').write_text(f'FROM {base}\nUSER root\nCOPY neronet.tar.gz /tmp/upstream.tar.gz\nRUN rm -rf /opt/neronet && mkdir /opt/neronet && tar -xzf /tmp/upstream.tar.gz -C /opt/neronet --strip-components=1 && rm /tmp/upstream.tar.gz\n')
        image = 'dafeiyu-neronet-upstream:' + value
        run('docker', 'build', '-t', image, str(folder), timeout=900)
    run('docker', 'run', '--rm', '--network', 'none', '--entrypoint', '/opt/node/bin/node',
        image, '--check', '/opt/neronet/app/index.mjs')
    run('docker', 'run', '--rm', '--network', 'none', '--entrypoint', '/opt/node/bin/node',
        image, '/opt/neronet/integrations/astrbot/connect-astrbot.mjs', '--help')
    return image


def override(service, image):
    path = STATE / 'compose.json'
    config = json.loads(path.read_text()) if path.exists() else {'services': {}}
    config['services'][service] = {'image': image, 'pull_policy': 'never'}
    temporary = path.with_suffix('.tmp')
    temporary.write_text(json.dumps(config), encoding='utf-8')
    temporary.replace(path)


def write_journal(value):
    temporary = STATE / 'pending.tmp'
    temporary.write_text(json.dumps(value), encoding='utf-8')
    temporary.replace(STATE / 'pending.json')


def compose(*args):
    command = ['docker', 'compose', '-f', 'docker-compose.yml']
    if (STATE / 'compose.json').exists():
        command += ['-f', str(STATE / 'compose.json')]
    return run(*command, *args, timeout=300)


def healthy(since):
    with sqlite3.connect((ROOT / 'data/dafeiyu.sqlite3').as_uri() + '?mode=ro', uri=True) as db:
        row = db.execute("SELECT value_json FROM kv_state WHERE key='qq_heartbeat'").fetchone()
    heartbeat = json.loads(row[0]) if row else {}
    return heartbeat.get('online') is True and datetime.fromisoformat(heartbeat['at']).timestamp() > since


def verify_copy(source, target):
    source_files = {p.relative_to(source) for p in source.rglob('*') if p.is_file()}
    if source_files != {p.relative_to(target) for p in target.rglob('*') if p.is_file()}:
        raise RuntimeError('Service backup file list mismatch')
    for path in source.rglob('*'):
        if path.is_file():
            copied = target / path.relative_to(source)
            with path.open('rb') as left, copied.open('rb') as right:
                if hashlib.file_digest(left, 'sha256').digest() != hashlib.file_digest(right, 'sha256').digest():
                    raise RuntimeError('Service backup verification failed')


def wait_service(service, image):
    expected = run('docker', 'image', 'inspect', '-f', '{{.Id}}', image)
    for _ in range(36):
        actual = json.loads(run('docker', 'inspect', '-f', '{{json .}}', 'dafeiyu-' + service))
        state = actual['State']
        started = datetime.fromisoformat(state['StartedAt'].replace('Z', '+00:00')).timestamp()
        if actual['Image'] == expected and state['Running'] and healthy(started):
            return
        time.sleep(5)
    raise RuntimeError('Expected image and fresh online Core heartbeat missing')


def rollback(service, old_image, backup, paths):
    compose('stop', service)
    for name in paths:
        target = ROOT / 'data' / name
        staging = STATE / ('restore-' + name)
        if staging.exists():
            shutil.rmtree(staging)
        shutil.copytree(backup / name, staging)
        verify_copy(backup / name, staging)
        retired = STATE / ('retired-' + name)
        if retired.exists():
            shutil.rmtree(retired)
        if target.exists():
            target.rename(retired)
        staging.rename(target)
        if retired.exists():
            shutil.rmtree(retired)
    override(service, old_image)
    compose('up', '-d', '--no-deps', '--no-build', service)
    wait_service(service, old_image)


def deploy(service, image, old_image):
    rollback_tag = 'dafeiyu-' + service + '-rollback:previous'
    run('docker', 'tag', old_image, rollback_tag)
    old_image = rollback_tag
    backup = STATE / ('rollback-' + service)
    staging = STATE / ('backup-new-' + service)
    paths = DATA_PATHS[service]
    if staging.exists():
        shutil.rmtree(staging)
    staging.mkdir()
    journal = STATE / 'pending.json'
    write_journal({'service': service, 'old_image': old_image, 'phase': 'backup'})
    compose('stop', service)
    try:
        for name in paths:
            shutil.copytree(ROOT / 'data' / name, staging / name)
            verify_copy(ROOT / 'data' / name, staging / name)
        # copytree raises on incomplete copies; retain old backup until this completes.
        (staging / 'image.txt').write_text(old_image)
        if backup.exists():
            shutil.rmtree(backup)
        staging.rename(backup)
    except Exception:
        compose('start', service)
        journal.unlink(missing_ok=True)
        raise
    write_journal({'service': service, 'old_image': old_image, 'phase': 'deploy'})
    try:
        override(service, image)
        compose('up', '-d', '--no-deps', '--no-build', service)
        wait_service(service, image)
        journal.unlink(missing_ok=True)
    except Exception:
        rollback(service, old_image, backup, paths)
        journal.unlink(missing_ok=True)
        raise RuntimeError('Candidate failed; previous image and service data restored') from None


def check():
    journal = STATE / 'pending.json'
    if journal.exists():
        pending = json.loads(journal.read_text())
        service = pending.get('service')
        if service not in REPOS or pending.get('old_image') != 'dafeiyu-' + service + '-rollback:previous':
            raise ValueError('Invalid recovery transaction')
        if pending.get('phase') == 'backup':
            compose('start', service)
        elif pending.get('phase') == 'deploy':
            rollback(service, pending['old_image'], STATE / ('rollback-' + service), DATA_PATHS[service])
        else:
            raise ValueError('Invalid recovery phase')
        journal.unlink()
    result = {}
    for service, repo in REPOS.items():
        try:
            previous, old_image = current(service)
            release = json.loads(fetch(f'https://api.github.com/repos/{repo}/releases/latest'))
            if release.get('draft') or release.get('prerelease'):
                continue
            if version(release['tag_name']) <= version(previous):
                result[service] = previous
                continue
            if (STATE / 'stop').exists():
                break
            if not healthy(time.time() - 90):
                raise RuntimeError('Current QQ/Core heartbeat offline; postpone update')
            image = candidate(service, release, old_image)
            deploy(service, image, old_image)
            result[service] = release['tag_name']
        except Exception as error:
            result[service] = {'retry_pending': type(error).__name__}
            if journal.exists():
                break  # An unresolved transaction must be recovered before another update.
    return result


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--once', action='store_true')
    args = parser.parse_args()
    STATE.mkdir(parents=True, exist_ok=True)
    # OS-held file lock releases automatically after crashes and PID reuse.
    lock = open(STATE / 'singleton.lock', 'a+b')
    if os.name == 'nt':
        import msvcrt
        lock.seek(0); lock.write(b'0'); lock.flush(); lock.seek(0)
        try:
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            return
    else:
        import fcntl
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    stop = STATE / 'stop'
    stop.unlink(missing_ok=True)
    (STATE / 'pid').write_text(str(os.getpid()))
    last = None
    while True:
        try:
            status = {'status': 'ready', 'versions': check()}
        except Exception as error:
            # Do not log command output, credentials or repeating offline failures.
            status = {'status': 'retry_pending', 'error_type': type(error).__name__}
        if status != last:
            status['at'] = datetime.now().astimezone().isoformat()
            (STATE / 'status.json').write_text(json.dumps(status), encoding='utf-8')
            last = {k: v for k, v in status.items() if k != 'at'}
        if args.once or stop.exists():
            return
        interval = 900 if any(isinstance(v, dict) for v in status.get('versions', {}).values()) or status['status'] == 'retry_pending' else 7200
        for _ in range(interval):
            if stop.exists():
                return
            time.sleep(1)


if __name__ == '__main__':
    main()
