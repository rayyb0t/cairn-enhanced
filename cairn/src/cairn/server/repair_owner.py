"""Repair layer (Phase 3): the owner code.

The owner code protects the few actions that change what Repair does (spec 4.4): the Repair switch, a project created
with Repair on, and the review details. The server keeps only the code's slow hash, one line
`pbkdf2_sha256$<iterations>$<salt>$<hash>` (iterations 600,000 to 10,000,000; salt and hash in standard base64 with
padding, of 16 to 64 and of exactly 32 bytes; at most 256 characters, ASCII whitespace around it removed), read once by
the app's lifespan at startup from `CAIRN_REPAIR_OWNER_CODE_HASH_FILE` (a file, read as Phase 2 reads token files) or
`CAIRN_REPAIR_OWNER_CODE_HASH` (the line itself).

A variable counts as set when it is present, whatever its value. With neither present the code is not configured: every
protected action is open, as in Phase 2, and apply mode cannot start. Either one present with an empty or
ASCII-whitespace-only value makes the code unusable, whatever the other holds, and so do a file that cannot be read and
a line that breaks a rule: every protected action then answers 503, so a mistake never leaves the actions open. Phase
2's token loader reads an empty variable as absent; this one must not, because absent here means open actions.
Otherwise the file variable wins whenever it is present, and the value variable is not parsed. Until the lifespan reads
them, the code is not configured.

The check runs in the server's threadpool, never on the event loop: a plain function called from `def` routes and `def`
dependencies, never registered with repair_auth, so RepairRoute's async pre-check never calls it. A value outside the
code's rule (24 to 256 characters from 0x21-0x7E) is wrong without any hashing. A code is then compared by its SHA-256
with the code that passed last and with the last 64 wrong codes; only a code seen in neither costs the slow check,
PBKDF2-HMAC-SHA256, under a lock taken without blocking, so a second slow check at the same time is answered "busy"
(429) and a flood of wrong codes holds at most one worker thread. Neither the code nor its hash is ever logged or put
in an answer; the server keeps, in memory, only SHA-256 values of the codes it has seen.

A wrong code and a busy check are counted, and logged at WARNING at most once in any 60 seconds, with the count since
the last line and the address of the request that writes it. A missing header is answered 401 and neither counted nor
logged: the dashboard sends each page's first protected action without a code by design.

`python -m cairn.server.repair_owner new [--hash-file PATH [--replace]]` makes a code (spec 4.3): the code once on
standard error, the hash line on standard output or in the file, never the code in a file.
"""

from __future__ import annotations

import argparse
import base64
import binascii
import contextlib
import hashlib
import hmac
import logging
import os
import re
import secrets
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Mapping, Sequence
from typing import Literal

from fastapi import HTTPException, Request

from cairn.server import repair_auth
from cairn.server.services import repair_switch_client

# The server's repair lines all go through one logger (spec 13).
LOG = logging.getLogger("cairn.server.repair")

OwnerState = Literal["not_configured", "unusable", "ready"]
CheckResult = Literal["ok", "missing", "wrong", "busy"]

OWNER_HEADER = "X-Cairn-Owner-Code"
HASH_FILE_VARIABLE = "CAIRN_REPAIR_OWNER_CODE_HASH_FILE"
HASH_VARIABLE = "CAIRN_REPAIR_OWNER_CODE_HASH"

# The stored hash (spec 4.2).
SCHEME = "pbkdf2_sha256"
MIN_ITERATIONS = 600_000
MAX_ITERATIONS = 10_000_000
MIN_SALT_BYTES = 16
MAX_SALT_BYTES = 64
HASH_BYTES = 32
MAX_HASH_LINE_CHARS = 256
_BASE64 = r"[A-Za-z0-9+/]+={0,2}"
HASH_LINE_PATTERN = rf"{SCHEME}\$([1-9][0-9]*)\$({_BASE64})\$({_BASE64})"

# The code (spec 4.2): printable ASCII without the space, as a header carries it unchanged.
CODE_MIN_CHARS = 24
CODE_MAX_CHARS = 256
# How many wrong codes the check remembers, by their SHA-256.
REMEMBERED_WRONG_CODES = 64
REFUSAL_LOG_INTERVAL_SECONDS = 60.0
# The fixed names of the protected actions, as the refusal line names them; never a path.
ENDPOINTS = frozenset({"projects.repair", "projects.create", "projects.reviews", "projects.negative_audit"})

