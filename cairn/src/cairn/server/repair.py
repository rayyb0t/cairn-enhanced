"""Repair layer (shadow mode): the server side of a run's life.

The dispatcher registers each explore run of a switched-on project, the repair agent reviews it at most once in its
review window, and the dispatcher's /end, or failing that the sweep, ends it. In shadow mode, Phase 2's, the server
records and never applies: nothing here moves a deadline or changes how a run starts, runs or ends.

This module holds the constants, the clock, the window maths, liveness, the sweep, the not-reviewed rule, the
stamping of ended runs on their issues, the run views and the text cleaning. Only the repair endpoints call it,
each inside its own `immediate_transaction`, which logs what the transaction wrote only once it has committed (the
listing then reads its runs in a second, read-only transaction); no existing endpoint does. A run is deleted with
its intent through the foreign key of `repair_runs`, and its reviews with it, by today's project delete and reopen,
so the sweep has no orphan pass. Every read here joins a run with its intent and project, so a row whose intent is
gone (possible only after a delete run outside Cairn with foreign keys off) is never read.

Phase 3 adds the seal, the applied version that the dispatcher's sync and /end report, the apply status of an
extension, which the run's row decides once it is granted (spec 6.4), and the repair_overrun issue (spec 8.3). In apply
mode (repair_settings), an extend is applied in the transaction that records it: the apply step checks its limits there
and moves the run's deadline by the run's own slice (spec 7.2); every other decision is still only recorded, and shadow
mode records as Phase 2. With an owner code configured, ready or unusable, a new repair_review issue carries only the
decision, its timing and its apply status, and the texts are served to the owner alone (spec 8); at each start the
lifespan hides the texts of earlier issues, or, with no owner-code variable present, puts them back (spec 8.2).
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import re
import sqlite3
import threading
import unicodedata
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from cairn.server import db, repair_owner, repair_settings
from cairn.server.models import IntentIssue
from cairn.server.services import get_intent_timeout, utcnow

if TYPE_CHECKING:
    from cairn.server.repair_models import ReviewRequest, RunEndRequest, RunRegisterRequest

LOG = logging.getLogger(__name__)

# A run, an intent or a project as read from the database (sqlite3.Row), or the same keys in a dict.
RowLike = Mapping[str, Any] | sqlite3.Row

# --------------------------------------------------------------------------- constants

# The kind of the intent issue that shows a review, or the server's not-reviewed record, on the intent's node.
REPAIR_REVIEW = "repair_review"
# Negative Audit (v1): the intent_issues kind for an NA hint, and the open-hint caps (spec 7, I8). See
# docs/specs/negative-audit.md. The worst case ever is NA_GLOBAL_OPEN_CAP open advisory flags system-wide.
NEGATIVE_AUDIT = "negative_audit"
NA_PER_PROJECT_OPEN_CAP = 1
NA_GLOBAL_OPEN_CAP = 2
# The gap note an NA hint carries, bounded so an unbounded model answer cannot bloat the issue detail (spec 3.2).
# repair_models imports this (the DIGEST_MAX_CHARS direction); repair.py must not import repair_models (circular).
NA_GAP_MAX_CHARS = 2000
TIME_FORMAT = "%Y-%m-%dT%H:%M:%SZ"

# The review clock. Reported to the agent in GET /repair/runs and GET /repair/settings, so it hardcodes none.
REVIEW_OPEN_FRACTION = 0.75
REVIEW_CLOSE_FRACTION = 0.80
REVIEW_ACCEPT_MARGIN_SECONDS = 10
# A 60 s model call plus the accept margin must fit in the window's last 20%.
MIN_REVIEWABLE_WINDOW_SECONDS = 350
DIGEST_TIME_MARGIN_SECONDS = 5
# The same rule for any seal margin (spec 6.1): a window is reviewable when it lasts at least the floor plus five times
# the run's margin, so that a 60 s model call and the cut-off fit in its last 20%: Phase 2's 350 s (reported above) for
# its margin of 10 s. The floor is read where it is used, so that a test can lower it (spec 17, the cross tests).
REVIEWABLE_FLOOR_SECONDS = 300
REVIEWABLE_MARGIN_FACTOR = 5
# The seal margin a register may give (spec 7.1): the run's cut-off before its deadline. A run registered without one
# has Phase 2's, REVIEW_ACCEPT_MARGIN_SECONDS.
MIN_SEAL_MARGIN_SECONDS = 10
MAX_SEAL_MARGIN_SECONDS = 300
# The CLI types whose runs have a session transcript to review (mock has none).
REVIEWABLE_CLI_TYPES: frozenset[str] = frozenset({"claudecode", "codex", "pi"})
# The default slice (O9), what one extension adds while CAIRN_REPAIR_SLICE_SECONDS is unset. The slice in force is
# the start-up setting (repair_settings).
SLICE_SECONDS = repair_settings.DEFAULT_SLICE_SECONDS

# Liveness. Server-internal: reported nowhere.
LAPSE_MIN_SECONDS = 60
LAPSE_TIMEOUT_MULTIPLIER = 4
# How many changes of intent_timeout the sweeps' reads keep in memory (see _IntentTimeouts).
INTENT_TIMEOUT_CHANGES_KEPT = 32
# States in which an open run cannot lapse. Phase 4 adds {"detached", "stop_requested"}.
LAPSE_EXEMPT_STATES: frozenset[str] = frozenset()
# The states that the default GET /repair/runs listing shows. Every open run is "running" in Phase 2.
LISTED_STATES: frozenset[str] = frozenset({"running"})

# Detach is Phase 4's: its limits are reported as 0. Apply mode, the slice and the extend limits are start-up
# settings (repair_settings): no table holds them and no HTTP request can change them.
MAX_DETACHED_PER_PROJECT = 0
MAX_DETACHED_TOTAL = 0
MAX_DETACHED_SECONDS = 0

# The full review texts kept in repair_reviews. The request limits equal these, so nothing is cut silently.
REASON_MAX_CHARS = 2000
EVIDENCE_MAX_ITEMS = 10
EVIDENCE_MAX_CHARS = 500
NEXT_STEP_MAX_CHARS = 500
MODEL_MAX_CHARS = 100
DIGEST_MAX_CHARS = 65536
RAW_OUTPUT_MAX_CHARS = 16384
# The display copies in the repair_review issue, which every project read and heartbeat reply carries.
DISPLAY_REASON_MAX_CHARS = 400
DISPLAY_EVIDENCE_MAX_ITEMS = 4
DISPLAY_EVIDENCE_MAX_CHARS = 200
DISPLAY_NEXT_STEP_MAX_CHARS = 200
DISPLAY_MODEL_MAX_CHARS = 64
# The keys of a repair_review issue that only the owner reads once an owner code is configured, ready or unusable
# (spec 8.1), in the order Phase 2's issue holds them, right after slices_used; and the mark of an issue without them.
OWNER_ONLY_KEYS = ("reason", "evidence", "next_step", "display_truncated", "fallback", "model")
TEXTS_HIDDEN = "texts_hidden"

# The apply step (spec 7.2). An extended run holds its place in max_extended_runs while its row is open and, once its
# row has ended, until this long past its granted deadline, whatever ended it: its process can outlive its row.
EXTENDED_RUN_HOLD_SECONDS = 60

# The fields of the /end the dispatcher sends when the execute process exits (the other one carries the outcome).
EXIT_REPORT_FIELDS: frozenset[str] = frozenset({"timed_out", "cancelled", "returncode", "exited_seconds_ago"})


def review_rules() -> dict[str, Any]:
    """The review clock as GET /repair/runs (`review_rules`) and GET /repair/settings (`review`) report it."""
    return {
        "open_fraction": REVIEW_OPEN_FRACTION,
        "close_fraction": REVIEW_CLOSE_FRACTION,
        "accept_margin_seconds": REVIEW_ACCEPT_MARGIN_SECONDS,
        "min_window_seconds": MIN_REVIEWABLE_WINDOW_SECONDS,
        "digest_time_margin_seconds": DIGEST_TIME_MARGIN_SECONDS,
        "reviewable_cli_types": sorted(REVIEWABLE_CLI_TYPES),
    }


def settings_constants() -> dict[str, Any]:
    """Phase 2's part of GET /repair/settings, from the start-up settings: shadow, the configured slice, and the
    effective limits, every one 0 in shadow mode; detach (Phase 4) is never on.
    """
    settings = repair_settings.current()
    return {
        "shadow": settings.shadow,
        "slice_seconds": settings.slice_seconds,
        "max_extensions_per_run": settings.effective_max_extensions_per_run,
        "max_extended_runs": settings.effective_max_extended_runs,
        "max_detached_per_project": MAX_DETACHED_PER_PROJECT,
        "max_detached_total": MAX_DETACHED_TOTAL,
        "max_detached_seconds": MAX_DETACHED_SECONDS,
        "review": review_rules(),
    }


# --------------------------------------------------------------------------- clock


def parse_time(value: object) -> datetime | None:
    """A time as the server writes it (YYYY-MM-DDTHH:MM:SSZ), or None for NULL or anything else."""
    if not isinstance(value, str):
        return None
    try:
        return datetime.strptime(value, TIME_FORMAT).replace(tzinfo=UTC)
    except ValueError:
        return None


def format_time(value: datetime) -> str:
    return value.astimezone(UTC).strftime(TIME_FORMAT)


def _required_time(value: object) -> datetime:
    parsed = parse_time(value)
    if parsed is None:
        raise ValueError("a repair run holds a time that is not in the server's format")
    return parsed


def server_now() -> datetime:
    """The server's clock, services.utcnow (whole seconds): every repair time derives from it."""
    return _required_time(utcnow())


def seconds_since(value: object, now: datetime) -> float:
    """Seconds from a stored time to now; infinite when the time is NULL or unreadable."""
    then = parse_time(value)
    if then is None:
        return math.inf
    return (now - then).total_seconds()


def _whole_seconds(delta: timedelta) -> int:
    return int(delta.total_seconds())


# --------------------------------------------------------------------------- the agent's polls


class _AgentPolls:
    """The time of the repair agent's last default poll of GET /repair/runs, in memory (one server process)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._last: datetime | None = None

    def last(self) -> datetime | None:
        with self._lock:
            return self._last

    def record(self, at: datetime) -> None:
        with self._lock:
            self._last = at

    def reset(self) -> None:
        with self._lock:
            self._last = None


_AGENT_POLLS = _AgentPolls()


def agent_last_seen() -> datetime | None:
    """The agent's last default poll, or None if it has not polled since the server started."""
    return _AGENT_POLLS.last()


def record_agent_poll(at: datetime) -> None:
    """Called by the default GET /repair/runs after its sweep, so that the sweep saw the previous poll."""
    _AGENT_POLLS.record(at)


# --------------------------------------------------------------------------- the intent_timeouts the sweeps read


