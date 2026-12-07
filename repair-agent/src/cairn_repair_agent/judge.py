"""One Negative Audit judgement (spec NA §6): the concluded intent's grounding, the model call, the validation.

This mirrors `review.py`. `judge_candidate` never raises: on any failure it logs and returns None, and the sweep then
writes nothing for the intent and leaves it in the pool (precision bias, invariant I7) — a transient failure never
becomes a flag. The grounding's four parts (goal, declared scope, conclusion, and a bounded slice of what the run
tried) are all untrusted run/target content; each is cleaned by `digest.clean_text` — the §9.6 redaction and
neutralisation the review digest uses — before it enters the prompt, so the judge has the reviewer's hardening, and a
fresh nonce wraps the block. The judge uses the agent's first reviewer, its transport, retries and deadline, with the
judge's own system prompt and schema (`model.judge_request_body`); the review path's bytes are untouched.

Candidates come from `GET /repair/negative-audit/candidates` (spec NA §4) as plain JSON; `parse_candidates` reads them
defensively (ids checked, unreadable entries dropped) and `choose` orders them by suspicion (spec NA §5): a leaf
first, then the thinner and older, one per sweep.
"""

from __future__ import annotations

import logging
import re
import secrets
from collections import Counter
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime

from . import judge_prompt
from .digest import clean_text, facts_for_run
from .judge_decision import InvalidJudgeError, JudgeDecision, validate_judge_answer
from .mirror import Unavailable, read_copy, valid_project_id, valid_run_id
from .model import judge_request_body
from .review import ReviewEnvironment
from .server import ServerAnswer
from .transcripts import CLI_TYPES, ToolCall, parse_transcript

logger = logging.getLogger(__name__)

JUDGE_DEADLINE_SECONDS = 120.0  # the model deadline of one judgement, on the monotonic clock (a background sweep)
FACTS_TIMEOUT_SECONDS = 10.0  # the GET /projects call that grounds scope and conclusion
TRIED_RAW_BUDGET = 12000  # how much rendered tool-call text is cleaned (kept small: clean_text is for short texts)
TRIED_MAX_CHARS = 12000  # the cleaned slice's final bound in the prompt
COMMAND_MAX_CHARS = 400  # a single call's command/target, before cleaning
OUTPUT_HEAD_CHARS = 160  # a single call's output head, before cleaning
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)  # `since` for source facts, which do not depend on it
_SAFE_ID = re.compile(r"[A-Za-z0-9_.:-]{1,128}")


@dataclass(frozen=True)
class Candidate:
    """One concluded intent the Negative Audit may judge (spec NA §4). The structural ordering proxies
    (`downstream_count`, `created_at`) order the pool; they are never a negative-vs-finding verdict."""

    project_id: str
    intent_id: str
    goal: str  # the intent's description
    source_ids: tuple[str, ...]  # the intent's `from`: the source facts it started from
    to_fact_id: str | None  # the single fact it produced
    run_id: str | None
    cli_type: str | None
    downstream_count: int
    created_at: str


def _safe_id(value: object) -> str | None:
    return value if isinstance(value, str) and _SAFE_ID.fullmatch(value) else None


def _candidate(item: object) -> Candidate | None:
    """One candidate from the answer, or None when its shape or ids are not as spec NA §4 gives them."""
    if not isinstance(item, Mapping):
        return None
    project_id, intent_id = item.get("project_id"), item.get("intent_id")
    if not valid_project_id(project_id) or _safe_id(intent_id) is None:
        return None
    goal = item.get("description")
    source_ids = tuple(value for value in item.get("from", []) if _safe_id(value) is not None) if isinstance(
        item.get("from"), list
    ) else ()
    to_fact_id = _safe_id(item.get("to_fact_id"))
    run_id = item.get("run_id") if valid_run_id(item.get("run_id")) else None
    cli_type = item.get("cli_type") if item.get("cli_type") in CLI_TYPES else None
    downstream = item.get("downstream_count")
    created_at = item.get("created_at")
    if not isinstance(goal, str) or type(downstream) is not int or not isinstance(created_at, str):
        return None
    return Candidate(
        project_id=project_id,
        intent_id=intent_id,
        goal=goal,
        source_ids=source_ids,
        to_fact_id=to_fact_id,
        run_id=run_id,
        cli_type=cli_type,
        downstream_count=downstream,
        created_at=created_at,
    )


