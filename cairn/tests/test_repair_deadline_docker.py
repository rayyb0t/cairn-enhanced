"""Phase 3 deadline wrapper tests P3W1-P3W15 in containers (spec 9.4, 17), on a real Docker daemon, and the container
cases of the dispatcher's tests P3D2-P3D4 and P3D7 (spec 9.5, 9.6, 9.8, 9.10; build step 7), at the end of this file.

Skipped unless Docker answers and the images are present locally (nothing is pulled); required before merge. Each run
is the container command of spec 9.5: the wrapper and its deadline file written with ContainerManager.write_text_file
into /tmp/cairn-repair/<run_id>/ (root-owned, as the dispatcher writes them), and
`python3 -I -S <wrapper> --sigcont <deadline file> <budget> -- <agent>` built by ContainerManager.build_exec_process,
which prefixes `timeout -k 5s <ceiling>s`, and run by ManagedProcess. Today's counterpart is the same agent under
`timeout -k 5s <budget>s`, and ManagedProcess.kill() for today's kill helper.

Images, chosen by environment variables (as test_container_kill_docker.py's CAIRN_KILL_TEST_IMAGE):
- CAIRN_DEADLINE_TEST_IMAGE: the worker image (default ghcr.io/oritera/cairn-worker-container:latest); it needs
  python3 3.8 or newer and GNU coreutils timeout.
- CAIRN_DEADLINE_TEST_NOLOCALE_IMAGE: an image whose ENV names no locale (no LANG, LC_ALL or LC_CTYPE), for P3W9's
  environment case (default: the worker image; skipped if its ENV names one). The worker image inherits
  LANG=C.UTF-8 from kalilinux/kali-rolling's own ENV; an image with the same files and no locale can be made by
  piping `docker export` of a kali-rolling container into `docker import` (which keeps no ENV), then adding the
  worker image's user and ENV lines on top.
- CAIRN_DEADLINE_TEST_PY38_IMAGE: a Python 3.8 image (default python:3.8-slim), for P3W13.
- CAIRN_DEADLINE_TEST_MOUNTS: optional read-only bind mounts, `host_path:container_path[,...]`, added to the worker
  and no-locale images' containers, for a stand-in image without python3 (a relocatable CPython bound in).
Every container is labelled cairn.test=deadline-wrapper, has no network, and is removed afterwards.
"""

from __future__ import annotations

import itertools
import json
import logging
import os
import re
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import docker
import pytest
import requests
from docker.errors import DockerException
from docker.types import Ulimit
from repair_deadline_support import (
    CEILING_MARGIN_SECONDS,
    MALFORMED_LINES,
    NO_SHEBANG_SCRIPT,
    OWN_ENDINGS,
    PY38_BUILTINS,
    PY38_MODULE_ATTRIBUTES,
    PY38_MODULES,
    PY38_NAMES_CHECK,
    PY38_OBJECT_ATTRIBUTES,
    STARTED,
    STOP_LINE,
    WRAPPER_SOURCE,
    ends_by_itself,
    failing_reader_argv,
    roles,
    simple_agent,
    stand_in,
    start_to_term,
    timing_agent,
)

from cairn.dispatcher.config import ContainerConfig
from cairn.dispatcher.runtime.containers import ContainerManager
from cairn.dispatcher.runtime.process import (
    EXEC_KILL_HELPER,
    EXEC_KILL_HELPER_ENV,
    EXEC_KILL_HELPER_NAME,
    KILL_GROUP_SCRIPT,
    ManagedProcess,
    _cmdline_sha256,
)

IMAGE = os.environ.get("CAIRN_DEADLINE_TEST_IMAGE", "ghcr.io/oritera/cairn-worker-container:latest")
NOLOCALE_IMAGE = os.environ.get("CAIRN_DEADLINE_TEST_NOLOCALE_IMAGE", IMAGE)
PY38_IMAGE = os.environ.get("CAIRN_DEADLINE_TEST_PY38_IMAGE", "python:3.8-slim")
MOUNTS = os.environ.get("CAIRN_DEADLINE_TEST_MOUNTS", "")
LABEL = {"cairn.test": "deadline-wrapper"}
SETTLE_SECONDS = 0.5
PYTHON_CHECK = (
    "import errno, os, resource, signal, stat, subprocess, sys, time; open('/proc/self/environ', 'rb').read(); "
    "sys.exit(0 if sys.version_info >= (3, 8) else 3)"
)  # spec 9.10
# The stop sequence's fallback (spec 9.8): a copy of today's kill helper that sends TERM to the exec root's group.
TERM_GROUP_SCRIPT = KILL_GROUP_SCRIPT.replace('kill -KILL "-$p"', 'kill -TERM "-$p"')
LIST_SCRIPT = r"""for d in /proc/[0-9]*; do
  read -r s 2>/dev/null < "$d/stat" || continue
  set -- ${s##*) }
  c=$(tr '\000\n' '\001 ' < "$d/cmdline" 2>/dev/null)
  [ -n "$c" ] && printf '%s\t%s\t%s\n' "${d#/proc/}" "$1" "$c"
done
exit 0
"""
KILL_TAGGED_SCRIPT = r"""for d in /proc/[0-9]*; do
  p=${d#/proc/}
  [ "$p" = "$$" ] && continue
  c=$(tr '\000' ' ' < "$d/cmdline" 2>/dev/null)
  case "$c" in *"$TAG"*) kill -KILL "$p" 2>/dev/null ;; esac
done
exit 0
"""
_COUNTER = itertools.count()


# --------------------------------------------------------------------------- containers


class Box:
    """One container of an image, with the dispatcher's ContainerManager around it."""

    def __init__(self, client: Any, image: str, mounts: dict[str, dict[str, str]]):
        self.client = client
        self.image = image
        self.name = f"cairn-p3w-{uuid.uuid4().hex[:10]}"
        self.container: Any = client.containers.run(
            image,
            ["sleep", "infinity"],
            detach=True,
            name=self.name,
            network_mode="none",
            labels=LABEL,
            volumes=mounts,
            ulimits=[Ulimit(name="core", soft=-1, hard=-1)],  # so that a core file would be written (P3W8)
        )
        manager = ContainerManager.__new__(ContainerManager)
        manager._config = ContainerConfig(image=image, network_mode="none", completed_action="remove")
        manager._client = client
        manager._ensure_running_locks = {}
        manager._ensure_running_locks_guard = threading.Lock()
        self.manager = manager

    def root(self, argv: list[str], **kwargs: Any) -> tuple[int, str]:
        result = self.container.exec_run(argv, user="root", **kwargs)
        return result.exit_code, (result.output or b"").decode("utf-8", "replace")

    def user(self, argv: list[str], **kwargs: Any) -> tuple[int, str]:
        result = self.container.exec_run(argv, **kwargs)
        return result.exit_code, (result.output or b"").decode("utf-8", "replace")

    def processes(self) -> list[tuple[list[str], str]]:
        _, out = self.root(["sh", "-c", LIST_SCRIPT, "cairn-p3w-lister"])
        found = []
        for row in out.splitlines():
            parts = row.split("\t", 2)
            if len(parts) == 3:
                found.append(([arg for arg in parts[2].split("\x01") if arg], parts[1]))
        return found

    def survivors(self, tag: str) -> list[str]:
        return roles(tag, self.processes())

    def kill_tagged(self, tag: str) -> None:
        self.root(["sh", "-c", KILL_TAGGED_SCRIPT], environment={"TAG": tag})

    def run_folder(self, first_line: str | None = None) -> str:
        """/tmp/cairn-repair/<run_id>/ with the wrapper in it, written as the dispatcher writes them (spec 9.6)."""
        base = f"/tmp/cairn-repair/{uuid.uuid4().hex}"
        self.manager.write_text_file(self.name, f"{base}/deadline_wrapper.py", WRAPPER_SOURCE)
        if first_line is not None:
            self.manager.write_text_file(self.name, f"{base}/deadline", first_line)
        return base

    def close(self) -> None:
        self.container.remove(force=True)


