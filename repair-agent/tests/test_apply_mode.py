"""Phase 3's repair agent (spec §10, I7 §2.7): P3A1-P3A5.

The agent adds one field to the body of its review post, `reviewer_pinned`, which the server's apply step reads before
it applies an extend (`refused_by: reviewer_not_pinned` unless it is `true`, spec §7.2). The start computes it and
never requires it (§10.1): true only when build step R3's reviewer pin passed (it matched, or was written now;
`pin.check_reviewer_pin` refuses the start otherwise), the start's full list of isolation reasons is empty
(`isolation.check`'s and `isolation.state_dir_reasons`' alike, waived with `--allow-shared-user` or not), and the live
reviewer's `base_url` is `https://`. Posting does not change otherwise (§10.2), a window 2 view is never reviewed, and
the agent no longer says that its decision is never applied (§10.3).

P3A1 starts the agent as `cairn-repair` starts it, in the host install of §13 step 4 (`host_install`, which needs root)
as the agent's own user, where no isolation reason holds, and breaks one thing per case; each agent that starts reviews
one open window against a loopback Cairn stub, and the test reads the field from the body it posted. The https reviewer
is a loopback stub with a throwaway certificate for 127.0.0.1, verified against the CA file that the reviewer's
`ca_bundle` names (pinned with it). Since build step RB1 the pin opens the state folder with O_NOFOLLOW, so a symlinked
state folder stops the agent even with `--allow-shared-user`: for `state_dir_symlink` the agent posts nothing at all,
and the field's own rule is shown on a start whose link was replaced by a folder after the isolation check. A variant
runs as any user, with the isolation check's two lists given. Build step RA2's WARNING, for local workers' temporary
output that the agent's user can read, is no isolation reason and does not enter that list (§10.1): in both variants a
start that logs it, and has no reason, gives true.

Every value is synthetic: made-up tokens, `test-model`, loopback stubs and a throwaway certificate.
"""

from __future__ import annotations

import contextlib
import dataclasses
import grp
import io
import json
import logging
import math
import os
import pwd
import subprocess
import sys
import tarfile
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import Any

import cairn_repair_agent
import pytest
import requests
import uvicorn
from agentkit import (
    BUDGET,
    CHECKED_ELAPSED,
    ELAPSED_AT_POLL,
    EXTEND,
    MODEL_NAME,
    RUN_START,
    SECOND_RUN_ID,
    CairnStub,
    FakeClock,
    ModelStub,
    Reply,
    at,
    cairn_stubs,
    chat_answer,
    configure,
    model_stubs,
    poll_body,
    run_view,
    start_agent,
    write_run_copy,
)
from cairn_repair_agent import cli, config, isolation, pin, review
from cairn_repair_agent.loop import RepairAgent
from cairn_repair_agent.model import endpoint_of
from conftest import (
    AGENT_GID,
    AGENT_UID,
    DISPATCHER_UID,
    OTHER_GID,
    OTHER_UID,
    HostInstall,
    Layout,
    StubServer,
    needs_root,
    reviewer_entry,
    run_in_child,
    set_mode,
    settings_data,
    write_bytes,
)
from records import RUN_ID
from test_clients import _test_certificates
from test_final_review_agent import TEMP_LINE, make_temp

from cairn.server.repair_models import ReviewRequest

# Phase 2's body (Phase 2 spec §6.5, §9.9), in the order the agent writes it.
PHASE_2_KEYS = [
    "review_id",
    "window",
    "decision",
    "reason",
    "evidence",
    "next_step",
    "fallback",
    "expected_version",
    "digest_elapsed_seconds",
    "transcript_cut_seconds",
    "model",
    "digest",
    "raw_output",
]
# §10.3's sentence, for the CLI description and the package docstring.
SENTENCE = (
    "Cairn repair agent: reviews each long explore run of a switched-on project once in its 75-80% window and records "
    "one decision; the server decides whether it is applied."
)
FOLDER_SYMLINK_REMEDY = (
    "repair reviewer pin: the agent's state folder is a symlink, which it does not follow; check state.dir in "
    "repair.yaml, and as root replace the link with a folder of the agent's own: rm {folder} && install -d -m 0700 "
    "-o {user} -g {group} {folder}"
)
# A forked child of a process whose stub servers run threads: Python warns about the fork, which is safe here (the
# child only starts the agent, polls and reviews, and leaves with os._exit).
FORK_WITH_STUBS = pytest.mark.filterwarnings("ignore:This process:DeprecationWarning")


@pytest.fixture
def model_stub() -> Iterator[Callable[..., ModelStub]]:
    yield from model_stubs()


@pytest.fixture
def cairn_stub() -> Iterator[CairnStub]:
    yield from cairn_stubs()


@dataclass
class LiveReviewer:
    """The live reviewer's settings entry, and its stub (an https `StubServer` or a plain-http `ModelStub`)."""

    entry: dict[str, Any]
    stub: StubServer | ModelStub

    @property
    def calls(self) -> int:
        return len(self.stub.requests)


@pytest.fixture
def reviewer(
    stub_server: Callable[..., StubServer], model_stub: Callable[..., ModelStub]
) -> Callable[[Path, str], LiveReviewer]:
    """A reviewer that answers every review with a valid extend: `https`, a stub with a certificate for 127.0.0.1 that a
    throwaway CA signed, the CA file (root's, 0644, in a folder every user can search) as the reviewer's `ca_bundle`;
    or `http`, a plain-http stub on loopback."""

    def make(base: Path, scheme: str) -> LiveReviewer:
        if scheme == "http":
            plain = model_stub(Reply(body=chat_answer(EXTEND)))
            return LiveReviewer(reviewer_entry(base_url=plain.url + "/v1"), plain)
        folder = base / "reviewer-tls"
        folder.mkdir()
        set_mode(folder, 0o755)
        ca, leaf, leaf_key = _test_certificates(folder)
        set_mode(ca, 0o644)
        tls = stub_server(body=chat_answer(EXTEND), tls=(leaf, leaf_key))
        assert tls.url.startswith("https://127.0.0.1:")
        return LiveReviewer(reviewer_entry(base_url=tls.url + "/v1", ca_bundle=ca), tls)

    return make


# --- starting the agent, polling once and reviewing -------------------------------------------------------------------


class _Collector(logging.Handler):
    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self.records: list[tuple[str, str, str]] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append((record.name, record.levelname, record.getMessage()))


