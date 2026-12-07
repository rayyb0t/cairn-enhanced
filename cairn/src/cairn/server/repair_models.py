"""Repair layer (shadow mode): the request and response models of the repair endpoints.

Request models ignore unknown fields, so a newer client works with this server, and refuse NaN and Infinity: FastAPI
parses bodies with json.loads, which accepts them, and a stored one would make every later answer about that run
fail. For the same reason, a lone surrogate (the escape of half a surrogate pair, such as \\ud83d, which json.loads
also accepts) becomes U+FFFD in every string of a declared field before the field's rules apply; an unknown field is
ignored, whatever it holds. Every id rule is a full match. A body that fails its model gets FastAPI's own 422.
"""

from __future__ import annotations

import re
from typing import Annotated, Any, ClassVar, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator, model_validator
from pydantic_core import PydanticKnownError

from cairn.server.models import IntentIssue
from cairn.server.repair import (
    DIGEST_MAX_CHARS,
    EVIDENCE_MAX_CHARS,
    EVIDENCE_MAX_ITEMS,
    MODEL_MAX_CHARS,
    NA_GAP_MAX_CHARS,
    NEXT_STEP_MAX_CHARS,
    RAW_OUTPUT_MAX_CHARS,
    REASON_MAX_CHARS,
    clean_text,
    replace_lone_surrogates,
)
from cairn.server.repair_owner import OwnerState
from cairn.server.repair_settings import BlockedBy, NegativeAuditMode

# The largest budget, and so the bound of every number that enters time arithmetic.
MAX_SECONDS = 604800
# The register fields of a run on the wrapper path (spec 7.1), null or an integer. A JSON array or object in either is
# refused before anything walks it, and its 422 does not echo it (routers/repair.py, RepairRoute): json.loads reads
# arrays nested far past Python's recursion limit, which a recursive walk would reach, a 500.
CEILING_FIELDS = ("ceiling_seconds", "seal_margin_seconds")
# The dispatcher's run ids (uuid4 hex). A path parameter: the route checks it with valid_run_id (a coded 422).
RUN_ID_PATTERN = r"[A-Za-z0-9][A-Za-z0-9_.-]{7,63}"
# One rule for every session id (the dispatcher, this server and the copy), plus: no "..".
SESSION_ID_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$"
REVIEW_ID_PATTERN = r"^[A-Za-z0-9_.:-]{8,64}$"
CLI_TYPE_PATTERN = r"^[a-z0-9_-]{1,32}$"
OUTCOME_PATTERN = r"^[a-z_]{1,32}$"

Fallback = Literal["model_timeout", "model_error", "invalid_output", "transcript_unreadable", "digest_error"]
ReviewStatus = Literal["pending", "open", "late", "reviewed", "not_reviewed", "not_reviewable", "closed"]


def valid_run_id(value: str) -> bool:
    """The run id rule as a full match: with re.match, "$" would also accept a trailing newline."""
    return re.fullmatch(RUN_ID_PATTERN, value) is not None


def refuse_array_or_object(value: Any, error_type: Literal["int_type", "bool_type"]) -> Any:
    """`value`, unless it is a JSON array or object, which is refused with the type rule's own error, as pydantic gives
    it for any array or object in an integer or a boolean field.

    For the Phase 3 fields that hold a number or a boolean (each model's SCALAR_FIELDS), in a validator that runs before
    _RepairRequest's surrogate pass, which walks arrays and objects by recursion: json.loads reads one nested far past
    Python's recursion limit, which that walk, or the 422's echo of it, would reach, a 500 (spec 12.3).
    """
    if isinstance(value, list | dict):
        raise PydanticKnownError(error_type)
    return value


class _RepairRequest(BaseModel):
    model_config = ConfigDict(extra="ignore", allow_inf_nan=False)

    @field_validator("*", mode="before")
    @classmethod
    def no_lone_surrogates(cls, value: Any) -> Any:
        # Before the field's own rules: pydantic refuses a lone surrogate in every constrained field, so a digest holding
        # one would be refused on every retry, with a 422 that could not even be written. Pydantic calls this for each
        # field the model declares, and never for an unknown one, which stays ignored whatever it holds, as today's
        # endpoints ignore it: also lists nested deeper than Python's recursion limit, which json.loads reads.
        return replace_lone_surrogates(value)


