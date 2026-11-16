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

The server fixture is Phase 2's (both role tokens, the clock frozen) with Phase 3's settings configured before the app
starts, which its lifespan then keeps: shadow mode without an owner code, or apply mode with one (spec 17). Projects are
created and switched with the owner code, which the server checks from build step 5 on and ignores before. Until build
step 4 brings the apply step, an extension is made directly in the table, by the UPDATE of a grant (spec 7.2), and a
grant also marks the review's stored detail and issue as the apply step marks them (spec 6.4). Every owner code and
token here is an obviously fake one, never printed; no test writes a hash file.
"""

from __future__ import annotations

import contextlib
import io
import json
import logging
import os
import shutil
import sqlite3
import subprocess
import sys
import tarfile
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
    put_run,
    records,
    repair_lines,
    review_body,
    run_body,
    table,
    validation_locs,
)

from cairn.server import db, repair, repair_auth, repair_owner, repair_settings
from cairn.server.app import app
from cairn.server.models import IntentIssue
from cairn.server.repair_models import (
    RepairSettingsView,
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
    """An extension as the apply step grants it (spec 7.2, its UPDATE), made directly in the table until build step 4:
    the deadline one slice later, the run's own slice, and the version and slices_used one higher.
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
BASE_REV = "7cdff8b"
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

    # Every row is intact; each run gains NULL, NULL, applied_version 1, NULL.
    rows = _rows(path)
    assert set(rows) == set(before)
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
        keep_alive(api, clock, claims, OPENS + 2)
        for run_id in ("run-0001", "run-0002"):
            response = post_review(api, run_id, review_body(OPENS + 2))
            assert response.status_code == 201, response.text
        keep_alive(api, clock, claims, OPENS + 10)
        for run_id in ("run-0001", "run-0002"):
            extend_in_table(run_id, OPENS + 10)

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
    writes its result into both (spec 7.2, 6.4): directly in the tables until build step 4.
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
    """An extend granted as the apply step grants it, until build step 4 brings that step: the grant's UPDATE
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

        # An extend granted (in the table until build step 4): the sync answers the new deadline and version, and the
        # extension stays granted until the dispatcher reports that version written. Then applied_version takes it,
        # and the extension reads applied, in the review's stored detail and in its issue, from the sync that wrote it.
        keep_alive(api, clock, claims, OPENS + 2)
        for run_id in ("run-0001", "run-0004"):
            response = post_review(api, run_id, review_body(OPENS + 2))
            assert response.status_code == 201, response.text
        keep_alive(api, clock, claims, OPENS + 10)
        for run_id in ("run-0001", "run-0004"):
            grant_in_table(run_id, OPENS + 10)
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
        extend = review_body(OPENS + 2, review_id="rv-extend-0123456789")
        for run_id, body in (("run-0002", continued), ("run-0003", extend)):
            response = post_review(api, run_id, body)
            assert response.status_code == 201, response.text

        # Before the current window's cut-off, by the server's clock: 409 too_early, with the time left and the cut-off;
        # nothing changes.
        stored = table("repair_runs")
        detail = coded(seal(api, "run-0001", 1), 409, "too_early")
        assert {key: value for key, value in detail.items() if key != "message"} == {
            "code": "too_early",
            "remaining_seconds": BUDGET - (OPENS + 2),
            "review_accept_until": at(ACCEPT_UNTIL),
        }
        assert table("repair_runs") == stored

        # The extension (in the table until build step 4): window 2 of run-0003 is its current window, never
        # reviewable, so before any seal a review of it gets 409 not_reviewable.
        keep_alive(api, clock, claims, OPENS + 10)
        grant_in_table("run-0003", OPENS + 10)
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
            body = review_body(OPENS + 2, decision="continue" if name == "continue" else "extend")
            response = post_review(api, runs[name], body)
            assert response.status_code == 201, response.text
        keep(OPENS + 10)
        refused = {"mode": "apply", "applied": False, "apply_status": "refused", "refused_by": "limit_extended_runs"}
        mark_review(runs["refused"], OPENS + 10, refused)
        granted = [name for name in STATUS_RUNS if name not in ("refused", "continue")]
        for name in granted:
            grant_in_table(runs[name], OPENS + 10)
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
        response = post_review(api, "run-0004", review_body(OPENS + 2))
        assert response.status_code == 201, response.text
        keep_alive(api, clock, claims, OPENS + 10)
        grant_in_table("run-0004", OPENS + 10)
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
    # ENDPOINTS holds both names, which each route declares as its check (spec 7, 7.10).
    names = {"runs.list", "runs.get", "runs.review", "runs.register", "runs.end", "runs.sync", "runs.seal"}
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

# GET /repair/settings' keys in spec 7.6's order: Phase 2's ten, then Phase 3's four.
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
        response = post_review(api, "run-0004", review_body(OPENS + 2, review_id="rv-extend-in-table-0123456789"))
        assert response.status_code == 201, response.text
        keep_alive(api, clock, claims, OPENS + 10)
        grant_in_table("run-0004", OPENS + 10)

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
