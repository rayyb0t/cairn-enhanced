# Negative Audit (v1) — design spec

Status: v1, additive layer on top of Repair. Branch `claude/confident-rubin-nuj696`.

## 0. Purpose

Cairn intents conclude. Some conclude **"nothing found"** — a negative. A negative is only
trustworthy if the search that produced it was *earned*: wide enough and real enough. The
Negative Audit periodically re-examines concluded intents and, when a negative looks
**unearned** (the run under-covered the space), attaches one advisory **hint** — "suspected —
not final" plus the gap — so the "nothing" is not trusted blindly.

This is the "verify negatives" counterpart to Repair's "verify completions". It reuses Repair's
switches, gating, transcript pipeline, AI reviewer transport, and issue surface. It **adds no new
runs**, changes no finding, and **never touches core Cairn logic**.

Relationship to Repair: NA is gated by, and inert without, the Repair switches. It is *not* a new
parallel system; it is a second consumer of the Repair infrastructure.

## 1. Invariants (non-negotiable)

- **I1 — Core untouched.** No change to core Cairn tables (`projects`, `facts`, `intents`,
  `intent_sources`, `hints`, counters), to the core explore→conclude write path
  (`routers/intents.py` conclude, `dispatcher/tasks/*`, `dispatcher/contracts.py`,
  `dispatcher/output_parser.py`), to core prompts, or to any existing endpoint's request/response
  bytes. Proven by the switch-off differential (§12).
- **I2 — Additive only.** All new state is NA-owned tables/columns; all new endpoints are under the
  existing `/repair/*` router; all new agent code is new modules. Existing repair request/response
  bytes (incl. the reviewer `request_body`) stay byte-identical for the continue/extend/detach path.
- **I3 — Inert when off.** With Repair off (no `repair:` section / per-project switch off / apply
  not enabled / NA sub-flag off), NA does nothing: no sweep work, no reads, no writes. Same
  "switch-off = inert" property as Repair.
- **I4 — Advisory only, no work started.** NA never starts a run, re-queues, extends, detaches, or
  edits a fact/intent/conclusion. Its only output is an `intent_issues` row (a UI badge) plus its
  own ledger row.
- **I5 — No text classification by rule.** NA never decides "negative vs finding" or "earned vs
  unearned" by keyword/regex/substring on worker output. Structural steps read **counts and graph
  shape only**; all semantic judgement is the AI judge's (which may read text — that is judgement,
  not a rule). Rationale: robustness + the owner's "no fragile parsing" rule.
- **I6 — No deterministic narrowing.** Every concluded intent in a switched-on project is
  *eligible* for judgement. Structural signals set **order**, never exclude. An intent is only ever
  removed from the pool by being judged (N=1) — never by a heuristic deciding it is "not worth it".
- **I7 — Precision bias.** The judge flags only when fairly confident the negative was
  under-covered; when unsure, or when it cannot see what the run tried, it stays quiet.
- **I8 — Bounded output.** Caps (§7) make the worst case ever **2 open advisory flags
  system-wide**. One judgement per sweep cycle, slot-gated.
- **I9 — Safe tests only.** Synthetic data, fake keys, loopback stand-in reviewers only. Never
  contact a real model provider. No model identifiers in any repo file (wire-format names like
  `anthropic_messages` and CLI names `claudecode`/`codex`/`pi`/`mock` are allowed; marketing model
  names are not).

## 2. Gates & settings

NA rides the three existing Repair gates and adds one sub-flag of its own.

- **Server apply-mode** (`repair_settings.current().apply_mode`, env `CAIRN_REPAIR_APPLY`). NA
  *live* (writing) requires `apply_mode` true, exactly as extend does. In shadow, NA is watch-only.
