"""`RepairAgent`: the poll loop, its review threads, de-duplication and posting (spec §9.4, §9.9).

Every `poll_interval` the agent lists the live runs of switched-on projects (`GET /repair/runs`) and, for each run
and window it has not handled yet, oldest first: skips it, once, when the settings file's `projects` is a list without
its project (the list only narrows the switched-on projects; an empty list reviews none); forgets it when the run has
ended or is not reviewable; waits while its window is `pending`; starts one review on a review thread when it is
`open`; and forgets it in any other state (`late`, `reviewed`, `not_reviewed`, `closed`), so a review never starts
late. Handled keys are forgotten after 2 h. State is in memory only: after a restart a window still open is reviewed
with a new `review_id`, and one already reviewed gets `409 already_reviewed`, which is final.

The live agent reviews with the first reviewer of the settings file only (§8.3, §9.7). At most
`max_concurrent_reviews` reviews run at once, each on its own daemon thread, so one slow model call never holds up
other runs, and a call that outlives the agent's stop does not hold the process.

Posting follows §9.9's table: 201, or 200 for a replay of the same `review_id`, is done; 0, 408, 429 and 5xx (a 503
without code `token_not_configured` included) are retried after 2, 4, 8 s... while the retry starts before the post
deadline; any 409 and a 404 `run_not_found` are final; a 401, or a 503 `token_not_configured`, logs `repair agent
token rejected` once until a post succeeds again, drops the review and starts no new review for 60 s; a 422 and any
other status (a redirect included: none is followed) are final errors. A review that ends at or after the post deadline
(its model endpoint held the answer's headers, §9.7) is not posted at all: it is lost, which is fail-safe, and the
server records the window as not reviewed. Codes and field names from the server are logged only when they are plain
names, else as `other`. With `--dry-run` nothing is posted.

Every body carries the started agent's `reviewer_pinned` (Phase 3, spec §10.1), on which the server's apply step
decides whether an extend is applied. Posting does not change with it (§10.2): a 200 or 201 is done whatever its `mode`
and `applied`, and a 409 (`sealed` included) or a 422 (`expected_version_required` included) is final.

A failed poll is retried after `poll_interval`, doubling with each failure in a row, but never later than 15 s (or
`poll_interval`, when that is longer): a window is open for at least 17 s (a 351 s budget), so after an outage the next
poll still finds it open. An exception from a poll, which the server client turns into status 0 wherever it can, is a
failed poll too: logged with its class name only, and never the end of the loop. A poll of status 0 is logged with
the class that the server client recorded (`status=0 error=OSError`), so a local failure, such as a CA file removed
after the start, can be told from an outage.

SIGINT or SIGTERM stops polling and waits up to 15 s for the reviews in flight; a second signal exits at once (§9.3
step 7). A poll that a signal interrupts starts no review after it. With `--once` the agent waits for every review its
one poll started until such a signal comes, and from the signal on up to 15 s, as the loop does. A signal can come at
any moment, so its handler takes no lock (`SignalStop`).
"""

from __future__ import annotations

import logging
import re
import secrets
import signal
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol

from . import judge
from .config import AgentConfig, AgentSettings
from .judge_decision import JudgeDecision
from .model import Reviewer
from .redact import ExactSecrets
from .review import Deadlines, Poll, Review, ReviewEnvironment, Window, class_name, review_run, server_time, window_of
from .server import RepairServerClient, ServerAnswer

if TYPE_CHECKING:
    from types import FrameType

    from .cli import StartedAgent

logger = logging.getLogger(__name__)