class _IntentTimeouts:
    """The intent_timeout values the sweeps have read, each with when a sweep first read it, in memory (one server
    process), as the agent's polls are.

    expire_workers clears a claim by the intent_timeout in force when it runs, and PUT /settings can change that
    value at any time, so today's value alone cannot tell a release from a heartbeat gap (run_end_reason). Only
    changes are kept, at most INTENT_TIMEOUT_CHANGES_KEPT: past that, the two oldest merge into one that keeps the
    smaller value, which can only make the release rule stricter. A value set and replaced between two sweeps is
    never read, and a server restart forgets the values read before it.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._changes: list[tuple[datetime, int]] = []

    def record(self, at: datetime, value: int) -> None:
        """A sweep read `value` at `at`; kept if it differs from the value read before it."""
        with self._lock:
            if self._changes and self._changes[-1][1] == value:
                return
            self._changes.append((at, value))
            if len(self._changes) > INTENT_TIMEOUT_CHANGES_KEPT:
                (first_at, first), (_second_at, second) = self._changes[0], self._changes[1]
                self._changes[:2] = [(first_at, min(first, second))]

    def shortest_since(self, since: datetime) -> int | None:
        """The smallest value that may have been in force at some moment from `since` on, or None before any read:
        the value read last before `since`, and every value read at or after it. Times are whole seconds, so a value
        read in the same second as `since` may have been set before or after it, and both values count.
        """
        with self._lock:
            changes = list(self._changes)
        before = [value for at, value in changes if at < since]
        return min(before[-1:] + [value for at, value in changes if at >= since], default=None)

    def reset(self) -> None:
        with self._lock:
            self._changes.clear()


_INTENT_TIMEOUTS = _IntentTimeouts()


def read_intent_timeout(conn: sqlite3.Connection, now: datetime) -> int:
    """Today's intent_timeout, as the sweep reads it; the value is kept with the time of this read."""
    value = get_intent_timeout(conn)
    _INTENT_TIMEOUTS.record(now, value)
    return value


def shortest_intent_timeout_since(heartbeat_at: object) -> int | None:
    """The smallest intent_timeout that may have been in force since the heartbeat, as far as the sweeps have read
    them; None for a NULL or unreadable heartbeat (whose age is infinite) or before any sweep has read one.
    """
    since = parse_time(heartbeat_at)
    return None if since is None else _INTENT_TIMEOUTS.shortest_since(since)


def reset_memory() -> None:
    """Forget what this server process keeps in memory, as a restart does: the agent's last poll, the
    intent_timeouts the sweeps read, the start-up settings and the owner code's state with its check's memory, which
    the next lifespan reads again. For tests, which start each server on a new database.
    """
    _AGENT_POLLS.reset()
    _INTENT_TIMEOUTS.reset()
    repair_settings.reset()
    repair_owner.reset()


# --------------------------------------------------------------------------- transactions

# The INFO lines of the repair transaction in progress in this context, emitted once it has committed; None outside one.
_PENDING_LINES: ContextVar[list[tuple[str, tuple[Any, ...]]] | None] = ContextVar("repair_pending_lines", default=None)


def log_after_commit(message: str, *args: Any) -> None:
    """Log an INFO line about what the current repair transaction writes, once that transaction has committed.

    A transaction that rolls back, such as a request that fails, writes nothing and so logs nothing: no line names a
    record that does not exist, and the sweep that records it later does not log it a second time. Outside a repair
    transaction the line is logged at once.
    """
    pending = _PENDING_LINES.get()
    if pending is None:
        LOG.info(message, *args)
    else:
        pending.append((message, args))


@contextmanager
def immediate_transaction() -> Iterator[sqlite3.Connection]:
    """A connection whose transaction starts with BEGIN IMMEDIATE, so that every check-then-write is atomic.

    get_conn commits it on success and rolls it back on an error. A second writer waits within the busy timeout.
    The lines given to log_after_commit inside the block are logged after the commit, and dropped with a rollback.
    So a request refused after its sweep raises its refusal after the block: the sweep's endings and records are
    then kept and logged, and a refusal can name a record that the sweep made (spec 6.5, check 4).
    """
    pending: list[tuple[str, tuple[Any, ...]]] = []
    outer = _PENDING_LINES.get()
    _PENDING_LINES.set(pending)
    try:
        with db.get_conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
    finally:
        _PENDING_LINES.set(outer)
    for message, args in pending:
        LOG.info(message, *args)


# --------------------------------------------------------------------------- windows


@dataclass(frozen=True)
class Window:
    """One review window of a run: number 1 is the budget, number n > 1 the slice that the (n-1)th extension added."""

    number: int
    start: datetime
    end: datetime
    seconds: int
    opens: datetime
    closes: datetime
    accept_until: datetime
    reviewable: bool


def reviewable_window(seconds: int, seal_margin_seconds: int) -> bool:
    """Whether a window of `seconds` is long enough to review with this seal margin: at least the floor plus five times
    the margin, Phase 2's 350 s for its margin of 10 s.
    """
    return seconds >= REVIEWABLE_FLOOR_SECONDS + REVIEWABLE_MARGIN_FACTOR * seal_margin_seconds


def seal_margin(run: RowLike) -> int:
    """The run's cut-off before its deadline: its seal margin, or Phase 2's 10 s for a run registered without one."""
    margin = run["seal_margin_seconds"]
    return REVIEW_ACCEPT_MARGIN_SECONDS if margin is None else int(margin)


def run_slice_seconds(run: RowLike) -> int:
    """What an extension adds to the run: the slice when it registered, or the current setting for a row without one
    (one registered before Phase 3).
    """
    stored = run["slice_seconds"]
    return repair_settings.current().slice_seconds if stored is None else int(stored)


def is_reviewable(budget_seconds: int, cli_type: str, seal_margin_seconds: int | None = None) -> bool:
    """Whether a run is ever reviewed, decided at register: a CLI with a session transcript, and a first window long
    enough for the registered seal margin (reviewable_window); a run registered without one keeps Phase 2's 350 s.
    """
    margin = REVIEW_ACCEPT_MARGIN_SECONDS if seal_margin_seconds is None else seal_margin_seconds
    return reviewable_window(budget_seconds, margin) and cli_type in REVIEWABLE_CLI_TYPES


def current_window(run: RowLike) -> Window:
    """The run's current window, number slices_used + 1 (spec 6.1).

    Window 1 is [started_at, deadline_at] while the deadline has not moved, as in Phase 2. After an extension, window n
    is the last slice, [deadline_at - slice, deadline_at], with the run's slice (run_slice_seconds), and is never
    reviewable: with one extension per run, no action could apply after it. A window opens and closes at 75% and 80%
    of it, and its cut-off, accept_until, is its end minus the run's seal margin.
    """
    end = _required_time(run["deadline_at"])
    margin = seal_margin(run)
    number = int(run["slices_used"]) + 1
    if number == 1:
        start = _required_time(run["started_at"])
        seconds = int(run["budget_seconds"])
        reviewable = bool(run["reviewable"]) and reviewable_window(seconds, margin)
    else:
        seconds = run_slice_seconds(run)
        start = end - timedelta(seconds=seconds)
        reviewable = False
    return Window(
        number=number,
        start=start,
        end=end,
        seconds=seconds,
        opens=start + timedelta(seconds=math.floor(seconds * REVIEW_OPEN_FRACTION)),
        closes=start + timedelta(seconds=math.floor(seconds * REVIEW_CLOSE_FRACTION)),
        accept_until=end - timedelta(seconds=margin),
        reviewable=reviewable,
    )


def review_status(run: RowLike, window: Window, review_source: str | None, now: datetime) -> str:
    """window.review_status of the run view. review_source is the source of the window's review row, if any."""
    if review_source == "agent":
        return "reviewed"
    if review_source == "server":
        return "not_reviewed"
    if not window.reviewable:
        return "not_reviewable"
    if run["ended_at"] is not None:
        return "closed"
    if now < window.opens:
        return "pending"
    if now < window.closes:
        return "open"
    if now < window.accept_until:
        return "late"
    return "closed"  # past accept_until, until the next sweep records not_reviewed


# --------------------------------------------------------------------------- liveness


def repair_lapse_seconds(intent_timeout: int) -> int:
    """How long a run outlives a heartbeat gap: 60 s with today's default intent_timeout of 15."""
    return max(LAPSE_TIMEOUT_MULTIPLIER * intent_timeout, LAPSE_MIN_SECONDS)


def run_end_reason(
    run: RowLike,
    intent: RowLike,
    project: RowLike,
    now: datetime,
    intent_timeout: int,
    *,
    shortest_intent_timeout: int | None = None,
) -> tuple[str, str | None] | None:
    """None while the open run is live, else (end_reason, last_alive_at).

    Only release, stopping the project and expire_workers clear a claim, and expire_workers only once the heartbeat
    is older than the intent_timeout in force when it runs, or exactly that old: it compares julianday floats, and
    for some heartbeat times their rounding reads an age of exactly intent_timeout as older. PUT /settings can change
    intent_timeout at any time, so a claim cleared by a smaller value that has since been raised has a heartbeat
    younger than today's value. So a cleared claim was released only if its heartbeat is strictly younger than every
    intent_timeout in force since that heartbeat: shortest_intent_timeout, the smallest the sweeps have read since
    then (shortest_intent_timeout_since), or today's intent_timeout if not given. A value set and replaced between
    two sweeps, or read only before a server restart, is unknown here, so a claim that expire_workers cleared under
    it can still read as a release. The same worker re-claims on its next heartbeat, so a gap ends the run only past
    repair_lapse_seconds. The switch is not part of liveness.
    """
    if intent["to_fact_id"] is not None:
        return "concluded", intent["concluded_at"]
    if project["status"] != "active":
        return "project_inactive", intent["last_heartbeat_at"]
    if intent["worker"] is not None and intent["worker"] != run["worker"]:
        return "claim_taken", None
    if run["state"] in LAPSE_EXEMPT_STATES:
        return None
    age = seconds_since(intent["last_heartbeat_at"], now)  # infinite if NULL
    # Spec 5.1's code compares with today's value only, with <=. Strictly younger: a claim that expire_workers cleared
    # at an age of exactly intent_timeout is a heartbeat gap, which the same worker's next heartbeat closes, not a
    # release. And younger than every value in force since the heartbeat: a claim cleared past a smaller value, which
    # PUT /settings has raised since, is a gap too.
    release_limit = intent_timeout if shortest_intent_timeout is None else min(intent_timeout, shortest_intent_timeout)
    if intent["worker"] is None and age < release_limit:
        return "released", intent["last_heartbeat_at"]
    if age > repair_lapse_seconds(intent_timeout):
        return "claim_lost", intent["last_heartbeat_at"]
    return None


# --------------------------------------------------------------------------- reading runs