# --------------------------------------------------------------------------- requests

LocatorKey = Annotated[str, StringConstraints(max_length=64)]
LocatorValue = Annotated[str, StringConstraints(max_length=1024)]


class RunRegisterRequest(_RepairRequest):
    """PUT /repair/runs/{run_id} (dispatcher token)."""

    project_id: str = Field(min_length=1, max_length=128)
    intent_id: str = Field(min_length=1, max_length=128)
    worker: str = Field(min_length=1, max_length=128)
    cli_type: str = Field(pattern=CLI_TYPE_PATTERN)
    execution: Literal["container", "local"]
    budget_seconds: int = Field(ge=1, le=MAX_SECONDS)
    session_id: str | None = Field(default=None, pattern=SESSION_ID_PATTERN)
    # Used only when the PUT creates the row, and there checked against budget_seconds by the route.
    started_seconds_ago: float = Field(default=0.0, ge=0)
    # Opaque to the server: stored and returned verbatim, never interpreted.
    locator: dict[LocatorKey, LocatorValue | None] = Field(default_factory=dict, max_length=8)
    # A run on the wrapper path (spec 7.1): its outer timeout and its seal margin, both or neither, set once. The route
    # checks their rules (a coded 422, bad_ceiling); a value that is not an integer fails the model, as any field does.
    ceiling_seconds: int | None = None
    seal_margin_seconds: int | None = None

    # The fields refused as an array or an object before anything walks them, whose 422 does not echo such a value.
    SCALAR_FIELDS: ClassVar[tuple[str, ...]] = CEILING_FIELDS

    @field_validator(*CEILING_FIELDS, mode="before")
    @classmethod
    def not_an_array_or_object(cls, value: Any) -> Any:
        # Before _RepairRequest's surrogate pass, which a field's own validator precedes and which walks arrays and
        # objects by recursion: an array or object in either field is refused here, at any depth, with the integer
        # rule's own error (int_type), as pydantic gives it for any array or object. Any other value goes on to that
        # pass and the field's rules, as before.
        if isinstance(value, list | dict):
            raise PydanticKnownError("int_type")
        return value

    @field_validator("session_id")
    @classmethod
    def no_parent_reference(cls, value: str | None) -> str | None:
        if value is not None and ".." in value:
            raise ValueError("must not contain ..")
        return value


class RunEndRequest(_RepairRequest):
    """POST /repair/runs/{run_id}/end (dispatcher token): once when the process exits, once with the outcome."""

    outcome: str | None = Field(default=None, pattern=OUTCOME_PATTERN)
    timed_out: bool | None = None
    cancelled: bool | None = None
    returncode: int | None = None
    exited_seconds_ago: float | None = Field(default=None, ge=0, le=MAX_SECONDS)
    # Phase 3 (spec 7.5), in the exit report of a run on the wrapper path: the highest version the dispatcher wrote to
    # the run's deadline file, and true when it stopped waiting at the overrun bound. Each is added to outcome_json
    # only when sent; a version above the run's is ignored by /end rather than refused, which would lose the end.
    applied_version: int | None = Field(default=None, ge=1)
    deadline_overrun: bool | None = None

    SCALAR_FIELDS: ClassVar[tuple[str, ...]] = ("applied_version", "deadline_overrun")

    @field_validator("applied_version", mode="before")
    @classmethod
    def applied_version_not_an_array_or_object(cls, value: Any) -> Any:
        return refuse_array_or_object(value, "int_type")

    @field_validator("deadline_overrun", mode="before")
    @classmethod
    def deadline_overrun_not_an_array_or_object(cls, value: Any) -> Any:
        return refuse_array_or_object(value, "bool_type")


