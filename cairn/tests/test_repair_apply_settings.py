"""Repair layer, Phase 3 (apply "extend"): the start-up settings and the owner code (spec 4, 7.6, 13).

P3S2: apply mode and its limits are start-up settings, read once by the app's lifespan and never changed over HTTP.
GET /repair/settings reports them, Phase 2's ten keys first, in Phase 2's order, then four more; the limits are the
effective ones, every one 0 in shadow mode. Until the lifespan reads them every accessor answers the defaults in shadow
mode, so an app served with its lifespan off runs as Phase 2; settings a test configured are kept by the lifespan, and
repair.reset_memory() forgets them. P3S3: the owner code's three states from its two variables; a variable present
with an empty value is never read as absent; the owner's review details answer by that state (build step 4). P3S4: the
check, its two remembered sets, its busy lock, its answers and its refusal line, taken by the `def` routes of a small
test app and, from build step 4, by the review details route, whose check runs in the threadpool: a GET /projects is
answered at once while a slow check of that route is held (build step 5 puts it on the switch and create). P3S24: the
start-up lines under `cairn serve`, bare, with no value in them, the texts restored and the two failure lines of the
start's pass over the issues among them (build step 4). P3S27: the command that makes a code, each case with the user
and the container markers it sets, but the module case, which runs `python -m cairn.server.repair_owner new` with no
patch, standard output and standard error on one pipe, and is refused wherever the suite runs: exit 2, one line, no
code. Beside P3S27, an extra check of the same command line on two pipes, as the machine that runs the suite runs it.

Every owner code here is an obviously fake one, never printed, and every hash file a test writes is in its own
temporary folder, which pytest removes.
"""

from __future__ import annotations

import base64
import contextlib
import dataclasses
import hashlib
import http.client
import itertools
import json
import logging
import os
import pty
import re
import select
import shutil
import signal
import socket
import sqlite3
import stat
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import closing
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from test_repair_server import OPENS, Clock, advance, at, heartbeat, new_project
from test_repair_server_support import (
    AGENT_TOKEN,
    DISPATCHER_TOKEN,
    REPAIR_LOGGER,
    REVIEW_RULES,
    freeze_clock,
    poll,
    records,
    register,
    review,
    serve,
)

import cairn
from cairn.server import db, repair, repair_auth, repair_owner, repair_settings
from cairn.server.app import app
from cairn.server.repair_settings import RepairSettings

# Obviously fake owner codes (24 to 256 characters from 0x21-0x7E), and their hash lines with fixed salts, so that
# each line is the same in every run.
OWNER_CODE = "test-owner-code-not-a-secret-0123456789"
OTHER_CODE = "test-other-code-not-a-secret-9876543210"
OWNER_HASH_LINE = repair_owner.hash_line(OWNER_CODE, salt=b"test-salt-not-a-secret-0")
OTHER_HASH_LINE = repair_owner.hash_line(OTHER_CODE, salt=b"test-salt-not-a-secret-1")
OWNER_SALT = OWNER_HASH_LINE.split("$")[2]
OWNER_DIGEST = OWNER_HASH_LINE.split("$")[3]

APPLY = repair_settings.APPLY_VARIABLE
SLICE = repair_settings.SLICE_VARIABLE
PER_RUN = repair_settings.MAX_EXTENSIONS_PER_RUN_VARIABLE
RUNS = repair_settings.MAX_EXTENDED_RUNS_VARIABLE
PER_INTENT = repair_settings.MAX_EXTENSIONS_PER_INTENT_VARIABLE
HASH_FILE = repair_owner.HASH_FILE_VARIABLE
HASH = repair_owner.HASH_VARIABLE
OWNER_HEADER = repair_owner.OWNER_HEADER

TOKENS = {"CAIRN_REPAIR_AGENT_TOKEN": AGENT_TOKEN, "CAIRN_REPAIR_DISPATCHER_TOKEN": DISPATCHER_TOKEN}
# A start that asks for apply mode with everything it needs.
APPLY_ON = {**TOKENS, APPLY: "1", HASH: OWNER_HASH_LINE}

# GET /repair/settings as Phase 2 answers it with serve()'s settings (SV11), and the four keys Phase 3 appends.
PHASE2_SETTINGS = {
    "shadow": True,
    "slice_seconds": 600,
    "max_extensions_per_run": 0,
    "max_extended_runs": 0,
    "max_detached_per_project": 0,
    "max_detached_total": 0,
    "max_detached_seconds": 0,
    "review": REVIEW_RULES,
    "roles_configured": {"agent": True, "dispatcher": True},
    "agent_last_seen_at": None,
}
APPENDED = {
    "max_extensions_per_intent": 0,
    "apply_requested": False,
    "apply_blocked_by": None,
    "owner_code": "not_configured",
    "negative_audit": "off",
}
KEY_ORDER = [*PHASE2_SETTINGS, *APPENDED]
APPLY_LINE = (
    "repair apply mode on slice={}s max_extensions_per_run={} max_extended_runs={} max_extensions_per_intent={}"
)


