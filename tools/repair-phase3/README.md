# Repair layer, Phase 3 (apply mode): runbook

Phase 3 adds one applied decision on top of the Phase 2 shadow layer: **extend**. In apply mode, a run
the reviewer judges productive gets one more slice of time (900 s by default) instead of being stopped
and summarised mid-step. Everything else is Phase 2: every project's switch is off by default, each
switched-on run is still registered, copied, redacted and reviewed once in its 75–80% window, and with
apply mode off the code behaves exactly as Phase 2, with a project's switch off exactly as Cairn does
today.

This runbook starts from a **working Phase 2 deployment**, set up and verified by
`tools/repair-phase2/README.md` (tokens, the `cairn-repair` user or its container, the copy root, the
reviewer pin of R3). Read that runbook first; this one only adds what apply mode needs. It follows the
same two deployments:

- **Host install (local mode).** The server and the dispatcher run on your machine as you, and the agent
  runs as its own user. Follow the **Host** parts. This is the path on Kali with Claude Code explore and
  reason workers signed in with your account. Read **What you accept in local mode** below before you turn
  apply mode on: in local mode the owner code stops other users' HTTP callers, not a worker running as you.
- **Compose.** The server, the dispatcher and the agent run in containers. Follow the **Compose** parts.
  Read **What you accept in container mode** below: worker containers share the host's network, so a worker
  that uses its sudo can read and inject repair traffic.

Run every command from the root of your checkout (`~/cairn`, that is `/home/<you>/cairn`; replace `<you>`
or adjust the paths to yours).

**One new file, no existing file changes.** Phase 3 adds a Compose override, `docker-compose.repair-apply.yaml`,
on top of Phase 2's two files. The server's apply switch, `CAIRN_REPAIR_APPLY=1`, the owner-code hash file,
and the dispatcher's opt-in, `CAIRN_DISPATCH_REPAIR_APPLY=1`, are the only new settings.

**"Phase 2's two files" and "the three files."** Throughout this runbook, *Phase 2's two files* means
`-f docker-compose.yaml -f docker-compose.repair.yaml`, and *the three files* means those two plus
`-f docker-compose.repair-apply.yaml`. Both stand for your deployment's whole set: if you use an override
of your own — such as one that mounts a reviewer's CA file into `cairn-repair`
(`tools/repair-phase2/README.md`, Compose notes) — name it on every command too, **after** these files. An
explicit `-f` list takes the place of `COMPOSE_FILE`, so once you add a file you must name it on every later
command, single-service `up`s and `--build`s included (see **Replacing the owner code** and **Accepting a
reviewer change** below).

---

## 1. Install the Phase 3 code

Phase 3's modules load only when a switched-on project is first dispatched, after the Phase 2 modules the
dispatcher loaded at its start. A dispatcher that is still running when you check out the new code would run
Phase 3's modules beside Phase 2's, and when they do not fit together every switched-on project falls back to
today's plain task, without registration or review, until a restart. A dispatcher still on Phase 2 code also
registers its runs without a ceiling, so every extend is refused `not_on_wrapper_path`. So install the code
first, with nothing dispatching on the old code.

### Host

0. **Stop the dispatcher** (Ctrl-C, which waits for its running tasks to end — mind the length, as a restart,
   below), then check out the Phase 3 code in your Cairn folder. Do not start anything yet: steps 2 and 3
   make the owner code and start the server and the dispatcher on the new code, and step 5 deploys the
   agent's build. Never check out while the dispatcher runs.

### Compose

0. **Rebuild and restart in shadow mode, with Phase 2's two files**, when no run is in flight (see the
   restart note in step 3): check out the Phase 3 code, then

   ```bash
   docker compose -f docker-compose.yaml -f docker-compose.repair.yaml up -d --build
   ```

   as Phase 2's runbook starts them. Without `--build` a Phase 2 deployment keeps running its Phase 2 images:
   each service names an `image:` beside its `build:`, and Compose builds only a missing image. After this the
   server, the dispatcher and the agent run the Phase 3 code, still in shadow mode (no apply override yet).

