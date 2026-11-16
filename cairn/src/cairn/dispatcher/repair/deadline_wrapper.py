"""The deadline wrapper of a wrapper-path execute (Phase 3 spec 9.4, rules W1-W13).

    <python> -I -S <absolute path of this file> [--sigcont] <deadline file> <budget seconds> -- <agent argv...>

In a container the dispatcher writes this file into the run's container and runs it with --sigcont under
`timeout -k 5s <ceiling>s`; locally it runs it by path with the dispatcher's own interpreter, without --sigcont, under
LocalProcess (spec 9.5). The agent's deadline is the wrapper's own start plus the budget (W2), until a line of the
deadline file moves it (W3) or the terminal stop line ends the run (W4). At a deadline the wrapper ends the agent as
today's `timeout -k 5s` does in a container and as LocalProcess does locally, and exits 124 (W6), so every ending still
takes today's timeout, completion or lost-claim path.

Two rules complete W8 and W11, so that a run is ended and started as today. First, TERM inherited as ignored or as
blocked, which the agent keeps, is caught and unblocked by the wrapper once the agent has started, because LocalProcess
follows its TERM with a KILL that would reach only the wrapper and leave the agent with no deadline. Only from then on:
a TERM that comes earlier while TERM is blocked waits in the mask and reaches the handler then, but one that comes
earlier while TERM is ignored and not blocked is discarded by the kernel, and nothing in this file can see that it came.
run_worker_process's cancel at attach, which passes on a cancellation recorded while the run was being set up (local
mode checks none before the execute), is sent as soon as LocalProcess.start() returns, while the interpreter is still
starting, so with TERM ignored it is lost. A local dispatcher whose own TERM is ignored must therefore keep its runs on
the forward path (build step 7, spec 9.3 P6). Second, with --sigcont, a file the kernel cannot execute as it is
(ENOEXEC: no #! line) is run as `/bin/sh <file> <args>`, as GNU timeout's execvp runs it today.

This file runs under the worker image's python3: Python 3.8 syntax, only the standard library modules imported below,
no behaviour that the environment can change, and nothing written to stdout or stderr, which are the agent's (W10). The
deadline reader is a parameter of main() only for tests that import the module (P3W11); run as a script, it is
read_deadline.
"""

import errno
import os
import resource
import signal
import stat
import subprocess
import sys
import time

EXIT_DEADLINE = 124
EXIT_BAD_COMMAND_LINE = 125  # only the dispatcher's argv builder writes the command line (spec 9.5, P3D2)
EXIT_CANNOT_RUN = 126  # as GNU timeout: the command was found but could not be run
EXIT_NOT_FOUND = 127

SIGCONT_OPTION = "--sigcont"  # container mode: SIGCONT after each TERM (W6), W7's container rule, W11's /bin/sh
READ_INTERVAL_SECONDS = 1.0  # W5: the file is read at the start and then every second
WAIT_SLICE_SECONDS = 0.25  # W7: an outside signal is noticed within this
GRACE_SECONDS = 5.0  # W6: today's `timeout -k 5s` and LocalProcess's 5 s TERM grace
OUTSIDE_GRACE_SECONDS = 3.0  # W7: ends before the signal's sender sends KILL to the wrapper, 5 s after its signal
OUTSIDE_IN_GRACE_SECONDS = 4.0  # W7 without --sigcont: an outside signal ends W6's grace no later than this after it
REAP_SECONDS = 1.0
STOP_VERSION = 1 << 62  # W4: the terminal stop line is "4611686018427387904 0 end"
MAX_LINE_BYTES = 64  # W3
MAX_OFFSET = 10_000_000  # W3
MAX_NUMBER_DIGITS = 19  # the digits of STOP_VERSION, the largest number the line or the command line may hold
DIGITS = "0123456789"
OUTSIDE_SIGNALS = (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)  # W7
SHELL = "/bin/sh"  # W11 with --sigcont: what execvp runs a file with no #! line under (glibc's _PATH_BSHELL)
ENVIRON_PATH = "/proc/self/environ"  # W12
ENVIRON_READ_BYTES = 65536


def parse_number(token):
    """ASCII digits without sign or leading zero, at most 19 of them, as an int; None for anything else."""
    text = token.decode("ascii", "replace") if isinstance(token, bytes) else token
    if not 0 < len(text) <= MAX_NUMBER_DIGITS or (len(text) > 1 and text[0] == "0"):
        return None
    if any(char not in DIGITS for char in text):
        return None
    return int(text)


