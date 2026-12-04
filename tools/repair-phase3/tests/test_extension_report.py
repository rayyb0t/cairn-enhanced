"""Tests for tools/repair-phase3/extension_report.py, fed synthetic dispatcher log lines.

The log is made-up: a made-up project, three attempts in apply mode (one extended run that ends with its own
result, one extended run that ends with the timeout summary, one unextended run), and a separate pre-apply
baseline log. No real target, model, token or secret appears.
"""

from __future__ import annotations

import io
import json
from pathlib import Path

import extension_report as report

# Apply-mode dispatcher log. Line with a "docker compose logs" prefix and line with ANSI colours are included,
# as baseline_from_logs' own tests do, to show the extend lines are still read. intent i001 is extended and
# ends with its own result (source=explore_execute); i002 is extended and ends with the timeout summary
# (source=explore_conclude after a timeout); i003 is not extended and ends with its own result.
APPLY_LOG = """\
[2026-02-01 10:00:00] INFO scheduler.loop dispatched explore project=proj_311 intent=i001 worker=claude-a
[2026-02-01 10:00:00] INFO scheduler.loop dispatched explore project=proj_311 intent=i002 worker=codex-b
[2026-02-01 10:00:05] INFO scheduler.loop dispatched explore project=proj_311 intent=i003 worker=pi-c
[2026-02-01 10:04:00] INFO cairn.dispatcher.repair.deadline repair deadline wrapper used project=proj_311 intent=i001 worker=claude-a run=run_A budget=1200s ceiling=2130s margin=10s
[2026-02-01 10:04:40] INFO cairn.dispatcher.repair.deadline repair deadline extended project=proj_311 intent=i001 run=run_A version=2 offset=2115s
dispatcher-1  | [2026-02-01 10:04:50] INFO cairn.dispatcher.repair.deadline repair deadline extended project=proj_311 intent=i002 run=run_B version=2 offset=2130s
[2026-02-01 10:14:00] INFO tasks.common intent concluded project=proj_311 intent=i001 worker=claude-a source=explore_execute phase_ms=840000 total_ms=840500
[2026-02-01 10:19:00] WARNING tasks.explore explore timed out project=proj_311 intent=i002 worker=codex-b execute_ms=1140000 total_ms=1140100 stdout_preview= stderr_preview=
[2026-02-01 10:19:01] INFO tasks.explore starting conclude fallback project=proj_311 intent=i002 worker=codex-b
\x1b[33m[2026-02-01 10:20:00] INFO tasks.common intent concluded project=proj_311 intent=i002 worker=codex-b source=explore_conclude phase_ms=59000\x1b[0m
[2026-02-01 10:08:00] INFO tasks.common intent concluded project=proj_311 intent=i003 worker=pi-c source=explore_execute phase_ms=120000 total_ms=120400
"""

# Pre-apply baseline log: two comparable runs that concluded, one at execute, one by fallback -> 50% own.
BASELINE_LOG = """\
[2026-01-15 09:00:00] INFO scheduler.loop dispatched explore project=proj_311 intent=j001 worker=claude-a
[2026-01-15 09:05:30] INFO tasks.common intent concluded project=proj_311 intent=j001 worker=claude-a source=explore_execute phase_ms=330000 total_ms=330200
[2026-01-15 09:10:00] INFO scheduler.loop dispatched explore project=proj_311 intent=j002 worker=codex-b
[2026-01-15 09:15:00] WARNING tasks.explore explore timed out project=proj_311 intent=j002 worker=codex-b execute_ms=300100 total_ms=300200 stdout_preview= stderr_preview=
[2026-01-15 09:15:01] INFO tasks.explore starting conclude fallback project=proj_311 intent=j002 worker=codex-b
[2026-01-15 09:15:40] INFO tasks.common intent concluded project=proj_311 intent=j002 worker=codex-b source=explore_conclude phase_ms=39000
"""


def _write(tmp_path: Path, name: str, text: str) -> str:
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    return str(path)