- **NA sub-flag** — a new additive field on `RepairSettings`, read once in
  `repair_settings.load()/_install()` from env, with two steps: **off** (default) and **watch** and
  **live**. Proposed env: `CAIRN_REPAIR_NEGATIVE_AUDIT` ∈ {unset/`0`=off, `watch`, `live`}. `live`
  additionally requires `apply_mode` true (if `live` is requested without apply-mode, NA runs
  `watch`, mirroring the `apply_blocked_by` pattern). Surfaced on `RepairSettingsView` /
  `GET /repair/settings` and carried to the agent in the `list_runs` answer the same way `shadow`
  and `slice_seconds` are (routers/repair.py list_runs answer).
- **Per-project switch** — reuse `projects.repair_enabled` (`services.project_repair_enabled`). NA
  only considers intents of projects with the switch on.
- **Owner-code** — reuse `repair_owner.require_owner`. Add one new endpoint name to
  `repair_owner.ENDPOINTS` (e.g. `projects.negative_audit`) for the owner-only **clear** action
  (§8). Gather/judge/write-hint use the agent token (`require_agent`), like the review path.

**Watch vs live:**
- **watch** (dry-run / canary): the sweep gathers, orders, judges, and emits a structured
  *log line* of what it *would* flag. It writes **nothing** to any database — no ledger row, no
  issue. Re-judgement within a process is avoided with an in-memory seen-set (like the agent
  loop's `_done`). Flipping to live later therefore starts with a clean slate.
- **live**: the sweep writes a durable NA ledger row for each judged intent (the N=1 record) and,
  for an unearned negative, one `intent_issues` hint row, under the caps.

## 3. Data model

### 3.1 New NA-owned table (additive, `CREATE TABLE IF NOT EXISTS` in `db.py` SCHEMA)

```
CREATE TABLE IF NOT EXISTS negative_audits (
  project_id  TEXT    NOT NULL,
  intent_id   TEXT    NOT NULL,
  state       TEXT    NOT NULL,   -- 'earned' | 'inconclusive' | 'hinted' | 'cleared'
  verdict     TEXT,               -- short judge verdict code (e.g. 'earned','unearned','inconclusive','positive')
  gap         TEXT,               -- the gap note (set when hinted); mirrored into the issue detail
  issue_id    INTEGER,            -- intent_issues.id of the written hint (NULL unless hinted)
  run_id      TEXT,               -- repair_runs.run_id whose transcript was judged (NULL if none)
  mode        TEXT    NOT NULL,   -- 'live' (watch writes nothing here)
  created_at  TEXT    NOT NULL,
  updated_at  TEXT    NOT NULL,
  PRIMARY KEY (project_id, intent_id),
  FOREIGN KEY (intent_id, project_id) REFERENCES intents(id, project_id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS negative_audits_open ON negative_audits(project_id, state);
```

- **N=1** = presence of a `(project_id, intent_id)` row. Gather excludes any intent already present.
- **Open-hint slot** = a row with `state='hinted'`. Caps count these (§7). `cleared` frees the slot
  but the row stays (so N=1 still holds — a cleared intent is not re-audited).
- Table is added to the differential harness allow-list (§12), and its FK cascade taught to the
  harness's `_expected_repetitions`.

### 3.2 Hint surface — new `intent_issues` kind

- The hint is an `intent_issues` row via the existing best-effort
  `services.record_intent_issue(project_id, intent_id, kind, detail, now, run_id=...)` path. Kind:
  **`negative_audit`**. Detail (shallow JSON): `{"verdict": "suspected", "gap": "<short note>"}`.
- Renders automatically: the UI badge/tooltip/detail-panel are generic over `issue.kind`
  (`issueTitle`/`issueLines` fall through for unknown kinds). **Visible to all project users**
  (the owner-code text-hiding is keyed strictly on `kind === 'repair_review'`, so a `negative_audit`
  kind is never hidden). Optional polish: a leading `if (issue.kind==='negative_audit')` branch for
  a nicer "Suspected — not final" heading and a distinct badge colour (additive; the fallthrough
  already renders it).
- **Never** use the core `hints` table (it feeds worker prompts + the YAML export → core behaviour).

## 4. Gather (server, read-only, new `/repair/*` endpoint)

New `GET /repair/negative-audit/candidates` (agent-token gated; returns `[]` unless NA is
watch/live and the project list is non-empty). Read-only; never changes an existing endpoint.

For each active, `repair_enabled` project, enumerate **candidate intents**:
- `concluded` (`to_fact_id IS NOT NULL`), excluding the completion intent (`to_fact_id = 'goal'`)
  and seed facts (`origin`/`goal`);
- **not already audited** (no `negative_audits` row);
- with **structural ordering proxies only** (no text): `downstream_count` =
  `COUNT(intent_sources WHERE fact_id = <this intent's to_fact_id>)` (0 ⇒ the produced fact is a
  graph **leaf** — more likely a dead-end negative); `has_transcript` = whether a transcript copy
  exists for the intent's `run_id` (via `repair_runs_by_intent`); `age`.

The endpoint returns the candidate list with these proxies + the goal (`intent.description`),
the scope (`intent.from` source-fact ids), the produced-fact id, and the `run_id`. It does **not**
classify negative-ness (that is the judge's job, §6).

## 5. Order & pick (agent)

The agent ranks candidates across all eligible projects by **suspicion** (ordering only, per I6):
leaf (`downstream_count == 0`) first, then thinner/older. It then picks the **single** top
candidate whose project has a free per-project slot and for which the global slot is free (§7). One
pick per cycle.

## 6. Judge (agent — reuse the reviewer transport)

New modules `judge_prompt.py` + `judge_decision.py`, mirroring `prompt.py` / `decision.py`. The
model call reuses `model.Reviewer.call` + `build_model_client` + `settings.reviewers[0]` + the
existing reviewer **pin** + `max_tokens` default (16384) + all HTTPS gating, unchanged. The only
touch to shared `model.py` is to let `request_body` accept the judge prompt funcs + schema (a new
param with the existing behaviour as default, OR a sibling `judge_request_body`); the
continue/extend/detach bytes must stay identical (pinned by a test, §12).

**Inputs** (assembled from the gather result + the transcript pipeline):
- **goal** = `intent.description`;
- **scope** = the intent's source facts' text (`facts_for_run` / run view `intent.from`);
- **conclusion** = the produced fact's `description` (what the intent concluded);
- **what it tried** = a bounded slice of the run's tool calls from the final transcript copy
  (`read_copy → parse_transcript`, then a header with the call/message counts plus the tool-call lines
  — tool, command/target, status/exit, a short output head — up to a char budget) for the intent's
  `run_id`, **if a copy exists**. (Not `build_digest`: that frames a *live* review and needs a
  `ReviewContext` with the live window/budget/elapsed the concluded run no longer has.)

Every input above is untrusted run/target content, so each is passed through `digest.clean_text` — the
§9.6 redaction + neutralisation the review digest uses (NFKC, unwanted-character strip, exact-secret
redaction, angle-bracket and chat-template control-token white-bracketing, fence-lookalike and pattern
redaction) — before it enters the judge prompt, and a fresh nonce wraps the untrusted block. The judge
thus has the reviewer's exact hardening; NA adds no weaker text path to a (possibly local) model.

**Decision** (`judge_decision` schema):
- `is_negative` (bool): did the conclusion report "nothing found" vs a real finding? (judgement,
  reading the conclusion text — allowed under I5);
- `verdict` ∈ {`earned`, `unearned`, `inconclusive`};
- `gap` (string, required iff `unearned`): the specific coverage gap, naming untried
  approaches / shallow attempts / a too-narrow declared scope (breadth, depth, scope-challenge);
- `confidence` + short `reason`.

**Mapping / precision bias (I7):**
- a real finding (`is_negative=false`) → `verdict=earned` (nothing to flag — "trust positives");
- a negative with adequate coverage → `earned`;
- a negative clearly under-covered **and** `confidence` high → `unearned` (+`gap`);
- a negative where the judge **cannot see what was tried** (no transcript) → at most a
  scope-challenge, and under precision bias normally `inconclusive` (stay quiet);
- any uncertainty → `earned`/`inconclusive`, never `unearned`.

Ledger state: `unearned → 'hinted'`; `earned → 'earned'`; `inconclusive → 'inconclusive'`.

## 7. Write-back (server, new `/repair/*` endpoint, gated) + caps

New `POST /repair/negative-audit/result` (agent-token gated; refuses unless NA `live` + apply-mode
+ project switch on). Body: `{project_id, intent_id, run_id, verdict, is_negative, gap}`. All
writes happen inside one `immediate_transaction()` (BEGIN IMMEDIATE), mirroring `apply_step`'s
atomic global-cap pattern. Order inside the transaction:

1. Re-check gates (apply-mode, project switch) and **N=1** (no existing `negative_audits` row);
   if violated, no-op.
2. If `verdict=unearned`, enforce caps atomically:
   - **per-intent N=1** — step 1 covers it;
   - **per-project ≤1 open** — `COUNT(negative_audits WHERE project_id=? AND state='hinted') == 0`;
   - **global ≤2 open** — `COUNT(negative_audits WHERE state='hinted') < 2`.
   If a cap is hit, record the intent as `earned`/`inconclusive` instead (do **not** flag) so N=1
   still advances and the pool drains — the intent is simply not hinted this round. (Simplement: it
   will not be re-judged; a cap miss means "someone else holds the slot", acceptable for v1.)
3. Write the `negative_audits` ledger row (always, in live): `state` per the mapping, `mode='live'`.
4. If `hinted`, also insert the `intent_issues` row (kind `negative_audit`, detail `{verdict, gap}`)
   via `record_intent_issue`, and store its `issue_id` in the ledger row.

Watch mode never calls this endpoint (it only logs).

## 8. Clear / dismiss (owner-gated)

New `POST /repair/negative-audit/clear` (owner-gated via `require_owner('projects.negative_audit')`).
Body `{project_id, intent_id}`. In one transaction: set the `negative_audits` row `state='cleared'`
and delete the linked `intent_issues` row (badge disappears). This **frees** the per-project and
global slots; the next sweep can fill them. N=1 is preserved (the cleared row remains, so the
intent is never re-audited). The UI exposes this as a small owner action on the hint (reusing the
owner-code modal already present for repair).

## 9. Sweep cadence (agent)

The ~15-min sweep lives in the **repair-agent poll loop** (`loop.py`), where the reviewers/model
clients already are. Reuse the existing `poll_once` cadence + `max_concurrent_reviews` semaphore +
`_done`/`_in_flight` de-dup + `forget`. Add a coarse **~15-min monotonic gate** so NA runs at most
once per ~15 min regardless of the (shorter) poll interval. Each NA tick: call the candidates
endpoint, order, pick one under the caps, judge, and (live) POST the result / (watch) log it. One
judgement per tick; if no slot is free, the tick is a cheap no-op. The dispatcher core loop and
`scheduler/loop.py` are **not** touched; if NA lives partly in the housekeeping daemon it attaches
only via the existing `start_repair_side` seam, never inside `DispatcherLoop.run`.

## 10. UI

No core UI change required. The `negative_audit` issue kind renders through the existing generic
issue path (badge on the produced fact's node, tooltip, "Issues" block) and is visible to all.
Optional additive polish (own branch in `issueTitle`/`issueLines`, distinct badge colour, owner
clear button) — none of it edits existing finding rendering.

## 11. Inert-when-off (exact)

- No `repair:` section → nothing under `cairn.dispatcher.repair` imported; NA sweep never starts.
- Repair agent not running / NA sub-flag off → no candidates endpoint calls, no judge, no writes.
- Project switch off → project's intents never enumerated; endpoints refuse.
- apply-mode off → NA at most `watch` (logs only, zero DB writes).
- Server with NA off → `GET /repair/negative-audit/candidates` returns `[]`; the write/clear
  endpoints refuse. Core endpoints and bytes unchanged.

## 12. Verification plan

- **V1 — switch-off differential** (`tools/repair-phase2/switch_off_differential.py`, base
  `279d2df`): must stay **IDENTICAL**. Extend only the harness allow-list — add `negative_audits`
  to `REPAIR_TABLES` and teach `_expected_repetitions` its FK cascade from `intents`. This edits a
  *proof tool* (test harness), not core. Add a self-test fault proving the tool still catches a real
  core change.
- **V2 — NA-off writes nothing to core**: an SV43-style SQLite-authorizer assertion that with NA
  off a full server script issues zero writes to core tables and zero `negative_audits` writes.
- **V3 — request_body unchanged**: a test pinning the continue/extend/detach request bytes
  byte-identical before/after the `model.py` judge parametrisation.
- **V4 — unit tests** (new NA test files): gather enumeration + proxies; order; caps (N=1,
  per-project ≤1, global ≤2, in one transaction under contention); watch writes nothing;
  live earned vs hinted; clear frees slots; no-transcript → inconclusive; judge decision validation
  + `InvalidOutputError` fallback (mirror `decision.py`). Fake keys / loopback reviewer only.
- **V5 — manual named mutants** (NA-prefixed IDs, e.g. `NAM1..`): each mutant killed by a named
  test, following the repair convention (no mutmut tool).
- **V6 — lint**: `ruff check --config tools/repair-phase0/ruff.toml` over new code; ship an NA
  `ruff.toml` mirroring the phase-0 rule set in the NA tool dir.
- **V7 — full suites** (`cairn` + `repair-agent`) green; the Phase-3 Docker suite unaffected.

## 13. Security

- Judge calls go through the pinned reviewer with the existing HTTPS gating (`NoRedirectSession`,
  `trust_env=False`, https-only CA, `url_problem`); `reviewer_pinned` already covers judge calls
  since they share `reviewers[0]`. An NA hint never drives apply/extend, so `reviewer_pinned` is not
  even a gate for it.
- Owner-code required for `clear`. Gather/judge/write use the agent token.
- Hint text is operational (coverage gaps) and visible to all project users by decision; it is
  excluded from the worker-facing export (it is an `intent_issues` row, not a `hints` row), so it
  never changes what workers see.
- Tests: synthetic only, fake keys, loopback stand-in reviewer, never a real provider; no user PII;
  no model identifiers committed.

## 14. Deferred (not in v1)

- Re-opening an ended intent / starting a new run from a hint (v1 only flags).
- Structured per-intent "declared list" set-math (Cairn has no structured scope; the judge reads
  source facts as prose grounding instead).
- Broadening transcript retention to negatives with no copy (repair-off-at-runtime, mock CLI,
  budget < 350s) — a repair-layer-only change if ever wanted; for now those are `inconclusive`.
- Explicit blocked-run detection as a separate signal (a blocked run shows as thin coverage and is
  caught by the coverage judge anyway).

## 15. Component → file map (build order)

1. **Server schema + settings**: `db.py` (new table + migration), `repair_settings.py` (NA sub-flag
   field + load), `repair_models.py` (settings view field; candidate/result models),
   `repair_owner.py` (new endpoint name).
2. **Server endpoints**: `routers/repair.py` (candidates GET, result POST, clear POST) + `repair.py`
   (gather query, write-back + caps in `immediate_transaction`, clear) + `services.py` (reuse
   `record_intent_issue`); carry NA flag in the `list_runs` answer.
3. **Agent judge**: `judge_prompt.py`, `judge_decision.py`, `model.py` `request_body` param (default
   unchanged), reuse `Reviewer.call` + digest pipeline.
4. **Agent sweep**: `loop.py` ~15-min gate + candidates/judge/result wiring; dispatcher client
   method(s) if the dispatcher side participates.
5. **UI (optional polish)**: `static/index.html` `negative_audit` branch + clear button.
6. **Tooling/tests**: new NA tool dir (`ruff.toml`, any report helper), differential allow-list
   edit + self-test, V2–V7 tests.

## 16. Test ID catalog (to be filled during build)

`NAU*` unit (server), `NAJ*` judge, `NAC*` caps/concurrency, `NAW*` watch-vs-live, `NAX*`
cross-component, `NAD*` differential/inert, `NAM*` mutants. Each pins one behaviour and is named in
the test that documents it.
