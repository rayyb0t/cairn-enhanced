"""Repair layer (shadow mode): the repair endpoints.

The run endpoints need a role token (cairn.server.repair_auth): the dispatcher registers, syncs, seals and ends runs
(sync and seal are Phase 3's, for runs on the wrapper path), and the repair agent lists the runs, reads one and posts
its review. The Repair switch and the read-only repair settings are open, like every endpoint on main. The owner's
review details (Phase 3) need the owner code (cairn.server.repair_owner), checked by a `def` dependency in the
threadpool, never by RepairRoute's async pre-check. No existing endpoint is changed.

Each run endpoint works in one BEGIN IMMEDIATE transaction that starts with the sweep (for /end, the sweep follows the
ending), and raises a refusal only once that transaction has committed, so the sweep's endings and records stand
whatever the answer. In shadow mode, Phase 2's, the server records and never applies: no endpoint here moves a run's
deadline, version, slices or state on a review, whatever its decision. In apply mode a review's apply step, in the
review's own transaction, may grant an extend: the run's deadline moves by one slice (cairn.server.repair, spec 7.2).

Errors raised here have one shape, {"detail": {"code": ..., "message": ..., ...}}, so a client can tell a repair answer
from FastAPI's own {"detail": "Not Found"} for an unknown route. The switch, which the UI calls, keeps the plain string
"Project not found" that the UI shows. A body or parameter that fails its model gets FastAPI's own 422. No exception
handler is added: one on the app would change the 422 body of every existing endpoint. The repair routes alone use
RepairRoute, which checks a run route's token before FastAPI reads the body, so that a refused token is always the
coded 401 or 503, and makes FastAPI's 422 writable when the body holds NaN, Infinity or a lone surrogate, which
json.loads accepts and the models refuse, or an array or object nested past Python's recursion limit in one of Phase
3's number or boolean fields (the register's ceiling and seal margin, the review's reviewer_pinned, and the new fields
of the sync, the seal and /end), rather than a 500; on Phase 3's sync and seal also when the whole body is such an
array, or bytes that are not UTF-8 sent without a JSON content type.
"""

from __future__ import annotations

import base64
import json
import logging
import math
import sqlite3
from collections.abc import Callable, Coroutine
from datetime import datetime, timedelta
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute

from cairn.server import db, repair_owner, repair_settings
from cairn.server.models import ProjectMeta
from cairn.server.repair import (
    DIGEST_TIME_MARGIN_SECONDS,
    MAX_SEAL_MARGIN_SECONDS,
    MIN_SEAL_MARGIN_SECONDS,
    agent_last_seen,
    clear_negative_audit,
    current_window,
    end_open_run,
    end_run,
    find_run,
    format_time,
    immediate_transaction,
    insert_run,
    live_runs,
    log_after_commit,
    loggable_name,
    negative_audit_candidates,
    parse_time,
    raise_applied_version,
    recompute_apply_status,
    record_agent_poll,
    record_agent_review,
    record_negative_audit,
    repair_lapse_seconds,
    replace_lone_surrogates,
    review_body,
    review_details,
    review_record,
    review_rules,
    run_view,
    runs_page,
    seal_run,
    seconds_since,
    server_now,
    settings_constants,
    settle_window,
    sweep,
    sync_view,
)
from cairn.server.repair_auth import (
    require_agent,
    require_dispatcher,
    requirement_of,
    roles_configured,
    verify_request,
)
from cairn.server.repair_models import (
    MAX_SECONDS,
    NegativeAuditCandidatesResponse,
    NegativeAuditClearRequest,
    NegativeAuditClearResponse,
    NegativeAuditResultRequest,
    NegativeAuditResultResponse,
    RepairSettingsView,
    ReviewDetailsResponse,
    ReviewRequest,
    ReviewResponse,
    RunDetailView,
    RunEndRequest,
    RunEndResponse,
    RunListResponse,
    RunRegisterRequest,
    RunRegisterResponse,
    SealRequest,
    SyncRequest,
    SyncResponse,
    UpdateProjectRepairRequest,
    valid_run_id,
)
from cairn.server.services import (
    get_intent_timeout,
    get_project_or_404,
    log_repair_switch,
    project_meta_from_row,
    project_repair_enabled,
)

# The same logger as cairn.server.repair: every server repair line but the token lines goes through it.
LOG = logging.getLogger("cairn.server.repair")


