"""Phase 3 deadline wrapper tests P3W1-P3W15 (spec 9.4 rules W1-W13, 17) under the real LocalProcess.

The wrapper runs as the dispatcher runs it locally, `<python> -I -S <absolute path> <deadline file> <budget> --
<agent>`, started by LocalProcess with a ceiling as its timeout (spec 9.5). Its container rules (--sigcont) also run
here in a replica of the exec, GNU `timeout -k 5s` as the exec root in a session of its own, as runc starts a docker
exec, against today's unwrapped run under the same `timeout`; test_repair_deadline_docker.py runs the same cases in
containers on a real daemon. Every run checks that the wrapper writes nothing of its own to stdout or stderr (P3W14),
and every process a test starts is ended before it returns.
"""

from __future__ import annotations

import ast
import errno
import itertools
import json
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from repair_deadline_support import (
    CEILING_MARGIN_SECONDS,
    MALFORMED_LINES,
    NO_SHEBANG_SCRIPT,
    OWN_ENDINGS,
    PY38_BUILTINS,
    PY38_MODULE_ATTRIBUTES,
    PY38_MODULES,
    PY38_OBJECT_ATTRIBUTES,
    STARTED,
    STOP_LINE,
    WRAPPER_PATH,
    WRAPPER_SOURCE,
    ends_by_itself,
    failing_reader_argv,
    roles,
    simple_agent,
    stand_in,
    start_to_term,
    timing_agent,
    wrapper_uses,
)

from cairn.dispatcher.repair import deadline_wrapper
from cairn.dispatcher.runtime.local_process import LocalProcess

SETTLE_SECONDS = 0.5  # before survivors are listed, as the research's checks waited
TIMEOUT = shutil.which("timeout")
_COUNTER = itertools.count()


def gnu_timeout() -> bool:
    if TIMEOUT is None:
        return False
    version = subprocess.run([TIMEOUT, "--version"], capture_output=True, text=True, check=False).stdout
    return "GNU coreutils" in version


needs_gnu_timeout = pytest.mark.skipif(not gnu_timeout(), reason="the replica of the exec needs GNU coreutils timeout")


# --------------------------------------------------------------------------- processes


def processes() -> list[tuple[int, list[str], str]]:
    found = []
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        try:
            raw = Path(f"/proc/{entry}/cmdline").read_bytes()
            stat_line = Path(f"/proc/{entry}/stat").read_text()
        except OSError:
            continue
        argv = [part.decode("utf-8", "replace") for part in raw.split(b"\0") if part]
        found.append((int(entry), argv, stat_line.rsplit(")", 1)[1].split()[0]))
    return found


def survivors(tag: str) -> list[str]:
    return roles(tag, [(argv, state) for _, argv, state in processes()])


def kill_tagged(tag: str) -> None:
    for pid, argv, _ in processes():
        if pid != os.getpid() and any(tag in part for part in argv):
            with suppress(ProcessLookupError, PermissionError):
                os.kill(pid, signal.SIGKILL)


@pytest.fixture
def tag() -> Iterator[str]:
    value = f"p3w{os.getpid()}t{next(_COUNTER)}z"
    yield value
    kill_tagged(value)
    time.sleep(0.1)
    assert survivors(value) == [], "a process of this test outlived it"


# --------------------------------------------------------------------------- runs


@dataclass
class Ended:
    returncode: int | None
    timed_out: bool
    cancelled: bool
    stdout: str
    stderr: str
    elapsed: float
    survivors: list[str]
    marks: dict[str, float] = field(default_factory=dict)


@dataclass
class Context:
    process: Any
    started: float
    path: Path
    marks: dict[str, float]


Action = tuple[float, Callable[[Context], None]]


def write_line(path: Path, content: str | bytes) -> None:
    """As the dispatcher's local writer: a temporary name, then a rename over the file (spec 9.6)."""
    data = content.encode() if isinstance(content, str) else content
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_bytes(data)
    os.replace(temporary, path)


def line(content: str | bytes) -> Callable[[Context], None]:
    def act(ctx: Context) -> None:
        write_line(ctx.path, content)
        ctx.marks["line"] = time.monotonic() - ctx.started

    return act


def lease_kill(ctx: Context) -> None:
    ctx.marks["kill_called"] = time.monotonic() - ctx.started
    ctx.process.kill()
    ctx.marks["kill_returned"] = time.monotonic() - ctx.started


def outside(signum: int) -> Callable[[Context], None]:
    def act(ctx: Context) -> None:
        os.kill(ctx.process._process.pid, signum)
        ctx.marks["signal"] = time.monotonic() - ctx.started

    return act


def group_signal(signum: int) -> Callable[[Context], None]:
    """To the exec root's group: SIGKILL is today's kill helper, SIGTERM the stop sequence's fallback (spec 9.8)."""

    def act(ctx: Context) -> None:
        os.killpg(ctx.process.pid, signum)
        ctx.marks["signal"] = time.monotonic() - ctx.started

    return act


def schedule(ctx: Context, actions: tuple[Action, ...] | list[Action], stop: threading.Event) -> list[threading.Thread]:
    threads = []
    for at, act in actions:

        def body(at: float = at, act: Callable[[Context], None] = act) -> None:
            if not stop.wait(max(0.0, ctx.started + at - time.monotonic())):
                act(ctx)

        thread = threading.Thread(target=body, daemon=True)
        thread.start()
        threads.append(thread)
    return threads


def run_local(
    argv: list[str],
    *,
    cwd: Path,
    timeout: int,
    tag: str,
    path: Path | None = None,
    actions: tuple[Action, ...] | list[Action] = (),
    env: dict[str, str] | None = None,
) -> Ended:
    process = LocalProcess(argv, cwd=str(cwd), env=dict(os.environ) if env is None else env, timeout_seconds=timeout)
    stop = threading.Event()
    ctx = Context(process, time.monotonic(), path or cwd / "deadline", {})
    process.start()
    threads = schedule(ctx, actions, stop)
    result = process.communicate(timeout=None)
    elapsed = time.monotonic() - ctx.started
    stop.set()
    for thread in threads:
        thread.join(timeout=15)
    time.sleep(SETTLE_SECONDS)
    left = survivors(tag)
    kill_tagged(tag)
    return Ended(
        result.returncode, result.timed_out, result.cancelled, result.stdout, result.stderr, elapsed, left, ctx.marks
    )


