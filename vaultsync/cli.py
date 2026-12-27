"""Entry point shared by the widget, menu and systemd."""
import json
import os
from pathlib import Path
import subprocess
import sys
import time

from . import ACCESS_ERRORS
from .keyring import DEMO_KEY, keyring_session
from .access import ACCOUNT, APP, BIN, CONFIG, STATE, Problem, authorize, private
from .profiles import current, engine_for, trial_binding
from .settings import communicate, control
from .files import exclusive, read_json, read_vault, write_json
from .sync import History
from .trial import PROFILE, create_trial

LANG = 'ru' if os.getenv('LANG', '').startswith('ru') else 'en'
TEXT = json.loads((Path(__file__).resolve().parent.parent / 'i18n' / (LANG+'.json')).read_text())
STATUS = STATE / 'status.json'
UNITS = [APP + '.path', APP + '.timer']
ENGINE = APP + '.service'
DEVNULL = subprocess.DEVNULL


def notify(code):
    subprocess.run(['omarchy-notification-send', '--app-name', 'KeePassXC', '-u', 'normal',
                    TEXT['title'], TEXT.get(code, TEXT['io'])],
                   stdout=DEVNULL, stderr=DEVNULL, timeout=10)


def choose(prompt, options):
    labels = {TEXT[k]: k for k in options}
    r = subprocess.run(['omarchy-menu-select', prompt, *labels, '--', '--width', '440'],
                       capture_output=True, text=True)
    return labels.get(r.stdout.strip()) if r.returncode == 0 else None


def status():
    if not STATUS.exists():
        return dict(code='ready', last=0)
    return read_json(STATUS)


def load_trial():
    return engine_for(trial_binding(read_json(PROFILE)), notify)


@keyring_session()
def setup():
    with exclusive(STATE):
        if PROFILE.exists():
            trial_binding(read_json(PROFILE))
        # Account creation in the settings panel takes the same lock.
        with exclusive(private(CONFIG)):
            if not ACCOUNT.exists():
                authorize()
        if not PROFILE.exists():
            create_trial()
    # A failed first download must be retryable from the panel. Keep automatic
    # activation disabled until the initial read-only comparison succeeds.
    engine = load_trial()
    code = engine.run('init')
    if code == 'ok':
        control('enable', '--now', *UNITS)
    elif code in ACCESS_ERRORS or code in ('waiting', 'offline', 'io', 'changed'):
        # The copy may already exist when its readback fails. Only setup
        # enables the timer and watcher after the first confirmed comparison.
        with exclusive(STATE, wait=True):
            engine.check_binding()
            if not os.path.lexists(engine.history):
                write_json(STATUS, dict(code='ready', last=0))
    return code


def menu():
    summary = status()
    code = summary['code']
    last = summary['last']
    when = time.strftime('%H:%M', time.localtime(last)) if last else TEXT['never']
    if code == 'ready':
        actions = ['setup']
    elif summary.get('conflict'):
        actions = ['local', 'copies', 'merge', 'backups']
    elif summary.get('paused') or summary.get('missing'):
        actions = ['resume', 'local', 'backups']
    else:
        actions = ['open', 'sync', 'pause', 'backups']
    if code in ACCESS_ERRORS:
        actions = [a for a in actions if a != 'sync']
        actions.insert(0, 'retry')
        if 'local' not in actions:
            actions.insert(1, 'local')
    actions.append('settings')
    demo = 'trial' in (current() or {})
    if code != 'ready' and demo:
        actions.append('demo_key')
    return choose(TEXT['demo' if demo else 'title'] + ' · ' + TEXT[code] + ' · ' + when, actions)


def demo_key():
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        raise Problem('unsafe')
    token = trial_binding(read_json(PROFILE))['trial']
    with keyring_session() as session:
        key = session.read(dict(DEMO_KEY, trial=token))
    print('\033[?1049h\033[2J\033[H' + TEXT['demo'] + '\n')
    try:
        print(key.decode(), flush=True)
        input('\nEnter')
    finally:
        key[:] = b'\0' * len(key)
        print('\033[?1049l', end='', flush=True)


def launch(path):
    subprocess.Popen(['/usr/bin/xdg-open', path], stdout=DEVNULL, stderr=DEVNULL)


def run(action):
    if action == 'status':
        print(json.dumps(status()))
        return 0
    if action == 'menu':
        action = menu()
        if not action:
            return 0
    if action == 'settings-api':
        return communicate()
    if action in ('settings', 'login'):
        subprocess.run(['omarchy-shell', 'narmatoff.yadisk.settings', 'open'], check=True)
        return 0
    if action == 'setup':
        return int(setup() != 'ok')
    if action == 'init-status':
        if not STATUS.exists():
            write_json(STATUS, dict(code='ready', last=0))
        return 0
    if not PROFILE.exists():
        raise Problem('ready')
    engine = engine_for(current(), notify)
    if action == 'worker':
        engine.run()
        # Domain errors are reported through status.json and notifications.
        # A failed unit indicates that the worker itself could not run.
        return 0
    if action in ('open', 'sync', 'retry'):
        engine.request_retry()
        # Waiting for a checked publish can take the full six-minute unit timeout.
        control('start', ENGINE, timeout=390)
        code = status()['code']
        if action != 'open':
            return int(code != 'ok')
        if code != 'ok':
            if code != 'offline' and code not in ACCESS_ERRORS:
                notify(code)
                return 1
            if choose(TEXT['offlineAsk'], ['cancel', 'local']) != 'local':
                return 1
        action = 'local'
    if action == 'local':
        with exclusive(STATE):
            engine.check_binding()
            if read_vault(engine.local) is None:
                raise Problem('missing')
            subprocess.Popen(['/usr/bin/keepassxc', engine.local], stdout=DEVNULL, stderr=DEVNULL)
    elif action == 'copies':
        h = History.load(engine.history, engine.identity)
        if not h.pair:
            raise Problem('no_merge')
        launch(private(engine.root / 'conflicts' / h.pair))
    elif action == 'backups':
        launch(private(engine.root / 'backups'))
    elif action == 'demo_key':
        subprocess.Popen(['omarchy-launch-tui', str(BIN), 'show-demo'], stdout=DEVNULL, stderr=DEVNULL)
    elif action == 'show-demo':
        demo_key()
    elif action in ('pause', 'resume', 'merge'):
        if action == 'merge' and choose(TEXT['mergeAsk'], ['cancel', 'merge']) != 'merge':
            return 0
        return int(engine.run(action) not in ('ok', 'paused'))
    elif action == 'restore':
        if len(sys.argv) != 4:
            raise Problem('unsafe')
        with exclusive(STATE):
            engine.check_binding()
            h = History.load(engine.history, engine.identity)
            if not (h.paused or h.pair or h.missing):
                raise Problem('unsafe')
            src, dst = [Path(a).absolute() for a in sys.argv[2:]]
            if dst.parent == engine.local.parent or STATE in dst.parents:
                raise Problem('unsafe')
            engine.archive.restore(src, dst)
        notify('restored')
    else:
        raise Problem('unsafe')
    return 0


def main():
    os.umask(0o077)
    try:
        return run(sys.argv[1] if len(sys.argv) > 1 else 'menu')
    except (Problem, OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as err:
        code = str(err) if isinstance(err, Problem) else 'io'
        if code == 'busy' and sys.argv[1:2] == ['worker']:
            return 0
        try:
            notify(code)
        except (OSError, subprocess.SubprocessError):
            pass
        return 1


if __name__ == '__main__':
    sys.exit(main())