def mounts() -> dict[str, dict[str, str]]:
    found = {}
    for item in filter(None, MOUNTS.split(",")):
        host, _, inside = item.partition(":")
        found[host] = {"bind": inside, "mode": "ro"}
    return found


def docker_client() -> Any:
    try:
        client = docker.from_env()
        client.ping()
    except (DockerException, requests.RequestException) as exc:
        pytest.skip(f"Docker not available: {exc}")
    return client


def open_box(client: Any, image: str, binds: dict[str, dict[str, str]], *, python: bool = True) -> Box:
    try:
        client.images.get(image)
    except (DockerException, requests.RequestException) as exc:
        pytest.skip(f"image {image} not available here (nothing is pulled): {exc}")
    box = Box(client, image, binds)
    version = box.user(["timeout", "--version"])[1]
    if "GNU coreutils" not in version:
        box.close()
        pytest.skip(f"{image}: timeout is not GNU coreutils")
    if python and box.user(["python3", "-I", "-S", "-c", PYTHON_CHECK])[0] != 0:
        box.close()
        pytest.skip(f"{image}: no python3 3.8 or newer (set CAIRN_DEADLINE_TEST_MOUNTS for a stand-in image)")
    return box


@pytest.fixture(scope="module")
def worker() -> Iterator[Box]:
    client = docker_client()
    box = open_box(client, IMAGE, mounts())
    try:
        yield box
    finally:
        box.close()
        client.close()


@pytest.fixture(scope="module")
def py38() -> Iterator[Box]:
    client = docker_client()
    box = open_box(client, PY38_IMAGE, {})
    try:
        yield box
    finally:
        box.close()
        client.close()


@pytest.fixture(scope="module")
def nolocale() -> Iterator[Box]:
    client = docker_client()
    try:
        config_env = client.images.get(NOLOCALE_IMAGE).attrs["Config"].get("Env") or []
    except (DockerException, requests.RequestException) as exc:
        pytest.skip(f"image {NOLOCALE_IMAGE} not available here (nothing is pulled): {exc}")
    named = [entry for entry in config_env if entry.split("=", 1)[0] in ("LANG", "LC_ALL", "LC_CTYPE")]
    if named:
        pytest.skip(f"{NOLOCALE_IMAGE} names a locale in its ENV ({named}): set CAIRN_DEADLINE_TEST_NOLOCALE_IMAGE")
    box = open_box(client, NOLOCALE_IMAGE, mounts())
    try:
        yield box
    finally:
        box.close()
        client.close()


@pytest.fixture
def tag() -> Iterator[str]:
    yield f"p3wd{os.getpid()}t{next(_COUNTER)}z"


# --------------------------------------------------------------------------- runs


@dataclass
class Ended:
    returncode: int
    stdout: str
    stderr: str
    elapsed: float
    survivors: list[str]
    marks: dict[str, float] = field(default_factory=dict)


@dataclass
class Context:
    box: Box
    process: ManagedProcess
    started: float
    base: str
    marks: dict[str, float]


Action = tuple[float, Callable[[Context], None]]


def line(content: str | bytes) -> Callable[[Context], None]:
    text = content if isinstance(content, str) else content.decode("utf-8")

    def act(ctx: Context) -> None:
        ctx.box.manager.write_text_file(ctx.box.name, f"{ctx.base}/deadline", text)
        ctx.marks["line"] = time.monotonic() - ctx.started

    return act


def todays_kill(ctx: Context) -> None:
    ctx.marks["kill_called"] = time.monotonic() - ctx.started
    ctx.process.kill()
    ctx.marks["kill_returned"] = time.monotonic() - ctx.started


def term_to_the_group(ctx: Context) -> None:
    """The stop sequence's fallback: TERM to the exec root's group, with today's helper's identity checks."""
    digest = _cmdline_sha256(ctx.process.command)
    result = ctx.box.container.exec_run(
        [*EXEC_KILL_HELPER, TERM_GROUP_SCRIPT, EXEC_KILL_HELPER_NAME, digest], environment=dict(EXEC_KILL_HELPER_ENV)
    )
    ctx.marks["signal"] = time.monotonic() - ctx.started
    assert b"cairn-kill: killed" in (result.output or b""), result.output


def wrapper_signal(signum: int) -> Callable[[Context], None]:
    """A signal to the wrapper process itself, from inside the container."""

    def act(ctx: Context) -> None:
        script = 'for d in /proc/[0-9]*; do case "$(tr "\\000" " " < $d/cmdline 2>/dev/null)" in "python3 -I -S $BASE/"*) kill -$SIG ${d#/proc/};; esac; done'
        ctx.box.user(["sh", "-c", script], environment={"BASE": ctx.base, "SIG": str(signum)})
        ctx.marks["signal"] = time.monotonic() - ctx.started

    return act


def run_exec(
    box: Box,
    tag: str,
    agent: list[str],
    *,
    budget: int,
    ceiling: int | None = None,
    wrapped: bool = True,
    first_line: str | None = None,
    actions: list[Action] | tuple[Action, ...] = (),
    env: dict[str, str] | None = None,
    command: Callable[[str], list[str]] | None = None,
    setup: Callable[[Box, str], None] | None = None,
) -> Ended:
    """One exec: the wrapper path (spec 9.5's container command under `timeout -k 5s <ceiling>s`) or, unwrapped,
    today's `timeout -k 5s <budget>s <agent>`."""
    base = box.run_folder(first_line)
    if setup is not None:
        setup(box, base)
    if command is not None:
        argv, timeout = command(base), ceiling or budget + 30
    elif wrapped:
        argv = [
            "python3",
            "-I",
            "-S",
            f"{base}/deadline_wrapper.py",
            "--sigcont",
            f"{base}/deadline",
            str(budget),
            "--",
            *agent,
        ]
        timeout = ceiling or budget + 30
    else:
        argv, timeout = agent, budget
    process = box.manager.build_exec_process(box.name, env or {}, argv, timeout_seconds=timeout)
    stop = threading.Event()
    ctx = Context(box, process, time.monotonic(), base, {})
    process.start()
    threads = []
    for at, act in actions:

        def body(at: float = at, act: Callable[[Context], None] = act) -> None:
            if not stop.wait(max(0.0, ctx.started + at - time.monotonic())):
                act(ctx)

        thread = threading.Thread(target=body, daemon=True)
        thread.start()
        threads.append(thread)
    result = process.communicate(timeout=timeout + 15)
    elapsed = time.monotonic() - ctx.started
    stop.set()
    for thread in threads:
        thread.join(timeout=30)
    time.sleep(SETTLE_SECONDS)
    left = box.survivors(tag)
    box.kill_tagged(tag)
    box.root(["rm", "-rf", base])
    return Ended(result.returncode, result.stdout, result.stderr, elapsed, left, ctx.marks)


def parallel(*calls: Callable[[], Ended]) -> list[Ended]:
    with ThreadPoolExecutor(max_workers=len(calls)) as pool:
        return list(pool.map(lambda call: call(), calls))


