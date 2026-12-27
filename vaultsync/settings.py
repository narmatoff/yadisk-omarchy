"""Native settings protocol. Browse and preview are read-only on Yandex Disk."""
import json
import os
from pathlib import Path
import subprocess
import sys
import time

from .access import APP, CONFIG, HOME, STATE, Problem, private
from .files import atomic, digest, exclusive, read_json, read_vault, write_json
from .profiles import (TRIAL, browse, current, engine_for, fingerprint, name_account,
                       select, settings, trial_profile)
from .sync import History
from .trial import PROFILE

UNITS = HOME / '.config/systemd/user'
WATCH = UNITS / (APP + '.path.d') / '50-selected-vault.conf'
WRITABLE = UNITS / (APP + '.service.d') / '50-selected-vault.conf'


def control(*args, timeout=40):
    subprocess.run(['/usr/bin/systemctl', '--user', *args], capture_output=True, check=True, timeout=timeout)


def watch_config(p):
    if not p or 'trial' in p:
        return {}
    # PathChanged is a single raw path. ReadWritePaths parses a list of words.
    path = Path(p['local'])
    watch = str(path).replace('%', '%%')
    folder = str(path.parent).replace('%', '%%').replace('"', '\\"')
    return {WATCH: f'[Path]\nPathChanged=\nPathChanged={watch}\n'.encode(),
            WRITABLE: f'[Service]\nReadWritePaths="-{folder}"\n'.encode()}


def update_watch(p):
    dropins = watch_config(p)
    for path in [WATCH, WRITABLE]:
        if path in dropins:
            atomic(path, dropins[path])
        elif os.path.lexists(path):
            private(path.parent)
            path.unlink()
    control('daemon-reload')
    if p:
        control('enable', '--now', APP + '.timer', APP + '.path')
        control('restart', APP + '.path')


def inspect(p, active):
    if not p or p == active:
        raise Problem('unchanged')
    engine = engine_for(p)
    if (os.path.lexists(engine.archive.upload)
            or (active and os.path.lexists(engine_for(active).archive.upload))):
        raise Problem('contended')
    history = History.load(engine.history, engine.identity)
    local = read_vault(engine.local)
    if local is None and (history.base or history.pair or history.missing):
        raise Problem('missing')
    remote = engine.disk.read()
    if remote is None:
        raise Problem('missing')
    if read_vault(engine.local) != local:
        raise Problem('changed')
    result = 'download' if local is None else 'match' if local == remote else 'diverged'
    signature = fingerprint([p, active, digest(local), digest(remote)])
    return engine, local, remote, dict(result=result, signature=signature, filename=engine.local.name)


def activate(p, active, engine, local, remote):
    # No writes to the cloud. No replacement of an existing local file, even
    # when selecting a previously used vault with a known baseline.
    if active and 'trial' in active:
        write_json(TRIAL, active)
    if local is None:
        if engine.opened():
            raise Problem('exit_editor')
        def guard():
            if engine.opened():
                raise Problem('exit_editor')
        atomic(engine.local, remote, create=True, check=guard, vault=True)
        local = remote
    if read_vault(engine.local) != local:
        raise Problem('changed')
    if local != remote:
        pair = engine.archive.conflict(local, remote)
        h = History(engine.identity, pair=pair)
        code = 'conflict'
    else:
        engine.archive.snapshot(local)
        h = History(engine.identity, base=digest(local), last=int(time.time()))
        code = 'ok'
    old_h = read_json(engine.history) if engine.history.exists() else None
    old_status = read_json(engine.status) if engine.status.exists() else None
    engine.h = h
    engine.previous = None
    try:
        engine.save()
        write_json(PROFILE, p)
        update_watch(p)
        engine.retry.clear()
        engine.publish(code)
    except Exception:
        # Keep any new non-overwriting copy and snapshots for recovery.
        for path, previous in [(PROFILE, active), (engine.history, old_h), (engine.status, old_status)]:
            if previous is None:
                path.unlink(missing_ok=True)
            else:
                write_json(path, previous)
        update_watch(active)
        raise
    return {'code': code}


def handle(req):
    private(CONFIG)
    op = req['op']
    if op == 'settings':
        return settings()
    if op in ('add', 'rename'):
        return name_account(req.get('account'), req['label'], new=op == 'add')
    if op == 'browse':
        return browse(req['account'], req['directory'])
    if op not in ('check', 'apply'):
        raise Problem('unsafe')
    with exclusive(STATE, wait=True):
        active = current()
        p = trial_profile() if req.get('trial') is True else select(req['account'], req['remote'], req['folder'])
        engine, local, remote, review = inspect(p, active)
        if op == 'check':
            return review
        if req.get('signature') != review['signature']:
            raise Problem('changed')
        return activate(p, active, engine, local, remote)


def communicate():
    try:
        data = json.loads(sys.stdin.buffer.readline(65536))
        result = handle(data)
    except Problem as err:
        result = {'error': str(err)}
    except (OSError, ValueError, KeyError, TypeError, AttributeError, subprocess.SubprocessError):
        result = {'error': 'io'}
    print(json.dumps(result, ensure_ascii=False))
    return 0
