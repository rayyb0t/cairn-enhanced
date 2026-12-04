"""The dispatcher's opt-in to the wrapper path, its cap, and the settings snapshot (Phase 3 spec 9.2).

The opt-in is CAIRN_DISPATCH_REPAIR_APPLY=1 in the dispatcher process's own environment at its start, and its cap
CAIRN_DISPATCH_REPAIR_MAX_SLICE_SECONDS, the largest slice the dispatcher accepts from a snapshot (60 to 7200, 900 when
unset). start_repair_side (repair/housekeeping.py) reads both once, before the housekeeping thread starts, and removes
both from os.environ, so that LocalBackend, which starts local workers with {**os.environ, **env}, never hands them on.
Until they are read the opt-in counts as off, and neither is read again: a change takes a restart. Any value of the
opt-in but exactly 1 leaves it off and logs nothing; a cap that is not a plain decimal integer in range logs
"repair deadline setting rejected" with the variable's name, never its value, and turns the opt-in off.

The snapshot is the dispatcher's copy of GET /repair/settings. With the opt-in on, the housekeeping thread fetches it
once per pass, first in the pass (refresh_snapshot); without it the step returns at once, before any request, so a
dispatcher that never opted in neither sends nor parses this answer. A failed request or a body that is not JSON keeps
the previous snapshot; a body that parses but breaks a rule clears it and marks it bad until a valid answer comes; a
valid answer that says apply mode with a slice above the cap is kept, so that every run takes the forward path, and is
never cut down to the cap. A snapshot is used only while younger than SNAPSHOT_MAX_AGE_SECONDS.

The task thread reads all of this with no I/O, under a lock that is never held across I/O (wrapper_snapshot, rule P1
of spec 9.3). Nothing here raises into the housekeeping thread or the scheduler, and no line holds a value from the
environment or a server answer other than a slice.
"""

from __future__ import annotations

import logging
import os
import re
import threading
import time
from collections.abc import MutableMapping

from cairn.dispatcher.repair.client import RepairRunsClient, SettingsAnswer, SettingsSnapshot

LOG = logging.getLogger(__name__)

APPLY_VARIABLE = "CAIRN_DISPATCH_REPAIR_APPLY"
MAX_SLICE_VARIABLE = "CAIRN_DISPATCH_REPAIR_MAX_SLICE_SECONDS"
DEFAULT_MAX_SLICE_SECONDS = 900  # the server's default slice
MIN_MAX_SLICE_SECONDS = 60  # the server's own range for the slice (spec 4.1)
MAX_MAX_SLICE_SECONDS = 7200
SNAPSHOT_MAX_AGE_SECONDS = 150  # two missed housekeeping passes and a margin
_PLAIN_INTEGER = re.compile(r"0|[1-9][0-9]*")  # ASCII digits, no sign, no leading zero, as the server reads its own

# Why a run that P1 refuses logs a line (spec 9.3); every other P1 failure logs nothing.
NO_SNAPSHOT = "no_snapshot"
BAD_SNAPSHOT = "bad_snapshot"


def _monotonic() -> float:
    """The snapshot's clock; tests replace it."""
    return time.monotonic()


class _Snapshot:
    """The last settings answer the housekeeping thread took in, and how old it is."""

    def __init__(self) -> None:
        self.lock = threading.Lock()  # never held across I/O
        self.snapshot: SettingsSnapshot | None = None
        self.received_at = 0.0
        self.bad = False
        self.last_was_apply = False  # the last valid answer this process took in said apply mode
        self.over_cap_logged_for: int | None = None  # the slice of the last over-cap answer logged

    def take(self, answer: SettingsAnswer, max_slice: int) -> None:
        """Keep a valid answer, clear the snapshot for a bad one, and keep it as it is for no answer (spec 9.2)."""
        if answer.kind == "none":
            return
        snapshot = answer.snapshot
        if answer.kind == "bad" or snapshot is None:
            with self.lock:
                self.snapshot, self.bad = None, True
            return
        over_cap = not snapshot.shadow and snapshot.slice_seconds > max_slice
        with self.lock:
            self.snapshot, self.received_at, self.bad = snapshot, _monotonic(), False
            self.last_was_apply = not snapshot.shadow
            log_over_cap = over_cap and self.over_cap_logged_for != snapshot.slice_seconds
            self.over_cap_logged_for = snapshot.slice_seconds if over_cap else None
        if log_over_cap:
            LOG.warning("repair deadline snapshot over cap slice=%ss max_slice=%ss", snapshot.slice_seconds, max_slice)

    def current(self) -> tuple[SettingsSnapshot | None, str | None]:
        """The snapshot while it is younger than SNAPSHOT_MAX_AGE_SECONDS; else None, with bad_snapshot for a bad one,
        no_snapshot when the last answer this process took in said apply mode, and no reason otherwise."""
        with self.lock:
            if self.bad:
                return None, BAD_SNAPSHOT
            if self.snapshot is not None and _monotonic() - self.received_at < SNAPSHOT_MAX_AGE_SECONDS:
                return self.snapshot, None
            return None, NO_SNAPSHOT if self.last_was_apply else None


