"""Repair layer, Phase 3 (apply "extend"): cross-component tests P3X1-P3X9 (spec §2 I2/I3, §17).

This step pins the three parts to one another, so that the server's grant, the dispatcher's write and the wrapper's
deadline cannot drift apart unnoticed. Here are the tests that run entirely in this process; P3X3, P3X5, P3X9 and
P3X4's rows 14-17 are container tests in test_repair_deadline_docker.py, and P3X6 (a Phase 2 agent) is in the agent's
suite (repair-agent/tests/test_apply_mode.py).

- P3X1: the shadow differential (I2). Phase 3 code with apply mode off, against the code Phase 3 is built on
  (BASE_REV, run in a subprocess as the paragraph on the Phase 2 code in §17 says), over DS5's 4 CLIs x 9 endings and
  the existing-endpoint script, with CAIRN_REPAIR_SLICE_SECONDS=600 and no owner code, twice against the same
  shadow-mode server: the dispatcher without its opt-in, then with it. Identical but for §2.2 row 2 (the settings'
  four appended keys, the run views' four fields, the four repair_runs columns) and, in the run with the opt-in, row
  4 (the housekeeping thread's GET /repair/settings and the urllib3 records it changes, set aside as §17 says).
- P3X2: an extension end to end in local mode (real server in apply mode, real pass-throughs, the real wrapper under
  the real LocalProcess, a stand-in agent and a stand-in review post at 75%), and a run that finishes during its slice.
- P3X4: the failure matrix of §2.3, rows 1-13 here (rows 14-17 in a container).
- P3X7: a Phase 2 dispatcher against a Phase 3 server in apply mode: every extend refused not_on_wrapper_path.
- P3X8: a Phase 3 dispatcher with its opt-in against a Phase 2 server: the forward path, Phase 2's behaviour.

The reviewable floor, the 300 s of 300 + 5 x margin (§6.1, §9.3 P4), is one module constant on each side, read where
it is used (server/repair.py, dispatcher/repair/deadline.py). P3X2, P3X4 and P3X7 lower it in the test process so that
a short budget is reviewable (P3X2/P3X4 on both sides, P3X7 the server's alone, since its Phase 2 dispatcher has no
P4); P3X1 and P3X8 keep the real value (spec §17, the paragraph before P3X1). Every value here is synthetic: the
tokens and owner code are obviously fake, the ids only names, and no secret is ever written outside a temporary folder.
"""

from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
import requests
from conftest import FakeLease, make_intent
from repair_deadline_support import simple_agent, stand_in
from repair_dispatcher_runs import (
    CLIS,
    ENDINGS,
    OK_JSON,
    RecordingClient,
    RunCapture,
    make_token_file,
    run_config,
    run_project,
    switched_on,
)
from repair_dispatcher_support import FAKE_TOKEN, bypass_proxies, reset_repair_process_state
from test_repair_apply_server import (
    OWNER_CODE,
    OWNER_HASH_LINE,
    REPO,
    _base_tree,
)
from test_repair_deadline_dispatcher import (
    APPLY_ANSWER,
    CAIRN_SRC,
    CODEX_HEADER,
    DYING_DISPATCHER,
    STANDIN_IGNORES,
    TESTS,
    LocalStandIn,
    kill_tagged,
    make_run,
    opt_in,
    survivors,
    tagged,
    take,
    wait_for,
)
from test_repair_server_support import AGENT_TOKEN, DISPATCHER_TOKEN, review_body

from cairn.dispatcher.repair import deadline, session_ids, settings, shadow, transcripts
from cairn.dispatcher.repair.client import Answer, DeadlineAnswer, RepairRunsClient, classify
from cairn.dispatcher.repair.deadline import DeadlineRun
from cairn.dispatcher.repair.explore import ObservedBackend, run_explore_task_with_repair
from cairn.dispatcher.runtime.cancellation import TaskCancellation
from cairn.dispatcher.runtime.heartbeat import HeartbeatLease
from cairn.dispatcher.tasks import explore as explore_task
from cairn.dispatcher.workers.base import DriverResult
from cairn.server import db, repair, repair_auth, repair_owner, repair_settings
from cairn.server.app import app

OWNER = {repair_owner.OWNER_HEADER: OWNER_CODE}
AGENT = {repair_auth.AUTH_HEADER: AGENT_TOKEN}
DISPATCHER = {repair_auth.AUTH_HEADER: DISPATCHER_TOKEN}
CEILING_MARGIN_SECONDS = 30
# A short slice: the smallest the server and the snapshot accept, so that an extended run is short (spec §17).
SHORT_SLICE = 60


# --------------------------------------------------------------------------- state, a real server, the base tree