def test_extended_lines_parsed_deduped_and_sorted(tmp_path: Path) -> None:
    log = _write(tmp_path, "apply.log", APPLY_LOG)
    # The same log twice (as if dispatcher and server logs were concatenated) must not double-count a run.
    runs = report.extended_lines([log, log])
    assert [r.run for r in runs] == ["run_A", "run_B"]  # sorted by time; deduped
    a = runs[0]
    assert (a.project, a.intent, a.version, a.offset, a.extended_at) == (
        "proj_311",
        "i001",
        2,
        2115,
        "2026-02-01 10:04:40",
    )
    b = runs[1]  # read through a "docker compose logs" prefix
    assert (b.run, b.intent, b.offset) == ("run_B", "i002", 2130)


def test_match_ending_classifies_each_run(tmp_path: Path) -> None:
    log = _write(tmp_path, "apply.log", APPLY_LOG)
    rep = report.build_report([log])
    endings = {r.run: r.ending for r in rep.runs}
    assert endings == {"run_A": "own result", "run_B": "timeout summary"}
    assert rep.extended.total == 2
    assert rep.extended.own_result == 1
    assert rep.extended.timeout_summary == 1
    assert rep.extended.decided == 2
    assert rep.extended.own_share == 0.5


def test_unmatched_when_no_attempt_covers_the_line(tmp_path: Path) -> None:
    # An extend line whose project/intent has no dispatched line in the log: no attempt, so no ending.
    orphan = (
        "[2026-03-01 12:00:00] INFO cairn.dispatcher.repair.deadline "
        "repair deadline extended project=proj_zzz intent=k001 run=run_Z version=2 offset=900s\n"
    )
    log = _write(tmp_path, "orphan.log", orphan)
    rep = report.build_report([log])
    assert len(rep.runs) == 1
    assert rep.runs[0].final is None
    assert rep.runs[0].ending == "unmatched"
    assert rep.extended.unmatched == 1
    assert rep.extended.decided == 0
    assert rep.extended.own_share is None


def test_baseline_share_over_comparable_runs(tmp_path: Path) -> None:
    log = _write(tmp_path, "apply.log", APPLY_LOG)
    base = _write(tmp_path, "baseline.log", BASELINE_LOG)
    rep = report.build_report([log], baseline_logs=[base])
    assert rep.baseline is not None
    assert rep.baseline.decided == 2
    assert rep.baseline.own_result == 1
    assert rep.baseline.own_share == 0.5
    # Both shares are 50% here, so the change is 0 points; the text renders it.
    text = rep.text()
    assert "Phase 0 baseline" in text
    assert "own-result share" in text


def test_runs_json_cross_check(tmp_path: Path) -> None:
    log = _write(tmp_path, "apply.log", APPLY_LOG)
    # A GET /repair/runs?include_ended=true body: run_A has slices_used 1 (extended), run_B is listed, and
    # run_Q is an extended row with no extend line in this log; run_P was never extended (slices_used 0).
    body = {
        "runs": [
            {"run_id": "run_A", "slices_used": 1, "outcome": "success"},
            {"run_id": "run_B", "slices_used": 1, "outcome": "success"},
            {"run_id": "run_Q", "slices_used": 1, "outcome": "success"},
            {"run_id": "run_P", "slices_used": 0, "outcome": "success"},
        ]
    }
    runs_json = _write(tmp_path, "runs.json", json.dumps(body))
    rep = report.build_report([log], runs_json=runs_json)
    assert rep.runs_json_only == ["run_Q"]  # listed as extended, but no extend line in the log
    assert rep.log_only == []  # every logged run is in the listing
    assert "run_P" not in rep.runs_json_only  # slices_used 0 is not an extended row


def test_main_writes_json(tmp_path: Path, capsys) -> None:
    log = _write(tmp_path, "apply.log", APPLY_LOG)
    base = _write(tmp_path, "baseline.log", BASELINE_LOG)
    out = tmp_path / "report.json"
    rc = report.main([log, "--baseline", base, "--json-out", str(out)])
    assert rc == 0
    printed = capsys.readouterr().out
    assert "Extended runs: 2" in printed
    data = json.loads(out.read_text(encoding="utf-8"))
    assert data["tool"] == "tools/repair-phase3/extension_report.py"
    assert [r["run"] for r in data["extended_runs"]] == ["run_A", "run_B"]
    assert data["extended"]["own_result_share_of_decided"] == 0.5
    assert data["baseline"]["own_result_share_of_decided"] == 0.5


