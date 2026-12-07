"""Repair layer (Phase 3): the start-up settings, apply mode and its limits.

Read once, by the app's lifespan at startup, after the role tokens and the owner code (repair_auth.load_tokens,
repair_owner.load), from the server's environment:

- `CAIRN_REPAIR_APPLY`: exactly `1` requests apply mode; any other value, or none, does not, and logs nothing.
- `CAIRN_REPAIR_SLICE_SECONDS` (900, from 60 to 7200): what one extension adds.
- `CAIRN_REPAIR_MAX_EXTENSIONS_PER_RUN` (1, 0 or 1), `CAIRN_REPAIR_MAX_EXTENDED_RUNS` (2, from 0 to 16) and
  `CAIRN_REPAIR_MAX_EXTENSIONS_PER_INTENT` (1, from 0 to 16): the limits of the apply step.

A value is accepted only as a plain decimal integer (ASCII digits, no sign, no leading zero) in its range. A rejected
value logs the variable's name, never the value, keeps the default and blocks apply mode. Apply mode starts only if it
is requested, no setting was rejected, both role tokens are configured and the owner code is ready, checked in that
order; otherwise the server runs in shadow mode, as Phase 2, and the first condition that failed is reported as
`apply_blocked_by`. The server always starts. No HTTP request changes these settings: GET /repair/settings only reports
them, the limits as their effective values, every one 0 in shadow mode, where nothing can be applied.

Until the lifespan reads them, every accessor answers the defaults with apply mode not requested (shadow mode, the slice
of 900 s, every effective limit 0), so an app served with its lifespan off runs as Phase 2. Tests set them with
configure(), after which the lifespan's read does nothing, as repair_auth.configure_tokens does for the tokens; reset()
forgets them, as a restart does, and repair.reset_memory() calls it.
"""

from __future__ import annotations

import logging
import os
import re
import threading
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal

from cairn.server import repair_auth, repair_owner

# The server's repair lines all go through one logger (spec 13).
LOG = logging.getLogger("cairn.server.repair")

BlockedBy = Literal["bad_setting", "tokens_not_configured", "owner_code_not_configured", "owner_code_unusable"]

# Negative Audit (v1): the sub-flag's three states. See docs/specs/negative-audit.md.
NegativeAuditMode = Literal["off", "watch", "live"]

APPLY_VARIABLE = "CAIRN_REPAIR_APPLY"
SLICE_VARIABLE = "CAIRN_REPAIR_SLICE_SECONDS"
MAX_EXTENSIONS_PER_RUN_VARIABLE = "CAIRN_REPAIR_MAX_EXTENSIONS_PER_RUN"
MAX_EXTENDED_RUNS_VARIABLE = "CAIRN_REPAIR_MAX_EXTENDED_RUNS"
MAX_EXTENSIONS_PER_INTENT_VARIABLE = "CAIRN_REPAIR_MAX_EXTENSIONS_PER_INTENT"
# Negative Audit (v1): unset/other = off, "watch" = judge + log only (no writes), "live" = write hints (needs apply mode).
NEGATIVE_AUDIT_VARIABLE = "CAIRN_REPAIR_NEGATIVE_AUDIT"

# The defaults (O9): a slice of 15 minutes, one extension per run, two extended runs at once, one extension per intent
# over all its attempts.
DEFAULT_SLICE_SECONDS = 900
DEFAULT_MAX_EXTENSIONS_PER_RUN = 1
DEFAULT_MAX_EXTENDED_RUNS = 2
DEFAULT_MAX_EXTENSIONS_PER_INTENT = 1

# Each integer setting: its variable, its field, its accepted range and its default. One extension per run at most in
# Phase 3: a second slice would need a reviewable second window, which Phase 3 does not build.
INTEGER_SETTINGS: tuple[tuple[str, str, int, int, int], ...] = (
    (SLICE_VARIABLE, "slice_seconds", 60, 7200, DEFAULT_SLICE_SECONDS),
    (MAX_EXTENSIONS_PER_RUN_VARIABLE, "max_extensions_per_run", 0, 1, DEFAULT_MAX_EXTENSIONS_PER_RUN),
    (MAX_EXTENDED_RUNS_VARIABLE, "max_extended_runs", 0, 16, DEFAULT_MAX_EXTENDED_RUNS),
    (MAX_EXTENSIONS_PER_INTENT_VARIABLE, "max_extensions_per_intent", 0, 16, DEFAULT_MAX_EXTENSIONS_PER_INTENT),
)
_PLAIN_INTEGER = r"0|[1-9][0-9]*"


@dataclass(frozen=True)
class RepairSettings:
    """The start-up settings: what was requested, why apply mode did not start, the slice and the configured limits."""

    apply_requested: bool = False
    apply_blocked_by: BlockedBy | None = None
    slice_seconds: int = DEFAULT_SLICE_SECONDS
    max_extensions_per_run: int = DEFAULT_MAX_EXTENSIONS_PER_RUN
    max_extended_runs: int = DEFAULT_MAX_EXTENDED_RUNS
    max_extensions_per_intent: int = DEFAULT_MAX_EXTENSIONS_PER_INTENT
    # Negative Audit (v1): what the sub-flag requested; the mode in force is negative_audit_mode.
    negative_audit_requested: NegativeAuditMode = "off"

    @property
    def apply_mode(self) -> bool:
        return self.apply_requested and self.apply_blocked_by is None

    @property
    def shadow(self) -> bool:
        return not self.apply_mode

    def effective(self, limit: int) -> int:
        """A configured limit as it is in force: itself in apply mode, 0 in shadow mode."""
        return limit if self.apply_mode else 0

    @property
    def effective_max_extensions_per_run(self) -> int:
        return self.effective(self.max_extensions_per_run)

    @property
    def effective_max_extended_runs(self) -> int:
        return self.effective(self.max_extended_runs)

    @property
    def effective_max_extensions_per_intent(self) -> int:
        return self.effective(self.max_extensions_per_intent)

    @property
    def negative_audit_mode(self) -> NegativeAuditMode:
        """The Negative Audit mode in force: a requested "live" runs as "watch" until apply mode is on (as a requested
        extension does nothing in shadow), so a hint is never written outside apply mode.
        """
        if self.negative_audit_requested == "live":
            return "live" if self.apply_mode else "watch"
        return self.negative_audit_requested