def run_replica(
    inner: list[str],
    *,
    cwd: Path,
    ceiling: int,
    tag: str,
    path: Path | None = None,
    actions: tuple[Action, ...] | list[Action] = (),
    env: dict[str, str] | None = None,
) -> Ended:
    """The exec as runc starts it: `timeout -k 5s <ceiling>s <inner>` in a session of its own."""
    assert TIMEOUT is not None
    stop = threading.Event()
    started = time.monotonic()
    root = subprocess.Popen(
        [TIMEOUT, "-k", "5s", f"{ceiling}s", *inner],
        cwd=cwd,
        env=env,
        start_new_session=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    ctx = Context(root, started, path or cwd / "deadline", {})
    threads = schedule(ctx, actions, stop)
    out, err = root.communicate(timeout=ceiling + 30)
    elapsed = time.monotonic() - started
    stop.set()
    for thread in threads:
        thread.join(timeout=15)
    time.sleep(SETTLE_SECONDS)
    left = survivors(tag)
    kill_tagged(tag)
    return Ended(
        root.returncode,
        False,
        False,
        out.decode(errors="replace"),
        err.decode(errors="replace"),
        elapsed,
        left,
        ctx.marks,
    )


def wrapper_argv(
    path: Path | str, budget: int | str, agent: list[str], *, sigcont: bool = False, python: str = sys.executable
) -> list[str]:
    """The local command line of spec 9.5 (with --sigcont, the container's)."""
    return [
        python,
        "-I",
        "-S",
        str(WRAPPER_PATH),
        *(["--sigcont"] if sigcont else []),
        str(path),
        str(budget),
        "--",
        *agent,
    ]


def parallel(*calls: Callable[[], Ended]) -> list[Ended]:
    with ThreadPoolExecutor(max_workers=len(calls)) as pool:
        return list(pool.map(lambda call: call(), calls))


def folder(tmp_path: Path, name: str) -> Path:
    path = tmp_path / name
    path.mkdir()
    return path


def assert_only_agent_output(ended: Ended, stdout: str = STARTED, stderr: str = "") -> None:
    """P3W14 (W10): the streams hold the agent's output only."""
    assert ended.stdout == stdout
    assert ended.stderr == stderr


# --------------------------------------------------------------------------- P3W1-P3W5: the deadline and its file


def test_p3w1_budget_from_the_command_line(tmp_path: Path, tag: str) -> None:
    """W2: 124 at the budget, with no deadline file and with the dispatcher's first line `1 <budget> end`."""
    cases = {"no_file": None, "dispatchers_first_line": "1 2 end\n"}

    def run(name: str) -> Ended:
        here = folder(tmp_path, name)
        sub = f"{tag}{name}."
        path = here / "deadline"
        first_line = cases[name]
        if first_line is not None:
            write_line(path, first_line)
        return run_local(wrapper_argv(path, 2, simple_agent(sub)), cwd=here, timeout=32, tag=sub)

    for name, ended in zip(cases, parallel(*[lambda name=name: run(name) for name in cases]), strict=True):
        assert ended.returncode == 124, name
        assert not ended.timed_out, name
        assert 1.95 <= ended.elapsed <= 2.6, (name, ended.elapsed)
        assert ended.survivors == [], name
        assert_only_agent_output(ended)


def test_p3w2_offset_extension_counts_from_the_wrappers_start(tmp_path: Path, tag: str) -> None:
    """W3: `2 <budget + 3> end` written at 2 s ends the run at the wrapper's start plus the offset, within 0.3 s; read
    as seconds left from the read (P3M20), it would end the run about 2 s later. The agent starts a few milliseconds
    after the wrapper's own start and records its start and its TERM on one clock."""
    budget, offset = 3, 6
    path = tmp_path / "deadline"
    ended = run_local(
        wrapper_argv(path, budget, timing_agent(tag)),
        cwd=tmp_path,
        timeout=budget + 30,
        tag=tag,
        actions=[(2.0, line(f"2 {offset} end\n"))],
    )

    assert ended.returncode == 124
    assert 1.95 <= ended.marks["line"] <= 2.3
    assert abs(start_to_term(ended.stdout) - offset) <= 0.3, ended.stdout
    assert offset - 0.25 <= ended.elapsed <= offset + 0.35  # LocalProcess's clock starts some 35 ms before the wrapper
    assert ended.survivors == []
    assert ended.stderr == ""


def test_p3w3_terminal_stop_line(tmp_path: Path, tag: str) -> None:
    cases = {
        "written_at_1s": (None, [(1.0, line(STOP_LINE))], 0.95, 2.3),
        "before_the_start": (STOP_LINE, [], 0.0, 0.8),
        "after_a_version": ("9 40 end\n", [(1.0, line(STOP_LINE))], 0.95, 2.3),
        "after_the_highest_version": (f"{(1 << 62) - 1} 40 end\n", [(1.0, line(STOP_LINE))], 0.95, 2.3),
    }

    def run(name: str) -> Ended:
        first, actions, _, _ = cases[name]
        here = folder(tmp_path, name)
        path = here / "deadline"
        if first is not None:
            write_line(path, first)
        return run_local(
            wrapper_argv(path, 30, simple_agent(f"{tag}{name}.")),
            cwd=here,
            timeout=60,
            tag=f"{tag}{name}.",
            actions=actions,
        )

    results = dict(zip(cases, parallel(*[lambda name=name: run(name) for name in cases]), strict=True))
    for name, ended in results.items():
        _, _, low, high = cases[name]
        assert ended.returncode == 124, name
        assert low <= ended.elapsed <= high, (name, ended.elapsed)
        assert ended.survivors == [], name
        if name == "before_the_start":  # ended at once, maybe before it printed
            assert ended.stdout in ("", STARTED) and ended.stderr == ""
        else:
            assert_only_agent_output(ended)


def test_p3w4_ignored_lines(tmp_path: Path, tag: str) -> None:
    """W3, W5: a malformed line, or none, leaves a 2 s budget as it is; an equal or lower version, however it would
    move the deadline, leaves the deadline of the version taken."""

    def ignored(name: str, content: bytes | None) -> Ended:
        here = folder(tmp_path, name)
        path = here / "deadline"
        if content is not None:
            write_line(path, content)
        return run_local(
            wrapper_argv(path, 2, simple_agent(f"{tag}{name}.")), cwd=here, timeout=32, tag=f"{tag}{name}."
        )

    cases: dict[str, bytes | None] = {**MALFORMED_LINES, "missing": None}
    names = list(cases)
    for batch in range(0, len(names), 15):
        chunk = names[batch : batch + 15]
        for name, ended in zip(
            chunk, parallel(*[lambda name=name: ignored(name, cases[name]) for name in chunk]), strict=True
        ):
            assert ended.returncode == 124, name
            assert 1.9 <= ended.elapsed <= 2.9, (name, ended.elapsed)
            assert_only_agent_output(ended)

    def ordered(name: str, later: str) -> Ended:
        here = folder(tmp_path, name)
        path = here / "deadline"
        write_line(path, "5 4 end\n")  # version 5: the deadline is the wrapper's start plus 4 s
        return run_local(
            wrapper_argv(path, 2, simple_agent(f"{tag}{name}.")),
            cwd=here,
            timeout=32,
            tag=f"{tag}{name}.",
            actions=[(1.2, line(later))],
        )

    later_lines = {
        "equal_earlier": "5 1 end\n",
        "equal_later": "5 9 end\n",
        "lower_earlier": "4 1 end\n",
        "lower_later": "4 9 end\n",
    }
    for name, ended in zip(
        later_lines,
        parallel(*[lambda n=n, text=text: ordered(n, text) for n, text in later_lines.items()]),
        strict=True,
    ):
        assert ended.returncode == 124, name
        assert 3.9 <= ended.elapsed <= 4.6, (name, ended.elapsed)
        assert_only_agent_output(ended)


def test_p3w5_fifo_symlink_or_directory_at_the_path_never_blocks(tmp_path: Path, tag: str) -> None:
    def make_fifo(path: Path) -> None:
        os.mkfifo(path)

    def make_symlink(path: Path) -> None:
        target = path.with_name("target")
        target.write_text("2 9 end\n")  # followed, it would extend the run to 9 s
        path.symlink_to(target)

    def make_directory(path: Path) -> None:
        path.mkdir()

    def make_symlink_to_fifo(path: Path) -> None:
        target = path.with_name("fifo")
        os.mkfifo(target)
        path.symlink_to(target)

    makers = {
        "fifo": make_fifo,
        "symlink": make_symlink,
        "directory": make_directory,
        "symlink_to_fifo": make_symlink_to_fifo,
    }

    def run(name: str) -> Ended:
        here = folder(tmp_path, name)
        path = here / "deadline"
        makers[name](path)
        # The ceiling is short: a wrapper blocked on the path (P3M5) is ended by LocalProcess at 8 s.
        return run_local(wrapper_argv(path, 2, simple_agent(f"{tag}{name}.")), cwd=here, timeout=8, tag=f"{tag}{name}.")

    for name, ended in zip(makers, parallel(*[lambda name=name: run(name) for name in makers]), strict=True):
        assert ended.returncode == 124, name
        assert not ended.timed_out, name
        assert 1.9 <= ended.elapsed <= 2.9, (name, ended.elapsed)
        assert ended.survivors == [], name
        assert_only_agent_output(ended)


# --------------------------------------------------------------------------- P3W6: leftovers


def test_p3w6_leftovers_at_a_deadline_are_todays(tmp_path: Path, tag: str) -> None:
    """W6: at a deadline, TERM to the agent and its group and KILL only if the agent outlived the 5 s grace, as
    LocalProcess and `timeout -k 5s` do today: the TERM-ignoring child of an agent that left on TERM survives, and so
    does a setsid child (P3M23)."""

    def run(name: str, leave: float | None, how: str) -> Ended:
        here = folder(tmp_path, name)
        sub = f"{tag}{name}."
        agent = stand_in(sub, leave=leave)
        if how == "today_local":
            return run_local(agent, cwd=here, timeout=2, tag=sub)
        if how == "wrapper_local":
            return run_local(wrapper_argv(here / "deadline", 2, agent), cwd=here, timeout=32, tag=sub)
        if how == "today_timeout":
            return run_replica(agent, cwd=here, ceiling=2, tag=sub)
        return run_replica(wrapper_argv(here / "deadline", 2, agent, sigcont=True), cwd=here, ceiling=32, tag=sub)

    if not gnu_timeout():
        pytest.skip("the replica of the exec needs GNU coreutils timeout")
    hows = ("today_local", "wrapper_local", "today_timeout", "wrapper_timeout")
    agents = {"leaves_on_term": 0.0, "stubborn": None}
    runs = [(f"{kind}_{how}", leave, how) for kind, leave in agents.items() for how in hows]
    results = dict(zip([name for name, _, _ in runs], parallel(*[lambda r=r: run(*r) for r in runs]), strict=True))

    for how in ("wrapper_local", "wrapper_timeout"):
        assert results[f"leaves_on_term_{how}"].returncode == 124
        assert results[f"stubborn_{how}"].returncode == 124
        assert_only_agent_output(results[f"leaves_on_term_{how}"])
        assert_only_agent_output(results[f"stubborn_{how}"])
    for how in hows:
        assert results[f"leaves_on_term_{how}"].survivors == ["noterm", "setsid"], how
        assert results[f"stubborn_{how}"].survivors == ["setsid"], how
    for how in ("wrapper_local", "wrapper_timeout"):  # the 5 s grace, then KILL
        assert 6.8 <= results[f"stubborn_{how}"].elapsed <= 8.0, how


def test_p3w6_a_stopped_child_is_ended_as_today(tmp_path: Path, tag: str) -> None:
    """W6: `timeout` sends SIGCONT after its TERM, so a stopped process in the agent's group ends; LocalProcess sends
    none, so it stays stopped. The wrapper with --sigcont under `timeout -k 5s`, and without it under LocalProcess,
    leaves what today leaves (P3M38)."""

    def run(how: str) -> Ended:
        here = folder(tmp_path, how)
        sub = f"{tag}{how}."
        agent = stand_in(sub, children=("stopped",))
        if how == "today_local":
            return run_local(agent, cwd=here, timeout=2, tag=sub)
        if how == "wrapper_local":
            return run_local(wrapper_argv(here / "deadline", 2, agent), cwd=here, timeout=32, tag=sub)
        if how == "today_timeout":
            return run_replica(agent, cwd=here, ceiling=2, tag=sub)
        return run_replica(wrapper_argv(here / "deadline", 2, agent, sigcont=True), cwd=here, ceiling=32, tag=sub)

    if not gnu_timeout():
        pytest.skip("the replica of the exec needs GNU coreutils timeout")
    hows = ("today_local", "wrapper_local", "today_timeout", "wrapper_timeout")
    results = dict(zip(hows, parallel(*[lambda how=how: run(how) for how in hows]), strict=True))

    assert results["today_local"].survivors == ["stopped:T"]
    assert results["wrapper_local"].survivors == ["stopped:T"]
    assert results["today_timeout"].survivors == []
    assert results["wrapper_timeout"].survivors == []
    assert results["wrapper_local"].returncode == 124
    assert results["wrapper_timeout"].returncode == 124
    assert_only_agent_output(results["wrapper_local"])
    assert_only_agent_output(results["wrapper_timeout"])


def test_p3w6_after_the_stop_line_only_setsid_children_survive(tmp_path: Path, tag: str) -> None:
    """W6: after the terminal stop line, KILL to the agent's group after the grace in every case, as today's container
    kill() SIGKILLs the exec root's group (P3M34)."""

    def run(how: str, leave: float | None) -> Ended:
        name = f"{how}_{'stubborn' if leave is None else 'leaves'}"
        here = folder(tmp_path, name)
        sub = f"{tag}{name}."
        agent = stand_in(sub, leave=leave)
        path = here / "deadline"
        if how == "wrapper_local":
            return run_local(
                wrapper_argv(path, 30, agent), cwd=here, timeout=60, tag=sub, actions=[(1.0, line(STOP_LINE))]
            )
        if how == "wrapper_timeout":
            argv = wrapper_argv(path, 30, agent, sigcont=True)
            return run_replica(argv, cwd=here, ceiling=60, tag=sub, actions=[(1.0, line(STOP_LINE))])
        return run_replica(agent, cwd=here, ceiling=30, tag=sub, actions=[(1.0, group_signal(signal.SIGKILL))])

    if not gnu_timeout():
        pytest.skip("the replica of the exec needs GNU coreutils timeout")
    runs = [(how, leave) for how in ("wrapper_local", "wrapper_timeout", "today_kill_helper") for leave in (0.0, None)]
    results = parallel(*[lambda r=r: run(*r) for r in runs])
    for (how, leave), ended in zip(runs, results, strict=True):
        assert ended.survivors == ["setsid"], (how, leave)
        if how != "today_kill_helper":
            assert ended.returncode == 124, (how, leave)
            assert_only_agent_output(ended)
            # read within a second of the write; the stubborn agent then has its 5 s grace
            assert ended.elapsed <= (2.4 if leave == 0.0 else 7.4), (how, leave, ended.elapsed)


@needs_gnu_timeout
def test_p3w6_stop_line_during_a_deadlines_grace(tmp_path: Path, tag: str) -> None:
    """W6: during a deadline's grace the file is still read; a stop line written 0.5 s into it makes that grace's KILL
    unconditional, so the agent's TERM-ignoring child ends as under today's helper at that moment (P3M59)."""

    def run(how: str) -> Ended:
        here = folder(tmp_path, how)
        sub = f"{tag}{how}."
        agent = stand_in(sub, leave=4.5)  # leaves 4.5 s after its TERM
        path = here / "deadline"
        if how == "wrapper_timeout":
            argv = wrapper_argv(path, 2, agent, sigcont=True)
            return run_replica(argv, cwd=here, ceiling=32, tag=sub, actions=[(2.5, line(STOP_LINE))])
        if how == "wrapper_local":
            return run_local(
                wrapper_argv(path, 2, agent), cwd=here, timeout=32, tag=sub, actions=[(2.5, line(STOP_LINE))]
            )
        return run_replica(agent, cwd=here, ceiling=2, tag=sub, actions=[(2.5, group_signal(signal.SIGKILL))])

    hows = ("wrapper_timeout", "wrapper_local", "today_kill_helper")
    results = dict(zip(hows, parallel(*[lambda how=how: run(how) for how in hows]), strict=True))

    assert results["today_kill_helper"].survivors == ["setsid"]
    for how in ("wrapper_timeout", "wrapper_local"):
        ended = results[how]
        assert ended.returncode == 124, how
        assert ended.survivors == ["setsid"], how
        assert 6.3 <= ended.elapsed <= 7.6, (how, ended.elapsed)  # the grace ran on to the agent's exit at 4.5 s
        assert_only_agent_output(ended)


# The wrapper module imported by path and run by main(), with every os.kill and os.killpg it makes to another process
# appended to a file as `<kill|killpg> <target> <signal>` before the call goes through. Python 3.8 syntax.
SIGNAL_LOG_LAUNCHER = r"""
import importlib.util, os, sys
path, log = sys.argv[1], sys.argv[2]
spec = importlib.util.spec_from_file_location("deadline_wrapper_under_test", path)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
real_kill, real_killpg = os.kill, os.killpg
def record(kind, target, signum):
    with open(log, "a") as handle:
        handle.write("%s %d %d\n" % (kind, target, signum))
def kill(target, signum):
    if target != os.getpid():
        record("kill", target, signum)
    return real_kill(target, signum)
def killpg(target, signum):
    record("killpg", target, signum)
    return real_killpg(target, signum)
os.kill, os.killpg = kill, killpg
sys.exit(module.main([path] + sys.argv[3:]))
"""


def test_p3w6_each_signal_is_sent_as_todays_sender_sends_it(tmp_path: Path, tag: str) -> None:
    """W1, W6, W7 (build step 6, fix round 3): without --sigcont the wrapper signals the agent's group alone, which the
    agent leads, as LocalProcess._signal_group does today, so the agent gets one TERM at a deadline and after kill();
    with --sigcont it signals the agent and then its group, TERM and then SIGCONT, as GNU timeout's cleanup() does in a
    container today. A TERM to the agent and then to its group can reach it twice locally, where LocalProcess sends it
    once: a stand-in whose TERM trap runs a command then has that command killed by the second TERM, prints
    `Terminated` and runs its trap again."""
    term, kill, cont = int(signal.SIGTERM), int(signal.SIGKILL), int(signal.SIGCONT)
    cases: dict[str, tuple[list[str], int, bool, list[Action]]] = {
        "local_deadline": ([], 2, False, []),
        "local_deadline_stubborn": ([], 2, True, []),
        "local_kill": ([], 30, False, [(1.0, lease_kill)]),
        "container_deadline": (["--sigcont"], 2, False, []),
    }

    def run(name: str) -> tuple[Ended, list[tuple[str, int, int]]]:
        option, budget, stubborn, actions = cases[name]
        here = folder(tmp_path, name)
        log = here / "signals"
        agent = simple_agent(f"{tag}{name}.", stubborn=stubborn)
        argv = [sys.executable, "-I", "-S", "-c", SIGNAL_LOG_LAUNCHER, str(WRAPPER_PATH), str(log)]
        argv += [*option, str(here / "deadline"), str(budget), "--", *agent]
        ended = run_local(with_dispositions(argv), cwd=here, timeout=60, tag=f"{tag}{name}.", actions=actions)
        rows = [row.split(" ") for row in log.read_text().splitlines()] if log.exists() else []
        return ended, [(kind, int(target), int(signum)) for kind, target, signum in rows]

    with ThreadPoolExecutor(max_workers=len(cases)) as pool:
        results = dict(zip(cases, pool.map(run, cases), strict=True))

    for name, (ended, sent) in results.items():
        assert len({target for _, target, _ in sent}) == 1, (name, sent)  # the agent's pid, which is its group's id
        assert_only_agent_output(ended)
    sent_by = {name: [(kind, signum) for kind, _, signum in sent] for name, (_, sent) in results.items()}
    assert sent_by["local_deadline"] == [("killpg", term)]
    assert sent_by["local_deadline_stubborn"] == [("killpg", term), ("killpg", kill)]
    assert sent_by["local_kill"] == [("killpg", term)]
    assert sent_by["container_deadline"] == [("kill", term), ("killpg", term), ("kill", cont), ("killpg", cont)]
    assert results["local_deadline"][0].returncode == 124
    assert results["local_deadline_stubborn"][0].returncode == 124
    assert results["local_kill"][0].returncode == -15
    assert results["container_deadline"][0].returncode == 124


def test_p3w6_the_local_rule_falls_back_to_the_agent_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    """W1 without --sigcont, as LocalProcess._signal_group: the agent alone only when its group cannot be signalled,
    and never once the agent has been reaped, whose pid may belong to another process by then."""
    sent: list[tuple[int, int, bool]] = []
    group_answers: list[bool] = []

    def send_signal(pid: int, signum: int, group: bool) -> bool:
        sent.append((pid, signum, group))
        return group_answers.pop(0) if group else True

    monkeypatch.setattr(deadline_wrapper, "send_signal", send_signal)
    alive = SimpleNamespace(pid=4242, returncode=None)
    reaped = SimpleNamespace(pid=4242, returncode=0)
    cases = [(alive, True), (alive, False), (reaped, False)]
    expected = [
        [(4242, signal.SIGTERM, True)],
        [(4242, signal.SIGTERM, True), (4242, signal.SIGTERM, False)],
        [(4242, signal.SIGTERM, True)],
    ]
    for (agent, group_delivered), calls in zip(cases, expected, strict=True):
        sent.clear()
        group_answers[:] = [group_delivered]
        deadline_wrapper.signal_group_first(agent, signal.SIGTERM)
        assert sent == calls, (agent.returncode, group_delivered)
    sent.clear()
    group_answers[:] = [True]
    deadline_wrapper.signal_agent(alive, signal.SIGTERM)  # --sigcont: GNU timeout's order, the agent then its group
    assert sent == [(4242, signal.SIGTERM, False), (4242, signal.SIGTERM, True)]


# --------------------------------------------------------------------------- P3W7: signals from outside


DEFAULT_SIGNALS_LAUNCHER = r"""
import os, signal, sys
for name in ("SIGTERM", "SIGINT", "SIGHUP", "SIGPIPE", "SIGXFSZ"):
    signal.signal(getattr(signal, name), signal.SIG_DFL)
for name in sys.argv[1].split(",") if sys.argv[1] else []:
    signal.signal(getattr(signal, name), signal.SIG_IGN)
signal.pthread_sigmask(signal.SIG_SETMASK, [getattr(signal, name) for name in sys.argv[2].split(",") if name])
for name in sys.argv[3].split(",") if sys.argv[3] else []:
    os.kill(os.getpid(), getattr(signal, name))
os.execvp(sys.argv[4], sys.argv[4:])
"""


def with_dispositions(argv: list[str], ignored: str = "", blocked: str = "", pending: str = "") -> list[str]:
    """argv started with default dispositions for TERM, INT, HUP, PIPE and XFSZ (and `ignored` set to SIG_IGN) and with
    only `blocked` in its signal mask, so a test runner started with a signal ignored (a background job ignores INT) or
    blocked cannot change what is tested. `pending` (blocked signals only) is sent to the launcher itself before its
    exec, which keeps it pending: argv starts as if it had come during argv's own start-up."""
    return [sys.executable, "-I", "-S", "-c", DEFAULT_SIGNALS_LAUNCHER, ignored, blocked, pending, *argv]


def test_p3w7_outside_term_int_and_hup(tmp_path: Path, tag: str) -> None:
    """W7: an outside TERM, INT or HUP ends the agent's group (W6's deadline case with a 3 s grace) and the wrapper
    then dies from that signal; W8: a signal inherited as ignored stays ignored, so a HUP then changes nothing."""
    signals = {"TERM": signal.SIGTERM, "INT": signal.SIGINT, "HUP": signal.SIGHUP}

    def run(name: str, signum: int, leave: float | None) -> Ended:
        here = folder(tmp_path, name)
        sub = f"{tag}{name}."
        agent = stand_in(sub, children=("plain", "noterm"), leave=leave)
        argv = with_dispositions(wrapper_argv(here / "deadline", 30, agent))
        return run_local(argv, cwd=here, timeout=60, tag=sub, actions=[(1.0, outside(signum))])

    def ignored() -> Ended:
        here = folder(tmp_path, "hup_ignored")
        sub = f"{tag}hup_ignored."
        argv = with_dispositions(wrapper_argv(here / "deadline", 2, simple_agent(sub)), ignored="SIGHUP")
        return run_local(argv, cwd=here, timeout=32, tag=sub, actions=[(0.8, outside(signal.SIGHUP))])

    runs = [
        (f"{name}_{kind}", signum, leave)
        for name, signum in signals.items()
        for kind, leave in (("stubborn", None), ("leaves", 0.0))
    ]
    ended = parallel(ignored, *[lambda r=r: run(*r) for r in runs])
    results = dict(zip([name for name, _, _ in runs], ended[1:], strict=True))

    hup_ignored = ended[0]
    assert hup_ignored.returncode == 124  # W8: the inherited ignore stays, so the run reaches its 2 s deadline
    assert 1.95 <= hup_ignored.elapsed <= 2.6, hup_ignored.elapsed
    assert_only_agent_output(hup_ignored)

    for name, signum in signals.items():
        # The stubborn agent outlives its 3 s grace, so its group gets KILL; then the wrapper dies from the signal it
        # got (P3M6: a wrapper that signals its own group would die from that signal instead).
        stubborn = results[f"{name}_stubborn"]
        assert stubborn.returncode == -signum, name
        assert not stubborn.timed_out, name
        assert 2.9 <= stubborn.elapsed - stubborn.marks["signal"] <= 3.7, (name, stubborn.elapsed)
        assert stubborn.survivors == [], name
        assert_only_agent_output(stubborn)
        # An agent that leaves on TERM: no KILL without --sigcont, so its TERM-ignoring child survives (W7's local rule).
        leaves = results[f"{name}_leaves"]
        assert leaves.returncode == -signum, name
        assert leaves.elapsed - leaves.marks["signal"] <= 0.8, (name, leaves.elapsed)
        assert leaves.survivors == ["noterm"], name
        assert_only_agent_output(leaves)


def test_p3w7_local_kill_cancel_and_ceiling(tmp_path: Path, tag: str) -> None:
    """W7 without --sigcont: LocalProcess.kill() gives -15, and KILL goes to the agent's group only if the agent
    outlived its 3 s grace, so the TERM-ignoring and setsid children of an agent that leaves on TERM survive, as on
    the unwrapped agent today; LocalProcess's own timeout at the ceiling TERMs the wrapper: -15 with timed_out."""

    def run(name: str, wrapped: bool, leave: float | None, how: str) -> Ended:
        here = folder(tmp_path, name)
        sub = f"{tag}{name}."
        if how == "ceiling":
            argv = wrapper_argv(here / "deadline", 30, simple_agent(sub, stubborn=True))
            return run_local(argv, cwd=here, timeout=3, tag=sub)
        agent = stand_in(sub, leave=leave)
        argv = wrapper_argv(here / "deadline", 30, agent) if wrapped else agent
        act = lease_kill if how == "kill" else (lambda ctx: ctx.process.cancel("stopped"))
        return run_local(argv, cwd=here, timeout=60 if wrapped else 30, tag=sub, actions=[(1.0, act)])

    runs = {
        "today_kill": (False, 0.0, "kill"),
        "wrapper_kill": (True, 0.0, "kill"),
        "wrapper_cancel": (True, 0.0, "cancel"),
        "wrapper_kill_stubborn": (True, None, "kill"),
        "wrapper_ceiling": (True, None, "ceiling"),
    }
    results = dict(zip(runs, parallel(*[lambda name=name: run(name, *runs[name]) for name in runs]), strict=True))

    assert results["today_kill"].survivors == ["noterm", "setsid"]
    for name in ("wrapper_kill", "wrapper_cancel"):
        assert results[name].returncode == -15, name
        assert results[name].survivors == ["noterm", "setsid"], name
        assert results[name].elapsed <= 2.0, name
        assert_only_agent_output(results[name])
    assert results["wrapper_cancel"].cancelled
    stubborn = results["wrapper_kill_stubborn"]
    assert stubborn.returncode == -15
    assert 2.9 <= stubborn.marks["kill_returned"] - stubborn.marks["kill_called"] <= 3.7
    assert stubborn.survivors == ["setsid"]
    assert_only_agent_output(stubborn)
    ceiling = results["wrapper_ceiling"]
    assert ceiling.returncode == -15
    assert ceiling.timed_out
    assert 5.9 <= ceiling.elapsed <= 7.0, ceiling.elapsed
    assert ceiling.survivors == []
    assert_only_agent_output(ceiling)


@needs_gnu_timeout
def test_p3w7_container_rule_in_a_replica_of_the_exec(tmp_path: Path, tag: str) -> None:
    """W7 with --sigcont: after TERM to the exec root's group (the stop sequence's fallback), also with the wrapper in
    its W11 fallback, and after `timeout` at the ceiling, KILL goes to the agent's group after the grace in every case,
    so only the setsid child survives, as under today's kill helper; the wrapper's own deadline keeps W6's rule
    (P3M45)."""

    def run(how: str) -> Ended:
        here = folder(tmp_path, how)
        sub = f"{tag}{how}."
        agent = stand_in(sub)
        path = here / "deadline"
        if how == "today_kill_helper":
            return run_replica(agent, cwd=here, ceiling=60, tag=sub, actions=[(1.5, group_signal(signal.SIGKILL))])
        if how == "term_to_the_group":
            argv = wrapper_argv(path, 60, agent, sigcont=True)
            return run_replica(argv, cwd=here, ceiling=90, tag=sub, actions=[(1.5, group_signal(signal.SIGTERM))])
        if how == "term_to_the_group_in_w11_fallback":
            argv = failing_reader_argv(
                sys.executable, str(WRAPPER_PATH), 0.5, ["--sigcont", str(path), "60", "--", *agent]
            )
            return run_replica(argv, cwd=here, ceiling=90, tag=sub, actions=[(1.5, group_signal(signal.SIGTERM))])
        if how == "ceiling":
            return run_replica(wrapper_argv(path, 60, agent, sigcont=True), cwd=here, ceiling=3, tag=sub)
        if how == "own_deadline":
            return run_replica(wrapper_argv(path, 3, agent, sigcont=True), cwd=here, ceiling=60, tag=sub)
        return run_replica(agent, cwd=here, ceiling=3, tag=sub)  # today's timeout at the budget

    hows = (
        "today_kill_helper",
        "term_to_the_group",
        "term_to_the_group_in_w11_fallback",
        "ceiling",
        "own_deadline",
        "today_timeout",
    )
    results = dict(zip(hows, parallel(*[lambda how=how: run(how) for how in hows]), strict=True))

    assert results["today_kill_helper"].survivors == ["setsid"]
    for how in ("term_to_the_group", "term_to_the_group_in_w11_fallback"):
        ended = results[how]
        assert ended.survivors == ["setsid"], how
        assert ended.returncode == -15, how  # timeout passes on the wrapper's death from TERM
        assert ended.elapsed - ended.marks["signal"] <= 1.5, how
        assert_only_agent_output(ended)
    assert results["ceiling"].returncode == 124
    assert results["ceiling"].survivors == ["setsid"]
    assert_only_agent_output(results["ceiling"])
    assert results["own_deadline"].returncode == 124
    assert results["own_deadline"].survivors == ["noterm", "setsid"]
    assert results["today_timeout"].survivors == ["noterm", "setsid"]


@needs_gnu_timeout
def test_p3w7_container_rule_for_a_signal_during_a_deadlines_grace(tmp_path: Path, tag: str) -> None:
    """W7 with --sigcont, in the replica of the exec (C2): TERM to the exec root's group during W6's grace cuts what is
    left of the grace to 3 s and makes the KILL unconditional. An agent that leaves 2.0 s after its TERM, with the
    signal 0.5 s into the grace, loses its TERM-ignoring child, as under today's helper at that moment (a KILL left
    conditional there keeps it); a stubborn agent, with the signal 0.2 s into the grace, is ended with its group 3 s
    after the signal, ahead of `timeout`'s KILL 5 s after it (a grace left whole would end some 4.8 s after it, and
    can lose that race and leave the agent's group running with no deadline)."""

    def run(how: str) -> Ended:
        here = folder(tmp_path, how)
        sub = f"{tag}{how}."
        path = here / "deadline"
        if how == "today_kill_helper":
            agent = stand_in(sub, leave=2.0)
            return run_replica(agent, cwd=here, ceiling=2, tag=sub, actions=[(2.5, group_signal(signal.SIGKILL))])
        if how == "leaves_after_2s":
            argv = wrapper_argv(path, 2, stand_in(sub, leave=2.0), sigcont=True)
            return run_replica(argv, cwd=here, ceiling=32, tag=sub, actions=[(2.5, group_signal(signal.SIGTERM))])
        argv = wrapper_argv(path, 2, stand_in(sub, leave=None), sigcont=True)
        return run_replica(argv, cwd=here, ceiling=32, tag=sub, actions=[(2.2, group_signal(signal.SIGTERM))])

    hows = ("today_kill_helper", "leaves_after_2s", "stubborn")
    results = dict(zip(hows, parallel(*[lambda how=how: run(how) for how in hows]), strict=True))

    assert results["today_kill_helper"].survivors == ["setsid"]
    leaves = results["leaves_after_2s"]
    assert leaves.returncode == -15, leaves  # timeout passes on the wrapper's death from TERM
    assert leaves.survivors == ["setsid"]
    assert 1.3 <= leaves.elapsed - leaves.marks["signal"] <= 2.3, leaves  # the grace ran on to the agent's exit
    assert_only_agent_output(leaves)
    stubborn = results["stubborn"]
    assert stubborn.returncode == -15, stubborn
    assert stubborn.survivors == ["setsid"]
    assert 2.9 <= stubborn.elapsed - stubborn.marks["signal"] <= 3.7, stubborn
    assert_only_agent_output(stubborn)


def test_p3w7_local_kill_during_a_deadlines_grace(tmp_path: Path, tag: str) -> None:
    """W7 without --sigcont: a kill() 1 s or more into W6's grace leaves the CLI the rest of its 5 s, and one earlier
    ends the grace 4 s after it, so the wrapper ends before LocalProcess's KILL 5 s after its TERM. An agent that
    leaves 4.0 s after its TERM, with kill() 0.5 s into the grace, keeps its TERM-ignoring child, as kill() at that
    moment on the unwrapped agent does today (P3M60); a stubborn agent with kill() 0.2 s into the grace is ended,
    with its group, at least 0.75 s before LocalProcess's KILL would come (P3M61)."""

    def run(how: str) -> Ended:
        here = folder(tmp_path, how)
        sub = f"{tag}{how}."
        if how == "today_leaves_4s":
            return run_local(stand_in(sub, leave=4.0), cwd=here, timeout=2, tag=sub, actions=[(2.5, lease_kill)])
        if how == "wrapper_leaves_4s":
            argv = wrapper_argv(here / "deadline", 2, stand_in(sub, leave=4.0))
            return run_local(argv, cwd=here, timeout=32, tag=sub, actions=[(2.5, lease_kill)])
        argv = wrapper_argv(here / "deadline", 2, stand_in(sub, leave=None))
        return run_local(argv, cwd=here, timeout=32, tag=sub, actions=[(2.2, lease_kill)])

    hows = ("today_leaves_4s", "wrapper_leaves_4s", "wrapper_stubborn")
    results = dict(zip(hows, parallel(*[lambda how=how: run(how) for how in hows]), strict=True))

    assert results["today_leaves_4s"].survivors == ["noterm", "setsid"]
    leaves = results["wrapper_leaves_4s"]
    assert leaves.survivors == ["noterm", "setsid"]
    assert leaves.returncode == -15
    assert_only_agent_output(leaves)
    stubborn = results["wrapper_stubborn"]
    assert stubborn.returncode == -15
    assert stubborn.survivors == ["setsid"]
    assert stubborn.marks["kill_returned"] - stubborn.marks["kill_called"] <= 4.25
    assert_only_agent_output(stubborn)


def test_p3w7_term_inherited_as_ignored(tmp_path: Path, tag: str) -> None:
    """W8 (build step 6, fix round 1): with TERM inherited as ignored, as from a dispatcher started with TERM ignored,
    the agent and its children ignore LocalProcess's TERM, and today its KILL 5 s later ends the agent's group. The
    agent keeps that ignore, but the wrapper catches TERM once the agent has started, so kill(), cancel() and
    LocalProcess's timeout at the ceiling, which come here after that, end the agent's group after W7's 3 s grace; a
    wrapper that kept TERM ignored would be killed alone and leave the agent running with no deadline. A TERM sent
    before the agent has started is discarded by the kernel, where the wrapper cannot see it, and run_worker_process's
    cancel at attach comes that early (test_p3w7_a_cancel_recorded_before_the_execute), so a local dispatcher whose own
    TERM is ignored must keep its runs on the forward path (build step 7, spec 9.3 P6)."""

    def run(name: str) -> Ended:
        here = folder(tmp_path, name)
        sub = f"{tag}{name}."
        agent = stand_in(sub, leave=0.0)  # no trap: the agent and its children keep TERM ignored
        if name == "today_kill":
            argv = with_dispositions(agent, ignored="SIGTERM")
            return run_local(argv, cwd=here, timeout=30, tag=sub, actions=[(1.0, lease_kill)])
        argv = with_dispositions(wrapper_argv(here / "deadline", 30, agent), ignored="SIGTERM")
        if name == "wrapper_ceiling":
            return run_local(argv, cwd=here, timeout=3, tag=sub)
        act = lease_kill if name == "wrapper_kill" else (lambda ctx: ctx.process.cancel("stopped"))
        return run_local(argv, cwd=here, timeout=60, tag=sub, actions=[(1.0, act)])

    names = ("today_kill", "wrapper_kill", "wrapper_cancel", "wrapper_ceiling")
    results = dict(zip(names, parallel(*[lambda name=name: run(name) for name in names]), strict=True))

    today = results["today_kill"]
    assert today.returncode == -9  # the TERM ignored, then LocalProcess's KILL to the agent's group
    assert today.survivors == ["setsid"]
    for name in ("wrapper_kill", "wrapper_cancel", "wrapper_ceiling"):
        ended = results[name]
        assert ended.returncode == -15, (name, ended)  # the wrapper died from the TERM it caught
        assert ended.survivors == today.survivors, name
        assert_only_agent_output(ended)
    kill = results["wrapper_kill"]
    assert 2.9 <= kill.marks["kill_returned"] - kill.marks["kill_called"] <= 3.7, kill.marks
    assert results["wrapper_cancel"].cancelled
    ceiling = results["wrapper_ceiling"]
    assert ceiling.timed_out
    assert 5.9 <= ceiling.elapsed <= 7.0, ceiling.elapsed


def test_p3w7_term_inherited_as_blocked(tmp_path: Path, tag: str) -> None:
    """W8 (build step 6, fix round 2): with TERM inherited as blocked, as from a dispatcher started with TERM in its
    signal mask, which Python leaves as it is, LocalProcess's TERM stays pending in the agent and its children, and
    today its KILL 5 s later ends the agent's group. The agent keeps that mask, fixed at its exec, but the wrapper
    unblocks TERM for itself once the agent has started, so kill(), cancel() and LocalProcess's timeout at the ceiling
    end the agent's group after W7's 3 s grace; a wrapper that kept TERM blocked would never run its handler and would be
    killed alone, leaving the agent running with no deadline. A TERM that comes while the wrapper starts waits in the
    mask and ends the run the same way, also when TERM is inherited as ignored as well, whose handler is put in place
    only after the agent has started: unblocked before that, the TERM would be discarded and the run would go on to its
    deadline.
    """
    budget = 10  # past the ceiling's KILL (3 s + 5 s), and the end of a run whose TERM was lost

    def run(name: str) -> Ended:
        here = folder(tmp_path, name)
        sub = f"{tag}{name}."
        agent = stand_in(sub, leave=0.0)  # no trap: the agent and its children keep TERM blocked
        if name == "today_kill":
            argv = with_dispositions(agent, blocked="SIGTERM")
            return run_local(argv, cwd=here, timeout=30, tag=sub, actions=[(1.0, lease_kill)])
        target = wrapper_argv(here / "deadline", budget, agent)
        if name == "wrapper_term_while_starting":  # TERM ignored too, and pending when the wrapper starts
            argv = with_dispositions(target, ignored="SIGTERM", blocked="SIGTERM", pending="SIGTERM")
            return run_local(argv, cwd=here, timeout=60, tag=sub)
        argv = with_dispositions(target, blocked="SIGTERM")
        if name == "wrapper_ceiling":
            return run_local(argv, cwd=here, timeout=3, tag=sub)
        act = lease_kill if name == "wrapper_kill" else (lambda ctx: ctx.process.cancel("stopped"))
        return run_local(argv, cwd=here, timeout=60, tag=sub, actions=[(1.0, act)])

    names = ("today_kill", "wrapper_kill", "wrapper_cancel", "wrapper_ceiling", "wrapper_term_while_starting")
    results = dict(zip(names, parallel(*[lambda name=name: run(name) for name in names]), strict=True))

    today = results["today_kill"]
    assert today.returncode == -9, today  # the TERM left pending, then LocalProcess's KILL to the agent's group
    assert today.survivors == ["setsid"]
    assert_only_agent_output(today)
    for name in ("wrapper_kill", "wrapper_cancel", "wrapper_ceiling", "wrapper_term_while_starting"):
        ended = results[name]
        assert ended.returncode == -15, (name, ended)  # the wrapper died from the TERM it unblocked
        assert ended.survivors == today.survivors, name
        assert_only_agent_output(ended)
    kill = results["wrapper_kill"]
    assert 2.9 <= kill.marks["kill_returned"] - kill.marks["kill_called"] <= 3.7, kill.marks
    assert results["wrapper_cancel"].cancelled
    ceiling = results["wrapper_ceiling"]
    assert ceiling.timed_out
    assert 5.9 <= ceiling.elapsed <= 7.0, ceiling.elapsed
    assert 2.9 <= results["wrapper_term_while_starting"].elapsed <= 3.7  # W7's grace from the start, not the deadline


CAIRN_SRC = WRAPPER_PATH.parents[3]  # the folder that holds the cairn package

# A dispatcher of its own: run_worker_process (tasks/common.py) with the real LocalBackend, for a task whose
# cancellation the scheduler recorded before the call, with TERM at its default and, for `blocked`, TERM in the task
# thread's mask.
CANCEL_AT_ATTACH_LAUNCHER = r"""
import json, signal, sys, time
sys.path.insert(0, sys.argv[1])
from cairn.dispatcher.config import LocalConfig, WorkerConfig
from cairn.dispatcher.runtime.cancellation import TaskCancellation
from cairn.dispatcher.runtime.local_backend import LocalBackend
from cairn.dispatcher.tasks.common import run_worker_process
mode, root, argv = sys.argv[2], sys.argv[3], sys.argv[4:]
for name in ("SIGTERM", "SIGINT", "SIGHUP", "SIGPIPE", "SIGXFSZ"):
    signal.signal(getattr(signal, name), signal.SIG_DFL)
signal.pthread_sigmask(signal.SIG_SETMASK, [signal.SIGTERM] if mode == "blocked" else [])
backend = LocalBackend(LocalConfig(workspace_root=root))
project_folder = backend.ensure_running("project")
worker = WorkerConfig(name="test-worker", type="claudecode", task_types=["explore"], max_running=1, priority=0)
cancellation = TaskCancellation()
cancellation.cancel("stopped")
started = time.monotonic()
result = run_worker_process(
    backend, project_folder, worker, argv, phase="explore_execute", timeout_seconds=60, cancellation=cancellation
)
elapsed = time.monotonic() - started
print(json.dumps([result.returncode, result.timed_out, result.cancelled, result.stdout, result.stderr, elapsed]))
"""


def run_cancelled_before_the_execute(argv: list[str], *, mode: str, root: Path, tag: str) -> Ended:
    """argv run as an execute whose task was cancelled before it started, in a dispatcher of its own (a child process)
    whose TERM is at its default (`default`) or blocked (`blocked`); its project folder is `root/project`."""
    driver = subprocess.run(
        [sys.executable, "-c", CANCEL_AT_ATTACH_LAUNCHER, str(CAIRN_SRC), mode, str(root), *argv],
        cwd=root,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert driver.returncode == 0, driver.stderr
    returncode, timed_out, cancelled, stdout, stderr, elapsed = json.loads(driver.stdout)
    time.sleep(SETTLE_SECONDS)
    left = survivors(tag)
    kill_tagged(tag)
    return Ended(returncode, timed_out, cancelled, stdout, stderr, elapsed, left)


def test_p3w7_a_cancel_recorded_before_the_execute(tmp_path: Path, tag: str) -> None:
    """W7, W8 (build step 6, fix round 3): run_worker_process passes a cancellation that the scheduler recorded while
    the task was being set up (local mode checks none before the execute) to the process as soon as start() returns,
    while the wrapper's interpreter is still starting. With the dispatcher's TERM at its default, that TERM ends the
    wrapper before it starts the agent, or, should its handler be in place by then, the agent it has just started: -15
    with `cancelled` at once, the agent never left running, at most what a TERM to the agent's group leaves today. With
    TERM blocked in the dispatcher, it waits in the wrapper's mask until the agent has started and the wrapper unblocks
    it (fix round 2): -15 after W7's 3 s grace with today's leftovers, where a wrapper that kept it blocked would be
    killed alone 5 s after the TERM and leave the agent running with no deadline. With TERM ignored, the kernel discards
    it before the wrapper can catch it, so a local dispatcher whose own TERM is ignored must keep its runs on the
    forward path (build step 7, spec 9.3 P6); that case is not run here."""

    def run(name: str) -> Ended:
        how, mode = name.split("_")
        root = folder(tmp_path, name)
        sub = f"{tag}{name}."
        agent = stand_in(sub, leave=0.0)  # no trap: with TERM blocked, the agent and its children keep it blocked
        argv = wrapper_argv(root / "project" / "deadline", 30, agent) if how == "wrapper" else agent
        return run_cancelled_before_the_execute(argv, mode=mode, root=root, tag=sub)

    names = ("today_blocked", "wrapper_blocked", "today_default", "wrapper_default")
    results = dict(zip(names, parallel(*[lambda name=name: run(name) for name in names]), strict=True))

    for name, ended in results.items():
        assert ended.cancelled and not ended.timed_out, (name, ended)
    today = results["today_blocked"]
    assert today.returncode == -9, today  # the TERM left pending, then LocalProcess's KILL to the agent's group
    assert today.survivors == ["setsid"]
    blocked = results["wrapper_blocked"]
    assert blocked.returncode == -15, blocked  # the wrapper died from the TERM it unblocked once the agent had started
    assert blocked.survivors == today.survivors
    assert 2.9 <= blocked.elapsed <= 3.7, blocked.elapsed  # W7's 3 s grace, ahead of LocalProcess's KILL 5 s after it
    assert_only_agent_output(blocked)
    for name in ("today_default", "wrapper_default"):
        ended = results[name]
        assert ended.returncode == -15, (name, ended)
        assert ended.elapsed <= 1.5, (name, ended.elapsed)
        assert set(ended.survivors) <= {"noterm", "setsid"}, (name, ended.survivors)
    default = results["wrapper_default"]
    assert default.stdout in ("", STARTED) and default.stderr == ""


# --------------------------------------------------------------------------- P3W8-P3W10: codes, sameness, failures


CORE_LAUNCHER = r"""
import os, resource, sys
hard = resource.getrlimit(resource.RLIMIT_CORE)[1]
resource.setrlimit(resource.RLIMIT_CORE, (hard, hard))
os.execv(sys.argv[1], sys.argv[1:])
"""


def raw_status(argv: list[str], cwd: Path) -> int:
    """The wait status of argv run with the core size raised to its hard limit."""
    child = subprocess.Popen(
        [sys.executable, "-I", "-S", "-c", CORE_LAUNCHER, *argv],
        cwd=cwd,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    _, status = os.waitpid(child.pid, 0)
    child.returncode = 0  # reaped here, so Popen does not wait for it again
    return status


def test_p3w8_exit_codes(tmp_path: Path, tag: str) -> None:
    agents = {
        "exit_0": ("echo started; exit 0", 0),
        "exit_3": ("echo started; exit 3", 3),
        "killed": ("echo started; kill -KILL $$", -9),
        "segv": ("echo started; ulimit -c 0; kill -SEGV $$", -11),
    }

    def run(name: str) -> Ended:
        here = folder(tmp_path, name)
        agent = ["bash", "-c", agents[name][0], f"{tag}{name}.-agent"]
        return run_local(wrapper_argv(here / "deadline", 30, agent), cwd=here, timeout=60, tag=f"{tag}{name}.")

    for name, ended in zip(agents, parallel(*[lambda name=name: run(name) for name in agents]), strict=True):
        assert ended.returncode == agents[name][1], name
        assert ended.elapsed <= 1.5, name
        assert_only_agent_output(ended)


def test_p3w8_a_normal_end_touches_no_leftover(tmp_path: Path, tag: str) -> None:
    """W9: an agent that ends by itself, by its exit or by a signal of its own, keeps its children as today: the
    wrapper passes the ending on and signals nobody, so a plain, a TERM-ignoring and a setsid child all outlive it,
    as they outlive the unwrapped agent."""

    def run(name: str, wrapped: bool) -> Ended:
        here = folder(tmp_path, f"{name}_{wrapped}")
        sub = f"{tag}{name}{wrapped}."
        agent = ends_by_itself(sub, OWN_ENDINGS[name][0])
        argv = wrapper_argv(here / "deadline", 30, agent) if wrapped else agent
        return run_local(argv, cwd=here, timeout=60, tag=sub)

    runs = [(name, wrapped) for name in OWN_ENDINGS for wrapped in (False, True)]
    results = dict(zip(runs, parallel(*[lambda r=r: run(*r) for r in runs]), strict=True))
    for name, (_, code) in OWN_ENDINGS.items():
        today, wrapper = results[(name, False)], results[(name, True)]
        assert today.returncode == code, name
        assert wrapper.returncode == code, name
        assert today.survivors == ["noterm", "plain", "setsid"], name
        assert wrapper.survivors == today.survivors, name
        assert wrapper.elapsed <= 2.0, name
        assert_only_agent_output(today)
        assert_only_agent_output(wrapper)


def test_p3w8_no_core_file_of_the_wrappers_own(tmp_path: Path) -> None:
    """W9: a wrapper whose agent died from SEGV dies from SEGV too, its core size set to 0 first."""
    pattern = Path("/proc/sys/kernel/core_pattern").read_text().strip()
    control = folder(tmp_path, "control")
    status = raw_status(
        [sys.executable, "-I", "-S", "-c", "import os, signal; os.kill(os.getpid(), signal.SIGSEGV)"], control
    )
    assert os.WIFSIGNALED(status) and os.WTERMSIG(status) == signal.SIGSEGV
    dumps_here = os.WCOREDUMP(status)  # without the wrapper's rule a process here would leave a core file
    for core in control.glob("core*"):
        core.unlink()

    here = folder(tmp_path, "wrapper")
    agent = ["bash", "-c", "ulimit -c 0; kill -SEGV $$"]
    status = raw_status(wrapper_argv(here / "deadline", 30, agent), here)

    assert os.WIFSIGNALED(status) and os.WTERMSIG(status) == signal.SIGSEGV
    assert not os.WCOREDUMP(status), f"the wrapper dumped core (core_pattern {pattern!r})"
    assert list(here.glob("core*")) == []
    if not dumps_here:
        pytest.skip(
            f"this host writes no core file even when allowed (core_pattern {pattern!r}): the exit status alone was checked"
        )


ENV_LAUNCHER = r"""
import ctypes, os, sys
libc = ctypes.CDLL(None, use_errno=True)
split = sys.argv.index("--env")
argv = [os.fsencode(arg) for arg in sys.argv[1:split]] + [None]
envp = [os.fsencode(entry) for entry in sys.argv[split + 1:]] + [None]
libc.execve(argv[0], (ctypes.c_char_p * len(argv))(*argv), (ctypes.c_char_p * len(envp))(*envp))
sys.exit(99)
"""

ENVIRONMENTS = {
    "env_i": [],
    "lc_ctype_c": ["PATH=/usr/local/bin:/usr/bin:/bin", "HOME=/tmp", "LC_CTYPE=C"],
    "duplicates": [
        "PATH=/usr/local/bin:/usr/bin:/bin",
        "A=1",
        "A=2",
        "BARE_ENTRY",
        "LC_CTYPE=C",
        "LC_CTYPE=POSIX",
        "TZ=UTC",
    ],
}


def test_p3w9_the_agents_environment_block_is_the_one_the_wrapper_was_started_with(tmp_path: Path, tag: str) -> None:
    """W12: Python's start-up locale coercion (PEP 538) would add LC_CTYPE=C.UTF-8; the wrapper undoes it, so the
    agent's raw /proc/self/environ is byte for byte the unwrapped one (P3M36)."""
    cat = shutil.which("cat")
    assert cat is not None

    def run(name: str, wrapped: bool) -> Ended:
        here = folder(tmp_path, f"{name}_{wrapped}")
        agent = [cat, "/proc/self/environ"]
        target = wrapper_argv(here / "deadline", 30, agent) if wrapped else agent
        argv = [sys.executable, "-I", "-S", "-c", ENV_LAUNCHER, *target, "--env", *ENVIRONMENTS[name]]
        return run_local(argv, cwd=here, timeout=60, tag=f"{tag}{name}{wrapped}.")

    runs = [(name, wrapped) for name in ENVIRONMENTS for wrapped in (False, True)]
    results = dict(zip(runs, parallel(*[lambda r=r: run(*r) for r in runs]), strict=True))
    for name, entries in ENVIRONMENTS.items():
        block = "".join(f"{entry}\0" for entry in entries)
        unwrapped, wrapped = results[(name, False)], results[(name, True)]
        assert unwrapped.returncode == 0 and wrapped.returncode == 0, name
        assert unwrapped.stdout == block, name
        assert wrapped.stdout == unwrapped.stdout, name
        assert wrapped.stderr == "", name


def normalized_fds(listing: str) -> list[str]:
    """`ls -l /proc/self/fd/` as `<fd> -> <target>`, without pipe numbers and ls's own pid."""
    found = []
    for match in re.finditer(r"(\d+) -> (.*)$", listing, re.MULTILINE):
        target = re.sub(r"(pipe|socket|anon_inode):\[\d+\]", r"\1:", match.group(2))
        found.append(f"{match.group(1)} -> {re.sub(r'/proc/\d+/', '/proc/N/', target)}")
    return sorted(found)


def signal_masks(status: str) -> dict[str, str]:
    return dict(line.split(":\t", 1) for line in status.splitlines() if line.startswith(("SigIgn", "SigBlk", "SigCgt")))


def test_p3w9_output_descriptors_and_signal_dispositions_are_unchanged(tmp_path: Path, tag: str) -> None:
    """W8, W10: the agent's output bytes, open descriptors and SigIgn/SigBlk/SigCgt equal an unwrapped run's, also
    when the parent ignores HUP, or TERM, which the wrapper itself catches once the agent has started (fix round 1),
    or blocks TERM, which the wrapper then unblocks for itself alone (fix round 2), or both ignores and blocks it."""
    ls, cat = shutil.which("ls"), shutil.which("cat")
    assert ls is not None and cat is not None
    agents = {
        "output": ["bash", "-c", r"printf 'out\000\303\251\342\234\223\n'; printf 'err\n' >&2"],
        "descriptors": [ls, "-l", "/proc/self/fd/"],
        "signals": [cat, "/proc/self/status"],
        "signals_hup_ignored": [cat, "/proc/self/status"],
        "signals_term_ignored": [cat, "/proc/self/status"],
        "signals_term_blocked": [cat, "/proc/self/status"],
        "signals_term_ignored_and_blocked": [cat, "/proc/self/status"],
    }
    ignored = {
        "signals_hup_ignored": "SIGHUP",
        "signals_term_ignored": "SIGTERM",
        "signals_term_ignored_and_blocked": "SIGTERM",
    }
    blocked = {"signals_term_blocked": "SIGTERM", "signals_term_ignored_and_blocked": "SIGTERM"}

    def run(name: str, wrapped: bool) -> Ended:
        here = folder(tmp_path, f"{name}_{wrapped}")
        agent = agents[name]
        target = wrapper_argv(here / "deadline", 30, agent) if wrapped else agent
        argv = with_dispositions(target, ignored=ignored.get(name, ""), blocked=blocked.get(name, ""))
        return run_local(argv, cwd=here, timeout=60, tag=f"{tag}{name}{wrapped}.")

    runs = [(name, wrapped) for name in agents for wrapped in (False, True)]
    results = dict(zip(runs, parallel(*[lambda r=r: run(*r) for r in runs]), strict=True))

    unwrapped, wrapped = results[("output", False)], results[("output", True)]
    assert unwrapped.stdout == "out\0é✓\n" and unwrapped.stderr == "err\n"
    assert (wrapped.returncode, wrapped.stdout, wrapped.stderr) == (
        unwrapped.returncode,
        unwrapped.stdout,
        unwrapped.stderr,
    )
    fds_unwrapped = normalized_fds(results[("descriptors", False)].stdout)
    assert fds_unwrapped and normalized_fds(results[("descriptors", True)].stdout) == fds_unwrapped
    for name in (
        "signals",
        "signals_hup_ignored",
        "signals_term_ignored",
        "signals_term_blocked",
        "signals_term_ignored_and_blocked",
    ):
        masks = signal_masks(results[(name, False)].stdout)
        assert set(masks) == {"SigIgn", "SigBlk", "SigCgt"}
        assert signal_masks(results[(name, True)].stdout) == masks, name
    assert int(signal_masks(results[("signals_hup_ignored", True)].stdout)["SigIgn"], 16) & 1  # HUP stays ignored
    term_bit = 1 << (signal.SIGTERM - 1)
    assert int(signal_masks(results[("signals_term_ignored", True)].stdout)["SigIgn"], 16) & term_bit
    assert int(signal_masks(results[("signals_term_blocked", True)].stdout)["SigBlk"], 16) & term_bit  # stays blocked
    both = signal_masks(results[("signals_term_ignored_and_blocked", True)].stdout)
    assert int(both["SigIgn"], 16) & term_bit and int(both["SigBlk"], 16) & term_bit


def test_p3w10_start_failures(tmp_path: Path, tag: str) -> None:
    """W11: 127 when the command is not found, 126 when it cannot run, 125 for a malformed command line, with nothing
    started and nothing written."""
    marker = tmp_path / "started"
    toucher = ["bash", "-c", f"touch {marker}", "p3w10-agent"]
    not_executable = tmp_path / "not_executable.sh"
    not_executable.write_text("#!/bin/sh\ntouch started\n")
    not_executable.chmod(0o644)
    path = str(tmp_path / "deadline")
    cases: dict[str, tuple[list[str], int]] = {
        "not_found": ([path, "30", "--", "cairn-p3w-no-such-command"], 127),
        "not_executable": ([path, "30", "--", str(not_executable)], 126),
        "directory": ([path, "30", "--", str(tmp_path)], 126),
        "nothing": ([], 125),
        "path_only": ([path], 125),
        "no_separator": ([path, "30", *toucher], 125),
        "other_separator": ([path, "30", "-", *toucher], 125),
        "no_command": ([path, "30", "--"], 125),
        "empty_path": (["", "30", "--", *toucher], 125),
        "letters": ([path, "x", "--", *toucher], 125),
        "empty_budget": ([path, "", "--", *toucher], 125),
        "negative": ([path, "-2", "--", *toucher], 125),
        "plus": ([path, "+2", "--", *toucher], 125),
        "zero": ([path, "0", "--", *toucher], 125),
        "leading_zero": ([path, "030", "--", *toucher], 125),
        "decimal": ([path, "2.5", "--", *toucher], 125),
        "too_large": ([path, "10000001", "--", *toucher], 125),
        "non_ascii_digit": ([path, chr(0x663), "--", *toucher], 125),  # ARABIC-INDIC DIGIT THREE
        "sigcont_misplaced": ([path, "--sigcont", "30", "--", *toucher], 125),
        "sigcont_twice": (["--sigcont", "--sigcont", path, "30", "--", *toucher], 125),
        "unknown_option": (["--sigstop", path, "30", "--", *toucher], 125),
    }

    def run(name: str) -> Ended:
        argv = [sys.executable, "-I", "-S", str(WRAPPER_PATH), *cases[name][0]]
        return run_local(argv, cwd=tmp_path, timeout=30, tag=f"{tag}{name}.")

    for name, ended in zip(cases, parallel(*[lambda name=name: run(name) for name in cases]), strict=True):
        assert ended.returncode == cases[name][1], name
        assert ended.elapsed <= 1.5, name
        assert_only_agent_output(ended, stdout="")
    assert not marker.exists()
    assert not (tmp_path / "started").exists()


@needs_gnu_timeout
def test_p3w10_start_failures_against_todays_launchers(tmp_path: Path, tag: str) -> None:
    """W10, W11: under `timeout -k 5s`, a command not found and one that cannot run give today's 127 and 126 through
    the wrapper, without `timeout`'s own one-line message, as the wrapper writes nothing; locally, where the wrapper
    exits 127 or 126, today's LocalProcess.start raises instead (spec 2.9, "Missing CLI"; the lost message and the
    local 126 are differences that fix round 1 of build step 6 reports for 2.9)."""
    not_executable = tmp_path / "not_executable.sh"
    not_executable.write_text("#!/bin/sh\ntouch started\n")
    not_executable.chmod(0o644)
    commands: dict[str, tuple[list[str], int, type[OSError]]] = {
        "not_found": (["cairn-p3w-no-such-command"], 127, FileNotFoundError),
        "not_executable": ([str(not_executable)], 126, PermissionError),
    }

    def run(name: str, wrapped: bool) -> Ended:
        here = folder(tmp_path, f"{name}_{wrapped}")
        agent = commands[name][0]
        argv = wrapper_argv(here / "deadline", 30, agent, sigcont=True) if wrapped else agent
        return run_replica(argv, cwd=here, ceiling=30, tag=f"{tag}{name}{wrapped}.")

    runs = [(name, wrapped) for name in commands for wrapped in (False, True)]
    results = dict(zip(runs, parallel(*[lambda r=r: run(*r) for r in runs]), strict=True))
    for name, (agent, code, error) in commands.items():
        today, wrapper = results[(name, False)], results[(name, True)]
        assert today.returncode == code, (name, today)
        assert re.match(r"\S*timeout: ", today.stderr), (name, today.stderr)  # GNU timeout's "failed to run command"
        assert wrapper.returncode == code, (name, wrapper)
        assert_only_agent_output(wrapper, stdout="")
        with pytest.raises(error):
            LocalProcess(agent, cwd=str(tmp_path), env=dict(os.environ), timeout_seconds=30).start()
    assert list(tmp_path.rglob("started")) == []


@needs_gnu_timeout
def test_p3w10_a_file_with_no_shebang_starts_as_today(tmp_path: Path, tag: str) -> None:
    """W11 (build step 6, fix round 1): GNU timeout's execvp runs an executable file with no #! line as
    `/bin/sh <file> <args>` (ENOEXEC), named by its path or found on PATH, and the wrapper does the same with
    --sigcont (container mode). LocalProcess's Popen cannot start such a file (ENOEXEC), today or under the wrapper:
    without --sigcont the wrapper exits 126 with nothing started, as for the other start failures."""

    def run(how: str, called: str) -> tuple[Ended, Path]:
        here = folder(tmp_path, f"{how}_{called}")
        sub = f"{tag}{how}{called}."
        script = folder(here, "bin") / f"{sub}-agent"
        script.write_text(NO_SHEBANG_SCRIPT)
        script.chmod(0o755)
        env = dict(os.environ, PATH=f"{script.parent}:{os.environ.get('PATH', os.defpath)}")
        agent = [str(script) if called == "by_path" else script.name, "a", "b"]
        if how == "today_timeout":
            return run_replica(agent, cwd=here, ceiling=30, tag=sub, env=env), script
        if how == "wrapper_timeout":
            argv = wrapper_argv(here / "deadline", 30, agent, sigcont=True)
            return run_replica(argv, cwd=here, ceiling=60, tag=sub, env=env), script
        return run_local(wrapper_argv(here / "deadline", 30, agent), cwd=here, timeout=60, tag=sub, env=env), script

    runs = [(how, called) for how in ("today_timeout", "wrapper_timeout") for called in ("by_path", "on_path")]
    runs.append(("wrapper_local", "by_path"))
    with ThreadPoolExecutor(max_workers=len(runs)) as pool:
        results = dict(zip(runs, pool.map(lambda r: run(*r), runs), strict=True))

    for called in ("by_path", "on_path"):
        for how in ("today_timeout", "wrapper_timeout"):
            ended, script = results[(how, called)]
            assert ended.returncode == 0, (how, called, ended)
            assert_only_agent_output(ended, stdout=f"ran-under-sh {script} a b\n")
    local, script = results[("wrapper_local", "by_path")]
    assert local.returncode == 126, local
    assert_only_agent_output(local, stdout="")
    with pytest.raises(OSError) as raised:
        LocalProcess([str(script), "a", "b"], cwd=str(tmp_path), env=dict(os.environ), timeout_seconds=30).start()
    assert raised.value.errno == errno.ENOEXEC


# --------------------------------------------------------------------------- P3W11-P3W15


def test_p3w11_a_failure_in_the_loop_keeps_the_last_good_deadline(tmp_path: Path, tag: str) -> None:
    """W11: the module imported and main() given a reader that fails: the loop stops reading and the agent keeps its
    last good deadline, never less; the fallback keeps W7's handlers and rules."""

    def run(name: str) -> Ended:
        here = folder(tmp_path, name)
        sub = f"{tag}{name}."
        path = here / "deadline"
        if name == "extended_then_failing":  # $S injected_failure_keeps_deadline: 6.03 s
            write_line(path, "2 6 end\n")
            argv = failing_reader_argv(
                sys.executable, str(WRAPPER_PATH), 1.5, [str(path), "4", "--", *simple_agent(sub)]
            )
            return run_local(argv, cwd=here, timeout=34, tag=sub)
        if name == "failing_from_the_start":  # the extension is never read: the budget stays
            write_line(path, "2 6 end\n")
            argv = failing_reader_argv(
                sys.executable, str(WRAPPER_PATH), 0.0, [str(path), "2", "--", *simple_agent(sub)]
            )
            return run_local(argv, cwd=here, timeout=32, tag=sub)
        if name == "failing_during_the_grace":  # the grace runs on to the agent's exit, 2 s after its TERM, no KILL
            argv = failing_reader_argv(
                sys.executable, str(WRAPPER_PATH), 2.5, [str(path), "2", "--", *stand_in(sub, leave=2.0)]
            )
            return run_local(argv, cwd=here, timeout=32, tag=sub)
        argv = failing_reader_argv(sys.executable, str(WRAPPER_PATH), 0.5, [str(path), "30", "--", *stand_in(sub)])
        return run_local(argv, cwd=here, timeout=60, tag=sub, actions=[(1.5, lease_kill)])

    names = ("extended_then_failing", "failing_from_the_start", "failing_during_the_grace", "fallback_then_kill")
    results = dict(zip(names, parallel(*[lambda name=name: run(name) for name in names]), strict=True))

    extended = results["extended_then_failing"]
    assert extended.returncode == 124
    assert 5.95 <= extended.elapsed <= 6.6, extended.elapsed
    assert_only_agent_output(extended)
    budget = results["failing_from_the_start"]
    assert budget.returncode == 124
    assert 1.95 <= budget.elapsed <= 2.6, budget.elapsed
    assert_only_agent_output(budget)
    grace = results["failing_during_the_grace"]
    assert grace.returncode == 124
    assert 3.9 <= grace.elapsed <= 4.8, grace.elapsed
    assert grace.survivors == ["noterm", "setsid"]
    assert_only_agent_output(grace)
    killed = results["fallback_then_kill"]
    assert killed.returncode == -15
    assert killed.survivors == ["noterm", "setsid"]
    assert_only_agent_output(killed)


def plant(folder_path: Path, markers: Path) -> None:
    """Modules that write a marker and a line on stderr when imported."""
    body = f"import sys\nopen({str(markers)!r} + '/' + __name__, 'w').close()\nsys.stderr.write('planted ' + __name__ + ' ran\\n')\n"
    for relative in ("cairn/__init__.py", "cairn/dispatcher/__init__.py", "cairn/dispatcher/repair/__init__.py"):
        target = folder_path / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(body)
    (folder_path / "cairn/dispatcher/repair/deadline_wrapper.py").write_text(body)
    (folder_path / "subprocess.py").write_text(body)
    (folder_path / "signal.py").write_text(body)


def test_p3w12_isolation(tmp_path: Path, tag: str) -> None:
    """W12: -I -S and an absolute path: a working folder holding cairn/, subprocess.py and signal.py, PYTHONPATH,
    PYTHONSTARTUP and PYTHONINSPECT, and a broken .pth in the interpreter's site-packages change nothing."""
    venv = tmp_path / "venv"
    subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(venv)], check=True, capture_output=True)
    python = str(venv / "bin" / "python")
    site_packages = next((venv / "lib").glob("python3*/site-packages"))
    markers = folder(tmp_path, "markers")
    (site_packages / "zz-broken.pth").write_text(
        f"import sys; open({str(markers / 'pth')!r}, 'w').close(); sys.stderr.write('broken pth ran\\n')\n"
    )
    work = folder(tmp_path, "work")
    plant(work, markers)
    startup = tmp_path / "startup.py"
    startup.write_text(f"open({str(markers / 'startup')!r}, 'w').close()\n")
    env = dict(os.environ, PYTHONPATH=str(work), PYTHONSTARTUP=str(startup), PYTHONINSPECT="1")

    # Without -I -S the plants are live: the .pth runs and the planted subprocess module is imported.
    control = subprocess.run(
        [python, "-c", "import subprocess"],
        cwd=work,
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        check=False,
    )
    assert (markers / "pth").exists() and (markers / "subprocess").exists(), control.stderr
    for marker in markers.iterdir():
        marker.unlink()

    ended = run_local(
        wrapper_argv(tmp_path / "deadline", 2, simple_agent(tag), python=python), cwd=work, timeout=32, tag=tag, env=env
    )

    assert ended.returncode == 124
    assert 1.95 <= ended.elapsed <= 2.6
    assert_only_agent_output(ended)
    assert sorted(marker.name for marker in markers.iterdir()) == []


def test_p3w13_python38_syntax_and_standard_library_only() -> None:
    """The script parses as Python 3.8, imports only the standard library modules of spec 9.4, and every module
    attribute, object attribute and builtin it uses is on this suite's list of names that exist in Python 3.8 (the
    lists are checked against a 3.8 interpreter, and P3W1 runs under one, in the Docker tests)."""
    ast.parse(WRAPPER_SOURCE, feature_version=(3, 8))
    uses = wrapper_uses(WRAPPER_SOURCE)

    assert uses.imports == PY38_MODULES
    assert uses.from_imports == set()
    assert uses.module_attributes <= PY38_MODULE_ATTRIBUTES, uses.module_attributes - PY38_MODULE_ATTRIBUTES
    assert uses.object_attributes <= set(PY38_OBJECT_ATTRIBUTES), uses.object_attributes - set(PY38_OBJECT_ATTRIBUTES)
    assert uses.builtin_names <= PY38_BUILTINS, uses.builtin_names - PY38_BUILTINS
    assert "prctl" not in WRAPPER_SOURCE and "PDEATHSIG" not in WRAPPER_SOURCE  # W13
    assert deadline_wrapper.main.__defaults__ == (deadline_wrapper.read_deadline,)


def test_p3w14_the_wrapper_writes_nothing(tmp_path: Path, tag: str) -> None:
    """W10: with an agent that writes nothing, both streams stay empty on every ending: the agent's own exit and
    death, a deadline, an extension, the stop line, an outside signal, kill(), the ceiling, W11's fallback and the
    start failures."""

    def run(name: str) -> Ended:
        here = folder(tmp_path, name)
        path = here / "deadline"
        sub = f"{tag}{name}."
        silent = ["bash", "-c", f"exec -a {sub}-agent sleep 300", f"{sub}-agent"]
        stubborn = ["bash", "-c", f"trap '' TERM; exec -a {sub}-agent sleep 300", f"{sub}-agent"]
        if name == "exit_3":
            return run_local(wrapper_argv(path, 30, ["sh", "-c", "exit 3"]), cwd=here, timeout=60, tag=sub)
        if name == "segv":
            return run_local(
                wrapper_argv(path, 30, ["sh", "-c", "ulimit -c 0; kill -SEGV $$"]), cwd=here, timeout=60, tag=sub
            )
        if name == "deadline":
            return run_local(wrapper_argv(path, 1, silent), cwd=here, timeout=31, tag=sub)
        if name == "extension_then_stop":
            actions = [(0.3, line("2 3 end\n")), (1.5, line(STOP_LINE))]
            return run_local(wrapper_argv(path, 1, silent), cwd=here, timeout=31, tag=sub, actions=actions)
        if name == "outside_term":
            return run_local(
                with_dispositions(wrapper_argv(path, 30, silent)),
                cwd=here,
                timeout=60,
                tag=sub,
                actions=[(0.5, outside(signal.SIGTERM))],
            )
        if name == "kill":
            return run_local(wrapper_argv(path, 30, silent), cwd=here, timeout=60, tag=sub, actions=[(0.5, lease_kill)])
        if name == "ceiling":
            return run_local(wrapper_argv(path, 30, stubborn), cwd=here, timeout=1, tag=sub)
        if name == "fallback":
            argv = failing_reader_argv(sys.executable, str(WRAPPER_PATH), 0.2, [str(path), "1", "--", *silent])
            return run_local(argv, cwd=here, timeout=31, tag=sub)
        if name == "not_found":
            return run_local(wrapper_argv(path, 30, ["cairn-p3w-no-such-command"]), cwd=here, timeout=60, tag=sub)
        return run_local(
            [sys.executable, "-I", "-S", str(WRAPPER_PATH), str(path), "x", "--", "true"], cwd=here, timeout=60, tag=sub
        )

    names = (
        "exit_3",
        "segv",
        "deadline",
        "extension_then_stop",
        "outside_term",
        "kill",
        "ceiling",
        "fallback",
        "not_found",
        "bad_command_line",
    )
    expected = {
        "exit_3": 3,
        "segv": -11,
        "outside_term": -15,
        "kill": -15,
        "ceiling": -15,
        "not_found": 127,
        "bad_command_line": 125,
    }
    for name, ended in zip(names, parallel(*[lambda name=name: run(name) for name in names]), strict=True):
        assert ended.returncode == expected.get(name, 124), name
        assert (ended.stdout, ended.stderr) == ("", ""), name


@needs_gnu_timeout
def test_p3w15_an_extension_to_the_last_allowed_deadline_ends_through_the_wrappers_own_deadline(
    tmp_path: Path, tag: str
) -> None:
    """Spec 9.5: with the ceiling's 30 s margin, a run extended to its last allowed deadline (budget + one slice) ends
    at the wrapper's own deadline, 124 with the 5 s grace for a TERM-ignoring CLI, not through the outer timer, which
    would give it 3 s (W7) under LocalProcess and under `timeout -k 5s`."""
    budget, slice_seconds = 2, 3
    ceiling = budget + 1 * slice_seconds + 0 + CEILING_MARGIN_SECONDS  # max_extensions_per_run 1, no detach
    last = budget + slice_seconds

    def run(how: str) -> Ended:
        here = folder(tmp_path, how)
        sub = f"{tag}{how}."
        actions = [(0.5, line(f"2 {last} end\n"))]
        if how == "local":
            argv = wrapper_argv(here / "deadline", budget, simple_agent(sub, stubborn=True))
            return run_local(argv, cwd=here, timeout=ceiling, tag=sub, actions=actions)
        argv = wrapper_argv(here / "deadline", budget, simple_agent(sub, stubborn=True), sigcont=True)
        return run_replica(argv, cwd=here, ceiling=ceiling, tag=sub, actions=actions)

    for how, ended in zip(("local", "timeout"), parallel(lambda: run("local"), lambda: run("timeout")), strict=True):
        assert ended.returncode == 124, how
        assert not ended.timed_out, how
        assert last + 4.9 <= ended.elapsed <= last + 5.7, (how, ended.elapsed)
        assert ended.survivors == [], how
        assert_only_agent_output(ended)


def test_the_wrapper_file_is_not_executable_and_has_no_shebang() -> None:
    """Run only as `<python> -I -S <path>` (spec 9.5): never as a program of its own, never with -m."""
    mode = WRAPPER_PATH.stat().st_mode
    assert not mode & (stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    assert not WRAPPER_SOURCE.startswith("#!")
