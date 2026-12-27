"""A connection is an immutable rclone login. History belongs to one exact binding."""
import json
import os
from pathlib import Path, PurePosixPath
import re
from uuid import uuid4

from .access import ACCOUNT, CONFIG, DATA, HOME, STATE, Problem, authorize, check_config, private
from .disk import Disk, remote_path
from .files import digest, exclusive, read_json, vault_folder, write_json
from .sync import Sync
from .trial import PROFILE

TRIAL = CONFIG / 'trial.json'
NAMES = CONFIG / 'names.json'
ACCOUNTS = CONFIG / 'accounts'
DEFAULT = 'default'
LISTING_LIMIT = 16 * 1024 * 1024


def connection(key):
    if key == DEFAULT:
        return ACCOUNT
    if not isinstance(key, str) or not re.fullmatch('[0-9a-f]{32}', key):
        raise Problem('config_error')
    return ACCOUNTS / (key + '.conf')


def accounts():
    names = read_json(NAMES) if NAMES.exists() else {}
    keys = ([DEFAULT] if ACCOUNT.exists() else []) + sorted(p.stem for p in ACCOUNTS.glob('*.conf'))
    return [{'id': k, 'name': names.get(k, 'Яндекс 1' if k == DEFAULT else 'ID ' + k[:8])}
            for k in keys if connection(k).is_file()]


def name_account(key, label, *, new=False):
    with exclusive(private(CONFIG)):
        if not isinstance(label, str) or not label.isprintable() or not 1 <= len(label.strip()) <= 48:
            raise Problem('bad_name')
        label = label.strip()
        if new:
            key = uuid4().hex if ACCOUNT.exists() else DEFAULT
        if any(item['id'] != key and item['name'].casefold() == label.casefold() for item in accounts()):
            raise Problem('bad_name')
        path = connection(key)
        if new:
            authorize(path)
        check_config(path)
        names = read_json(NAMES) if NAMES.exists() else {}
        names[key] = label
        write_json(NAMES, names)
        return {'accounts': accounts(), 'account': key}


def browse(key, directory):
    if not isinstance(directory, str) or len(directory) > 3000:
        raise Problem('unsafe')
    probe = remote_path((directory + '/' if directory else '') + 'probe.kdbx')
    disk = Disk(probe, connection(key))
    raw = disk.run(['lsjson', 'ya:' + directory, '--max-depth', '1',
                    '--no-mimetype', '--no-modtime', '--filter', '+ */',
                    '--filter', '+ *.[kK][dD][bB][xX]', '--filter', '- **'],
                   stdout_limit=LISTING_LIMIT)
    items = []
    for obj in json.loads(raw):
        name = obj.get('Name')
        folder = obj.get('IsDir') is True
        if (not isinstance(name, str) or not name.isprintable() or name in ('', '.', '..')
                or any(c in name for c in '/\\:') or name.strip() != name or len(name) > 255
                or not (folder or name.lower().endswith('.kdbx'))):
            continue
        items.append({'name': name, 'folder': folder})
        if len(items) > 4000:
            raise Problem('too_many')
    return {'items': sorted(items, key=lambda item: (not item['folder'], item['name'].casefold()))}


def current():
    return read_json(PROFILE) if os.path.lexists(PROFILE) else None


def trial_profile():
    p = current()
    if p and 'trial' in p:
        return p
    return read_json(TRIAL) if TRIAL.exists() else None


def trial_binding(p):
    token = p.get('trial', '')
    if not isinstance(token, str) or not re.fullmatch('[a-f0-9]{16}', token):
        raise Problem('unsafe')
    expected = dict(trial=token, local=str(DATA / 'vault' / 'Demo.kdbx'),
                    remote='Omarchy-KeePassXC-test-' + token + '/Учебная база.kdbx')
    if p != expected:
        raise Problem('unsafe')
    return expected


def select(account, remote, folder, *, check_folder=True):
    connection(account)
    remote_path(remote)
    if not isinstance(folder, str) or not folder.isprintable() or '\\' in folder:
        raise Problem('folder_error')
    base = Path(folder)
    if (not base.is_absolute() or str(base) != folder or '..' in base.parts
            or base == HOME or any(base.is_relative_to(x) for x in (CONFIG, STATE, DATA, Path('/tmp'), Path('/var/tmp')))):
        raise Problem('folder_error')
    if check_folder:
        try:
            vault_folder(base)
        except OSError:
            raise Problem('folder_error') from None
    local = base / PurePosixPath(remote).name
    return dict(account=account, remote=remote, local=str(local))


def fingerprint(obj):
    return digest(json.dumps(obj, sort_keys=True).encode())


def engine_for(p, notify=None):
    private(CONFIG)
    private(DATA)
    if not p:
        raise Problem('ready')
    demo = 'trial' in p
    if demo:
        trial_binding(p)
        private(DATA / 'vault')
        root, config = STATE, ACCOUNT
    else:
        # Backups and pause must remain accessible if a volume is unmounted.
        if p != select(p['account'], p['remote'], str(Path(p['local']).parent), check_folder=False):
            raise Problem('unsafe')
        root, config = STATE / 'vaults' / fingerprint(p), connection(p['account'])
    return Sync(root, Path(p['local']), Disk(p['remote'], config), notify=notify,
                shared=STATE, binding=(PROFILE, p), trial=demo)


def settings():
    p = current()
    demo = bool(p and 'trial' in p)
    return dict(accounts=accounts(), account=(p or {}).get('account', DEFAULT),
                remote=p['remote'] if p else '', folder=str(Path(p['local']).parent) if p else '',
                demo=demo, hasDemo=bool(trial_profile()), localName=Path(p['local']).name if p else '')