---

## 2. Make the owner code

The owner code guards the Repair switch, create-with-Repair and the new review-details endpoint (spec §4.4).
It is never stored or logged in clear: Cairn keeps only its slow PBKDF2 hash, in a file you place. The
command that makes a code prints the code once to your terminal and writes only the hash line; **make it as
yourself, never with sudo**, and never let the command write the code into a file.

### Host

1. Make the hash as yourself, then install a root-owned copy:

   ```bash
   uv run --project cairn python -m cairn.server.repair_owner new > owner-code.hash
   sudo install -d -m 0755 /etc/cairn && \
     sudo install -m 0644 -o root -g root owner-code.hash /etc/cairn/owner-code.hash && \
     rm owner-code.hash
   ```

   The file gets the hash line only; the code shows on the terminal — keep it in your password manager, never
   in a file in the Cairn folder. The `&&` chain means `rm owner-code.hash` runs only after both `install`
   commands succeed: if `sudo` fails, the hash is still in `owner-code.hash` and the code is the one you
   saved, so repeat only the `install` line. Then check:

   ```bash
   test "$(grep -c '' /etc/cairn/owner-code.hash)" = 1 && echo "one line" || echo "NOT one line"
   head -c 14 /etc/cairn/owner-code.hash   # must print: pbkdf2_sha256$
   ```

   `grep -c ''` counts lines, including a last line with no newline. Exactly one line starting with
   `pbkdf2_sha256$` means the code was made. An empty file means the command failed (its error shows on the
   terminal; is the checkout done?): make a new code. Root owns the installed file, so a worker running as you
   can read the hash but not replace it (it can still start a server of its own with another hash — see **What
   you accept in local mode**).

   The command refuses, printing no code, if it runs as root outside a container (so `sudo uv run …` would
   fail, because it runs your checkout as root), or if its standard output and standard error are the same
   file (as under `2>&1`), so the code cannot land in the file that receives the hash. Run it as yourself,
   redirecting standard output alone.

### Compose

1. Make the hash **in the running server**, so the host needs only `docker compose`. Always an `exec`, never
   a `run`: a `run` makes a new container whose output — the code among it — the Docker daemon keeps in its
   logs; an exec's output goes only to your terminal. `-T` keeps Compose from giving the command a
   pseudo-terminal, which the command refuses. Redirect **standard output alone** — never add `2>&1`, `&>` or
   `|&`, which write the code into the file, because the exec gives the command two pipes and its same-file
   refusal cannot see what you do with them on the client side.

   ```bash
   docker compose -f docker-compose.yaml -f docker-compose.repair.yaml exec -T cairn-server \
     uv run python -m cairn.server.repair_owner new > secrets/owner-code.hash
   ```

   (`secrets/` is already git-ignored.) Then check the file:

   ```bash
   test "$(grep -c '' secrets/owner-code.hash)" = 1 && echo "one line" || echo "NOT one line"
   head -c 14 secrets/owner-code.hash   # must print: pbkdf2_sha256$
   ```

   An **empty** file means the exec failed (the server is not running, or runs an image without the Phase 3
   code): delete it, run step 1's `up -d --build` again, and make a new code. A file of **more than one line**
   holds the code (standard error was merged in): delete it, make a new code, and never use the code that file
   held. A file that holds anything else: delete it and make a new code. The exec runs as root in the
   container, which the command allows there (`/.dockerenv` is present). Check that no log holds the code:

   ```bash
   docker logs cairn-server 2>&1 | grep -c pbkdf2_sha256   # must print 0
   ```

### Replacing the owner code later (Compose)

Once the apply override is in use (step 3), replace a lost or captured code **beside** the live file — never
redirect into `secrets/owner-code.hash` and never delete it. A shell empties a file it redirects into before
the exec runs, so a failed exec would leave the live file empty; and a deleted file is a missing bind source,
which Docker makes a folder at the server's next start, which then fails.

