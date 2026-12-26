"""Bounded reads, KDBX envelope checks and durable private snapshots."""
from contextlib import contextmanager
import fcntl
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import stat
import tempfile
import time
from uuid import uuid4

from .access import Problem, private, protected

LIMIT = 64 * 1024 * 1024
MAGIC = bytes.fromhex('03d9a29a67fb4bb5')


def digest(data):
    return None if data is None else sha256(data).hexdigest()


def validate(data):
    """Detect structural truncation. Only KeePassXC can authenticate the payload."""
    if not 200 <= len(data) <= LIMIT or data[:8] != MAGIC:
        raise Problem('invalid')
    version = int.from_bytes(data[10:12], 'little')
    if version not in (3, 4):
        raise Problem('invalid')
    size = 2 if version == 3 else 4
    pos = 12
    fields = {}
    while pos + 1 + size <= len(data):
        tag = data[pos]
        n = int.from_bytes(data[pos+1:pos+1+size], 'little')
        pos += 1 + size + n
        if pos > len(data) or pos > 4 * 1024 * 1024:
            raise Problem('invalid')
        if tag == 0:
            if n != 4 or data[pos-4:pos] != b'\r\n\r\n':
                raise Problem('invalid')
            break
        fields[tag] = data[pos-n:pos]
    else:
        raise Problem('invalid')
    if not {2, 3, 4, 7} <= fields.keys() or len(fields[4]) != 32:
        raise Problem('invalid')
    if version == 3:
        if not {5, 6, 8, 9, 10} <= fields.keys() or len(data)-pos < 64:
            raise Problem('invalid')
        if fields[2] == bytes.fromhex('31c1f2e6bf714350be5805216afc5aff') and (len(data)-pos) % 16:
            raise Problem('invalid')
        return data
    if 11 not in fields or sha256(data[:pos]).digest() != data[pos:pos+32]:
        raise Problem('invalid')
    pos += 64  # header digest and authentication code
    blocks = 0
    while pos + 36 <= len(data):
        length = int.from_bytes(data[pos+32:pos+36], 'little')
        pos += 36 + length
        if length == 0:
            if blocks and pos == len(data):
                return data
            break
        blocks += 1
    raise Problem('invalid')


def read_vault(path):
    if path.resolve() != path:
        raise Problem('unsafe')
    try:
        protected(path)
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    with os.fdopen(fd, 'rb') as f:
        before = os.fstat(fd)
        if not stat.S_ISREG(before.st_mode) or before.st_size > LIMIT:
            raise Problem('invalid')
        data = f.read(LIMIT+1)
        after = path.lstat()
        if (not os.path.samestat(before, after) or before.st_ctime_ns != after.st_ctime_ns
                or len(data) != before.st_size):
            raise Problem('changed')
    return validate(data)


def flush_dir(folder):
    fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def vault_folder(folder):
    """Existing user folder. Do not chmod a directory chosen by the user."""
    info = folder.lstat()
    if (not stat.S_ISDIR(info.st_mode) or folder.resolve() != folder
            or info.st_uid != os.getuid() or info.st_mode & 0o022
            or not os.access(folder, os.W_OK | os.X_OK)):
        raise Problem('folder_error')
    return folder


def atomic(path, data, *, create=False, check=None, vault=False):
    (vault_folder if vault else private)(path.parent)
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix='.staged-', delete=False) as f:
        tmp = Path(f.name)
        try:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
            if tmp.read_bytes() != data:
                raise Problem('io')
            if check:
                check()
            if create:
                os.link(tmp, path)
                tmp.unlink()
            else:
                os.replace(tmp, path)
            flush_dir(path.parent)
        finally:
            tmp.unlink(missing_ok=True)


def write_json(path, data):
    atomic(path, json.dumps(data, sort_keys=True, ensure_ascii=False).encode()+b'\n')


def read_json(path):
    protected(path)
    obj = json.loads(path.read_bytes())
    if not isinstance(obj, dict):
        raise Problem('unsafe')
    return obj


@contextmanager
def exclusive(root, *, wait=False):
    path = private(root) / 'sync.lock'
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, 'r+b') as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
        except BlockingIOError:
            raise Problem('busy') from None
        yield


class Archive:
    def __init__(self, root):
        self.root = private(root)
        self.pending = self.root / 'incoming.kdbx'
        self.upload = self.root / 'upload.json'

    def snapshot(self, data):
        folder = private(self.root / 'backups')
        name = f'{time.time_ns()}-{uuid4().hex}.kdbx'
        atomic(folder / name, data, create=True)
        if read_vault(folder / name) != data:
            raise Problem('io')
        flush_dir(self.root)
        ordinary = sorted(p for p in folder.glob('*.kdbx')
                          if re.fullmatch(r'[0-9]+-[0-9a-f]{32}\.kdbx', p.name))
        for path in ordinary[:-10]:
            protected(path)
            path.unlink()

    def conflict(self, local, remote):
        key = uuid4().hex
        folder = private(self.root / 'conflicts' / key)
        for name, data in [('local', local), ('disk', remote)]:
            dest = folder / (name + '.kdbx')
            atomic(dest, data, create=True)
            if read_vault(dest) != data:
                raise Problem('io')
        flush_dir(folder.parent)
        flush_dir(self.root)
        return key

    def restore(self, source, destination):
        if (source.parent != self.root / 'backups' and
                source.parent.parent != self.root / 'conflicts'):
            raise Problem('unsafe')
        data = read_vault(source)
        if data is None or destination.suffix.lower() != '.kdbx' or os.path.lexists(destination):
            raise Problem('unsafe')
        atomic(destination, data, create=True)
        if read_vault(destination) != data:
            raise Problem('io')