class SyncRequest(_RepairRequest):
    """POST /repair/runs/{run_id}/sync (dispatcher token): the highest version the dispatcher has written to the run's
    deadline file. One above the run's version is refused by the route (a coded 422, bad_applied_version).
    """

    applied_version: int = Field(ge=1)

    SCALAR_FIELDS: ClassVar[tuple[str, ...]] = ("applied_version",)
    # Its 422 does not echo a whole body that is an array, an object or raw bytes either (RepairRoute): json.loads reads
    # an array nested far past Python's recursion limit, and the bytes of a body sent without a JSON content type need
    # not be UTF-8, either of which would turn the 422 into a 500 (spec 12.3). Phase 2's request models keep FastAPI's
    # echo of a whole body.
    WHOLE_BODY_NOT_ECHOED: ClassVar[bool] = True

    @field_validator("applied_version", mode="before")
    @classmethod
    def not_an_array_or_object(cls, value: Any) -> Any:
        return refuse_array_or_object(value, "int_type")


class SealRequest(_RepairRequest):
    """POST /repair/runs/{run_id}/seal (dispatcher token): the version the dispatcher has written to the run's deadline
    file, which must be the run's (409 stale_version otherwise).
    """

    expected_version: int

    SCALAR_FIELDS: ClassVar[tuple[str, ...]] = ("expected_version",)
    # As the sync's (SyncRequest).
    WHOLE_BODY_NOT_ECHOED: ClassVar[bool] = True

    @field_validator("expected_version", mode="before")
    @classmethod
    def not_an_array_or_object(cls, value: Any) -> Any:
        return refuse_array_or_object(value, "int_type")


EvidenceItem = Annotated[str, StringConstraints(min_length=1, max_length=EVIDENCE_MAX_CHARS)]


class ReviewRequest(_RepairRequest):
    """POST /repair/runs/{run_id}/reviews (agent token). The limits equal the stored limits."""

    review_id: str = Field(pattern=REVIEW_ID_PATTERN)
    window: int = Field(ge=1, le=1000)
    decision: Literal["continue", "extend", "detach"]
    reason: str = Field(min_length=1, max_length=REASON_MAX_CHARS)
    evidence: list[EvidenceItem] = Field(default_factory=list, max_length=EVIDENCE_MAX_ITEMS)
    next_step: str | None = Field(default=None, max_length=NEXT_STEP_MAX_CHARS)
    fallback: Fallback | None = None
    expected_version: int | None = None
    # The run's elapsed_seconds in the poll that started the review: the digest's time.
    digest_elapsed_seconds: float = Field(ge=0, le=MAX_SECONDS)
    transcript_cut_seconds: float | None = Field(default=None, ge=0)
    model: str | None = Field(default=None, max_length=MODEL_MAX_CHARS)
    digest: str | None = Field(default=None, max_length=DIGEST_MAX_CHARS)
    raw_output: str | None = Field(default=None, max_length=RAW_OUTPUT_MAX_CHARS)
    # Phase 3 (spec 7.2, 10.1): the agent's statement that its reviewer pin is in force and its reviewer is reached over
    # TLS. In apply mode, an extend without it is refused (reviewer_not_pinned); in shadow mode it changes nothing.
    reviewer_pinned: bool | None = None

    # The fields refused as an array or an object before anything walks them, whose 422 does not echo such a value.
    SCALAR_FIELDS: ClassVar[tuple[str, ...]] = ("reviewer_pinned",)

    @field_validator("reviewer_pinned", mode="before")
    @classmethod
    def reviewer_pinned_not_an_array_or_object(cls, value: Any) -> Any:
        return refuse_array_or_object(value, "bool_type")

    @field_validator("reason")
    @classmethod
    def not_blank_after_cleaning(cls, value: str) -> str:
        if not clean_text(value):
            raise ValueError("must not be blank")
        return value

    @model_validator(mode="after")
    def fallback_is_a_continue(self) -> ReviewRequest:
        if self.fallback is not None and self.decision != "continue":
            raise ValueError("a fallback review must have decision continue")
        return self


class UpdateProjectRepairRequest(BaseModel):
    """PUT /projects/{project_id}/repair. A plain bool, as bootstrap_enabled: a value it cannot read is a 422."""

    enabled: bool


# --------------------------------------------------------------------------- responses


class ReviewRules(BaseModel):
    open_fraction: float
    close_fraction: float
    accept_margin_seconds: int
    min_window_seconds: int
    digest_time_margin_seconds: int
    reviewable_cli_types: list[str]


class RunIntent(BaseModel):
    description: str
    from_: list[str] = Field(alias="from")

    model_config = ConfigDict(populate_by_name=True)


