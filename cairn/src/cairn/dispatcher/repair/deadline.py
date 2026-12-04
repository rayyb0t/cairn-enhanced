"""The dispatcher's wrapper path (Phase 3 spec 9.3-9.11): a run that can be extended runs under the deadline wrapper.

choose_backend (spec 9.3) gives run_explore_task_with_repair Phase 2's ObservedBackend, unchanged, unless rules P1-P4
hold at the run's start: the dispatcher's opt-in and a settings snapshot that allows an extension within the opt-in's
cap (P1, repair/settings.py), a listed project (P2), a reviewed CLI (P3) and a reviewable budget (P4). Then it gives a
DeadlineBackend. Its first build_exec_process, the execute, tells the run about the original argv and budget, checks
P5-P8, writes the wrapper's files, and builds the agent's command under the deadline wrapper (repair/deadline_wrapper.py,
spec 9.4) with the run's ceiling as its timeout (spec 9.5); if one of P5-P8 fails, the build is forwarded exactly as
ObservedBackend forwards it, and the run is a forward-path run from then on. A rule that fails logs nothing without the
opt-in, and otherwise "repair deadline wrapper not used" once per reason per process, but for a snapshot that says
shadow mode or is over the cap, which logs nothing here (spec 9.3).

On the wrapper path:
- DeadlineWriter writes the wrapper's deadline file (spec 9.6): the first line before the build, then only higher
  versions with larger offsets up to the ceiling, and the terminal stop line, after which nothing is written.
- DeadlineProcess (spec 9.7, 9.8) waits for the execute on a helper thread, so that the task thread stops waiting at
  the granted deadline plus OVERRUN_AFTER_SECONDS (the overrun bound) with a timeout result and the output read so far.
  Locally it passes kill() and cancel() straight on. In container mode it ends a run through the terminal stop line
  first (the stop sequence), with a TERM to the exec root's group as the fallback, calls the final kill() or cancel()
  only once that TERM was sent, and never blocks the scheduler's main loop: cancel() returns at once.
- DeadlineRun holds the run's ceiling, seal margin and writer, gives the reporter its register and /end fields
  (spec 9.12), and runs the deadline thread (spec 9.9), which syncs the run's deadline every runtime.interval, writes a
  granted extension and seals the run at its seal margin.

A local dispatcher whose own SIGTERM is ignored keeps its runs on the forward path (reason setup_error): its runs'
wrappers would inherit the ignore, and a cancel passed on while the wrapper starts would be lost (deadline_wrapper.py's
docstring; build step 7, which amends spec 9.3's P6).

Nothing here raises into the task: every hook is guarded, as Phase 2's are, and a failure only keeps the deadline the run
has. No line holds a session id, a token, a key, a transcript's path, or a value of a server answer other than a version,
an offset, a slice or a status code.
"""

from __future__ import annotations

import contextlib
import logging
import os
import select
import shutil
import signal
import stat
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from dataclasses import replace
from typing import Any

from docker.errors import NotFound

from cairn.dispatcher.config import DispatchConfig
from cairn.dispatcher.repair import settings, transcripts
from cairn.dispatcher.repair.client import DeadlineAnswer, RepairRunsClient, SettingsSnapshot, SyncAnswer
from cairn.dispatcher.repair.explore import ObservedBackend, ObservedProcess, _argument, _quietly
from cairn.dispatcher.repair.session_ids import output_snapshot
from cairn.dispatcher.repair.shadow import ShadowRun
from cairn.dispatcher.runtime.backend import ExecutionBackend
from cairn.dispatcher.runtime.process import (
    EXEC_KILL_HELPER,
    EXEC_KILL_HELPER_ENV,
    EXEC_KILL_HELPER_NAME,
    EXEC_KILL_HELPER_READ_SECONDS,
    EXEC_KILL_STATUS_PREFIX,
    KILL_GROUP_SCRIPT,
    ProcessResult,
    _cmdline_sha256,
    _exec_argv,
)

LOG = logging.getLogger(__name__)

# Spec 9.5: the ceiling, the outer timeout a wrapper-path run is launched with: its budget, every slice it may get and
# this margin, so that the wrapper's own deadline, with its 5 s grace, always comes before the outer timer.
CEILING_MARGIN_SECONDS = 30
MAX_CEILING_SECONDS = 604800  # the largest ceiling the register accepts (spec 7.1)
# Spec 9.3 P4: only a run whose first window is reviewable, a budget of at least 300 s + 5 x the seal margin, can be
# extended. The 300 s is read where it is used, so that the cross tests can lower it with the server's (spec 17).
REVIEWABLE_FLOOR_SECONDS = 300
REVIEWABLE_MARGIN_FACTOR = 5
# The seal margin, max(10, runtime.interval + 5) (C13), which the register accepts from 10 to 300 s (spec 7.1).
MIN_SEAL_MARGIN_SECONDS = 10
SEAL_MARGIN_AFTER_INTERVAL_SECONDS = 5
MAX_SEAL_MARGIN_SECONDS = 300
REVIEWED_CLIS = frozenset({"claudecode", "codex", "pi"})  # spec 9.3 P3: the CLIs the server reviews

# Spec 9.6: the wrapper and its deadline file. In a container they are written below CONTAINER_FOLDER/<run_id>; locally
# the wrapper is this package's own file, run by its absolute path, and the file is in a private folder.
CONTAINER_FOLDER = "/tmp/cairn-repair"
WRAPPER_NAME = "deadline_wrapper.py"
DEADLINE_NAME = "deadline"
TEMPORARY_NAME = "deadline.tmp"
LOCAL_FOLDER_PREFIX = "cairn-repair-"
WRAPPER_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), WRAPPER_NAME)
SIGCONT_OPTION = "--sigcont"  # container mode only: GNU timeout's SIGCONT after each TERM (spec 9.4 W6, 9.5)
FIRST_VERSION = 1
STOP_VERSION = 1 << 62
STOP_LINE = f"{STOP_VERSION} 0 end\n"  # spec 9.4 W4: its format never changes
ENVIRON_PATH = "/proc/self/environ"  # W12: the wrapper reads its own; P6 checks that the dispatcher can read it