def sub(tag: str, name: str) -> str:
    return f"{tag}{name}."  # no sub-tag is a substring of another


def assert_only_agent_output(ended: Ended, stdout: str = STARTED, stderr: str = "") -> None:
    """P3W14 (W10)."""
    assert ended.stdout == stdout
    assert ended.stderr == stderr


# --------------------------------------------------------------------------- P3W1-P3W5


def test_p3w1_budget_from_the_command_line(worker: Box, tag: str) -> None:
    ended = run_exec(worker, tag, simple_agent(tag), budget=2, first_line="1 2 end\n")

    assert ended.returncode == 124
    assert 1.95 <= ended.elapsed <= 2.9, ended.elapsed
    assert ended.survivors == []
    assert_only_agent_output(ended)


def test_p3w2_offset_extension(worker: Box, tag: str) -> None:
    """W3: `2 <budget + 3> end` written at 2 s (put_archive) ends the run at the wrapper's start plus the offset,
    within 0.3 s, as the agent, started a few milliseconds after the wrapper, records it in the container; read as
    seconds left from the read (P3M20), it would end the run about 2 s later."""
    ended = run_exec(
        worker, tag, timing_agent(tag), budget=3, first_line="1 3 end\n", actions=[(2.0, line("2 6 end\n"))]
    )

    assert ended.returncode == 124
    assert abs(start_to_term(ended.stdout) - 6) <= 0.3, ended.stdout
    assert 5.95 <= ended.elapsed <= 6.6, ended.elapsed  # from before the exec starts
    assert ended.survivors == []
    assert ended.stderr == ""


def test_p3w3_terminal_stop_line(worker: Box, tag: str) -> None:
    cases: dict[str, tuple[str | None, list[Action], float]] = {
        "written_at_1s": ("1 30 end\n", [(1.0, line(STOP_LINE))], 2.6),
        "before_the_start": (STOP_LINE, [], 1.0),
        "after_a_version": ("9 40 end\n", [(1.0, line(STOP_LINE))], 2.6),
        "after_the_highest_version": (f"{(1 << 62) - 1} 40 end\n", [(1.0, line(STOP_LINE))], 2.6),
    }

    def run(name: str) -> Ended:
        first, actions, _ = cases[name]
        return run_exec(
            worker, sub(tag, name), simple_agent(sub(tag, name)), budget=30, first_line=first, actions=actions
        )

    for name, ended in zip(cases, parallel(*[lambda name=name: run(name) for name in cases]), strict=True):
        assert ended.returncode == 124, name
        assert ended.elapsed <= cases[name][2], (name, ended.elapsed)
        assert ended.survivors == [], name
        assert ended.stdout in ("", STARTED) and ended.stderr == "", name


def test_p3w4_ignored_lines(worker: Box, tag: str) -> None:
    def ignored(name: str, content: bytes | None) -> Ended:
        first = None if content is None else content.decode("utf-8")
        return run_exec(worker, sub(tag, name), simple_agent(sub(tag, name)), budget=2, first_line=first)

    cases: dict[str, bytes | None] = {**MALFORMED_LINES, "missing": None}
    names = list(cases)
    for batch in range(0, len(names), 8):
        chunk = names[batch : batch + 8]
        for name, ended in zip(
            chunk, parallel(*[lambda name=name: ignored(name, cases[name]) for name in chunk]), strict=True
        ):
            assert ended.returncode == 124, name
            assert 1.9 <= ended.elapsed <= 3.0, (name, ended.elapsed)
            assert_only_agent_output(ended)

    later = {
        "equal_earlier": "5 1 end\n",
        "equal_later": "5 9 end\n",
        "lower_earlier": "4 1 end\n",
        "lower_later": "4 9 end\n",
    }

    def ordered(name: str) -> Ended:
        agent = simple_agent(sub(tag, name))
        return run_exec(
            worker, sub(tag, name), agent, budget=2, first_line="5 4 end\n", actions=[(1.2, line(later[name]))]
        )

    for name, ended in zip(later, parallel(*[lambda name=name: ordered(name) for name in later]), strict=True):
        assert ended.returncode == 124, name
        assert 3.9 <= ended.elapsed <= 4.8, (name, ended.elapsed)
        assert_only_agent_output(ended)


def test_p3w5_fifo_symlink_or_directory_at_the_path(worker: Box, tag: str) -> None:
    setups = {
        "fifo": "mkfifo {base}/deadline",
        "symlink": "printf '2 9 end\\n' > {base}/target && ln -s {base}/target {base}/deadline",
        "directory": "mkdir {base}/deadline",
        "symlink_to_fifo": "mkfifo {base}/fifo && ln -s {base}/fifo {base}/deadline",
    }

    def run(name: str) -> Ended:
        def setup(box: Box, base: str) -> None:
            assert box.root(["sh", "-c", setups[name].format(base=base)])[0] == 0

        # A wrapper blocked on the path (P3M5) would run to `timeout` at 8 s.
        return run_exec(worker, sub(tag, name), simple_agent(sub(tag, name)), budget=2, ceiling=8, setup=setup)

    for name, ended in zip(setups, parallel(*[lambda name=name: run(name) for name in setups]), strict=True):
        assert ended.returncode == 124, name
        assert 1.9 <= ended.elapsed <= 3.0, (name, ended.elapsed)
        assert_only_agent_output(ended)


# --------------------------------------------------------------------------- P3W6, P3W7


def test_p3w6_leftovers_at_a_deadline_are_todays(worker: Box, tag: str) -> None:
    runs = [(kind, wrapped) for kind in ("leaves", "stubborn") for wrapped in (False, True)]

    def run(kind: str, wrapped: bool) -> Ended:
        name = sub(tag, f"{kind}{wrapped}")
        return run_exec(
            worker, name, stand_in(name, leave=0.0 if kind == "leaves" else None), budget=2, wrapped=wrapped
        )

    results = dict(zip(runs, parallel(*[lambda r=r: run(*r) for r in runs]), strict=True))
    for wrapped in (False, True):
        assert results[("leaves", wrapped)].survivors == ["noterm", "setsid"], wrapped
        assert results[("stubborn", wrapped)].survivors == ["setsid"], wrapped
    for kind in ("leaves", "stubborn"):
        assert results[(kind, True)].returncode == 124, kind
        assert_only_agent_output(results[(kind, True)])


def test_p3w6_a_stopped_child_ends_as_under_todays_timeout(worker: Box, tag: str) -> None:
    def run(wrapped: bool) -> Ended:
        name = sub(tag, str(wrapped))
        return run_exec(worker, name, stand_in(name, children=("stopped",)), budget=2, wrapped=wrapped)

    today, wrapper = parallel(lambda: run(False), lambda: run(True))
    assert today.survivors == []
    assert wrapper.survivors == []  # SIGCONT after the TERM (P3M38)
    assert wrapper.returncode == 124
    assert_only_agent_output(wrapper)


