"""The watchdog's event history: one line per event (firmware change, gateway reboot, restore
lifecycle), a small last-seen state file beside it, no disk write on a routine run, and no failure
that can reach the caller."""

from __future__ import annotations

import json
import os
import stat
from datetime import datetime, timedelta, timezone

import pytest
from page_builders import page

from bgwcli import history
from bgwcli.history import AutorestoreHistory, boot_time, open_history, parse_uptime

NOW = datetime(2026, 12, 4, 18, 43, 32, tzinfo=timezone.utc)
STAMP = "2026-12-04T18:43:32Z"


def sysinfo(version="6.40.4", current="2026-12-04T10:43:32", uptime="01:08:25:12", **extra):
    values = {"Model Number": "BGW320-505", "Serial Number": "SERIAL-SECRET-1", "Software Version": version}
    if uptime is not None:
        values["Time Since Last Reboot"] = uptime
    if current is not None:
        values["Current Date/Time"] = current
    values.update(extra)
    return page("sysinfo", title="System Information", values=values)


@pytest.fixture
def root(tmp_path):
    return tmp_path / "state" / "bgw" / "history"


def run(root, sysinfo_page=None, events=(), *, warnings=None, now=NOW, observe=True):
    """One watchdog run: observe the gateway, note restore events, flush once at the end."""
    recorder = AutorestoreHistory(
        "router.local", root=root, now=lambda: now, warn=(warnings.append if warnings is not None else _fail_warn)
    )
    if observe:
        recorder.observe(sysinfo_page)
    for name, fields in events:
        recorder.restore_event(name, **fields)
    recorder.flush()
    return recorder


def _fail_warn(message):
    raise AssertionError(f"unexpected history warning: {message}")


def lines(root):
    logs = sorted(root.glob("*.log"))
    return logs[0].read_text().splitlines() if logs else []


def state(root):
    return json.loads(next(iter(root.glob("*.state.json"))).read_text())


def tree(root):
    """Every entry under the state base with what a write would change."""
    base = root.parent.parent
    found = {}
    for path in sorted([base, *base.rglob("*")]):
        info = path.lstat()
        found[str(path)] = (info.st_ino, info.st_mtime_ns, info.st_size, stat.S_IMODE(info.st_mode))
    return found


# ---------------------------------------------------------------------------------------------
# parsing the gateway's own clock and uptime


def test_uptime_is_days_hours_minutes_seconds():
    assert parse_uptime("01:08:25:12") == timedelta(days=1, hours=8, minutes=25, seconds=12)
    assert parse_uptime(" 1:02:03:04 ") == timedelta(days=1, hours=2, minutes=3, seconds=4)
    assert parse_uptime("120:00:00:00") == timedelta(days=120)


@pytest.mark.parametrize("text", ["", "08:25:12", "1 day", "a:b:c:d", "01:08:25:12:00", "-1:00:00:00", "1:24:00:00",
                                  "1:00:60:00", None])
def test_an_uptime_in_any_other_shape_is_not_parsed(text):
    assert parse_uptime(text) is None


def test_boot_time_is_the_gateway_clock_minus_its_uptime():
    assert boot_time(sysinfo()) == datetime(2026, 12, 3, 2, 18, 20)


@pytest.mark.parametrize("fields", [
    {"uptime": None}, {"current": None}, {"uptime": "soon"}, {"current": "Dec 4 2026"}, {"current": ""},
])
def test_boot_time_is_unknown_when_either_value_is_missing_or_unreadable(fields):
    assert boot_time(sysinfo(**fields)) is None
    assert boot_time(None) is None


def test_a_zoned_gateway_clock_is_read_as_the_local_time_it_shows():
    assert boot_time(sysinfo(current="2026-12-04T10:43:32-08:00")) == datetime(2026, 12, 3, 2, 18, 20)


# ---------------------------------------------------------------------------------------------
# events


def test_the_first_run_records_history_started_and_nothing_else(root):
    run(root, sysinfo(), events=())
    assert lines(root) == [f"{STAMP} history-started firmware=6.40.4 boot=2026-12-03T02:18:20"]
    assert state(root) == {"version": 1, "firmware": "6.40.4", "boot": "2026-12-03T02:18:20"}