@dataclass
class Outcome:
    """One start of the agent and, when it started, its poll and the reviews that poll started."""

    started: bool
    reviewer_pinned: bool | None  # the started agent's, None when it did not start
    idle: bool  # every review it started had ended
    records: list[tuple[str, str, str]]  # (logger, level, message)
    stderr: str

    @classmethod
    def of(cls, result: dict[str, Any]) -> Outcome:
        return cls(**{**result, "records": [tuple(record) for record in result["records"]]})

    def messages(self, prefix: str = "") -> list[str]:
        return [message for _, _, message in self.records if message.startswith(prefix)]


def start_and_review(argv: list[str]) -> dict[str, Any]:
    """`cairn-repair` with these arguments, started as `cli.main` starts it (`start_or_report`), then the review loop
    built as `run_agent` builds it (`RepairAgent.from_started`): one poll, and every review it started, to its end."""
    collector = _Collector()
    package_logger = logging.getLogger("cairn_repair_agent")
    previous_level = package_logger.level
    package_logger.addHandler(collector)
    package_logger.setLevel(logging.DEBUG)
    captured = io.StringIO()
    real_stderr = sys.stderr
    sys.stderr = captured
    idle = False
    try:
        started = cli.start_or_report(cli.build_parser().parse_args(argv))
        if started is not None:
            agent = RepairAgent.from_started(started)
            agent.poll_once()
            idle = agent.wait_idle(60)
    finally:
        sys.stderr = real_stderr
        package_logger.removeHandler(collector)
        package_logger.setLevel(previous_level)
    return {
        "started": started is not None,
        "reviewer_pinned": None if started is None else started.reviewer_pinned,
        "idle": idle,
        "records": collector.records,
        "stderr": captured.getvalue(),
    }


def run_as(host: HostInstall, *extra: str, uid: int = AGENT_UID, groups: tuple[int, ...] = (AGENT_GID,)) -> Outcome:
    """`start_and_review` in a forked child that has dropped to `uid`, as `HostInstall.start` runs the agent; the
    install's own state folder belongs to that user (§13 step 4 b)."""
    os.chown(host.state_dir, uid, groups[0])
    argv = host.argv(*extra)
    return Outcome.of(run_in_child(lambda: start_and_review(argv), uid, groups[0], list(groups)))


def ready_host(host: HostInstall, cairn: CairnStub, live: LiveReviewer) -> None:
    """The Cairn stub lists the run with its window open, the copy is fresh, and the reviewer is the settings file's
    first (the live one)."""
    cairn.runs = [run_view()]
    host.write_settings(settings_data(server=cairn.url, reviewers=[live.entry]))
    write_run_copy(host.root)


def pinned_line(live: LiveReviewer) -> str:
    ca_bundle = "none" if live.entry.get("ca_bundle") is None else "set"
    return (
        f"repair reviewer pinned reviewer=reviewer_local endpoint={endpoint_of(live.entry['base_url'])} proxy=none "
        f"ca_bundle={ca_bundle}"
    )


def posted_flags(cairn: CairnStub) -> list[tuple[str, str | None, Any]]:
    """Each posted review's decision, fallback and `reviewer_pinned`, which must be a JSON boolean."""
    bodies = cairn.posted()
    assert all(type(body.get("reviewer_pinned")) is bool for body in bodies), bodies
    return [(body["decision"], body["fallback"], body["reviewer_pinned"]) for body in bodies]


def _name(lookup: Callable[[int], Any], number: int) -> str:
    """A user's or group's name as the pin's remedy writes it: from pwd or grp, or the number without an entry."""
    try:
        return str(lookup(number)[0])
    except KeyError:
        return str(number)


def never_logs_the_field(outcome: Outcome) -> None:
    """The agent gains no line (spec §13): no record names the field or a `pinned=` value. Paths are left aside: a
    test's temporary folder holds the test's own name."""
    for _, _, message in [*outcome.records, ("", "", outcome.stderr)]:
        words = [word for word in message.split() if "/" not in word]
        assert not any("reviewer_pinned" in word or "pinned=" in word for word in words), message


# --- P3A1 -------------------------------------------------------------------------------------------------------------


# (the reviewer's scheme, the start's flags, whether the agent's user can read local workers' temporary output, the flag
# expected) for the host install, where no isolation reason holds. Readable temporary output gives build step RA2's
# WARNING at the start, which is no isolation reason and does not enter the start's list (§10.1).
NO_REASON_CASES: dict[str, tuple[str, tuple[str, ...], bool, bool]] = {
    "https": ("https", (), False, True),
    "https_allow_shared_user": ("https", ("--allow-shared-user",), False, True),
    "https_readable_worker_temp": ("https", (), True, True),
    "https_allow_shared_user_readable_worker_temp": ("https", ("--allow-shared-user",), True, True),
    "http": ("http", (), False, False),
}
# The start of RA2's WARNING (`test_final_review_agent.TEMP_LINE`).
TEMP_PREFIX = "repair agent can read local workers'"


def readable_worker_temp(system: Path, owner: int) -> str:
    """Make the copy root owner's Claude Code folder and Cairn's pi folder (0755) and a pi spill file of that owner
    (0644) in the /tmp under the isolation check's system root, as the default umask leaves them (`make_temp`); return
    RA2's WARNING, which names the three."""
    make_temp(system, owner, claude=0o755, pi=0o755, spill=0o644)
    return TEMP_LINE.format(paths=f"/tmp/claude-{owner},/tmp/cairn-pi,/tmp/pi-bash-*.log")


def temp_warnings(outcome: Outcome) -> list[tuple[str, str]]:
    return [(level, message) for _, level, message in outcome.records if message.startswith(TEMP_PREFIX)]