def test_p3w6_after_the_stop_line_only_setsid_children_survive(worker: Box, tag: str) -> None:
    runs = [(kind, wrapped) for kind in ("leaves", "stubborn") for wrapped in (False, True)]

    def run(kind: str, wrapped: bool) -> Ended:
        name = sub(tag, f"{kind}{wrapped}")
        agent = stand_in(name, leave=0.0 if kind == "leaves" else None)
        if wrapped:  # the stop line, as the stop sequence writes it first
            return run_exec(worker, name, agent, budget=30, first_line="1 30 end\n", actions=[(1.5, line(STOP_LINE))])
        return run_exec(worker, name, agent, budget=30, wrapped=False, actions=[(1.5, todays_kill)])  # today's kill()

    results = dict(zip(runs, parallel(*[lambda r=r: run(*r) for r in runs]), strict=True))
    for key, ended in results.items():
        assert ended.survivors == ["setsid"], key
    for kind in ("leaves", "stubborn"):
        assert results[(kind, True)].returncode == 124, kind
        assert_only_agent_output(results[(kind, True)])


def test_p3w6_stop_line_during_a_deadlines_grace(worker: Box, tag: str) -> None:
    def run(wrapped: bool) -> Ended:
        name = sub(tag, str(wrapped))
        agent = stand_in(name, leave=4.5)
        if wrapped:
            return run_exec(worker, name, agent, budget=2, first_line="1 2 end\n", actions=[(2.5, line(STOP_LINE))])
        return run_exec(worker, name, agent, budget=2, wrapped=False, actions=[(2.5, todays_kill)])

    today, wrapper = parallel(lambda: run(False), lambda: run(True))
    assert today.survivors == ["setsid"]
    assert wrapper.returncode == 124
    assert wrapper.survivors == ["setsid"]  # P3M59
    assert_only_agent_output(wrapper)


def test_p3w7_outside_term_int_and_hup(worker: Box, tag: str) -> None:
    """W7: TERM, INT or HUP to the wrapper ends the agent's group within its grace and the wrapper dies from that signal,
    which `timeout` passes on as its own exit status."""
    signals = {"TERM": 15, "INT": 2, "HUP": 1}

    def run(name: str) -> Ended:
        agent = stand_in(sub(tag, name), children=("plain", "noterm"), leave=None)
        return run_exec(worker, sub(tag, name), agent, budget=30, actions=[(1.5, wrapper_signal(signals[name]))])

    for name, ended in zip(signals, parallel(*[lambda name=name: run(name) for name in signals]), strict=True):
        assert ended.returncode == 128 + signals[name], name
        assert 2.9 <= ended.elapsed - ended.marks["signal"] <= 4.2, (name, ended.elapsed)
        assert ended.survivors == [], name
        assert_only_agent_output(ended)


def test_p3w7_container_rule(worker: Box, tag: str) -> None:
    """W7 with --sigcont: TERM to the exec root's group (the stop sequence's fallback), also with the wrapper in its
    W11 fallback, and `timeout` at the ceiling leave only the setsid child, as today's kill helper does; the wrapper's
    own deadline keeps W6's rule (P3M45)."""

    def fallback_command(name: str) -> Callable[[str], list[str]]:
        def build(base: str) -> list[str]:
            args = ["--sigcont", f"{base}/deadline", "60", "--", *stand_in(name)]
            return failing_reader_argv("python3", f"{base}/deadline_wrapper.py", 0.5, args)

        return build

    def run(how: str) -> Ended:
        name = sub(tag, how)
        agent = stand_in(name)
        if how == "today_kill_helper":
            return run_exec(worker, name, agent, budget=60, wrapped=False, actions=[(1.5, todays_kill)])
        if how == "term_to_the_group":
            return run_exec(worker, name, agent, budget=60, ceiling=90, actions=[(1.5, term_to_the_group)])
        if how == "term_in_w11_fallback":
            return run_exec(
                worker,
                name,
                agent,
                budget=60,
                ceiling=90,
                command=fallback_command(name),
                actions=[(1.5, term_to_the_group)],
            )
        if how == "ceiling":
            return run_exec(worker, name, agent, budget=60, ceiling=3)
        if how == "own_deadline":
            return run_exec(worker, name, agent, budget=3, ceiling=60)
        return run_exec(worker, name, agent, budget=3, wrapped=False)

    hows = (
        "today_kill_helper",
        "term_to_the_group",
        "term_in_w11_fallback",
        "ceiling",
        "own_deadline",
        "today_timeout",
    )
    results = dict(zip(hows, parallel(*[lambda how=how: run(how) for how in hows]), strict=True))

    assert results["today_kill_helper"].survivors == ["setsid"]
    for how in ("term_to_the_group", "term_in_w11_fallback"):
        assert results[how].survivors == ["setsid"], how
        assert results[how].returncode == 143, how
        assert_only_agent_output(results[how])
    assert results["ceiling"].returncode == 124
    assert results["ceiling"].survivors == ["setsid"]
    assert_only_agent_output(results["ceiling"])
    assert results["own_deadline"].returncode == 124
    assert results["own_deadline"].survivors == ["noterm", "setsid"]
    assert results["today_timeout"].survivors == ["noterm", "setsid"]


def test_p3w7_container_rule_for_a_signal_during_a_deadlines_grace(worker: Box, tag: str) -> None:
    """W7 with --sigcont (C2): TERM to the exec root's group during W6's grace cuts what is left of the grace to 3 s
    and makes the KILL unconditional. An agent that leaves 2.0 s after its TERM, with the signal some 0.4 s into the
    grace, loses its TERM-ignoring child, as under today's kill helper at that moment; a stubborn agent, with the
    signal some 0.2 s into the grace, is ended with its group about 3 s after the signal, ahead of `timeout`'s KILL
    5 s after it."""

    def run(how: str) -> Ended:
        name = sub(tag, how)
        if how == "today_kill_helper":
            agent = stand_in(name, leave=2.0)
            return run_exec(worker, name, agent, budget=2, wrapped=False, actions=[(2.5, todays_kill)])
        if how == "leaves_after_2s":
            agent = stand_in(name, leave=2.0)
            return run_exec(worker, name, agent, budget=2, first_line="1 2 end\n", actions=[(2.5, term_to_the_group)])
        agent = stand_in(name, leave=None)
        return run_exec(worker, name, agent, budget=2, first_line="1 2 end\n", actions=[(2.3, term_to_the_group)])

    hows = ("today_kill_helper", "leaves_after_2s", "stubborn")
    results = dict(zip(hows, parallel(*[lambda how=how: run(how) for how in hows]), strict=True))

    assert results["today_kill_helper"].survivors == ["setsid"]
    leaves = results["leaves_after_2s"]
    assert leaves.returncode == 143, leaves  # timeout passes on the wrapper's death from TERM
    assert leaves.survivors == ["setsid"]
    assert_only_agent_output(leaves)
    stubborn = results["stubborn"]
    assert stubborn.returncode == 143, stubborn
    assert stubborn.survivors == ["setsid"]
    # From when the TERM helper's exec has returned, a little after the signal: 3 s, not the 4.8 s left of the grace.
    assert 2.6 <= stubborn.elapsed - stubborn.marks["signal"] <= 3.9, stubborn
    assert_only_agent_output(stubborn)


# --------------------------------------------------------------------------- P3W8-P3W12