# A run with its intent and project. A run whose intent or project is gone is never read.
_RUN_SELECT = (
    "SELECT r.*, i.description AS intent_description, i.to_fact_id AS intent_to_fact_id,"
    " i.concluded_at AS intent_concluded_at, i.worker AS intent_worker,"
    " i.last_heartbeat_at AS intent_last_heartbeat_at, p.status AS project_status,"
    " p.repair_enabled AS project_repair_enabled"
    " FROM repair_runs AS r"
    " JOIN intents AS i ON i.id = r.intent_id AND i.project_id = r.project_id"
    " JOIN projects AS p ON p.id = r.project_id"
)
_FIND_RUN_SQL = _RUN_SELECT + " WHERE r.run_id = ?"
# The sweep reads only open or unsettled runs, through the partial index repair_runs_attention.
ATTENTION_SQL = _RUN_SELECT + " WHERE r.ended_at IS NULL OR r.settled_window = 0 ORDER BY r.started_at, r.run_id"
# GET /repair/runs: the open runs of active projects whose switch is on, oldest start first (live_runs keeps those in a
# listed state), and, for evaluation tools, every run, newest registration first, one page after a cursor.
_LIVE_RUNS_SQL = _RUN_SELECT + (
    " WHERE r.ended_at IS NULL AND p.status = 'active' AND p.repair_enabled != 0"
    " AND (:project_id IS NULL OR r.project_id = :project_id)"
    " ORDER BY r.started_at, r.run_id"
)
_RUNS_PAGE_SQL = _RUN_SELECT + (
    " WHERE (:project_id IS NULL OR r.project_id = :project_id)"
    " AND (:registered_at IS NULL OR r.registered_at < :registered_at"
    " OR (r.registered_at = :registered_at AND r.run_id < :run_id))"
    " ORDER BY r.registered_at DESC, r.run_id DESC LIMIT :limit"
)


def find_run(conn: sqlite3.Connection, run_id: str) -> sqlite3.Row | None:
    """The run with its intent and project, or None: unknown, deleted, or its intent or project is missing."""
    return conn.execute(_FIND_RUN_SQL, (run_id,)).fetchone()


def live_runs(conn: sqlite3.Connection, project_id: str | None, limit: int) -> list[sqlite3.Row]:
    """The runs the agent reviews: open, of an active project whose switch is on, and in a state of LISTED_STATES, so
    that the detached runs of Phase 4, which stay open, are not listed. Oldest start first, at most `limit`.
    """
    rows = conn.execute(_LIVE_RUNS_SQL, {"project_id": project_id}).fetchall()
    return [row for row in rows if row["state"] in LISTED_STATES][:limit]


def runs_page(
    conn: sqlite3.Connection, project_id: str | None, limit: int, after: tuple[str, str] | None
) -> list[sqlite3.Row]:
    """Every run, ended ones included, whatever the switch, newest registration first: at most `limit` of them after
    the (registered_at, run_id) of the previous page's last run.
    """
    registered_at, run_id = after if after is not None else (None, None)
    return conn.execute(
        _RUNS_PAGE_SQL, {"project_id": project_id, "registered_at": registered_at, "run_id": run_id, "limit": limit}
    ).fetchall()


def _intent_of(row: RowLike) -> dict[str, Any]:
    return {
        "to_fact_id": row["intent_to_fact_id"],
        "concluded_at": row["intent_concluded_at"],
        "worker": row["intent_worker"],
        "last_heartbeat_at": row["intent_last_heartbeat_at"],
    }


def _project_of(row: RowLike) -> dict[str, Any]:
    return {"status": row["project_status"], "repair_enabled": row["project_repair_enabled"]}


# --------------------------------------------------------------------------- registering


def insert_run(conn: sqlite3.Connection, run_id: str, body: RunRegisterRequest, now: datetime) -> None:
    """The row of a new run. The caller has made the checks of a new register (its project, intent and claim, and the
    rules of its ceiling and seal margin).

    started_at is the receive time minus started_seconds_ago, rounded, and the deadline is the budget after it. The
    run's ceiling and seal margin are stored as given (NULL on the forward path), applied_version starts at 1, and
    slice_seconds is the slice configured now, which an extension of this run adds whatever the setting later is. A
    run that is never reviewed is settled at once, so it is never flagged.
    """
    started = now - timedelta(seconds=round(body.started_seconds_ago))
    deadline = started + timedelta(seconds=body.budget_seconds)
    reviewable = is_reviewable(body.budget_seconds, body.cli_type, body.seal_margin_seconds)
    registered_at = format_time(now)
    conn.execute(
        "INSERT INTO repair_runs (run_id, project_id, intent_id, worker, cli_type, execution, session_id,"
        " locator_json, budget_seconds, started_at, deadline_at, version, slices_used, state, reviewable,"
        " settled_window, registered_at, updated_at, ceiling_seconds, seal_margin_seconds, applied_version,"
        " slice_seconds)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, 0, 'running', ?, ?, ?, ?, ?, ?, 1, ?)",
        (
            run_id,
            body.project_id,
            body.intent_id,
            body.worker,
            body.cli_type,
            body.execution,
            body.session_id,
            json.dumps(body.locator, ensure_ascii=False),
            body.budget_seconds,
            format_time(started),
            format_time(deadline),
            int(reviewable),
            0 if reviewable else 1,
            registered_at,
            registered_at,
            body.ceiling_seconds,
            body.seal_margin_seconds,
            repair_settings.current().slice_seconds,
        ),
    )


# --------------------------------------------------------------------------- endings and stamping


def end_stamp(run: RowLike) -> dict[str, Any]:
    """What an ended run adds to the detail of its repair_review issues: when and why it ended, and its outcome."""
    stamp: dict[str, Any] = {
        "run_ended_at": run["last_alive_at"] or run["ended_at"],
        "end_reason": run["end_reason"],
    }
    if run["outcome"] is not None:
        stamp["outcome"] = run["outcome"]
    return stamp


def _loads_object(text: object) -> dict[str, Any] | None:
    if not isinstance(text, str):
        return None
    try:
        value = json.loads(text)
    except (ValueError, RecursionError):
        return None
    return value if isinstance(value, dict) else None


def stamp_run_issues(conn: sqlite3.Connection, run_id: str, now: datetime) -> int:
    """Add the ended run's stamp to every repair_review issue of the run; returns how many issues changed.

    Runs when a row ends, on any path, and again when a later /end corrects last_alive_at or stores the outcome.
    """
    run = conn.execute(
        "SELECT project_id, intent_id, ended_at, end_reason, last_alive_at, outcome FROM repair_runs WHERE run_id = ?",
        (run_id,),
    ).fetchone()
    if run is None or run["ended_at"] is None:
        return 0
    stamp = end_stamp(run)
    changed = 0
    issues = conn.execute(
        "SELECT id, detail_json FROM intent_issues"
        " WHERE project_id = ? AND intent_id = ? AND run_id = ? AND kind = ? ORDER BY id",
        (run["project_id"], run["intent_id"], run_id, REPAIR_REVIEW),
    ).fetchall()
    for issue in issues:
        detail = _loads_object(issue["detail_json"])
        if detail is None:
            continue
        stamped = {**detail, **stamp}
        if stamped == detail:
            continue
        conn.execute(
            "UPDATE intent_issues SET detail_json = ?, updated_at = ? WHERE id = ?",
            (json.dumps(stamped, ensure_ascii=False), format_time(now), issue["id"]),
        )
        changed += 1
    return changed


def end_open_run(
    conn: sqlite3.Connection,
    run_id: str,
    end_reason: str,
    *,
    last_alive_at: str | None,
    fact_id: str | None,
    now: datetime,
) -> bool:
    """End an open run, stamp its issues and recompute the apply status of its extension; False if it had already
    ended.
    """
    ended_at = format_time(now)
    cursor = conn.execute(
        "UPDATE repair_runs SET state = 'ended', ended_at = ?, end_reason = ?, last_alive_at = ?,"
        " fact_id = COALESCE(fact_id, ?), updated_at = ? WHERE run_id = ? AND ended_at IS NULL",
        (ended_at, end_reason, last_alive_at, fact_id, ended_at, run_id),
    )
    if cursor.rowcount == 0:
        return False
    stamp_run_issues(conn, run_id, now)
    recompute_apply_status(conn, run_id, now)
    return True


# --------------------------------------------------------------------------- the sweep


def sweep(conn: sqlite3.Connection, now: datetime, agent_seen_before: datetime | None) -> None:
    """End the open runs that have an end reason, then settle the current window of every open or unsettled run.

    Idempotent. Runs in the repair endpoints' BEGIN IMMEDIATE transaction: at the start of register, the listings
    and review posts, and after the ending in /end. agent_seen_before is the agent's poll before this request.
    """
    intent_timeout = read_intent_timeout(conn, now)
    for row in conn.execute(ATTENTION_SQL).fetchall():
        if row["ended_at"] is not None:
            continue
        ending = run_end_reason(
            row,
            _intent_of(row),
            _project_of(row),
            now,
            intent_timeout,
            shortest_intent_timeout=shortest_intent_timeout_since(row["intent_last_heartbeat_at"]),
        )
        if ending is None:
            continue
        end_reason, last_alive_at = ending
        fact_id = row["intent_to_fact_id"] if end_reason == "concluded" else None
        end_open_run(conn, row["run_id"], end_reason, last_alive_at=last_alive_at, fact_id=fact_id, now=now)
    for row in conn.execute(ATTENTION_SQL).fetchall():
        settle_window(conn, row, now, agent_seen_before)


# --------------------------------------------------------------------------- the not-reviewed rule


def settle_window(
    conn: sqlite3.Connection,
    run: RowLike,
    now: datetime,
    agent_seen_before: datetime | None,
    *,
    again: bool = False,
) -> bool:
    """Settle the run's current window once; True if this call recorded "not reviewed".

    `run` is read with find_run or ATTENTION_SQL. The rules, in order: the project's switch is off, or the window
    has a review, or the run is not reviewable: settled, nothing recorded. A live run at accept_until, or an ended
    run last alive at or after the window closed: not reviewed. Any other ended run: settled, nothing recorded. A
    live run before accept_until: not settled yet. `again` applies the rules once more to a settled window, after a
    late /end corrects when the run was last alive; the primary key of repair_reviews prevents a second record.
    """
    window = current_window(run)
    if not again and run["settled_window"] >= window.number:
        return False
    if not run["project_repair_enabled"]:
        _mark_settled(conn, run["run_id"], window.number, now)
        return False
    has_review = (
        conn.execute(
            "SELECT 1 FROM repair_reviews WHERE run_id = ? AND window_no = ?", (run["run_id"], window.number)
        ).fetchone()
        is not None
    )
    if has_review or not window.reviewable:
        _mark_settled(conn, run["run_id"], window.number, now)
        return False
    recorded = False
    if run["ended_at"] is None:
        if now < window.accept_until:
            return False
        recorded = _record_not_reviewed(conn, run, window, now, alive_at=now, agent_seen_before=agent_seen_before)
    else:
        last_alive = parse_time(run["last_alive_at"])
        if last_alive is not None and last_alive >= window.closes:
            recorded = _record_not_reviewed(
                conn, run, window, now, alive_at=last_alive, agent_seen_before=agent_seen_before
            )
    _mark_settled(conn, run["run_id"], window.number, now)
    return recorded


