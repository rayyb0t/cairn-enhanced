"""Phase 3 dispatcher tests P3D1-P3D22 (spec 9, 17): the wrapper path of a run that can be extended.

The path choice (P3D1, P3D21, P3D22) runs explore runs through run_explore_task_with_repair with Phase 2's DS5
harness (repair_dispatcher_runs.py: a backend and processes that record every call, a CairnClient stand-in, a fake
repair server) and compares each forward-path run with today's or with Phase 2's, call for call. The build (P3D2-P3D4),
the wait (P3D5, P3D6), kill() and cancel() (P3D7-P3D9), the writer (P3D10), the deadline thread (P3D11, P3D12), the
bodies (P3D13), the snapshot (P3D14), the local command (P3D15), a dispatcher's death (P3D16), the diff allowlist
(P3D17), the task thread's I/O (P3D18) and the log lines (P3D19) are tested against fakes of the Docker API and of the
server, and, for the local mode, against the real wrapper under the real LocalProcess. The container halves of
P3D2-P3D4, and P3D7, are Docker tests in test_repair_deadline_docker.py. P3D20, Phase 2's DS1, DS2, DS3 and DS5, runs
unchanged in Phase 2's test files.

Every suite runs without the opt-in's variables (build plan step 7). A test that needs the opt-in gives
repair/settings.py fresh once-per-process state with monkeypatch.setattr first, then sets the variables with
monkeypatch.setenv, as the autouse fixture and opt_in() below do; both are undone at the test's end. Every value here
is synthetic: the tokens are obviously fake, the ids only names.
"""

from __future__ import annotations

import ast
import json
import logging
import os
import re
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from conftest import FakeLease, make_intent
from repair_deadline_support import WRAPPER_PATH as WRAPPER_FILE
from repair_deadline_support import roles, stand_in
from repair_dispatcher_runs import (
    CLIS,
    CODEX_ID,
    ENDINGS,
    OK_JSON,
    FakeRepairServer,
    RecordingClient,
    RunCapture,
    ScriptedBackend,
    make_token_file,
    normalize,
    repair_server,
    run_config,
    run_project,
    run_records,
    scripts_for,
)
from repair_dispatcher_support import (
    FAKE_REVIEWER_KEY,
    FAKE_TOKEN,
    RecordedRequest,
    Reply,
    bypass_proxies,
    fake_server,
    json_reply,
    reset_repair_process_state,
)
from test_repair_dispatcher_shadow import END_KEYS, LOCATOR_KEYS, REGISTER_KEYS, SPEC_LINES

from cairn.dispatcher.config import DispatchConfig, LocalConfig
from cairn.dispatcher.repair import deadline, housekeeping, session_ids, settings, shadow, transcripts
from cairn.dispatcher.repair.client import RepairRunsClient, SettingsAnswer, SettingsSnapshot
from cairn.dispatcher.repair.deadline import DeadlineBackend, DeadlineProcess, DeadlineRun, DeadlineWriter
from cairn.dispatcher.repair.explore import ObservedBackend, ObservedProcess, run_explore_task_with_repair
from cairn.dispatcher.repair.shadow import ShadowRun
from cairn.dispatcher.runtime.cancellation import TaskCancellation
from cairn.dispatcher.runtime.heartbeat import HeartbeatLease
from cairn.dispatcher.runtime.local_backend import LocalBackend
from cairn.dispatcher.runtime.process import EXEC_KILL_HELPER, ManagedProcess, ProcessResult
from cairn.dispatcher.tasks.common import run_worker_process
from cairn.dispatcher.tasks.explore import run_explore_task
from cairn.dispatcher.workers.registry import get_driver

REPOSITORY = Path(__file__).resolve().parents[2]
CAIRN_SRC = REPOSITORY / "cairn" / "src"
TESTS = Path(__file__).resolve().parent
BASE_REV = "b4f5823"  # <rev> (spec 17): the code Phase 3 is built on; P3D17 diffs the dispatcher against it

APPLY = settings.APPLY_VARIABLE
CAP = settings.MAX_SLICE_VARIABLE
STOP_LINE = f"{1 << 62} 0 end\n"
TIME_FORMAT = "%Y-%m-%dT%H:%M:%SZ"