def test_p3w8_exit_codes_and_no_core_file(worker: Box, tag: str) -> None:
    agents = {
        "exit_0": ("echo started; exit 0", 0),
        "exit_3": ("echo started; exit 3", 3),
        "killed": ("echo started; kill -KILL $$", 137),
        "segv": ("echo started; ulimit -c 0; kill -SEGV $$", 139),
    }

    def run(name: str) -> Ended:
        return run_exec(worker, sub(tag, name), ["bash", "-c", agents[name][0], f"{sub(tag, name)}-agent"], budget=30)

    # A process here that dies from SEGV with its core size unlimited leaves a core file (the container's ulimit).
    workdir = worker.user(["pwd"])[1].strip()
    worker.user(["python3", "-I", "-S", "-c", "import os, signal; os.kill(os.getpid(), signal.SIGSEGV)"])
    control = worker.user(["sh", "-c", "ls core* 2>/dev/null; rm -f core*"])[1].split()

    results = dict(zip(agents, parallel(*[lambda name=name: run(name) for name in agents]), strict=True))
    for name, ended in results.items():
        assert ended.returncode == agents[name][1], name
        assert_only_agent_output(ended)  # GNU timeout writes "the monitored command dumped core" when one is dumped
    assert worker.user(["sh", "-c", "ls core* 2>/dev/null"])[1].split() == [], f"a core file in {workdir}"
    if not control:
        pytest.skip(
            f"this container writes no core file even when allowed (cwd {workdir}): the exit codes alone were checked"
        )


def test_p3w8_a_normal_end_touches_no_leftover(worker: Box, tag: str) -> None:
    """W9: an agent that ends by itself, by its exit or by a signal of its own, keeps its children as under today's
    `timeout`: a plain, a TERM-ignoring and a setsid child all outlive it both ways."""
    runs = [(name, wrapped) for name in OWN_ENDINGS for wrapped in (False, True)]

    def run(name: str, wrapped: bool) -> Ended:
        run_tag = sub(tag, f"{name}{wrapped}")
        return run_exec(worker, run_tag, ends_by_itself(run_tag, OWN_ENDINGS[name][0]), budget=30, wrapped=wrapped)

    results = dict(zip(runs, parallel(*[lambda r=r: run(*r) for r in runs]), strict=True))
    for name, (_, code) in OWN_ENDINGS.items():
        today, wrapper = results[(name, False)], results[(name, True)]
        assert today.returncode == (code if code >= 0 else 128 - code), (name, today)
        assert wrapper.returncode == today.returncode, (name, wrapper)
        assert today.survivors == ["noterm", "plain", "setsid"], name
        assert wrapper.survivors == today.survivors, name
        assert_only_agent_output(today)
        assert_only_agent_output(wrapper)


def test_p3w9_environment_block_in_an_image_without_a_locale(nolocale: Box, tag: str) -> None:
    """W12: a container exec gets only the image's ENV and the worker's env; with no locale named, Python's start-up
    coercion would add LC_CTYPE=C.UTF-8 to the wrapper's environment. The agent's raw /proc/self/environ equals the
    unwrapped one byte for byte (P3M36)."""
    envs = {"worker_env": {"WORKER_KEY": "x"}, "lc_ctype_c": {"WORKER_KEY": "x", "LC_CTYPE": "C"}}
    runs = [(name, wrapped) for name in envs for wrapped in (False, True)]

    def run(name: str, wrapped: bool) -> Ended:
        return run_exec(
            nolocale,
            sub(tag, f"{name}{wrapped}"),
            ["cat", "/proc/self/environ"],
            budget=30,
            wrapped=wrapped,
            env=envs[name],
        )

    results = dict(zip(runs, parallel(*[lambda r=r: run(*r) for r in runs]), strict=True))
    for name in envs:
        today, wrapper = results[(name, False)], results[(name, True)]
        assert today.returncode == 0 and wrapper.returncode == 0, name
        assert "WORKER_KEY=x\0" in today.stdout and "LANG=" not in today.stdout, name
        assert wrapper.stdout == today.stdout, name
        assert wrapper.stderr == "", name


def test_p3w9_output_descriptors_and_signal_dispositions(worker: Box, tag: str) -> None:
    agents = {
        "output": ["bash", "-c", r"printf 'out\000\303\251\342\234\223\n'; printf 'err\n' >&2"],
        "descriptors": ["ls", "-l", "/proc/self/fd/"],
        "signals": ["cat", "/proc/self/status"],
        "environment": ["cat", "/proc/self/environ"],
    }
    runs = [(name, wrapped) for name in agents for wrapped in (False, True)]

    def run(name: str, wrapped: bool) -> Ended:
        return run_exec(
            worker, sub(tag, f"{name}{wrapped}"), agents[name], budget=30, wrapped=wrapped, env={"WORKER_KEY": "x"}
        )

    results = dict(zip(runs, parallel(*[lambda r=r: run(*r) for r in runs]), strict=True))
    today, wrapper = results[("output", False)], results[("output", True)]
    assert today.stdout == "out\0é✓\n" and today.stderr == "err\n"
    assert (wrapper.returncode, wrapper.stdout, wrapper.stderr) == (today.returncode, today.stdout, today.stderr)

    def fds(listing: str) -> list[str]:
        return sorted(
            re.sub(r"/proc/\d+/", "/proc/N/", re.sub(r"(pipe|socket|anon_inode):\[\d+\]", r"\1:", f"{fd} -> {target}"))
            for fd, target in re.findall(r"(\d+) -> (.*)$", listing, re.MULTILINE)
        )

    assert fds(results[("descriptors", False)].stdout)
    assert fds(results[("descriptors", True)].stdout) == fds(results[("descriptors", False)].stdout)

    def masks(status: str) -> dict[str, str]:
        return dict(
            row.split(":\t", 1) for row in status.splitlines() if row.startswith(("SigIgn", "SigBlk", "SigCgt"))
        )

    assert len(masks(results[("signals", False)].stdout)) == 3
    assert masks(results[("signals", True)].stdout) == masks(results[("signals", False)].stdout)
    assert results[("environment", True)].stdout == results[("environment", False)].stdout


def test_p3w10_start_failures(worker: Box, tag: str) -> None:
    def command(args: Callable[[str], list[str]]) -> Callable[[str], list[str]]:
        return lambda base: ["python3", "-I", "-S", f"{base}/deadline_wrapper.py", *args(base)]

    marker = f"/tmp/{tag}started"
    toucher = ["sh", "-c", f"touch {marker}"]
    cases: dict[str, tuple[Callable[[str], list[str]], int]] = {
        "not_found": (lambda base: ["--sigcont", f"{base}/deadline", "30", "--", "cairn-p3w-no-such-command"], 127),
        "not_executable": (
            lambda base: ["--sigcont", f"{base}/deadline", "30", "--", f"{base}/deadline_wrapper.py"],
            126,
        ),
        "no_separator": (lambda base: ["--sigcont", f"{base}/deadline", "30", *toucher], 125),
        "letters": (lambda base: ["--sigcont", f"{base}/deadline", "x", "--", *toucher], 125),
        "no_command": (lambda base: ["--sigcont", f"{base}/deadline", "30", "--"], 125),
        "sigcont_misplaced": (lambda base: [f"{base}/deadline", "--sigcont", "30", "--", *toucher], 125),
    }

    def run(name: str) -> Ended:
        return run_exec(worker, sub(tag, name), [], budget=30, command=command(cases[name][0]))

    for name, ended in zip(cases, parallel(*[lambda name=name: run(name) for name in cases]), strict=True):
        assert ended.returncode == cases[name][1], name
        assert_only_agent_output(ended, stdout="")
    assert worker.user(["sh", "-c", f"test -e {marker}"])[0] != 0


