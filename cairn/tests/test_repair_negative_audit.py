"""Negative Audit (v1), server side: the read-only gather, the verdict ledger with its caps, and the owner clear
(docs/specs/negative-audit.md NA §4, §7, §8, §11). These drive the three endpoints over HTTP as the repair agent and
the owner call them, on a fresh database seeded with concluded intents.

The core-unchanged invariant — that the sweep writes only `negative_audits` and `intent_issues` rows, never a core
table, and that GET /repair/runs is byte-identical to Phase 2 with NA off — is pinned by the shadow differential and the
migration check in test_repair_apply_server.py. Here we pin the NA behaviour itself: who is a candidate, when a hint is
written, the three caps (N=1, per-project ≤1, global ≤2), and that off/watch write nothing.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from test_repair_server_support import AGENT, coded, serve, table

from cairn.server import db, repair_owner, repair_settings
from cairn.server.repair import NA_GAP_MAX_CHARS

# An obviously fake owner code and a hash of it (the server tests' pattern): used only by the clear-gate test.
OWNER_CODE = "test-owner-code-of-the-na-tests-00001"
OWNER_HASH_LINE = repair_owner.hash_line(OWNER_CODE, salt=b"na-test-salt-not-a-secret")
OWNER = {repair_owner.OWNER_HEADER: OWNER_CODE}
WRONG_OWNER = {repair_owner.OWNER_HEADER: "a-wrong-owner-code-not-a-secret-0001"}


@pytest.fixture
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[TestClient]:
    yield from serve(tmp_path, monkeypatch)


# --------------------------------------------------------------------------- settings and seeding


def set_mode(*, apply: bool = True, negative_audit: str = "live") -> None:
    """Install the NA mode in force for one test. Apply mode (and so a `live` NA, which degrades to watch without it)
    requires an owner code to be configured, so the code is always installed; the clear action is therefore owner-gated
    in these tests and every `clear()` call carries the owner header (see repair_settings.negative_audit_mode)."""
    repair_settings.configure(apply=apply, negative_audit=negative_audit, owner_code_hash=OWNER_HASH_LINE)


def execute(sql: str, *params: Any) -> None:
    with db.get_conn() as conn:
        conn.execute(sql, params)


def add_project(project_id: str, *, status: str = "active", repair: bool = True) -> str:
    execute(
        "INSERT INTO projects (id, title, status, repair_enabled, created_at) VALUES (?, ?, ?, ?, ?)",
        project_id,
        project_id,
        status,
        int(repair),
        "2026-01-01T00:00:00Z",
    )
    return project_id


def add_fact(project_id: str, fact_id: str, description: str = "a fact") -> None:
    execute("INSERT INTO facts (id, project_id, description) VALUES (?, ?, ?)", fact_id, project_id, description)


def add_intent(
    project_id: str,
    intent_id: str,
    *,
    to_fact_id: str | None,
    sources: tuple[str, ...] = (),
    created_at: str = "2026-01-01T00:00:01Z",
    concluded_at: str | None = "2026-01-01T00:00:03Z",
    worker: str = "codex",
    description: str = "investigate the thing",
) -> None:
    """A seeded intent and its source edges. A concluded intent has `to_fact_id` set and `concluded_at` set; the gather
    keys on `to_fact_id` (NULL ⇒ still running, 'goal' ⇒ the completion intent), so both are given here for realism.
    """
    execute(
        "INSERT INTO intents (id, project_id, to_fact_id, description, creator, worker, created_at, concluded_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        intent_id,
        project_id,
        to_fact_id,
        description,
        "reasoner",
        worker,
        created_at,
        concluded_at,
    )
    for fact_id in sources:
        execute(
            "INSERT INTO intent_sources (intent_id, project_id, fact_id) VALUES (?, ?, ?)",
            intent_id,
            project_id,
            fact_id,
        )


def add_run(project_id: str, intent_id: str, run_id: str, *, registered_at: str, cli_type: str = "claudecode") -> None:
    """A minimal historical repair_runs row (ended, so successive runs of one intent do not collide on the open-run
    unique index). The gather surfaces the newest run's id (by registered_at, then run_id) AND that same run's
    cli_type; both come from this row, not from the intent's `worker` claim."""
    execute(
        "INSERT INTO repair_runs"
        " (run_id, project_id, intent_id, worker, cli_type, execution, budget_seconds, started_at, deadline_at,"
        " registered_at, updated_at, ended_at) VALUES (?, ?, ?, ?, ?, 'container', 1800, ?, ?, ?, ?, ?)",
        run_id,
        project_id,
        intent_id,
        "w1",
        cli_type,
        registered_at,
        registered_at,
        registered_at,
        registered_at,
        registered_at,
    )