def test_files_are_owner_only_and_named_by_router_hash(root):
    recorder = run(root, sysinfo())
    assert recorder.log_path.parent == root and recorder.state_path.parent == root
    assert recorder.log_path.name.endswith(".log") and recorder.state_path.name.endswith(".state.json")
    assert recorder.log_path.name.split(".")[0] == recorder.state_path.name.split(".")[0]
    assert len(recorder.log_path.name.split(".")[0]) == 24 and "router" not in recorder.log_path.name
    assert stat.S_IMODE(root.stat().st_mode) == 0o700
    assert stat.S_IMODE(recorder.log_path.stat().st_mode) == 0o600
    assert stat.S_IMODE(recorder.state_path.stat().st_mode) == 0o600
    assert sorted(p.name for p in root.iterdir()) == sorted([recorder.log_path.name, recorder.state_path.name])


def test_the_default_location_is_the_state_base(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg"))
    recorder = AutorestoreHistory("router.local")
    assert recorder.log_path.parent == (tmp_path / "xdg").resolve() / "bgw" / "history"
    monkeypatch.delenv("XDG_STATE_HOME")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    recorder = AutorestoreHistory("router.local")
    assert recorder.log_path.parent == (tmp_path / "home").resolve() / ".local" / "state" / "bgw" / "history"
    assert not (tmp_path / "xdg").exists() and not (tmp_path / "home").exists(), "constructors create nothing"


def test_a_routine_run_does_not_touch_the_disk(root, monkeypatch):
    run(root, sysinfo())
    before = tree(root)
    writes = []
    real_open = os.open

    def spy_open(path, flags, *args, **kwargs):
        if flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_TRUNC):
            writes.append(str(path))
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", spy_open)
    for name in ("replace", "mkdir", "unlink", "fsync", "chmod", "fchmod", "utime", "rename"):
        monkeypatch.setattr(os, name, lambda *a, _name=name, **k: writes.append(_name))
    # 15 minutes later: the same firmware, the same boot time within jitter.
    later = NOW + timedelta(minutes=15)
    run(root, sysinfo(current="2026-12-04T10:58:31", uptime="01:08:40:12"), now=later)
    run(root, sysinfo(current="2026-12-04T11:13:36", uptime="01:08:55:12"), now=later)
    monkeypatch.undo()
    assert writes == []
    assert tree(root) == before


def test_firmware_change_is_recorded_exactly_once(root):
    run(root, sysinfo(version="6.34.7"))
    later = NOW + timedelta(hours=1)
    stamp = "2026-12-04T19:43:32Z"
    for _ in range(3):
        run(root, sysinfo(version="6.40.4", current="2026-12-04T11:43:32", uptime="01:09:25:12"), now=later)
    assert lines(root)[1:] == [f"{stamp} firmware-changed old=6.34.7 new=6.40.4"]
    assert state(root)["firmware"] == "6.40.4"


def test_a_reboot_is_recorded_when_the_boot_time_moves_later(root):
    run(root, sysinfo())
    later = NOW + timedelta(hours=2)
    for _ in range(2):
        run(root, sysinfo(current="2026-12-04T12:43:32", uptime="00:00:10:00"), now=later)
    assert lines(root)[1:] == [
        "2026-12-04T20:43:32Z gateway-rebooted boot=2026-12-04T12:33:32 previous=2026-12-03T02:18:20 uptime=600"
    ]
    assert state(root)["boot"] == "2026-12-04T12:33:32"


def test_a_firmware_update_that_reboots_records_both(root):
    run(root, sysinfo(version="6.34.7"))
    updated = sysinfo(version="6.40.4", current="2026-12-04T12:43:32", uptime="00:00:10:00")
    run(root, updated, now=NOW + timedelta(hours=2))
    assert [line.split()[1] for line in lines(root)] == ["history-started", "firmware-changed", "gateway-rebooted"]


@pytest.mark.parametrize(("current", "uptime"), [
    ("2026-12-04T10:58:32", "01:08:36:00"),  # boot 4 min 12 s later: jitter
    ("2026-12-04T10:58:32", "01:08:44:00"),  # boot 3 min 48 s earlier
    ("2026-12-04T09:58:32", "01:08:40:12"),  # the gateway clock stepped back an hour
])
def test_jitter_and_a_boot_time_that_moves_earlier_are_not_reboots(root, current, uptime):
    run(root, sysinfo())
    before = tree(root)
    run(root, sysinfo(current=current, uptime=uptime), now=NOW + timedelta(minutes=15))
    assert len(lines(root)) == 1 and tree(root) == before


@pytest.mark.parametrize("fields", [{"uptime": "n/a"}, {"uptime": None}, {"current": None}])
def test_an_unreadable_uptime_skips_the_reboot_check_silently(root, fields):
    run(root, sysinfo())
    before = tree(root)
    run(root, sysinfo(**fields), now=NOW + timedelta(hours=5))
    assert tree(root) == before