# Spec 9.7: the wait.
INNER_WAIT_EXTRA_SECONDS = 15  # the helper's one inner call: communicate(ceiling + 15)
OVERRUN_AFTER_SECONDS = 15  # the overrun bound: the granted deadline plus this, on the dispatcher's clock
WAIT_STEP_SECONDS = 1.0

# Spec 9.8: the stop sequence.
STOP_SECONDS = 10.0  # the stop line's write, retried while it raises, and the wait for the inner call, together
STOP_RETRY_SECONDS = 1.0
TERM_WAIT_SECONDS = 5.0  # after the fallback's TERM, the wait for the inner call before the final step
TERM_RETRY_PAUSE_SECONDS = 30.0  # after term_failed, cancel() tries the TERM again at most once per this
STOP_JOIN_SECONDS = 60.0  # a kill() that comes while a sequence runs waits for it at most this long
# The fallback's helper: today's kill helper (runtime/process.py), which sends TERM instead of KILL to the exec root's
# group, with the same identity checks. None if that script ever changes so that the replacement no longer applies: the
# fallback then never sends a signal (term_failed), rather than a KILL that would leave the agent with no deadline.
_KILL_LINE = 'kill -KILL "-$p"'
TERM_GROUP_SCRIPT = (
    KILL_GROUP_SCRIPT.replace(_KILL_LINE, 'kill -TERM "-$p"') if _KILL_LINE in KILL_GROUP_SCRIPT else None
)
TERM_SENT_VERDICT = "killed"  # the helper's verdict once its signal was sent

# Spec 9.10: the container's python3 check, one exec per container id, bounded to PYTHON3_CHECK_SECONDS.
PYTHON3_CHECK = (
    "python3",
    "-I",
    "-S",
    "-c",
    "import errno, os, resource, signal, stat, subprocess, sys, time; open('/proc/self/environ', 'rb').read(); "
    "sys.exit(0 if sys.version_info >= (3, 8) else 3)",
)
PYTHON3_CHECK_SECONDS = 10.0
EXEC_READ_CHUNK_BYTES = 65536
EXEC_READ_MAX_BYTES = 1024 * 1024

# Spec 9.3: why a run does not take the wrapper path.
NO_SNAPSHOT = settings.NO_SNAPSHOT
BAD_SNAPSHOT = settings.BAD_SNAPSHOT
NOT_LISTED = "not_listed"
NOT_REVIEWABLE = "not_reviewable"
BAD_BUILD = "bad_build"
NO_PYTHON3 = "no_python3"
WRITE_FAILED = "write_failed"
SETUP_ERROR = "setup_error"

# The stop sequence's states (spec 9.8).
_IDLE = "idle"  # no sequence yet
_RUNNING = "running"  # a sequence runs: a second request joins it
_ENDED = "ended"  # it called its final step
_TERM_FAILED = "term_failed"  # its TERM could not be sent: no final step; a later cancel() may try the TERM again
_RETRYING = "retrying"  # a later cancel()'s TERM attempt runs


def _monotonic() -> float:
    """The clock of every wait and bound here; tests replace it."""
    return time.monotonic()


def _docker_api() -> Any:
    """The repair module's own Docker client (repair/transcripts.py), for the python3 check and the TERM helper."""
    return transcripts.docker_api()


class _Process:
    """What is kept once per process: the reasons and lines already logged, and the python3 checks by container id."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.reasons_logged: set[str] = set()
        self.wait_inline_logged = False
        self.python3: dict[str, bool] = {}
        self.wrapper_source: str | None = None


_PROCESS = _Process()


# The path choice (spec 9.3) ----------------------------------------------------------------------------------------


def choose_backend(inner: ExecutionBackend, run: ShadowRun) -> ObservedBackend:
    """The run's pass-through: a DeadlineBackend if P1-P4 hold at the run's start, else Phase 2's ObservedBackend.

    No I/O. P1 comes first: without the opt-in it fails at once, whatever the snapshot says, and logs nothing.
    """
    snapshot, reason = settings.wrapper_snapshot()
    if snapshot is None:
        if reason is not None:
            _not_used(run, reason)
        return ObservedBackend(inner, run)
    reason = _reviewability(run.config, run.project_id, run.cli_type)
    if reason is not None:
        _not_used(run, reason)
        return ObservedBackend(inner, run)
    return DeadlineBackend(inner, run, snapshot)


def seal_margin(config: DispatchConfig) -> int:
    """The run's seal margin, max(10, runtime.interval + 5) seconds (C13)."""
    return max(MIN_SEAL_MARGIN_SECONDS, config.runtime.interval + SEAL_MARGIN_AFTER_INTERVAL_SECONDS)


def _reviewability(config: DispatchConfig, project_id: str, cli_type: str) -> str | None:
    """Rules P2-P4: None when the run could be extended, else the reason it cannot."""
    repair = config.repair
    if repair is not None and repair.projects is not None and project_id not in repair.projects:
        return NOT_LISTED
    if cli_type not in REVIEWED_CLIS:
        return NOT_REVIEWABLE
    margin = seal_margin(config)
    floor = REVIEWABLE_FLOOR_SECONDS + REVIEWABLE_MARGIN_FACTOR * margin
    if margin > MAX_SEAL_MARGIN_SECONDS or config.tasks.explore.timeout < floor:
        return NOT_REVIEWABLE
    return None


