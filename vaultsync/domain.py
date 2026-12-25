"""The baseline is the last observed common content, never a timestamp."""
from enum import Enum, auto


class Action(Enum):
    MISSING = auto()
    CREATE = auto()
    MATCH = auto()
    WAIT = auto()
    PULL = auto()
    PUSH = auto()
    CONFLICT = auto()


def decide(base, local, remote, *, first=False, opened=True):
    if remote is None:
        return Action.MISSING
    if local is None:
        if not first or base is not None:
            return Action.MISSING
        return Action.WAIT if opened else Action.CREATE
    if local == remote:
        return Action.MATCH
    if base is None:
        return Action.CONFLICT
    if local == base:
        return Action.WAIT if opened else Action.PULL
    if remote == base:
        return Action.PUSH
    return Action.CONFLICT


def after_merge(original_local, original_remote, local, remote):
    if local is None or remote is None:
        return Action.MISSING
    if local == remote:
        return Action.MATCH
    if original_remote != remote or original_local == local:
        return Action.CONFLICT
    return Action.PUSH
