"""Command-line entry point: argparse subcommands, option resolution, dispatch and exit codes.

Port of BGW320-CLI src/cli.ts. Kept deliberately thin: parse -> env defaults + flags -> build the
client -> run the command (inside the session coordinator unless it is purely local) -> render via
format.* or --json -> exit code. Exit codes follow exit_codes.py: 0 ok, 1 negative answer (diff
differs, restore not converged, usage/refusals), 2 could-not-answer (auth, connection, pool full,
dump file, snapshot extraction, page unavailable).
"""

from __future__ import annotations

import argparse
import math
import os
import re
import sys
import textwrap
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal, DecimalException
from pathlib import Path
from time import sleep
from typing import Any

from . import __version__, helpdoc
from . import format as fmt
from .actions import ROUTER_ACTIONS, display_action_payload, get_action, is_opener_button
from .allocation_preflight import (
    AllocationRescanEvidence,
    OwnershipSnapshotPages,
    allocation_preflight_report,
    inspect_allocation_conflicts,
    rescan_allocation_conflicts,
)
from .audit import build_audit, capture_fixture_pack, preflight_fixture_root
from .autorestore import AutorestoreOptions, result_output, run_autorestore
from .client import (
    BGW320Client,
    PostWriteEvidence,
    ResponseReadTimeout,
    RouterResponseError,
    gateway_cgi_redirect,
    normalize_origin,
    observe_post,
    pool_full_metadata,
    resolve_gateway_redirect,
    router_sessions_full,
    session_pool_full_error,
)
from .config import (
    DEFAULT_HOST,
    GlobalOptions,
    env_default_options,
    env_flag,
    env_number,
    env_seconds_ms,
    load_config_file,
    resolve_access_code,
    seconds_to_ms,
)
from .congestion import congestion_time, parse_congestion
from .devices import fetch_device_list
from .diagnostics import (
    DIAG_CONFIRM_TOKEN,
    build_diagnostic_plan,
    diagnostic_button,
    extract_diagnostic_result,
    is_diagnostic_kind,
    poll_diagnostic_result,
)
from .dumpfile import (
    default_dump_path,
    preflight_dump_target,
    read_dump_file,
    snapshot_problem,
    write_dump_file,
)
from .errors import (
    BgwError,
    RouterAuthError,
    RouterConnectionError,
    RouterSessionPoolFullError,
    SnapshotExtractionError,
    UsageError,
    is_page_level_auth_error,
)
from .exit_codes import INTERRUPTED, NEGATIVE_ANSWER, NO_ANSWER, fatal_exit_code
from .fetch import LOGIN_PAGE_ERROR, ParsedPageResult, fetch_parsed_page, is_page_not_found
from .history import open_history
from .mutations import (
    DANGEROUS_PAGES,
    build_mutation_plan,
    build_submit_plan,
    confirm_token_for_page,
    own_submit_button,
    require_own_form,
    resolve_assignment_values,
)
from .operations import (
    OperationResult,
    action_committed,
    action_dry_run,
    diagnostic_committed,
    diagnostic_dry_run,
    quote_arg,
    restore_committed,
    restore_dry_run,
    set_committed,
    set_dry_run,
    submit_committed,
    submit_dry_run,
)
from .pages import (
    list_sections,
    resolve_cgi_page,
    resolve_section_command,
    router_tabs,
    section_for_root,
    tabs_for_section,
)
from .parser import looks_like_login, parse_logs, parse_page, parse_sitemap
from .recovery_state import RecoveryCheckpoint
from .redact import page_sensitive_names, redact_value
from .restore import (
    VERIFY_BEFORE_RETRYING,
    WRITE_REJECTED_PREFIX,
    RestoreOptions,
    RestorePostcondition,
    RestoreStep,
    RestoreStepResult,
    append_sentence,
    build_restore_plan,
    confirm_saved_page,
    confirm_warning_page,
    confirmation_target,
    execute_restore,
    is_transient_verification_status,
    pending_allocation_requests,
    reconnect_verification_reason,
    redirect_answer_page,
    restore_converged,
    router_error_banner,
    sent_guidance,
    write_guidance,
)
from .save_confirmation import no_changes_notice, no_changes_text, save_notification
from .save_result import (
    NO_CHANGES_TEXT,
    UNCONFIRMED_TEXT,
    decide_save_result,
    decision_for_step,
    observed_no_change,
)
from .session import (
    SessionCoordinatorOptions,
    clear_session_state,
    read_session_state,
    record_pool_full_cooldown,
    router_session_identity,
    with_router_session,
)
from .snapshot import (
    BEST_EFFORT_PAGES,
    IPV4_PATTERN,
    OPTIONAL_FORM_PAGES,
    RESERVATION_COLUMNS,
    SNAPSHOT_PAGES,
    Snapshot,
    duplicate_service_names,
    extract_snapshot,
    find_column,
    missing_form_controls,
    missing_table_structure,
    snapshot_pages_for,
    snapshot_read_pages,
    truncated_page_problem,
)
from .snapshot import resolve_include as resolve_dump_include
from .snapshot_diff import diff_snapshots, pages_missing_from_dump, skipped_forward_warnings
from .snapshot_diff import resolve_include as resolve_restore_include
from .sweep import (
    SweepOptions,
    SweepProgressEvent,
    preflight_sweep_output,
    strip_large_payloads,
    sweep_exit_code,
    sweep_router,
    write_sweep_artifacts,
)
from .terminal import printable_error, sanitize_terminal_text
from .types import ParsedPage
from .write_outcome import unanswered_write_step

USER_AGENT = f"bgwcli/{__version__}"
# Delays before the 2nd and 3rd post-save verification re-read (3 attempts total).
VERIFY_RETRY_DELAYS: tuple[float, ...] = (2.0, 4.0)
RESTORE_CONFIRM_TOKEN = "RESTORE"
# autorestore: the printed sticker code the gateway reverts to after a factory reset.
FALLBACK_ACCESS_CODE_ENV = "BGW_FALLBACK_ACCESS_CODE"

PAGE_FETCH_FAILED = 2

SECTION_COMMANDS: dict[str, tuple[str, ...]] = {
    "device": (),
    "broadband": (),
    "home-network": ("home", "lan"),
    "voice": (),
    "firewall": (),
    "diagnostics": ("diagnostic", "diag"),
}
LOCAL_COMMANDS = frozenset({"actions", "coverage", "section", "session", "sitemap", "tabs"})
COMMAND_NAMES: tuple[str, ...] = (
    "check", "auth", "sitemap", "coverage", "tabs", "actions", "session", "action", "sweep", "scan", "schema",
    "audit", "readiness", "section", *SECTION_COMMANDS, "page", "inspect", "devices", "wifi", "nat", "logs",
    "set", "submit", "status", "dump", "diff", "restore", "autorestore", "help", "fixtures-capture",
)

# Injection seam for tests: (options, access_code, *, on_session_wait, user_agent) -> client.
_client_factory: Callable[..., Any] = BGW320Client.from_options


@dataclass
class Command:
    name: str
    args: list[str]
    options: GlobalOptions
    raw: bool = False
    forms: bool = False
    all: bool = False
    commit: bool = False
    full: bool = False
    confirm: str | None = None
    access_code: str | None = None  # resolved once at client build; reused so stdin is never re-read
    protocol: str | None = None
    delay_ms: int = 1000  # --delay / BGW_DELAY are given in seconds (default 1); kept in milliseconds
    limit: int = 20
    include_parsed: bool = False
    pages: list[str] | None = None
    out_dir: str | None = None
    prune: bool = False
    all_clients: bool = False
    # --include <csv|all>: dump = optional form pages to capture besides the core; diff/restore = the
    # pages to compare/restore (None = everything present in the dump). Resolved per command.
    include: list[str] | None = None
    # autorestore: restore passes, seconds between passes, treat any restorable difference as a reset.
    max_passes: int = 3
    wait_seconds: int = 120
    on_any_diff: bool = False
    # --config as given on the command line (None when absent): printed commit commands repeat it.
    config_path: str | None = None
    exit_code: int = field(default=0, compare=False)
    # Clients other than the one `run` built that performed (part of) the command: autorestore's
    # fallback-code client. An interrupt reads the write evidence of all of them.
    evidence_clients: list[Any] = field(default_factory=list, compare=False)

    def output(self, value: Any, table_printer: Callable[[], None]) -> None:
        if self.options.json:
            fmt.print_json(value)
        else:
            table_printer()


# ---------------------------------------------------------------------------------------------
# entry points


def _resolve_value_sources(command: Command) -> None:
    """`set`/`submit` KEY=@- / KEY=@<path> / KEY=@@text values, read before any client exists so a
    secret never has to be in argv. --access-code-stdin and KEY=@- cannot both read stdin."""
    first = {"set": 1, "submit": 2}.get(command.name)
    if first is None or len(command.args) <= first:
        return
    head, assignments = command.args[:first], command.args[first:]
    if command.options.access_code_stdin and any(a.partition("=")[2] == "@-" for a in assignments):
        raise UsageError(
            "--access-code-stdin and KEY=@- both read stdin; export BGW_ACCESS_CODE or use the configuration "
            "file for the access code, or read the value from a file with KEY=@<path>."
        )
    resolved, _ = resolve_assignment_values(assignments)
    command.args = [*head, *resolved]


