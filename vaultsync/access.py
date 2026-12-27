"""Dedicated rclone profile. Neither the OAuth token nor its key travel in argv."""
from contextlib import contextmanager
import os
from pathlib import Path
import secrets
import selectors
import stat
import subprocess
import tempfile
import time

from . import APP, Problem
from .keyring import KEY, keyring_session
from .network import NetworkError

HOME = Path.home()
CONFIG = HOME / '.config' / APP
STATE = HOME / '.local/state' / APP
DATA = HOME / '.local/share' / APP
BIN = HOME / '.local/bin' / APP
RCLONE = Path('/usr/bin/rclone')
if not RCLONE.exists():
    RCLONE = HOME / '.local/bin/rclone'
ACCOUNT = CONFIG / 'rclone.conf'
ENCRYPTED = b'# Encrypted rclone configuration File\n\nRCLONE_ENCRYPT_V0:\n'


def private(folder):
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    info = folder.lstat()
    if (folder.resolve() != folder or not stat.S_ISDIR(info.st_mode)
            or info.st_uid != os.getuid() or info.st_mode & 0o077):
        raise Problem('unsafe')
    return folder


def protected(path):
    info = path.lstat()
    if (path.resolve() != path or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
            or info.st_uid != os.getuid() or info.st_mode & 0o077):
        raise Problem('unsafe')


def check_config(path):
    protected(path)
    with path.open('rb') as f:
        if f.read(len(ENCRYPTED)) != ENCRYPTED:
            raise Problem('config_error')


def bounded_output(cmd, env, timeout, limit, *, pass_fds=()):
    """Drain both pipes concurrently. Stop the producer at the first excess byte."""
    deadline = time.monotonic() + timeout
    out, err = bytearray(), bytearray()
    with (subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                           stderr=subprocess.PIPE, env=env, pass_fds=pass_fds) as proc,
          selectors.DefaultSelector() as pipes):
        try:
            pipes.register(proc.stdout, selectors.EVENT_READ, (out, limit, 'too_many'))
            pipes.register(proc.stderr, selectors.EVENT_READ, (err, 64 * 1024, 'io'))
            while pipes.get_map():
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not (events := pipes.select(remaining)):
                    raise NetworkError('timeout')
                for key, _ in events:
                    buffer, cap, failure = key.data
                    chunk = os.read(key.fd, min(65536, cap - len(buffer) + 1))
                    if not chunk:
                        pipes.unregister(key.fd)
                    elif len(buffer) + len(chunk) > cap:
                        raise Problem(failure)
                    else:
                        buffer.extend(chunk)
            code = proc.wait(timeout=max(0, deadline - time.monotonic()))
            return subprocess.CompletedProcess(cmd, code, out, err)
        finally:
            if proc.poll() is None:
                proc.kill()  # Popen.__exit__ closes the pipes and reaps the child.


@contextmanager
def password_pipe(password):
    """One bounded write fits a Linux pipe. Only its read end reaches rclone."""
    if not 0 < len(password) <= 1024:
        raise Problem('config_error')
    reader, writer = os.pipe2(os.O_CLOEXEC)
    try:
        try:
            if os.write(writer, password) != len(password):
                raise Problem('config_error')
        finally:
            os.close(writer)
        yield reader
    finally:
        os.close(reader)


def run_rclone(config, args, *, data=b'', timeout=85, browser_dir=None, stdout_limit=None):
    env = {k: v for k, v in os.environ.items() if not k.startswith(('RCLONE_', '_RCLONE_'))}
    if browser_dir:
        env['PATH'] = str(browser_dir) + os.pathsep + env.get('PATH', os.defpath)
    with keyring_session() as session, password_pipe(session.password()) as fd:
        cmd = [RCLONE, '--config', config, '--password-command', f'/usr/bin/cat /proc/self/fd/{fd}',
               '--ask-password=false', '--retries=1', '--low-level-retries=1',
               '--contimeout=10s', '--timeout=30s', '--log-level=ERROR', *args]
        session.check()
        try:
            if stdout_limit is not None:
                if data:
                    raise ValueError('Bounded commands take no input')
                return bounded_output(cmd, env, timeout, stdout_limit, pass_fds=(fd,))
            return subprocess.run(cmd, input=data, capture_output=True, timeout=timeout,
                                  env=env, pass_fds=(fd,))
        except subprocess.TimeoutExpired:
            raise NetworkError('timeout') from None
        finally:
            # An in-flight move may have succeeded despite an owner change.
            # Leave the durable journal for a fresh session to inspect.
            session.check()


@keyring_session()
def authorize(config=ACCOUNT):
    """Give every new login its own encrypted config, never rebind a live profile."""
    private(CONFIG)
    private(config.parent)
    if os.path.lexists(config):
        raise Problem('unsafe')
    # Never replace the key of an existing profile if its config was moved.
    with keyring_session() as session:
        try:
            session.password()
        except Problem as error:
            if (str(error) != 'keyring_missing' or os.path.lexists(ACCOUNT)
                    or any((CONFIG / 'accounts').glob('*.conf'))):
                raise
            session.create(KEY, 'Omarchy · Yandex Disk', secrets.token_urlsafe(48).encode())
    with tempfile.TemporaryDirectory(dir=CONFIG) as d:
        tmp = Path(d) / 'account.conf'
        tmp.touch(mode=0o600)
        if run_rclone(tmp, ['config', 'encryption', 'set']).returncode:
            raise Problem('config_error')
        check_config(tmp)
        # Avoid reusing the regular browser's current login for a new connection.
        browser = Path(d) / 'xdg-open'
        browser.write_text('''#!/bin/sh
case "$1" in
  http://127.0.0.1:*/auth*|http://localhost:*/auth*)
    exec /usr/bin/omarchy-launch-browser --private "$1" ;;
  *) exit 1 ;;
esac
''')
        browser.chmod(0o700)
        result = run_rclone(tmp, ['config', 'create', 'ya', 'yandex', '--no-output'],
                            timeout=420, browser_dir=Path(d))
        if result.returncode:
            raise Problem('auth')
        check_config(tmp)
        os.link(tmp, config)