def test_a_boot_time_unknown_on_the_first_run_is_filled_in_later_without_an_event(root):
    run(root, sysinfo(uptime=None))
    assert lines(root) == [f"{STAMP} history-started firmware=6.40.4 boot=unknown"]
    run(root, sysinfo(), now=NOW + timedelta(minutes=15))
    assert len(lines(root)) == 1 and state(root)["boot"] == "2026-12-03T02:18:20"


def test_an_unknown_firmware_is_never_a_change(root):
    run(root, sysinfo())
    before = tree(root)
    run(root, sysinfo(version=""), now=NOW + timedelta(minutes=15))
    assert tree(root) == before


def test_a_run_that_never_reached_the_gateway_opens_no_file(root, monkeypatch):
    monkeypatch.setattr(os, "open", lambda *a, **k: pytest.fail("no file may be opened"))
    run(root, None, observe=False)
    monkeypatch.undo()
    assert not root.exists()


def test_a_run_without_the_sysinfo_page_and_without_events_writes_nothing(root):
    run(root, None)  # an --include selection that does not read System Information
    assert not root.exists()
    run(root, sysinfo())
    before = tree(root)
    run(root, None)
    assert tree(root) == before


def test_restore_events_are_appended_in_order_after_the_gateway_events(root):
    run(root, sysinfo())
    events = [
        ("restore-started", {"services": "2/2", "forwards": "2/2", "reservations": "2/2", "forms": "1/2"}),
        ("restore-converged", {"pass": 2}),
    ]
    run(root, sysinfo(current="2026-12-04T12:43:32", uptime="00:00:10:00"), events, now=NOW + timedelta(hours=2))
    assert lines(root)[1:] == [
        "2026-12-04T20:43:32Z gateway-rebooted boot=2026-12-04T12:33:32 previous=2026-12-03T02:18:20 uptime=600",
        "2026-12-04T20:43:32Z restore-started services=2/2 forwards=2/2 reservations=2/2 forms=1/2",
        "2026-12-04T20:43:32Z restore-converged pass=2",
    ]


def test_each_event_carries_the_time_it_happened(root):
    clock = [NOW]
    recorder = AutorestoreHistory("router.local", root=root, now=lambda: clock[0], warn=_fail_warn)
    recorder.observe(sysinfo())
    clock[0] = NOW + timedelta(seconds=5)
    recorder.restore_event("restore-started", services="2/2")
    clock[0] = NOW + timedelta(minutes=4)
    recorder.restore_event("restore-converged", **{"pass": 1})
    clock[0] = NOW + timedelta(minutes=5)
    recorder.flush()
    recorder.flush()  # a second flush writes nothing more
    assert [line.split()[0] for line in lines(root)] == [STAMP, "2026-12-04T18:43:37Z", "2026-12-04T18:47:32Z"]


def test_nothing_is_written_before_flush(root):
    recorder = AutorestoreHistory("router.local", root=root, now=lambda: NOW, warn=_fail_warn)
    recorder.observe(sysinfo())
    recorder.restore_event("restore-started", services="2/2")
    assert not root.exists()


def test_restore_events_without_a_sysinfo_page_are_still_recorded(root):
    run(root, None, [("restore-started", {"forms": "1/1"}), ("restore-converged", {"pass": 1})], observe=False)
    assert [line.split()[1] for line in lines(root)] == ["restore-started", "restore-converged"]
    # The first run that does read the System Information page still opens the history properly.
    run(root, sysinfo(), now=NOW + timedelta(minutes=15))
    assert lines(root)[2] == "2026-12-04T18:58:32Z history-started firmware=6.40.4 boot=2026-12-03T02:18:20"


def test_a_repeating_unfinished_restore_is_written_once(root):
    """A recovery that cannot progress ends every 15-minute run the same way: one record, not 96 a day."""
    run(root, sysinfo())
    stuck = [
        ("restore-started", {"services": "2/2"}),
        ("restore-not-converged", {"status": "not-converged", "passes": 3}),
    ]
    run(root, sysinfo(), stuck)
    before = tree(root)
    for _ in range(3):
        run(root, sysinfo(), stuck)
    assert tree(root) == before and len(lines(root)) == 3
    # A different outcome is a new record ...
    failed = [("restore-started", {"services": "2/2"}), ("restore-not-converged", {"status": "error", "passes": 1})]
    run(root, sysinfo(), failed)
    assert len(lines(root)) == 5
    # ... and once a run finds nothing to restore, the same outcome later is a new episode.
    run(root, sysinfo())
    run(root, sysinfo(), stuck)
    assert len(lines(root)) == 7