# The answers, plain strings, as the dashboard's api() shows a detail.
CODE_REQUIRED = "Owner code required"
CODE_NOT_ACCEPTED = "Owner code not accepted"
CHECK_BUSY = "Owner code check busy, try again"
CODE_UNUSABLE = "Owner code is configured but unusable; see the server's start-up warning"
CODE_NOT_CONFIGURED = "Owner code not configured"

# The command (spec 4.3).
NEW_CODE_BYTES = 24  # secrets.token_urlsafe(24): 32 characters, 192 bits
NEW_SALT_BYTES = 16
NEW_ITERATIONS = MIN_ITERATIONS
# The files whose presence says that the command runs inside a container (Docker's, then Podman's). Read each time the
# command runs, so that a test can point it at paths of its own.
CONTAINER_MARKERS = ("/.dockerenv", "/run/.containerenv")
ADVICE = "Keep this owner code in your password manager, never in a file in the Cairn folder."

# Module attributes, so that a test can count or hold the slow check and move the refusal line's clock.
_pbkdf2_hmac: Callable[[str, bytes, bytes, int], bytes] = hashlib.pbkdf2_hmac
_monotonic: Callable[[], float] = time.monotonic


class _OwnerCode:
    """The owner code's state, read at startup, and the check's memory, in memory."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.configured = False
        self.state: OwnerState = "not_configured"
        # (iterations, salt, hash) of a ready code.
        self.hashed: tuple[int, bytes, bytes] | None = None
        # The SHA-256 of the code that passed last, and of the last wrong codes, oldest first.
        self.passed: bytes | None = None
        self.wrong: OrderedDict[bytes, None] = OrderedDict()
        # Wrong and busy refusals since the last refusal line, and that line's time.
        self.refusals = 0
        self.refusal_logged_at: float | None = None

    def forget(self) -> None:
        """Forget the check's memory; under the lock."""
        self.passed = None
        self.wrong.clear()
        self.refusals = 0
        self.refusal_logged_at = None


_STATE = _OwnerCode()
# Held by the one slow check in progress; taken without blocking.
_SLOW_CHECK = threading.Lock()


# --------------------------------------------------------------------------- the hash line


def _base64_bytes(text: str) -> bytes | None:
    """The bytes of `text` if it is canonical standard base64 with padding (RFC 4648), else None."""
    try:
        data = base64.b64decode(text, validate=True)
    except (binascii.Error, ValueError):
        return None
    return data if base64.b64encode(data).decode("ascii") == text else None


def parse_hash_line(text: str) -> tuple[int, bytes, bytes] | None:
    """The (iterations, salt, hash) of a hash line, with ASCII whitespace around it removed, or None if it breaks a
    rule (spec 4.2).
    """
    line = text.strip(repair_auth.ASCII_WHITESPACE)
    if len(line) > MAX_HASH_LINE_CHARS:
        return None
    match = re.fullmatch(HASH_LINE_PATTERN, line)
    if match is None:
        return None
    iterations = int(match.group(1))  # at most 256 digits: the line's cap bounds it
    salt = _base64_bytes(match.group(2))
    digest = _base64_bytes(match.group(3))
    if not MIN_ITERATIONS <= iterations <= MAX_ITERATIONS or salt is None or digest is None:
        return None
    if not MIN_SALT_BYTES <= len(salt) <= MAX_SALT_BYTES or len(digest) != HASH_BYTES:
        return None
    return iterations, salt, digest


def hash_line(code: str, *, salt: bytes | None = None, iterations: int = NEW_ITERATIONS) -> str:
    """The hash line of `code`, with a new random salt unless one is given."""
    salt = secrets.token_bytes(NEW_SALT_BYTES) if salt is None else salt
    digest = hashlib.pbkdf2_hmac("sha256", code.encode("ascii"), salt, iterations)
    encoded = (base64.b64encode(part).decode("ascii") for part in (salt, digest))
    return "$".join((SCHEME, str(iterations), *encoded))


# --------------------------------------------------------------------------- configuration


def _blank(value: str) -> bool:
    return not value.strip(repair_auth.ASCII_WHITESPACE)


def _read(env: Mapping[str, str]) -> tuple[OwnerState, tuple[int, bytes, bytes] | None, str | None]:
    """(state, hash, why it is unusable) from the two variables of `env`."""
    path = env.get(HASH_FILE_VARIABLE)
    value = env.get(HASH_VARIABLE)
    if path is None and value is None:
        return "not_configured", None, None
    if (path is not None and _blank(path)) or (value is not None and _blank(value)):
        # Present but empty, whichever it is: never read as absent, which would open the protected actions.
        return "unusable", None, "empty"
    if path is not None:
        text = repair_auth._read_token_file(path)
        if not isinstance(text, str):
            return "unusable", None, "file_unreadable"
    else:
        assert value is not None
        text = value
    hashed = parse_hash_line(text)
    if hashed is None:
        return "unusable", None, "malformed"
    return "ready", hashed, None