```bash
docker compose -f docker-compose.yaml -f docker-compose.repair.yaml -f docker-compose.repair-apply.yaml \
  exec -T cairn-server uv run python -m cairn.server.repair_owner new > secrets/owner-code.hash.new
test "$(grep -c '' secrets/owner-code.hash.new)" = 1 && head -c 14 secrets/owner-code.hash.new
```

If the `.new` file is empty (the exec failed; the old hash is still in place) or holds more than one line,
delete it, never use the code it held, and make it again. Then put it in place in one step and restart the
server, with the three files, when no run is in flight:

```bash
mv -f secrets/owner-code.hash.new secrets/owner-code.hash
docker compose -f docker-compose.yaml -f docker-compose.repair.yaml -f docker-compose.repair-apply.yaml \
  restart cairn-server
```

The server reads the hash only at its start, so `up -d` (which leaves a running server as it is) does not
pick up the new file; `restart cairn-server`, or `up -d --force-recreate cairn-server` with the three files,
does. Never replace the code with `up -d` alone (it leaves the old code valid) or with Phase 2's two files
(that turns the owner code off). Then check, with the details endpoint, which changes nothing, that the old
code gets 401 and the new one 200:

```bash
read -rs code && printf 'X-Cairn-Owner-Code: %s\n' "$code" \
  | curl -s -o /dev/null -w '%{http_code}\n' --noproxy '*' -H @- \
    http://127.0.0.1:8000/projects/<id>/repair/reviews; unset code
```

---

## 3. Turn apply mode on

Apply mode is two opt-ins that you set **together**, and the server starts in apply mode only if an owner
code is configured (spec §4.4): the server's `CAIRN_REPAIR_APPLY=1`, and the dispatcher's own opt-in,
`CAIRN_DISPATCH_REPAIR_APPLY=1`, which is what lets any settings answer — your server's or one given in its
place — put a run on the wrapper path (spec §9.2). Keep the dispatcher's opt-in set **only while you run in
apply mode**, and remove it when you turn apply mode off.

### Host

2. **Start the server** with, besides Phase 2's two token variables (step 2 of the Phase 2 runbook), the
   owner-code hash file and the apply switch, and any limit you change:

   ```bash
   CAIRN_REPAIR_AGENT_TOKEN_FILE=$PWD/secrets/repair-agent.token \
   CAIRN_REPAIR_DISPATCHER_TOKEN_FILE=$PWD/secrets/repair-dispatcher.token \
   CAIRN_REPAIR_OWNER_CODE_HASH_FILE=/etc/cairn/owner-code.hash \
   CAIRN_REPAIR_APPLY=1 \
   uv run --project cairn cairn serve
   ```

   Then restart the dispatcher with its opt-in on its own start command, as Phase 2's runbook puts the
   server's variables on `cairn serve`'s (step 3 of the Phase 2 runbook keeps the rest of that command,
   including the private temp folder it sets for local Claude Code workers):

   ```bash
   CAIRN_DISPATCH_REPAIR_APPLY=1 uv run --project cairn cairn dispatch --config dispatch.yaml
   ```

   If you raise the slice above 900 (`CAIRN_REPAIR_SLICE_SECONDS` on `cairn serve`), set
   `CAIRN_DISPATCH_REPAIR_MAX_SLICE_SECONDS=<the server's slice>` on the dispatcher's command the same way,
   or every run stays on the forward path.

   **Never export these variables in a shell or profile that also runs Cairn's tests.** The tests run
   without them; with the dispatcher's opt-in exported, four of Phase 2's tests fail, and with an owner-code
   hash exported, many of the server's tests fail. Keep them on the `serve` and `dispatch` start commands, or
   in the environment of the service that starts each.

   The dispatcher reads both opt-ins only at its start, and its Ctrl-C waits for its running tasks to end.
   **Restart the server only when no explore or reason run is in flight, or within a few seconds:** once a
   running task's heartbeats have failed for 2 × `runtime.interval` since its last success (6 s with both
   examples' interval of 3), the task loses its claim, its process is killed and its intent released, as with
   any server restart today. Turning apply mode on or off, changing a limit and replacing a lost code all take
   a restart.

