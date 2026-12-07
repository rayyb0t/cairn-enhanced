"""Validation of the Negative Audit judge's answer (spec §6).

Mirrors `decision.py`. The answer text (after the think-block rule, which `model.answer_text` has already applied) must
be exactly one JSON object with the five keys of `JUDGE_SCHEMA` and their types. A verdict of "unearned" must carry a
non-blank "gap" (the hint needs a concrete note); any other verdict drops the gap. Anything else is `InvalidJudgeError`,
and the sweep then writes nothing for this intent and leaves it in the pool (precision bias, I7): a transient bad answer
never becomes a flag. Over-long text is cut, not refused, to the server's limits; `JudgeDecision.truncated` says so. A
cause never quotes the answer: it names fields only.
"""

from __future__ import annotations

import json
import re
import unicodedata
from dataclasses import dataclass

REASON_MAX_CHARS = 2000
GAP_MAX_CHARS = 2000  # the server's NA_GAP_MAX_CHARS
VERDICTS = ("earned", "unearned", "inconclusive")
CONFIDENCES = ("low", "medium", "high")
FIELDS = ("is_negative", "verdict", "gap", "confidence", "reason")
_FIELD_NAME = re.compile(r"[A-Za-z0-9_]{1,64}")
_NAMES_SHOWN = 10
_INVISIBLE = frozenset({"Cc", "Cf"})


class InvalidJudgeError(ValueError):
    """An answer that fails §6's schema; `cause` names the problem (never quotes the answer)."""

    def __init__(self, cause: str) -> None:
        super().__init__(cause)
        self.cause = cause


@dataclass(frozen=True)
class JudgeDecision:
    is_negative: bool
    verdict: str
    gap: str
    confidence: str
    reason: str
    truncated: bool


def _cut(text: str, limit: int) -> tuple[str, bool]:
    text = text.strip()
    return (text, False) if len(text) <= limit else (text[:limit], True)


def _visible(text: str) -> bool:
    """Something is left once whitespace and Unicode Cc and Cf characters are removed (as the server cleans text before
    a not-blank check)."""
    return any(not char.isspace() and unicodedata.category(char) not in _INVISIBLE for char in text)


def _schema_problems(data: dict[object, object]) -> list[str]:
    problems: list[str] = []
    unknown = [key for key in data if key not in FIELDS]
    names = sorted({key if isinstance(key, str) and _FIELD_NAME.fullmatch(key) else "other" for key in unknown})
    problems.extend(names[:_NAMES_SHOWN])
    if len(names) > _NAMES_SHOWN:
        problems.append(f"+{len(names) - _NAMES_SHOWN} more")
    is_negative, verdict, gap, confidence, reason = (data.get(name) for name in FIELDS)
    if not isinstance(is_negative, bool):
        problems.append("is_negative")
    if not isinstance(verdict, str) or verdict not in VERDICTS:
        problems.append("verdict")
    if not isinstance(gap, str):
        problems.append("gap")
    if not isinstance(confidence, str) or confidence not in CONFIDENCES:
        problems.append("confidence")
    if not isinstance(reason, str):
        problems.append("reason")
    return problems


def validate_judge_answer(text: str) -> JudgeDecision:
    """§6 on the answer text. Raises InvalidJudgeError with the cause."""
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise InvalidJudgeError(f"not JSON: {exc.msg}") from None
    except RecursionError:
        raise InvalidJudgeError("not JSON: nested too deeply") from None
    except ValueError:
        raise InvalidJudgeError("not JSON: a value cannot be read") from None
    if not isinstance(data, dict):
        raise InvalidJudgeError("schema: not an object")
    problems = _schema_problems(data)
    if problems:
        raise InvalidJudgeError(f"schema: {','.join(problems)}")
    is_negative: bool = data["is_negative"]
    verdict: str = data["verdict"]
    reason, reason_cut = _cut(data["reason"], REASON_MAX_CHARS)
    if not _visible(reason):
        raise InvalidJudgeError("empty reason")
    gap, gap_cut = _cut(data["gap"], GAP_MAX_CHARS)
    if verdict == "unearned":
        if not _visible(gap):
            raise InvalidJudgeError("unearned without a gap")
    else:
        gap, gap_cut = "", False  # a gap is kept only for an unearned verdict
    return JudgeDecision(
        is_negative=is_negative,
        verdict=verdict,
        gap=gap,
        confidence=data["confidence"],
        reason=reason,
        truncated=reason_cut or gap_cut,
    )
