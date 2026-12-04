"""Append-only event history of the autorestore watchdog: when the gateway's firmware changed, when it
rebooted, and when a configuration restore started and how it ended.

One line per event in `<state base>/bgw/history/<router-hash>.log`:

    <UTC timestamp> <event> <key>=<value> ...

and the last-seen values in `<router-hash>.state.json` beside it. Three rules shape this module:

- The run only hands over what it saw (`observe`, `restore_event`, both in memory); `flush` writes
  it once, when the run has ended. The one exception is `write_restore_started`: the start of a new
  recovery goes to disk before the first write to the gateway, so a killed run still leaves it.
- A run in which nothing changed writes nothing: the state file is read (without updating its access
  time where the platform allows) and left alone.
- No failure leaves this module. Anything that goes wrong is one `warning:` line on stderr.

Only the firmware version, times, counts and statuses are recorded: never an access code, a Wi-Fi
password, a MAC address, a serial number or a device name.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import sys
import tempfile
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from . import filesystem
from .client import normalize_origin
from .snapshot import _firmware_version
from .terminal import sanitize_terminal_text
from .types import ParsedPage

GATEWAY_EVENTS: tuple[str, ...] = ("history-started", "firmware-changed", "gateway-rebooted")
RESTORE_EVENTS: tuple[str, ...] = (
    "restore-started", "restore-converged", "restore-not-converged", "restore-dropped",
)
# The boot time is the gateway's "Current Date/Time" minus its "Time Since Last Reboot". Both are
# whole seconds read at slightly different moments, so the result wanders; it has to move later by
# more than this to count as a reboot.
REBOOT_TOLERANCE = timedelta(minutes=5)

_UPTIME = re.compile(r"(\d{1,5}):(\d{1,2}):(\d{1,2}):(\d{1,2})")
_FIELD_NAME = re.compile(r"[a-z][a-z-]*")
_UNSAFE = re.compile(r"[^A-Za-z0-9._:/+-]+")
_STATE_BYTES = 65536
_BOOT_FORMAT = "%Y-%m-%dT%H:%M:%S"


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _stderr_warning(message: str) -> None:
    sys.stderr.write(f"{message}\n")


def _normalize(label: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", label.lower())


def _page_value(page: ParsedPage, name: str) -> str | None:
    for label, value in page.values.items():
        if _normalize(label) == name:
            return value
    return None


def parse_uptime(text: object) -> timedelta | None:
    """"Time Since Last Reboot" as the gateway prints it, `days:hours:minutes:seconds` (`01:08:25:12`);
    None for any other shape."""
    if not isinstance(text, str):
        return None
    match = _UPTIME.fullmatch(text.strip())
    if match is None:
        return None
    days, hours, minutes, seconds = (int(part) for part in match.groups())
    if hours > 23 or minutes > 59 or seconds > 59:
        return None
    return timedelta(days=days, hours=hours, minutes=minutes, seconds=seconds)


def _gateway_clock(text: object) -> datetime | None:
    """"Current Date/Time" (`2026-12-04T10:43:32`) as the local time the gateway shows."""
    if not isinstance(text, str):
        return None
    try:
        return datetime.fromisoformat(text.strip()).replace(tzinfo=None, microsecond=0)
    except ValueError:
        return None


def boot_time(sysinfo: ParsedPage | None) -> datetime | None:
    """When the gateway booted, in its own clock: "Current Date/Time" minus "Time Since Last Reboot"
    of one System Information page. None when either value is missing or unreadable."""
    if sysinfo is None:
        return None
    current = _gateway_clock(_page_value(sysinfo, "currentdatetime"))
    uptime = parse_uptime(_page_value(sysinfo, "timesincelastreboot"))
    if current is None or uptime is None:
        return None
    try:
        return current - uptime
    except OverflowError:
        return None


def _token(value: object) -> str:
    """One field value: a single word that cannot break the line format, whatever the source says."""
    return _UNSAFE.sub("_", str(value).strip())[:64] or "unknown"


def _line(when: datetime, name: str, fields: dict[str, object]) -> str:
    return " ".join([when.strftime("%Y-%m-%dT%H:%M:%SZ"), _event_text(name, fields)])


def _event_text(name: str, fields: dict[str, object]) -> str:
    return " ".join([name, *(f"{key}={_token(value)}" for key, value in fields.items())])


def _valid_state(record: object) -> dict[str, Any] | None:
    """A state record in its exact shape, else None (corrupt)."""
    if not isinstance(record, dict) or type(record.get("version")) is not int or record["version"] != 1:
        return None
    if "firmware" in record and not isinstance(record["firmware"], str):
        return None
    if record.get("boot") is not None and not isinstance(record["boot"], str):
        return None
    repeat = record.get("repeat")
    if repeat is not None and not (isinstance(repeat, list) and all(isinstance(item, str) for item in repeat)):
        return None
    return {key: record[key] for key in ("version", "firmware", "boot", "repeat") if key in record}


def _stored_boot(state: dict[str, Any]) -> datetime | None:
    try:
        return datetime.strptime(state["boot"], _BOOT_FORMAT) if state.get("boot") else None
    except ValueError:
        return None


def _open_own_file(path: Path, flags: int, description: str) -> int:
    """A no-follow, non-blocking descriptor on our own regular file: a symlink, a FIFO, a directory
    or another user's file is refused before anything is read or written."""
    descriptor = os.open(path, flags | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0), 0o600)
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode):
            raise OSError(f"{description} {path} is not a regular file")
        if info.st_uid != os.geteuid():
            raise PermissionError(f"{description} {path} is owned by another user (uid {info.st_uid})")
        if flags & os.O_WRONLY and stat.S_IMODE(info.st_mode) != 0o600:
            os.fchmod(descriptor, 0o600)
    except BaseException:
        os.close(descriptor)
        raise
    return descriptor


