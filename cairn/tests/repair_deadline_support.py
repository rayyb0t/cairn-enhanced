"""Shared pieces of the deadline wrapper tests (Phase 3 spec 9.4, 17: P3W1-P3W15).

test_repair_deadline_wrapper.py runs the real script under the real LocalProcess and, for the container rules, in a
replica of the exec (GNU timeout as the exec root, in a session of its own, as runc starts a docker exec);
test_repair_deadline_docker.py runs it in containers on a real daemon. Both use the agents, lines, launchers and the
Python 3.8 name lists kept here.
"""

from __future__ import annotations

import ast
import builtins
from dataclasses import dataclass
from pathlib import Path

from cairn.dispatcher.repair import deadline_wrapper

WRAPPER_PATH = Path(deadline_wrapper.__file__).resolve()
WRAPPER_SOURCE = WRAPPER_PATH.read_text(encoding="utf-8")
STOP_LINE = f"{1 << 62} 0 end\n"
CEILING_MARGIN_SECONDS = 30  # spec 9.5, written as a literal here (P3W15); step 7's deadline.py owns the real one
QUIET = " </dev/null >/dev/null 2>&1"
STARTED = "started\n"


def simple_agent(tag: str, *, stubborn: bool = False) -> list[str]:
    """One process, `<tag>-agent`, that prints `started` and sleeps; it leaves on TERM at once, or ignores TERM."""
    trap = "trap '' TERM\n" if stubborn else ""
    return ["bash", "-c", f"{trap}echo started\nexec -a {tag}-agent sleep 300", f"{tag}-agent"]


def stand_in(
    tag: str, *, children: tuple[str, ...] = ("plain", "noterm", "setsid"), leave: float | None = 0.0
) -> list[str]:
    """The research's stand-in agent (bash, `<tag>-agent`): a plain child, a TERM-ignoring child and a setsid child,
    each with its stdio on /dev/null, optionally a child stopped with SIGSTOP; it prints `started`, then leaves on TERM
    at once (leave=0.0), `leave` seconds after it, or never (leave=None: TERM ignored, set after the children start).
    Its TERM trap ignores a second TERM first: with --sigcont, the TERM to the agent's group that follows the one to
    the agent (as GNU timeout sends them) would otherwise cut the trap's sleep, and bash would print `Terminated`."""
    lines = []
    if "plain" in children:
        lines.append(f"(exec -a {tag}-plain sleep 300){QUIET} &")
    if "noterm" in children:
        lines.append(f"(trap '' TERM; exec -a {tag}-noterm sleep 300){QUIET} &")
    if "setsid" in children:
        lines.append(f"setsid bash -c 'exec -a {tag}-setsid sleep 300'{QUIET} &")
    if "stopped" in children:
        lines.append(f"(exec -a {tag}-stopped sleep 300){QUIET} &\nstopped=$!\nsleep 0.3\nkill -STOP $stopped")
    if leave is None:
        lines.append("trap '' TERM")
    elif leave > 0:
        lines.append(f"trap 'trap \"\" TERM; sleep {leave}; exit 143' TERM")
    lines.append("echo started")
    lines.append("while :; do wait; done")
    return ["bash", "-c", "\n".join(lines), f"{tag}-agent"]


# P3W8 (W9): how an agent that ends by itself ends.
OWN_ENDINGS = {"exit_0": ("exit 0", 0), "killed": ("kill -KILL $$", -9)}


def ends_by_itself(tag: str, ending: str) -> list[str]:
    """The stand-in's children (a plain, a TERM-ignoring and a setsid child, stdio on /dev/null) under an agent that
    prints `started` and ends by itself 0.5 s later with `ending` (OWN_ENDINGS), with no signal from anyone else."""
    lines = [
        f"(exec -a {tag}-plain sleep 300){QUIET} &",
        f"(trap '' TERM; exec -a {tag}-noterm sleep 300){QUIET} &",
        f"setsid bash -c 'exec -a {tag}-setsid sleep 300'{QUIET} &",
        "echo started",
        "sleep 0.5",
        ending,
    ]
    return ["bash", "-c", "\n".join(lines), f"{tag}-agent"]


# P3W10 (W11): an executable file with no #! line, which execvp runs as `/bin/sh <file> <args>` (ENOEXEC).
NO_SHEBANG_SCRIPT = 'echo "ran-under-sh $0 $*"\n'