@needs_root
@FORK_WITH_STUBS
@pytest.mark.reviewer_pin
@pytest.mark.parametrize("case", list(NO_REASON_CASES))
def test_reviewer_pinned_follows_the_pin_and_isolation(
    case: str, host_install: HostInstall, cairn_stub: CairnStub, reviewer: Callable[[Path, str], LiveReviewer]
) -> None:
    """P3A1, I7: in the host install as the agent's user, where the isolation check finds no reason, an https reviewer
    gives true on the start that pins it and on the next one, whose pin matches: with or without
    `--allow-shared-user`, which then waives nothing (its WARNING says `reasons=none`), and with or without the
    dispatcher's user's temporary output readable by the agent's user: build step RA2's WARNING for it is logged, but
    it is no isolation reason, so no isolation line other than that `reasons=none` is logged, and no ERROR. An http
    reviewer whose pin passed gives false. Each start reviews the open window and posts the reviewer's extend with
    exactly that JSON boolean; the started line shows the endpoint's scheme, and no line names the field. A start whose
    pinned reviewer changed is refused by the pin (the pin did not pass) and sends nothing to the server or the
    reviewer."""
    scheme, flags, readable_temp, expected = NO_REASON_CASES[case]
    live = reviewer(host_install.base, scheme)
    ready_host(host_install, cairn_stub, live)
    temp_warning = [("WARNING", readable_worker_temp(host_install.system, DISPATCHER_UID))] if readable_temp else []
    assert host_install.check() == []

    for start in ("pin_written", "pin_matched"):
        outcome = run_as(host_install, *flags)
        assert outcome.started and outcome.idle, outcome.records
        assert outcome.reviewer_pinned is expected
        assert outcome.messages("repair agent running without isolation") == (
            ["repair agent running without isolation reasons=none"] if flags else []
        )
        assert temp_warnings(outcome) == temp_warning
        assert [message for _, _, message in outcome.records if "isolation" in message] == outcome.messages(
            "repair agent running without isolation"
        )
        assert [message for _, level, message in outcome.records if level == "ERROR"] == []
        assert outcome.messages("repair reviewer pinned") == ([pinned_line(live)] if start == "pin_written" else [])
        (started_line,) = outcome.messages("repair agent started")
        assert f" endpoint={endpoint_of(live.entry['base_url'])} " in started_line
        assert endpoint_of(live.entry["base_url"]).startswith(f"{scheme}://")
        never_logs_the_field(outcome)
    assert posted_flags(cairn_stub) == [("extend", None, expected)] * 2
    assert live.calls == 2

    # The pin does not pass: a pinned field changed. The start is refused, and nothing is posted or sent.
    requests_before = len(cairn_stub.requests)
    host_install.write_settings(
        settings_data(server=cairn_stub.url, reviewers=[{**live.entry, "model": "other-model"}])
    )
    refused = run_as(host_install, *flags)
    assert not refused.started and refused.reviewer_pinned is None
    assert refused.messages("repair reviewer changed") == [
        f"repair reviewer changed since it was pinned fields=model pin={host_install.state_dir / pin.PIN_FILE_NAME}"
    ]
    assert len(cairn_stub.requests) == requests_before and live.calls == 2


def _docker_socket(host: HostInstall, live: LiveReviewer) -> str:
    path = host.system / "run" / "docker.sock"
    path.parent.mkdir(parents=True, exist_ok=True)
    set_mode(path.parent, 0o755)
    write_bytes(path, b"")
    os.chown(path, 0, AGENT_GID)  # root:docker 0660, with the agent's user in that group
    set_mode(path, 0o660)
    return "docker_socket"


def _docker_host(host: HostInstall, live: LiveReviewer) -> str:
    os.environ["DOCKER_HOST"] = "unix:///run/docker.sock"  # the conftest gives the environment back
    return "docker_host"


def _dispatch_config_readable(host: HostInstall, live: LiveReviewer) -> str:
    set_mode(host.dispatch_path, 0o644)
    return "dispatch_config_readable"


def _dispatch_config_missing(host: HostInstall, live: LiveReviewer) -> str:
    host.write_config(dispatch_config_to_check=str(host.home / "moved.yaml"))
    return "dispatch_config_missing"


def _same_user(host: HostInstall, live: LiveReviewer) -> str:
    """Started as the dispatcher's user, the copy root's owner, with its own token; everything else would pass."""
    os.chown(host.token_path, DISPATCHER_UID, AGENT_GID)
    set_mode(host.root, 0o2550)
    os.chown(host.dispatch_path, OTHER_UID, OTHER_GID)
    return "same_user"


def _copy_root_writable(host: HostInstall, live: LiveReviewer) -> str:
    set_mode(host.root, 0o2770)
    return "copy_root_writable"


def _worker_credentials_readable(host: HostInstall, live: LiveReviewer) -> str:
    home = host.base / "home-of-copy-root-owner"
    path = write_bytes(home / ".codex" / "auth.json", '{"note": "a synthetic credential file"}', mode=0o644)
    for folder in (home, path.parent):
        set_mode(folder, 0o755)
    host.homes[DISPATCHER_UID] = str(home)
    return "worker_credentials_readable"


def _readable_path(host: HostInstall, live: LiveReviewer) -> str:
    path = write_bytes(host.home / "repair-dispatcher.token", "fake-dispatcher-token\n", mode=0o644)
    os.chown(path, DISPATCHER_UID, DISPATCHER_UID)
    host.write_config(isolation={"unreadable_paths": [str(path)]})
    return f"readable:{path}"


def _config_writable(host: HostInstall, live: LiveReviewer) -> str:
    """The CA file that the https reviewer's identity is checked against, group-writable (§2.7)."""
    set_mode(live.entry["ca_bundle"], 0o664)
    return "config_writable"


def _secret_writable(host: HostInstall, live: LiveReviewer) -> str:
    set_mode(host.token_path, 0o420)
    return "secret_writable"


def _package_writable(host: HostInstall, live: LiveReviewer) -> str:
    set_mode(host.packages[1], 0o775)
    return "package_writable"


def _settings_writable(host: HostInstall, live: LiveReviewer) -> str:
    set_mode(host.settings_path, 0o660)
    return "settings_writable"


def _state_dir_owner(host: HostInstall, live: LiveReviewer) -> str:
    """Another user's state folder (0755) that holds the agent's own pin of this reviewer, written before the folder
    changed hands: the pin matches, and the agent can start."""
    folder = host.base / "state-another-owner"
    folder.mkdir()
    reviewer_settings = config.ReviewerSettings.model_validate(live.entry)
    pin.check_reviewer_pin(str(folder), reviewer_settings, endpoint_of(live.entry["base_url"]))
    os.chown(folder / pin.PIN_FILE_NAME, AGENT_UID, AGENT_GID)
    os.chown(folder, OTHER_UID, OTHER_GID)
    set_mode(folder, 0o755)
    host.write_config(state={"dir": str(folder)})
    return "state_dir_owner"


def _state_dir_writable(mode: int) -> Callable[[HostInstall, LiveReviewer], str]:
    def make(host: HostInstall, live: LiveReviewer) -> str:
        folder = host.base / f"state-{mode:o}"
        folder.mkdir()
        os.chown(folder, AGENT_UID, AGENT_GID)
        set_mode(folder, mode)
        host.write_config(state={"dir": str(folder)})
        return "state_dir_writable"

    return make


