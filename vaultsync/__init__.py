"""Shared application identity and public error vocabulary."""

APP = 'yadisk-omarchy'
ACCESS_ERRORS = frozenset(('keyring_locked', 'keyring_unavailable', 'keyring_missing',
                           'keyring_ambiguous', 'config_error', 'auth'))


class Problem(Exception):
    """Only fixed status keys are safe to publish."""