def test_malformed_runs_json_is_reported_not_raised(tmp_path: Path, capsys) -> None:
    # A --runs-json body that is not JSON (an HTML error page or a truncated download saved by mistake) must
    # not abort the tool with a JSONDecodeError traceback: the log path skips input it cannot parse, and the
    # cross-check does the same (owner constraint: no unknown json parse problems). The report from the log
    # is still produced; a one-line error names the bad path; the cross-check sections are left out.
    log = _write(tmp_path, "apply.log", APPLY_LOG)
    bad = _write(tmp_path, "bad.json", "not json{")  # e.g. an error page saved in place of the body
    rc = report.main([log, "--runs-json", bad])
    assert rc == 0  # without the fix, main() raises json.JSONDecodeError here
    captured = capsys.readouterr()
    assert "could not parse --runs-json" in captured.err
    assert bad in captured.err
    # the extended-runs report is still built from the log
    assert "Extended runs: 2" in captured.out
    # the cross-check could not run, so its sections are absent (not a misleading "in log only" list)
    assert "runs-json" not in captured.out


def test_malformed_runs_json_skips_cross_check_in_build_report(tmp_path: Path, capsys) -> None:
    # build_report itself returns a report with empty cross-check lists when --runs-json is not JSON, and the
    # log-derived runs are intact. _runs_from_json returns None (the signal to skip), not [] (which would
    # wrongly mark every logged run as "in the log but not in --runs-json").
    log = _write(tmp_path, "apply.log", APPLY_LOG)
    bad = _write(tmp_path, "bad.json", "<html>502 Bad Gateway</html>")
    rep = report.build_report([log], runs_json=bad)
    assert [r.run for r in rep.runs] == ["run_A", "run_B"]  # the log report is unaffected
    assert rep.runs_json_only == []
    assert rep.log_only == []
    assert report._runs_from_json(bad) is None
    assert "could not parse --runs-json" in capsys.readouterr().err


def test_binary_runs_json_is_reported_not_raised(tmp_path: Path, capsys) -> None:
    # A non-UTF-8 --runs-json body (e.g. a gzip-compressed response, or a truncated binary download saved in
    # place of the JSON) must be treated like any other unparsable body, not abort main() with an uncaught
    # UnicodeDecodeError that loses the log-derived report. The body is read tolerantly (errors="replace", as
    # the log path reads a log), so it reaches the same JSONDecodeError path as the text cases above.
    log = _write(tmp_path, "apply.log", APPLY_LOG)
    bad = tmp_path / "binary.json"
    bad.write_bytes(b"\x1f\x8b\x08\x00\x00\x00\x00\x00")  # gzip magic + header: invalid UTF-8 at byte 1
    rc = report.main([log, "--runs-json", str(bad)])  # without the fix: raises UnicodeDecodeError
    assert rc == 0
    captured = capsys.readouterr()
    assert "could not parse --runs-json" in captured.err
    assert str(bad) in captured.err
    # the extended-runs report is still built from the log
    assert "Extended runs: 2" in captured.out
    # the cross-check could not run, so its sections are absent (not a misleading "in log only" list)
    assert "runs-json" not in captured.out


def test_binary_runs_json_skips_cross_check_in_build_report(tmp_path: Path, capsys) -> None:
    # build_report with a non-UTF-8 --runs-json body: the log-derived runs are intact, the cross-check lists
    # are empty, and _runs_from_json returns None (the skip signal), not [] (which would wrongly mark every
    # logged run "in the log but not in --runs-json"). Without the fix, read_text raises UnicodeDecodeError.
    log = _write(tmp_path, "apply.log", APPLY_LOG)
    bad = tmp_path / "binary.json"
    bad.write_bytes(b"\x1f\x8b\x08\x00PK\x03\x04\xff")  # non-UTF-8 bytes (0xff is never valid UTF-8)
    rep = report.build_report([log], runs_json=str(bad))
    assert [r.run for r in rep.runs] == ["run_A", "run_B"]  # the log report is unaffected
    assert rep.runs_json_only == []
    assert rep.log_only == []
    assert report._runs_from_json(str(bad)) is None
    assert "could not parse --runs-json" in capsys.readouterr().err