# Each reason alone, as the isolation check's own tests make it (test_isolation.py, test_pin.py), with an https
# reviewer whose pin passes: the state folder's reasons and `same_user` (§17), and every other reason of the check.
REASON_CASES: dict[str, tuple[Callable[[HostInstall, LiveReviewer], str], int]] = {
    "same_user": (_same_user, DISPATCHER_UID),
    "state_dir_owner": (_state_dir_owner, AGENT_UID),
    "state_dir_writable_group": (_state_dir_writable(0o770), AGENT_UID),
    "state_dir_writable_world": (_state_dir_writable(0o707), AGENT_UID),
    "docker_socket": (_docker_socket, AGENT_UID),
    "docker_host": (_docker_host, AGENT_UID),
    "dispatch_config_readable": (_dispatch_config_readable, AGENT_UID),
    "dispatch_config_missing": (_dispatch_config_missing, AGENT_UID),
    "copy_root_writable": (_copy_root_writable, AGENT_UID),
    "worker_credentials_readable": (_worker_credentials_readable, AGENT_UID),
    "readable_path": (_readable_path, AGENT_UID),
    "config_writable": (_config_writable, AGENT_UID),
    "secret_writable": (_secret_writable, AGENT_UID),
    "package_writable": (_package_writable, AGENT_UID),
    "settings_writable": (_settings_writable, AGENT_UID),
}


@needs_root
@FORK_WITH_STUBS
@pytest.mark.reviewer_pin
@pytest.mark.parametrize("case", list(REASON_CASES))
def test_reviewer_pinned_follows_the_pin_and_isolation_with_a_reason(
    case: str, host_install: HostInstall, cairn_stub: CairnStub, reviewer: Callable[[Path, str], LiveReviewer]
) -> None:
    """P3A1, I7: with `--allow-shared-user` and any isolation reason, each `state_dir_*` and `same_user` among them,
    false, although the reviewer is https and its pin passed: the agent starts, its WARNING names exactly that reason,
    and it posts the reviewer's extend with `reviewer_pinned: false`."""
    prepare, uid = REASON_CASES[case]
    live = reviewer(host_install.base, "https")
    ready_host(host_install, cairn_stub, live)
    reason = prepare(host_install, live)

    outcome = run_as(host_install, "--allow-shared-user", uid=uid)
    assert outcome.started and outcome.idle, outcome.records
    assert outcome.messages("repair agent running without isolation") == [
        f"repair agent running without isolation reasons={reason}"
    ]
    assert outcome.reviewer_pinned is False
    assert posted_flags(cairn_stub) == [("extend", None, False)]
    assert live.calls == 1
    never_logs_the_field(outcome)