def parse_candidates(answer: ServerAnswer) -> tuple[str | None, list[Candidate]]:
    """`(mode, candidates)` from a `GET /repair/negative-audit/candidates` answer. `mode` is `"watch"` or `"live"`, or
    None when the answer is off, malformed or not 200 — the sweep then does nothing (inert when off, spec NA §11)."""
    body = answer.body
    if answer.status != 200 or not isinstance(body, Mapping):
        return None, []
    mode = body.get("negative_audit")
    if mode not in ("watch", "live"):
        return None, []
    items = body.get("candidates")
    if not isinstance(items, list):
        return mode, []
    out = [candidate for item in items if (candidate := _candidate(item)) is not None]
    return mode, out


def choose(
    candidates: Sequence[Candidate], *, seen: set[tuple[str, str]], projects: frozenset[str] | None
) -> Candidate | None:
    """The one candidate to judge this sweep (spec NA §5): of those in scope and not yet judged this process, the most
    suspicious — a leaf (`downstream_count == 0`) first, then the thinner and older. None when none qualifies."""
    eligible = [
        candidate
        for candidate in candidates
        if (projects is None or candidate.project_id in projects)
        and (candidate.project_id, candidate.intent_id) not in seen
    ]
    eligible.sort(key=lambda c: (c.downstream_count, c.created_at, c.intent_id))
    return eligible[0] if eligible else None


def _fact_description(project: object, fact_id: str) -> str | None:
    """The description of the fact `fact_id` in a `GET /projects/{id}` answer, or None when it is not found."""
    if not isinstance(project, Mapping):
        return None
    facts = project.get("facts")
    if not isinstance(facts, list):
        return None
    for item in facts:
        if isinstance(item, Mapping) and item.get("id") == fact_id and isinstance(item.get("description"), str):
            return item["description"]
    return None


def _render_call(call: ToolCall) -> str:
    """One tool call as a short line: the tool, its command or target, how it finished, and a head of its output."""
    tool = call.tool if isinstance(call.tool, str) and call.tool else call.kind
    what = call.command or call.target or (", ".join(call.paths) if call.paths else "")
    line = f"- [{tool}] {what[:COMMAND_MAX_CHARS]}".rstrip()
    if call.status:
        line += f" -> {call.status}"
    if call.exit_code is not None:
        line += f" (exit {call.exit_code})"
    if call.output:
        head = " ".join(call.output.split())[:OUTPUT_HEAD_CHARS]
        if head:
            line += f" | out: {head}"
    return line


def _tried(candidate: Candidate, env: ReviewEnvironment) -> str | None:
    """A bounded, uncleaned slice of what the run tried: a header with the call and message counts, then its tool
    calls rendered until the raw budget is reached (spec NA §6). None when no usable transcript copy exists."""
    if candidate.run_id is None or candidate.cli_type is None:
        return None
    transcripts = env.config.transcripts
    try:
        copy = read_copy(
            transcripts.root, candidate.project_id, candidate.run_id, transcripts.max_bytes, sleep=env.sleep
        )
    except Exception as exc:  # a failed read is simply no copy (the judge then uses goal/scope/conclusion only)
        logger.warning("repair negative audit transcript read failed run=%s error=%s", candidate.run_id, type(exc).__name__)
        return None
    if isinstance(copy, Unavailable):
        return None
    try:
        transcript = parse_transcript(candidate.cli_type, copy.data)
    except Exception as exc:
        logger.warning("repair negative audit transcript parse failed run=%s error=%s", candidate.run_id, type(exc).__name__)
        return None
    lines = [f"The run made {len(transcript.calls)} tool calls and {len(transcript.messages)} messages."]
    total, omitted = len(lines[0]), 0
    for call in transcript.calls:
        if total >= TRIED_RAW_BUDGET:
            omitted += 1
            continue
        rendered = _render_call(call)
        lines.append(rendered)
        total += len(rendered) + 1
    if omitted:
        lines.append(f"(... {omitted} further tool calls omitted for length ...)")
    return "\n".join(lines)