def timing_agent(tag: str) -> list[str]:
    """An agent that prints `start <uptime>` as it starts, a few milliseconds after the wrapper's own start, and
    `term <uptime>` when its TERM comes, then leaves; /proc/uptime is the same clock inside a container."""
    script = (
        'read up rest < /proc/uptime; echo "start $up"\n'
        "trap 'read up rest < /proc/uptime; echo \"term $up\"; exit 143' TERM\n"
        f"(exec -a {tag}-sleeper sleep 300){QUIET} &\n"
        "while :; do wait; done"
    )
    return ["bash", "-c", script, f"{tag}-agent"]


def start_to_term(stdout: str) -> float:
    """From the timing agent's start to its TERM, in seconds (/proc/uptime has 10 ms steps)."""
    times = dict(row.split(" ", 1) for row in stdout.splitlines())
    assert set(times) == {"start", "term"}, stdout
    return float(times["term"]) - float(times["start"])


def roles(tag: str, cmdlines: list[tuple[list[str], str]]) -> list[str]:
    """The processes of the tag's run among (argv, state) pairs: the stand-in's roles, `agent` for the agent itself,
    and `wrapper` for a wrapper still alive; a stopped process is reported as `<role>:T`."""
    found = []
    for argv, state in cmdlines:
        if not argv or not any(tag in arg for arg in argv):
            continue
        if argv[0].startswith(f"{tag}-"):  # exec -a <tag>-<role>
            role = argv[0][len(tag) + 1 :]
        elif len(argv) >= 4 and argv[0].endswith("bash") and argv[1] == "-c" and argv[-1] == f"{tag}-agent":
            role = "agent"
        elif any(arg.endswith("deadline_wrapper.py") for arg in argv):
            role = "wrapper"
        else:
            continue
        found.append(f"{role}:T" if state == "T" else role)
    return sorted(found)


# P3W4: lines the wrapper must ignore (W3, W5). Read leniently, each would move the deadline of a 2 s budget: most to
# 9 s, some to now or far away.
MALFORMED_LINES = {
    "no_end": b"2 9 en\n",
    "upper_end": b"2 9 END\n",
    "leading_zero_version": b"02 9 end\n",
    "leading_zero_offset": b"2 09 end\n",
    "plus_sign": b"+2 9 end\n",
    "minus_offset": b"2 -9 end\n",
    "zero_version": b"0 9 end\n",
    "version_above_stop": b"4611686018427387905 9 end\n",
    "stop_version_with_offset": b"4611686018427387904 9 end\n",
    "offset_too_large": b"2 10000001 end\n",
    "decimal": b"2 9.5 end\n",
    "exponent": b"2 9e0 end\n",
    "hex": b"0x2 9 end\n",
    "fullwidth_digits": b"\xef\xbc\x92 \xef\xbc\x99 end\n",  # U+FF12 U+FF19 in UTF-8
    "double_space": b"2  9 end\n",
    "leading_space": b" 2 9 end\n",
    "trailing_space": b"2 9 end \n",
    "tabs": b"2\t9\tend\n",
    "two_newlines": b"2 9 end\n\n",
    "crlf": b"2 9 end\r\n",
    "nul": b"2 9 end\x00",
    "four_tokens": b"2 9 end 1\n",
    "four_tokens_mode": b"2 9 detach end\n",
    "stop_four_tokens": b"4611686018427387904 0 end 1\n",
    "over_64_bytes": b"2 9 end\n" + b"#" * 60,
    "partial_two_tokens": b"2 9",
    "partial_cut_end": b"2 9 e",
    "empty": b"",
}

# P3W11 and P3W7: the wrapper module imported by path and main() given a reader that fails `after` seconds after its
# first call (before then it reads the file as the wrapper does). Python 3.8 syntax: it also runs in the containers.
FAILING_READER_LAUNCHER = r"""
import importlib.util, sys, time
path, after = sys.argv[1], float(sys.argv[2])
spec = importlib.util.spec_from_file_location("deadline_wrapper_under_test", path)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
first = []
def reader(deadline_path):
    now = time.monotonic()
    if not first:
        first.append(now)
    if now - first[0] >= after:
        raise RuntimeError("injected reader failure")
    return module.read_deadline(deadline_path)
sys.exit(module.main([path] + sys.argv[3:], reader=reader))
"""


def failing_reader_argv(python: str, wrapper: str, after: float, wrapper_args: list[str]) -> list[str]:
    return [python, "-I", "-S", "-c", FAILING_READER_LAUNCHER, wrapper, str(after), *wrapper_args]