def _not_used(run: ShadowRun, reason: str) -> None:
    """The run takes the forward path: logged once per reason per process (spec 9.3)."""
    with _PROCESS.lock:
        first = reason not in _PROCESS.reasons_logged
        _PROCESS.reasons_logged.add(reason)
    if first:
        LOG.info(
            "repair deadline wrapper not used project=%s intent=%s run=%s reason=%s",
            run.project_id,
            run.intent_id,
            run.run_id,
            reason,
        )


# The build (spec 9.5, 9.6) -----------------------------------------------------------------------------------------


class DeadlineBackend(ObservedBackend):
    """The run's backend on the wrapper path: ObservedBackend, but for its first build_exec_process, the execute.

    That build tells the run about the original argv and budget (so that Claude Code's --session-id is found before
    the first "--"), checks P5-P8 while writing the wrapper's files, then calls the real backend once, keyword for
    keyword as it was called, with only the command and timeout_seconds changed, and returns a DeadlineProcess. If a
    rule fails, the build is forwarded exactly as ObservedBackend forwards it. The conclude's build is untouched (B2).
    """

    def __init__(self, inner: ExecutionBackend, run: ShadowRun, snapshot: SettingsSnapshot) -> None:
        super().__init__(inner, run)
        self._snapshot = snapshot
        self.deadline: DeadlineRun | None = None

    def build_exec_process(self, *args: Any, **kwargs: Any) -> Any:
        if self._builds != 0:
            return super().build_exec_process(*args, **kwargs)
        prepared = self._prepare(args, kwargs)
        if prepared is None:
            return super().build_exec_process(*args, **kwargs)
        deadline, wrapped_args, wrapped_kwargs = prepared
        self._builds += 1
        try:
            process = self._inner.build_exec_process(*wrapped_args, **wrapped_kwargs)
        except BaseException:
            deadline.writer.close()
            raise
        self.deadline = deadline
        self._run.deadline = deadline
        run = self._run
        LOG.info(
            "repair deadline wrapper used project=%s intent=%s worker=%s run=%s budget=%ss ceiling=%ss margin=%ss",
            run.project_id,
            run.intent_id,
            run.worker_name,
            run.run_id,
            deadline.budget,
            deadline.ceiling,
            deadline.seal_margin,
        )
        return DeadlineProcess(process, run, deadline)

    def _prepare(
        self, args: tuple[Any, ...], kwargs: dict[str, Any]
    ) -> tuple[DeadlineRun, tuple[Any, ...], dict[str, Any]] | None:
        """P5-P8 with the wrapper's files written, and the arguments of the real build; None for the forward path."""
        run = self._run
        try:
            container_name = _argument(args, kwargs, 0, "container_name")
            command = _argument(args, kwargs, 2, "command")
            budget = _argument(args, kwargs, 3, "timeout_seconds")
            noted = run.note_execute(container_name, command, budget)  # the original argv and budget, as Phase 2's
            ceiling = _ceiling(budget, self._snapshot) if noted else None
            if (
                ceiling is None
                or not isinstance(container_name, str)
                or not all(isinstance(argument, str) for argument in command)
            ):
                _not_used(run, BAD_BUILD)  # P5
                return None
            margin = seal_margin(run.config)
            if run.execution == "local":
                deadline = self._prepare_local(container_name, budget, ceiling, margin)
                wrapper = [sys.executable, "-I", "-S", WRAPPER_PATH]
            else:
                deadline = self._prepare_container(container_name, budget, ceiling, margin)
                folder = f"{CONTAINER_FOLDER}/{run.run_id}"
                wrapper = ["python3", "-I", "-S", f"{folder}/{WRAPPER_NAME}", SIGCONT_OPTION]
            if deadline is None:
                return None
            argv = [*wrapper, deadline.path, str(budget), "--", *command]
            return deadline, *_with_command(args, kwargs, argv, ceiling)
        except Exception:
            _not_used(run, SETUP_ERROR)  # P8
            return None

    def _prepare_container(self, container_name: str, budget: int, ceiling: int, margin: int) -> DeadlineRun | None:
        """P6 (the container's python3) and P7 (the wrapper, then the first line, through the real backend)."""
        run = self._run
        if not _python3_ready(container_name):
            _not_used(run, NO_PYTHON3)
            return None
        folder = f"{CONTAINER_FOLDER}/{run.run_id}"
        path = f"{folder}/{DEADLINE_NAME}"
        source = _wrapper_source()
        inner = self._inner

        def write_line(line: str) -> None:
            inner.write_text_file(container_name, path, line)

        deadline = DeadlineRun(
            run,
            container=True,
            container_name=container_name,
            path=path,
            budget=budget,
            ceiling=ceiling,
            seal_margin=margin,
            writer=DeadlineWriter(write_line, budget=budget, ceiling=ceiling),
        )
        try:
            inner.write_text_file(container_name, f"{folder}/{WRAPPER_NAME}", source)
        except Exception as exc:
            deadline.write_failed("wrapper", exc)
            _not_used(run, WRITE_FAILED)
            return None
        try:
            deadline.writer.write_first()
        except Exception as exc:
            deadline.write_failed("first_line", exc)
            _not_used(run, WRITE_FAILED)
            return None
        return deadline

    def _prepare_local(self, container_name: str, budget: int, ceiling: int, margin: int) -> DeadlineRun | None:
        """P6 (the wrapper file, the interpreter, /proc/self/environ, TERM not ignored) and P7 (the private folder)."""
        run = self._run
        if not _local_ready():
            _not_used(run, SETUP_ERROR)
            return None
        folder: _LocalFolder | None = None
        try:
            folder = _LocalFolder()
            writer = DeadlineWriter(folder.write_line, budget=budget, ceiling=ceiling, close=folder.remove)
            writer.write_first()
        except Exception as exc:
            if folder is not None:
                folder.remove()
            DeadlineRun.log_write_failed(run, "first_line", exc)  # once: a run is prepared once
            _not_used(run, WRITE_FAILED)
            return None
        return DeadlineRun(
            run,
            container=False,
            container_name=container_name,
            path=os.path.join(folder.path, DEADLINE_NAME),
            budget=budget,
            ceiling=ceiling,
            seal_margin=margin,
            writer=writer,
        )