def parse_line(data):
    """W3: `<version> <offset> end` with one optional trailing newline, as (version, offset); None for anything else.

    W4: the terminal stop line is (STOP_VERSION, 0); no other line has STOP_VERSION.
    """
    if len(data) > MAX_LINE_BYTES:
        return None
    if data.endswith(b"\n"):
        data = data[:-1]
    parts = data.split(b" ")
    if len(parts) != 3 or parts[2] != b"end":
        return None
    version, offset = parse_number(parts[0]), parse_number(parts[1])
    if version is None or offset is None or not 1 <= version <= STOP_VERSION or offset > MAX_OFFSET:
        return None
    if version == STOP_VERSION and offset != 0:
        return None
    return version, offset


def read_deadline(path):
    """W5: the file's line without blocking or following a link, from a regular file only; None if there is none."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        data = os.read(fd, MAX_LINE_BYTES + 1)
    except OSError:
        return None
    finally:
        close_quietly(fd)
    return parse_line(data)


def close_quietly(fd):
    try:
        os.close(fd)
    except OSError:
        return False
    return True


def read_start_environment():
    """The environment block this process was started with, as the kernel keeps it; None if it cannot be read."""
    try:
        fd = os.open(ENVIRON_PATH, os.O_RDONLY | os.O_CLOEXEC)
    except OSError:
        return None
    chunks = []
    try:
        while True:
            chunk = os.read(fd, ENVIRON_READ_BYTES)
            if not chunk:
                break
            chunks.append(chunk)
    except OSError:
        return None
    finally:
        close_quietly(fd)
    return b"".join(chunks)


def restore_start_environment():
    """W12: undo what the interpreter changed in its own environment at start-up, such as PEP 538's LC_CTYPE.

    Every name whose value differs from its first value in the start-up block, or that the block lacks, is set back
    or removed through os.environb, whose putenv and unsetenv change the C environment that Popen without env=
    hands to the agent. The rest of that environment, its order, duplicates and entries without '=' included, is
    never touched. If the block cannot be read, the environment stays as it is.
    """
    block = read_start_environment()
    if block is None:
        return
    first = {}
    for entry in block.split(b"\0"):
        name, equals, value = entry.partition(b"=")
        if equals and name not in first:
            first[name] = value
    for name in list(os.environb):
        try:
            if name not in first:
                del os.environb[name]
            elif os.environb[name] != first[name]:
                os.environb[name] = first[name]
        except (OSError, ValueError):
            continue


def script_path(name):
    """W11 with --sigcont: the file that execvp hands to /bin/sh after ENOEXEC, which is the first one Popen's search
    found and could not execute: `name` itself if it holds a slash, else the first regular file on PATH that may be
    executed, each entry joined as execvp joins it (an empty entry is the working folder); None if there is none."""
    if "/" in name:
        return name
    for directory in os.get_exec_path():
        candidate = directory + "/" + name if directory else name
        try:
            if stat.S_ISREG(os.stat(candidate).st_mode) and os.access(candidate, os.X_OK):
                return candidate
        except (OSError, ValueError):
            continue
    return None


def send_signal(pid, signum, group):
    try:
        if group:
            os.killpg(pid, signum)
        else:
            os.kill(pid, signum)
    except (ProcessLookupError, PermissionError):
        return False
    return True


def signal_agent(agent, signum):
    """W1 with --sigcont: the agent, then its group, which is its own session's, as GNU timeout's cleanup() signals its
    child and its group in a container today; never the wrapper's own group."""
    if agent.returncode is None:  # a reaped agent's pid may belong to another process by now
        send_signal(agent.pid, signum, group=False)
    send_signal(agent.pid, signum, group=True)


def signal_group_first(agent, signum):
    """W1 without --sigcont: the agent's group, which the agent leads, and the agent alone only if the group cannot be
    signalled, as LocalProcess's _signal_group does locally today (W6). So the agent gets one TERM, as today: a TERM
    to the agent and then to its group can reach it twice and run its TERM handler twice."""
    if not send_signal(agent.pid, signum, group=True) and agent.returncode is None:
        send_signal(agent.pid, signum, group=False)


def wait_for(agent, seconds):
    """The agent's exit status if it ends within `seconds`, else None."""
    try:
        return agent.wait(timeout=seconds)
    except subprocess.TimeoutExpired:
        return None


def drop_core_limit():
    try:
        hard = resource.getrlimit(resource.RLIMIT_CORE)[1]
        resource.setrlimit(resource.RLIMIT_CORE, (0, hard))
    except (OSError, ValueError):
        return False
    return True


def default_disposition(signum):
    return set_disposition(signum, signal.SIG_DFL)


def set_disposition(signum, handler):
    try:
        signal.signal(signum, handler)
    except (OSError, ValueError):
        return False
    return True