def test_p3w10_start_failures_against_todays_timeout(worker: Box, tag: str) -> None:
    """W10, W11: a command not found and one that cannot run give today's 127 and 126 through the wrapper, without
    `timeout`'s own `failed to run command` line, as the wrapper writes nothing (a difference that fix round 1 of
    build step 6 reports for spec 2.9)."""
    agents: dict[str, tuple[Callable[[str], list[str]], int]] = {
        "not_found": (lambda base: ["cairn-p3w-no-such-command"], 127),
        "not_executable": (lambda base: [f"{base}/deadline_wrapper.py"], 126),  # root's, 0644
    }

    def command(name: str, wrapped: bool) -> Callable[[str], list[str]]:
        agent = agents[name][0]
        if not wrapped:
            return agent
        return lambda base: [
            "python3",
            "-I",
            "-S",
            f"{base}/deadline_wrapper.py",
            "--sigcont",
            f"{base}/deadline",
            "30",
            "--",
            *agent(base),
        ]

    def run(name: str, wrapped: bool) -> Ended:
        return run_exec(worker, sub(tag, f"{name}{wrapped}"), [], budget=30, ceiling=30, command=command(name, wrapped))

    runs = [(name, wrapped) for name in agents for wrapped in (False, True)]
    results = dict(zip(runs, parallel(*[lambda r=r: run(*r) for r in runs]), strict=True))
    for name, (_, code) in agents.items():
        today, wrapper = results[(name, False)], results[(name, True)]
        assert today.returncode == code, (name, today)
        assert today.stderr.startswith("timeout: "), (name, today.stderr)  # GNU timeout's "failed to run command"
        assert wrapper.returncode == code, (name, wrapper)
        assert_only_agent_output(wrapper, stdout="")


def make_no_shebang_file(box: Box, tag: str) -> tuple[str, str]:
    """An executable file with no #! line, root's and 0755, in a folder of its own: (folder, file)."""
    folder = f"/tmp/{tag}bin"
    path = f"{folder}/{tag}-noshebang"
    script = 'mkdir -p "$1" && printf "%s" "$2" > "$3" && chmod 755 "$3"'
    code, out = box.root(["sh", "-c", script, "make", folder, NO_SHEBANG_SCRIPT, path])
    assert code == 0, out
    return folder, path


def path_with(folder: str) -> dict[str, str]:
    return {"PATH": f"{folder}:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"}


def test_p3w10_a_file_with_no_shebang_starts_as_today(worker: Box, tag: str) -> None:
    """W11 (build step 6, fix round 1): `timeout`'s execvp runs an executable file with no #! line as
    `/bin/sh <file> <args>` (ENOEXEC), named by its path or found on PATH, and so does the wrapper with --sigcont."""
    folder, path = make_no_shebang_file(worker, tag)
    commands = {"by_path": [path, "a", "b"], "on_path": [path.rsplit("/", 1)[1], "a", "b"]}
    runs = [(called, wrapped) for called in commands for wrapped in (False, True)]

    def run(called: str, wrapped: bool) -> Ended:
        run_tag = sub(tag, f"{called}{wrapped}")
        return run_exec(worker, run_tag, commands[called], budget=30, wrapped=wrapped, env=path_with(folder))

    try:
        results = dict(zip(runs, parallel(*[lambda r=r: run(*r) for r in runs]), strict=True))
    finally:
        worker.root(["rm", "-rf", folder])
    for key, ended in results.items():
        assert ended.returncode == 0, (key, ended)
        assert_only_agent_output(ended, stdout=f"ran-under-sh {path} a b\n")


def test_p3w11_a_failure_in_the_loop_keeps_the_last_good_deadline(worker: Box, tag: str) -> None:
    def build(base: str) -> list[str]:
        return failing_reader_argv(
            "python3",
            f"{base}/deadline_wrapper.py",
            1.5,
            ["--sigcont", f"{base}/deadline", "4", "--", *simple_agent(tag)],
        )

    ended = run_exec(worker, tag, [], budget=4, first_line="2 6 end\n", command=build)

    assert ended.returncode == 124
    assert 5.95 <= ended.elapsed <= 6.8, ended.elapsed
    assert_only_agent_output(ended)


def test_p3w12_isolation(worker: Box, tag: str) -> None:
    """-I -S and an absolute path: the exec's working folder holding cairn/, subprocess.py and signal.py, PYTHONPATH,
    PYTHONSTARTUP and PYTHONINSPECT in the worker's env, and the interpreter's own .pth files change nothing."""
    workdir = worker.user(["pwd"])[1].strip()
    plant = (
        "set -e; mkdir -p cairn/dispatcher/repair; "
        "for f in cairn/__init__.py cairn/dispatcher/__init__.py cairn/dispatcher/repair/__init__.py "
        "cairn/dispatcher/repair/deadline_wrapper.py subprocess.py signal.py startup.py; do "
        'printf \'import sys\\nopen("/tmp/%s-planted", "w").close()\\nsys.stderr.write("planted\\\\n")\\n\' "$TAG" > $f; done'
    )
    assert worker.user(["sh", "-c", plant], environment={"TAG": tag})[0] == 0
    env = {"PYTHONPATH": workdir, "PYTHONSTARTUP": f"{workdir}/startup.py", "PYTHONINSPECT": "1"}
    try:
        # Without -I -S, the planted module is imported from the working folder.
        worker.user(["python3", "-c", "import subprocess"], environment=env, stdin=False)
        assert worker.user(["test", "-e", f"/tmp/{tag}-planted"])[0] == 0
        worker.user(["rm", "-f", f"/tmp/{tag}-planted"])
        # Under -I alone, the interpreter's site runs its .pth files: on an interpreter with a broken one, its error
        # would be on the agent's stderr.
        pth_output = worker.user(["python3", "-I", "-c", "pass"], stdin=False)[1]

        ended = run_exec(worker, tag, simple_agent(tag), budget=2, env=env)

        assert ended.returncode == 124
        assert 1.95 <= ended.elapsed <= 2.9
        assert_only_agent_output(ended)
        assert worker.user(["test", "-e", f"/tmp/{tag}-planted"])[0] != 0
        if pth_output:
            assert "pth" in pth_output  # this interpreter has a broken .pth, and -S kept it off
    finally:
        worker.user(["sh", "-c", "rm -rf cairn subprocess.py signal.py startup.py"])
        worker.user(["rm", "-f", f"/tmp/{tag}-planted"])


# --------------------------------------------------------------------------- P3W13-P3W15


def test_p3w13_python38_image(py38: Box, tag: str) -> None:
    """P3W1 under a Python 3.8 interpreter, and the suite's list of Python 3.8 names checked against it; W11's
    /bin/sh for a file with no #! line (fix round 1) runs there too."""
    version = py38.user(["python3", "-c", "import sys; print(sys.version_info[:2])"])[1]
    assert version.strip() == "(3, 8)", version

    ended = run_exec(py38, tag, simple_agent(tag), budget=2, first_line="1 2 end\n")
    assert ended.returncode == 124
    assert 1.95 <= ended.elapsed <= 2.9
    assert_only_agent_output(ended)

    folder, path = make_no_shebang_file(py38, tag)
    try:
        on_path = run_exec(py38, sub(tag, "on_path"), [path.rsplit("/", 1)[1], "a"], budget=30, env=path_with(folder))
    finally:
        py38.root(["rm", "-rf", folder])
    assert on_path.returncode == 0, on_path
    assert_only_agent_output(on_path, stdout=f"ran-under-sh {path} a\n")

    lists = [sorted(PY38_MODULES), sorted(PY38_MODULE_ATTRIBUTES), PY38_OBJECT_ATTRIBUTES, sorted(PY38_BUILTINS)]
    code, out = py38.user(["python3", "-I", "-S", "-c", PY38_NAMES_CHECK, json.dumps(lists)])
    assert code == 0, out
    report = json.loads(out)
    assert report["version"][:2] == [3, 8]
    assert report["missing"] == []


