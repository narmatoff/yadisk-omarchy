"""Publish a staged KDBX with Yandex's server-side, non-replacing moves."""
import os
from pathlib import PurePosixPath
import re
from uuid import uuid4

from . import ACCESS_ERRORS, Problem
from .files import digest, flush_dir, read_json, validate, write_json


class CloudChanged(Problem):
    def __init__(self, version):
        super().__init__('conflict')
        self.version = version


class Upload:
    def __init__(self, disk, archive):
        self.disk = disk
        self.archive = archive
        self.journal = archive.upload
        self.target = disk.remote

    def paths(self, token):
        if not isinstance(token, str) or not re.fullmatch('[0-9a-f]{32}', token):
            raise Problem('unsafe')
        stem = str(PurePosixPath(self.target).with_name('.omarchy-' + token))
        return stem + '.pending', stem + '.previous'

    def finish(self):
        self.journal.unlink()
        flush_dir(self.journal.parent)

    def commit(self, data, expected):
        validate(data)
        validate(expected)
        if os.path.lexists(self.journal):
            raise Problem('contended')
        token = uuid4().hex
        staged, previous = self.paths(token)
        if self.disk.exists(staged) or self.disk.exists(previous):
            raise Problem('unsafe')
        # Sync already made a durable local snapshot of expected. The journal
        # names only our random siblings and is durable before the first move.
        write_json(self.journal, dict(token=token, target=digest(self.target.encode()),
                                      before=digest(expected), after=digest(data)))
        try:
            self.disk.stage(staged, data)
            if self.disk.read(staged) != data:
                raise Problem('io')
            self.disk.move(self.target, previous)
            # Compare the version actually displaced, not a pre-upload read.
            captured = self.disk.read(previous)
            if captured is None:
                raise Problem('changed')
            if captured != expected:
                raise CloudChanged(captured)
            self.disk.move(staged, self.target)
            # An ignored existing destination can also return a successful exit.
            observed = self.disk.read()
            if observed is None:
                raise Problem('changed')
            if observed != data:
                raise CloudChanged(observed)
            if self.disk.exists(staged):
                raise Problem('changed')
            self.disk.trash(previous)
            self.finish()
            return observed
        except (Problem, OSError, ValueError) as error:
            if isinstance(error, Problem) and str(error) in ACCESS_ERRORS:
                # Recovery needs valid access. Never replay a write on a new owner.
                raise
            if os.path.lexists(self.journal):
                self.recover()
            if isinstance(error, Problem) and str(error) == 'contended':
                # A destination created between the existence check and the
                # server move is refused by Yandex, rather than silently skipped.
                current = self.disk.read()
                if current is not None and current not in (expected, data):
                    raise CloudChanged(current) from None
            raise

    def recover(self):
        """Restore a vacant name, never replay an uncertain upload over a writer."""
        record = read_json(self.journal)
        if (record.get('target') != digest(self.target.encode())
                or any(not isinstance(record.get(k), str) or not re.fullmatch('[0-9a-f]{64}', record[k])
                       for k in ('before', 'after'))):
            raise Problem('unsafe')
        staged, previous = self.paths(record.get('token'))
        extra = None
        if self.disk.exists(previous):
            if not self.disk.exists(self.target):
                self.disk.move(previous, self.target)
                if not self.disk.exists(self.target):
                    raise Problem('contended')
            saved = self.disk.read(previous)
            if saved is not None:
                if digest(saved) == record['before']:
                    self.disk.trash(previous)
                else:
                    # Two other writers: preserve the displaced version as well
                    # as the newer file that now owns the canonical name.
                    self.archive.snapshot(saved)
                    extra = saved
        try:
            pending = self.disk.read(staged)
        except Problem as error:
            if str(error) != 'invalid':
                raise
            # A killed transfer can leave an incomplete staging file. Keep
            # unrecognized bytes, but do not trap the profile in recovery.
            pending = None
        if digest(pending) == record['after']:
            self.disk.trash(staged)
        self.finish()
        if extra is not None:
            raise CloudChanged(extra)