def _json_safe(value: Any) -> Any:
    """`value` as a JSON answer can hold it: every number JSON cannot hold (NaN, Infinity) written as the literal the
    client sent, and every lone surrogate in a string or a key, which UTF-8 cannot encode, as U+FFFD.
    """
    if isinstance(value, float) and not math.isfinite(value):
        return "NaN" if math.isnan(value) else ("Infinity" if value > 0 else "-Infinity")
    if isinstance(value, str):
        return replace_lone_surrogates(value)
    if isinstance(value, dict):
        return {_json_safe(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return [_json_safe(item) for item in value]
    return value


def _not_echoed(route: APIRoute) -> frozenset[tuple[str, ...]]:
    """Where FastAPI's 422 places the route's body fields that its model refuses as an array or an object before walking
    them (the model's SCALAR_FIELDS: the register's ceiling and seal margin, the review's reviewer_pinned, the sync's,
    the seal's and /end's Phase 3 fields), and the whole body, where the model says so (WHOLE_BODY_NOT_ECHOED: the
    sync's and the seal's). Each route has its own: a review's expected_version, and the whole body of Phase 2's routes,
    keep Phase 2's echo.
    """
    body = route.body_field
    model = body.field_info.annotation if body is not None else None
    locations: set[tuple[str, ...]] = {("body", name) for name in getattr(model, "SCALAR_FIELDS", ())}
    if getattr(model, "WHOLE_BODY_NOT_ECHOED", False):
        locations.add(("body",))
    return frozenset(locations)


def _echoed(error: dict[str, Any], not_echoed: frozenset[tuple[str, ...]]) -> dict[str, Any]:
    """`error` as the 422 echoes it: without its input when that is an array, an object or raw bytes at one of the
    route's locations that are not echoed (_not_echoed). json.loads reads an array or an object nested far past
    Python's recursion limit, which _json_safe and the answer's encoding would reach, and the input of a body sent
    without a JSON content type is its raw bytes, which the answer's encoding decodes as UTF-8, so bytes that are not
    UTF-8 would fail it: either would be a 500 (spec 7.1, 12.3). Only a whole body can be raw bytes. Every other error
    as it is.
    """
    if tuple(error.get("loc", ())) in not_echoed and isinstance(error.get("input"), list | dict | bytes):
        return {key: value for key, value in error.items() if key != "input"}
    return error


class RepairRoute(APIRoute):
    """The repair routes' class. Only the repair routes use it: the app gets no exception handler or middleware, and no
    existing endpoint changes.

    The role check first. A run route declares its token check as a dependency (spec 7), but FastAPI reads and parses
    a JSON body before it resolves dependencies, so a token-less request whose body is not JSON would get FastAPI's 422
    (or 400) and no `repair auth failed` line. The route runs its own check before FastAPI's handler, so the coded 401
    or 503 comes before anything else and the body of a refused request is never read. The dependency then checks
    again, and passes.

    FastAPI's own 422 for a body that fails its model, also when the body holds NaN, Infinity or a lone surrogate.
    json.loads accepts them and the models refuse them (allow_inf_nan=False; pydantic refuses a lone surrogate in a
    field with any rule), but FastAPI's 422 echoes each refused value as its `input`, and Starlette's JSONResponse can
    write neither a non-finite number nor a lone surrogate, so the 422 would become a 500. Here such a number is echoed
    as its JSON literal, a string, and a lone surrogate as U+FFFD; an array or an object in one of the route's Phase 3
    number or boolean fields, which can be nested past Python's recursion limit, is not echoed, nor, on the sync and the
    seal, a whole body that is an array, an object or raw bytes, which need not be UTF-8 (_echoed); every other part of
    the 422 is FastAPI's.
    """

    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        handler = super().get_route_handler()
        # The route's own dependencies, where each run route declares its check.
        requirements = [
            found
            for found in (requirement_of(depends.dependency) for depends in self.dependencies)
            if found is not None
        ]
        not_echoed = _not_echoed(self)

        async def route_handler(request: Request) -> Response:
            for role, endpoint in requirements:
                verify_request(role, endpoint, request)
            try:
                return await handler(request)
            except RequestValidationError as error:
                errors = [_json_safe(_echoed(item, not_echoed)) for item in error.errors()]
                raise RequestValidationError(errors, body=error.body) from error

        return route_handler


router = APIRouter(tags=["repair"], route_class=RepairRoute)

# The scheduler's bootstrap intent (dispatcher/scheduler/loop.py, _is_bootstrap_intent): its run is not an explore.
BOOTSTRAP_INTENT_DESCRIPTION = "bootstrap"
BOOTSTRAP_INTENT_CREATOR = "dispatcher.bootstrap"
# What a register of a known run_id must repeat: a second register can never change them, the budget, the ceiling and
# the seal margin included (set once, spec 7.1).
IMMUTABLE_RUN_FIELDS = (
    "project_id",
    "intent_id",
    "worker",
    "cli_type",
    "execution",
    "budget_seconds",
    "ceiling_seconds",
    "seal_margin_seconds",
)
MAX_CURSOR_CHARS = 256


class RepairError(HTTPException):
    """An error of the repair endpoints: {"detail": {"code": code, "message": message, ...extra}}."""

    def __init__(self, status: int, code: str, message: str, **extra: Any) -> None:
        super().__init__(status, {"code": code, "message": message, **extra})
        self.code = code


def repair_error(status: int, code: str, message: str, **extra: Any) -> RepairError:
    return RepairError(status, code, message, **extra)


def _run_not_found() -> RepairError:
    return repair_error(404, "run_not_found", "Run not found")


# --------------------------------------------------------------------------- PUT /repair/runs/{run_id}: register


@router.put(
    "/repair/runs/{run_id}",
    response_model=RunRegisterResponse,
    dependencies=[Depends(require_dispatcher("runs.register"))],
)
def put_run(run_id: str, body: RunRegisterRequest, response: Response) -> dict[str, Any]:
    """Register a run (201), or, for a known run_id, fill its session id and locator (200)."""
    if not valid_run_id(run_id):
        raise repair_error(
            422, "bad_run_id", "run_id must be 8 to 64 of A-Z a-z 0-9 _ . -, starting with a letter or digit"
        )
    ceiling_refusal = _ceiling_refusal(body)
    if ceiling_refusal is not None:
        raise ceiling_refusal
    with immediate_transaction() as conn:
        now = server_now()
        agent_seen = agent_last_seen()
        sweep(conn, now, agent_seen)
        known = find_run(conn, run_id)
        created = known is None
        if known is not None:
            refusal = _fill_known_run(conn, known, body, now)
        else:
            refusal = _new_run_refusal(conn, body, now)
            if refusal is None:
                _supersede_open_runs(conn, run_id, body, now, agent_seen)
                insert_run(conn, run_id, body, now)
                log_after_commit(
                    "repair run registered run=%s project=%s intent=%s worker=%s cli=%s execution=%s budget=%ss"
                    " session=%s",
                    run_id,
                    body.project_id,
                    body.intent_id,
                    loggable_name(body.worker),
                    body.cli_type,
                    body.execution,
                    body.budget_seconds,
                    "yes" if body.session_id is not None else "no",
                )
        run = find_run(conn, run_id) if refusal is None else None
        view = run_view(conn, run, now) if run is not None else None
    if refusal is not None:
        raise refusal
    if view is None:
        raise _run_not_found()
    response.status_code = 201 if created else 200
    return {"created": created, "run": view}


def _ceiling_refusal(body: RunRegisterRequest) -> RepairError | None:
    """The coded 422 bad_ceiling for a register that breaks the rules of its ceiling and seal margin (spec 7.1), or
    None: both null, as Phase 2's register, or a ceiling from the budget to 604800 s with a seal margin of 10 to 300 s.
    A pure check of the body, made before anything is read or written, as for every register of the run.
    """
    ceiling, margin = body.ceiling_seconds, body.seal_margin_seconds
    if ceiling is None and margin is None:
        return None
    if ceiling is None:
        return repair_error(422, "bad_ceiling", "seal_margin_seconds is given only with ceiling_seconds")
    if margin is None:
        return repair_error(422, "bad_ceiling", "ceiling_seconds is given only with seal_margin_seconds")
    if not body.budget_seconds <= ceiling <= MAX_SECONDS:
        return repair_error(422, "bad_ceiling", f"ceiling_seconds must be from budget_seconds to {MAX_SECONDS}")
    if not MIN_SEAL_MARGIN_SECONDS <= margin <= MAX_SEAL_MARGIN_SECONDS:
        return repair_error(
            422,
            "bad_ceiling",
            f"seal_margin_seconds must be from {MIN_SEAL_MARGIN_SECONDS} to {MAX_SEAL_MARGIN_SECONDS}",
        )
    return None


def _fill_known_run(
    conn: sqlite3.Connection, run: sqlite3.Row, body: RunRegisterRequest, now: datetime
) -> RepairError | None:
    """A register of a known run_id: it must repeat the run's fields, and it fills a missing session id and locator.
    This works on an ended run too, so a session id found only at the end, as in local mode, is still recorded.
    started_seconds_ago is ignored here: a timed-out run's session fill arrives after its budget has passed.
    """
    conflicts = [name for name in IMMUTABLE_RUN_FIELDS if run[name] != getattr(body, name)]
    if conflicts:
        return repair_error(409, "run_conflict", "this run_id is registered with other values", fields=conflicts)
    if body.session_id is not None and run["session_id"] is not None and body.session_id != run["session_id"]:
        return repair_error(409, "session_conflict", "this run already has another session id")
    filled = []
    if body.session_id is not None and run["session_id"] is None:
        filled.append("session_id")
    if body.locator and run["locator_json"] == "{}":
        filled.append("locator")
    if filled:
        conn.execute(
            "UPDATE repair_runs SET session_id = COALESCE(session_id, ?),"
            " locator_json = CASE WHEN locator_json = '{}' THEN ? ELSE locator_json END, updated_at = ?"
            " WHERE run_id = ?",
            (body.session_id, json.dumps(body.locator, ensure_ascii=False), format_time(now), run["run_id"]),
        )
        log_after_commit("repair run updated run=%s fields=%s", run["run_id"], ",".join(filled))
    return None


def _new_run_refusal(conn: sqlite3.Connection, body: RunRegisterRequest, now: datetime) -> RepairError | None:
    """Why a new run is refused, or None. Register only reads the claim: it never expires workers or writes the
    intent. The scheduler claims before it submits the task, so a normal register passes.
    """
    if body.started_seconds_ago > body.budget_seconds:
        # Checked before anything is computed from it.
        return repair_error(
            422, "bad_started_seconds_ago", "started_seconds_ago must not exceed budget_seconds for a new run"
        )
    project = conn.execute("SELECT * FROM projects WHERE id = ?", (body.project_id,)).fetchone()
    if project is None:
        return repair_error(404, "project_not_found", "Project not found")
    if project["status"] != "active":
        return repair_error(403, "project_inactive", f"Project is {project['status']}")
    if not project_repair_enabled(project):
        return repair_error(409, "repair_disabled", "Repair is off for this project")
    intent = conn.execute(
        "SELECT * FROM intents WHERE id = ? AND project_id = ?", (body.intent_id, body.project_id)
    ).fetchone()
    if intent is None:
        return repair_error(404, "intent_not_found", "Intent not found")
    if intent["to_fact_id"] is not None:
        return repair_error(409, "intent_concluded", "Intent already concluded")
    if _is_bootstrap_intent(conn, intent):
        return repair_error(409, "not_explore", "the bootstrap intent's run is not an explore")
    lapse = repair_lapse_seconds(get_intent_timeout(conn))
    if intent["worker"] not in (None, body.worker) or seconds_since(intent["last_heartbeat_at"], now) > lapse:
        return repair_error(409, "not_claimed", "the intent is not claimed by this worker")
    return None


def _is_bootstrap_intent(conn: sqlite3.Connection, intent: sqlite3.Row) -> bool:
    """The scheduler's four-condition test: description and creator, sources exactly ["origin"], not concluded."""
    if (
        intent["description"] != BOOTSTRAP_INTENT_DESCRIPTION
        or intent["creator"] != BOOTSTRAP_INTENT_CREATOR
        or intent["to_fact_id"] is not None
    ):
        return False
    sources = conn.execute(
        "SELECT fact_id FROM intent_sources WHERE intent_id = ? AND project_id = ? ORDER BY rowid",
        (intent["id"], intent["project_id"]),
    ).fetchall()
    return [source["fact_id"] for source in sources] == ["origin"]


def _supersede_open_runs(
    conn: sqlite3.Connection, run_id: str, body: RunRegisterRequest, now: datetime, agent_seen: datetime | None
) -> None:
    """End the open run of the same project, intent and worker, if any: the worker has started a new attempt. When it
    stopped is unknown, so its window is settled with nothing recorded, unless a late /end says it was alive later.
    """
    rows = conn.execute(
        "SELECT run_id FROM repair_runs WHERE project_id = ? AND intent_id = ? AND worker = ? AND ended_at IS NULL",
        (body.project_id, body.intent_id, body.worker),
    ).fetchall()
    for row in rows:
        if not end_open_run(conn, row["run_id"], "superseded", last_alive_at=None, fact_id=None, now=now):
            continue
        log_after_commit(
            "repair run superseded run=%s by=%s project=%s intent=%s worker=%s",
            row["run_id"],
            run_id,
            body.project_id,
            body.intent_id,
            loggable_name(body.worker),
        )
        superseded = find_run(conn, row["run_id"])
        if superseded is not None:
            settle_window(conn, superseded, now, agent_seen)


# --------------------------------------------------------------------------- POST /repair/runs/{run_id}/end


@router.post(
    "/repair/runs/{run_id}/end",
    response_model=RunEndResponse,
    dependencies=[Depends(require_dispatcher("runs.end"))],
)
def post_run_end(run_id: str, body: RunEndRequest) -> dict[str, Any]:
    """The dispatcher's /end: once when the execute process exits, once with the task's outcome. It does not check the
    switch, and it sweeps after the ending.
    """
    with immediate_transaction() as conn:
        now = server_now()
        run = end_run(conn, run_id, body, now=now, agent_seen_before=agent_last_seen())
        view = run_view(conn, run, now) if run is not None else None
    if view is None:
        raise _run_not_found()
    return {"run": view}


# --------------------------------------------------------------------------- POST /repair/runs/{run_id}/sync and /seal


@router.post(
    "/repair/runs/{run_id}/sync",
    response_model=SyncResponse,
    dependencies=[Depends(require_dispatcher("runs.sync"))],
)
def post_sync(run_id: str, body: SyncRequest) -> dict[str, Any]:
    """The dispatcher's sync on the wrapper path, every runtime.interval (spec 7.3): it reports the highest version it
    has written to the run's deadline file, and reads the run's deadline by the server's clock. The applied version
    only rises, and the apply status of the run's extension follows it. It does not check the switch, so a run switched
    off mid-run keeps a deadline already granted, and it answers an ended run too, as ended. Today's heartbeat and its
    reply do not change.
    """
    refusal: RepairError | None = None
    answer: dict[str, Any] | None = None
    with immediate_transaction() as conn:
        now = server_now()
        sweep(conn, now, agent_last_seen())
        run = find_run(conn, run_id)
        if run is None:
            refusal = _run_not_found()
        elif body.applied_version > run["version"]:
            refusal = repair_error(422, "bad_applied_version", "applied_version must not exceed the run's version")
        else:
            if raise_applied_version(conn, run_id, body.applied_version, now):
                recompute_apply_status(conn, run_id, now)
            synced = find_run(conn, run_id)
            answer = sync_view(synced, now) if synced is not None else None
    if refusal is not None:
        raise refusal
    if answer is None:
        raise _run_not_found()
    return answer


@router.post(
    "/repair/runs/{run_id}/seal",
    response_model=SyncResponse,
    dependencies=[Depends(require_dispatcher("runs.seal"))],
)
def post_seal(run_id: str, body: SealRequest) -> dict[str, Any]:
    """The dispatcher's seal on the wrapper path, once its own estimate of the time left reaches the run's seal margin
    (spec 7.4): accepted only at the run's version, and at or after the current window's cut-off by the server's own
    clock, so a sealed run is always past its cut-off and no extension landed unseen. Sealing again is a no-op, and the
    version never changes. Nothing depends on a seal arriving.
    """
    refusal: RepairError | None = None
    answer: dict[str, Any] | None = None
    with immediate_transaction() as conn:
        now = server_now()
        sweep(conn, now, agent_last_seen())
        run = find_run(conn, run_id)
        if run is None:
            refusal = _run_not_found()
        else:
            refusal = _seal_refusal(run, body, now)
            if refusal is None:
                seal_run(conn, run_id, run["version"], now)
                sealed = find_run(conn, run_id)
                answer = sync_view(sealed, now) if sealed is not None else None
    if refusal is not None:
        raise refusal
    if answer is None:
        raise _run_not_found()
    return answer


def _seal_refusal(run: sqlite3.Row, body: SealRequest, now: datetime) -> RepairError | None:
    """Why a seal is refused, in spec 7.4's order after the unknown run's 404, or None: the run has ended; an extension
    landed (another version: the answer carries the run's sync fields, its newer deadline among them); or the server's
    clock is before the current window's cut-off.
    """
    if run["ended_at"] is not None:
        return repair_error(409, "run_ended", "the run has ended", end_reason=run["end_reason"])
    view = sync_view(run, now)
    if body.expected_version != run["version"]:
        return repair_error(409, "stale_version", "the run's version has changed", **view)
    if now < current_window(run).accept_until:
        return repair_error(
            409,
            "too_early",
            "the run's cut-off has not passed",
            remaining_seconds=view["remaining_seconds"],
            review_accept_until=view["window"]["review_accept_until"],
        )
    return None


# --------------------------------------------------------------------------- GET /repair/runs


@router.get(
    "/repair/runs",
    response_model=RunListResponse,
    dependencies=[Depends(require_agent("runs.list"))],
)
def list_runs(
    project_id: str | None = None,
    include_ended: bool = False,
    limit: Annotated[int, Query(ge=1, le=500)] = 200,
    cursor: str | None = None,
) -> dict[str, Any]:
    """The agent's poll: the live runs of active, switched-on projects, oldest start first. With include_ended, every
    run, newest registration first, a page at a time, for evaluation tools, which record no poll.

    The sweep commits first, with the previous poll's time; the default listing then records this poll, and the list
    is read in a second, read-only transaction, so the write lock is never held while views are built.
    """
    after = None
    if cursor is not None:
        if not include_ended:
            raise repair_error(422, "bad_cursor", "a cursor is used only with include_ended=true")
        after = _decode_cursor(cursor)
        if after is None:
            raise repair_error(422, "bad_cursor", "the cursor cannot be read; use a next_cursor of this server")
    with immediate_transaction() as conn:
        now = server_now()
        sweep(conn, now, agent_last_seen())
    if not include_ended:
        record_agent_poll(now)
    with db.get_conn() as conn:
        conn.execute("BEGIN")  # one snapshot for the list and its views
        if include_ended:
            rows = runs_page(conn, project_id, limit + 1, after)
        else:
            rows = live_runs(conn, project_id, limit)
        views = [run_view(conn, row, now) for row in rows[:limit]]
    next_cursor = _encode_cursor(rows[limit - 1]) if include_ended and len(rows) > limit else None
    settings = repair_settings.current()
    return {
        "server_time": format_time(now),
        "shadow": settings.shadow,
        "slice_seconds": settings.slice_seconds,
        "negative_audit": settings.negative_audit_mode,
        "review_rules": review_rules(),
        "runs": views,
        "next_cursor": next_cursor,
    }


def _encode_cursor(row: sqlite3.Row) -> str:
    raw = json.dumps([row["registered_at"], row["run_id"]], separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _decode_cursor(cursor: str) -> tuple[str, str] | None:
    """The (registered_at, run_id) a next_cursor of this server holds, or None for anything else."""
    if not 0 < len(cursor) <= MAX_CURSOR_CHARS or not cursor.isascii():
        return None
    try:
        raw = base64.b64decode(cursor + "=" * (-len(cursor) % 4), altchars=b"-_", validate=True)
        value = json.loads(raw.decode("utf-8"))
    except ValueError:  # binascii.Error, UnicodeDecodeError and JSONDecodeError are ValueErrors
        return None
    if not (isinstance(value, list) and len(value) == 2 and all(isinstance(item, str) for item in value)):
        return None
    registered_at, run_id = value
    parsed = parse_time(registered_at)
    if parsed is None or format_time(parsed) != registered_at or not valid_run_id(run_id):
        return None
    return registered_at, run_id


# --------------------------------------------------------------------------- GET /repair/runs/{run_id}


@router.get(
    "/repair/runs/{run_id}",
    response_model=RunDetailView,
    dependencies=[Depends(require_agent("runs.get"))],
)
def get_run(run_id: str) -> dict[str, Any]:
    """One run, ended or not, with its full stored reviews: digests and raw output included. Records no poll."""
    with immediate_transaction() as conn:
        now = server_now()
        sweep(conn, now, agent_last_seen())
        run = find_run(conn, run_id)
        view = run_view(conn, run, now, full_reviews=True) if run is not None else None
    if view is None:
        raise _run_not_found()
    return view


# --------------------------------------------------------------------------- POST /repair/runs/{run_id}/reviews


@router.post(
    "/repair/runs/{run_id}/reviews",
    response_model=ReviewResponse,
    status_code=201,
    dependencies=[Depends(require_agent("runs.review"))],
)
def post_review(run_id: str, body: ReviewRequest, response: Response) -> dict[str, Any]:
    """Record the agent's review of the run's window as a repair_review issue (201), or answer a retry of a recorded
    review with it (200). In shadow mode recorded, never applied, as in Phase 2; in apply mode the apply step decides
    it in this transaction, and it is stored with its result (record_agent_review, spec 7.2).
    """
    refusal: RepairError | None = None
    answer: dict[str, Any] | None = None
    with immediate_transaction() as conn:
        now = server_now()
        sweep(conn, now, agent_last_seen())
        run = find_run(conn, run_id)
        if run is None:
            refusal = _run_not_found()
        else:
            stored = conn.execute(
                "SELECT * FROM repair_reviews WHERE run_id = ? AND window_no = ?", (run_id, body.window)
            ).fetchone()
            if stored is not None and stored["source"] == "agent" and stored["review_id"] == body.review_id:
                answer = review_body(conn, stored, created=False)
            else:
                refusal = _review_refusal(run, stored, body, now)
                if refusal is None:
                    review, _issue = record_agent_review(conn, run, body, now)
                    answer = review_body(conn, review, created=True)
    if refusal is not None:
        if refusal.status_code == 409:
            LOG.info("repair review refused run=%s code=%s", run_id, refusal.code)
        raise refusal
    if answer is None:
        raise _run_not_found()
    response.status_code = 201 if answer["created"] else 200
    return answer


def _review_refusal(
    run: sqlite3.Row, stored: sqlite3.Row | None, body: ReviewRequest, now: datetime
) -> RepairError | None:
    """Checks 2a to 13 of a review post, in order (1, an unknown run, and 2, a replay, come before)."""
    if repair_settings.current().apply_mode and body.decision in ("extend", "detach") and body.expected_version is None:
        # Check 2a (spec 7.2): an extend or a detach in apply mode names the version it decides on. Shadow mode keeps
        # Phase 2's optional field.
        return repair_error(
            422, "expected_version_required", "expected_version is required for an extend or a detach in apply mode"
        )
    if stored is not None:
        if stored["source"] == "agent":
            return repair_error(
                409, "already_reviewed", "this window already has another review", review=review_record(stored)
            )
        return repair_error(
            409, "window_closed", "this window was recorded as not reviewed", review=review_record(stored)
        )
    if not run["project_repair_enabled"]:
        return repair_error(409, "repair_disabled", "Repair is off for this project")
    if run["ended_at"] is not None:
        return repair_error(409, "run_ended", "the run has ended", end_reason=run["end_reason"])
    if run["state"] == "sealed":
        # Check 6a (spec 7.2). A seal is accepted only at or after the current window's cut-off, so this answers only a
        # window with no record by then: window 2 of an extended run, or a window 1 settled with nothing recorded.
        return repair_error(409, "sealed", "the run is sealed")
    window = current_window(run)
    if body.window != window.number:
        return repair_error(409, "wrong_window", "this is not the run's current window")
    if not window.reviewable:
        return repair_error(409, "not_reviewable", "this run is never reviewed")
    if now < window.opens:
        return repair_error(
            409, "too_early", "the review window has not opened", review_opens_at=format_time(window.opens)
        )
    if now >= window.accept_until:
        return repair_error(409, "window_closed", "the review window has closed")
    started = parse_time(run["started_at"])
    if started is None:
        raise ValueError("a repair run holds a start time that is not in the server's format")
    digest_at = started + timedelta(seconds=body.digest_elapsed_seconds)
    margin = timedelta(seconds=DIGEST_TIME_MARGIN_SECONDS)
    if digest_at < window.opens - margin:
        return repair_error(409, "digest_too_early", "the digest was taken before the review window opened")
    if digest_at > window.closes + margin:
        return repair_error(
            409,
            "digest_too_late",
            "the digest was taken after the review window closed",
            review_closes_at=format_time(window.closes),
        )
    if body.expected_version is not None and body.expected_version != run["version"]:
        return repair_error(409, "stale_version", "the run's version has changed", version=run["version"])
    return None


# --------------------------------------------------------------------------- the switch, the review details and the settings


def _owner_for_switch(request: Request) -> None:
    """The owner check of the Repair switch (spec 4.4, 7.7): a `def` dependency, so FastAPI runs it, and the slow check
    it may make, in its threadpool, never on the event loop. Not registered with repair_auth, so RepairRoute's async
    pre-check never calls it. With no owner code configured the switch is open, as in Phase 2; with one it is checked
    first, before the body is used and before the transaction opens, so a refused request writes nothing.
    """
    repair_owner.require_owner(request, "projects.repair")


@router.put("/projects/{project_id}/repair", response_model=ProjectMeta, dependencies=[Depends(_owner_for_switch)])
def put_project_repair(project_id: str, body: UpdateProjectRepairRequest, request: Request) -> ProjectMeta:
    """Turn the project's Repair switch on or off, in any project status. Writes, and logs at WARNING, only a change;
    registered runs go on and end normally.
    """
    with immediate_transaction() as conn:
        row = get_project_or_404(conn, project_id)
        changed = project_repair_enabled(row) != body.enabled
        if changed:
            conn.execute("UPDATE projects SET repair_enabled = ? WHERE id = ?", (int(body.enabled), project_id))
            row = get_project_or_404(conn, project_id)
        meta = project_meta_from_row(row)
    # Logged once the change is committed.
    if changed:
        log_repair_switch(project_id, body.enabled, request)
    return meta


def _owner_for_review_details(request: Request) -> None:
    """The owner check of the review details (spec 4.4, 7.9): a `def` dependency, so FastAPI runs it, and the slow
    check it may make, in its threadpool, never on the event loop. Not registered with repair_auth, so RepairRoute's
    async pre-check never calls it. Without an owner code configured the details answer 503: they exist only with one.
    """
    repair_owner.require_owner(request, "projects.reviews", configured_only=True)


@router.get(
    "/projects/{project_id}/repair/reviews",
    response_model=ReviewDetailsResponse,
    dependencies=[Depends(_owner_for_review_details)],
)
def get_project_review_details(project_id: str) -> dict[str, Any]:
    """The project's agent reviews for the owner, newest first, with the display copies of their texts (spec 7.9).
    Read in a read-only transaction, with no sweep; 404 "Project not found" for an unknown project, once the owner
    code has passed.
    """
    with db.get_conn() as conn:
        conn.execute("BEGIN")  # one snapshot, read only
        get_project_or_404(conn, project_id)
        reviews = review_details(conn, project_id)
    return {"reviews": reviews}


@router.get("/repair/settings", response_model=RepairSettingsView)
def get_repair_settings() -> dict[str, Any]:
    """The start-up settings, read-only, with which roles have a token, when the agent last polled, and, after
    Phase 2's keys, the intent limit, whether apply mode was requested and what blocked it, and the owner code's state.
    """
    seen = agent_last_seen()
    settings = repair_settings.current()
    return {
        **settings_constants(),
        "roles_configured": roles_configured(),
        "agent_last_seen_at": format_time(seen) if seen is not None else None,
        "max_extensions_per_intent": settings.effective_max_extensions_per_intent,
        "apply_requested": settings.apply_requested,
        "apply_blocked_by": settings.apply_blocked_by,
        "owner_code": repair_owner.state(),
        "negative_audit": settings.negative_audit_mode,
    }


# --------------------------------------------------------------------------- negative audit (v1)


@router.get(
    "/repair/negative-audit/candidates",
    response_model=NegativeAuditCandidatesResponse,
    dependencies=[Depends(require_agent("negative_audit.candidates"))],
)
def list_negative_audit_candidates() -> dict[str, Any]:
    """The concluded intents the Negative Audit may judge (spec 4): read-only, no sweep. Empty unless NA is watch/live;
    each candidate carries structural ordering proxies only, never a negative-vs-finding verdict.
    """
    now = server_now()
    mode = repair_settings.current().negative_audit_mode
    if mode == "off":
        return {"server_time": format_time(now), "negative_audit": "off", "candidates": []}
    with db.get_conn() as conn:
        conn.execute("BEGIN")  # one read-only snapshot; the NA pool is independent of the run sweep
        candidates = negative_audit_candidates(conn)
    return {"server_time": format_time(now), "negative_audit": mode, "candidates": candidates}


@router.post(
    "/repair/negative-audit/result",
    response_model=NegativeAuditResultResponse,
    dependencies=[Depends(require_agent("negative_audit.result"))],
)
def post_negative_audit_result(body: NegativeAuditResultRequest) -> dict[str, Any]:
    """Record one judge verdict (spec 7). Live mode only: in watch/off the agent never calls this, and the server
    refuses it so a misconfiguration is visible. The ledger write, the caps and the optional hint are atomic (one
    BEGIN IMMEDIATE); an N=1 or cap miss is a recorded no-op, not an error.
    """
    if repair_settings.current().negative_audit_mode != "live":
        raise repair_error(409, "negative_audit_not_live", "the negative audit is not in live mode")
    now = format_time(server_now())
    with immediate_transaction() as conn:
        return record_negative_audit(
            conn,
            project_id=body.project_id,
            intent_id=body.intent_id,
            run_id=body.run_id,
            verdict=body.verdict,
            is_negative=body.is_negative,
            gap=body.gap,
            now=now,
        )


def _owner_for_negative_audit(request: Request) -> None:
    """The owner check of the Negative Audit clear action (spec 8): a `def` dependency, so FastAPI runs it, and the
    slow check it may make, in its threadpool, never on the event loop. Not registered with repair_auth, so
    RepairRoute's async pre-check never calls it. With no owner code configured the action is open, as the Repair
    switch is; with one it is checked first, before the body is used and before the transaction opens.
    """
    repair_owner.require_owner(request, "projects.negative_audit")


@router.post(
    "/repair/negative-audit/clear",
    response_model=NegativeAuditClearResponse,
    dependencies=[Depends(_owner_for_negative_audit)],
)
def post_negative_audit_clear(body: NegativeAuditClearRequest, request: Request) -> dict[str, Any]:
    """Clear an open NA hint (spec 8), owner-gated. Frees the per-project and global slots; N=1 is preserved, so the
    intent is never re-audited. Clearing a row that is not an open hint reports cleared=false.
    """
    now = format_time(server_now())
    with immediate_transaction() as conn:
        cleared = clear_negative_audit(conn, project_id=body.project_id, intent_id=body.intent_id, now=now)
    return {"cleared": cleared}