def test_p3w13_worker_images_python3(worker: Box, tag: str) -> None:
    version = worker.user(["python3", "-I", "-S", "-c", "import sys; print(sys.version_info[:2])"])[1]
    ended = run_exec(worker, tag, simple_agent(tag), budget=2, first_line="1 2 end\n")

    assert ended.returncode == 124, version
    assert_only_agent_output(ended)


def test_p3w15_an_extension_to_the_last_allowed_deadline_ends_through_the_wrappers_own_deadline(
    worker: Box, tag: str
) -> None:
    budget, slice_seconds = 2, 3
    ceiling = budget + 1 * slice_seconds + 0 + CEILING_MARGIN_SECONDS
    last = budget + slice_seconds
    agent = simple_agent(tag, stubborn=True)
    ended = run_exec(
        worker,
        tag,
        agent,
        budget=budget,
        ceiling=ceiling,
        first_line=f"1 {budget} end\n",
        actions=[(0.5, line(f"2 {last} end\n"))],
    )

    assert ended.returncode == 124
    assert last + 4.9 <= ended.elapsed <= last + 6.2, ended.elapsed  # the 5 s grace, not the outer timer's 3 s
    assert ended.survivors == []
    assert_only_agent_output(ended)


# --------------------------------------------------------------------------- P3D2-P3D4, P3D7: the dispatcher's build and
# kill() in a container (build step 7). The run is built by repair/deadline.py's DeadlineBackend around the box's
# ContainerManager, with no path choice, so that its budget can be seconds; the python3 check and the TERM helper use
# the repair module's own Docker client (repair/transcripts.py), on the same daemon.


@pytest.fixture
def deadline_state(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> Iterator[None]:
    """Fresh once-per-process state of the repair module for one test."""
    from repair_dispatcher_support import reset_repair_process_state

    from cairn.dispatcher.repair import deadline, settings

    reset_repair_process_state(monkeypatch)
    monkeypatch.setattr(settings, "_PROCESS", settings._Process())
    monkeypatch.setattr(deadline, "_PROCESS", deadline._Process())
    caplog.set_level(logging.DEBUG, logger="cairn")
    yield


def wrapper_run(cli: str = "codex", interval: int = 60) -> Any:
    """A ShadowRun in container mode whose reporter stops at once (its token file is missing: no request is sent)."""
    from repair_dispatcher_runs import run_config

    from cairn.dispatcher.repair.shadow import ShadowRun
    from cairn.dispatcher.runtime.cancellation import TaskCancellation
    from cairn.dispatcher.workers.registry import get_driver

    config = run_config(cli, "http://127.0.0.1:9", Path("/nonexistent/repair.token"), Path("/nonexistent/copies"))
    config.runtime.interval = interval
    return ShadowRun(
        run_id=uuid.uuid4().hex,
        config=config,
        project_id="proj_001",
        intent_id="i001",
        worker=config.workers[0],
        execution="container",
        driver=get_driver(cli, "container"),
        backend=None,
        cancellation=TaskCancellation(),
    )


def deadline_backend(box: Box, run: Any) -> Any:
    from cairn.dispatcher.repair.client import SettingsSnapshot
    from cairn.dispatcher.repair.deadline import DeadlineBackend

    snapshot = SettingsSnapshot.model_validate(
        {
            "shadow": False,
            "slice_seconds": 60,
            "max_extensions_per_run": 1,
            "max_extended_runs": 2,
            "max_extensions_per_intent": 1,
        }
    )
    return DeadlineBackend(BoxBackend(box), run, snapshot)


class BoxBackend:
    """The box's ContainerManager for one project: ensure_running and container_name give the box's container."""

    def __init__(self, box: Box) -> None:
        self.box = box

    def ensure_running(self, project_id: str) -> str:
        return self.box.name

    def container_name(self, project_id: str) -> str:
        return self.box.name

    def write_text_file(self, *args: Any, **kwargs: Any) -> None:
        self.box.manager.write_text_file(*args, **kwargs)

    def build_exec_process(self, *args: Any, **kwargs: Any) -> Any:
        return self.box.manager.build_exec_process(*args, **kwargs)


class ApiSpy:
    """The repair module's own Docker client, every exec it creates recorded."""

    def __init__(self, api: Any) -> None:
        self._api = api
        self.execs: list[list[str]] = []

    def exec_create(self, container: str, command: list[str], **kwargs: Any) -> Any:
        self.execs.append(list(command))
        return self._api.exec_create(container, command, **kwargs)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._api, name)


@pytest.fixture
def repair_api(monkeypatch: pytest.MonkeyPatch) -> Iterator[ApiSpy]:
    from cairn.dispatcher.repair import deadline, transcripts

    docker_client().close()  # skipped without a daemon
    spy = ApiSpy(transcripts.docker_api())
    monkeypatch.setattr(deadline, "_docker_api", lambda: spy)
    yield spy


def test_the_build(worker: Box, tag: str, deadline_state: None, repair_api: ApiSpy) -> None:
    """P3D2's container case: `timeout -k 5s <ceiling>s python3 -I -S /tmp/cairn-repair/<run_id>/deadline_wrapper.py
    --sigcont /tmp/cairn-repair/<run_id>/deadline <budget> -- <argv>`, the ceiling with its 30 s margin; note_execute
    gets the original argv, so Claude Code's --session-id is registered; the run ends at its budget, 124."""
    from cairn.dispatcher.repair.deadline import DeadlineProcess

    run = wrapper_run("claudecode")
    session = str(uuid.uuid4())
    agent = [*simple_agent(tag), "--session-id", session, "--", "prompt"]
    backend = deadline_backend(worker, run)
    process = backend.build_exec_process(worker.name, {}, agent, timeout_seconds=2)
    assert isinstance(process, DeadlineProcess)
    folder = f"/tmp/cairn-repair/{run.run_id}"
    ceiling = 2 + 1 * 60 + 0 + CEILING_MARGIN_SECONDS
    assert process._inner.command == [
        "timeout",
        "-k",
        "5s",
        f"{ceiling}s",
        "python3",
        "-I",
        "-S",
        f"{folder}/deadline_wrapper.py",
        "--sigcont",
        f"{folder}/deadline",
        "2",
        "--",
        *agent,
    ]
    assert (run.budget_seconds, run.argv_session) == (2, session)
    began = time.monotonic()
    process.start()
    result = process.communicate(timeout=17)
    elapsed = time.monotonic() - began
    assert result.returncode == 124 and 1.95 <= elapsed <= 4.5, (result, elapsed)
    assert result.stdout == STARTED
    time.sleep(SETTLE_SECONDS)
    assert worker.survivors(tag) == []
    worker.kill_tagged(tag)