def _append(path: Path, lines: list[str]) -> None:
    """Add whole lines to the log in one write and commit them (and a new file's directory entry)."""
    data = "".join(f"{line}\n" for line in lines).encode("utf-8")
    created = not os.path.lexists(path)
    descriptor = _open_own_file(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, "History log")
    try:
        view = memoryview(data)
        while view:
            view = view[os.write(descriptor, view):]
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
    if created:
        filesystem.sync_directory(path.parent)


def _publish(path: Path, record: dict[str, Any]) -> None:
    """Replace the state file atomically (same steps as the recovery checkpoint)."""
    descriptor, temporary = tempfile.mkstemp(prefix=".history-", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w") as stream:
            os.fchmod(stream.fileno(), 0o600)
            json.dump(record, stream, sort_keys=True)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        filesystem.sync_directory(path.parent)
    finally:
        Path(temporary).unlink(missing_ok=True)


class AutorestoreHistory:
    """One run's view of one router's history. Constructing it and noting events touch no file."""

    def __init__(
        self,
        host: str,
        *,
        root: Path | None = None,
        now: Callable[[], datetime] | None = None,
        warn: Callable[[str], None] | None = None,
    ) -> None:
        origin = normalize_origin(host)
        if root is None:
            state_base = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state")
            root = state_base / "bgw" / "history"
        else:
            state_base = root.parent
        self._state_base = state_base.resolve()
        # As for the recovery checkpoint: the application's own components stay unresolved, so a
        # symlink among them is refused instead of followed.
        directory = self._state_base / root.relative_to(state_base)
        name = hashlib.sha256(origin.encode()).hexdigest()[:24]
        self.log_path = directory / f"{name}.log"
        self.state_path = directory / f"{name}.state.json"
        self._now = now if now is not None else _utc_now
        self._warn_sink = warn if warn is not None else _stderr_warning
        self._warned = False
        self._flushed = False
        self._reached = False
        self._observed: tuple[datetime, str, datetime | None, int | None] | None = None
        self._restore: list[tuple[datetime, str, dict[str, object]]] = []
        # Positions in `_restore` already on disk (see write_restore_started): never written twice.
        self._written: set[int] = set()

    # -- what the run saw (memory only) --------------------------------------------------------

    def observe(self, sysinfo: ParsedPage | None) -> None:
        """The System Information page of this run's first read (None when the selection did not
        read it): the gateway answered, and this is its firmware and boot time."""
        try:
            self._reached = True
            if sysinfo is None:
                return
            firmware = _firmware_version(sysinfo)
            booted = boot_time(sysinfo)
            uptime = parse_uptime(_page_value(sysinfo, "timesincelastreboot"))
            self._observed = (
                self._now(),
                _token(firmware) if firmware else "",
                booted,
                int(uptime.total_seconds()) if uptime is not None else None,
            )
        except Exception as exc:  # noqa: BLE001 - history never affects the run
            self._warn(exc)

    def restore_event(self, name: str, **fields: object) -> None:
        """One step of a committed restore's life, stamped now and written by `flush`."""
        try:
            if name not in RESTORE_EVENTS:
                raise ValueError(f"unknown history event {name!r}")
            for key in fields:
                if not _FIELD_NAME.fullmatch(key):
                    raise ValueError(f"invalid history field name {key!r}")
            self._restore.append((self._now(), name, dict(fields)))
        except Exception as exc:  # noqa: BLE001 - history never affects the run
            self._warn(exc)

    # -- the one early write: a restore is about to change the gateway ------------------------------

    def write_restore_started(self) -> None:
        """Put the noted `restore-started` line on disk now, before the first write of a new recovery
        goes to the gateway, so a run killed mid-restore still leaves its start. Everything else waits
        for `flush`. Skipped when the previous unfinished run recorded the same start (a recovery that
        restarts and fails the same way on every run): `flush` then decides. Never raises; a line that
        could not be written stays pending and `flush` tries it again."""
        try:
            pending = [
                index for index, (_, name, _fields) in enumerate(self._restore)
                if name == "restore-started" and index not in self._written
            ]
            if not pending:
                return
            stored = self._read_state()
            repeat = (stored or {}).get("repeat") or []
            lines: list[str] = []
            for index in pending:
                when, name, fields = self._restore[index]
                if _event_text(name, fields) in repeat:
                    return
                lines.append(_line(when, name, fields))
            self._prepare_directory()
            _append(self.log_path, lines)
            self._written.update(pending)
        except Exception as exc:  # noqa: BLE001 - history never affects the run
            self._warn(exc)

    # -- everything else: once, when the run has ended ---------------------------------------------

    def flush(self) -> None:
        """Write this run's events and the changed last-seen values; nothing when nothing changed.
        Never raises; a second call does nothing."""
        if self._flushed:
            return
        self._flushed = True
        try:
            self._flush()
        except Exception as exc:  # noqa: BLE001 - history never affects the run
            self._warn(exc)

    def _flush(self) -> None:
        if not self._reached and not self._restore:
            return  # the gateway never answered: nothing is known, no file is opened
        stored = self._read_state()
        state: dict[str, Any] = dict(stored) if stored is not None else {"version": 1}
        lines: list[str] = []
        if self._observed is not None:
            when, firmware, booted, uptime = self._observed
            boot_text = booted.strftime(_BOOT_FORMAT) if booted is not None else None
            if "firmware" not in state:
                lines.append(_line(when, "history-started", {
                    "firmware": firmware or "unknown", "boot": boot_text or "unknown",
                }))
                state["firmware"], state["boot"] = firmware, boot_text
            else:
                if firmware and firmware != state["firmware"]:
                    if state["firmware"]:
                        lines.append(_line(when, "firmware-changed", {"old": state["firmware"], "new": firmware}))
                    state["firmware"] = firmware
                previous = _stored_boot(state)
                if booted is not None and previous is None:
                    state["boot"] = boot_text
                elif booted is not None and previous is not None and booted - previous > REBOOT_TOLERANCE:
                    lines.append(_line(when, "gateway-rebooted", {
                        "boot": boot_text, "previous": state["boot"], "uptime": uptime,
                    }))
                    state["boot"] = boot_text
        # A recovery that cannot progress ends every run the same way. Its record is written once:
        # a run whose restore events equal the previous unfinished run's adds nothing.
        texts = [_event_text(name, fields) for _, name, fields in self._restore]
        unfinished = any(name == "restore-not-converged" for _, name, _fields in self._restore)
        if not (unfinished and texts == state.get("repeat")):
            lines.extend(
                _line(when, name, fields)
                for index, (when, name, fields) in enumerate(self._restore) if index not in self._written
            )
            if unfinished:
                state["repeat"] = texts
            else:
                state.pop("repeat", None)
        changed = state != stored and not (stored is None and state == {"version": 1})
        if not lines and not changed:
            return
        self._prepare_directory()
        if lines:
            _append(self.log_path, lines)
        if changed:
            # After the log: a failed append leaves the old values, so the event is found again.
            _publish(self.state_path, state)

    def _read_state(self) -> dict[str, Any] | None:
        """The last-seen values; None when there are none yet. A corrupt file is reported and treated
        as none (the history starts again); one that cannot be read safely raises OSError."""
        try:
            descriptor = _open_own_file(
                self.state_path, os.O_RDONLY | getattr(os, "O_NOATIME", 0), "History state file"
            )
        except FileNotFoundError:
            return None
        try:
            content = os.read(descriptor, _STATE_BYTES + 1)
        finally:
            os.close(descriptor)
        try:
            state = _valid_state(json.loads(content.decode("utf-8"))) if len(content) <= _STATE_BYTES else None
        except ValueError:
            state = None
        if state is None:
            self._warn(f"state file {self.state_path} is corrupt; the history starts again", updated=True)
        return state

    def _prepare_directory(self) -> None:
        directory = self.log_path.parent
        filesystem.reject_filesystem_root(directory, description="History directory")
        filesystem.ensure_directory(self._state_base, description="History directory")
        filesystem.ensure_directory(directory, boundary=self._state_base, private=True, description="History directory")

    def _warn(self, problem: object, *, updated: bool = False) -> None:
        """At most one warning per run, and never an exception (stderr may be closed)."""
        if self._warned:
            return
        self._warned = True
        try:
            text = sanitize_terminal_text(str(problem), single_line=True)
            prefix = "warning: autorestore history: " if updated else "warning: autorestore history not updated: "
            self._warn_sink(f"{prefix}{text}")
        except Exception:  # noqa: BLE001 - a warning that cannot be printed is dropped
            pass


def open_history(host: str) -> AutorestoreHistory | None:
    """The history for `host`, or None (with one warning) when it cannot even be located."""
    try:
        return AutorestoreHistory(host)
    except Exception as exc:  # noqa: BLE001 - history never affects the run
        try:
            problem = sanitize_terminal_text(str(exc), single_line=True)
            _stderr_warning(f"warning: autorestore history not updated: {problem}")
        except Exception:  # noqa: BLE001
            pass
        return None