class _SettingsState:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.configured = False
        self.settings = RepairSettings()


_STATE = _SettingsState()


def _accepted(value: str | int, low: int, high: int) -> int | None:
    """`value` if it is a plain decimal integer (or an int) in [low, high], else None."""
    if isinstance(value, bool):
        return None
    if isinstance(value, str):
        # At most as many digits as the range's top: int() never sees a long string.
        if len(value) > len(str(high)) or re.fullmatch(_PLAIN_INTEGER, value) is None:
            return None
        value = int(value)
    return value if low <= value <= high else None


def _blocked_by(rejected: bool) -> BlockedBy | None:
    """Why requested apply mode does not start, the first failed condition in spec 4.1's order, or None."""
    if rejected:
        return "bad_setting"
    if not all(repair_auth.roles_configured().values()):
        return "tokens_not_configured"
    owner = repair_owner.state()
    if owner == "not_configured":
        return "owner_code_not_configured"
    if owner == "unusable":
        return "owner_code_unusable"
    return None


def _negative_audit_requested(raw: str | int | None) -> NegativeAuditMode:
    """The Negative Audit sub-flag: exactly "watch" or "live" enable it; anything else (unset, "0", "off", garbage) is
    off, as the apply flag reads anything but "1" as not requested.
    """
    if raw == "watch":
        return "watch"
    if raw == "live":
        return "live"
    return "off"


def _install(
    requested: bool, values: Mapping[str, str | int | None], negative_audit: NegativeAuditMode = "off"
) -> None:
    fields: dict[str, int] = {}
    rejected = False
    for name, field, low, high, default in INTEGER_SETTINGS:
        raw = values.get(name)
        value = default if raw is None else _accepted(raw, low, high)
        if value is None:
            LOG.warning("repair setting rejected name=%s", name)
            rejected = True
            value = default
        fields[field] = value
    settings = RepairSettings(
        apply_requested=requested,
        apply_blocked_by=_blocked_by(rejected) if requested else None,
        negative_audit_requested=negative_audit,
        **fields,
    )
    with _STATE.lock:
        _STATE.settings = settings
        _STATE.configured = True
    if settings.apply_blocked_by is not None:
        LOG.warning("repair apply mode not started reason=%s", settings.apply_blocked_by)
    elif settings.apply_mode:
        LOG.info(
            "repair apply mode on slice=%ss max_extensions_per_run=%s max_extended_runs=%s max_extensions_per_intent=%s",
            settings.slice_seconds,
            settings.max_extensions_per_run,
            settings.max_extended_runs,
            settings.max_extensions_per_intent,
        )
    if negative_audit == "live" and not settings.apply_mode:
        LOG.warning("repair negative audit live requested but apply mode off reason=running_watch")
    if settings.negative_audit_mode != "off":
        LOG.info("repair negative audit mode=%s", settings.negative_audit_mode)


def load(environ: Mapping[str, str] | None = None) -> None:
    """Read the settings from the environment, once: the app's lifespan calls this at startup, after the role tokens
    and the owner code, and it does nothing once the settings have been configured. Never raises, so the server always
    starts.
    """
    with _STATE.lock:
        if _STATE.configured:
            return
    env = os.environ if environ is None else environ
    _install(
        env.get(APPLY_VARIABLE) == "1",
        {name: env.get(name) for name, *_rest in INTEGER_SETTINGS},
        negative_audit=_negative_audit_requested(env.get(NEGATIVE_AUDIT_VARIABLE)),
    )


def configure(
    *,
    apply: bool = False,
    slice_seconds: int = DEFAULT_SLICE_SECONDS,
    max_extensions_per_run: int = DEFAULT_MAX_EXTENSIONS_PER_RUN,
    max_extended_runs: int = DEFAULT_MAX_EXTENDED_RUNS,
    max_extensions_per_intent: int = DEFAULT_MAX_EXTENSIONS_PER_INTENT,
    negative_audit: NegativeAuditMode = "off",
    owner_code_hash: str | None = None,
) -> None:
    """Install the settings and the owner code for tests, with the checks of the startup read: as if the server
    started with these values (`owner_code_hash` in `CAIRN_REPAIR_OWNER_CODE_HASH`, None for no owner code) and the
    role tokens configured now. The lifespan's reads then do nothing.
    """
    repair_owner.configure(owner_code_hash)
    _install(
        apply,
        {
            SLICE_VARIABLE: slice_seconds,
            MAX_EXTENSIONS_PER_RUN_VARIABLE: max_extensions_per_run,
            MAX_EXTENDED_RUNS_VARIABLE: max_extended_runs,
            MAX_EXTENSIONS_PER_INTENT_VARIABLE: max_extensions_per_intent,
        },
        negative_audit=negative_audit,
    )


def reset() -> None:
    """Forget the settings, as a restart does: the defaults until the next read. For tests (repair.reset_memory)."""
    with _STATE.lock:
        _STATE.configured = False
        _STATE.settings = RepairSettings()


def current() -> RepairSettings:
    """The settings in force: the defaults, with apply mode not requested, until the lifespan reads them."""
    with _STATE.lock:
        return _STATE.settings