def _mark_settled(conn: sqlite3.Connection, run_id: str, window_number: int, now: datetime) -> None:
    conn.execute(
        "UPDATE repair_runs SET settled_window = ?, updated_at = ? WHERE run_id = ? AND settled_window < ?",
        (window_number, format_time(now), run_id, window_number),
    )


def _snapshot(run: RowLike, window: Window, at: datetime) -> dict[str, Any]:
    """The run's timing at a record: the window, the time used by `at`, and the run's budget and deadline."""
    started = _required_time(run["started_at"])
    return {
        "window": window.number,
        "run_started_at": run["started_at"],
        "elapsed_seconds": max(0, _whole_seconds(at - started)),
        "budget_seconds": run["budget_seconds"],
        "window_seconds": window.seconds,
        "deadline_at": run["deadline_at"],
        "slices_used": run["slices_used"],
    }


def _insert_issue(
    conn: sqlite3.Connection, run: RowLike, detail: dict[str, Any], created_at: str, *, kind: str = REPAIR_REVIEW
) -> int:
    cursor = conn.execute(
        "INSERT INTO intent_issues (project_id, intent_id, run_id, kind, detail_json, created_at, updated_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            run["project_id"],
            run["intent_id"],
            run["run_id"],
            kind,
            json.dumps(detail, ensure_ascii=False),
            created_at,
            created_at,
        ),
    )
    issue_id = cursor.lastrowid
    if issue_id is None:
        raise sqlite3.DatabaseError(f"the {kind} issue was stored without an id")
    return issue_id


# --------------------------------------------------------------------------- negative audit (v1)
#
# An additive, repair-owned layer that re-examines concluded intents and, for a negative whose coverage the AI judge
# finds unearned, attaches one advisory hint. It reuses the Repair gates (apply mode, the per-project switch, the owner
# code) and writes only its own `negative_audits` ledger and `intent_issues` rows — never a core table. The structural
# steps here read counts and graph shape only (I5/I6); the negative-vs-finding and earned-vs-unearned judgement is the
# agent's, never a rule in this file. See docs/specs/negative-audit.md.

_NA_CANDIDATES_SQL = (
    "SELECT i.project_id AS project_id, i.id AS intent_id, i.description AS description,"
    " i.to_fact_id AS to_fact_id, i.created_at AS created_at, i.concluded_at AS concluded_at,"
    " (SELECT COUNT(*) FROM intent_sources s WHERE s.project_id = i.project_id AND s.fact_id = i.to_fact_id)"
    " AS downstream_count,"
    " (SELECT r.run_id FROM repair_runs r WHERE r.project_id = i.project_id AND r.intent_id = i.id"
    " ORDER BY r.registered_at DESC, r.run_id DESC LIMIT 1) AS run_id,"
    " (SELECT r.cli_type FROM repair_runs r WHERE r.project_id = i.project_id AND r.intent_id = i.id"
    " ORDER BY r.registered_at DESC, r.run_id DESC LIMIT 1) AS cli_type"
    " FROM intents i JOIN projects p ON p.id = i.project_id"
    " LEFT JOIN negative_audits na ON na.project_id = i.project_id AND na.intent_id = i.id"
    " WHERE p.status = 'active' AND p.repair_enabled != 0"
    " AND i.to_fact_id IS NOT NULL AND i.to_fact_id NOT IN ('goal', 'origin')"
    " AND na.intent_id IS NULL"
    " ORDER BY i.project_id, i.created_at, i.id"
)

_NA_SOURCES_SQL = (
    "SELECT s.project_id AS project_id, s.intent_id AS intent_id, s.fact_id AS fact_id"
    " FROM intent_sources s"
    " JOIN intents i ON i.id = s.intent_id AND i.project_id = s.project_id"
    " JOIN projects p ON p.id = s.project_id"
    " LEFT JOIN negative_audits na ON na.project_id = s.project_id AND na.intent_id = s.intent_id"
    " WHERE p.status = 'active' AND p.repair_enabled != 0"
    " AND i.to_fact_id IS NOT NULL AND i.to_fact_id NOT IN ('goal', 'origin')"
    " AND na.intent_id IS NULL"
    " ORDER BY s.project_id, s.intent_id, s.fact_id"
)


