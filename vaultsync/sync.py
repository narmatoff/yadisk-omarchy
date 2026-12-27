"""One writer. A failed or uncertain transfer never advances the baseline."""
from dataclasses import asdict, dataclass
import os
import re
import subprocess
import time

from . import ACCESS_ERRORS, Problem
from .access import private
from .keyring import keyring_session
from .network import NetworkError, network_check
from .retry import Retry
from .domain import Action, after_merge, decide
from .files import Archive, atomic, digest, exclusive, read_json, read_vault, vault_folder, write_json
from .upload import CloudChanged


def editor_open():
    try:
        result = subprocess.run(['/usr/bin/pgrep', '-u', str(os.getuid()), '-x',
                                 'keepassxc|keepassxc-cli'],
                                capture_output=True, timeout=3)
        return result.returncode != 1
    except (OSError, subprocess.TimeoutExpired):
        return True


@dataclass
class History:
    identity: str
    base: str | None = None
    last: int = 0
    pair: str = ''
    paused: bool = False
    missing: bool = False

    @classmethod
    def load(cls, path, identity):
        if not os.path.lexists(path):
            return cls(identity)
        try:
            data = read_json(path)
            if set(data) != set(cls.__dataclass_fields__):
                raise Problem('unsafe')
            h = cls(**data)
            if (h.identity != identity or not isinstance(h.last, int)
                    or type(h.paused) is not bool or type(h.missing) is not bool
                    or (h.pair != '' and not re.fullmatch('[0-9a-f]{32}', h.pair))
                    or (h.base is not None and not re.fullmatch('[0-9a-f]{64}', h.base))):
                raise Problem('unsafe')
            return h
        except (TypeError, ValueError):
            raise Problem('unsafe') from None