@pytest.fixture(autouse=True)
def fresh_start(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Every test starts and ends as at a start: no setting, owner code or token in memory, no database configured,
    no repair variable in the environment, fresh once-per-process repair state, and test servers reached directly."""
    for name in list(os.environ):
        if name.startswith(("CAIRN_REPAIR_", "CAIRN_DISPATCH_REPAIR_")):
            monkeypatch.delenv(name)
    monkeypatch.setattr(db, "_db_path", None)
    repair.reset_memory()
    repair_auth.reset()
    reset_repair_process_state(monkeypatch)
    monkeypatch.setattr(settings, "_PROCESS", settings._Process())
    monkeypatch.setattr(deadline, "_PROCESS", deadline._Process())
    monkeypatch.setattr(transcripts, "_reporting", {})
    monkeypatch.setattr(session_ids, "PROBE_INTERVAL_SECONDS", 0.05)
    monkeypatch.setattr(shadow, "RETRY_DELAY_SECONDS", 0.01)
    monkeypatch.setattr(shadow, "TASK_DONE_GRACE_SECONDS", 5)
    bypass_proxies(monkeypatch)
    yield
    repair.reset_memory()
    repair_auth.reset()


class LiveServer:
    """The Phase 3 server served by uvicorn on loopback in this process, on a temporary database, its lifespan off so
    that it never opens the default database and the settings this test configured stand (spec §17's server fixture,
    as repair-agent/tests/test_review_server.py serves the app). Its clock is the real one, so windows pass in real
    time, and its requests are made with a proxy-free requests.Session."""

    def __init__(self, url: str, session: requests.Session) -> None:
        self.url = url
        self.session = session

    def call(
        self, method: str, path: str, *, headers: dict[str, str] | None = None, **kwargs: Any
    ) -> requests.Response:
        return self.session.request(method, self.url + path, headers=headers or {}, timeout=30, **kwargs)

    def create_project(self, *, repair_on: bool = True, intents: int = 1) -> str:
        response = self.call(
            "POST",
            "/projects",
            headers=OWNER if repair_on else {},
            json={
                "title": "t",
                "origin": "start",
                "goal": "finish",
                "bootstrap_enabled": False,
                "repair_enabled": repair_on,
            },
        )
        assert response.status_code == 201, response.text
        project_id = response.json()["project"]["id"]
        for number in range(1, intents + 1):
            created = self.call(
                "POST",
                f"/projects/{project_id}/intents",
                json={"from": ["origin"], "description": f"d{number}", "creator": "reasoner", "worker": None},
            )
            assert created.status_code == 201, created.text
            beat = self.call(
                "POST", f"/projects/{project_id}/intents/i{number:03d}/heartbeat", json={"worker": f"w{number}"}
            )
            assert beat.status_code == 200, beat.text
        return project_id

    def run_view(self, run_id: str) -> dict[str, Any]:
        response = self.call("GET", f"/repair/runs/{run_id}", headers=AGENT)
        assert response.status_code == 200, response.text
        return response.json()

    def post_review(
        self, run_id: str, body: dict[str, Any], *, headers: dict[str, str] | None = None
    ) -> requests.Response:
        return self.call(
            "POST", f"/repair/runs/{run_id}/reviews", headers=AGENT if headers is None else headers, json=body
        )


@contextmanager
def live_server(tmp_path: Path, *, mode: str = "apply", slice_seconds: int = SHORT_SLICE) -> Iterator[LiveServer]:
    """Serve the Phase 3 app with the lifespan off and the settings configured first (apply mode with the owner code,
    or shadow mode without one)."""
    import uvicorn

    monkeypatch_db = db._db_path
    db.configure(tmp_path / "cairn.db")
    repair.reset_memory()
    repair_auth.reset()
    repair_auth.configure_tokens(AGENT_TOKEN, DISPATCHER_TOKEN)
    if mode == "apply":
        repair_settings.configure(apply=True, slice_seconds=slice_seconds, owner_code_hash=OWNER_HASH_LINE)
    else:
        repair_settings.configure(slice_seconds=slice_seconds)
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=0, log_config=None, access_log=False, lifespan="off", ws="none")
    )
    thread = threading.Thread(target=server.run, name="cairn-cross-server", daemon=True)
    thread.start()
    deadline_at = time.monotonic() + 10
    while not server.started:
        assert time.monotonic() < deadline_at and thread.is_alive(), "the test server did not start"
        time.sleep(0.01)
    port = server.servers[0].sockets[0].getsockname()[1]
    session = requests.Session()
    session.trust_env = False
    try:
        yield LiveServer(f"http://127.0.0.1:{port}", session)
    finally:
        session.close()
        server.should_exit = True
        thread.join(timeout=10)
        db._db_path = monkeypatch_db
        repair.reset_memory()
        repair_auth.reset()


def lower_the_floor(monkeypatch: pytest.MonkeyPatch, *, server: bool = True, dispatcher: bool = True) -> None:
    """Lower the reviewable floor's 300 s where a cross test runs a reviewed run end to end, on the sides it names
    (spec §17): the server's constant in server/repair.py, the dispatcher's in dispatcher/repair/deadline.py."""
    if server:
        monkeypatch.setattr(repair, "REVIEWABLE_FLOOR_SECONDS", 0)
    if dispatcher:
        monkeypatch.setattr(deadline, "REVIEWABLE_FLOOR_SECONDS", 0)


def base_cairn_src(tmp_path: Path) -> Path:
    """cairn/src of BASE_REV, taken with git archive (the paragraph on the Phase 2 code, §17); skipped without it."""
    return _base_tree(tmp_path / "base")


def _run_base(src: Path, work: Path, script: str, args: list[str], *, env_extra: dict[str, str] | None = None) -> None:
    """Run `script` in a subprocess with the extracted cairn/src of the base as PYTHONPATH and every CAIRN_ variable
    removed, so that neither tree's modules are imported into the other's process (spec §17)."""
    work.mkdir(parents=True, exist_ok=True)
    env = {name: value for name, value in os.environ.items() if not name.startswith(("CAIRN_", "PYTHON"))}
    env.update(
        {
            "PYTHONPATH": str(src),
            "PYTHONDONTWRITEBYTECODE": "1",
            "HOME": str(work / "home"),
            "TZ": "UTC",
            "NO_PROXY": "127.0.0.1,localhost",
            "no_proxy": "127.0.0.1,localhost",
        }
    )
    (work / "home").mkdir(exist_ok=True)
    env.update(env_extra or {})
    file = work / "driver.py"
    file.write_text(script, encoding="utf-8")
    # No -I/-E: PYTHONPATH must point the base subprocess at the extracted cairn/src, as switch_off_differential.py
    # runs its base child (the base tree is this repository's own code at BASE_REV, not downloaded data).
    result = subprocess.run(
        [sys.executable, "-B", str(file), *args],
        env=env,
        cwd=work,
        capture_output=True,
        text=True,
        timeout=600,
        check=False,
    )
    assert result.returncode == 0, f"base subprocess failed (exit {result.returncode}):\n{result.stderr[-4000:]}"


# --------------------------------------------------------------------------- P3X7: a Phase 2 dispatcher, a Phase 3 server


# A Phase 2 dispatcher registers a run with no ceiling (Phase 2's body). The base's RepairRunsClient, run with the
# base's cairn/src, registers it against the Phase 3 server; the base ignores Phase 3's ceiling_seconds and
# seal_margin_seconds (it never sends them). The report is the register's status.
BASE_REGISTER = r"""
import json, sys
from cairn.dispatcher.repair.client import RepairRunsClient

out, base_url, token, run_id, body = sys.argv[1:6]
client = RepairRunsClient(base_url, token)
answer = client.register(run_id, json.loads(body))
client.close()
import cairn.dispatcher.repair.client as mod
open(out, "w").write(json.dumps({"module": mod.__file__, "status": answer.status}))
"""


def phase2_register_body(project_id: str, intent_id: str, worker: str, *, budget: int = 1800) -> dict[str, Any]:
    """A Phase 2 dispatcher's register body: no ceiling_seconds, no seal_margin_seconds (spec §7.1, §9.12)."""
    return {
        "project_id": project_id,
        "intent_id": intent_id,
        "worker": worker,
        "cli_type": "codex",
        "execution": "container",
        "budget_seconds": budget,
        "session_id": None,
        "started_seconds_ago": 1360,  # the window opens at 0.75 x 1800 = 1350 s, so it is open now
        "locator": {"container": "cairn-dispatch-" + project_id, "prompt_marker": None, "dispatcher_started_at": None},
    }


def test_a_phase2_dispatcher_against_a_phase3_server(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """P3X7: a Phase 2 dispatcher (BASE_REV, run in a subprocess) registers a run with no ceiling against a Phase 3
    server in apply mode; an extend review of that run, sent with the reviewer pin, is recorded and refused
    not_on_wrapper_path, because the run cannot take a new deadline (spec §7.2). Only the server's reviewable floor is
    lowered, since there is no Phase 3 dispatcher here (§17)."""
    base_src = base_cairn_src(tmp_path)
    lower_the_floor(monkeypatch, dispatcher=False)
    with live_server(tmp_path) as server:
        project_id = server.create_project(intents=1)
        run_id = uuid.uuid4().hex
        body = phase2_register_body(project_id, "i001", "w1")
        out = tmp_path / "register.json"
        _run_base(
            base_src,
            tmp_path / "base-run",
            BASE_REGISTER,
            [str(out), server.url, DISPATCHER_TOKEN, run_id, json.dumps(body)],
        )
        report = json.loads(out.read_text())
        assert Path(report["module"]).resolve().is_relative_to(base_src.resolve()), report["module"]
        assert report["status"] == 201, report

        view = server.run_view(run_id)
        assert view["ceiling_seconds"] is None and view["seal_margin_seconds"] is None  # a Phase 2 register

        review = server.post_review(run_id, review_body(1360, reviewer_pinned=True))
        assert review.status_code == 201, review.text
        answer = review.json()
        assert (answer["created"], answer["mode"], answer["applied"]) == (True, "apply", False)
        stored = server.run_view(run_id)["reviews"]
        assert len(stored) == 1
        assert (stored[0]["decision"], stored[0]["apply_status"], stored[0]["refused_by"]) == (
            "extend",
            "refused",
            "not_on_wrapper_path",
        )
        assert server.run_view(run_id)["version"] == 1  # the deadline never moved


# --------------------------------------------------------------------------- P3X8: a Phase 3 dispatcher, a Phase 2 server


# The base server (BASE_REV) under uvicorn, lifespan off, both role tokens configured, on a temporary database: it
# answers GET /repair/settings with Phase 2's body (shadow mode, every limit 0, no max_extensions_per_intent), which a
# Phase 3 dispatcher's snapshot reads as shadow mode whatever its opt-in, so every run takes the forward path.
BASE_SERVER = r"""
import signal, sys, threading, time
from pathlib import Path

import uvicorn

from cairn.server import db, repair, repair_auth
from cairn.server.app import app

port_file, db_path, agent, dispatcher = sys.argv[1:5]
db._db_path = None
db.configure(Path(db_path))
repair.reset_memory()
repair_auth.reset()
repair_auth.configure_tokens(agent, dispatcher)
server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_config=None, access_log=False, lifespan="off", ws="none"))
thread = threading.Thread(target=server.run, daemon=True)
thread.start()
while not server.started:
    time.sleep(0.01)
Path(port_file).write_text(str(server.servers[0].sockets[0].getsockname()[1]))
signal.signal(signal.SIGTERM, lambda *_a: setattr(server, "should_exit", True))
while not server.should_exit and thread.is_alive():
    time.sleep(0.05)
"""


@contextmanager
def base_server(base_src: Path, tmp_path: Path) -> Iterator[str]:
    """The base server under uvicorn in a subprocess; yields its base URL. Stopped with SIGTERM at the end."""
    work = tmp_path / "base-server"
    work.mkdir(parents=True, exist_ok=True)
    (work / "home").mkdir(exist_ok=True)
    port_file = work / "port"
    file = work / "server.py"
    file.write_text(BASE_SERVER, encoding="utf-8")
    env = {name: value for name, value in os.environ.items() if not name.startswith(("CAIRN_", "PYTHON"))}
    env.update(
        {
            "PYTHONPATH": str(base_src),
            "PYTHONDONTWRITEBYTECODE": "1",
            "HOME": str(work / "home"),
            "TZ": "UTC",
            "NO_PROXY": "127.0.0.1,localhost",
            "no_proxy": "127.0.0.1,localhost",
        }
    )
    process = subprocess.Popen(
        [sys.executable, "-B", str(file), str(port_file), str(work / "cairn.db"), AGENT_TOKEN, DISPATCHER_TOKEN],
        env=env,
        cwd=work,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        deadline_at = time.monotonic() + 30
        while not port_file.exists():
            if time.monotonic() > deadline_at or process.poll() is not None:
                raise RuntimeError(
                    f"base server did not start: {(process.stderr.read() if process.stderr else '')[-2000:]}"
                )
            time.sleep(0.05)
        yield f"http://127.0.0.1:{port_file.read_text().strip()}"
    finally:
        process.send_signal(signal.SIGTERM)
        try:
            process.wait(timeout=15)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=10)


def test_a_phase3_dispatcher_against_a_phase2_server(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """P3X8: a Phase 3 dispatcher with its opt-in set, fed a Phase 2 server's GET /repair/settings answer (shadow
    mode, every limit 0), takes the forward path: the snapshot it reads says shadow mode, so P1 fails and no run is
    extended (spec §2.2, §9.3). The server is BASE_REV's, run in a subprocess as P3S22 runs it; the floor keeps its
    real value (§17)."""
    base_src = base_cairn_src(tmp_path)
    opt_in(monkeypatch)
    assert settings.opt_in()
    with base_server(base_src, tmp_path) as url:
        token_file = make_token_file(tmp_path)
        # Fetch the Phase 2 server's settings exactly as the housekeeping thread does, through the real client.
        from cairn.dispatcher.repair.client import RepairRunsClient

        runs_client = RepairRunsClient(url, FAKE_TOKEN)
        answer = runs_client.read_settings()
        runs_client.close()
        assert answer.kind == "ok" and answer.snapshot is not None and answer.snapshot.shadow is True
        settings._PROCESS.snapshot.take(answer, settings.max_slice())
        snapshot, reason = settings.wrapper_snapshot()
        assert snapshot is None and reason is None  # P1 fails on a shadow snapshot, and logs nothing (I2)

        # A run of each reviewable CLI takes the forward path: ObservedBackend, never DeadlineBackend, deadline None.
        for cli in ("codex", "claudecode", "pi"):
            run = make_run(
                run_config(cli, url, token_file, tmp_path / "copies", execution="local"), run_id=uuid.uuid4().hex
            )
            backend = deadline.choose_backend(object(), run)
            assert type(backend) is ObservedBackend, cli
            assert run.deadline is None


# --------------------------------------------------------------------------- P3X2, P3X4: a run end to end in local mode


# The driver run_explore_task uses: build_execute returns the stand-in agent (wrapped by the DeadlineBackend), and the
# other methods let today's conclude or parse run. extract_response_text returns the output unchanged, so the conclude
# fallback's OK_JSON (from LocalStandIn's second build) and a finishing agent's own OK_JSON both parse to a fact.
class StandInDriver:
    def __init__(self, agent: list[str]) -> None:
        self._agent = agent

    def prepare_session(self) -> str:
        return "sess-standin"

    def build_execute(self, worker: Any, prompt: str, session: str | None) -> DriverResult:
        return DriverResult(list(self._agent), session="sess-standin")

    def build_conclude(self, worker: Any, prompt: str, session: str) -> list[str]:
        # Prints OK_JSON: a local conclude goes through LocalStandIn's canned process, a container conclude runs this.
        return ["bash", "-c", f"printf '%s' {OK_JSON!r}"]

    def extract_session(self, session: str | None, stdout: str, stderr: str) -> str | None:
        return session or "sess-standin"

    def extract_response_text(self, stdout: str, stderr: str) -> str:
        return stdout

    def supports_conclude(self) -> bool:
        return True


def finishing_agent(tag: str, after: float, output: str = OK_JSON) -> list[str]:
    """A stand-in agent that prints `started`, sleeps `after` seconds in a tagged child, then prints `output` on stdout
    and exits 0: a run that finishes by itself (here, during its slice)."""
    script = f"echo started\n(exec -a {tag}-sleeper sleep {after}){QUIET}\nprintf '%s' {output!r}\nexit 0"
    return ["bash", "-c", script, f"{tag}-agent"]


QUIET = " </dev/null >/dev/null 2>&1"


def _digest_elapsed(view: dict[str, Any]) -> float:
    """A digest time inside window 1: 0.77 of the budget, between the window's open (0.75) and close (0.8) fractions,
    so it passes the server's digest-timing checks (spec §7.2) whatever the real second the reviewer posts in."""
    return view["budget_seconds"] * 0.77


def pinned_extend(view: dict[str, Any]) -> dict[str, Any]:
    """An extend as a pinned agent would post it, at a digest time inside window 1 (spec §7.2, §10.1)."""
    return review_body(_digest_elapsed(view), reviewer_pinned=True)


class Reviewer:
    """A stand-in reviewer thread: once the run's window is open (75% of it), it posts one review built by `make_body`
    with the reviewer pin, as a pinned agent would, and records the server's status. It reads no transcript; the
    register and the grant do not depend on one."""

    def __init__(
        self,
        server: LiveServer,
        capture: RunCapture,
        make_body: Callable[[dict[str, Any]], dict[str, Any]] = pinned_extend,
    ) -> None:
        self._server = server
        self._capture = capture
        self._make_body = make_body
        self._stop = threading.Event()
        self.status: int | None = None
        self.posted_at: float | None = None
        self._thread = threading.Thread(target=self._run, name="cross-reviewer", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(timeout=10)

    def _view(self, run_id: str) -> dict[str, Any] | None:
        try:
            response = self._server.call("GET", f"/repair/runs/{run_id}", headers=AGENT)
        except requests.RequestException:
            return None  # the server may be unreachable for a moment; the loop tries again
        return response.json() if response.status_code == 200 else None

    def _run(self) -> None:
        began = time.monotonic()
        while not self._stop.wait(0.1) and time.monotonic() - began < 300:
            if not self._capture.observed:
                continue
            run_id = self._capture.observed[0].run_id
            view = self._view(run_id)
            if view is None or view["window"]["review_status"] != "open":
                continue
            response = self._server.post_review(run_id, self._make_body(view))
            self.status = response.status_code
            self.posted_at = time.monotonic() - began
            return


def _project_detail(project_id: str, intent_id: str = "i001", worker: str = "w1") -> Any:
    """A ProjectDetail for the CairnClient side (the register uses the real server's project of this id), with the
    project's Repair switch on and one claimed intent."""
    detail = switched_on(run_project(make_intent(intent_id)))
    detail.project.id = project_id
    detail.intents[0].worker = worker
    return detail


def test_an_extension_end_to_end_in_local_mode(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """P3X2. A real Phase 3 server in apply mode, the real pass-throughs, the real wrapper under the real LocalProcess,
    a stand-in agent and a stand-in review at 75%: the review is granted, the dispatcher's sync writes the new
    deadline, the wrapper takes it, and the run ends with 124 at budget + slice; today's conclude runs (success) and
    the issue reads applied. With a stand-in that finishes during its slice, today's parse runs instead (success), the
    extension still applied. The reviewable floor is 0 on both sides, so a 50 s budget is reviewable (§17)."""
    budget, slice_seconds = 50, SHORT_SLICE
    lower_the_floor(monkeypatch)
    for finishes in (False, True):
        tag = f"p3x2{os.getpid()}{'fin' if finishes else 'ext'}z"
        agent = finishing_agent(tag, after=budget + 10) if finishes else simple_agent(tag)
        try:
            with live_server(
                tmp_path / ("fin" if finishes else "ext"), mode="apply", slice_seconds=slice_seconds
            ) as server:
                project_id = server.create_project(intents=1)
                opt_in(monkeypatch)
                take(APPLY_ANSWER, slice_seconds=slice_seconds)
                config = run_config(
                    "codex",
                    server.url,
                    make_token_file(tmp_path / ("fin" if finishes else "ext"), DISPATCHER_TOKEN),
                    tmp_path / ("fin" if finishes else "ext") / "copies",
                    execution="local",
                    timeout=budget,
                )
                config.runtime.interval = 3
                detail = _project_detail(project_id)
                monkeypatch.setattr(explore_task, "get_driver", lambda *_a, _agent=agent, **_k: StandInDriver(_agent))
                monkeypatch.setattr(HeartbeatLease, "for_intent", lambda *_a, **_k: FakeLease())
                backend = LocalStandIn(tmp_path / ("fin" if finishes else "ext") / "work")
                capture = RunCapture(monkeypatch)
                client = RecordingClient(detail)
                reviewer = Reviewer(server, capture)
                reviewer.start()
                began = time.monotonic()
                outcome = run_explore_task_with_repair(
                    config,
                    client,
                    backend,
                    detail,
                    "facts: []\n",
                    make_intent("i001"),
                    config.workers[0],
                    TaskCancellation(),
                )
                elapsed = time.monotonic() - began
                reviewer.stop()
                run = capture.observed[-1]
                assert isinstance(run.deadline, DeadlineRun), "the run took the wrapper path"
                assert reviewer.status == 201, reviewer.status
                assert outcome == "success", outcome
                assert client.concluded or finishes  # the conclude ran (timeout) or the parse did (finished)
                # The run was extended by one slice: the review was granted and, once the wrapper took it, applied.
                assert wait_for(lambda run=run: _apply_status(server, run.run_id) == "applied", timeout=20)
                assert server.run_view(run.run_id)["version"] == 2
                if not finishes:
                    assert run.result is not None and run.result.returncode == 124, run.result
                    assert budget + slice_seconds - 5 <= elapsed <= budget + slice_seconds + 20, elapsed
                else:
                    assert run.result is not None and run.result.returncode == 0, run.result
                    assert budget + 10 - 5 <= elapsed <= budget + slice_seconds + 5, elapsed
        finally:
            kill_tagged(tag)
    assert tagged(tag) == []


def _apply_status(server: LiveServer, run_id: str) -> str | None:
    reviews = server.run_view(run_id)["reviews"]
    return reviews[0]["apply_status"] if reviews else None


# P3X4: the failure matrix of §2.3, each row ending as stated, within the bound ----------------------------------------


class _Driven:
    def __init__(
        self, outcome: str, run: Any, elapsed: float, client: RecordingClient, reviewer: Reviewer | None
    ) -> None:
        self.outcome = outcome
        self.run = run
        self.elapsed = elapsed
        self.client = client
        self.reviewer = reviewer


class LostClaimClient(RecordingClient):
    """A CairnClient whose heartbeat is a lost claim (409): the real lease fails at once and kills the process."""

    def heartbeat(self, *args: Any) -> Any:
        from cairn.dispatcher.protocol.client import ApiResult

        self.calls.append(("heartbeat", args, {}))
        return ApiResult(409, {"detail": "claim lost"})


class ServerDownClient(RecordingClient):
    """A CairnClient whose heartbeat never reaches the server (a 503): the real lease fails after its grace."""

    def heartbeat(self, *args: Any) -> Any:
        from cairn.dispatcher.protocol.client import ApiResult

        self.calls.append(("heartbeat", args, {}))
        return ApiResult(503, {"detail": "unreachable"})


def continue_body(view: dict[str, Any]) -> dict[str, Any]:
    return review_body(_digest_elapsed(view), decision="continue", reviewer_pinned=True)


def invalid_body(view: dict[str, Any]) -> dict[str, Any]:
    # The review a pinned agent posts when its model output is invalid: a continue with a fallback (§2.3 row 1, "a
    # continue with its fallback"), which applies nothing. The agent never posts an invalid decision to the server.
    return review_body(
        _digest_elapsed(view),
        decision="continue",
        fallback="invalid_output",
        reason="automatic",
        model=None,
        reviewer_pinned=True,
    )


def _drive(
    workdir: Path,
    server: LiveServer,
    project_id: str,
    monkeypatch: pytest.MonkeyPatch,
    *,
    agent: list[str],
    budget: int = 50,
    slice_seconds: int = SHORT_SLICE,
    interval: int = 3,
    reviewer_body: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    client: RecordingClient | None = None,
    cancel_after: float | None = None,
    prep_fail: bool = False,
    patch_register: Any = None,
    patch_sync: Any = None,
    patch_seal: Any = None,
    real_lease: bool = False,
    wrapper_path: str | None = None,
) -> _Driven:
    """Drive one explore run through run_explore_task_with_repair in local mode against the real server, with the hooks
    a P3X4 row needs. Returns the outcome, the run, how long the task waited, the CairnClient and the reviewer."""
    workdir.mkdir(parents=True, exist_ok=True)
    opt_in(monkeypatch)
    take(APPLY_ANSWER, slice_seconds=slice_seconds)
    config = run_config(
        "codex",
        server.url,
        make_token_file(workdir, DISPATCHER_TOKEN),
        workdir / "copies",
        execution="local",
        timeout=budget,
    )
    config.runtime.interval = interval
    detail = _project_detail(project_id)
    monkeypatch.setattr(explore_task, "get_driver", lambda *_a, **_k: StandInDriver(agent))
    if not real_lease:
        monkeypatch.setattr(HeartbeatLease, "for_intent", lambda *_a, **_k: FakeLease())
    if wrapper_path is not None:
        monkeypatch.setattr(deadline, "WRAPPER_PATH", wrapper_path)
    if prep_fail:
        real_mkdtemp = tempfile.mkdtemp

        def raiser(*a: Any, **k: Any) -> str:
            if str(k.get("prefix", "")).startswith(deadline.LOCAL_FOLDER_PREFIX):
                raise OSError("injected wrapper-preparation failure")
            return real_mkdtemp(*a, **k)

        monkeypatch.setattr(deadline.tempfile, "mkdtemp", raiser)
    for name, patch in (("register", patch_register), ("sync", patch_sync), ("seal", patch_seal)):
        if patch is not None:
            monkeypatch.setattr(RepairRunsClient, name, patch)
    capture = RunCapture(monkeypatch)
    client = client or RecordingClient(detail)
    reviewer = Reviewer(server, capture, reviewer_body) if reviewer_body is not None else None
    if reviewer is not None:
        reviewer.start()
    cancellation = TaskCancellation()
    canceller: threading.Thread | None = None
    if cancel_after is not None:

        def do_cancel() -> None:
            time.sleep(cancel_after)
            cancellation.cancel("project stopped")

        canceller = threading.Thread(target=do_cancel, name="cross-canceller", daemon=True)
        canceller.start()
    began = time.monotonic()
    outcome = run_explore_task_with_repair(
        config,
        client,
        LocalStandIn(workdir / "work"),
        detail,
        "facts: []\n",
        make_intent("i001"),
        config.workers[0],
        cancellation,
    )
    elapsed = time.monotonic() - began
    if reviewer is not None:
        reviewer.stop()
    if canceller is not None:
        canceller.join(5)
    return _Driven(outcome, capture.observed[-1], elapsed, client, reviewer)


def _refused_register(self: Any, run_id: str, body: dict[str, Any]) -> Answer:
    return Answer(403, "project_inactive", classify(403, "project_inactive"))


def _sync_500(self: Any, run_id: str, applied_version: int) -> DeadlineAnswer:
    return DeadlineAnswer(500, None, classify(500, None))


def _seal_500(self: Any, run_id: str, expected_version: int) -> DeadlineAnswer:
    return DeadlineAnswer(500, None, classify(500, None))


def _no_sync(self: Any, run_id: str, applied_version: int) -> DeadlineAnswer:
    return DeadlineAnswer(0, None, classify(0, None))


def _no_seal(self: Any, run_id: str, expected_version: int) -> DeadlineAnswer:
    return DeadlineAnswer(0, None, classify(0, None))


P3X4_LOCAL_ROWS = [
    "1_agent_down",
    "2_continue",
    "3_invalid_output",
    "4_register_refused",
    "5_sync_500",
    "6_syncs_failing",
    "7_seal_failing",
    "8_server_down_lease",
    "9_python3_missing_prep_error",
    "10_tampered_wrapper",
    "11_dispatcher_killed",
    "12_cancel",
    "13_lost_claim",
]


@pytest.mark.parametrize("row", P3X4_LOCAL_ROWS)
def test_the_failure_matrix(row: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """P3X4 rows 1-13 of §2.3's failure matrix, end to end in local mode, each ending as stated within its bound; rows
    14-17 (container) are in test_repair_deadline_docker.py. The reviewable floor is 0 on both sides (§17). Row 11
    (dispatcher killed) runs the research's dispatcher probe in a subprocess, as P3D16 does, since a dying dispatcher
    cannot drive the in-process server."""
    budget = 50
    lower_the_floor(monkeypatch)
    tag = f"p3x4{os.getpid()}{re.sub(r'[^a-z0-9]', '', row)}z"

    if row == "11_dispatcher_killed":
        _row_11_dispatcher_killed(tag, tmp_path)
        return

    try:
        with live_server(tmp_path, mode="apply", slice_seconds=SHORT_SLICE) as server:
            project_id = server.create_project(intents=1)
            agent = simple_agent(tag)

            if row == "1_agent_down":
                driven = _drive(tmp_path, server, project_id, monkeypatch, agent=agent, budget=budget)
                assert driven.run.result is not None and driven.run.result.returncode == 124
                assert budget - 5 <= driven.elapsed <= budget + 20, driven.elapsed
                assert driven.outcome == "success"  # today's timeout path ran the conclude
                assert server.run_view(driven.run.run_id)["version"] == 1  # nothing granted
            elif row == "2_continue":
                driven = _drive(
                    tmp_path, server, project_id, monkeypatch, agent=agent, budget=budget, reviewer_body=continue_body
                )
                assert driven.reviewer is not None and driven.reviewer.status == 201
                assert driven.run.result is not None and driven.run.result.returncode == 124
                assert budget - 5 <= driven.elapsed <= budget + 20, driven.elapsed
                assert server.run_view(driven.run.run_id)["version"] == 1  # a continue applies nothing
                reviews = server.run_view(driven.run.run_id)["reviews"]
                assert len(reviews) == 1 and reviews[0]["decision"] == "continue"
            elif row == "3_invalid_output":
                driven = _drive(
                    tmp_path, server, project_id, monkeypatch, agent=agent, budget=budget, reviewer_body=invalid_body
                )
                assert (
                    driven.reviewer is not None and driven.reviewer.status == 201
                )  # a continue-with-fallback is recorded
                assert driven.run.result is not None and driven.run.result.returncode == 124
                assert budget - 5 <= driven.elapsed <= budget + 20, driven.elapsed
                assert server.run_view(driven.run.run_id)["version"] == 1  # a fallback continue applies nothing
                reviews = server.run_view(driven.run.run_id)["reviews"]
                assert (
                    len(reviews) == 1
                    and reviews[0]["decision"] == "continue"
                    and reviews[0]["fallback"] == "invalid_output"
                )
            elif row == "4_register_refused":
                driven = _drive(
                    tmp_path,
                    server,
                    project_id,
                    monkeypatch,
                    agent=agent,
                    budget=budget,
                    patch_register=_refused_register,
                )
                assert (
                    isinstance(driven.run.deadline, DeadlineRun) and driven.run.deadline.thread is None
                )  # no sync thread
                assert driven.run.result is not None and driven.run.result.returncode == 124
                assert budget - 5 <= driven.elapsed <= budget + 20, driven.elapsed
            elif row in ("5_sync_500", "6_syncs_failing"):
                # The server is unreachable for the deadline thread's calls (§2.3): neither the sync nor the seal
                # delivers the grant (the seal's 409 stale_version would otherwise write it), so the extension is
                # granted on the server but never written to the wrapper's file. Row 5 fails with 500, row 6 with no
                # answer at all, across the cut-off.
                sync, seal = (_sync_500, _seal_500) if row == "5_sync_500" else (_no_sync, _no_seal)
                driven = _drive(
                    tmp_path,
                    server,
                    project_id,
                    monkeypatch,
                    agent=agent,
                    budget=budget,
                    reviewer_body=pinned_extend,
                    patch_sync=sync,
                    patch_seal=seal,
                )
                assert driven.reviewer is not None and driven.reviewer.status == 201
                assert server.run_view(driven.run.run_id)["version"] == 2  # granted on the server
                assert driven.run.result is not None and driven.run.result.returncode == 124
                assert budget - 5 <= driven.elapsed <= budget + 20, driven.elapsed  # at the budget, never extended
                assert (
                    _apply_status(server, driven.run.run_id) == "not_delivered"
                )  # the /end reported applied_version 1
            elif row == "7_seal_failing":
                driven = _drive(
                    tmp_path,
                    server,
                    project_id,
                    monkeypatch,
                    agent=agent,
                    budget=budget,
                    reviewer_body=pinned_extend,
                    patch_seal=_no_seal,
                )
                assert driven.reviewer is not None and driven.reviewer.status == 201
                assert server.run_view(driven.run.run_id)["version"] == 2
                assert driven.run.result is not None and driven.run.result.returncode == 124
                assert budget + SHORT_SLICE - 5 <= driven.elapsed <= budget + SHORT_SLICE + 20, (
                    driven.elapsed
                )  # extended, then the deadline
            elif row == "8_server_down_lease":
                detail = _project_detail(project_id)
                driven = _drive(
                    tmp_path,
                    server,
                    project_id,
                    monkeypatch,
                    agent=agent,
                    budget=budget,
                    client=ServerDownClient(detail),
                    real_lease=True,
                )
                assert driven.outcome == "failed"
                assert driven.client.released == [(project_id, "i001", "w1")]
                assert driven.elapsed <= 40, driven.elapsed  # the lease fails within 2 x interval, then kill
            elif row == "9_python3_missing_prep_error":
                driven = _drive(tmp_path, server, project_id, monkeypatch, agent=agent, budget=budget, prep_fail=True)
                assert driven.run.deadline is None  # the forward path: exactly Phase 2
                assert driven.outcome == "success"
                assert budget - 5 <= driven.elapsed <= budget + 20, driven.elapsed
            elif row == "10_tampered_wrapper":
                standin = tmp_path / "standin_wrapper.py"
                standin.write_text(STANDIN_IGNORES.format(header=CODEX_HEADER, filler=70000))
                driven = _drive(
                    tmp_path, server, project_id, monkeypatch, agent=agent, budget=budget, wrapper_path=str(standin)
                )
                assert isinstance(driven.run.deadline, DeadlineRun) and driven.run.deadline.overrun  # overrun flagged
                assert budget + 15 - 2 <= driven.elapsed <= budget + 15 + 5, (
                    driven.elapsed
                )  # the granted deadline + 15 s
                assert driven.run.result is not None and (
                    driven.run.result.returncode,
                    driven.run.result.timed_out,
                ) == (124, True)
            elif row == "12_cancel":
                driven = _drive(tmp_path, server, project_id, monkeypatch, agent=agent, budget=budget, cancel_after=4)
                assert driven.outcome == "cancelled"
                assert driven.client.released == [(project_id, "i001", "w1")]
                assert driven.elapsed <= 20, driven.elapsed
            elif row == "13_lost_claim":
                detail = _project_detail(project_id)
                driven = _drive(
                    tmp_path,
                    server,
                    project_id,
                    monkeypatch,
                    agent=agent,
                    budget=budget,
                    client=LostClaimClient(detail),
                    real_lease=True,
                )
                assert driven.outcome == "failed"
                assert driven.client.released == [(project_id, "i001", "w1")]
                assert driven.elapsed <= 30, driven.elapsed
            else:
                raise AssertionError(row)
    finally:
        kill_tagged(tag)
    assert tagged(tag) == []


def _row_11_dispatcher_killed(tag: str, tmp_path: Path) -> None:
    """P3X4 row 11: a dispatcher killed (SIGKILL) after an extension was written ends its wrapper-path run at the
    extended deadline, not at the budget and not never (spec §2.3, as P3D16's probe does, around a LocalBackend with no
    server so its budget and offset are seconds)."""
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
        extended_at = time.monotonic()
        assert line[0] == "extended", line
        folder = Path(line[1]).parent
        dispatcher.kill()
        dispatcher.wait(10)
        assert dispatcher.returncode == -signal.SIGKILL
        time.sleep(max(0.0, extended_at + 3.4 - time.monotonic()))
        assert "agent" in survivors(tag)  # past the 3 s budget, still alive on the extended deadline
        assert wait_for(lambda: "agent" not in survivors(tag), timeout=6.0)
        ended_at = time.monotonic() - extended_at
        assert 4.5 <= ended_at <= 5.8, ended_at
    finally:
        dispatcher.kill()
        kill_tagged(tag)
        if folder is not None and folder.name.startswith("cairn-repair-"):
            subprocess.run(["rm", "-rf", str(folder)], check=False)


# --------------------------------------------------------------------------- P3X1: the shadow differential (I2)


# The driver runs one tree's dispatcher against a shadow-mode fake server, in a subprocess with that tree's cairn/src
# as PYTHONPATH and the worktree's cairn/tests beside it (so only cairn/src differs, spec §17). It runs the
# housekeeping thread over a fixed number of passes, with a copy folder so each pass sends GET /projects, collecting
# the housekeeping thread's DEBUG records from the root (urllib3 included), as DS2's harness does; then DS5's 4 CLIs x
# 9 endings through run_explore_task_with_repair against the same fake server, collecting, per run, the backend's
# calls (commands and process calls), the server's requests, the outcome, and every cairn.* record by thread. The
# base (BASE_REV) has no opt-in and no settings module; a tree run sets the opt-in when asked, so its housekeeping
# fetches GET /repair/settings and its explore runs start only once that shadow-mode snapshot is in hand.
P3X1_DRIVER = r'''
import json, logging, os, re, sys, threading, time
from pathlib import Path

for name in ("HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy"):
    os.environ.pop(name, None)
os.environ["NO_PROXY"] = os.environ["no_proxy"] = "127.0.0.1,localhost"

opt_in, passes, out = sys.argv[1], int(sys.argv[2]), sys.argv[3]
WORK = str(Path(out).parent)  # this subprocess's work dir (base-run | tree-off-run | tree-on-run); set aside below

from conftest import make_intent
from repair_dispatcher_runs import (
    CLIS, ENDINGS, RecordingClient, ScriptedBackend, make_token_file, normalize, run_config, run_project, scripts_for,
)
from repair_dispatcher_support import RecordedRequest, Reply, fake_server, json_reply

import cairn
from cairn.dispatcher.repair import config as repair_config
from cairn.dispatcher.repair import explore as repair_explore
from cairn.dispatcher.repair import housekeeping, session_ids, shadow, transcripts
from cairn.dispatcher.repair.explore import run_explore_task_with_repair
from cairn.dispatcher.runtime.cancellation import TaskCancellation
from cairn.dispatcher.runtime.heartbeat import HeartbeatLease

try:
    from cairn.dispatcher.repair import settings as repair_settings  # Phase 3 only
except ImportError:
    repair_settings = None

# A shadow-mode Phase 3 server answer (spec 4.1, 7.6); a Phase 2 server would answer its own constants, but the base
# never fetches it (no opt-in, no settings module), so this is read only by a tree run with the opt-in.
SHADOW_SETTINGS = {
    "shadow": True, "slice_seconds": 600, "max_extensions_per_run": 0, "max_extended_runs": 0,
    "max_detached_per_project": 0, "max_detached_total": 0, "max_detached_seconds": 0,
    "review": {"open_fraction": 0.75, "close_fraction": 0.8, "accept_margin_seconds": 10, "min_window_seconds": 350,
               "digest_time_margin_seconds": 5, "reviewable_cli_types": ["claudecode", "codex", "pi"]},
    "roles_configured": {"agent": True, "dispatcher": True}, "agent_last_seen_at": None,
    "max_extensions_per_intent": 0, "apply_requested": False, "apply_blocked_by": None, "owner_code": "not_configured",
}
PROJECTS = [{"id": "proj_001", "title": "proj_001", "status": "active", "bootstrap_enabled": True,
             "created_at": "2026-11-14T10:00:00Z", "repair_enabled": True, "fact_count": 2, "intent_count": 0,
             "working_intent_count": 0, "unclaimed_intent_count": 0, "hint_count": 0}]
RUN_PUT = re.compile(r"/repair/runs/([^/?]+)$")
RUN_END = re.compile(r"/repair/runs/([^/?]+)/end$")


def responder(request):
    path = request.path.split("?", 1)[0]
    if request.method == "GET" and path == "/repair/settings":
        return json_reply(200, SHADOW_SETTINGS)
    if request.method == "GET" and path == "/projects":
        return json_reply(200, PROJECTS)
    put = RUN_PUT.fullmatch(path)
    if request.method == "PUT" and put is not None:
        return json_reply(201, {"created": True, "run": {"run_id": put.group(1)}})
    end = RUN_END.fullmatch(path)
    if request.method == "POST" and end is not None:
        return json_reply(200, {"created": False, "run": {"run_id": end.group(1)}})
    return json_reply(404, {"detail": "Not Found"})


# by_thread of test_repair_deadline_dispatcher, inlined here because that module imports Phase 3's deadline.py, which
# the base lacks: every cairn.* record by thread, with run ids, durations and the session-source race set aside.
RUN_ID_HEX = re.compile(r"\b[0-9a-f]{32}\b")
TIMES = re.compile(r"\b(execute_s|after_s)=[0-9.]+")
SESSION_SOURCE = re.compile(r"(repair shadow session registered\b.*\bsource=)(?:output|final_output)\b")


def set_aside_work(value):
    """Replace this subprocess's work dir with <work> BEFORE normalize() runs. The work dir differs per subprocess
    (base-run vs tree-*-run) and can embed a uuid (a basetemp under the session scratchpad), which normalize() rewrites
    to <uuidN>; a raw replace of the work dir afterwards would then miss and leave the differing suffix to fail the
    comparison. Stripping it whole first makes the set-aside independent of the basetemp path (spec §17)."""
    if isinstance(value, str):
        return value.replace(WORK, "<work>")
    if isinstance(value, tuple):
        return tuple(set_aside_work(item) for item in value)
    if isinstance(value, list):
        return [set_aside_work(item) for item in value]
    if isinstance(value, dict):
        return {key: set_aside_work(item) for key, item in value.items()}
    return value


def by_thread(records):
    names = {}
    found = {}
    for record in records:
        if record.name.startswith("cairn."):
            message = set_aside_work(record.getMessage())
            message = TIMES.sub(r"\1=<s>", RUN_ID_HEX.sub("<run>", message))
            message = SESSION_SOURCE.sub(r"\1<from_output>", message)
            found.setdefault(record.threadName or "", []).append([record.name, record.levelno, normalize(message, names)])
    return found


class CollectThread(logging.Handler):
    """The DEBUG records of one thread, from the root (as DS2's harness collects the housekeeping thread's)."""

    def __init__(self, thread_name):
        super().__init__(logging.DEBUG)
        self.thread_name = thread_name
        self.records = []

    def emit(self, record):
        if record.threadName == self.thread_name:
            self.records.append([record.name, record.levelno, record.getMessage()])


class CollectAll(logging.Handler):
    def __init__(self):
        super().__init__(logging.DEBUG)
        self.records = []

    def emit(self, record):
        self.records.append(record)


class StopAfter:
    def __init__(self, passes):
        self.passes = passes
        self.waits = 0

    def wait(self, timeout=None):
        self.waits += 1
        if self.waits >= self.passes:
            return True
        time.sleep(0.05)
        return False


def reset_run_state():
    # Per-run reset: the reporter's cached config and in-flight runs, but NOT the opt-in and the shadow snapshot, so
    # that each DS5 run's P1 meets the snapshot the housekeeping took, not none (spec 17 P3X1; else P3M57 hides).
    repair_config._LOADER = repair_config._Loader()
    transcripts._reporting = {}
    session_ids.PROBE_INTERVAL_SECONDS = 0.05
    shadow.RETRY_DELAY_SECONDS = 0.01
    shadow.TASK_DONE_GRACE_SECONDS = 5


def fresh_process_state():
    reset_run_state()
    if repair_settings is not None:
        repair_settings._PROCESS = repair_settings._Process()


def run_housekeeping(config, tmp, port):
    run_dir = tmp / "copies" / "proj_001" / ("0123456789abcdef" * 2)
    run_dir.mkdir(parents=True)
    (run_dir / "transcript.jsonl").write_bytes(b'{"type":"x"}\n')
    housekeeping._STOP = StopAfter(passes)
    handler = CollectThread(housekeeping.THREAD_NAME)
    root = logging.getLogger()
    root.addHandler(handler)
    root.setLevel(logging.DEBUG)
    try:
        thread = threading.Thread(target=housekeeping._housekeeping, args=(config,), name=housekeeping.THREAD_NAME)
        thread.start()
        thread.join(timeout=60)
    finally:
        root.removeHandler(handler)
    return [[n, lv, m.replace(f":{port}", ":<port>")] for n, lv, m in handler.records]


def run_one(server, config, cli, ending):
    captured = []
    real_new = repair_explore._new_shadow_run

    def capture(*a, **k):
        run = real_new(*a, **k)
        captured.append(run)
        return run

    repair_explore._new_shadow_run = capture
    intent = make_intent("i001")
    project = run_project(intent, repair=True)
    client = RecordingClient(project)
    backend = ScriptedBackend(scripts_for(cli, ending))

    class Lease:
        failure = None
        def start(self): pass
        def stop(self): pass
        def attach_process(self, _p): pass

    lease = Lease()
    real_lease = HeartbeatLease.for_intent
    HeartbeatLease.for_intent = lambda *a, **k: lease
    cancellation = TaskCancellation()
    if ending == "cancelled":
        cancellation.cancel("project stopped")
    handler = CollectAll()
    root = logging.getLogger()
    root.addHandler(handler)
    root.setLevel(logging.DEBUG)
    before = len(server.requests)
    try:
        outcome = run_explore_task_with_repair(config, client, backend, project, "facts: []\n", intent,
                                               config.workers[0], cancellation)
        for run in captured:
            if run is not None and run.thread is not None:
                run.thread.join(timeout=15)
    finally:
        HeartbeatLease.for_intent = real_lease
        repair_explore._new_shadow_run = real_new
        root.removeHandler(handler)
    run_ids = [run.run_id for run in captured if run is not None]
    requests = []
    for request in server.requests[before:]:
        rid = None
        for candidate in run_ids:
            if candidate in request.path:
                rid = candidate
                break
        if rid is None:
            continue
        try:
            body = json.loads(request.body) if request.body else None
        except ValueError:
            body = None
        if isinstance(body, dict):
            for key in ("started_seconds_ago", "exited_seconds_ago"):
                if key in body:
                    body[key] = "<seconds>"
            if isinstance(body.get("locator"), dict):
                body["locator"] = {**body["locator"], "dispatcher_started_at": "<time>",
                                   "prompt_marker": re.sub(r"[0-9a-f]{12}", "<hex>", str(body["locator"].get("prompt_marker")))}
        path = request.path.replace(rid, "<run>")
        requests.append([request.method, path, normalize(set_aside_work(body), {})])
    return {
        "outcome": outcome,
        "backend": repr(normalize(set_aside_work(backend.log), {})),
        "client": repr(normalize(set_aside_work(client.calls), {})),
        "requests": requests,
        "records": by_thread(handler.records),
    }


tmp = Path(out).parent
token = make_token_file(tmp, "test-dispatcher-token-not-a-secret-0001")
with fake_server(responder) as server:
    fresh_process_state()
    if opt_in == "on" and repair_settings is not None:
        os.environ["CAIRN_DISPATCH_REPAIR_APPLY"] = "1"
        repair_settings.read_opt_in()
    config = run_config("codex", server.base_url, token, tmp / "copies")
    housekeeping.HOUSEKEEPING_INTERVAL_SECONDS = 0.05
    # The housekeeping takes the server's shadow-mode snapshot into the opt-in run's settings, so that each DS5 run's
    # P1 meets that snapshot (not none). The DS5 runs are local, so the wrapper path, were P1 to pass wrongly, would
    # change the backend's command without a daemon (P3M57's run with the opt-in).
    hk_records = run_housekeeping(config, tmp, server.base_url.rsplit(":", 1)[1])
    ds5 = {}
    for cli in CLIS:
        run_config_cli = run_config(cli, server.base_url, token, tmp / "copies", execution="local")
        for ending in ENDINGS:
            reset_run_state()
            ds5[f"{cli}:{ending}"] = run_one(server, run_config_cli, cli, ending)

report = json.dumps({"hk_records": hk_records, "ds5": ds5})
# set_aside_work() already replaced the work dir in the normalized ds5 values above (where it appears in the "repair
# shadow configured" line's transcript_root), before normalize() could rewrite a uuid in it. The hk_records are raw,
# so set their work dir aside here on the serialized report, as the json string json.dumps() writes for it.
report = report.replace(json.dumps(str(tmp))[1:-1], "<work>")
Path(out).write_text(json.dumps({"cairn": cairn.__file__, "report": report}))
'''


def _p3x1_run(src: Path, work: Path, opt_in: str, passes: int) -> dict[str, Any]:
    """Run the driver with `src` as cairn/src and the worktree's cairn/tests beside it; its report."""
    work.mkdir(parents=True, exist_ok=True)
    (work / "home").mkdir(exist_ok=True)
    out = work / "report.json"
    driver = work / "driver.py"
    driver.write_text(P3X1_DRIVER)
    env = {name: value for name, value in os.environ.items() if not name.startswith(("CAIRN_", "PYTHON"))}
    env.update(
        {
            "PYTHONPATH": os.pathsep.join([str(src), str(Path(__file__).resolve().parent)]),
            "PYTHONDONTWRITEBYTECODE": "1",
            "HOME": str(work / "home"),
            "TZ": "UTC",
            "NO_PROXY": "127.0.0.1,localhost",
            "no_proxy": "127.0.0.1,localhost",
        }
    )
    result = subprocess.run(
        [sys.executable, "-B", str(driver), opt_in, str(passes), str(out)],
        env=env,
        cwd=work,
        capture_output=True,
        text=True,
        timeout=600,
        check=False,
    )
    assert result.returncode == 0, f"P3X1 driver ({opt_in}) failed (exit {result.returncode}):\n{result.stderr[-4000:]}"
    outer = json.loads(out.read_text())
    assert Path(outer["cairn"]).resolve().is_relative_to(src.resolve()), outer["cairn"]
    return json.loads(outer["report"])


_SETTINGS_FORMS = (
    re.compile(r"Starting new HTTP connection \(\d+\): 127\.0\.0\.1:<port>"),
    re.compile(r"Resetting dropped connection: 127\.0\.0\.1"),
    re.compile(r'http://127\.0\.0\.1:<port> "GET /repair/settings HTTP/1\.1" \d+ (\d+|None|-1)'),
)


def _set_aside_settings(records: list[list[Any]]) -> list[list[Any]]:
    """Drop every urllib3.connectionpool record of the housekeeping thread that matches one of the settings fetch's
    three forms whole, and nothing else (spec §2.1, §17). Applied to both sides' records."""
    kept = []
    for name, level, message in records:
        if name == "urllib3.connectionpool" and any(form.fullmatch(message) for form in _SETTINGS_FORMS):
            continue
        kept.append([name, level, message])
    return kept


def test_the_shadow_differential(tmp_path: Path) -> None:
    """P3X1 (I2): Phase 3 code with apply mode off behaves exactly as the code Phase 3 is built on (BASE_REV, run in a
    subprocess as the paragraph on the Phase 2 code says), over DS5's 4 CLIs x 9 endings and the housekeeping thread,
    run against the same shadow-mode fake server: the dispatcher without its opt-in, then with it. The dispatcher's
    commands, process calls, requests, outcomes and every log record are identical; the run with the opt-in differs
    only by the housekeeping thread's GET /repair/settings and the urllib3 records it changes, set aside on both sides
    (spec §2.1, §2.2 row 4). The server-answer and -row half of I2 is P3S22 (test_repair_apply_server.py), which this
    spec names the server half of P3X1. The floor keeps its real value (§17)."""
    base_src = base_cairn_src(tmp_path)
    base = _p3x1_run(base_src, tmp_path / "base-run", "off", passes=3)
    tree_off = _p3x1_run(REPO / "cairn" / "src", tmp_path / "tree-off-run", "off", passes=3)
    tree_on = _p3x1_run(REPO / "cairn" / "src", tmp_path / "tree-on-run", "on", passes=3)

    # The dispatcher half: DS5's runs are byte for byte the base's, with and without the opt-in (I2, §2.2).
    assert set(tree_off["ds5"]) == set(base["ds5"]) == set(tree_on["ds5"])
    assert len(base["ds5"]) == len(CLIS) * len(ENDINGS)
    for key in base["ds5"]:
        assert tree_off["ds5"][key] == base["ds5"][key], key
        assert tree_on["ds5"][key] == base["ds5"][key], key

    # The housekeeping half: without the opt-in nothing differs (no GET /repair/settings is sent). With the opt-in,
    # only the settings fetch and the urllib3 records it changes differ, and are set aside on both sides (§2.1).
    assert tree_off["hk_records"] == base["hk_records"]
    assert any("GET /repair/settings" in message for _n, _lv, message in tree_on["hk_records"])
    assert not any("GET /repair/settings" in message for _n, _lv, message in base["hk_records"])
    assert _set_aside_settings(tree_on["hk_records"]) == _set_aside_settings(base["hk_records"])
    # The set-aside is that narrow: every urllib3 record of the housekeeping thread is to the fake server on
    # 127.0.0.1, so a stray request to any other address would leave its own records and still fail the comparison.
    assert all(
        "127.0.0.1" in message for name, _lv, message in tree_on["hk_records"] if name == "urllib3.connectionpool"
    )

    # No "repair issue texts" line and the review line's literal mode=shadow applied=false belong to the server half
    # (P3S22); here, every dispatcher record is identical, so neither side logs anything the other does not.
