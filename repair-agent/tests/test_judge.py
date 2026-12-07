"""The Negative Audit judge's candidate handling (docs/specs/negative-audit.md NA §4, §5, §6): reading the candidates
answer defensively, choosing the most suspicious one, and rendering a tool call. The full judgement (grounding +
clean_text + model call + validation) is exercised end to end in test_negative_audit_loop.py, through a real agent.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from cairn_repair_agent import judge
from cairn_repair_agent.server import ServerAnswer
from cairn_repair_agent.transcripts import ToolCall

RUN_ID = "run-00000001"  # 12 chars: passes the server's run-id rule (8 to 64, leading alnum)


def candidate_dict(**changes: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "project_id": "proj_001",
        "intent_id": "i001",
        "description": "Find an open database port.",
        "from": ["f001"],
        "to_fact_id": "f002",
        "run_id": RUN_ID,
        "cli_type": "claudecode",
        "downstream_count": 0,
        "created_at": "2026-01-01T00:00:01Z",
        "concluded_at": "2026-01-01T00:00:03Z",
    }
    base.update(changes)
    return base


def parse(mode: str = "watch", candidates: list[Any] | None = None, *, status: int = 200) -> Any:
    body = {"server_time": "2026-01-01T00:00:10Z", "negative_audit": mode, "candidates": candidates or []}
    return judge.parse_candidates(ServerAnswer(status=status, body=body))


# --------------------------------------------------------------------------- parse_candidates (NA §4, §11)


def test_parse_reads_a_well_formed_candidate() -> None:
    mode, candidates = parse("watch", [candidate_dict()])
    assert mode == "watch"
    assert len(candidates) == 1
    c = candidates[0]
    assert (c.project_id, c.intent_id, c.goal) == ("proj_001", "i001", "Find an open database port.")
    assert c.source_ids == ("f001",) and c.to_fact_id == "f002"
    assert c.run_id == RUN_ID and c.cli_type == "claudecode"
    assert c.downstream_count == 0 and c.created_at == "2026-01-01T00:00:01Z"


def test_parse_is_inert_when_off_or_malformed() -> None:
    # Off, a missing mode, a non-200, or a body that is not a mapping all yield (None, []) — the sweep then does
    # nothing (inert when off, NA §11). None is the single "do nothing" signal.
    assert parse("off", [candidate_dict()]) == (None, [])
    assert judge.parse_candidates(ServerAnswer(status=200, body={"candidates": []})) == (None, [])
    assert parse("watch", [candidate_dict()], status=503) == (None, [])
    assert judge.parse_candidates(ServerAnswer(status=200, body="not a mapping")) == (None, [])
    assert judge.parse_candidates(ServerAnswer(status=0, body=None, error="Timeout")) == (None, [])


def test_parse_accepts_live_mode() -> None:
    mode, candidates = parse("live", [candidate_dict()])
    assert mode == "live" and len(candidates) == 1


def test_parse_drops_entries_with_bad_ids_or_types() -> None:
    bad = [
        candidate_dict(project_id=""),  # empty project id
        candidate_dict(project_id="../escape"),  # path traversal in the id
        candidate_dict(intent_id="i 001"),  # a space is not allowed in an id
        candidate_dict(description=123),  # the goal must be a string
        candidate_dict(downstream_count="0"),  # must be an int
        candidate_dict(downstream_count=True),  # a bool is not an int here
        candidate_dict(created_at=None),  # must be a string
        "not even a mapping",
    ]
    mode, candidates = parse("watch", [*bad, candidate_dict(intent_id="good")])
    assert mode == "watch"
    assert [c.intent_id for c in candidates] == ["good"]  # only the one well-formed entry survives


def test_parse_tolerates_soft_fields() -> None:
    # A bad to_fact_id / run_id / cli_type is softened to None (not a drop); a non-list `from` becomes empty.
    _mode, candidates = parse(
        "watch",
        [candidate_dict(to_fact_id="bad id!", run_id="short", cli_type="nessus", **{"from": "f001"})],
    )
    assert len(candidates) == 1
    c = candidates[0]
    assert c.to_fact_id is None and c.run_id is None and c.cli_type is None and c.source_ids == ()


def test_parse_handles_candidates_not_a_list() -> None:
    mode, candidates = judge.parse_candidates(
        ServerAnswer(status=200, body={"negative_audit": "watch", "candidates": "nope"})
    )
    assert mode == "watch" and candidates == []


# --------------------------------------------------------------------------- choose (NA §5)


def make(intent_id: str, *, project_id: str = "proj_001", downstream: int = 0, created_at: str = "2026-01-01T00:00:01Z") -> judge.Candidate:
    return judge.Candidate(
        project_id=project_id,
        intent_id=intent_id,
        goal="g",
        source_ids=(),
        to_fact_id="f",
        run_id=None,
        cli_type=None,
        downstream_count=downstream,
        created_at=created_at,
    )


def test_choose_prefers_a_leaf_then_the_thinner_and_older() -> None:
    leaf = make("leaf", downstream=0, created_at="2026-01-01T00:00:05Z")
    thick = make("thick", downstream=3, created_at="2026-01-01T00:00:01Z")
    older_leaf = make("older", downstream=0, created_at="2026-01-01T00:00:02Z")
    chosen = judge.choose([thick, leaf, older_leaf], seen=set(), projects=None)
    assert chosen.intent_id == "older"  # a leaf (downstream 0) wins over the thick one, and the older leaf wins the tie


def test_choose_skips_seen_and_out_of_scope() -> None:
    a = make("a", project_id="proj_001")
    b = make("b", project_id="proj_002")
    # seen de-dups within a process; projects None means all are in scope.
    assert judge.choose([a, b], seen={("proj_001", "a")}, projects=None).intent_id == "b"
    # a projects allow-list keeps only its own; proj_002 is out of scope here.
    assert judge.choose([a, b], seen=set(), projects=frozenset({"proj_001"})).intent_id == "a"
    # nothing eligible -> None
    assert judge.choose([a], seen={("proj_001", "a")}, projects=None) is None
    assert judge.choose([], seen=set(), projects=None) is None


# --------------------------------------------------------------------------- _render_call (NA §6)


def tool_call(**changes: Any) -> ToolCall:
    base: dict[str, Any] = {
        "call_id": "c1",
        "tool": "shell",
        "kind": "shell",
        "started_at": datetime(2026, 1, 1, tzinfo=UTC),
        "line": 1,
    }
    base.update(changes)
    return ToolCall(**base)


def test_render_call_shows_tool_command_status_and_output_head() -> None:
    line = judge._render_call(
        tool_call(command="nmap -p 3306 host", status="OK", exit_code=0, output="3306/tcp closed mysql")
    )
    assert line.startswith("- [shell] nmap -p 3306 host")
    assert "-> OK" in line and "(exit 0)" in line and "out: 3306/tcp closed mysql" in line


def test_render_call_bounds_command_and_output() -> None:
    long_command = "echo " + "A" * 1000
    long_output = "B" * 1000
    line = judge._render_call(tool_call(command=long_command, output=long_output))
    assert len(line) <= len("- [shell] ") + judge.COMMAND_MAX_CHARS + len(" | out: ") + judge.OUTPUT_HEAD_CHARS + 8


def test_render_call_falls_back_to_kind_when_tool_is_missing() -> None:
    line = judge._render_call(tool_call(tool=None, kind="file_read", command=None, target="/etc/passwd"))
    assert line.startswith("- [file_read] /etc/passwd")
