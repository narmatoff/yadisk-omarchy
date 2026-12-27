"""Fixed rclone backend, single file paths, no directory synchronization."""
import hashlib
import json
from pathlib import PurePosixPath
import re

from .access import ACCOUNT, Problem, check_config, run_rclone
from .keyring import keyring_session
from .files import LIMIT, validate
from .network import NetworkError, classify, request
from .upload import Upload


def remote_path(name):
    if (not isinstance(name, str) or any(not c.isprintable() or c in '\\:' for c in name)
            or any(part in ('', '.', '..') or part.strip() != part for part in name.split('/'))
            or PurePosixPath(name).suffix.lower() != '.kdbx'):
        raise Problem('unsafe')
    return name


class Disk:
    def __init__(self, remote, config=ACCOUNT):
        self.remote = remote_path(remote)
        self.config = config

    def run(self, args, data=b'', *, allow_missing=False, stdout_limit=None):
        return request(args[0], lambda: self._request(args, data, allow_missing, stdout_limit))

    def _request(self, args, data, allow_missing, stdout_limit):
        if not self.config.exists():
            raise Problem('config_error')
        check_config(self.config)
        res = run_rclone(self.config, args, data=data, stdout_limit=stdout_limit)
        if res.returncode == 0:
            return res.stdout
        # Ignore download URLs, including query strings that happen to
        # contain status numbers or words such as "locked" or "token".
        err = re.sub(rb'https?://[^\s"]+', b'', res.stderr.lower())
        codes = set(re.findall(rb'(?:^|\s|\b(?:status|code|http)[" :=]+)([45]\d\d)\b', err))
        if any(word in err for word in (b'password-command', b'config password', b'decrypt',
                                       b'configuration encryption', b'config file')):
            raise Problem('config_error')
        if (codes & {b'401', b'403'}
                or any(word in err for word in (b'unauthorized', b'forbidden', b'authenticat',
                                                b'permission denied', b'invalid_grant', b'invalid_token',
                                                b'invalid token', b'token expired'))):
            raise Problem('auth')
        if allow_missing and res.returncode in (3, 4):
            return None
        if codes & {b'409', b'423'} or b'conflict' in err or b'locked' in err:
            raise Problem('contended')
        if b'507' in codes or b'quota' in err or b'no space' in err:
            raise Problem('io')
        reason = classify(err, codes)
        if reason == 'unknown' and b'fetch token' in err:
            raise Problem('auth')
        raise NetworkError(reason)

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

    @keyring_session()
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

    @keyring_session()
    def write(self, data, *, expected, archive):
        self.require_yandex()
        return Upload(self, archive).commit(data, expected)

    @keyring_session()
    def recover(self, archive):
        self.require_yandex()
        Upload(self, archive).recover()