def _ceiling(budget: int, snapshot: SettingsSnapshot) -> int | None:
    """budget + max_extensions_per_run x slice + max_detached_seconds + 30 (spec 9.5), or None above the register's
    largest ceiling, which would refuse the run."""
    ceiling = (
        budget
        + snapshot.max_extensions_per_run * snapshot.slice_seconds
        + snapshot.max_detached_seconds
        + CEILING_MARGIN_SECONDS
    )
    return ceiling if ceiling <= MAX_CEILING_SECONDS else None


def _with_command(
    args: tuple[Any, ...], kwargs: dict[str, Any], command: list[str], timeout_seconds: int
) -> tuple[tuple[Any, ...], dict[str, Any]]:
    """The build's arguments as passed, with only the command and timeout_seconds changed (spec 9.5)."""
    positional = list(args)
    named = dict(kwargs)
    if "command" in named:
        named["command"] = command
    else:
        positional[2] = command
    if "timeout_seconds" in named:
        named["timeout_seconds"] = timeout_seconds
    else:
        positional[3] = timeout_seconds
    return tuple(positional), named


def _wrapper_source() -> str:
    """The wrapper script's text, read once per process, for the container's copy."""
    with _PROCESS.lock:
        source = _PROCESS.wrapper_source
    if source is None:
        with open(WRAPPER_PATH, encoding="utf-8") as handle:
            source = handle.read()
        with _PROCESS.lock:
            _PROCESS.wrapper_source = source
    return source


def _local_ready() -> bool:
    """P6 locally: the wrapper is a regular file, sys.executable a non-empty absolute path, /proc/self/environ readable.

    And the dispatcher's own SIGTERM is not ignored: a wrapper inherits that ignore, and the TERM of a cancel passed on
    as soon as LocalProcess.start() returns, before the wrapper catches TERM, would be lost (build step 7).
    """
    try:
        if not stat.S_ISREG(os.stat(WRAPPER_PATH).st_mode):
            return False
        executable = sys.executable
        if not isinstance(executable, str) or not executable or not os.path.isabs(executable):
            return False
        with open(ENVIRON_PATH, "rb") as environ:
            environ.read()
        return signal.getsignal(signal.SIGTERM) is not signal.SIG_IGN
    except Exception:
        return False