def main(argv: Sequence[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    json_mode = "--json" in args
    try:
        command = parse_args(args)
        json_mode = command.options.json  # BGW_JSON=true (environment or configuration file) also selects JSON
        _resolve_value_sources(command)
        if command.name == "help":
            target = command_help(command.args[0]) if command.args else None
            sys.stdout.write(target or help_text())
            return 0
        return run(command)
    except RouterSessionPoolFullError as error:
        waited_ms, retry_count = pool_full_metadata(error)
        if json_mode:
            fmt.print_json({
                "ok": False,
                "page": "login",
                "error": str(error),
                "sessionPoolFull": True,
                "waitedMs": waited_ms,
                "retryCount": retry_count,
                "exitCode": NO_ANSWER,
                **_raised_write_evidence(error),
            })
        else:
            sys.stderr.write(f"{printable_error(error)}\n")
        return NO_ANSWER
    except KeyboardInterrupt as interrupt:
        return _report_interrupt(interrupt, json_mode)
    except Exception as error:  # noqa: BLE001 - every error is reported through fatal_exit_code (TS parity)
        # Exit 2 keeps `diff` honest: exit 1 means "the router differs from the dump", never "the dump
        # could not be read" or "the live pages could not be turned into a snapshot".
        code = fatal_exit_code(error)
        if json_mode:
            # JSON callers get a structured answer on stdout for every outcome; stderr keeps the text.
            fmt.print_json({
                "ok": False,
                "error": str(error),
                "exitCode": code,
                "errorType": type(error).__name__,
                **_raised_write_evidence(error),
            })
        # A usage message is the CLI's own multi-line text; every other error may carry router text.
        message = str(error) if isinstance(error, UsageError) else printable_error(error)
        sys.stderr.write(f"{message}\n")
        return code


def _report_interrupt(interrupt: KeyboardInterrupt, json_mode: bool) -> int:
    """Ctrl-C: exit 130 with a one-line stderr note and, with --json, a structured object. When a
    configuration POST may have been sent, the answer says the write state is unknown."""
    evidence = _raised_write_evidence(interrupt)
    if evidence.get("writeAttempted"):
        message = (
            "Interrupted: a configuration write may have been sent and its state is unknown; "
            "re-read the gateway before retrying."
        )
    else:
        message = "Interrupted: no configuration write had been sent."
    if json_mode:
        fmt.print_json({
            "ok": False, "error": message, "exitCode": INTERRUPTED, "errorType": "Interrupted", **evidence,
        })
    sys.stderr.write(f"{message}\n")
    return INTERRUPTED


def _attach_interrupt_evidence(interrupt: KeyboardInterrupt, client: Any, *others: Any) -> None:
    """Record what the transport saw of configuration POSTs on the interrupt, so the report can say
    whether a write may have gone out (the counter moves before the transport runs). `others` are the
    clients that performed the operation instead of `client` (the fallback-code login): each counts
    its own POSTs, so the evidence is read from all of them and a client with a sent POST wins (the
    last such one, being the client the operation ended on); with none, the first readable one."""
    chosen: tuple[int, Any] | None = None
    for candidate in (client, *others):
        observe = getattr(candidate, "observe_writes", None)
        try:
            observed = observe() if callable(observe) else None
            count = observed.attempts if observed is not None and type(observed.attempts) is int else None
        except Exception:  # noqa: BLE001 - instrumentation never replaces the interrupt
            count = None
        if count is None:
            continue
        if chosen is None or count > 0:
            chosen = (count, observed)
    if chosen is None:
        return
    attempts, seen = chosen
    interrupt.write_attempted = attempts > 0
    if attempts > 0:
        answered = seen.responses == attempts
        interrupt.write_evidence = {
            "writeResponseReceived": answered, "writeAttempts": attempts,
            **({"statusCode": seen.last_status} if answered and type(seen.last_status) is int else {}),
        }


def _raised_write_evidence(error: BaseException) -> dict[str, Any]:
    """Write evidence (`writeAttempted`, and when known the acknowledgement/commit state) for an error
    raised after a write POST was observed (absent otherwise)."""
    evidence: dict[str, Any] = {}
    if hasattr(error, "write_attempted"):
        evidence["writeAttempted"] = error.write_attempted
    # An acknowledged write whose verification then lost the session keeps what was observed.
    evidence.update(getattr(error, "write_evidence", None) or {})
    return evidence


def run(command: Command, client: Any | None = None) -> int:
    """Build the client (unless injected) and run the command, inside the session coordinator when needed."""
    if client is None:
        access_code = resolve_access_code(command.options)
        command.access_code = access_code
        on_session_wait = None if command.options.json else _print_session_wait
        client = _client_factory(command.options, access_code, on_session_wait=on_session_wait, user_agent=USER_AGENT)

    try:
        if not uses_session_coordinator(command.name):
            _run_uncoordinated(client, command)
            return command.exit_code

        coordinator = SessionCoordinatorOptions.from_options(command.options)
        if command.name == "autorestore":
            coordinator = replace(coordinator, reuse_expired_cache=True)
        with_router_session(client, coordinator, lambda: run_command(client, command))
        return command.exit_code
    except KeyboardInterrupt as interrupt:
        _attach_interrupt_evidence(interrupt, client, *command.evidence_clients)
        raise


def _run_uncoordinated(client: Any, command: Command) -> None:
    """The local commands (sitemap, coverage) read public pages outside the session coordinator; a full
    pool they observe still records its cooldown before the error propagates."""
    try:
        run_command(client, command)
    except RouterSessionPoolFullError as error:
        record_pool_full_cooldown(client, error, SessionCoordinatorOptions.from_options(command.options))
        raise


def uses_session_coordinator(name: str) -> bool:
    return name not in LOCAL_COMMANDS


def _print_session_wait(event: dict[str, int]) -> None:
    interval = max(1, event["intervalMs"])
    total_retries = max(1, -(-event["timeoutMs"] // interval))
    sys.stderr.write(
        f"Router web session pool is full; waiting {event['intervalMs']}ms before retry "
        f"{event['retryCount'] + 1} of approximately {total_retries}.\n"
    )


# ---------------------------------------------------------------------------------------------
# dispatch


def run_command(client: Any, command: Command) -> dict[str, Any] | None:  # noqa: C901 - one flat switch like cli.ts
    name = command.name
    opts = command.options

    if name == "check":
        result = client.check()
        if result.get("authenticated"):
            # A held (possibly cached) session is only reported once the gateway accepted it.
            result = {**result, "authenticated": _session_accepted(client)}
        if not result["reachable"]:
            command.exit_code = NO_ANSWER  # the gateway did not answer: no verdict on anything else
        command.output(result, lambda: fmt.print_check_result(result["host"], result["reachable"], result["title"]))
        return

    if name == "auth":
        # Always a real login: a cached session would otherwise "verify" a code nobody checked.
        client.login(force=True)
        command.output({"authenticated": True}, lambda: sys.stdout.write("authenticated\n"))
        return

    if name == "sitemap":
        entries = _read_sitemap(client, command)
        if entries is None:
            return
        command.output(entries, lambda: fmt.print_sitemap(entries))
        return

    if name == "coverage":
        entries = _read_sitemap(client, command)
        if entries is None:
            return
        live_pages = [entry.page for entry in entries]
        result = fmt.coverage_output(mapped_pages=[tab.page for tab in router_tabs], live_pages=live_pages)
        command.output(result, lambda: fmt.print_coverage(result))
        return

    if name == "tabs":
        command.output(list(router_tabs), lambda: fmt.print_tabs(router_tabs))
        return

    if name == "actions":
        command.output(list(ROUTER_ACTIONS), lambda: fmt.print_actions(ROUTER_ACTIONS))
        return

    if name == "session":
        _run_session(command)
        return

    if name == "action":
        _run_action(client, command)
        return

    if name in ("sweep", "scan", "schema"):
        scans = _run_sweep(client, command)
        if command.raw and not command.out_dir and not opts.json:
            return
        command.output(scans, lambda: fmt.print_scans(scans))
        return

    if name in ("audit", "readiness"):
        if command.raw:
            # The audit is a compact health summary; it never carries page HTML.
            raise UsageError(f"--raw is not supported by {name}. Use `bgwcli sweep --pages <page> --raw`.")
        audit = build_audit(_run_sweep(client, command, force_compact=True))
        command.output(audit, lambda: fmt.print_audit(audit))
        return

    if name == "fixtures-capture":
        _run_fixture_capture(client, command)
        return

    if name == "section":
        section = _require_arg(command, "section name")
        tabs = tabs_for_section(section)
        if not tabs:
            raise UsageError(f"Unknown section: {section}")
        command.output(tabs, lambda: fmt.print_tabs(tabs))
        return

    if name == "diagnostics" and command.args and is_diagnostic_kind(command.args[0]):
        _run_diagnostic(client, command)
        return

    if name in SECTION_COMMANDS:
        tab = resolve_section_command(name, command.args)
        if tab is None:
            if name == "diagnostics":
                # cli.ts:251 has a dedicated `diagnostics` case with its own message.
                raise UsageError(f"Unknown diagnostics command: {' '.join(command.args) or '(none)'}")
            # Every other section root falls through to the TS default switch case (cli.ts:473).
            raise UsageError(f"Unknown command: {name}\nRun bgwcli help.")
        _print_page(client, command, tab.page, forms=command.forms)
        return

    if name in ("page", "inspect"):
        page = resolve_cgi_page(" ".join(command.args) or _require_arg(command, "page name"))
        _print_page(client, command, page, forms=name == "inspect" or command.forms)
        return

    if name in _DIRECT_PAGES:
        _print_page(client, command, _DIRECT_PAGES[name], forms=command.forms)
        return

    if name == "set":
        _run_set(client, command)
        return

    if name == "submit":
        _run_submit(client, command)
        return

    if name == "status":
        from .status import fetch_status_sections, status_answered

        sections = fetch_status_sections(client, opts.include_secrets)
        if not status_answered(sections):
            command.exit_code = NO_ANSWER  # no section could be read
        command.output(sections, lambda: fmt.print_status_sections(sections))
        return

    if name == "dump":
        _run_dump(client, command)
        return

    if name == "diff":
        _run_diff(client, command)
        return

    if name == "restore":
        return _run_restore(client, command)

    if name == "autorestore":
        return _run_autorestore(client, command)

    raise UsageError(f"Unknown command: {name}\nRun bgwcli help.")


_DIRECT_PAGES = {"devices": "devices", "wifi": "wconfig_unified", "nat": "nattable", "logs": "logs"}


def _read_sitemap(client: Any, command: Command) -> list[Any] | None:
    """The live sitemap's entries, or None after reporting an HTTP error answer as an unavailable
    page (exit 2): an error page parsed as a sitemap would read as an empty or bogus answer."""
    response = client.get_cgi_page("sitemap", auth=False)
    if not 200 <= response.status_code < 300:
        error = f"Router rejected {response.url} with HTTP {response.status_code}."
        failure = ParsedPageResult("sitemap", False, status_code=response.status_code, error=error)
        _report_fetch_failure(command, failure)
        return None
    if _unavailable_answer(command, "sitemap", response):
        return None
    entries = parse_sitemap(response.body)
    if not entries:
        # A "Please wait" document, an empty or truncated body: no live page was listed, which is no
        # answer (the logs table-header rule), never a gateway with zero pages.
        error = "the sitemap answered without any /cgi-bin/*.ha link; it is not read as an empty sitemap"
        _report_fetch_failure(
            command, ParsedPageResult("sitemap", False, response.status_code, error=error, structural=True)
        )
        return None
    return entries


def _unavailable_answer(command: Command, page: str, response: Any) -> bool:
    """Report (exit 2) a 200 answer that is a "Page not found" document or the Login page rather than
    the page: it is never data. True when reported."""
    if looks_like_login(response.body):
        error = LOGIN_PAGE_ERROR
    elif is_page_not_found(parse_page(page, response.body)):
        error = "Page not found"
    else:
        return False
    _report_fetch_failure(command, ParsedPageResult(page, False, response.status_code, error=error))
    return True


def _session_accepted(client: Any) -> bool:
    """True when the gateway serves a protected page to the held session cookies. `check` never
    logs in: a Login-page answer, an HTTP error or a transport fault reads as not authenticated.
    A Login-page answer (or a redirect to login.ha) and a 401/403 are a verdict: the session is
    cleared, so the session coordinator forgets the dead cached copy instead of persisting it (or a
    cookie login.ha set while answering). A full session pool is no answer about the session: with
    --wait-for-session the client's wait loop polls until a slot frees and the session is probed
    once more; otherwise, or when the wait budget runs out, it propagates (exit 2, cooldown recorded).
    The client's own `probe_session_accepted` implements this."""
    return bool(client.probe_session_accepted())


# ---------------------------------------------------------------------------------------------
# command bodies


def _run_session(command: Command) -> None:
    action = command.args[0] if command.args else "status"
    origin = router_session_identity(command.options.host)
    if action == "status":
        state = read_session_state(
            origin, cache_ttl_ms=command.options.session_cache_ttl_ms,
            pool_cooldown_ms=command.options.session_pool_cooldown_ms,
        )
        command.output(state, lambda: fmt.print_session_state(state))
        return
    if action == "clear-cache":
        clear_session_state(origin, command.options.session_lock_timeout_ms)
        command.output({"ok": True, "cleared": True}, lambda: sys.stdout.write("session cache cleared\n"))
        return
    raise UsageError(f"Unknown session command: {action}")


OPENED_TEXT = "The button only opened an editor on the gateway; nothing was saved."


def _fetch_form_page(client: Any, page: str) -> ParsedPageResult:
    """Read `page` for a write plan. A form page that answered without any form control (a "Please
    wait" document, a truncated body) is a failed structural read, never a form with no fields: a
    plan built from it would post a lone field with no Save value, nonce or sibling fields."""
    result = fetch_parsed_page(client, page, include_secrets=True)
    if result.ok and result.parsed is not None:
        unreadable = truncated_page_problem(page, result.parsed) or missing_form_controls(
            page, result.parsed, any_page=True
        )
        if unreadable is not None:
            return ParsedPageResult(page, False, result.status_code, error=unreadable, structural=True)
    return result


def _target_args(command: Command) -> str:
    """The non-secret arguments that select which gateway a printed commit command reaches: the
    resolved host unless it is the default (an explicit --host, or one from BGW_HOST/ROUTER_IP/the
    configuration file, so the command is self-contained) and an explicit --config. Never an access
    code. Empty for the default gateway and no --config."""
    parts: list[str] = []
    host = command.options.host
    try:
        default = normalize_origin(host) == normalize_origin(DEFAULT_HOST)
    except UsageError:
        default = False
    if not default:
        parts.append(f"--host {quote_arg(host)}")
    if command.config_path:
        parts.append(f"--config {quote_arg(command.config_path)}")
    return "".join(f" {part}" for part in parts)


def _with_target(result: OperationResult, command: Command, scope: str = "") -> OperationResult:
    """`result` whose commit command also carries `scope` (flags selecting what it commits) and the
    gateway it was previewed against, so running it as printed commits the same thing there."""
    if not result.commit_command:
        return result
    return replace(result, commit_command=f"{result.commit_command}{scope}{_target_args(command)}")


def _restore_preview(steps: Any, command: Command) -> OperationResult:
    """The restore dry run, whose commit command names this dump file, the --include/--prune scope it
    was planned with and the gateway it was planned against."""
    result = restore_dry_run(steps, RESTORE_CONFIRM_TOKEN)
    path = command.args[0] if command.args and command.args[0] else "<dumpfile>"
    scope = f" --include {quote_arg(','.join(command.include))}" if command.include else ""
    scope += " --prune" if command.prune else ""
    return replace(
        result,
        commit_command=(
            f"bgwcli restore {quote_arg(path)}{scope} --commit --confirm {RESTORE_CONFIRM_TOKEN}{_target_args(command)}"
        ),
    )


def _run_action(client: Any, command: Command) -> None:
    name = _require_arg(command, "action name")
    action = get_action(name)
    if action is None:
        raise UsageError(f"Unknown action: {name}")
    payload = display_action_payload(action, command.options.include_secrets)

    if not command.commit:
        result = _with_target(action_dry_run(action, payload), command)
        command.output(fmt.operation_output(result), lambda: fmt.print_operation(result))
        return

    # `--confirm=` (an empty value, e.g. an unset variable in a script) is a token given, and the wrong one.
    if command.confirm != action.confirm_token and (action.requires_confirmation or command.confirm is not None):
        if action.requires_confirmation:
            raise UsageError(
                f"Refusing to run action '{action.name}'. Re-run with --commit --confirm {action.confirm_token}."
            )
        raise UsageError(
            f"Refusing to run action '{action.name}': --confirm {command.confirm} is not its token. "
            f"Re-run with --commit alone (or --confirm {action.confirm_token})."
        )

    # Every action reads its source page first: a "Please wait" or truncated answer carries no form
    # (and no nonce), so it is refused before any POST.
    page_result = _fetch_form_page(client, action.page)
    if not page_result.ok or page_result.parsed is None:
        _report_fetch_failure(command, page_result)
        return
    sent = PostWriteEvidence()
    answer_bodies: list[str] = []
    if action.button_only:
        outcome = _post_live_button(client, command, action, page_result.parsed, sent)
        if outcome is None:  # already in the requested state: reported, nothing posted
            return
        if action.follow_redirect and isinstance(outcome, RestoreStepResult):
            outcome = _ambiguous_restart_post(outcome, sent)
        if action.follow_redirect and not isinstance(outcome, RestoreStepResult):
            _finish_restart(command, client, action, outcome, sent)
            return
    elif action.form_button:
        # The button lives inside the page's main form: post the live base payload + the button.
        # A submit plan is never blocked (dangerous pages are allowed for explicit buttons) and a
        # missing button raises, so the plan is always postable.
        plan = build_submit_plan(
            action.page, page_result.parsed, action.form_button, [], command.options.include_secrets,
            exact_name=True,
        )
        # The button and its value are checked again on the page the nonce is read from, so a page
        # that changed between the two reads (the toggle flipped) posts nothing.
        answer_started = datetime.now()
        outcome = _post_and_confirm(
            client, action.page, plan.raw_payload, read_redirect=not action.drops_web_server, evidence=sent,
            follow_warning=action.page.startswith("wconfig"),
            submit=(action.form_button, plan.raw_payload[action.form_button]),
            seen=answer_bodies if action.answer_kind else None,
        )
    elif action.post_path:
        post_path = action.post_path
        outcome = _post_observed(
            client, action.page, lambda: client.post_form(action.page, post_path, action.payload),
            describe_raised=True, evidence=sent,
        )
    else:
        outcome = _post_observed(
            client, action.page, lambda: client.post_cgi_page(action.page, action.payload),
            describe_raised=True, evidence=sent,
        )
    resent = _resent_attempts(sent)
    if not isinstance(outcome, RestoreStepResult | tuple):
        # The gateway's notification decides the action like every other write path: a rejection
        # banner is a structured rejection (exit 1); "No changes detected" is unchanged (exit 0).
        outcome = _answer_step(
            client, action.page, outcome, read_redirect=not action.drops_web_server, attempts=resent,
            seen=answer_bodies if action.shows_answer else None,
        ) or (outcome.status_code, _location(outcome.headers))
    if isinstance(outcome, RestoreStepResult):
        if resent is not None and outcome.write_attempts is None:
            outcome = replace(outcome, write_attempts=resent)
        if outcome.status == "unchanged":
            result = replace(
                _with_save_evidence(action_committed(action, None, None), outcome),
                committed=False, outcome="unchanged", result=f"{NO_CHANGES_TEXT}.",
            )
            command.output(fmt.operation_output(result), lambda: fmt.print_operation(result))
            return
        _report_failed_write(command, action_committed(action, None, None), outcome)
        return
    status_code, location = outcome
    if action.handoff_path and _finish_handoff(command, client, action, status_code, location, resent):
        return
    if action.answer_kind == "congestion" and _finish_congestion(
        command, action, status_code, location, resent, answer_bodies, answer_started
    ):
        return
    result = replace(action_committed(action, status_code, location), write_attempts=resent)
    if action.waits_for_speed_result and any(_speed_row_key(row)[0] for row in page_result.parsed.tables):
        # Only a page that showed its result history can show which rows are new; without one (an
        # empty history, e.g. after a factory reset) the POST's own answer is reported as before.
        _finish_speed_test(command, client, page_result.parsed, result)
        return
    if action.shows_answer and answer_bodies:
        result = replace(result, answer=_answer_page(
            location if status_code != 200 else None, action.page, answer_bodies[-1], command.options.include_secrets
        ))
    if action.drops_web_server:
        result = replace(
            result, answer_read=False, write_attempted=True, write_response_received=True,
            result=(
                "The gateway drops its web server or this client's radio for this action, "
                "so its answer page was not read."
            ),
        )
    if action.opener:
        result = replace(
            result, committed=False, outcome="opened", write_attempted=True, write_response_received=True,
            write_performed=False, acknowledgement_observed=False, result=OPENED_TEXT,
        )
    command.output(fmt.operation_output(result), lambda: fmt.print_operation(result))


_GET_REDIRECT_STATUSES = (301, 302, 303)
_RESTART_HANDOFF_PATH = "/cgi-bin/restarting.ha"


def _cause_chain(exc: BaseException):
    """``exc`` and every exception behind it (cause, context, a URLError's reason)."""
    import urllib.error

    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        yield current
        if isinstance(current, urllib.error.URLError) and isinstance(current.reason, BaseException):
            current = current.reason
        else:
            current = current.__cause__ or current.__context__


def _gateway_went_down(exc: BaseException) -> bool:
    """The hand-off GET failed because the gateway reset, refused or cut the connection (an answer
    already in progress ended): it is going down for the reboot."""
    import http.client

    from .client import ResponseEndedEarly

    down = (ConnectionResetError, ConnectionRefusedError, ConnectionAbortedError, BrokenPipeError,
            ResponseEndedEarly, http.client.IncompleteRead)
    return any(isinstance(item, down) for item in _cause_chain(exc))


def _timed_out(exc: BaseException) -> bool:
    return any(isinstance(item, TimeoutError) for item in _cause_chain(exc))


RESTART_UNCERTAIN = "restart may be in progress, check uptime"
_RESTART_UNVERIFIED = (
    "The reboot itself is not verified; 'Time Since Last Reboot' on sysinfo confirms it once the gateway is back."
)
_RESTART_UNCONFIRMED = "the restart is unconfirmed; verify the gateway state"


def _post_live_button(
    client: Any, command: Command, action: Any, parsed: Any, sent: PostWriteEvidence
) -> Any | None:
    """POST exactly {button: the value the page renders} plus the nonce for a button-only action.
    The button is the enabled submit of the page's own form with exactly that HTML name (two of them
    rendering different values are refused), checked again on the page read for the nonce. None when
    only the toggle's opposite button - by the same test - is on the page (already in that state:
    reported as unchanged, nothing posted)."""
    name = action.form_button
    button = own_submit_button(action.page, parsed, name)
    if button is None:
        opposite = action.opposite_button
        if opposite and own_submit_button(action.page, parsed, opposite) is not None:
            result = replace(
                action_committed(action, None, None), committed=False, outcome="unchanged",
                result=f"Nothing posted: the gateway is already in that state ({action.page} offers '{opposite}').",
            )
            command.output(fmt.operation_output(result), lambda: fmt.print_operation(result))
            return None
        # A same-name button of another form gets that form's refusal (and the action to use instead).
        for other in parsed.buttons:
            if other.name == name and not other.disabled:
                require_own_form(action.page, parsed, other)
        raise UsageError(f"Button '{name}' was not found on {action.page}.")
    value = button.value or button.label or button.name
    return _post_observed(
        client, action.page,
        lambda: client.post_cgi_page(action.page, {name: value}, submit=(name, value)),
        describe_raised=True, evidence=sent,
    )


def _ambiguous_restart_post(step: RestoreStepResult, sent: PostWriteEvidence) -> RestoreStepResult:
    """A restart POST answered 5xx, or sent and then not answered in time, may have started the
    reboot: its failed step (exit 2) says so. Other failures keep their own wording. The timeout is
    recognised by its type (`sent.read_timed_out`), never by the error's wording, and only while the
    last POST sent is unanswered (a timeout on the re-login after a Login-page answer is not one)."""
    error = step.error or ""
    server_error = step.write_response_received is True and (step.status_code or 0) >= 500
    read_timeout = sent.read_timed_out and sent.attempted is not False and sent.response_received is not True
    if step.status != "failed" or not (server_error or read_timeout):
        return step
    return replace(step, error=append_sentence(error, f"The {RESTART_UNCERTAIN}"))


def _finish_restart(command: Command, client: Any, action: Any, response: Any, sent: PostWriteEvidence) -> None:
    """Report a restart POST the gateway answered. Only a 301/302/303 to its restarting page leads to
    the hand-off; any other answer (inline 200, another status) leaves the restart unconfirmed."""
    resent = _resent_attempts(sent)
    status_code, location = response.status_code, _location(response.headers)
    result = replace(
        action_committed(action, status_code, location), write_attempts=resent,
        answer_read=False, write_attempted=True, write_response_received=True,
    )
    posted_path = f"/cgi-bin/{action.post_path or action.page + '.ha'}"
    if status_code in _GET_REDIRECT_STATUSES:
        failed_exit, text, read = _request_redirect_handoff(client, location, posted_path, status_code, resent)
    elif status_code == 200:
        failed_exit, text, read = _inline_restart_answer(action.page, response.body or "")
    else:
        failed_exit, text, read = NO_ANSWER, (
            f"the restart POST was answered HTTP {status_code}, not with a redirect to the gateway's "
            f"restarting page; {_RESTART_UNCONFIRMED}"
        ), False
    if failed_exit is None:
        result = replace(result, result=text)
    else:
        command.exit_code = failed_exit
        result = replace(result, committed=False, outcome="failed", answer_read=read, warning=text, result=None)
    command.output(fmt.operation_output(result), lambda: fmt.print_operation(result))


def _answer_page(location: str | None, page: str, body: str, include_secrets: bool) -> dict[str, Any]:
    """The results page an action's answer led to, as reported in `answer`: its page name (from the
    redirect, else the action's own page), title, values and tables, redacted like `page` output."""
    match = re.search(r"/cgi-bin/([a-z0-9_]+)\.ha", location or "", re.IGNORECASE)
    name = match.group(1).lower() if match else page
    parsed = parse_page(name, body, include_secrets=include_secrets)
    return {"page": name, "title": parsed.title, "values": parsed.values, "tables": parsed.tables}


SPEED_TEST_WAIT_SECONDS = 90.0
SPEED_TEST_POLL_SECONDS = 5.0
SPEED_UNCERTAIN = "speed test may still be running; check `bgwcli page speed`"


def _speed_row_key(row: dict[str, str]) -> tuple[str, str]:
    return (row.get("Time", ""), row.get("Direction", "").lower())


def _finish_speed_test(command: Command, client: Any, before_page: Any, result: OperationResult) -> None:
    """Wait (bounded) for the speed test's new upstream and downstream rows on speed.ha and report
    them as `answer`. Rows present before the POST are never reported; a read that fails while the
    test runs is retried until the deadline. No new pair in time: exit 2, the test may still run."""
    from . import restore as restore_module

    before = {_speed_row_key(row) for row in (before_page.tables if before_page is not None else [])}
    deadline = restore_module.monotonic() + SPEED_TEST_WAIT_SECONDS
    new_rows: list[dict[str, str]] = []
    finished = False
    while not finished and restore_module.monotonic() < deadline:
        restore_module.sleep(SPEED_TEST_POLL_SECONDS)
        try:
            page = parse_page("speed", client.get_cgi_page("speed").body or "")
            new_rows = [row for row in page.tables if _speed_row_key(row) not in before]
        except RouterSessionPoolFullError:
            raise
        except BgwError:
            continue  # the gateway can be busy while the test runs: read again until the deadline
        finished = {"upstream", "downstream"} <= {_speed_row_key(row)[1] for row in new_rows}
    if not finished:
        command.exit_code = NO_ANSWER
        failed = replace(
            result, committed=False, outcome="failed", warning=SPEED_UNCERTAIN, result=None,
            answer={"page": "speed", "title": "Speed Test", "values": {}, "tables": new_rows} if new_rows else None,
        )
        command.output(fmt.operation_output(failed), lambda: fmt.print_operation(failed))
        return
    latest = {}
    for row in new_rows:
        latest.setdefault(_speed_row_key(row)[1], row)
    down, up = latest["downstream"], latest["upstream"]

    def mbps(row: dict[str, str]) -> str:
        try:
            return f"{float(row.get('Mbps', '')):.2f} Mbps"
        except ValueError:
            return row.get("Mbps", "?")

    done = replace(
        result, answer_read=True,
        answer={"page": "speed", "title": "Speed Test", "values": {}, "tables": [down, up]},
        result=(
            f"Speed test finished: downstream {mbps(down)} ({down.get('Result', '?')}), "
            f"upstream {mbps(up)} ({up.get('Result', '?')})."
        ),
    )
    command.output(fmt.operation_output(done), lambda: fmt.print_operation(done))


CONGESTION_FRESHNESS = timedelta(minutes=10)


def _finish_congestion(
    command: Command, action: Any, status_code: int, location: str | None, attempts: int | None,
    bodies: list[str], started: datetime,
) -> bool:
    """Report the Wi-Fi Congestion table the accepted detection left on lanstatistics.ha (the page its
    statspost.ha hand-off redirects back to, read in the same session). A missing table, or one whose
    time is more than CONGESTION_FRESHNESS before the run started (another run's results), leaves the
    detection unconfirmed (exit 2)."""
    base = replace(action_committed(action, status_code, location), write_attempts=attempts)
    results = parse_congestion(bodies[-1]) if bodies else None
    when = congestion_time(results) if results else None
    if results is None or (when is not None and when < started - CONGESTION_FRESHNESS):
        command.exit_code = NO_ANSWER
        reason = "no results table" if results is None else f"only results from {results.get('time')}"
        result = replace(
            base, committed=False, outcome="failed", write_attempted=True, write_response_received=True,
            answer_read=bool(bodies), result=None,
            warning=(
                f"the gateway accepted the detection but showed {reason}; congestion results for this run "
                "were not seen; check `bgwcli page lanstatistics` from the same session or run it again"
            ),
        )
        command.output(fmt.operation_output(result), lambda: fmt.print_operation(result))
        return True
    channels = results["channels"]
    def score(row: dict[str, str]) -> int:
        value = row.get("Congestion Score") or ""
        return int(value) if value.isdigit() else 0

    best = max(channels, key=score)
    result = replace(
        base,
        result=(
            f"Congestion detection finished at {results.get('time') or 'an unknown time'}: "
            f"{len(channels)} channels scored; best channel {best.get('Channel')} "
            f"(score {best.get('Congestion Score')}, {best.get('AP Count')} APs). Scores run 1-10, 10 is best."
        ),
        answer={
            "page": "lanstatistics", "title": "Wi-Fi Congestion",
            "values": {"Time": results.get("time") or ""}, "tables": channels,
        },
    )
    command.output(fmt.operation_output(result), lambda: fmt.print_operation(result))
    return True


SCAN_UNCERTAIN = "scan may be in progress; check the 5 GHz channel in a minute"


def _finish_handoff(
    command: Command, client: Any, action: Any, status_code: int, location: str | None, attempts: int | None
) -> bool:
    """Request the page an accepted write handed off to (`action.handoff_path`), once, as a browser
    does: the channel scan runs only when wrestart.ha is requested. Returns False, sending nothing, when
    the answer is not a 301/302/303 to that path on the gateway (the caller then reports the POST's
    own answer as before); a redirect to another origin is reported unconfirmed (exit 2), never
    requested. The hand-off counts as done only when it redirects back to the action's own page.
    A timeout or a dropped connection there leaves the scan possibly running (exit 2)."""
    posted_path = f"/cgi-bin/{action.page}.ha"
    kind, target = resolve_gateway_redirect(_gateway_origin(client), posted_path, location)
    base = replace(
        action_committed(action, status_code, location), write_attempts=attempts,
        write_attempted=True, write_response_received=True,
    )

    def unconfirmed(text: str, *, read: bool, exit_code: int = NO_ANSWER) -> bool:
        command.exit_code = exit_code
        result = replace(base, committed=False, outcome="failed", answer_read=read, warning=text, result=None)
        command.output(fmt.operation_output(result), lambda: fmt.print_operation(result))
        return True

    if status_code not in _GET_REDIRECT_STATUSES or kind in ("none", "malformed"):
        return False
    if kind == "other-origin":
        return unconfirmed(
            f"the {action.name} POST redirected to another origin ({location}), which is never requested; "
            f"{_RESTART_UNCONFIRMED}", read=False,
        )
    if target.path != action.handoff_path:
        return False
    try:
        response = client.get_redirect_target(location or "", posted_path, action.handoff_path)
    except RouterSessionPoolFullError:
        raise
    except (BgwError, OSError) as exc:
        if _timed_out(exc) or _gateway_went_down(exc):
            return unconfirmed(f"the hand-off page {location} did not answer ({exc}); {SCAN_UNCERTAIN}", read=False)
        return unconfirmed(f"the hand-off page {location} could not be requested ({exc}); {SCAN_UNCERTAIN}",
                           read=False)
    if response is None:
        return unconfirmed(f"the hand-off page {location} was not requested; {_RESTART_UNCONFIRMED}", read=False)
    status = response.status_code
    body = response.body or ""
    if router_sessions_full(body):
        client.clear_session()
        raise session_pool_full_error()
    back_kind, back = (resolve_gateway_redirect(_gateway_origin(client), action.handoff_path,
                                                _location(response.headers))
                       if 300 <= status < 400 else ("none", None))
    login_redirect = back_kind == "ok" and back.path.lower() == "/cgi-bin/login.ha"
    if login_redirect or status in (401, 403) or looks_like_login(body):
        client.clear_session()
        return unconfirmed(
            f"the hand-off page {location} answered with the login page or HTTP {status}: the session was "
            f"lost; {SCAN_UNCERTAIN}", read=True,
        )
    if back_kind == "ok" and back.path == posted_path:
        result = replace(
            base, answer_read=True,
            result=(
                f"Channel scan requested: the gateway ran {location} and returned to {action.page}.ha "
                f"(HTTP {status}). The channel can stay the same when it is already the best one."
            ),
        )
        command.output(fmt.operation_output(result), lambda: fmt.print_operation(result))
        return True
    banner = router_error_banner(body) if status == 200 else None
    if banner and not no_changes_text(banner):
        return unconfirmed(f"{WRITE_REJECTED_PREFIX}{banner}", read=True, exit_code=NEGATIVE_ANSWER)
    return unconfirmed(
        f"the hand-off page {location} answered HTTP {status}, not with a redirect back to "
        f"{action.page}.ha; {SCAN_UNCERTAIN}", read=True,
    )


def _inline_restart_answer(page: str, body: str) -> tuple[int | None, str, bool]:
    """A restart POST answered inline (HTTP 200): a rejection banner is a negative answer (exit 1);
    anything else - "No changes detected", a plain page, a page past the parser's bounds - means the
    gateway did not hand off to its restarting page: unconfirmed (exit 2)."""
    try:
        parsed = parse_page(page, body)
        banner = router_error_banner(body)
    except BgwError as exc:
        return NO_ANSWER, f"the restart POST's answer could not be read ({exc}); {_RESTART_UNCONFIRMED}", True
    if not parsed.truncated and banner and not no_changes_text(banner):
        return NEGATIVE_ANSWER, f"{WRITE_REJECTED_PREFIX}{banner}", True
    detail = (
        "a page larger than the parser's bounds" if parsed.truncated
        else f'"{NO_CHANGES_TEXT}"' if (banner or no_changes_notice(body)) else "a page"
    )
    return NO_ANSWER, (
        f"the restart POST was answered inline (HTTP 200) with {detail}, not with a redirect to the "
        f"gateway's restarting page; {_RESTART_UNCONFIRMED}"
    ), True


def _request_redirect_handoff(
    client: Any, location: str | None, posted_path: str, post_status: int, attempts: int | None
) -> tuple[int | None, str, bool]:
    """Load the gateway's restarting page the restart POST redirected to (301/302/303), as the browser
    does. Returns (exit code or None, text, answer read).

    Exit 0 (restart requested, reboot not verified) only when the gateway clearly went down or served
    the page: a 2xx restarting page without a refusal, or the connection reset, refused or cut
    mid-answer. A 5xx or a timeout is ambiguous: exit 2, "restart may be in progress, check uptime".
    A rejection banner is a negative answer (exit 1). A Login page or 401/403 forgets the session; a
    full session pool raises with the write evidence. Anything else - a redirect elsewhere (never
    requested), another 3xx/4xx, Page not found, "No changes detected", a page past the parser's
    bounds, a request that failed before the gateway answered - is unconfirmed (exit 2)."""
    from .fetch import is_page_not_found

    try:
        response = client.get_redirect_target(location or "", posted_path, _RESTART_HANDOFF_PATH)
    except RouterSessionPoolFullError:
        raise
    except (BgwError, OSError) as exc:
        # A timeout wins: the request deadline cuts the socket, so a deadline cut can surface as a
        # reset wrapped in the timeout, and it is the client giving up, not the gateway going down.
        if _timed_out(exc):
            return NO_ANSWER, (
                f"the restart hand-off page {location} did not answer in time; {RESTART_UNCERTAIN}"
            ), False
        if _gateway_went_down(exc):
            return None, (
                f"Restart requested: the gateway redirected to {location} and then reset, refused or cut "
                f"the connection ({exc}), as it does when it goes down for the reboot. {_RESTART_UNVERIFIED}"
            ), False
        return NO_ANSWER, (
            f"the restart hand-off page {location} could not be requested ({exc}); {_RESTART_UNCONFIRMED}"
        ), False
    if response is None:
        return NO_ANSWER, (
            f"the restart POST was answered with a redirect to {location or '(no location)'!s}, not to the "
            f"gateway's restarting page; {_RESTART_UNCONFIRMED}"
        ), False
    body = response.body or ""
    status = response.status_code
    if router_sessions_full(body):
        client.clear_session()
        sent = "once" if not attempts or attempts == 1 else f"{attempts} times"
        error = session_pool_full_error()
        error.args = (
            f"{error} The restart POST was sent {sent} and answered HTTP {post_status}; {_RESTART_UNCONFIRMED}.",
        )
        error.write_attempted = True
        error.write_evidence = {
            **(getattr(error, "write_evidence", None) or {}),
            "writeResponseReceived": True, "writeAttempts": attempts or 1, "statusCode": post_status,
        }
        raise error
    login_redirect = False
    if 300 <= status < 400:
        kind, target = resolve_gateway_redirect(_gateway_origin(client), _RESTART_HANDOFF_PATH,
                                                _location(response.headers))
        login_redirect = kind == "ok" and target.path.lower() == "/cgi-bin/login.ha"
    if status in (401, 403) or looks_like_login(body) or login_redirect:
        client.clear_session()
        return NO_ANSWER, (
            f"the restart hand-off page {location} answered with the login page or HTTP {status}: the "
            f"session was lost and {_RESTART_UNCONFIRMED}"
        ), True
    if status >= 500:
        return NO_ANSWER, f"the restart hand-off page {location} answered HTTP {status}; {RESTART_UNCERTAIN}", True
    if 300 <= status < 500:
        return NO_ANSWER, f"the restart hand-off page {location} answered HTTP {status}; {_RESTART_UNCONFIRMED}", True
    # Only a 2xx answer that serves a page is the restarting page: a 1xx, a 204/205 or an empty body
    # carries no page at all.
    if not 200 <= status < 300 or status in (204, 205) or not body.strip():
        return NO_ANSWER, (
            f"the restart hand-off page {location} answered HTTP {status} without a page; {_RESTART_UNCONFIRMED}"
        ), True
    try:
        parsed = parse_page("restarting", body)
        banner = router_error_banner(body)
    except BgwError as exc:
        return NO_ANSWER, (
            f"the restart hand-off page {location} could not be read ({exc}); {_RESTART_UNCONFIRMED}"
        ), True
    if parsed.truncated:
        return NO_ANSWER, (
            f"the restart hand-off page {location} is larger than the parser's bounds; {_RESTART_UNCONFIRMED}"
        ), True
    if banner and not no_changes_text(banner):
        return NEGATIVE_ANSWER, f"{WRITE_REJECTED_PREFIX}{banner}", True
    if (banner and no_changes_text(banner)) or no_changes_notice(body):
        return NO_ANSWER, f'the gateway answered the restart with "{NO_CHANGES_TEXT}"; {_RESTART_UNCONFIRMED}', True
    if is_page_not_found(parsed):
        return NO_ANSWER, f"the restart hand-off page {location} is a Page-not-found page; {_RESTART_UNCONFIRMED}", True
    return None, (
        f"Restart requested: the gateway redirected to {location} and served it (HTTP {status}). {_RESTART_UNVERIFIED}"
    ), False


def _run_diagnostic(client: Any, command: Command) -> None:
    kind = command.args[0]
    if len(command.args) < 2 or not command.args[1]:
        raise UsageError(f"Missing target for diagnostics {kind}.")
    target = command.args[1]
    if command.commit and command.confirm is not None and command.confirm != DIAG_CONFIRM_TOKEN:
        raise UsageError(
            f"Refusing to run diagnostic '{kind}': --confirm {command.confirm} is not its token. "
            f"Re-run with --commit alone (or --confirm {DIAG_CONFIRM_TOKEN})."
        )

    diag_page = fetch_parsed_page(client, "diag", include_secrets=True)
    truncated = truncated_page_problem("diag", diag_page.parsed) if diag_page.ok else None
    if truncated is not None:
        diag_page = ParsedPageResult("diag", False, diag_page.status_code, error=truncated, structural=True)
    if not diag_page.ok or diag_page.parsed is None:
        _report_fetch_failure(command, diag_page)
        return
    plan = build_diagnostic_plan(
        diag_page.parsed, kind, target, command.protocol, command.options.include_secrets
    )

    if not command.commit:
        protocol = {"IPv4": " --ipv4", "IPv6": " --ipv6"}.get(command.protocol or "", "")
        result = _with_target(
            diagnostic_dry_run(kind, target, plan.display_payload, diagnostic_button(kind)), command, protocol
        )
        command.output(fmt.operation_output(result), lambda: fmt.print_operation(result))
        return

    sent = PostWriteEvidence()
    response = _post_observed(
        client, "diag", lambda: client.post_cgi_page("diag", plan.raw_payload), describe_raised=True,
        evidence=sent,
    )
    if isinstance(response, RestoreStepResult):
        _report_failed_write(command, diagnostic_committed(kind, target, None, None), response)
        return
    resent = _resent_attempts(sent)
    redirect_bodies: list[str] = []
    banner = _answer_banner(client, "diag", response, redirect_bodies, attempts=resent)
    if isinstance(banner, RestoreStepResult):
        _report_failed_write(command, diagnostic_committed(kind, target, response.status_code, None), banner)
        return
    if banner:
        # The gateway refused the diagnostic form (inline banner on a 200, or on the redirect target):
        # a structured rejection (exit 1), not a run to poll.
        step = _rejection_step("diag", response.status_code, _location(response.headers), banner, resent)
        _report_failed_write(command, diagnostic_committed(kind, target, response.status_code, None), step)
        return
    result_page = parse_page("diag", response.body, include_secrets=command.options.include_secrets)
    text = extract_diagnostic_result(result_page)
    if not text:
        # The gateway runs diagnostics asynchronously: the POST answers 302 with an empty body and the
        # ProgressWindow fills a few seconds later. Poll the page until the output is present and stable.
        try:
            # The redirect target read for the banner is the first result page, never discarded.
            text, polled = poll_diagnostic_result(
                client, include_secrets=command.options.include_secrets,
                initial_body=redirect_bodies[0] if redirect_bodies else None,
            )
        except (RouterResponseError, RouterConnectionError, RouterAuthError) as exc:
            if isinstance(exc, RouterAuthError) and not is_page_level_auth_error(exc):
                # Session lost or pool full after the diagnostic POST was answered: it still raises,
                # carrying the evidence that the diagnostic was sent once.
                exc.args = (_write_evidence_guidance(str(exc), sent),)
                exc.write_attempted = True
                if sent.response_received is True:
                    exc.write_evidence = {**(getattr(exc, "write_evidence", None) or {}), "writeResponseReceived": True}
                _add_write_attempts(exc, resent)
                raise
            _report_unread_diagnostic(command, kind, target, response, result_page, exc, resent)
            return
        if polled is not None:
            result_page = polled
    operation = diagnostic_committed(
        kind, target, response.status_code,
        text
        or (
            # Starting the diagnostic was the write, and the gateway accepted it (exit 0); its output
            # simply did not appear within the poll window.
            f"The diagnostic was started (router returned status {response.status_code}); its result is "
            "not yet available. Run 'bgwcli page diag' to read it later."
        ),
    )
    operation = replace(operation, write_attempts=resent)
    command.output(
        {**fmt.operation_output(operation), "resultAvailable": bool(text),
         "pageResult": fmt.parsed_page_output(result_page)},
        lambda: fmt.print_operation(operation),
    )


def _report_unread_diagnostic(
    command: Command, kind: str, target: str, response: Any, result_page: Any, error: Exception,
    attempts: int | None = None,
) -> None:
    """The diagnostic POST was answered, so the run started, but reading its result failed: the run
    is reported as committed with the POST's evidence, and the missing result is "no answer" (exit 2).
    `attempts` is the POST count of a diagnostic re-sent after a Login-page answer."""
    started = (
        "started once" if attempts is None
        else f"started {attempts} times (a Login-page answer forces one re-login and re-send)"
    )
    operation = replace(
        diagnostic_committed(kind, target, response.status_code, None),
        outcome="applied", location=_location(response.headers),
        warning=append_sentence(
            f"could not read the diagnostic result: {error}",
            f"The diagnostic was {started}; run 'bgwcli page diag' to read its output later.",
        ),
        write_attempted=True, write_response_received=True, write_attempts=attempts,
    )
    command.exit_code = NO_ANSWER
    command.output(
        {**fmt.operation_output(operation), "pageResult": fmt.parsed_page_output(result_page)},
        lambda: fmt.print_operation(operation),
    )


def _has_settable_control(parsed: Any) -> bool:
    """True when the page carries an input other than a hidden one (buttons are never in `fields`),
    a select or a textarea: the controls `set` can change."""
    return bool(
        parsed.selects or parsed.textareas
        or any(f.type.lower() != "hidden" for f in parsed.fields)
    )


def _run_set(client: Any, command: Command) -> None:
    page = resolve_cgi_page(_require_arg(command, "page name"))
    assignments = command.args[1:]
    if not assignments:
        raise UsageError("Missing KEY=VALUE assignment.")
    confirmation = confirm_token_for_page(page)
    if command.commit:
        if page in DANGEROUS_PAGES:
            raise UsageError(
                f"Refusing to mutate dangerous page '{page}'. Use an explicit action command if supported."
            )
        if command.confirm != confirmation:
            raise UsageError(f"Refusing to commit changes to '{page}'. Re-run with --commit --confirm {confirmation}.")

    page_result = _fetch_form_page(client, page)
    if not page_result.ok or page_result.parsed is None:
        _report_fetch_failure(command, page_result)
        return
    if not _has_settable_control(page_result.parsed):
        if page == "ipalloc":
            # The reservation editor is closed: `submit ipalloc Allocate_<n>` opens it, and its
            # `alloc_<mac>` select is what `set` then changes.
            raise UsageError(
                "The ipalloc page has no settable fields until an allocation editor is open (only buttons "
                "or hidden inputs are shown). Run 'submit ipalloc Allocate_<n>' to open the editor, then "
                "'set ipalloc alloc_<mac>=<ip>'."
            )
        raise UsageError(
            f"The {page} page has no settable fields (only buttons or hidden inputs), so there is "
            f"nothing for 'set' to change. Use 'submit {page} <button>' or 'action' for its buttons."
        )
    plan = build_mutation_plan(page, page_result.parsed, assignments, command.options.include_secrets)
    if plan.blocked:
        raise UsageError(plan.reason or "Mutation blocked.")

    if not command.commit:
        result = _with_target(set_dry_run(plan, confirmation), command)
        command.output(fmt.operation_output(result), lambda: fmt.print_operation(result))
        return

    if _report_wifi_save(client, command, page, plan, "set"):
        return
    if _report_lan_save(client, command, page, plan, page_result.parsed, "set"):
        return
    sent = PostWriteEvidence()
    status_code, location, saved = _confirm_save(client, page, plan.raw_payload, sent)
    if saved is not None:
        saved = _acknowledged_write_as_applied(saved)
    _report_save(client, command, page, plan, saved, "set", status_code=status_code, location=location,
                 write_attempts=_resent_attempts(sent))


def _requested_values(plan: Any) -> bool:
    return bool(getattr(plan, "display_changes", None))


@dataclass(frozen=True)
class _Verification:
    """Outcome of the post-save live re-read. `read_error` is set only when a re-read was attempted
    and could not complete (it decides the exit code); `plan_warning` is the mutation plan's own
    advisory text and never changes the exit code. `attempts` is None when no re-read ran."""
    verified: bool | None = None
    mismatches: dict[str, dict[str, str]] | None = None
    read_error: str | None = None
    plan_warning: str | None = None
    attempts: int | None = None

    @property
    def warning(self) -> str | None:
        return " ".join(text for text in (self.read_error, self.plan_warning) if text) or None


def _save_verification(
    client: Any, command: Command, page: str, plan: Any, saved: Any, operation: str,
    write_attempts: int | None = None,
) -> _Verification:
    """Run the live re-read when the decision depends on it: after an applied `set`, and after a
    "No changes detected" answer with requested values (the notification alone proves nothing)."""
    applied = saved is None or saved.status == "applied"
    # An applied LAN address move must not read the old endpoint again (restore already refuses to);
    # the reconnect is the verification, so the result carries the reconnect address unverified.
    moved = saved is not None and (saved.lan_address_changed is True or saved.reconnect_address is not None)
    no_change_to_check = (
        saved is not None
        and observed_no_change(saved.status, saved.write_performed, saved.write_attempted)
        and _requested_values(plan)
    )
    reread = saved is not None and saved.reread_required
    if (applied and (operation == "set" or reread) and not moved) or no_change_to_check:
        return _verify_set(
            client, page, plan, command.options.include_secrets,
            reservations_verified=saved is not None and saved.state_observed is True,
            write_attempts=write_attempts,
        )
    return _Verification()


def _report_save(
    client: Any, command: Command, page: str, plan: Any, saved: Any, operation: str,
    button: str | None = None, *, status_code: int | None = None, location: str | None = None,
    write_attempts: int | None = None,
) -> None:
    """Single reporter for every save path: the outcome -> exit code mapping lives in save_result.
    `write_attempts` is the POST count of a write the transport re-sent after a Login-page answer."""
    # The POST count of a re-sent write joins the step before anything below can raise or word a text.
    counts = [n for n in (write_attempts, getattr(saved, "write_attempts", None)) if n is not None]
    write_attempts = max(counts) if counts else None
    if saved is not None and write_attempts is not None and saved.write_attempts != write_attempts:
        saved = replace(saved, write_attempts=write_attempts)
    try:
        check = _save_verification(client, command, page, plan, saved, operation, write_attempts)
    except RouterAuthError as exc:  # includes RouterSessionPoolFullError (never page-level)
        # The write was sent before this verification read failed: the text says so (and how often).
        message = str(exc)
        if saved is not None:
            exc.write_attempted = saved.write_attempted
            exc.write_evidence = _step_write_evidence(saved)
            if exc.write_evidence.get("committed") and saved.acknowledgement_observed is True:
                message = append_sentence(message, "Changes saved was observed")
            elif observed_no_change(saved.status, saved.write_performed, saved.write_attempted):
                # An observed no-change answer (committed false) before the re-read failed: say so.
                message = append_sentence(message, "No changes detected was observed")
        else:
            # Save-less page: the verification read runs only after the POST was answered, so the write
            # was sent and answered; nothing else (commit, acknowledgement) was observed.
            exc.write_attempted = True
            exc.write_evidence = {**(getattr(exc, "write_evidence", None) or {}), "writeResponseReceived": True}
            _add_write_attempts(exc, write_attempts)
        exc.args = (append_sentence(message, sent_guidance(write_attempts)),)
        raise
    verified, mismatches, attempts = check.verified, check.mismatches, check.attempts
    requested = _requested_values(plan)
    if saved is None:
        # No acknowledgement protocol applies to this page/button: the POST response is the evidence.
        decision = decide_save_result("applied", None, None, verified, mismatches, requested=requested,
                                      verify_warning=check.read_error, write_attempts=write_attempts)
    else:
        decision = decision_for_step(saved, verified, mismatches, requested=requested,
                                     verify_warning=check.read_error)
    if decision.committed:
        if operation == "set":
            result = set_committed(page, status_code, location, verified=verified, mismatches=mismatches,
                                   warning=check.warning)
        else:
            result = submit_committed(page, button, status_code, location, verified=verified,
                                      mismatches=mismatches, warning=check.warning)
        result = replace(result, outcome=decision.outcome, verify_attempts=attempts)
    else:
        result = OperationResult(
            operation=operation, dry_run=False, committed=False, page=page,
            guarded=True, dangerous=page in DANGEROUS_PAGES, button=button,
            status_code=status_code, location=location, outcome=decision.outcome,
            verified=verified, mismatches=mismatches, verify_attempts=attempts,
            warning=(
                None if decision.positive
                else " ".join(t for t in (decision.message, getattr(plan, "warning", None)) if t) or None
            ),
            result=decision.message if decision.positive else None,
        )
    if saved is not None:
        result = _with_save_evidence(result, saved, status_code=status_code, location=location)
    else:
        # The gateway answered the POST (2xx/3xx) and no acknowledgement protocol applies to it.
        result = replace(result, write_attempted=True, write_response_received=True,
                         acknowledgement_observed=False)
    if write_attempts is not None and result.write_attempts is None:
        result = replace(result, write_attempts=write_attempts)
    command.exit_code = decision.exit_code
    command.output(fmt.operation_output(result), lambda: fmt.print_operation(result))


def _with_save_evidence(result: OperationResult, saved: Any, *, status_code: int | None = None,
                        location: str | None = None) -> OperationResult:
    """Preserve the same observed write facts for Wi-Fi, LAN and generic operation output. A step
    without its own status code/location (e.g. a failed Wi-Fi Warning confirmation) keeps the
    caller's observed POST values instead of nulling them."""
    if saved.status_code is not None:
        status_code = saved.status_code
    elif status_code is None:
        # A failed write carries the HTTP status that ended it only as the error's status.
        status_code = getattr(saved, "error_status_code", None)
    return replace(
        result,
        status_code=status_code,
        location=saved.location if saved.location is not None else location,
        reconnect_address=saved.reconnect_address, write_attempted=saved.write_attempted,
        write_response_received=saved.write_response_received,
        # A write that was never sent was not performed either.
        write_performed=False if saved.write_attempted is False and saved.write_performed is None
        else saved.write_performed,
        acknowledgement_observed=saved.acknowledgement_observed,
        write_attempts=getattr(saved, "write_attempts", None),
    )


def _report_wifi_save(client: Any, command: Command, page: str, plan: Any,
                      operation: str, button: str | None = None) -> bool:
    if page not in {"wconfig", "wconfig_unified"} or not any(name.lower() == "save" for name in plan.raw_payload):
        return False
    step = RestoreStep(1, "form", page, "save Wi-Fi settings", raw_payload=plan.raw_payload)
    saved = _presend_failure_step(execute_restore(client, [step]).steps[0])
    # A connection error during the save is a failed step like on every other page (structured
    # result, exit 2); only pool-full and authentication failures keep raising.
    _raise_if_coordination_failure(saved)
    _report_save(client, command, page, plan, saved, operation, button)
    return True


def _report_lan_save(client: Any, command: Command, page: str, plan: Any, parsed: Any,
                     operation: str, button: str | None = None) -> bool:
    if page != "dhcpserver" or not any(name.lower() == "save" for name in plan.raw_payload):
        return False
    live = _live_form_values(parsed)
    if not any(name in plan.display_changes and plan.raw_payload.get(name) != live.get(name)
               for name in ("ipaddr", "ipmask", "dhcp")):
        return False
    step = RestoreStep(1, "form", page, "save LAN settings", raw_payload=plan.raw_payload,
                       reconnect_required=True, reconnect_address=plan.raw_payload.get("ipaddr"),
                       lan_address_changed=("ipaddr" in plan.display_changes
                                            and plan.raw_payload.get("ipaddr") != live.get("ipaddr")),
                       postcondition=RestorePostcondition(form_fields=tuple(plan.display_changes)))
    saved = _presend_failure_step(execute_restore(client, [step]).steps[0])
    _raise_if_coordination_failure(saved)
    saved = _acknowledged_write_as_applied(saved)
    _report_save(client, command, page, plan, saved, operation, button)
    return True


def _acknowledged_write_as_applied(step: Any) -> Any:
    """A step that observed "Changes saved" for a performed write but did not see the requested
    state (the form reads back differently, or the later reads failed) is an applied write whose
    live re-read decides the exit code (1 differs, 2 unreadable). Every save path reports it the
    same way; a rejection banner or a pending LAN move keeps its own step."""
    if (step.status == "failed" and step.acknowledgement_observed is True and step.write_performed is True
            and not step.lan_address_changed
            and not (step.error or "").startswith(WRITE_REJECTED_PREFIX)):
        return replace(step, status="applied", error=None, reread_required=True)
    return step


def _raise_if_coordination_failure(step: Any) -> None:
    """Pool-full and authentication failures keep their own types (and exit 2) on every save path."""
    message = step.error or UNCONFIRMED_TEXT
    if step.session_pool_full:
        waited_ms, retry_count = pool_full_metadata(step)
        pool_full = session_pool_full_error(message, waited_ms=waited_ms, retry_count=retry_count)
        pool_full.write_attempted = step.write_attempted
        pool_full.write_evidence = _step_write_evidence(step)
        raise pool_full
    if step.error_type == "RouterAuthError" and not step.error_page_level:
        # A 401/403 answered by one content page is that page's failure, reported as the step.
        error = RouterAuthError(message)
        if step.error_status_code is not None:
            error.status_code = step.error_status_code
        error.write_attempted = step.write_attempted
        error.write_evidence = _step_write_evidence(step)
        raise error


def _step_write_evidence(step: Any) -> dict[str, Any]:
    """What a step observed of its write, for a failure raised with the step in hand: when the step
    never sent its POST (`write_attempted` is False) the pre-send shape; otherwise the evidence of the
    sent write, where the acknowledgement and the commit survive a later verification fault, pool
    exhaustion included."""
    if step.write_attempted is False:
        return presend_write_evidence()
    acknowledged = step.acknowledgement_observed is True and step.write_performed is not False
    evidence: dict[str, Any] = {
        "writeResponseReceived": step.write_response_received,
        "writePerformed": step.write_performed,
        "acknowledgementObserved": step.acknowledgement_observed,
        "committed": (step.status == "applied" or acknowledged) and step.acknowledgement_observed is True,
    }
    attempts = getattr(step, "write_attempts", None)
    if attempts is not None:
        evidence["writeAttempts"] = attempts
    return {key: value for key, value in evidence.items() if value is not None}


def _post_observed(
    client: Any, page: str, send: Callable[[], Any], *, describe_raised: bool = False,
    evidence: PostWriteEvidence | None = None,
) -> Any:
    """Run one write POST (`send`) under transport write observation. Returns the response, or a
    failed step carrying the write evidence when the POST (or the nonce read before it) answered an
    HTTP error or a page-level 401/403, or the transport failed. Pool-full and session-wide
    authentication failures raise with their type and coordination data; with `describe_raised`
    their message also says whether the write was sent. A caller that needs the transport's count of
    configuration POSTs for a SUCCESSFUL write (a Login-page answer re-sends once) passes its own
    `evidence`: it is complete when this returns."""
    evidence = evidence if evidence is not None else PostWriteEvidence()
    try:
        with observe_post(client, evidence):
            response = send()
            evidence.attempted = evidence.response_received = True
    except (RouterResponseError, RouterConnectionError, RouterAuthError) as exc:
        if isinstance(exc, RouterAuthError) and not is_page_level_auth_error(exc):
            if describe_raised:
                exc.args = (_write_evidence_guidance(str(exc), evidence),)
                exc.write_attempted = evidence.attempted
                if evidence.attempted is False:
                    exc.write_evidence = presend_write_evidence()
                elif evidence.response_received is True:
                    # The POST was answered (e.g. bounced 302 to login.ha): its observed status is evidence.
                    status = {"statusCode": evidence.status_code} if type(evidence.status_code) is int else {}
                    exc.write_evidence = {
                        **(getattr(exc, "write_evidence", None) or {}), "writeResponseReceived": True, **status,
                    }
            _add_write_attempts(exc, _resent_attempts(evidence))
            raise
        # Typed, not worded: a response-read timeout anywhere behind the error (the client wraps it in
        # a RouterConnectionError) means the request went out and its answer did not come in time.
        evidence.read_timed_out = any(isinstance(item, ResponseReadTimeout) for item in _cause_chain(exc))
        return _write_failure_step(page, exc, evidence)
    return response


def _post_save(
    client: Any, page: str, payload: dict[str, str], evidence: PostWriteEvidence | None = None,
    submit: tuple[str, str] | None = None,
) -> Any:
    """`_post_observed` for a page's own form (authentication and the nonce read happen first).
    `submit` (name, value): the button must still be in the target form of the page the nonce is
    read from, or nothing is sent."""
    if submit is None:
        post = lambda: client.post_cgi_page(page, payload)  # noqa: E731
    else:
        post = lambda: client.post_cgi_page(page, payload, submit=submit)  # noqa: E731
    return _post_observed(client, page, post, describe_raised=True, evidence=evidence)


def _add_write_attempts(exc: BaseException, attempts: int | None) -> None:
    """A raised failure after a re-sent write carries the POST count in its write evidence."""
    if attempts is not None:
        exc.write_evidence = {**(getattr(exc, "write_evidence", None) or {}), "writeAttempts": attempts}


def _resent_attempts(evidence: PostWriteEvidence) -> int | None:
    """The number of write POSTs when the transport re-sent the write (a Login-page answer forces one
    re-login and re-send), None for a single POST."""
    return evidence.attempts if evidence.attempts is not None and evidence.attempts > 1 else None


def _confirm_save(
    client: Any, page: str, payload: dict[str, str], sent: PostWriteEvidence | None = None,
    submit: tuple[str, str] | None = None,
) -> tuple[int | None, str | None, Any | None]:
    """POST a page's form and collect the gateway's acknowledgement step. When the gateway answers
    with a Wi-Fi Warning redirect, post Continue to the owning form (without it the change is
    discarded). Returns (status_code, location, step); step is None when no acknowledgement
    protocol applies to the page. Pool-full/authentication failures raise; every other outcome is
    returned for the caller to decide through save_result. A caller that reports `writeAttempts`
    passes its own `sent` evidence, complete when this returns. `submit` (name, value): the button
    the write was planned with must still be in the target form of the page the nonce is read from,
    or nothing is sent."""
    posted = _post_save(client, page, payload, sent, submit)
    if isinstance(posted, RestoreStepResult):
        # The same "could not answer" the Wi-Fi/LAN paths report as a failed step: structured, exit 2.
        return None, None, posted
    return _confirm_response(
        client, page, payload, posted, attempts=_resent_attempts(sent) if sent is not None else None
    )


def _with_attempts(step: RestoreStepResult, attempts: int | None) -> RestoreStepResult:
    """`step` carrying the POST count of a re-sent write (the larger of the two when it has its own)."""
    if attempts is None or (step.write_attempts or 0) >= attempts:
        return step
    return replace(step, write_attempts=attempts)


def _confirm_response(
    client: Any, page: str, payload: dict[str, str], response: Any, *, read_redirect: bool = True,
    attempts: int | None = None, follow_warning: bool = True, seen: list[str] | None = None,
) -> tuple[int, str | None, Any | None]:
    """The acknowledgement half of `_confirm_save` for a POST the gateway answered 2xx/3xx.
    `attempts` is the POST count of a write re-sent after a Login-page answer (None for one POST):
    every step and raised failure below carries it."""
    status_code, location = response.status_code, _location(response.headers)
    # `follow_warning=False` (actions not on a Wi-Fi page): their confirmation token never authorizes the
    # Wi-Fi Warning's Continue POST to wconfig.ha.
    warning = confirmation_target(location, status_code, _gateway_origin(client), f"/cgi-bin/{page}.ha")
    if follow_warning and warning:
        step = _with_attempts(
            confirm_warning_page(
                client, warning, status_code=status_code, page=page, write_attempts=attempts,
                read_answer=read_redirect,
            ),
            attempts,
        )
        _raise_if_coordination_failure(step)
        return step.status_code or status_code, step.location, step
    if page in {"services", "apphosting"} or any(name.lower() == "save" for name in payload):
        step = confirm_saved_page(client, page, response, payload=payload, write_attempts=attempts)
        _raise_if_coordination_failure(step)
        return status_code, location, step
    # A Save-less page answers the write itself: a rejection banner inline in a 200 body, or on
    # the page a 3xx redirects to, is a definitive negative. "No changes detected. Save not
    # performed." (with or without the error icon) is not a rejection: the write was answered and
    # nothing was saved, so it is an `unchanged` step that save_result decides like on Wi-Fi (a
    # re-read compares requested values; with nothing requested it is unchanged, exit 0).
    answered = _answer_step(client, page, response, read_redirect=read_redirect, attempts=attempts, seen=seen)
    if answered is not None:
        return status_code, location, answered
    # The inline answer carries the whole notification: "Changes saved" is an observed acknowledgement.
    if status_code == 200 and save_notification(page, response.body).saved:
        return status_code, location, RestoreStepResult(
            0, page, "form", f"save {page}", "applied", status_code=status_code, location=location,
            write_attempted=True, write_response_received=True, write_performed=True,
            acknowledgement_observed=True, write_attempts=attempts,
        )
    return status_code, location, None


def _answer_step(
    client: Any, page: str, response: Any, *, read_redirect: bool = True, attempts: int | None = None,
    seen: list[str] | None = None,
) -> RestoreStepResult | None:
    """The step for a write the gateway answered with a notification (inline in a 200 body, or on
    the page a 3xx redirects to): a rejection banner is a failed step (exit 1); "No changes detected.
    Save not performed." (with or without the error icon) is an `unchanged` step, decided by
    save_result like the Wi-Fi notification. None when the answer carries neither."""
    status_code, location = response.status_code, _location(response.headers)
    banner = _answer_banner(client, page, response, seen, read_redirect=read_redirect, attempts=attempts)
    if isinstance(banner, RestoreStepResult):
        return banner
    if banner and not no_changes_text(banner):
        return _rejection_step(page, status_code, location, banner, attempts)
    if banner or (status_code == 200 and no_changes_notice(response.body)):
        return RestoreStepResult(
            0, page, "form", f"save {page}", "unchanged", status_code=status_code, location=location,
            write_attempted=True, write_response_received=True, write_performed=False,
            acknowledgement_observed=False, write_attempts=attempts,
        )
    return None


def _gateway_origin(client: Any) -> str:
    """The gateway origin a write's redirect is resolved against (a placeholder for test doubles)."""
    identity = getattr(client, "session_identity", None)
    return identity() if callable(identity) else "http://gateway.invalid"


def _answer_banner(
    client: Any, page: str, response: Any, seen: list[str] | None = None, *, read_redirect: bool = True,
    attempts: int | None = None,
) -> str | RestoreStepResult | None:
    """The gateway's rejection banner for an answered write: inline in a 200 body, or on the page a
    3xx answer redirects to. None when the answer carries no banner (or is not 200/3xx). When the
    redirect target cannot be read (HTTP error, page-level 401/403) the write's answer is unknown:
    a failed step carrying the POST's own evidence (exit 2), as is a lost connection on that read.
    A lost session or a full pool raises with the write evidence. `read_redirect=False` skips the
    redirect read (the write took the web server down); an inline body is still examined.
    The redirect target's body is appended to `seen` (the diagnostic keeps it as its first result).
    `attempts` is the POST count of a write re-sent after a Login-page answer: the evidence and the
    failure text of this read say how many times the change was sent."""
    if response.status_code == 200:
        if seen is not None:
            seen.append(response.body or "")
        return router_error_banner(response.body)
    if not 300 <= response.status_code < 400:
        return None
    location = _location(response.headers)
    sent = PostWriteEvidence(attempted=True, response_received=True, attempts=attempts)
    posted_path = f"/cgi-bin/{page}.ha"
    kind, _page, _query = gateway_cgi_redirect(_gateway_origin(client), posted_path, location)
    if kind == "malformed" or (kind == "other-origin" and read_redirect):
        # The answer cannot even be located (an unclosed IPv6 bracket, a non-numeric port): unknown,
        # whether or not this action reads its answer page. An answer on another origin is never
        # read (nothing is sent anywhere but the gateway), so it is unknown as well.
        failure = RouterResponseError(
            f"malformed redirect Location {location!r}" if kind == "malformed"
            else f"redirect to another origin {location!r} is not read"
        )
        return replace(
            _write_failure_step(page, failure, sent),
            status_code=response.status_code, location=location,
            error=_write_evidence_guidance(f"could not read the gateway's answer at {location}: {failure}", sent),
        )
    if not read_redirect:
        return None
    try:
        target = redirect_answer_page(client, location, posted_path=posted_path)
        if target is None:
            return None
        if seen is not None:
            seen.append(target.body)
        rejection = router_error_banner(target.body)
        if rejection is None and no_changes_notice(target.body):
            # The same icon-independent notice the inline body path recognises.
            return f"{NO_CHANGES_TEXT}."
        return rejection
    except RouterAuthError as exc:  # includes RouterSessionPoolFullError (never page-level)
        if not is_page_level_auth_error(exc):
            exc.args = (_write_evidence_guidance(str(exc), sent),)
            exc.write_attempted = True
            if sent.response_received is True:
                exc.write_evidence = {**(getattr(exc, "write_evidence", None) or {}), "writeResponseReceived": True}
            _add_write_attempts(exc, attempts)
            raise
        failure: Exception = exc
    except (RouterResponseError, RouterConnectionError) as exc:
        failure = exc
    return replace(
        _write_failure_step(page, failure, sent),
        status_code=response.status_code, location=location,
        error=_write_evidence_guidance(f"could not read the gateway's answer at {location}: {failure}", sent),
    )


def _rejection_step(
    page: str, status_code: int | None, location: str | None, banner: str, attempts: int | None = None
) -> RestoreStepResult:
    """The gateway answered the write and named the rejection: a definitive negative (exit 1)
    reported as a structured result on every path, actions and diagnostics included."""
    return RestoreStepResult(
        0, page, "form", f"save {page}", "failed", status_code=status_code, location=location,
        error=f"{WRITE_REJECTED_PREFIX}{banner}", write_attempted=True, write_response_received=True,
        acknowledgement_observed=False, write_attempts=attempts,
    )


NO_WRITE_SENT = "The request failed before any write was sent; nothing was changed."


def presend_write_evidence() -> dict[str, Any]:
    """The one evidence shape of a failure before any write POST was sent, for every save path
    (generic, Wi-Fi, LAN move; structured result or raised pool-full/auth error): nothing was sent,
    answered, performed, acknowledged or committed."""
    return {
        "writeAttempted": False, "writeResponseReceived": False, "writePerformed": False,
        "acknowledgementObserved": False, "committed": False,
    }


def _presend_failure_step(step: Any) -> Any:
    """A restore-runner step that failed before any POST carries the same evidence and sentence as a
    generic save's pre-send failure (`presend_write_evidence`, `NO_WRITE_SENT`)."""
    if step.write_attempted is not False or step.status != "failed":
        return step
    error = step.error or UNCONFIRMED_TEXT
    if NO_WRITE_SENT not in error:
        error = append_sentence(error, NO_WRITE_SENT)
    return replace(step, error=error, acknowledgement_observed=False, write_performed=False,
                   write_response_received=False)


def _write_evidence_guidance(message: str, evidence: PostWriteEvidence) -> str:
    """`message` plus what the transport observed: nothing sent, sent and answered, or delivery unknown."""
    if evidence.attempted is False:
        return append_sentence(message, NO_WRITE_SENT)
    if evidence.attempts is not None and evidence.attempts > 1:
        # The one documented re-send after a Login-page answer happened.
        answered = "the last one was answered" if evidence.response_received else "the last one got no answer"
        return append_sentence(
            message,
            f"The change was sent {evidence.attempts} times (a Login-page answer forces one re-login and "
            f"re-send) and {answered}; {VERIFY_BEFORE_RETRYING}",
        )
    return write_guidance(message, {"write_attempted": evidence.attempted}, sent=evidence.response_received is True)


def _write_failure_step(page: str, exc: Exception, evidence: PostWriteEvidence) -> RestoreStepResult:
    """A failed write POST (HTTP error, page-level 401/403 or transport failure) as a failed step
    carrying the transport's write evidence: not sent, sent and answered, or delivery unknown."""
    status = getattr(exc, "status_code", None)
    error = _write_evidence_guidance(str(exc), evidence)
    # The POST's own answer when the transport observed it; otherwise (legacy getters) the error's
    # status stands in only when the POST was answered. A later GET's error is never the POST's status.
    post_status = evidence.status_code if evidence.attempts is not None else status
    return RestoreStepResult(
        0, page, "form", f"save {page}", "failed",
        status_code=post_status if evidence.response_received else None,
        error=error,
        write_attempted=evidence.attempted, write_response_received=evidence.response_received,
        acknowledgement_observed=False,
        error_type=type(exc).__name__,
        error_status_code=status if evidence.attempts is None or post_status is not None else None,
        error_page_level=is_page_level_auth_error(exc), write_attempts=evidence.attempts,
    )


def _post_and_confirm(
    client: Any, page: str, payload: dict[str, str], *, read_redirect: bool = True,
    evidence: PostWriteEvidence | None = None, follow_warning: bool = True,
    submit: tuple[str, str] | None = None, seen: list[str] | None = None,
) -> tuple[int, str | None] | RestoreStepResult:
    """`_confirm_save` for callers that only need an applied write (actions), which have no plan to
    verify against. Returns (status_code, location) for an applied write. Every other outcome is
    returned as a failed step carrying the decision's message: a failed write POST or an
    unconfirmed outcome (no acknowledgement, a "No changes detected" answer that cannot be verified
    here) means the router state is unknown, and an explicit rejection banner keeps its
    WRITE_REJECTED_PREFIX message (`_report_failed_write` maps it to exit 1). Pool-full and
    session-wide authentication failures raise."""
    posted = _post_save(client, page, payload, evidence, submit)
    if isinstance(posted, RestoreStepResult):
        return posted
    status_code, location, step = _confirm_response(
        client, page, payload, posted, read_redirect=read_redirect,
        attempts=_resent_attempts(evidence) if evidence is not None else None, follow_warning=follow_warning,
        seen=seen,
    )
    if step is None or step.status == "applied":
        return status_code, location
    # An action requests no field values: "No changes detected" is a complete answer (unchanged).
    decision = decision_for_step(step, requested=False)
    if decision.exit_code == 0:
        return replace(step, status="unchanged", error=None)
    return replace(step, status="failed", error=decision.message)


def _report_failed_write(command: Command, result: OperationResult, step: RestoreStepResult) -> None:
    """A committed action/diagnostic whose write did not apply: structured `failed` result. An
    explicit rejection banner is a definitive negative (exit 1); anything else leaves the router
    state unknown (exit 2)."""
    result = replace(
        _with_save_evidence(result, step), committed=False, outcome="failed", warning=step.error, result=None,
    )
    rejected = (step.error or "").startswith(WRITE_REJECTED_PREFIX)
    command.exit_code = NEGATIVE_ANSWER if rejected else NO_ANSWER
    command.output(fmt.operation_output(result), lambda: fmt.print_operation(result))


class _RecordingGetter:
    """Hands `fetch_parsed_page` the client's GET while keeping the exception it turned into a failed
    result: the retry policy needs the error's type and HTTP status, which the result does not carry."""

    def __init__(self, client: Any) -> None:
        self._client = client
        self.error: Exception | None = None
        self.body: str | None = None

    def get_cgi_page(self, page: str, **kwargs: Any) -> Any:
        try:
            response = self._client.get_cgi_page(page, **kwargs)
        except Exception as exc:
            self.error = exc
            raise
        self.body = getattr(response, "body", None)
        return response


def _verification_read(client: Any, page: str) -> tuple[Any | None, str | None, int, str | None]:
    """Read `page` for the post-save check through `fetch_parsed_page` (parse, not-found and login-page
    handling live there), retrying retryable failures with VERIFY_RETRY_DELAYS between attempts:
    the transient HTTP statuses shared with the acknowledgement poll (restore.TRANSIENT_VERIFICATION_STATUSES),
    connection loss, and a lost session (logged in again, forced, before the next attempt; a login that
    cannot reach the gateway or answers a transient status is a failed attempt, a refused login ends
    the retries). Page-level 401/403, other 4xx and unparsable pages are final. Pool-full
    propagates untouched. Returns (parsed or None, last error, attempts, raw body of the successful
    read or None): the parser keeps data rows only, so a table's header row is visible in the raw
    body alone."""
    error: str | None = None
    relogin = False
    attempts = len(VERIFY_RETRY_DELAYS) + 1
    for attempt in range(1, attempts + 1):
        if attempt > 1:
            sleep(VERIFY_RETRY_DELAYS[attempt - 2])
        getter = _RecordingGetter(client)
        logins_before = 0
        try:
            if relogin:
                relogin = False
                try:
                    client.login(force=True)
                except RouterSessionPoolFullError:
                    raise
                except RouterAuthError as exc:
                    # Credentials refused (or the session cannot be re-established): retrying cannot help.
                    return None, _relogin_refused(exc), attempt, None
            # The client counts the logins it performs; a change across the GET alone means it logged
            # in again on its own (a Login-page bounce), so a lost session after that is final.
            logins_before = getattr(client, "login_attempts", 0)
            result = fetch_parsed_page(getter, page, include_secrets=True)
        except RouterSessionPoolFullError:
            raise
        except RouterAuthError as exc:
            # fetch_parsed_page re-raises only a session-wide authentication failure. When the client
            # already logged in again during the GET (a 302 to the Login page) and still failed, the
            # gateway refused the session: final. Otherwise log in again before the next attempt.
            error = str(exc)
            if getattr(client, "login_attempts", 0) != logins_before:
                return None, _relogin_refused(exc), attempt, None
            relogin = True
            continue
        except (RouterResponseError, RouterConnectionError) as exc:
            # The forced login itself could not reach the gateway or answered an HTTP error.
            error = str(exc)
            if isinstance(exc, RouterResponseError) and not is_transient_verification_status(exc.status_code):
                return None, error, attempt, None
            continue
        if result.ok and result.parsed is not None:
            # The same structural checks a write's source page passes: a "Please wait" document, a
            # parser-cut page or a page without any control is unreadable, not a form that lacks the
            # field. The gateway is often still busy right after a save, so it is retried like a
            # transient failure.
            unreadable = truncated_page_problem(page, result.parsed) or missing_form_controls(
                page, result.parsed, any_page=True
            )
            if unreadable is None:
                return result.parsed, None, attempt, getter.body
            error = unreadable
            continue
        error = result.error or "page unavailable"
        failure = getter.error
        retryable = isinstance(failure, RouterConnectionError) or (
            isinstance(failure, RouterResponseError) and is_transient_verification_status(failure.status_code)
        )
        if not retryable:
            return None, error, attempt, None
    return None, error, attempts, None


def _relogin_refused(error: Exception) -> str:
    """The re-read lost the session and the gateway refused logging in again."""
    return f"the session was lost and the re-login was refused: {error}"


def _verify_set(
    client: Any, page: str, plan: Any, include_secrets: bool = False, *, reservations_verified: bool = False,
    write_attempts: int | None = None,
) -> _Verification:
    """Re-read the page after a set commit and compare every requested field with its live value.
    A 302 only means the gateway accepted the POST; a discarded form still answers 302.
    `verified` is None (with `read_error`) when the re-read failed. With `reservations_verified` (the
    save wait observed every `alloc_<mac>` reservation of the POST as a Fixed Allocation row) those
    requested reservations are verified by that state and not compared with the re-read: the gateway
    no longer renders their editor select, so the field would read as absent. Every other
    `alloc_<mac>` assignment is verified from the re-read's Fixed Allocation rows after the
    table-header gate (MAC compared case-insensitively, IP exactly; a non-IP value such as `normal`
    means the device's row must not be a Fixed Allocation), never from the select the gateway stops
    rendering. Any other requested field is still compared; with none left no re-read is made."""
    requested = {k: v for k, v in plan.raw_payload.items() if k in (plan.display_changes or {})}
    plan_warning = getattr(plan, "warning", None) or None
    if reservations_verified and page == "ipalloc":
        requested = {
            name: value for name, value in requested.items()
            if not name.lower().startswith("alloc_")
        }
        if not requested:
            return _Verification(True, None, plan_warning=plan_warning)
    parsed, error, attempts, body = _verification_read(client, page)
    if parsed is None:
        tries = f" after {attempts} attempts" if attempts > 1 else ""
        read_error = append_sentence(
            f"could not re-read {page} to verify the change{tries}: {error or 'page unavailable'}",
            sent_guidance(write_attempts),
        )
        return _Verification(read_error=read_error, plan_warning=plan_warning, attempts=attempts)
    row_mismatches: dict[str, dict[str, str]] = {}
    if page == "ipalloc":
        # A reservation is verified from the table rows, never from the `alloc_<mac>` select the
        # gateway stops rendering once the save went through. An IPv4 value wants a Fixed Allocation
        # row with that address; any other value (`normal`, "address from the DHCP pool") releases the
        # reservation and wants the device not to be a Fixed Allocation row.
        reservation_fields = {name: value for name, value in requested.items() if name.lower().startswith("alloc_")}
        if reservation_fields:
            try:
                # A page without its table header is a failed read, never an empty table; a header-only
                # table (header visible in the raw body, no data rows) is a readable empty section.
                structure = missing_table_structure(page, parsed, body)
                if structure is not None:
                    raise SnapshotExtractionError(structure)
                rows = extract_snapshot({page: parsed}, ts="", router_host="").reservations
            except SnapshotExtractionError as exc:
                read_error = append_sentence(
                    f"could not read the {page} table to verify the change: {exc}", sent_guidance(write_attempts),
                )
                return _Verification(read_error=read_error, plan_warning=plan_warning, attempts=attempts)
            live_ips = {r.mac.lower(): r.ip for r in rows}
            listed_macs = {
                row[key].strip().lower()
                for row in parsed.tables
                if (key := find_column(row, RESERVATION_COLUMNS["mac"])) is not None
            }
            for name, wanted in reservation_fields.items():
                mac = name[len("alloc_"):]
                live_ip = live_ips.get(mac.lower())
                if not IPV4_PATTERN.fullmatch(wanted):
                    release_wanted = f"no Fixed Allocation row for {mac} (address from the DHCP pool)"
                    if live_ip is not None:
                        live_text = f"Fixed Allocation row {mac} -> {live_ip}"
                    elif mac.lower() not in listed_macs:
                        live_text = f"no row for {mac} on the IP Allocation table; the release could not be confirmed"
                    else:
                        continue
                    row_mismatches[name] = {
                        "wanted": redact_value(name, release_wanted, include_secrets),
                        "live": redact_value(name, live_text, include_secrets),
                    }
                elif live_ip != wanted:
                    row_mismatches[name] = {
                        "wanted": redact_value(
                            name, f"Fixed Allocation row {mac} -> {wanted}", include_secrets
                        ),
                        "live": redact_value(
                            name,
                            f"Fixed Allocation row {mac} -> {live_ip}" if live_ip is not None
                            else f"no Fixed Allocation row for {mac}",
                            include_secrets,
                        ),
                    }
            requested = {name: value for name, value in requested.items() if name not in reservation_fields}
    live = _live_form_values(parsed)
    # The plan and the re-read are both parsed with secrets included; a password control is secret
    # by its type, which only the parsed pages know.
    secret = getattr(plan, "sensitive_names", frozenset()) | page_sensitive_names(parsed)
    mismatches = {
        name: {
            "wanted": redact_value(name, wanted, include_secrets, secret),
            "live": redact_value(name, live.get(name, "<absent>"), include_secrets, secret),
        }
        for name, wanted in requested.items()
        if live.get(name) != wanted
    }
    mismatches = {**row_mismatches, **mismatches}
    return _Verification(not mismatches, mismatches or None, plan_warning=plan_warning, attempts=attempts)


def _live_form_values(parsed: Any) -> dict[str, str]:
    values: dict[str, str] = {}
    for f in parsed.fields:
        if f.type in ("checkbox", "radio") and not f.checked:
            continue
        values[f.name] = f.value
    for sel in parsed.selects:
        values[sel.name] = sel.value
    for ta in parsed.textareas:
        values[ta.name] = ta.value
    return values


def _planned_submit(plan: Any, parsed: Any) -> tuple[str, str] | None:
    """(name, value) of the button a generic submit was planned with, for the nonce-page recheck the
    named actions also get: a page that changed between the planning read and the nonce read (the
    button flipped, vanished or took another value) posts nothing. None for a button outside every
    form (the live parse says so), which has no form to be checked in, as before."""
    button = getattr(plan, "button", None)
    if button is None or not button.name:
        return None
    if getattr(parsed, "_form_owners_known", False) and button._form_index is None:
        return None
    return button.name, plan.raw_payload[button.name]


def _run_submit(client: Any, command: Command) -> None:
    page = resolve_cgi_page(_require_arg(command, "page name"))
    if len(command.args) < 2 or not command.args[1]:
        raise UsageError("Missing button name.")
    button = command.args[1]
    assignments = command.args[2:]
    token = confirm_token_for_page(page)
    if command.commit:
        if page in DANGEROUS_PAGES:
            raise UsageError(
                f"Refusing generic submit on dangerous page '{page}'. Use an explicit action command if supported."
            )
        if command.confirm != token:
            raise UsageError(f"Refusing to submit '{button}' on '{page}'. Re-run with --commit --confirm {token}.")

    page_result = _fetch_form_page(client, page)
    if not page_result.ok or page_result.parsed is None:
        _report_fetch_failure(command, page_result)
        return
    plan = build_submit_plan(page, page_result.parsed, button, assignments, command.options.include_secrets)

    if not command.commit:
        result = _with_target(submit_dry_run(plan, button, token), command)
        command.output(fmt.operation_output(result), lambda: fmt.print_operation(result))
        return

    if _report_wifi_save(client, command, page, plan, "submit", button):
        return
    if _report_lan_save(client, command, page, plan, page_result.parsed, "submit", button):
        return
    sent = PostWriteEvidence()
    status_code, location, saved = _confirm_save(
        client, page, plan.raw_payload, sent, submit=_planned_submit(plan, page_result.parsed)
    )
    if saved is not None:
        saved = _acknowledged_write_as_applied(saved)
    elif plan.button is not None and is_opener_button(page, plan.button.name):
        result = replace(
            submit_committed(page, button, status_code, location), committed=False, outcome="opened",
            write_attempted=True, write_response_received=True, write_performed=False,
            acknowledgement_observed=False, result=OPENED_TEXT, write_attempts=_resent_attempts(sent),
        )
        command.output(fmt.operation_output(result), lambda: fmt.print_operation(result))
        return
    _report_save(client, command, page, plan, saved, "submit", button, status_code=status_code,
                 location=location, write_attempts=_resent_attempts(sent))


def _run_dump(client: Any, command: Command) -> None:
    include = resolve_dump_include(command.include)
    if command.out_dir:
        # An unusable --out target is refused before the first router request, not after the page reads.
        preflight_dump_target(command.out_dir)
    parsed, failures = _fetch_snapshot_pages(client, snapshot_pages_for(include))
    if failures:
        _report_fetch_failures(command, failures)
        return
    snapshot = extract_snapshot(
        parsed, **_snapshot_meta(command), all_clients=command.all_clients, include=include
    )
    duplicates = duplicate_service_names(snapshot.services)
    if duplicates:
        # The dump loader refuses a file with two services of one name, so writing it would leave a
        # backup that no later diff, restore or autorestore can read.
        raise SnapshotExtractionError(
            "services: the live services table lists these names more than once: "
            f"{', '.join(sanitize_terminal_text(name, single_line=True) for name in duplicates)}; "
            "nothing was written"
        )
    problem = snapshot_problem(snapshot)
    if problem is not None:
        # The loader's own rule: a file it would refuse is no backup, so nothing is written.
        raise SnapshotExtractionError(
            "the live pages produce a dump that cannot be read back: "
            f"{sanitize_terminal_text(problem, single_line=True)}; nothing was written"
        )
    path = command.out_dir or str(default_dump_path())
    write_dump_file(path, snapshot)
    command.output(fmt.snapshot_summary_output(snapshot, path), lambda: fmt.print_snapshot_summary(snapshot, path))


def _dump_optional_pages(dump: Snapshot) -> tuple[str, ...]:
    """Optional form pages the dump captured: the only optional pages diff/restore fetch and compare."""
    return tuple(page for page in OPTIONAL_FORM_PAGES if page in dump.forms)


def _warn_skipped_forwards(diff: Any) -> list[str]:
    """Print (stderr) and return one warning per live forward whose device could not be resolved:
    that section was skipped, everything else was compared as usual."""
    warnings = skipped_forward_warnings(diff)
    for warning in warnings:
        sys.stderr.write(f"warning: {sanitize_terminal_text(warning, single_line=True)}\n")
    return warnings


def _warn_missing_pages(missing: list[str]) -> None:
    for page in missing:
        sys.stderr.write(
            f"warning: page '{sanitize_terminal_text(page, single_line=True)}' is not present in the dump; "
            "nothing to compare/restore\n"
        )


def _nothing_selected_in_dump(
    command: Command, pages: Sequence[str] | None, missing: list[str], *, status: str | None = None
) -> bool:
    """True after reporting a usage error (exit 1) when `--include` named only pages the dump never
    captured: there is nothing to compare or restore, which is not "No differences." / success.
    The stdout JSON keeps `missingPages` (and carries `status` when the caller names one)."""
    if not pages or any(page not in missing for page in pages):
        return False
    shown = ", ".join(sanitize_terminal_text(page, single_line=True) for page in missing)
    message = f"nothing compared: {shown} not in dump"
    command.exit_code = NEGATIVE_ANSWER
    payload: dict[str, Any] = {"ok": False, "error": message, "missingPages": missing}
    if status is not None:
        payload["status"] = status
    command.output(payload, lambda: sys.stderr.write(f"{message}\n"))
    return True


def _run_diff(client: Any, command: Command) -> None:
    dump = read_dump_file(_require_arg(command, "dump file"))
    pages = resolve_restore_include(command.include)
    missing = pages_missing_from_dump(dump, pages)
    if _nothing_selected_in_dump(command, pages, missing):
        return
    _warn_missing_pages(missing)
    optional = _dump_optional_pages(dump)
    parsed, failures = _fetch_snapshot_pages(client, snapshot_read_pages(dump, pages))
    if failures:
        _report_fetch_failures(command, failures)
        return
    live = extract_snapshot(
        parsed, **_snapshot_meta(command), include=optional, selected_pages=pages, unresolved_forwards="skip"
    )
    diff = diff_snapshots(dump, live, pages=pages)
    warnings = _warn_skipped_forwards(diff)
    command.exit_code = 0 if diff.identical else 1
    command.output(
        {
            **fmt.display_diff(diff, command.options.include_secrets), "missingPages": missing,
            **({"warnings": warnings} if warnings else {}),
        },
        lambda: fmt.print_snapshot_diff(diff, include_secrets=command.options.include_secrets),
    )


def _run_restore(client: Any, command: Command) -> dict[str, Any] | None:
    if command.commit and command.confirm != RESTORE_CONFIRM_TOKEN:
        raise UsageError(f"Refusing to restore. Re-run with --commit --confirm {RESTORE_CONFIRM_TOKEN}.")
    dump = read_dump_file(_require_arg(command, "dump file"))
    pages = resolve_restore_include(command.include)
    missing = pages_missing_from_dump(dump, pages)
    if _nothing_selected_in_dump(command, pages, missing):
        return None
    _warn_missing_pages(missing)
    optional = _dump_optional_pages(dump)
    fetch_pages = snapshot_read_pages(dump, pages)
    if command.prune and "services" in fetch_pages and "apphosting" not in fetch_pages:
        # A service remove is planned only once no live forward uses it, so --prune with only
        # `services` selected still reads the forwards page (it is never written or compared).
        fetch_pages = tuple(p for p in SNAPSHOT_PAGES if p in {*fetch_pages, "apphosting"})
    parsed, failures = _fetch_snapshot_pages(client, fetch_pages)
    if failures:
        _report_fetch_failures(command, failures)
        return
    preflight_report = None
    preflight = None
    rescan_evidence = None

    def report_preflight_failure(exc: BgwError) -> dict[str, Any]:
        report = allocation_preflight_report(preflight, error=exc, rescan=rescan_evidence)
        command.exit_code = PAGE_FETCH_FAILED
        coordination = {"sessionPoolFull": isinstance(exc, RouterSessionPoolFullError)}
        if isinstance(exc, RouterSessionPoolFullError):
            waited_ms, retry_count = pool_full_metadata(exc)
            coordination.update(waitedMs=waited_ms, retryCount=retry_count)
        command.output(
            {"ok": False, "steps": [], "diff": None, "allocationPreflight": report,
             "planStatus": "blocked", "planComplete": False, "missingPages": missing, **coordination},
            lambda: sys.stdout.write(f"{_stdout_line(report['reason'])}\n"),
        )
        return coordination

    pending = pending_allocation_requests(dump, parsed, pages)
    if pending:
        preflight_coordination = {"sessionPoolFull": False}
        try:
            preflight = inspect_allocation_conflicts(
                client, pending,
                **({"snapshot_pages": parsed} if isinstance(parsed, OwnershipSnapshotPages) else {}),
            )
        except BgwError as exc:
            if command.commit:
                # Same structured "blocked" report the later rescan/plan stages return: exit 2 with
                # allocationPreflight JSON, not a bare exit 1 that reads as "the restore drifted".
                return report_preflight_failure(exc)
            if isinstance(exc, RouterSessionPoolFullError):
                waited_ms, retry_count = pool_full_metadata(exc)
                preflight_coordination = {"sessionPoolFull": True, "waitedMs": waited_ms, "retryCount": retry_count}
            preflight_report = allocation_preflight_report(error=exc)
        else:
            if preflight.conflicts:
                preflight_report = allocation_preflight_report(preflight)
        if preflight_report is not None:
            if not command.commit:
                operation = replace(_restore_preview([], command), result=preflight_report["reason"])

                def print_preflight() -> None:
                    for conflict in preflight_report["conflicts"]:
                        sys.stdout.write(
                            f"allocation conflict: {_stdout_line(conflict['ip'])} is held by "
                            f"{_stdout_line(conflict['holderMac'])}; wanted for {_stdout_line(conflict['targetMac'])}\n"
                        )
                    sys.stdout.write(f"{_stdout_line(preflight_report['reason'])}\n")
                    fmt.print_operation(operation)

                if preflight_report["planStatus"] == "blocked":
                    command.exit_code = PAGE_FETCH_FAILED
                command.output(
                    {"steps": [], "allocationPreflight": preflight_report,
                     "planStatus": preflight_report["planStatus"], "planComplete": False,
                     **preflight_coordination,
                     "operation": fmt.operation_output(operation), "missingPages": missing},
                    print_preflight,
                )
                return preflight_coordination
            rescan_evidence = AllocationRescanEvidence()
            try:
                rescan_allocation_conflicts(
                    client, preflight, evidence=rescan_evidence,
                    log=(lambda _line: None) if command.options.json
                    else (lambda line: sys.stdout.write(f"{_stdout_line(line)}\n")),
                )
                preflight_report = allocation_preflight_report(preflight, rescan=rescan_evidence)
                # Clear changes device identities and positional controls. Never use the old plan inputs.
                parsed, failures = _fetch_snapshot_pages(client, fetch_pages)
                if failures:
                    failed_pages = ", ".join(f.page for f in failures)
                    raise RouterConnectionError(
                        f"Device rescan completed but restore pages could not be refreshed: {failed_pages}"
                    )
            except BgwError as exc:
                return report_preflight_failure(exc)
    include_secrets = command.options.include_secrets
    restore_options = RestoreOptions(prune=command.prune, include_secrets=include_secrets, pages=pages)
    try:
        live = extract_snapshot(
            parsed, **_snapshot_meta(command), include=optional, selected_pages=pages, unresolved_forwards="skip"
        )
        diff = diff_snapshots(dump, live, pages=pages)
        steps = build_restore_plan(diff, dump, parsed, restore_options)
    except BgwError as exc:
        if preflight_report is None:
            raise
        return report_preflight_failure(exc)
    if preflight_report is not None:
        preflight_report.update(
            planStatus="complete", planComplete=True,
            reason="Allocation ownership verified; restore plan built from refreshed pages.",
        )

    warnings = _warn_skipped_forwards(diff)
    if not command.commit:
        plan = _restore_preview(steps, command)

        def print_plan() -> None:
            fmt.print_restore_plan(steps)
            fmt.print_operation(plan)

        command.output(
            {
                "steps": fmt.display_restore_steps(steps, include_secrets),
                "operation": fmt.operation_output(plan),
                "missingPages": missing,
                **({"warnings": warnings} if warnings else {}),
            },
            print_plan,
        )
        return

    guard = _ClosedOutputGuard()
    execution = execute_restore(client, steps, None if command.options.json else guard.print_step)
    result = restore_committed(execution)
    after_diff = None
    after_failures = []
    verification_error = None
    pool_step = next((s for s in execution.steps if s.session_pool_full), None)
    coordination = {}
    if pool_step is not None:
        waited_ms, retry_count = pool_full_metadata(pool_step)
        coordination = {"sessionPoolFull": True, "waitedMs": waited_ms, "retryCount": retry_count}
    reconnect = next(
        (s for s in execution.steps if s.status == "reconnect-required" or s.lan_address_changed), None
    )
    terminal = next(
        (
            s for s in execution.steps
            if s.session_pool_full or (s.error_type == "RouterAuthError" and not s.error_page_level)
        ),
        None,
    )
    try:
        if reconnect is not None:
            raise RouterConnectionError(reconnect_verification_reason(reconnect))
        if terminal is not None:
            # A full session pool or a lost session ended the run: no further router read, the
            # coordinator records the cooldown from the result.
            skipped = f"Post-restore verification skipped: {terminal.error or 'the gateway session was lost'}"
            if terminal.session_pool_full:
                waited_ms, retry_count = pool_full_metadata(terminal)
                raise session_pool_full_error(skipped, waited_ms=waited_ms, retry_count=retry_count)
            raise RouterAuthError(skipped)
        after_parsed, after_failures = _fetch_snapshot_pages(client, fetch_pages)
        if not after_failures:
            after_diff = diff_snapshots(
                dump,
                extract_snapshot(
                    after_parsed, **_snapshot_meta(command), include=optional, selected_pages=pages,
                    unresolved_forwards="skip",
                ),
                pages=pages,
            )
    except BgwError as exc:
        verification_error = {"type": type(exc).__name__, "message": str(exc)}
        if isinstance(exc, RouterSessionPoolFullError):
            waited_ms, retry_count = pool_full_metadata(exc)
            coordination.update(sessionPoolFull=True, waitedMs=waited_ms, retryCount=retry_count)
            verification_error.update(waitedMs=waited_ms, retryCount=retry_count)
    converged = execution.stopped_at is None and after_diff is not None and restore_converged(after_diff, command.prune)
    # A write the gateway never answered keeps the run at "no answer" (exit 2): a readable closing
    # diff cannot say whether that write landed, so it never downgrades the run to "differs" (exit 1).
    unanswered = unanswered_write_step(execution.steps)
    # A step that failed on an HTTP/transport/session fault, even before any write was sent, is no
    # answer: only an explicit rejection or a known non-convergence is a negative answer (exit 1).
    fault = next((s for s in execution.steps if s.status == "failed" and s.error_type is not None), None)
    command.exit_code = (
        NO_ANSWER if after_diff is None or unanswered is not None or fault is not None else (0 if converged else 1)
    )

    def print_result() -> None:
        fmt.print_operation(result)
        if unanswered is not None:
            sys.stdout.write(
                f"Step {unanswered.order} ({_stdout_line(unanswered.page)}) had no answer from the gateway; "
                "its outcome is unknown (exit 2).\n"
            )
        if after_diff is not None:
            fmt.print_snapshot_diff(after_diff, include_secrets=include_secrets)
            return
        if verification_error is not None:
            sys.stdout.write(f"Post-restore verification unavailable: {_stdout_line(verification_error['message'])}\n")
            return
        # The router was written to; never let the pages that could not be re-read disappear.
        sys.stdout.write("Post-restore verification incomplete; these pages could not be re-fetched:\n")
        for failure in after_failures:
            fmt.print_page_fetch_error(failure)

    result_output = (
        {
            "execution": fmt.execution_output(execution),
            "diff": fmt.display_diff(after_diff, include_secrets) if after_diff is not None else None,
            "verificationFailures": fmt.summarize_fetch_failures(after_failures),
            **({"verificationError": verification_error} if verification_error is not None else {}),
            "writeUnanswered": unanswered is not None,
            **({"executionFault": {"order": fault.order, "page": fault.page, "error": fault.error}}
               if fault is not None else {}),
            **({"unansweredWrite": {"order": unanswered.order, "page": unanswered.page, "error": unanswered.error}}
               if unanswered is not None else {}),
            **coordination,
            "operation": fmt.operation_output(result),
            "missingPages": missing,
            **({"warnings": warnings} if warnings else {}),
            **({"allocationPreflight": preflight_report} if preflight_report is not None else {}),
        }
    )
    # The verdict is decided above from the execution and the closing diff; a reader that went away
    # (`restore --commit | head -1`) must not turn it into exit 2, whether or not a write was sent.
    guard.write(lambda: (command.output(result_output, print_result), sys.stdout.flush()))
    return coordination


def _run_autorestore(client: Any, command: Command) -> dict[str, Any] | None:
    """Timer-driven factory-reset recovery (see autorestore.py). Login with fallback lives here: when
    the primary access code is rejected and BGW_FALLBACK_ACCESS_CODE is set, the client is rebuilt
    with the fallback and login retried once; using it alone is no reset signal (it only corroborates a
    reset-shaped diff or an unfinished recovery, and the result warns to re-set the access code). A cached primary
    session that the first page read finds refused is dropped and the same login is redone, so a dead
    cache never keeps the fallback code from being tried."""
    if command.commit and command.confirm != RESTORE_CONFIRM_TOKEN:
        raise UsageError(f"Refusing to autorestore. Re-run with --commit --confirm {RESTORE_CONFIRM_TOKEN}.")
    dump = read_dump_file(_require_arg(command, "dump file"))
    pages = resolve_restore_include(command.include)
    missing = pages_missing_from_dump(dump, pages)
    if _nothing_selected_in_dump(command, pages, missing, status="nothing-selected"):
        # Before login and any checkpoint: with nothing selected there is no reset to recognise.
        return None
    _warn_missing_pages(missing)
    json_mode = command.options.json
    fallback = os.environ.get(FALLBACK_ACCESS_CODE_ENV) or None
    primary = command.access_code or getattr(getattr(client, "options", None), "access_code", None)
    fallback_clients: list[Any] = []
    command.evidence_clients = fallback_clients  # an interrupt reads their POST evidence too
    # Empty until the first login, then whether the primary client entered it holding the imported cached
    # session (its login() is then a no-op, so a dead cache only shows on the first page read).
    cached_session: list[bool] = []

    def login_with_fallback() -> tuple[Any, bool]:
        if not cached_session:
            cached_session.append(client.has_authenticated_session())
        try:
            client.login()
            return client, False
        except RouterSessionPoolFullError:
            raise
        except RouterAuthError:
            # Only a rejected primary code can mean "the router reverted to the sticker code"; a
            # missing primary or an identical fallback would just fail the same way again.
            if not fallback or not primary or fallback == primary:
                raise
            on_session_wait = None if json_mode else _print_session_wait
            fallback_client = _client_factory(
                command.options, fallback, on_session_wait=on_session_wait, user_agent=USER_AGENT
            )
            fallback_clients.append(fallback_client)
            fallback_client.login()
            return fallback_client, True

    relogged: list[bool] = []

    def relogin_after_rejected_cache(error: RouterAuthError) -> tuple[Any, bool] | None:
        # The cached primary session was refused on the first read and the primary code refused on
        # the forced re-login: after a factory reset that is the sticker code's job. Drop the dead
        # session and log in exactly as an uncached run would (primary, then the fallback). Once
        # only, and never for a pool-full wait, one forbidden page or a session made this run.
        if relogged or fallback_clients or not cached_session or not cached_session[0]:
            return None
        if isinstance(error, RouterSessionPoolFullError) or is_page_level_auth_error(error):
            return None
        if not fallback or not primary or fallback == primary:
            return None
        relogged.append(True)
        client.clear_session()
        return login_with_fallback()

    # A closed stdout (`autorestore --commit | head -1`) must never end the run before its intent and
    # failure bookkeeping: the first BrokenPipeError (and only that) silences every later write.
    guard = _ClosedOutputGuard()
    guarded_write = guard.write

    def log(line: str) -> None:
        def write() -> None:
            sys.stdout.write(f"{_stdout_line(line)}\n")
            # Each progress line reaches the journal as it is written (stdout is a pipe under the
            # service manager): a kill at the unit's start timeout loses at most the current line.
            sys.stdout.flush()

        if not json_mode:
            guarded_write(write)

    # The event history (firmware changes, gateway reboots, restore lifecycle) is a by-product: it
    # collects in memory during the run and is written once after it, and no failure of it is more
    # than a stderr warning.
    history = open_history(command.options.host)
    try:
        result = run_autorestore(
            login_with_fallback,
            dump,
            AutorestoreOptions(
                commit=command.commit,
                max_passes=command.max_passes,
                wait_seconds=command.wait_seconds,
                on_any_diff=command.on_any_diff,
                pages=pages,
            ),
            fetch_pages=_fetch_snapshot_pages,
            checkpoint=RecoveryCheckpoint(command.options.host, dump, pages),
            log=log,
            on_step=None if json_mode else guard.print_step,
            relogin=relogin_after_rejected_cache,
            history=history,
            **_snapshot_meta(command),
        )
    finally:
        if history is not None:
            history.flush()
        # The session coordinator wraps the primary client. When the fallback code logged in, its
        # session is the live one: hand it to the primary client so the coordinator caches it (and
        # replaces the primary's dead cached session) instead of the next run logging in twice.
        if fallback_clients and fallback_clients[-1].has_authenticated_session():
            client.import_session(fallback_clients[-1].export_session())
    command.exit_code = result.exit_code

    def print_result() -> None:
        if result.status == "restore-needed" and result.plan is not None:
            fmt.print_restore_plan(result.plan)
        final = result.final_diff
        # A healthy timer run is the single `no-reset: no differences` log line in the journal; a
        # no-reset run with drift still prints that drift.
        if result.status == "no-reset" and final is not None and final.identical and not final.firmware_changed:
            return
        if final is not None:
            fmt.print_snapshot_diff(final)

    output = {**result_output(result), "missingPages": missing}
    guarded_write(lambda: (command.output(output, print_result), sys.stdout.flush()))
    return output


def _run_fixture_capture(client: Any, command: Command) -> None:
    """Hidden port of scripts/capture-router-fixtures.ts: sanitized fixture pack under --out (tests/fixtures)."""
    # The access code was already resolved once when the client was built; resolving again would
    # re-read an exhausted stdin under --access-code-stdin and wrongly refuse.
    if not (command.access_code or getattr(getattr(client, "options", None), "access_code", None)):
        raise UsageError("Set BGW_ACCESS_CODE to capture authenticated router fixtures.")
    fixture_root = Path(command.out_dir) if command.out_dir else Path.cwd() / "tests" / "fixtures"
    preflight_fixture_root(fixture_root)
    pages = sweep_router(
        client,
        SweepOptions(
            delay_ms=max(750, command.delay_ms),
            pages=command.pages,
            include_raw=True,
            include_parsed=True,
            include_secrets=False,
            use_fallbacks=False,
        ),
    )
    pool_full = next((page for page in pages if page.session_pool_full), None)
    if pool_full is not None:
        # Same rule as _run_sweep: a page skipped for a full session pool must abort the capture
        # so the coordinator records the cooldown and the command exits 2.
        waited_ms, retry_count = pool_full_metadata(pool_full)
        raise session_pool_full_error(waited_ms=waited_ms, retry_count=retry_count)
    degraded: list[str] = []
    if not command.options.json:
        if capture_fixture_pack(pages, fixture_root, degraded=degraded) == 0 and pages:
            command.exit_code = NO_ANSWER  # every fetch failed: only failure receipts were written
        return
    # JSON mode: progress lines go to stderr; stdout carries one JSON summary.
    captured = capture_fixture_pack(pages, fixture_root, stdout=sys.stderr, degraded=degraded)
    if captured == 0 and pages:
        command.exit_code = NO_ANSWER
    fmt.print_json({
        "out": str(fixture_root),
        "captured": captured,
        "total": len(pages),
        "degraded": degraded,
        "pages": [
            {
                "page": page.page,
                "ok": page.ok,
                "captured": bool(page.raw_html) and page.page not in degraded,
                "degraded": page.page in degraded,
                "error": page.error,
            }
            for page in pages
        ],
    })


# ---------------------------------------------------------------------------------------------
# shared helpers


class _ClosedOutputGuard:
    """A closed stdout (`restore --commit | head -1`) never ends a run or changes its exit code: the
    first BrokenPipeError (and only that) silences every later write through this guard."""

    def __init__(self) -> None:
        self.closed = False

    def close(self) -> None:
        self.closed = True
        # What is still buffered would fail again when the interpreter flushes at exit (status 120).
        sys.stdout = open(os.devnull, "w")  # noqa: SIM115 - lives to the end of the process

    def write(self, write: Callable[[], Any]) -> None:
        if self.closed:
            return
        try:
            write()
        except BrokenPipeError:
            self.close()

    def print_step(self, step: Any) -> None:
        if not self.closed and not fmt.print_restore_step_result(step):
            self.close()


def _stdout_line(text: object) -> str:
    """Router-derived text as one terminal-safe line for default (non --json, non --raw) stdout."""
    return sanitize_terminal_text(str(text), single_line=True)


def _print_page(client: Any, command: Command, page: str, *, forms: bool) -> None:
    from .status import fetch_device_status, fetch_home_network_status, fetch_security_options

    include_secrets = command.options.include_secrets
    limit = command.limit
    if not command.raw:
        if page == "home":
            status = fetch_device_status(client, include_secrets)
            _flag_unanswered(command, status)
            command.output(status, lambda: fmt.print_device_status(status, limit=limit))
            return
        if page == "lanstatistics":
            status = fetch_home_network_status(client, include_secrets)
            _flag_unanswered(command, status)
            command.output(status, lambda: fmt.print_composite_status("Home Network Status", status, limit=limit))
            return
        if page == "securityoptions":
            status = fetch_security_options(client, include_secrets)
            _flag_unanswered(command, status)
            command.output(status, lambda: fmt.print_composite_status("Security Options", status, limit=limit))
            return

    if command.raw:
        response = _fetch_raw_page(client, command, page)
        if response is None or _unavailable_answer(command, page, response):
            return
        body = response.body
        # JSON callers get one JSON object on stdout for every outcome, the raw HTML included.
        command.output({"page": page, "raw": body}, lambda: sys.stdout.write(body))
        return

    if page == "devices":
        result = fetch_device_list(client, include_offline=command.all)
        if result.unread:
            command.exit_code = NO_ANSWER  # neither devices.ha nor the ipalloc fallback was read
        command.output(result, lambda: fmt.print_device_list(result, limit=limit))
        return

    if page == "logs":
        response = _fetch_raw_page(client, command, page)
        if response is None:
            return
        # An HTTP 200 "Page not found" or Login document is an unavailable page, not an empty log.
        if _unavailable_answer(command, page, response):
            return
        # --limit shapes the text view only; --json always carries every entry.
        logs = parse_logs(response.body)
        if logs is None:
            # No table with the log columns: the page did not show its log, which is not an empty one.
            _report_fetch_failure(
                command,
                ParsedPageResult(page, False, response.status_code, error="the page shows no log table"),
            )
            return
        command.output(logs, lambda: fmt.print_logs(logs, limit=limit))
        return

    result = fetch_parsed_page(client, page, include_secrets=include_secrets)
    if not result.ok or result.parsed is None:
        _report_fetch_failure(command, result)
        return
    parsed = result.parsed
    if parsed.truncated:
        sys.stderr.write(f"note: {truncated_page_problem(page, parsed)}; the output is incomplete\n")
    command.output(fmt.parsed_page_output(parsed), lambda: fmt.print_parsed_page(parsed, forms=forms, limit=limit))


def _flag_unanswered(command: Command, status: Any) -> None:
    from .status import status_answered

    if not status_answered(status):
        command.exit_code = NO_ANSWER  # the primary page and every fallback page were unreadable


def _fetch_raw_page(client: Any, command: Command, page: str) -> Any | None:
    try:
        return client.get_cgi_page(page)
    except RouterAuthError as error:  # includes RouterSessionPoolFullError (a subclass)
        if not is_page_level_auth_error(error):
            raise
        # One page answering 401/403 is reported like any unavailable page (exit 2), not an abort.
        _report_fetch_failure(command, ParsedPageResult(page, False, error=str(error)))
        return None
    except Exception as error:  # noqa: BLE001 - per-page failures are reported (exit 2), not raised
        _report_fetch_failure(command, ParsedPageResult(page, False, error=str(error) or error.__class__.__name__))
        return None


def _run_sweep(client: Any, command: Command, *, force_compact: bool = False) -> list[Any]:
    limited = command.pages
    if command.raw and not command.out_dir and (not limited or len(limited) != 1):
        raise UsageError(
            "Refusing to emit raw HTML for a full sweep. Use --pages <page> with exactly one page, or use --out <dir>."
        )

    write_artifacts = command.out_dir is not None
    if write_artifacts:
        # An unusable --out tree is refused before the 37-page walk, not after it.
        preflight_sweep_output(command.out_dir or "")
    include_parsed = not force_compact and (
        command.include_parsed or command.full or command.name == "schema" or write_artifacts
    )
    include_forms = not force_compact and (command.forms or command.name == "schema")
    include_raw = not force_compact and (command.raw or write_artifacts)

    def progress(event: SweepProgressEvent) -> None:
        if event.phase == "start":
            sys.stderr.write(f"sweep {event.index}/{event.total} {event.page} start\n")
        else:
            sys.stderr.write(f"sweep {event.index}/{event.total} {event.page} {event.status or 'failed'}\n")

    pages = sweep_router(
        client,
        SweepOptions(
            delay_ms=command.delay_ms,
            pages=limited,
            include_parsed=include_parsed,
            include_forms=include_forms,
            include_raw=include_raw,
            include_secrets=command.options.include_secrets,
            use_fallbacks=not include_raw,
            on_page_progress=None if command.options.json else progress,
        ),
    )

    pool_full = next((page for page in pages if page.session_pool_full), None)
    if pool_full is not None:
        waited_ms, retry_count = pool_full_metadata(pool_full)
        raise session_pool_full_error(waited_ms=waited_ms, retry_count=retry_count)

    # A sweep in which no page loaded is no answer (exit 2); the per-page errors are still printed.
    command.exit_code = sweep_exit_code(pages)

    if command.raw and not write_artifacts and not command.options.json:
        if pages and pages[0].ok:
            sys.stdout.write(pages[0].raw_html or "")
        if pages and not pages[0].ok:
            # stdout carries only the raw HTML, so a page that could not be read says why on stderr.
            reason = fmt.sanitize_terminal_text(pages[0].error or "page unavailable")
            sys.stderr.write(f"error: page {pages[0].page} could not be read: {reason}\n")
        return []

    if write_artifacts:
        return write_sweep_artifacts(pages, command.out_dir or "")

    if include_parsed or include_forms or include_raw:
        return pages
    return [strip_large_payloads(page) for page in pages]


def _fetch_snapshot_pages(
    client: Any, pages: Sequence[str]
) -> tuple[dict[str, ParsedPage], list[ParsedPageResult]]:
    parsed = OwnershipSnapshotPages()
    failures: list[ParsedPageResult] = []
    for page in pages:
        reader = _BodyRecorder(parsed.allocation_reader(client) if page == "ipalloc" else client)
        result = fetch_parsed_page(reader, page, include_secrets=True)
        unreadable = None
        if result.ok and result.parsed is not None:
            unreadable = (
                truncated_page_problem(page, result.parsed)
                or missing_table_structure(page, result.parsed, reader.body)
                or missing_form_controls(page, result.parsed)
            )
        if unreadable is not None and page in BEST_EFFORT_PAGES:
            # A documentary page is best effort whatever made it unreadable: a parser-cut body is a
            # warning and the snapshot goes on without the page, exactly like a page that failed to load.
            result = ParsedPageResult(page, False, result.status_code, error=unreadable, structural=True)
            unreadable = None
        if unreadable is not None:
            # A table section without its header row or the gateway's empty-table cell, or a form page
            # without any control, is unreadable, never an empty section (see snapshot._TABLE_SECTIONS).
            failures.append(
                ParsedPageResult(page, False, result.status_code, error=unreadable, structural=True)
            )
        elif result.ok and result.parsed is not None:
            parsed[page] = result.parsed
        elif page in BEST_EFFORT_PAGES:
            sys.stderr.write(
                f"warning: documentary page '{page}' could not be read "
                f"({sanitize_terminal_text(result.error or 'page unavailable', single_line=True)}); "
                "continuing without it\n"
            )
        else:
            failures.append(result)
    return parsed, failures


class _BodyRecorder:
    """Hands `fetch_parsed_page` the page reader while keeping the body it answered, so the snapshot
    reader can check the table structure the parsed rows alone cannot show."""

    def __init__(self, reader: Any) -> None:
        self._reader = reader
        self.body: str | None = None

    def get_cgi_page(self, page: str, **kwargs: Any) -> Any:
        response = self._reader.get_cgi_page(page, **kwargs)
        self.body = getattr(response, "body", None)
        return response


def _snapshot_meta(command: Command) -> dict[str, str]:
    now = datetime.now(timezone.utc)
    ts = now.strftime("%Y-%m-%dT%H:%M:%S.") + f"{now.microsecond // 1000:03d}Z"
    return {"ts": ts, "router_host": command.options.host}


def _report_fetch_failure(command: Command, result: ParsedPageResult) -> None:
    # The parsed page of a failed read (parsed with secrets for the dump file) never reaches stdout.
    result = replace(result, parsed=None)
    command.exit_code = PAGE_FETCH_FAILED
    command.output(result, lambda: fmt.print_page_fetch_error(result))


def _report_fetch_failures(command: Command, failures: list[ParsedPageResult]) -> None:
    # Snapshot pages are parsed with include_secrets so the dump file (0600) is complete; the failure
    # report must not carry those parsed pages into stdout.
    command.exit_code = PAGE_FETCH_FAILED

    def print_failures() -> None:
        for failure in failures:
            fmt.print_page_fetch_error(failure)

    command.output({"ok": False, "failures": fmt.summarize_fetch_failures(failures)}, print_failures)


def _location(headers: Any) -> str | None:
    if not headers:
        return None
    for key, value in dict(headers).items():
        if str(key).lower() == "location":
            if isinstance(value, list | tuple):
                value = value[0] if value else ""
            return str(value or "") or None
    return None


def _require_arg(command: Command, name: str) -> str:
    if not command.args or not command.args[0]:
        raise UsageError(f"Missing {name}.")
    return command.args[0]


# ---------------------------------------------------------------------------------------------
# argument parsing


class _Parser(argparse.ArgumentParser):
    """argparse that reports usage problems like the TS CLI: message on stderr, exit 1 (not 2)."""

    def error(self, message: str) -> Any:  # type: ignore[override]
        raise UsageError(message)


def _numeric(value: str, name: str, minimum: int) -> int:
    try:
        parsed = float(value)
    except ValueError:
        parsed = float("nan")
    if parsed != parsed or parsed in (float("inf"), float("-inf")) or parsed < minimum:
        raise UsageError(f"{name} must be a finite number greater than or equal to {minimum}.")
    return int(parsed)


_TIMEOUT_MAX_SECONDS = Decimal(3600)


def _seconds_flag_ms(value: str, name: str, minimum: int | float) -> int:
    """A duration flag given in seconds (fractions allowed), as whole milliseconds, truncated exactly."""
    try:
        parsed = float(value)
    except ValueError:
        parsed = float("nan")
    if parsed != parsed or parsed in (float("inf"), float("-inf")) or parsed < minimum:
        raise UsageError(f"{name} must be a finite number of seconds greater than or equal to {minimum}.")
    return seconds_to_ms(value)


def _timeout_milliseconds(value: str) -> int:
    """Convert CLI seconds once, retaining millisecond precision without float truncation."""
    try:
        seconds = Decimal(value)
        if not seconds.is_finite() or seconds < Decimal("0.001"):
            raise ValueError
        sign, digits, exponent = seconds.as_tuple()
        # Shift the decimal exponent exactly; arithmetic would round using the ambient context.
        milliseconds = Decimal((sign, digits, exponent + 3))
        if not math.isfinite(float(milliseconds)):
            raise ValueError
    except (DecimalException, ValueError, OverflowError) as exc:
        raise UsageError(
            "--timeout must be a finite number of seconds greater than or equal to 0.001 "
            "with a finite millisecond equivalent."
        ) from exc
    if seconds > _TIMEOUT_MAX_SECONDS:
        # --timeout took milliseconds before the seconds migration; an unmigrated `--timeout 15000`
        # would otherwise be accepted as 15000 s and hang for hours against a dead gateway.
        message = f"--timeout is in seconds and must be at most {_TIMEOUT_MAX_SECONDS}; got {value}."
        if seconds >= 1000:
            suggested = (seconds / Decimal(1000)).normalize()
            message += f" If this is a millisecond value from an older command line, use --timeout {suggested:f}."
        raise UsageError(message)
    return int(milliseconds)


_FLAG = "store_true"
# (flags, kwargs) for every global and per-command option; help strings mirror the TS printHelp text.
_GLOBAL_OPTIONS: tuple[tuple[tuple[str, ...], dict[str, Any]], ...] = (
    (("--host",), {"metavar": "<host>", "help": "Router host. Default: BGW_HOST, ROUTER_IP, or 192.168.1.254"}),
    (("--config",), {"metavar": "<file>", "help": "Configuration file. Default: BGW_CONFIG or ~/.config/bgw/config"}),
    (("--access-code-stdin",), {"action": _FLAG, "help": "Read the device access code from stdin"}),
    (("--json",), {"action": _FLAG, "help": "Print script-friendly JSON"}),
    (("--include-secrets",), {"action": _FLAG, "help": "Include sensitive local output instead of redacting it"}),
    (
        ("--timeout",),
        {
            "metavar": "<seconds>",
            "help": "Request timeout in seconds, at most 3600. Default: 15 (home, lanstatistics, devices: 45)",
        },
    ),
    (("--strict-tls",), {"action": _FLAG, "help": "Enforce TLS validation"}),
    (("--wait-for-session",), {"action": _FLAG, "help": "Wait/retry when the router says all web sessions are in use"}),
    (("--session-wait-timeout",), {"metavar": "<seconds>", "help": "Wait timeout in seconds. Default: 120"}),
    (("--session-wait-interval",), {"metavar": "<seconds>", "help": "Wait poll interval in seconds. Default: 10"}),
)
_COMMAND_OPTIONS: tuple[tuple[tuple[str, ...], dict[str, Any]], ...] = (
    (("--raw",), {"action": _FLAG, "help": "Emit router HTML instead of parsed output"}),
    (("--forms",), {"action": _FLAG, "help": "Include form controls in terminal output"}),
    (("--all",), {"action": _FLAG, "help": "Device List (devices, device device-list): include offline devices"}),
    (("--limit",), {"metavar": "<n>", "help": "Limit displayed rows. Default: 20"}),
    (("--commit",), {"action": _FLAG, "help": "Actually POST (operations are dry-run by default)"}),
    (("--confirm",), {"metavar": "<token>", "help": (
            "Confirmation token: required for set/submit/restore and for dangerous or connection-dropping actions"
        )}),
    (("--ipv4",), {"dest": "protocol", "action": "store_const", "const": "IPv4", "help": "diagnostics: prefer IPv4"}),
    (("--ipv6",), {"dest": "protocol", "action": "store_const", "const": "IPv6", "help": "diagnostics: prefer IPv6"}),
    (
        ("--delay",),
        {"metavar": "<seconds>", "help": "Delay between audit/scan/sweep requests in seconds. Default: 1"},
    ),
    (("--pages",), {"metavar": "<csv>", "help": "Limit sweep/scan/schema/audit traversal to selected pages"}),
    (("--include-parsed",), {"action": _FLAG, "help": "Include full parsed page data in sweep/schema JSON"}),
    (("--full",), {"action": _FLAG, "help": "Alias for --include-parsed"}),
    (("--out",), {"dest": "out_dir", "metavar": "<dir>",
                  "help": "Sweep/scan/schema artifact dir; for dump the output FILE path (other commands refuse it)"}),
    (("--prune",), {"action": _FLAG, "help": "Let restore remove router services/forwards missing from the dump"}),
    (
        ("--all-clients",),
        {
            "action": _FLAG,
            "help": "dump: keep every client row in the documentary IP Allocation table (default: Fixed only)",
        },
    ),
    (
        ("--include",),
        {
            "metavar": "<csv|all>",
            "help": "dump: optional pages to capture besides the core; diff/restore: pages to compare/restore",
        },
    ),
    (("--max-passes",), {"metavar": "<n>", "help": "autorestore: restore passes before giving up. Default: 3"}),
    (("--wait",), {"metavar": "<seconds>", "help": "autorestore: pause between passes. Default: 120"}),
    (
        ("--on-any-diff",),
        {"action": _FLAG, "help": "autorestore: treat any restorable difference as a reset (not only total loss)"},
    ),
)


def _common_options(
    visible: frozenset[str] | None = None,
    metavars: dict[str, str] | None = None,
    helps: dict[str, str] | None = None,
) -> argparse.ArgumentParser:
    """Every global and per-command flag; attached to the root and each subparser so flags go anywhere.

    Defaults are SUPPRESS so a subparser never clobbers a value parsed before the command name. Each call
    builds new action objects, so hiding a flag from one command's help (``visible``) never touches
    another parser; a hidden flag is still registered and parsed exactly like a visible one.
    """
    common = argparse.ArgumentParser(add_help=False, allow_abbrev=False)
    for title, table in (("global options", _GLOBAL_OPTIONS), ("command options", _COMMAND_OPTIONS)):
        group = common.add_argument_group(title)
        for flags, kwargs in table:
            options = dict(kwargs)
            if visible is not None and flags[0] not in visible:
                options["help"] = argparse.SUPPRESS
            elif helps and flags[0] in helps:
                options["help"] = helps[flags[0]]
            if metavars and flags[0] in metavars:
                options["metavar"] = metavars[flags[0]]
            group.add_argument(*flags, default=argparse.SUPPRESS, **options)
    return common


_SUBCOMMANDS: tuple[tuple[str, str], ...] = (
    ("check", "Verify the router is reachable."),
    ("auth", "Verify the access code and session login flow."),
    ("sitemap", "Print the live router sitemap."),
    ("coverage", "Compare the CLI tab map against the live router sitemap."),
    ("tabs", "Print the CLI's router tab map."),
    ("actions", "List guarded router actions and confirmation tokens."),
    ("session", "session [status|clear-cache]: inspect or clear local session coordination state."),
    ("action", "action <name>: dry-run a guarded router action; --commit to POST (plus --confirm TOKEN where shown)."),
    ("sweep", "Traverse every mapped tab; compact status/count metadata by default."),
    ("scan", "Compatibility alias for compact sweep metadata."),
    ("schema", "Sweep with parsed/form detail enabled."),
    ("audit", "Sweep-backed health check across every mapped tab."),
    ("readiness", "Alias for audit."),
    ("section", "section <section>: print mapped tabs for one router section."),
    ("device", helpdoc.section_description("Device")),
    ("broadband", helpdoc.section_description("Broadband")),
    ("home-network", helpdoc.section_description("Home Network")),
    ("voice", helpdoc.section_description("Voice")),
    ("firewall", helpdoc.section_description("Firewall")),
    ("diagnostics", helpdoc.section_description("Diagnostics")),
    ("page", "page <page-or-tab>: fetch and parse any mapped tab or raw CGI page ID."),
    ("inspect", "inspect <page-or-tab>: same as page --forms."),
    ("devices", "List connected devices."),
    ("wifi", "Unified Wi-Fi status/configuration (secrets redacted)."),
    ("nat", "NAT table."),
    ("logs", "Router logs."),
    ("set", "set <page> KEY=VALUE...: dry-run config mutation; --commit --confirm TOKEN to POST."),
    ("submit", "submit <page> <button> [KEY=VALUE...]: dry-run a form/button submit."),
    ("status", "Core status pages."),
    ("dump", "dump [--out <file>] [--include <csv|all>]: capture a configuration snapshot to an owner-only JSON file."),
    ("diff", "diff <dumpfile> [--include <csv|all>]: compare a dump with the live router."),
    ("restore", "restore <dumpfile> [--prune] [--include <csv|all>] [--commit --confirm RESTORE]."),
    (
        "autorestore",
        "autorestore <dumpfile> [--commit --confirm RESTORE] [--max-passes N] [--wait S] [--on-any-diff]: "
        "restore the dump only after a detected factory reset (systemd timer).",
    ),
    ("help", "Show the full help text."),
    ("fixtures-capture", argparse.SUPPRESS),
)


def build_parser() -> _Parser:
    common = _common_options()
    # allow_abbrev=False on every parser: an abbreviated long option (--time, --comm) is rejected
    # instead of silently resolving to a flag the user may not have meant.
    parser = _Parser(prog="bgwcli", parents=[common], add_help=False, allow_abbrev=False)
    parser.add_argument("-h", "--help", action=_FLAG, dest="help_flag", default=argparse.SUPPRESS, help="Show help")
    # Root parser only: `bgwcli device --version` stays an unrecognized argument, as before.
    parser.add_argument("--version", action="version", version=f"bgwcli {__version__}")
    subparsers = parser.add_subparsers(dest="command", metavar="<command>")
    for name, description in _SUBCOMMANDS:
        visible = helpdoc.GLOBAL_OPTION_USE[name] | helpdoc.COMMAND_OPTION_USE[name]
        section = section_for_root(name) if name in SECTION_COMMANDS else None
        sub = subparsers.add_parser(
            name, help=description, description=description,
            parents=[_common_options(
                visible, helpdoc.OPTION_METAVAR_OVERRIDES.get(name), helpdoc.OPTION_HELP_OVERRIDES.get(name)
            )],
            aliases=SECTION_COMMANDS.get(name, ()), allow_abbrev=False,
            formatter_class=argparse.RawDescriptionHelpFormatter,
            epilog=helpdoc.section_help_epilog(section) if section else helpdoc.command_epilog(name),
        )
        metavar, arg_help = helpdoc.COMMAND_ARGS[name]
        sub.add_argument("args", nargs="*", metavar=metavar, help=arg_help)
    return parser


def command_help(name: str) -> str | None:
    """The argparse help of one command (canonical name or alias); None when no such command exists."""
    parser = build_parser()
    subparsers = next(action for action in parser._actions if isinstance(action, argparse._SubParsersAction))
    sub = subparsers.choices.get(name)
    return None if sub is None else sub.format_help()


_ALIAS_TO_COMMAND = {alias: name for name, aliases in SECTION_COMMANDS.items() for alias in aliases}


# Commands that write files under --out (sweep/scan/schema: artifact directory; dump: the dump file;
# fixtures-capture: the fixture pack root).
_OUT_COMMANDS: tuple[str, ...] = ("sweep", "scan", "schema", "dump", "fixtures-capture")


# Commands whose page selection is --include (--pages is the sweep family's traversal limit).
_INCLUDE_COMMANDS = ("dump", "diff", "restore", "autorestore")


def parse_args(argv: list[str]) -> Command:
    parser = build_parser()
    namespace, leftover = parser.parse_known_args(argv)
    stray_flags = [token for token in leftover if token.startswith("-")]
    if stray_flags:
        raise UsageError(f"unrecognized arguments: {' '.join(stray_flags)}")

    name = getattr(namespace, "command", None)
    if getattr(namespace, "help_flag", False) or name is None:
        return Command(name="help", args=[], options=env_default_options(host=DEFAULT_HOST))
    name = _ALIAS_TO_COMMAND.get(name, name)
    args = [*getattr(namespace, "args", []), *leftover]

    def opt(key: str, default: Any = None) -> Any:
        return getattr(namespace, key, default)

    explicit_host = opt("host")
    if explicit_host is not None and not explicit_host.strip():
        # An explicitly supplied host is used as given: an empty one is never swapped for BGW_HOST or the default,
        # and this check runs before the environment is read.
        raise UsageError(
            "--host is empty: give the router host, or leave --host out to use BGW_HOST, ROUTER_IP or the default"
        )
    # The host variables are read only when --host is absent and the command contacts a router: an explicit
    # host never consults them, and help (which contacts nothing) carries the default instead.
    if explicit_host is None and name == "help":
        explicit_host = DEFAULT_HOST
    else:
        # The configuration file fills the environment variables that are not set, so every reader
        # below (and the cache, dump and fallback-code lookups later) sees flag > environment > file.
        # help contacts nothing and never reads it, like the host variables.
        load_config_file(opt("config"))
    options = env_default_options(host=explicit_host)
    if opt("access_code_stdin", False):
        options.access_code_stdin = True
    if opt("json", False) or env_flag("BGW_JSON", False):
        options.json = True
    if opt("include_secrets", False):
        options.include_secrets = True
    if opt("timeout") is not None:
        options.timeout_ms = _timeout_milliseconds(opt("timeout"))
        options.timeout_explicit = True
    if opt("strict_tls", False):
        options.insecure_tls = False
    if opt("wait_for_session", False):
        options.wait_for_session = True
    if opt("session_wait_timeout") is not None:
        options.session_wait_timeout_ms = _seconds_flag_ms(opt("session_wait_timeout"), "--session-wait-timeout", 0)
    if opt("session_wait_interval") is not None:
        options.session_wait_interval_ms = _seconds_flag_ms(
            opt("session_wait_interval"), "--session-wait-interval", 0.001
        )

    # A given selection naming no page is a usage error: an empty list must never widen to every page.
    pages = None
    if opt("pages") is not None:
        pages = [page.strip() for page in opt("pages").split(",") if page.strip()]
        if not pages:
            raise UsageError("--pages needs at least one page id.")
    if pages is not None and name in _INCLUDE_COMMANDS:
        # These commands select pages with --include; a --pages they would ignore must never widen a restore
        # (or a dump/diff) to every page.
        raise UsageError(f"--pages is not used by {name}; select pages with --include <csv|all>.")
    include = None
    if opt("include") is not None:
        include = [page.strip() for page in opt("include").split(",") if page.strip()]
        if not include:
            raise UsageError("--include needs at least one page id (or all).")
    elif name == "dump" and os.environ.get("BGW_DUMP_INCLUDE"):
        # A standing choice of optional pages for dump only: for diff and restore --include selects the
        # pages to compare, a different question that a backup preference must not answer.
        include = [page.strip() for page in os.environ["BGW_DUMP_INCLUDE"].split(",") if page.strip()]
        if not include:
            raise UsageError("BGW_DUMP_INCLUDE needs at least one page id (or all).")
    # --out names a destination only the commands that write files use; anywhere else it would be
    # silently ignored (or, for audit, leave empty artifact directories behind).
    if opt("out_dir") is not None and name not in _OUT_COMMANDS:
        raise UsageError(
            f"--out is not used by {name}; it applies to {', '.join(_OUT_COMMANDS[:-1])} and {_OUT_COMMANDS[-1]}."
        )
    if opt("out_dir") is not None and not opt("out_dir").strip():
        raise UsageError(f"--out needs {'a file' if name == 'dump' else 'a directory'}, not an empty value.")

    return Command(
        name=name,
        args=args,
        options=options,
        raw=opt("raw", False),
        forms=opt("forms", False),
        all=opt("all", False),
        commit=opt("commit", False),
        full=opt("full", False),
        confirm=opt("confirm"),
        protocol=opt("protocol"),
        delay_ms=(
            _seconds_flag_ms(opt("delay"), "--delay", 0) if opt("delay") is not None
            else env_seconds_ms("BGW_DELAY", 1, 0)
        ),
        limit=_numeric(opt("limit"), "--limit", 0) if opt("limit") is not None else _env_int("BGW_LIMIT", 20, 0),
        include_parsed=opt("include_parsed", False),
        pages=pages,
        out_dir=opt("out_dir"),
        prune=opt("prune", False),
        all_clients=opt("all_clients", False) or env_flag("BGW_DUMP_ALL_CLIENTS", False),
        include=include,
        max_passes=(
            _numeric(opt("max_passes"), "--max-passes", 1) if opt("max_passes") is not None
            else _env_int("BGW_AUTORESTORE_MAX_PASSES", 3, 1)
        ),
        wait_seconds=(
            _numeric(opt("wait"), "--wait", 0) if opt("wait") is not None
            else _env_int("BGW_AUTORESTORE_WAIT", 120, 0)
        ),
        on_any_diff=opt("on_any_diff", False) or env_flag("BGW_AUTORESTORE_ON_ANY_DIFF", False),
        config_path=opt("config"),
    )


def _env_int(name: str, fallback: int, minimum: int) -> int:
    """A numeric preference from the environment (or the configuration file), validated like the other
    BGW_* numbers and truncated to a whole number like its flag."""
    return int(env_number(name, fallback, minimum))


# ---------------------------------------------------------------------------------------------
# help


def help_text() -> str:
    commands = ", ".join(name for name in COMMAND_NAMES if name not in ("help", "fixtures-capture"))
    return f"""bgwcli <command> [args] [options]

Commands: {commands}

Auth:
  Export BGW_ACCESS_CODE once per shell session (the usual way), or pass --access-code-stdin
  to read the code from standard input in scripts that must not export it.
  Secrets are redacted by default. Use --include-secrets only for intentional local inspection.

Configuration file:
  ~/.config/bgw/config (or --config <file>, or BGW_CONFIG) holds BGW_* settings as
  KEY='value' lines, the same format as the autorestore unit's environment file.
  A flag wins over an environment variable, which wins over the file. BGW_ACCESS_CODE
  is read from the file only when it is owned by you with mode 0600.

Most-used read commands:
  bgwcli check | auth
    Verify the router is reachable, or verify the access code and login flow.

  bgwcli devices [--all] [--limit 20]
    Connected device list. Falls back to IP Allocation if devices.ha hangs.

  bgwcli wifi [--forms] [--json]
    Unified Wi-Fi status/configuration. Passwords/keys stay redacted by default.

  bgwcli nat | logs [--limit 20] | status
    NAT table, router logs, and the core status pages.

{helpdoc.root_pages_block()}

Generic inspection:
  bgwcli page <page-or-tab> [--forms] [--raw] [--json]
    Fetch any tab or CGI page. Use --raw for router HTML.

  bgwcli inspect <page-or-tab> [--json]
    Same as page --forms: includes preserved values, fields, options, textareas,
    buttons, forms, links, disabled/readonly state, and submit targets.
    Pages with a dedicated view (home, lanstatistics, securityoptions, devices, logs) show that view
    instead; --raw returns the router HTML.

  bgwcli tabs | section <section> | sitemap | coverage
    Show the local tab map, one section, live sitemap, or sitemap-vs-CLI coverage.

  bgwcli session status | clear-cache
    Inspect or clear local session coordination state. clear-cache does not call
    an unverified router logout endpoint, but it also removes the local cooldown.
    Use it only for explicit local-state troubleshooting, not as a retry shortcut.

  bgwcli sweep [--json] [--pages diag,dhcpserver] [--include-parsed] [--forms] [--out router-dumps/latest]
    Shared traversal command for every mapped tab. Default output is compact
    status/count metadata, including duplicate value-entry and link counts.
    Full parsed payloads, form details, raw HTML, and artifact writing are opt-in.

  bgwcli scan [--json]
    Compatibility alias for compact sweep metadata.

  bgwcli schema [--json]
    Sweep with parsed/form detail enabled.

  bgwcli audit [--json] [--delay 1]
    Sweep-backed health check across every mapped tab. Keeps going through hangs
    and reports failed/fallback/empty/useful pages. bgwcli readiness is an alias.

Operations are dry-run by default:
  bgwcli actions
    List explicit guarded actions and their confirmation tokens.
    bgwcli action -h lists every action, its token and source page:
{helpdoc.root_actions_list()}

  bgwcli action <name>
    Show the payload and required commit command. Does not POST.
    Example: bgwcli action run-speed-test

  bgwcli action <name> --commit [--confirm TOKEN]
    POST an explicit action. Dangerous and connection-dropping actions also need their token.
    Examples:
      bgwcli action run-speed-test --commit
      bgwcli action restart --commit --confirm RESTART
      bgwcli action restart-wifi-2.4 --commit --confirm RESTART-WIFI   (also restart-wifi-5, restart-broadband)
      bgwcli action find-best-channel-5 --commit --confirm CHANSCAN     (5 GHz channel scan, ~20 s; may switch channel)

  bgwcli set <page> KEY=VALUE...
    Build a dry-run config mutation from current form state plus overrides, posted with the
    page's Save button (refused when the page renders it disabled).
{textwrap.fill(helpdoc.confirm_token_rule(), width=84, initial_indent="    ", subsequent_indent="    ",
              break_on_hyphens=False, break_long_words=False)}
    set refuses the guarded pages ({helpdoc.id_list("guarded")}) even as a dry run.

  bgwcli submit <page> <button> [KEY=VALUE...]
    Dry-run a discovered router button/form submit. The button must be enabled; it is refused
    only when the page records the form that owns it and none of its owner forms posts to this
    page's own CGI; an editor-opening button takes no KEY=VALUE. Generic submit previews but
    refuses --commit on the guarded pages: {helpdoc.id_list("guarded")}.

Diagnostics operations:
  bgwcli diagnostics ping <host> [--ipv4|--ipv6]
  bgwcli diagnostics traceroute <host> [--ipv4|--ipv6]
  bgwcli diagnostics nslookup <host> [--ipv4|--ipv6]
    Dry-run diagnostic form submissions.

  bgwcli diagnostics ping <host> --commit --confirm DIAG
    Actually send the diagnostic request. traceroute/nslookup use the same DIAG token.

Backup:
  bgwcli dump [--out <file>] [--include <csv|all>] [--all-clients]
    Capture services, NAT/Gaming forwards, host reservations and the core form
    pages Firewall Advanced (dosprotect) and Advanced Wi-Fi (wconfig) to an
    owner-only JSON file. For dump, --out is the output FILE path.
    --include adds optional form pages ({helpdoc.id_list("optional")});
    `bgwcli dump --include all` captures all {helpdoc.snapshot_page_count()} snapshot pages and is the
    recommended baseline for factory-reset recovery. Pages not included are not fetched;
    bgwcli dump -h lists what each page contributes and the restore risks.
    The documentary IP Allocation table keeps only Fixed Allocation rows by
    default; --all-clients keeps every client row.

  bgwcli diff <dumpfile> [--include <csv|all>]
    Compare a dump with the live router. Exit 0 identical, 1 different, 2 error.
    Every section and form page present in the dump is compared; --include
    restricts that to the listed page ids ({helpdoc.id_list("restorable")}). A requested
    page the dump never captured prints a warning on stderr and is skipped.

  bgwcli restore <dumpfile> [--prune] [--include <csv|all>]
    Dry-run the plan that replays missing services/forwards/reservations and
    changed forms in these planning phases (not the order writes are sent; Subnets &
    DHCP is last: a LAN address change moves the gateway and the step carries a
    warning):
{helpdoc.restore_phase_rows(indent="    ")}
    --include restricts the plan like diff; a requested page missing from the dump
    becomes a skip step.

  bgwcli restore <dumpfile> --commit --confirm RESTORE
    Apply the plan, then re-diff (router-only extras are left alone unless --prune is given).
    Note: reservations are never released by --prune, only added or corrected.
    Optional pages are only restored when the dump captured them. Removes are
    deferred on any page that still has an add to make, so adds and prunes may
    need two runs. A step shown as applied means the gateway acknowledged the
    save (Changes saved) and the requested values or table state read back; the
    closing diff is the authoritative convergence check.
{textwrap.indent(helpdoc.exit_codes_epilog("restore"), "    ")}

Automatic recovery (for a systemd timer):
  bgwcli autorestore <dumpfile> [--max-passes 3] [--wait 120] [--on-any-diff] [--include <csv|all>]
    Diff the live router against the dump and decide whether it was factory-reset:
    only when EVERY dumped service, forward and reservation is missing (a dump
    without those sections: every dumped form page differs). Ordinary drift, a
    single removed entry or an edited value, is reported as no-reset and left
    alone. Dry-run by default: prints the plan and exits 1 when a restore is
    needed, 0 when not. --on-any-diff treats any restorable difference as a reset.
    Set BGW_FALLBACK_ACCESS_CODE to the sticker code: when the primary code is
    rejected the login is retried once with it; needing it alone is no reset
    signal (it only corroborates a reset-shaped diff). An unreachable router exits 0 with one line (timers stay quiet).

  bgwcli autorestore <dumpfile> --commit --confirm RESTORE
    Run restore passes (never --prune) until the closing diff converges, sleeping
    --wait seconds between passes, at most --max-passes times. Exit 0 converged,
    1 not converged (the next timer run retries), 2 error (check by hand; after
    three consecutive identical failures later runs send nothing until the router
    converges or the recovery intent is removed). See deploy/README.md.
{textwrap.indent(helpdoc.exit_codes_epilog("autorestore"), "    ")}

Global options:
  --version                 Print the bgwcli version and exit (before the command only)
  --host <host>             Router host. Default: BGW_HOST, ROUTER_IP, or 192.168.1.254
  --config <file>           Configuration file. Default: BGW_CONFIG or ~/.config/bgw/config
  --access-code-stdin       Read the device access code from stdin
  --json                    Print script-friendly JSON
  --include-secrets         Include sensitive local output instead of redacting it
  --include-parsed          Include full parsed page data in sweep/schema JSON
  --pages <csv>             Limit sweep/scan/schema/audit traversal to selected pages
  --out <dir>               Write sweep raw HTML and parsed JSON artifacts to disk. For dump it is a file path
  --prune                   Let restore remove router services/forwards missing from the dump
                            (deferred on pages that still have an add pending)
  --include <csv|all>       dump: optional pages to capture besides the core; diff/restore: pages to compare/restore
  --max-passes <n>          autorestore: restore passes before giving up. Default: 3
  --wait <seconds>          autorestore: pause between passes. Default: 120
  --on-any-diff             autorestore: treat any restorable difference as a reset, not only total loss
  --timeout <seconds>       Request timeout in seconds, at most 3600. Default: 15 (home, lanstatistics, devices: 45)
  --delay <seconds>         Delay between audit/scan/sweep requests in seconds. Default: 1
  --limit <n>               Limit displayed rows. Default: 20
  --wait-for-session        Wait/retry when the router says all web sessions are in use
  --session-wait-timeout <seconds>   Wait timeout in seconds. Default: 120
  --session-wait-interval <seconds>  Wait poll interval in seconds. Default: 10
  --confirm <token>         Confirmation token: set/submit/restore and dangerous or connection-dropping actions
  --strict-tls              Enforce TLS validation. Default router access does not verify its self-signed identity.
  Global options are accepted before or after the command name, except --version, which must come before
  the command. Per-command options: bgwcli help <command> or bgwcli <command> -h.

Notes:
  Read commands only perform GET requests plus the login POST required by the router.
  The router web UI is flaky. Fallbacks are intentionally narrow so normal commands stay fast.
  Session-pool waiting is opt-in so basic commands do not appear hung. Env:
  BGW_WAIT_FOR_SESSION=true, BGW_SESSION_WAIT_TIMEOUT, BGW_SESSION_WAIT_INTERVAL.
  Every duration variable and flag is in seconds, fractions allowed (BGW_TIMEOUT=1.5).
  An active local pool cooldown always fails fast, including with --wait-for-session.
  Agent bursts reuse a short-lived local router session cache under a per-host
  lock to avoid filling the web session pool. Env:
  BGW_SESSION_CACHE_TTL, BGW_SESSION_POOL_COOLDOWN, BGW_SESSION_LOCK_TIMEOUT,
  BGW_SESSION_LOCK_STALE.
  Preferences with a flag and a variable: BGW_JSON=true, BGW_LIMIT, BGW_DELAY,
  BGW_DUMP_ALL_CLIENTS=true, BGW_DUMP_INCLUDE, BGW_AUTORESTORE_MAX_PASSES,
  BGW_AUTORESTORE_WAIT, BGW_AUTORESTORE_ON_ANY_DIFF=true. Booleans take
  1/0, true/false, yes/no or on/off.
  JSON dry-runs include operation, dryRun, committed, page, guarded, dangerous,
  confirmation, commitCommand, payload, and changes/result fields where applicable.

Sections: {", ".join(list_sections())}
"""