def unblock_signal(signum):
    """`signum` out of the wrapper's signal mask; one that came while it was blocked is handled now."""
    try:
        signal.pthread_sigmask(signal.SIG_UNBLOCK, [signum])
    except (OSError, ValueError):
        return False
    return True


def raise_on_self(signum):
    try:
        signal.pthread_sigmask(signal.SIG_UNBLOCK, [signum])
        os.kill(os.getpid(), signum)
    except (OSError, ValueError):
        return False
    time.sleep(1.0)  # a signal that does not end the process falls through to the exit below
    return True


def die_from(signum):
    """W7, W9: die from `signum` with no core file of the wrapper's own; 128 + signal if it does not end the process."""
    drop_core_limit()
    if signum not in (signal.SIGKILL, signal.SIGSTOP):
        default_disposition(signum)
    raise_on_self(signum)
    os._exit(128 + signum)


class Wrapper:
    """One run: the agent, its deadline and how it ends (W1-W12)."""

    def __init__(self, path, budget, command, sigcont, reader):
        self.path = path
        self.budget = budget
        self.command = command
        self.sigcont = sigcont
        self.reader = reader
        self.outside = None  # W7: the first outside signal, recorded by the handler
        self.arrived = 0.0  # and its arrival, on the monotonic clock (set before `outside`)
        self.reading = True  # W11: False once the fallback has stopped the reads
        self.started = 0.0
        self.deadline = 0.0
        self.version = 0
        self.stopping = False  # W4: the terminal stop line was read
        self.next_read = 0.0

    def on_outside(self, signum, frame):
        if self.outside is None:
            self.arrived = time.monotonic()
            self.outside = signum

    def run(self):
        ignored_term = False
        for signum in OUTSIDE_SIGNALS:
            if signal.getsignal(signum) is not signal.SIG_IGN:  # W8: a signal inherited as ignored stays ignored
                signal.signal(signum, self.on_outside)
            elif signum == signal.SIGTERM:
                ignored_term = True
        restore_start_environment()
        self.started = time.monotonic()
        try:
            agent = self.start_agent()
        except OSError as exc:
            return EXIT_NOT_FOUND if exc.errno == errno.ENOENT else EXIT_CANNOT_RUN
        if ignored_term:
            # W8: the agent keeps the ignore it inherited, its dispositions fixed at its exec, which Popen waits for.
            # The wrapper catches TERM from now on all the same: LocalProcess's kill(), cancel() and ceiling follow
            # their TERM with a KILL that reaches only the wrapper's group, which would leave the agent running with no
            # deadline. Only from now on: a TERM that came earlier, from this process's exec on, was discarded by the
            # kernel, unless TERM was blocked too (below), and nothing here can see that it came. run_worker_process's
            # cancel at attach, for a cancellation recorded while the run was being set up, comes that early, as soon
            # as LocalProcess.start() returns, so a local dispatcher whose own TERM is ignored must keep its runs on the
            # forward path (build step 7, spec 9.3 P6). INT and HUP, which no sender of the dispatcher's uses, stay
            # ignored, as they are for the agent.
            set_disposition(signal.SIGTERM, self.on_outside)
        # W8: TERM inherited as blocked stays blocked for the agent, whose mask was fixed at its exec, and is unblocked
        # for the wrapper alone, for the same reason: a blocked TERM never reaches the handler. A TERM that came while
        # it was blocked was kept pending and reaches the handler now, which is in place first. INT and HUP stay as
        # they came.
        unblock_signal(signal.SIGTERM)
        self.deadline = self.started + self.budget  # W2
        self.next_read = self.started
        try:
            return self.watch(agent)
        except Exception:
            # W11: any failure inside the loop stops the reads; the agent keeps its last good deadline, never less.
            self.reading = False
            return self.watch(agent)

    def start_agent(self):
        """W1, W8, W11: the agent in a session of its own, with Popen's defaults otherwise. With --sigcont a file the
        kernel cannot execute as it is (ENOEXEC: a script with no #! line) is run as `/bin/sh <file> <args>`, as GNU
        timeout's execvp runs it in a container today; without it the error stands, as LocalProcess's Popen raises it
        today."""
        try:
            return subprocess.Popen(self.command, start_new_session=True)
        except OSError as exc:
            script = script_path(self.command[0]) if self.sigcont and exc.errno == errno.ENOEXEC else None
            if script is None:
                raise
        return subprocess.Popen([SHELL, script, *self.command[1:]], start_new_session=True)

    def watch(self, agent):
        while True:
            code = agent.poll()
            if code is not None:
                return die_from(-code) if code < 0 else code  # W9
            if self.outside is not None:  # W7
                self.end_agent(agent, OUTSIDE_GRACE_SECONDS, at_deadline=False)
                return die_from(self.outside)
            now = time.monotonic()
            if self.reading and now >= self.next_read:
                self.next_read = now + READ_INTERVAL_SECONDS
                self.take(self.reader(self.path), now)
            if now >= self.deadline:  # W6
                self.end_agent(agent, GRACE_SECONDS, at_deadline=True)
                if self.outside is not None:  # W7: a signal that came during the grace or the reap
                    return die_from(self.outside)
                return EXIT_DEADLINE
            wait = min(WAIT_SLICE_SECONDS, self.deadline - now)
            if self.reading:
                wait = min(wait, self.next_read - now)
            wait_for(agent, max(0.01, wait))

    def take(self, taken, now):
        """W3, W4: a higher version moves the deadline to the wrapper's start plus its offset; the terminal stop line
        ends the run now, whatever version came before."""
        if taken is None:
            return
        version, offset = taken
        if version == STOP_VERSION:
            self.deadline, self.stopping = now, True
        elif version > self.version:
            self.version, self.deadline = version, self.started + offset

    def end_agent(self, agent, grace, at_deadline):
        """W6, W7: TERM to the agent and its group, with --sigcont SIGCONT right after it; the grace; KILL to the group
        if the agent outlived it, and in every case after the terminal stop line or, with --sigcont, after an outside
        signal; the reap. Each signal is sent as today's sender in that mode sends it (signal_agent with --sigcont,
        signal_group_first without it)."""
        send = signal_agent if self.sigcont else signal_group_first
        send(agent, signal.SIGTERM)
        if self.sigcont:
            signal_agent(agent, signal.SIGCONT)
        outlived = self.grace(agent, grace, at_deadline)
        if outlived or self.stopping or (self.sigcont and self.outside is not None):
            send(agent, signal.SIGKILL)
            wait_for(agent, REAP_SECONDS)

    def grace(self, agent, seconds, at_deadline):
        """Wait up to `seconds` for the agent; True if it is still alive at the end.

        During a deadline's grace (W6) the file is still read once a second, and a terminal stop line read then makes
        the KILL unconditional; any other line changes nothing. An outside signal during it (W7) cuts what is left to
        3 s with --sigcont, and without it ends the grace no later than 4 s after the signal's arrival.
        """
        end = time.monotonic() + seconds
        cut = not at_deadline  # W7's own grace already counts from the signal
        while True:
            now = time.monotonic()
            if at_deadline and self.reading and now >= self.next_read:
                self.next_read = now + READ_INTERVAL_SECONDS
                self.read_in_grace()
            if self.outside is not None and not cut:
                cut = True
                if self.sigcont:
                    end = min(end, now + OUTSIDE_GRACE_SECONDS)
                else:
                    end = min(end, self.arrived + OUTSIDE_IN_GRACE_SECONDS)
            left = end - now
            if left <= 0:
                return agent.poll() is None
            wait = min(WAIT_SLICE_SECONDS, left)
            if at_deadline and self.reading:
                wait = max(0.01, min(wait, self.next_read - now))
            if wait_for(agent, wait) is not None:
                return False

    def read_in_grace(self):
        try:
            taken = self.reader(self.path)
            stop = taken is not None and taken[0] == STOP_VERSION
        except Exception:  # W11: a failing read stops the reads; the grace goes on
            self.reading = False
            return
        if stop:
            self.stopping = True


def parse_command_line(args):
    """`[--sigcont] <deadline file> <budget seconds> -- <agent argv...>` as (path, budget, command, sigcont), or None."""
    sigcont = bool(args) and args[0] == SIGCONT_OPTION
    if sigcont:
        args = args[1:]
    if len(args) < 4 or not args[0] or args[2] != "--":
        return None
    budget = parse_number(args[1])
    if budget is None or not 1 <= budget <= MAX_OFFSET:
        return None
    return args[0], budget, args[3:], sigcont


def main(argv, reader=read_deadline):
    """The wrapper's exit status: the agent's, 124 at a deadline, or 125-127 before the agent starts (W11)."""
    parsed = parse_command_line(list(argv[1:]))
    if parsed is None:
        return EXIT_BAD_COMMAND_LINE
    path, budget, command, sigcont = parsed
    return Wrapper(path, budget, command, sigcont, reader).run()


if __name__ == "__main__":
    try:
        status = main(sys.argv)
    except BaseException:  # W10: never a traceback on the agent's stderr
        status = EXIT_BAD_COMMAND_LINE
    sys.exit(status)
