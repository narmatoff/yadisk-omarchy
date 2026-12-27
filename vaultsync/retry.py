"""Per-profile access failures. All operations run under the shared sync lock."""
import json
import os
import time

from . import ACCESS_ERRORS
from .access import protected
from .files import write_json

DELAYS = (60, 120, 300, 600, 900)


class Retry:
    def __init__(self, root):
        self.path = root / 'retry.json'

    def load(self):
        if not os.path.lexists(self.path):
            return None
        # Reject unsafe files, but a corrupt schedule must not block recovery.
        protected(self.path)
        try:
            with self.path.open('rb') as stream:
                raw = stream.read(1025)
            if len(raw) > 1024:
                return None
            record = json.loads(raw)
            if not isinstance(record, dict):
                return None
            code, count, at = (record[k] for k in ('code', 'attempts', 'retry_at'))
            if (isinstance(code, str) and code in ACCESS_ERRORS and type(count) is int
                    and 1 <= count <= len(DELAYS) and type(at) is int and at >= 0):
                return dict(code=code, attempts=count, retry_at=at)
        except (ValueError, KeyError):
            pass
        return None

    def waiting(self):
        record = self.load()
        if record and 0 < record['retry_at'] - int(time.time()) <= DELAYS[-1]:
            return record
        return None

    def failed(self, code):
        previous = self.load()
        count = min(len(DELAYS), previous['attempts'] + 1 if previous else 1)
        at = int(time.time()) + DELAYS[count - 1]
        write_json(self.path, dict(code=code, attempts=count, retry_at=at))
        return at

    def allow_now(self):
        record = self.waiting()
        if record:
            write_json(self.path, dict(record, retry_at=0))

    def clear(self):
        self.path.unlink(missing_ok=True)