def test_the_deadline_files(worker: Box, tag: str, deadline_state: None, repair_api: ApiSpy) -> None:
    """P3D3's container case: the wrapper and the first line written through the real backend's write_text_file before
    the build, root:root, 0644 under 0755 folders, which the image's user cannot change; the prompt marker stays the
    path written before them."""
    run = wrapper_run()
    backend = deadline_backend(worker, run)
    marker = f"/tmp/cairn-prompts/explore_execute-{uuid.uuid4().hex[:12]}/graph.yaml"
    backend.write_text_file(worker.name, marker, "facts: []\n")
    backend.build_exec_process(worker.name, {}, simple_agent(tag), timeout_seconds=2)
    assert run.prompt_marker == marker
    folder = f"/tmp/cairn-repair/{run.run_id}"
    code, out = worker.root(
        ["sh", "-c", f"stat -c '%n %U:%G %a' /tmp/cairn-repair {folder} {folder}/*; cat {folder}/deadline"]
    )
    assert code == 0, out
    assert out.splitlines() == [
        "/tmp/cairn-repair root:root 755",
        f"{folder} root:root 755",
        f"{folder}/deadline root:root 644",
        f"{folder}/deadline_wrapper.py root:root 644",
        "1 2 end",
    ]
    assert worker.root(["cat", f"{folder}/deadline_wrapper.py"])[1] == WRAPPER_SOURCE
    assert worker.user(["sh", "-c", f"echo '2 999 end' > {folder}/deadline"])[0] != 0
    assert worker.user(["rm", "-f", f"{folder}/deadline"])[0] != 0


def test_the_python3_check(
    tag: str, deadline_state: None, repair_api: ApiSpy, caplog: pytest.LogCaptureFixture
) -> None:
    """P3D4's container case: the check passes in the worker image, once per container id; in a container without
    python3, or with a python3 slower than the 10 s bound, the run takes the forward path, with one INFO line; a container
    made again under the same name is checked again."""
    from cairn.dispatcher.repair import deadline
    from cairn.dispatcher.repair.deadline import DeadlineProcess

    client = docker_client()
    boxes: list[Box] = []
    try:
        ready = open_box(client, IMAGE, mounts())
        boxes.append(ready)
        for _ in range(2):
            run = wrapper_run()
            assert isinstance(
                deadline_backend(ready, run).build_exec_process(ready.name, {}, simple_agent(tag), timeout_seconds=2),
                DeadlineProcess,
            )
        checks = [command for command in repair_api.execs if command[0] == "python3"]
        assert checks == [list(deadline.PYTHON3_CHECK)]
        ready.close()
        boxes.remove(ready)
        again = Box.__new__(Box)  # the same name, a new container
        again.client, again.image, again.name = client, IMAGE, ready.name
        again.container = client.containers.run(
            IMAGE,
            ["sleep", "infinity"],
            detach=True,
            name=ready.name,
            network_mode="none",
            labels=LABEL,
            volumes=mounts(),
        )
        again.manager = ready.manager
        boxes.append(again)
        run = wrapper_run()
        assert isinstance(
            deadline_backend(again, run).build_exec_process(again.name, {}, simple_agent(tag), timeout_seconds=2),
            DeadlineProcess,
        )
        assert len([command for command in repair_api.execs if command[0] == "python3"]) == 2
        caplog.clear()
        bare = open_box(client, IMAGE, {}, python=False)  # no python3 in this replica without the mount
        boxes.append(bare)
        assert bare.user(["sh", "-c", "command -v python3"])[0] != 0
        run = wrapper_run()
        process = deadline_backend(bare, run).build_exec_process(bare.name, {}, simple_agent(tag), timeout_seconds=2)
        assert run.deadline is None and not isinstance(process, DeadlineProcess)
        assert process._inner.command == ["timeout", "-k", "5s", "2s", *simple_agent(tag)]  # Phase 2's exec
        slow = open_box(client, IMAGE, {}, python=False)
        boxes.append(slow)
        assert (
            slow.root(
                [
                    "sh",
                    "-c",
                    "printf '#!/bin/sh\\nsleep 30\\n' > /usr/local/bin/python3 && chmod 755 /usr/local/bin/python3",
                ]
            )[0]
            == 0
        )
        run = wrapper_run()
        began = time.monotonic()
        process = deadline_backend(slow, run).build_exec_process(slow.name, {}, simple_agent(tag), timeout_seconds=2)
        took = time.monotonic() - began
        assert run.deadline is None and not isinstance(process, DeadlineProcess)
        assert 9.5 <= took <= 13, took
        not_used = [
            record.args
            for record in caplog.records
            if record.msg == "repair deadline wrapper not used project=%s intent=%s run=%s reason=%s"
        ]
        assert [args[-1] for args in not_used] == ["no_python3"]  # once per process
    finally:
        for box in boxes:
            box.close()


def test_kill_writes_the_stop_line_first(
    worker: Box, tag: str, deadline_state: None, repair_api: ApiSpy, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P3D7. A lost claim (a 409 heartbeat) on the wrapper path: the lease's kill() writes the stop line first, so the
    wrapper ends the agent's group, KILL after the grace in every case, and exits 124, with only the setsid child left
    and no helper exec needed (neither today's kill helper nor the fallback's TERM); the task releases with failed. A
    kill() passed straight on (P3M2) would end only timeout and the wrapper and leave the agent running."""
    from conftest import FakeClient, make_intent, make_project

    from cairn.dispatcher.protocol.client import ApiResult
    from cairn.dispatcher.repair import deadline
    from cairn.dispatcher.runtime.cancellation import TaskCancellation
    from cairn.dispatcher.tasks import explore as explore_task
    from cairn.dispatcher.workers.base import DriverResult

    helpers: list[str] = []
    real_helper = ManagedProcess._run_kill_helper

    def spy_helper(self: ManagedProcess, digest: str) -> Any:
        helpers.append("kill")
        return real_helper(self, digest)

    real_term = deadline._send_term

    def spy_term(*args: Any) -> bool:
        helpers.append("term")
        return real_term(*args)

    monkeypatch.setattr(ManagedProcess, "_run_kill_helper", spy_helper)
    monkeypatch.setattr(deadline, "_send_term", spy_term)

    class StandInDriver:
        def supports_conclude(self) -> bool:
            return True

        def prepare_session(self) -> None:
            return None

        def build_execute(self, worker_config: Any, prompt: str, session: Any) -> DriverResult:
            return DriverResult(stand_in(tag, leave=0.0), session=None)

        def extract_session(self, session: Any, stdout: str, stderr: str) -> Any:
            return session

    class LostClaim(FakeClient):
        def __init__(self, project: Any) -> None:
            super().__init__(project)
            self.beats = 0

        def heartbeat(self, *_args: Any) -> ApiResult:
            self.beats += 1
            return ApiResult(409, {"detail": "claim lost"})

    monkeypatch.setattr(explore_task, "get_driver", lambda *_args, **_kwargs: StandInDriver())
    run = wrapper_run(interval=2)  # the lease's first heartbeat, 409, comes 2 s into the run
    run.config.tasks.explore.timeout = 30
    backend = deadline_backend(worker, run)
    intent = make_intent("i001")
    client = LostClaim(make_project(intents=[intent]))
    began = time.monotonic()
    outcome = explore_task.run_explore_task(
        run.config, client, backend, client.project, "facts: []\n", intent, run.worker, TaskCancellation()
    )
    elapsed = time.monotonic() - began
    run.task_finished(outcome)
    assert outcome == "failed"
    assert client.released == [("proj_001", "i001", "w1")]
    assert run.result is not None and run.result.returncode == 124, run.result
    assert 2.0 <= elapsed <= 2 + 10.5, elapsed  # the stop line: read within 1 s, 5 s grace, Docker's end of stream
    time.sleep(SETTLE_SECONDS)
    assert worker.survivors(tag) == ["setsid"]
    assert helpers == []
    assert worker.root(["cat", f"/tmp/cairn-repair/{run.run_id}/deadline"])[1] == STOP_LINE
    worker.kill_tagged(tag)