class _LocalFolder:
    """A local run's private folder (spec 9.6): made by mkdtemp (0700) and written through its descriptor only."""

    def __init__(self) -> None:
        self.path = tempfile.mkdtemp(prefix=LOCAL_FOLDER_PREFIX)
        try:
            self.fd = os.open(self.path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
        except BaseException:
            shutil.rmtree(self.path, ignore_errors=True)
            raise

    def write_line(self, line: str) -> None:
        """The line, written to TEMPORARY_NAME (O_CREAT | O_EXCL | O_NOFOLLOW) and moved over the deadline file."""
        data = line.encode("ascii")
        fd = os.open(
            TEMPORARY_NAME,
            os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW | os.O_CLOEXEC,
            0o600,
            dir_fd=self.fd,
        )
        try:
            try:
                view = memoryview(data)
                while view:
                    view = view[os.write(fd, view) :]
            finally:
                os.close(fd)
            os.replace(TEMPORARY_NAME, DEADLINE_NAME, src_dir_fd=self.fd, dst_dir_fd=self.fd)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(TEMPORARY_NAME, dir_fd=self.fd)
            raise

    def remove(self) -> None:
        """Remove the folder (shutil.rmtree follows no symlink); nothing is written to it afterwards."""
        with contextlib.suppress(OSError):
            os.close(self.fd)
        shutil.rmtree(self.path, ignore_errors=True)


# The deadline file's writer (spec 9.6) -----------------------------------------------------------------------------

WRITTEN = "written"
ALREADY_WRITTEN = "already_written"
CLOSED = "closed"


class DeadlineWriter:
    """One run's deadline file, with one lock held across each write (spec 9.6, D1-D4).

    version and offset are the last line written: the applied version and the granted offset, which only a successful
    extension raises (D4). From the first write_stop() on no extension is written, and once the stop line has been
    written nothing is (D1). close() ends every write, and removes a local run's folder, once the execute has ended.
    """

    def __init__(
        self,
        write_line: Callable[[str], None],
        *,
        budget: int,
        ceiling: int,
        close: Callable[[], None] | None = None,
    ) -> None:
        self._lock = threading.Lock()
        self._write_line = write_line
        self._close = close
        self.version = FIRST_VERSION
        self.offset = budget
        self.ceiling = ceiling
        self._stopping = False
        self._stopped = False
        self._closed = False

    @property
    def stopped(self) -> bool:
        return self._stopped

    def write_first(self) -> None:
        """The first line, `1 <budget> end`, before the build: what the wrapper's command line already says."""
        with self._lock:
            self._write_line(f"{FIRST_VERSION} {self.offset} end\n")

    def write_stop(self) -> str:
        """D1: the terminal stop line. WRITTEN now, ALREADY_WRITTEN before, CLOSED once the execute has ended; a write
        that fails raises, and the stop sequence retries it."""
        with self._lock:
            self._stopping = True
            if self._stopped:
                return ALREADY_WRITTEN
            if self._closed:
                return CLOSED
            self._write_line(STOP_LINE)
            self._stopped = True
            return WRITTEN

    def write_extension(self, version: int, offset: int) -> bool:
        """D2, D3: a higher version and a larger offset within the ceiling; True once written. A failed write raises
        and leaves the version and the offset as they were (D4)."""
        with self._lock:
            if self._stopping or self._closed:
                return False
            if version <= self.version or not self.offset < offset <= self.ceiling:
                return False
            self._write_line(f"{version} {offset} end\n")
            self.version, self.offset = version, offset
            return True

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            if self._close is not None:
                self._close()


# The run's deadline: register and /end fields, and the deadline thread (spec 9.9, 9.12) ----------------------------


class DeadlineRun:
    """One wrapper-path run's deadline, shared by its backend, its process, its reporter thread and its deadline thread.

    started is the dispatcher's record of the execute's start (set when start() returns), from which the granted
    deadline, started + the granted offset, is counted.
    """

    def __init__(
        self,
        run: ShadowRun,
        *,
        container: bool,
        container_name: str,
        path: str,
        budget: int,
        ceiling: int,
        seal_margin: int,
        writer: DeadlineWriter,
    ) -> None:
        self.run = run
        self.container = container
        self.container_name = container_name
        self.path = path
        self.budget = budget
        self.ceiling = ceiling
        self.seal_margin = seal_margin
        self.writer = writer
        self.started: float | None = None
        self.overrun = False
        self.thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._logged: set[str] = set()
        self._sealed_version: int | None = None  # sealed, or given up, at this version
        self._seal_not_before = 0.0

    # The reporter's fields (spec 9.12).

    def register_fields(self) -> dict[str, Any]:
        return {"ceiling_seconds": self.ceiling, "seal_margin_seconds": self.seal_margin}

    def end_fields(self) -> dict[str, Any]:
        fields: dict[str, Any] = {"applied_version": self.writer.version}
        if self.overrun:
            fields["deadline_overrun"] = True
        return fields

    def granted_deadline(self) -> float | None:
        started = self.started
        return None if started is None else started + self.writer.offset

    # Lines logged once per run (spec 9.13).

    def _first(self, key: str) -> bool:
        with self._lock:
            if key in self._logged:
                return False
            self._logged.add(key)
            return True

    def sync_failed(self, status: object) -> None:
        if self._first("sync_failed"):
            LOG.warning(
                "repair deadline sync failed project=%s intent=%s run=%s status=%s",
                self.run.project_id,
                self.run.intent_id,
                self.run.run_id,
                status,
            )

    def write_failed(self, kind: str, exc: BaseException) -> None:
        if self._first(f"write_failed:{kind}"):
            DeadlineRun.log_write_failed(self.run, kind, exc)

    @staticmethod
    def log_write_failed(run: ShadowRun, kind: str, exc: BaseException) -> None:
        LOG.warning(
            "repair deadline write failed project=%s intent=%s run=%s kind=%s error=%s",
            run.project_id,
            run.intent_id,
            run.run_id,
            kind,
            type(exc).__name__,
        )

    def stop_fallback(self, cause: str) -> None:
        if self._first(f"stop_fallback:{cause}"):
            LOG.warning(
                "repair deadline stop fallback project=%s intent=%s run=%s cause=%s",
                self.run.project_id,
                self.run.intent_id,
                self.run.run_id,
                cause,
            )

    # The deadline thread (spec 9.9).

    def start_sync(self, token: str) -> None:
        """Start the deadline thread, once the register got its 2xx; a thread that cannot start means no syncs and no
        seals, logged once (status=no_thread), and the run keeps the deadline it has."""
        run = self.run
        thread = threading.Thread(
            target=self._sync_quietly,
            args=(token,),
            name=f"repair-deadline-{run.project_id}-{run.intent_id}",
            daemon=True,
        )
        try:
            thread.start()
        except Exception:
            self.sync_failed("no_thread")
            return
        self.thread = thread

    def _sync_quietly(self, token: str) -> None:
        try:
            self._sync(token)
        except Exception:
            return  # the run keeps the deadline it has

    def _sync(self, token: str) -> None:
        """Until the execute ends: a sync every runtime.interval, and the seal once the time left reaches the margin."""
        run = self.run
        interval = float(run.config.runtime.interval)
        client = RepairRunsClient(run.config.server, token)
        try:
            next_sync = _monotonic() + interval
            while True:
                seal_at = self._seal_at()
                wake = next_sync if seal_at is None else min(next_sync, seal_at)
                if run.ended.wait(max(0.0, wake - _monotonic())):
                    return
                now = _monotonic()
                if now >= next_sync:
                    next_sync = now + interval
                    if not self._synced(client.sync(run.run_id, self.writer.version)):
                        return
                seal_at = self._seal_at()
                due = seal_at is not None and _monotonic() >= seal_at and not run.ended.is_set()
                if due and not self._sealed(client.seal(run.run_id, self.writer.version), interval):
                    return
        finally:
            client.close()

    def _seal_at(self) -> float | None:
        """When the run is due for its seal at its applied version: its granted deadline minus the seal margin."""
        granted = self.granted_deadline()
        if granted is None or self._sealed_version == self.writer.version:
            return None
        return max(granted - self.seal_margin, self._seal_not_before)

    def _synced(self, answer: DeadlineAnswer) -> bool:
        """A sync's answer; False when the run's syncs and seals stop (not_configured)."""
        if answer.ok and answer.sync is not None:
            self._take(answer.sync)
            return True
        self.sync_failed(answer.status)
        return answer.kind != "not_configured"

    def _sealed(self, answer: DeadlineAnswer, interval: float) -> bool:
        """A seal's answer; False when the run's syncs and seals stop (not_configured)."""
        version = self.writer.version
        if answer.ok:
            self._sealed_version = version
            LOG.info(
                "repair deadline sealed project=%s intent=%s run=%s version=%s",
                self.run.project_id,
                self.run.intent_id,
                self.run.run_id,
                version,
            )
            return True
        if answer.status == 409 and answer.code == "stale_version" and answer.sync is not None:
            self._take(answer.sync)  # the newer deadline, then the seal at its margin
            self._seal_not_before = _monotonic() + interval
            return True
        if answer.status == 409 and answer.code == "too_early":
            self._seal_not_before = _monotonic() + interval
            return True
        self.sync_failed(answer.status)
        if answer.kind == "not_configured":
            return False
        self._sealed_version = version  # nothing more at this version: a lost seal changes nothing (spec 7.4)
        return True

    def _take(self, sync: SyncAnswer) -> None:
        """A newer version of a running or sealed run is written as its offset, deadline_at - started_at, unless the
        dispatcher's own granted deadline has passed; ended, or not newer, changes nothing."""
        if sync.state not in ("running", "sealed") or sync.version <= self.writer.version:
            return
        granted = self.granted_deadline()
        if granted is None or _monotonic() >= granted:
            return
        offset = sync.offset_seconds
        try:
            written = self.writer.write_extension(sync.version, offset)
        except Exception as exc:
            self.write_failed("extension", exc)
            return
        if written:
            LOG.info(
                "repair deadline extended project=%s intent=%s run=%s version=%s offset=%ss",
                self.run.project_id,
                self.run.intent_id,
                self.run.run_id,
                sync.version,
                offset,
            )


# The process (spec 9.7, 9.8) ---------------------------------------------------------------------------------------


class DeadlineProcess(ObservedProcess):
    """The wrapper-path execute: ObservedProcess, with the wait of spec 9.7 and the kill() and cancel() of spec 9.8."""

    def __init__(self, inner: Any, run: ShadowRun, deadline: DeadlineRun) -> None:
        super().__init__(inner, run)
        self._deadline = deadline
        self._lock = threading.Lock()
        self._cancel_reason: str | None = None
        self._done = threading.Event()  # the helper's inner communicate has returned or raised
        self._inner_result: Any = None
        self._inner_error: BaseException | None = None
        self._stop_state = _IDLE
        self._stop_ended = threading.Event()
        self._term_failed_at = 0.0

    def start(self) -> None:
        try:
            result = self._inner.start()
        except BaseException:
            self._deadline.writer.close()  # a local run's folder is removed at once
            raise
        self._deadline.started = _monotonic()
        _quietly(self._run, "execute_started", self._run.execute_started, self._inner)
        return result

    # The wait (spec 9.7).

    def communicate(self, timeout: float | None) -> ProcessResult:
        """The execute's result. timeout is ignored, as LocalProcess ignores it: the helper thread makes the one inner
        call, communicate(ceiling + 15), and the task thread stops waiting at the overrun bound."""
        helper = threading.Thread(target=self._wait_inner, name=f"repair-wait-{self._run.run_id}", daemon=True)
        try:
            helper.start()
        except RuntimeError:
            return self._communicate_inline()
        while not self._done.wait(self._step()):
            if self._overrun_due():
                return self._overrun()
        error = self._inner_error
        if error is not None:
            raise error
        return self._finish(self._inner_result)

    def _wait_inner(self) -> None:
        try:
            self._inner_result = self._inner.communicate(self._deadline.ceiling + INNER_WAIT_EXTRA_SECONDS)
        except BaseException as exc:
            self._inner_error = exc
        finally:
            self._deadline.writer.close()  # the execute has ended: a local run's folder is removed
            self._done.set()

    def _communicate_inline(self) -> ProcessResult:
        """The helper thread could not start: the task thread makes the inner call itself (spec 9.7 point 1). The
        wrapper still ends the run at its granted deadline, and the outer timeout at the ceiling; only the overrun
        bound is lost."""
        with _PROCESS.lock:
            first = not _PROCESS.wait_inline_logged
            _PROCESS.wait_inline_logged = True
        if first:
            LOG.warning(
                "repair deadline wait inline project=%s intent=%s run=%s",
                self._run.project_id,
                self._run.intent_id,
                self._run.run_id,
            )
        try:
            result = self._inner.communicate(self._deadline.ceiling + INNER_WAIT_EXTRA_SECONDS)
        finally:
            self._deadline.writer.close()
            self._done.set()
        return self._finish(result)

    def _step(self) -> float:
        """Up to the overrun bound, at most WAIT_STEP_SECONDS; past it (a local wrapper that has exited), a whole step."""
        bound = self._bound()
        remaining = WAIT_STEP_SECONDS if bound is None else bound - _monotonic()
        return WAIT_STEP_SECONDS if remaining <= 0 else min(WAIT_STEP_SECONDS, remaining)

    def _bound(self) -> float | None:
        granted = self._deadline.granted_deadline()
        return None if granted is None else granted + OVERRUN_AFTER_SECONDS

    def _overrun_due(self) -> bool:
        """At the granted deadline + 15 s: an overrun, unless (locally) the wrapper has exited and LocalProcess is only
        joining its readers, at most 10 s more (spec 9.7 point 3)."""
        bound = self._bound()
        if bound is None or _monotonic() < bound:
            return False
        if not self._deadline.container:
            poll = getattr(getattr(self._inner, "_process", None), "poll", None)
            if callable(poll) and poll() is not None:
                return False
        return True

    def _overrun(self) -> ProcessResult:
        """A timeout result with the output read so far, deadline_overrun for /end, and the stop sequence on a thread of
        its own with inner.kill() as its final step; the real result, if one comes, is dropped."""
        deadline = self._deadline
        stdout = "".join(output_snapshot(self._inner, "stdout") or [])
        stderr = "".join(output_snapshot(self._inner, "stderr") or [])
        deadline.overrun = True
        started = deadline.started
        LOG.warning(
            "repair deadline overrun project=%s intent=%s run=%s waited_s=%s",
            self._run.project_id,
            self._run.intent_id,
            self._run.run_id,
            "-" if started is None else round(_monotonic() - started, 1),
        )
        self._start_stop("overrun", self._inner.kill)
        return self._finish(ProcessResult(returncode=124, stdout=stdout, stderr=stderr, timed_out=True))

    def _finish(self, result: Any) -> Any:
        """The result returned to the task: with cancelled and the reason when this process's cancel() came first
        (spec 9.7 point 6), and given to the run once (point 7)."""
        with self._lock:
            reason = self._cancel_reason
        if reason is not None and isinstance(result, ProcessResult):
            result = replace(result, cancelled=True, cancel_reason=reason)
        _quietly(self._run, "execute_finished", self._run.execute_finished, result)
        return result

    # kill() and cancel() (spec 9.8).

    def kill(self) -> None:
        """Local: passed straight on. Container: the stop sequence on the calling thread (the lease's own); a kill()
        that comes while a sequence runs joins it, and one that comes after a sequence starts nothing."""
        if not self._deadline.container:
            return self._inner.kill()
        with self._lock:
            state = self._stop_state
            if state == _IDLE:
                self._stop_state = _RUNNING
        if state == _IDLE:
            self._stop("kill", self._inner.kill)
        elif state == _RUNNING:
            self._stop_ended.wait(STOP_JOIN_SECONDS)
        return None

    def cancel(self, reason: str) -> None:
        """Local: the reason recorded and passed on. Container: the reason recorded and the stop sequence started on a
        new thread; returns at once (the scheduler's main loop calls it). After a sequence that ended in term_failed,
        the first call TERM_RETRY_PAUSE_SECONDS or more after the last TERM attempt ended tries the TERM again, on a
        new stop thread, while the execute still runs."""
        with self._lock:
            if self._cancel_reason is None:
                self._cancel_reason = reason
            first_reason = self._cancel_reason
        if not self._deadline.container:
            return self._inner.cancel(reason)
        with self._lock:
            state = self._stop_state
            start = state == _IDLE
            retry = (
                state == _TERM_FAILED
                and not self._done.is_set()
                and _monotonic() - self._term_failed_at >= TERM_RETRY_PAUSE_SECONDS
            )
            if start:
                self._stop_state = _RUNNING
            elif retry:
                self._stop_state = _RETRYING
        if start:
            self._start_stop("cancel", lambda: self._inner.cancel(first_reason), started=True)
        elif retry and not self._start_thread(self._retry_term):
            with self._lock:
                self._stop_state = _TERM_FAILED  # no attempt was made: the next call may try
        return None

    def _start_stop(self, cause: str, final: Callable[[], Any], *, started: bool = False) -> None:
        """The stop sequence on a stop thread of its own, unless one has run or runs (started: the caller has already
        claimed it). If the thread cannot start, the stop line is written inline, one attempt, and the final step is
        not called: alone it would end GNU timeout and the wrapper before the line is read and leave the agent with no
        deadline. The next cancel() starts the thread again, which carries on from the line already written."""
        if not started:
            with self._lock:
                if self._stop_state != _IDLE:
                    return
                self._stop_state = _RUNNING
        if self._start_thread(lambda: self._stop(cause, final)):
            return
        with self._lock:
            self._stop_state = _IDLE
        self._try_stop_line(cause)

    def _start_thread(self, target: Callable[[], None]) -> bool:
        def body() -> None:
            try:
                target()
            except Exception:
                return  # nothing more can be done here; the wrapper still ends the run at its deadline

        thread = threading.Thread(target=body, name=f"repair-stop-{self._run.run_id}", daemon=True)
        try:
            thread.start()
        except RuntimeError:
            return False
        return True

    def _stop(self, cause: str, final: Callable[[], Any]) -> None:
        """The stop sequence (spec 9.8): the stop line, retried once a second while its write raises; up to
        STOP_SECONDS for the inner call; in container mode, if it has not returned, the fallback's TERM to the exec
        root's group and up to TERM_WAIT_SECONDS more; then the final step, unless that TERM could not be sent."""
        sent = True
        try:
            written = self._stop_line_within(cause)
            if self._deadline.container and not self._done.is_set():
                self._deadline.stop_fallback("not_read" if written else "write_failed")
                sent = self._term()
                if not sent:
                    self._deadline.stop_fallback("term_failed")
                    return
                self._done.wait(TERM_WAIT_SECONDS)
            final()
        finally:
            with self._lock:
                if sent:
                    self._stop_state = _ENDED
                else:
                    self._stop_state = _TERM_FAILED
                    self._term_failed_at = _monotonic()
            self._stop_ended.set()

    def _stop_line_within(self, cause: str) -> bool:
        """The stop line, retried once a second while its write raises, then the wait for the inner call: STOP_SECONDS
        in all. True if the line is written."""
        end = _monotonic() + STOP_SECONDS
        written = False
        while not self._done.is_set():
            outcome = self._try_stop_line(cause)
            if outcome in (WRITTEN, ALREADY_WRITTEN):
                written = True
                break
            if outcome == CLOSED:
                break
            remaining = end - _monotonic()
            if remaining <= 0:
                break
            self._done.wait(min(STOP_RETRY_SECONDS, remaining))
        self._done.wait(max(0.0, end - _monotonic()))
        return written

    def _try_stop_line(self, cause: str) -> str | None:
        """One attempt at the stop line: its outcome, or None when the write raised (logged once per run)."""
        try:
            outcome = self._deadline.writer.write_stop()
        except Exception as exc:
            self._deadline.write_failed("stop", exc)
            return None
        if outcome == WRITTEN:
            LOG.info(
                "repair deadline stop written project=%s intent=%s run=%s cause=%s",
                self._run.project_id,
                self._run.intent_id,
                self._run.run_id,
                cause,
            )
        return outcome

    def _retry_term(self) -> None:
        """After term_failed: one more TERM attempt; once it is sent, up to TERM_WAIT_SECONDS for the inner call, then
        inner.cancel(reason). No line: the run's term_failed line is logged once."""
        sent = False
        try:
            sent = self._term()
            if sent:
                self._done.wait(TERM_WAIT_SECONDS)
                with self._lock:
                    reason = self._cancel_reason
                self._inner.cancel(reason if reason is not None else "cancelled")
        finally:
            with self._lock:
                if sent:
                    self._stop_state = _ENDED
                else:
                    self._stop_state = _TERM_FAILED
                    self._term_failed_at = _monotonic()

    def _term(self) -> bool:
        """The fallback's TERM to the exec root's group; True only if the helper reports that it sent it."""
        command = getattr(self._inner, "command", None)
        if not isinstance(command, list) or not all(isinstance(argument, str) for argument in command):
            return False
        try:
            return _send_term(self._deadline.container_name, command, getattr(self._inner, "_exec_id", None))
        except Exception:
            return False


# Docker: the python3 check (spec 9.10) and the TERM helper (spec 9.8) ----------------------------------------------


def _python3_ready(container_name: str) -> bool:
    """P6 in a container: the python3 check, made once per container id (a container made again under the same name
    is checked again). A failed or slow check, or a container that cannot be inspected, means the forward path."""
    try:
        api = _docker_api()
        container_id = api.inspect_container(container_name)["Id"]
    except Exception:
        return False
    if not isinstance(container_id, str):
        return False
    with _PROCESS.lock:
        known = _PROCESS.python3.get(container_id)
    if known is not None:
        return known
    ready = _python3_check(api, container_id)
    with _PROCESS.lock:
        _PROCESS.python3[container_id] = ready
    return ready


def _python3_check(api: Any, container_id: str) -> bool:
    """One exec of PYTHON3_CHECK in the container, its output read with a bound and its exit code inspected: True only
    for exit 0 within PYTHON3_CHECK_SECONDS."""
    end = _monotonic() + PYTHON3_CHECK_SECONDS
    try:
        exec_id = api.exec_create(container_id, list(PYTHON3_CHECK), stdout=True, stderr=True, stdin=False, tty=False)[
            "Id"
        ]
        sock = api.exec_start(exec_id, socket=True)
    except Exception:
        return False
    try:
        output = _exec_output(sock, end, first_line=False)
    except Exception:
        output = None
    finally:
        transcripts._close_socket(sock)
    if output is None:
        return False
    try:
        while True:
            code = api.exec_inspect(exec_id).get("ExitCode")
            if code is not None:
                return code == 0
            if _monotonic() >= end:
                return False
            time.sleep(0.05)
    except Exception:
        return False


def _send_term(container_name: str, command: list[str], own_exec_id: str | None) -> bool:
    """The stop sequence's fallback (spec 9.8): today's kill attempt with TERM for KILL. The twin check (no other
    running exec has this command line), then one helper exec running TERM_GROUP_SCRIPT, bounded by
    `timeout -k 1s 3s`, whose first line is read for at most EXEC_KILL_HELPER_READ_SECONDS. True only if it reports
    that the signal was sent to the group of exactly one parent-0 process with the exec's command line."""
    if TERM_GROUP_SCRIPT is None:
        return False
    api = _docker_api()
    digest = _cmdline_sha256(command)
    info = api.inspect_container(container_name)
    for exec_id in info.get("ExecIDs") or []:
        if exec_id == own_exec_id:
            continue
        try:
            details = api.exec_inspect(exec_id)
        except NotFound:
            continue
        if details.get("Running") and _exec_argv(details) in (None, command):
            return False
    helper = api.exec_create(
        info["Id"],
        [*EXEC_KILL_HELPER, TERM_GROUP_SCRIPT, EXEC_KILL_HELPER_NAME, digest],
        stdout=True,
        stderr=True,
        stdin=False,
        tty=False,
        environment=dict(EXEC_KILL_HELPER_ENV),
    )
    sock = api.exec_start(helper["Id"], socket=True)
    try:
        output = _exec_output(sock, _monotonic() + EXEC_KILL_HELPER_READ_SECONDS, first_line=True)
    finally:
        transcripts._close_socket(sock)
    if output is None:
        return False
    for line in output[0].decode("utf-8", "replace").splitlines():
        if line.startswith(EXEC_KILL_STATUS_PREFIX):
            return line[len(EXEC_KILL_STATUS_PREFIX) :].strip().split(" ", 1)[0] == TERM_SENT_VERDICT
    return False


def _exec_output(sock: Any, until: float, *, first_line: bool) -> tuple[bytes, bytes] | None:
    """The stdout and stderr of an exec's multiplexed stream, read with poll() and a timeout until it ends or, with
    first_line, until either holds a line; None if `until` or EXEC_READ_MAX_BYTES came first (as repair/transcripts.py
    reads its find execs, never with docker-py's own read, whose poll() has no timeout)."""
    raw = getattr(sock, "_sock", sock)
    poller = select.poll()
    poller.register(sock, select.POLLIN | select.POLLPRI | select.POLLHUP | select.POLLERR)
    received = bytearray()
    streams = (bytearray(), bytearray())
    position = 0
    while True:
        while position + 8 <= len(received):
            kind, length = received[position], int.from_bytes(received[position + 4 : position + 8], "big")
            if position + 8 + length > len(received):
                break
            if kind in (1, 2):
                streams[kind - 1].extend(received[position + 8 : position + 8 + length])
            position += 8 + length
        if first_line and (b"\n" in streams[0] or b"\n" in streams[1]):
            break
        remaining = until - _monotonic()
        if remaining <= 0:
            return None
        pending = getattr(raw, "pending", None)
        if not (callable(pending) and pending()) and not poller.poll(max(1, int(remaining * 1000))):
            return None
        wanted = min(EXEC_READ_CHUNK_BYTES, EXEC_READ_MAX_BYTES - len(received))
        chunk = sock.recv(wanted) if hasattr(sock, "recv") else sock.read(wanted)
        if chunk is None:
            continue
        if not chunk:
            break
        received += chunk
        if len(received) >= EXEC_READ_MAX_BYTES:
            return None
    return bytes(streams[0]), bytes(streams[1])