def negative_audit_candidates(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """Concluded intents eligible for a Negative Audit: of an active project whose Repair switch is on, excluding the
    completion intent and seed facts (to_fact_id 'goal'/'origin', spec 4) and any intent already in the
    `negative_audits` ledger (N=1). Read-only.

    Each row carries structural ordering proxies only — no worker output is read as a rule (I5/I6): `downstream_count`
    (0 ⇒ the produced fact is a graph leaf, a likelier dead-end negative), the newest repair `run_id` for the intent if
    any (to find a transcript copy) and that same run's `cli_type` (so the agent knows which transcript parser applies —
    a property of the run, not of the intent's `worker` claim), and the age. The goal (`description`), the produced-fact
    id and the source-fact ids (`from`) are returned so the agent can ground the judge; negative-ness itself is the
    judge's call, never this query's.
    """
    rows = conn.execute(_NA_CANDIDATES_SQL).fetchall()
    if not rows:
        return []
    sources: dict[tuple[str, str], list[str]] = {}
    for source in conn.execute(_NA_SOURCES_SQL).fetchall():
        sources.setdefault((source["project_id"], source["intent_id"]), []).append(source["fact_id"])
    return [
        {
            "project_id": row["project_id"],
            "intent_id": row["intent_id"],
            "description": row["description"],
            "from": sources.get((row["project_id"], row["intent_id"]), []),
            "to_fact_id": row["to_fact_id"],
            "run_id": row["run_id"],
            "cli_type": row["cli_type"],
            "downstream_count": row["downstream_count"],
            "created_at": row["created_at"],
            "concluded_at": row["concluded_at"],
        }
        for row in rows
    ]


def _negative_audit_blocked(conn: sqlite3.Connection, project_id: str, intent_id: str) -> bool:
    """Whether a Negative Audit write for this intent must be a no-op: NA not live, the project gone / not active /
    switch off, the intent gone / not a concluded intent that produced a non-seed fact, or the intent already audited
    (N=1). Read in the caller's BEGIN IMMEDIATE transaction, so this decision and the write that follows are atomic.
    """
    if repair_settings.current().negative_audit_mode != "live":
        return True
    project = conn.execute("SELECT status, repair_enabled FROM projects WHERE id = ?", (project_id,)).fetchone()
    if project is None or project["status"] != "active" or not bool(project["repair_enabled"]):
        return True
    intent = conn.execute(
        "SELECT to_fact_id FROM intents WHERE id = ? AND project_id = ?", (intent_id, project_id)
    ).fetchone()
    if intent is None or intent["to_fact_id"] is None or intent["to_fact_id"] in ("goal", "origin"):
        return True
    audited = conn.execute(
        "SELECT 1 FROM negative_audits WHERE project_id = ? AND intent_id = ?", (project_id, intent_id)
    ).fetchone()
    return audited is not None


def _negative_audit_slot_free(conn: sqlite3.Connection, project_id: str) -> bool:
    """Whether a new open NA hint fits the caps (spec 7, I8): no open hint in this project yet, and fewer than the
    global ceiling open across all projects. Counted in the caller's BEGIN IMMEDIATE transaction, so two sweeps can
    never both take the last slot.
    """
    per_project = conn.execute(
        "SELECT COUNT(*) FROM negative_audits WHERE project_id = ? AND state = 'hinted'", (project_id,)
    ).fetchone()[0]
    if per_project >= NA_PER_PROJECT_OPEN_CAP:
        return False
    total = conn.execute("SELECT COUNT(*) FROM negative_audits WHERE state = 'hinted'").fetchone()[0]
    return total < NA_GLOBAL_OPEN_CAP


def record_negative_audit(
    conn: sqlite3.Connection,
    *,
    project_id: str,
    intent_id: str,
    run_id: str | None,
    verdict: str,
    is_negative: bool,
    gap: str | None,
    now: str,
) -> dict[str, Any]:
    """Record the judge's verdict for one concluded intent in the caller's BEGIN IMMEDIATE transaction (spec 7). Live
    mode only; the gates and N=1 are re-checked here, so two sweeps can never both pass a cap. Writes the
    `negative_audits` ledger row and, for an unearned negative that wins a free per-project and global slot, one
    `intent_issues` hint (kind `negative_audit`). A cap miss is not an error: the intent is recorded as `inconclusive`,
    so N=1 still advances and the pool drains, simply without a hint this round. A reported finding (is_negative false)
    is always `earned` — never hinted (trust positives, I7) — whatever the verdict field says.
    """
    if _negative_audit_blocked(conn, project_id, intent_id):
        return {"recorded": False, "state": "", "hinted": False, "issue": None}

    state = {"earned": "earned", "unearned": "hinted", "inconclusive": "inconclusive"}.get(verdict, "inconclusive")
    if not is_negative:
        state = "earned"
    issue: dict[str, Any] | None = None
    issue_id: int | None = None
    gap_note = gap.strip()[:NA_GAP_MAX_CHARS] if (gap and gap.strip()) else None

    if state == "hinted":
        if gap_note is None or not _negative_audit_slot_free(conn, project_id):
            state = "inconclusive"  # no gap, or no free slot: record without a hint so the pool still drains
        else:
            detail = {"verdict": "suspected", "gap": gap_note}
            issue_id = _insert_issue(
                conn,
                {"project_id": project_id, "intent_id": intent_id, "run_id": run_id},
                detail,
                now,
                kind=NEGATIVE_AUDIT,
            )
            issue = {
                "id": issue_id,
                "kind": NEGATIVE_AUDIT,
                "run_id": run_id,
                "detail": detail,
                "created_at": now,
                "updated_at": now,
            }

    conn.execute(
        "INSERT INTO negative_audits"
        " (project_id, intent_id, state, verdict, gap, issue_id, run_id, mode, created_at, updated_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, 'live', ?, ?)",
        (
            project_id,
            intent_id,
            state,
            verdict,
            gap_note if state == "hinted" else None,
            issue_id,
            run_id,
            now,
            now,
        ),
    )
    return {"recorded": True, "state": state, "hinted": state == "hinted", "issue": issue}


def clear_negative_audit(conn: sqlite3.Connection, *, project_id: str, intent_id: str, now: str) -> bool:
    """Owner action (spec 8): clear an open NA hint. Deletes the linked `intent_issues` row (the badge disappears) and
    marks the ledger row `cleared`, which frees the per-project and global slots for the next sweep. N=1 is preserved —
    the cleared row stays, so the intent is never re-audited. Only an open ('hinted') row is cleared; returns whether a
    row was cleared. Runs in the caller's BEGIN IMMEDIATE transaction.
    """
    row = conn.execute(
        "SELECT issue_id, state FROM negative_audits WHERE project_id = ? AND intent_id = ?", (project_id, intent_id)
    ).fetchone()
    if row is None or row["state"] != "hinted":
        return False
    if row["issue_id"] is not None:
        conn.execute(
            "DELETE FROM intent_issues WHERE id = ? AND project_id = ? AND kind = ?",
            (row["issue_id"], project_id, NEGATIVE_AUDIT),
        )
    conn.execute(
        "UPDATE negative_audits SET state = 'cleared', issue_id = NULL, gap = NULL, updated_at = ?"
        " WHERE project_id = ? AND intent_id = ?",
        (now, project_id, intent_id),
    )
    return True


def _record_not_reviewed(
    conn: sqlite3.Connection,
    run: RowLike,
    window: Window,
    now: datetime,
    *,
    alive_at: datetime,
    agent_seen_before: datetime | None,
) -> bool:
    """Insert the server's not-reviewed record and, only if that row was new, its issue.

    The record carries the server's mode as an agent review does: "shadow" as in Phase 2, or "apply" in apply mode,
    never applied (spec 8.1). With an owner code configured, its issue leaves out display_truncated and is marked
    texts_hidden; the record keeps it.
    """
    run_ended = run["ended_at"] is not None
    why = "agent_seen" if agent_seen_before is not None and agent_seen_before >= window.opens else "agent_not_seen"
    detail = {
        "decision": "not_reviewed",
        "mode": "apply" if repair_settings.current().apply_mode else "shadow",
        "applied": False,
        **_snapshot(run, window, alive_at),
        "display_truncated": False,
        "why": why,
        "agent_last_seen_at": format_time(agent_seen_before) if agent_seen_before is not None else None,
        "run_ended": run_ended,
    }
    created_at = format_time(now)
    cursor = conn.execute(
        "INSERT INTO repair_reviews (run_id, window_no, review_id, source, decision, detail_json, created_at)"
        " VALUES (?, ?, 'server', 'server', 'not_reviewed', ?, ?) ON CONFLICT (run_id, window_no) DO NOTHING",
        (run["run_id"], window.number, json.dumps(detail, ensure_ascii=False), created_at),
    )
    if cursor.rowcount == 0:
        return False
    # The ending and its stamping came before this window step, so a record of an ended run is stamped here.
    issue_detail = {**detail, **end_stamp(run)} if run_ended else detail
    issue_id = _insert_issue(conn, run, issue_texts(issue_detail), created_at)
    conn.execute(
        "UPDATE repair_reviews SET issue_id = ? WHERE run_id = ? AND window_no = ?",
        (issue_id, run["run_id"], window.number),
    )
    log_after_commit(
        "repair window not reviewed run=%s project=%s intent=%s window=%s why=%s",
        run["run_id"],
        run["project_id"],
        run["intent_id"],
        window.number,
        why,
    )
    return True


# --------------------------------------------------------------------------- the dispatcher's /end


def end_run(
    conn: sqlite3.Connection,
    run_id: str,
    body: RunEndRequest,
    *,
    now: datetime,
    agent_seen_before: datetime | None,
) -> sqlite3.Row | None:
    """Apply one of the dispatcher's /end calls, then sweep. None if the run is not found (404 run_not_found).

    The first /end on an open run ends it: ended_at now, end_reason dispatcher, last_alive_at the reported exit
    time (not before started_at), the reported fields, and the intent's fact if it has concluded. On a run that the
    sweep or a supersede ended first, the first exit report keeps ended_at and end_reason but corrects
    last_alive_at, because the dispatcher's exit time is the truth, and applies the not-reviewed rule once more.
    Later calls fill only empty fields. Every change of last_alive_at or the outcome re-stamps the run's issues.
    /end does not check the switch.

    Phase 3 (spec 7.5), on an exit report: applied_version takes the reported one when it is higher, one above the
    run's version being ignored rather than refused, which would lose the end; the stored report carries each of the
    two new fields only when the request does, so a forward-path run's is Phase 2's; and deadline_overrun true records
    the run's repair_overrun issue once. Every /end recomputes the apply status of the run's extension (spec 6.4).
    """
    run = find_run(conn, run_id)
    if run is None:
        return None
    exit_reported = bool(body.model_fields_set & EXIT_REPORT_FIELDS)
    started = _required_time(run["started_at"])
    exited_at = format_time(max(now - timedelta(seconds=round(body.exited_seconds_ago or 0)), started))
    report = json.dumps(_exit_report(body)) if exit_reported else None
    fact_id = run["intent_to_fact_id"]
    changed_at = format_time(now)
    if run["ended_at"] is None:
        conn.execute(
            "UPDATE repair_runs SET state = 'ended', ended_at = ?, end_reason = 'dispatcher', last_alive_at = ?,"
            " outcome = ?, outcome_json = ?, fact_id = COALESCE(fact_id, ?), updated_at = ?"
            " WHERE run_id = ? AND ended_at IS NULL",
            (changed_at, exited_at, body.outcome, report, fact_id, changed_at, run_id),
        )
        stamp_run_issues(conn, run_id, now)
    else:
        fills_report = report is not None and run["outcome_json"] is None
        # The dispatcher's first exit report on a run that the sweep or a supersede ended.
        corrects_exit = fills_report and run["end_reason"] != "dispatcher"
        stores_outcome = body.outcome is not None and run["outcome"] is None
        fills_fact = fact_id is not None and run["fact_id"] is None
        if fills_report or stores_outcome or fills_fact:
            conn.execute(
                "UPDATE repair_runs SET last_alive_at = ?, outcome = COALESCE(outcome, ?),"
                " outcome_json = COALESCE(outcome_json, ?), fact_id = COALESCE(fact_id, ?), updated_at = ?"
                " WHERE run_id = ?",
                (
                    exited_at if corrects_exit else run["last_alive_at"],
                    body.outcome,
                    report,
                    fact_id,
                    changed_at,
                    run_id,
                ),
            )
        if corrects_exit or stores_outcome:
            stamp_run_issues(conn, run_id, now)
        if corrects_exit:
            corrected = find_run(conn, run_id)
            if corrected is not None:
                settle_window(conn, corrected, now, agent_seen_before, again=True)
    if exit_reported and body.applied_version is not None and body.applied_version <= run["version"]:
        raise_applied_version(conn, run_id, body.applied_version, now)
    recompute_apply_status(conn, run_id, now)
    ended = find_run(conn, run_id)
    if ended is not None:
        log_after_commit(
            "repair run ended run=%s project=%s intent=%s reason=%s outcome=%s",
            run_id,
            ended["project_id"],
            ended["intent_id"],
            ended["end_reason"],
            ended["outcome"],
        )
    if exit_reported and body.deadline_overrun is True:
        record_overrun(conn, run_id, now)
    sweep(conn, now, agent_seen_before)
    return find_run(conn, run_id)


def _exit_report(body: RunEndRequest) -> dict[str, Any]:
    """An exit report as outcome_json stores it: Phase 2's three fields, then Phase 3's applied_version and
    deadline_overrun, each only when the request carries a value (spec 7.5), as the dispatcher sent it.
    """
    report: dict[str, Any] = {"timed_out": body.timed_out, "cancelled": body.cancelled, "returncode": body.returncode}
    if body.applied_version is not None:
        report["applied_version"] = body.applied_version
    if body.deadline_overrun is not None:
        report["deadline_overrun"] = body.deadline_overrun
    return report


# --------------------------------------------------------------------------- the applied version and the apply status

# The apply statuses of an extension that the apply step granted (spec 6.4), which the run's row decides from then on.
# A refused extend keeps "refused".
GRANTED_STATUSES: frozenset[str] = frozenset({"granted", "applied", "not_delivered"})
# A run whose exit report says it timed out this close to the deadline it had before an extension ended at that
# deadline, so its wrapper never took the granted line, written too late: such a run ends within about 17 s after it,
# and a run that took its extension ends a slice later or by itself (spec 6.4).
EARLIER_DEADLINE_BEFORE_SECONDS = 10
EARLIER_DEADLINE_AFTER_SECONDS = 30


def raise_applied_version(conn: sqlite3.Connection, run_id: str, reported: int, now: datetime) -> bool:
    """applied_version = max(applied_version, reported), for a version that the caller has checked is at most the run's;
    True if it rose. The caller recomputes the apply status.
    """
    cursor = conn.execute(
        "UPDATE repair_runs SET applied_version = ?, updated_at = ? WHERE run_id = ? AND applied_version < ?",
        (reported, format_time(now), run_id, reported),
    )
    return cursor.rowcount > 0


def _ended_at_earlier_deadline(run: RowLike, previous_deadline_at: object) -> bool:
    """Whether the run's exit report says it timed out from 10 s before `previous_deadline_at` to 30 s after it. Its
    exit time is last_alive_at, which an exit report sets, or corrects on a run that the sweep or a supersede ended
    first, to /end's receive time minus exited_seconds_ago: both times are the server's.
    """
    report = _loads_object(run["outcome_json"])
    if report is None or report.get("timed_out") is not True:
        return False
    exited = parse_time(run["last_alive_at"])
    previous = parse_time(previous_deadline_at)
    if exited is None or previous is None:
        return False
    earliest = previous - timedelta(seconds=EARLIER_DEADLINE_BEFORE_SECONDS)
    latest = previous + timedelta(seconds=EARLIER_DEADLINE_AFTER_SECONDS)
    return earliest <= exited <= latest


def apply_status(run: RowLike, granted_version: int, previous_deadline_at: object) -> str:
    """The status of an extension granted at `granted_version`, from the run's row (spec 6.4).

    While the run is open: applied once a sync or /end has reported that version written (its applied_version), else
    granted. Once it has ended: not_delivered if that version was never reported written, or if its exit report says
    it timed out at the deadline it had before, previous_deadline_at (from 10 s before it to 30 s after it); otherwise
    applied: it timed out a slice later, finished by itself, was cancelled, or ended with no exit report.
    """
    written = int(run["applied_version"]) >= granted_version
    if run["ended_at"] is None:
        return "applied" if written else "granted"
    if not written or _ended_at_earlier_deadline(run, previous_deadline_at):
        return "not_delivered"
    return "applied"


def recompute_apply_status(conn: sqlite3.Connection, run_id: str, now: datetime) -> int:
    """Recompute, from the run's row, the apply status of every extension granted to it, in the review's stored detail
    and in its issue (spec 6.4); returns how many reviews changed.

    Called inside the transaction that changes the run's applied_version or ends it: a sync, every /end, and every
    ending of the sweep or of a supersede (end_open_run). A granted review's stored detail holds its apply_status,
    granted_version and previous_deadline_at, as the apply step writes them; any other review, a refused extend among
    them, and a detail that cannot be read, are left as they are. A run with no granted extension, as every run in
    shadow mode, has its reviews read and nothing written.
    """
    run = conn.execute(
        "SELECT applied_version, ended_at, last_alive_at, outcome_json FROM repair_runs WHERE run_id = ?", (run_id,)
    ).fetchone()
    if run is None:
        return 0
    reviews = conn.execute(
        "SELECT window_no, issue_id, detail_json FROM repair_reviews"
        " WHERE run_id = ? AND source = 'agent' AND decision = 'extend' ORDER BY window_no",
        (run_id,),
    ).fetchall()
    changed = 0
    for review in reviews:
        detail = _loads_object(review["detail_json"]) or {}
        current = detail.get("apply_status")
        granted_version = detail.get("granted_version")
        if not (isinstance(current, str) and current in GRANTED_STATUSES):
            continue
        if not isinstance(granted_version, int) or isinstance(granted_version, bool):
            continue
        status = apply_status(run, granted_version, detail.get("previous_deadline_at"))
        if status == current:
            continue
        conn.execute(
            "UPDATE repair_reviews SET detail_json = ? WHERE run_id = ? AND window_no = ?",
            (json.dumps({**detail, "apply_status": status}, ensure_ascii=False), run_id, review["window_no"]),
        )
        _set_issue_apply_status(conn, run_id, review["issue_id"], status, now)
        changed += 1
    return changed


def _set_issue_apply_status(
    conn: sqlite3.Connection, run_id: str, issue_id: int | None, status: str, now: datetime
) -> None:
    """The review's issue takes the apply status of its stored detail; an issue that cannot be read stays as it is."""
    if issue_id is None:
        return
    issue = conn.execute(
        "SELECT detail_json FROM intent_issues WHERE id = ? AND run_id = ? AND kind = ?",
        (issue_id, run_id, REPAIR_REVIEW),
    ).fetchone()
    detail = _loads_object(issue["detail_json"]) if issue is not None else None
    if detail is None or detail.get("apply_status") == status:
        return
    conn.execute(
        "UPDATE intent_issues SET detail_json = ?, updated_at = ? WHERE id = ?",
        (json.dumps({**detail, "apply_status": status}, ensure_ascii=False), format_time(now), issue_id),
    )


# --------------------------------------------------------------------------- the seal and the overrun

# The kind of the intent issue recorded once per run when the dispatcher stopped waiting for its execute at the granted
# deadline plus its bound (spec 8.3): the run's wrapper or deadline file was tampered with, or its process is stuck.
REPAIR_OVERRUN = "repair_overrun"


def seal_run(conn: sqlite3.Connection, run_id: str, version: int, now: datetime) -> bool:
    """Seal an open, running run (spec 6.2, 7.4); True if this call sealed it, False if it was sealed already. The
    version does not change: it counts changes of the deadline. A sealed run is not listed for review, a review of it
    is refused (check 6a), and it lapses and ends as a running run does.
    """
    cursor = conn.execute(
        "UPDATE repair_runs SET state = 'sealed', updated_at = ? WHERE run_id = ? AND ended_at IS NULL"
        " AND state = 'running'",
        (format_time(now), run_id),
    )
    if cursor.rowcount == 0:
        return False
    log_after_commit("repair run sealed run=%s version=%s", run_id, version)
    return True


def record_overrun(conn: sqlite3.Connection, run_id: str, now: datetime) -> bool:
    """Record the run's repair_overrun issue (spec 8.3), unless it has one; True if this call recorded it. Its detail is
    the run's deadline, start, budget, slices and applied version when /end reported the overrun.
    """
    run = conn.execute(
        "SELECT run_id, project_id, intent_id, started_at, budget_seconds, deadline_at, slices_used, applied_version"
        " FROM repair_runs WHERE run_id = ?",
        (run_id,),
    ).fetchone()
    if run is None:
        return False
    recorded = conn.execute(
        "SELECT 1 FROM intent_issues WHERE project_id = ? AND intent_id = ? AND run_id = ? AND kind = ?",
        (run["project_id"], run["intent_id"], run_id, REPAIR_OVERRUN),
    ).fetchone()
    if recorded is not None:
        return False
    detail = {
        "deadline_at": run["deadline_at"],
        "run_started_at": run["started_at"],
        "budget_seconds": run["budget_seconds"],
        "slices_used": run["slices_used"],
        "applied_version": run["applied_version"],
    }
    _insert_issue(conn, run, detail, format_time(now), kind=REPAIR_OVERRUN)
    log_after_commit("repair run overrun recorded run=%s", run_id)
    return True


# --------------------------------------------------------------------------- agent reviews

_DROPPED_CATEGORIES = frozenset({"Cc", "Cf"})
_LONE_SURROGATE = re.compile(r"[\ud800-\udfff]")
REPLACEMENT_CHARACTER = "�"


def replace_lone_surrogates(value: Any) -> Any:
    """`value` with each lone surrogate in its strings, dict keys included, replaced by U+FFFD, one for one.

    A JSON body may hold the escape of half a surrogate pair, such as \\ud83d: JSON.stringify writes one for a string
    cut between the two halves, as a transcript excerpt can be. json.loads reads it back as a lone surrogate, which no
    UTF-8 text can hold, so storing, hashing or answering with it would fail. Lengths do not change, so no limit does.
    """
    if isinstance(value, str):
        return _LONE_SURROGATE.sub(REPLACEMENT_CHARACTER, value) if _LONE_SURROGATE.search(value) else value
    if isinstance(value, dict):
        return {replace_lone_surrogates(key): replace_lone_surrogates(item) for key, item in value.items()}
    if isinstance(value, list):
        return [replace_lone_surrogates(item) for item in value]
    return value


def clean_text(value: str | None) -> str:
    """Fold whitespace runs to one space and drop Unicode categories Cc and Cf (bidi overrides, zero-width marks).

    Whitespace is folded first, so a line break between two words leaves a space between them.
    """
    if not value:
        return ""
    kept = [
        " " if char.isspace() else char
        for char in value
        if char.isspace() or unicodedata.category(char) not in _DROPPED_CATEGORIES
    ]
    return " ".join("".join(kept).split())


# The id rule of spec 8.7, which a name must match in full to be shown in a log line.
LOGGABLE_NAME_PATTERN = r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}"