def add_ledger(project_id: str, intent_id: str, *, state: str, issue_id: int | None = None) -> None:
    """A pre-existing negative_audits row (a prior sweep), used to exercise N=1 at the gather."""
    now = "2026-01-01T00:00:05Z"
    execute(
        "INSERT INTO negative_audits"
        " (project_id, intent_id, state, verdict, gap, issue_id, run_id, mode, created_at, updated_at)"
        " VALUES (?, ?, ?, 'unearned', NULL, ?, NULL, 'live', ?, ?)",
        project_id,
        intent_id,
        state,
        issue_id,
        now,
        now,
    )


# --------------------------------------------------------------------------- the agent's and owner's calls


def candidates(client: TestClient, headers: Any = AGENT) -> dict[str, Any]:
    response = client.get("/repair/negative-audit/candidates", headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


def result_raw(client: TestClient, body: dict[str, Any], headers: Any = AGENT) -> Any:
    return client.post("/repair/negative-audit/result", json=body, headers=headers)


def result(
    client: TestClient,
    project_id: str,
    intent_id: str,
    *,
    is_negative: bool = True,
    verdict: str = "unearned",
    gap: str | None = "the SMB share at 445 was never probed",
    run_id: str | None = None,
) -> dict[str, Any]:
    body = {
        "project_id": project_id,
        "intent_id": intent_id,
        "run_id": run_id,
        "is_negative": is_negative,
        "verdict": verdict,
        "gap": gap,
    }
    response = result_raw(client, body)
    assert response.status_code == 200, response.text
    return response.json()


def clear(client: TestClient, project_id: str, intent_id: str, headers: Any = OWNER) -> Any:
    return client.post(
        "/repair/negative-audit/clear",
        json={"project_id": project_id, "intent_id": intent_id},
        headers=headers,
    )


def ledger(project_id: str, intent_id: str) -> dict[str, Any] | None:
    rows = table("negative_audits", "WHERE project_id = ? AND intent_id = ?", (project_id, intent_id))
    return rows[0] if rows else None


def na_issues(project_id: str) -> list[dict[str, Any]]:
    return table("intent_issues", "WHERE project_id = ? AND kind = 'negative_audit'", (project_id,))


# --------------------------------------------------------------------------- the gather (NA §4, §11)


def test_candidates_off_is_empty_and_reads_nothing(client: TestClient) -> None:
    """NAC1 (inert when off, NA §11): with NA off the endpoint reports `off` and an empty list even though a perfectly
    eligible concluded intent is seeded — the agent learns NA is off without the pool ever being read."""
    set_mode(negative_audit="off")
    add_project("proj_001")
    add_intent("proj_001", "i001", to_fact_id="f001", sources=("origin",))

    body = candidates(client)
    assert body["negative_audit"] == "off"
    assert body["candidates"] == []


def test_candidates_watch_lists_eligible_and_excludes_the_rest(client: TestClient) -> None:
    """NAC2: watch mode lists the concluded, non-completion intents of active switched-on projects, and excludes the
    still-running intent, the completion intent ('goal') and a seed-fact producer ('origin') per spec 4, an
    already-audited intent (N=1), a stopped project and a switch-off project. Ordering is (project_id, created_at, id);
    each row carries structural fields only."""
    set_mode(negative_audit="watch")
    p = add_project("proj_001")
    add_fact(p, "f001")
    add_fact(p, "f002")
    add_intent(p, "i001", to_fact_id="f001", sources=("origin",), created_at="2026-01-01T00:00:01Z")
    add_intent(p, "i002", to_fact_id="f002", sources=("f001",), created_at="2026-01-01T00:00:02Z")
    add_intent(p, "i003", to_fact_id=None, concluded_at=None, created_at="2026-01-01T00:00:03Z")  # still running
    add_intent(p, "i004", to_fact_id="goal", sources=("origin",), created_at="2026-01-01T00:00:04Z")  # completion
    add_intent(p, "i005", to_fact_id="f009", created_at="2026-01-01T00:00:05Z")  # already audited (below)
    add_ledger(p, "i005", state="earned")
    add_intent(p, "i006", to_fact_id="origin", created_at="2026-01-01T00:00:06Z")  # seed-fact producer (spec 4)

    stopped = add_project("proj_002", status="stopped")
    add_intent(stopped, "i001", to_fact_id="f001")
    off = add_project("proj_003", repair=False)
    add_intent(off, "i001", to_fact_id="f001")

    body = candidates(client)
    assert body["negative_audit"] == "watch"
    listed = [(c["project_id"], c["intent_id"]) for c in body["candidates"]]
    assert listed == [("proj_001", "i001"), ("proj_001", "i002")]

    first, second = body["candidates"]
    assert first["from"] == ["origin"] and first["to_fact_id"] == "f001"
    assert first["downstream_count"] == 1  # f001 is a source of i002, so i001's fact is not a leaf
    assert second["from"] == ["f001"] and second["to_fact_id"] == "f002"
    assert second["downstream_count"] == 0  # f002 feeds nothing: a graph leaf, the likelier dead-end negative
    assert first["description"] == "investigate the thing"
    assert first["concluded_at"] == "2026-01-01T00:00:03Z"


def test_candidates_surface_newest_run_and_cli_type(client: TestClient) -> None:
    """NAC3: a candidate carries the newest repair run's id AND that same run's cli_type, so the agent can find a
    transcript copy and pick the right parser. cli_type is a property of the run, not the intent's `worker` claim
    (a role name like 'reasoner'/'explorer'), so the workers here are deliberately non-CLI names. With no run, both
    run_id and cli_type are null."""
    set_mode(negative_audit="live")
    p = add_project("proj_001")
    add_intent(p, "i001", to_fact_id="f001", worker="primary")
    add_intent(p, "i002", to_fact_id="f002", worker="recon-agent")
    add_intent(p, "i003", to_fact_id="f003", worker="explorer")
    # i001: two runs — the candidate takes the newest run's id and cli_type (as one row).
    add_run(p, "i001", "run-older", registered_at="2026-01-01T00:00:02Z", cli_type="codex")
    add_run(p, "i001", "run-newer", registered_at="2026-01-01T00:00:04Z", cli_type="claudecode")
    add_run(p, "i002", "run-cdx", registered_at="2026-01-01T00:00:02Z", cli_type="codex")
    # i003: no run at all.

    body = candidates(client)
    assert body["negative_audit"] == "live"
    by_id = {c["intent_id"]: c for c in body["candidates"]}
    # run_id and cli_type both come from the SAME newest run — never from the worker claim ('primary').
    assert by_id["i001"]["run_id"] == "run-newer"
    assert by_id["i001"]["cli_type"] == "claudecode"
    assert by_id["i002"]["run_id"] == "run-cdx" and by_id["i002"]["cli_type"] == "codex"
    assert by_id["i003"]["run_id"] is None and by_id["i003"]["cli_type"] is None


# --------------------------------------------------------------------------- the verdict ledger (NA §7)


def test_result_refused_unless_live(client: TestClient) -> None:
    """NAR1 (inert when off/watch, NA §11): the result endpoint is refused with 409 in off and in watch mode, and no
    ledger row is written. Only live mode records."""
    add_project("proj_001")
    add_intent("proj_001", "i001", to_fact_id="f001")
    for mode in ("off", "watch"):
        set_mode(negative_audit=mode)
        response = result_raw(
            client,
            {"project_id": "proj_001", "intent_id": "i001", "is_negative": True, "verdict": "unearned", "gap": "x"},
        )
        coded(response, 409, "negative_audit_not_live")
    assert ledger("proj_001", "i001") is None


def test_result_positive_is_always_earned(client: TestClient) -> None:
    """NAR2 (trust positives, invariant I7): a reported finding (is_negative false) is recorded `earned` and never
    hinted, whatever the verdict field says — the audit only ever questions negatives."""
    set_mode(negative_audit="live")
    add_project("proj_001")
    add_intent("proj_001", "i001", to_fact_id="f001")

    answer = result(client, "proj_001", "i001", is_negative=False, verdict="unearned", gap="ignored for a positive")
    assert (answer["recorded"], answer["state"], answer["hinted"]) == (True, "earned", False)
    assert answer["issue"] is None
    row = ledger("proj_001", "i001")
    assert row is not None and row["state"] == "earned" and row["issue_id"] is None and row["gap"] is None
    assert na_issues("proj_001") == []


def test_result_unearned_with_gap_writes_one_hint(client: TestClient) -> None:
    """NAR3: an unearned negative with a concrete gap, under the caps, is recorded `hinted` and writes exactly one
    advisory intent_issues row of kind negative_audit whose detail is {verdict: suspected, gap: ...}."""
    set_mode(negative_audit="live")
    add_project("proj_001")
    add_intent("proj_001", "i001", to_fact_id="f001")

    answer = result(client, "proj_001", "i001", gap="UDP services were never scanned", run_id=None)
    assert (answer["recorded"], answer["state"], answer["hinted"]) == (True, "hinted", True)
    assert answer["issue"]["kind"] == "negative_audit"
    assert answer["issue"]["detail"] == {"verdict": "suspected", "gap": "UDP services were never scanned"}

    issues = na_issues("proj_001")
    assert len(issues) == 1
    assert json.loads(issues[0]["detail_json"]) == {"verdict": "suspected", "gap": "UDP services were never scanned"}
    row = ledger("proj_001", "i001")
    assert row["state"] == "hinted" and row["issue_id"] == issues[0]["id"] and row["gap"] == "UDP services were never scanned"


def test_result_unearned_requires_a_concrete_gap(client: TestClient) -> None:
    """NAR4: the advisory a hint carries is useless without a concrete gap, so an `unearned` verdict with no gap — or a
    blank, whitespace-only one — is refused at the API boundary (422) and writes nothing. A hint can never be created
    without a grounded note."""
    set_mode(negative_audit="live")
    add_project("proj_001")
    add_intent("proj_001", "i001", to_fact_id="f001")

    for gap in (None, "   ", ""):
        response = result_raw(
            client,
            {"project_id": "proj_001", "intent_id": "i001", "is_negative": True, "verdict": "unearned", "gap": gap},
        )
        assert response.status_code == 422, (gap, response.text)
    assert ledger("proj_001", "i001") is None
    assert na_issues("proj_001") == []


def test_result_earned_and_inconclusive_verdicts_never_hint(client: TestClient) -> None:
    """NAR5/6: a negative the judge finds adequately covered (earned) or cannot tell (inconclusive) is recorded as such
    and never writes a hint."""
    set_mode(negative_audit="live")
    add_project("proj_001")
    add_intent("proj_001", "i001", to_fact_id="f001")
    add_intent("proj_001", "i002", to_fact_id="f002")

    earned = result(client, "proj_001", "i001", verdict="earned", gap=None)
    assert (earned["state"], earned["hinted"]) == ("earned", False)
    maybe = result(client, "proj_001", "i002", verdict="inconclusive", gap=None)
    assert (maybe["state"], maybe["hinted"]) == ("inconclusive", False)
    assert na_issues("proj_001") == []


def test_result_is_n1_per_intent(client: TestClient) -> None:
    """NAR7 (N=1): a second verdict for an already-audited intent is a recorded no-op — one ledger row stands, and the
    first verdict is not overwritten."""
    set_mode(negative_audit="live")
    add_project("proj_001")
    add_intent("proj_001", "i001", to_fact_id="f001")

    first = result(client, "proj_001", "i001", verdict="earned", gap=None)
    assert first["recorded"] is True and first["state"] == "earned"
    again = result(client, "proj_001", "i001", verdict="unearned", gap="a late second opinion")
    assert (again["recorded"], again["state"], again["hinted"]) == (False, "", False)

    rows = table("negative_audits", "WHERE project_id = 'proj_001' AND intent_id = 'i001'")
    assert len(rows) == 1 and rows[0]["state"] == "earned"
    assert na_issues("proj_001") == []


def test_result_per_project_open_hint_cap(client: TestClient) -> None:
    """NAR8 (per-project cap ≤1): with one hint already open in a project, a second unearned-with-gap intent in the same
    project is recorded `inconclusive` (no second hint). The cap is on OPEN hints, so clearing the first frees the slot
    and a later intent can hint again."""
    set_mode(negative_audit="live")
    p = add_project("proj_001")
    for intent_id in ("i001", "i002", "i003"):
        add_intent(p, intent_id, to_fact_id=f"f-{intent_id}")

    first = result(client, p, "i001", gap="gap one")
    assert first["state"] == "hinted"
    second = result(client, p, "i002", gap="gap two")
    assert (second["state"], second["hinted"]) == ("inconclusive", False)
    assert len(na_issues(p)) == 1

    cleared = clear(client, p, "i001")
    assert cleared.status_code == 200 and cleared.json() == {"cleared": True}
    third = result(client, p, "i003", gap="gap three")
    assert third["state"] == "hinted"
    assert len(na_issues(p)) == 1  # the slot was reused, not added to


def test_result_global_open_hint_cap(client: TestClient) -> None:
    """NAR9 (global cap ≤2): across projects, at most two hints are open at once. The third project's unearned-with-gap
    intent is recorded `inconclusive` even though its own per-project slot is free."""
    set_mode(negative_audit="live")
    for n in (1, 2, 3):
        p = add_project(f"proj_00{n}")
        add_intent(p, "i001", to_fact_id="f001")

    assert result(client, "proj_001", "i001", gap="g1")["state"] == "hinted"
    assert result(client, "proj_002", "i001", gap="g2")["state"] == "hinted"
    third = result(client, "proj_003", "i001", gap="g3")
    assert (third["state"], third["hinted"]) == ("inconclusive", False)
    assert len(na_issues("proj_003")) == 0


def test_result_blocked_when_gates_shut_or_intent_ineligible(client: TestClient) -> None:
    """NAR10: even in live mode a verdict is a no-op when the project's switch is off, the project is not active, the
    intent is gone, still running, the completion intent, or a seed-fact producer ('origin', spec 4). Nothing is
    written."""
    set_mode(negative_audit="live")
    switched_off = add_project("proj_off", repair=False)
    add_intent(switched_off, "i001", to_fact_id="f001")
    stopped = add_project("proj_stopped", status="stopped")
    add_intent(stopped, "i001", to_fact_id="f001")
    live = add_project("proj_live")
    add_intent(live, "i_running", to_fact_id=None, concluded_at=None)
    add_intent(live, "i_goal", to_fact_id="goal")
    add_intent(live, "i_origin", to_fact_id="origin")

    cases = [
        ("proj_off", "i001"),
        ("proj_stopped", "i001"),
        ("proj_live", "i_missing"),
        ("proj_live", "i_running"),
        ("proj_live", "i_goal"),
        ("proj_live", "i_origin"),
    ]
    for project_id, intent_id in cases:
        answer = result(client, project_id, intent_id, gap="would-be gap")
        assert answer["recorded"] is False, (project_id, intent_id)
        assert ledger(project_id, intent_id) is None, (project_id, intent_id)


def test_result_gap_is_bounded_at_the_limit(client: TestClient) -> None:
    """NAR11: the gap note is bounded at NA_GAP_MAX_CHARS. A gap exactly at the limit is accepted and stored in full;
    one over the limit is refused at the API boundary (422), so an unbounded note can never reach the ledger or the UI.
    """
    set_mode(negative_audit="live")
    add_project("proj_001")
    add_intent("proj_001", "i001", to_fact_id="f001")
    add_intent("proj_001", "i002", to_fact_id="f002")

    at_limit = "A" * NA_GAP_MAX_CHARS
    answer = result(client, "proj_001", "i001", gap=at_limit)
    assert answer["state"] == "hinted"
    stored = ledger("proj_001", "i001")["gap"]
    assert stored == at_limit and len(stored) == NA_GAP_MAX_CHARS
    assert answer["issue"]["detail"]["gap"] == at_limit

    over = result_raw(
        client,
        {"project_id": "proj_001", "intent_id": "i002", "is_negative": True, "verdict": "unearned",
         "gap": "A" * (NA_GAP_MAX_CHARS + 1)},
    )
    assert over.status_code == 422, over.text
    assert ledger("proj_001", "i002") is None


# --------------------------------------------------------------------------- the owner clear (NA §8)


def test_clear_open_hint_frees_slot_and_keeps_n1(client: TestClient) -> None:
    """NAX1: clearing an open hint deletes its intent_issues row (the badge disappears) and marks the ledger row
    `cleared`, dropping the gap and the issue link. N=1 is preserved — the cleared row stays, so re-auditing the intent
    is still a no-op."""
    set_mode(negative_audit="live")
    add_project("proj_001")
    add_intent("proj_001", "i001", to_fact_id="f001")
    result(client, "proj_001", "i001", gap="the ICMP path was not tried")
    assert len(na_issues("proj_001")) == 1

    cleared = clear(client, "proj_001", "i001")
    assert cleared.status_code == 200 and cleared.json() == {"cleared": True}
    assert na_issues("proj_001") == []
    row = ledger("proj_001", "i001")
    assert row["state"] == "cleared" and row["issue_id"] is None and row["gap"] is None

    # N=1: a fresh verdict for the cleared intent is still a no-op (the ledger row stands).
    again = result(client, "proj_001", "i001", gap="a second look")
    assert again["recorded"] is False
    assert ledger("proj_001", "i001")["state"] == "cleared"


def test_clear_non_hint_is_a_no_op(client: TestClient) -> None:
    """NAX2: clearing an intent whose ledger row is not an open hint (earned / inconclusive / already cleared / absent)
    reports cleared=false and changes nothing."""
    set_mode(negative_audit="live")
    add_project("proj_001")
    add_intent("proj_001", "i001", to_fact_id="f001")
    add_intent("proj_001", "i002", to_fact_id="f002")
    result(client, "proj_001", "i001", verdict="earned", gap=None)

    earned = clear(client, "proj_001", "i001")
    assert earned.status_code == 200 and earned.json() == {"cleared": False}
    assert ledger("proj_001", "i001")["state"] == "earned"

    never_audited = clear(client, "proj_001", "i002")
    assert never_audited.json() == {"cleared": False}
    assert ledger("proj_001", "i002") is None


def test_clear_is_owner_gated_when_a_code_is_set(client: TestClient) -> None:
    """NAX3: with an owner code configured the clear action needs it — 401 without the header, 401 with a wrong code,
    and success with the right one. (With no code configured it is open, as the other clear tests show.)"""
    set_mode(negative_audit="live")
    add_project("proj_001")
    add_intent("proj_001", "i001", to_fact_id="f001")
    result(client, "proj_001", "i001", gap="the auth bypass was not retried")

    missing = clear(client, "proj_001", "i001", headers={})
    assert (missing.status_code, missing.json()) == (401, {"detail": repair_owner.CODE_REQUIRED})
    wrong = clear(client, "proj_001", "i001", headers=WRONG_OWNER)
    assert (wrong.status_code, wrong.json()) == (401, {"detail": repair_owner.CODE_NOT_ACCEPTED})
    assert len(na_issues("proj_001")) == 1  # nothing cleared while refused

    ok = clear(client, "proj_001", "i001", headers=OWNER)
    assert ok.status_code == 200 and ok.json() == {"cleared": True}
    assert na_issues("proj_001") == []