class _Process:
    """The opt-in, its cap and the snapshot: read once per process. Tests give a fresh one with monkeypatch."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.read = False
        self.opt_in = False
        self.max_slice = DEFAULT_MAX_SLICE_SECONDS
        self.snapshot = _Snapshot()


_PROCESS = _Process()


def read_opt_in(environ: MutableMapping[str, str] | None = None) -> None:
    """Read the opt-in and its cap from the dispatcher's own environment, once per process, and remove both from it.

    Called by start_repair_side before the housekeeping thread starts. Never raises: anything unexpected leaves the
    opt-in off.
    """
    process = _PROCESS
    environment = os.environ if environ is None else environ
    with process.lock:
        if process.read:
            return
        process.read = True
        try:
            apply = environment.pop(APPLY_VARIABLE, None)
            cap = environment.pop(MAX_SLICE_VARIABLE, None)
        except Exception:
            return
        if apply != "1":
            return  # any other value, true and yes included, or none: Phase 2's path, and no line
        if cap is None:
            process.opt_in = True
            return
        max_slice = _plain_integer(cap, MIN_MAX_SLICE_SECONDS, MAX_MAX_SLICE_SECONDS)
        if max_slice is None:
            LOG.warning("repair deadline setting rejected name=%s", MAX_SLICE_VARIABLE)
            return
        process.opt_in, process.max_slice = True, max_slice


def _plain_integer(value: str, low: int, high: int) -> int | None:
    if len(value) > len(str(high)) or _PLAIN_INTEGER.fullmatch(value) is None:
        return None
    number = int(value)
    return number if low <= number <= high else None


def opt_in() -> bool:
    return _PROCESS.opt_in


def max_slice() -> int:
    return _PROCESS.max_slice


def refresh_snapshot(client: RepairRunsClient) -> None:
    """The housekeeping pass's first step: with the opt-in on, GET /repair/settings into the snapshot.

    Without the opt-in it returns at once, before any request. It catches every exception itself and logs nothing
    but the snapshot's over-cap WARNING, so a server that is down, or one from before Phase 3, adds no line.
    """
    process = _PROCESS
    if not process.opt_in:
        return
    try:
        process.snapshot.take(client.read_settings(), process.max_slice)
    except Exception:
        return


def wrapper_snapshot() -> tuple[SettingsSnapshot | None, str | None]:
    """Rule P1 of spec 9.3 for the task thread, with no I/O: the snapshot that allows the wrapper path, or None.

    It allows it only with the opt-in on, while younger than SNAPSHOT_MAX_AGE_SECONDS, when it says apply mode
    (shadow false), a slice of at most the opt-in's cap, and every extend limit at least 1. With None comes the reason
    to log, if any: bad_snapshot, or no_snapshot for a snapshot that said apply mode and has aged out; every other
    failure of P1 logs nothing.
    """
    process = _PROCESS
    if not process.opt_in:
        return None, None
    snapshot, reason = process.snapshot.current()
    if snapshot is None:
        return None, reason
    if (
        snapshot.shadow
        or snapshot.slice_seconds > process.max_slice
        or snapshot.max_extensions_per_run < 1
        or snapshot.max_extended_runs < 1
        or snapshot.max_extensions_per_intent < 1
    ):
        return None, None
    return snapshot, None