class Sync:
    def __init__(self, root, local, disk, *, opened=editor_open, notify=None,
                 shared=None, binding=None, trial=None):
        self.root = private(root)
        self.local = local
        self.disk = disk
        self.archive = Archive(root)
        self.identity = digest((str(local) + '\0' + disk.remote).encode())
        self.retry = Retry(root)
        self.history = root / 'state.json'
        self.shared = shared or root
        self.binding = binding
        self.trial = trial
        self.status = self.shared / 'status.json'
        self.opened = opened
        self.notify = notify

    def save(self):
        write_json(self.history, asdict(self.h))

    def check_binding(self):
        if self.binding and read_json(self.binding[0]) != self.binding[1]:
            raise Problem('changed')

    def request_retry(self):
        # The timer, path watcher and manual checks share the same sandboxed
        # systemd unit. Expire only this profile's delay, keeping the count.
        if os.path.lexists(self.retry.path):
            with exclusive(self.shared, wait=True):
                self.check_binding()
                self.retry.allow_now()

    def run(self, command='sync'):
        with exclusive(self.shared, wait=command == 'pause'):
            self.check_binding()
            self.h = History(self.identity)
            try:
                self.previous = read_json(self.status).get('code')
            except (OSError, ValueError, Problem):
                self.previous = None
            network_reason = None
            try:
                self.h = History.load(self.history, self.identity)
                if command == 'sync' and not self.h.paused:
                    pending = self.retry.waiting()
                    if pending and (os.path.lexists(self.archive.upload)
                                    or not (self.h.missing or self.h.pair)):
                        if self.previous != pending['code']:
                            self.publish(pending['code'], pending['retry_at'])
                        return pending['code']
                try:
                    with keyring_session(), network_check():
                        code = self.execute(command)
                except CloudChanged as change:
                    local = read_vault(self.local)
                    if local is None:
                        self.archive.snapshot(change.version)
                        self.h.missing = True
                        self.save()
                        raise Problem('missing')
                    code = self.conflict(local, change.version)
            except Problem as e:
                code = str(e)
                if isinstance(e, NetworkError):
                    network_reason = e.reason
            except (OSError, ValueError):
                code = 'io'
            retry_at = None
            if code in ACCESS_ERRORS:
                retry_at = self.retry.failed(code)
            elif code in ('ok', 'waiting', 'changed', 'offline', 'conflict', 'missing', 'paused'):
                self.retry.clear()
            self.publish(code, retry_at, network_reason)
            return code

    def publish(self, code, retry_at=None, network_reason=None):
        summary = dict(code=code, last=self.h.last, paused=self.h.paused,
                       conflict=bool(self.h.pair), missing=self.h.missing)
        if retry_at is not None:
            summary['retry_at'] = retry_at
        if network_reason is not None:
            summary['network_reason'] = network_reason
        if self.trial is not None:
            summary['demo'] = self.trial
        write_json(self.status, summary)
        if (self.notify and code != self.previous and
                code not in ('ok', 'paused', 'changed', 'busy', 'ready', 'checking')):
            self.notify(code)

    def execute(self, command):
        h = self.h
        if command == 'pause':
            h.paused = True
            self.save()
            return 'conflict' if h.pair else 'paused'
        if os.path.lexists(self.archive.upload) and (not h.paused or command in ('resume', 'merge')):
            self.disk.recover(self.archive)
        if h.pair and command != 'merge':
            return 'conflict'
        if command == 'merge' and not h.pair:
            return 'no_merge'
        if h.missing and command not in ('resume', 'merge'):
            return 'missing'
        if h.paused and command not in ('resume', 'merge'):
            return 'paused'
        if command == 'resume':
            h.paused = False
            if h.missing:
                h.base = None  # restored copies must match or be merged explicitly
            self.save()
        self.publish('checking')
        # Never initialize a missing local file from a normal background tick.
        for _ in range(2):
            try:
                return self.once(command)
            except Problem as e:
                if str(e) != 'changed' or command == 'merge':
                    raise
        return 'changed'

    def once(self, command):
        h = self.h
        if self.trial is False and self.local.parent.exists():
            vault_folder(self.local.parent)
        local = read_vault(self.local)
        remote = self.disk.read()
        left, right = digest(local), digest(remote)
        if command == 'merge':
            folder = self.root / 'conflicts' / h.pair
            old_local, old_remote = (read_vault(folder / name) for name in ('local.kdbx', 'disk.kdbx'))
            if old_local is None or old_remote is None:
                raise Problem('unsafe')
            action = after_merge(digest(old_local), digest(old_remote), left, right)
            if action is Action.CONFLICT and old_remote == remote:
                return 'no_merge'
        else:
            action = decide(h.base, left, right, first=command == 'init' and not h.missing,
                            opened=self.opened() if left != right else False)
        if read_vault(self.local) != local:
            raise Problem('changed')
        if action is Action.MISSING:
            if not h.missing:
                if (local is not None or remote is not None):
                    self.archive.snapshot(local if local is not None else remote)
                h.missing = True
                self.save()
            return 'missing'
        if action is Action.CONFLICT:
            return self.conflict(local, remote)
        if action is Action.WAIT:
            if read_vault(self.archive.pending) != remote:
                atomic(self.archive.pending, remote)
            return 'waiting'
        if action is Action.MATCH:
            return self.common(left)
        if command == 'init' and action is Action.PUSH:
            raise Problem('unsafe')
        outgoing = action is Action.PUSH
        previous = remote if outgoing else local
        if previous is not None:
            self.archive.snapshot(previous)
        latest = self.disk.read()
        if latest != remote and command == 'merge' and latest is not None:
            return self.conflict(local, latest)
        if latest != remote or read_vault(self.local) != local:
            raise Problem('changed')
        if outgoing:
            observed = self.disk.write(local, expected=remote, archive=self.archive)
            expected = local
        else:
            def guard():
                if self.opened():
                    raise Problem('changed')
                if read_vault(self.local) != local:
                    raise Problem('changed')
                with keyring_session() as session:
                    session.check()
            atomic(self.local, remote, create=action is Action.CREATE, check=guard, vault=True)
            expected = remote
            observed = self.disk.read()
        current = read_vault(self.local)
        if observed != expected or current != expected:
            if observed is not None and current is not None and observed != current and observed != expected:
                return self.conflict(current, observed)
            # A further local save during an upload is safe to retry only when
            # the cloud holds exactly the snapshot we just sent.
            if outgoing and observed == expected and current is not None and not h.pair:
                with keyring_session() as session:
                    session.check()
                h.base = digest(expected)
                self.save()
            raise Problem('changed')
        return self.common(digest(expected))

    def conflict(self, local, remote):
        self.h.pair = self.archive.conflict(local, remote)
        self.h.missing = False
        self.save()
        return 'conflict'

    def common(self, version):
        with keyring_session() as session:
            session.check()
        self.h = History(self.identity, base=version, last=int(time.time()))
        self.save()
        self.archive.pending.unlink(missing_ok=True)
        return 'ok'