def loggable_name(value: object) -> str:
    """A name as a repair log line shows it: the name if it fully matches the id rule, else "-".

    For the worker of a register and of a supersede (spec 6.1, 12). A worker name has no rule of its own, so the
    request model takes any 1 to 128 characters, and register accepts it while the intent's claim is NULL, so it may
    match nothing in the database. Shown as sent, a line break or an escape sequence in it would write a forged line
    into the server log.
    """
    if isinstance(value, str) and re.fullmatch(LOGGABLE_NAME_PATTERN, value) is not None:
        return value
    return "-"


# --------------------------------------------------------------------------- the texts of an issue (spec 8)


def display_texts(
    reason: str, evidence: list[str], next_step: str | None, fallback: str | None, model: str | None
) -> dict[str, Any]:
    """The display copies of a review's cleaned texts, in Phase 2's issue order: the reason, at most four evidence
    items and the next step cut to their display lengths, whether anything was cut, the fallback, and the model cut to
    its display length. Phase 2's issue, the owner's details (spec 7.9) and the restore of hidden texts (spec 8.2) all
    take them from here.
    """
    shown_evidence = evidence[:DISPLAY_EVIDENCE_MAX_ITEMS]
    display_truncated = (
        len(reason) > DISPLAY_REASON_MAX_CHARS
        or len(evidence) > DISPLAY_EVIDENCE_MAX_ITEMS
        or any(len(item) > DISPLAY_EVIDENCE_MAX_CHARS for item in shown_evidence)
        or (next_step is not None and len(next_step) > DISPLAY_NEXT_STEP_MAX_CHARS)
    )
    return {
        "reason": reason[:DISPLAY_REASON_MAX_CHARS],
        "evidence": [item[:DISPLAY_EVIDENCE_MAX_CHARS] for item in shown_evidence],
        "next_step": next_step[:DISPLAY_NEXT_STEP_MAX_CHARS] if next_step is not None else None,
        "display_truncated": display_truncated,
        "fallback": fallback,
        "model": model[:DISPLAY_MODEL_MAX_CHARS] if model is not None else None,
    }


def stored_display_texts(stored: Mapping[str, Any] | None) -> dict[str, Any]:
    """The display copies of an agent review's texts, cut from its stored detail (repair_reviews.detail_json) as
    Phase 2's issue cuts them. A detail that cannot be read (None), or a text of the wrong type in it, gives empty
    texts: an empty reason, no evidence, and no next step, fallback or model.
    """
    stored = stored or {}
    reason, evidence, next_step = stored.get("reason"), stored.get("evidence"), stored.get("next_step")
    fallback, model = stored.get("fallback"), stored.get("model")
    return display_texts(
        reason if isinstance(reason, str) else "",
        [item for item in evidence if isinstance(item, str)] if isinstance(evidence, list) else [],
        next_step if isinstance(next_step, str) else None,
        fallback if isinstance(fallback, str) else None,
        model if isinstance(model, str) else None,
    )


def owner_code_configured() -> bool:
    """Whether an owner code is configured, ready or unusable (spec 4.2, 8.1): then a repair_review issue keeps only the
    decision and its timing, and the texts are the owner's.
    """
    return repair_owner.state() != "not_configured"


def _without_texts(detail: Mapping[str, Any]) -> dict[str, Any]:
    """An issue's detail without the owner-only keys, marked texts_hidden (spec 8.1, 8.2)."""
    return {**{key: value for key, value in detail.items() if key not in OWNER_ONLY_KEYS}, TEXTS_HIDDEN: True}


def issue_texts(detail: dict[str, Any]) -> dict[str, Any]:
    """The detail of a new repair_review issue as it is stored: as it is without an owner code configured (Phase 2's
    keys); with one configured, ready or unusable, without the owner-only keys and marked texts_hidden (spec 8.1).
    """
    return _without_texts(detail) if owner_code_configured() else detail


def _with_texts(detail: Mapping[str, Any], texts: Mapping[str, Any]) -> dict[str, Any]:
    """A hidden issue's detail with its owner-only keys back where Phase 2's issue holds them, right after
    slices_used, and without the texts_hidden mark (spec 8.2).
    """
    restored: dict[str, Any] = {}
    for key, value in detail.items():
        if key == TEXTS_HIDDEN or key in OWNER_ONLY_KEYS:
            continue
        restored[key] = value
        if key == "slices_used":
            restored.update(texts)
    if "slices_used" not in restored:
        restored.update(texts)
    return restored


# --------------------------------------------------------------------------- the apply step (spec 7.2)


@dataclass(frozen=True)
class ApplyResult:
    """What the apply step made of a review: the server's mode when it was recorded, whether its run changed (only a
    granted extension), and the keys its stored detail and issue gain: the apply status, with what refused it, or, for
    a grant, the version it made, the deadline before it, and the run's new deadline and slices (spec 6.4).
    """

    mode: str
    applied: bool = False
    marks: tuple[tuple[str, Any], ...] = ()

    def status(self) -> dict[str, Any]:
        return dict(self.marks)