### Compose

2. Create `secrets/owner-code.hash` first (step 2), then, when no run is in flight, bring up all three files:

   ```bash
   docker compose -f docker-compose.yaml -f docker-compose.repair.yaml -f docker-compose.repair-apply.yaml \
     up -d
   ```

   This recreates the server and the dispatcher, from the images built in step 1, with the new variables and
   the mounted hash file. `docker-compose.repair-apply.yaml` sets `CAIRN_REPAIR_APPLY: "1"` and the hash file
   on `cairn-server`, and `CAIRN_DISPATCH_REPAIR_APPLY: "1"` on `cairn-dispatcher`, which Compose sets on the
   host, where no worker container reaches. If you raise `CAIRN_REPAIR_SLICE_SECONDS` above 900 on
   `cairn-server`, add `CAIRN_DISPATCH_REPAIR_MAX_SLICE_SECONDS` with the same value under `cairn-dispatcher`'s
   `environment:` in the override; otherwise every run stays on the forward path.

   **From now on, every `docker compose` command names the three files** (and any override of your own after
   them), single-service `up`s and `--build`s included. With Phase 2's two files alone, an `up` — even one
   that names only `cairn-repair` — recreates the server and the dispatcher without the override, which turns
   apply mode and the owner code off and puts every hidden review text back into its issue.

---

## 4. Check

```bash
curl -s --noproxy '*' http://127.0.0.1:8000/repair/settings
```