def test_a_repeat_is_not_forgotten_by_a_run_that_never_reached_the_gateway(root):
    run(root, sysinfo())
    stuck = [("restore-not-converged", {"status": "error", "passes": 0})]
    run(root, sysinfo(), stuck)
    before = tree(root)
    run(root, None, observe=False)  # router unreachable
    run(root, sysinfo(), stuck)
    assert tree(root) == before


def test_converged_restores_are_always_recorded(root):
    run(root, sysinfo())
    done = [("restore-started", {"services": "2/2"}), ("restore-converged", {"pass": 1})]
    run(root, sysinfo(), done)
    run(root, sysinfo(), done)
    assert len(lines(root)) == 5


# ---------------------------------------------------------------------------------------------
# nothing the gateway says can break the format or leak into it


def test_only_the_firmware_version_and_times_are_taken_from_the_page(root):
    run(root, sysinfo(**{"MAC Address": "aa:bb:cc:dd:ee:ff", "Device Name": "kitchen-laptop"}))
    written = "".join(path.read_text() for path in root.iterdir())
    for secret in ("SERIAL-SECRET-1", "aa:bb:cc:dd:ee:ff", "kitchen-laptop", "BGW320-505", "router.local"):
        assert secret not in written


def test_field_values_are_single_tokens(root):
    run(root, sysinfo(version="6.40.4 beta\nfirmware-changed old=1 new=2"))
    assert len(lines(root)) == 1
    assert lines(root)[0].split()[2] == "firmware=6.40.4_beta_firmware-changed_old_1_new_2"
    odd = sysinfo(version="6.40.4 beta\nfirmware-changed old=1 new=2")
    run(root, odd, [("restore-started", {"services": "x y\nz"})])
    assert lines(root)[1].endswith(" restore-started services=x_y_z")


def test_event_names_outside_the_fixed_set_are_refused(root):
    warnings: list[str] = []
    run(root, sysinfo(), [("made up\nevent", {})], warnings=warnings)
    assert [line.split()[1] for line in lines(root)] == ["history-started"]
    assert len(warnings) == 1


# ---------------------------------------------------------------------------------------------
# failures never reach the caller


def test_a_corrupt_state_file_warns_once_and_history_starts_again(root):
    recorder = run(root, sysinfo())
    recorder.state_path.write_text("{not json")
    warnings: list[str] = []
    run(root, sysinfo(), warnings=warnings, now=NOW + timedelta(minutes=15))
    assert len(warnings) == 1 and "state" in warnings[0]
    assert [line.split()[1] for line in lines(root)] == ["history-started", "history-started"]
    assert state(root)["firmware"] == "6.40.4"
    run(root, sysinfo(), now=NOW + timedelta(minutes=30))  # healed: no further warning


@pytest.mark.parametrize("content", ["[]", '{"version": 2, "firmware": "1"}', '{"version": 1, "firmware": 7}'])
def test_a_state_file_in_another_shape_is_corrupt(root, content):
    recorder = run(root, sysinfo())
    recorder.state_path.write_text(content)
    warnings: list[str] = []
    run(root, sysinfo(), warnings=warnings)
    assert len(warnings) == 1 and state(root) == {"version": 1, "firmware": "6.40.4", "boot": "2026-12-03T02:18:20"}


def test_a_symlinked_history_directory_is_refused_and_its_target_untouched(root, tmp_path):
    target = tmp_path / "elsewhere"
    target.mkdir()
    root.parent.mkdir(parents=True)
    root.symlink_to(target, target_is_directory=True)
    warnings: list[str] = []
    run(root, sysinfo(), warnings=warnings)
    assert len(warnings) == 1 and list(target.iterdir()) == []


def test_a_symlinked_log_or_state_file_is_refused(root, tmp_path):
    recorder = run(root, sysinfo(version="6.34.7"))
    victim = tmp_path / "victim.txt"
    victim.write_text("keep")
    recorder.log_path.unlink()
    recorder.log_path.symlink_to(victim)
    warnings: list[str] = []
    run(root, sysinfo(), warnings=warnings)
    assert victim.read_text() == "keep" and len(warnings) == 1
    assert state(root)["firmware"] == "6.34.7", "the state is not advanced past an event that was not written"

    recorder.log_path.unlink()
    recorder.state_path.unlink()
    recorder.state_path.symlink_to(victim)
    warnings.clear()
    run(root, sysinfo(), warnings=warnings)
    assert victim.read_text() == "keep" and len(warnings) == 1 and not recorder.log_path.exists()