FORGET_AFTER_SECONDS = 2 * 3600
TOKEN_PAUSE_SECONDS = 60.0
NA_INTERVAL_SECONDS = 900.0  # the Negative Audit sweep's cadence: at most one judgement per ~15 min (spec NA §9)
NA_CANDIDATES_TIMEOUT_SECONDS = 10.0  # the per-sweep candidates GET, bounded so a slow server never stalls the poll
NA_POST_TIMEOUT_SECONDS = 30.0
POLL_RETRY_MAX_SECONDS = 15  # under the shortest open period, 17 s: floor(0.80 * 351) - floor(0.75 * 351)
POST_RETRY_FIRST_SECONDS = 2.0
POST_TIMEOUT_SECONDS = 30.0
POST_TIMEOUT_MIN_SECONDS = 5.0
SHUTDOWN_WAIT_SECONDS = 15.0
STOP_CHECK_SECONDS = 0.1  # how often a wait looks for a signal: between polls, and with --once for the reviews
POST_DEADLINE_PASSED = "post_deadline"  # `status=` of a review that ended too late to be posted
_SERVER_NAME = re.compile(r"[A-Za-z0-9_.]{1,64}")
_CLASS_NAME = re.compile(r"[A-Za-z0-9_]{1,64}")  # a recorded exception class shown in a log line, as review.class_name
_FIELDS_SHOWN = 10


def new_review_id() -> str:
    """`rv-` and 24 hex digits, made when a review starts and reused on every retry of its post (§9.9)."""
    return "rv-" + secrets.token_hex(12)


def server_name(value: object) -> str:
    """A code or field name from the server's answer, as a log line shows it: the name, or `other` (§9.11)."""
    return value if isinstance(value, str) and _SERVER_NAME.fullmatch(value) else "other"


def invalid_fields(answer: ServerAnswer) -> str:
    """`fields=` of a 422: the last elements of FastAPI's `loc`s, or the code of a coded 422 (§9.9)."""
    detail = answer.body.get("detail") if isinstance(answer.body, dict) else None
    names: list[str] = []
    if isinstance(detail, list):
        for error in detail:
            loc = error.get("loc") if isinstance(error, dict) else None
            if isinstance(loc, list) and loc:
                last = loc[-1]  # a list index is an int: it passes the same rule as a name, as its digits
                name = server_name(str(last) if type(last) is int else last)
                if name not in names:
                    names.append(name)
    elif answer.code is not None:
        names.append(server_name(answer.code))
    return ",".join(names[:_FIELDS_SHOWN]) or "-"


class Stop(Protocol):
    """All that `RepairAgent.run` reads of its stop: `SignalStop` has it, and so has `threading.Event`."""

    def is_set(self) -> bool: ...


class SignalStop:
    """The stop of `run_agent`: set from the first SIGINT or SIGTERM on, each of which its handler appends to `signals`.

    A signal handler runs on the main thread between two of its bytecodes, whatever that thread holds there, so this
    takes no lock: appending to a list and reading it take none. A `threading.Event` would not do: its `set` waits for
    the Event's lock, which the main thread holds for a moment within each `Event.wait`, and within the first handler's
    own `set`; a signal handled there waited for its own thread forever, and so did every signal after it."""

    def __init__(self) -> None:
        self.signals: list[int] = []

    def is_set(self) -> bool:
        return bool(self.signals)


def stopped_within(seconds: float, stop: Stop) -> bool:
    """Wait `seconds` (real time) or until `stop` is set, whichever comes first; true when it is set. `stop.is_set()` is
    read between sleeps of at most `STOP_CHECK_SECONDS`, and no lock is held meanwhile (see `SignalStop`)."""
    end = time.monotonic() + seconds
    while not stop.is_set():
        left = end - time.monotonic()
        if left <= 0:
            return False
        time.sleep(min(STOP_CHECK_SECONDS, left))
    return True


@dataclass(frozen=True)
class _Job:
    run: Mapping[str, Any]
    window: Window
    poll: Poll
    deadlines: Deadlines
    key: tuple[str, int]