must show `"shadow": false`, `"apply_blocked_by": null` and `"owner_code": "ready"`, and
`roles_configured` still `{"agent": true, "dispatcher": true}`. If `"shadow"` is `true`, read
`"apply_blocked_by"`: `bad_setting` (a rejected limit — look for `repair setting rejected name=…` on the
server's standard error), `tokens_not_configured`, `owner_code_not_configured` or `owner_code_unusable`.

The dispatcher takes apply mode into its snapshot at its start. The **first wrapper-path run** logs

```
repair deadline wrapper used project=<id> intent=<id> run=<id> ceiling=<seconds>
```

If none ever does, check the dispatcher's opt-in, and look in its log for `repair deadline setting rejected`
or `repair deadline snapshot over cap`. Without the opt-in this `repair deadline wrapper used …` line never
appears; with it and a server you started in shadow mode, the line does not appear for runs launched once the
dispatcher has taken in a shadow-mode answer, or more than 150 s after the last apply-mode answer it took in
— if it does, something restarted the server or answered in its place (see **What you accept**).

---

## 5. The agent

No change to `dispatch.yaml`: the dispatcher's opt-in is the environment variable of step 3, not a config
key. Before the agent's first start with the pin, read `dispatch.yaml`'s `repair:` section — the first
reviewer's `REVIEW_BASE_URL`, `proxy` and `ca_bundle` included: the pin trusts the reviewer it first sees.
Deploy the Phase 3 agent build as the Phase 2 runbook (step 4) deploys the agent; its start must log
`repair reviewer pinned …` or nothing (pin matched), and no isolation reason.

**Only an `https://` reviewer's extends apply** (spec §2.7). With a plain-HTTP reviewer, such as a local
model server, reviews are still recorded, and every extend is refused `reviewer_not_pinned`, because the
agent sends `reviewer_pinned: false` for it. This holds in both modes: a worker that captures or injects
plain-HTTP traffic could otherwise forge the reviewer. If you change the first reviewer, accept the change as
the Phase 2 runbook's **Accepting a reviewer change** says — in Compose, once the apply override is in use,
give both of its commands the three files:

```bash
docker compose -f docker-compose.yaml -f docker-compose.repair.yaml -f docker-compose.repair-apply.yaml \
  run --rm --no-deps --entrypoint rm cairn-repair /var/lib/cairn-repair/state/reviewer-pin.json
docker compose -f docker-compose.yaml -f docker-compose.repair.yaml -f docker-compose.repair-apply.yaml \
  up -d cairn-repair
```

With only Phase 2's two files, that `up -d cairn-repair` recreates the server and the dispatcher without the
override — apply mode and the owner code off.

---

## 6. Switch a project on, and watch a run extended once

The Repair button (or the New Project dialog's "Repair long explores" box) asks for the owner code before it
switches a project on; type the code in the modal, which states the mode and tells you not to let the browser
save it. From a terminal, send the switch with the code in a header, without showing it or putting it in a
process list:

```bash
read -rs code && printf 'X-Cairn-Owner-Code: %s\n' "$code" \
  | curl -X PUT --noproxy '*' -H @- -H 'Content-Type: application/json' \
    -d '{"enabled": true}' http://127.0.0.1:8000/projects/<id>/repair; unset code
```

(`{"enabled": false}` to turn it off.) Phase 2's runbook form, without the header, now answers
`401 Owner code required`.

During a long explore run (budgets under 350 s are never reviewed), watch the first extended run: at 75–80%
the reviewer judges it, and if it extends, the intent's node shows **"Extension granted"**, then **"Extension
applied"** once the dispatcher's sync carries the new deadline, and the **time left** (about, from your
browser's clock). The dispatcher logs `repair deadline wrapper used …` at the run's launch and
`repair deadline extended project=… intent=… run=…` at the grant. **Use the dashboard only on the server's
host, or through an SSH tunnel** (`ssh -L 8000:127.0.0.1:8000 <host>`): a browser on another machine sends
the code across the network in clear HTTP. **Do not let the browser save the code.**

---

## 7. Gate replay

Phase 3's digest tells the reviewer "one extension = 900 s" (the configured slice), also before apply mode is
on, so shadow reviews judge the extension that would really be applied. Replay the gate exactly as the Phase 2
runbook and `docs/specs/repair-agent.md` (评估门禁工具) say, but add `--slice-seconds 900` (its default is 600),
so the replayed digests name the slice you now apply:

```bash
uv run --project repair-agent python tools/repair-phase2/replay_eval_set.py eval-proj_027 \
    --config repair.yaml --project-json eval-proj_027/project.json --repetitions 3 --inject \
    --labels eval-proj_027/labels.csv --out replay-027 --slice-seconds 900 --yes
```

Run it as the Phase 2 runbook says (as yourself on a host, in the agent's image in Compose), then score with
`gate_report.py` as before. The pin is not checked by the replay, so a reviewer change needs no pin removal here.

---

## 8. The `repair_overrun` issue

A run whose process did not stop within 15 s of its granted deadline ends with a `repair_overrun` issue on
its node (`deadline_overrun`): the run was extended, but the worker overran the extension. The run still ended
within the dispatcher's bound and released its intent; today's timeout summary stands. Treat it as a sign to
look at that worker (a tampered wrapper, a stubborn child); it is not an applied-decision failure. One such
issue is recorded per run.

---

## Turning apply mode off

- **Host.** Restart the server without `CAIRN_REPAIR_APPLY` (mind the restart's length, step 3). Runs already
  on the wrapper path keep their wrappers and end at the deadline they have; nothing more is granted; new runs
  take the forward path at the dispatcher's next successful snapshot, at most 150 s after the last apply-mode
  answer it took in. Then restart the dispatcher **without** `CAIRN_DISPATCH_REPAIR_APPLY`, when no run is in
  flight, so no answer can put a run on the wrapper path again.
- **Compose.** Set **both** `…_APPLY` values in `docker-compose.repair-apply.yaml` to `"0"` (neither the
  server nor the dispatcher takes `"0"` as on), and, when no run is in flight, run `up -d` with **all three
  files**: that restarts both and keeps the owner code, its variable and its mount.

  ```bash
  # edit docker-compose.repair-apply.yaml: CAIRN_REPAIR_APPLY: "0" and CAIRN_DISPATCH_REPAIR_APPLY: "0"
  docker compose -f docker-compose.yaml -f docker-compose.repair.yaml -f docker-compose.repair-apply.yaml \
    up -d
  ```

  **Do not delete the two lines** instead: that can leave `cairn-dispatcher`'s `environment:` with no value,
  which Compose refuses. **Do not leave the whole override out:** that is "Owner code off" (next) as well —
  the switch and create open again, and at that start the server puts every hidden review text back into its
  issue, where workers read it.

These two restarts also end extensions during a flood of wrong codes (see **If the owner check is flooded**);
they do not free the switch or stop the digests.

## Owner code off

Remove **both** of the owner code's variables (`CAIRN_REPAIR_OWNER_CODE_HASH_FILE` and
`CAIRN_REPAIR_OWNER_CODE_HASH`) from the server's start command or service — **never leave one with an empty
value**, which keeps the code unusable, the protected actions at 503 and the texts hidden. The switch and
create are open again (Phase 2), the details endpoint answers 503, and at that start the server puts the texts
back into every issue it had hidden and logs `repair issue texts restored count=…`. In Compose, bringing up
with `docker-compose.yaml` alone (Phase 2's "Stop completely"), or with Phase 2's two files, recreates the
server without the override, which is "Owner code off" too.

## Rollback to Phase 2 code

First start the Phase 3 server once **without** the owner-code variables (removed, not left empty), so the
hidden texts return to the nodes. **Do not drop the repair tables before that start:** while texts are hidden,
the tables hold their only copy. Then check out the Phase 2 code. The Phase 2 server runs on the Phase 3
database (it ignores the four new columns); live wrapper-path runs get 404 on sync and keep their deadlines,
logging only `repair deadline sync failed … status=404`, and Phase 2's UI shows any `repair_overrun` issue
with its generic title. The rest of the Phase 2 rollback (dropping tables, the copy root, the pin) is the
Phase 2 runbook's **Rollback**.

---

## What you accept in local mode

On your Kali host the workers run as you. They can read every file you can (token files, `dispatch.yaml`, the
database, your browser profile), write them, and restart processes you run. **So in local mode the owner code
stops HTTP callers other than your own user's processes; it does not stop a worker.** Phase 3 gives workers no
power they lack today: a local worker can already outlive its run with a setsid child, edit Cairn's code, or
edit the database to conclude intents. What Phase 3 adds is bounded (spec §12.2):

- a worker that uses the HTTP API with the agent token it reads: the configured limits — one 900 s slice per
  run, one per intent over all its attempts, two extended runs at once, never past a ceiling fixed at launch,
  and every decision visible on the node;
- one that writes the database file: every live wrapper-path run up to its ceiling, one slice plus 30 s past
  its budget, all at once;
- one that restarts the server with settings of its own (a hash of its own code, apply mode, the largest
  limits): for runs launched afterwards while the dispatcher has its opt-in, one slice of at most its cap
  (900 s by default) per run, 16 runs at once and 16 per intent, even if you run in shadow mode; a larger
  slice keeps every run on the forward path; without the opt-in, nothing;
- one that answers in the server's place (on its port while the server is down): while the dispatcher has its
  opt-in, runs already live up to their ceilings, and runs launched afterwards up to the cap + 30 s (930 s by
  default) past their budget each, all at once, with no server limit, even in shadow mode; without the opt-in,
  nothing;
- one that edits what sets the dispatcher's environment at its next start (the shell profile, script or unit
  you start it with): it can set the opt-in and a cap of up to 7200 s, so from that start the two bullets
  above hold with its cap, up to budget + 7230 s per run — the class of an edit to `dispatch.yaml`'s
  `repair:` section;
- one that edits Cairn's code: nothing Phase 3 adds.

The root-owned owner-code hash and the reviewer pin hold only while your user cannot run sudo without a
password. If you prefer the stricter line, leave apply mode off (the server's `CAIRN_REPAIR_APPLY` and the
dispatcher's `CAIRN_DISPATCH_REPAIR_APPLY` both unset): without the opt-in no answer puts a run on the wrapper
path, so nothing is extended.

## What you accept in container mode

Worker containers share the host's network (`network_mode: host`) and keep Docker's default capabilities, and
`kali` has passwordless sudo. A worker that uses its sudo can capture every repair credential and answer off
the host's loopback, and inject answers in the server's place — the dispatcher's settings fetch included
(spec §2.5). So container mode is bounded as local mode is, not closed:

- through the API with captured credentials: the configured limits above (one 900 s slice per run, one per
  intent, two runs at once);
- through injected answers, which need no credential, and **only while the dispatcher has its opt-in** (which
  a container worker cannot set, and which you set only with apply mode): runs already live up to their
  ceilings (budget + 930 s with the default limits); and every run of a switched-on project launched after an
  injected settings answer on the wrapper path, each up to its budget + the opt-in's cap + 30 s (930 s with
  the default cap), all at once, with no server limit, also while the server runs in shadow mode.

Without the opt-in, no injected answer moves a run off Phase 2's path, so installing Phase 3 with container
workers adds nothing here until you turn apply mode on. The dispatcher's opt-in is set from the override on
the host, where no worker container reaches. Read `open-questions-p3.md` P3-Q14 before using this override with
container workers, and use the dashboard only on the host or through an SSH tunnel. To run in shadow mode once
you have used the override, keep it with both `…_APPLY` values set to `"0"` rather than leave it out: leaving
it out also turns the owner code off.

## If the owner check is flooded

The owner check is rate-limited and non-blocking, but anything that reaches the server's port can send it
wrong codes. If your protected actions keep getting "Owner code check busy", something is flooding the check
(the server's `repair owner code refused … client=<address>` line hints at its host — stop it). While the
flood lasts you cannot turn Repair off for a project either, restarts or not, and the agent goes on sending
the digests of every switched-on project to the reviewer:

- to **stop extensions** meanwhile, turn apply mode off (both restarts above): this ends extensions but
  leaves the switch locked;
- to **stop the digests**, stop the repair agent or the project — **never by removing the owner code**, which
  would put every hidden review text back into its issue, where workers read it.

---

## Reading the extended runs (the Phase 4 gate)

After about ten extended runs, look at how many ended with their own result rather than the timeout summary;
that is the data for the gate into Phase 4. The optional `tools/repair-phase3/extension_report.py` lists them
if it is built. Without it, read them from the dispatcher's log (`open-questions-p3.md` P3-Q9):

- the `repair deadline extended project=… intent=… run=…` lines name the extended runs;
- Phase 0's `tools/repair-phase0/baseline_from_logs.py`, unchanged, run over the same log, gives each
  attempt's ending in the `final` column of its `baseline_timeline.csv`: `concluded_at_execute` is the run's
  own result, `concluded_by_fallback` the timeout summary;
- an extended run is the attempt of that project and intent that was running at that line's time;
- `GET /repair/runs?include_ended=true` with the agent token lists the same runs with `slices_used` 1, but
  cannot tell the two endings apart (its `outcome` is `success` after both and it shows no exit report).

The Phase 0 baseline for comparison is `baseline_from_logs.py`'s `final` column over your logs from **before**
apply mode was turned on, whose runs ended as today's do.

## Optional: check the wrapper on your host first

The deadline wrapper's endings (the exit codes and the leftover processes at a deadline, an outside signal
and a stop line) are covered by Cairn's Phase 3 test suite — `cairn/tests/test_repair_deadline_wrapper.py`
under the real `LocalProcess`, and `cairn/tests/test_repair_deadline_docker.py` in a container — so they are
verified before this code ships. Those run with stand-in programs in the build sandbox, not on your host.

If you want the same check on your own Kali host before turning apply mode on (`open-questions-p3.md`
P3-Q13), and your build includes the optional `--wrapper` option of the Phase 0 kill check:

```bash
uv run --project cairn python tools/repair-phase0/kill_check.py --mode local --wrapper
```

It runs the wrapper's endings with stand-in agents through your own interpreter (`sys.executable`) and
`LocalProcess`, makes no model call, does not run your Claude Code, and changes nothing. The `--wrapper`
option is optional and may not be built in your checkout (this build did not add it); without it, the suite
above is the confirmation.