def test_a_fifo_in_place_of_a_file_never_blocks(root):
    recorder = run(root, sysinfo())
    recorder.state_path.unlink()
    os.mkfifo(recorder.state_path)
    warnings: list[str] = []
    run(root, sysinfo(), warnings=warnings)
    assert len(warnings) == 1
    recorder.state_path.unlink()
    recorder.log_path.unlink()
    os.mkfifo(recorder.log_path)
    warnings.clear()
    run(root, sysinfo(), warnings=warnings)
    assert len(warnings) == 1


def test_a_log_that_cannot_be_written_warns_once_and_raises_nothing(root):
    recorder = run(root, sysinfo(version="6.34.7"))
    recorder.log_path.unlink()
    recorder.log_path.mkdir()
    warnings: list[str] = []
    recorder = AutorestoreHistory("router.local", root=root, now=lambda: NOW, warn=warnings.append)
    recorder.observe(sysinfo())
    recorder.restore_event("restore-started", services="2/2")
    recorder.flush()
    assert len(warnings) == 1 and warnings[0].startswith("warning: autorestore history")
    assert "\n" not in warnings[0]


def test_any_unexpected_failure_is_one_warning(root, monkeypatch):
    def full_disk(*_args, **_kwargs):
        raise OSError(28, "No space left on device")

    warnings: list[str] = []
    monkeypatch.setattr(history, "_append", full_disk)
    run(root, sysinfo(), warnings=warnings)
    assert len(warnings) == 1 and "No space left" in warnings[0]

    warnings.clear()
    monkeypatch.setattr(history, "boot_time", lambda _page: 1 / 0)
    run(root, sysinfo(), warnings=warnings)
    assert len(warnings) == 1


def test_a_warning_that_cannot_be_printed_is_dropped(root):
    def closed_stderr(_message):
        raise BrokenPipeError(32, "Broken pipe")

    recorder = AutorestoreHistory("router.local", root=root, now=lambda: NOW, warn=closed_stderr)
    recorder.observe(sysinfo())
    recorder.restore_event("no such event")
    recorder.flush()


def test_open_history_never_raises(monkeypatch, capsys):
    assert open_history("router.local") is not None
    monkeypatch.setattr(history, "AutorestoreHistory", lambda *_a, **_k: 1 / 0)
    assert open_history("router.local") is None
    assert capsys.readouterr().err.startswith("warning: autorestore history")


# ---------------------------------------------------------------------------------------------
# the early write of restore-started


def test_the_early_write_without_a_noted_start_opens_no_file(root, monkeypatch):
    recorder = AutorestoreHistory("router.local", root=root, now=lambda: NOW, warn=_fail_warn)
    recorder.observe(sysinfo())
    recorder.restore_event("restore-converged", **{"pass": 0})
    monkeypatch.setattr(os, "open", lambda *a, **k: pytest.fail("no file may be opened"))
    recorder.write_restore_started()
    monkeypatch.undo()
    assert not root.exists()


def test_the_early_write_puts_only_the_start_on_disk_and_flush_adds_the_rest_once(root):
    recorder = AutorestoreHistory("router.local", root=root, now=lambda: NOW, warn=_fail_warn)
    recorder.observe(sysinfo())
    recorder.restore_event("restore-started", services="2/2")
    recorder.write_restore_started()
    recorder.write_restore_started()
    assert lines(root) == [f"{STAMP} restore-started services=2/2"]
    assert not recorder.state_path.exists(), "the last-seen values wait for the end of the run"
    assert stat.S_IMODE(recorder.log_path.stat().st_mode) == 0o600 and stat.S_IMODE(root.stat().st_mode) == 0o700
    recorder.restore_event("restore-converged", **{"pass": 1})
    recorder.flush()
    assert [line.split()[1] for line in lines(root)] == ["restore-started", "history-started", "restore-converged"]


def test_a_failed_early_write_warns_once_and_never_raises(root):
    root.parent.mkdir(parents=True)
    root.write_text("not a directory")
    warnings: list[str] = []
    recorder = AutorestoreHistory("router.local", root=root, now=lambda: NOW, warn=warnings.append)
    recorder.restore_event("restore-started", services="2/2")
    recorder.write_restore_started()
    recorder.flush()
    assert len(warnings) == 1 and warnings[0].startswith("warning: autorestore history not updated: ")
    assert root.read_text() == "not a directory"