class RunWindow(BaseModel):
    number: int
    start_at: str
    end_at: str
    seconds: int
    review_opens_at: str
    review_closes_at: str
    review_accept_until: str
    reviewable: bool
    review_status: ReviewStatus


class ReviewSummary(BaseModel):
    window: int
    review_id: str
    source: Literal["agent", "server"]
    decision: str
    issue_id: int | None = None
    created_at: str


class StoredReview(ReviewSummary):
    """A review as stored: its detail (any keys) plus the digest, its SHA-256 and the raw output."""

    model_config = ConfigDict(extra="allow")

    digest: str | None = None
    digest_sha256: str | None = None
    raw_output: str | None = None


class _RunViewFields(BaseModel):
    run_id: str
    project_id: str
    intent_id: str
    intent: RunIntent
    worker: str
    cli_type: str
    execution: str
    session_id: str | None = None
    locator: dict[str, Any]
    budget_seconds: int
    started_at: str
    deadline_at: str
    version: int
    slices_used: int
    # running, sealed, over_budget (live past its deadline) or ended
    state: str
    elapsed_seconds: int | None = None
    remaining_seconds: int | None = None
    window: RunWindow
    registered_at: str
    updated_at: str
    ended_at: str | None = None
    end_reason: str | None = None
    last_alive_at: str | None = None
    outcome: str | None = None
    fact_id: str | None = None
    # Phase 3 (spec 7.6), as stored: the ceiling and seal margin are NULL on the forward path, the slice for a run
    # registered before Phase 3.
    ceiling_seconds: int | None = None
    seal_margin_seconds: int | None = None
    applied_version: int
    slice_seconds: int | None = None


class RunView(_RunViewFields):
    """A run as register, /end and GET /repair/runs return it, with review summaries."""

    reviews: list[ReviewSummary]


class RunDetailView(_RunViewFields):
    """GET /repair/runs/{run_id}: the run with its full stored reviews."""

    reviews: list[StoredReview]


class RunRegisterResponse(BaseModel):
    created: bool
    run: RunView


class RunEndResponse(BaseModel):
    run: RunView


class SyncWindow(BaseModel):
    """The run's current window, as a sync or a seal answers it."""

    number: int
    start_at: str
    end_at: str
    review_accept_until: str
    reviewable: bool


class SyncResponse(BaseModel):
    """POST /repair/runs/{run_id}/sync and /seal (spec 7.3, 7.4): the run's deadline as the server holds it, the time
    left by the server's own clock, and its current window. The ceiling and seal margin are as stored, NULL on the
    forward path. A seal's 409 stale_version carries these fields too.
    """

    run_id: str
    # running, sealed, over_budget (live past its deadline) or ended
    state: str
    version: int
    started_at: str
    deadline_at: str
    # null once the run has ended
    remaining_seconds: int | None = None
    seal_margin_seconds: int | None = None
    ceiling_seconds: int | None = None
    applied_version: int
    server_time: str
    window: SyncWindow


class RunListResponse(BaseModel):
    server_time: str
    shadow: bool
    slice_seconds: int
    negative_audit: NegativeAuditMode = "off"  # the NA sub-flag, read from the poll so the agent sweeps only when on (spec NA 2, 11)
    review_rules: ReviewRules
    runs: list[RunView]
    next_cursor: str | None = None


class ReviewRecord(BaseModel):
    run_id: str
    window: int
    review_id: str
    source: Literal["agent", "server"]
    decision: str
    issue_id: int | None = None
    created_at: str


class ReviewResponse(BaseModel):
    """A review post's answer: the server's mode when the review was recorded, and whether the apply step changed its
    run (true only for a granted extension, spec 7.2), as stored, also on a replay.
    """

    created: bool
    mode: Literal["shadow", "apply"]
    applied: bool
    review: ReviewRecord
    issue: IntentIssue | None = None


class ReviewDetails(BaseModel):
    """One agent review as the owner reads it (GET /projects/{project_id}/repair/reviews, spec 7.9): the review's own
    columns, and the display copies of its texts, cut from its stored detail as Phase 2's issue cuts them. Never the
    digest or the raw output.
    """

    issue_id: int | None = None
    run_id: str
    intent_id: str
    window: int
    decision: str
    created_at: str
    reason: str
    evidence: list[str]
    next_step: str | None = None
    fallback: str | None = None
    model: str | None = None
    display_truncated: bool