def _install(state: OwnerState, hashed: tuple[int, bytes, bytes] | None, reason: str | None) -> None:
    with _STATE.lock:
        _STATE.state = state
        _STATE.hashed = hashed
        _STATE.forget()
        _STATE.configured = True
    if reason is not None:
        LOG.warning("repair owner code rejected reason=%s", reason)


def load(environ: Mapping[str, str] | None = None) -> None:
    """Read the owner code's hash from the environment, once: the app's lifespan calls this at startup, and it does
    nothing once the code has been configured. Never raises, so the server always starts.
    """
    with _STATE.lock:
        if _STATE.configured:
            return
    _install(*_read(os.environ if environ is None else environ))


def configure(hash_value: str | None) -> None:
    """Install the owner code's hash for tests, as if `CAIRN_REPAIR_OWNER_CODE_HASH` held `hash_value` (None: neither
    variable present), with the checks of the startup read. The lifespan's read then does nothing.
    """
    _install(*_read({} if hash_value is None else {HASH_VARIABLE: hash_value}))


def reset() -> None:
    """Forget the owner code and the check's memory, as a restart does. For tests (repair.reset_memory)."""
    with _STATE.lock:
        _STATE.configured = False
        _STATE.state = "not_configured"
        _STATE.hashed = None
        _STATE.forget()


def state() -> OwnerState:
    """The owner code's state, as GET /repair/settings reports it: not_configured until the startup read."""
    with _STATE.lock:
        return _STATE.state


# --------------------------------------------------------------------------- the check


def _follows_code_rule(value: str) -> bool:
    return CODE_MIN_CHARS <= len(value) <= CODE_MAX_CHARS and all("\x21" <= char <= "\x7e" for char in value)


def check(presented: str | None) -> CheckResult:
    """Check a presented owner code: "ok", "missing" (no header), "wrong" or "busy" (another slow check is running).

    Call it only from the threadpool (a `def` route or dependency): a code seen for the first time costs about 0.1 s.
    """
    if presented is None:
        return "missing"
    if not _follows_code_rule(presented):
        return "wrong"
    code = presented.encode("ascii")
    fast = hashlib.sha256(code).digest()
    with _STATE.lock:
        hashed = _STATE.hashed
        if hashed is None:
            return "wrong"
        if _STATE.passed is not None and hmac.compare_digest(fast, _STATE.passed):
            return "ok"
        if fast in _STATE.wrong:
            _STATE.wrong.move_to_end(fast)
            return "wrong"
    if not _SLOW_CHECK.acquire(blocking=False):
        return "busy"
    try:
        iterations, salt, expected = hashed
        right = hmac.compare_digest(_pbkdf2_hmac("sha256", code, salt, iterations), expected)
    finally:
        _SLOW_CHECK.release()
    with _STATE.lock:
        if _STATE.hashed is hashed:  # remembered only for the code it was checked against
            if right:
                _STATE.passed = fast
            else:
                _STATE.wrong[fast] = None
                while len(_STATE.wrong) > REMEMBERED_WRONG_CODES:
                    _STATE.wrong.popitem(last=False)
    return "ok" if right else "wrong"


def _log_refusal(endpoint: str, reason: str, request: Request) -> None:
    """Count a wrong or busy refusal; log it with the count since the last line, at most once in any 60 s."""
    now = _monotonic()
    with _STATE.lock:
        _STATE.refusals += 1
        last = _STATE.refusal_logged_at
        if last is not None and now - last < REFUSAL_LOG_INTERVAL_SECONDS:
            return
        count = _STATE.refusals
        _STATE.refusals = 0
        _STATE.refusal_logged_at = now
    LOG.warning(
        "repair owner code refused endpoint=%s reason=%s count=%s client=%s",
        endpoint,
        reason,
        count,
        repair_switch_client(request),
    )