@pytest.fixture(autouse=True)
def fresh_start(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Every test starts and ends as at a start: no setting, owner code or token in memory, and no repair variable in
    the environment (a test sets its own). Its temporary folder, which holds every hash file and made code of the
    test, is removed at its end.
    """
    for name in list(os.environ):
        if name.startswith(("CAIRN_REPAIR_", "CAIRN_DISPATCH_REPAIR_")):
            monkeypatch.delenv(name)
    repair.reset_memory()
    repair_auth.reset()
    yield
    repair.reset_memory()
    repair_auth.reset()
    shutil.rmtree(tmp_path, ignore_errors=True)


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    return freeze_clock(monkeypatch)


@pytest.fixture
def api(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clock: Clock) -> Iterator[TestClient]:
    """Phase 2's server fixture: both role tokens, Phase 2's settings (shadow mode, slice 600, no owner code)."""
    yield from serve(tmp_path, monkeypatch)


@contextlib.contextmanager
def started(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, environment: Mapping[str, str], name: str = "started"
) -> Iterator[TestClient]:
    """The app on a fresh database, started with its lifespan in an environment that holds `environment`."""
    for key, value in environment.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(db, "_db_path", None)
    db.configure(tmp_path / f"{name}.db")
    try:
        with TestClient(app) as client:
            yield client
    finally:
        for key in environment:
            monkeypatch.delenv(key, raising=False)
        repair.reset_memory()
        repair_auth.reset()


def start_up(environment: Mapping[str, str]) -> RepairSettings:
    """What the lifespan reads at a start, in its order, from `environment`: the tokens, the owner code, the settings."""
    repair.reset_memory()
    repair_auth.reset()
    repair_auth.load_tokens(environment)
    repair_owner.load(environment)
    repair_settings.load(environment)
    return repair_settings.current()


def report(client: TestClient) -> dict[str, Any]:
    """GET /repair/settings (open, 200), checked for spec 7.6's key order and roles_configured's two keys."""
    response = client.get("/repair/settings")
    assert response.status_code == 200, response.text
    body = response.json()
    assert list(body) == KEY_ORDER
    assert list(body["roles_configured"]) == ["agent", "dispatcher"]
    return body


def lines(caplog: pytest.LogCaptureFixture) -> list[tuple[int, str]]:
    return records(caplog, REPAIR_LOGGER)


def effective(settings: RepairSettings) -> tuple[int, int, int]:
    return (
        settings.effective_max_extensions_per_run,
        settings.effective_max_extended_runs,
        settings.effective_max_extensions_per_intent,
    )


def write(path: Path, content: str | bytes) -> Path:
    path.write_bytes(content if isinstance(content, bytes) else content.encode("utf-8"))
    return path


# --------------------------------------------------------------------------- a test app that takes the owner check

OWNER_APP = FastAPI()


@OWNER_APP.put("/switch")
def _switch(request: Request) -> dict[str, str]:
    repair_owner.require_owner(request, "projects.repair")
    return {"action": "taken"}


@OWNER_APP.post("/create")
def _create(request: Request) -> dict[str, str]:
    repair_owner.require_owner(request, "projects.create")
    return {"action": "taken"}


@OWNER_APP.get("/reviews")
def _reviews(request: Request) -> dict[str, str]:
    repair_owner.require_owner(request, "projects.reviews", configured_only=True)
    return {"action": "taken"}


ACTIONS = (("PUT", "/switch"), ("POST", "/create"), ("GET", "/reviews"))
TAKEN = (200, {"action": "taken"})


def answer(response: httpx.Response) -> tuple[int, Any]:
    return response.status_code, response.json()


def refused(status: int, detail: str) -> tuple[int, Any]:
    return status, {"detail": detail}


class Monotonic:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


_UNSEEN = itertools.count()


def unseen_code() -> str:
    """A wrong code that follows the code rule and that no check has seen, so it costs a slow check."""
    return f"unseen-wrong-code-{next(_UNSEEN):06d}-not-a-secret"


@contextlib.contextmanager
def slow_check_running(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """A slow check of an unseen wrong code, in progress in another thread until the block ends."""
    entered, release = threading.Event(), threading.Event()
    real = repair_owner._pbkdf2_hmac
    results: list[str] = []

    def held(name: str, password: bytes, salt: bytes, iterations: int) -> bytes:
        entered.set()
        assert release.wait(30)
        return real(name, password, salt, iterations)

    with monkeypatch.context() as patch:
        patch.setattr(repair_owner, "_pbkdf2_hmac", held)
        code = unseen_code()
        thread = threading.Thread(target=lambda: results.append(repair_owner.check(code)))
        thread.start()
        try:
            assert entered.wait(30)
            yield
        finally:
            release.set()
            thread.join(30)
    assert results == ["wrong"]


def counting_pbkdf2(monkeypatch: pytest.MonkeyPatch) -> list[bytes]:
    """Count the slow checks: the passwords that reached PBKDF2."""
    real = repair_owner._pbkdf2_hmac
    calls: list[bytes] = []

    def counted(name: str, password: bytes, salt: bytes, iterations: int) -> bytes:
        calls.append(password)
        return real(name, password, salt, iterations)

    monkeypatch.setattr(repair_owner, "_pbkdf2_hmac", counted)
    return calls


# --------------------------------------------------------------------------- P3S2: the start-up settings (spec 4.1)


def _defaults(caplog: pytest.LogCaptureFixture) -> None:
    # Before any read: the defaults, in shadow mode.
    settings = repair_settings.current()
    assert settings == RepairSettings()
    assert (settings.shadow, settings.slice_seconds, settings.apply_requested, settings.apply_blocked_by) == (
        True,
        900,
        False,
        None,
    )
    assert (settings.max_extensions_per_run, settings.max_extended_runs, settings.max_extensions_per_intent) == (
        1,
        2,
        1,
    )
    assert effective(settings) == (0, 0, 0)
    assert repair.SLICE_SECONDS == repair_settings.DEFAULT_SLICE_SECONDS == 900
    # A start with no variable: the same, and no line.
    caplog.set_level(logging.DEBUG, logger=REPAIR_LOGGER)
    assert start_up({}) == RepairSettings()
    assert lines(caplog) == []
    # In apply mode the defaults are the limits in force: slice 900, 1, 2, 1.
    settings = start_up(APPLY_ON)
    assert (settings.shadow, settings.slice_seconds, effective(settings)) == (False, 900, (1, 2, 1))
    assert lines(caplog) == [(logging.INFO, APPLY_LINE.format(900, 1, 2, 1))]


SETTING_VALUES: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    # variable: (accepted values, rejected values)
    SLICE: (
        ("60", "61", "600", "900", "1200", "7199", "7200"),
        (
            *("59", "7201", "0", "0900", "00", "+900", "-900", " 900", "900 ", "900\n", "9e2", "900.0", "9_00"),
            *("0x384", "\u0669\u0660\u0660", "", " ", "nine hundred", "9" * 5000, "\udcff"),
        ),
    ),
    PER_RUN: (("0", "1"), ("2", "01", "00", "-0", "+1", "1 ", "true", "", "\u0661", "1.0")),
    RUNS: (("0", "1", "2", "16"), ("17", "016", "02", "-1", "1.0", "1_6", "", "\u0662", "16\n")),
    PER_INTENT: (("0", "1", "3", "16"), ("17", "010", "01", "-1", "+1", "", "1_0", "\u0661", "0x1")),
}
FIELDS = {name: field for name, field, *_rest in repair_settings.INTEGER_SETTINGS}
DEFAULTS = {name: default for name, *_rest, default in repair_settings.INTEGER_SETTINGS}


def _values(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG, logger=REPAIR_LOGGER)
    for name, (accepted, rejected) in SETTING_VALUES.items():
        for value in accepted:
            caplog.clear()
            settings = start_up({**APPLY_ON, name: value})
            assert getattr(settings, FIELDS[name]) == int(value), (name, value)
            assert settings.apply_mode, (name, value)
            expected = {**DEFAULTS, name: int(value)}
            assert lines(caplog) == [
                (
                    logging.INFO,
                    APPLY_LINE.format(expected[SLICE], expected[PER_RUN], expected[RUNS], expected[PER_INTENT]),
                )
            ], (name, value)
        for value in rejected:
            caplog.clear()
            settings = start_up({**APPLY_ON, name: value})
            # The default is kept and apply mode is blocked; the line names the variable, never the value.
            assert getattr(settings, FIELDS[name]) == DEFAULTS[name], (name, value)
            assert (settings.shadow, settings.apply_blocked_by, effective(settings)) == (
                True,
                "bad_setting",
                (0, 0, 0),
            ), (name, value)
            assert lines(caplog) == [
                (logging.WARNING, f"repair setting rejected name={name}"),
                (logging.WARNING, "repair apply mode not started reason=bad_setting"),
            ], (name, value)
            rejection = next(record for record in caplog.records if record.getMessage().startswith("repair setting"))
            assert rejection.args == (name,), (name, value)

    # Two rejected values: one line each, in the table's order, and one refusal of apply mode.
    caplog.clear()
    settings = start_up({**APPLY_ON, RUNS: "99", SLICE: "x"})
    assert (settings.slice_seconds, settings.max_extended_runs) == (900, 2)
    assert lines(caplog) == [
        (logging.WARNING, f"repair setting rejected name={SLICE}"),
        (logging.WARNING, f"repair setting rejected name={RUNS}"),
        (logging.WARNING, "repair apply mode not started reason=bad_setting"),
    ]
    # Rejected without apply mode requested: the line, and nothing blocked.
    caplog.clear()
    settings = start_up({SLICE: "x"})
    assert (settings.apply_requested, settings.apply_blocked_by, settings.shadow) == (False, None, True)
    assert lines(caplog) == [(logging.WARNING, f"repair setting rejected name={SLICE}")]

    # CAIRN_REPAIR_APPLY: exactly "1" requests apply mode; any other value is shadow mode, and no line (spec 14.3
    # turns apply mode off in Compose with "0"), even with the tokens and the code ready.
    for value in ("0", "", " ", "true", "TRUE", "yes", "on", "01", " 1", "1 ", "1\n", "2", "-1", "\u0661"):
        caplog.clear()
        settings = start_up({**APPLY_ON, APPLY: value})
        assert settings == RepairSettings(), value
        assert repair_owner.state() == "ready", value
        assert lines(caplog) == [], value
    caplog.clear()
    assert start_up({**APPLY_ON, APPLY: "1"}).apply_mode


def _blocked(caplog: pytest.LogCaptureFixture) -> None:
    # Each reason in spec 4.1's order: a rejected setting, then the tokens, then the owner code.
    unusable = {APPLY: "1", HASH: "not-a-hash-line"}
    cases: list[tuple[Mapping[str, str], str | None]] = [
        ({APPLY: "1", SLICE: "x"}, "bad_setting"),
        ({APPLY: "1", SLICE: "x", **TOKENS, HASH: OWNER_HASH_LINE}, "bad_setting"),
        ({APPLY: "1"}, "tokens_not_configured"),
        ({APPLY: "1", HASH: OWNER_HASH_LINE}, "tokens_not_configured"),
        ({APPLY: "1", HASH: OWNER_HASH_LINE, "CAIRN_REPAIR_AGENT_TOKEN": AGENT_TOKEN}, "tokens_not_configured"),
        (
            {APPLY: "1", HASH: OWNER_HASH_LINE, "CAIRN_REPAIR_DISPATCHER_TOKEN": DISPATCHER_TOKEN},
            "tokens_not_configured",
        ),
        ({**unusable, "CAIRN_REPAIR_AGENT_TOKEN": AGENT_TOKEN}, "tokens_not_configured"),
        ({APPLY: "1", **TOKENS}, "owner_code_not_configured"),
        ({**unusable, **TOKENS}, "owner_code_unusable"),
        ({APPLY: "1", **TOKENS, HASH: ""}, "owner_code_unusable"),
        (APPLY_ON, None),
    ]
    caplog.set_level(logging.DEBUG, logger=REPAIR_LOGGER)
    for environment, reason in cases:
        caplog.clear()
        settings = start_up(environment)
        assert (settings.apply_requested, settings.apply_blocked_by) == (True, reason), environment
        assert settings.shadow is (reason is not None), environment
        apply_lines = [line for line in lines(caplog) if line[1].startswith("repair apply mode")]
        if reason is None:
            assert apply_lines == [(logging.INFO, APPLY_LINE.format(900, 1, 2, 1))], environment
        else:
            assert effective(settings) == (0, 0, 0), environment
            assert apply_lines == [(logging.WARNING, f"repair apply mode not started reason={reason}")], environment
    # The test setter applies the same checks, with the tokens configured at the time (P3M28: never apply mode
    # without an owner code).
    repair_auth.configure_tokens(AGENT_TOKEN, DISPATCHER_TOKEN)
    repair_settings.configure(apply=True)
    assert repair_settings.current().apply_blocked_by == "owner_code_not_configured"
    repair_settings.configure(apply=True, owner_code_hash="")
    assert repair_settings.current().apply_blocked_by == "owner_code_unusable"
    repair_settings.configure(apply=True, slice_seconds=7201, owner_code_hash=OWNER_HASH_LINE)
    assert (repair_settings.current().apply_blocked_by, repair_settings.current().slice_seconds) == ("bad_setting", 900)
    repair_auth.configure_tokens(None, DISPATCHER_TOKEN)
    repair_settings.configure(apply=True, owner_code_hash=OWNER_HASH_LINE)
    assert repair_settings.current().apply_blocked_by == "tokens_not_configured"
    repair_auth.configure_tokens(AGENT_TOKEN, DISPATCHER_TOKEN)
    repair_settings.configure(apply=True, owner_code_hash=OWNER_HASH_LINE)
    assert repair_settings.current().apply_mode


def _report(api: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Phase 2's state, as serve() configures it: Phase 2's answer and the four appended keys.
    assert report(api) == {**PHASE2_SETTINGS, **APPENDED}
    assert (poll(api)["shadow"], poll(api)["slice_seconds"]) == (True, 600)
    seen = {"agent_last_seen_at": at(0)}  # the agent's last poll, on the frozen clock, from here on
    cases: list[tuple[dict[str, Any], dict[str, Any]]] = [
        # Apply mode with the defaults.
        (
            {"apply": True, "owner_code_hash": OWNER_HASH_LINE},
            {"shadow": False, "slice_seconds": 900, "max_extensions_per_run": 1, "max_extended_runs": 2}
            | {"max_extensions_per_intent": 1, "apply_requested": True, "owner_code": "ready"},
        ),
        # Apply mode with other limits.
        (
            {"apply": True, "slice_seconds": 1200, "max_extensions_per_run": 0, "max_extended_runs": 16}
            | {"max_extensions_per_intent": 3, "owner_code_hash": OWNER_HASH_LINE},
            {"shadow": False, "slice_seconds": 1200, "max_extensions_per_run": 0, "max_extended_runs": 16}
            | {"max_extensions_per_intent": 3, "apply_requested": True, "owner_code": "ready"},
        ),
        # Shadow mode with an owner code and limits: the slice as configured, every limit 0.
        (
            {"slice_seconds": 1200, "max_extended_runs": 16, "owner_code_hash": OWNER_HASH_LINE},
            {"slice_seconds": 1200, "owner_code": "ready"},
        ),
        # Requested, blocked, with the owner code in each of its states.
        (
            {"apply": True},
            {"slice_seconds": 900, "apply_requested": True, "apply_blocked_by": "owner_code_not_configured"},
        ),
        (
            {"apply": True, "owner_code_hash": "not-a-hash-line"},
            {"slice_seconds": 900, "apply_requested": True}
            | {"apply_blocked_by": "owner_code_unusable", "owner_code": "unusable"},
        ),
    ]
    for configured, changes in cases:
        repair_settings.configure(**configured)
        expected = {**PHASE2_SETTINGS, **APPENDED, **seen, **changes}
        assert report(api) == expected, configured
        listing = poll(api)
        assert (listing["shadow"], listing["slice_seconds"]) == (expected["shadow"], expected["slice_seconds"])
    # Tokens not configured: roles_configured says so, with its two keys only.
    repair_auth.configure_tokens(AGENT_TOKEN, None)
    repair_settings.configure(apply=True, owner_code_hash=OWNER_HASH_LINE)
    assert report(api) == {
        **PHASE2_SETTINGS,
        **APPENDED,
        **seen,
        "slice_seconds": 900,
        "roles_configured": {"agent": True, "dispatcher": False},
        "apply_requested": True,
        "apply_blocked_by": "tokens_not_configured",
        "owner_code": "ready",
    }
    # No PUT and no other method, in apply mode too: FastAPI's 405, and nothing changes.
    repair_auth.configure_tokens(AGENT_TOKEN, DISPATCHER_TOKEN)
    repair_settings.configure(apply=True, owner_code_hash=OWNER_HASH_LINE)
    before = report(api)
    assert before["shadow"] is False
    for method in ("PUT", "POST", "PATCH", "DELETE"):
        response = api.request(method, "/repair/settings", json={"shadow": True, "slice_seconds": 60, "owner_code": ""})
        assert (response.status_code, response.json()) == (405, {"detail": "Method Not Allowed"}), method
    assert report(api) == before

    # A server started with no new variable answers as Phase 2, apart from the slice and the appended keys.
    repair.reset_memory()  # as a restart forgets them
    repair_auth.reset()
    with started(tmp_path, monkeypatch, TOKENS, name="no-new-variable") as client:
        body = report(client)
        assert body == {**PHASE2_SETTINGS, **APPENDED, "slice_seconds": 900}
        assert list(body)[: len(PHASE2_SETTINGS)] == list(PHASE2_SETTINGS)


def _lifespan_off(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Whatever the environment holds, nothing is read while the lifespan is off: the defaults, as Phase 2.
    for name, value in {**APPLY_ON, SLICE: "1200"}.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(db, "_db_path", None)
    db.configure(tmp_path / "lifespan-off.db")
    repair_auth.configure_tokens(AGENT_TOKEN, DISPATCHER_TOKEN)  # as the two Phase 2 tests that serve it so do
    client = TestClient(app)  # used without `with`, its lifespan never runs, as under uvicorn's lifespan="off"
    try:
        project_id = new_project(client)  # Repair on: 201
        assert client.get(f"/projects/{project_id}").json()["project"]["repair_enabled"] is True
        assert report(client) == {**PHASE2_SETTINGS, **APPENDED, "slice_seconds": 900}
        assert (poll(client)["shadow"], poll(client)["slice_seconds"]) == (True, 900)
    finally:
        client.close()
    assert repair_settings.current() == RepairSettings()
    assert repair_owner.state() == "not_configured"


def _configured_kept(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG, logger=REPAIR_LOGGER)
    # The environment asks for the opposite of what the test configured; its malformed values, if they were read,
    # would each log a line.
    environment = {
        **TOKENS,
        APPLY: "0",
        SLICE: "slice-canary",
        HASH: "hash-canary-not-a-line",
        HASH_FILE: str(tmp_path / "missing.hash"),
    }
    repair_auth.configure_tokens(AGENT_TOKEN, DISPATCHER_TOKEN)
    repair_settings.configure(apply=True, slice_seconds=1200, owner_code_hash=OWNER_HASH_LINE)
    caplog.clear()
    with started(tmp_path, monkeypatch, environment, name="kept-apply") as client:
        assert report(client) == {
            **PHASE2_SETTINGS,
            **APPENDED,
            "shadow": False,
            "slice_seconds": 1200,
            "max_extensions_per_run": 1,
            "max_extended_runs": 2,
            "max_extensions_per_intent": 1,
            "apply_requested": True,
            "owner_code": "ready",
        }
    # No read logged a line; the only line is the start's pass over the issue texts with an owner code configured,
    # which found none to hide (spec 8.2, build step 4).
    assert lines(caplog) == [(logging.INFO, "repair issue texts hidden count=0")]
    caplog.clear()
    # And the other way round: Phase 2's settings, configured as serve() does, are kept against an environment that
    # asks for apply mode with everything it needs.
    repair_auth.configure_tokens(AGENT_TOKEN, DISPATCHER_TOKEN)
    repair_settings.configure(slice_seconds=600)
    with started(tmp_path, monkeypatch, {**APPLY_ON, SLICE: "1200"}, name="kept-shadow") as client:
        assert report(client) == {**PHASE2_SETTINGS, **APPENDED}
    assert lines(caplog) == []


def _reset_memory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repair_auth.configure_tokens(AGENT_TOKEN, DISPATCHER_TOKEN)
    repair_settings.configure(apply=True, slice_seconds=1200, owner_code_hash=OWNER_HASH_LINE)
    assert repair_settings.current().apply_mode and repair_owner.state() == "ready"
    repair.reset_memory()
    # Forgotten, as at a restart: what one test configured never reaches the next.
    assert repair_settings.current() == RepairSettings()
    assert repair_owner.state() == "not_configured"
    # The next lifespan reads the environment.
    repair_auth.reset()
    with started(tmp_path, monkeypatch, {**TOKENS, APPLY: "1", SLICE: "660", HASH: OTHER_HASH_LINE}) as client:
        body = report(client)
        assert (body["shadow"], body["slice_seconds"], body["owner_code"]) == (False, 660, "ready")
        assert (repair_owner.check(OTHER_CODE), repair_owner.check(OWNER_CODE)) == ("ok", "wrong")


def _put_settings(api: TestClient) -> None:
    # SV10's check in both modes: PUT /settings with repair keys answers as Phase 2 and changes no repair setting.
    for configured in ({"slice_seconds": 600}, {"apply": True, "owner_code_hash": OWNER_HASH_LINE}):
        repair_settings.configure(**configured)
        before = (report(api), repair_settings.current(), repair_owner.state())
        for extra in (
            {"shadow": False, "slice_seconds": 900, "repair": {}},
            {"shadow": not before[0]["shadow"], "slice_seconds": 60, "repair": {"apply": True, "owner_code": ""}},
            {
                "apply_requested": True,
                "max_extended_runs": 16,
                "owner_code": "not_configured",
                "max_extensions_per_intent": 9,
            },
        ):
            response = api.put("/settings", json={"intent_timeout": 30, "reason_timeout": 45, **extra})
            assert (response.status_code, response.content) == (200, b'{"intent_timeout":30,"reason_timeout":45}')
            assert (report(api), repair_settings.current(), repair_owner.state()) == before, configured


# P3S2
@pytest.mark.parametrize(
    "part",
    ["defaults", "values", "blocked", "report", "lifespan_off", "configured_kept", "reset_memory", "put_settings"],
)
def test_start_up_settings(
    part: str,
    request: pytest.FixtureRequest,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    if part == "defaults":
        _defaults(caplog)
    elif part == "values":
        _values(caplog)
    elif part == "blocked":
        _blocked(caplog)
    elif part == "report":
        _report(request.getfixturevalue("api"), tmp_path, monkeypatch)
    elif part == "lifespan_off":
        _lifespan_off(tmp_path, monkeypatch)
    elif part == "configured_kept":
        _configured_kept(tmp_path, monkeypatch, caplog)
    elif part == "reset_memory":
        _reset_memory(tmp_path, monkeypatch)
    else:
        _put_settings(request.getfixturevalue("api"))


# --------------------------------------------------------------------------- P3S3: the owner code's states (spec 4.2)


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def hash_line(
    iterations: str = "600000",
    salt: str = _b64(b"s" * 16),
    digest: str = _b64(b"h" * 32),
    scheme: str = "pbkdf2_sha256",
) -> str:
    """A hash line from its parts, for the parser: its hash need not be any code's."""
    return "$".join((scheme, iterations, salt, digest))


def read_owner(environment: Mapping[str, str]) -> str:
    """A fresh startup read of the owner code from `environment`; its state."""
    repair_owner.reset()
    repair_owner.load(environment)
    return repair_owner.state()


def _states(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    good = write(tmp_path / "owner-code.hash", OWNER_HASH_LINE + "\n")
    other = write(tmp_path / "other-code.hash", OTHER_HASH_LINE + "\n")
    missing = str(tmp_path / "missing.hash")
    cases: list[tuple[dict[str, str], str, str | None, str | None]] = [
        # (environment, state, the rejected line's reason, the code that passes)
        ({}, "not_configured", None, None),
        ({HASH_FILE: str(good)}, "ready", None, OWNER_CODE),
        ({HASH: OWNER_HASH_LINE}, "ready", None, OWNER_CODE),
        ({HASH: f" \t{OWNER_HASH_LINE}\r\n"}, "ready", None, OWNER_CODE),
        # The file wins whenever its variable is present, and the value is then not parsed.
        ({HASH_FILE: str(good), HASH: "hash-canary-not-a-line"}, "ready", None, OWNER_CODE),
        ({HASH_FILE: str(good), HASH: OTHER_HASH_LINE}, "ready", None, OWNER_CODE),
        ({HASH_FILE: str(other), HASH: OWNER_HASH_LINE}, "ready", None, OTHER_CODE),
        # Present with an empty or ASCII-whitespace-only value, either one, whatever the other holds: unusable, never
        # absent (P3M63).
        ({HASH_FILE: ""}, "unusable", "empty", None),
        ({HASH: ""}, "unusable", "empty", None),
        ({HASH_FILE: "", HASH: OWNER_HASH_LINE}, "unusable", "empty", None),
        ({HASH: "", HASH_FILE: str(good)}, "unusable", "empty", None),
        ({HASH: " \t\n", HASH_FILE: str(good)}, "unusable", "empty", None),
        ({HASH: "\x0b\x0c\r"}, "unusable", "empty", None),
        ({HASH_FILE: " \n"}, "unusable", "empty", None),
        ({HASH_FILE: " ", HASH: " "}, "unusable", "empty", None),
        # A file that cannot be read, also beside a good value.
        ({HASH_FILE: missing}, "unusable", "file_unreadable", None),
        ({HASH_FILE: missing, HASH: OWNER_HASH_LINE}, "unusable", "file_unreadable", None),
        # Non-ASCII whitespace is no whitespace here.
        ({HASH: "\u00a0"}, "unusable", "malformed", None),
        ({HASH: "\u00a0" + OWNER_HASH_LINE}, "unusable", "malformed", None),
    ]
    caplog.set_level(logging.DEBUG, logger=REPAIR_LOGGER)
    client = TestClient(OWNER_APP)
    for environment, expected, reason, code in cases:
        caplog.clear()
        assert read_owner(environment) == expected, environment
        assert lines(caplog) == (
            [] if reason is None else [(logging.WARNING, f"repair owner code rejected reason={reason}")]
        )
        if expected == "ready":
            wrong = OTHER_CODE if code == OWNER_CODE else OWNER_CODE
            assert (repair_owner.check(code), repair_owner.check(wrong)) == ("ok", "wrong"), environment
        if expected == "unusable":
            # Every protected action answers 503, whatever the request carries (the routes come with steps 4, 5).
            for method, path in ACTIONS:
                for headers in ({}, {OWNER_HEADER: OWNER_CODE}):
                    response = client.request(method, path, headers=headers)
                    assert answer(response) == refused(503, repair_owner.CODE_UNUSABLE), environment
        # Apply mode, requested with both tokens, is refused for the code's state, and nothing else.
        blocked = {"not_configured": "owner_code_not_configured", "unusable": "owner_code_unusable"}.get(expected)
        assert start_up({**TOKENS, APPLY: "1", **environment}).apply_blocked_by == blocked, environment


MALFORMED_LINES = {
    "iterations below the range": hash_line(iterations="599999"),
    "iterations above the range": hash_line(iterations="10000001"),
    "iterations with a leading zero": hash_line(iterations="0600000"),
    "iterations with a sign": hash_line(iterations="+600000"),
    "iterations with an underscore": hash_line(iterations="600_000"),
    "iterations in other digits": hash_line(iterations="\u0666\u0660\u0660\u0660\u0660\u0660"),
    "iterations missing": hash_line(iterations=""),
    "salt not base64": hash_line(salt="c2FsdC1ub3QtYmFzZTY0!!=="),
    "salt in the URL alphabet": hash_line(salt=base64.urlsafe_b64encode(b"\xfb\xff" * 8).decode("ascii")),
    "salt unpadded": hash_line(salt=_b64(b"s" * 16).rstrip("=")),
    "salt not canonical": hash_line(salt=_b64(b"s" * 16)[:-3] + "z=="),
    "salt short": hash_line(salt=_b64(b"s" * 15)),
    "salt long": hash_line(salt=_b64(b"s" * 65)),
    "hash short": hash_line(digest=_b64(b"h" * 31)),
    "hash long": hash_line(digest=_b64(b"h" * 33)),
    "hash unpadded": hash_line(digest=_b64(b"h" * 32).rstrip("=")),
    "over 256 characters": hash_line(iterations="1" * 220),
    "another scheme": hash_line(scheme="pbkdf2_sha1"),
    "the scheme in capitals": hash_line(scheme="PBKDF2_SHA256"),
    "an extra field": OWNER_HASH_LINE + "$x",
    "a missing field": "$".join(OWNER_HASH_LINE.split("$")[:3]),
    "a space inside": OWNER_HASH_LINE.replace("$", " $", 1),
    "empty fields": "pbkdf2_sha256$$$",
    "the code merged in, as a client's 2>&1 leaves it": f"{OWNER_CODE}\n{repair_owner.ADVICE}\n{OWNER_HASH_LINE}",
}


def _malformed(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG, logger=REPAIR_LOGGER)
    malformed = [(logging.WARNING, "repair owner code rejected reason=malformed")]
    unreadable = [(logging.WARNING, "repair owner code rejected reason=file_unreadable")]
    assert len(MALFORMED_LINES["over 256 characters"]) > repair_owner.MAX_HASH_LINE_CHARS
    for index, (label, line) in enumerate(MALFORMED_LINES.items()):
        for environment in ({HASH: line}, {HASH_FILE: str(write(tmp_path / f"malformed-{index}.hash", line + "\n"))}):
            caplog.clear()
            assert read_owner(environment) == "unusable", label
            assert lines(caplog) == malformed, label
    # The rule's edges are accepted.
    for line in (
        hash_line(iterations="600000"),
        hash_line(iterations="10000000"),
        hash_line(salt=_b64(b"s" * 16)),
        hash_line(salt=_b64(b"s" * 64)),
    ):
        assert read_owner({HASH: line}) == "ready", line
    # Files read as Phase 2 reads token files: a regular file of at most 64 KiB, never waiting on a FIFO.
    fifo = tmp_path / "owner-code.fifo"
    os.mkfifo(fifo)
    padded = (OWNER_HASH_LINE + "\n").encode("ascii")
    files: list[tuple[str, Path, list[tuple[int, str]]]] = [
        ("a FIFO", fifo, unreadable),
        ("a folder", tmp_path, unreadable),
        ("over 64 KiB", write(tmp_path / "large.hash", padded + b" " * (65537 - len(padded))), unreadable),
        ("empty", write(tmp_path / "empty.hash", b""), malformed),
        ("not UTF-8", write(tmp_path / "bytes.hash", b"pbkdf2_sha256$\xff\xfe\n"), malformed),
        ("64 KiB exactly", write(tmp_path / "full.hash", padded + b" " * (65536 - len(padded))), []),
    ]
    for label, path, expected in files:
        caplog.clear()
        started_at = time.monotonic()
        assert read_owner({HASH_FILE: str(path)}) == ("ready" if not expected else "unusable"), label
        assert time.monotonic() - started_at < 5, label
        assert lines(caplog) == expected, label


def _owner_report(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # owner_code in each of its three states; roles_configured keeps exactly Phase 2's two keys and never changes.
    for index, (environment, state) in enumerate(
        (({}, "not_configured"), ({HASH: "not-a-hash-line"}, "unusable"), ({HASH: OWNER_HASH_LINE}, "ready"))
    ):
        with started(tmp_path, monkeypatch, {**TOKENS, **environment}, name=f"owner-{index}") as client:
            body = report(client)
            assert body["owner_code"] == state
            assert body["roles_configured"] == {"agent": True, "dispatcher": True}


def _owner_lifespan_off(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Before any read the code is not configured, whatever the environment holds: the switch answers as in Phase 2.
    monkeypatch.setenv(HASH, OWNER_HASH_LINE)
    monkeypatch.setattr(db, "_db_path", None)
    db.configure(tmp_path / "owner-lifespan-off.db")
    client = TestClient(app)  # its lifespan never runs
    try:
        project_id = new_project(client)
        assert repair_owner.state() == "not_configured"
        for enabled in (False, True, False):
            response = client.put(f"/projects/{project_id}/repair", json={"enabled": enabled})
            assert response.status_code == 200, response.text
            assert response.json()["repair_enabled"] is enabled
    finally:
        client.close()
    # And an action that takes the check is open, as in Phase 2; the details answer that there is no code.
    actions = TestClient(OWNER_APP)
    for method, path in ACTIONS[:2]:
        assert answer(actions.request(method, path)) == TAKEN
    assert answer(actions.get("/reviews")) == refused(503, repair_owner.CODE_NOT_CONFIGURED)


def _owner_reset_memory(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG, logger=REPAIR_LOGGER)
    calls = counting_pbkdf2(monkeypatch)
    monkeypatch.setattr(repair_owner, "_monotonic", Monotonic())
    repair_owner.configure(OWNER_HASH_LINE)
    client = TestClient(OWNER_APP)
    assert repair_owner.check(OWNER_CODE) == "ok"
    assert answer(client.put("/switch", headers={OWNER_HEADER: OTHER_CODE})) == refused(
        401, repair_owner.CODE_NOT_ACCEPTED
    )
    assert answer(client.put("/switch", headers={OWNER_HEADER: OTHER_CODE})) == refused(
        401, repair_owner.CODE_NOT_ACCEPTED
    )
    assert len(calls) == 2  # each code checked slowly once, then remembered
    assert lines(caplog) == [
        (logging.WARNING, "repair owner code refused endpoint=projects.repair reason=wrong count=1 client=-")
    ]
    memory = repair_owner._STATE
    assert (memory.passed is not None, len(memory.wrong), memory.refusals, memory.refusal_logged_at) == (
        True,
        1,
        1,
        1000.0,
    )
    repair.reset_memory()
    # The state and the check's memory are forgotten: the remembered codes, the refusal line's count and time.
    assert repair_owner.state() == "not_configured"
    assert (memory.passed, len(memory.wrong), memory.refusals, memory.refusal_logged_at) == (None, 0, 0, None)
    assert repair_owner.check(OWNER_CODE) == "wrong"  # no code is configured: nothing passes
    repair_owner.configure(OWNER_HASH_LINE)
    caplog.clear()
    assert (repair_owner.check(OWNER_CODE), repair_owner.check(OTHER_CODE)) == ("ok", "wrong")
    assert len(calls) == 4
    assert answer(client.put("/switch", headers={OWNER_HEADER: OTHER_CODE})) == refused(
        401, repair_owner.CODE_NOT_ACCEPTED
    )
    assert lines(caplog) == [
        (logging.WARNING, "repair owner code refused endpoint=projects.repair reason=wrong count=1 client=-")
    ]


def plain_project(client: TestClient) -> str:
    """A project created without Repair, which no owner code protects (spec 4.4): the details route serves any one."""
    response = client.post("/projects", json={"title": "t", "origin": "start", "goal": "finish"})
    assert response.status_code == 201, response.text
    return response.json()["project"]["id"]


def details_path(project_id: str) -> str:
    return f"/projects/{project_id}/repair/reviews"


def _details_states(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # The owner's review details (build step 4) answer by the owner code's state, as the server's start read it: 503
    # without a code, as they exist only with one; 503 for an unusable code in each of its forms, a variable present
    # with an empty value of either kind beside a good one among them (P3M63); with a ready code, the reviews with it
    # and 401 without it.
    good = write(tmp_path / "owner-code.hash", OWNER_HASH_LINE + "\n")
    not_configured = refused(503, repair_owner.CODE_NOT_CONFIGURED)
    unusable = refused(503, repair_owner.CODE_UNUSABLE)
    cases: list[tuple[dict[str, str], str, tuple[int, Any], tuple[int, Any]]] = [
        # (environment, state, the answer without the code, with it)
        ({}, "not_configured", not_configured, not_configured),
        ({HASH_FILE: ""}, "unusable", unusable, unusable),
        ({HASH: ""}, "unusable", unusable, unusable),
        ({HASH_FILE: "", HASH: OWNER_HASH_LINE}, "unusable", unusable, unusable),
        ({HASH: " \t", HASH_FILE: str(good)}, "unusable", unusable, unusable),
        ({HASH_FILE: str(tmp_path / "missing.hash")}, "unusable", unusable, unusable),
        ({HASH: "not-a-hash-line"}, "unusable", unusable, unusable),
        ({HASH_FILE: str(good)}, "ready", refused(401, repair_owner.CODE_REQUIRED), (200, {"reviews": []})),
        ({HASH: OWNER_HASH_LINE}, "ready", refused(401, repair_owner.CODE_REQUIRED), (200, {"reviews": []})),
    ]
    for index, (environment, state, without, with_code) in enumerate(cases):
        with started(tmp_path, monkeypatch, {**TOKENS, APPLY: "1", **environment}, name=f"details-{index}") as client:
            assert repair_owner.state() == state, environment
            blocked = {"not_configured": "owner_code_not_configured", "unusable": "owner_code_unusable"}.get(state)
            assert repair_settings.current().apply_blocked_by == blocked, environment
            path = details_path(plain_project(client))
            assert answer(client.get(path)) == without, environment
            assert answer(client.get(path, headers={OWNER_HEADER: OWNER_CODE})) == with_code, environment
            if state == "ready":
                # repair.reset_memory() forgets the state, as a restart does: no code until the next read.
                repair.reset_memory()
                assert answer(client.get(path, headers={OWNER_HEADER: OWNER_CODE})) == not_configured

    # Before any read (the lifespan off), whatever the environment holds, the code is not configured.
    monkeypatch.setenv(HASH, OWNER_HASH_LINE)
    monkeypatch.setattr(db, "_db_path", None)
    db.configure(tmp_path / "details-lifespan-off.db")
    client = TestClient(app)  # its lifespan never runs
    try:
        path = details_path(plain_project(client))
        assert answer(client.get(path, headers={OWNER_HEADER: OWNER_CODE})) == not_configured
    finally:
        client.close()


def _switch_create_states(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # The Repair switch (both directions) and create-with-Repair answer by the owner code's state, as the server read
    # it at its start (spec 4.4, 7.7, 7.8; build step 5): open in Phase 2 with no code; 503 while unusable, a variable
    # present with an empty value of either kind beside a good one among them (P3M63); with a ready code, 401 without
    # it and Phase 2's success with it. A create without repair_enabled, or with false, is open in every state (its
    # SQL is today's, checked by P3S5's authorizer trace).
    good = write(tmp_path / "owner-code.hash", OWNER_HASH_LINE + "\n")
    unusable = refused(503, repair_owner.CODE_UNUSABLE)
    required = refused(401, repair_owner.CODE_REQUIRED)
    repair_body = {"title": "t", "origin": "start", "goal": "finish", "repair_enabled": True}
    plain_bodies = (
        {"title": "t", "origin": "start", "goal": "finish"},
        {"title": "t", "origin": "start", "goal": "finish", "repair_enabled": False},
    )
    cases: list[tuple[dict[str, str], str]] = [
        ({}, "not_configured"),
        ({HASH_FILE: ""}, "unusable"),
        ({HASH: ""}, "unusable"),
        ({HASH_FILE: "", HASH: OWNER_HASH_LINE}, "unusable"),
        ({HASH: " \t", HASH_FILE: str(good)}, "unusable"),
        ({HASH_FILE: str(tmp_path / "missing.hash")}, "unusable"),
        ({HASH: "not-a-hash-line"}, "unusable"),
        ({HASH_FILE: str(good)}, "ready"),
        ({HASH: OWNER_HASH_LINE}, "ready"),
    ]
    for index, (environment, expected_state) in enumerate(cases):
        with started(tmp_path, monkeypatch, {**TOKENS, APPLY: "1", **environment}, name=f"sc-{index}") as client:
            assert repair_owner.state() == expected_state, environment
            if expected_state == "unusable":
                assert repair_settings.current().apply_blocked_by == "owner_code_unusable", environment
            switch = f"/projects/{plain_project(client)}/repair"
            if expected_state == "not_configured":
                for enabled in (True, False):  # open, as in Phase 2: no code, either direction
                    response = client.put(switch, json={"enabled": enabled})
                    assert (response.status_code, response.json()["repair_enabled"]) == (200, enabled), environment
                assert client.post("/projects", json=repair_body).status_code == 201, environment
            elif expected_state == "unusable":
                for headers in ({}, {OWNER_HEADER: OWNER_CODE}):  # 503, whatever the request carries
                    assert answer(client.put(switch, json={"enabled": False}, headers=headers)) == unusable, environment
                    assert answer(client.post("/projects", json=repair_body, headers=headers)) == unusable, environment
            else:  # ready: 401 without the code, Phase 2's success with it
                for enabled in (True, False):
                    assert answer(client.put(switch, json={"enabled": enabled})) == required, environment
                    response = client.put(switch, json={"enabled": enabled}, headers={OWNER_HEADER: OWNER_CODE})
                    assert (response.status_code, response.json()["repair_enabled"]) == (200, enabled), environment
                assert answer(client.post("/projects", json=repair_body)) == required, environment
                created = client.post("/projects", json=repair_body, headers={OWNER_HEADER: OWNER_CODE})
                assert (created.status_code, created.json()["project"]["repair_enabled"]) == (201, True), environment
            for body in plain_bodies:  # a create without Repair is open in every state
                assert client.post("/projects", json=body).status_code == 201, (environment, body)


# P3S3
@pytest.mark.parametrize(
    "part", ["states", "malformed", "report", "lifespan_off", "reset_memory", "details_route", "switch_create"]
)
def test_owner_code_configuration(
    part: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    if part == "states":
        _states(tmp_path, caplog)
    elif part == "malformed":
        _malformed(tmp_path, caplog)
    elif part == "report":
        _owner_report(tmp_path, monkeypatch)
    elif part == "lifespan_off":
        _owner_lifespan_off(tmp_path, monkeypatch)
    elif part == "reset_memory":
        _owner_reset_memory(monkeypatch, caplog)
    elif part == "details_route":
        _details_states(tmp_path, monkeypatch)
    else:
        _switch_create_states(tmp_path, monkeypatch)


# --------------------------------------------------------------------------- P3S4: the check (spec 4.2)

# Values that break the code rule (24 to 256 characters from 0x21-0x7E): wrong without any hashing.
BREAKING_VALUES = (
    "",
    "x" * 23,
    "x" * 257,
    "x" * 300,
    "with a space-not-a-secret-0123",
    "tab\tinside-not-a-secret-01234",
    "del\x7finside-not-a-secret-01234",
    "\u00e9" * 24,
    "\u00e9" + OWNER_CODE[1:],
)


def _results(api: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    calls = counting_pbkdf2(monkeypatch)
    repair_owner.configure(OWNER_HASH_LINE)
    assert repair_owner.check(OWNER_CODE) == "ok"
    assert repair_owner.check(None) == "missing"
    assert repair_owner.check(OTHER_CODE) == "wrong"
    assert len(calls) == 2
    for value in BREAKING_VALUES:
        assert repair_owner.check(value) == "wrong", value
    assert len(calls) == 2  # no hashing for a value outside the rule
    # The rule's edges are checked, slowly.
    for value in ("!" * 24, "~" * 256):
        assert repair_owner.check(value) == "wrong"
    assert len(calls) == 4
    # Neither role token is ever accepted as the owner code, nor the reverse.
    assert (repair_owner.check(AGENT_TOKEN), repair_owner.check(DISPATCHER_TOKEN)) == ("wrong", "wrong")
    for headers in ({repair_auth.AUTH_HEADER: OWNER_CODE}, {OWNER_HEADER: OWNER_CODE}):
        response = api.get("/repair/runs", headers=headers)
        assert (response.status_code, response.json()["detail"]["code"]) == (401, "unauthorized")

    # The answers, plain strings, on each action.
    client = TestClient(OWNER_APP)
    for method, path in ACTIONS:
        assert answer(client.request(method, path, headers={OWNER_HEADER: OWNER_CODE})) == TAKEN
        assert answer(client.request(method, path)) == refused(401, "Owner code required")
        assert answer(client.request(method, path, headers={OWNER_HEADER: OTHER_CODE})) == refused(
            401, "Owner code not accepted"
        )
        for value in BREAKING_VALUES[:4]:
            response = client.request(method, path, headers={OWNER_HEADER: value})
            assert answer(response) == refused(401, "Owner code not accepted")
    # Unusable: 503 on every action, whatever the request carries.
    repair_owner.configure("not-a-hash-line")
    for method, path in ACTIONS:
        for headers in ({}, {OWNER_HEADER: OWNER_CODE}):
            assert answer(client.request(method, path, headers=headers)) == refused(
                503, "Owner code is configured but unusable; see the server's start-up warning"
            )
    # Not configured: the switch and create open, as in Phase 2; the details need a configured code.
    repair_owner.configure(None)
    for headers in ({}, {OWNER_HEADER: OTHER_CODE}):
        for method, path in ACTIONS[:2]:
            assert answer(client.request(method, path, headers=headers)) == TAKEN
        assert answer(client.get("/reviews", headers=headers)) == refused(503, "Owner code not configured")
    with pytest.raises(ValueError, match="unknown owner endpoint"):
        repair_owner.require_owner(Request({"type": "http", "headers": []}), "/projects/proj_001/repair")


def _busy(monkeypatch: pytest.MonkeyPatch) -> None:
    repair_owner.configure(OWNER_HASH_LINE)
    assert repair_owner.check(OWNER_CODE) == "ok"  # remembered
    client = TestClient(OWNER_APP)
    # Two slow checks at once: the second is busy (429), and the first ends as it should.
    with slow_check_running(monkeypatch):
        # Answered at once, the lock taken without blocking (spec 4.2 step 3): a check that waited for it, even for a
        # bounded time, would hold a threadpool thread for each code of a flood. Twenty take microseconds; a wait of
        # 10 ms or more in each leaves fewer than twenty answers within 0.2 s.
        started = time.monotonic()
        answers: list[str] = []
        while len(answers) < 20 and time.monotonic() - started < 0.2:
            answers.append(repair_owner.check(unseen_code()))
        elapsed = time.monotonic() - started
        assert answers == ["busy"] * 20, f"{len(answers)} answers of 20 in {elapsed:.3f} s: {answers}"
        assert elapsed < 0.2, f"20 busy answers took {elapsed:.3f} s"
        for method, path in ACTIONS:
            response = client.request(method, path, headers={OWNER_HEADER: unseen_code()})
            assert answer(response) == refused(429, "Owner code check busy, try again")
        # A remembered code needs no slow check: the owner's own code passes meanwhile, and a missing one is missing.
        assert repair_owner.check(OWNER_CODE) == "ok"
        assert answer(client.put("/switch", headers={OWNER_HEADER: OWNER_CODE})) == TAKEN
        assert answer(client.put("/switch")) == refused(401, "Owner code required")
    # Once it ended, the next slow check runs.
    assert repair_owner.check(unseen_code()) == "wrong"


def _remembered(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = counting_pbkdf2(monkeypatch)
    repair_owner.configure(OWNER_HASH_LINE)
    client = TestClient(OWNER_APP)
    assert repair_owner.check(OWNER_CODE) == "ok"
    assert len(calls) == 1
    for _ in range(5):
        assert repair_owner.check(OWNER_CODE) == "ok"
    for method, path in ACTIONS:
        assert answer(client.request(method, path, headers={OWNER_HEADER: OWNER_CODE})) == TAKEN
    assert len(calls) == 1  # a remembered success costs one SHA-256, no PBKDF2


def _wrong_codes(monkeypatch: pytest.MonkeyPatch) -> None:
    # A fast stand-in for PBKDF2, with a hash line made by it, so that 66 checks take no time.
    calls: list[bytes] = []

    def fast(name: str, password: bytes, salt: bytes, iterations: int) -> bytes:
        calls.append(password)
        return hashlib.sha256(b"stand-in:" + salt + password).digest()

    monkeypatch.setattr(repair_owner, "_pbkdf2_hmac", fast)
    salt = b"stand-in-salt-00"
    repair_owner.configure(hash_line(salt=_b64(salt), digest=_b64(fast("sha256", OWNER_CODE.encode(), salt, 0))))
    calls.clear()
    codes = [f"wrong-code-number-{index:04d}-not-a-secret" for index in range(65)]
    for code in codes[:64]:
        assert repair_owner.check(code) == "wrong"
    assert len(calls) == 64
    for code in codes[:64]:
        assert repair_owner.check(code) == "wrong"
    assert len(calls) == 64  # the last 64 wrong codes are remembered
    assert repair_owner.check(codes[64]) == "wrong"
    assert len(calls) == 65  # a 65th lets the oldest go
    assert repair_owner.check(codes[0]) == "wrong"
    assert len(calls) == 66
    assert repair_owner.check(codes[63]) == "wrong"
    assert len(calls) == 66
    assert (repair_owner.check(OWNER_CODE), repair_owner.check(OWNER_CODE)) == ("ok", "ok")
    assert len(calls) == 67


def _no_leak(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    monotonic = Monotonic()
    monkeypatch.setattr(repair_owner, "_monotonic", monotonic)
    client = TestClient(OWNER_APP, client=("127.0.0.1", 50000))
    presented: list[str | bytes] = [OWNER_CODE, OTHER_CODE, "A" * 300, "\u00e9".encode("latin-1") * 30, "", "x" * 24]
    responses: list[httpx.Response] = []
    for hash_value in (OWNER_HASH_LINE, "not-a-hash-line", None):
        repair_owner.configure(hash_value)
        for method, path in ACTIONS:
            responses.append(client.request(method, path))
            for value in presented:
                responses.append(client.request(method, path, headers={OWNER_HEADER: value}))
                monotonic.now += 60  # so that every refusal writes its line
            if hash_value == OWNER_HASH_LINE:  # a slow check runs only against a ready code
                with slow_check_running(monkeypatch):
                    responses.append(client.request(method, path, headers={OWNER_HEADER: unseen_code()}))
                monotonic.now += 60
    assert {response.status_code for response in responses} == {200, 401, 429, 503}
    secrets_shown = [OWNER_CODE, OWNER_HASH_LINE, OWNER_SALT, OWNER_DIGEST, OTHER_CODE, "A" * 300, "\u00c3\u00a9" * 4]
    for response in responses:
        text = response.text + repr(response.headers)
        assert not [secret for secret in secrets_shown if secret in text], text
    server_records = [record for record in caplog.records if not record.name.startswith(("httpx", "httpcore"))]
    assert any(record.getMessage().startswith("repair owner code refused") for record in server_records)
    for record in server_records:
        text = record.getMessage() + repr(record.args)
        assert not [secret for secret in secrets_shown if secret in text], text


def _refusal_line(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG, logger=REPAIR_LOGGER)
    monotonic = Monotonic()
    monkeypatch.setattr(repair_owner, "_monotonic", monotonic)
    repair_owner.configure(OWNER_HASH_LINE)
    local = TestClient(OWNER_APP)  # "testclient": not a plain IP address, so "-"
    remote = TestClient(OWNER_APP, client=("203.0.113.9", 40000))
    wrong = {OWNER_HEADER: OTHER_CODE}
    line = "repair owner code refused endpoint={} reason={} count={} client={}"
    # A missing header: 401, neither counted nor logged (P3M49).
    assert answer(local.put("/switch")) == refused(401, "Owner code required")
    assert lines(caplog) == []
    # The first wrong code writes the line at once.
    assert answer(local.put("/switch", headers=wrong)) == refused(401, "Owner code not accepted")
    assert lines(caplog) == [(logging.WARNING, line.format("projects.repair", "wrong", 1, "-"))]
    # Within 60 s, wrong codes and a busy check are counted, not logged; missing headers neither, also between them.
    assert local.put("/switch").status_code == 401
    assert remote.post("/create", headers={OWNER_HEADER: unseen_code()}).status_code == 401
    assert remote.post("/create").status_code == 401
    with slow_check_running(monkeypatch):
        assert local.get("/reviews", headers={OWNER_HEADER: unseen_code()}).status_code == 429
    assert local.get("/reviews").status_code == 401
    monotonic.now += 59.5
    assert local.post("/create", headers=wrong).status_code == 401
    assert local.post("/create").status_code == 401
    assert len(lines(caplog)) == 1
    # 60 s after the line: the next refusal writes it, with the refusals since the last line and its own client.
    monotonic.now += 0.5
    assert remote.post("/create", headers={OWNER_HEADER: unseen_code()}).status_code == 401
    assert lines(caplog)[1:] == [(logging.WARNING, line.format("projects.create", "wrong", 4, "203.0.113.9"))]
    # A busy check after 60 s writes it with its own reason.
    monotonic.now += 60
    with slow_check_running(monkeypatch):
        assert remote.get("/reviews", headers={OWNER_HEADER: unseen_code()}).status_code == 429
    assert lines(caplog)[2:] == [(logging.WARNING, line.format("projects.reviews", "busy", 1, "203.0.113.9"))]
    # A success is neither counted nor logged.
    monotonic.now += 60
    assert answer(local.put("/switch", headers={OWNER_HEADER: OWNER_CODE})) == TAKEN
    assert len(lines(caplog)) == 3
    for record in (record for record in caplog.records if record.name == REPAIR_LOGGER):
        assert record.levelno == logging.WARNING
        assert record.msg == "repair owner code refused endpoint=%s reason=%s count=%s client=%s"
        assert isinstance(record.args, tuple) and len(record.args) == 4


def _threadpool(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, through: str = "details") -> None:
    # The owner check runs in FastAPI's threadpool, never on the event loop (a `def` dependency or a `def` route), and
    # never in RepairRoute's async pre-check: while a slow check of the details route (build step 4) or the switch
    # (build step 5, which RepairRoute serves too) is held, a GET /projects is answered at once (P3M13).
    with started(tmp_path, monkeypatch, {**TOKENS, HASH: OWNER_HASH_LINE}, name="threadpool") as client:
        project_id = plain_project(client)
        if through == "details":
            path = details_path(project_id)

            def slow_request() -> httpx.Response:
                return client.get(path, headers={OWNER_HEADER: unseen_code()})
        else:
            switch = f"/projects/{project_id}/repair"

            def slow_request() -> httpx.Response:
                return client.put(switch, json={"enabled": False}, headers={OWNER_HEADER: unseen_code()})

        entered, release, done = threading.Event(), threading.Event(), threading.Event()
        real = repair_owner._pbkdf2_hmac

        def held(name: str, password: bytes, salt: bytes, iterations: int) -> bytes:
            entered.set()
            assert release.wait(30)
            return real(name, password, salt, iterations)

        monkeypatch.setattr(repair_owner, "_pbkdf2_hmac", held)
        slow: list[httpx.Response] = []
        latencies: list[tuple[float, int]] = []

        def projects() -> None:
            for _ in range(3):
                started_at = time.monotonic()
                response = client.get("/projects")
                latencies.append((time.monotonic() - started_at, response.status_code))
            done.set()

        slow_thread = threading.Thread(target=lambda: slow.append(slow_request()))
        fast_thread = threading.Thread(target=projects)
        slow_thread.start()
        try:
            assert entered.wait(30), "the slow check never started"
            fast_thread.start()
            answered = done.wait(3)
        finally:
            release.set()
            slow_thread.join(30)
            if fast_thread.is_alive() or answered:
                fast_thread.join(30)
        assert answered, f"GET /projects waited for the slow check: {latencies}"
        assert {status for _elapsed, status in latencies} == {200}
        assert min(elapsed for elapsed, _status in latencies) < 0.05, latencies
        # The wrong code is refused the same way on each route.
        assert [answer(response) for response in slow] == [refused(401, "Owner code not accepted")]


def _actions(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    # The check's answers on the real Repair switch and the real create-with-Repair, which RepairRoute serves (build
    # step 5): proving the owner dependency is wired onto them, not only onto the stand-in OWNER_APP. ok, missing,
    # wrong, busy and unusable, with the refusal line for a wrong code named by each endpoint's fixed name and a
    # missing header adding none (P3M49).
    caplog.set_level(logging.DEBUG, logger=REPAIR_LOGGER)
    monotonic = Monotonic()
    monkeypatch.setattr(repair_owner, "_monotonic", monotonic)
    repair_body = {"title": "t", "origin": "s", "goal": "g", "repair_enabled": True}
    line = "repair owner code refused endpoint={} reason={} count={} client=-"
    with started(tmp_path, monkeypatch, {**TOKENS, APPLY: "1", HASH: OWNER_HASH_LINE}, name="actions") as client:
        assert repair_owner.state() == "ready"
        switch = f"/projects/{plain_project(client)}/repair"
        # ok: the code passes on the switch and on create-with-Repair.
        assert client.put(switch, json={"enabled": True}, headers={OWNER_HEADER: OWNER_CODE}).status_code == 200
        created = client.post("/projects", json=repair_body, headers={OWNER_HEADER: OWNER_CODE})
        assert (created.status_code, created.json()["project"]["repair_enabled"]) == (201, True)
        caplog.clear()  # forget the start-up lines and the two successful switch lines
        # missing: 401, neither counted nor logged (P3M49).
        assert answer(client.put(switch, json={"enabled": False})) == refused(401, repair_owner.CODE_REQUIRED)
        assert answer(client.post("/projects", json=repair_body)) == refused(401, repair_owner.CODE_REQUIRED)
        assert lines(caplog) == []
        # wrong: 401 and the refusal line, named by the endpoint's fixed name.
        assert answer(client.put(switch, json={"enabled": True}, headers={OWNER_HEADER: OTHER_CODE})) == refused(
            401, repair_owner.CODE_NOT_ACCEPTED
        )
        assert lines(caplog) == [(logging.WARNING, line.format("projects.repair", "wrong", 1))]
        monotonic.now += 60
        assert answer(client.post("/projects", json=repair_body, headers={OWNER_HEADER: OTHER_CODE})) == refused(
            401, repair_owner.CODE_NOT_ACCEPTED
        )
        assert lines(caplog)[1:] == [(logging.WARNING, line.format("projects.create", "wrong", 1))]
        # busy: a second slow check while one runs, on each endpoint (429).
        monotonic.now += 60
        with slow_check_running(monkeypatch):
            assert answer(client.put(switch, json={"enabled": True}, headers={OWNER_HEADER: unseen_code()})) == refused(
                429, repair_owner.CHECK_BUSY
            )
            assert answer(client.post("/projects", json=repair_body, headers={OWNER_HEADER: unseen_code()})) == refused(
                429, repair_owner.CHECK_BUSY
            )
    # unusable: 503 on both, whatever the request carries.
    with started(tmp_path, monkeypatch, {**TOKENS, HASH: "not-a-hash-line"}, name="actions-unusable") as client:
        switch = f"/projects/{plain_project(client)}/repair"
        for headers in ({}, {OWNER_HEADER: OWNER_CODE}):
            assert answer(client.put(switch, json={"enabled": False}, headers=headers)) == refused(
                503, repair_owner.CODE_UNUSABLE
            )
            assert answer(client.post("/projects", json=repair_body, headers=headers)) == refused(
                503, repair_owner.CODE_UNUSABLE
            )


def _details_route(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    # The check's answers on the details route (build step 4), with its refusal line and no code, hash or salt in an
    # answer or a record.
    caplog.set_level(logging.DEBUG)
    calls = counting_pbkdf2(monkeypatch)
    monotonic = Monotonic()
    monkeypatch.setattr(repair_owner, "_monotonic", monotonic)
    responses: list[httpx.Response] = []
    with started(tmp_path, monkeypatch, {**TOKENS, HASH: OWNER_HASH_LINE}, name="details-route") as client:
        path = details_path(plain_project(client))
        caplog.clear()
        # Right, then remembered: a later success costs no PBKDF2.
        responses.append(client.get(path, headers={OWNER_HEADER: OWNER_CODE}))
        assert answer(responses[-1]) == (200, {"reviews": []})
        assert len(calls) == 1
        for _ in range(3):
            responses.append(client.get(path, headers={OWNER_HEADER: OWNER_CODE}))
            assert answer(responses[-1]) == (200, {"reviews": []})
        assert len(calls) == 1
        # Missing: 401, neither counted nor logged.
        responses.append(client.get(path))
        assert answer(responses[-1]) == refused(401, "Owner code required")
        assert lines(caplog) == []
        # Wrong: 401 and the refusal line, which names the endpoint by its fixed name.
        responses.append(client.get(path, headers={OWNER_HEADER: OTHER_CODE}))
        assert answer(responses[-1]) == refused(401, "Owner code not accepted")
        assert lines(caplog) == [
            (logging.WARNING, "repair owner code refused endpoint=projects.reviews reason=wrong count=1 client=-")
        ]
        # Busy: a second slow check while one runs.
        monotonic.now += 60
        with slow_check_running(monkeypatch):
            responses.append(client.get(path, headers={OWNER_HEADER: unseen_code()}))
            assert answer(responses[-1]) == refused(429, "Owner code check busy, try again")
        assert lines(caplog)[1:] == [
            (logging.WARNING, "repair owner code refused endpoint=projects.reviews reason=busy count=1 client=-")
        ]
        # Header values of 300 characters, non-ASCII and empty: refused, and shown nowhere.
        for value in ("A" * 300, "\u00e9".encode("latin-1") * 30, "", "x" * 24):
            monotonic.now += 60
            responses.append(client.get(path, headers={OWNER_HEADER: value}))  # type: ignore[dict-item]
            assert answer(responses[-1]) == refused(401, "Owner code not accepted")
    # Unusable: 503, whatever the request carries.
    with started(tmp_path, monkeypatch, {**TOKENS, HASH: "not-a-hash-line"}, name="details-unusable") as client:
        path = details_path(plain_project(client))
        for headers in ({}, {OWNER_HEADER: OWNER_CODE}):
            responses.append(client.get(path, headers=headers))
            assert answer(responses[-1]) == refused(503, repair_owner.CODE_UNUSABLE)
    secrets_shown = [OWNER_CODE, OWNER_HASH_LINE, OWNER_SALT, OWNER_DIGEST, OTHER_CODE, "A" * 300, "\u00c3\u00a9" * 4]
    for response in responses:
        text = response.text + repr(response.headers)
        assert not [secret for secret in secrets_shown if secret in text], text
    server_records = [record for record in caplog.records if not record.name.startswith(("httpx", "httpcore"))]
    for record in server_records:
        text = record.getMessage() + repr(record.args)
        assert not [secret for secret in secrets_shown if secret in text], text


# P3S4
@pytest.mark.parametrize(
    "part",
    [
        "results",
        "busy",
        "remembered",
        "wrong_codes",
        "no_leak",
        "refusal_line",
        "threadpool",
        "details_route",
        "actions",
        "threadpool_switch",
    ],
)
def test_owner_code_check(
    part: str,
    request: pytest.FixtureRequest,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    if part == "results":
        _results(request.getfixturevalue("api"), monkeypatch)
    elif part == "busy":
        _busy(monkeypatch)
    elif part == "remembered":
        _remembered(monkeypatch)
    elif part == "wrong_codes":
        _wrong_codes(monkeypatch)
    elif part == "no_leak":
        _no_leak(monkeypatch, caplog)
    elif part == "refusal_line":
        _refusal_line(monkeypatch, caplog)
    elif part == "threadpool":
        _threadpool(tmp_path, monkeypatch)
    elif part == "details_route":
        _details_route(tmp_path, monkeypatch, caplog)
    elif part == "actions":
        _actions(tmp_path, monkeypatch, caplog)
    else:
        _threadpool(tmp_path, monkeypatch, through="switch")


# --------------------------------------------------------------------------- P3S24: the start-up lines (spec 13)

UVICORN_PREFIXES = ("TRACE:", "DEBUG:", "INFO:", "WARNING:", "ERROR:", "CRITICAL:")
CAIRN_SRC = str(Path(cairn.__file__).resolve().parents[1])
SLICE_CANARY = "slice-canary-7f3e"
HASH_CANARY = "pbkdf2_sha256$hash-canary-9d2c$not-a-line"
PATH_CANARY = "path-canary-41ab"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _get(port: int, path: str) -> tuple[int, Any]:
    """GET on 127.0.0.1, directly (no proxy from the environment): the status and the JSON body."""
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        connection.request("GET", path)
        response = connection.getresponse()
        return response.status, json.loads(response.read() or b"null")
    finally:
        connection.close()


def cairn_serve(
    tmp_path: Path,
    name: str,
    variables: Mapping[str, str],
    shell: str | None = None,
    database: str | None = None,
    caller: Callable[[int], None] | None = None,
) -> tuple[list[str], dict[str, Any]]:
    """Run `cairn serve` in a subprocess of its own, with a temporary HOME and database (`database`, or one of its
    own), no repair variable but `variables`, and `shell` in front of the command if given; GET /repair/settings, run
    `caller(port)` if given (requests to the running server, such as the switch's refusals), interrupt it, and return
    its stderr lines and that answer.
    """
    home = tmp_path / f"home-{name}"
    home.mkdir()
    port = _free_port()
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("CAIRN_REPAIR_", "CAIRN_DISPATCH_REPAIR_")) and key != "FORWARDED_ALLOW_IPS"
    }
    env.update({"HOME": str(home), "PYTHONPATH": CAIRN_SRC, **variables})
    command = [sys.executable, "-c", "from cairn.cli import main; main()", "serve", "--port", str(port)]
    command += ["--db-path", str(tmp_path / f"{database or name}.db")]
    if shell is not None:
        command = ["/bin/sh", "-c", f'{shell} exec "$@"', "sh", *command]
    process = subprocess.Popen(command, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    settings: Any = None
    try:
        deadline = time.monotonic() + 30
        while True:
            try:
                if _get(port, "/projects")[0] == 200:
                    break
            except OSError:
                pass
            assert process.poll() is None, process.communicate()[1]
            assert time.monotonic() < deadline, "cairn serve did not start"
            time.sleep(0.1)
        status, settings = _get(port, "/repair/settings")
        assert status == 200
        if caller is not None:
            caller(port)
    finally:
        process.send_signal(signal.SIGINT)
        try:
            _stdout, stderr = process.communicate(timeout=30)
        except subprocess.TimeoutExpired:
            process.kill()
            _stdout, stderr = process.communicate()
    return stderr.splitlines(), settings


NO_ROLES = {"agent": False, "dispatcher": False}
REFUSING_TRIGGER = (
    "CREATE TRIGGER refuse_issue_updates BEFORE UPDATE ON intent_issues"
    " BEGIN SELECT RAISE(ABORT, 'issue updates refused by the test'); END"
)


def phase2_review_database(path: Path, monkeypatch: pytest.MonkeyPatch, *, mark: bool = False) -> int:
    """A database file holding one repair_review issue as Phase 2 writes it: recorded by this server in Phase 2's state
    (shadow mode, slice 600, no owner code), with its frozen clock. With `mark`, its texts then hidden as a start with
    an owner code hides them. The issue's id; nothing of the server stays in memory.
    """
    with monkeypatch.context() as patch:
        clock = freeze_clock(patch)
        repair.reset_memory()
        repair_auth.reset()
        patch.setattr(db, "_db_path", None)
        db.configure(path)
        repair_auth.configure_tokens(AGENT_TOKEN, DISPATCHER_TOKEN)
        repair_settings.configure(slice_seconds=600)
        with TestClient(app) as client:
            project_id = new_project(client)
            heartbeat(client, project_id)
            register(client, "run-0001", project_id)
            advance(client, clock, project_id, OPENS + 2)
            issue = review(client, "run-0001", OPENS + 2)["issue"]
        assert "reason" in issue["detail"] and "texts_hidden" not in issue["detail"]
        if mark:
            repair_settings.configure(owner_code_hash=OWNER_HASH_LINE)
            repair.hide_or_restore_issue_texts()
        repair.reset_memory()
        repair_auth.reset()
    return issue["id"]


def issue_detail(path: Path, issue_id: int) -> dict[str, Any]:
    with closing(sqlite3.connect(path)) as conn:
        return json.loads(conn.execute("SELECT detail_json FROM intent_issues WHERE id = ?", (issue_id,)).fetchone()[0])


def _switch_refusal_calls(port: int) -> None:
    """A wrong code to the Repair switch of a running `cairn serve`, then wrong codes and two slow checks at once
    (build step 5, P3S24). The first wrong code writes the refusal line (count=1); the rest are counted, not logged
    within 60 s, so exactly one line stays. The owner check refuses before the project is looked up, so any id reaches
    it.
    """
    body = json.dumps({"enabled": False}).encode("utf-8")

    def put(code: str) -> int:
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
        try:
            connection.request(
                "PUT", "/projects/proj_0001/repair", body, {"Content-Type": "application/json", OWNER_HEADER: code}
            )
            return connection.getresponse().status
        finally:
            connection.close()

    assert put(OTHER_CODE) == 401  # the first wrong code: the line, count=1
    statuses: list[int] = []
    threads = [threading.Thread(target=lambda: statuses.append(put(unseen_code()))) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    # Each unseen code is wrong (its own slow check) or busy (another slow check held the slot); all counted, none
    # logged within the 60 s.
    assert statuses and set(statuses) <= {401, 429}, statuses


START_UP_CASES = {
    # case: (variables, a shell prefix, the repair lines, the settings' changes from Phase 2's start)
    "rejected": (
        {**APPLY_ON, SLICE: SLICE_CANARY, HASH: HASH_CANARY},
        None,
        [
            f"repair setting rejected name={SLICE}",
            "repair owner code rejected reason=malformed",
            "repair apply mode not started reason=bad_setting",
        ],
        {"apply_requested": True, "apply_blocked_by": "bad_setting", "owner_code": "unusable"},
    ),
    "file_unreadable": (
        {HASH_FILE: f"/nonexistent/{PATH_CANARY}/owner-code.hash"},
        None,
        ["repair owner code rejected reason=file_unreadable"],
        {"owner_code": "unusable", "roles_configured": {"agent": False, "dispatcher": False}},
    ),
    "empty": (
        # The variable present and empty, as `CAIRN_REPAIR_OWNER_CODE_HASH_FILE=$UNSET cairn serve` passes it, beside
        # a good hash value.
        {**APPLY_ON},
        f"{HASH_FILE}=$UNSET_OWNER_CODE_HASH_FILE",
        ["repair owner code rejected reason=empty", "repair apply mode not started reason=owner_code_unusable"],
        {"apply_requested": True, "apply_blocked_by": "owner_code_unusable", "owner_code": "unusable"},
    ),
    "apply_on": (
        {**APPLY_ON, SLICE: "1200", RUNS: "3"},
        None,
        [],
        {"shadow": False, "slice_seconds": 1200, "max_extensions_per_run": 1, "max_extended_runs": 3}
        | {"max_extensions_per_intent": 1, "apply_requested": True, "owner_code": "ready"},
    ),
    "phase2": ({}, None, [], {"roles_configured": {"agent": False, "dispatcher": False}}),
    # Over a database that holds a Phase 2 review issue, hidden by a first start with the code, whose INFO line does
    # not show: a start with neither owner-code variable restores it (spec 8.2).
    "restored": ({}, None, ["repair issue texts restored count=1"], {"roles_configured": NO_ROLES}),
    # A BEFORE UPDATE trigger on intent_issues that raises (RAISE(ABORT, ...), which Python's sqlite3 reports as an
    # IntegrityError): with the code and an issue to hide, and with neither variable and a marked issue.
    "not_hidden": (
        {HASH: OWNER_HASH_LINE},
        None,
        ["repair issue texts not hidden error=IntegrityError"],
        {"owner_code": "ready", "roles_configured": NO_ROLES},
    ),
    "not_restored": (
        {},
        None,
        ["repair issue texts not restored error=IntegrityError"],
        {"roles_configured": NO_ROLES},
    ),
    # A code configured (so the server hides a Phase 2 issue's texts at this start, its INFO line not shown), and a
    # wrong code sent to the switch over HTTP: exactly one WARNING refusal line, `endpoint=projects.repair`, with the
    # real client address 127.0.0.1 (build step 5, spec 7.7, 13). Apply is not requested and no token is set, so the
    # server stays in shadow mode; the owner code guards the switch all the same (spec 4.4).
    "switch_refusal": (
        {HASH: OWNER_HASH_LINE},
        None,
        ["repair owner code refused endpoint=projects.repair reason=wrong count=1 client=127.0.0.1"],
        {"owner_code": "ready", "roles_configured": NO_ROLES},
    ),
}


def _prepared(case: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The database of a case that starts over issues, made before its start; the lines of every earlier start."""
    path = tmp_path / f"{case}.db"
    earlier: list[str] = []
    if case == "restored":
        issue_id = phase2_review_database(path, monkeypatch)
        # A first start with the code hides the issue's texts; its INFO line does not show.
        stderr, _settings = cairn_serve(tmp_path, "restored-hiding", WITH_CODE_VARIABLES, database=case)
        earlier = [line for line in stderr if not line.startswith(UVICORN_PREFIXES)]
        assert earlier == []
        assert "reason" not in issue_detail(path, issue_id) and issue_detail(path, issue_id)["texts_hidden"] is True
    elif case in ("not_hidden", "not_restored"):
        issue_id = phase2_review_database(path, monkeypatch, mark=case == "not_restored")
        before = issue_detail(path, issue_id)
        with closing(sqlite3.connect(path)) as conn:
            conn.execute(REFUSING_TRIGGER)
            conn.commit()
        earlier = [json.dumps(before)]
    return earlier


def _after(case: str, tmp_path: Path, earlier: list[str]) -> None:
    """What a case that starts over issues leaves in its database."""
    path = tmp_path / f"{case}.db"
    with closing(sqlite3.connect(path)) as conn:
        detail = json.loads(
            conn.execute("SELECT detail_json FROM intent_issues WHERE kind = 'repair_review'").fetchone()[0]
        )
    if case == "restored":
        assert "reason" in detail and "texts_hidden" not in detail
    else:
        # The pass failed and rolled back: the issue is as it was, and the server started.
        assert detail == json.loads(earlier[0])


WITH_CODE_VARIABLES = {HASH: OWNER_HASH_LINE}


# P3S24
@pytest.mark.parametrize("case", list(START_UP_CASES))
def test_the_new_start_up_lines_under_cairn_serve(case: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    variables, shell, expected, changes = START_UP_CASES[case]
    caller = None
    issue_id = None
    if case == "apply_on":
        # The code's hash from a file this time, as the runbook installs it.
        variables = {**variables, HASH_FILE: str(write(tmp_path / "owner-code.hash", OWNER_HASH_LINE + "\n"))}
    if case == "switch_refusal":
        # A Phase 2 issue in the database; the code configured, so this start hides its texts (an INFO line that does
        # not show). The caller sends the switch's wrong codes while the server runs.
        issue_id = phase2_review_database(tmp_path / f"{case}.db", monkeypatch)
        caller = _switch_refusal_calls
    earlier = _prepared(case, tmp_path, monkeypatch)
    stderr, settings = cairn_serve(tmp_path, case, variables, shell, caller=caller)
    if earlier or case in ("not_hidden", "not_restored"):
        _after(case, tmp_path, earlier)
    if issue_id is not None:
        detail = issue_detail(tmp_path / f"{case}.db", issue_id)
        assert "reason" not in detail and detail["texts_hidden"] is True
    assert stderr, "uvicorn's own lines are missing"
    # Each line bare, as Python's last-resort handler prints a WARNING with no logging configured, each once, beside
    # uvicorn's lines and nothing else: no INFO line of spec 13 shows (apply mode's on line among them).
    own = [line for line in stderr if not line.startswith(UVICORN_PREFIXES)]
    assert sorted(own) == sorted(expected)
    assert len(own) == len(set(own))
    assert settings == {**PHASE2_SETTINGS, **APPENDED, "slice_seconds": 900, **changes}
    assert list(settings) == KEY_ORDER
    # No line holds a canary, the code, the hash, its salt, a token or a path.
    shown = [SLICE_CANARY, HASH_CANARY, "hash-canary", PATH_CANARY, OWNER_CODE, OWNER_HASH_LINE, OWNER_SALT]
    shown += [OWNER_DIGEST, AGENT_TOKEN, DISPATCHER_TOKEN, str(tmp_path), "owner-code.hash"]
    for line in stderr:
        assert not [value for value in shown if value in line], line


# --------------------------------------------------------------------------- P3S27: the command (spec 4.3)

# Each case sets the user and the container markers the command sees, never those of the machine that runs the suite
# (spec 17): the `machine` fixture, which every case uses, points repair_owner.CONTAINER_MARKERS at two absent paths of
# the test's own and has os.geteuid answer 1000, a user's uid, which the root case sets to 0. A case calls main() in the
# test process, where the patches apply, or runs the command in a child through LAUNCHER, which makes the same two
# patches, as they stand in the test process (command_env), before it calls main(). So each case holds, and tests what
# it names, as well where the suite runs as root outside a container as where it runs in a container. The module case,
# the last, is exempt (spec 17): it runs `python -m cairn.server.repair_owner new` in a child with no patch, standard
# output and standard error on one pipe, where one of the two refusals fires wherever the suite runs.
PATCHES = "P3S27_PATCHES"
LAUNCHER = (
    "import json, os, sys\n"
    "from cairn.server import repair_owner\n"
    f"euid, markers = json.loads(os.environ.pop({PATCHES!r}))\n"
    "os.geteuid = lambda: euid\n"
    "repair_owner.CONTAINER_MARKERS = tuple(markers)\n"
    "raise SystemExit(repair_owner.main(sys.argv[1:]))\n"
)
URLSAFE_CODE = r"[A-Za-z0-9_-]{32}"
SAME_FILE_REFUSAL = (
    b"refused: standard output and standard error are the same file, so the code would land beside the hash;"
    b" redirect standard output alone (> owner-code.hash), or pass --hash-file PATH\n"
)
ROOT_REFUSAL = (
    b"refused: run this command as yourself, never as root outside a container;"
    b" install the hash line with sudo install afterwards (Phase 3 runbook)\n"
)
EXISTS_REFUSAL = b"refused: the hash file exists; pass --replace to replace it\n"


@dataclasses.dataclass(frozen=True)
class Machine:
    """The container markers a P3S27 case gives the command: two paths in its temporary folder, neither present until
    the case creates one; and the module's own constant, as it was before the `machine` fixture replaced it.
    """

    docker: Path
    podman: Path
    shipped: tuple[str, ...]

    @property
    def markers(self) -> tuple[str, str]:
        return str(self.docker), str(self.podman)


@pytest.fixture
def machine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Machine:
    """What the command sees in every P3S27 case, whatever the machine that runs the suite holds (spec 17):
    CONTAINER_MARKERS points at two absent paths, and os.geteuid answers 1000, a user's uid.
    """
    folder = tmp_path / "markers"
    folder.mkdir()
    machine = Machine(folder / "dockerenv", folder / "containerenv", repair_owner.CONTAINER_MARKERS)
    monkeypatch.setattr(repair_owner, "CONTAINER_MARKERS", machine.markers)
    monkeypatch.setattr(repair_owner.os, "geteuid", lambda: 1000)
    return machine


def expect(condition: bool, what: str) -> None:
    """Fail with `what` alone: a code the command made, or its hash line, never shows in a failure."""
    if not condition:
        pytest.fail(what, pytrace=False)


def child_env(tmp_path: Path) -> dict[str, str]:
    """A child's environment: no repair variable, a temporary HOME, this tree's cairn."""
    env = {key: value for key, value in os.environ.items() if not key.startswith(("CAIRN_REPAIR_", "CAIRN_DISPATCH_"))}
    env.update({"HOME": str(tmp_path), "PYTHONPATH": CAIRN_SRC, "PYTHONDONTWRITEBYTECODE": "1"})
    return env


def command_env(tmp_path: Path) -> dict[str, str]:
    """LAUNCHER's environment: child_env's, with the user and the container markers as the `machine` fixture and the
    case set them in the test process, which LAUNCHER sets in the child.
    """
    return {**child_env(tmp_path), PATCHES: json.dumps([os.geteuid(), list(repair_owner.CONTAINER_MARKERS)])}


def run_command(tmp_path: Path, *arguments: str, **streams: Any) -> subprocess.CompletedProcess[bytes]:
    """Run the command in a child through LAUNCHER, standard output and standard error on two pipes unless given."""
    streams = streams or {"stdout": subprocess.PIPE, "stderr": subprocess.PIPE}
    command = [sys.executable, "-c", LAUNCHER, *arguments]
    return subprocess.run(command, env=command_env(tmp_path), stdin=subprocess.DEVNULL, timeout=60, **streams)


def run_main(capfd: pytest.CaptureFixture[str], arguments: list[str]) -> tuple[int, str, str]:
    """main() in the test process: its exit code and what it wrote on standard output and standard error, read also
    when it raises, so that a code it wrote never shows in pytest's captured output.
    """
    try:
        status = repair_owner.main(arguments)
    finally:
        out, err = capfd.readouterr()
    return status, out, err


def verifies(line: str, code: str) -> bool:
    """Whether `line` is the hash line of `code` (600,000 iterations, a 16-byte salt), checked here without the
    module's parser.
    """
    match = re.fullmatch(r"pbkdf2_sha256\$600000\$([A-Za-z0-9+/]{22}==)\$([A-Za-z0-9+/]{43}=)", line)
    if match is None:
        return False
    salt, digest = (base64.b64decode(part, validate=True) for part in match.groups())
    return len(salt) == 16 and hashlib.pbkdf2_hmac("sha256", code.encode("ascii"), salt, 600000) == digest


def made(stderr: bytes) -> str:
    """The code a successful run printed: its standard error is exactly the code and the advice, one line each, each
    ending with one newline.
    """
    expect(stderr.endswith(b"\n") and b"\r" not in stderr and stderr.count(b"\n") == 2, "standard error: two lines")
    code, advice = stderr.decode("ascii")[:-1].split("\n")
    expect(re.fullmatch(URLSAFE_CODE, code) is not None, "the code is 32 characters of secrets.token_urlsafe(24)")
    expect(advice == repair_owner.ADVICE, "the second line is the advice")
    return code


def hash_line_of(output: bytes, code: str) -> str:
    """The hash line of a run's output, which must be exactly that line and one newline, verify the code and not
    contain it.
    """
    expect(output.endswith(b"\n") and output.count(b"\n") == 1, "exactly the hash line and one newline")
    line = output.decode("ascii")[:-1]
    expect(code not in line, "the hash line does not contain the code")
    expect(verifies(line, code), "the hash line verifies the code")
    expect(not verifies(line, OTHER_CODE), "and no other code")
    return line


def _streams(tmp_path: Path) -> None:
    result = run_command(tmp_path, "new")
    expect(result.returncode == 0, "new exits 0")
    code = made(result.stderr)
    # Standard output is exactly the hash line and one newline; the code is on standard error only.
    hash_line_of(result.stdout, code)
    # The server accepts the code.
    hash_file = write(tmp_path / "owner-code.hash", result.stdout)
    assert read_owner({HASH_FILE: str(hash_file)}) == "ready"
    expect(repair_owner.check(code) == "ok", "the server accepts the code")
    assert repair_owner.check(OTHER_CODE) == "wrong"
    expect(answer(TestClient(OWNER_APP).put("/switch", headers={OWNER_HEADER: code})) == TAKEN, "an action takes it")
    # A new code and a new salt each time.
    again = run_command(tmp_path, "new")
    expect(again.returncode == 0 and made(again.stderr) != code, "a new code each time")
    expect(again.stdout.split(b"$")[2] != result.stdout.split(b"$")[2], "a new salt each time")


def _hash_file(tmp_path: Path) -> None:
    target = tmp_path / "secrets" / "owner-code.hash"
    target.parent.mkdir()
    old_umask = os.umask(0o077)  # the file is 0644 whatever the umask
    try:
        result = run_command(tmp_path, "new", "--hash-file", str(target))
    finally:
        os.umask(old_umask)
    # Compared through expect(), as every output of the command is: an assert would show the code in its failure.
    expect(result.returncode == 0 and result.stdout == b"", "new --hash-file exits 0, nothing on standard output")
    code = made(result.stderr)
    content = target.read_bytes()
    hash_line_of(content, code)
    assert stat.S_IMODE(target.stat().st_mode) == 0o644
    assert sorted(path.name for path in target.parent.iterdir()) == ["owner-code.hash"]
    assert read_owner({HASH_FILE: str(target)}) == "ready"
    expect(repair_owner.check(code) == "ok", "the server accepts the code")
    # It refuses to overwrite without --replace, before it makes anything.
    refusal = run_command(tmp_path, "new", "--hash-file", str(target))
    expect(
        (refusal.returncode, refusal.stdout, refusal.stderr) == (2, b"", EXISTS_REFUSAL),
        "an existing hash file is refused without --replace: exit 2, its one line on standard error",
    )
    expect(target.read_bytes() == content, "the file is left as it was")
    # With --replace it replaces it.
    replaced = run_command(tmp_path, "new", "--hash-file", str(target), "--replace")
    expect(replaced.returncode == 0 and replaced.stdout == b"", "--replace exits 0, nothing on standard output")
    new_code = made(replaced.stderr)
    hash_line_of(target.read_bytes(), new_code)
    expect(target.read_bytes() != content, "a new hash line")
    assert sorted(path.name for path in target.parent.iterdir()) == ["owner-code.hash"]
    # --replace alone is a usage error.
    usage = run_command(tmp_path, "new", "--replace")
    expect(usage.returncode == 2 and usage.stdout == b"", "--replace alone exits 2, nothing on standard output")
    expect(usage.stderr.endswith(b"error: --replace needs --hash-file\n"), "--replace alone: its usage error line")


def _atomic(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]) -> None:
    # As yourself, with neither marker present: the `machine` fixture's patches.
    folder = tmp_path / "atomic"
    folder.mkdir()
    target = folder / "owner-code.hash"
    real_fsync = os.fsync

    def failing_on(call: int) -> Callable[[int], None]:
        calls = itertools.count(1)

        def fsync(fd: int) -> None:
            if next(calls) == call:
                raise OSError(5, "injected")
            real_fsync(fd)

        return fsync

    def failing_replace(source: Any, destination: Any) -> None:
        raise OSError(5, "injected")

    # A failure before the rename (the file's fsync), at the rename, and after it (the folder's fsync): neither the
    # new file nor the hash file is left, and no code is shown.
    for label, name, failing in (
        ("the file's fsync", "fsync", failing_on(1)),
        ("the rename", "replace", failing_replace),
        ("the folder's fsync", "fsync", failing_on(2)),
    ):
        with monkeypatch.context() as patch:
            patch.setattr(repair_owner.os, name, failing)
            status, out, err = run_main(capfd, ["new", "--hash-file", str(target)])
        expect(status == 1, f"exit 1 after a failure at {label}")
        expect(out == "", f"nothing on standard output after a failure at {label}")
        expect(
            err == "failed: the hash line could not be written (OSError); no code is shown\n",
            f"one line and no code after a failure at {label}",
        )
        assert list(folder.iterdir()) == [], label
    # Without a failure, the same call writes the file.
    status, out, err = run_main(capfd, ["new", "--hash-file", str(target)])
    expect(status == 0 and out == "", "the file is written without a failure")
    hash_line_of(target.read_bytes(), made(err.encode("ascii")))
    assert [path.name for path in folder.iterdir()] == ["owner-code.hash"]


def _root(machine: Machine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]) -> None:
    # The constant as the module defines it; here, as in every case, it names the fixture's two paths instead.
    assert machine.shipped == ("/.dockerenv", "/run/.containerenv")
    assert machine.markers == repair_owner.CONTAINER_MARKERS
    monkeypatch.setattr(repair_owner.os, "geteuid", lambda: 0)
    docker, podman = machine.docker, machine.podman
    target = tmp_path / "root-owner-code.hash"
    # As root outside a container (neither marker exists): refused in either form, before anything is made.
    for arguments in (["new"], ["new", "--hash-file", str(target)]):
        status, out, err = run_main(capfd, arguments)
        expect((status, out, err) == (2, "", ROOT_REFUSAL.decode("ascii")), f"root on a host is refused: {arguments}")
        assert not target.exists()
    # As root in a container, by either marker alone (spec 14.2's exec runs it as root with /.dockerenv).
    for marker in (docker, podman):
        marker.touch()
        try:
            status, out, err = run_main(capfd, ["new"])
            expect(status == 0, f"root in a container makes the code: {marker.name}")
            hash_line_of(out.encode("ascii"), made(err.encode("ascii")))
            status, out, err = run_main(capfd, ["new", "--hash-file", str(target), "--replace"])
            expect(status == 0 and out == "", f"and its hash file: {marker.name}")
            hash_line_of(target.read_bytes(), made(err.encode("ascii")))
        finally:
            marker.unlink()
    # The markers are looked at each time it runs.
    status, out, err = run_main(capfd, ["new"])
    expect((status, out, err) == (2, "", ROOT_REFUSAL.decode("ascii")), "refused again once the markers are gone")
    # A child through LAUNCHER sees the same user and markers as this process: refused as root with neither marker, and
    # making the code once one is present, wherever the suite runs. So the cases run in a child test what they name.
    refused_child = run_command(tmp_path, "new")
    expect(
        (refused_child.returncode, refused_child.stdout, refused_child.stderr) == (2, b"", ROOT_REFUSAL),
        "a child through the launcher: root with neither marker is refused",
    )
    docker.touch()
    try:
        result = run_command(tmp_path, "new")
    finally:
        docker.unlink()
    expect(result.returncode == 0, "a child through the launcher: root with a marker makes the code")
    hash_line_of(result.stdout, made(result.stderr))


def on_one_terminal(command: list[str], env: dict[str, str]) -> tuple[int, bytes]:
    """Run `command` with standard output and standard error on one pseudo-terminal; its exit code and output."""
    leader, follower = pty.openpty()
    try:
        process = subprocess.Popen(command, env=env, stdin=subprocess.DEVNULL, stdout=follower, stderr=follower)
    finally:
        os.close(follower)
    output = b""
    try:
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            ready, _writable, _failed = select.select([leader], [], [], 1.0)
            if not ready:
                continue
            try:
                chunk = os.read(leader, 4096)
            except OSError:  # EIO: the terminal's other end is closed
                break
            if not chunk:
                break
            output += chunk
        returncode = process.wait(timeout=30)
    finally:
        os.close(leader)
        if process.poll() is None:
            process.kill()
            process.wait()
    return returncode, output.replace(b"\r\n", b"\n")


def _same_file(tmp_path: Path) -> None:
    # Both on one pipe, as under 2>&1: refused, one line, no code.
    merged = run_command(tmp_path, "new", stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    expect((merged.returncode, merged.stdout) == (2, SAME_FILE_REFUSAL), "refused on one pipe")
    # Both on one file.
    with open(tmp_path / "merged.out", "wb") as handle:
        status = run_command(tmp_path, "new", stdout=handle, stderr=handle).returncode
    expect((status, (tmp_path / "merged.out").read_bytes()) == (2, SAME_FILE_REFUSAL), "refused on one file")
    # Both on one pseudo-terminal, as `docker compose exec` without -T gives them.
    returncode, output = on_one_terminal([sys.executable, "-c", LAUNCHER, "new"], command_env(tmp_path))
    expect((returncode, output) == (2, SAME_FILE_REFUSAL), "refused on one pseudo-terminal")
    # With --hash-file the hash line goes to the file, so one terminal is fine.
    target = tmp_path / "terminal-owner-code.hash"
    returncode, output = on_one_terminal(
        [sys.executable, "-c", LAUNCHER, "new", "--hash-file", str(target)], command_env(tmp_path)
    )
    expect(returncode == 0, "--hash-file on one pseudo-terminal makes the code")
    hash_line_of(target.read_bytes(), made(output))


def _module(tmp_path: Path) -> None:
    # The command as the runbooks run it, exempt from the rule above: `python -m cairn.server.repair_owner new` in a
    # child with no patch (not through LAUNCHER, and the `machine` fixture's patches stay in this process), standard
    # output and standard error on one pipe. As root outside a container the root refusal fires, anywhere else the
    # same-file one: either way exit 2, one line and no code, so this case reads neither the user nor the container
    # markers of the machine that runs the suite. It tests the module's entry and the exit code it returns (P3M69).
    result = subprocess.run(
        [sys.executable, "-m", "cairn.server.repair_owner", "new"],
        env=child_env(tmp_path),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        timeout=60,
    )
    expect(result.returncode == 2, "python -m cairn.server.repair_owner new, both streams on one pipe, exits 2")
    expect(result.stdout.endswith(b"\n") and result.stdout.count(b"\n") == 1, "one line on the pipe")
    expect(result.stdout in (ROOT_REFUSAL, SAME_FILE_REFUSAL), "that line is one of the two refusals: no code")


# P3S27
@pytest.mark.parametrize("part", ["streams", "hash_file", "atomic", "root", "same_file", "module"])
def test_the_owner_code_command(
    part: str,
    machine: Machine,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capfd: pytest.CaptureFixture[str],
) -> None:
    if part == "streams":
        _streams(tmp_path)
    elif part == "hash_file":
        _hash_file(tmp_path)
    elif part == "atomic":
        _atomic(tmp_path, monkeypatch, capfd)
    elif part == "root":
        _root(machine, tmp_path, monkeypatch, capfd)
    elif part == "same_file":
        _same_file(tmp_path)
    else:
        _module(tmp_path)


# Not a P3S27 case, nor its module case (P3S27's `module` part above, which catches P3M69 wherever the suite runs): an
# extra check of the same command line, `python -m cairn.server.repair_owner new`, with nothing patched and standard
# output and standard error on two pipes, so with the user and the container markers of the machine that runs the
# suite. As root outside a container, where Phase 3 is built and verified, it must refuse (spec 4.3, build step 1's
# "Done when"); anywhere else it makes a code. Unlike P3S27's cases, what it tests depends on that machine.
def test_the_command_line_on_the_machine_that_runs_the_suite(tmp_path: Path) -> None:
    result = subprocess.run(
        [sys.executable, "-m", "cairn.server.repair_owner", "new"],
        env=child_env(tmp_path),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=60,
    )
    if os.geteuid() == 0 and not any(os.path.exists(marker) for marker in repair_owner.CONTAINER_MARKERS):
        expect((result.returncode, result.stdout, result.stderr) == (2, b"", ROOT_REFUSAL), "root on a host: refused")
    else:
        expect(result.returncode == 0, "python -m cairn.server.repair_owner new exits 0")
        hash_line_of(result.stdout, made(result.stderr))
