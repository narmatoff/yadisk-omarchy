"""Fixed rclone backend, single file paths, no directory synchronization."""
import hashlib
import json
from pathlib import PurePosixPath

from .access import ACCOUNT, LOOKUP, Problem, check_config, check_keyring, run_rclone
from .files import LIMIT, validate
from .upload import Upload


def remote_path(name):
    if (not isinstance(name, str) or any(not c.isprintable() or c in '\\:' for c in name)
            or any(part in ('', '.', '..') or part.strip() != part for part in name.split('/'))
            or PurePosixPath(name).suffix.lower() != '.kdbx'):
        raise Problem('unsafe')
    return name


class Disk:
    def __init__(self, remote, config=ACCOUNT, lookup=LOOKUP):
        self.remote = remote_path(remote)
        self.config = config
        self.lookup = lookup

    def run(self, args, data=b'', *, allow_missing=False, stdout_limit=None):
        if self.lookup == LOOKUP:
            check_keyring()
        if not self.config.exists():
            raise Problem('auth')
        check_config(self.config)
        res = run_rclone(self.config, args, data=data, lookup=self.lookup, stdout_limit=stdout_limit)
        if res.returncode == 0:
            return res.stdout
        err = res.stderr.lower()
        if any(word in err for word in (b'401', b'403', b'unauthorized', b'forbidden',
                                       b'token', b'password', b'authenticat', b'decrypt',
                                       b'permission denied', b'config file')):
            raise Problem('auth')
        if allow_missing and res.returncode in (3, 4):
            return None
        if any(word in err for word in (b'409', b'conflict', b'locked', b'423')):
            raise Problem('contended')
        if any(word in err for word in (b'quota', b'507', b'no space')):
            raise Problem('io')
        raise Problem('offline')

    def info(self, path=None):
        path = self.remote if path is None else path
        raw = self.run(['lsjson', 'ya:' + path, '--stat', '--hash',
                        '--hash-type', 'sha256', '--hash-type', 'md5'], allow_missing=True)
        if raw is None:
            return None
        meta = json.loads(raw)
        if (meta.get('IsDir') is not False or meta.get('Name') != PurePosixPath(path).name
                or not 0 < meta.get('Size', 0) <= LIMIT):
            raise Problem('invalid')
        return meta

    def read(self, path=None):
        path = self.remote if path is None else path
        meta = self.info(path)
        if meta is None:
            return None
        folder, _, name = path.rpartition('/')
        data = self.run(['cat', 'ya:' + folder, '--files-from-raw', '-', '--no-traverse',
                         '--count', str(meta['Size']+1)], (name+'\n').encode())
        if len(data) != meta['Size']:
            raise Problem('changed')
        # Provider hashes are a transfer check only. Decisions always use SHA-256.
        for algorithm, expected in (meta.get('Hashes') or {}).items():
            if algorithm in ('sha256', 'md5') and expected:
                if hashlib.new(algorithm, data, usedforsecurity=False).hexdigest() != expected.lower():
                    raise Problem('changed')
        return validate(data)

    def require_yandex(self):
        # Other backends may implement Move as an unconditional rename or copy.
        entries = json.loads(self.run(['listremotes', '--exact', '--name', 'ya', '--json']))
        if (not isinstance(entries, list) or len(entries) != 1 or not isinstance(entries[0], dict)
                or entries[0].get('name') != 'ya' or entries[0].get('type') != 'yandex'):
            raise Problem('unsafe')

    def exists(self, path):
        # Recovery must be able to put back even an unreadable incoming file.
        return self.run(['lsjson', '--stat', 'ya:' + path], allow_missing=True) is not None

    def stage(self, path, data):
        validate(data)
        if path == self.remote:
            raise Problem('unsafe')
        self.run(['rcat', 'ya:' + path, '--size', str(len(data))], data)

    def move(self, source, dest):
        # A file-only, in-process rc call. Never invoke moveto on a directory.
        # IgnoreExisting prevents rclone's delete-before-move. The Yandex backend
        # also sends overwrite=false if another client wins after that check.
        self.run(['rc', '--loopback', 'operations/movefile', 'srcFs=ya:', 'dstFs=ya:',
                  'srcRemote=' + source, 'dstRemote=' + dest, '--ignore-existing', '--immutable'])

    def trash(self, path):
        if path == self.remote:
            raise Problem('unsafe')
        self.run(['deletefile', 'ya:' + path, '--yandex-hard-delete=false'])

    def write(self, data, *, expected, archive):
        self.require_yandex()
        return Upload(self, archive).commit(data, expected)

    def recover(self, archive):
        self.require_yandex()
        Upload(self, archive).recover()