# GET /repair/settings of a Phase 3 server in apply mode with O9's limits (spec 7.6), and of a Phase 2 server: shadow
# mode, slice 600, every limit 0, no max_extensions_per_intent (server/repair.py's constants at the Phase 2 head).
REVIEW_RULES = {
    "open_fraction": 0.75,
    "close_fraction": 0.8,
    "accept_margin_seconds": 10,
    "min_window_seconds": 350,
    "digest_time_margin_seconds": 5,
    "reviewable_cli_types": ["claudecode", "codex", "pi"],
}
APPLY_ANSWER = {
    "shadow": False,
    "slice_seconds": 900,
    "max_extensions_per_run": 1,
    "max_extended_runs": 2,
    "max_detached_per_project": 0,
    "max_detached_total": 0,
    "max_detached_seconds": 0,
    "review": REVIEW_RULES,
    "roles_configured": {"agent": True, "dispatcher": True},
    "agent_last_seen_at": None,
    "max_extensions_per_intent": 1,
    "apply_requested": True,
    "apply_blocked_by": None,
    "owner_code": "ready",
}
PHASE2_ANSWER = {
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

# Spec 9.13, in its order.
DEADLINE_LINES = SPEC_LINES[-12:]
(
    USED_LINE,
    NOT_USED_LINE,
    EXTENDED_LINE,
    SEALED_LINE,
    SYNC_FAILED_LINE,
    STOP_WRITTEN_LINE,
    STOP_FALLBACK_LINE,
    OVERRUN_LINE,
    WAIT_INLINE_LINE,
    WRITE_FAILED_LINE,
    SETTING_REJECTED_LINE,
    OVER_CAP_LINE,
) = DEADLINE_LINES
SERVER_NOT_CONFIGURED_LINE = "repair shadow server not configured status=%s code=%s"
HOUSEKEEPING_FAILED_LINE = "repair shadow housekeeping failed step=%s error=%s"
RUN_ID_HEX = re.compile(r"\b[0-9a-f]{32}\b")
TIMES = re.compile(r"\b(execute_s|after_s)=[0-9.]+")
# The session record's source is "output" when the reporter's probe found the id while the execute still ran, and
# "final_output" when the end-of-run parse found it instead (repair/shadow.py _probe_once vs _final_session). Which
# one happens is a race between the reporter thread reaching its _watch loop and the task thread's communicate()
# returning, settled by thread scheduling under load and by nothing the opt-in or the snapshot touches: both send
# the server the same register-with-session body (P3D11, P3D13), so the two forward-path runs P3D21 compares (a
# forged snapshot vs none, both without the opt-in) can land on different words though they behave alike. This
# pre-existing Phase 2 reporter race is set aside here, as the run ids and durations above are; it does not loosen
# P3D21 against the mutations it owns: P3M51 (a forged snapshot wrongly takes the wrapper path) still shows in
# run.deadline, the requests and the repair-deadline lines, and P3M56 (a settings fetch without the opt-in) in the
# requests, none of them this word.
SESSION_SOURCE = re.compile(r"(repair shadow session registered\b.*\bsource=)(?:output|final_output)\b")


# --------------------------------------------------------------------------- state, opt-in, snapshot


@pytest.fixture(autouse=True)
def fresh_state(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> Iterator[None]:
    """Fresh once-per-process state of Phase 2 and of the opt-in, the snapshot and the deadline module; no opt-in
    variable; short Phase 2 waits; test servers reached directly; no record holds a secret."""
    reset_repair_process_state(monkeypatch)
    monkeypatch.setattr(settings, "_PROCESS", settings._Process())
    monkeypatch.setattr(deadline, "_PROCESS", deadline._Process())
    monkeypatch.setattr(transcripts, "_reporting", {})
    monkeypatch.setattr(session_ids, "PROBE_INTERVAL_SECONDS", 0.05)
    monkeypatch.setattr(shadow, "RETRY_DELAY_SECONDS", 0.01)
    monkeypatch.setattr(shadow, "TASK_DONE_GRACE_SECONDS", 5)
    for name in (APPLY, CAP):
        monkeypatch.delenv(name, raising=False)
    bypass_proxies(monkeypatch)
    caplog.set_level(logging.DEBUG, logger="cairn")
    yield
    for record in caplog.records:
        text = record.getMessage() + (record.exc_text or "")
        assert FAKE_TOKEN not in text
        assert FAKE_REVIEWER_KEY not in text


def opt_in(monkeypatch: pytest.MonkeyPatch, value: str | None = "1", cap: str | None = None) -> None:
    """The dispatcher started with these variables: fresh state, then the variables, then start_repair_side's read."""
    monkeypatch.setattr(settings, "_PROCESS", settings._Process())
    for name, variable in ((APPLY, value), (CAP, cap)):
        if variable is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, variable)
    settings.read_opt_in()


def take(answer: dict[str, Any] | None = None, **changes: Any) -> None:
    """A settings answer taken into the snapshot, as the housekeeping thread takes one in."""
    snapshot = SettingsSnapshot.model_validate({**(answer or APPLY_ANSWER), **changes})
    settings._PROCESS.snapshot.take(SettingsAnswer("ok", snapshot), settings.max_slice())


def snapshot_of(**changes: Any) -> SettingsSnapshot:
    return SettingsSnapshot.model_validate({**APPLY_ANSWER, **changes})


def deadline_records(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [record for record in caplog.records if str(record.msg).startswith("repair deadline ")]


def lines(caplog: pytest.LogCaptureFixture, fmt: str) -> list[tuple[Any, ...]]:
    return [tuple(record.args or ()) for record in caplog.records if record.msg == fmt]


def wait_for(condition: Callable[[], bool], timeout: float = 10.0, step: float = 0.02) -> bool:
    deadline_at = time.monotonic() + timeout
    while time.monotonic() < deadline_at:
        if condition():
            return True
        time.sleep(step)
    return condition()


# --------------------------------------------------------------------------- the Docker API, faked


def frame(stream: int, data: bytes) -> bytes:
    """One frame of a multiplexed exec stream: 1 stdout, 2 stderr."""
    return bytes([stream, 0, 0, 0]) + len(data).to_bytes(4, "big") + data


class FakeDockerApi:
    """The repair module's own Docker client, as repair/deadline.py uses it: the container's id and its execs, the
    python3 check and the TERM helper. exec_start(socket=True) gives one end of a socketpair holding the exec's frames;
    its stream ends at once, unless the exec hangs (python3_hangs), which keeps it open until close()."""

    def __init__(
        self,
        *,
        container_id: str = "c0ffee",
        python3_exit: int = 0,
        python3_hangs: bool = False,
        term_verdict: str = "killed 1",
    ) -> None:
        self.container_id = container_id
        self.python3_exit = python3_exit
        self.python3_hangs = python3_hangs
        self.term_verdict = term_verdict
        self.term_raises = False
        self.inspect_raises = False
        self.exec_ids: list[str] = []  # other execs of the container (the twin check)
        self.running: dict[str, list[str]] = {}  # exec id -> argv of the container's other running execs
        self.calls: list[tuple[str, str, Any]] = []  # (method, thread, detail)
        self.execs: dict[str, list[str]] = {}
        self._open: list[socket.socket] = []
        self._lock = threading.Lock()

    def _note(self, method: str, detail: Any) -> None:
        with self._lock:
            self.calls.append((method, threading.current_thread().name, detail))

    def checks(self) -> list[list[str]]:
        return [detail for method, _, detail in self.calls if method == "exec_create" and detail[0] == "python3"]

    def helpers(self) -> list[list[str]]:
        return [detail for method, _, detail in self.calls if method == "exec_create" and detail[0] == "timeout"]

    def inspect_container(self, name: str) -> dict[str, Any]:
        self._note("inspect_container", name)
        if self.inspect_raises:
            raise RuntimeError("no such container")
        return {"Id": self.container_id, "Name": f"/{name}", "ExecIDs": [*self.exec_ids, *self.running]}

    def exec_create(self, container: str, command: list[str], **kwargs: Any) -> dict[str, str]:
        self._note("exec_create", list(command))
        if command[: len(EXEC_KILL_HELPER)] == list(EXEC_KILL_HELPER) and self.term_raises:
            raise RuntimeError("the helper exec could not be made")
        with self._lock:
            exec_id = f"exec-{len(self.execs) + 1}"
            self.execs[exec_id] = list(command)
        return {"Id": exec_id}

    def exec_start(self, exec_id: str, **kwargs: Any) -> socket.socket:
        self._note("exec_start", exec_id)
        ours, theirs = socket.socketpair()
        command = self.execs[exec_id]
        if command[0] == "timeout":
            ours.sendall(frame(1, f"cairn-kill: {self.term_verdict}\n".encode()))
            ours.close()
        elif self.python3_hangs:
            self._open.append(ours)
        else:
            ours.close()
        return theirs

    def exec_inspect(self, exec_id: str) -> dict[str, Any]:
        self._note("exec_inspect", exec_id)
        if exec_id in self.running:
            argv = self.running[exec_id]
            return {"Running": True, "ExitCode": None, "ProcessConfig": {"entrypoint": argv[0], "arguments": argv[1:]}}
        command = self.execs.get(exec_id, [])
        if command and command[0] == "python3":
            return {"Running": False, "ExitCode": None if self.python3_hangs else self.python3_exit}
        return {"Running": False, "ExitCode": 0}

    def close(self) -> None:
        for sock in self._open:
            sock.close()


@pytest.fixture
def docker_api(monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeDockerApi]:
    api = FakeDockerApi()
    monkeypatch.setattr(deadline, "_docker_api", lambda: api)
    yield api
    api.close()


# --------------------------------------------------------------------------- the repair server, faked


def server_time(moment: datetime) -> str:
    return moment.strftime(TIME_FORMAT)


@dataclass
class DeadlineServer(FakeRepairServer):
    """FakeRepairServer with the Phase 3 calls: GET /repair/settings, and each run's sync and seal, answered from the
    run's register (started_at = now - started_seconds_ago, deadline_at = started_at + budget, version 1). Every
    request is kept in seen, in order, sync and seal included. settings, sync and seal take queued replies first."""

    settings_replies: list[Reply] = field(default_factory=list)
    settings_default: Reply | None = None
    sync_replies: list[Reply] = field(default_factory=list)
    seal_replies: list[Reply] = field(default_factory=list)
    seen: list[tuple[str, str, Any, float]] = field(default_factory=list)
    runs: dict[str, dict[str, Any]] = field(default_factory=dict)

    def __call__(self, request: RecordedRequest) -> Reply:
        path = request.path.split("?", 1)[0]
        try:
            body = json.loads(request.body) if request.body else None
        except ValueError:
            body = None
        with self._lock:
            self.seen.append((request.method, path, body, time.monotonic()))
        if request.method == "GET" and path == "/repair/settings":
            with self._lock:
                if self.settings_replies:
                    return self.settings_replies.pop(0)
            return self.settings_default or json_reply(200, PHASE2_ANSWER)
        if request.method == "GET" and path == "/projects":
            return json_reply(200, [])
        match = re.fullmatch(r"/repair/runs/([^/]+)/(sync|seal)", path)
        if match is not None:
            return self._deadline_call(match.group(1), match.group(2))
        if request.method == "PUT" and isinstance(body, dict) and "budget_seconds" in body:
            run_id = path.rsplit("/", 1)[1]
            started = datetime.now(UTC).replace(microsecond=0) - timedelta(seconds=round(body["started_seconds_ago"]))
            with self._lock:
                self.runs.setdefault(
                    run_id,
                    {"started": started, "deadline": started + timedelta(seconds=body["budget_seconds"]), "version": 1},
                )
        return super().__call__(request)

    def extend(self, run_id: str, seconds: int) -> None:
        with self._lock:
            run = self.runs[run_id]
            run["deadline"] += timedelta(seconds=seconds)
            run["version"] += 1

    def view(self, run_id: str, state: str = "running") -> dict[str, Any]:
        run = self.runs[run_id]
        now = datetime.now(UTC)
        return {
            "run_id": run_id,
            "state": state,
            "version": run["version"],
            "started_at": server_time(run["started"]),
            "deadline_at": server_time(run["deadline"]),
            "remaining_seconds": int((run["deadline"] - now).total_seconds()),
            "seal_margin_seconds": 10,
            "ceiling_seconds": 2730,
            "applied_version": 1,
            "server_time": server_time(now),
            "window": {
                "number": 1,
                "start_at": server_time(run["started"]),
                "end_at": server_time(run["deadline"]),
                "review_accept_until": server_time(run["deadline"] - timedelta(seconds=10)),
                "reviewable": True,
            },
        }

    def _deadline_call(self, run_id: str, call: str) -> Reply:
        queued = self.sync_replies if call == "sync" else self.seal_replies
        with self._lock:
            if queued:
                return queued.pop(0)
        if run_id not in self.runs:
            return json_reply(404, {"detail": {"code": "run_not_found", "message": "Run not found"}})
        if call == "seal":
            return json_reply(409, {"detail": {"code": "too_early", "message": "the run's cut-off has not passed"}})
        return json_reply(200, self.view(run_id))

    def requests_to(self, path_end: str) -> list[tuple[str, str, Any, float]]:
        with self._lock:
            return [entry for entry in self.seen if entry[1].endswith(path_end)]


@pytest.fixture
def server() -> Iterator[DeadlineServer]:
    with repair_server(DeadlineServer()) as fake:
        yield fake  # type: ignore[misc]


@pytest.fixture
def runs(server: DeadlineServer, monkeypatch: pytest.MonkeyPatch) -> Iterator[RunCapture]:
    """The runs of the test; their reporter threads end before the fake server stops (fixture order)."""
    capture = RunCapture(monkeypatch)
    yield capture
    capture.finish()
    for run in capture.observed:
        thread = getattr(run.deadline, "thread", None)
        if thread is not None:
            thread.join(5)


# --------------------------------------------------------------------------- runs through the DS5 harness


@dataclass
class Run:
    observed: dict[str, Any]
    outcome: str
    backend: Any
    client: RecordingClient
    records: list[tuple[str, int, str]]


def all_records(caplog: pytest.LogCaptureFixture) -> list[tuple[str, int, str]]:
    """Every record of the cairn loggers, repair's included, with run ids and durations set aside."""
    names: dict[str, str] = {}
    found = []
    for record in caplog.records:
        if not record.name.startswith("cairn."):
            continue
        message = TIMES.sub(r"\1=<s>", RUN_ID_HEX.sub("<run>", record.getMessage()))
        found.append((record.name, record.levelno, normalize(message, names)))
    return found


def run_once(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    config: DispatchConfig,
    *,
    repair: bool,
    scripts: list[dict[str, Any]] | None = None,
    backend: Any = None,
    cancelled: bool = False,
    capture: RunCapture | None = None,
) -> Run:
    """One explore run through today's task (repair False) or its Repair version: DS5's run_once, which also keeps
    every cairn record, repair's included, once the run's reporter thread has ended when capture is given."""
    intent = make_intent("i001")
    project = run_project(intent, repair=repair)
    client = RecordingClient(project)
    backend = backend if backend is not None else ScriptedBackend(scripts or [])
    lease = FakeLease()
    monkeypatch.setattr(HeartbeatLease, "for_intent", lambda *_args, **_kwargs: lease)
    cancellation = TaskCancellation()
    if cancelled:
        cancellation.cancel("project stopped")
    task = run_explore_task_with_repair if repair else run_explore_task
    caplog.clear()
    outcome = task(config, client, backend, project, "facts: []\n", intent, config.workers[0], cancellation)
    if capture is not None:
        capture.wait()
    names: dict[str, str] = {}
    observed = {
        "outcome": outcome,
        "backend": normalize(getattr(backend, "log", None), names),
        "client": normalize(client.calls, names),
        "logs": normalize(run_records(caplog), names),
        "lease": (lease.started, lease.stopped),
    }
    return Run(observed, outcome, backend, client, all_records(caplog))


def config_for(cli: str, server: FakeRepairServer, tmp_path: Path, **kwargs: Any) -> DispatchConfig:
    return run_config(cli, server.base_url, make_token_file(tmp_path), tmp_path / "copies", **kwargs)


def bodies_of(server: DeadlineServer, run_id: str) -> list[tuple[str, str, Any]]:
    """The run's requests: (method, the path after the run id, the body)."""
    prefix = f"/repair/runs/{run_id}"
    with server._lock:
        return [(method, path[len(prefix) :], body) for method, path, body, _ in server.seen if path.startswith(prefix)]


def assert_phase2_requests(server: DeadlineServer, run: ShadowRun | None) -> None:
    """Register and /end with Phase 2's exact key sets, and no sync, seal or settings request."""
    assert not server.requests_to("/sync") and not server.requests_to("/seal")
    assert not server.requests_to("/repair/settings")
    if run is None or run.thread is None:
        return
    for method, rest, body in bodies_of(server, run.run_id):
        if method == "PUT":
            assert set(body) == REGISTER_KEYS and set(body["locator"]) == LOCATOR_KEYS
        elif "outcome" in body:
            assert set(body) == {"outcome"}
        else:
            assert rest == "/end" and set(body) == END_KEYS


def make_run(
    config: DispatchConfig,
    *,
    run_id: str = "5f2c9a1e7b3d4c0a9e8d7c6b5a493827",
    cancellation: TaskCancellation | None = None,
) -> ShadowRun:
    worker = config.workers[0]
    execution = config.runtime.execution
    return ShadowRun(
        run_id=run_id,
        config=config,
        project_id="proj_001",
        intent_id="i001",
        worker=worker,
        execution=execution,
        driver=get_driver(worker.type, execution),
        backend=None,
        cancellation=cancellation or TaskCancellation(),
    )


class LineRecorder:
    """A deadline file's writer: every line, in order, with the thread that wrote it; raises while failing is set."""

    def __init__(self) -> None:
        self.lines: list[str] = []
        self.threads: list[str] = []
        self.failing = False
        self.attempts = 0

    def __call__(self, line: str) -> None:
        self.attempts += 1
        if self.failing:
            raise OSError("the archive write failed")
        self.lines.append(line)
        self.threads.append(threading.current_thread().name)


def make_deadline(
    run: ShadowRun,
    *,
    container: bool = True,
    budget: int = 20,
    ceiling: int | None = None,
    margin: int = 10,
    recorder: LineRecorder | None = None,
) -> tuple[DeadlineRun, LineRecorder]:
    recorder = recorder or LineRecorder()
    ceiling = ceiling if ceiling is not None else budget + 60 + 30
    writer = DeadlineWriter(recorder, budget=budget, ceiling=ceiling)
    run_deadline = DeadlineRun(
        run,
        container=container,
        container_name="cairn-dispatch-proj_001",
        path=f"/tmp/cairn-repair/{run.run_id}/deadline",
        budget=budget,
        ceiling=ceiling,
        seal_margin=margin,
        writer=writer,
    )
    return run_deadline, recorder


def strip_deadline_writes(log: list[Any]) -> tuple[list[Any], list[Any]]:
    """A backend log without the wrapper path's writes (paths below /tmp/cairn-repair/), and those writes."""
    writes = [
        entry
        for entry in log
        if entry[0] == "write_text_file" and str(entry[1][1]).startswith(deadline.CONTAINER_FOLDER + "/")
    ]
    return [entry for entry in log if entry not in writes], writes


class FailingWrites(ScriptedBackend):
    """ScriptedBackend whose write_text_file raises, after recording the call, for paths with the given ending."""

    def __init__(self, scripts: list[dict[str, Any]], failing: str) -> None:
        super().__init__(scripts)
        self.failing = failing

    def write_text_file(self, *args: Any, **kwargs: Any) -> None:
        super().write_text_file(*args, **kwargs)
        if str(args[1]).endswith(self.failing):
            raise RuntimeError("failed to write container file")


@pytest.fixture
def mkdtemp_spy(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Every folder made by tempfile.mkdtemp during the test, the wrapper path's private folders among them."""
    made: list[str] = []
    real = tempfile.mkdtemp

    def spy(*args: Any, **kwargs: Any) -> str:
        path = real(*args, **kwargs)
        made.append(path)
        return path

    monkeypatch.setattr(tempfile, "mkdtemp", spy)
    return made


# P3D1 -----------------------------------------------------------------------------------------------------------------

P1_CASES = (
    "shadow_true",
    "per_run_0",
    "extended_runs_0",
    "per_intent_0",
    "no_snapshot_yet",
    "aged_out",
    "phase2_server",
)
P2_P5_CASES = ("not_listed", "not_reviewable_cli", "not_reviewable_budget", "bad_build")
P6_P8_CASES = (
    "no_python3",
    "local_wrapper_not_a_file",
    "local_executable_relative",
    "local_environ_unreadable",
    "local_term_ignored",
    "wrapper_write_failed",
    "first_line_write_failed",
    "local_first_line_write_failed",
    "setup_error",
)
P3D1_ENDINGS = ("success", "timeout_then_conclude", "cancelled")
REASONS = {
    "not_listed": "not_listed",
    "not_reviewable_cli": "not_reviewable",
    "not_reviewable_budget": "not_reviewable",
    "bad_build": "bad_build",
    "no_python3": "no_python3",
    "local_wrapper_not_a_file": "setup_error",
    "local_executable_relative": "setup_error",
    "local_environ_unreadable": "setup_error",
    "local_term_ignored": "setup_error",
    "wrapper_write_failed": "write_failed",
    "first_line_write_failed": "write_failed",
    "local_first_line_write_failed": "write_failed",
    "setup_error": "setup_error",
}


def p1_snapshot(case: str, server: DeadlineServer, monkeypatch: pytest.MonkeyPatch) -> None:
    """The opt-in on, the cap at its default, and a snapshot that fails one of P1's conditions alone."""
    opt_in(monkeypatch)
    if case == "shadow_true":
        take(shadow=True)  # every limit 1: only the shadow condition refuses it (P3M31)
    elif case == "per_run_0":
        take(max_extensions_per_run=0)
    elif case == "extended_runs_0":
        take(max_extended_runs=0)
    elif case == "per_intent_0":
        take(max_extensions_per_intent=0)
    elif case == "aged_out":
        take()
        aged = time.monotonic() + settings.SNAPSHOT_MAX_AGE_SECONDS
        monkeypatch.setattr(settings, "_monotonic", lambda: aged)
    elif case == "phase2_server":
        server.settings_replies.append(json_reply(200, PHASE2_ANSWER))
        settings.refresh_snapshot(RepairRunsClient(server.base_url))
        assert settings._PROCESS.snapshot.snapshot is not None  # a valid answer, taken in
        server.seen.clear()  # the test's own fetch; the runs must send none
    else:
        assert case == "no_snapshot_yet"


@pytest.mark.parametrize("case", P1_CASES + P2_P5_CASES)
def test_the_path_choice(
    case: str,
    server: DeadlineServer,
    runs: RunCapture,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """P3D1, rules P1-P5. Each failing alone gives the forward path: byte for byte Phase 2's run (DS5's comparison
    against today's run, and register and /end with Phase 2's key sets, no sync, seal or settings request). A P1 failure
    logs nothing, but for an apply-mode snapshot that has aged out: `reason=no_snapshot`, once. P2-P5 log their reason,
    once per process."""
    clis: tuple[str, ...] = ("claudecode", "codex", "pi")
    options: dict[str, Any] = {}
    if case in P1_CASES:
        p1_snapshot(case, server, monkeypatch)
    else:
        opt_in(monkeypatch)
        take()
        if case == "not_listed":
            options["projects"] = ["proj_002"]
        elif case == "not_reviewable_cli":
            clis = ("mock",)
        elif case == "not_reviewable_budget":
            options["timeout"] = 300 + 5 * 65 - 1  # runtime.interval 60: margin 65, so the floor is 625 s
    repair_records: list[tuple[str, int, str]] = []
    for cli in clis:
        config = config_for(cli, server, tmp_path, **options)
        if case == "bad_build":
            config.tasks.explore.timeout = 1800.0  # type: ignore[assignment]  # P4 holds; the build's timeout is no int
        for ending in P3D1_ENDINGS:
            cancelled = ending == "cancelled"
            today = run_once(
                monkeypatch, caplog, config, repair=False, scripts=scripts_for(cli, ending), cancelled=cancelled
            )
            with_repair = run_once(
                monkeypatch,
                caplog,
                config,
                repair=True,
                scripts=scripts_for(cli, ending),
                cancelled=cancelled,
                capture=runs,
            )
            assert with_repair.observed == today.observed, (cli, ending)
            run = runs.observed[-1]
            assert run.deadline is None
            assert_phase2_requests(server, run)
            repair_records += [record for record in with_repair.records if "repair deadline" in record[2]]
    if case == "aged_out":
        assert repair_records == [
            (
                "cairn.dispatcher.repair.deadline",
                logging.INFO,
                "repair deadline wrapper not used project=proj_001 intent=i001 run=<run> reason=no_snapshot",
            )
        ]
    elif case in P1_CASES:
        assert repair_records == []
    else:
        assert repair_records == [
            (
                "cairn.dispatcher.repair.deadline",
                logging.INFO,
                f"repair deadline wrapper not used project=proj_001 intent=i001 run=<run> reason={REASONS[case]}",
            )
        ]


@pytest.mark.parametrize("case", (*P6_P8_CASES, "all_hold_container", "all_hold_local"))
def test_the_path_choice_from_the_build(
    case: str,
    server: DeadlineServer,
    runs: RunCapture,
    docker_api: FakeDockerApi,
    mkdtemp_spy: list[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """P3D1, rules P6-P8, each failing alone: the same run from the real build onwards, with before it only the
    python3 check's exec (container), the wrapper and deadline-file writes through the real backend or the private folder
    (removed again), and the lines of spec 9.13 for that reason. All holding gives the wrapper path."""
    local = case.startswith("local_") or case == "all_hold_local"
    execution = "local" if local else "container"
    opt_in(monkeypatch)
    take()
    if case == "no_python3":
        docker_api.python3_exit = 3
    elif case == "local_wrapper_not_a_file":
        monkeypatch.setattr(deadline, "WRAPPER_PATH", str(tmp_path))
    elif case == "local_executable_relative":
        monkeypatch.setattr(sys, "executable", "python3")
    elif case == "local_environ_unreadable":
        monkeypatch.setattr(deadline, "ENVIRON_PATH", str(tmp_path / "no-environ"))
    elif case == "local_first_line_write_failed":

        def refuse(self: Any, line: str) -> None:
            raise OSError("no space left on device")

        monkeypatch.setattr(deadline._LocalFolder, "write_line", refuse)
    elif case == "setup_error":

        def broken() -> str:
            raise RuntimeError("the wrapper's source could not be read")

        monkeypatch.setattr(deadline, "_wrapper_source", broken)
    failing = {"wrapper_write_failed": "/deadline_wrapper.py", "first_line_write_failed": "/deadline"}.get(case)
    previous = signal.getsignal(signal.SIGTERM)
    deadline_lines: list[str] = []
    runs_made = 0
    for cli in ("claudecode", "codex", "pi"):
        config = config_for(cli, server, tmp_path, execution=execution)
        for ending in P3D1_ENDINGS:
            cancelled = ending == "cancelled"
            today = run_once(
                monkeypatch, caplog, config, repair=False, scripts=scripts_for(cli, ending), cancelled=cancelled
            )
            backend = (
                FailingWrites(scripts_for(cli, ending), failing)
                if failing
                else ScriptedBackend(scripts_for(cli, ending))
            )
            if case == "local_term_ignored":
                signal.signal(signal.SIGTERM, signal.SIG_IGN)
            try:
                with_repair = run_once(
                    monkeypatch, caplog, config, repair=True, backend=backend, cancelled=cancelled, capture=runs
                )
            finally:
                signal.signal(signal.SIGTERM, previous)
            runs_made += 1
            deadline_lines += [message for name, _, message in with_repair.records if name.endswith("repair.deadline")]
            run = runs.observed[-1]
            builds = [entry for entry in backend.log if entry[0] == "build_exec_process"]
            if case.startswith("all_hold"):
                assert isinstance(run.deadline, DeadlineRun)
                command = builds[0][1][2]
                if local:
                    assert command[:4] == [sys.executable, "-I", "-S", deadline.WRAPPER_PATH]
                else:
                    assert command[:5] == [
                        "python3",
                        "-I",
                        "-S",
                        f"/tmp/cairn-repair/{run.run_id}/deadline_wrapper.py",
                        "--sigcont",
                    ]
                register = next(body for method, _, body in bodies_of(server, run.run_id) if method == "PUT")
                assert register["ceiling_seconds"] == 1800 + 900 + 30 and register["seal_margin_seconds"] == 65
                continue
            assert run.deadline is None
            kept, writes = strip_deadline_writes(backend.log)
            assert normalize(kept, {}) == today.observed["backend"], (cli, ending)
            for key in ("outcome", "client", "logs", "lease"):
                assert with_repair.observed[key] == today.observed[key], (key, cli, ending)
            assert_phase2_requests(server, run)
            folder = f"/tmp/cairn-repair/{run.run_id}"
            expected_writes = {
                "wrapper_write_failed": [f"{folder}/deadline_wrapper.py"],
                "first_line_write_failed": [f"{folder}/deadline_wrapper.py", f"{folder}/deadline"],
            }.get(case, [])
            assert [entry[1][1] for entry in writes] == expected_writes
            if writes:  # every write comes before the build, through the real backend
                assert backend.log.index(writes[-1]) < backend.log.index(builds[0])
    if case.startswith("all_hold"):
        used = (
            "repair deadline wrapper used project=proj_001 intent=i001 worker=w1 run=<run> budget=1800s ceiling=2730s"
        )
        stop = "repair deadline stop written project=proj_001 intent=i001 run=<run> cause=cancel"
        assert deadline_lines.count(f"{used} margin=65s") == runs_made
        # The cancelled runs end through the stop line in a container; locally cancel() is passed straight on.
        assert [line for line in deadline_lines if not line.startswith(used)] == ([] if local else [stop] * 3)
        return
    # The lines of spec 9.13 for the reason: "wrapper not used" once per process, and for P7 the write's kind once per
    # run; nothing else of the deadline module.
    not_used = f"repair deadline wrapper not used project=proj_001 intent=i001 run=<run> reason={REASONS[case]}"
    kind = {"wrapper_write_failed": "wrapper"}.get(case, "first_line")
    write_failed = f"repair deadline write failed project=proj_001 intent=i001 run=<run> kind={kind} error="
    if REASONS[case] == "write_failed":
        assert deadline_lines[0].startswith(write_failed) and deadline_lines[1] == not_used
        assert [line for line in deadline_lines if line != not_used] == [deadline_lines[0]] * runs_made
        assert deadline_lines.count(not_used) == 1
    else:
        assert deadline_lines == [not_used]
    # The python3 check: one exec for the container, its result kept by the container's id.
    assert len(docker_api.checks()) == (0 if local else 1)
    # The private folders the wrapper path made are removed again; the local P6 cases made none.
    made = [path for path in mkdtemp_spy if Path(path).name.startswith("cairn-repair-")]
    assert [path for path in made if os.path.exists(path)] == []
    assert len(made) == (runs_made if case == "local_first_line_write_failed" else 0)


def run_housekeeping(config: DispatchConfig, monkeypatch: pytest.MonkeyPatch, passes: int) -> int:
    """The real housekeeping thread, started as the dispatcher starts it (start_repair_side), with passes 0.05 s apart,
    stopped after at least `passes` passes; how many passes it made."""
    stop = threading.Event()
    monkeypatch.setattr(housekeeping, "_STOP", stop)
    monkeypatch.setattr(housekeeping, "HOUSEKEEPING_INTERVAL_SECONDS", 0.05)
    count = [0]
    real = housekeeping.remove_copies

    def counting(*args: Any) -> None:
        count[0] += 1
        real(*args)

    monkeypatch.setattr(housekeeping, "remove_copies", counting)
    before = set(threading.enumerate())
    housekeeping.start_repair_side(config)
    [thread] = [item for item in threading.enumerate() if item.name == housekeeping.THREAD_NAME and item not in before]
    try:
        assert wait_for(lambda: count[0] >= passes)
    finally:
        stop.set()
        thread.join(10)
    assert not thread.is_alive()
    return count[0]


def by_thread(records: list[logging.LogRecord]) -> dict[str, list[tuple[str, int, str]]]:
    """The cairn records of each thread, in order (two threads' records may interleave either way)."""
    names: dict[str, str] = {}
    found: dict[str, list[tuple[str, int, str]]] = {}
    for record in records:
        if record.name.startswith("cairn."):
            message = TIMES.sub(r"\1=<s>", RUN_ID_HEX.sub("<run>", record.getMessage()))
            message = SESSION_SOURCE.sub(r"\1<from_output>", message)
            found.setdefault(record.threadName or "", []).append(
                (record.name, record.levelno, normalize(message, names))
            )
    return found


def timing_free_requests(server: DeadlineServer, run: ShadowRun | None) -> list[tuple[str, str, Any]]:
    if run is None:
        return []
    shaped = []
    for method, rest, body in bodies_of(server, run.run_id):
        body = dict(body or {})
        for key in ("started_seconds_ago", "exited_seconds_ago"):
            if key in body:
                body[key] = "<seconds>"
        if "locator" in body:
            locator = dict(body["locator"])
            locator["dispatcher_started_at"] = "<time>"
            locator["prompt_marker"] = re.sub(r"[0-9a-f]{12}", "<hex>", str(locator["prompt_marker"]))
            body["locator"] = locator
        shaped.append((method, rest, normalize(body, {})))
    return shaped


# P3D21 ----------------------------------------------------------------------------------------------------------------

WITHOUT_OPT_IN = {"unset": None, "zero": "0", "true": "true", "yes": "yes", "empty": ""}


@pytest.mark.parametrize("value", WITHOUT_OPT_IN)
def test_no_wrapper_path_without_the_opt_in(
    value: str,
    server: DeadlineServer,
    runs: RunCapture,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """P3D21. Without the opt-in (unset, or 0, true, yes or empty), the housekeeping thread sends no GET /repair/settings
    though the server would answer it with a forged apply-mode body, at its start or on later passes (P3M56); and with
    that body put into the snapshot, as if taken in, each of DS5's 4 CLIs x 9 endings takes the forward path: its backend
    and process calls, its requests and every record, the repair module's included, equal those of the same run with
    no snapshot at all, and no line of spec 9.13 is logged (P3M51)."""
    opt_in(monkeypatch, WITHOUT_OPT_IN[value])
    assert not settings.opt_in()
    assert APPLY not in os.environ and CAP not in os.environ
    server.settings_default = json_reply(200, APPLY_ANSWER)
    passes = run_housekeeping(config_for("codex", server, tmp_path / "hk"), monkeypatch, passes=3)
    assert passes >= 3
    assert server.requests_to("/repair/settings") == []
    for cli in CLIS:
        config = config_for(cli, server, tmp_path)
        for ending in ENDINGS:
            pair = []
            for forged in (True, False):
                monkeypatch.setattr(settings._PROCESS, "snapshot", settings._Snapshot())
                if forged:
                    take()
                    assert settings._PROCESS.snapshot.snapshot is not None
                reset_repair_process_state(monkeypatch)
                monkeypatch.setattr(transcripts, "_reporting", {})
                caplog.clear()
                result = run_once(
                    monkeypatch,
                    caplog,
                    config,
                    repair=True,
                    scripts=scripts_for(cli, ending),
                    cancelled=ending == "cancelled",
                    capture=runs,
                )
                run = runs.observed[-1]
                assert run.deadline is None
                pair.append((result, by_thread(caplog.records), timing_free_requests(server, run)))
            (forged_run, forged_records, forged_requests), (plain_run, plain_records, plain_requests) = pair
            assert forged_run.observed == plain_run.observed, (cli, ending)
            assert forged_records == plain_records, (cli, ending)
            assert forged_requests == plain_requests, (cli, ending)
            assert not any("repair deadline" in message for thread in forged_records.values() for *_, message in thread)
    assert_phase2_requests(server, None)


def test_by_thread_sets_aside_the_session_source_race() -> None:
    """P3D21 compares two forward-path runs record for record; by_thread must set aside the one field that a
    pre-existing Phase 2 reporter race decides and nothing the opt-in or snapshot touches: whether the session id
    was found while the execute ran (source=output) or by the end-of-run parse (source=final_output); both send the
    same id (SESSION_SOURCE). It must set aside no more: argv stays distinct, and a repair-deadline line (how P3M51
    shows) is never rewritten."""

    def record(message: str) -> logging.LogRecord:
        made = logging.LogRecord("cairn.dispatcher.repair.shadow", logging.INFO, __file__, 1, message, None, None)
        made.threadName = "repair-shadow-proj_001-i001"
        return made

    session = "repair shadow session registered project=proj_001 intent=i001 worker=w1 run={} source={} after_s=0.1"
    output = by_thread([record(session.format("a" * 32, "output"))])
    final = by_thread([record(session.format("b" * 32, "final_output"))])
    argv = by_thread([record(session.format("c" * 32, "argv"))])
    assert output == final  # the race is set aside (run ids differ too, already normalized to <run>)
    assert output != argv  # argv is a stable product fact, left distinct
    deadline_line = "repair deadline wrapper used project=proj_001 intent=i001 worker=w1 run=abc budget=1800s"
    assert by_thread([record(deadline_line)])["repair-shadow-proj_001-i001"][0][2] == deadline_line


# P3D22 ----------------------------------------------------------------------------------------------------------------

SLICE_CAP_CASES = (
    "over_cap_901",
    "over_cap_7200",
    "replaced_by_over_cap",
    "cap_1200",
    "cap_59",
    "cap_7201",
    "cap_plus_900",
    "cap_0900",
    "cap_abc",
)


@pytest.mark.parametrize("case", SLICE_CAP_CASES)
def test_the_slice_cap(
    case: str,
    server: DeadlineServer,
    runs: RunCapture,
    docker_api: FakeDockerApi,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """P3D22. With the opt-in on and the cap at its default, an answer with shadow false and slice 901 or 7200 keeps
    every run on the forward path, byte for byte as in P3D1: no run on the wrapper path, no slice cut down to the cap
    (P3M52); the housekeeping thread logs `snapshot over cap` once while the same answer repeats, and again after an
    answer with another slice. An apply-mode snapshot with slice 900 is replaced by an over-cap answer, so the next run
    takes the forward path. With the cap set to 1200, slice 1200 is taken and the ceiling is budget + 1230 s. A cap of
    59, 7201, +900, 0900 or abc logs `setting rejected` once and leaves the opt-in off."""
    if case.startswith("cap_") and case != "cap_1200":
        value = {"cap_59": "59", "cap_7201": "7201", "cap_plus_900": "+900", "cap_0900": "0900", "cap_abc": "abc"}[case]
        opt_in(monkeypatch, "1", value)
        assert not settings.opt_in()
        assert lines(caplog, SETTING_REJECTED_LINE) == [(CAP,)]
        assert all(value not in record.getMessage() for record in caplog.records)
        settings.read_opt_in()  # read once per process: a second start reads nothing
        assert lines(caplog, SETTING_REJECTED_LINE) == [(CAP,)]
        server.settings_default = json_reply(200, APPLY_ANSWER)
        run_housekeeping(config_for("codex", server, tmp_path / "hk"), monkeypatch, passes=2)
        assert server.requests_to("/repair/settings") == []  # the opt-in is off: no fetch
        take()
        config = config_for("codex", server, tmp_path)
        run_once(monkeypatch, caplog, config, repair=True, scripts=scripts_for("codex", "success"), capture=runs)
        assert runs.observed[-1].deadline is None
        assert deadline_records(caplog) == []
        return
    if case == "cap_1200":
        opt_in(monkeypatch, "1", "1200")
        assert settings.opt_in() and settings.max_slice() == 1200
        take(slice_seconds=1200)
        config = config_for("codex", server, tmp_path)
        result = run_once(
            monkeypatch, caplog, config, repair=True, scripts=scripts_for("codex", "success"), capture=runs
        )
        [build] = [entry for entry in result.backend.log if entry[0] == "build_exec_process"]
        assert build[2] == {"timeout_seconds": 1800 + 1230}
        assert isinstance(runs.observed[-1].deadline, DeadlineRun)
        assert lines(caplog, OVER_CAP_LINE) == []
        return
    opt_in(monkeypatch)
    assert settings.max_slice() == 900
    over = 901 if case == "over_cap_901" else 7200
    if case == "replaced_by_over_cap":
        take()  # slice 900, in hand
        config = config_for("codex", server, tmp_path)
        run_once(monkeypatch, caplog, config, repair=True, scripts=scripts_for("codex", "success"), capture=runs)
        assert isinstance(runs.observed[-1].deadline, DeadlineRun)
        caplog.clear()
        take(slice_seconds=over)
        assert lines(caplog, OVER_CAP_LINE) == [(over, 900)]
        run_once(monkeypatch, caplog, config, repair=True, scripts=scripts_for("codex", "success"), capture=runs)
        assert runs.observed[-1].deadline is None
        return
    # The housekeeping thread, passes 0.05 s apart: the same over-cap answer three times, then another slice, then
    # the first again. One WARNING per change of the refused slice.
    other = 7000 if over == 7200 else 1000
    answers = [over] * 3 + [other] * 2 + [over] * 2
    server.settings_replies.extend(json_reply(200, {**APPLY_ANSWER, "slice_seconds": slice_}) for slice_ in answers)
    server.settings_default = json_reply(200, {**APPLY_ANSWER, "slice_seconds": over})
    caplog.clear()
    run_housekeeping(config_for("codex", server, tmp_path / "hk"), monkeypatch, passes=len(answers))
    assert len(server.requests_to("/repair/settings")) >= len(answers)
    assert lines(caplog, OVER_CAP_LINE) == [(over, 900), (other, 900), (over, 900)]
    assert settings._PROCESS.snapshot.snapshot is not None
    assert settings._PROCESS.snapshot.snapshot.slice_seconds == over  # kept as it came, never cut down to the cap
    assert settings.wrapper_snapshot() == (None, None)
    for cli in ("claudecode", "codex", "pi"):
        config = config_for(cli, server, tmp_path)
        for ending in P3D1_ENDINGS:
            cancelled = ending == "cancelled"
            today = run_once(
                monkeypatch, caplog, config, repair=False, scripts=scripts_for(cli, ending), cancelled=cancelled
            )
            with_repair = run_once(
                monkeypatch,
                caplog,
                config,
                repair=True,
                scripts=scripts_for(cli, ending),
                cancelled=cancelled,
                capture=runs,
            )
            assert with_repair.observed == today.observed, (cli, ending)
            assert runs.observed[-1].deadline is None
            assert [record for record in with_repair.records if "repair deadline" in record[2]] == []
    assert docker_api.calls == []


# P3D2 -----------------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("execution", ["container", "local"])
def test_the_build(
    execution: str,
    server: DeadlineServer,
    runs: RunCapture,
    docker_api: FakeDockerApi,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """P3D2. The execute's exact argv in each mode, --sigcont in container mode only; timeout_seconds the ceiling,
    budget + 1 x 900 + 0 + its 30 s margin (P3M33); every other argument as run_worker_process passed it, never
    kill_after_seconds; note_execute gets the original argv and budget, so Claude Code's --session-id is registered
    (P3M18); the conclude's build untouched."""
    opt_in(monkeypatch)
    take()
    config = config_for("claudecode", server, tmp_path, execution=execution)
    scripts = scripts_for("claudecode", "timeout_then_conclude")
    today = run_once(monkeypatch, caplog, config, repair=False, scripts=scripts)
    with_repair = run_once(
        monkeypatch,
        caplog,
        config,
        repair=True,
        scripts=scripts_for("claudecode", "timeout_then_conclude"),
        capture=runs,
    )
    run = runs.observed[-1]
    assert isinstance(run.deadline, DeadlineRun)
    today_builds = [entry for entry in today.backend.log if entry[0] == "build_exec_process"]
    builds = [entry for entry in with_repair.backend.log if entry[0] == "build_exec_process"]
    assert len(builds) == len(today_builds) == 2
    (_, args, kwargs), (_, today_args, today_kwargs) = builds[0], today_builds[0]
    if execution == "container":
        folder = f"/tmp/cairn-repair/{run.run_id}"
        wrapper = ["python3", "-I", "-S", f"{folder}/deadline_wrapper.py", "--sigcont", f"{folder}/deadline"]
    else:
        wrapper = [sys.executable, "-I", "-S", str(WRAPPER_FILE), run.deadline.path]
        assert Path(run.deadline.path).parent.name.startswith("cairn-repair-")
        assert os.path.isabs(sys.executable) and os.path.isabs(deadline.WRAPPER_PATH)
    assert args[2][: len(wrapper) + 2] == [*wrapper, "1800", "--"]
    original = args[2][len(wrapper) + 2 :]
    assert normalize(original, {}) == normalize(today_args[2], {})  # today's argv, its own session id aside
    session = original[original.index("--session-id") + 1]
    assert normalize(args[:2], {}) == normalize(today_args[:2], {})  # container name and env, positional as passed
    assert today_kwargs == {"timeout_seconds": 1800}
    assert kwargs == {"timeout_seconds": 1800 + 1 * 900 + 0 + 30}  # the ceiling; no kill_after_seconds
    assert run.budget_seconds == 1800 and run.argv_session == session
    register = next(body for method, _, body in bodies_of(server, run.run_id) if method == "PUT")
    assert register["session_id"] == session and register["budget_seconds"] == 1800
    assert normalize(builds[1], {}) == normalize(today_builds[1], {})  # the conclude, forwarded untouched
    assert not isinstance(builds[1], DeadlineProcess)


def test_the_build_keeps_every_other_argument(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """P3D2. Called with every argument by keyword, kill_after_seconds among them, the real backend gets the same call
    with only command and timeout_seconds changed."""
    opt_in(monkeypatch)
    take()
    config = run_config(
        "codex", "http://127.0.0.1:9", make_token_file(tmp_path), tmp_path / "copies", execution="local"
    )
    calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    class Recording:
        def build_exec_process(self, *args: Any, **kwargs: Any) -> Any:
            calls.append((args, kwargs))
            return SimpleNamespace(command=kwargs.get("command"))

    backend = DeadlineBackend(Recording(), make_run(config), snapshot_of())  # type: ignore[arg-type]
    env = {"A": "1"}
    process = backend.build_exec_process(
        container_name=str(tmp_path), env=env, command=["codex", "exec"], timeout_seconds=600, kill_after_seconds=7
    )
    assert backend.deadline is not None
    request_close = backend.deadline.writer.close
    try:
        check_every_other_argument(process, backend, calls, env, tmp_path)
    finally:
        request_close()


def check_every_other_argument(
    process: Any,
    backend: DeadlineBackend,
    calls: list[tuple[tuple[Any, ...], dict[str, Any]]],
    env: dict[str, str],
    tmp_path: Path,
) -> None:
    assert isinstance(process, DeadlineProcess)
    [(args, kwargs)] = calls
    assert args == ()
    assert kwargs == {
        "container_name": str(tmp_path),
        "env": env,
        "command": [
            sys.executable,
            "-I",
            "-S",
            deadline.WRAPPER_PATH,
            backend.deadline.path,
            "600",
            "--",
            "codex",
            "exec",
        ],  # type: ignore[union-attr]
        "timeout_seconds": 600 + 900 + 30,
        "kill_after_seconds": 7,
    }


# P3D3 -----------------------------------------------------------------------------------------------------------------


def test_the_deadline_files(
    server: DeadlineServer,
    runs: RunCapture,
    docker_api: FakeDockerApi,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """P3D3, container: /tmp/cairn-repair/<run_id>/deadline_wrapper.py and deadline, the wrapper's text and the first
    line `1 <budget> end`, written through the real backend before the build, never taken for the prompt marker."""
    opt_in(monkeypatch)
    take()
    config = config_for("codex", server, tmp_path)
    result = run_once(monkeypatch, caplog, config, repair=True, scripts=scripts_for("codex", "success"), capture=runs)
    run = runs.observed[-1]
    folder = f"/tmp/cairn-repair/{run.run_id}"
    log = result.backend.log
    build = next(index for index, entry in enumerate(log) if entry[0] == "build_exec_process")
    assert log[build - 2 : build] == [
        (
            "write_text_file",
            ("cairn-dispatch-proj_001", f"{folder}/deadline_wrapper.py", WRAPPER_FILE.read_text("utf-8")),
            {},
        ),
        ("write_text_file", ("cairn-dispatch-proj_001", f"{folder}/deadline", "1 1800 end\n"), {}),
    ]
    marker = log[build - 3][1][1]
    assert re.fullmatch(r"/tmp/cairn-prompts/explore_execute-[0-9a-f]{12}/graph\.yaml", marker)
    assert run.prompt_marker == marker


class QuickProcess:
    """A process that ends as soon as communicate is called, or when released."""

    def __init__(self, result: ProcessResult | None = None, *, hold: bool = False) -> None:
        self.result = result or ProcessResult(returncode=124, stdout="out", stderr="err")
        self.released = threading.Event()
        if not hold:
            self.released.set()
        self.calls: list[tuple[Any, ...]] = []
        self.command = ["timeout", "-k", "5s", "60s", "python3"]
        self._exec_id = "exec-run"

    def start(self) -> None:
        self.calls.append(("start",))

    def communicate(self, timeout: float | None) -> ProcessResult:
        self.calls.append(("communicate", timeout, threading.current_thread().name))
        self.released.wait(60)
        return self.result

    def kill(self) -> None:
        self.calls.append(("kill", threading.current_thread().name))

    def cancel(self, reason: str) -> None:
        self.calls.append(("cancel", reason, threading.current_thread().name))


class QuickBackend:
    def __init__(self, process: Any = None) -> None:
        self.process = process or QuickProcess()
        self.builds: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    def build_exec_process(self, *args: Any, **kwargs: Any) -> Any:
        self.builds.append((args, kwargs))
        return self.process

    def write_text_file(self, *args: Any, **kwargs: Any) -> None:
        return None


def test_the_local_deadline_folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """P3D3, local: a mkdtemp folder (0700); the line written to deadline.tmp, opened O_CREAT | O_EXCL | O_WRONLY |
    O_NOFOLLOW relative to the folder's descriptor, then moved over the deadline file with os.replace and both dir_fds;
    a symlink planted at the line's temporary name is not followed; the folder removed after the run."""
    opt_in(monkeypatch)
    take()
    config = run_config(
        "codex", "http://127.0.0.1:9", make_token_file(tmp_path), tmp_path / "copies", execution="local"
    )
    opens: list[tuple[str, int, Any]] = []
    replaces: list[tuple[Any, ...]] = []
    real_open, real_replace = os.open, os.replace

    def spy_open(path: Any, flags: int, *args: Any, **kwargs: Any) -> int:
        opens.append((os.fsdecode(path), flags, kwargs.get("dir_fd")))
        return real_open(path, flags, *args, **kwargs)

    def spy_replace(source: Any, target: Any, **kwargs: Any) -> None:
        replaces.append((source, target, kwargs.get("src_dir_fd"), kwargs.get("dst_dir_fd")))
        real_replace(source, target, **kwargs)

    monkeypatch.setattr(os, "open", spy_open)
    monkeypatch.setattr(os, "replace", spy_replace)
    run = make_run(config)
    inner = QuickProcess(hold=True)
    backend = DeadlineBackend(QuickBackend(inner), run, snapshot_of())  # type: ignore[arg-type]
    process = backend.build_exec_process(str(tmp_path), {}, ["codex", "exec"], timeout_seconds=1800)
    run_deadline = backend.deadline
    assert isinstance(process, DeadlineProcess) and run_deadline is not None
    try:
        folder = Path(run_deadline.path).parent
        assert folder.name.startswith("cairn-repair-") and folder.parent == Path(tempfile.gettempdir())
        assert stat.S_IMODE(folder.stat().st_mode) == 0o700
        assert (folder / "deadline").read_text() == "1 1800 end\n"
        [line_open] = [entry for entry in opens if entry[0] == "deadline.tmp"]
        expected = os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW
        assert line_open[1] & expected == expected and line_open[2] is not None
        assert replaces == [("deadline.tmp", "deadline", line_open[2], line_open[2])]
        # A symlink planted at the temporary name: the write fails, and nothing is written through it.
        victim = tmp_path / "victim"
        victim.write_text("untouched")
        (folder / "deadline.tmp").symlink_to(victim)
        with pytest.raises(FileExistsError):
            run_deadline.writer.write_extension(2, 2700)
        assert victim.read_text() == "untouched" and (folder / "deadline").read_text() == "1 1800 end\n"
        assert run_deadline.writer.version == 1 and run_deadline.writer.offset == 1800
        (folder / "deadline.tmp").unlink()
        assert run_deadline.writer.write_extension(2, 2700)
        assert (folder / "deadline").read_text() == "2 2700 end\n"
        process.start()
        inner.released.set()
        process.communicate(None)
    finally:
        run_deadline.writer.close()  # also when an assertion above failed
    assert not folder.exists()  # removed once the execute has ended


def test_the_local_deadline_folder_goes_when_start_raises(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """P3D3, local: the folder is removed at once if start() raises."""
    opt_in(monkeypatch)
    take()
    config = run_config(
        "codex", "http://127.0.0.1:9", make_token_file(tmp_path), tmp_path / "copies", execution="local"
    )

    class Unstartable(QuickProcess):
        def start(self) -> None:
            raise FileNotFoundError("codex")

    backend = DeadlineBackend(QuickBackend(Unstartable()), make_run(config), snapshot_of())  # type: ignore[arg-type]
    process = backend.build_exec_process(str(tmp_path), {}, ["codex", "exec"], timeout_seconds=1800)
    folder = Path(backend.deadline.path).parent  # type: ignore[union-attr]
    assert folder.exists()
    with pytest.raises(FileNotFoundError):
        process.start()
    assert not folder.exists()


# P3D4 -----------------------------------------------------------------------------------------------------------------


def test_the_python3_check(
    server: DeadlineServer,
    runs: RunCapture,
    docker_api: FakeDockerApi,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """P3D4. The check, spec 9.10's exec, is made once per container id; a new id under the same name is checked
    again (P3M29); a failing or slow check gives the forward path, with one INFO line."""
    assert deadline.PYTHON3_CHECK == (
        "python3",
        "-I",
        "-S",
        "-c",
        "import errno, os, resource, signal, stat, subprocess, sys, time; open('/proc/self/environ', 'rb').read(); "
        "sys.exit(0 if sys.version_info >= (3, 8) else 3)",
    )
    assert deadline.PYTHON3_CHECK_SECONDS == 10
    opt_in(monkeypatch)
    take()
    config = config_for("codex", server, tmp_path)

    deadline_lines: list[str] = []

    def one_run() -> ShadowRun:
        result = run_once(
            monkeypatch, caplog, config, repair=True, scripts=scripts_for("codex", "success"), capture=runs
        )
        deadline_lines.extend(message for name, _, message in result.records if name.endswith("repair.deadline"))
        return runs.observed[-1]

    assert isinstance(one_run().deadline, DeadlineRun)
    assert isinstance(one_run().deadline, DeadlineRun)
    assert docker_api.checks() == [list(deadline.PYTHON3_CHECK)]  # once for this container's id
    assert [detail for method, _, detail in docker_api.calls if method == "inspect_container"] == [
        "cairn-dispatch-proj_001"
    ] * 2
    docker_api.container_id = "c0ffee-again"  # the container made again under the same name
    assert isinstance(one_run().deadline, DeadlineRun)
    assert len(docker_api.checks()) == 2
    # A failing check, then a slow one: the forward path for that container's runs, the reason logged once.
    docker_api.container_id, docker_api.python3_exit = "failing", 3
    deadline_lines.clear()
    assert one_run().deadline is None
    docker_api.container_id, docker_api.python3_hangs = "slow", True
    monkeypatch.setattr(deadline, "PYTHON3_CHECK_SECONDS", 0.3)
    started = time.monotonic()
    assert one_run().deadline is None
    assert time.monotonic() - started < 5
    assert len(docker_api.checks()) == 4
    assert one_run().deadline is None  # its result kept for that id: no further check
    assert len(docker_api.checks()) == 4
    assert deadline_lines == [
        "repair deadline wrapper not used project=proj_001 intent=i001 run=<run> reason=no_python3"
    ]


# P3D5 -----------------------------------------------------------------------------------------------------------------


def started_process(inner: Any, *, container: bool = False, budget: int = 20) -> tuple[DeadlineProcess, ShadowRun]:
    config = run_config("codex", "http://127.0.0.1:9", Path("/nonexistent/token"), Path("/nonexistent/copies"))
    run = make_run(config)
    run_deadline, _ = make_deadline(run, container=container, budget=budget)
    process = DeadlineProcess(inner, run, run_deadline)
    process.start()
    return process, run


class Finished:
    def __init__(self, run: ShadowRun) -> None:
        self.results: list[Any] = []
        real = run.execute_finished

        def spy(result: Any) -> None:
            self.results.append(result)
            real(result)

        run.execute_finished = spy  # type: ignore[method-assign]


def test_the_wait(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    """P3D5. The inner result returned at once when ready; an inner exception re-raised on the task thread; the
    caller's timeout ignored (the one inner call is communicate(ceiling + 15)); cancelled and its reason set when the
    pass-through's cancel() came first; a helper thread that cannot start: the inner call made on the task thread, one
    `repair deadline wait inline` WARNING per process, the real result returned and no exception (P3M41)."""
    inner = QuickProcess(ProcessResult(returncode=0, stdout="o", stderr="e"))
    process, run = started_process(inner)
    finished = Finished(run)
    began = time.monotonic()
    result = process.communicate(timeout=1.0)
    assert time.monotonic() - began < 0.5
    assert result == ProcessResult(returncode=0, stdout="o", stderr="e")
    assert finished.results == [result]
    [call] = [entry for entry in inner.calls if entry[0] == "communicate"]
    assert call[1] == 20 + 60 + 30 + 15 and call[2].startswith("repair-wait-")

    class Failing(QuickProcess):
        def communicate(self, timeout: float | None) -> ProcessResult:
            raise RuntimeError("exec stream broke")

    process, run = started_process(Failing())
    finished = Finished(run)
    with pytest.raises(RuntimeError, match="exec stream broke"):
        process.communicate(timeout=1.0)
    assert finished.results == []

    slow = QuickProcess(hold=True)
    process, run = started_process(slow)
    threading.Timer(0.6, slow.released.set).start()
    began = time.monotonic()
    result = process.communicate(timeout=0.01)
    assert time.monotonic() - began >= 0.55 and result.returncode == 124

    cancelled_inner = QuickProcess(hold=True)
    process, run = started_process(cancelled_inner)
    finished = Finished(run)
    process.cancel("stopped")
    cancelled_inner.released.set()
    result = process.communicate(timeout=1.0)
    assert (result.cancelled, result.cancel_reason, result.returncode) == (True, "stopped", 124)
    assert ("cancel", "stopped", "MainThread") in cancelled_inner.calls  # locally passed straight on
    assert finished.results == [result]

    real_start = threading.Thread.start

    def refuse_helpers(self: threading.Thread) -> None:
        if self.name.startswith("repair-wait-"):
            raise RuntimeError("can't start new thread")
        real_start(self)

    monkeypatch.setattr(threading.Thread, "start", refuse_helpers)
    caplog.clear()
    for _ in range(2):
        inline = QuickProcess(ProcessResult(returncode=3, stdout="x", stderr=""))
        process, run = started_process(inline)
        finished = Finished(run)
        result = process.communicate(timeout=1.0)
        assert result == ProcessResult(returncode=3, stdout="x", stderr="")
        assert [entry[2] for entry in inline.calls if entry[0] == "communicate"] == ["MainThread"]
        assert finished.results == [result]
    assert lines(caplog, WAIT_INLINE_LINE) == [("proj_001", "i001", run.run_id)]


# P3D8 -----------------------------------------------------------------------------------------------------------------


def container_process(
    inner: Any, *, budget: int = 20, recorder: LineRecorder | None = None
) -> tuple[DeadlineProcess, ShadowRun, DeadlineRun, LineRecorder]:
    config = run_config("codex", "http://127.0.0.1:9", Path("/nonexistent/token"), Path("/nonexistent/copies"))
    run = make_run(config)
    run_deadline, recorder = make_deadline(run, container=True, budget=budget, recorder=recorder)
    process = DeadlineProcess(inner, run, run_deadline)
    process.start()
    return process, run, run_deadline, recorder


def communicate_in_background(process: DeadlineProcess) -> tuple[threading.Thread, list[ProcessResult]]:
    results: list[ProcessResult] = []
    thread = threading.Thread(target=lambda: results.append(process.communicate(None)), name="task", daemon=True)
    thread.start()
    return thread, results


def timed(call: Callable[[], Any]) -> float:
    began = time.monotonic()
    call()
    return time.monotonic() - began


def stop_thread_names() -> list[str]:
    return [thread.name for thread in threading.enumerate() if thread.name.startswith("repair-stop-")]


def test_cancel_never_blocks_the_main_loop(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    """P3D8, container mode. cancel() returns in under 50 ms and starts the stop sequence on its own thread (P3M3);
    repeated calls are no-ops; the stop thread writes the stop line, waits for the inner call and passes cancel on with
    the first reason; the task ends cancelled; a kill() after the sequence starts nothing. A stop thread that cannot
    start: the stop line written inline, no inner.cancel inline, and the next call starts the thread, which carries on
    from the line already written."""
    inner = QuickProcess(hold=True)
    process, run, _, recorder = container_process(inner)
    task, results = communicate_in_background(process)
    assert timed(lambda: process.cancel("stopped")) < 0.05
    for _ in range(5):
        assert timed(lambda: process.cancel("again")) < 0.05
    assert wait_for(lambda: recorder.lines == [STOP_LINE])
    assert recorder.threads == [f"repair-stop-{run.run_id}"]
    time.sleep(0.3)
    assert [call for call in inner.calls if call[0] == "cancel"] == []  # the inner call has not returned yet
    inner.released.set()  # the wrapper read the stop line and ended the exec
    task.join(10)
    assert wait_for(lambda: [call for call in inner.calls if call[0] == "cancel"] != [])
    assert [call for call in inner.calls if call[0] in ("cancel", "kill")] == [
        ("cancel", "stopped", f"repair-stop-{run.run_id}")
    ]
    [result] = results
    assert (result.cancelled, result.cancel_reason, result.returncode) == (True, "stopped", 124)
    assert lines(caplog, STOP_WRITTEN_LINE) == [("proj_001", "i001", run.run_id, "cancel")]
    assert timed(process.kill) < 0.05  # after the sequence: nothing
    assert recorder.attempts == 1 and [call for call in inner.calls if call[0] == "kill"] == []
    assert wait_for(lambda: stop_thread_names() == [])

    # A stop thread that cannot start.
    refused = [True]
    real_start = threading.Thread.start

    def refuse_stop_threads(self: threading.Thread) -> None:
        if self.name.startswith("repair-stop-") and refused[0]:
            raise RuntimeError("can't start new thread")
        real_start(self)

    monkeypatch.setattr(threading.Thread, "start", refuse_stop_threads)
    caplog.clear()
    inner = QuickProcess(hold=True)
    process, run, _, recorder = container_process(inner)
    assert timed(lambda: process.cancel("stopped")) < 0.05
    assert recorder.lines == [STOP_LINE] and recorder.threads == ["MainThread"]  # written inline
    assert [call for call in inner.calls if call[0] in ("cancel", "kill")] == []  # and no inner.cancel inline
    refused[0] = False
    assert timed(lambda: process.cancel("stopped")) < 0.05
    task, results = communicate_in_background(process)
    time.sleep(0.2)
    inner.released.set()
    task.join(10)
    assert wait_for(lambda: [call for call in inner.calls if call[0] == "cancel"] != [])
    assert [call for call in inner.calls if call[0] == "cancel"] == [("cancel", "stopped", f"repair-stop-{run.run_id}")]
    assert recorder.attempts == 1  # the thread carried on from the line already written
    assert lines(caplog, STOP_WRITTEN_LINE) == [("proj_001", "i001", run.run_id, "cancel")]
    assert results[0].cancelled


def test_cancel_never_blocks_the_main_loop_after_term_failed(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """P3D8, after a sequence that ended in term_failed (the line's write and the TERM helper made to raise), on a fake
    clock: calls before 30 s have passed since the failed attempt ended start nothing; the first call after them starts
    one TERM attempt on a new stop thread and returns in under 50 ms; a call while it runs starts nothing; once the TERM
    is sent, inner.cancel follows; a kill() starts nothing; no line beyond the one term_failed line (P3M53, P3M54). The
    sequence's windows are shortened here; their values are checked first."""
    assert (deadline.STOP_SECONDS, deadline.STOP_RETRY_SECONDS) == (10, 1)
    assert (deadline.TERM_WAIT_SECONDS, deadline.TERM_RETRY_PAUSE_SECONDS) == (5, 30)
    monkeypatch.setattr(deadline, "STOP_SECONDS", 0.4)
    monkeypatch.setattr(deadline, "STOP_RETRY_SECONDS", 0.1)
    monkeypatch.setattr(deadline, "TERM_WAIT_SECONDS", 0.2)
    shift = [0.0]
    monkeypatch.setattr(deadline, "_monotonic", lambda: time.monotonic() + shift[0])
    attempts: list[str] = []
    gate = threading.Event()
    gate.set()
    outcomes: list[Any] = [RuntimeError("the helper exec failed"), True]

    def send_term(container_name: str, command: list[str], own_exec_id: str | None) -> bool:
        attempts.append(threading.current_thread().name)
        gate.wait(10)
        outcome = outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    monkeypatch.setattr(deadline, "_send_term", send_term)
    recorder = LineRecorder()
    recorder.failing = True
    inner = QuickProcess(hold=True)  # the exec runs on
    process, run, _, _ = container_process(inner, recorder=recorder)
    stop_name = f"repair-stop-{run.run_id}"
    assert timed(lambda: process.cancel("stopped")) < 0.05
    assert wait_for(lambda: process._stop_state == "term_failed")
    assert attempts == [stop_name] and recorder.lines == [] and recorder.attempts >= 3
    assert [call for call in inner.calls if call[0] in ("cancel", "kill")] == []  # no final step without the TERM
    assert lines(caplog, STOP_FALLBACK_LINE) == [
        ("proj_001", "i001", run.run_id, "write_failed"),
        ("proj_001", "i001", run.run_id, "term_failed"),
    ]
    assert [args[3] for args in lines(caplog, WRITE_FAILED_LINE)] == ["stop"]
    shift[0] = 29.5
    assert timed(lambda: process.cancel("stopped")) < 0.05
    time.sleep(0.3)
    assert attempts == [stop_name]  # before the 30 s pause: nothing
    shift[0] = 30.2
    gate.clear()
    assert timed(lambda: process.cancel("stopped")) < 0.05
    assert wait_for(lambda: len(attempts) == 2)
    assert attempts == [stop_name, stop_name]  # on a new stop thread, never the caller's
    assert timed(lambda: process.cancel("stopped")) < 0.05  # while the attempt runs: nothing
    time.sleep(0.2)
    assert len(attempts) == 2
    gate.set()
    assert wait_for(lambda: [call for call in inner.calls if call[0] == "cancel"] != [])
    assert [call for call in inner.calls if call[0] == "cancel"] == [("cancel", "stopped", stop_name)]
    assert wait_for(lambda: process._stop_state == "ended")
    assert timed(process.kill) < 0.05
    assert [call for call in inner.calls if call[0] == "kill"] == [] and len(attempts) == 2
    assert lines(caplog, STOP_FALLBACK_LINE) == [
        ("proj_001", "i001", run.run_id, "write_failed"),
        ("proj_001", "i001", run.run_id, "term_failed"),
    ]
    inner.released.set()


# P3D10 ----------------------------------------------------------------------------------------------------------------


def test_the_writer() -> None:
    """P3D10. An extension is written only for a higher version and a larger offset within the ceiling: an equal or
    lower version, a lower or equal offset (P3M22) and an offset above the ceiling are refused; a failed write leaves
    the version and the offset (D4); nothing is written after the stop line (P3M8), and from the first stop attempt,
    failed or not, no extension; after close() nothing at all."""
    recorder = LineRecorder()
    writer = DeadlineWriter(recorder, budget=100, ceiling=2000)
    writer.write_first()
    assert recorder.lines == ["1 100 end\n"]
    assert not writer.write_extension(1, 200)  # not a higher version
    assert not writer.write_extension(2, 100)  # not a larger offset
    assert not writer.write_extension(2, 50)  # a lower offset: a deadline never moves earlier
    assert not writer.write_extension(2, 2001)  # above the ceiling
    assert recorder.lines == ["1 100 end\n"] and (writer.version, writer.offset) == (1, 100)
    assert writer.write_extension(2, 1000)
    assert (writer.version, writer.offset) == (2, 1000)
    assert not writer.write_extension(3, 900)
    assert not writer.write_extension(2, 1500)
    assert writer.write_extension(3, 1500)
    at_ceiling = DeadlineWriter(LineRecorder(), budget=100, ceiling=1030)
    assert at_ceiling.write_extension(2, 1030)  # the ceiling itself
    recorder.failing = True
    failing = DeadlineWriter(recorder, budget=100, ceiling=2000)
    with pytest.raises(OSError):
        failing.write_extension(2, 1000)
    assert (failing.version, failing.offset) == (1, 100)
    recorder.failing = False
    assert writer.write_stop() == deadline.WRITTEN
    assert writer.write_stop() == deadline.ALREADY_WRITTEN
    assert not writer.write_extension(4, 1800)  # a higher version and a larger offset within the ceiling: refused
    assert recorder.lines == ["1 100 end\n", "2 1000 end\n", "3 1500 end\n", STOP_LINE]
    assert writer.stopped and (writer.version, writer.offset) == (3, 1500)
    # From the first stop attempt on, no extension, also when that attempt's write failed.
    other = LineRecorder()
    stopping = DeadlineWriter(other, budget=100, ceiling=2000)
    other.failing = True
    with pytest.raises(OSError):
        stopping.write_stop()
    other.failing = False
    assert not stopping.write_extension(2, 1000)
    assert stopping.write_stop() == deadline.WRITTEN
    assert other.lines == [STOP_LINE]
    closed = DeadlineWriter(LineRecorder(), budget=100, ceiling=2000)
    closed.close()
    assert closed.write_stop() == deadline.CLOSED and not closed.write_extension(2, 1000)


# P3D11, P3D12 ---------------------------------------------------------------------------------------------------------

SYNC_STARTED = datetime(2026, 11, 17, 10, 0, 0, tzinfo=UTC)


def sync_view(
    version: int, offset: int, state: str = "running", run_id: str = "5f2c9a1e7b3d4c0a9e8d7c6b5a493827"
) -> dict[str, Any]:
    return {
        "run_id": run_id,
        "state": state,
        "version": version,
        "started_at": server_time(SYNC_STARTED),
        "deadline_at": server_time(SYNC_STARTED + timedelta(seconds=offset)),
        "remaining_seconds": offset,
        "seal_margin_seconds": 10,
        "ceiling_seconds": 2730,
        "applied_version": 1,
        "server_time": server_time(SYNC_STARTED),
        "window": {
            "number": 1,
            "start_at": server_time(SYNC_STARTED),
            "end_at": server_time(SYNC_STARTED + timedelta(seconds=offset)),
            "review_accept_until": server_time(SYNC_STARTED + timedelta(seconds=offset - 10)),
            "reviewable": True,
        },
    }


@dataclass
class SyncScript:
    """A responder for one run's syncs and seals: queued replies, then the defaults; every request with its time."""

    sync: list[Reply] = field(default_factory=list)
    seal: list[Reply] = field(default_factory=list)
    sync_default: Reply = field(default_factory=lambda: json_reply(200, sync_view(1, 20)))
    seal_default: Reply = field(
        default_factory=lambda: json_reply(409, {"detail": {"code": "too_early", "message": "x"}})
    )
    other: Reply = field(default_factory=lambda: json_reply(201, {}))
    seen: list[tuple[str, Any, float, dict[str, str]]] = field(default_factory=list)
    lock: threading.Lock = field(default_factory=threading.Lock)

    def __call__(self, request: RecordedRequest) -> Reply:
        call = request.path.rsplit("/", 1)[-1] if request.method == "POST" else request.method
        body = json.loads(request.body) if request.body else None
        with self.lock:
            self.seen.append((call, body, time.monotonic(), request.headers))
            queued = self.sync if call == "sync" else self.seal if call == "seal" else None
            if queued:
                return queued.pop(0)
        return self.sync_default if call == "sync" else self.seal_default if call == "seal" else self.other

    def of(self, call: str) -> list[tuple[str, Any, float, dict[str, str]]]:
        with self.lock:
            return [entry for entry in self.seen if entry[0] == call]


def deadline_thread(
    tmp_path: Path, base_url: str, *, budget: int = 20, interval: int = 1
) -> tuple[DeadlineRun, LineRecorder, ShadowRun]:
    config = run_config("codex", base_url, make_token_file(tmp_path), tmp_path / "copies")
    config.runtime.interval = interval
    run = make_run(config)
    run_deadline, recorder = make_deadline(run, budget=budget, margin=deadline.seal_margin(config))
    run_deadline.started = deadline._monotonic()
    return run_deadline, recorder, run


def end_thread(run: ShadowRun, run_deadline: DeadlineRun) -> None:
    run.ended.set()
    if run_deadline.thread is not None:
        run_deadline.thread.join(10)
        assert not run_deadline.thread.is_alive()


SYNC_CASES = ("interval", "extension", "failures", "not_configured", "ended", "no_thread")


@pytest.mark.parametrize("case", SYNC_CASES)
def test_the_sync_loop(
    case: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """P3D11. A sync every runtime.interval, on the deadline thread, with the dispatcher token; a higher version written
    as its offset and reported at the next sync; failures (500, a garbage body, a body over 64 KiB) keep the deadline,
    logged once; a not_configured answer (401, 503 token_not_configured, a 404 without a code) stops the loop; an
    answer whose state is ended changes nothing; a deadline thread that cannot start: no syncs, one status=no_thread
    line."""
    script = SyncScript()
    if case == "extension":
        script.sync = [json_reply(200, sync_view(1, 20)), json_reply(200, sync_view(2, 80))]
        script.sync_default = json_reply(200, sync_view(2, 80))
    elif case == "failures":
        script.sync = [
            json_reply(500, {"detail": "boom"}),
            Reply(200, b"not json at all"),
            Reply(200, b'{"pad": "' + b"x" * 70000 + b'"}'),
            json_reply(422, {"detail": {"code": "bad_applied_version", "message": "x"}}),
        ]
        script.sync_default = json_reply(200, sync_view(1, 20))
    elif case == "ended":
        script.sync_default = json_reply(200, sync_view(2, 80, state="ended"))
    if case == "no_thread":
        real_start = threading.Thread.start

        def refuse(self: threading.Thread) -> None:
            if self.name.startswith("repair-deadline-"):
                raise RuntimeError("can't start new thread")
            real_start(self)

        monkeypatch.setattr(threading.Thread, "start", refuse)
    with fake_server(script) as fake:
        run_deadline, recorder, run = deadline_thread(tmp_path, fake.base_url)
        began = time.monotonic()
        run_deadline.start_sync(FAKE_TOKEN)
        time.sleep(4.4 if case == "failures" else 3.4)
        end_thread(run, run_deadline)
    syncs = script.of("sync")
    if case == "no_thread":
        assert run_deadline.thread is None and syncs == []
        assert lines(caplog, SYNC_FAILED_LINE) == [("proj_001", "i001", run.run_id, "no_thread")]
        return
    assert all(headers.get("x-cairn-repair-token") == FAKE_TOKEN for *_, headers in syncs)
    if case == "not_configured":
        return  # its own test below
    times = [moment - began for _, _, moment, _ in syncs]
    assert len(times) == (4 if case == "failures" else 3), times
    assert all(abs(moment - (index + 1)) < 0.4 for index, moment in enumerate(times)), times
    bodies = [body for _, body, _, _ in syncs]
    if case == "extension":
        assert recorder.lines == ["2 80 end\n"] and recorder.threads == [run_deadline.thread.name]  # type: ignore[union-attr]
        assert bodies == [{"applied_version": 1}, {"applied_version": 1}, {"applied_version": 2}]
        assert lines(caplog, EXTENDED_LINE) == [("proj_001", "i001", run.run_id, 2, 80)]
        assert run_deadline.thread.name == "repair-deadline-proj_001-i001"  # type: ignore[union-attr]
    else:
        assert recorder.lines == [] and (run_deadline.writer.version, run_deadline.writer.offset) == (1, 20)
        assert bodies == [{"applied_version": 1}] * len(bodies)
        assert lines(caplog, EXTENDED_LINE) == []
    expected_failures = [("proj_001", "i001", run.run_id, 500)] if case == "failures" else []
    assert lines(caplog, SYNC_FAILED_LINE) == expected_failures


@pytest.mark.parametrize(
    "reply",
    [
        json_reply(401, {"detail": "Not authenticated"}),
        json_reply(503, {"detail": {"code": "token_not_configured", "message": "x"}}),
        json_reply(404, {"detail": "Not Found"}),
    ],
    ids=["401", "503_token_not_configured", "404_without_a_code"],
)
def test_the_sync_loop_stops_when_not_configured(
    reply: Reply, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """P3D11. A not_configured answer stops the run's syncs and seals and keeps its deadline; only `repair deadline sync
    failed` is logged, never Phase 2's `repair shadow server not configured` (sync and seal classify with classify(),
    never _answer: P3M43). A later register answered 401 in the same process still logs Phase 2's line, once; a refused
    register (403, a 404 with a code, 409) logs it neither way."""
    script = SyncScript(sync=[reply])
    with fake_server(script) as fake:
        run_deadline, recorder, run = deadline_thread(tmp_path, fake.base_url)
        run_deadline.start_sync(FAKE_TOKEN)
        time.sleep(3.2)
        assert run_deadline.thread is not None and not run_deadline.thread.is_alive()  # it stopped by itself
        end_thread(run, run_deadline)
        assert len(script.of("sync")) == 1 and script.of("seal") == []
        assert recorder.lines == []
        assert lines(caplog, SYNC_FAILED_LINE) == [("proj_001", "i001", run.run_id, reply.status)]
        assert lines(caplog, SERVER_NOT_CONFIGURED_LINE) == []
        client = RepairRunsClient(fake.base_url, FAKE_TOKEN)
        body = {"project_id": "proj_001"}
        for refusal in (
            json_reply(403, {"detail": {"code": "project_inactive", "message": "x"}}),
            json_reply(404, {"detail": {"code": "run_not_found", "message": "x"}}),
            json_reply(409, {"detail": {"code": "run_conflict", "message": "x"}}),
        ):
            script.other = refusal
            assert client.register(run.run_id, body).kind == "refused"
        assert lines(caplog, SERVER_NOT_CONFIGURED_LINE) == []
        script.other = json_reply(401, {"detail": "Not authenticated"})
        assert client.register(run.run_id, body).kind == "not_configured"
        assert client.register(run.run_id, body).kind == "not_configured"
        client.close()
    assert lines(caplog, SERVER_NOT_CONFIGURED_LINE) == [(401, "-")]


def test_the_sync_loop_without_a_thread_keeps_phase2s_steps(
    server: DeadlineServer,
    runs: RunCapture,
    docker_api: FakeDockerApi,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """P3D11. On the wrapper path, a deadline thread that cannot start leaves the reporter's steps Phase 2's: register,
    session, both /end calls, in order, with one `status=no_thread` line."""
    opt_in(monkeypatch)
    take()
    real_start = threading.Thread.start

    def refuse(self: threading.Thread) -> None:
        if self.name.startswith("repair-deadline-"):
            raise RuntimeError("can't start new thread")
        real_start(self)

    monkeypatch.setattr(threading.Thread, "start", refuse)
    config = config_for("codex", server, tmp_path)
    result = run_once(
        monkeypatch, caplog, config, repair=True, scripts=scripts_for("codex", "timeout_then_conclude"), capture=runs
    )
    run = runs.observed[-1]
    assert isinstance(run.deadline, DeadlineRun) and run.deadline.thread is None
    assert server.kinds(run.run_id) == ["register", "session", "end", "outcome"]
    assert not server.requests_to("/sync") and not server.requests_to("/seal")
    assert [record for record in result.records if "sync failed" in record[2]] == [
        (
            "cairn.dispatcher.repair.deadline",
            logging.WARNING,
            "repair deadline sync failed project=proj_001 intent=i001 run=<run> status=no_thread",
        )
    ]


SEAL_CASES = ("sequence", "failure")


@pytest.mark.parametrize("case", SEAL_CASES)
def test_the_seal(case: str, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    """P3D12. The seal is sent once the dispatcher's own estimate of the time left reaches the seal margin, with the
    applied version; too_early is tried again at the next interval; stale_version writes the newer deadline, then the
    seal follows at its margin; 200 is logged; a failure changes nothing and is not retried at that version."""
    script = SyncScript(sync_default=json_reply(200, sync_view(1, 11)))
    if case == "sequence":
        script.seal = [
            json_reply(409, {"detail": {"code": "too_early", "message": "x", "remaining_seconds": 10}}),
            json_reply(409, {"detail": {"code": "stale_version", "message": "x", **sync_view(2, 13)}}),
            json_reply(200, sync_view(2, 13, state="sealed")),
        ]
    else:
        script.seal = [json_reply(500, {"detail": "boom"})]
    with fake_server(script) as fake:
        run_deadline, recorder, run = deadline_thread(tmp_path, fake.base_url, budget=11)  # margin 10: due at 1 s
        began = time.monotonic()
        run_deadline.start_sync(FAKE_TOKEN)
        time.sleep(4.5)
        end_thread(run, run_deadline)
    seals = script.of("seal")
    times = [moment - began for _, _, moment, _ in seals]
    if case == "sequence":
        assert [body for _, body, _, _ in seals] == [
            {"expected_version": 1},
            {"expected_version": 1},
            {"expected_version": 2},
        ]
        assert all(abs(moment - expected) < 0.4 for moment, expected in zip(times, (1, 2, 3), strict=True)), times
        assert recorder.lines == ["2 13 end\n"]
        assert lines(caplog, SEALED_LINE) == [("proj_001", "i001", run.run_id, 2)]
        assert lines(caplog, EXTENDED_LINE) == [("proj_001", "i001", run.run_id, 2, 13)]
        assert lines(caplog, SYNC_FAILED_LINE) == []
        assert [body for _, body, _, _ in script.of("sync")][-1] == {"applied_version": 2}
    else:
        assert [body for _, body, _, _ in seals] == [{"expected_version": 1}]
        assert abs(times[0] - 1) < 0.4
        assert recorder.lines == [] and lines(caplog, SEALED_LINE) == []
        assert lines(caplog, SYNC_FAILED_LINE) == [("proj_001", "i001", run.run_id, 500)]
        assert len(script.of("sync")) == 4  # the syncs go on


# P3D13 ----------------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("path", ["wrapper", "forward"])
def test_bodies(
    path: str,
    server: DeadlineServer,
    runs: RunCapture,
    docker_api: FakeDockerApi,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """P3D13. The exact key sets of the register (and the session call) and of both /end calls: Phase 2's on the
    forward path; on the wrapper path, plus ceiling_seconds and seal_margin_seconds, and applied_version on the exit
    /end (deadline_overrun only after an overrun, P3D6). The sync body is {"applied_version"} and the seal body
    {"expected_version"} (P3D11, P3D12 send them)."""
    if path == "wrapper":
        opt_in(monkeypatch)
        take()
    config = config_for("codex", server, tmp_path)
    config.runtime.interval = 1  # margin 10: syncs while the execute runs
    scripts = scripts_for("codex", "timeout_then_conclude")
    scripts[0]["chunks"] = [*scripts[0]["chunks"], (2.3, "out", "")]
    run_once(monkeypatch, caplog, config, repair=True, scripts=scripts, capture=runs)
    run = runs.observed[-1]
    requests = bodies_of(server, run.run_id)
    register, session = requests[0][2], next(body for method, _, body in requests[1:] if method == "PUT")
    ends = [body for method, rest, body in requests if rest == "/end"]
    extra = {"ceiling_seconds", "seal_margin_seconds"} if path == "wrapper" else set()
    assert set(register) == REGISTER_KEYS | extra and set(session) == REGISTER_KEYS | extra
    assert session == {**register, "session_id": CODEX_ID}
    assert set(ends[0]) == END_KEYS | ({"applied_version"} if path == "wrapper" else set())
    assert set(ends[1]) == {"outcome"}
    syncs = [body for method, rest, body in requests if rest == "/sync"]
    if path == "wrapper":
        assert (register["ceiling_seconds"], register["seal_margin_seconds"]) == (2730, 10)
        assert ends[0]["applied_version"] == 1 and "deadline_overrun" not in ends[0]
        assert syncs and all(body == {"applied_version": 1} for body in syncs)
    else:
        assert syncs == []


# P3D14 ----------------------------------------------------------------------------------------------------------------


def copy_folder(root: Path) -> None:
    """A project's copy folder with one run in it, so that each housekeeping pass asks for GET /projects."""
    run_folder = root / "proj_009" / ("ab" * 16)
    run_folder.mkdir(parents=True)
    (run_folder / "meta.json").write_text("{}")


SNAPSHOT_CASES = (
    "once_per_pass_first",
    "a_failed_fetch_logs_nothing",
    "no_snapshot_yet",
    "kept_until_150s",
    "rule_breaking_answers_clear_it",
    "the_task_thread_reads_without_io",
    "no_repair_section",
)


@pytest.mark.parametrize("case", SNAPSHOT_CASES)
def test_the_snapshot(
    case: str,
    server: DeadlineServer,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """P3D14, with the opt-in on. The housekeeping thread fetches GET /repair/settings once per pass, first in the pass,
    so that its start brings exactly one request; a fetch that fails or raises logs nothing; with no snapshot yet, a
    failed request, a body that is not JSON (ValueError, RecursionError, a body cut at 64 KiB) and a Phase 2 server's
    answer leave none that P1 accepts; after a valid apply-mode snapshot, a failed request and a body that is not JSON
    keep it, used until it is 150 s old (P3M62); an answer with max_extensions_per_run 2, max_detached_seconds 1,
    slice_seconds 7201 or max_extended_runs 17 clears it (bad_snapshot) until a valid answer comes (P3M40); the task
    thread reads it without I/O; without a repair: section nothing is fetched."""
    opt_in(monkeypatch)
    client = RepairRunsClient(server.base_url)
    not_json = [
        Reply(200, b"<html>not json</html>"),
        Reply(200, b"[" * 60000),
        Reply(200, b'{"pad": "' + b"x" * 70000 + b'"}'),
    ]
    if case == "once_per_pass_first":
        config = config_for("codex", server, tmp_path)
        copy_folder(tmp_path / "copies")
        server.settings_default = json_reply(200, APPLY_ANSWER)
        passes = run_housekeeping(config, monkeypatch, passes=3)
        thread_requests = [path for method, path, _, _ in server.seen if method == "GET"]
        assert thread_requests[0] == "/repair/settings"  # the thread's start brings exactly the first pass's fetch
        per_pass = " ".join(thread_requests).split("/repair/settings")[1:]
        assert len(per_pass) == passes
        assert all(chunk.split() and chunk.split()[0] == "/projects" for chunk in per_pass)
        assert settings.wrapper_snapshot() == (snapshot_of(), None)
    elif case == "a_failed_fetch_logs_nothing":
        config = config_for("codex", server, tmp_path)
        unreachable = RepairRunsClient("http://127.0.0.1:9")
        settings.refresh_snapshot(unreachable)
        real = RepairRunsClient.read_settings

        def raising(self: RepairRunsClient) -> SettingsAnswer:
            raise RuntimeError("the settings could not be read")

        monkeypatch.setattr(RepairRunsClient, "read_settings", raising)
        run_housekeeping(config, monkeypatch, passes=2)
        monkeypatch.setattr(RepairRunsClient, "read_settings", real)
        assert lines(caplog, HOUSEKEEPING_FAILED_LINE) == []
        assert [record for record in caplog.records if record.name.endswith(("repair.settings", "repair.client"))] == []
        assert settings.wrapper_snapshot() == (None, None)
    elif case == "no_snapshot_yet":
        for reply in [json_reply(500, {"detail": "boom"}), *not_json, json_reply(200, PHASE2_ANSWER)]:
            server.settings_replies.append(reply)
            settings.refresh_snapshot(client)
            assert settings.wrapper_snapshot() == (None, None)
    elif case == "kept_until_150s":
        shift = [0.0]
        monkeypatch.setattr(settings, "_monotonic", lambda: time.monotonic() + shift[0])
        server.settings_replies.append(json_reply(200, APPLY_ANSWER))
        settings.refresh_snapshot(client)
        assert settings.wrapper_snapshot() == (snapshot_of(), None)
        for reply in [json_reply(500, {"detail": "boom"}), json_reply(404, {"detail": "Not Found"}), *not_json]:
            server.settings_replies.append(reply)
            settings.refresh_snapshot(client)
            assert settings.wrapper_snapshot() == (snapshot_of(), None)
        unreachable = RepairRunsClient("http://127.0.0.1:9")
        settings.refresh_snapshot(unreachable)
        assert settings.wrapper_snapshot() == (snapshot_of(), None)
        shift[0] = settings.SNAPSHOT_MAX_AGE_SECONDS - 0.5
        assert settings.wrapper_snapshot() == (snapshot_of(), None)
        shift[0] = settings.SNAPSHOT_MAX_AGE_SECONDS + 0.01
        assert settings.wrapper_snapshot() == (None, "no_snapshot")
        server.settings_replies.append(json_reply(200, APPLY_ANSWER))
        settings.refresh_snapshot(client)
        assert settings.wrapper_snapshot() == (snapshot_of(), None)
    elif case == "rule_breaking_answers_clear_it":
        for breaking in (
            {"max_extensions_per_run": 2},
            {"max_detached_seconds": 1},
            {"slice_seconds": 7201},
            {"max_extended_runs": 17},
            {"max_extensions_per_intent": 17},
            {"slice_seconds": 59},
            {"shadow": "false"},
            {"slice_seconds": 900.0},
        ):
            server.settings_replies.append(json_reply(200, APPLY_ANSWER))
            settings.refresh_snapshot(client)
            assert settings.wrapper_snapshot() == (snapshot_of(), None)
            server.settings_replies.append(json_reply(200, {**APPLY_ANSWER, **breaking}))
            settings.refresh_snapshot(client)
            assert settings.wrapper_snapshot() == (None, "bad_snapshot"), breaking
            server.settings_replies.append(json_reply(500, {"detail": "boom"}))  # no answer keeps it bad
            settings.refresh_snapshot(client)
            assert settings.wrapper_snapshot() == (None, "bad_snapshot"), breaking
        server.settings_replies.append(json_reply(200, APPLY_ANSWER))
        settings.refresh_snapshot(client)
        assert settings.wrapper_snapshot() == (snapshot_of(), None)
    elif case == "the_task_thread_reads_without_io":
        server.settings_replies.append(json_reply(200, APPLY_ANSWER))
        settings.refresh_snapshot(client)
        before = len(server.seen)
        real_connect = socket.socket.connect

        def no_connection(self: socket.socket, address: Any) -> None:
            raise AssertionError(f"a connection from the task thread: {address}")

        monkeypatch.setattr(socket.socket, "connect", no_connection)
        config = config_for("codex", server, tmp_path)
        run = make_run(config)
        assert isinstance(deadline.choose_backend(ScriptedBackend([]), run), DeadlineBackend)  # type: ignore[arg-type]
        monkeypatch.setattr(socket.socket, "connect", real_connect)
        assert len(server.seen) == before
    else:
        assert case == "no_repair_section"
        from cairn.dispatcher.scheduler import loop as loop_module

        server.settings_default = json_reply(200, APPLY_ANSWER)
        payload = config_for("codex", server, tmp_path).model_dump(exclude={"repair"})
        config = DispatchConfig.model_validate(payload)
        assert config.repair is None
        before = {thread.name for thread in threading.enumerate()}
        loop_module._start_repair_side(config)
        time.sleep(0.3)
        assert housekeeping.THREAD_NAME not in {thread.name for thread in threading.enumerate()} - before
        assert server.seen == []
    client.close()


# P3D17 ----------------------------------------------------------------------------------------------------------------


def git(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", "-C", str(REPOSITORY), *args], capture_output=True, text=True, timeout=60)


def test_the_diff_allowlist() -> None:
    """P3D17. Against the code Phase 3 is built on, nothing in the dispatcher changes outside dispatcher/repair/, and
    there neither redaction.py, config.py, transcripts.py nor session_ids.py (build plan, Must not change). Skipped
    without git history, as in the image the root Dockerfile builds."""
    if not (REPOSITORY / ".git").exists() or git("cat-file", "-e", f"{BASE_REV}^{{commit}}").returncode != 0:
        pytest.skip(f"no git history with {BASE_REV} here")
    dispatcher = "cairn/src/cairn/dispatcher"
    changed = git("diff", "--name-only", BASE_REV, "--", dispatcher).stdout.split()
    added = git("ls-files", "--others", "--exclude-standard", "--", dispatcher).stdout.split()
    assert changed, "the diff is empty: the check would pass vacuously"
    outside = [path for path in changed + added if not path.startswith(f"{dispatcher}/repair/")]
    assert outside == []
    frozen = {
        f"{dispatcher}/repair/{name}" for name in ("redaction.py", "config.py", "transcripts.py", "session_ids.py")
    }
    assert frozen.isdisjoint(changed + added)


# P3D18 ----------------------------------------------------------------------------------------------------------------

CLIENT_CALLS = ("read_settings", "sync", "seal", "register", "end", "list_projects", "project_gone")


def test_no_request_on_the_task_thread(
    server: DeadlineServer,
    runs: RunCapture,
    docker_api: FakeDockerApi,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """P3D18. Sync, seal and the snapshot never run on the task thread: the snapshot is fetched on the housekeeping
    thread, sync and seal on the run's deadline thread, register and /end on its reporter thread. The task thread's
    only new I/O is the python3 check and the build's two writes."""
    threads: dict[str, list[str]] = {name: [] for name in CLIENT_CALLS}
    for name in CLIENT_CALLS:
        real = getattr(RepairRunsClient, name)

        def spy(self: Any, *args: Any, _real: Callable[..., Any] = real, _name: str = name) -> Any:
            threads[_name].append(threading.current_thread().name)
            return _real(self, *args)

        monkeypatch.setattr(RepairRunsClient, name, spy)
    opt_in(monkeypatch)
    server.settings_default = json_reply(200, APPLY_ANSWER)
    config = config_for("codex", server, tmp_path)
    config.runtime.interval = 1
    run_housekeeping(config, monkeypatch, passes=1)
    assert settings.wrapper_snapshot()[0] is not None
    scripts = scripts_for("codex", "success")
    scripts[0]["chunks"] = [(2.3, "err", "")] + scripts[0]["chunks"]
    task = threading.current_thread().name
    result = run_once(monkeypatch, caplog, config, repair=True, scripts=scripts, capture=runs)
    run = runs.observed[-1]
    assert isinstance(run.deadline, DeadlineRun)
    assert threads["read_settings"] and set(threads["read_settings"]) == {housekeeping.THREAD_NAME}
    assert threads["sync"] and set(threads["sync"]) == {"repair-deadline-proj_001-i001"}
    assert set(threads["seal"]) <= {"repair-deadline-proj_001-i001"}
    assert set(threads["register"]) | set(threads["end"]) == {"repair-shadow-proj_001-i001"}
    assert all(task not in names for names in threads.values())
    task_docker = [(method, detail) for method, thread, detail in docker_api.calls if thread == task]
    assert [method for method, _ in task_docker] == ["inspect_container", "exec_create", "exec_start", "exec_inspect"]
    assert task_docker[1][1] == list(deadline.PYTHON3_CHECK)
    assert {thread for _, thread, _ in docker_api.calls} == {task}
    writes = [entry[1][1] for entry in result.backend.log if entry[0] == "write_text_file"]
    assert writes[1:] == [
        f"/tmp/cairn-repair/{run.run_id}/deadline_wrapper.py",
        f"/tmp/cairn-repair/{run.run_id}/deadline",
    ]


# P3D19 ----------------------------------------------------------------------------------------------------------------

SPEC_9_13 = (
    "repair deadline wrapper used project=%s intent=%s worker=%s run=%s budget=%ss ceiling=%ss margin=%ss",
    "repair deadline wrapper not used project=%s intent=%s run=%s reason=%s",
    "repair deadline extended project=%s intent=%s run=%s version=%s offset=%ss",
    "repair deadline sealed project=%s intent=%s run=%s version=%s",
    "repair deadline sync failed project=%s intent=%s run=%s status=%s",
    "repair deadline stop written project=%s intent=%s run=%s cause=%s",
    "repair deadline stop fallback project=%s intent=%s run=%s cause=%s",
    "repair deadline overrun project=%s intent=%s run=%s waited_s=%s",
    "repair deadline wait inline project=%s intent=%s run=%s",
    "repair deadline write failed project=%s intent=%s run=%s kind=%s error=%s",
    "repair deadline setting rejected name=%s",
    "repair deadline snapshot over cap slice=%ss max_slice=%ss",
)


def test_the_log_lines(
    server: DeadlineServer,
    runs: RunCapture,
    docker_api: FakeDockerApi,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """P3D19. The dispatcher's source logs exactly spec 9.13's twelve lines in their fixed formats, every one of them
    starting `repair deadline `; DS23 re-run with SPEC_LINES extended by them. None without the opt-in; with it, none
    while the snapshot says shadow mode; `margin=` is the run's seal margin; and each kind of `write failed` is logged
    once per run and kind."""
    import test_repair_dispatcher_shadow

    assert DEADLINE_LINES == SPEC_9_13
    parser_path = REPOSITORY / "tools" / "repair-phase0" / "baseline_from_logs.py"
    tree = ast.parse(parser_path.read_text(encoding="utf-8"))
    assert any(isinstance(node, ast.FunctionDef) and node.name == "logged_messages" for node in tree.body)
    test_repair_dispatcher_shadow.test_new_log_lines_do_not_match_the_phase0_parser()  # DS23, SPEC_LINES extended
    parser = test_repair_dispatcher_shadow._phase0_parser()
    logged = {message for message in parser.logged_messages(CAIRN_SRC) if message.startswith("repair deadline ")}
    assert logged == set(SPEC_9_13)
    for fmt in SPEC_9_13:  # nothing of a session id, token, key or path: only names, ids, numbers and words
        assert re.fullmatch(r"repair deadline [a-z ]+( [a-z_]+=%s(s)?)+", fmt), fmt
    # Without the opt-in, a forged apply-mode snapshot in hand: no line (P3D21 runs every CLI and ending).
    take()
    config = config_for("codex", server, tmp_path)
    for ending in ("success", "timeout_then_conclude", "cancelled"):
        result = run_once(
            monkeypatch,
            caplog,
            config,
            repair=True,
            scripts=scripts_for("codex", ending),
            cancelled=ending == "cancelled",
            capture=runs,
        )
        assert [record for record in result.records if "repair deadline" in record[2]] == []
    # With the opt-in and a shadow-mode snapshot: none.
    opt_in(monkeypatch)
    take(PHASE2_ANSWER)
    result = run_once(
        monkeypatch, caplog, config, repair=True, scripts=scripts_for("codex", "timeout_then_conclude"), capture=runs
    )
    assert [record for record in result.records if "repair deadline" in record[2]] == []
    # margin= the run's seal margin, max(10, interval + 5): 65 s for an interval of 60, 10 s for 1.
    take()
    for interval, margin in ((60, 65), (1, 10)):
        config.runtime.interval = interval
        result = run_once(
            monkeypatch, caplog, config, repair=True, scripts=scripts_for("codex", "success"), capture=runs
        )
        used = [record for record in result.records if "wrapper used" in record[2]]
        assert [message.rsplit(" ", 1)[1] for _, _, message in used] == [f"margin={margin}s"]
    # write failed, kind=extension: once per run however often it fails.
    run_deadline, recorder = make_deadline(make_run(config), budget=20)
    run_deadline.started = deadline._monotonic()
    recorder.failing = True
    caplog.clear()
    for version in (2, 3):
        run_deadline._take(SyncAnswerFor(version, 60 + version))
    assert [args[3:] for args in lines(caplog, WRITE_FAILED_LINE)] == [("extension", "OSError")]
    assert run_deadline.writer.version == 1


def SyncAnswerFor(version: int, offset: int) -> Any:  # noqa: N802 - reads as the model it builds
    from cairn.dispatcher.repair.client import SyncAnswer

    return SyncAnswer.model_validate(sync_view(version, offset))


# P3D6 -----------------------------------------------------------------------------------------------------------------

CODEX_HEADER = f"OpenAI Codex v0.118.0\n--------\nsession id: {CODEX_ID}\n--------\n"


class HangingExecApi:
    """The ContainerManager's Docker API for a ManagedProcess, as DS24's _ExecApi: the execute's exec stream delivers
    the codex header and then stays open, as a stand-in wrapper that ignores its file keeps it, until the stop line is
    written (then the exec ends, 124); the conclude's exec delivers OK_JSON and ends, 0."""

    def __init__(self) -> None:
        self.released = threading.Event()
        self.commands: list[list[str]] = []

    def exec_create(self, _container_id: str, command: list[str], **_kwargs: Any) -> dict[str, str]:
        self.commands.append(list(command))
        return {"Id": f"exec-{len(self.commands)}"}

    def exec_start(self, exec_id: str, **_kwargs: Any) -> Iterator[tuple[bytes | None, bytes | None]]:
        if exec_id == "exec-1":
            return self._execute()
        return iter([(OK_JSON.encode(), None)])

    def _execute(self) -> Iterator[tuple[bytes | None, bytes | None]]:
        yield (None, CODEX_HEADER.encode())
        self.released.wait(120)

    def exec_inspect(self, exec_id: str) -> dict[str, Any]:
        if exec_id == "exec-1":
            return {
                "Running": not self.released.is_set(),
                "ExitCode": 124 if self.released.is_set() else None,
                "Pid": 7,
            }
        return {"Running": False, "ExitCode": 0}

    def inspect_container(self, _container_id: str) -> dict[str, Any]:
        return {"Id": "c-1", "ExecIDs": []}


class ManagedBackend:
    """A ContainerManager stand-in that builds real ManagedProcess objects on a HangingExecApi; writing the stop line
    ends the hanging exec."""

    def __init__(self, api: HangingExecApi) -> None:
        self.api = api
        self.container = SimpleNamespace(id="c-1", name="cairn-dispatch-proj_001", client=SimpleNamespace(api=api))
        self.writes: list[tuple[str, str, str]] = []
        self.builds: list[list[str]] = []

    def ensure_running(self, project_id: str) -> str:
        return self.container.name

    def container_name(self, project_id: str) -> str:
        return self.container.name

    def write_text_file(self, container_name: str, path: str, content: str) -> None:
        self.writes.append((path, content, threading.current_thread().name))
        if content == STOP_LINE:
            self.api.released.set()

    def build_exec_process(
        self, container_name: str, env: dict[str, str], command: list[str], timeout_seconds: int | None = None
    ) -> ManagedProcess:
        self.builds.append(list(command))
        return ManagedProcess(self.container, ["timeout", "-k", "5s", f"{timeout_seconds}s", *command], env)  # type: ignore[arg-type]


class LocalStandIn(LocalBackend):
    """LocalBackend, recording its builds; the conclude's build gets a process that answers OK_JSON at once."""

    def __init__(self, root: Path) -> None:
        super().__init__(LocalConfig(workspace_root=str(root)))
        self.builds: list[list[str]] = []
        self.processes: list[Any] = []

    def build_exec_process(self, *args: Any, **kwargs: Any) -> Any:
        command = kwargs.get("command", args[2] if len(args) > 2 else None)
        self.builds.append(list(command))
        if len(self.builds) > 1:
            return QuickProcess(ProcessResult(returncode=0, stdout=OK_JSON, stderr=""))
        process = super().build_exec_process(*args, **kwargs)
        self.processes.append(process)
        return process


def run_wrapped_task(
    config: DispatchConfig, backend: Any, *, budget: int, snapshot: SettingsSnapshot | None = None
) -> tuple[str, ShadowRun, RecordingClient, list[Any], float]:
    """run_explore_task_with_repair's steps with a DeadlineBackend built here, with no path choice (as P3D16's probe
    builds its run), so that the budget can be seconds: the outcome, the run, the client, the results the run took, and
    how long the task waited for the execute."""
    config.tasks.explore.timeout = budget
    intent = make_intent("i001")
    project = run_project(intent)
    client = RecordingClient(project)
    run = make_run(config, run_id=os.urandom(16).hex())
    taken = Finished(run)
    wrapped = DeadlineBackend(backend, run, snapshot or snapshot_of(slice_seconds=60))
    lease = FakeLease()
    original = HeartbeatLease.for_intent
    HeartbeatLease.for_intent = lambda *_args, **_kwargs: lease  # type: ignore[method-assign]
    waited = [0.0]
    real_build = wrapped.build_exec_process

    def build(*args: Any, **kwargs: Any) -> Any:
        process = real_build(*args, **kwargs)
        if isinstance(process, DeadlineProcess):
            real_communicate = process.communicate

            def communicate(timeout: float | None) -> ProcessResult:
                began = time.monotonic()
                try:
                    return real_communicate(timeout)
                finally:
                    waited[0] = time.monotonic() - began

            process.communicate = communicate  # type: ignore[method-assign]
        return process

    wrapped.build_exec_process = build  # type: ignore[method-assign]
    outcome: str | None = None
    try:
        outcome = run_explore_task(
            config,
            client,
            wrapped,
            project,
            "facts: []\n",
            intent,
            config.workers[0],
            TaskCancellation(),  # type: ignore[arg-type]
        )
    finally:
        HeartbeatLease.for_intent = original  # type: ignore[method-assign]
        run.task_finished(outcome)
    return outcome or "", run, client, taken.results, waited[0]


STANDIN_IGNORES = """import sys, time
sys.stderr.write({header!r} + "x" * {filler})
sys.stderr.flush()
time.sleep(300)
"""
STANDIN_EXITS_LATE = """import os, subprocess, sys, time
subprocess.Popen(["setsid", "bash", "-c", "exec -a {tag}-setsid sleep 60"])
time.sleep(int(sys.argv[2]) + 6)
os._exit(124)
"""


def kill_tagged(tag: str) -> None:
    subprocess.run(["pkill", "-KILL", "-f", tag], capture_output=True, check=False)


def tagged(tag: str) -> list[str]:
    found = subprocess.run(["pgrep", "-f", tag], capture_output=True, text=True, check=False).stdout.split()
    return [pid for pid in found if pid != str(os.getpid())]


@pytest.mark.parametrize("case", ["container", "local_over_64k", "local_under_64k", "local_wrapper_exits_late"])
def test_the_overrun(
    case: str,
    server: DeadlineServer,
    docker_api: FakeDockerApi,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """P3D6. A stand-in wrapper that ignores its file: at the granted deadline + 15 s a 124 timed_out result with the
    output read so far (P3M4, P3M30), the stop line written, deadline_overrun on /end, execute_finished called once. A
    codex session id in that output is parsed, so the conclude runs, in container mode (ManagedProcess on a fake Docker
    API whose exec stream delivers the header and then stays open) and locally under the real LocalProcess when more
    than 64 KiB followed the header on stderr; with less, locally, the output is empty and the task releases the intent
    with failed, logging `conclude fallback unavailable`. A local stand-in that exits 6 s after its deadline and leaves a
    setsid child holding its pipes: the real 124 result, returned by deadline + 16.3 s, no overrun (P3M32)."""
    budget = 1
    tag = f"p3d6{os.getpid()}{case.replace('_', '')}z"
    local = case.startswith("local")
    config = config_for("codex", server, tmp_path, execution="local" if local else "container")
    backend: Any
    if local:
        standin = tmp_path / f"standin-{tag}.py"
        if case == "local_wrapper_exits_late":
            standin.write_text(STANDIN_EXITS_LATE.format(tag=tag))
        else:
            filler = 70000 if case == "local_over_64k" else 1000
            standin.write_text(STANDIN_IGNORES.format(header=CODEX_HEADER, filler=filler))
        monkeypatch.setattr(deadline, "WRAPPER_PATH", str(standin))
        backend = LocalStandIn(tmp_path / "work")
    else:
        backend = ManagedBackend(HangingExecApi())
    try:
        outcome, run, client, taken, waited = run_wrapped_task(config, backend, budget=budget)
        run_deadline = run.deadline
        assert isinstance(run_deadline, DeadlineRun)
        assert wait_for(lambda: run.thread is not None and not run.thread.is_alive(), timeout=30)
        ends = [
            body for method, rest, body in bodies_of(server, run.run_id) if rest == "/end" and "outcome" not in body
        ]
        if case == "local_wrapper_exits_late":
            assert 16.0 <= waited <= budget + 16.3, waited
            [result] = taken
            assert (result.returncode, result.timed_out) == (124, False)
            assert not run_deadline.overrun and lines(caplog, OVERRUN_LINE) == []
            assert ends == [{**ends[0], "timed_out": True, "returncode": 124, "applied_version": 1}]
            assert "deadline_overrun" not in ends[0]
            return
        assert budget + 15 - 0.1 <= waited <= budget + 15 + 1.0, waited
        [result] = taken
        assert (result.returncode, result.timed_out, result.cancelled) == (124, True, False)
        assert run_deadline.overrun
        assert lines(caplog, OVERRUN_LINE)[0][:3] == ("proj_001", "i001", run.run_id)
        assert ends and ends[0]["deadline_overrun"] is True and ends[0]["timed_out"] is True
        if local:
            assert wait_for(lambda: _read(Path(run_deadline.path)) == STOP_LINE or not Path(run_deadline.path).exists())
        else:
            assert wait_for(
                lambda: (f"/tmp/cairn-repair/{run.run_id}/deadline", STOP_LINE) in [w[:2] for w in backend.writes]
            )
        assert wait_for(lambda: ("proj_001", "i001", run.run_id, "overrun") in lines(caplog, STOP_WRITTEN_LINE))
        if case == "local_under_64k":
            assert (result.stdout, result.stderr) == ("", "")
            assert outcome == "failed"
            assert client.released == [("proj_001", "i001", "w1")]
            assert any(record.getMessage().startswith("conclude fallback unavailable") for record in caplog.records)
            assert len(backend.builds) == 1
        else:
            assert CODEX_HEADER in result.stderr
            assert outcome == "success"  # today's timeout path with the summary: the conclude resumed the session
            assert CODEX_ID in backend.builds[1]
        assert len(taken) == 1
    finally:
        kill_tagged(tag)
        if local:
            for process in getattr(backend, "processes", []):
                wait_for(
                    lambda process=process: process._process is None or process._process.poll() is not None, timeout=20
                )
    if not local:
        assert wait_for(lambda: backend.api.released.is_set())
    time.sleep(0.3)
    assert len(taken) == 1  # a real result that arrived after the overrun was dropped
    assert tagged(tag) == []


def _read(path: Path) -> str | None:
    try:
        return path.read_text()
    except OSError:
        return None


# P3D9 -----------------------------------------------------------------------------------------------------------------


def local_wrapped(tmp_path: Path, agent: list[str], *, budget: int = 30) -> tuple[DeadlineProcess, DeadlineRun]:
    config = run_config(
        "codex", "http://127.0.0.1:9", make_token_file(tmp_path), tmp_path / "copies", execution="local"
    )
    backend = DeadlineBackend(
        LocalBackend(LocalConfig(workspace_root=str(tmp_path / "work"))), make_run(config), snapshot_of()
    )
    process = backend.build_exec_process(backend.ensure_running("proj_001"), {}, agent, timeout_seconds=budget)
    assert isinstance(process, DeadlineProcess) and backend.deadline is not None
    return process, backend.deadline


def survivors(tag: str) -> list[str]:
    out = subprocess.run(["ps", "-eo", "stat=,args="], capture_output=True, text=True, check=False).stdout
    found = []
    for row in out.splitlines():
        state, _, command = row.strip().partition(" ")
        if tag in command:
            found.append((command.split(), state[:1]))
    return roles(tag, found)


@pytest.mark.parametrize("call", ["kill", "cancel"])
def test_local_kill_and_cancel_pass_straight_on(
    call: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """P3D9. Locally kill() and cancel() are passed straight on to LocalProcess, on the caller's thread, with no stop
    line: the wrapper ends the agent's group within its 3 s grace (W7) and dies from TERM, -15; cancel's result has
    cancelled and the reason. A TERM-ignoring agent, so the grace is used up."""
    opt_in(monkeypatch)
    tag = f"p3d9{os.getpid()}{call}z"
    process, _ = local_wrapped(tmp_path, stand_in(tag, leave=None))
    try:
        process.start()
        task, results = communicate_in_background(process)
        time.sleep(1.0)
        began = time.monotonic()
        if call == "kill":
            process.kill()
        else:
            process.cancel("stopped")
        took = time.monotonic() - began
        task.join(15)
        assert 2.9 <= took <= 4.25, took  # the wrapper's 3 s grace, then KILL to the agent's group and its own TERM
        [result] = results
        assert result.returncode == -15 and not result.timed_out
        assert (result.cancelled, result.cancel_reason) == ((True, "stopped") if call == "cancel" else (False, None))
        time.sleep(0.5)
        assert survivors(tag) == ["setsid"]
        assert lines(caplog, STOP_WRITTEN_LINE) == []
    finally:
        kill_tagged(tag)


@pytest.mark.parametrize("disposition", ["default", "ignored"])
def test_local_kill_and_cancel_pass_straight_on_at_attach(
    disposition: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """P3D9, a cancel recorded before the execute, passed on as soon as LocalProcess.start() returns
    (run_worker_process's attach). With the dispatcher's SIGTERM at its default: the wrapper path, -15 with cancelled at
    once. With it ignored (a wrapper would inherit the ignore and lose that TERM): the forward path, `setup_error`, and
    today's run, -9 after LocalProcess's 5 s with only the setsid child left (build step 7's addition to spec 9.3 P6)."""
    opt_in(monkeypatch)
    take()
    tag = f"p3d9{os.getpid()}{disposition}z"
    config = run_config(
        "codex", "http://127.0.0.1:9", make_token_file(tmp_path), tmp_path / "copies", execution="local"
    )
    run = make_run(config)
    backend = DeadlineBackend(LocalBackend(LocalConfig(workspace_root=str(tmp_path / "work"))), run, snapshot_of())
    cancellation = TaskCancellation()
    cancellation.cancel("stopped")
    previous = signal.getsignal(signal.SIGTERM)
    if disposition == "ignored":
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    try:
        began = time.monotonic()
        result = run_worker_process(
            backend,  # type: ignore[arg-type]
            backend.ensure_running("proj_001"),
            config.workers[0],
            stand_in(tag, leave=0.0),
            phase="explore_execute",
            timeout_seconds=60,
            cancellation=cancellation,
        )
        took = time.monotonic() - began
    finally:
        signal.signal(signal.SIGTERM, previous)
    try:
        assert (result.cancelled, result.cancel_reason) == (True, "stopped")
        time.sleep(0.5)
        if disposition == "default":
            assert isinstance(run.deadline, DeadlineRun)
            assert result.returncode == -15 and took < 2.0
            assert survivors(tag) == []
            assert lines(caplog, NOT_USED_LINE) == []
        else:
            assert run.deadline is None
            assert lines(caplog, NOT_USED_LINE) == [("proj_001", "i001", run.run_id, "setup_error")]
            assert result.returncode == -9 and 4.9 <= took <= 6.5, took
            assert survivors(tag) == ["setsid"]
    finally:
        kill_tagged(tag)


# P3D15 ----------------------------------------------------------------------------------------------------------------

ENV_DUMP = "import sys; open(sys.argv[1], 'wb').write(open('/proc/self/environ', 'rb').read())"
PLANTED = 'open({marker!r}, "w").close()\n'


def parsed_environ(raw: bytes) -> dict[str, str]:
    found: dict[str, str] = {}
    for entry in raw.split(b"\0"):
        name, equals, value = entry.partition(b"=")
        if equals and name.decode() not in found:
            found[name.decode()] = value.decode()
    return found


@pytest.mark.parametrize("path", ["wrapper", "forward"])
def test_local_wrapper_command(path: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """P3D15. The local wrapper runs as `sys.executable -I -S <absolute path>` (never -m: P3M19); a cairn/ package,
    subprocess.py and signal.py planted in the project's work folder, its working folder, are not run; the agent's
    environment is LocalBackend's, byte for byte as a mapping; and with the opt-in and its cap set in the dispatcher's
    environment, read as the dispatcher reads them, it holds neither variable, on the wrapper path and the forward path
    alike."""
    monkeypatch.setenv("CAIRN_TEST_KEEP", "kept")
    opt_in(monkeypatch, "1", "900")
    assert settings.opt_in() and APPLY not in os.environ and CAP not in os.environ
    take()
    config = run_config(
        "codex", "http://127.0.0.1:9", make_token_file(tmp_path), tmp_path / "copies", execution="local"
    )
    local = LocalBackend(LocalConfig(workspace_root=str(tmp_path / "work")))
    work = Path(local.ensure_running("proj_001"))
    marker = tmp_path / "planted-ran"
    for relative in (
        "cairn/__init__.py",
        "cairn/dispatcher/__init__.py",
        "cairn/dispatcher/repair/__init__.py",
        "cairn/dispatcher/repair/deadline_wrapper.py",
        "subprocess.py",
        "signal.py",
    ):
        target = work / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(PLANTED.format(marker=str(marker)))
    dump = tmp_path / "agent-environ"
    agent = [sys.executable, "-I", "-S", "-c", ENV_DUMP, str(dump)]
    run = make_run(config)
    backend: ObservedBackend = (
        DeadlineBackend(local, run, snapshot_of()) if path == "wrapper" else ObservedBackend(local, run)
    )
    process = backend.build_exec_process(str(work), {"WORKER_ONLY": "1"}, agent, timeout_seconds=30)
    inner = process._inner
    try:
        if path == "wrapper":
            assert isinstance(process, DeadlineProcess)
            assert inner.command[:4] == [sys.executable, "-I", "-S", deadline.WRAPPER_PATH]
            assert os.path.isabs(deadline.WRAPPER_PATH) and Path(deadline.WRAPPER_PATH) == WRAPPER_FILE
            assert "-m" not in inner.command[: inner.command.index("--")]
        else:
            assert isinstance(process, ObservedProcess) and inner.command == agent
        process.start()
        result = process.communicate(None)
    finally:
        if isinstance(process, DeadlineProcess):
            process._deadline.writer.close()  # the private folder goes, also when an assertion above failed
    assert result.returncode == 0, result
    environment = parsed_environ(dump.read_bytes())
    assert environment == inner.env  # LocalBackend's {**os.environ, **env}
    assert environment["WORKER_ONLY"] == "1" and environment["CAIRN_TEST_KEEP"] == "kept"
    assert APPLY not in environment and CAP not in environment
    assert not marker.exists()


# P3D16 ----------------------------------------------------------------------------------------------------------------

DYING_DISPATCHER = textwrap.dedent(
    """
    import sys, time
    from pathlib import Path
    sys.path[:0] = [sys.argv[1], sys.argv[2]]
    from repair_dispatcher_runs import make_token_file, run_config
    from cairn.dispatcher.config import LocalConfig
    from cairn.dispatcher.repair.client import SettingsSnapshot
    from cairn.dispatcher.repair.deadline import DeadlineBackend
    from cairn.dispatcher.repair.shadow import ShadowRun
    from cairn.dispatcher.runtime.cancellation import TaskCancellation
    from cairn.dispatcher.runtime.local_backend import LocalBackend
    from cairn.dispatcher.workers.registry import get_driver

    folder = Path(sys.argv[3])
    config = run_config("codex", "http://127.0.0.1:9", make_token_file(folder), folder / "copies", execution="local")
    worker = config.workers[0]
    run = ShadowRun(
        run_id="d1e5" * 8, config=config, project_id="proj_001", intent_id="i001", worker=worker, execution="local",
        driver=get_driver("codex", "local"), backend=None, cancellation=TaskCancellation(),
    )
    snapshot = SettingsSnapshot.model_validate(
        {"shadow": False, "slice_seconds": 60, "max_extensions_per_run": 1, "max_extended_runs": 2,
         "max_extensions_per_intent": 1}
    )
    backend = DeadlineBackend(LocalBackend(LocalConfig(workspace_root=str(folder / "work"))), run, snapshot)
    process = backend.build_exec_process(backend.ensure_running("proj_001"), {}, sys.argv[4:], timeout_seconds=3)
    process.start()
    time.sleep(1.0)
    assert backend.deadline.writer.write_extension(2, 6)
    print("extended", backend.deadline.path, flush=True)
    time.sleep(120)
    """
)


def test_local_dispatcher_death(tmp_path: Path) -> None:
    """P3D16. A dispatcher process killed (SIGKILL) after an extension was written: the agent ends at the extended
    deadline, 6 s after the wrapper's start, not at the 3 s budget, and not never as without the wrapper. That process
    builds its run with DeadlineBackend around a LocalBackend and writes the extension through DeadlineWriter, with no
    server and no path choice, so its budget and offset are seconds."""
    tag = f"p3d16{os.getpid()}z"
    dispatcher = subprocess.Popen(
        [sys.executable, "-c", DYING_DISPATCHER, str(CAIRN_SRC), str(TESTS), str(tmp_path), *stand_in(tag, leave=0.0)],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
    )
    folder = None
    try:
        assert dispatcher.stdout is not None
        line = dispatcher.stdout.readline().split()
        extended_at = time.monotonic()  # about 1 s after the wrapper's start
        assert line[0] == "extended", line
        folder = Path(line[1]).parent
        dispatcher.kill()
        dispatcher.wait(10)
        assert dispatcher.returncode == -signal.SIGKILL
        time.sleep(max(0.0, extended_at + 3.4 - time.monotonic()))  # about 4.4 s: past the 3 s budget
        assert "agent" in survivors(tag)
        assert wait_for(lambda: "agent" not in survivors(tag), timeout=6.0)
        ended_at = time.monotonic() - extended_at
        assert 4.5 <= ended_at <= 5.8, ended_at  # the extended deadline, 6 s after the start
    finally:
        dispatcher.kill()
        kill_tagged(tag)
        if folder is not None and folder.name.startswith("cairn-repair-"):
            subprocess.run(["rm", "-rf", str(folder)], check=False)