# P3W13: what the wrapper may use, each checked to exist in Python 3.8 (test_repair_deadline_docker.py checks the
# lists themselves under a real 3.8 interpreter). A name used by the wrapper and missing here fails the test: add it
# only after checking that Python 3.8 has it.
PY38_MODULES = frozenset({"errno", "os", "resource", "signal", "stat", "subprocess", "sys", "time"})
PY38_MODULE_ATTRIBUTES = frozenset(
    {
        "errno.ENOENT",
        "errno.ENOEXEC",
        "os.O_CLOEXEC",
        "os.O_NOFOLLOW",
        "os.O_NONBLOCK",
        "os.O_RDONLY",
        "os.X_OK",
        "os._exit",
        "os.access",
        "os.close",
        "os.environb",
        "os.fstat",
        "os.get_exec_path",
        "os.getpid",
        "os.kill",
        "os.killpg",
        "os.open",
        "os.read",
        "os.stat",
        "resource.RLIMIT_CORE",
        "resource.getrlimit",
        "resource.setrlimit",
        "signal.SIGCONT",
        "signal.SIGHUP",
        "signal.SIGINT",
        "signal.SIGKILL",
        "signal.SIGSTOP",
        "signal.SIGTERM",
        "signal.SIG_DFL",
        "signal.SIG_IGN",
        "signal.SIG_UNBLOCK",
        "signal.getsignal",
        "signal.pthread_sigmask",
        "signal.signal",
        "stat.S_ISREG",
        "subprocess.Popen",
        "subprocess.TimeoutExpired",
        "sys.argv",
        "sys.exit",
        "time.monotonic",
        "time.sleep",
    }
)
# Attributes of objects other than the modules and the wrapper's own class, with the Python 3.8 type that has them.
PY38_OBJECT_ATTRIBUTES = {
    "append": "list",
    "decode": "bytes",
    "endswith": "bytes",
    "errno": "OSError",
    "join": "bytes",
    "partition": "bytes",
    "pid": "Popen",
    "poll": "Popen",
    "returncode": "Popen",
    "split": "bytes",
    "st_mode": "os.stat_result",
    "wait": "Popen",
}
PY38_BUILTINS = frozenset(
    {
        "BaseException",
        "Exception",
        "OSError",
        "PermissionError",
        "ProcessLookupError",
        "ValueError",
        "any",
        "bool",
        "bytes",
        "int",
        "isinstance",
        "len",
        "list",
        "min",
        "max",
    }
)

# Run under the image's python3 in the Docker test: every name of the lists above exists there.
PY38_NAMES_CHECK = r"""
import builtins, importlib, importlib.util, json, os, subprocess, sys
modules, attributes, objects, names = json.loads(sys.argv[1])
missing = [m for m in modules if importlib.util.find_spec(m) is None]
for dotted in attributes:
    module, _, attribute = dotted.partition(".")
    if not hasattr(importlib.import_module(module), attribute):
        missing.append(dotted)
agent = subprocess.Popen(["true"])
agent.wait()
samples = {"list": [], "bytes": b"", "OSError": OSError(2, "x"), "Popen": agent, "os.stat_result": os.stat("/")}
for attribute, kind in objects.items():
    if not hasattr(samples[kind], attribute):
        missing.append(kind + "." + attribute)
missing += [name for name in names if not hasattr(builtins, name)]
print(json.dumps({"version": list(sys.version_info[:3]), "missing": missing}))
"""


@dataclass
class Uses:
    imports: set[str]
    from_imports: set[str]
    module_attributes: set[str]
    object_attributes: set[str]
    builtin_names: set[str]


def wrapper_uses(source: str) -> Uses:
    """Every module, module attribute, other object's attribute and builtin that the wrapper's source names. The
    wrapper's own names are left out: its functions, classes, variables and arguments, and its class's attributes and
    methods."""
    tree = ast.parse(source)
    imports: set[str] = set()
    from_imports: set[str] = set()
    own_names: set[str] = set()
    own_attributes: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imports.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            from_imports.add(node.module or "")
        elif isinstance(node, ast.FunctionDef | ast.ClassDef):
            own_names.add(node.name)
        elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            own_names.add(node.id)
        elif isinstance(node, ast.arg):
            own_names.add(node.arg)
        if isinstance(node, ast.ClassDef):
            own_attributes.update(item.name for item in node.body if isinstance(item, ast.FunctionDef))
    module_attributes: set[str] = set()
    object_attributes: set[str] = set()
    builtin_names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute):
            target = node.value.id if isinstance(node.value, ast.Name) else None
            if target in imports:
                module_attributes.add(f"{target}.{node.attr}")
            elif target != "self" and node.attr not in own_attributes:
                object_attributes.add(node.attr)
        elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
            name = node.id
            if name not in own_names and name not in imports and hasattr(builtins, name) and not name.startswith("__"):
                builtin_names.add(name)
    return Uses(imports, from_imports, module_attributes, object_attributes, builtin_names)
