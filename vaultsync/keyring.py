"""Non-interactive, operation-scoped Secret Service access for the CLI worker."""
from contextlib import contextmanager
from contextvars import ContextVar
from functools import cache
import os
import threading

from . import APP, Problem

BUS = 'org.freedesktop.secrets'
ROOT = '/org/freedesktop/secrets'
SERVICE = 'org.freedesktop.Secret.Service'
KEY = {'service': APP, 'profile': 'disk-v1'}
DEMO_KEY = {'service': APP, 'purpose': 'demo-only'}
TIMEOUT = 5
_current = ContextVar('keyring_session', default=None)


@cache
def libraries():
    # GDBus message tracing can dump complete method arguments to stdout.
    os.environ.pop('G_DBUS_DEBUG', None)
    # Local-only actions (pause, backups, status) also work without GI.
    try:
        import gi
        gi.require_version('Secret', '1')
        from gi.repository import Gio, GLib, Secret
    except (ImportError, ValueError):
        raise Problem('keyring_unavailable') from None
    return Gio, GLib, Secret


@contextmanager
def keyring_session():
    """Nested operations share one lazy session, never across worker invocations."""
    active = _current.get()
    if active is not None:
        yield active
        return
    session = KeyringSession()
    token = _current.set(session)
    try:
        yield session
    finally:
        _current.reset(token)
        session.close()