def apply_step(conn: sqlite3.Connection, run: RowLike, body: ReviewRequest, now: datetime) -> ApplyResult:
    """Decide a review that passed every check of its post, in its BEGIN IMMEDIATE transaction (spec 7.2), and make a
    grant's guarded UPDATE there.

    Shadow mode: nothing (Phase 2). A continue: nothing to apply. Otherwise the first rule of _apply_refusal that fails
    refuses it, and nothing changes; when every rule holds, the run's deadline moves by the run's own slice, its
    version and slices_used go up by one, in an UPDATE guarded by the version read in this transaction. Every limit is
    counted inside this transaction, so two reviews can never both pass one. record_agent_review calls it first and
    stores the review with its result in the same transaction, so a failure there rolls the extension back with the
    review and its issue, and the guard's refusal, `changed`, is what the review records.
    """
    settings = repair_settings.current()
    if not settings.apply_mode:
        return ApplyResult("shadow")
    if body.decision == "continue":
        return ApplyResult("apply")
    refused_by = _apply_refusal(conn, run, body, settings, now)
    if refused_by is None:
        granted = _grant(conn, run, now)
        if granted is not None:
            return ApplyResult("apply", applied=True, marks=granted)
        refused_by = "changed"  # the guard: unreachable under BEGIN IMMEDIATE
    return ApplyResult("apply", marks=(("apply_status", "refused"), ("refused_by", refused_by)))


def _apply_refusal(
    conn: sqlite3.Connection,
    run: RowLike,
    body: ReviewRequest,
    settings: repair_settings.RepairSettings,
    now: datetime,
) -> str | None:
    """The first of spec 7.2's apply rules that refuses an extend or a detach, in their order, or None."""
    if body.decision == "detach":
        return "detach_not_enabled"  # Phase 4
    if body.reviewer_pinned is not True:
        return "reviewer_not_pinned"
    if run["ceiling_seconds"] is None:
        return "not_on_wrapper_path"  # the run cannot take a new deadline
    if int(run["slices_used"]) >= settings.effective_max_extensions_per_run:
        return "limit_per_run"
    # Every attempt of the intent registered while Repair was on, ended ones included (repair_runs_by_intent).
    used = conn.execute(
        "SELECT COALESCE(SUM(slices_used), 0) FROM repair_runs WHERE project_id = ? AND intent_id = ?",
        (run["project_id"], run["intent_id"]),
    ).fetchone()[0]
    if used >= settings.effective_max_extensions_per_intent:
        return "limit_per_intent"
    # An extended run holds its place while its row is open and, once ended, until 60 s past its granted deadline,
    # whatever ended it: its process can outlive its row.
    held_until = format_time(now - timedelta(seconds=EXTENDED_RUN_HOLD_SECONDS))
    extended = conn.execute(
        "SELECT COUNT(*) FROM repair_runs WHERE slices_used > 0 AND (ended_at IS NULL OR deadline_at > ?)",
        (held_until,),
    ).fetchone()[0]
    if extended >= settings.effective_max_extended_runs:
        return "limit_extended_runs"
    deadline = _required_time(run["deadline_at"]) + timedelta(seconds=run_slice_seconds(run))
    ceiling = _required_time(run["started_at"]) + timedelta(seconds=int(run["ceiling_seconds"]))
    if deadline > ceiling:
        return "limit_ceiling"
    return None


def _grant(conn: sqlite3.Connection, run: RowLike, now: datetime) -> tuple[tuple[str, Any], ...] | None:
    """The grant's UPDATE: the deadline one slice of the run's own later, the version and slices_used one higher,
    guarded by the run's version, its being open and its state. Its marks, or None if it changed no row.
    """
    previous = run["deadline_at"]
    deadline = format_time(_required_time(previous) + timedelta(seconds=run_slice_seconds(run)))
    cursor = conn.execute(
        "UPDATE repair_runs SET deadline_at = ?, version = version + 1, slices_used = slices_used + 1, updated_at = ?"
        " WHERE run_id = ? AND version = ? AND ended_at IS NULL AND state = 'running'",
        (deadline, format_time(now), run["run_id"], run["version"]),
    )
    if cursor.rowcount != 1:
        return None
    return (
        ("apply_status", "granted"),
        ("granted_version", int(run["version"]) + 1),
        ("previous_deadline_at", previous),
        ("deadline_at", deadline),
        ("slices_used", int(run["slices_used"]) + 1),
    )


def record_agent_review(
    conn: sqlite3.Connection, run: RowLike, body: ReviewRequest, now: datetime
) -> tuple[sqlite3.Row, IntentIssue]:
    """Decide an agent review that passed every check of its post with the apply step, then store it, with its display
    issue, and settle the window, all in the caller's transaction (spec 7.2).

    The full cleaned texts, the digest with its SHA-256 and the raw output go to repair_reviews; the issue gets the
    short display copies, or, with an owner code configured, ready or unusable, only the decision and its timing
    (spec 8.1). Both carry the server's mode and the apply step's result, and an extend's slice, the run's own. Shadow
    mode: the decision is recorded and never applied, so the run's deadline, version, slices and state do not change,
    whatever the decision, and the review is stored and logged as in Phase 2. `run` is the row read before the apply
    step, so the review's timing is the run's when it was reviewed; a grant's marks give the new deadline and slices.
    """
    applied = apply_step(conn, run, body, now)
    window = current_window(run)
    reason = clean_text(body.reason)
    evidence = [item for item in (clean_text(text) for text in body.evidence) if item]
    next_step = clean_text(body.next_step) or None
    model = clean_text(body.model) or None
    snapshot = _snapshot(run, window, now)
    stored: dict[str, Any] = {
        "decision": body.decision,
        "mode": applied.mode,
        "applied": applied.applied,
        **snapshot,
        "reason": reason,
        "evidence": evidence,
        "next_step": next_step,
        "fallback": body.fallback,
        "model": model,
        "expected_version": body.expected_version,
        "digest_elapsed_seconds": body.digest_elapsed_seconds,
        "transcript_cut_seconds": body.transcript_cut_seconds,
    }
    display: dict[str, Any] = {
        "decision": body.decision,
        "mode": applied.mode,
        "applied": applied.applied,
        **snapshot,
        **display_texts(reason, evidence, next_step, body.fallback, model),
    }
    if body.decision == "extend":
        # The slice a grant adds to this run (spec 8.1), in either mode, whatever the setting is now.
        slice_seconds = run_slice_seconds(run)
        stored["slice_seconds"] = slice_seconds
        display["slice_seconds"] = slice_seconds
    status = applied.status()
    stored.update(status)
    display.update(status)
    if run["ended_at"] is not None:
        display.update(end_stamp(run))
    display = issue_texts(display)
    created_at = format_time(now)
    issue_id = _insert_issue(conn, run, display, created_at)
    digest_sha256 = hashlib.sha256(body.digest.encode("utf-8")).hexdigest() if body.digest is not None else None
    conn.execute(
        "INSERT INTO repair_reviews (run_id, window_no, review_id, source, decision, issue_id, detail_json, digest,"
        " digest_sha256, raw_output, created_at) VALUES (?, ?, ?, 'agent', ?, ?, ?, ?, ?, ?, ?)",
        (
            run["run_id"],
            window.number,
            body.review_id,
            body.decision,
            issue_id,
            json.dumps(stored, ensure_ascii=False),
            body.digest,
            digest_sha256,
            body.raw_output,
            created_at,
        ),
    )
    _mark_settled(conn, run["run_id"], window.number, now)
    _log_review(run, window.number, body, applied)
    review = conn.execute(
        "SELECT * FROM repair_reviews WHERE run_id = ? AND window_no = ?", (run["run_id"], window.number)
    ).fetchone()
    issue = IntentIssue(
        id=issue_id,
        kind=REPAIR_REVIEW,
        run_id=run["run_id"],
        detail=display,
        created_at=created_at,
        updated_at=created_at,
    )
    return review, issue


def _log_review(run: RowLike, window_number: int, body: ReviewRequest, applied: ApplyResult) -> None:
    """The review's lines, once its transaction has committed (spec 7.2, 13): in shadow mode Phase 2's line, with its
    literal mode=shadow applied=false; in apply mode its own format, applied in lower case, then the extension's line
    when the apply step granted or refused it.
    """
    if applied.mode == "shadow":
        log_after_commit(
            "repair review recorded run=%s project=%s intent=%s window=%s decision=%s fallback=%s mode=shadow"
            " applied=false",
            run["run_id"],
            run["project_id"],
            run["intent_id"],
            window_number,
            body.decision,
            body.fallback,
        )
        return
    log_after_commit(
        "repair review recorded run=%s project=%s intent=%s window=%s decision=%s fallback=%s mode=apply applied=%s",
        run["run_id"],
        run["project_id"],
        run["intent_id"],
        window_number,
        body.decision,
        body.fallback,
        "true" if applied.applied else "false",
    )
    status = applied.status()
    if status.get("apply_status") == "granted":
        log_after_commit(
            "repair extension granted run=%s version=%s deadline_at=%s",
            run["run_id"],
            status["granted_version"],
            status["deadline_at"],
        )
    elif status.get("apply_status") == "refused":
        log_after_commit("repair extension refused run=%s reason=%s", run["run_id"], status["refused_by"])


# --------------------------------------------------------------------------- the owner's review details (spec 7.9)

# The agent reviews of one project, newest first.
_REVIEW_DETAILS_SQL = (
    "SELECT repair_reviews.issue_id, repair_reviews.run_id, repair_runs.intent_id, repair_reviews.window_no,"
    " repair_reviews.decision, repair_reviews.created_at, repair_reviews.detail_json"
    " FROM repair_reviews JOIN repair_runs USING (run_id)"
    " WHERE repair_runs.project_id = ? AND repair_reviews.source = 'agent'"
    " ORDER BY repair_reviews.created_at DESC, repair_reviews.rowid DESC"
)


def review_details(conn: sqlite3.Connection, project_id: str) -> list[dict[str, Any]]:
    """The agent reviews of a project as the owner reads them, newest first: each review's own columns and the display
    copies of its texts, cut from its stored detail as Phase 2's issue cuts them (a detail that cannot be read gives
    empty texts). Never the digest or the raw output, which stay behind the agent token.
    """
    return [
        {
            "issue_id": row["issue_id"],
            "run_id": row["run_id"],
            "intent_id": row["intent_id"],
            "window": row["window_no"],
            "decision": row["decision"],
            "created_at": row["created_at"],
            **stored_display_texts(_loads_object(row["detail_json"])),
        }
        for row in conn.execute(_REVIEW_DETAILS_SQL, (project_id,)).fetchall()
    ]


# --------------------------------------------------------------------------- the issue texts at a start (spec 8.2)