class RepairAgent:
    """The live agent's loop (§9.4) on a started agent's clients. `monotonic` and `sleep` are the agent's clock: tests
    give a fake one. `reviewer` defaults to the first reviewer's client. `reviewer_pinned` is the started agent's
    (spec §10.1), false unless given."""

    def __init__(
        self,
        *,
        config: AgentConfig,
        settings: AgentSettings,
        server: RepairServerClient,
        reviewer: Reviewer,
        exact: ExactSecrets,
        budget: int,
        dry_run: bool = False,
        reviewer_pinned: bool = False,
        monotonic: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        review_id: Callable[[], str] = new_review_id,
        negative_audit_interval: float = NA_INTERVAL_SECONDS,
    ) -> None:
        self.config = config
        self.settings = settings
        self.server = server
        self.dry_run = dry_run
        self.reviewer_pinned = reviewer_pinned
        self._monotonic = monotonic
        self._sleep = sleep
        self._review_id = review_id
        self.environment = ReviewEnvironment(
            config=config,
            reviewer=reviewer,
            exact=exact,
            budget=budget,
            server=server,
            monotonic=monotonic,
            sleep=sleep,
        )
        self._lock = threading.Condition()
        self._done: dict[tuple[str, int], float] = {}
        self._in_flight: set[tuple[str, int]] = set()
        self._token_rejected = False
        self._paused_until: float | None = None
        self._poll_failures = 0
        self._threads = threading.Semaphore(config.max_concurrent_reviews)
        self._stop: Stop | None = None  # the stop that run() was given: a poll it interrupts starts no review
        # The Negative Audit sweep (spec NA §9): its cadence, its monotonic gate (0.0 fires on the first poll), the
        # per-process set of intents already judged, and a count of judgements in flight (so shutdown waits for them).
        self._na_interval = negative_audit_interval
        self._na_next = 0.0
        self._na_seen: set[tuple[str, str]] = set()
        self._na_in_flight = 0

    @classmethod
    def from_started(cls, started: StartedAgent, **options: Any) -> RepairAgent:
        settings = started.settings_file.settings
        reviewer = options.pop("reviewer", None) or Reviewer(
            started.model,
            monotonic=options.get("monotonic", time.monotonic),
            sleep=options.get("sleep", time.sleep),
        )
        exact = ExactSecrets.for_agent(
            started.token, [entry.api_key for entry in settings.reviewers], started.server_api_key
        )
        return cls(
            config=started.config,
            settings=settings,
            server=started.server,
            reviewer=reviewer,
            exact=exact,
            budget=started.digest_tokens,
            dry_run=started.dry_run,
            reviewer_pinned=started.reviewer_pinned,
            **options,
        )

    # --- the poll ---------------------------------------------------------------------------------------------------

    def poll_once(self) -> float:
        """One poll and the reviews it starts; returns the seconds to wait before the next poll. Once the stop of
        `run` is set, which a signal can do while the poll's request is in flight, it starts no review: the windows it
        lists are left to the next agent."""
        answer = self.server.list_runs()
        poll, runs = self._read_poll(answer)
        if poll is None or runs is None:
            return self._poll_failed(answer.status, answer.error)
        self._poll_failures = 0
        for run in runs:
            if self._stop is not None and self._stop.is_set():
                break
            if isinstance(run, Mapping):
                self._consider(run, poll)
        self._forget(poll.mono_at_response)
        self._maybe_negative_audit(poll)
        return self.config.poll_interval

    def _poll_failed(self, status: object, error: object = None) -> int:
        """Log a failed poll and return the seconds to its retry: `poll_interval`, doubled with each failure in a row,
        at most POLL_RETRY_MAX_SECONDS (or `poll_interval`, when that is longer). A poll without an answer (status 0)
        is logged with the exception class that the server client recorded for it, never the message, so that a
        local failure, such as a CA file removed after the start (`OSError`), does not read as a server outage
        (`ConnectionError`): `other` for a name that is not a plain identifier, `-` when none was recorded."""
        self._poll_failures += 1
        interval = self.config.poll_interval
        retry_in = min(max(interval, POLL_RETRY_MAX_SECONDS), interval * 2 ** min(self._poll_failures - 1, 4))
        if status == 0:
            shown = "-" if not isinstance(error, str) else error if _CLASS_NAME.fullmatch(error) else "other"
            logger.warning("repair agent poll failed status=0 error=%s retry_in=%ss", shown, retry_in)
        else:
            logger.warning("repair agent poll failed status=%s retry_in=%ss", status, retry_in)
        return retry_in

    def _read_poll(self, answer: ServerAnswer) -> tuple[Poll | None, list[Any] | None]:
        mono = self._monotonic()
        body = answer.body
        if answer.status != 200 or not isinstance(body, dict):
            return None, None
        at, runs = server_time(body.get("server_time")), body.get("runs")
        if at is None or not isinstance(runs, list):
            return None, None
        return (
            Poll(
                server_time=at,
                mono_at_response=mono,
                slice_seconds=body.get("slice_seconds"),
                negative_audit=body.get("negative_audit"),
            ),
            runs,
        )

    def _consider(self, run: Mapping[str, Any], poll: Poll) -> None:
        window = window_of(run)
        if window is None:  # a view that is not §6.3's shape: no deadline can be known, so no review
            return
        key = (window.run_id, window.number)
        with self._lock:
            if key in self._done or key in self._in_flight:
                return
            projects = self.settings.projects
            if projects is not None and run.get("project_id") not in projects:
                self._done[key] = poll.mono_at_response
                logger.info(
                    "repair review skipped run=%s window=%s reason=project_not_listed", window.run_id, window.number
                )
                return
            view = run.get("window")
            if run.get("state") == "ended" or not isinstance(view, Mapping) or view.get("reviewable") is not True:
                self._done[key] = poll.mono_at_response
                return
            status = view.get("review_status")
            if status == "pending":
                return
            if status != "open":  # late, reviewed, not_reviewed, closed: never a late start
                self._done[key] = poll.mono_at_response
                return
            if self._paused_until is not None and self._monotonic() < self._paused_until:
                return  # the token was rejected: no new review for a while
            if not self._threads.acquire(blocking=False):
                return  # every review thread is busy: the next poll looks again while the window is open
            self._in_flight.add(key)
        job = _Job(run, window, poll, Deadlines.of(window, poll), key)
        try:
            threading.Thread(target=self._run_job, args=(job,), name="repair-review", daemon=True).start()
        except RuntimeError:  # no thread could be started: the next poll looks again while the window is open
            with self._lock:
                self._in_flight.discard(key)
                self._threads.release()

    def _forget(self, now: float) -> None:
        with self._lock:
            for key in [key for key, at in self._done.items() if now - at > FORGET_AFTER_SECONDS]:
                del self._done[key]

    # --- the negative audit sweep (spec NA §9) ----------------------------------------------------------------------

    def _maybe_negative_audit(self, poll: Poll) -> None:
        """At most one judgement per `_na_interval`: a monotonic gate that advances whether or not a judgement starts,
        so a quiet or busy sweep still waits the full interval. Inert when off (spec NA §11): the candidates endpoint
        is called only when the poll's NA mode is `watch` or `live`. The chosen candidate is judged on a review thread
        (the same `max_concurrent_reviews` semaphore), so the poll is never held by the model call."""
        if self._stop is not None and self._stop.is_set():
            return  # a stopping agent starts no judgement (a poll a signal interrupts, like a review)
        now = self._monotonic()
        with self._lock:
            if now < self._na_next:
                return
            self._na_next = now + self._na_interval
        if poll.negative_audit not in ("watch", "live"):
            return  # off, or a poll without the field: no candidates call, no judge, no writes (spec NA §11)
        try:
            answer = self.server.list_negative_audit_candidates(timeout=NA_CANDIDATES_TIMEOUT_SECONDS)
        except Exception as exc:  # a failed candidates call is logged and skipped, never the end of the loop
            logger.warning("repair negative audit candidates failed status=error_%s", class_name(exc))
            return
        mode, candidates = judge.parse_candidates(answer)
        if mode is None:  # off at the server now, or an answer not of §4's shape: nothing to do
            return
        with self._lock:
            candidate = judge.choose(candidates, seen=self._na_seen, projects=self.settings.projects)
            if candidate is None:
                return
            if not self._threads.acquire(blocking=False):
                logger.info("repair negative audit deferred reason=review_threads_busy")
                return  # every thread is busy with a review; the next sweep looks again
            self._na_in_flight += 1
        try:
            threading.Thread(
                target=self._run_na_job, args=(mode, candidate), name="repair-negative-audit", daemon=True
            ).start()
        except RuntimeError:  # no thread could be started: give the slot back, the next sweep tries again
            with self._lock:
                self._na_in_flight -= 1
                self._threads.release()

    def _run_na_job(self, mode: str, candidate: judge.Candidate) -> None:
        """One judgement on its own daemon thread: judge the candidate, then (live) post the result or (watch, or
        `--dry-run`) log it. A judged intent is marked seen so the sweep moves on; a failed live post is not, so the
        next sweep retries it. Never ends the agent."""
        try:
            decision = judge.judge_candidate(candidate, self.environment)
            seen = True
            if decision is None:  # the judge could not decide: leave no flag (I7), but do not re-pick it this process
                logger.info("repair negative audit no judgement intent=%s", candidate.intent_id)
            elif mode == "live" and not self.dry_run:
                seen = self._post_na(candidate, decision)
            else:  # watch, or a live judgement under --dry-run: judge and log, write nothing (spec NA §10)
                logger.info(
                    "repair negative audit watch intent=%s is_negative=%s verdict=%s would_flag=%s",
                    candidate.intent_id,
                    decision.is_negative,
                    decision.verdict,
                    decision.is_negative and decision.verdict == "unearned",
                )
            if seen:
                with self._lock:
                    self._na_seen.add((candidate.project_id, candidate.intent_id))
        except Exception as exc:  # never ends the agent; the judgement is lost and the intent stays in the pool
            logger.error("repair negative audit failed intent=%s status=error_%s", candidate.intent_id, class_name(exc))
        finally:
            with self._lock:
                self._na_in_flight -= 1
                self._threads.release()
                self._lock.notify_all()

    def _post_na(self, candidate: judge.Candidate, decision: JudgeDecision) -> bool:
        """Post one judge verdict to `POST /repair/negative-audit/result` (spec NA §7). True when it is recorded or
        finally refused (so the sweep moves on); False only for a retryable failure (so the next sweep retries). The
        server applies the caps and decides whether to hint; a recorded no-op (N=1 or a cap miss) is a success here."""
        body = {
            "project_id": candidate.project_id,
            "intent_id": candidate.intent_id,
            "run_id": candidate.run_id,
            "is_negative": decision.is_negative,
            "verdict": decision.verdict,
            "gap": decision.gap,
        }
        answer = self.server.post_negative_audit_result(body, timeout=NA_POST_TIMEOUT_SECONDS)
        status, code = answer.status, answer.code
        if status in (200, 201):
            state = answer.body.get("state") if isinstance(answer.body, Mapping) else None
            hinted = answer.body.get("hinted") if isinstance(answer.body, Mapping) else None
            logger.info(
                "repair negative audit recorded intent=%s verdict=%s state=%s hinted=%s",
                candidate.intent_id,
                decision.verdict,
                server_name(state),
                "true" if hinted is True else "false",
            )
            return True
        if status in (0, 408, 429) or 500 <= status <= 599:
            logger.warning("repair negative audit post failed intent=%s status=%s", candidate.intent_id, status)
            return False  # retryable: the next sweep re-picks and retries this intent
        logger.info("repair negative audit post refused intent=%s status=%s code=%s", candidate.intent_id, status, server_name(code))
        return True  # 409 (not live), 422 or any other status: final, do not retry

    # --- a review ---------------------------------------------------------------------------------------------------

    def _run_job(self, job: _Job) -> None:
        try:
            review_id = self._review_id()  # made when the review starts, and reused on every retry of its post
            review = review_run(job.run, job.window, job.poll, job.deadlines, self.environment)
            if not self.dry_run:
                self._post(job, review, review_id)
        except Exception as exc:  # never ends the agent; the review is lost, and the server records not reviewed
            logger.error(
                "repair review failed run=%s window=%s status=%s",
                job.window.run_id,
                job.window.number,
                f"error_{class_name(exc)}",
            )
        finally:
            with self._lock:
                self._in_flight.discard(job.key)
                self._done[job.key] = self._monotonic()
                self._threads.release()
                self._lock.notify_all()

    def _post(self, job: _Job, review: Review, review_id: str) -> None:
        run_id, number = job.window.run_id, job.window.number
        if self._monotonic() >= job.deadlines.post:
            # §9.7: a review held past the post deadline (a model endpoint that sent its headers a byte at a time) is
            # lost, which is fail-safe: it is not posted, and the server records the window as not reviewed.
            logger.error("repair review failed run=%s window=%s status=%s", run_id, number, POST_DEADLINE_PASSED)
            return
        body = review.body(job.run, job.window, review_id, reviewer_pinned=self.reviewer_pinned)
        delay = POST_RETRY_FIRST_SECONDS
        while True:
            timeout = min(POST_TIMEOUT_SECONDS, max(POST_TIMEOUT_MIN_SECONDS, job.deadlines.post - self._monotonic()))
            answer = self.server.post_review(run_id, body, timeout=timeout)
            status, code = answer.status, answer.code
            if status in (200, 201):
                with self._lock:
                    self._token_rejected = False
                logger.info(
                    "repair review posted run=%s window=%s decision=%s fallback=%s status=%s truncated=%s",
                    run_id,
                    number,
                    review.decision,
                    review.fallback or "-",
                    status,
                    "true" if review.truncated else "false",
                )
                return
            if status == 401 or (status == 503 and code == "token_not_configured"):
                with self._lock:
                    first = not self._token_rejected
                    self._token_rejected = True
                    self._paused_until = self._monotonic() + TOKEN_PAUSE_SECONDS
                if first:
                    logger.error("repair agent token rejected status=%s", status)
                return
            if status == 409 or (status == 404 and code == "run_not_found"):
                logger.info("repair review refused run=%s window=%s code=%s", run_id, number, server_name(code))
                return
            if status == 422:
                logger.error("repair review rejected as invalid run=%s fields=%s", run_id, invalid_fields(answer))
                return
            retryable = status in (0, 408, 429) or 500 <= status <= 599
            if retryable and self._monotonic() + delay < job.deadlines.post:
                self._sleep(delay)
                delay *= 2
                continue
            logger.error("repair review failed run=%s window=%s status=%s", run_id, number, status)
            return

    # --- running ----------------------------------------------------------------------------------------------------

    def in_flight(self) -> int:
        with self._lock:
            return len(self._in_flight) + self._na_in_flight

    def wait_idle(self, timeout: float | None = None) -> bool:
        """Wait until no review or Negative Audit judgement is in flight, or `timeout` seconds (real time) have passed;
        true when none is."""
        with self._lock:
            return self._lock.wait_for(lambda: not self._in_flight and self._na_in_flight == 0, timeout)

    def run(self, *, once: bool, stop: Stop) -> int:
        """Poll until `stop` is set (or once, with `once`), then wait for the reviews in flight: with `once`, until
        they end or `stop` is set; once `stop` is set, up to 15 s (§9.3 step 7). Returns the exit code. `stop` is only
        read, with `is_set()`, and never waited on (see `SignalStop` and `stopped_within`); a poll that it interrupts
        starts no review. An exception from a poll is a failed poll, logged with its class name only
        (`status=error_<class>`), and polling goes on."""
        self._stop = stop
        while True:
            try:
                wait: float = self.poll_once()
            except Exception as exc:  # never the end of the loop; the class name only, no message
                wait = self._poll_failed(f"error_{class_name(exc)}")
            if once or stopped_within(wait, stop):
                break
        while once and not stop.is_set():  # --once: every review the poll started, unless a signal comes first
            if self.wait_idle(STOP_CHECK_SECONDS):
                return 0
        self.wait_idle(SHUTDOWN_WAIT_SECONDS)
        return 0


def run_agent(started: StartedAgent) -> int:
    """Enter the loop on a started agent (§9.3 step 7). SIGINT or SIGTERM stops polling and waits up to 15 s for
    reviews in flight; a second signal exits at once."""
    agent = RepairAgent.from_started(started)
    stop = SignalStop()

    def handle(signum: int, frame: FrameType | None) -> None:
        # No lock (see SignalStop). The signal is counted before anything else, so a second one exits wherever it
        # comes, within the first one's handler included.
        stop.signals.append(signum)
        if len(stop.signals) > 1:
            raise SystemExit(128 + signum)

    previous: dict[int, Any] = {}
    if threading.current_thread() is threading.main_thread():
        for number in (signal.SIGINT, signal.SIGTERM):
            previous[number] = signal.signal(number, handle)
    try:
        return agent.run(once=started.once, stop=stop)
    finally:
        for number, handler in previous.items():
            signal.signal(number, handler)
        if agent.in_flight() == 0:  # a review still in flight keeps its sessions until the process ends
            started.server.close()
            started.model.session.close()
