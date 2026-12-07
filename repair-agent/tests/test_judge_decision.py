"""Validation of the Negative Audit judge's answer (docs/specs/negative-audit.md NA §6), mirroring test_decision.py.

An answer is one JSON object with exactly the five keys and their types. An "unearned" verdict must carry a non-blank
"gap"; any other verdict drops the gap. Anything else is `InvalidJudgeError` (so the sweep writes nothing and the intent
stays in the pool — precision bias, I7). Over-long text is cut, never refused, and a cause never quotes the answer.
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from cairn_repair_agent.judge_decision import (
    GAP_MAX_CHARS,
    REASON_MAX_CHARS,
    InvalidJudgeError,
    JudgeDecision,
    validate_judge_answer,
)


def answer(**fields: Any) -> str:
    base: dict[str, Any] = {
        "is_negative": True,
        "verdict": "earned",
        "gap": "",
        "confidence": "medium",
        "reason": "The run swept the obvious vectors and found nothing.",
    }
    base.update(fields)
    return json.dumps(base)


def invalid_cause(text: str) -> str:
    with pytest.raises(InvalidJudgeError) as caught:
        validate_judge_answer(text)
    return caught.value.cause


# --------------------------------------------------------------------------- the valid shapes


def test_earned_positive_is_accepted_with_no_gap() -> None:
    decision = validate_judge_answer(answer(is_negative=False, verdict="earned", gap=""))
    assert decision == JudgeDecision(
        is_negative=False,
        verdict="earned",
        gap="",
        confidence="medium",
        reason="The run swept the obvious vectors and found nothing.",
        truncated=False,
    )


def test_unearned_keeps_its_gap() -> None:
    decision = validate_judge_answer(
        answer(verdict="unearned", gap="The UDP service on 161 was never probed.", confidence="high")
    )
    assert decision.verdict == "unearned"
    assert decision.gap == "The UDP service on 161 was never probed."
    assert decision.is_negative is True and decision.truncated is False


def test_gap_is_dropped_for_non_unearned_verdicts() -> None:
    for verdict in ("earned", "inconclusive"):
        decision = validate_judge_answer(answer(verdict=verdict, gap="a gap the judge should not have sent"))
        assert decision.gap == "", verdict


@pytest.mark.parametrize("confidence", ["low", "medium", "high"])
def test_every_confidence_is_accepted(confidence: str) -> None:
    assert validate_judge_answer(answer(confidence=confidence)).confidence == confidence


# --------------------------------------------------------------------------- the gap rule (NA §6)


def test_unearned_without_a_gap_is_invalid() -> None:
    assert invalid_cause(answer(verdict="unearned", gap="")) == "unearned without a gap"


def test_unearned_with_a_blank_gap_is_invalid() -> None:
    # The server's not-blank check strips whitespace and invisible controls; the judge mirrors it, so neither a
    # whitespace gap nor one of only zero-width characters can carry a hint.
    for blank in ("   ", "\t\n ", "​​"):
        assert invalid_cause(answer(verdict="unearned", gap=blank)) == "unearned without a gap", repr(blank)


# --------------------------------------------------------------------------- the schema (NA §6)


def test_not_json_is_invalid() -> None:
    assert invalid_cause("not json at all").startswith("not JSON")
    assert invalid_cause("").startswith("not JSON")


def test_a_non_object_top_level_is_invalid() -> None:
    for text in ("[1, 2, 3]", '"a string"', "42", "true", "null"):
        assert invalid_cause(text) == "schema: not an object", text


def test_a_missing_key_is_named() -> None:
    data = json.loads(answer())
    del data["verdict"]
    assert invalid_cause(json.dumps(data)) == "schema: verdict"


def test_wrong_types_are_named() -> None:
    assert "is_negative" in invalid_cause(answer(is_negative="yes"))
    assert "verdict" in invalid_cause(answer(verdict="maybe"))
    assert "confidence" in invalid_cause(answer(confidence="certain"))
    assert "reason" in invalid_cause(answer(reason=123))
    assert "gap" in invalid_cause(answer(gap=123))


def test_unknown_keys_are_reported_and_capped() -> None:
    data = json.loads(answer())
    for n in range(15):
        data[f"extra_{n:02d}"] = 1
    cause = invalid_cause(json.dumps(data))
    assert cause.startswith("schema: ")
    assert "+5 more" in cause  # ten names shown, then a count of the rest


def test_an_empty_reason_is_invalid() -> None:
    assert invalid_cause(answer(reason="   ")) == "empty reason"


# --------------------------------------------------------------------------- truncation and privacy


def test_over_long_reason_and_gap_are_cut_not_refused() -> None:
    decision = validate_judge_answer(
        answer(verdict="unearned", reason="r" * (REASON_MAX_CHARS + 50), gap="g" * (GAP_MAX_CHARS + 50))
    )
    assert len(decision.reason) == REASON_MAX_CHARS
    assert len(decision.gap) == GAP_MAX_CHARS
    assert decision.truncated is True


def test_the_cause_never_quotes_the_answer() -> None:
    # A malformed answer carrying a secret-looking string: the cause names fields only, never the content.
    secret = "SUPER-SECRET-VALUE-9c1f"  # noqa: S105 (a fake value for the test)
    cause = invalid_cause(json.dumps({"verdict": "unearned", "gap": "", "note": secret}))
    assert secret not in cause
