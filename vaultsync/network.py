"""One retry per comparison. Only fixed labels may enter diagnostics."""
from contextlib import contextmanager, suppress
from contextvars import ContextVar
import sys
import time

from . import Problem


RETRY_SECONDS = 3
_available = ContextVar('network_retry', default=None)
_OPERATIONS = {'lsjson': 'metadata', 'cat': 'download', 'rcat': 'upload',
               'rc': 'move', 'deletefile': 'trash', 'listremotes': 'config'}
_TRANSIENT = {'dns', 'timeout', 'connection', 'server'}
REASONS = _TRANSIENT | {'tls', 'rate_limit', 'unknown'}


class NetworkError(Problem):
    def __init__(self, reason):
        super().__init__('offline')
        self.reason = reason if reason in REASONS else 'unknown'


def classify(err, codes):
    """Inspect lower-case rclone stderr in memory. Never return matched text."""
    if b'x509:' in err or b'certificate' in err:
        return 'tls'
    if b'too many requests' in err or b'429' in codes:
        return 'rate_limit'
    if any(c.startswith(b'5') for c in codes) or b'bad gateway' in err or b'service unavailable' in err:
        return 'server'
    if any(s in err for s in (b'no such host', b'lookup ', b'name resolution', b'server misbehaving')):
        return 'dns'
    if b'408' in codes or any(s in err for s in (b'timeout', b'timed out', b'deadline exceeded')):
        return 'timeout'
    if b'tls:' in err or b'tls handshake' in err:
        return 'tls'
    if any(s in err for s in (b'connection', b'network is unreachable', b'network unavailable',
                              b'no route to host', b'broken pipe', b'eof', b'dial tcp')):
        return 'connection'
    return 'unknown'


@contextmanager
def network_check():
    # All reads, including upload verification and recovery, share this budget.
    token = _available.set(True)
    try:
        yield
    finally:
        _available.reset(token)


def _report(command, reason, result):
    operation = _OPERATIONS.get(command, 'other')
    # The user service sends stderr to the journal, which supplies timestamps.
    with suppress(OSError, ValueError):
        print(f'network operation={operation} reason={reason} result={result}', file=sys.stderr)


def request(command, run):
    if _available.get() is None:
        return run()
    try:
        return run()
    except NetworkError as error:
        reason = error.reason
        if not _available.get() or command not in ('lsjson', 'cat') or reason not in _TRANSIENT:
            _report(command, reason, 'failed')
            raise
    _available.set(False)
    _report(command, reason, 'retry')
    time.sleep(RETRY_SECONDS)
    try:
        response = run()
    except NetworkError as error:
        _report(command, error.reason, 'failed')
        raise
    except (Problem, OSError, ValueError):
        _report(command, reason, 'stopped')
        raise
    _report(command, reason, 'recovered')
    return response