@needs_root
@FORK_WITH_STUBS
@pytest.mark.reviewer_pin
def test_reviewer_pinned_follows_the_pin_and_isolation_a_symlinked_state_folder(
    host_install: HostInstall,
    cairn_stub: CairnStub,
    reviewer: Callable[[Path, str], LiveReviewer],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P3A1, `state_dir_symlink`, since build step RB1: a symlink as the state folder (to a 0700 folder of the agent's
    own, so no other reason holds) stops the agent at its pin even with `--allow-shared-user`, because the pin opens
    the folder with O_NOFOLLOW; it never starts, so it posts nothing and calls no reviewer, which is stronger than
    `false`. Where the link is replaced by a folder of the agent's own after the isolation check found it (a race the
    pin's open then does not see), the agent starts and pins, and `state_dir_symlink` in its list still gives false."""
    live = reviewer(host_install.base, "https")
    ready_host(host_install, cairn_stub, live)
    home = host_install.base / "agent-home"
    home.mkdir()
    os.chown(home, AGENT_UID, AGENT_GID)
    set_mode(home, 0o755)
    target = home / "state-target"
    target.mkdir()
    os.chown(target, AGENT_UID, AGENT_GID)
    set_mode(target, 0o700)
    link = home / "state"
    link.symlink_to(target)
    host_install.write_config(state={"dir": str(link)})

    refused = run_as(host_install, "--allow-shared-user")
    assert not refused.started and refused.reviewer_pinned is None
    assert refused.messages("repair agent running without isolation") == [
        "repair agent running without isolation reasons=state_dir_symlink"
    ]
    assert refused.messages("repair reviewer pin") == [
        f"repair reviewer pin unusable path={link / pin.PIN_FILE_NAME} reason=unreadable:ENOTDIR",
        FOLDER_SYMLINK_REMEDY.format(
            folder=link, user=_name(pwd.getpwuid, AGENT_UID), group=_name(grp.getgrgid, AGENT_GID)
        ),
    ]
    assert refused.messages("repair agent started") == []
    assert cairn_stub.requests == [] and live.calls == 0
    assert os.listdir(target) == []

    real_state_dir_reasons = isolation.state_dir_reasons

    def replaced_after_the_check(state_dir: str) -> list[str]:
        reasons = real_state_dir_reasons(state_dir)
        os.unlink(state_dir)  # in the child, as the agent's user, whose folder holds the link
        os.mkdir(state_dir, 0o700)
        return reasons

    monkeypatch.setattr(isolation, "state_dir_reasons", replaced_after_the_check)
    raced = run_as(host_install, "--allow-shared-user")
    assert raced.started and raced.idle, raced.records
    assert raced.messages("repair agent running without isolation") == [
        "repair agent running without isolation reasons=state_dir_symlink"
    ]
    assert raced.messages("repair reviewer pinned") == [pinned_line(live)]
    assert not link.is_symlink() and os.listdir(link) == [pin.PIN_FILE_NAME]
    assert raced.reviewer_pinned is False
    assert posted_flags(cairn_stub) == [("extend", None, False)]
    never_logs_the_field(raced)


# (isolation.check's reasons, isolation.state_dir_reasons', the reviewer's scheme, whether this user can read the copy
# root owner's temporary output, the flag expected)
ANY_USER_CASES: dict[str, tuple[list[str], list[str], str, bool, bool]] = {
    "no_reason": ([], [], "https", False, True),
    "readable_worker_temp": ([], [], "https", True, True),
    "same_user": (["same_user"], [], "https", False, False),
    "another_reason": (["copy_root_writable"], [], "https", False, False),
    "state_dir_symlink": ([], ["state_dir_symlink"], "https", False, False),
    "state_dir_owner": ([], ["state_dir_owner"], "https", False, False),
    "state_dir_writable": ([], ["state_dir_writable"], "https", False, False),
    "http": ([], [], "http", False, False),
}


@pytest.mark.parametrize("case", list(ANY_USER_CASES))
def test_reviewer_pinned_follows_the_pin_and_isolation_as_any_user(
    case: str,
    layout: Layout,
    cairn_stub: CairnStub,
    reviewer: Callable[[Path, str], LiveReviewer],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P3A1 without root, in this process: the isolation check's two lists are given (`isolation.check` and
    `isolation.state_dir_reasons` patched), the pin, build step RA2's look at workers' temporary output and everything
    else run as in the agent. True only with both lists empty and an https reviewer, whether or not RA2's WARNING is
    logged (the copy root owner's temporary output readable: it is no isolation reason); any reason of either list,
    waived with `--allow-shared-user`, or an http reviewer gives false, in the started agent and in the posted body."""
    check_reasons, state_reasons, scheme, readable_temp, expected = ANY_USER_CASES[case]
    monkeypatch.setattr(isolation, "check", lambda *args: list(check_reasons))
    monkeypatch.setattr(isolation, "state_dir_reasons", lambda state_dir: list(state_reasons))
    live = reviewer(layout.base, scheme)
    cairn_stub.runs = [run_view()]
    layout.write_settings(settings_data(server=cairn_stub.url, reviewers=[live.entry]))
    write_run_copy(layout.root)
    owner = os.stat(layout.root).st_uid
    temp_warning = [("WARNING", readable_worker_temp(Path(isolation.SYSTEM_ROOT), owner))] if readable_temp else []

    reasons = check_reasons + state_reasons
    outcome = Outcome.of(start_and_review(layout.argv(*(["--allow-shared-user"] if reasons else []))))
    assert outcome.started and outcome.idle, outcome.records
    assert outcome.messages("repair agent running without isolation") == (
        [f"repair agent running without isolation reasons={','.join(reasons)}"] if reasons else []
    )
    assert temp_warnings(outcome) == temp_warning
    assert outcome.reviewer_pinned is expected
    assert posted_flags(cairn_stub) == [("extend", None, expected)]
    never_logs_the_field(outcome)


# --- P3A2 -------------------------------------------------------------------------------------------------------------


def test_the_review_body_is_phase_2s_plus_reviewer_pinned() -> None:
    """P3A2 (§10.1): `Review.body` is Phase 2's body, its keys in Phase 2's order with Phase 2's values (the texts cut
    to the server's limits, `expected_version` the view's integer `version` or null), and then `reviewer_pinned`, the
    value it is given, as a JSON boolean."""
    run = run_view(version=3)
    window = review.window_of(run)
    assert window is not None
    made = review.Review(
        decision="extend",
        reason="The listing is advancing.",
        evidence=("E1 the first listing worked",),
        next_step="List /etc next",
        model=MODEL_NAME,
        digest="d" * (review.DIGEST_POST_MAX_CHARS + 5),
        raw_output="r" * (review.RAW_OUTPUT_POST_MAX_CHARS + 5),
        transcript_cut_seconds=CHECKED_ELAPSED,
    )
    review_id = "rv-" + "0123456789abcdef01234567"
    phase_2 = {
        "review_id": review_id,
        "window": 1,
        "decision": "extend",
        "reason": "The listing is advancing.",
        "evidence": ["E1 the first listing worked"],
        "next_step": "List /etc next",
        "fallback": None,
        "expected_version": 3,
        "digest_elapsed_seconds": ELAPSED_AT_POLL,
        "transcript_cut_seconds": CHECKED_ELAPSED,
        "model": MODEL_NAME,
        "digest": "d" * review.DIGEST_POST_MAX_CHARS,
        "raw_output": "r" * review.RAW_OUTPUT_POST_MAX_CHARS,
    }
    assert list(phase_2) == PHASE_2_KEYS
    for flag in (True, False):
        body = made.body(run, window, review_id, reviewer_pinned=flag)
        assert list(body) == [*PHASE_2_KEYS, "reviewer_pinned"]
        assert body == {**phase_2, "reviewer_pinned": flag}
        assert body["reviewer_pinned"] is flag
        assert f'"reviewer_pinned": {json.dumps(flag)}' in json.dumps(body)

    automatic = review.fallback("model_error", "model_error")
    body = automatic.body({**run, "version": "2"}, window, review_id, reviewer_pinned=True)
    assert list(body) == [*PHASE_2_KEYS, "reviewer_pinned"]
    assert body == {
        **phase_2,
        "decision": "continue",
        "reason": "model_error",
        "evidence": [],
        "next_step": "",
        "fallback": "model_error",
        "expected_version": None,
        "transcript_cut_seconds": None,
        "model": None,
        "digest": None,
        "raw_output": None,
        "reviewer_pinned": True,
    }


def test_the_review_body_is_phase_2s_plus_reviewer_pinned_as_posted(
    layout: Layout, cairn_stub: CairnStub, model_stub: Callable[..., ModelStub]
) -> None:
    """P3A2: what the agent posts is that body, `reviewer_pinned` taken from the started agent through the loop
    (`RepairAgent.from_started`): false for this layout (its own isolation reasons, waived, and a plain-http reviewer),
    and true when the started agent says so; in the request's JSON a boolean. The server's request model accepts the
    body (`ReviewRequest`: a server without the field ignores it, Appendix B)."""
    stub = model_stub(Reply(body=chat_answer(EXTEND)))
    cairn_stub.runs = [run_view()]
    configure(layout, cairn_stub.url, reviewers=[reviewer_entry(base_url=stub.url + "/v1")])
    write_run_copy(layout.root)
    agent = start_agent(layout)  # --allow-shared-user: the layout has reasons of its own
    assert agent.started.reviewer_pinned is False
    agent.loop.poll_once()
    assert agent.loop.wait_idle(60)
    pinned = RepairAgent.from_started(dataclasses.replace(agent.started, reviewer_pinned=True))
    pinned.poll_once()
    assert pinned.wait_idle(60)

    posts = cairn_stub.calls("POST", "/repair/runs/")
    assert [list(post.json()) for post in posts] == [[*PHASE_2_KEYS, "reviewer_pinned"]] * 2
    assert [post.json()["reviewer_pinned"] for post in posts] == [False, True]
    assert b'"reviewer_pinned": false' in posts[0].body and b'"reviewer_pinned": true' in posts[1].body
    for post in posts:
        body = post.json()
        assert (body["decision"], body["window"], body["expected_version"]) == ("extend", 1, 1)
        ReviewRequest.model_validate(body)


# --- P3A3 -------------------------------------------------------------------------------------------------------------


# The server's coded answers (spec §7.2, `repair_error`'s shape), each with a message and a value that must not be
# logged; and the one line the agent logs for each (Phase 2's lines, §10.2).
FINAL_ANSWERS: dict[str, tuple[int, dict[str, Any], tuple[str, str]]] = {
    "409_sealed": (
        409,
        {"detail": {"code": "sealed", "message": "the run is sealed MESSAGE-CANARY", "deadline_at": "VALUE-CANARY"}},
        ("INFO", "repair review refused run={run} window=1 code=sealed"),
    ),
    "422_expected_version_required": (
        422,
        {
            "detail": {
                "code": "expected_version_required",
                "message": "expected_version is required in apply mode MESSAGE-CANARY",
                "expected_version": "VALUE-CANARY",
            }
        },
        ("ERROR", "repair review rejected as invalid run={run} fields=expected_version_required"),
    ),
}


@pytest.mark.parametrize("case", list(FINAL_ANSWERS))
def test_409_sealed_and_422_expected_version_required_are_final(
    case: str,
    layout: Layout,
    cairn_stub: CairnStub,
    model_stub: Callable[..., ModelStub],
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """P3A3 (§10.2): a `409 sealed` and a `422 expected_version_required` are final: one post, no retry (no backoff
    sleep, and no second post while later polls list the window open again), one line with the code and no value of
    the answer (neither its message nor its other fields, in any record or on standard error)."""
    caplog.set_level(logging.DEBUG, logger="cairn_repair_agent")
    status, answer, (level, line) = FINAL_ANSWERS[case]
    stub = model_stub(Reply(body=chat_answer(EXTEND)))
    cairn_stub.runs = [run_view()]
    cairn_stub.posts = [(status, answer)]
    configure(layout, cairn_stub.url, reviewers=[reviewer_entry(base_url=stub.url + "/v1")])
    write_run_copy(layout.root)
    clock = FakeClock()
    agent = start_agent(layout, clock=clock)
    for _ in range(3):
        agent.loop.poll_once()
        assert agent.loop.wait_idle(60)

    assert len(cairn_stub.calls("POST")) == 1 and len(stub.requests) == 1
    assert clock.sleeps == []
    outcomes = ("repair review posted", "repair review refused", "repair review rejected", "repair review failed")
    lines = [
        (record.levelname, record.getMessage())
        for record in caplog.records
        if record.name.startswith("cairn_repair_agent") and record.getMessage().startswith(outcomes)
    ]
    assert lines == [(level, line.format(run=RUN_ID))]
    assert len([record for record in caplog.records if record.getMessage().startswith("repair review started")]) == 1
    logged = "\n".join(record.getMessage() for record in caplog.records) + capsys.readouterr().err
    assert "CANARY" not in logged


# --- P3A4 -------------------------------------------------------------------------------------------------------------


def window_2_view(slice_seconds: int = 900, margin: int = 10) -> tuple[dict[str, Any], int]:
    """A run extended once, as the server shows it in window 2 (spec §6.1, `current_window`, `review_status`): the
    deadline one slice past the budget, version 2, `slices_used` 1, window 2 the last slice with Phase 2's fractions and
    the cut-off `end - margin`, never reviewable, its status `not_reviewable`; and the run's elapsed time at a poll in
    that window's 75-80% part."""
    deadline = BUDGET + slice_seconds
    elapsed = BUDGET + math.floor(0.75 * slice_seconds) + 5
    run = run_view(RUN_ID, version=2, elapsed=elapsed)
    run.update(
        {
            "deadline_at": at(deadline),
            "slices_used": 1,
            "remaining_seconds": deadline - elapsed,
            "window": {
                "number": 2,
                "start_at": at(BUDGET),
                "end_at": at(deadline),
                "seconds": slice_seconds,
                "review_opens_at": at(BUDGET + math.floor(0.75 * slice_seconds)),
                "review_closes_at": at(BUDGET + math.floor(0.80 * slice_seconds)),
                "review_accept_until": at(deadline - margin),
                "reviewable": False,
                "review_status": "not_reviewable",
            },
        }
    )
    return run, elapsed


@pytest.mark.parametrize("status", ["not_reviewable", "open"])
def test_a_window_2_view_gets_no_model_call(
    status: str,
    layout: Layout,
    cairn_stub: CairnStub,
    model_stub: Callable[..., ModelStub],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P3A4 (§10.2): window 2 of an extended run, listed with `reviewable: false` (and its status as the server writes
    it, or `open`, so that `reviewable` alone decides), gets no copy read, no model call and no post, over several
    polls inside its 75-80% part, while a reviewable run listed beside it in the same polls is reviewed once. The same
    view with `reviewable: true` and `open` would be reviewed: a new agent reads its fresh copy and calls the model."""
    window_2, elapsed = window_2_view()
    window_2["window"]["review_status"] = status
    # A run in its window 1 at the same server time: started later, so that this poll is 1360 s into it.
    beside = run_view(SECOND_RUN_ID, start=RUN_START + timedelta(seconds=elapsed - ELAPSED_AT_POLL))
    stub = model_stub(Reply(body=chat_answer(EXTEND)))
    reads: list[str] = []
    real_read = review.read_fresh_copy

    def recording(root: str, project_id: str, run_id: str, *args: Any, **kwargs: Any) -> Any:
        reads.append(run_id)
        return real_read(root, project_id, run_id, *args, **kwargs)

    monkeypatch.setattr(review, "read_fresh_copy", recording)
    cairn_stub.runs = [window_2, beside]
    cairn_stub.server_time = at(elapsed)
    configure(layout, cairn_stub.url, reviewers=[reviewer_entry(base_url=stub.url + "/v1")])
    write_run_copy(layout.root, RUN_ID, checked=elapsed - 2)  # a fresh copy: only the view keeps it from review
    write_run_copy(layout.root, SECOND_RUN_ID)
    agent = start_agent(layout)
    for _ in range(3):
        agent.loop.poll_once()
        assert agent.loop.wait_idle(60)

    assert reads == [SECOND_RUN_ID]
    assert len(stub.requests) == 1 and RUN_ID.encode() not in stub.requests[0].body
    assert SECOND_RUN_ID.encode() in stub.requests[0].body
    assert [post.path for post in cairn_stub.calls("POST")] == [f"/repair/runs/{SECOND_RUN_ID}/reviews"]

    # The control: only the view kept it from review.
    window_2["window"].update({"reviewable": True, "review_status": "open"})
    cairn_stub.runs = [window_2]
    control = start_agent(layout)
    control.loop.poll_once()
    assert control.loop.wait_idle(60)
    assert reads == [SECOND_RUN_ID, RUN_ID]
    assert len(stub.requests) == 2 and RUN_ID.encode() in stub.requests[1].body
    posted = cairn_stub.posted()[-1]
    assert (posted["window"], posted["decision"], posted["expected_version"]) == (2, "extend", 2)


# --- P3A5 -------------------------------------------------------------------------------------------------------------


def test_the_wording_no_longer_says_never_applied() -> None:
    """P3A5 (§10.3): the CLI description and the package docstring are §10.3's sentence, which says the server decides
    whether a decision is applied; neither says "never applied" or "shadow mode" any more, nor does `--help`."""
    parser = cli.build_parser()
    docstring = cairn_repair_agent.__doc__ or ""
    help_text = parser.format_help()
    assert parser.description == SENTENCE
    assert " ".join(docstring.split()) == SENTENCE
    assert SENTENCE in " ".join(help_text.split())
    for text in (parser.description, docstring, help_text):
        assert "never applied" not in text and "shadow mode" not in text


@pytest.mark.parametrize("slice_seconds", [900, 600, 1200])
def test_the_digest_slice_comes_from_the_listing(
    slice_seconds: int, layout: Layout, cairn_stub: CairnStub, model_stub: Callable[..., ModelStub]
) -> None:
    """P3A5 (§10.3): the digest's trusted header states the slice that `GET /repair/runs` reported (900 s by default in
    Phase 3, 600 s from a Phase 2 server, or another), in the digest the reviewer read and in the one posted."""
    stub = model_stub(Reply(body=chat_answer(EXTEND)))
    cairn_stub.polls = [(200, {**poll_body([run_view()]), "slice_seconds": slice_seconds})]
    configure(layout, cairn_stub.url, reviewers=[reviewer_entry(base_url=stub.url + "/v1")])
    write_run_copy(layout.root)
    agent = start_agent(layout)
    agent.loop.poll_once()
    assert agent.loop.wait_idle(60)

    (request,) = stub.requests
    digest = request.json()["messages"][1]["content"]
    (posted,) = cairn_stub.posted()
    assert posted["digest"] == digest
    (header,) = [line for line in digest.splitlines() if line.startswith("time used ")]
    assert header.endswith(f" | extensions used 0 | one extension = {slice_seconds} s")
    assert digest.count("one extension = ") == 1


# --- P3X6: a Phase 2 agent against a Phase 3 server in apply mode (spec §2.7 I7, §17) --------------------------------

# P3X6 runs the agent that Phase 3 is built on (BASE_REV, 228490e) against a Phase 3 server in apply mode, in the
# agent's own suite: the server is served under uvicorn in this process, as test_review_server.py serves the app, and
# the Phase 2 agent is taken with `git archive` and run in a subprocess with the base's repair-agent/src as its
# PYTHONPATH (the paragraph on the Phase 2 code, §17). A Phase 2 agent never sends `reviewer_pinned`, so every extend
# it posts is refused `reviewer_not_pinned` by the apply step (§7.2), and the review is still recorded.

from conftest import AGENT_TOKEN as CONFTEST_AGENT_TOKEN  # noqa: E402

from cairn.server import db, repair, repair_auth, repair_owner, repair_settings, services  # noqa: E402
from cairn.server.app import app as cairn_app  # noqa: E402
from cairn.server.routers import hints as hints_router  # noqa: E402
from cairn.server.routers import intents as intents_router  # noqa: E402
from cairn.server.routers import projects as projects_router  # noqa: E402

BASE_REV = "228490e"  # <rev> (spec §17): the agent Phase 3 is built on; the register uses the Phase 3 server here
REPO = Path(__file__).resolve().parents[2]
P3X6_OWNER_CODE = "test-owner-code-of-the-agent-cross-00"
P3X6_OWNER_HASH = repair_owner.hash_line(P3X6_OWNER_CODE, salt=b"test-salt-agent-crossxx")
P3X6_DISPATCHER_TOKEN = "test-dispatcher-token-agent-cross-0001"  # noqa: S105 - a fake token
P3X6_NOW = "2026-11-14T17:19:20Z"  # 1360 s after the run's start: its window (1350-1440 s) is open
P3X6_STARTED_SECONDS_AGO = 1360


def _git_archive(rev: str, path: str, dest: Path) -> Path:
    """`git archive <rev> <path>` into dest, as switch_off_differential.py takes its base (spec §17); skipped if the
    checkout has no history or lacks the commit."""
    import shutil

    if shutil.which("git") is None:
        pytest.skip(f"no git to take the base commit {rev} with")
    found = subprocess.run(
        ["git", "-C", str(REPO), "rev-parse", "--verify", "--quiet", f"{rev}^{{commit}}"],
        capture_output=True,
        check=False,
    )
    if found.returncode != 0:
        pytest.skip(f"the base commit {rev} is not in this checkout (no history, or a clone that lacks it)")
    archive = subprocess.run(
        ["git", "-C", str(REPO), "archive", "--format=tar", rev, path], capture_output=True, check=True
    ).stdout
    dest.mkdir(parents=True, exist_ok=True)
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        tar.extractall(dest, filter="data")
    return dest / path


@dataclass
class _ApplyServer:
    url: str
    session: requests.Session

    def call(
        self, method: str, path: str, *, token: str | None = None, owner: bool = False, **kwargs: Any
    ) -> requests.Response:
        headers: dict[str, str] = {}
        if token is not None:
            headers[repair_auth.AUTH_HEADER] = token
        if owner:
            headers[repair_owner.OWNER_HEADER] = P3X6_OWNER_CODE
        return self.session.request(method, self.url + path, headers=headers, timeout=30, **kwargs)

    def reviews(self, run_id: str) -> list[dict[str, Any]]:
        response = self.call("GET", f"/repair/runs/{run_id}", token=CONFTEST_AGENT_TOKEN)
        assert response.status_code == 200, response.text
        return response.json()["reviews"]


@contextlib.contextmanager
def apply_server(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[_ApplyServer]:
    """The Phase 3 app in apply mode (an owner code configured), its lifespan off, its clock frozen at P3X6_NOW, and
    its reviewable floor lowered (the server's constant alone, since no Phase 3 dispatcher runs here, spec §17)."""
    monkeypatch.setattr(db, "_db_path", None)
    db.configure(tmp_path / "cairn.db")
    repair.reset_memory()
    repair_auth.reset()
    repair_auth.configure_tokens(CONFTEST_AGENT_TOKEN, P3X6_DISPATCHER_TOKEN)
    repair_settings.configure(apply=True, slice_seconds=900, owner_code_hash=P3X6_OWNER_HASH)
    monkeypatch.setattr(repair, "REVIEWABLE_FLOOR_SECONDS", 0)
    for module in (services, intents_router, projects_router, hints_router, repair):
        monkeypatch.setattr(module, "utcnow", lambda: P3X6_NOW)
    server = uvicorn.Server(
        uvicorn.Config(
            cairn_app, host="127.0.0.1", port=0, log_config=None, access_log=False, lifespan="off", ws="none"
        )
    )
    thread = threading.Thread(target=server.run, name="cairn-apply-server", daemon=True)
    thread.start()
    deadline_at = time.monotonic() + 10
    while not server.started:
        assert time.monotonic() < deadline_at and thread.is_alive(), "the test server did not start"
        time.sleep(0.01)
    port = server.servers[0].sockets[0].getsockname()[1]
    session = requests.Session()
    session.trust_env = False
    try:
        yield _ApplyServer(f"http://127.0.0.1:{port}", session)
    finally:
        session.close()
        server.should_exit = True
        thread.join(timeout=10)
        repair.reset_memory()
        repair_auth.reset()


# The base agent, run in a subprocess: it builds its layout as the `layout` fixture does, configures the stub reviewer
# and this server, writes the run's copy, and reviews one open window. A Phase 2 agent posts no reviewer_pinned.
P3X6_DRIVER = r"""
import json, os, sys
from pathlib import Path

import agentkit, conftest
import cairn_repair_agent
from cairn_repair_agent import config as agent_config
from cairn_repair_agent import isolation

work, server_url, model_url, project_id, run_id, out = sys.argv[1:7]
work = Path(work)
# Point the isolation check's fixed system paths at an empty folder, as the suite's autouse fixture does, so the
# start is clean; a Phase 2 agent's review body is what this test reads, not its start.
system = work / "system"
system.mkdir()
isolation.SYSTEM_ROOT = str(system)
root = work / "transcripts"
root.mkdir()
state = work / "state"
state.mkdir()
os.chmod(state, 0o700)
token_path = work / "agent.token"
token_path.write_text(conftest.AGENT_TOKEN + "\n")
os.chmod(token_path, 0o600)
layout = conftest.Layout(
    base=work,
    config_path=work / "repair.yaml",
    token_path=token_path,
    root=root,
    settings_path=root / agent_config.SETTINGS_FILE_NAME,
    dispatch_path=work / "dispatch.yaml",
    state_dir=state,
)
layout.write_config(
    {
        "token_file": str(token_path),
        "dispatch_config_to_check": str(work / "dispatch.yaml"),
        "transcripts": {"root": str(root)},
        "state": {"dir": str(state)},
    }
)
agentkit.configure(layout, server_url, reviewers=[conftest.reviewer_entry(base_url=model_url + "/v1")])
agentkit.write_run_copy(root, run_id, project_id)
agent = agentkit.start_agent(layout)
agent.loop.poll_once()
assert agent.loop.wait_idle(60), "the base agent's review did not finish"
Path(out).write_text(json.dumps({"agent": cairn_repair_agent.__file__}))
"""


def test_a_phase2_agent_against_a_phase3_server(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, model_stub: Callable[..., ModelStub]
) -> None:
    """P3X6 (I7, §2.7): a Phase 2 agent (BASE_REV, run in a subprocess) reviews one open window on a Phase 3 server in
    apply mode and posts an extend with no `reviewer_pinned`; the apply step refuses it `reviewer_not_pinned` and still
    records the review (spec §7.2, §10.1)."""
    base_src = _git_archive(BASE_REV, "repair-agent/src", tmp_path / "base").parent / "src"
    with apply_server(tmp_path, monkeypatch) as server:
        created = server.call(
            "POST",
            "/projects",
            owner=True,
            json={
                "title": "t",
                "origin": "start",
                "goal": "finish",
                "bootstrap_enabled": False,
                "repair_enabled": True,
            },
        )
        assert created.status_code == 201, created.text
        project_id = created.json()["project"]["id"]
        assert (
            server.call(
                "POST",
                f"/projects/{project_id}/intents",
                json={"from": ["origin"], "description": "d", "creator": "reasoner", "worker": None},
            ).status_code
            == 201
        )
        assert (
            server.call("POST", f"/projects/{project_id}/intents/i001/heartbeat", json={"worker": "w1"}).status_code
            == 200
        )
        run_id = uuid.uuid4().hex
        register = server.call(
            "PUT",
            f"/repair/runs/{run_id}",
            token=P3X6_DISPATCHER_TOKEN,
            json={
                "project_id": project_id,
                "intent_id": "i001",
                "worker": "w1",
                "cli_type": "claudecode",
                "execution": "container",
                "budget_seconds": 1800,
                "session_id": None,
                "started_seconds_ago": P3X6_STARTED_SECONDS_AGO,
                "locator": {"container": "cairn-dispatch-test", "prompt_marker": None},
                "ceiling_seconds": 1800
                + 900
                + 30,  # a wrapper-path run, so the refusal is reviewer_not_pinned, not not_on_wrapper_path
                "seal_margin_seconds": 10,
            },
        )
        assert register.status_code == 201, register.text

        stub = model_stub(Reply(body=chat_answer(EXTEND)))
        out = tmp_path / "agent.json"
        work = tmp_path / "agent-run"
        env = {name: value for name, value in os.environ.items() if not name.startswith(("CAIRN_", "PYTHON"))}
        env.update(
            {
                "PYTHONPATH": os.pathsep.join([str(base_src), str(Path(__file__).resolve().parent)]),
                "PYTHONDONTWRITEBYTECODE": "1",
                "NO_PROXY": "127.0.0.1,localhost",
                "no_proxy": "127.0.0.1,localhost",
            }
        )
        work.mkdir()
        driver = work / "driver.py"
        driver.write_text(P3X6_DRIVER)
        result = subprocess.run(
            [sys.executable, "-B", str(driver), str(work), server.url, stub.url, project_id, run_id, str(out)],
            env=env,
            cwd=work,
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        assert result.returncode == 0, f"base agent failed (exit {result.returncode}):\n{result.stderr[-4000:]}"
        report = json.loads(out.read_text())
        assert Path(report["agent"]).resolve().is_relative_to(base_src.resolve()), report["agent"]
        assert len(stub.requests) == 1  # the base agent made one model call

        reviews = server.reviews(run_id)
        assert len(reviews) == 1, reviews
        (review,) = reviews
        assert (review["decision"], review["source"]) == ("extend", "agent")
        assert (review["mode"], review["applied"]) == ("apply", False)
        assert (review["apply_status"], review["refused_by"]) == ("refused", "reviewer_not_pinned")
