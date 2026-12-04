"""Repair layer, Phase 3: the extension report (optional; build plan step 11).

Lists the runs that were extended in apply mode, how each ended, and the Phase 0 baseline's share, so you
can answer Q11's gate into Phase 4: over at least ten extended runs, did the share that ends with the run's
own result (rather than the timeout summary) rise against the Phase 0 baseline for comparable runs?

It reads the same dispatcher log the Phase 0 baseline tool reads, and takes each attempt's ending from it as
``baseline_from_logs.py`` does, unchanged (``tools/repair-phase0/README.md``, section 3): the ``final`` of an
attempt is ``concluded_at_execute`` (the run's own result) or ``concluded_by_fallback`` (the timeout summary).
The extended runs are the log's ``repair deadline extended project=… intent=… run=… version=… offset=…s``
lines (spec §9.13); each is matched to the attempt of that project and intent that was running at the line's
time. ``GET /repair/runs?include_ended=true`` with the agent token lists the same runs with ``slices_used`` 1,
but those rows alone cannot tell an own result from a timeout summary (their ``outcome`` is ``success`` after
both and they carry no exit report), so a ``--runs-json`` listing is only cross-checked against the log, never
used for the endings (``open-questions-p3.md`` P3-Q9).

The Phase 0 baseline for comparison is the same ``final`` column over logs from *before* apply mode was turned
on, whose runs ended as today's do: pass them with ``--baseline``.

Usage (run from the repository root, with the same Python environment that runs Cairn, or any Python 3.12+):

    python tools/repair-phase3/extension_report.py apply-mode.log
    python tools/repair-phase3/extension_report.py --baseline before-apply.log apply-mode.log
    docker logs cairn-dispatcher 2>&1 | python tools/repair-phase3/extension_report.py -

It prints a table and a summary, and with ``--json-out`` writes a JSON report. It makes no network call and
reads no secret: the dispatcher's log lines hold no session id, token, key or transcript path (spec §9.13).
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import tempfile
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

TOOL_DIR = Path(__file__).resolve().parent
PHASE0_DIR = TOOL_DIR.parents[0] / "repair-phase0"
if str(PHASE0_DIR) not in sys.path:
    sys.path.insert(0, str(PHASE0_DIR))

import baseline_from_logs as baseline  # noqa: E402  (after sys.path is set for the sibling Phase 0 tool)

# The dispatcher's extension line (spec §9.13), parsed from the message baseline.LINE_RE leaves after the header.
EXTENDED_RE = re.compile(
    r"^repair deadline extended "
    r"project=(?P<project>\S+) intent=(?P<intent>\S+) run=(?P<run>\S+) "
    r"version=(?P<version>\d+) offset=(?P<offset>\d+)s$"
)

# An attempt's ending, in the report's words. "own result" and "timeout summary" are the two the gate counts.
OWN_RESULT = "concluded_at_execute"
TIMEOUT_SUMMARY = "concluded_by_fallback"
ENDING_LABELS = {
    OWN_RESULT: "own result",
    TIMEOUT_SUMMARY: "timeout summary",
    "released": "release",
    "open": "still open",
}


def ending_label(final: str) -> str:
    """The report's word for an attempt's ``final`` (baseline_from_logs)."""
    return ENDING_LABELS.get(final, final)


@dataclass
class ExtendedRun:
    project: str
    intent: str
    run: str
    version: int
    offset: int
    extended_at: str
    final: str | None = None  # the matched attempt's ending, or None if no attempt covered this line
    ended_at: str | None = None

    @property
    def ending(self) -> str:
        return "unmatched" if self.final is None else ending_label(self.final)


def _parse_ts(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.strptime(value, baseline.HEADER_DATEFMT)
    except ValueError:
        return None


def extended_lines(paths: list[str]) -> list[ExtendedRun]:
    """Every ``repair deadline extended`` line, one ExtendedRun each, deduplicated by run id (earliest line
    kept; a log read twice, or server and dispatcher logs concatenated, does not double-count a run)."""
    by_run: dict[str, ExtendedRun] = {}
    for _path, raw in baseline.iter_lines(paths):
        line = baseline.ANSI_RE.sub("", raw).rstrip("\n")
        header = baseline.LINE_RE.search(line)
        if header is None:
            continue
        found = EXTENDED_RE.match(header.group("message"))
        if found is None:
            continue
        run = found.group("run")
        candidate = ExtendedRun(
            project=found.group("project"),
            intent=found.group("intent"),
            run=run,
            version=int(found.group("version")),
            offset=int(found.group("offset")),
            extended_at=header.group("ts"),
        )
        kept = by_run.get(run)
        if kept is None or (_parse_ts(candidate.extended_at) or datetime.max) < (
            _parse_ts(kept.extended_at) or datetime.max
        ):
            by_run[run] = candidate
    return sorted(by_run.values(), key=lambda r: (r.extended_at, r.project, r.intent, r.run))


def match_ending(run: ExtendedRun, attempts: list[baseline.Attempt]) -> None:
    """Set run.final to the ending of the attempt of this run's project and intent that was running when the
    extension was logged: the attempt whose [dispatched_at, ended_at] window holds that time, else the latest
    attempt dispatched before it. Leaves final None if none is found."""
    at = _parse_ts(run.extended_at)
    same = [a for a in attempts if a.project == run.project and a.intent == run.intent and a.dispatched_at]
    covering = []
    before = []
    for a in same:
        start = _parse_ts(a.dispatched_at)
        if start is None or at is None or start > at:
            continue
        end = _parse_ts(a.ended_at)
        if end is None or end >= at:
            covering.append((start, a))
        else:
            before.append((start, a))
    chosen = max(covering or before, key=lambda pair: pair[0], default=None)
    if chosen is not None:
        run.final = chosen[1].final
        run.ended_at = chosen[1].ended_at


@dataclass
class Tally:
    total: int = 0
    own_result: int = 0
    timeout_summary: int = 0
    release: int = 0
    other: int = 0
    unmatched: int = 0

    def add(self, final: str | None) -> None:
        self.total += 1
        if final is None:
            self.unmatched += 1
        elif final == OWN_RESULT:
            self.own_result += 1
        elif final == TIMEOUT_SUMMARY:
            self.timeout_summary += 1
        elif final == "released":
            self.release += 1
        else:
            self.other += 1

    @property
    def decided(self) -> int:
        """Attempts that ended with their own result or the timeout summary: the population the gate compares."""
        return self.own_result + self.timeout_summary

    @property
    def own_share(self) -> float | None:
        """The share of decided runs that ended with their own result, or None when none is decided."""
        return self.own_result / self.decided if self.decided else None

    def as_dict(self) -> dict[str, Any]:
        return {
            "total": self.total,
            "own_result": self.own_result,
            "timeout_summary": self.timeout_summary,
            "release": self.release,
            "other": self.other,
            "unmatched": self.unmatched,
            "decided": self.decided,
            "own_result_share_of_decided": self.own_share,
        }


def baseline_tally(attempts: list[baseline.Attempt]) -> Tally:
    """The Phase 0 baseline over comparable runs: the decided attempts (own result or timeout summary). Runs
    that ended otherwise, and runs too short to be reviewed, are not part of the share the gate compares."""
    tally = Tally()
    for a in attempts:
        if a.final in (OWN_RESULT, TIMEOUT_SUMMARY):
            tally.add(a.final)
    return tally


def _share(value: float | None) -> str:
    return "—" if value is None else f"{value * 100:.0f}%"


@dataclass
class Report:
    logs: list[str]
    runs: list[ExtendedRun]
    extended: Tally
    baseline_logs: list[str] = field(default_factory=list)
    baseline: Tally | None = None
    runs_json_only: list[str] = field(default_factory=list)
    log_only: list[str] = field(default_factory=list)

    def text(self) -> str:
        out: list[str] = []
        out.append(f"Extended runs: {self.extended.total} (from {', '.join(self.logs) or '—'})")
        if self.runs:
            width = max(len(r.run) for r in self.runs)
            out.append("")
            out.append(f"  {'run'.ljust(width)}  when                 project / intent            ending")
            for r in self.runs:
                out.append(
                    f"  {r.run.ljust(width)}  {r.extended_at}  "
                    f"{(r.project + ' / ' + r.intent)[:26].ljust(26)}  {r.ending}"
                )
        out.append("")
        e = self.extended
        out.append(
            f"  own result {e.own_result}, timeout summary {e.timeout_summary}, release {e.release}, "
            f"other {e.other}, unmatched {e.unmatched}"
        )
        out.append(f"  own-result share of decided (own + timeout): {_share(e.own_share)} ({e.own_result}/{e.decided})")
        if self.baseline is not None:
            b = self.baseline
            out.append("")
            out.append(f"Phase 0 baseline (from {', '.join(self.baseline_logs)}): comparable decided runs {b.decided}")
            out.append(f"  own-result share: {_share(b.own_share)} ({b.own_result}/{b.decided})")
            if e.own_share is not None and b.own_share is not None:
                out.append(f"  change: {(e.own_share - b.own_share) * 100:+.0f} points")
        else:
            out.append("")
            out.append("No --baseline log given: read the baseline from your logs before apply mode (P3-Q9).")
        if self.runs_json_only:
            out.append("")
            out.append(
                f"In --runs-json but no extend line in the log ({len(self.runs_json_only)}): "
                + ", ".join(self.runs_json_only)
            )
        if self.log_only:
            out.append(
                f"Extended in the log but not in --runs-json ({len(self.log_only)}): " + ", ".join(self.log_only)
            )
        return "\n".join(out)

    def as_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "tool": "tools/repair-phase3/extension_report.py",
            "logs": self.logs,
            "extended_runs": [
                {
                    "project": r.project,
                    "intent": r.intent,
                    "run": r.run,
                    "version": r.version,
                    "offset_seconds": r.offset,
                    "extended_at": r.extended_at,
                    "ending": r.ending,
                    "final": r.final,
                    "ended_at": r.ended_at,
                }
                for r in self.runs
            ],
            "extended": self.extended.as_dict(),
        }
        if self.baseline is not None:
            data["baseline_logs"] = self.baseline_logs
            data["baseline"] = self.baseline.as_dict()
        if self.runs_json_only or self.log_only:
            data["runs_json_cross_check"] = {"in_json_only": self.runs_json_only, "in_log_only": self.log_only}
        return data


def _runs_from_json(path: str) -> list[str] | None:
    """The run ids of the extended rows (``slices_used`` 1) in a ``GET /repair/runs`` body. Returns None, and
    prints a one-line error, when the body does not parse as JSON (e.g. an HTML error page, or a partial or
    binary download saved by mistake): the body is read as the log path reads a log (``errors="replace"``,
    like ``baseline.iter_lines``), so a non-UTF-8 body decodes lossily and then fails the same JSON parse
    rather than aborting with an uncaught UnicodeDecodeError; the cross-check is then skipped and the report
    is still built from the log, as the log path skips a line it cannot parse rather than aborting with a
    traceback (owner constraint: no json parse problems).

    The guard catches ``ValueError`` and ``RecursionError`` -- the pair every Phase 3 ``json.loads`` guards
    (spec §12.3; ``dispatcher/repair/client.py`` and ``transcripts.py``) -- so the pathological bodies
    ``json.loads`` can raise on, not only ``json.JSONDecodeError``, are all reported and skipped: a deeply
    nested array/object (``RecursionError``) and an oversized integer literal (a bare ``ValueError`` from
    CPython's integer string-conversion limit, not a ``JSONDecodeError``). ``read_text`` stays outside the
    try, so a missing or directory ``--runs-json`` still raises ``FileNotFoundError``/``IsADirectoryError``
    exactly as the log path does on a missing log -- tool-wide consistent."""
    text = Path(path).read_text(encoding="utf-8", errors="replace")
    try:
        body = json.loads(text)
    except (ValueError, RecursionError) as exc:  # json.JSONDecodeError is a ValueError subclass
        print(f"could not parse --runs-json {path}: {exc}", file=sys.stderr)  # noqa: T201
        return None
    rows = body.get("runs", body) if isinstance(body, dict) else body
    ids: list[str] = []
    for row in rows if isinstance(rows, list) else []:
        if isinstance(row, dict) and row.get("slices_used") == 1 and row.get("run_id"):
            ids.append(str(row["run_id"]))
    return ids


def build_report(
    logs: list[str],
    *,
    baseline_logs: list[str] | None = None,
    projects: list[str] | None = None,
    runs_json: str | None = None,
) -> Report:
    runs = extended_lines(logs)
    attempts = baseline.parse_logs(logs, projects).attempts
    for run in runs:
        match_ending(run, attempts)
    extended = Tally()
    for run in runs:
        extended.add(run.final)
    report = Report(logs=logs, runs=runs, extended=extended)
    if baseline_logs:
        report.baseline_logs = baseline_logs
        report.baseline = baseline_tally(baseline.parse_logs(baseline_logs, projects).attempts)
    if runs_json is not None:
        listed_ids = _runs_from_json(runs_json)
        if listed_ids is not None:  # None: not JSON; the error is printed and the cross-check is skipped
            listed = set(listed_ids)
            seen = {r.run for r in runs}
            report.runs_json_only = sorted(listed - seen)
            report.log_only = sorted(seen - listed)
    return report


def _materialize_stdin(paths: list[str], spool_dir: str) -> list[str]:
    """Replace every ``-`` in ``paths`` with one temp file holding stdin, read once. stdin is a single stream,
    so a second ``-`` (here or in --baseline) reuses the same spooled file."""
    if "-" not in paths:
        return list(paths)
    spooled = Path(spool_dir) / "stdin.log"
    if not spooled.exists():
        spooled.write_text(sys.stdin.read(), encoding="utf-8")
    return [str(spooled) if p == "-" else p for p in paths]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="List the extended runs and how each ended (spec §9.13, P3-Q9/Q11).",
    )
    parser.add_argument(
        "logs", nargs="+", help="dispatcher log(s) from the apply-mode period; '-' for stdin, .gz is fine"
    )
    parser.add_argument(
        "--baseline",
        action="append",
        default=[],
        metavar="LOG",
        help="dispatcher log(s) from before apply mode, for the Phase 0 baseline share (repeatable)",
    )
    parser.add_argument(
        "--project", action="append", default=[], help="restrict to this project id (repeatable; default: all)"
    )
    parser.add_argument(
        "--runs-json",
        metavar="FILE",
        help="a GET /repair/runs?include_ended=true body, cross-checked against the log (endings come from the log)",
    )
    parser.add_argument("--json-out", type=Path, help="also write the report as JSON to this path")
    args = parser.parse_args(argv)

    # build_report reads each log twice (once for the extend lines, once for the endings), so stdin, which can
    # be read only once, is spooled to a temp file first and every "-" is pointed at it.
    with tempfile.TemporaryDirectory(prefix="extension_report.") as spool:
        logs = _materialize_stdin(args.logs, spool)
        baseline_logs = _materialize_stdin(args.baseline, spool) or None
        report = build_report(
            logs,
            baseline_logs=baseline_logs,
            projects=args.project or None,
            runs_json=args.runs_json,
        )
    print(report.text())  # noqa: T201  (a command-line tool: printing the report is its job)
    if args.json_out is not None:
        args.json_out.write_text(json.dumps(report.as_dict(), indent=2) + "\n", encoding="utf-8")
        print(f"\nWrote {args.json_out}")  # noqa: T201
    return 0


if __name__ == "__main__":
    sys.exit(main())