def require_owner(request: Request, endpoint: str, *, configured_only: bool = False) -> None:
    """Raise unless the request may take the protected action `endpoint` (spec 4.4).

    With no owner code configured the action is open, as in Phase 2, unless `configured_only` (the review details,
    which exist only with a code: 503). With an unusable code: 503. Otherwise the X-Cairn-Owner-Code header, read raw
    (never through a pydantic Header, whose 422 would echo it), must hold the code: 401 without it or with another,
    429 while another slow check runs. A `def`: call it from the threadpool only.
    """
    if endpoint not in ENDPOINTS:
        raise ValueError(f"unknown owner endpoint name {endpoint!r}")
    current = state()
    if current == "not_configured":
        if configured_only:
            raise HTTPException(503, CODE_NOT_CONFIGURED)
        return
    if current == "unusable":
        raise HTTPException(503, CODE_UNUSABLE)
    result = check(request.headers.get(OWNER_HEADER))
    if result == "ok":
        return
    if result == "missing":
        raise HTTPException(401, CODE_REQUIRED)
    _log_refusal(endpoint, result, request)
    if result == "busy":
        raise HTTPException(429, CHECK_BUSY)
    raise HTTPException(401, CODE_NOT_ACCEPTED)


# --------------------------------------------------------------------------- the command

STDOUT = 1
STDERR = 2


def _write(fd: int, text: str) -> None:
    """Write one line, ending with one newline, to a file descriptor, whole."""
    data = (text + "\n").encode("utf-8")
    while data:
        data = data[os.write(fd, data) :]


def _same_file(first: int, second: int) -> bool:
    """Whether two file descriptors are one file (as under 2>&1, or one pseudo-terminal); True if either is closed."""
    try:
        one, other = os.fstat(first), os.fstat(second)
    except OSError:
        return True
    return (one.st_dev, one.st_ino) == (other.st_dev, other.st_ino)


def _refusal(hash_file: str | None, replace: bool) -> str | None:
    """Why the command must not run, checked before it makes anything, or None."""
    if os.geteuid() == 0 and not any(os.path.exists(marker) for marker in CONTAINER_MARKERS):
        # `sudo uv run ...` runs a checkout that local workers can edit, as root.
        return (
            "refused: run this command as yourself, never as root outside a container;"
            " install the hash line with sudo install afterwards (Phase 3 runbook)"
        )
    if hash_file is None and _same_file(STDOUT, STDERR):
        return (
            "refused: standard output and standard error are the same file, so the code would land beside the hash;"
            " redirect standard output alone (> owner-code.hash), or pass --hash-file PATH"
        )
    if hash_file is not None and not replace and os.path.lexists(hash_file):
        return "refused: the hash file exists; pass --replace to replace it"
    return None


def _write_hash_file(path: str, line: str) -> None:
    """Write the hash line and one newline to `path` atomically: a new file beside it (mode 0644), fsync, rename over
    `path`, fsync of the folder. A failure removes the new file, before the rename, or `path`, after it, so no hash line
    whose code was never shown is left; a failure before the rename leaves an existing `path` as it was.
    """
    folder = os.path.dirname(os.path.abspath(path))
    temporary = os.path.join(folder, f".{os.path.basename(path)}.{secrets.token_hex(8)}.tmp")
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW | os.O_CLOEXEC
    fd = os.open(temporary, flags, 0o644)
    replaced = False
    try:
        try:
            os.fchmod(fd, 0o644)  # whatever the umask
            _write(fd, line)
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(temporary, path)
        replaced = True
        folder_fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        try:
            os.fsync(folder_fd)
        finally:
            os.close(folder_fd)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(path if replaced else temporary)
        raise


def main(argv: Sequence[str] | None = None) -> int:
    """`new`: make an owner code; its exit code. Prints the code once on standard error, after its hash line went to
    standard output (or to --hash-file); every line it writes ends with one newline.
    """
    parser = argparse.ArgumentParser(
        prog="python -m cairn.server.repair_owner", description="The owner code of the repair layer."
    )
    commands = parser.add_subparsers(dest="command", required=True)
    new = commands.add_parser(
        "new",
        help="make a new owner code",
        description="Make a new owner code: the code once on standard error, the hash line on standard output.",
    )
    new.add_argument("--hash-file", metavar="PATH", help="write the hash line to this file instead of standard output")
    new.add_argument("--replace", action="store_true", help="replace an existing --hash-file")
    args = parser.parse_args(argv)
    if args.replace and args.hash_file is None:
        parser.error("--replace needs --hash-file")
    refusal = _refusal(args.hash_file, args.replace)
    if refusal is not None:
        _write(STDERR, refusal)
        return 2
    code = secrets.token_urlsafe(NEW_CODE_BYTES)
    line = hash_line(code)
    try:
        if args.hash_file is None:
            _write(STDOUT, line)
        else:
            _write_hash_file(args.hash_file, line)
    except OSError as error:
        # The code is shown only once its hash line is written: a code without a stored hash would be useless.
        _write(STDERR, f"failed: the hash line could not be written ({error.__class__.__name__}); no code is shown")
        return 1
    _write(STDERR, code)
    _write(STDERR, ADVICE)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