def judge_candidate(candidate: Candidate, env: ReviewEnvironment) -> JudgeDecision | None:
    """One judgement of the concluded intent, or None when it could not be made (see the module docstring)."""
    logger.info(
        "repair negative audit judge started project=%s intent=%s run=%s cli=%s downstream=%s",
        candidate.project_id,
        candidate.intent_id,
        candidate.run_id or "-",
        candidate.cli_type or "-",
        candidate.downstream_count,
    )
    deadline = env.monotonic() + JUDGE_DEADLINE_SECONDS
    goal_raw, conclusion_raw, scope_raw = candidate.goal, "", []
    timeout = max(1.0, min(FACTS_TIMEOUT_SECONDS, deadline - env.monotonic()))
    try:
        answer = env.server.get_project(candidate.project_id, timeout=timeout)
    except Exception as exc:
        logger.warning("repair negative audit project read failed project=%s error=%s", candidate.project_id, type(exc).__name__)
        answer = None
    if answer is not None and answer.status == 200:
        sources, _ = facts_for_run(
            answer.body, intent_from=list(candidate.source_ids), own_intent_id=candidate.intent_id, since=_EPOCH
        )
        scope_raw = [(fact.fact_id, fact.description) for fact in sources] if sources else []
        if candidate.to_fact_id is not None:
            conclusion_raw = _fact_description(answer.body, candidate.to_fact_id) or ""
    tried_raw = _tried(candidate, env)

    counts: Counter[str] = Counter()
    goal = clean_text(goal_raw, env.exact, counts)
    scope = [(clean_text(fid, env.exact, counts), clean_text(desc, env.exact, counts)) for fid, desc in scope_raw]
    conclusion = clean_text(conclusion_raw, env.exact, counts)
    tried = clean_text(tried_raw, env.exact, counts) if tried_raw else None
    if tried is not None and len(tried) > TRIED_MAX_CHARS:
        tried = tried[:TRIED_MAX_CHARS] + "\n(... slice truncated for length ...)"

    judge_text = judge_prompt.judge_input(
        nonce=secrets.token_hex(8), goal=goal, scope=scope, conclusion=conclusion, tried=tried
    )
    try:
        result = env.reviewer.call(
            judge_text,
            run=candidate.intent_id,
            deadline=deadline,
            body=judge_request_body(env.reviewer.settings, judge_text),
        )
    except Exception as exc:  # the model call must never end the sweep thread
        logger.warning("repair negative audit judge model error intent=%s error=%s", candidate.intent_id, type(exc).__name__)
        return None
    if result.fallback is not None:
        logger.warning(
            "repair negative audit judge no decision intent=%s fallback=%s cause=%s",
            candidate.intent_id,
            result.fallback,
            result.cause,
        )
        return None
    try:
        decision = validate_judge_answer(result.text or "")
    except InvalidJudgeError as invalid:
        logger.warning("repair negative audit judge invalid output intent=%s cause=%s", candidate.intent_id, invalid.cause)
        return None
    except Exception as exc:  # validation must never end the thread either
        logger.warning("repair negative audit judge not valid intent=%s error=%s", candidate.intent_id, type(exc).__name__)
        return None
    logger.info(
        "repair negative audit judged intent=%s is_negative=%s verdict=%s confidence=%s truncated=%s",
        candidate.intent_id,
        decision.is_negative,
        decision.verdict,
        decision.confidence,
        decision.truncated,
    )
    return decision