class ReviewDetailsResponse(BaseModel):
    """GET /projects/{project_id}/repair/reviews: the project's agent reviews, newest first."""

    reviews: list[ReviewDetails]


class RolesConfigured(BaseModel):
    agent: bool
    dispatcher: bool


class RepairSettingsView(BaseModel):
    """GET /repair/settings: the start-up settings, read-only; there is no update model. Phase 2's keys first, in
    Phase 2's order, then Phase 3's: the answer follows this field order.
    """

    shadow: bool
    slice_seconds: int
    max_extensions_per_run: int
    max_extended_runs: int
    max_detached_per_project: int
    max_detached_total: int
    max_detached_seconds: int
    review: ReviewRules
    roles_configured: RolesConfigured
    agent_last_seen_at: str | None = None
    max_extensions_per_intent: int
    apply_requested: bool
    apply_blocked_by: BlockedBy | None = None
    owner_code: OwnerState
    negative_audit: NegativeAuditMode = "off"


# --------------------------------------------------------------------------- negative audit (v1)


class NegativeAuditCandidate(BaseModel):
    """One concluded intent the sweep may judge (GET /repair/negative-audit/candidates). Structural fields only: the
    agent resolves the conclusion/scope texts and the transcript itself. ``downstream_count`` 0 means the produced fact
    is a graph leaf (a likely dead-end negative) — an ordering signal, never a filter.
    """

    project_id: str
    intent_id: str
    description: str
    from_: list[str] = Field(alias="from")
    to_fact_id: str | None = None
    run_id: str | None = None
    cli_type: str | None = None
    downstream_count: int
    created_at: str
    concluded_at: str | None = None

    model_config = ConfigDict(populate_by_name=True)


class NegativeAuditCandidatesResponse(BaseModel):
    server_time: str
    negative_audit: NegativeAuditMode
    candidates: list[NegativeAuditCandidate]


class NegativeAuditResultRequest(_RepairRequest):
    """POST /repair/negative-audit/result (agent token): the judge's verdict for one concluded intent. A ledger row is
    written (and a hint, when unearned) only in live mode and only under the caps; watch mode writes nothing.
    """

    project_id: str = Field(min_length=1, max_length=128)
    intent_id: str = Field(min_length=1, max_length=128)
    run_id: str | None = Field(default=None, max_length=64)
    is_negative: bool
    verdict: Literal["earned", "unearned", "inconclusive"]
    gap: str | None = Field(default=None, max_length=NA_GAP_MAX_CHARS)

    SCALAR_FIELDS: ClassVar[tuple[str, ...]] = ("is_negative",)

    @field_validator("is_negative", mode="before")
    @classmethod
    def is_negative_not_an_array_or_object(cls, value: Any) -> Any:
        # Before _RepairRequest's surrogate pass, which a field's own validator precedes; a JSON array/object for a
        # scalar field is refused rather than coerced.
        return refuse_array_or_object(value, "bool_type")

    @field_validator("run_id")
    @classmethod
    def run_id_well_formed(cls, value: str | None) -> str | None:
        if value is not None and not valid_run_id(value):
            raise ValueError("invalid run id")
        return value

    @model_validator(mode="after")
    def gap_required_for_unearned(self) -> NegativeAuditResultRequest:
        # An "unearned" verdict is the only one that writes a hint, and a hint without its gap note is useless; the
        # judge must supply the gap. "earned"/"inconclusive" never carry one.
        if self.verdict == "unearned" and not (self.gap and self.gap.strip()):
            raise ValueError("an unearned verdict must carry a gap")
        return self


class NegativeAuditResultResponse(BaseModel):
    recorded: bool
    state: str
    hinted: bool
    issue: IntentIssue | None = None


class NegativeAuditClearRequest(_RepairRequest):
    """POST /repair/negative-audit/clear (owner token): clear an open hint, freeing its per-project/global slot."""

    project_id: str = Field(min_length=1, max_length=128)
    intent_id: str = Field(min_length=1, max_length=128)


class NegativeAuditClearResponse(BaseModel):
    cleared: bool