def hide_or_restore_issue_texts() -> None:
    """The lifespan's pass over the repair_review issues, after the start-up read of the owner code (spec 8.2).

    With an owner code configured, ready or unusable, it hides the texts of every issue that still has one, so that a
    mistyped hash file or an empty variable still keeps them out. With neither owner-code variable present, Phase 2's
    state, it puts back the texts of every issue marked texts_hidden, from their reviews' stored details. A failure
    logs one WARNING with the exception's class and the server starts; the next start tries again.
    """
    if owner_code_configured():
        _hide_issue_texts()
    else:
        _restore_issue_texts()


def _hide_issue_texts() -> None:
    """Remove the owner-only keys from every repair_review issue that still has one and mark it texts_hidden, in one
    transaction; idempotent. The full texts stay in repair_reviews.
    """
    count = 0
    try:
        with db.get_conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            changed_at: str | None = None  # the clock is read only for a write
            issues = conn.execute(
                "SELECT id, detail_json FROM intent_issues WHERE kind = ? ORDER BY id", (REPAIR_REVIEW,)
            ).fetchall()
            for issue in issues:
                detail = _loads_object(issue["detail_json"])
                if detail is None or not any(key in detail for key in OWNER_ONLY_KEYS):
                    continue
                changed_at = changed_at or format_time(server_now())
                conn.execute(
                    "UPDATE intent_issues SET detail_json = ?, updated_at = ? WHERE id = ?",
                    (json.dumps(_without_texts(detail), ensure_ascii=False), changed_at, issue["id"]),
                )
                count += 1
    except Exception as error:  # any failure: the server starts, and the next start tries again
        LOG.warning("repair issue texts not hidden error=%s", type(error).__name__)
        return
    LOG.info("repair issue texts hidden count=%s", count)


# Issues that may be marked texts_hidden: the mark's key in their JSON text. Each one found is parsed.
_MARKED_SQL = (
    "SELECT id, run_id, detail_json FROM intent_issues WHERE kind = ? AND instr(detail_json, ?) > 0 ORDER BY id"
)


def _marked(issues: list[sqlite3.Row]) -> list[tuple[sqlite3.Row, dict[str, Any]]]:
    """The issues marked texts_hidden, each with its detail."""
    marked = []
    for issue in issues:
        detail = _loads_object(issue["detail_json"])
        if detail is not None and detail.get(TEXTS_HIDDEN) is True:
            marked.append((issue, detail))
    return marked


def _restore_issue_texts() -> None:
    """Put back the texts of every issue marked texts_hidden, with neither owner-code variable present.

    A read-only transaction first: with no issue marked, as in every deployment that never had an owner code, nothing
    is written and nothing is logged. Otherwise, in one transaction, each marked issue gets back the owner-only keys
    its review's stored detail holds, an agent review's as the display copies Phase 2's issue holds, and loses the
    mark; a stored detail that cannot be read leaves its issue as it is. A WARNING says how many issues were restored,
    because the texts are readable by workers again.
    """
    pattern = f'"{TEXTS_HIDDEN}"'
    count = 0
    try:
        with db.get_conn() as conn:
            conn.execute("BEGIN")  # read only
            if not _marked(conn.execute(_MARKED_SQL, (REPAIR_REVIEW, pattern)).fetchall()):
                return
        with db.get_conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            changed_at: str | None = None  # the clock is read only for a write
            for issue, detail in _marked(conn.execute(_MARKED_SQL, (REPAIR_REVIEW, pattern)).fetchall()):
                review = conn.execute(
                    "SELECT source, detail_json FROM repair_reviews WHERE issue_id = ? AND run_id = ?",
                    (issue["id"], issue["run_id"]),
                ).fetchone()
                stored = _loads_object(review["detail_json"]) if review is not None else None
                if review is None or stored is None:
                    continue
                if review["source"] == "agent":
                    texts = stored_display_texts(stored)
                else:  # the server's not-reviewed record keeps display_truncated alone
                    texts = {key: stored[key] for key in OWNER_ONLY_KEYS if key in stored}
                changed_at = changed_at or format_time(server_now())
                conn.execute(
                    "UPDATE intent_issues SET detail_json = ?, updated_at = ? WHERE id = ?",
                    (json.dumps(_with_texts(detail, texts), ensure_ascii=False), changed_at, issue["id"]),
                )
                count += 1
    except Exception as error:  # any failure: the server starts, and the next start tries again
        LOG.warning("repair issue texts not restored error=%s", type(error).__name__)
        return
    if count:
        LOG.warning("repair issue texts restored count=%s", count)


# --------------------------------------------------------------------------- views


def review_record(row: RowLike) -> dict[str, Any]:
    """A stored review as a review post answers it (its 201, its 200 replay, and its 409s)."""
    return {
        "run_id": row["run_id"],
        "window": row["window_no"],
        "review_id": row["review_id"],
        "source": row["source"],
        "decision": row["decision"],
        "issue_id": row["issue_id"],
        "created_at": row["created_at"],
    }


def load_issue(conn: sqlite3.Connection, issue_id: int | None) -> IntentIssue | None:
    if issue_id is None:
        return None
    row = conn.execute("SELECT * FROM intent_issues WHERE id = ?", (issue_id,)).fetchone()
    if row is None:
        return None
    return IntentIssue(
        id=row["id"],
        kind=row["kind"],
        run_id=row["run_id"],
        detail=_loads_object(row["detail_json"]) or {},
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


def review_body(conn: sqlite3.Connection, review: RowLike, *, created: bool) -> dict[str, Any]:
    """The answer to a review post: the stored review and its issue, with the mode and the apply step's result stored
    with it (spec 7.2), on a replay too: "shadow" and never applied in shadow mode, as in Phase 2; applied only for a
    granted extension.
    """
    issue = load_issue(conn, review["issue_id"])
    stored = _loads_object(review["detail_json"]) or {}
    return {
        "created": created,
        "mode": "apply" if stored.get("mode") == "apply" else "shadow",
        "applied": stored.get("applied") is True,
        "review": review_record(review),
        "issue": issue.model_dump() if issue is not None else None,
    }


def _review_summary(row: RowLike) -> dict[str, Any]:
    return {
        "window": row["window_no"],
        "review_id": row["review_id"],
        "source": row["source"],
        "decision": row["decision"],
        "issue_id": row["issue_id"],
        "created_at": row["created_at"],
    }


def _stored_review(row: RowLike) -> dict[str, Any]:
    return {
        **(_loads_object(row["detail_json"]) or {}),
        "window": row["window_no"],
        "review_id": row["review_id"],
        "source": row["source"],
        "decision": row["decision"],
        "issue_id": row["issue_id"],
        "created_at": row["created_at"],
        "digest": row["digest"],
        "digest_sha256": row["digest_sha256"],
        "raw_output": row["raw_output"],
    }


def _locator(text: object) -> dict[str, Any]:
    return _loads_object(text) or {}


def _view_state(run: RowLike, deadline: datetime, now: datetime) -> str:
    if run["ended_at"] is not None:
        return "ended"
    if run["state"] != "running":
        return run["state"]
    # Live but past its deadline: today's timeout and conclude fallback are under way.
    return "over_budget" if now > deadline else "running"


def run_view(conn: sqlite3.Connection, run: RowLike, now: datetime, *, full_reviews: bool = False) -> dict[str, Any]:
    """The RunView of a run read with find_run. Times are the server's clock; elapsed and remaining are null once
    the run has ended. full_reviews gives the stored reviews (GET /repair/runs/{run_id}) instead of summaries. The
    window is the current one; the ceiling, seal margin, applied version and slice are the row's, NULL as stored.
    """
    window = current_window(run)
    started = _required_time(run["started_at"])
    deadline = _required_time(run["deadline_at"])
    live = run["ended_at"] is None
    reviews = conn.execute(
        "SELECT * FROM repair_reviews WHERE run_id = ? ORDER BY window_no", (run["run_id"],)
    ).fetchall()
    current = next((review for review in reviews if review["window_no"] == window.number), None)
    sources = conn.execute(
        "SELECT fact_id FROM intent_sources WHERE intent_id = ? AND project_id = ? ORDER BY rowid",
        (run["intent_id"], run["project_id"]),
    ).fetchall()
    return {
        "run_id": run["run_id"],
        "project_id": run["project_id"],
        "intent_id": run["intent_id"],
        "intent": {"description": run["intent_description"], "from": [source["fact_id"] for source in sources]},
        "worker": run["worker"],
        "cli_type": run["cli_type"],
        "execution": run["execution"],
        "session_id": run["session_id"],
        "locator": _locator(run["locator_json"]),
        "budget_seconds": run["budget_seconds"],
        "started_at": run["started_at"],
        "deadline_at": run["deadline_at"],
        "version": run["version"],
        "slices_used": run["slices_used"],
        "state": _view_state(run, deadline, now),
        "elapsed_seconds": max(0, _whole_seconds(now - started)) if live else None,
        "remaining_seconds": max(0, _whole_seconds(deadline - now)) if live else None,
        "window": {
            "number": window.number,
            "start_at": format_time(window.start),
            "end_at": format_time(window.end),
            "seconds": window.seconds,
            "review_opens_at": format_time(window.opens),
            "review_closes_at": format_time(window.closes),
            "review_accept_until": format_time(window.accept_until),
            "reviewable": window.reviewable,
            "review_status": review_status(run, window, current["source"] if current is not None else None, now),
        },
        "reviews": [_stored_review(review) if full_reviews else _review_summary(review) for review in reviews],
        "registered_at": run["registered_at"],
        "updated_at": run["updated_at"],
        "ended_at": run["ended_at"],
        "end_reason": run["end_reason"],
        "last_alive_at": run["last_alive_at"],
        "outcome": run["outcome"],
        "fact_id": run["fact_id"],
        "ceiling_seconds": run["ceiling_seconds"],
        "seal_margin_seconds": run["seal_margin_seconds"],
        "applied_version": run["applied_version"],
        "slice_seconds": run["slice_seconds"],
    }


def sync_view(run: RowLike, now: datetime) -> dict[str, Any]:
    """The SyncResponse of a run read with find_run (spec 7.3), which a sync, a seal and a seal's 409 stale_version
    answer: the run's state (the view state), version and deadline as the server holds them, the time left by the
    server's own clock (null once ended), its ceiling, seal margin and applied version as stored, and its current
    window.
    """
    window = current_window(run)
    deadline = _required_time(run["deadline_at"])
    live = run["ended_at"] is None
    return {
        "run_id": run["run_id"],
        "state": _view_state(run, deadline, now),
        "version": run["version"],
        "started_at": run["started_at"],
        "deadline_at": run["deadline_at"],
        "remaining_seconds": max(0, _whole_seconds(deadline - now)) if live else None,
        "seal_margin_seconds": run["seal_margin_seconds"],
        "ceiling_seconds": run["ceiling_seconds"],
        "applied_version": run["applied_version"],
        "server_time": format_time(now),
        "window": {
            "number": window.number,
            "start_at": format_time(window.start),
            "end_at": format_time(window.end),
            "review_accept_until": format_time(window.accept_until),
            "reviewable": window.reviewable,
        },
    }
