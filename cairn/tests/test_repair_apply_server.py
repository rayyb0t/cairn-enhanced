"""Repair layer, Phase 3 (apply "extend"): the server's schema, windows and register (spec 5, 6, 7.1).

P3S1: the four columns Phase 3 appends to repair_runs, which `_ensure_repair_run_columns` adds to an existing database
exactly as a fresh table has them, every row kept with applied_version 1; and the code Phase 3 is built on, its Phase 2
server, run on the migrated database in a subprocess from a `git archive` copy of the base commit (the rollback: a
register, the reads, a sealed row shown as sealed and not listed, the sweep ending it). P3S6: the register's ceiling and
seal margin, their rules (the coded 422 bad_ceiling), a value that is not an integer refused by the model (FastAPI's
422, never a 500, for an array or object nested as deep as json.loads reads too), set once (409 run_conflict), the
slice stored at register, and the reviewable rule, a first window of at least 300 s + 5 x the seal margin; a register
without them stores Phase 2's row plus the four columns and answers Phase 2's run view plus the four fields. P3S7: the
window after an extension, the last slice, never reviewable and settled with nothing recorded. P3S16: the cut-off, the
deadline minus the run's seal margin, for a review and for the sweep's not-reviewed record.

The dispatcher's Phase 3 calls (spec 7.3-7.5, 6.4, 8.3). P3S14: the sync, its applied version (the highest reported,
never one above the run's version), its answer (the view state, over_budget included) and the apply status it moves to
applied. P3S15: the seal, accepted only at the run's version and at or after the current window's cut-off, idempotent,
never changing the version, its refusals in spec 7.4's order, and check 6a, which refuses a review of a sealed run's
current window. Both start with the sweep, so a run whose claim lapsed is answered ended by the first sync or seal
since, and raise their refusals once it has committed, so a refused call keeps the sweep's endings and records; neither
echoes a whole body that is not a JSON object (never a 500). P3S17: the apply status of a granted extension through the
run's end, decided by its row, a late exit report of a run already ended included. P3S18: /end's two fields and the
repair_overrun issue. P3S25: the two new routes check their token before the body. P3S26: every answer validates
against its model, with no key dropped.

The apply step and what issues carry (spec 7.2, 7.9, 8; build step 4). P3S8: an extend granted in the transaction
that records it, rolled back with it, by the run's own slice after a restart with another. P3S9: each apply rule's
refusal, in order. P3S10: expected_version required in apply mode only. P3S11-P3S13: the limits, under concurrency,
held by the extended runs of every project until 60 s past their deadline, and counted over the attempts of one
project's intent. P3S19: with an owner code configured, ready or unusable, issues carry the decision only; the texts
hidden and restored at a start, and a start that can restore none silent. P3S20: the owner's review details. P3S21:
SV36's reviews in apply mode. P3S22: shadow mode against the base commit's server.

The server fixture is Phase 2's (both role tokens, the clock frozen) with Phase 3's settings configured before the app
starts, which its lifespan then keeps: shadow mode without an owner code, or apply mode with one (spec 17). Projects are
created and switched with the owner code, which the server checks from build step 5 on and ignores before. In apply
mode an extension is granted by the apply step, to a review sent with the reviewer pin (spec 7.2, 10.1). Shadow mode
never grants one, so there the tests of the dispatcher's calls make it directly in the table, by the grant's UPDATE
(spec 7.2), and mark the review's stored detail and issue as the apply step marks them (spec 6.4). Every owner code and
token here is an obviously fake one, never printed; a hash file a test writes is in its own temporary folder.
"""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import logging
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import threading
from collections.abc import Iterator
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from test_repair_server import (
    ACCEPT_UNTIL,
    BUDGET,
    CLOSES,
    OPENS,
    REVIEWS_FOREIGN_KEYS,
    RUNS_FOREIGN_KEYS,
    Clock,
    at,
    heartbeat,
    traced_sql,
)
from test_repair_server_auth import NOT_JSON
from test_repair_server_existing import _Authorizations
from test_repair_server_script import SCRIPT, Call
from test_repair_server_support import (
    AGENT,
    AGENT_TOKEN,
    AUTH_LOGGER,
    DISPATCHER,
    DISPATCHER_TOKEN,
    LOCATOR,
    RUN_VIEW_KEYS,
    WINDOW_KEYS,
    capture_repair_logs,
    coded,
    end,
    exit_end,
    freeze_clock,
    get_run,
    issue_details,
    outcome_end,
    poll,
    post_review,
    pre_existing_rows,
    put_run,
    records,
    repair_lines,
    review_body,
    run_body,
    run_script,
    script_clock,
    table,
    validation_locs,
)

from cairn.server import db, repair, repair_auth, repair_owner, repair_settings
from cairn.server.app import app
from cairn.server.models import IntentIssue
from cairn.server.repair_models import (
    RepairSettingsView,
    ReviewDetailsResponse,
    ReviewRequest,
    ReviewResponse,
    RunDetailView,
    RunEndResponse,
    RunListResponse,
    RunRegisterRequest,
    RunRegisterResponse,
    RunView,
    SyncResponse,
)
from cairn.server.routers import repair as repair_router

# The four columns of spec 5, in their order, with (type, notnull, dflt_value, pk) as PRAGMA table_info gives them.
PHASE3_COLUMNS = {
    "ceiling_seconds": ("INTEGER", 0, None, 0),
    "seal_margin_seconds": ("INTEGER", 0, None, 0),
    "applied_version": ("INTEGER", 1, "1", 0),
    "slice_seconds": ("INTEGER", 0, None, 0),
}
# Phase 2's repair_runs columns, in their order (d536383).
PHASE2_RUN_COLUMNS = (
    "run_id",
    "project_id",
    "intent_id",
    "worker",
    "cli_type",
    "execution",
    "session_id",
    "locator_json",
    "budget_seconds",
    "started_at",
    "deadline_at",
    "version",
    "slices_used",
    "state",
    "reviewable",
    "settled_window",
    "registered_at",
    "updated_at",
    "ended_at",
    "end_reason",
    "last_alive_at",
    "outcome",
    "outcome_json",
    "fact_id",
)
# Phase 2's RunView keys: Phase 3's view adds the four fields (spec 7.6).
PHASE2_RUN_VIEW_KEYS = RUN_VIEW_KEYS - set(PHASE3_COLUMNS)
# The ALTER statements of spec 5, exactly, in their order.
PHASE3_ALTERS = [
    "ALTER TABLE repair_runs ADD COLUMN ceiling_seconds INTEGER",
    "ALTER TABLE repair_runs ADD COLUMN seal_margin_seconds INTEGER",
    "ALTER TABLE repair_runs ADD COLUMN applied_version INTEGER NOT NULL DEFAULT 1",
    "ALTER TABLE repair_runs ADD COLUMN slice_seconds INTEGER",
]

# An obviously fake owner code, and its hash line with a fixed salt, so that the line is the same in every run.
OWNER_CODE = "test-owner-code-of-the-server-tests-0001"
OWNER_HASH_LINE = repair_owner.hash_line(OWNER_CODE, salt=b"test-salt-not-a-secret-s")
OWNER = {repair_owner.OWNER_HEADER: OWNER_CODE}
MODES = ["shadow", "apply"]
# The default slice (O9), which the fixture configures unless a test asks for another.
SLICE = 900
# The ceiling a dispatcher launches a wrapper-path run with: its budget, one slice and the 30 s margin (spec 9.5).
CEILING_MARGIN_SECONDS = 30