def test_deeply_nested_runs_json_is_reported_not_raised(tmp_path: Path, capsys) -> None:
    # A --runs-json body that is syntactically JSON but nested too deep for json.loads raises RecursionError,
    # NOT json.JSONDecodeError. It must be reported and skipped like any other unparsable body, not abort the
    # tool with a traceback that loses the log-derived report (spec §12.3: Phase 3 json.loads guards catch
    # ValueError and RecursionError). 200000 levels reliably exceeds the C scanner's recursion depth.
    log = _write(tmp_path, "apply.log", APPLY_LOG)
    bad = _write(tmp_path, "nested.json", "[" * 200000 + "]" * 200000)
    rc = report.main([log, "--runs-json", bad])  # without the fix: raises RecursionError
    assert rc == 0
    captured = capsys.readouterr()
    assert "could not parse --runs-json" in captured.err
    assert bad in captured.err
    # the extended-runs report is still built from the log
    assert "Extended runs: 2" in captured.out
    # the cross-check could not run, so its sections are absent (not a misleading "in log only" list)
    assert "runs-json" not in captured.out


def test_deeply_nested_runs_json_skips_cross_check_in_build_report(tmp_path: Path, capsys) -> None:
    # build_report with a deeply nested --runs-json body: the log-derived runs are intact, the cross-check
    # lists are empty, and _runs_from_json returns None (the skip signal), not []. Without the fix,
    # _runs_from_json raises RecursionError (not caught by the old except json.JSONDecodeError).
    log = _write(tmp_path, "apply.log", APPLY_LOG)
    bad = _write(tmp_path, "nested.json", "[" * 200000 + "]" * 200000)
    rep = report.build_report([log], runs_json=bad)
    assert [r.run for r in rep.runs] == ["run_A", "run_B"]  # the log report is unaffected
    assert rep.runs_json_only == []
    assert rep.log_only == []
    assert report._runs_from_json(bad) is None
    assert "could not parse --runs-json" in capsys.readouterr().err


def test_oversized_integer_runs_json_is_reported_not_raised(tmp_path: Path, capsys) -> None:
    # A --runs-json body that is a single integer literal over CPython's string-conversion limit (4300 digits)
    # raises a bare ValueError from json.loads -- NOT a json.JSONDecodeError -- when the scanner converts the
    # digits to int. It must be reported and skipped, not abort the tool (spec §12.3: guards catch ValueError).
    log = _write(tmp_path, "apply.log", APPLY_LOG)
    bad = _write(tmp_path, "bigint.json", "9" * 5000)  # > 4300 digits
    rc = report.main([log, "--runs-json", bad])  # without the fix: raises ValueError
    assert rc == 0
    captured = capsys.readouterr()
    assert "could not parse --runs-json" in captured.err
    assert bad in captured.err
    # the extended-runs report is still built from the log
    assert "Extended runs: 2" in captured.out
    # the cross-check could not run, so its sections are absent (not a misleading "in log only" list)
    assert "runs-json" not in captured.out


def test_oversized_integer_runs_json_skips_cross_check_in_build_report(tmp_path: Path, capsys) -> None:
    # build_report with an oversized-integer --runs-json body: the log-derived runs are intact, the cross-check
    # lists are empty, and _runs_from_json returns None (the skip signal), not []. Without the fix,
    # _runs_from_json raises a bare ValueError (not caught by the old except json.JSONDecodeError).
    log = _write(tmp_path, "apply.log", APPLY_LOG)
    bad = _write(tmp_path, "bigint.json", "9" * 5000)  # > 4300 digits
    rep = report.build_report([log], runs_json=bad)
    assert [r.run for r in rep.runs] == ["run_A", "run_B"]  # the log report is unaffected
    assert rep.runs_json_only == []
    assert rep.log_only == []
    assert report._runs_from_json(bad) is None
    assert "could not parse --runs-json" in capsys.readouterr().err


def test_main_reads_stdin_once_and_matches_endings(monkeypatch, capsys) -> None:
    # The runbook pipes `docker logs cairn-dispatcher 2>&1 | extension_report.py -`. stdin can be read only
    # once, so main() spools it; both the extend-line scan and the endings scan must still see the full log.
    monkeypatch.setattr("sys.stdin", io.StringIO(APPLY_LOG))
    rc = report.main(["-"])
    assert rc == 0
    printed = capsys.readouterr().out
    assert "Extended runs: 2" in printed
    # both runs were matched to their attempts (stdin was not exhausted by the first read)
    assert "own result 1, timeout summary 1, release 0, other 0, unmatched 0" in printed