class KeyringSession:
    def __init__(self):
        self.bus = self.service = self.monitor = self.key = None
        self.failure = None
        self.subscriptions = []
        self.path = None
        self.stop = threading.Event()

    def _invalidate(self, code='keyring_unavailable'):
        self.failure = self.failure or code
        if self.key is not None:
            self.key[:] = b'\0' * len(self.key)

    def check(self):
        if self.bus is not None and self.bus.is_closed():
            self._invalidate()
        if self.failure:
            raise Problem(self.failure)

    def _signal(self, bus, sender, path, interface, name, params):
        if name == 'NameOwnerChanged':
            self._invalidate()
        elif name == 'ItemDeleted' and params.unpack()[0] == self.path:
            self._invalidate('keyring_missing')
        elif name == 'PropertiesChanged' and self.path and path in (self.path, self.path.rpartition('/')[0]):
            _, changes, invalid = params.unpack()
            if changes.get('Locked') or 'Locked' in invalid:
                self._invalidate('keyring_locked')
            elif path == self.path and ('Attributes' in changes or 'Attributes' in invalid):
                self._invalidate()

    def _watch(self, context):
        # A synchronous rclone transfer can last minutes. Dispatch revocations
        # independently of the thread waiting on its pipes.
        while not self.stop.is_set():
            context.iteration(True)

    def _connect(self, cancel):
        Gio, GLib, Secret = libraries()
        self.bus = Gio.bus_get_sync(Gio.BusType.SESSION, cancel)
        self.bus.set_exit_on_close(False)
        self.context = GLib.MainContext.new()
        self.context.push_thread_default()
        try:
            def watch(sender, interface, member, path=None, arg=None):
                self.subscriptions.append(self.bus.signal_subscribe(
                    sender, interface, member, path, arg, Gio.DBusSignalFlags.NONE, self._signal))

            dbus = 'org.freedesktop.DBus'
            watch(dbus, dbus, 'NameOwnerChanged', '/org/freedesktop/DBus', BUS)
            # Ask the bus first. Do not start a missing provider from the timer.
            self.owner, = self._call(dbus, '/org/freedesktop/DBus', dbus, 'GetNameOwner',
                                     GLib.Variant('(s)', (BUS,)), '(s)', cancel)
            watch(self.owner, 'org.freedesktop.DBus.Properties', 'PropertiesChanged')
            watch(self.owner, 'org.freedesktop.Secret.Collection', 'ItemDeleted')
        finally:
            self.context.pop_thread_default()
        self.monitor = threading.Thread(target=self._watch, args=(self.context,), daemon=True)
        self.monitor.start()
        if os.environ.get('SECRET_SERVICE_BUS_NAME', BUS) != BUS:
            raise Problem('keyring_unavailable')
        # Prefer the unique name. Some libsecret builds still use the default
        # bus name, so verify the resolved owner before looking up any item.
        self.check()
        self.service = Secret.Service.open_sync(Secret.Service, self.owner, Secret.ServiceFlags.NONE, cancel)
        if self.service.get_connection() != self.bus or self.service.get_name_owner() != self.owner:
            raise Problem('keyring_unavailable')

    def _call(self, dest, path, interface, method, args, signature, cancel):
        Gio, GLib, _ = libraries()
        return self.bus.call_sync(dest, path, interface, method, args,
                                  GLib.VariantType.new(signature), Gio.DBusCallFlags.NO_AUTO_START,
                                  TIMEOUT * 1000, cancel).unpack()

    @contextmanager
    def _request(self):
        self.check()
        Gio, GLib, Secret = libraries()
        cancel = Gio.Cancellable()
        timer = threading.Timer(TIMEOUT, cancel.cancel)
        timer.start()
        try:
            if self.service is None:
                self._connect(cancel)
            self.check()
            yield cancel
            if cancel.is_cancelled():
                self._invalidate()
            self.check()
        except GLib.Error as err:
            if (err.matches(Secret.error_get_quark(), Secret.Error.IS_LOCKED)
                    or Gio.DBusError.get_remote_error(err) == 'org.freedesktop.Secret.Error.IsLocked'):
                self._invalidate('keyring_locked')
            else:
                self._invalidate()
            raise Problem(self.failure) from None
        finally:
            timer.cancel()
            timer.join()

    def _find(self, attributes, cancel):
        _, _, Secret = libraries()
        # Match legacy secret-tool entries without imposing a new schema.
        # Service.lookup and password_lookup implicitly try to unlock.
        items = self.service.search_sync(None, attributes, Secret.SearchFlags.ALL, cancel)
        if len(items) > 1:
            raise Problem('keyring_ambiguous')
        if not items:
            return None
        item = items[0]
        if attributes == KEY:
            self.path = item.get_object_path()
        if item.get_locked():
            raise Problem('keyring_locked')
        return item

    def read(self, attributes):
        with self._request() as cancel:
            item = self._find(attributes, cancel)
            if item is None:
                raise Problem('keyring_missing')
            self.check()
            item.load_secret_sync(cancel)
            value = item.get_secret()
            if value is None:
                raise Problem('keyring_unavailable')
            data = bytearray(value.get() or b'')
            if not data or len(data) > 1024 or any(c in data for c in (0, 10, 13)):
                data[:] = b'\0' * len(data)
                raise Problem('config_error')
            return data

    def password(self):
        self.check()
        if self.key is None:
            self.key = self.read(KEY)
        self.check()
        return self.key

    def create(self, attributes, label, data):
        """Explicit setup only. Never replace, unlock or run a returned prompt."""
        _, GLib, Secret = libraries()
        with self._request() as cancel:
            if self._find(attributes, cancel) is not None:
                raise Problem('keyring_ambiguous')
            collection, = self._call(self.owner, ROOT, SERVICE, 'ReadAlias',
                                     GLib.Variant('(s)', ('default',)), '(o)', cancel)
            if collection == '/':
                raise Problem('keyring_unavailable')
            self.service.ensure_session_sync(cancel)
            prefix = 'org.freedesktop.Secret.Item.'
            props = GLib.Variant('a{sv}', {prefix + 'Label': GLib.Variant('s', label),
                                            prefix + 'Attributes': GLib.Variant('a{ss}', attributes)})
            secret = Secret.Value.new(data.decode('ascii'), len(data), 'text/plain')
            args = GLib.Variant.new_tuple(props, self.service.encode_dbus_secret(secret),
                                          GLib.Variant('b', False))
            self.check()
            path, prompt = self._call(self.owner, collection, 'org.freedesktop.Secret.Collection',
                                      'CreateItem', args, '(oo)', cancel)
            if prompt != '/' or path == '/':
                raise Problem('keyring_locked')

    def close(self):
        if self.monitor and self.monitor.ident is not None:
            self.stop.set()
            self.context.wakeup()
            self.monitor.join()
        for subscription in self.subscriptions:
            self.bus.signal_unsubscribe(subscription)
        self._invalidate()
        self.key = self.service = self.bus = None