@pytest.fixture(autouse=True)
def fresh_start(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Every test starts and ends as at a start: no setting, owner code or token in memory, no database configured, and
    no repair variable in the environment.
    """
    for name in list(os.environ):
        if name.startswith(("CAIRN_REPAIR_", "CAIRN_DISPATCH_REPAIR_")):
            monkeypatch.delenv(name)
    monkeypatch.setattr(db, "_db_path", None)
    repair.reset_memory()
    repair_auth.reset()
    yield
    repair.reset_memory()
    repair_auth.reset()


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    return freeze_clock(monkeypatch)


def configure_settings(mode: str, slice_seconds: int = SLICE) -> None:
    """Phase 3's settings, as a start with these values sets them (called again, as a restart with other values would):
    both role tokens; shadow mode without an owner code, or apply mode with one.
    """
    repair_auth.configure_tokens(AGENT_TOKEN, DISPATCHER_TOKEN)
    if mode == "apply":
        repair_settings.configure(apply=True, slice_seconds=slice_seconds, owner_code_hash=OWNER_HASH_LINE)
    else:
        repair_settings.configure(slice_seconds=slice_seconds)
    settings = repair_settings.current()
    assert (settings.shadow, settings.slice_seconds) == (mode == "shadow", slice_seconds)


@contextlib.contextmanager
def phase3_server(tmp_path: Path, mode: str, slice_seconds: int = SLICE) -> Iterator[TestClient]:
    """The app on a fresh database, its settings configured before it starts (spec 17's server fixture)."""
    db.configure(tmp_path / "cairn.db")
    configure_settings(mode, slice_seconds)
    with TestClient(app) as client:
        yield client


# --------------------------------------------------------------------------- the intent's side and the run's calls


def create_project(client: TestClient, intents: int) -> str:
    """A project with Repair on and its open intents i001, i002, ..., created as the owner creates it, with the code."""
    response = client.post(
        "/projects",
        json={"title": "t", "origin": "start", "goal": "finish", "bootstrap_enabled": False, "repair_enabled": True},
        headers=OWNER,
    )
    assert response.status_code == 201, response.text
    project_id = response.json()["project"]["id"]
    for number in range(1, intents + 1):
        response = client.post(
            f"/projects/{project_id}/intents",
            json={"from": ["origin"], "description": f"investigate {number}", "creator": "reasoner", "worker": None},
        )
        assert response.status_code == 201, response.text
    return project_id


def claims_of(project_id: str, count: int) -> list[tuple[str, str, str]]:
    """(project, intent, worker) of the intents i001, i002, ..., each claimed by its own worker w1, w2, ..."""
    return [(project_id, f"i{number:03d}", f"w{number}") for number in range(1, count + 1)]


def heartbeats(client: TestClient, claims: list[tuple[str, str, str]]) -> None:
    for project_id, intent_id, worker in claims:
        heartbeat(client, project_id, intent_id, worker)


def keep_alive(
    client: TestClient, clock: Clock, claims: list[tuple[str, str, str]], until: float, *, step: float = 10
) -> None:
    """Move the clock to `until` in steps; at each one every claim heartbeats, as a run's heartbeat lease does."""
    while clock.elapsed < until:
        clock.to(min(clock.elapsed + step, until))
        heartbeats(client, claims)


def switch(client: TestClient, project_id: str, enabled: bool) -> None:
    """The owner's Repair switch, with the owner code (200)."""
    response = client.put(f"/projects/{project_id}/repair", json={"enabled": enabled}, headers=OWNER)
    assert response.status_code == 200, response.text


def wrapper_body(
    project_id: str,
    intent_id: str,
    worker: str,
    *,
    margin: int = 10,
    budget: int = BUDGET,
    slice_seconds: int = SLICE,
    **changes: Any,
) -> dict[str, Any]:
    """The register of a wrapper-path run: Phase 2's body with the ceiling it was launched with and its seal margin."""
    return run_body(
        project_id,
        intent_id,
        worker,
        budget_seconds=budget,
        ceiling_seconds=budget + slice_seconds + CEILING_MARGIN_SECONDS,
        seal_margin_seconds=margin,
        **changes,
    )


def register(client: TestClient, run_id: str, body: dict[str, Any]) -> dict[str, Any]:
    """A new run (201); its RunView, which must validate against the model."""
    response = put_run(client, run_id, body)
    assert response.status_code == 201, response.text
    assert response.json()["created"] is True
    view = response.json()["run"]
    assert RunView.model_validate(view).model_dump(by_alias=True) == view
    return view


def raw_put(client: TestClient, run_id: str, body: dict[str, Any], field: str, literal: str) -> httpx.Response:
    """A register whose `field` is a JSON literal that json.dumps would not write, such as Infinity."""
    text = json.dumps({**body, field: "__literal__"}).replace('"__literal__"', literal)
    return client.put(
        f"/repair/runs/{run_id}", content=text, headers={**DISPATCHER, "Content-Type": "application/json"}
    )


def run_row(run_id: str) -> dict[str, Any]:
    rows = table("repair_runs", "WHERE run_id = ?", (run_id,))
    assert len(rows) == 1, run_id
    return rows[0]


def run_detail(client: TestClient, run_id: str) -> dict[str, Any]:
    """GET /repair/runs/{run_id} (it sweeps first), validated against its model."""
    detail = get_run(client, run_id)
    assert RunDetailView.model_validate(detail).model_dump(by_alias=True) == detail
    return detail


def reviews_of(run_id: str) -> list[tuple[int, str, str]]:
    """(window, source, decision) of every stored review of the run."""
    rows = table("repair_reviews", "WHERE run_id = ?", (run_id,))
    return sorted((row["window_no"], row["source"], row["decision"]) for row in rows)


def extend_in_table(run_id: str, now: float) -> None:
    """An extension as the apply step grants it (spec 7.2, its UPDATE), made directly in the table, for shadow mode,
    which never grants one: the deadline one slice later, the run's own slice, and the version and slices_used one
    higher.
    """
    with db.get_conn() as conn:
        run = conn.execute(
            "SELECT deadline_at, version, slice_seconds FROM repair_runs WHERE run_id = ?", (run_id,)
        ).fetchone()
        deadline = repair.parse_time(run["deadline_at"])
        assert deadline is not None
        cursor = conn.execute(
            "UPDATE repair_runs SET deadline_at = ?, version = version + 1, slices_used = slices_used + 1,"
            " updated_at = ? WHERE run_id = ? AND version = ? AND ended_at IS NULL AND state = 'running'",
            (
                repair.format_time(deadline + timedelta(seconds=run["slice_seconds"])),
                at(now),
                run_id,
                run["version"],
            ),
        )
        assert cursor.rowcount == 1


def window_of(start: int, seconds: int, margin: int, *, number: int, reviewable: bool, status: str) -> dict[str, Any]:
    """The run view's window that spec 6.1 gives for a window of `seconds` from `start` (seconds after START)."""
    end = start + seconds
    return {
        "number": number,
        "start_at": at(start),
        "end_at": at(end),
        "seconds": seconds,
        "review_opens_at": at(start + seconds * 75 // 100),
        "review_closes_at": at(start + seconds * 80 // 100),
        "review_accept_until": at(end - margin),
        "reviewable": reviewable,
        "review_status": status,
    }


# --------------------------------------------------------------------------- P3S1: the migration and the rollback

# The commit Phase 3 is built on (spec 17, "Tests that run the Phase 2 code"): its cairn/ is d536383's.
BASE_REV = "228490e"
REPO = Path(__file__).resolve().parents[2]

# The SCHEMA text of cairn/src/cairn/server/db.py at d536383, copied literally. Never derive it from db.SCHEMA.
D536383_SCHEMA = """\
CREATE TABLE IF NOT EXISTS settings (
    intent_timeout INTEGER NOT NULL DEFAULT 15,
    reason_timeout INTEGER NOT NULL DEFAULT 15
);

INSERT OR IGNORE INTO settings (rowid, intent_timeout, reason_timeout) VALUES (1, 15, 15);

CREATE TABLE IF NOT EXISTS projects (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'active',
    bootstrap_enabled INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    reason_worker TEXT,
    reason_trigger TEXT,
    reason_started_at TEXT,
    reason_last_heartbeat_at TEXT,
    repair_enabled INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS facts (
    id TEXT NOT NULL,
    project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    description TEXT NOT NULL,
    PRIMARY KEY (id, project_id)
);

CREATE TABLE IF NOT EXISTS intents (
    id TEXT NOT NULL,
    project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    to_fact_id TEXT,
    description TEXT NOT NULL,
    creator TEXT NOT NULL,
    worker TEXT,
    last_heartbeat_at TEXT,
    created_at TEXT NOT NULL,
    concluded_at TEXT,
    PRIMARY KEY (id, project_id)
);

CREATE TABLE IF NOT EXISTS intent_sources (
    intent_id TEXT NOT NULL,
    project_id TEXT NOT NULL,
    fact_id TEXT NOT NULL,
    PRIMARY KEY (intent_id, project_id, fact_id),
    FOREIGN KEY (intent_id, project_id) REFERENCES intents(id, project_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS hints (
    id TEXT NOT NULL,
    project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    content TEXT NOT NULL,
    creator TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (id, project_id)
);

CREATE TABLE IF NOT EXISTS counters (
    name TEXT PRIMARY KEY,
    value INTEGER NOT NULL DEFAULT 0
);

INSERT OR IGNORE INTO counters (name, value) VALUES ('project', 0);

CREATE TABLE IF NOT EXISTS scoped_counters (
    project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    kind TEXT NOT NULL,
    value INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (project_id, kind)
);

CREATE TABLE IF NOT EXISTS intent_issues (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id TEXT NOT NULL,
    intent_id TEXT NOT NULL,
    run_id TEXT,
    kind TEXT NOT NULL,
    detail_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    FOREIGN KEY (intent_id, project_id) REFERENCES intents(id, project_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS intent_issues_by_intent ON intent_issues (project_id, intent_id);

-- Repair layer (shadow mode). A run is deleted with its intent, and a review with its run, inside the
-- deleting statement: today's project delete and reopen cascade into these tables, and nothing else does.
CREATE TABLE IF NOT EXISTS repair_runs (
    run_id TEXT PRIMARY KEY,                    -- dispatcher-generated (uuid4 hex), one per execute process
    project_id TEXT NOT NULL,
    intent_id TEXT NOT NULL,
    worker TEXT NOT NULL,                       -- worker name, the server's claim key
    cli_type TEXT NOT NULL,                     -- claudecode | codex | pi | mock
    execution TEXT NOT NULL,                    -- container | local
    session_id TEXT,                            -- NULL until known
    locator_json TEXT NOT NULL DEFAULT '{}',    -- opaque: container or workdir, prompt marker, dispatcher start time
    budget_seconds INTEGER NOT NULL,            -- tasks.explore.timeout at run start
    started_at TEXT NOT NULL,                   -- server clock: receive time minus started_seconds_ago
    deadline_at TEXT NOT NULL,                  -- started_at + budget_seconds; never moves in Phase 2
    version INTEGER NOT NULL DEFAULT 1,         -- always 1 in Phase 2
    slices_used INTEGER NOT NULL DEFAULT 0,     -- always 0 in Phase 2
    state TEXT NOT NULL DEFAULT 'running',      -- running | ended (Phase 3/4 add sealed, detached, stop_requested)
    reviewable INTEGER NOT NULL DEFAULT 1,      -- 0 if the window is under 350 s or the CLI has no transcript
    settled_window INTEGER NOT NULL DEFAULT 0,  -- highest window whose review question is settled
    registered_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    ended_at TEXT,                              -- when the server marked the run ended
    end_reason TEXT,                            -- dispatcher | superseded | concluded | released | claim_lost | claim_taken | project_inactive
    last_alive_at TEXT,                         -- last moment the run is known to have been alive; NULL if unknown
    outcome TEXT,                               -- return value of run_explore_task, from the second /end
    outcome_json TEXT,                          -- {"timed_out", "cancelled", "returncode"} from the first /end
    fact_id TEXT,                               -- the fact the intent produced, once known
    FOREIGN KEY (intent_id, project_id) REFERENCES intents(id, project_id) ON DELETE CASCADE
);

CREATE UNIQUE INDEX IF NOT EXISTS repair_runs_open_key ON repair_runs (project_id, intent_id, worker) WHERE ended_at IS NULL;
CREATE INDEX IF NOT EXISTS repair_runs_by_intent ON repair_runs (project_id, intent_id);
CREATE INDEX IF NOT EXISTS repair_runs_attention ON repair_runs (project_id) WHERE ended_at IS NULL OR settled_window = 0;

CREATE TABLE IF NOT EXISTS repair_reviews (
    run_id TEXT NOT NULL REFERENCES repair_runs(run_id) ON DELETE CASCADE,
    window_no INTEGER NOT NULL,                 -- "window" is an SQL keyword
    review_id TEXT NOT NULL,                    -- the agent's idempotency key; 'server' for not_reviewed
    source TEXT NOT NULL,                       -- agent | server
    decision TEXT NOT NULL,                     -- continue | extend | detach | not_reviewed
    issue_id INTEGER,                           -- the intent_issues row shown in the UI
    detail_json TEXT NOT NULL,                  -- the full stored review
    digest TEXT,                                -- what the model saw, at most 65536 characters
    digest_sha256 TEXT,
    raw_output TEXT,                            -- the model's first text block, at most 16384 characters
    created_at TEXT NOT NULL,
    PRIMARY KEY (run_id, window_no)
);
"""

# Phase 2 rows, as a Phase 2 server leaves them, in every table the repair tables hang on. One switched-on project and
# five intents: run-p2-0001 (i001) reviewed by the agent in its window, run-p2-0002 (i002) ended by the dispatcher with
# the server's not-reviewed record, run-p2-0003 (i003) live before its window; i004 and i005 are claimed for the runs
# that Phase 3 (P3S1's rollback) and then the Phase 2 server register. The live claims heartbeat at 10:24:50.
D536383_ROWS = """\
UPDATE counters SET value = 1 WHERE name = 'project';
INSERT INTO projects (id, title, status, bootstrap_enabled, created_at, repair_enabled)
    VALUES ('proj_001', 'a phase 2 project', 'active', 0, '2026-11-14T08:00:00Z', 1);
INSERT INTO facts (id, project_id, description) VALUES ('origin', 'proj_001', 'start'), ('goal', 'proj_001', 'finish');
INSERT INTO intents (id, project_id, to_fact_id, description, creator, worker, last_heartbeat_at, created_at, concluded_at)
    VALUES ('i001', 'proj_001', NULL, 'investigate 1', 'reasoner', 'w1', '2026-11-14T10:24:50Z', '2026-11-14T08:00:01Z', NULL),
           ('i002', 'proj_001', NULL, 'investigate 2', 'reasoner', NULL, '2026-11-14T09:30:06Z', '2026-11-14T08:00:02Z', NULL),
           ('i003', 'proj_001', NULL, 'investigate 3', 'reasoner', 'w3', '2026-11-14T10:24:50Z', '2026-11-14T08:00:03Z', NULL),
           ('i004', 'proj_001', NULL, 'investigate 4', 'reasoner', 'w4', '2026-11-14T10:24:50Z', '2026-11-14T08:00:04Z', NULL),
           ('i005', 'proj_001', NULL, 'investigate 5', 'reasoner', 'w5', '2026-11-14T10:24:50Z', '2026-11-14T08:00:05Z', NULL);
INSERT INTO intent_sources (intent_id, project_id, fact_id) VALUES
    ('i001', 'proj_001', 'origin'), ('i002', 'proj_001', 'origin'), ('i003', 'proj_001', 'origin'),
    ('i004', 'proj_001', 'origin'), ('i005', 'proj_001', 'origin');
INSERT INTO scoped_counters (project_id, kind, value) VALUES ('proj_001', 'fact', 0), ('proj_001', 'intent', 5);
INSERT INTO repair_runs (run_id, project_id, intent_id, worker, cli_type, execution, session_id, locator_json,
                         budget_seconds, started_at, deadline_at, version, slices_used, state, reviewable, settled_window,
                         registered_at, updated_at, ended_at, end_reason, last_alive_at, outcome, outcome_json, fact_id)
    VALUES ('run-p2-0001', 'proj_001', 'i001', 'w1', 'codex', 'container', NULL,
            '{"container": "cairn-dispatch-proj_001"}', 1800, '2026-11-14T10:00:00Z', '2026-11-14T10:30:00Z', 1, 0,
            'running', 1, 1, '2026-11-14T10:00:00Z', '2026-11-14T10:22:40Z', NULL, NULL, NULL, NULL, NULL, NULL),
           ('run-p2-0002', 'proj_001', 'i002', 'w2', 'claudecode', 'local', '0199a1b2-6a3f-7f0e-9a51-2a7c8f1d9e44',
            '{"workdir": "/srv/cairn/work"}', 1800, '2026-11-14T09:00:00Z', '2026-11-14T09:30:00Z', 1, 0, 'ended', 1, 1,
            '2026-11-14T09:00:00Z', '2026-11-14T09:30:07Z', '2026-11-14T09:30:07Z', 'dispatcher', '2026-11-14T09:30:06Z',
            'failed', '{"timed_out": true, "cancelled": false, "returncode": 124}', NULL),
           ('run-p2-0003', 'proj_001', 'i003', 'w3', 'pi', 'local', NULL, '{}', 1800, '2026-11-14T10:10:00Z',
            '2026-11-14T10:40:00Z', 1, 0, 'running', 1, 0, '2026-11-14T10:10:00Z', '2026-11-14T10:10:00Z', NULL, NULL,
            NULL, NULL, NULL, NULL);
INSERT INTO intent_issues (project_id, intent_id, run_id, kind, detail_json, created_at, updated_at)
    VALUES ('proj_001', 'i001', 'run-p2-0001', 'repair_review',
            '{"decision": "continue", "mode": "shadow", "applied": false, "window": 1, "reason": "steady progress"}',
            '2026-11-14T10:22:40Z', '2026-11-14T10:22:40Z'),
           ('proj_001', 'i002', 'run-p2-0002', 'repair_review',
            '{"decision": "not_reviewed", "mode": "shadow", "applied": false, "window": 1, "why": "agent_not_seen"}',
            '2026-11-14T09:29:50Z', '2026-11-14T09:30:07Z');
INSERT INTO repair_reviews (run_id, window_no, review_id, source, decision, issue_id, detail_json, digest, digest_sha256,
                            raw_output, created_at)
    VALUES ('run-p2-0001', 1, 'rv-p2-0001-window-1', 'agent', 'continue', 1,
            '{"decision": "continue", "mode": "shadow", "applied": false, "window": 1, "reason": "steady progress"}',
            'a digest of the run', NULL, '{"decision": "continue"}', '2026-11-14T10:22:40Z'),
           ('run-p2-0002', 1, 'server', 'server', 'not_reviewed', 2,
            '{"decision": "not_reviewed", "mode": "shadow", "applied": false, "window": 1, "why": "agent_not_seen"}',
            NULL, NULL, NULL, '2026-11-14T09:29:50Z');
"""
PHASE2_RUNS = ("run-p2-0001", "run-p2-0002", "run-p2-0003")


def _build(path: Path, script: str) -> None:
    with closing(sqlite3.connect(path)) as conn:
        conn.executescript(script)
        conn.commit()


def _configure(path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """db.configure on `path`, as at a server start."""
    monkeypatch.setattr(db, "_db_path", None)
    db.configure(path)


def _rows(path: Path) -> dict[str, list[tuple[Any, ...]]]:
    """Every row of every table of the database file, in rowid order, by table name."""
    with closing(sqlite3.connect(path)) as conn:
        names = [row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name")]
        # The names come from sqlite_master of the test's own database.
        return {name: conn.execute(f"SELECT * FROM {name} ORDER BY rowid").fetchall() for name in names}  # noqa: S608


def _snapshot(path: Path) -> tuple[list[tuple[Any, ...]], dict[str, list[tuple[Any, ...]]]]:
    """The whole database: every schema object and every row of every table."""
    with closing(sqlite3.connect(path)) as conn:
        schema = conn.execute("SELECT type, name, tbl_name, sql FROM sqlite_master ORDER BY type, name").fetchall()
    return schema, _rows(path)


def _pragmas(path: Path) -> dict[str, list[tuple[Any, ...]]]:
    """The repair tables' columns, foreign keys and indexes, as SQLite reports them."""
    with closing(sqlite3.connect(path)) as conn:
        return {
            f"{pragma}({name})": conn.execute(f"PRAGMA {pragma}({name})").fetchall()
            for pragma in ("table_info", "foreign_key_list", "index_list")
            for name in ("repair_runs", "repair_reviews")
        }


def _phase2_database(path: Path) -> dict[str, list[tuple[Any, ...]]]:
    """A Phase 2 database, from the literal d536383 schema and Phase 2's rows; its rows from before any configure."""
    _build(path, D536383_SCHEMA + D536383_ROWS)
    with closing(sqlite3.connect(path)) as conn:
        columns = [row[1] for row in conn.execute("PRAGMA table_info(repair_runs)")]
        assert tuple(columns) == PHASE2_RUN_COLUMNS
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    return _rows(path)


def _migration(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Spec 5's checks of the migration of a Phase 2 database; the migrated file."""
    path = tmp_path / "d536383.db"
    before = _phase2_database(path)
    pragmas_before = _pragmas(path)

    with traced_sql(monkeypatch) as statements:
        _configure(path, monkeypatch)
    # The four ALTERs of spec 5, exactly and in order, and no other ALTER.
    assert [statement for statement in statements if statement.startswith("ALTER")] == PHASE3_ALTERS

    with closing(sqlite3.connect(path)) as conn:
        info = conn.execute("PRAGMA table_info(repair_runs)").fetchall()
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    # Appended after fact_id, in spec 5's order, with spec 5's (type, notnull, dflt_value, pk).
    assert [row[1] for row in info] == [*PHASE2_RUN_COLUMNS, *PHASE3_COLUMNS]
    assert {row[1]: tuple(row[2:]) for row in info[len(PHASE2_RUN_COLUMNS) :]} == PHASE3_COLUMNS

    # Row for row equal to a fresh database's PRAGMA table_info(repair_runs), which proves the column order too, and
    # the repair tables' keys and indexes come out the same on both paths.
    fresh = tmp_path / "fresh.db"
    _configure(fresh, monkeypatch)
    assert _pragmas(path) == _pragmas(fresh)
    # Their foreign keys and indexes are as before the migration, and as Phase 2's SV1 gives them.
    after = _pragmas(path)
    for pragma in ("foreign_key_list", "index_list"):
        for name in ("repair_runs", "repair_reviews"):
            assert after[f"{pragma}({name})"] == pragmas_before[f"{pragma}({name})"], (pragma, name)
    assert after["foreign_key_list(repair_runs)"] == RUNS_FOREIGN_KEYS
    assert after["foreign_key_list(repair_reviews)"] == REVIEWS_FOREIGN_KEYS

    # Every row is intact; each run gains NULL, NULL, applied_version 1, NULL. The Negative Audit ledger is added as a
    # new, empty table (spec NA 5) — the only table the migration adds.
    rows = _rows(path)
    assert set(rows) == set(before) | {"negative_audits"}
    assert rows["negative_audits"] == []
    for name, old in before.items():
        expected = [(*row, None, None, 1, None) for row in old] if name == "repair_runs" else old
        assert rows[name] == expected, name
    assert [row[0] for row in rows["repair_runs"]] == list(PHASE2_RUNS)

    # A second configure, as at the next server start, runs no ALTER and changes nothing, schema or rows.
    snapshot = _snapshot(path)
    with traced_sql(monkeypatch) as statements:
        _configure(path, monkeypatch)
    assert [statement for statement in statements if statement.startswith("ALTER")] == []
    assert _snapshot(path) == snapshot
    return path


# The Phase 2 server on the migrated database (P3S1's rollback), run as its own process from a copy of the base commit's
# cairn/src: it imports nothing of the tree under test (spec 17). Its clock is fixed at 10:24:55. It writes, for each
# call, the call's name, status and answer.
PHASE2_SERVER = r"""
import json
import sys
from pathlib import Path

from fastapi.testclient import TestClient

import cairn
from cairn.server import db, repair_auth, services
from cairn.server.app import app

database, out, agent_token, dispatcher_token = sys.argv[1:5]


def utcnow():
    return "2026-11-14T10:24:55Z"


original = services.utcnow
for name, module in list(sys.modules.items()):
    if name.startswith("cairn.server") and getattr(module, "utcnow", None) is original:
        setattr(module, "utcnow", utcnow)

db.configure(Path(database))
repair_auth.configure_tokens(agent_token, dispatcher_token)
agent = {repair_auth.AUTH_HEADER: agent_token}
dispatcher = {repair_auth.AUTH_HEADER: dispatcher_token}
calls = []
register = {
    "project_id": "proj_001",
    "intent_id": "i005",
    "worker": "w5",
    "cli_type": "codex",
    "execution": "container",
    "budget_seconds": 1800,
    "session_id": None,
    "started_seconds_ago": 0,
    "locator": {"container": "cairn-dispatch-proj_001"},
}
exit_report = {"timed_out": False, "cancelled": False, "returncode": 0, "exited_seconds_ago": 0}
with TestClient(app) as client:
    for name, method, path, headers, body in (
        ("listed", "GET", "/repair/runs", agent, None),
        ("sealed", "GET", "/repair/runs/run-p3-0004", agent, None),
        ("register", "PUT", "/repair/runs/run-p2-0005", dispatcher, register),
        ("reviewed", "GET", "/repair/runs/run-p2-0001", agent, None),
        ("every", "GET", "/repair/runs?include_ended=true", agent, None),
        ("release", "POST", "/projects/proj_001/intents/i004/release", {}, {"worker": "w4"}),
        ("listed_after", "GET", "/repair/runs", agent, None),
        ("ended", "GET", "/repair/runs/run-p3-0004", agent, None),
        ("end", "POST", "/repair/runs/run-p2-0005/end", dispatcher, exit_report),
    ):
        response = client.request(method, path, json=body, headers=headers)
        calls.append({"name": name, "status": response.status_code, "body": response.json()})
Path(out).write_text(
    json.dumps({"cairn": cairn.__file__, "phase3_schema": "ceiling_seconds" in db.SCHEMA, "calls": calls}),
    encoding="utf-8",
)
"""


def _base_tree(work: Path) -> Path:
    """cairn/src of BASE_REV, taken with `git archive` into `work`, as switch_off_differential.py takes its base. Where
    the checkout has no history, as in the image the root Dockerfile builds, or lacks the commit, the test is skipped.
    """
    if shutil.which("git") is None:
        pytest.skip(f"no git to take the base commit {BASE_REV} with")
    found = subprocess.run(
        ["git", "-C", str(REPO), "rev-parse", "--verify", "--quiet", f"{BASE_REV}^{{commit}}"],
        capture_output=True,
        check=False,
    )
    if found.returncode != 0:
        pytest.skip(f"the base commit {BASE_REV} is not in this checkout (no history, or a clone that lacks it)")
    archive = subprocess.run(
        ["git", "-C", str(REPO), "archive", "--format=tar", BASE_REV, "cairn/src"], capture_output=True, check=True
    ).stdout
    work.mkdir()
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        tar.extractall(work, filter="data")
    return work / "cairn" / "src"


def _phase3_rows_before_the_rollback() -> None:
    """What a Phase 3 server leaves on the migrated database before it is rolled back: run-p3-0004 (i004), registered
    with its ceiling and seal margin at 09:40:00, reviewed in window 1, extended by one slice, synced and sealed after
    window 2's cut-off. The register through this tree's insert_run; the rest as the apply step, the sync and the seal
    write it (spec 6.4, 7.2-7.4), directly in the table.
    """
    body = RunRegisterRequest(
        project_id="proj_001",
        intent_id="i004",
        worker="w4",
        cli_type="codex",
        execution="container",
        budget_seconds=1800,
        ceiling_seconds=1800 + SLICE + CEILING_MARGIN_SECONDS,
        seal_margin_seconds=10,
        locator={"container": "cairn-dispatch-proj_001"},
    )
    with repair.immediate_transaction() as conn:
        repair.insert_run(conn, "run-p3-0004", body, datetime(2026, 11, 14, 9, 40, 0, tzinfo=UTC))
    with db.get_conn() as conn:
        cursor = conn.execute(
            "INSERT INTO intent_issues (project_id, intent_id, run_id, kind, detail_json, created_at, updated_at)"
            " VALUES ('proj_001', 'i004', 'run-p3-0004', 'repair_review', ?, '2026-11-14T10:02:40Z',"
            " '2026-11-14T10:02:40Z')",
            (json.dumps({"decision": "extend", "mode": "apply", "applied": True, "window": 1}),),
        )
        conn.execute(
            "INSERT INTO repair_reviews (run_id, window_no, review_id, source, decision, issue_id, detail_json,"
            " created_at) VALUES ('run-p3-0004', 1, 'rv-p3-0004-window-1', 'agent', 'extend', ?, ?,"
            " '2026-11-14T10:02:40Z')",
            (cursor.lastrowid, json.dumps({"decision": "extend", "mode": "apply", "applied": True, "window": 1})),
        )
        conn.execute(
            "UPDATE repair_runs SET deadline_at = '2026-11-14T10:25:00Z', version = 2, slices_used = 1,"
            " settled_window = 2, applied_version = 2, state = 'sealed', updated_at = '2026-11-14T10:24:51Z'"
            " WHERE run_id = 'run-p3-0004'"
        )


def _rollback(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The base commit's server on the migrated database (spec 5, rollback), then this tree's again."""
    base_src = _base_tree(tmp_path / "base")
    path = _migration(tmp_path, monkeypatch)
    _phase3_rows_before_the_rollback()
    sealed_before = run_row("run-p3-0004")
    assert (sealed_before["state"], sealed_before["slice_seconds"], sealed_before["reviewable"]) == ("sealed", SLICE, 1)

    script = tmp_path / "phase2_server.py"
    script.write_text(PHASE2_SERVER, encoding="utf-8")
    out = tmp_path / "phase2_server.json"
    home = tmp_path / "home"
    home.mkdir()
    env = {name: value for name, value in os.environ.items() if not name.startswith(("CAIRN_", "PYTHON"))}
    env.update({"PYTHONPATH": str(base_src), "PYTHONDONTWRITEBYTECODE": "1", "HOME": str(home), "TZ": "UTC"})
    result = subprocess.run(
        [sys.executable, str(script), str(path), str(out), AGENT_TOKEN, DISPATCHER_TOKEN],
        env=env,
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )
    assert result.returncode == 0, result.stderr[-4000:]
    report = json.loads(out.read_text(encoding="utf-8"))
    # The child ran the base commit's code, from the archive, whose schema has no Phase 3 column.
    assert Path(report["cairn"]).resolve().is_relative_to(base_src.resolve()), report["cairn"]
    assert report["phase3_schema"] is False
    calls = {call["name"]: (call["status"], call["body"]) for call in report["calls"]}

    # The reads: the listing shows the live, running runs with Phase 2's view and settings (slice 600), and leaves out
    # the sealed run; the sealed run reads as sealed, with its review.
    status, listed = calls["listed"]
    assert status == 200, listed
    assert (listed["shadow"], listed["slice_seconds"]) == (True, 600)
    assert [run["run_id"] for run in listed["runs"]] == ["run-p2-0001", "run-p2-0003"]
    assert all(set(run) == PHASE2_RUN_VIEW_KEYS for run in listed["runs"])
    status, sealed = calls["sealed"]
    assert status == 200, sealed
    assert (sealed["state"], sealed["version"], sealed["slices_used"], sealed["deadline_at"]) == (
        "sealed",
        2,
        1,
        "2026-11-14T10:25:00Z",
    )
    assert [(review["window"], review["decision"]) for review in sealed["reviews"]] == [(1, "extend")]
    # A register: Phase 2's run view, created.
    status, registered = calls["register"]
    assert status == 201, registered
    assert registered["created"] is True and set(registered["run"]) == PHASE2_RUN_VIEW_KEYS
    assert (registered["run"]["state"], registered["run"]["started_at"]) == ("running", "2026-11-14T10:24:55Z")
    status, reviewed = calls["reviewed"]
    assert status == 200, reviewed
    assert [(review["review_id"], review["decision"], review["digest"]) for review in reviewed["reviews"]] == [
        ("rv-p2-0001-window-1", "continue", "a digest of the run")
    ]
    status, every = calls["every"]
    assert status == 200, every
    assert [(run["run_id"], run["state"]) for run in every["runs"]] == [
        ("run-p2-0005", "running"),
        ("run-p2-0003", "running"),
        ("run-p2-0001", "running"),
        ("run-p3-0004", "sealed"),
        ("run-p2-0002", "ended"),
    ]
    # The sweep ends the sealed run as any open run: its intent released, its run ended, and no longer listed.
    assert calls["release"][0] == 200, calls["release"]
    status, listed_after = calls["listed_after"]
    assert status == 200, listed_after
    assert [run["run_id"] for run in listed_after["runs"]] == ["run-p2-0001", "run-p2-0003", "run-p2-0005"]
    status, ended = calls["ended"]
    assert status == 200, ended
    assert (ended["state"], ended["end_reason"], ended["ended_at"], ended["last_alive_at"]) == (
        "ended",
        "released",
        "2026-11-14T10:24:55Z",
        "2026-11-14T10:24:50Z",
    )
    status, end = calls["end"]
    assert status == 200, end
    assert (end["run"]["state"], end["run"]["end_reason"]) == ("ended", "dispatcher")

    # On the Phase 3 side: the Phase 2 server kept every Phase 3 column; its register took the columns' defaults (no
    # ceiling, no margin, applied_version 1, no slice), and its sweep ended the sealed run without touching them.
    with closing(sqlite3.connect(path)) as conn:
        columns = [row[1] for row in conn.execute("PRAGMA table_info(repair_runs)")]
    assert columns == [*PHASE2_RUN_COLUMNS, *PHASE3_COLUMNS]
    registered_row = run_row("run-p2-0005")
    assert [registered_row[name] for name in PHASE3_COLUMNS] == [None, None, 1, None]
    # Ended before its window closed: its /end's sweep settled the window with nothing recorded.
    assert (registered_row["state"], registered_row["reviewable"], registered_row["settled_window"]) == ("ended", 1, 1)
    assert reviews_of("run-p2-0005") == []
    ended_row = run_row("run-p3-0004")
    assert [ended_row[name] for name in PHASE3_COLUMNS] == [1800 + SLICE + CEILING_MARGIN_SECONDS, 10, 2, SLICE]
    assert (ended_row["state"], ended_row["end_reason"], ended_row["version"], ended_row["settled_window"]) == (
        "ended",
        "released",
        2,
        2,
    )
    assert [(window, source) for window, source, _decision in reviews_of("run-p3-0004")] == [(1, "agent")]
    # Back on this tree: a start migrates nothing more and changes nothing, and its views read every row, the one the
    # Phase 2 server registered (no slice: the current setting's) and the ended extended run.
    snapshot = _snapshot(path)
    _configure(path, monkeypatch)
    assert _snapshot(path) == snapshot
    with db.get_conn() as conn:
        now = datetime(2026, 11, 14, 10, 30, 0, tzinfo=UTC)
        for run_id in (*PHASE2_RUNS, "run-p3-0004", "run-p2-0005"):
            run = repair.find_run(conn, run_id)
            assert run is not None
            view = repair.run_view(conn, run, now, full_reviews=True)
            assert RunDetailView.model_validate(view).model_dump(by_alias=True) == view
            assert set(view) == RUN_VIEW_KEYS
    shutil.rmtree(tmp_path / "base", ignore_errors=True)


# P3S1
@pytest.mark.parametrize("part", ["migration", "rollback"])
def test_migration_adds_the_phase3_columns(part: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    if part == "migration":
        _migration(tmp_path, monkeypatch)
    else:
        _rollback(tmp_path, monkeypatch)


# --------------------------------------------------------------------------- P3S6: register (spec 7.1)

# Each body change breaks a rule of spec 7.1's table: the coded 422 bad_ceiling.
BROKEN_PAIRS = [
    {"seal_margin_seconds": 10},
    {"ceiling_seconds": None, "seal_margin_seconds": 10},
    {"ceiling_seconds": BUDGET + SLICE + CEILING_MARGIN_SECONDS},
    {"ceiling_seconds": BUDGET + SLICE + CEILING_MARGIN_SECONDS, "seal_margin_seconds": None},
    {"ceiling_seconds": BUDGET - 1, "seal_margin_seconds": 10},
    {"ceiling_seconds": 0, "seal_margin_seconds": 10},
    {"ceiling_seconds": -1, "seal_margin_seconds": 10},
    {"ceiling_seconds": 604801, "seal_margin_seconds": 10},
    {"ceiling_seconds": 10**30, "seal_margin_seconds": 10},
    {"ceiling_seconds": BUDGET + 930, "seal_margin_seconds": 9},
    {"ceiling_seconds": BUDGET + 930, "seal_margin_seconds": 0},
    {"ceiling_seconds": BUDGET + 930, "seal_margin_seconds": -10},
    {"ceiling_seconds": BUDGET + 930, "seal_margin_seconds": 301},
]
# Values that are not integers fail the model, as any field of the body does: FastAPI's own 422.
NOT_INTEGERS = [
    ({"ceiling_seconds": 2730.5, "seal_margin_seconds": 10}, "ceiling_seconds"),
    ({"ceiling_seconds": "a ceiling", "seal_margin_seconds": 10}, "ceiling_seconds"),
    ({"ceiling_seconds": [2730], "seal_margin_seconds": 10}, "ceiling_seconds"),
    ({"ceiling_seconds": 2730, "seal_margin_seconds": [10]}, "seal_margin_seconds"),
    ({"ceiling_seconds": 2730, "seal_margin_seconds": {"seconds": 10}}, "seal_margin_seconds"),
    ({"ceiling_seconds": 2730, "seal_margin_seconds": 10.5}, "seal_margin_seconds"),
]
# Arrays and objects nested this deep: twice Python's default recursion limit, and close to the most json.loads reads
# (about 10,000 levels on 3.12 and 3.13), so that a body holding one reaches the model (spec 12.3).
DEEP_NESTING = (2000, 9000)
# (seal margin, budget, CLI, reviewable): 300 s + 5 x the margin, the registered one, or Phase 2's 10 s without one.
REVIEWABLE_CASES = [
    (None, 349, "codex", False),
    (None, 350, "codex", True),
    (10, 349, "codex", False),
    (10, 350, "codex", True),
    (15, 374, "claudecode", False),
    (15, 375, "claudecode", True),
    (300, 1799, "pi", False),
    (300, 1800, "pi", True),
    (10, BUDGET, "mock", False),
]


def _phase2_row(project_id: str, run_id: str, intent_id: str, worker: str) -> dict[str, Any]:
    """The repair_runs row that Phase 2 stores for run_body's register at START (SV16)."""
    return {
        "run_id": run_id,
        "project_id": project_id,
        "intent_id": intent_id,
        "worker": worker,
        "cli_type": "codex",
        "execution": "container",
        "session_id": None,
        "locator_json": json.dumps(LOCATOR, ensure_ascii=False),
        "budget_seconds": BUDGET,
        "started_at": at(0),
        "deadline_at": at(BUDGET),
        "version": 1,
        "slices_used": 0,
        "state": "running",
        "reviewable": 1,
        "settled_window": 0,
        "registered_at": at(0),
        "updated_at": at(0),
        "ended_at": None,
        "end_reason": None,
        "last_alive_at": None,
        "outcome": None,
        "outcome_json": None,
        "fact_id": None,
    }


def _phase2_view(project_id: str, run_id: str, intent_id: str, worker: str, number: int) -> dict[str, Any]:
    """Phase 2's RunView of run_body's register at START (SV16), the intent the project's `number`th."""
    return {
        "run_id": run_id,
        "project_id": project_id,
        "intent_id": intent_id,
        "intent": {"description": f"investigate {number}", "from": ["origin"]},
        "worker": worker,
        "cli_type": "codex",
        "execution": "container",
        "session_id": None,
        "locator": LOCATOR,
        "budget_seconds": BUDGET,
        "started_at": at(0),
        "deadline_at": at(BUDGET),
        "version": 1,
        "slices_used": 0,
        "state": "running",
        "elapsed_seconds": 0,
        "remaining_seconds": BUDGET,
        "window": window_of(0, BUDGET, 10, number=1, reviewable=True, status="pending"),
        "reviews": [],
        "registered_at": at(0),
        "updated_at": at(0),
        "ended_at": None,
        "end_reason": None,
        "last_alive_at": None,
        "outcome": None,
        "fact_id": None,
    }


def _register_line(run_id: str, project_id: str, intent_id: str, worker: str, budget: int, cli: str) -> str:
    """Phase 2's register line, which a register with a ceiling logs unchanged."""
    return (
        f"repair run registered run={run_id} project={project_id} intent={intent_id} worker={worker} cli={cli}"
        f" execution=container budget={budget}s session=no"
    )


# P3S6
@pytest.mark.parametrize("mode", MODES)
def test_register_ceiling_and_margin(mode: str, tmp_path: Path, clock: Clock, caplog: pytest.LogCaptureFixture) -> None:
    capture_repair_logs(caplog)
    with phase3_server(tmp_path, mode) as api:
        project_id = create_project(api, intents=16)
        claims = claims_of(project_id, 16)
        heartbeats(api, claims)

        # Without the two fields, or with both null: Phase 2's checks, Phase 2's row plus the four columns (NULL, NULL,
        # 1, the configured slice), and Phase 2's run view plus the four fields.
        caplog.clear()
        for number, (run_id, changes) in enumerate(
            (("run-0001", {}), ("run-0002", {"ceiling_seconds": None, "seal_margin_seconds": None})), start=1
        ):
            intent_id, worker = f"i{number:03d}", f"w{number}"
            response = put_run(api, run_id, run_body(project_id, intent_id, worker, **changes))
            assert response.status_code == 201, response.text
            fields = {
                "ceiling_seconds": None,
                "seal_margin_seconds": None,
                "applied_version": 1,
                "slice_seconds": SLICE,
            }
            assert response.json() == {
                "created": True,
                "run": {**_phase2_view(project_id, run_id, intent_id, worker, number), **fields},
            }
            row = run_row(run_id)
            assert list(row) == [*PHASE2_RUN_COLUMNS, *PHASE3_COLUMNS]
            assert row == {**_phase2_row(project_id, run_id, intent_id, worker), **fields}
        assert repair_lines(caplog) == [
            _register_line("run-0001", project_id, "i001", "w1", BUDGET, "codex"),
            _register_line("run-0002", project_id, "i002", "w2", BUDGET, "codex"),
        ]

        # The ceiling and the seal margin, stored as given, with the slice configured now; the register line is
        # Phase 2's.
        caplog.clear()
        wrapper = wrapper_body(project_id, "i003", "w3")
        view = register(api, "run-0003", wrapper)
        ceiling = BUDGET + SLICE + CEILING_MARGIN_SECONDS
        assert [view[name] for name in PHASE3_COLUMNS] == [ceiling, 10, 1, SLICE]
        assert [run_row("run-0003")[name] for name in PHASE3_COLUMNS] == [ceiling, 10, 1, SLICE]
        assert view["window"] == window_of(0, BUDGET, 10, number=1, reviewable=True, status="pending")
        assert repair_lines(caplog) == [_register_line("run-0003", project_id, "i003", "w3", BUDGET, "codex")]
        # The limits of each rule are accepted: the ceiling at the budget with the smallest margin, the largest ceiling
        # with the largest margin.
        for run_id, intent_id, worker, pair in (
            ("run-0004", "i004", "w4", {"ceiling_seconds": BUDGET, "seal_margin_seconds": 10}),
            ("run-0005", "i005", "w5", {"ceiling_seconds": 604800, "seal_margin_seconds": 300}),
        ):
            view = register(api, run_id, run_body(project_id, intent_id, worker, **pair))
            assert (view["ceiling_seconds"], view["seal_margin_seconds"]) == tuple(pair.values())
            assert (run_row(run_id)["ceiling_seconds"], run_row(run_id)["seal_margin_seconds"]) == tuple(pair.values())

        # Each broken rule: the coded 422 bad_ceiling, on a new run and on a known one, before anything is written.
        caplog.clear()
        before = table("repair_runs")
        for changes in BROKEN_PAIRS:
            for run_id, intent_id, worker in (("run-0006", "i006", "w6"), ("run-0003", "i003", "w3")):
                response = put_run(api, run_id, run_body(project_id, intent_id, worker, **changes))
                coded(response, 422, "bad_ceiling")
        # A value that is not an integer fails the model: FastAPI's 422, written also for Infinity.
        for changes, field in NOT_INTEGERS:
            assert validation_locs(put_run(api, "run-0006", run_body(project_id, "i006", "w6", **changes))) == [
                ["body", field]
            ]
        for field in ("ceiling_seconds", "seal_margin_seconds"):
            body = wrapper_body(project_id, "i006", "w6")
            assert validation_locs(raw_put(api, "run-0006", body, field, "Infinity")) == [["body", field]]
        # An array or an object in either field, at any depth json.loads reads: refused before anything walks it, with
        # the integer rule's error and the value not echoed, never a 500 (a RecursionError), where the base ignored
        # both keys; also with both fields nested so.
        not_an_integer = {"type": "int_type", "msg": "Input should be a valid integer"}
        for depth in DEEP_NESTING:
            for literal in ("[" * depth + "]" * depth, '{"a":' * depth + "1" + "}" * depth):
                for field in ("ceiling_seconds", "seal_margin_seconds"):
                    response = raw_put(api, "run-0006", wrapper_body(project_id, "i006", "w6"), field, literal)
                    assert response.status_code == 422, (field, depth, literal[:2])
                    assert response.json() == {"detail": [{**not_an_integer, "loc": ["body", field]}]}
                both = {
                    **run_body(project_id, "i006", "w6"),
                    "ceiling_seconds": "__deep__",
                    "seal_margin_seconds": "__deep__",
                }
                response = api.put(
                    "/repair/runs/run-0006",
                    content=json.dumps(both).replace('"__deep__"', literal),
                    headers={**DISPATCHER, "Content-Type": "application/json"},
                )
                assert response.status_code == 422, (depth, literal[:2])
                assert response.json() == {
                    "detail": [
                        {**not_an_integer, "loc": ["body", "ceiling_seconds"]},
                        {**not_an_integer, "loc": ["body", "seal_margin_seconds"]},
                    ]
                }
        assert table("repair_runs") == before
        assert repair_lines(caplog, "repair run") == []

        # Set once: a register of a known run must repeat them (409 run_conflict, nothing written), on the wrapper path
        # and on the forward path alike; the same body again is the known run, unchanged.
        clock.to(5)
        heartbeats(api, claims)
        again = put_run(api, "run-0003", wrapper)
        assert (again.status_code, again.json()["created"]) == (200, False)
        assert run_row("run-0003")["updated_at"] == at(0)
        stored = table("repair_runs")
        for run_id, intent_id, worker, changes, conflicts in (
            ("run-0003", "i003", "w3", {"ceiling_seconds": ceiling + 1}, ["ceiling_seconds"]),
            ("run-0003", "i003", "w3", {"seal_margin_seconds": 11}, ["seal_margin_seconds"]),
            (
                "run-0003",
                "i003",
                "w3",
                {"ceiling_seconds": ceiling - 1, "seal_margin_seconds": 15},
                ["ceiling_seconds", "seal_margin_seconds"],
            ),
            (
                "run-0003",
                "i003",
                "w3",
                {"ceiling_seconds": None, "seal_margin_seconds": None},
                ["ceiling_seconds", "seal_margin_seconds"],
            ),
            (
                "run-0001",
                "i001",
                "w1",
                {"ceiling_seconds": ceiling, "seal_margin_seconds": 10},
                ["ceiling_seconds", "seal_margin_seconds"],
            ),
            (
                "run-0001",
                "i001",
                "w1",
                {"budget_seconds": BUDGET + 1, "ceiling_seconds": ceiling, "seal_margin_seconds": 10},
                ["budget_seconds", "ceiling_seconds", "seal_margin_seconds"],
            ),
        ):
            base = wrapper if run_id == "run-0003" else run_body(project_id, intent_id, worker)
            detail = coded(put_run(api, run_id, {**base, **changes}), 409, "run_conflict")
            assert detail["fields"] == conflicts, changes
        assert table("repair_runs") == stored

        # The slice is the one configured when the run registered: after a restart with another slice, a new run stores
        # the new one and every run keeps its own, in its row and its view.
        configure_settings(mode, 1200)
        view = register(api, "run-0006", wrapper_body(project_id, "i006", "w6", slice_seconds=1200))
        assert (view["slice_seconds"], run_row("run-0006")["slice_seconds"]) == (1200, 1200)
        assert (run_detail(api, "run-0003")["slice_seconds"], run_row("run-0003")["slice_seconds"]) == (SLICE, SLICE)
        listed = poll(api)
        assert listed["slice_seconds"] == 1200
        slices = {run["run_id"]: run["slice_seconds"] for run in listed["runs"]}
        assert (slices["run-0001"], slices["run-0003"], slices["run-0006"]) == (SLICE, SLICE, 1200)
        assert all(set(run) == RUN_VIEW_KEYS and set(run["window"]) == WINDOW_KEYS for run in listed["runs"])

        # Reviewable when the first window lasts at least 300 s + 5 x the registered margin (Phase 2's 350 s without
        # one), and the CLI has a transcript; a run that is never reviewed is settled at its register.
        for number, (margin, budget, cli, reviewable) in enumerate(REVIEWABLE_CASES, start=7):
            run_id, intent_id, worker = f"run-{number:04d}", f"i{number:03d}", f"w{number}"
            body = run_body(project_id, intent_id, worker, budget_seconds=budget, cli_type=cli)
            if margin is not None:
                body.update(ceiling_seconds=budget + 1200 + CEILING_MARGIN_SECONDS, seal_margin_seconds=margin)
            view = register(api, run_id, body)
            row = run_row(run_id)
            case = (margin, budget, cli)
            assert (row["reviewable"], row["settled_window"]) == ((1, 0) if reviewable else (0, 1)), case
            assert view["window"] == window_of(
                5,
                budget,
                10 if margin is None else margin,
                number=1,
                reviewable=reviewable,
                status="pending" if reviewable else "not_reviewable",
            ), case
            assert view["seal_margin_seconds"] == margin, case


# --------------------------------------------------------------------------- P3S7: the window after an extension


# P3S7
@pytest.mark.parametrize("margin", [10, 15])
def test_windows_after_an_extension(
    margin: int, tmp_path: Path, clock: Clock, caplog: pytest.LogCaptureFixture
) -> None:
    capture_repair_logs(caplog)
    with phase3_server(tmp_path, "apply") as api:
        project_id = create_project(api, intents=2)
        claims = claims_of(project_id, 2)
        heartbeats(api, claims)
        for run_id, (_project, intent_id, worker) in zip(("run-0001", "run-0002"), claims, strict=True):
            register(api, run_id, wrapper_body(project_id, intent_id, worker, margin=margin))

        # Window 1 is Phase 2's, its cut-off the deadline minus the run's seal margin.
        assert run_detail(api, "run-0001")["window"] == window_of(
            0, BUDGET, margin, number=1, reviewable=True, status="pending"
        )
        # Both runs' extends are granted by the apply step (spec 7.2).
        keep_alive(api, clock, claims, OPENS + 2)
        for run_id in ("run-0001", "run-0002"):
            response = post_review(api, run_id, extend_review("apply", OPENS + 2))
            assert response.status_code == 201, response.text
            assert response.json()["applied"] is True
        keep_alive(api, clock, claims, OPENS + 10)

        # Window 2 is the last slice, [deadline - slice, deadline], with the same fractions and cut-off, never
        # reviewable. The first sweep settles it with nothing recorded.
        extended = BUDGET + SLICE
        window_2 = window_of(BUDGET, SLICE, margin, number=2, reviewable=False, status="not_reviewable")
        detail = run_detail(api, "run-0001")
        assert (detail["deadline_at"], detail["version"], detail["slices_used"], detail["state"]) == (
            at(extended),
            2,
            1,
            "running",
        )
        assert (detail["remaining_seconds"], detail["window"]) == (extended - (OPENS + 10), window_2)
        for run_id in ("run-0001", "run-0002"):
            assert run_row(run_id)["settled_window"] == 2
            assert reviews_of(run_id) == [(1, "agent", "extend")]
        listed = {run["run_id"]: run for run in poll(api)["runs"]}
        assert listed["run-0001"]["window"] == window_2 and listed["run-0002"]["window"] == window_2

        # Its review is refused (not reviewable), and window 1's is done (already reviewed).
        body = review_body(OPENS + 2, window=2, review_id="rv-window-2-0123456789")
        coded(post_review(api, "run-0001", body), 409, "not_reviewable")
        body = review_body(OPENS + 2, review_id="rv-window-1-again-0123456789")
        coded(post_review(api, "run-0001", body), 409, "already_reviewed")

        # Window 2 is the run's slice: a restart with another slice leaves it as it is. A row without a slice, as one
        # registered before Phase 3, takes the slice in force.
        configure_settings("apply", 1200)
        assert run_detail(api, "run-0001")["window"] == window_2
        with db.get_conn() as conn:
            conn.execute("UPDATE repair_runs SET slice_seconds = NULL WHERE run_id = 'run-0002'")
        assert run_detail(api, "run-0002")["window"] == window_of(
            extended - 1200, 1200, margin, number=2, reviewable=False, status="not_reviewable"
        )
        configure_settings("apply", SLICE)

        # Through the slice, past its cut-off and its end: nothing is recorded for window 2, however the run ends.
        # run-0001 ends by the dispatcher's /end; run-0002 lapses, and its late exit report applies the not-reviewed
        # rule once more.
        keep_alive(api, clock, claims, extended - 300)
        while clock.elapsed < extended + 120:
            clock.to(clock.elapsed + 10)
            heartbeats(api, claims[:1])
            poll(api)
        assert run_row("run-0002")["end_reason"] == "claim_lost"
        exit_end(api, "run-0001", timed_out=True, returncode=124)
        exit_end(api, "run-0002", timed_out=True, returncode=124)
        for run_id in ("run-0001", "run-0002"):
            row = run_row(run_id)
            assert (row["settled_window"], row["ended_at"] is not None) == (2, True), run_id
            assert reviews_of(run_id) == [(1, "agent", "extend")]
            assert [(detail["decision"], detail["window"]) for detail in issue_details(run_id)] == [("extend", 1)]
            view = run_detail(api, run_id)
            assert (view["window"]["number"], view["window"]["review_status"]) == (2, "not_reviewable")
        assert repair_lines(caplog, "repair window not reviewed") == []
        assert table("repair_reviews", "WHERE decision = 'not_reviewed'") == []


# --------------------------------------------------------------------------- P3S16: the cut-off


# P3S16
@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("margin", [None, 10, 15])
def test_the_cut_off(
    margin: int | None, mode: str, tmp_path: Path, clock: Clock, caplog: pytest.LogCaptureFixture
) -> None:
    capture_repair_logs(caplog)
    accept_until = BUDGET - (10 if margin is None else margin)
    with phase3_server(tmp_path, mode) as api:
        # Two runs on each of two projects. The sweep records "not reviewed" for project P's at the cut-off, so the
        # answer there is check 4's; project Q's windows are settled early, while its switch is off, so a review at the
        # cut-off reaches check 10 itself (spec 7.2).
        first, second = create_project(api, intents=2), create_project(api, intents=2)
        claims = claims_of(first, 2) + claims_of(second, 2)
        heartbeats(api, claims)
        runs = {}
        for run_id, (project_id, intent_id, worker) in zip(
            ("p-early", "p-late", "q-early", "q-late"), claims, strict=True
        ):
            if margin is None:
                body = run_body(project_id, intent_id, worker)
            else:
                body = wrapper_body(project_id, intent_id, worker, margin=margin)
            runs[run_id] = register(api, f"run-{run_id}", body)["run_id"]
            assert run_detail(api, runs[run_id])["window"]["review_accept_until"] == at(accept_until)
        clock.to(10)
        heartbeats(api, claims)
        switch(api, second, False)
        swept = api.get("/repair/runs", params={"include_ended": True}, headers=AGENT)
        assert swept.status_code == 200, swept.text
        switch(api, second, True)
        assert [run_row(runs[name])["settled_window"] for name in runs] == [0, 0, 1, 1]

        # One second before the cut-off: a review is recorded, and the sweep has recorded nothing yet.
        keep_alive(api, clock, claims, accept_until - 1)
        for name in ("p-early", "q-early"):
            response = post_review(api, runs[name], review_body(CLOSES))
            assert response.status_code == 201, response.text
            assert response.json()["created"] is True
            assert reviews_of(runs[name]) == [(1, "agent", "extend")]
        for name in ("p-late", "q-late"):
            assert reviews_of(runs[name]) == []
            assert run_detail(api, runs[name])["window"]["review_status"] == "late"

        # At the cut-off: 409 window_closed. On P, the sweep has recorded "not reviewed" at the run's own cut-off; on
        # Q, whose window was settled, check 10 refuses it.
        keep_alive(api, clock, claims, accept_until)
        caplog.clear()
        detail = coded(post_review(api, runs["p-late"], review_body(CLOSES)), 409, "window_closed")
        assert (detail["review"]["source"], detail["review"]["decision"]) == ("server", "not_reviewed")
        assert reviews_of(runs["p-late"]) == [(1, "server", "not_reviewed")]
        record = table("repair_reviews", "WHERE run_id = ?", (runs["p-late"],))[0]
        assert json.loads(record["detail_json"])["elapsed_seconds"] == accept_until
        detail = coded(post_review(api, runs["q-late"], review_body(CLOSES)), 409, "window_closed")
        assert "review" not in detail
        assert reviews_of(runs["q-late"]) == []
        assert repair_lines(caplog, "repair review refused") == [
            f"repair review refused run={runs['p-late']} code=window_closed",
            f"repair review refused run={runs['q-late']} code=window_closed",
        ]


# --------------------------------------------------------------------------- the dispatcher's sync and seal

# The keys of a sync's or a seal's answer, and of its window, in spec 7.3's order.
SYNC_KEYS = [
    "run_id",
    "state",
    "version",
    "started_at",
    "deadline_at",
    "remaining_seconds",
    "seal_margin_seconds",
    "ceiling_seconds",
    "applied_version",
    "server_time",
    "window",
]
SYNC_WINDOW_KEYS = ["number", "start_at", "end_at", "review_accept_until", "reviewable"]
# The ceiling of every wrapper-path run here, and the deadline of one extended by one slice.
CEILING = BUDGET + SLICE + CEILING_MARGIN_SECONDS
EXTENDED = BUDGET + SLICE


def sync(client: TestClient, run_id: str, applied_version: Any, headers: Any = None) -> httpx.Response:
    """POST /repair/runs/{run_id}/sync, with the dispatcher token unless other headers are given."""
    return client.post(
        f"/repair/runs/{run_id}/sync",
        json={"applied_version": applied_version},
        headers=DISPATCHER if headers is None else headers,
    )


def seal(client: TestClient, run_id: str, expected_version: Any, headers: Any = None) -> httpx.Response:
    """POST /repair/runs/{run_id}/seal, with the dispatcher token unless other headers are given."""
    return client.post(
        f"/repair/runs/{run_id}/seal",
        json={"expected_version": expected_version},
        headers=DISPATCHER if headers is None else headers,
    )


def sync_answer(response: httpx.Response) -> dict[str, Any]:
    """The 200 of a sync or a seal: every key of spec 7.3, in its order, valid against SyncResponse."""
    assert response.status_code == 200, response.text
    answer = response.json()
    assert list(answer) == SYNC_KEYS and list(answer["window"]) == SYNC_WINDOW_KEYS, answer
    assert SyncResponse.model_validate(answer).model_dump() == answer
    return answer


def sync_fields(
    run_id: str,
    now: int,
    *,
    state: str = "running",
    version: int = 1,
    applied_version: int = 1,
    slices: int = 0,
    margin: int | None = 10,
    ended: bool = False,
) -> dict[str, Any]:
    """The answer spec 7.3 gives at `now` (seconds after START) for a reviewable run registered at START with BUDGET
    and this seal margin (None: on the forward path, with no ceiling), extended `slices` times by SLICE.
    """
    deadline = BUDGET + slices * SLICE
    return {
        "run_id": run_id,
        "state": state,
        "version": version,
        "started_at": at(0),
        "deadline_at": at(deadline),
        "remaining_seconds": None if ended else max(0, deadline - now),
        "seal_margin_seconds": margin,
        "ceiling_seconds": None if margin is None else CEILING,
        "applied_version": applied_version,
        "server_time": at(now),
        "window": {
            "number": slices + 1,
            "start_at": at(0 if slices == 0 else deadline - SLICE),
            "end_at": at(deadline),
            "review_accept_until": at(deadline - (10 if margin is None else margin)),
            "reviewable": slices == 0,
        },
    }


def mark_review(run_id: str, now: float, marks: dict[str, Any]) -> None:
    """Merge `marks` into the stored detail and the issue of the run's agent review of window 1, as the apply step
    writes its result into both (spec 7.2, 6.4): directly in the tables, for shadow mode, where the apply step writes
    nothing.
    """
    with db.get_conn() as conn:
        review = conn.execute(
            "SELECT issue_id, detail_json FROM repair_reviews WHERE run_id = ? AND window_no = 1 AND source = 'agent'",
            (run_id,),
        ).fetchone()
        conn.execute(
            "UPDATE repair_reviews SET detail_json = ? WHERE run_id = ? AND window_no = 1",
            (json.dumps({**json.loads(review["detail_json"]), **marks}, ensure_ascii=False), run_id),
        )
        issue = conn.execute("SELECT detail_json FROM intent_issues WHERE id = ?", (review["issue_id"],)).fetchone()
        conn.execute(
            "UPDATE intent_issues SET detail_json = ?, updated_at = ? WHERE id = ?",
            (
                json.dumps({**json.loads(issue["detail_json"]), **marks}, ensure_ascii=False),
                at(now),
                review["issue_id"],
            ),
        )


def grant_in_table(run_id: str, now: float) -> None:
    """An extend granted as the apply step grants it, for shadow mode, which never grants one: the grant's UPDATE
    (extend_in_table), and the run's agent review of window 1 marked granted, in its stored detail and its issue, with
    the version the grant made, the deadline before it, and the run's new deadline and slices (spec 7.2, 6.4).
    """
    before = run_row(run_id)
    extend_in_table(run_id, now)
    after = run_row(run_id)
    mark_review(
        run_id,
        now,
        {
            "mode": "apply",
            "applied": True,
            "apply_status": "granted",
            "granted_version": after["version"],
            "previous_deadline_at": before["deadline_at"],
            "deadline_at": after["deadline_at"],
            "slices_used": after["slices_used"],
        },
    )


def extend_review(mode: str, digest_elapsed_seconds: float, **changes: Any) -> dict[str, Any]:
    """An extend as the agent sends it: in apply mode with the reviewer pin, so that the apply step grants it if every
    limit holds (spec 7.2, 10.1); in shadow mode as Phase 2's agent sends it.
    """
    pinned = {"reviewer_pinned": True} if mode == "apply" else {}
    return review_body(digest_elapsed_seconds, **{**pinned, **changes})


def extension_granted(client: TestClient, mode: str, run_id: str, now: float) -> None:
    """The run's extend of window 1, posted earlier with extend_review, made a grant: in apply mode the apply step
    granted it then, which is checked here; in shadow mode it is made now in the table (grant_in_table).
    """
    del client
    if mode == "apply":
        assert stored_review(run_id)["apply_status"] in ("granted", "applied"), run_id
        assert run_row(run_id)["slices_used"] == 1
    else:
        grant_in_table(run_id, now)


def review_issue(run_id: str) -> dict[str, Any]:
    """The issue row of the run's agent review of window 1."""
    review = table("repair_reviews", "WHERE run_id = ? AND window_no = 1 AND source = 'agent'", (run_id,))[0]
    return table("intent_issues", "WHERE id = ?", (review["issue_id"],))[0]


def stored_review(run_id: str) -> dict[str, Any]:
    """The stored detail of the run's agent review of window 1."""
    review = table("repair_reviews", "WHERE run_id = ? AND window_no = 1 AND source = 'agent'", (run_id,))[0]
    return json.loads(review["detail_json"])


def ending(run_id: str) -> tuple[Any, Any, Any]:
    """(end_reason, ended_at, last_alive_at) of the run's row."""
    row = run_row(run_id)
    return row["end_reason"], row["ended_at"], row["last_alive_at"]


def apply_statuses(run_id: str) -> tuple[Any, Any]:
    """The apply status of the run's agent review of window 1: (in its stored detail, in its issue)."""
    issue = json.loads(review_issue(run_id)["detail_json"])
    return stored_review(run_id).get("apply_status"), issue.get("apply_status")


def deep_literals() -> list[tuple[int, str]]:
    """An array and an object, each nested as deep as each of DEEP_NESTING, as JSON literals."""
    return [
        (depth, literal)
        for depth in DEEP_NESTING
        for literal in ("[" * depth + "]" * depth, '{"a":' * depth + "1" + "}" * depth)
    ]


def raw_post(client: TestClient, path: str, text: str) -> httpx.Response:
    """A POST of `text` as the JSON body, with the dispatcher token."""
    return client.post(path, content=text, headers={**DISPATCHER, "Content-Type": "application/json"})


# The 422 of a whole body that is not a JSON object, as the sync and the seal answer it: FastAPI's own error, without
# the body as its input (spec 12.3).
NOT_AN_OBJECT = {
    "type": "model_attributes_type",
    "loc": ["body"],
    "msg": "Input should be a valid dictionary or object to extract fields from",
}
# Whole bodies that are not a JSON object, each with the content type it is sent with (None: no Content-Type header):
# an array nested far past Python's recursion limit, which json.loads reads; bytes that are not UTF-8, which FastAPI
# passes on as they are when the content type is not JSON's; and JSON sent as text, also passed on as bytes.
ODD_BODIES: list[tuple[bytes, str | None]] = [
    (b"[" * DEEP_NESTING[1] + b"]" * DEEP_NESTING[1], "application/json"),
    (b"\xff\xfe", "text/plain"),
    (b"\xff\xfe", None),
    (b'{"applied_version": 1, "expected_version": 1}', "text/plain"),
]


def post_body(
    client: TestClient, path: str, body: bytes, content_type: str | None, headers: Any = None
) -> httpx.Response:
    """A POST of the raw `body` with this Content-Type, or with none, and the dispatcher token unless other headers are
    given.
    """
    sent = dict(DISPATCHER if headers is None else headers)
    if content_type is not None:
        sent["Content-Type"] = content_type
    response = client.post(path, content=body, headers=sent)
    assert response.request.headers.get("content-type") == content_type, response.request.headers
    return response


def check_whole_bodies(client: TestClient, path: str, field: str) -> None:
    """A whole body that is not a JSON object gets FastAPI's 422 without its input, never a 500 (spec 12.3): an array
    nested as deep as each of DEEP_NESTING, an object as deep (its required `field` missing, the body not echoed), and
    each of ODD_BODIES.
    """
    missing = {"type": "missing", "loc": ["body", field], "msg": "Field required"}
    for depth, literal in deep_literals():
        response = raw_post(client, path, literal)
        expected = NOT_AN_OBJECT if literal.startswith("[") else missing
        assert (response.status_code, response.json()) == (422, {"detail": [expected]}), depth
    for body, content_type in ODD_BODIES:
        response = post_body(client, path, body, content_type)
        assert (response.status_code, response.json()) == (422, {"detail": [NOT_AN_OBJECT]}), (body[:8], content_type)


# --------------------------------------------------------------------------- P3S14: sync (spec 7.3)


# P3S14
@pytest.mark.parametrize("mode", MODES)
def test_sync(mode: str, tmp_path: Path, clock: Clock, caplog: pytest.LogCaptureFixture) -> None:
    capture_repair_logs(caplog)
    with phase3_server(tmp_path, mode) as api:
        # run-0001 and run-0004 are extended, run-0002 ends early, run-0003 is on the forward path. The intents i005 to
        # i008 take the late runs at the end.
        project_id = create_project(api, intents=8)
        claims = claims_of(project_id, 4)
        heartbeats(api, claims)
        for number, (_project, intent_id, worker) in enumerate(claims, start=1):
            forward = number == 3
            body = run_body(project_id, intent_id, worker) if forward else wrapper_body(project_id, intent_id, worker)
            register(api, f"run-{number:04d}", body)

        # The answer: the run as the server holds it, the time left by the server's own clock and the current window,
        # every key in spec 7.3's order; a forward-path run's ceiling and seal margin as stored, NULL, and its cut-off
        # Phase 2's. An applied version the run already has writes nothing, and a sync logs nothing.
        keep_alive(api, clock, claims, 5)
        caplog.clear()
        stored = table("repair_runs")
        assert sync_answer(sync(api, "run-0001", 1)) == sync_fields("run-0001", 5)
        assert sync_answer(sync(api, "run-0003", 1)) == sync_fields("run-0003", 5, margin=None)
        assert table("repair_runs") == stored
        assert repair_lines(caplog) == []

        # A version above the run's: the coded 422 bad_applied_version, after the sweep, with nothing written. A value
        # the model refuses gets FastAPI's own 422; an array or an object, nested as deep as json.loads reads, the
        # integer rule's error with the value not echoed, never a 500.
        coded(sync(api, "run-0001", 2), 422, "bad_applied_version")
        coded(sync(api, "run-0003", 10**30), 422, "bad_applied_version")
        for value in (0, -1, 1.5, "one", None, [1], {"version": 1}):
            assert validation_locs(sync(api, "run-0001", value)) == [["body", "applied_version"]], value
        missing = api.post("/repair/runs/run-0001/sync", json={}, headers=DISPATCHER)
        assert validation_locs(missing) == [["body", "applied_version"]]
        for literal in ("NaN", "Infinity", "-Infinity"):
            response = raw_post(api, "/repair/runs/run-0001/sync", f'{{"applied_version": {literal}}}')
            assert validation_locs(response) == [["body", "applied_version"]], literal
        not_an_integer = {
            "type": "int_type",
            "loc": ["body", "applied_version"],
            "msg": "Input should be a valid integer",
        }
        for depth, literal in deep_literals():
            response = raw_post(api, "/repair/runs/run-0001/sync", f'{{"applied_version": {literal}}}')
            assert (response.status_code, response.json()) == (422, {"detail": [not_an_integer]}), depth
        # A whole body that is not an object is not echoed either: an array or an object nested as deep, bytes that are
        # not UTF-8 sent as text or with no content type, and JSON sent as text.
        check_whole_bodies(api, "/repair/runs/run-0001/sync", "applied_version")
        assert table("repair_runs") == stored
        # A field the model does not declare is ignored, as by every repair request model.
        response = api.post(
            "/repair/runs/run-0001/sync", json={"applied_version": 1, "added_later": [[["x"]]]}, headers=DISPATCHER
        )
        assert sync_answer(response) == sync_fields("run-0001", 5)

        # An extend granted (by the apply step in apply mode, in the table in shadow mode): the sync answers the new
        # deadline and version, and the extension stays granted until the dispatcher reports that version written.
        # Then applied_version takes it, and the extension reads applied, in the review's stored detail and in its
        # issue, from the sync that wrote it.
        keep_alive(api, clock, claims, OPENS + 2)
        for run_id in ("run-0001", "run-0004"):
            response = post_review(api, run_id, extend_review(mode, OPENS + 2))
            assert response.status_code == 201, response.text
        keep_alive(api, clock, claims, OPENS + 10)
        for run_id in ("run-0001", "run-0004"):
            extension_granted(api, mode, run_id, OPENS + 10)
        keep_alive(api, clock, claims, OPENS + 13)
        extended: dict[str, Any] = {"version": 2, "slices": 1}
        assert sync_answer(sync(api, "run-0001", 1)) == sync_fields("run-0001", OPENS + 13, **extended)
        assert (run_row("run-0001")["applied_version"], apply_statuses("run-0001")) == (1, ("granted", "granted"))
        keep_alive(api, clock, claims, OPENS + 16)
        answer = sync_answer(sync(api, "run-0001", 2))
        assert answer == sync_fields("run-0001", OPENS + 16, applied_version=2, **extended)
        assert (run_row("run-0001")["applied_version"], run_row("run-0001")["updated_at"]) == (2, at(OPENS + 16))
        assert apply_statuses("run-0001") == ("applied", "applied")
        assert review_issue("run-0001")["updated_at"] == at(OPENS + 16)

        # A lower version later: applied_version only rises, and nothing is written.
        keep_alive(api, clock, claims, OPENS + 19)
        stored = table("repair_runs")
        assert sync_answer(sync(api, "run-0001", 1)) == sync_fields(
            "run-0001", OPENS + 19, applied_version=2, **extended
        )
        assert table("repair_runs") == stored
        assert apply_statuses("run-0001") == ("applied", "applied")

        # The switch is not checked: a run switched off mid-run keeps the deadline it was granted, and is answered.
        caplog.clear()
        switch(api, project_id, False)
        assert sync_answer(sync(api, "run-0001", 2)) == sync_fields(
            "run-0001", OPENS + 19, applied_version=2, **extended
        )
        switch(api, project_id, True)
        assert repair_lines(caplog) == [
            f"repair switch project={project_id} enabled=False client=-",
            f"repair switch project={project_id} enabled=True client=-",
        ]

        # An ended run is answered too, as ended, with no time left. run-0002 ended by its exit report. run-0004's claim
        # lapsed with its extension granted and never reported written, so not delivered (spec 6.4); a sync that then
        # reports it written still raises its applied version, and the status follows it.
        exit_end(api, "run-0002", exited_seconds_ago=0)
        assert sync_answer(sync(api, "run-0002", 1)) == sync_fields("run-0002", OPENS + 19, state="ended", ended=True)
        keep_alive(api, clock, claims[:3], OPENS + 80)
        poll(api)
        assert run_row("run-0004")["end_reason"] == "claim_lost"
        assert apply_statuses("run-0004") == ("not_delivered", "not_delivered")
        assert sync_answer(sync(api, "run-0004", 2)) == sync_fields(
            "run-0004", OPENS + 80, state="ended", applied_version=2, ended=True, **extended
        )
        assert (run_row("run-0004")["applied_version"], apply_statuses("run-0004")) == (2, ("applied", "applied"))

        # An unknown run: 404. The dispatcher token only: the agent's, none or a wrong one get the coded 401, with the
        # failure line that names the endpoint, and nothing is written.
        coded(sync(api, "run-0099", 1), 404, "run_not_found")
        stored = table("repair_runs")
        caplog.clear()
        for headers in (AGENT, {}, {repair_auth.AUTH_HEADER: "w" * 40}):
            detail = coded(sync(api, "run-0001", 2, headers=headers), 401, "unauthorized")
            assert set(detail) == {"code", "message"}
        assert records(caplog, AUTH_LOGGER) == [
            (logging.WARNING, "repair auth failed role=dispatcher endpoint=runs.sync")
        ]
        assert table("repair_runs") == stored

        # The sync's transaction starts with the sweep, and a refusal is raised once it has committed (spec 7, 7.3).
        # Four late runs, registered now as launched at START (a register that came late): the claims of run-0005 to
        # run-0007 lapse one after another, each with no repair request between its lapse and a sync (keep_alive only
        # heartbeats), and run-0008 lives on, unreviewed.
        late = claims_of(project_id, 8)[4:]
        heartbeats(api, late)
        for number, (_project, intent_id, worker) in enumerate(late, start=5):
            body = wrapper_body(project_id, intent_id, worker, started_seconds_ago=OPENS + 80)
            register(api, f"run-{number:04d}", body)
        alive = [*claims[:3], *late]

        # run-0005's own sync, the first repair request since its claim lapsed, answers it ended: its sweep ended it.
        alive.remove(late[0])
        keep_alive(api, clock, alive, OPENS + 150)
        assert run_row("run-0005")["ended_at"] is None
        assert sync_answer(sync(api, "run-0005", 1)) == sync_fields("run-0005", OPENS + 150, state="ended", ended=True)
        assert ending("run-0005") == ("claim_lost", at(OPENS + 150), at(OPENS + 80))

        # A sync refused 422 bad_applied_version, the first repair request since run-0006's claim lapsed, keeps the
        # sweep's ending, and the not-reviewed record that the sweep made with it (run-0006 was alive after its window
        # closed), and that record's line.
        alive.remove(late[1])
        keep_alive(api, clock, alive, OPENS + 220)
        caplog.clear()
        coded(sync(api, "run-0001", 3), 422, "bad_applied_version")
        assert ending("run-0006") == ("claim_lost", at(OPENS + 220), at(OPENS + 150))
        assert reviews_of("run-0006") == [(1, "server", "not_reviewed")]
        assert repair_lines(caplog) == [
            f"repair window not reviewed run=run-0006 project={project_id} intent=i006 window=1 why=agent_seen"
        ]
        # So does a sync refused 404, the first repair request since run-0007's claim lapsed.
        alive.remove(late[2])
        keep_alive(api, clock, alive, OPENS + 290)
        caplog.clear()
        coded(sync(api, "run-0099", 1), 404, "run_not_found")
        assert ending("run-0007") == ("claim_lost", at(OPENS + 290), at(OPENS + 220))
        assert reviews_of("run-0007") == [(1, "server", "not_reviewed")]
        assert repair_lines(caplog) == [
            f"repair window not reviewed run=run-0007 project={project_id} intent=i007 window=1 why=agent_seen"
        ]
        # And the not-reviewed record of a live run past its cut-off: run-0008's, which the refused sync's sweep makes.
        keep_alive(api, clock, alive, BUDGET + 5)
        assert reviews_of("run-0008") == []
        caplog.clear()
        coded(sync(api, "run-0008", 2), 422, "bad_applied_version")
        assert reviews_of("run-0008") == [(1, "server", "not_reviewed")]
        assert repair_lines(caplog) == [
            f"repair window not reviewed run=run-0008 project={project_id} intent=i008 window=1 why=agent_seen"
        ]

        # The answer's state is the view state: a live run past its deadline, not sealed, syncs as over_budget, with no
        # time left (never below 0), on the wrapper path and on the forward path; the extended run, live within its new
        # deadline, as running.
        assert [run_row(run_id)["state"] for run_id in ("run-0003", "run-0008")] == ["running", "running"]
        over_budget = sync_answer(sync(api, "run-0008", 1))
        assert over_budget == sync_fields("run-0008", BUDGET + 5, state="over_budget")
        assert over_budget["remaining_seconds"] == 0
        over_budget = sync_answer(sync(api, "run-0003", 1))
        assert over_budget == sync_fields("run-0003", BUDGET + 5, state="over_budget", margin=None)
        assert over_budget["remaining_seconds"] == 0
        assert sync_answer(sync(api, "run-0001", 2)) == sync_fields(
            "run-0001", BUDGET + 5, applied_version=2, **extended
        )


# --------------------------------------------------------------------------- P3S15: seal (spec 7.4, 7.2 check 6a)


# P3S15
@pytest.mark.parametrize("mode", MODES)
def test_seal(mode: str, tmp_path: Path, clock: Clock, caplog: pytest.LogCaptureFixture) -> None:
    capture_repair_logs(caplog)
    with phase3_server(tmp_path, mode) as api:
        # run-0001 is never reviewed, run-0002 is reviewed (continue), run-0003 is reviewed and extended, run-0004 ends
        # early. The intents i005 to i008 take the late runs at the end.
        project_id = create_project(api, intents=8)
        claims = claims_of(project_id, 4)
        heartbeats(api, claims)
        runs = ["run-0001", "run-0002", "run-0003", "run-0004"]
        for run_id, (_project, intent_id, worker) in zip(runs, claims, strict=True):
            register(api, run_id, wrapper_body(project_id, intent_id, worker))
        keep_alive(api, clock, claims, OPENS + 2)
        continued = review_body(OPENS + 2, decision="continue", review_id="rv-continue-0123456789")
        extend = extend_review(mode, OPENS + 2, review_id="rv-extend-0123456789")
        for run_id, body in (("run-0002", continued), ("run-0003", extend)):
            response = post_review(api, run_id, body)
            assert response.status_code == 201, response.text

        # Before the current window's cut-off, by the server's clock: 409 too_early, with the time left and the cut-off;
        # nothing changes. (A read first, whose sweep settles window 2 of run-0003, extended in apply mode just now.)
        run_detail(api, "run-0003")
        stored = table("repair_runs")
        detail = coded(seal(api, "run-0001", 1), 409, "too_early")
        assert {key: value for key, value in detail.items() if key != "message"} == {
            "code": "too_early",
            "remaining_seconds": BUDGET - (OPENS + 2),
            "review_accept_until": at(ACCEPT_UNTIL),
        }
        assert table("repair_runs") == stored

        # The extension (by the apply step in apply mode, in the table in shadow mode): window 2 of run-0003 is its
        # current window, never reviewable, so before any seal a review of it gets 409 not_reviewable.
        keep_alive(api, clock, claims, OPENS + 10)
        extension_granted(api, mode, "run-0003", OPENS + 10)
        window_2 = review_body(OPENS + 2, window=2, review_id="rv-window-2-0123456789")
        coded(post_review(api, "run-0003", window_2), 409, "not_reviewable")

        # One second before window 1's cut-off: still too early.
        keep_alive(api, clock, claims, ACCEPT_UNTIL - 1)
        detail = coded(seal(api, "run-0001", 1), 409, "too_early")
        assert (detail["remaining_seconds"], detail["review_accept_until"]) == (11, at(ACCEPT_UNTIL))

        # At the cut-off. A review of window 1 gets the same answers before the seal and after it (spec 7.2): check 4's
        # window_closed once the sweep recorded "not reviewed" (run-0001), check 3's already_reviewed once the agent
        # reviewed it (run-0002, run-0003), and check 2's replay for the agent's own review id.
        keep_alive(api, clock, claims, ACCEPT_UNTIL)
        another = review_body(CLOSES, decision="continue", review_id="rv-another-0123456789")

        def check_window_1() -> None:
            for run_id, body, code in (
                ("run-0001", another, "window_closed"),
                ("run-0002", another, "already_reviewed"),
                ("run-0002", continued, None),
                ("run-0003", another, "already_reviewed"),
                ("run-0003", extend, None),
            ):
                response = post_review(api, run_id, body)
                if code is None:
                    assert (response.status_code, response.json()["created"]) == (200, False), response.text
                else:
                    coded(response, 409, code)

        check_window_1()
        assert reviews_of("run-0001") == [(1, "server", "not_reviewed")]

        # At the cut-off and the run's version: 200 with the sync fields, the state sealed and the version unchanged.
        caplog.clear()
        first = sync_answer(seal(api, "run-0001", 1))
        assert first == sync_fields("run-0001", ACCEPT_UNTIL, state="sealed")
        assert (run_row("run-0001")["state"], run_row("run-0001")["updated_at"]) == ("sealed", at(ACCEPT_UNTIL))
        # Idempotent: sealing again answers the same and writes and logs nothing.
        stored = table("repair_runs")
        assert sync_answer(seal(api, "run-0001", 1)) == first
        assert table("repair_runs") == stored
        assert sync_answer(seal(api, "run-0002", 1)) == sync_fields("run-0002", ACCEPT_UNTIL, state="sealed")
        assert repair_lines(caplog, "repair run sealed") == [
            "repair run sealed run=run-0001 version=1",
            "repair run sealed run=run-0002 version=1",
        ]
        check_window_1()

        # The extended run: an extension landed, so a seal at the version before it gets 409 stale_version with the
        # run's sync fields, its newer deadline among them; at the run's version it is too early until window 2's
        # cut-off, whatever window 1's was.
        detail = coded(seal(api, "run-0003", 1), 409, "stale_version")
        fields = {key: value for key, value in detail.items() if key not in ("code", "message")}
        assert list(fields) == SYNC_KEYS
        assert fields == sync_fields("run-0003", ACCEPT_UNTIL, version=2, slices=1)
        assert SyncResponse.model_validate(fields).model_dump() == fields
        detail = coded(seal(api, "run-0003", 2), 409, "too_early")
        assert (detail["remaining_seconds"], detail["review_accept_until"]) == (
            EXTENDED - ACCEPT_UNTIL,
            at(EXTENDED - 10),
        )
        assert run_row("run-0003")["state"] == "running"

        # A sealed run is not listed for review; its view says sealed.
        assert [run["run_id"] for run in poll(api)["runs"]] == ["run-0003", "run-0004"]
        assert [run_detail(api, run_id)["state"] for run_id in runs] == ["sealed", "sealed", "running", "running"]

        # An ended run: 409 run_ended with its end reason; so does a sealed run once it has ended. A sealed run past its
        # deadline still syncs as sealed until then.
        exit_end(api, "run-0004", exited_seconds_ago=0)
        assert coded(seal(api, "run-0004", 1), 409, "run_ended")["end_reason"] == "dispatcher"
        keep_alive(api, clock, claims[:3], BUDGET + 6)
        for run_id in ("run-0001", "run-0002"):
            assert sync_answer(sync(api, run_id, 1))["state"] == "sealed"
            exit_end(api, run_id, exited_seconds_ago=0, timed_out=True, returncode=124)
            assert coded(seal(api, run_id, 1), 409, "run_ended")["end_reason"] == "dispatcher"
        coded(seal(api, "run-0099", 1), 404, "run_not_found")

        # Window 2's cut-off: the extended run seals at its version, which does not change.
        keep_alive(api, clock, claims[2:3], EXTENDED - 11)
        detail = coded(seal(api, "run-0003", 2), 409, "too_early")
        assert (detail["remaining_seconds"], detail["review_accept_until"]) == (11, at(EXTENDED - 10))
        keep_alive(api, clock, claims[2:3], EXTENDED - 10)
        caplog.clear()
        assert sync_answer(seal(api, "run-0003", 2)) == sync_fields(
            "run-0003", EXTENDED - 10, state="sealed", version=2, slices=1
        )
        assert repair_lines(caplog, "repair run sealed") == ["repair run sealed run=run-0003 version=2"]
        # A review of window 2 of the extended, sealed run: 409 sealed (check 6a), where it was not_reviewable before
        # the seal. Window 1's answers stay what they were.
        coded(post_review(api, "run-0003", window_2), 409, "sealed")
        assert repair_lines(caplog, "repair review refused") == ["repair review refused run=run-0003 code=sealed"]
        coded(post_review(api, "run-0003", another), 409, "already_reviewed")
        replay = post_review(api, "run-0003", extend)
        assert (replay.status_code, replay.json()["created"]) == (200, False)
        assert reviews_of("run-0003") == [(1, "agent", "extend")]
        assert [run_row(run_id)["version"] for run_id in runs] == [1, 1, 2, 1]

        # The model's 422 (no echo of an array or an object, never a 500), and the dispatcher token only.
        stored = table("repair_runs")
        for value in ("two", None, 2.5, [2], {"version": 2}):
            assert validation_locs(seal(api, "run-0003", value)) == [["body", "expected_version"]], value
        not_an_integer = {
            "type": "int_type",
            "loc": ["body", "expected_version"],
            "msg": "Input should be a valid integer",
        }
        for depth, literal in deep_literals():
            response = raw_post(api, "/repair/runs/run-0003/seal", f'{{"expected_version": {literal}}}')
            assert (response.status_code, response.json()) == (422, {"detail": [not_an_integer]}), depth
        check_whole_bodies(api, "/repair/runs/run-0003/seal", "expected_version")
        for headers in (AGENT, {}):
            coded(seal(api, "run-0003", 2, headers=headers), 401, "unauthorized")
        assert table("repair_runs") == stored

        # run_ended comes before stale_version (spec 7.4's order): the extended run, once ended, is refused run_ended at
        # the version before its extension, and at any other, as at its own.
        exit_end(api, "run-0003", exited_seconds_ago=0)
        for version in (1, 2, 3):
            assert coded(seal(api, "run-0003", version), 409, "run_ended")["end_reason"] == "dispatcher"

        # The seal's transaction starts with the sweep, and a refusal is raised once it has committed (spec 7, 7.4).
        # Four late runs, registered at late_at as the dispatcher registers runs launched earlier: run-0005 with its
        # cut-off 60 s later, run-0008 with its cut-off 130 s later, run-0006 and run-0007 launched at late_at. Each
        # claim that lapses has no repair request between its lapse and a seal (keep_alive only heartbeats).
        late_at = EXTENDED - 10
        assert clock.elapsed == late_at
        late = claims_of(project_id, 8)[4:]
        heartbeats(api, late)
        started_ago = {"run-0005": BUDGET - 70, "run-0006": 0, "run-0007": 0, "run-0008": BUDGET - 140}
        for (run_id, ago), (_project, intent_id, worker) in zip(started_ago.items(), late, strict=True):
            register(api, run_id, wrapper_body(project_id, intent_id, worker, started_seconds_ago=ago))
        assert [run_detail(api, f"run-{number:04d}")["window"]["review_accept_until"] for number in (5, 8)] == [
            at(late_at + 60),
            at(late_at + 130),
        ]
        alive = list(late)

        # run-0005's seal past its cut-off, the first repair request since its claim lapsed, is refused run_ended: its
        # sweep ended the run (claim_lost), which it would otherwise have sealed. The sweep's not-reviewed record (the
        # run was alive after its window closed) and that record's line are kept.
        alive.remove(late[0])
        keep_alive(api, clock, alive, late_at + 70)
        assert run_row("run-0005")["ended_at"] is None
        caplog.clear()
        assert coded(seal(api, "run-0005", 1), 409, "run_ended")["end_reason"] == "claim_lost"
        assert run_row("run-0005")["state"] == "ended"
        assert ending("run-0005") == ("claim_lost", at(late_at + 70), at(late_at))
        assert reviews_of("run-0005") == [(1, "server", "not_reviewed")]
        assert repair_lines(caplog) == [
            f"repair window not reviewed run=run-0005 project={project_id} intent=i005 window=1 why=agent_not_seen"
        ]

        # A seal refused too_early, the first repair request since run-0006's claim lapsed and run-0008's cut-off
        # passed, keeps the sweep's ending of run-0006 and its not-reviewed record of run-0008, with that record's line.
        alive.remove(late[1])
        keep_alive(api, clock, alive, late_at + 140)
        caplog.clear()
        coded(seal(api, "run-0007", 1), 409, "too_early")
        assert ending("run-0006") == ("claim_lost", at(late_at + 140), at(late_at + 70))
        assert reviews_of("run-0008") == [(1, "server", "not_reviewed")]
        assert repair_lines(caplog) == [
            f"repair window not reviewed run=run-0008 project={project_id} intent=i008 window=1 why=agent_not_seen"
        ]
        # So does a seal refused 404, the first repair request since run-0008's claim lapsed.
        alive.remove(late[3])
        keep_alive(api, clock, alive, late_at + 210)
        coded(seal(api, "run-0099", 1), 404, "run_not_found")
        assert ending("run-0008") == ("claim_lost", at(late_at + 210), at(late_at + 140))

        # run_ended comes before too_early too: run-0007, ended long before its cut-off.
        exit_end(api, "run-0007", exited_seconds_ago=0)
        assert coded(seal(api, "run-0007", 1), 409, "run_ended")["end_reason"] == "dispatcher"
        assert [run_row(f"run-{number:04d}")["state"] for number in (5, 6, 7, 8)] == ["ended"] * 4


# --------------------------------------------------------------------------- P3S17: the apply status (spec 6.4)

# The runs of P3S17. Each but the last two is granted one slice in window 1 (granted_version 2, previous_deadline_at
# the budget's end); "refused" is an extend that the apply step refused, "continue" a continue, which has no status.
# In apply mode the apply step grants and refuses them, with the count of extended runs at its largest, 16, so that
# the thirteen grants fit; in shadow mode, which never applies one, the test makes them in the table.
STATUS_RUNS = [
    "synced",
    "lower",
    "plus_30",
    "minus_10",
    "plus_31",
    "minus_11",
    "finished",
    "cancelled",
    "lapsed",
    "lapsed_synced",
    "lapsed_reported",
    "superseded",
    "superseded_reported",
    "refused",
    "continue",
]
# The runs whose dispatcher reports the granted version written while they run.
REPORTED = ["synced", "plus_30", "minus_10", "plus_31", "minus_11", "finished", "cancelled", "lapsed_synced"]
# Each run's status once it has ended.
FINAL_STATUS: dict[str, str | None] = {
    "synced": "applied",  # timed out a slice later
    "lower": "not_delivered",  # its exit report gave a lower applied_version
    "plus_30": "not_delivered",  # timed out 30 s after its earlier deadline
    "minus_10": "not_delivered",  # timed out 10 s before it
    "plus_31": "applied",  # 31 s after it
    "minus_11": "applied",  # 11 s before it
    "finished": "applied",  # finished by itself, inside those 40 s
    "cancelled": "applied",  # cancelled, inside those 40 s
    "lapsed": "not_delivered",  # ended by the sweep, the version never reported written
    "lapsed_synced": "not_delivered",  # ended by the sweep, then its late exit report: timed out at its earlier deadline
    "superseded": "not_delivered",  # ended by its worker's next attempt, the version never reported written
    # Ended by the sweep, and by its worker's next attempt, before the dispatcher could report the version written (its
    # syncs failed); then its late exit report gives it: timed out a slice later, and finished by itself.
    "lapsed_reported": "applied",
    "superseded_reported": "applied",
    "refused": "refused",
    "continue": None,
}


# P3S17
@pytest.mark.parametrize("mode", MODES)
def test_apply_status_through_the_end(mode: str, tmp_path: Path, clock: Clock) -> None:
    with phase3_server(tmp_path, mode) as api:
        if mode == "apply":
            configure_apply(max_extended_runs=16)
        project_id = create_project(api, intents=len(STATUS_RUNS))
        claims = dict(zip(STATUS_RUNS, claims_of(project_id, len(STATUS_RUNS)), strict=True))
        runs = {name: f"run-{name}" for name in STATUS_RUNS}
        heartbeats(api, list(claims.values()))
        for name in STATUS_RUNS:
            _project, intent_id, worker = claims[name]
            register(api, runs[name], wrapper_body(project_id, intent_id, worker))
        alive = dict(claims)

        def keep(until: float) -> None:
            keep_alive(api, clock, list(alive.values()), until)

        def statuses() -> dict[str, tuple[Any, Any]]:
            return {name: apply_statuses(runs[name]) for name in STATUS_RUNS}

        keep(OPENS + 2)
        for name in STATUS_RUNS:
            if name == "continue":
                body = review_body(OPENS + 2, decision="continue")
            elif name == "refused":
                body = review_body(OPENS + 2)  # without the pin: refused reviewer_not_pinned in apply mode
            else:
                body = extend_review(mode, OPENS + 2)
            response = post_review(api, runs[name], body)
            assert response.status_code == 201, response.text
        keep(OPENS + 10)
        granted = [name for name in STATUS_RUNS if name not in ("refused", "continue")]
        if mode == "apply":
            assert (stored_review(runs["refused"])["refused_by"], len(granted)) == ("reviewer_not_pinned", 13)
        else:
            refused = {
                "mode": "apply",
                "applied": False,
                "apply_status": "refused",
                "refused_by": "limit_extended_runs",
            }
            mark_review(runs["refused"], OPENS + 10, refused)
        for name in granted:
            extension_granted(api, mode, runs[name], OPENS + 10)
        expected: dict[str, tuple[Any, Any]] = {name: ("granted", "granted") for name in granted}
        expected["refused"] = ("refused", "refused")
        expected["continue"] = (None, None)
        assert statuses() == expected

        # While the run is open: a sync of the version before leaves a grant granted, and a refused extend refused; the
        # sync that reports the granted version written makes it applied, in the stored detail and in the issue.
        keep(OPENS + 15)
        for name in STATUS_RUNS:
            sync_answer(sync(api, runs[name], 1))
        assert statuses() == expected
        for name in REPORTED:
            sync_answer(sync(api, runs[name], 2))
            expected[name] = ("applied", "applied")
        assert statuses() == expected
        assert review_issue(runs["synced"])["updated_at"] == at(OPENS + 15)

        # A run that the sweep ends, its claim lapsed: not delivered if the version was never reported written, applied
        # if it was. A run its worker's next attempt supersedes: not delivered.
        for name in ("lapsed", "lapsed_synced", "lapsed_reported"):
            del alive[name]
        keep(OPENS + 80)
        poll(api)
        assert [run_row(runs[name])["end_reason"] for name in ("lapsed", "lapsed_synced")] == ["claim_lost"] * 2
        expected.update(lapsed=("not_delivered", "not_delivered"), lapsed_synced=("applied", "applied"))
        assert run_row(runs["lapsed_reported"])["end_reason"] == "claim_lost"
        expected["lapsed_reported"] = ("not_delivered", "not_delivered")
        _project, intent_id, worker = claims["superseded"]
        register(api, "run-superseded-again", wrapper_body(project_id, intent_id, worker))
        assert run_row(runs["superseded"])["end_reason"] == "superseded"
        expected["superseded"] = ("not_delivered", "not_delivered")
        _project, intent_id, worker = claims["superseded_reported"]
        register(api, "run-superseded_reported-again", wrapper_body(project_id, intent_id, worker))
        assert run_row(runs["superseded_reported"])["end_reason"] == "superseded"
        expected["superseded_reported"] = ("not_delivered", "not_delivered")
        assert statuses() == expected

        # The exit reports, in time order, each with exited_seconds_ago 0, so its exit time is its receive time. The
        # earlier deadline, previous_deadline_at, is the budget's end: a run that timed out from 10 s before it to 30 s
        # after it ended there, so its wrapper never took the line (not delivered); one that timed out a slice later,
        # finished by itself or was cancelled took it.
        plus_30_detail = stored_review(runs["plus_30"])

        def exit_report(name: str, when: int, *, timed_out: bool, returncode: int, **fields: Any) -> None:
            keep(when)
            end(api, runs[name], timed_out=timed_out, returncode=returncode, exited_seconds_ago=0, **fields)
            alive.pop(name, None)

        exit_report("minus_11", BUDGET - 11, timed_out=True, returncode=124, cancelled=False, applied_version=2)
        exit_report("minus_10", BUDGET - 10, timed_out=True, returncode=124, cancelled=False, applied_version=2)
        exit_report("cancelled", BUDGET + 5, timed_out=False, returncode=-15, cancelled=True, applied_version=2)
        # The late exit report of a run the sweep ended corrects its last_alive_at to its exit time (Phase 2's /end):
        # timed out 5 s after its earlier deadline, so not delivered after all.
        exit_report("lapsed_synced", BUDGET + 5, timed_out=True, returncode=124, cancelled=False, applied_version=2)
        assert run_row(runs["lapsed_synced"])["last_alive_at"] == at(BUDGET + 5)
        exit_report("finished", BUDGET + 10, timed_out=False, returncode=0, cancelled=False, applied_version=2)
        exit_report("plus_30", BUDGET + 30, timed_out=True, returncode=124, cancelled=False, applied_version=2)
        exit_report("plus_31", BUDGET + 31, timed_out=True, returncode=124, cancelled=False, applied_version=2)
        exit_report("refused", BUDGET + 40, timed_out=True, returncode=124, cancelled=False, applied_version=1)
        exit_report("continue", BUDGET + 40, timed_out=True, returncode=124, cancelled=False, applied_version=1)
        exit_report("lower", BUDGET + 100, timed_out=False, returncode=0, cancelled=False, applied_version=1)

        # The late exit report of a run that the sweep or a supersede ended before its dispatcher could report the
        # granted version written (its syncs failed) still raises applied_version (spec 7.5), and with it the status
        # moves from not_delivered to applied, in the stored detail and in the issue: the run did not end at its earlier
        # deadline. Here one finished by itself 100 s after that deadline, and one timed out a slice later.
        def late_exit_report(name: str, when: int, *, timed_out: bool, returncode: int) -> None:
            assert (run_row(runs[name])["applied_version"], apply_statuses(runs[name])) == (1, ("not_delivered",) * 2)
            exit_report(name, when, timed_out=timed_out, returncode=returncode, cancelled=False, applied_version=2)
            assert (run_row(runs[name])["applied_version"], apply_statuses(runs[name])) == (2, ("applied",) * 2)

        late_exit_report("superseded_reported", BUDGET + 100, timed_out=False, returncode=0)
        assert apply_statuses(runs["synced"]) == ("applied", "applied")
        exit_report("synced", EXTENDED + 6, timed_out=True, returncode=124, cancelled=False, applied_version=2)
        late_exit_report("lapsed_reported", EXTENDED + 6, timed_out=True, returncode=124)
        final = {name: (status, status) for name, status in FINAL_STATUS.items()}
        assert statuses() == final
        # Only the status changes in the stored detail.
        assert stored_review(runs["plus_30"]) == {**plus_30_detail, "apply_status": "not_delivered"}

        # The outcome /end changes none of them.
        for name in STATUS_RUNS:
            outcome_end(api, runs[name], "success")
        assert statuses() == final


# --------------------------------------------------------------------------- P3S18: /end's fields (spec 7.5, 8.3)


# P3S18
@pytest.mark.parametrize("mode", MODES)
def test_end_fields(mode: str, tmp_path: Path, clock: Clock, caplog: pytest.LogCaptureFixture) -> None:
    capture_repair_logs(caplog)
    with phase3_server(tmp_path, mode) as api:
        # run-0001 is on the forward path; the others on the wrapper path, run-0004 extended.
        project_id = create_project(api, intents=6)
        claims = claims_of(project_id, 6)
        heartbeats(api, claims)
        for number, (_project, intent_id, worker) in enumerate(claims, start=1):
            forward = number == 1
            body = run_body(project_id, intent_id, worker) if forward else wrapper_body(project_id, intent_id, worker)
            register(api, f"run-{number:04d}", body)
        keep_alive(api, clock, claims, OPENS + 2)
        response = post_review(api, "run-0004", extend_review(mode, OPENS + 2))
        assert response.status_code == 201, response.text
        keep_alive(api, clock, claims, OPENS + 10)
        extension_granted(api, mode, "run-0004", OPENS + 10)
        now = OPENS + 20
        keep_alive(api, clock, claims, now)

        def overruns() -> list[dict[str, Any]]:
            return table("intent_issues", "WHERE kind = 'repair_overrun'")

        # Phase 2's fields as before: a forward-path run's exit report is stored as Phase 2 stores it, byte for byte,
        # and its row keeps the four columns as registered.
        caplog.clear()
        exit_end(api, "run-0001", exited_seconds_ago=0.6)
        row = run_row("run-0001")
        assert row["outcome_json"] == '{"timed_out": false, "cancelled": false, "returncode": 0}'
        assert (row["end_reason"], row["ended_at"], row["last_alive_at"]) == ("dispatcher", at(now), at(now - 1))
        assert [row[name] for name in PHASE3_COLUMNS] == [None, None, 1, SLICE]
        assert repair_lines(caplog) == [
            f"repair run ended run=run-0001 project={project_id} intent=i001 reason=dispatcher outcome=None"
        ]

        # A wrapper-path run that overran: applied_version and deadline_overrun stored beside Phase 2's three fields,
        # and one repair_overrun issue for the run, with its deadline, start, budget, slices and applied version
        # (spec 8.3), logged once committed.
        caplog.clear()
        overran = {"timed_out": True, "cancelled": False, "returncode": 124, "exited_seconds_ago": 0}
        end(api, "run-0002", **overran, applied_version=1, deadline_overrun=True)
        assert run_row("run-0002")["outcome_json"] == (
            '{"timed_out": true, "cancelled": false, "returncode": 124, "applied_version": 1, "deadline_overrun": true}'
        )
        overrun = {
            "deadline_at": at(BUDGET),
            "run_started_at": at(0),
            "budget_seconds": BUDGET,
            "slices_used": 0,
            "applied_version": 1,
        }
        assert [
            (issue["project_id"], issue["intent_id"], issue["run_id"], json.loads(issue["detail_json"]))
            for issue in overruns()
        ] == [(project_id, "i002", "run-0002", overrun)]
        assert (overruns()[0]["created_at"], overruns()[0]["updated_at"]) == (at(now), at(now))
        assert repair_lines(caplog) == [
            f"repair run ended run=run-0002 project={project_id} intent=i002 reason=dispatcher outcome=None",
            "repair run overrun recorded run=run-0002",
        ]
        # Once per run: a retried exit report, and the outcome /end, add none.
        keep_alive(api, clock, claims, now + 5)
        end(api, "run-0002", **overran, applied_version=1, deadline_overrun=True)
        assert outcome_end(api, "run-0002", "success")["outcome"] == "success"
        assert len(overruns()) == 1
        assert repair_lines(caplog, "repair run overrun") == ["repair run overrun recorded run=run-0002"]
        # The issue reaches the intent's issues as every kind does, and validates against IntentIssue.
        project = api.get(f"/projects/{project_id}").json()
        intent = next(item for item in project["intents"] if item["id"] == "i002")
        issue = next(item for item in intent["issues"] if item["kind"] == "repair_overrun")
        assert (issue["run_id"], issue["detail"]) == ("run-0002", overrun)
        assert IntentIssue.model_validate(issue).model_dump() == issue

        # An extended run's exit report: applied_version takes the higher reported version, deadline_overrun false is
        # stored and records no issue, and the apply status follows (finished by itself: applied).
        end(api, "run-0004", timed_out=False, cancelled=False, returncode=0, exited_seconds_ago=0, applied_version=2)
        end(api, "run-0004", timed_out=False, cancelled=False, returncode=0, deadline_overrun=False)
        row = run_row("run-0004")
        assert (row["applied_version"], row["version"], row["updated_at"]) == (2, 2, at(now + 5))
        assert json.loads(row["outcome_json"]) == {
            "timed_out": False,
            "cancelled": False,
            "returncode": 0,
            "applied_version": 2,
        }
        assert apply_statuses("run-0004") == ("applied", "applied")
        end(api, "run-0003", timed_out=False, cancelled=False, returncode=0, applied_version=1, deadline_overrun=False)
        assert json.loads(run_row("run-0003")["outcome_json"])["deadline_overrun"] is False
        assert [issue["run_id"] for issue in overruns()] == ["run-0002"]

        # A version above the run's is ignored, never refused, which would lose the end: the run ends, its
        # applied_version stays, and the exit report keeps what the dispatcher sent.
        response = api.post(
            "/repair/runs/run-0005/end",
            json={**overran, "applied_version": 5},
            headers=DISPATCHER,
        )
        assert response.status_code == 200, response.text
        row = run_row("run-0005")
        assert (row["ended_at"], row["applied_version"], row["version"]) == (at(now + 5), 1, 1)
        assert json.loads(row["outcome_json"])["applied_version"] == 5

        # Values the model refuses: FastAPI's 422, never a 500, also for an array or an object nested as deep as
        # json.loads reads, which is not echoed; nothing is written.
        stored = (table("repair_runs"), table("intent_issues"))
        refused_values = [
            ("applied_version", 0),
            ("applied_version", -1),
            ("applied_version", 1.5),
            ("applied_version", "two"),
            ("applied_version", [2]),
            ("deadline_overrun", "maybe"),
            ("deadline_overrun", [True]),
            ("deadline_overrun", {"overran": True}),
        ]
        for field, value in refused_values:
            response = api.post("/repair/runs/run-0006/end", json={**overran, field: value}, headers=DISPATCHER)
            assert validation_locs(response) == [["body", field]], (field, value)
        type_errors = {
            "applied_version": {"type": "int_type", "msg": "Input should be a valid integer"},
            "deadline_overrun": {"type": "bool_type", "msg": "Input should be a valid boolean"},
        }
        for field, error in type_errors.items():
            for depth, literal in deep_literals():
                text = json.dumps({**overran, field: "__deep__"}).replace('"__deep__"', literal)
                response = raw_post(api, "/repair/runs/run-0006/end", text)
                assert response.status_code == 422, (field, depth)
                assert response.json() == {"detail": [{**error, "loc": ["body", field]}]}, (field, depth)
        assert (table("repair_runs"), table("intent_issues")) == stored

        # Only on an exit report (spec 7.5): an /end without one, which ends the run as in Phase 2, stores neither
        # field and records no overrun.
        end(api, "run-0006", outcome="success", applied_version=1, deadline_overrun=True)
        row = run_row("run-0006")
        assert (row["end_reason"], row["outcome"], row["outcome_json"]) == ("dispatcher", "success", None)
        assert [issue["run_id"] for issue in overruns()] == ["run-0002"]


# --------------------------------------------------------------------------- P3S25: the token before the body


class Monotonic:
    """repair_auth's clock for the failure line's rate limit, moved by the test."""

    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


# P3S25
def test_new_routes_check_their_token_before_the_body(
    tmp_path: Path, clock: Clock, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    capture_repair_logs(caplog)
    monotonic = Monotonic()
    monkeypatch.setattr(repair_auth, "_monotonic", monotonic)
    # ENDPOINTS holds every role-gated name, which each route declares as its check (spec 7, 7.10); the Negative
    # Audit adds two.
    names = {
        "runs.list",
        "runs.get",
        "runs.review",
        "runs.register",
        "runs.end",
        "runs.sync",
        "runs.seal",
        "negative_audit.candidates",
        "negative_audit.result",
    }
    assert names == repair_auth.ENDPOINTS
    declared = {
        route.path: [repair_auth.requirement_of(depends.dependency) for depends in route.dependencies]
        for route in repair_router.router.routes
        if isinstance(route, APIRoute) and route.path.endswith(("/sync", "/seal"))
    }
    assert declared == {
        "/repair/runs/{run_id}/sync": [("dispatcher", "runs.sync")],
        "/repair/runs/{run_id}/seal": [("dispatcher", "runs.seal")],
    }
    with phase3_server(tmp_path, "apply") as api:
        project_id = create_project(api, intents=1)
        heartbeats(api, claims_of(project_id, 1))
        register(api, "run-0001", wrapper_body(project_id, "i001", "w1"))
        stored = table("repair_runs")
        for path, name in (("sync", "runs.sync"), ("seal", "runs.seal")):
            url = f"/repair/runs/run-0001/{path}"
            monotonic.now += 61
            caplog.clear()
            # A body that is not JSON, with no token, the agent's, a wrong one or one cut short: the coded 401, never
            # FastAPI's 422, and the failure line that names the endpoint, once in 60 s. So for a whole body that is not
            # a JSON object (an array nested deeper than Python's recursion limit, bytes that are not UTF-8 sent as
            # text or with no content type, JSON sent as text), which is never read.
            for headers in (
                {},
                AGENT,
                {repair_auth.AUTH_HEADER: "w" * 40},
                {repair_auth.AUTH_HEADER: DISPATCHER_TOKEN[:-1]},
            ):
                for content in NOT_JSON:
                    response = api.post(url, content=content, headers={**headers, "Content-Type": "application/json"})
                    detail = coded(response, 401, "unauthorized")
                    assert set(detail) == {"code", "message"}, (url, content)
                for content, content_type in ODD_BODIES:
                    detail = coded(post_body(api, url, content, content_type, headers), 401, "unauthorized")
                    assert set(detail) == {"code", "message"}, (url, content[:8], content_type)
            assert records(caplog, AUTH_LOGGER) == [
                (logging.WARNING, f"repair auth failed role=dispatcher endpoint={name}")
            ]
            # With the token the body is read: FastAPI's own 422 for a body that is not JSON, and for a whole body that
            # is not a JSON object, without its input (spec 12.3), never a 500.
            for content in NOT_JSON:
                response = api.post(url, content=content, headers={**DISPATCHER, "Content-Type": "application/json"})
                assert response.status_code == 422, response.text
                assert response.json()["detail"][0]["type"] == "json_invalid", response.text
            for content, content_type in ODD_BODIES:
                response = post_body(api, url, content, content_type)
                assert (response.status_code, response.json()) == (422, {"detail": [NOT_AN_OBJECT]}), content_type
        assert table("repair_runs") == stored

        # Fail closed: with no dispatcher token configured, 503 token_not_configured, the token included, whatever the
        # body.
        repair_auth.configure_tokens(AGENT_TOKEN, None)
        for path in ("sync", "seal"):
            for headers in ({}, DISPATCHER, AGENT):
                for content in NOT_JSON:
                    response = api.post(
                        f"/repair/runs/run-0001/{path}",
                        content=content,
                        headers={**headers, "Content-Type": "application/json"},
                    )
                    coded(response, 503, "token_not_configured")
                for content, content_type in ODD_BODIES:
                    response = post_body(api, f"/repair/runs/run-0001/{path}", content, content_type, headers)
                    coded(response, 503, "token_not_configured")
        assert table("repair_runs") == stored


# --------------------------------------------------------------------------- P3S26: the response models

# GET /repair/settings' keys in spec 7.6's order: Phase 2's ten, then Phase 3's four, then the Negative Audit mode.
SETTINGS_KEYS = [
    "shadow",
    "slice_seconds",
    "max_extensions_per_run",
    "max_extended_runs",
    "max_detached_per_project",
    "max_detached_total",
    "max_detached_seconds",
    "review",
    "roles_configured",
    "agent_last_seen_at",
    "max_extensions_per_intent",
    "apply_requested",
    "apply_blocked_by",
    "owner_code",
    "negative_audit",
]
REVIEW_ANSWER_KEYS = {"created", "mode", "applied", "review", "issue"}
REVIEW_RECORD_KEYS = {"run_id", "window", "review_id", "source", "decision", "issue_id", "created_at"}
ISSUE_KEYS = {"id", "kind", "run_id", "detail", "created_at", "updated_at"}


def model_answer(model: Any, answer: dict[str, Any]) -> dict[str, Any]:
    """`answer`, after checking that it validates against `model` and that the model dumps it back as it is."""
    assert model.model_validate(answer).model_dump(by_alias=True) == answer, model
    return answer


# P3S26
@pytest.mark.parametrize("mode", MODES)
def test_response_models_carry_every_key(mode: str, tmp_path: Path, clock: Clock) -> None:
    with phase3_server(tmp_path, mode) as api:
        # The settings: Phase 2's ten keys in their order, then Phase 3's four (spec 7.6).
        settings = model_answer(RepairSettingsView, api.get("/repair/settings").json())
        assert list(settings) == SETTINGS_KEYS

        # Register answers. run-0001 to run-0003 take the reviews below, run-0004 is extended, run-0005 is on the
        # forward path.
        project_id = create_project(api, intents=5)
        claims = claims_of(project_id, 5)
        heartbeats(api, claims)
        for number, (_project, intent_id, worker) in enumerate(claims, start=1):
            forward = number == 5
            body = run_body(project_id, intent_id, worker) if forward else wrapper_body(project_id, intent_id, worker)
            response = put_run(api, f"run-{number:04d}", body)
            assert response.status_code == 201, response.text
            answer = model_answer(RunRegisterResponse, response.json())
            assert set(answer["run"]) == RUN_VIEW_KEYS and set(answer["run"]["window"]) == WINDOW_KEYS

        # Review answers in this mode, the reviews as the agent sends them with the pin (an extend, a continue and a
        # detach), each recorded (201) and replayed (200).
        keep_alive(api, clock, claims, OPENS + 2)
        for run_id, decision in (("run-0001", "extend"), ("run-0002", "continue"), ("run-0003", "detach")):
            body = review_body(
                OPENS + 2, decision=decision, review_id=f"rv-{decision}-0123456789", reviewer_pinned=True
            )
            for status in (201, 200):
                response = post_review(api, run_id, body)
                assert response.status_code == status, response.text
                answer = model_answer(ReviewResponse, response.json())
                assert set(answer) == REVIEW_ANSWER_KEYS and set(answer["review"]) == REVIEW_RECORD_KEYS
                assert answer["issue"] is not None and set(answer["issue"]) == ISSUE_KEYS
        response = post_review(api, "run-0004", extend_review(mode, OPENS + 2, review_id="rv-extended-0123456789"))
        assert response.status_code == 201, response.text
        keep_alive(api, clock, claims, OPENS + 10)
        extension_granted(api, mode, "run-0004", OPENS + 10)

        # Sync and seal answers, and the sync fields of a seal's 409 stale_version.
        for run_id, version in (("run-0004", 1), ("run-0004", 2), ("run-0005", 1)):
            sync_answer(sync(api, run_id, version))
        detail = coded(seal(api, "run-0004", 1), 409, "stale_version")
        fields = {key: value for key, value in detail.items() if key not in ("code", "message")}
        assert list(fields) == SYNC_KEYS
        model_answer(SyncResponse, fields)
        keep_alive(api, clock, claims, ACCEPT_UNTIL)
        sync_answer(seal(api, "run-0002", run_row("run-0002")["version"]))

        # Run views: the listing, a run's detail (sealed, extended, on the forward path), and /end's answers.
        listed = model_answer(RunListResponse, poll(api, include_ended=True))
        assert all(set(run) == RUN_VIEW_KEYS and set(run["window"]) == WINDOW_KEYS for run in listed["runs"])
        for number in range(1, 6):
            detail = model_answer(RunDetailView, get_run(api, f"run-{number:04d}"))
            assert set(detail) == RUN_VIEW_KEYS
        assert get_run(api, "run-0002")["state"] == "sealed"
        response = api.post(
            "/repair/runs/run-0004/end",
            json={
                "timed_out": True,
                "cancelled": False,
                "returncode": 124,
                "applied_version": 2,
                "deadline_overrun": True,
            },
            headers=DISPATCHER,
        )
        assert response.status_code == 200, response.text
        assert set(model_answer(RunEndResponse, response.json())["run"]) == RUN_VIEW_KEYS


# --------------------------------------------------------------------------- the apply step (spec 7.2): P3S8-P3S13

# The grant's UPDATE (spec 7.2): the one statement that moves a run's deadline.
GRANT_UPDATE = re.compile(r"\s*UPDATE\s+repair_runs\s+SET\s+deadline_at\b")
# The keys of a review's texts, which only the owner reads once an owner code is configured (spec 8.1).
OWNER_ONLY_KEYS = ("reason", "evidence", "next_step", "display_truncated", "fallback", "model")
# review_body's texts as a stored review holds them, and as Phase 2's issue shows them.
STORED_TEXTS = {
    "reason": "The squashfs extraction is advancing steadily and the next step depends on its result.",
    "evidence": ["E14 t+21:10 second partition found", "E16 t+22:10 extraction reports 70%"],
    "next_step": "List /etc once the extraction finishes",
    "fallback": None,
    "model": "test-model",
}
SHOWN_TEXTS = {**STORED_TEXTS, "display_truncated": False}


def configure_apply(slice_seconds: int = SLICE, **limits: int) -> None:
    """Apply mode with the owner code, this slice and these limits, as a start with them sets them (called again, as a
    restart with other values would).
    """
    repair_auth.configure_tokens(AGENT_TOKEN, DISPATCHER_TOKEN)
    repair_settings.configure(apply=True, slice_seconds=slice_seconds, owner_code_hash=OWNER_HASH_LINE, **limits)
    assert repair_settings.current().apply_mode


def pinned_review(digest_elapsed_seconds: float, **changes: Any) -> dict[str, Any]:
    """A review as the agent sends it with its reviewer pin in force and its reviewer over TLS (spec 10.1)."""
    return review_body(digest_elapsed_seconds, **{"reviewer_pinned": True, **changes})


def recorded(client: TestClient, run_id: str, body: dict[str, Any], status: int = 201) -> dict[str, Any]:
    """A review post's answer, after checking its status and that it validates against ReviewResponse."""
    response = post_review(client, run_id, body)
    assert response.status_code == status, response.text
    answer = response.json()
    assert ReviewResponse.model_validate(answer).model_dump() == answer
    return answer


def refused_by(answer: dict[str, Any]) -> str:
    """What refused an extend or a detach in apply mode, in the answer and its issue (spec 7.2, 6.4)."""
    detail = answer["issue"]["detail"]
    assert (answer["mode"], answer["applied"], detail["mode"], detail["applied"]) == ("apply", False, "apply", False)
    assert detail["apply_status"] == "refused", detail
    return detail["refused_by"]


def review_timing(elapsed: float, *, start: int = 0) -> dict[str, Any]:
    """The timing keys of a window-1 review of a run started `start` s after START with BUDGET, reviewed `elapsed` s
    after its start (spec 8.1).
    """
    return {
        "window": 1,
        "run_started_at": at(start),
        "elapsed_seconds": elapsed,
        "budget_seconds": BUDGET,
        "window_seconds": BUDGET,
        "deadline_at": at(start + BUDGET),
        "slices_used": 0,
    }


def granted_marks(*, start: int = 0, slice_seconds: int = SLICE) -> dict[str, Any]:
    """What a grant writes into the stored review and its issue, for a run started `start` s after START with BUDGET:
    the apply status, the version it made, the deadline before it, and the run's new deadline and slices (spec 6.4).
    """
    return {
        "apply_status": "granted",
        "granted_version": 2,
        "previous_deadline_at": at(start + BUDGET),
        "deadline_at": at(start + BUDGET + slice_seconds),
        "slices_used": 1,
    }


def run_state(run_id: str) -> tuple[Any, ...]:
    """What an extension changes on a run's row, and what it must leave: its deadline, version, slices and state."""
    row = run_row(run_id)
    return row["deadline_at"], row["version"], row["slices_used"], row["state"], row["ended_at"]


def recorded_line(run_id: str, project_id: str, intent_id: str, decision: str, applied: str) -> str:
    """The review line of apply mode (spec 7.2, 13)."""
    return (
        f"repair review recorded run={run_id} project={project_id} intent={intent_id} window=1 decision={decision}"
        f" fallback=None mode=apply applied={applied}"
    )


@contextlib.contextmanager
def failing_after_the_grant(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[str]]:
    """An exception injected after the grant's UPDATE: every connection opened in the block raises on the first
    statement it is given after one that moved a run's deadline, so the review's transaction fails right after its
    UPDATE ran. The statements that moved a deadline are listed.
    """
    connect = sqlite3.connect
    granted: list[str] = []

    class Connection(sqlite3.Connection):
        def execute(self, sql: str, *args: Any) -> sqlite3.Cursor:
            if granted:
                raise sqlite3.OperationalError("injected after the grant's UPDATE")
            cursor = super().execute(sql, *args)
            if GRANT_UPDATE.match(sql):
                granted.append(sql)
            return cursor

    def failing_connect(*args: Any, **kwargs: Any) -> sqlite3.Connection:
        return connect(*args, factory=Connection, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(sqlite3, "connect", failing_connect)
        yield granted


def _granted(api: TestClient, project_id: str, caplog: pytest.LogCaptureFixture) -> None:
    caplog.clear()
    answer = recorded(api, "run-0001", pinned_review(OPENS + 2))
    # The run's deadline one slice later, its version and slices_used one higher, in the review's transaction.
    row = run_row("run-0001")
    assert run_state("run-0001") == (at(BUDGET + SLICE), 2, 1, "running", None)
    assert (row["updated_at"], row["applied_version"], row["slice_seconds"], row["started_at"]) == (
        at(OPENS + 2),
        1,
        SLICE,
        at(0),
    )
    # The answer: apply mode, applied; its issue granted, with the deadline before it, and, with the owner code
    # configured, the decision and its timing only (spec 8.1).
    marks = granted_marks()
    assert (answer["created"], answer["mode"], answer["applied"]) == (True, "apply", True)
    issue = answer["issue"]
    assert issue["detail"] == {
        "decision": "extend",
        "mode": "apply",
        "applied": True,
        **review_timing(OPENS + 2),
        "slice_seconds": SLICE,
        **marks,
        "texts_hidden": True,
    }
    assert issue == {**issue, "kind": "repair_review", "run_id": "run-0001", "created_at": at(OPENS + 2)}
    # The stored review holds the same result, beside the full texts.
    assert stored_review("run-0001") == {
        "decision": "extend",
        "mode": "apply",
        "applied": True,
        **review_timing(OPENS + 2),
        **STORED_TEXTS,
        "expected_version": 1,
        "digest_elapsed_seconds": OPENS + 2,
        "transcript_cut_seconds": OPENS + 2 - 12,
        "slice_seconds": SLICE,
        **marks,
    }
    assert repair_lines(caplog) == [
        recorded_line("run-0001", project_id, "i001", "extend", "true"),
        f"repair extension granted run=run-0001 version=2 deadline_at={at(BUDGET + SLICE)}",
    ]
    assert {level for level, _message in records(caplog, "cairn.server.repair")} == {logging.INFO}
    # Window 2 is the slice, never reviewable; the run's view carries the new deadline and version.
    detail = run_detail(api, "run-0001")
    assert (detail["deadline_at"], detail["version"], detail["slices_used"]) == (at(BUDGET + SLICE), 2, 1)
    assert detail["window"] == window_of(BUDGET, SLICE, 10, number=2, reviewable=False, status="not_reviewable")
    # A replay answers the stored result, and changes nothing.
    stored = table("repair_runs")
    assert recorded(api, "run-0001", pinned_review(OPENS + 2), status=200) == {**answer, "created": False}
    assert table("repair_runs") == stored


def _rolled_back(
    api: TestClient, project_id: str, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = (table("repair_runs"), table("repair_reviews"), table("intent_issues"))
    caplog.clear()
    with failing_after_the_grant(monkeypatch) as granted, pytest.raises(sqlite3.OperationalError, match="injected"):
        post_review(api, "run-0001", pinned_review(OPENS + 2))
    # The UPDATE ran, then the transaction failed: neither the review, nor its issue, nor the extension is left, and
    # no line names them.
    assert len(granted) == 1, granted
    assert (table("repair_runs"), table("repair_reviews"), table("intent_issues")) == before
    assert run_state("run-0001") == (at(BUDGET), 1, 0, "running", None)
    assert repair_lines(caplog, "repair review") == [] and repair_lines(caplog, "repair extension") == []
    # So the same review is then recorded and granted, as if the failed one had never come.
    answer = recorded(api, "run-0001", pinned_review(OPENS + 2))
    assert (answer["applied"], run_state("run-0001")) == (True, (at(BUDGET + SLICE), 2, 1, "running", None))
    assert repair_lines(caplog) == [
        recorded_line("run-0001", project_id, "i001", "extend", "true"),
        f"repair extension granted run=run-0001 version=2 deadline_at={at(BUDGET + SLICE)}",
    ]


def _slice_changed(api: TestClient, mode: str, configured: int) -> None:
    # The run registered at 900 s with a ceiling of budget + 930 s; the server now runs with another slice, as after
    # a restart. A grant adds the run's own slice, which rule 7 checks, and the review names it (spec 7.2, 8.1).
    configure_settings(mode, configured)
    assert poll(api)["slice_seconds"] == configured
    assert run_row("run-0001")["slice_seconds"] == SLICE
    if mode == "apply":
        answer = recorded(api, "run-0001", pinned_review(OPENS + 2))
        assert (answer["applied"], answer["issue"]["detail"]["apply_status"]) == (True, "granted")
        assert run_state("run-0001") == (at(BUDGET + SLICE), 2, 1, "running", None)
        assert run_detail(api, "run-0001")["window"] == window_of(
            BUDGET, SLICE, 10, number=2, reviewable=False, status="not_reviewable"
        )
        assert answer["issue"]["detail"] == {
            "decision": "extend",
            "mode": "apply",
            "applied": True,
            **review_timing(OPENS + 2),
            "slice_seconds": SLICE,
            **granted_marks(),
            "texts_hidden": True,
        }
        assert stored_review("run-0001")["slice_seconds"] == SLICE
    else:
        # Shadow mode applies nothing; the extend's issue names the run's slice too, with Phase 2's keys.
        answer = recorded(api, "run-0001", review_body(OPENS + 2))
        assert (answer["mode"], answer["applied"]) == ("shadow", False)
        assert answer["issue"]["detail"] == {
            "decision": "extend",
            "mode": "shadow",
            "applied": False,
            **review_timing(OPENS + 2),
            **SHOWN_TEXTS,
            "slice_seconds": SLICE,
        }
        assert stored_review("run-0001")["slice_seconds"] == SLICE
        assert run_state("run-0001") == (at(BUDGET), 1, 0, "running", None)


# P3S8
@pytest.mark.parametrize("case", ["granted", "rolled_back", "apply_1200", "apply_600", "shadow_1200", "shadow_600"])
def test_an_extend_is_applied_in_the_review_transaction(
    case: str, tmp_path: Path, clock: Clock, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    capture_repair_logs(caplog)
    mode = "shadow" if case.startswith("shadow") else "apply"
    with phase3_server(tmp_path, mode) as api:
        project_id = create_project(api, intents=1)
        claims = claims_of(project_id, 1)
        heartbeats(api, claims)
        register(api, "run-0001", wrapper_body(project_id, "i001", "w1"))
        assert run_row("run-0001")["ceiling_seconds"] == BUDGET + SLICE + CEILING_MARGIN_SECONDS
        keep_alive(api, clock, claims, OPENS + 2)
        if case == "granted":
            _granted(api, project_id, caplog)
        elif case == "rolled_back":
            _rolled_back(api, project_id, caplog, monkeypatch)
        else:
            _slice_changed(api, mode, int(case.split("_")[1]))


# P3S9
def test_refused_extends_are_recorded(tmp_path: Path, clock: Clock, caplog: pytest.LogCaptureFixture) -> None:
    capture_repair_logs(caplog)
    pinned = {"reviewer_pinned": True}
    # (run, its ceiling (None: the forward path), the review's changes, the limits in force, what refuses it), in spec
    # 7.2's order. Each run fails its rule and, where it can, every rule after it, so the first one is what refuses it.
    # A ceiling at the budget leaves no room for a slice (rule 7).
    cases: list[tuple[str, int | None, dict[str, Any], dict[str, int], str | None]] = [
        ("run-detach", None, {"decision": "detach"}, {}, "detach_not_enabled"),
        ("run-unpinned", None, {}, {}, "reviewer_not_pinned"),
        ("run-pin-false", CEILING, {"reviewer_pinned": False}, {}, "reviewer_not_pinned"),
        ("run-pin-null", CEILING, {"reviewer_pinned": None}, {}, "reviewer_not_pinned"),
        ("run-forward", None, pinned, {}, "not_on_wrapper_path"),
        (
            "run-per-run",
            BUDGET,
            pinned,
            {"max_extensions_per_run": 0, "max_extensions_per_intent": 0, "max_extended_runs": 0},
            "limit_per_run",
        ),
        (
            "run-per-intent",
            BUDGET,
            pinned,
            {"max_extensions_per_intent": 0, "max_extended_runs": 0},
            "limit_per_intent",
        ),
        ("run-extended-runs", BUDGET, pinned, {"max_extended_runs": 0}, "limit_extended_runs"),
        ("run-ceiling", BUDGET + SLICE - 1, pinned, {}, "limit_ceiling"),
        # The rule's edge: a deadline one slice later exactly at the ceiling is granted.
        ("run-at-ceiling", BUDGET + SLICE, pinned, {}, None),
        ("run-continue", CEILING, {"decision": "continue", **pinned}, {}, None),
    ]
    with phase3_server(tmp_path, "apply") as api:
        project_id = create_project(api, intents=len(cases) + 1)
        claims = claims_of(project_id, len(cases) + 1)
        heartbeats(api, claims)
        for (run_id, ceiling, *_rest), (_project, intent_id, worker) in zip(cases, claims, strict=False):
            changes = {} if ceiling is None else {"ceiling_seconds": ceiling, "seal_margin_seconds": 10}
            register(api, run_id, run_body(project_id, intent_id, worker, **changes))
        register(api, "run-guard", wrapper_body(project_id, claims[-1][1], claims[-1][2]))
        keep_alive(api, clock, claims, OPENS + 2)

        for number, (run_id, _ceiling, changes, limits, refusal) in enumerate(cases, start=1):
            configure_apply(**limits)
            before = run_state(run_id)
            caplog.clear()
            answer = recorded(api, run_id, review_body(OPENS + 2, **changes))
            decision = answer["review"]["decision"]
            detail = answer["issue"]["detail"]
            stored = stored_review(run_id)
            intent_id = f"i{number:03d}"
            if refusal is not None:
                # Recorded, applied false, with what refused it; the run is as it was.
                assert refused_by(answer) == refusal, run_id
                assert (stored["mode"], stored["applied"], stored["apply_status"], stored["refused_by"]) == (
                    "apply",
                    False,
                    "refused",
                    refusal,
                )
                assert run_state(run_id) == before, run_id
                assert repair_lines(caplog) == [
                    recorded_line(run_id, project_id, intent_id, decision, "false"),
                    f"repair extension refused run={run_id} reason={refusal}",
                ]
                assert detail == {
                    "decision": decision,
                    "mode": "apply",
                    "applied": False,
                    **review_timing(OPENS + 2),
                    **({"slice_seconds": SLICE} if decision == "extend" else {}),
                    "apply_status": "refused",
                    "refused_by": refusal,
                    "texts_hidden": True,
                }
            elif decision == "continue":
                # A continue applies nothing: apply mode, applied false, no apply status, no extension line.
                assert (answer["mode"], answer["applied"], detail["mode"], detail["applied"]) == (
                    "apply",
                    False,
                    "apply",
                    False,
                )
                assert "apply_status" not in detail and "apply_status" not in stored
                assert run_state(run_id) == before
                assert repair_lines(caplog) == [recorded_line(run_id, project_id, intent_id, decision, "false")]
            else:
                assert (answer["applied"], detail["apply_status"]) == (True, "granted")
                assert run_state(run_id) == (at(BUDGET + SLICE), 2, 1, "running", None)
                assert repair_lines(caplog) == [
                    recorded_line(run_id, project_id, intent_id, decision, "true"),
                    f"repair extension granted run={run_id} version=2 deadline_at={at(BUDGET + SLICE)}",
                ]
        # Only the run at its ceiling was extended.
        assert [run_id for run_id, *_rest in cases if run_row(run_id)["slices_used"]] == ["run-at-ceiling"]

        # The guard of the grant's UPDATE: a run whose version changed after it was read is refused "changed", and
        # nothing moves. BEGIN IMMEDIATE makes it unreachable through a post; here the version moves in between.
        configure_apply()
        with repair.immediate_transaction() as conn:
            run = repair.find_run(conn, "run-guard")
            assert run is not None
            conn.execute("UPDATE repair_runs SET version = version + 1 WHERE run_id = 'run-guard'")
            result = repair.apply_step(conn, run, ReviewRequest.model_validate(pinned_review(OPENS + 2)), clock.now)
        assert result == repair.ApplyResult("apply", marks=(("apply_status", "refused"), ("refused_by", "changed")))
        assert run_state("run-guard") == (at(BUDGET), 2, 0, "running", None)


# P3S10
@pytest.mark.parametrize("mode", MODES)
def test_expected_version_required_only_in_apply_mode(
    mode: str, tmp_path: Path, clock: Clock, caplog: pytest.LogCaptureFixture
) -> None:
    capture_repair_logs(caplog)
    with phase3_server(tmp_path, mode) as api:
        project_id = create_project(api, intents=5)
        claims = claims_of(project_id, 5)
        heartbeats(api, claims)
        for number, (_project, intent_id, worker) in enumerate(claims, start=1):
            register(api, f"run-{number:04d}", wrapper_body(project_id, intent_id, worker))
        exit_end(api, "run-0005", exited_seconds_ago=0)
        keep_alive(api, clock, claims[:4], OPENS + 2)
        null = pinned_review(OPENS + 2, expected_version=None)
        absent = {key: value for key, value in pinned_review(OPENS + 2).items() if key != "expected_version"}
        bodies = {
            "run-0001": absent,
            "run-0002": {**null, "decision": "detach"},
            "run-0003": {**absent, "decision": "continue"},
            "run-0004": null,
        }
        # In either mode, a reviewer_pinned that is not a boolean fails the model: FastAPI's 422, never a 500, also for
        # an array or an object nested as deep as json.loads reads, which is not echoed (spec 12.3); nothing is written.
        stored = (table("repair_runs"), table("repair_reviews"), table("intent_issues"))
        not_a_boolean = {
            "type": "bool_type",
            "loc": ["body", "reviewer_pinned"],
            "msg": "Input should be a valid boolean",
        }
        for depth, literal in deep_literals():
            text = json.dumps({**pinned_review(OPENS + 2), "reviewer_pinned": "__deep__"}).replace(
                '"__deep__"', literal
            )
            response = api.post(
                "/repair/runs/run-0004/reviews", content=text, headers={**AGENT, "Content-Type": "application/json"}
            )
            assert (response.status_code, response.json()) == (422, {"detail": [not_a_boolean]}), depth
        for value in ("maybe", 2, [True], {"pinned": True}):
            response = post_review(api, "run-0004", pinned_review(OPENS + 2, reviewer_pinned=value))
            assert validation_locs(response) == [["body", "reviewer_pinned"]], value
        assert (table("repair_runs"), table("repair_reviews"), table("intent_issues")) == stored
        if mode == "shadow":
            # Phase 2's optional field: every one is recorded, in shadow mode.
            for run_id, body in bodies.items():
                answer = recorded(api, run_id, body)
                assert (answer["mode"], answer["applied"]) == ("shadow", False)
            return

        # Apply mode: an extend or a detach without the version it decides on is the coded 422 (check 2a), with nothing
        # written and no refusal line (only a 409 has one); a continue needs none.
        caplog.clear()
        stored = (table("repair_runs"), table("repair_reviews"), table("intent_issues"))
        for run_id in ("run-0001", "run-0002", "run-0004"):
            detail = coded(post_review(api, run_id, bodies[run_id]), 422, "expected_version_required")
            assert set(detail) == {"code", "message"}
        assert (table("repair_runs"), table("repair_reviews"), table("intent_issues")) == stored
        assert repair_lines(caplog, "repair review") == []
        answer = recorded(api, "run-0003", bodies["run-0003"])
        assert (answer["mode"], answer["applied"], answer["review"]["decision"]) == ("apply", False, "continue")

        # Check 2a comes after check 2 and before checks 3 and 6: a replay of a recorded review without the version is
        # the replay; another review of a reviewed window without it is the 422, not 409 already_reviewed; so is one
        # of an ended run, not 409 run_ended.
        first = recorded(api, "run-0001", pinned_review(OPENS + 2))
        assert first["applied"] is True
        replay = recorded(api, "run-0001", absent, status=200)
        assert replay == {**first, "created": False}
        another = {**absent, "review_id": "rv-another-0123456789"}
        coded(post_review(api, "run-0001", another), 422, "expected_version_required")
        coded(post_review(api, "run-0001", {**another, "expected_version": 2}), 409, "already_reviewed")
        coded(post_review(api, "run-0005", absent), 422, "expected_version_required")
        coded(post_review(api, "run-0005", pinned_review(OPENS + 2)), 409, "run_ended")


# P3S11
def test_max_extended_runs_holds_under_concurrency(tmp_path: Path, clock: Clock) -> None:
    with phase3_server(tmp_path, "apply") as api:
        assert repair_settings.current().max_extended_runs == 2
        project_id = create_project(api, intents=5)
        claims = claims_of(project_id, 5)
        heartbeats(api, claims)
        runs = [f"run-{number:04d}" for number in range(1, 6)]
        for run_id, (_project, intent_id, worker) in zip(runs, claims, strict=True):
            register(api, run_id, wrapper_body(project_id, intent_id, worker))
        keep_alive(api, clock, claims, OPENS + 2)

        # Five reviews of five runs at once, each one an extend that every other rule grants.
        start = threading.Barrier(len(runs))
        answers: dict[str, httpx.Response] = {}
        lock = threading.Lock()

        def post(run_id: str) -> None:
            start.wait(timeout=10)
            response = post_review(api, run_id, pinned_review(OPENS + 2, review_id=f"rv-{run_id}-0123456789"))
            with lock:
                answers[run_id] = response

        threads = [threading.Thread(target=post, args=(run_id,)) for run_id in runs]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=60)
        assert sorted(response.status_code for response in answers.values()) == [201] * 5
        bodies = {run_id: response.json() for run_id, response in answers.items()}
        granted = sorted(run_id for run_id, body in bodies.items() if body["applied"])
        assert len(granted) == 2, bodies
        assert (
            sorted(refused_by(body) for body in bodies.values() if not body["applied"]) == ["limit_extended_runs"] * 3
        )
        # The rows agree: exactly two runs extended, by one slice each.
        assert [run_id for run_id in runs if run_row(run_id)["slices_used"]] == granted
        assert [run_state(run_id)[:3] for run_id in granted] == [(at(BUDGET + SLICE), 2, 1)] * 2


# P3S12
@pytest.mark.parametrize("ending", ["lapsed", "superseded", "ended"])
@pytest.mark.parametrize("run_a", ["same_project", "other_project"])
def test_extended_runs_hold_a_place_until_their_deadline(run_a: str, ending: str, tmp_path: Path, clock: Clock) -> None:
    with phase3_server(tmp_path, "apply") as api:
        assert repair_settings.current().max_extended_runs == 2
        # Run a is of the project of runs b, c1, c2 and d, or, since the limit counts the extended runs of every
        # project (spec 4.1, 7.2 rule 6), of another project, whose first intent and worker have the names of run b's,
        # i001 and w1.
        if run_a == "same_project":
            project_id = create_project(api, intents=5)
            claims = dict(zip(("a", "b", "c1", "c2", "d"), claims_of(project_id, 5), strict=True))
        else:
            project_id = create_project(api, intents=4)
            other_id = create_project(api, intents=1)
            claims = {
                "a": claims_of(other_id, 1)[0],
                **dict(zip(("b", "c1", "c2", "d"), claims_of(project_id, 4), strict=True)),
            }
        heartbeats(api, list(claims.values()))
        alive = dict(claims)

        def keep(until: float) -> None:
            keep_alive(api, clock, list(alive.values()), until)

        def start(name: str) -> None:
            project, intent_id, worker = claims[name]
            register(api, f"run-{name}-0001", wrapper_body(project, intent_id, worker))

        def extend(name: str, elapsed: float = 1352) -> dict[str, Any]:
            return recorded(api, f"run-{name}-0001", pinned_review(elapsed, review_id=f"rv-{name}-0123456789"))

        # Runs a and b take the two places; while both are open, a third run's extend is refused, also when run b is
        # the only extended run of its project.
        for name in ("a", "b", "c1"):
            start(name)
        keep(OPENS + 2)
        assert extend("a")["applied"] and extend("b")["applied"]
        keep(OPENS + 3)
        assert refused_by(extend("c1")) == "limit_extended_runs"
        # Two more runs start now, and run a ends at 1500 s, long before its granted deadline.
        late = OPENS + 3
        start("c2")
        start("d")
        granted_deadline = BUDGET + SLICE
        if ending == "lapsed":
            del alive["a"]  # its claim lapses, and the sweep ends it
            keep(1500)
            poll(api)
        elif ending == "superseded":
            keep(1500)
            project, intent_id, worker = claims["a"]
            register(api, "run-a-0002", wrapper_body(project, intent_id, worker))
        else:
            keep(1500)
            exit_end(api, "run-a-0001", exited_seconds_ago=0)
        reason = {"lapsed": "claim_lost", "superseded": "superseded", "ended": "dispatcher"}[ending]
        assert (run_row("run-a-0001")["end_reason"], run_row("run-a-0001")["deadline_at"]) == (
            reason,
            at(granted_deadline),
        )
        assert run_row("run-a-0001")["ended_at"] is not None and run_row("run-b-0001")["ended_at"] is None
        # Ended, run a still holds its place, in either project, until 60 s past its granted deadline: the extend of
        # run c2, 59 s past it, is refused; that of run d, 60 s past it, is granted (run b, open, holds the other
        # place).
        keep(granted_deadline + 59)
        assert refused_by(extend("c2")) == "limit_extended_runs"
        keep(granted_deadline + 60)
        answer = extend("d")
        assert (answer["applied"], answer["issue"]["detail"]["apply_status"]) == (True, "granted")
        assert run_state("run-d-0001")[:3] == (at(late + BUDGET + SLICE), 2, 1)


# P3S13
def test_the_intent_cap_counts_every_attempt(tmp_path: Path, clock: Clock) -> None:
    with phase3_server(tmp_path, "apply") as api:
        configure_apply(max_extended_runs=16)  # the count of extended runs never refuses here
        assert repair_settings.current().max_extensions_per_intent == 1
        project_id = create_project(api, intents=3)
        claims = claims_of(project_id, 3)
        heartbeats(api, claims)
        # Another project, whose first intent is i001 too: the cap counts the attempts of one project's intent (spec
        # 7.2 rule 5).
        other_id = create_project(api, intents=1)
        other = claims_of(other_id, 1)

        def attempt(run_id: str, number: int) -> None:
            _project, intent_id, worker = claims[number - 1]
            register(api, run_id, wrapper_body(project_id, intent_id, worker))

        def extend(run_id: str, elapsed: float = 1352) -> dict[str, Any]:
            return recorded(api, run_id, pinned_review(elapsed, review_id=f"rv-{run_id}-0123456789"))

        # The first attempts of i001 and i002 are extended. Then i001's is superseded by its worker's next attempt, and
        # i002's ended by its /end before its next attempt registers; i003's first attempt starts beside them, and so
        # does the other project's first attempt of its i001, once this project's i001 has used its extension.
        attempt("run-x-0001", 1)
        attempt("run-y-0001", 2)
        keep_alive(api, clock, claims, OPENS + 2)
        assert extend("run-x-0001")["applied"] and extend("run-y-0001")["applied"]
        keep_alive(api, clock, claims, 1500)
        attempt("run-x-0002", 1)
        exit_end(api, "run-y-0001", exited_seconds_ago=0)
        attempt("run-y-0002", 2)
        attempt("run-z-0001", 3)
        heartbeats(api, other)
        register(api, "run-q-0001", wrapper_body(other_id, "i001", "w1"))
        assert [run_row(run_id)["end_reason"] for run_id in ("run-x-0001", "run-y-0001")] == [
            "superseded",
            "dispatcher",
        ]
        # Both ended attempts count: the next attempts are refused, and stay as they are.
        keep_alive(api, clock, claims + other, 1500 + 1352)
        for run_id in ("run-x-0002", "run-y-0002"):
            before = run_state(run_id)
            assert refused_by(extend(run_id)) == "limit_per_intent"
            assert run_state(run_id) == before
        # The cap is per intent: i003's attempt is granted.
        assert extend("run-z-0001")["applied"] is True
        # And per project: the other project's i001 has a cap of its own, which this project's i001 does not use, so
        # its attempt is granted, by one slice.
        assert extend("run-q-0001")["applied"] is True
        assert run_state("run-q-0001")[:3] == (at(1500 + BUDGET + SLICE), 2, 1)
        # And it is a sum over every attempt: with a cap of 2, i001's third attempt is granted, its first one counted.
        configure_apply(max_extended_runs=16, max_extensions_per_intent=2)
        keep_alive(api, clock, claims + other, 3000)
        attempt("run-x-0003", 1)
        keep_alive(api, clock, claims + other, 3000 + 1352)
        assert extend("run-x-0003")["applied"] is True
        assert [run_row(run_id)["slices_used"] for run_id in ("run-x-0001", "run-x-0002", "run-x-0003")] == [1, 0, 1]


# --------------------------------------------------------------------------- P3S21: SV36's reviews in apply mode


# P3S21
def test_only_an_extend_changes_a_run_in_apply_mode(tmp_path: Path, clock: Clock) -> None:
    with phase3_server(tmp_path, "apply") as api:
        project_id = create_project(api, intents=3)
        claims = claims_of(project_id, 3)
        heartbeats(api, claims)
        for number, (_project, intent_id, worker) in enumerate(claims, start=1):
            register(api, f"run-000{number}", wrapper_body(project_id, intent_id, worker))
        keep_alive(api, clock, claims, 1352)
        poll(api)

        for run_id, decision in (("run-0001", "extend"), ("run-0002", "detach"), ("run-0003", "continue")):
            before_row = run_row(run_id)
            before = run_detail(api, run_id)
            assert before["window"]["review_status"] == "open"
            answer = recorded(api, run_id, pinned_review(1352, decision=decision, review_id=f"rv-{decision}-00000001"))
            after = run_detail(api, run_id)
            after_row = run_row(run_id)
            assert [item["decision"] for item in after["reviews"]] == [decision]
            assert ("slice_seconds" in answer["issue"]["detail"]) == (decision == "extend")
            if decision == "extend":
                # Only the extend changes its run, as P3S8 says: one slice, one version, one slice used.
                assert (answer["mode"], answer["applied"], answer["issue"]["detail"]["apply_status"]) == (
                    "apply",
                    True,
                    "granted",
                )
                changed = {key for key in before if before[key] != after[key]}
                assert changed == {
                    "reviews",
                    "updated_at",
                    "window",
                    "deadline_at",
                    "version",
                    "slices_used",
                    "remaining_seconds",
                }
                assert (after["deadline_at"], after["version"], after["slices_used"]) == (at(BUDGET + SLICE), 2, 1)
                assert after["window"] == window_of(
                    BUDGET, SLICE, 10, number=2, reviewable=False, status="not_reviewable"
                )
                for key in ("state", "ended_at", "budget_seconds", "started_at", "ceiling_seconds", "applied_version"):
                    assert after_row[key] == before_row[key], (run_id, key)
            else:
                # The detach is refused, Phase 4's; the continue applies nothing. Neither changes its run.
                status = (answer["issue"]["detail"].get("apply_status"), answer["issue"]["detail"].get("refused_by"))
                assert status == {"detach": ("refused", "detach_not_enabled"), "continue": (None, None)}[decision]
                assert (answer["mode"], answer["applied"], answer["issue"]["detail"]["applied"]) == (
                    "apply",
                    False,
                    False,
                )
                assert {key for key in before if before[key] != after[key]} == {"reviews", "updated_at", "window"}
                assert {**before["window"], "review_status": "reviewed"} == after["window"]
                for key in (
                    "deadline_at",
                    "version",
                    "slices_used",
                    "state",
                    "ended_at",
                    "budget_seconds",
                    "started_at",
                ):
                    assert after_row[key] == before_row[key], (run_id, key)

        # The answers the dispatcher gets later carry each run's deadline and version: the extended one's new ones.
        keep_alive(api, clock, claims, BUDGET)
        clock.to(BUDGET + 1)
        for run_id, expected in (
            ("run-0001", (at(BUDGET + SLICE), 2, 1)),
            ("run-0002", (at(BUDGET), 1, 0)),
            ("run-0003", (at(BUDGET), 1, 0)),
        ):
            ended = exit_end(api, run_id, exited_seconds_ago=1.0, timed_out=True, returncode=124)
            assert (ended["deadline_at"], ended["version"], ended["slices_used"]) == expected, run_id
            assert ended["end_reason"] == "dispatcher"


# --------------------------------------------------------------------------- what issues carry (spec 8): P3S19, P3S20

TOKEN_VARIABLES = {"CAIRN_REPAIR_AGENT_TOKEN": AGENT_TOKEN, "CAIRN_REPAIR_DISPATCHER_TOKEN": DISPATCHER_TOKEN}
# The owner-code variables of a start (spec 4.2), and apply mode with the code ready.
WITH_CODE = {repair_owner.HASH_VARIABLE: OWNER_HASH_LINE}
APPLY_WITH_CODE = {**WITH_CODE, repair_settings.APPLY_VARIABLE: "1"}
EMPTY_FILE_VARIABLE = {repair_owner.HASH_FILE_VARIABLE: ""}
MALFORMED_HASH = {repair_owner.HASH_VARIABLE: "not-a-hash-line"}
# Apply mode's start-up line with the default slice and limits (spec 4.1, 13).
APPLY_ON_LINE = (
    "repair apply mode on slice=900s max_extensions_per_run=1 max_extended_runs=2 max_extensions_per_intent=1"
)
# Statements that write or open a write transaction.
WRITING = re.compile(r"\s*(BEGIN\s+(IMMEDIATE|EXCLUSIVE)|INSERT|UPDATE|DELETE|REPLACE|CREATE|DROP|ALTER)\b", re.I)
END_STAMP_KEYS = ("run_ended_at", "end_reason", "outcome")
# A review whose texts are longer than their display copies (spec 4.5 of Phase 2, 7.9).
LONG_TEXTS = {
    "decision": "continue",
    "reason": "The extraction is slow but it keeps advancing through the image. " * 8,
    "evidence": ["E1 " + "x" * 260, "E2 second partition", "E3 third", "E4 fourth", "E5 fifth"],
    "next_step": "List the extracted tree, then " + "y" * 230,
    "model": "test-model-with-a-long-name-" + "z" * 50,
}


def restart(path: Path, monkeypatch: pytest.MonkeyPatch, environment: dict[str, str]) -> None:
    """Prepare a start of the app on the database file `path`, as a restart: nothing in memory, and a server
    environment of both role tokens and `environment` alone, which the lifespan reads (spec 4.1, 4.2, 8.2).
    """
    repair.reset_memory()
    repair_auth.reset()
    for name in list(os.environ):
        if name.startswith("CAIRN_REPAIR_"):
            monkeypatch.delenv(name)
    for name, value in {**TOKEN_VARIABLES, **environment}.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(db, "_db_path", None)
    db.configure(path)


def switched_on_project(client: TestClient, intents: int) -> str:
    """A project with Repair on and its open intents, for a server whose owner code is unusable, where the switch and
    a create with Repair answer 503 (spec 4.4): created with Repair off, then switched on in its row.
    """
    response = client.post(
        "/projects", json={"title": "t", "origin": "start", "goal": "finish", "bootstrap_enabled": False}
    )
    assert response.status_code == 201, response.text
    project_id = response.json()["project"]["id"]
    with db.get_conn() as conn:
        conn.execute("UPDATE projects SET repair_enabled = 1 WHERE id = ?", (project_id,))
    for number in range(1, intents + 1):
        response = client.post(
            f"/projects/{project_id}/intents",
            json={"from": ["origin"], "description": f"investigate {number}", "creator": "reasoner", "worker": None},
        )
        assert response.status_code == 201, response.text
    return project_id


def review_issues() -> dict[int, dict[str, Any]]:
    """Every repair_review issue's detail, by issue id, as stored."""
    return {row["id"]: json.loads(row["detail_json"]) for row in table("intent_issues", "WHERE kind = 'repair_review'")}


def review_issue_of(run_id: str) -> dict[str, Any]:
    """The detail of the run's one repair_review issue."""
    details = [json.loads(row["detail_json"]) for row in table("intent_issues", "WHERE run_id = ?", (run_id,))]
    assert len(details) == 1, details
    return details[0]


def hidden(detail: dict[str, Any]) -> bool:
    """Whether an issue's detail is the decision-level one: no owner-only key, and marked texts_hidden."""
    return not set(OWNER_ONLY_KEYS) & set(detail) and detail.get("texts_hidden") is True


def with_owner_texts(detail: dict[str, Any], texts: dict[str, Any]) -> dict[str, Any]:
    """A hidden detail as Phase 2's issue holds it: the owner-only keys right after slices_used, no mark."""
    restored: dict[str, Any] = {}
    for key, value in detail.items():
        if key != "texts_hidden":
            restored[key] = value
        if key == "slices_used":
            restored.update(texts)
    return restored


def repair_issues_in(intents: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The repair_review issues of the intents of an answer."""
    return [issue for intent in intents for issue in intent["issues"] if issue["kind"] == "repair_review"]


def no_repair_record(caplog: pytest.LogCaptureFixture) -> bool:
    return [record for record in caplog.records if record.name == "cairn.server.repair"] == []


def _phase2_issues(
    path: Path, monkeypatch: pytest.MonkeyPatch, clock: Clock
) -> tuple[str, dict[str, int], dict[int, dict[str, Any]]]:
    """A database with Phase 2's issues, written by a start without an owner code (Phase 2's state): four runs of one
    project, an extend, a review with long texts, an automatic continue, and one the sweep records as not reviewed;
    the extend's run ended. Returns the project, the issue id of each run, and each issue's detail.
    """
    restart(path, monkeypatch, {})
    with TestClient(app) as api:
        project_id = create_project(api, intents=6)
        claims = claims_of(project_id, 6)
        heartbeats(api, claims)
        runs = ["run-extend", "run-long-texts", "run-not-reviewed", "run-fallback"]
        for run_id, (_project, intent_id, worker) in zip(runs, claims, strict=False):
            register(api, run_id, run_body(project_id, intent_id, worker))
        keep_alive(api, clock, claims, OPENS + 2)
        for run_id, body in (
            ("run-extend", review_body(OPENS + 2)),
            ("run-long-texts", review_body(OPENS + 2, **LONG_TEXTS)),
            (
                "run-fallback",
                review_body(OPENS + 2, decision="continue", fallback="model_timeout", reason="automatic", model=None),
            ),
        ):
            answer = recorded(api, run_id, body)
            assert (answer["mode"], answer["applied"]) == ("shadow", False)
        keep_alive(api, clock, claims, ACCEPT_UNTIL)
        poll(api)
        exit_end(api, "run-extend", exited_seconds_ago=0)
        details = review_issues()
        issue_ids = {row["run_id"]: row["id"] for row in table("intent_issues", "WHERE kind = 'repair_review'")}
        assert set(issue_ids) == set(runs)
        # Without an owner code: Phase 2's keys, the texts in the issue.
        not_reviewed = details[issue_ids["run-not-reviewed"]]
        assert not_reviewed["display_truncated"] is False and "texts_hidden" not in not_reviewed
        long_texts = details[issue_ids["run-long-texts"]]
        assert long_texts["display_truncated"] is True and len(long_texts["reason"]) == 400
        for run_id in ("run-extend", "run-long-texts", "run-fallback"):
            assert set(OWNER_ONLY_KEYS) <= set(details[issue_ids[run_id]]) and not hidden(details[issue_ids[run_id]])
        assert details[issue_ids["run-extend"]]["end_reason"] == "dispatcher"
        shown = repair_issues_in(api.get(f"/projects/{project_id}").json()["intents"])
        assert {issue["id"]: issue["detail"] for issue in shown} == details
    return project_id, issue_ids, details


def _texts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clock: Clock, caplog: pytest.LogCaptureFixture) -> None:
    path = tmp_path / "issues.db"
    project_id, issue_ids, phase2 = _phase2_issues(path, monkeypatch, clock)
    phase2_reviews = table("repair_reviews")

    # A start with the owner code, in apply mode: the lifespan hides the texts of every issue, in one transaction, and
    # marks it; the full texts stay in repair_reviews.
    caplog.clear()
    restart(path, monkeypatch, APPLY_WITH_CODE)
    with TestClient(app) as api:
        assert repair_settings.current().apply_mode
        assert records(caplog, "cairn.server.repair") == [
            (logging.INFO, APPLY_ON_LINE),
            (logging.INFO, "repair issue texts hidden count=4"),
        ]
        details = review_issues()
        for issue_id, before in phase2.items():
            assert details[issue_id] == {
                **{key: value for key, value in before.items() if key not in OWNER_ONLY_KEYS},
                "texts_hidden": True,
            }
        assert {row["updated_at"] for row in table("intent_issues", "WHERE kind = 'repair_review'")} == {
            at(ACCEPT_UNTIL)
        }
        assert table("repair_reviews") == phase2_reviews
        # Every existing answer that carries issues has the decision only: the project, a heartbeat's reply, a
        # release's and a conclude's.
        project = api.get(f"/projects/{project_id}").json()
        assert all(hidden(issue["detail"]) for issue in repair_issues_in(project["intents"]))
        assert len(repair_issues_in(project["intents"])) == 4
        replies = [
            api.post(f"/projects/{project_id}/intents/i002/heartbeat", json={"worker": "w2"}),
            api.post(f"/projects/{project_id}/intents/i004/release", json={"worker": "w4"}),
        ]
        concluded = api.post(
            f"/projects/{project_id}/intents/i003/conclude", json={"worker": "w3", "description": "a fact"}
        )
        for response in [*replies, concluded]:
            assert response.status_code == 200, response.text
        intents = [reply.json() for reply in replies] + [concluded.json()["intent"]]
        assert [len(repair_issues_in([intent])) for intent in intents] == [1, 1, 1]
        assert all(hidden(issue["detail"]) for issue in repair_issues_in(intents))

        # New issues keep the decision only: an agent review, granted, and the server's not-reviewed record, which
        # carries apply mode's mode.
        new_claims = claims_of(project_id, 6)[4:]
        heartbeats(api, new_claims)
        later = ACCEPT_UNTIL
        register(api, "run-granted", wrapper_body(project_id, "i005", "w5", started_seconds_ago=0))
        register(api, "run-apply-not-reviewed", wrapper_body(project_id, "i006", "w6", started_seconds_ago=0))
        keep_alive(api, clock, new_claims, later + OPENS + 2)
        answer = recorded(api, "run-granted", pinned_review(OPENS + 2))
        assert answer["issue"]["detail"] == {
            "decision": "extend",
            "mode": "apply",
            "applied": True,
            **review_timing(OPENS + 2, start=later),
            "slice_seconds": SLICE,
            **granted_marks(start=later),
            "texts_hidden": True,
        }
        keep_alive(api, clock, new_claims, later + ACCEPT_UNTIL)
        poll(api)
        record = review_issue_of("run-apply-not-reviewed")
        assert record == {
            "decision": "not_reviewed",
            "mode": "apply",
            "applied": False,
            **review_timing(ACCEPT_UNTIL, start=later),
            "why": "agent_not_seen",
            "agent_last_seen_at": None,
            "run_ended": False,
            "texts_hidden": True,
        }
        # Its stored record keeps display_truncated, as Phase 2's.
        stored_record = json.loads(table("repair_reviews", "WHERE run_id = 'run-apply-not-reviewed'")[0]["detail_json"])
        assert stored_record == {
            **{key: value for key, value in record.items() if key != "texts_hidden"},
            "display_truncated": False,
        }
        for row in table("intent_issues", "WHERE kind = 'repair_review'"):
            issue_ids.setdefault(row["run_id"], row["id"])
    marked = review_issues()
    assert all(hidden(detail) for detail in marked.values()) and len(marked) == 6

    # Idempotent: a start with the code again changes no row.
    caplog.clear()
    rows = (table("intent_issues"), table("repair_reviews"), table("repair_runs"))
    restart(path, monkeypatch, APPLY_WITH_CODE)
    with TestClient(app):
        assert records(caplog, "cairn.server.repair") == [
            (logging.INFO, APPLY_ON_LINE),
            (logging.INFO, "repair issue texts hidden count=0"),
        ]
    assert (table("intent_issues"), table("repair_reviews"), table("repair_runs")) == rows

    # A start with neither owner-code variable: every marked issue gets its display copies back, equal to Phase 2's
    # issue for the same review, in Phase 2's key order, and loses its mark, with one WARNING.
    clock.to(clock.elapsed + 60)
    caplog.clear()
    restart(path, monkeypatch, {})
    with TestClient(app) as api:
        assert records(caplog, "cairn.server.repair") == [(logging.WARNING, "repair issue texts restored count=6")]
        restored = review_issues()
        for run_id in ("run-extend", "run-long-texts", "run-not-reviewed", "run-fallback"):
            issue_id = issue_ids[run_id]
            stamps = {key: marked[issue_id][key] for key in END_STAMP_KEYS if key in marked[issue_id]}
            assert list(restored[issue_id].items()) == list({**phase2[issue_id], **stamps}.items()), run_id
        assert restored[issue_ids["run-granted"]] == with_owner_texts(marked[issue_ids["run-granted"]], SHOWN_TEXTS)
        assert restored[issue_ids["run-apply-not-reviewed"]] == with_owner_texts(
            marked[issue_ids["run-apply-not-reviewed"]], {"display_truncated": False}
        )
        assert {row["updated_at"] for row in table("intent_issues", "WHERE kind = 'repair_review'")} == {
            at(clock.elapsed)
        }
        shown = repair_issues_in(api.get(f"/projects/{project_id}").json()["intents"])
        assert {issue["id"]: issue["detail"] for issue in shown} == restored

    # Idempotent, and with nothing marked a start writes nothing and logs nothing (P3M47).
    _start_writes_nothing(path, monkeypatch, caplog)
    restored_rows = table("intent_issues")

    # A later start with the code hides them again, as they were; and a start without one restores them again.
    caplog.clear()
    restart(path, monkeypatch, WITH_CODE)
    with TestClient(app):
        assert records(caplog, "cairn.server.repair") == [(logging.INFO, "repair issue texts hidden count=6")]
    assert review_issues() == marked
    caplog.clear()
    restart(path, monkeypatch, {})
    with TestClient(app):
        assert records(caplog, "cairn.server.repair") == [(logging.WARNING, "repair issue texts restored count=6")]
    assert [json.loads(row["detail_json"]) for row in table("intent_issues")] == [
        json.loads(row["detail_json"]) for row in restored_rows
    ]

    # A start with CAIRN_REPAIR_OWNER_CODE_HASH_FILE present and empty: the code is unusable, never absent, so it
    # hides the texts as a start with a code does, and restores nothing (P3M63).
    caplog.clear()
    restart(path, monkeypatch, EMPTY_FILE_VARIABLE)
    with TestClient(app):
        assert repair_owner.state() == "unusable"
        assert records(caplog, "cairn.server.repair") == [
            (logging.WARNING, "repair owner code rejected reason=empty"),
            (logging.INFO, "repair issue texts hidden count=6"),
        ]
    assert review_issues() == marked
    # Again: it restores nothing, logs no restore line and keeps every mark.
    caplog.clear()
    rows = (table("intent_issues"), table("repair_reviews"))
    restart(path, monkeypatch, EMPTY_FILE_VARIABLE)
    with TestClient(app):
        assert records(caplog, "cairn.server.repair") == [
            (logging.WARNING, "repair owner code rejected reason=empty"),
            (logging.INFO, "repair issue texts hidden count=0"),
        ]
    assert (table("intent_issues"), table("repair_reviews")) == rows


def _start_writes_nothing(path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    """A start with neither owner-code variable on a database whose issues none is marked: it opens no write
    transaction, changes no row or updated_at, and logs no record of cairn.server.repair at any level.
    """
    assert not [detail for detail in review_issues().values() if detail.get("texts_hidden")]
    restart(path, monkeypatch, {})
    rows = {name: table(name) for name in ("intent_issues", "repair_reviews", "repair_runs", "projects", "intents")}
    caplog.clear()
    with traced_sql(monkeypatch) as statements, TestClient(app):
        pass
    assert statements, "the start read nothing"
    assert [statement for statement in statements if WRITING.match(statement)] == []
    assert {name: table(name) for name in rows} == rows
    assert no_repair_record(caplog)


def _unusable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clock: Clock) -> None:
    # While the owner code is unusable, in shadow mode (spec 4.1), new issues keep only the decision too: an agent
    # review and the server's not-reviewed record (P3M66).
    for number, environment in enumerate(
        ({**EMPTY_FILE_VARIABLE, repair_settings.APPLY_VARIABLE: "1"}, MALFORMED_HASH), start=1
    ):
        restart(tmp_path / f"unusable-{number}.db", monkeypatch, environment)
        with TestClient(app) as api:
            assert (repair_owner.state(), repair_settings.current().shadow) == ("unusable", True)
            start = clock.elapsed
            project_id = switched_on_project(api, intents=2)
            claims = claims_of(project_id, 2)
            heartbeats(api, claims)
            register(api, f"run-review-{number:04d}", run_body(project_id, "i001", "w1", started_seconds_ago=0))
            register(api, f"run-record-{number:04d}", run_body(project_id, "i002", "w2", started_seconds_ago=0))
            keep_alive(api, clock, claims, start + OPENS + 2)
            answer = recorded(api, f"run-review-{number:04d}", review_body(OPENS + 2))
            assert (answer["mode"], answer["applied"]) == ("shadow", False)
            assert answer["issue"]["detail"] == {
                "decision": "extend",
                "mode": "shadow",
                "applied": False,
                **review_timing(OPENS + 2, start=start),
                "slice_seconds": SLICE,
                "texts_hidden": True,
            }
            keep_alive(api, clock, claims, start + ACCEPT_UNTIL)
            poll(api)
            record = review_issue_of(f"run-record-{number:04d}")
            assert hidden(record) and record["mode"] == "shadow" and record["decision"] == "not_reviewed"
            assert set(record) == {
                "decision",
                "mode",
                "applied",
                "window",
                "run_started_at",
                "elapsed_seconds",
                "budget_seconds",
                "window_seconds",
                "deadline_at",
                "slices_used",
                "why",
                "agent_last_seen_at",
                "run_ended",
                "texts_hidden",
            }
            # The full texts are in the stored review, as always.
            assert {key: stored_review(f"run-review-{number:04d}")[key] for key in STORED_TEXTS} == STORED_TEXTS
            # And GET /projects/{id} shows the decision only.
            shown = repair_issues_in(api.get(f"/projects/{project_id}").json()["intents"])
            assert len(shown) == 2 and all(hidden(issue["detail"]) for issue in shown)


def _malformed_detail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clock: Clock, caplog: pytest.LogCaptureFixture
) -> None:
    path = tmp_path / "malformed.db"
    _project_id, issue_ids, phase2 = _phase2_issues(path, monkeypatch, clock)
    restart(path, monkeypatch, WITH_CODE)
    with TestClient(app):
        pass
    marked = review_issues()
    # Two stored details that _loads_object cannot read: text that is not JSON, and JSON that is not an object.
    with db.get_conn() as conn:
        conn.execute("UPDATE repair_reviews SET detail_json = '{not json' WHERE run_id = 'run-extend'")
        conn.execute("UPDATE repair_reviews SET detail_json = '[\"a list\"]' WHERE run_id = 'run-fallback'")
    # A minute later, so that an issue the restore writes shows it in its updated_at.
    clock.to(clock.elapsed + 60)
    caplog.clear()
    restart(path, monkeypatch, {})
    with TestClient(app):
        assert records(caplog, "cairn.server.repair") == [(logging.WARNING, "repair issue texts restored count=2")]
    restored = review_issues()
    rows = {row["id"]: row for row in table("intent_issues", "WHERE kind = 'repair_review'")}
    for run_id in ("run-extend", "run-fallback"):
        issue_id = issue_ids[run_id]
        assert restored[issue_id] == marked[issue_id] and hidden(restored[issue_id]), run_id
        assert rows[issue_id]["updated_at"] == at(ACCEPT_UNTIL)  # left as it is: the hiding start's time
    for run_id in ("run-long-texts", "run-not-reviewed"):
        assert restored[issue_ids[run_id]] == phase2[issue_ids[run_id]], run_id
        assert rows[issue_ids[run_id]]["updated_at"] == at(clock.elapsed)  # restored at this start

    # Another start with neither variable: two issues are still marked, but neither can be restored, so it restores
    # nothing, logs no record of cairn.server.repair at any level (no restore line with a count of 0), and changes no
    # row, updated_at included (spec 8.2, 13).
    clock.to(clock.elapsed + 60)
    restart(path, monkeypatch, {})
    before = {name: table(name) for name in ("intent_issues", "repair_reviews", "repair_runs")}
    caplog.clear()
    with TestClient(app):
        pass
    assert no_repair_record(caplog)
    assert {name: table(name) for name in before} == before
    still = review_issues()
    for run_id in ("run-extend", "run-fallback"):
        issue_id = issue_ids[run_id]
        assert still[issue_id] == marked[issue_id] and hidden(still[issue_id]), run_id


def _never_configured(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clock: Clock, caplog: pytest.LogCaptureFixture
) -> None:
    # A database that never had an owner code: a start with neither variable writes nothing and logs nothing.
    path = tmp_path / "never.db"
    _phase2_issues(path, monkeypatch, clock)
    _start_writes_nothing(path, monkeypatch, caplog)


# P3S19
@pytest.mark.parametrize("part", ["texts", "unusable", "malformed_detail", "never_configured"])
def test_issues_hold_only_the_decision_with_an_owner_code(
    part: str, tmp_path: Path, clock: Clock, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    capture_repair_logs(caplog)
    if part == "texts":
        _texts(tmp_path, monkeypatch, clock, caplog)
    elif part == "unusable":
        _unusable(tmp_path, monkeypatch, clock)
    elif part == "malformed_detail":
        _malformed_detail(tmp_path, monkeypatch, clock, caplog)
    else:
        _never_configured(tmp_path, monkeypatch, clock, caplog)


# The keys of one review in the owner's details, in their order (spec 7.9).
DETAILS_KEYS = [
    "issue_id",
    "run_id",
    "intent_id",
    "window",
    "decision",
    "created_at",
    "reason",
    "evidence",
    "next_step",
    "fallback",
    "model",
    "display_truncated",
]


def details(client: TestClient, project_id: str, headers: dict[str, str] | None = None) -> httpx.Response:
    return client.get(f"/projects/{project_id}/repair/reviews", headers=OWNER if headers is None else headers)


# P3S20
def test_review_details_for_the_owner(
    tmp_path: Path, clock: Clock, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    capture_repair_logs(caplog)
    path = tmp_path / "details.db"
    # Phase 2's issues of four reviews of project P, recorded one after another, and one of project Q.
    restart(path, monkeypatch, {})
    with TestClient(app) as api:
        project_p, project_q = create_project(api, intents=5), create_project(api, intents=1)
        claims = claims_of(project_p, 5) + claims_of(project_q, 1)
        heartbeats(api, claims)
        runs = ["run-p-extend", "run-p-long", "run-p-not-reviewed", "run-p-fallback", "run-p-detach", "run-q-extend"]
        for run_id, (project_id, intent_id, worker) in zip(runs, claims, strict=True):
            register(api, run_id, run_body(project_id, intent_id, worker))
        bodies = {
            "run-p-extend": review_body(OPENS + 2),
            "run-p-long": review_body(OPENS + 2, **LONG_TEXTS),
            "run-p-fallback": review_body(
                OPENS + 2, decision="continue", fallback="transcript_unreadable", reason="automatic", model=None
            ),
            "run-p-detach": review_body(OPENS + 2, decision="detach", evidence=[], next_step=None),
            "run-q-extend": review_body(OPENS + 2, reason="another project's reason"),
        }
        for step, (run_id, body) in enumerate(bodies.items(), start=2):
            keep_alive(api, clock, claims, OPENS + step)
            recorded(api, run_id, body)
        keep_alive(api, clock, claims, ACCEPT_UNTIL)
        poll(api)
        phase2 = {
            issue["run_id"]: issue for issue in repair_issues_in(api.get(f"/projects/{project_p}").json()["intents"])
        }
        assert set(phase2) == {"run-p-extend", "run-p-long", "run-p-not-reviewed", "run-p-fallback", "run-p-detach"}

    # A start with the owner code: the issues hold the decision only, and the details serve the texts.
    restart(path, monkeypatch, APPLY_WITH_CODE)
    with TestClient(app) as api:
        # The owner code only (spec 4.4): without it, or with another, nothing is read.
        assert (details(api, project_p, {}).status_code, details(api, project_p, {}).json()) == (
            401,
            {"detail": "Owner code required"},
        )
        wrong = details(api, project_p, {repair_owner.OWNER_HEADER: "a-wrong-owner-code-not-a-secret"})
        assert (wrong.status_code, wrong.json()) == (401, {"detail": "Owner code not accepted"})
        # An unknown project: 404, once the code has passed.
        unknown = details(api, "proj_999")
        assert (unknown.status_code, unknown.json()) == (404, {"detail": "Project not found"})

        response = details(api, project_p)
        assert response.status_code == 200, response.text
        answer = response.json()
        assert ReviewDetailsResponse.model_validate(answer).model_dump() == answer
        reviews = answer["reviews"]
        # The project's agent reviews, newest first: never the server's not-reviewed record, never another project's.
        assert [review["run_id"] for review in reviews] == [
            "run-p-detach",
            "run-p-fallback",
            "run-p-long",
            "run-p-extend",
        ]
        for review in reviews:
            assert list(review) == DETAILS_KEYS
            issue = phase2[review["run_id"]]
            # The display copies equal Phase 2's issue copies for the same review.
            assert {key: review[key] for key in OWNER_ONLY_KEYS} == {
                key: issue["detail"][key] for key in OWNER_ONLY_KEYS
            }
            assert (review["issue_id"], review["window"], review["decision"], review["created_at"]) == (
                issue["id"],
                1,
                issue["detail"]["decision"],
                issue["created_at"],
            )
            assert review["intent_id"] == run_row(review["run_id"])["intent_id"]
        long_review = reviews[2]
        assert long_review["display_truncated"] is True and len(long_review["reason"]) == 400
        assert len(long_review["evidence"]) == 4 and len(long_review["evidence"][0]) == 200
        assert reviews[1]["fallback"] == "transcript_unreadable" and reviews[1]["model"] is None
        # Never the digest or the raw output, which stay behind the agent token.
        for text in (
            "<the digest the model saw>",
            hashlib.sha256(b"<the digest the model saw>").hexdigest(),
            '{\\"decision\\"',
        ):
            assert text not in response.text
        # Another project's reviews are its own.
        other = details(api, project_q).json()["reviews"]
        assert [(review["run_id"], review["reason"]) for review in other] == [
            ("run-q-extend", "another project's reason")
        ]

        # A stored detail that cannot be read, or whose texts have the wrong types, gives empty texts, not a 500.
        with db.get_conn() as conn:
            conn.execute("UPDATE repair_reviews SET detail_json = '{not json' WHERE run_id = 'run-p-extend'")
            conn.execute(
                "UPDATE repair_reviews SET detail_json = ? WHERE run_id = 'run-p-long'",
                (json.dumps({"reason": 5, "evidence": "not a list", "next_step": ["x"], "fallback": 1, "model": {}}),),
            )
        empty = {
            "reason": "",
            "evidence": [],
            "next_step": None,
            "fallback": None,
            "model": None,
            "display_truncated": False,
        }
        broken = {review["run_id"]: review for review in details(api, project_p).json()["reviews"]}
        for run_id in ("run-p-extend", "run-p-long"):
            assert {key: broken[run_id][key] for key in OWNER_ONLY_KEYS} == empty, run_id
            assert broken[run_id]["decision"] == phase2[run_id]["detail"]["decision"]
        assert {key: broken["run-p-fallback"][key] for key in OWNER_ONLY_KEYS} == {
            key: phase2["run-p-fallback"]["detail"][key] for key in OWNER_ONLY_KEYS
        }
        # The read writes nothing and logs nothing.
        caplog.clear()
        rows = (table("repair_reviews"), table("intent_issues"), table("repair_runs"))
        details(api, project_p)
        assert (table("repair_reviews"), table("intent_issues"), table("repair_runs")) == rows
        assert no_repair_record(caplog)


# --------------------------------------------------------------------------- P3S22: shadow mode against Phase 2

# The server half of P3X1 (spec 2.2, 17), run by each tree in a process of its own: the existing-endpoint script
# (test_repair_server_script.py) with its clock, then, on a second database with a clock that moves only when the
# script moves it, the repair calls of runs of the four CLIs through DS5's endings as the dispatcher reports them
# (register, the session id, the exit report and the outcome), the agent's polls, reads and reviews of every decision,
# its refusals, and the sweep's records and endings. It writes every answer, every log record of the server's loggers
# and every row of both databases. The environment holds both role tokens and CAIRN_REPAIR_SLICE_SECONDS=600, which
# the base ignores, and no owner code.
SHADOW_SERVER = r"""
import importlib.util
import json
import logging
import os
import sqlite3
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

out, script_file, work = sys.argv[1:4]
spec = importlib.util.spec_from_file_location("test_repair_server_script", script_file)
script = importlib.util.module_from_spec(spec)
sys.modules["test_repair_server_script"] = script
spec.loader.exec_module(script)

from fastapi.testclient import TestClient

import cairn
from cairn.server import db, repair_auth, services
from cairn.server.app import app

records = []


class Collect(logging.Handler):
    def emit(self, record):
        records.append([record.name, record.levelname, record.getMessage()])


logger = logging.getLogger("cairn")
logger.setLevel(logging.DEBUG)
logger.addHandler(Collect(logging.DEBUG))
original = services.utcnow
clocked = [m for n, m in list(sys.modules.items()) if n.startswith("cairn.server") and getattr(m, "utcnow", None) is original]
calls = []
AGENT = {repair_auth.AUTH_HEADER: os.environ["CAIRN_REPAIR_AGENT_TOKEN"]}
DISPATCHER = {repair_auth.AUTH_HEADER: os.environ["CAIRN_REPAIR_DISPATCHER_TOKEN"]}


def call(client, label, method, path, body=None, headers=None, raw=None):
    if raw is not None:
        response = client.request(method, path, content=raw, headers={"Content-Type": "application/json"})
    else:
        response = client.request(method, path, json=body, headers=headers or {})
    calls.append([label, response.status_code, response.text])
    return response


# 1. The existing-endpoint script, with its clock (one second later at every reading).
clock = script.FakeClock(script.SCRIPT_CLOCK_START)
for module in clocked:
    module.utcnow = clock
db.configure(Path(work) / "script.db")
with TestClient(app) as client:
    for step in script.SCRIPT:
        if isinstance(step, script.Advance):
            clock.advance(step.seconds)
            continue
        call(client, "script", step.method, step.path, step.body, raw=step.raw)


# 2. The repair calls, on another database, with a clock that moves only when the script moves it.
START = datetime(2026, 11, 14, 10, 0, 0, tzinfo=UTC)


class Frozen:
    def __init__(self):
        self.now = START

    def __call__(self):
        return self.now.strftime("%Y-%m-%dT%H:%M:%SZ")

    def to(self, seconds):
        assert START + timedelta(seconds=seconds) >= self.now
        self.now = START + timedelta(seconds=seconds)


frozen = Frozen()
for module in clocked:
    module.utcnow = frozen
db._db_path = None
db.configure(Path(work) / "repair.db")
ENDINGS = {
    "success": ({"timed_out": False, "cancelled": False, "returncode": 0}, "success"),
    "parse-failed": ({"timed_out": False, "cancelled": False, "returncode": 0}, "success"),
    "timeout": ({"timed_out": True, "cancelled": False, "returncode": 124}, "success"),
    "timeout-fails": ({"timed_out": True, "cancelled": False, "returncode": 124}, "failed"),
    "command-failed": ({"timed_out": False, "cancelled": False, "returncode": 2}, "failed"),
    "rejected": ({"timed_out": False, "cancelled": False, "returncode": 0}, "rejected"),
    "cancelled": ({"timed_out": False, "cancelled": True, "returncode": -15}, "cancelled"),
}
CLIS = ("claudecode", "codex", "pi", "mock")
SESSION = "0199a1b2-c3d4-7e5f-8a9b-0c1d2e3f4a5{}"


def register_body(project, intent, worker, cli="codex", execution="container", session=None, budget=1800):
    return {
        "project_id": project,
        "intent_id": intent,
        "worker": worker,
        "cli_type": cli,
        "execution": execution,
        "budget_seconds": budget,
        "session_id": session,
        "started_seconds_ago": 0.012,
        "locator": {"container": "cairn-dispatch-" + project, "prompt_marker": None, "dispatcher_started_at": "x"},
    }


def review(elapsed, **changes):
    body = {
        "review_id": "rv-8b1e2f30a9c4d5e6f7a8b9c0",
        "window": 1,
        "decision": "extend",
        "reason": "The squashfs extraction is advancing steadily.",
        "evidence": ["E14 t+21:10 second partition found", "E16 t+22:10 extraction reports 70%"],
        "next_step": "List /etc once the extraction finishes",
        "fallback": None,
        "expected_version": 1,
        "digest_elapsed_seconds": elapsed,
        "transcript_cut_seconds": elapsed - 12,
        "model": "test-model",
        "digest": "<the digest the model saw>",
        "raw_output": '{"decision": "extend"}',
    }
    body.update(changes)
    return body


with TestClient(app) as client:
    claims = {}

    def beat(names):
        for name in names:
            project, intent, worker = claims[name]
            call(client, "heartbeat", "POST", f"/projects/{project}/intents/{intent}/heartbeat", {"worker": worker})

    def keep(until, names, step=60):
        while frozen.now < START + timedelta(seconds=until):
            frozen.to(min((frozen.now - START).total_seconds() + step, until))
            beat(names)

    def project(title, repair):
        body = {"title": title, "origin": "o", "goal": "g", "bootstrap_enabled": False, "repair_enabled": repair}
        return call(client, "create", "POST", "/projects", body).json()["project"]["id"]

    call(client, "settings", "GET", "/repair/settings")
    call(client, "intent_timeout", "PUT", "/settings", {"intent_timeout": 120, "reason_timeout": 120})
    p, r, q = project("p", True), project("r", True), project("q", False)
    for number in range(1, 15):
        call(client, "intent", "POST", f"/projects/{p}/intents", {"from": ["origin"], "description": f"d{number}", "creator": "reasoner", "worker": None})
        claims[f"p{number}"] = (p, f"i{number:03d}", f"w{number}")
    for name, project_id in (("r", r), ("q", q)):
        call(client, "intent", "POST", f"/projects/{project_id}/intents", {"from": ["origin"], "description": "d", "creator": "reasoner", "worker": None})
        claims[name] = (project_id, "i001", "w" + name)
    beat(claims)
    call(client, "poll", "GET", "/repair/runs", headers=AGENT)
    call(client, "register-q", "PUT", "/repair/runs/run-q-0001", register_body(*claims["q"]), DISPATCHER)

    # Runs of the four CLIs through DS5's endings, as the dispatcher reports them.
    now = 10
    for index, cli in enumerate(CLIS):
        name = f"p{index + 1}"
        for number, (ending, (exit_fields, outcome)) in enumerate(ENDINGS.items()):
            frozen.to(now)
            beat([name])
            run_id = f"run-{cli}-{ending}"
            execution = "container" if number % 2 == 0 else "local"
            seed = SESSION.format(index) if cli == "claudecode" else None
            body = register_body(*claims[name], cli=cli, execution=execution, session=seed)
            call(client, "register", "PUT", f"/repair/runs/{run_id}", body, DISPATCHER)
            if cli in ("codex", "pi"):
                call(client, "session", "PUT", f"/repair/runs/{run_id}", {**body, "session_id": SESSION.format(index)}, DISPATCHER)
            frozen.to(now + 3)
            call(client, "exit", "POST", f"/repair/runs/{run_id}/end", {**exit_fields, "exited_seconds_ago": 0.4}, DISPATCHER)
            call(client, "outcome", "POST", f"/repair/runs/{run_id}/end", {"outcome": outcome}, DISPATCHER)
            now += 5

    # A new attempt of the same worker supersedes its open run, whose exit report comes late.
    frozen.to(now)
    beat(["p5"])
    call(client, "register", "PUT", "/repair/runs/run-superseded-0001", register_body(*claims["p5"]), DISPATCHER)
    frozen.to(now + 30)
    beat(["p5"])
    call(client, "register", "PUT", "/repair/runs/run-superseded-0002", register_body(*claims["p5"]), DISPATCHER)
    call(client, "exit", "POST", "/repair/runs/run-superseded-0001/end", {"timed_out": False, "cancelled": False, "returncode": 0, "exited_seconds_ago": 1.0}, DISPATCHER)

    # Runs the agent reviews, started at T.
    T = 200
    reviewed = {
        "run-extend-0001": ("p6", "codex"),
        "run-continue-0001": ("p7", "claudecode"),
        "run-detach-0001": ("p8", "pi"),
        "run-fallback-0001": ("p9", "codex"),
        "run-long-0001": ("p10", "codex"),
        "run-not-reviewed": ("p11", "codex"),
        "run-mock-0001": ("p12", "mock"),
        "run-lapse-0001": ("p13", "codex"),
        "run-release-0001": ("p14", "codex"),
        "run-r-0001": ("r", "codex"),
    }
    frozen.to(T)
    alive = ["p5", *[name for name, _cli in reviewed.values()]]
    beat(alive)
    for run_id, (name, cli) in reviewed.items():
        call(client, "register", "PUT", f"/repair/runs/{run_id}", register_body(*claims[name], cli=cli), DISPATCHER)
    call(client, "poll", "GET", "/repair/runs", headers=AGENT)
    keep(T + 1340, alive)
    call(client, "too-early", "POST", "/repair/runs/run-extend-0001/reviews", review(1340), AGENT)
    keep(T + 1352, alive)
    call(client, "poll", "GET", "/repair/runs", headers=AGENT)
    call(client, "read", "GET", "/repair/runs/run-extend-0001", headers=AGENT)
    for label, run_id, body in (
        ("extend", "run-extend-0001", review(1352, reviewer_pinned=True)),
        ("replay", "run-extend-0001", review(1352, reviewer_pinned=True)),
        ("already", "run-extend-0001", review(1352, review_id="rv-another-0123456789")),
        ("continue", "run-continue-0001", review(1352, decision="continue")),
        ("detach", "run-detach-0001", {**review(1352, decision="detach"), "expected_version": None}),
        ("fallback", "run-fallback-0001", review(1352, decision="continue", fallback="model_timeout", reason="automatic", model=None)),
        ("long", "run-long-0001", review(1352, decision="continue", reason="slow but advancing " * 30, evidence=["e" * 300] * 6, next_step="n" * 300, model="m" * 80)),
        ("mock", "run-mock-0001", review(1352)),
        ("digest-early", "run-not-reviewed", review(1344)),
        ("digest-late", "run-not-reviewed", review(1446)),
        ("wrong-window", "run-not-reviewed", review(1352, window=2)),
        ("stale", "run-not-reviewed", review(1352, expected_version=2)),
        ("unknown", "run-unknown-0001", review(1352)),
        ("invalid", "run-not-reviewed", review(1352, decision="stop")),
    ):
        call(client, label, "POST", f"/repair/runs/{run_id}/reviews", body, AGENT)
    call(client, "no-token", "POST", "/repair/runs/run-not-reviewed/reviews", review(1352))
    call(client, "switch-off", "PUT", f"/projects/{r}/repair", {"enabled": False})
    call(client, "disabled", "POST", "/repair/runs/run-r-0001/reviews", review(1352), AGENT)
    call(client, "switch-on", "PUT", f"/projects/{r}/repair", {"enabled": True})
    call(client, "release", "POST", f"/projects/{p}/intents/i014/release", {"worker": "w14"})
    alive = [name for name in alive if name not in ("p13", "p14")]
    keep(T + 1790, alive)
    call(client, "poll", "GET", "/repair/runs", headers=AGENT)
    keep(T + 1795, alive)
    call(client, "project", "GET", f"/projects/{p}")
    call(client, "heartbeat-issues", "POST", f"/projects/{p}/intents/i006/heartbeat", {"worker": "w6"})
    keep(T + 1805, alive)
    for run_id, (name, _cli) in reviewed.items():
        if name in alive:
            call(client, "exit", "POST", f"/repair/runs/{run_id}/end", {"timed_out": True, "cancelled": False, "returncode": 124, "exited_seconds_ago": 0.3}, DISPATCHER)
            call(client, "outcome", "POST", f"/repair/runs/{run_id}/end", {"outcome": "success"}, DISPATCHER)
    keep(T + 1900, alive)
    call(client, "poll", "GET", "/repair/runs", headers=AGENT)
    call(client, "late-exit", "POST", "/repair/runs/run-lapse-0001/end", {"timed_out": True, "cancelled": False, "returncode": 124, "exited_seconds_ago": 400.0}, DISPATCHER)
    cursor = None
    while True:
        params = "?include_ended=true&limit=4" + ("" if cursor is None else "&cursor=" + cursor)
        page = call(client, "page", "GET", "/repair/runs" + params, headers=AGENT).json()
        cursor = page["next_cursor"]
        if cursor is None:
            break
    for run_id in reviewed:
        call(client, "read", "GET", f"/repair/runs/{run_id}", headers=AGENT)
    call(client, "projects", "GET", "/projects")
    call(client, "project", "GET", f"/projects/{p}")
    call(client, "settings", "GET", "/repair/settings")


def dump(path):
    conn = sqlite3.connect(path)
    try:
        tables = {}
        for (name,) in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name"):
            columns = [row[1] for row in conn.execute(f'PRAGMA table_info("{name}")')]
            rows = [list(row) for row in conn.execute(f'SELECT * FROM "{name}" ORDER BY rowid')]
            tables[name] = {"columns": columns, "rows": rows}
        return tables
    finally:
        conn.close()


Path(out).write_text(
    json.dumps(
        {
            "cairn": cairn.__file__,
            "calls": calls,
            "records": records,
            "databases": {name: dump(Path(work) / f"{name}.db") for name in ("script", "repair")},
        }
    ),
    encoding="utf-8",
)
"""
# The four fields a Phase 3 run view adds (spec 7.6), and their values on a run that a shadow-mode server with the slice
# at 600 s registered without a ceiling; the four keys GET /repair/settings appends, and their values in shadow mode.
RUN_VIEW_FIELDS = {"ceiling_seconds": None, "seal_margin_seconds": None, "applied_version": 1, "slice_seconds": 600}
APPENDED_SETTINGS = {
    "max_extensions_per_intent": 0,
    "apply_requested": False,
    "apply_blocked_by": None,
    "owner_code": "not_configured",
    "negative_audit": "off",
}


def _shadow_server(src: Path, work: Path) -> dict[str, Any]:
    """SHADOW_SERVER run by the tree whose cairn/src is `src`, in a process of its own; its report."""
    work.mkdir()
    (work / "server.py").write_text(SHADOW_SERVER, encoding="utf-8")
    home = work / "home"
    home.mkdir()
    env = {name: value for name, value in os.environ.items() if not name.startswith(("CAIRN_", "PYTHON"))}
    env.update(
        {
            "PYTHONPATH": str(src),
            "PYTHONDONTWRITEBYTECODE": "1",
            "HOME": str(home),
            "TZ": "UTC",
            **TOKEN_VARIABLES,
            repair_settings.SLICE_VARIABLE: "600",
        }
    )
    out = work / "report.json"
    script_file = Path(__file__).resolve().parent / "test_repair_server_script.py"
    result = subprocess.run(
        [sys.executable, str(work / "server.py"), str(out), str(script_file), str(work)],
        env=env,
        cwd=work,
        capture_output=True,
        text=True,
        timeout=600,
        check=False,
    )
    assert result.returncode == 0, result.stderr[-4000:]
    report = json.loads(out.read_text(encoding="utf-8"))
    assert Path(report["cairn"]).resolve().is_relative_to(src.resolve()), report["cairn"]
    return report


def _without_phase3_fields(value: Any, stripped: list[str]) -> Any:
    """`value` without the four fields of every run view in it and the poll's Negative Audit mode, each checked to
    hold its shadow-mode value; `stripped` gets one entry per run view.
    """
    if isinstance(value, list):
        return [_without_phase3_fields(item, stripped) for item in value]
    if not isinstance(value, dict):
        return value
    if "negative_audit" in value and "runs" in value:  # the poll's NA mode; shadow runs with NA off (spec NA 11)
        assert value["negative_audit"] == "off", value
        value = {key: item for key, item in value.items() if key != "negative_audit"}
    if {"run_id", "budget_seconds", "deadline_at", "version", "window"} <= set(value):
        assert {name: value.get(name, "missing") for name in RUN_VIEW_FIELDS} == RUN_VIEW_FIELDS, value
        stripped.append(value["run_id"])
        value = {key: item for key, item in value.items() if key not in RUN_VIEW_FIELDS}
    return {key: _without_phase3_fields(item, stripped) for key, item in value.items()}


# P3S22
def test_shadow_mode_answers_equal_phase2(tmp_path: Path) -> None:
    base_src = _base_tree(tmp_path / "base")
    base = _shadow_server(base_src, tmp_path / "base-run")
    tree = _shadow_server(REPO / "cairn" / "src", tmp_path / "tree-run")

    # The same calls, with the same statuses and bodies, but for Phase 3's additions (spec 2.2's table, row 2) and the
    # Negative Audit: the settings' five appended keys, the poll's NA mode, and the run views' four fields.
    assert [call[:2] for call in tree["calls"]] == [call[:2] for call in base["calls"]]
    stripped: list[str] = []
    settings_answers = 0
    for (label, _status, tree_text), (_label, _status, base_text) in zip(tree["calls"], base["calls"], strict=True):
        try:
            tree_body, base_body = json.loads(tree_text), json.loads(base_text)
        except ValueError:
            assert tree_text == base_text, label
            continue
        if label == "settings":
            assert list(tree_body)[-5:] == list(APPENDED_SETTINGS), tree_body
            assert {key: tree_body.pop(key) for key in APPENDED_SETTINGS} == APPENDED_SETTINGS
            settings_answers += 1
        tree_body = _without_phase3_fields(tree_body, stripped)
        assert json.dumps(tree_body) == json.dumps(base_body), (label, tree_text[:300], base_text[:300])
    assert settings_answers == 2 and len(stripped) > 50
    assert {"extend", "detach", "fallback", "long"} <= {label for label, *_rest in tree["calls"]}
    # The review answers are Phase 2's: shadow mode, never applied.
    reviews = [json.loads(text) for label, _status, text in tree["calls"] if label in ("extend", "replay", "detach")]
    assert [(answer["created"], answer["mode"], answer["applied"]) for answer in reviews] == [
        (True, "shadow", False),
        (False, "shadow", False),
        (True, "shadow", False),
    ]

    # The same log records of the server's loggers, the review line's literal mode=shadow applied=false included, and
    # no "repair issue texts" line at either start (nothing is marked).
    assert tree["records"] == base["records"]
    messages = [message for _name, _level, message in tree["records"]]
    assert sum("mode=shadow applied=false" in message for message in messages) == 5
    assert not [message for message in messages if message.startswith("repair issue texts")]

    # The same rows in every table of both databases, but for repair_runs' four columns: NULL, NULL, 1 and 600.
    for name in ("script", "repair"):
        tree_tables, base_tables = tree["databases"][name], base["databases"][name]
        # The tree adds the NA ledger as a new table; in shadow/watch nothing is written, so it is empty (spec NA 11).
        assert set(tree_tables) == set(base_tables) | {"negative_audits"}, name
        assert tree_tables["negative_audits"]["rows"] == [], name
        for table_name, base_table in base_tables.items():
            tree_table = tree_tables[table_name]
            if table_name != "repair_runs":
                assert tree_table == base_table, (name, table_name)
                continue
            assert tree_table["columns"] == [*base_table["columns"], *RUN_VIEW_FIELDS], name
            width = len(base_table["columns"])
            assert [row[:width] for row in tree_table["rows"]] == base_table["rows"], name
            assert all(row[width:] == list(RUN_VIEW_FIELDS.values()) for row in tree_table["rows"]), name
    assert len(base["databases"]["repair"]["repair_runs"]["rows"]) == 40
    shutil.rmtree(tmp_path / "base", ignore_errors=True)


# --------------------------------------------------------------------------- P3S5: the owner code on the switch and create

# An obviously fake wrong code (24 to 256 characters from 0x21-0x7E), never the owner's.
WRONG_CODE = "test-wrong-code-of-the-server-tests-0001"
WRONG = {repair_owner.OWNER_HEADER: WRONG_CODE}
CREATE_REPAIR = {"title": "t", "origin": "o", "goal": "g", "repair_enabled": True}
# Create bodies that never ask for Repair, so the owner check is skipped: today's SQL (spec 7.8).
PLAIN_BODIES = [
    {"title": "a", "origin": "o", "goal": "g"},
    {"title": "b", "origin": "o", "goal": "g", "repair_enabled": False},
]


def _plain_project(client: TestClient) -> str:
    """A project created without Repair (no owner code needed, spec 4.4): its id."""
    response = client.post("/projects", json={"title": "t", "origin": "o", "goal": "g"})
    assert response.status_code == 201, response.text
    return response.json()["project"]["id"]


def _repair_on(project_id: str) -> bool:
    return bool(table("projects", "WHERE id = ?", (project_id,))[0]["repair_enabled"])


# A subprocess that records, with a SQLite authorizer (as SV43 does), the SQL of a plain create on the Phase 2 head,
# so P3S5 can prove this tree's plain create runs exactly that SQL (spec 7.8). It imports only cairn, so it runs under
# the base commit's cairn/src, which has no owner check on create.
BASE_CREATE_TRACE = r"""
import json, sqlite3, sys
from pathlib import Path

from fastapi.testclient import TestClient

import cairn
from cairn.server import db
from cairn.server.app import app

database, out = sys.argv[1:3]
events = []
recording = [False]
last = [""]
_connect = sqlite3.connect


class Conn(sqlite3.Connection):
    def execute(self, sql, *a):
        last[0] = sql
        return super().execute(sql, *a)

    def authorize(self, action, arg1, arg2, *rest):
        if recording[0]:
            events.append([last[0], action, arg1, arg2])
        return sqlite3.SQLITE_OK


def connect(*a, **k):
    conn = _connect(*a, factory=Conn, **k)
    conn.set_authorizer(conn.authorize)
    return conn


db.configure(Path(database))
sqlite3.connect = connect
bodies = [
    {"title": "a", "origin": "o", "goal": "g"},
    {"title": "b", "origin": "o", "goal": "g", "repair_enabled": False},
]
answers = []
with TestClient(app) as client:
    for body in bodies:
        recording[0] = True
        response = client.post("/projects", json=body)
        recording[0] = False
        answers.append(response.status_code)
Path(out).write_text(
    json.dumps({"cairn": cairn.__file__, "events": events, "answers": answers}), encoding="utf-8"
)
"""


def _trace_here(monkeypatch: pytest.MonkeyPatch, client: TestClient, bodies: list[dict[str, Any]]) -> tuple[list, list]:
    """The SQL authorizer events (as SV43 records them, without the call index) and the statuses of each body's create
    on this tree, the server in apply mode with the owner code configured.
    """
    authz = _Authorizations()
    authz.install(monkeypatch)
    statuses = []
    for index, body in enumerate(bodies):
        authz.call = index
        statuses.append(client.post("/projects", json=body).status_code)
        authz.call = None
    return [list(event[1:]) for event in authz.events], statuses


def _switch_directions(tmp_path: Path) -> None:
    # Both directions of the switch, in apply mode with a code configured: 401 without the header and no write; 401 for
    # a wrong code and no write; 200 for the code, the column moved (spec 7.7; P3M15).
    with phase3_server(tmp_path, "apply") as client:
        project_id = _plain_project(client)
        path = f"/projects/{project_id}/repair"
        for enabled in (True, False, True):
            before = _repair_on(project_id)
            missing = client.put(path, json={"enabled": enabled})
            assert (missing.status_code, missing.json()) == (401, {"detail": repair_owner.CODE_REQUIRED})
            wrong = client.put(path, json={"enabled": enabled}, headers={repair_owner.OWNER_HEADER: WRONG_CODE})
            assert (wrong.status_code, wrong.json()) == (401, {"detail": repair_owner.CODE_NOT_ACCEPTED})
            assert _repair_on(project_id) == before  # a refused switch writes nothing
            accepted = client.put(path, json={"enabled": enabled}, headers=OWNER)
            assert (accepted.status_code, accepted.json()["repair_enabled"]) == (200, enabled)
            assert _repair_on(project_id) is enabled


def _create_row(tmp_path: Path) -> None:
    # Create with repair_enabled true: refused writes no row (counts before and after); the code writes it (P3M16).
    with phase3_server(tmp_path, "apply") as client:
        for headers, detail in (({}, repair_owner.CODE_REQUIRED), (WRONG, repair_owner.CODE_NOT_ACCEPTED)):
            before = len(table("projects"))
            refused = client.post("/projects", json=CREATE_REPAIR, headers=headers)
            assert (refused.status_code, refused.json()) == (401, {"detail": detail})
            assert len(table("projects")) == before  # no row
        before = len(table("projects"))
        created = client.post("/projects", json=CREATE_REPAIR, headers=OWNER)
        assert (created.status_code, created.json()["project"]["repair_enabled"]) == (201, True)
        assert len(table("projects")) == before + 1
        assert _repair_on(created.json()["project"]["id"]) is True


def _no_lock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # The owner check is create_project's first statement, before `with get_conn()`, so a refused create opens no
    # connection and never holds the write lock (spec 7.8; P3M42: the check inside get_conn would open one first).
    import cairn.server.routers.projects as projects_router

    db.configure(tmp_path / "cairn.db")
    configure_settings("apply")
    entered: list[bool] = []

    def failing_get_conn(*args: Any, **kwargs: Any) -> Any:
        entered.append(True)
        raise AssertionError("get_conn entered before the owner check returned")

    with TestClient(app, raise_server_exceptions=False) as client:
        monkeypatch.setattr(projects_router, "get_conn", failing_get_conn)
        for headers, detail in (({}, repair_owner.CODE_REQUIRED), (WRONG, repair_owner.CODE_NOT_ACCEPTED)):
            refused = client.post("/projects", json=CREATE_REPAIR, headers=headers)
            assert refused.status_code == 401, refused.text  # P3M42 would open the connection, then 500
            assert refused.json() == {"detail": detail}
        assert entered == []  # no connection opened before a refused create's owner check returned


def _plain_sql(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # A create without repair_enabled, or with false, runs exactly the Phase 2 head's SQL: its owner check is skipped,
    # so the authorizer trace equals the base commit's, recorded in a subprocess under its cairn/src (P3M58, P3M16).
    base_src = _base_tree(tmp_path / "base")
    db.configure(tmp_path / "cairn.db")
    configure_settings("apply")
    with TestClient(app) as client:
        tree_events, tree_statuses = _trace_here(monkeypatch, client, PLAIN_BODIES)
    assert tree_statuses == [201, 201]

    script = tmp_path / "base_create_trace.py"
    script.write_text(BASE_CREATE_TRACE, encoding="utf-8")
    out = tmp_path / "base_create_trace.json"
    home = tmp_path / "home-base-trace"
    home.mkdir()
    env = {name: value for name, value in os.environ.items() if not name.startswith(("CAIRN_", "PYTHON"))}
    env.update({"PYTHONPATH": str(base_src), "PYTHONDONTWRITEBYTECODE": "1", "HOME": str(home), "TZ": "UTC"})
    result = subprocess.run(
        [sys.executable, str(script), str(tmp_path / "base.db"), str(out)],
        env=env,
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )
    assert result.returncode == 0, result.stderr[-4000:]
    report = json.loads(out.read_text(encoding="utf-8"))
    assert Path(report["cairn"]).resolve().is_relative_to(base_src.resolve()), report["cairn"]
    assert report["answers"] == [201, 201]
    assert tree_events == report["events"]  # the plain create runs the Phase 2 head's SQL, event for event
    assert tree_events, "the authorizer recorded nothing"
    shutil.rmtree(tmp_path / "base", ignore_errors=True)


def _sv43_create(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # SV43's create with the switch on, sent here with a code: 401 and no SQL without the header; with the code, 201
    # and exactly SV43's one write of the switch, and no write of a repair table (spec 2.1 I1, 7.8).
    with phase3_server(tmp_path, "apply") as client:
        authz = _Authorizations()
        authz.install(monkeypatch)
        authz.call = 0
        refused = client.post("/projects", json=CREATE_REPAIR)
        authz.call = None
        assert (refused.status_code, refused.json()) == (401, {"detail": repair_owner.CODE_REQUIRED})
        assert [event for event in authz.events if event[0] == 0] == []  # a refused create runs no SQL
        authz.events.clear()
        authz.call = 1
        created = client.post("/projects", json=CREATE_REPAIR, headers=OWNER)
        authz.call = None
        assert created.status_code == 201, created.text
        writes = [
            event[1]
            for event in authz.events
            if event[2] == sqlite3.SQLITE_UPDATE and (event[3], event[4]) == ("projects", "repair_enabled")
        ]
        assert writes == ["UPDATE projects SET repair_enabled = 1 WHERE id = ?"]  # SV43's one write
        assert not [
            event
            for event in authz.events
            if event[2] in (sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE)
            and event[3] in ("repair_runs", "repair_reviews")
        ]


def _sv44_dropped(tmp_path: Path) -> None:
    # SV44's database, its repair tables dropped: the owner check reads no table, so create-with-Repair answers 201
    # with the code and the switch-off 200, and each is refused 401 without it (spec 2.1 I1, 4.4).
    db.configure(tmp_path / "cairn.db")
    with db.get_conn() as conn:
        conn.execute("DROP TABLE repair_reviews")
        conn.execute("DROP TABLE repair_runs")
    configure_settings("apply")
    with TestClient(app) as client:
        assert client.post("/projects", json=CREATE_REPAIR).status_code == 401
        created = client.post("/projects", json=CREATE_REPAIR, headers=OWNER)
        assert created.status_code == 201, created.text
        project_id = created.json()["project"]["id"]
        assert client.put(f"/projects/{project_id}/repair", json={"enabled": False}).status_code == 401
        assert client.put(f"/projects/{project_id}/repair", json={"enabled": False}, headers=OWNER).status_code == 200
    with closing(sqlite3.connect(str(tmp_path / "cairn.db"))) as conn:
        names = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert not {"repair_runs", "repair_reviews"} & names  # still dropped: the owner check made no table


def _sv8_export(tmp_path: Path) -> None:
    # SV8's export invariant with the owner code on the switch (spec 2.1 I1): the YAML and timeline export is unchanged
    # after the switch is turned on with the code and a run follows it.
    with phase3_server(tmp_path, "apply") as client:
        response = client.post(
            "/projects", json={"title": "export", "origin": "o", "goal": "g", "bootstrap_enabled": False}
        )
        assert response.status_code == 201, response.text
        project_id = response.json()["project"]["id"]
        for number in (1, 2):
            created = client.post(
                f"/projects/{project_id}/intents",
                json={"from": ["origin"], "description": f"d{number}", "creator": "reasoner", "worker": None},
            )
            assert created.status_code == 201, created.text

        claims = (("i001", "w1"), ("i002", "w2"))
        for intent_id, worker in claims:  # the intents claimed before the baseline export, as in SV8
            heartbeat(client, project_id, intent_id, worker)

        def export() -> tuple[bytes, bytes]:
            yaml_answer = client.get(f"/projects/{project_id}/export", params={"format": "yaml"})
            timeline = client.get(f"/projects/{project_id}/export", params={"format": "timeline"})
            assert yaml_answer.status_code == timeline.status_code == 200
            return yaml_answer.content, timeline.content

        before = export()
        # The switch, which set_switch sends without a header: 401 without the code, 200 with it.
        assert client.put(f"/projects/{project_id}/repair", json={"enabled": True}).status_code == 401
        assert client.put(f"/projects/{project_id}/repair", json={"enabled": True}, headers=OWNER).status_code == 200
        # The runs that follow it, as in SV8: the repair layer is invisible to the export.
        register(client, "run-0001", wrapper_body(project_id, "i001", "w1"))
        register(client, "run-0002", wrapper_body(project_id, "i002", "w2"))
        assert export() == before


# P3S5
@pytest.mark.parametrize("part", ["switch", "create_row", "no_lock", "plain_sql", "sv43", "sv44", "sv8"])
def test_owner_code_on_the_switch_and_on_create(part: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    if part == "switch":
        _switch_directions(tmp_path)
    elif part == "create_row":
        _create_row(tmp_path)
    elif part == "no_lock":
        _no_lock(tmp_path, monkeypatch)
    elif part == "plain_sql":
        _plain_sql(tmp_path, monkeypatch)
    elif part == "sv43":
        _sv43_create(tmp_path, monkeypatch)
    elif part == "sv44":
        _sv44_dropped(tmp_path)
    else:
        _sv8_export(tmp_path)


# --------------------------------------------------------------------------- P3S23: existing endpoints unchanged in apply mode

# The differential's base commit (pre-repair), as its own test names it; skipped when the checkout lacks it.
DIFFERENTIAL = REPO / "tools" / "repair-phase2" / "switch_off_differential.py"
DIFFERENTIAL_BASE_REV = "279d2df"
# A launcher used as the differential's --python: it adds apply mode and the owner code, which the base's children
# ignore and this tree's children apply, then execs the real interpreter (spec 17 P3S23 a). Its hash line is
# single-quoted, so the $ in it stays literal.
LAUNCHER_TEMPLATE = (
    "#!/bin/sh\n"
    "export CAIRN_REPAIR_AGENT_TOKEN='{agent}'\n"
    "export CAIRN_REPAIR_DISPATCHER_TOKEN='{dispatcher}'\n"
    "export CAIRN_REPAIR_APPLY=1\n"
    "export CAIRN_REPAIR_OWNER_CODE_HASH='{hash_line}'\n"
    "exec '{python}' \"$@\"\n"
)
# A snippet that starts this tree's app with its lifespan and reports GET /repair/settings, run through the launcher
# to prove it activates apply mode before the tool is trusted (spec 17 P3S23 a).
PRECHECK_SNIPPET = (
    "import json, sys\n"
    "from pathlib import Path\n"
    "from cairn.server import db\n"
    "db.DEFAULT_DB = Path(sys.argv[1])\n"
    "from fastapi.testclient import TestClient\n"
    "from cairn.server.app import app\n"
    "with TestClient(app) as client:\n"
    "    body = client.get('/repair/settings').json()\n"
    "print(json.dumps({k: body[k] for k in ('shadow', 'apply_blocked_by', 'owner_code', 'roles_configured')}))\n"
)


def _require_commit(rev: str) -> None:
    if shutil.which("git") is None:
        pytest.skip(f"no git to take the base commit {rev} with")
    found = subprocess.run(
        ["git", "-C", str(REPO), "rev-parse", "--verify", "--quiet", f"{rev}^{{commit}}"],
        capture_output=True,
        check=False,
    )
    if found.returncode != 0:
        pytest.skip(f"the differential's base commit {rev} is not in this checkout")


def _child_env(src: Path, home: Path) -> dict[str, str]:
    """The environment the differential builds for its children (switch_off_differential.py:453-461): the repair
    variables removed, the tree's src on PYTHONPATH.
    """
    env = {name: value for name, value in os.environ.items() if not name.startswith("CAIRN_REPAIR_")}
    env.update({"PYTHONPATH": str(src), "PYTHONDONTWRITEBYTECODE": "1", "TZ": "UTC", "HOME": str(home)})
    return env


def _differential(tmp_path: Path) -> None:
    if not DIFFERENTIAL.exists():
        pytest.skip("switch_off_differential.py is not in this checkout")
    _require_commit(DIFFERENTIAL_BASE_REV)
    launcher = tmp_path / "apply_launcher.sh"
    launcher.write_text(
        LAUNCHER_TEMPLATE.format(
            agent=AGENT_TOKEN, dispatcher=DISPATCHER_TOKEN, hash_line=OWNER_HASH_LINE, python=sys.executable
        ),
        encoding="utf-8",
    )
    launcher.chmod(0o755)

    # The launcher takes effect: run through it, this tree's app serves apply mode with the code ready.
    snippet = tmp_path / "precheck.py"
    snippet.write_text(PRECHECK_SNIPPET, encoding="utf-8")
    home = tmp_path / "home-precheck"
    home.mkdir()
    precheck = subprocess.run(
        [str(launcher), str(snippet), str(tmp_path / "precheck.db")],
        env=_child_env(REPO / "cairn" / "src", home),
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )
    assert precheck.returncode == 0, precheck.stderr[-4000:]
    reported = json.loads(precheck.stdout.strip().splitlines()[-1])
    assert reported == {
        "shadow": False,
        "apply_blocked_by": None,
        "owner_code": "ready",
        "roles_configured": {"agent": True, "dispatcher": True},
    }

    # Phase 2's tool, unchanged, with the launcher: this tree in apply mode against the base is still identical (P3M58).
    env = {name: value for name, value in os.environ.items() if not name.startswith("CAIRN_REPAIR_")}
    result = subprocess.run(
        [sys.executable, str(DIFFERENTIAL), "--python", str(launcher)],
        env=env,
        cwd=str(REPO),
        capture_output=True,
        text=True,
        timeout=600,
        check=False,
    )
    assert result.returncode == 0, result.stdout[-4000:] + "\n" + result.stderr[-4000:]
    assert "result: IDENTICAL" in result.stdout, result.stdout


def _agent_poll_and_refused_register(client: TestClient) -> None:
    """SV46's between-call repair activity (test_repair_server_existing.py:575-582): the agent polls and a register is
    refused, so the repair side is live during the apply-mode replay without touching a pre-existing table.
    """
    listed = client.get("/repair/runs", headers=AGENT)
    assert (listed.status_code, listed.json()["runs"]) == (200, [])
    refused = client.put("/repair/runs/run-0001", json=run_body("proj_001", "i002", "w1"), headers=DISPATCHER)
    assert refused.status_code >= 400


def _replay_script_here(
    folder: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    apply_mode: bool,
    between: Any = None,
) -> tuple[list, dict, list]:
    """Replay the existing-endpoint script on this tree, in Phase 2's state or in apply mode with the owner code, with
    SV43's authorizer installed. Returns the answers, the pre-existing rows and the authorizer events of each call.
    """
    folder.mkdir()
    path = folder / "cairn.db"
    authz = _Authorizations()
    with monkeypatch.context() as mp:
        mp.setattr(db, "_db_path", None)
        db.configure(path)
        repair.reset_memory()
        repair_auth.reset()
        if apply_mode:
            repair_auth.configure_tokens(AGENT_TOKEN, DISPATCHER_TOKEN)
            repair_settings.configure(apply=True, owner_code_hash=OWNER_HASH_LINE)
        clock = script_clock(mp)
        with TestClient(app, raise_server_exceptions=False) as client:
            if apply_mode:
                settings = client.get("/repair/settings").json()
                assert (settings["shadow"], settings["apply_blocked_by"], settings["owner_code"]) == (
                    False,
                    None,
                    "ready",
                )
            authz.install(mp)

            def before(index: int, call: Any) -> None:
                authz.call = index

            def after(index: int, call: Any) -> None:
                authz.call = None
                if between is not None:
                    between(client)

            answers = run_script(client, clock, before=before, after=after)
            rows = pre_existing_rows(path)
        repair.reset_memory()
        repair_auth.reset()
    return answers, rows, authz.events


def _script_replay(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # The existing-endpoint script replayed twice on this tree, as SV46 does: in Phase 2's state, then in apply mode
    # with the owner code and SV46's repair activity between the calls. Every answer, every pre-existing row and every
    # authorizer event of each script call is equal, so apply mode and the code change no existing endpoint (P3M58).
    phase2_answers, phase2_rows, phase2_events = _replay_script_here(tmp_path / "phase2", monkeypatch, apply_mode=False)
    apply_answers, apply_rows, apply_events = _replay_script_here(
        tmp_path / "apply", monkeypatch, apply_mode=True, between=_agent_poll_and_refused_register
    )
    calls = sum(1 for step in SCRIPT if isinstance(step, Call))
    assert len(phase2_answers) == calls and apply_answers == phase2_answers
    assert apply_rows == phase2_rows
    assert apply_events == phase2_events
    assert phase2_events, "the authorizer recorded nothing"


# P3S23
@pytest.mark.parametrize("part", ["differential", "script"])
def test_existing_endpoints_unchanged_in_apply_mode(part: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    if part == "differential":
        _differential(tmp_path)
    else:
        _script_replay(tmp_path, monkeypatch)
