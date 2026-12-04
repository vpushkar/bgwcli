"""autorestore reports to its event history (see history.py): the System Information page it already
fetched, and the restore lifecycle of committed runs. The history can never change a run's result."""

from __future__ import annotations

import re
import stat

import pytest
from save_helpers import ERROR, client_with, form, html
from test_autorestore import FakeRouter, Fetcher, full_pages, harness, make_dump, reset_pages
from test_autorestore_recovery_scope import FLOOD_OFF, _offline_forward_pages, _stuck_store

from bgwcli import autorestore, cli, recovery_state
from bgwcli.autorestore import RECOVERY_IDLE_RUN_LIMIT, AutorestoreOptions, run_autorestore
from bgwcli.dumpfile import write_dump_file
from bgwcli.errors import RouterConnectionError
from bgwcli.history import AutorestoreHistory
from bgwcli.recovery_state import RecoveryCheckpoint
from bgwcli.snapshot import Snapshot, SnapshotMeta


class FakeHistory:
    def __init__(self):
        self.observed: list[object] = []
        self.events: list[tuple[str, dict[str, object]]] = []
        self.early: list[list[str]] = []

    def observe(self, sysinfo):
        self.observed.append(sysinfo)

    def restore_event(self, name, **fields):
        self.events.append((name, fields))

    def write_restore_started(self):
        self.early.append(list(self.names))

    @property
    def names(self):
        return [name for name, _ in self.events]


class BrokenHistory:
    def observe(self, sysinfo):
        raise RuntimeError("history is broken")

    def restore_event(self, name, **fields):
        raise RuntimeError("history is broken")


def _resume(pages, store, history, *, commit=True):
    router = FakeRouter()
    result = run_autorestore(
        lambda: (router, False), make_dump(), AutorestoreOptions(commit=commit, max_passes=1),
        fetch_pages=Fetcher(pages), checkpoint=store, log=lambda _line: None, sleep=lambda _s: None, history=history,
    )
    return result, router


# ---------------------------------------------------------------------------------------------
# what the run reports


def test_a_routine_run_hands_over_the_sysinfo_page_it_already_fetched():
    history, pages = FakeHistory(), full_pages()
    fetcher = Fetcher(pages)
    result, _, _, _ = harness(fetcher, AutorestoreOptions(commit=True), history=history)
    assert result.status == "no-reset"
    assert history.observed == [pages["sysinfo"]] and history.events == []
    assert len(fetcher.calls) == 1, "no page is read for the history"


def test_a_selection_that_does_not_read_sysinfo_adds_no_request():
    history = FakeHistory()
    fetcher = Fetcher(full_pages())
    harness(fetcher, AutorestoreOptions(commit=True, pages=("services",)), history=history)
    assert fetcher.calls == [("services",)] and history.observed == [None]


def test_an_unreachable_gateway_reports_nothing():
    history = FakeHistory()
    down = Fetcher(RouterConnectionError("timed out"))
    result, _, _, _ = harness(down, AutorestoreOptions(commit=True), history=history)
    assert result.status == "router-unreachable" and history.observed == [] and history.events == []
    result, _, _, _ = harness(Fetcher({}), AutorestoreOptions(commit=True), history=history)
    assert result.status == "router-unreachable" and history.observed == [] and history.events == []


def test_a_dry_run_reports_no_restore_event():
    history = FakeHistory()
    result, _, _, _ = harness(Fetcher(reset_pages()), AutorestoreOptions(commit=False), history=history)
    assert result.status == "restore-needed" and history.events == [] and len(history.observed) == 1


def test_ordinary_drift_reports_no_restore_event():
    history, pages = FakeHistory(), full_pages()
    pages["dosprotect"] = FLOOD_OFF
    result, _, _, _ = harness(Fetcher(pages), AutorestoreOptions(commit=True), history=history)
    assert result.status == "no-reset" and history.events == []


def test_a_reset_that_converges_reports_its_start_and_the_pass():
    history = FakeHistory()
    fetcher = Fetcher(reset_pages(), reset_pages(), full_pages())
    result, _, _, _ = harness(fetcher, AutorestoreOptions(commit=True, max_passes=3, wait_seconds=7), history=history)
    assert result.status == "converged"
    assert history.names == ["restore-started", "restore-converged"]
    assert history.events[0][1] == {"services": "2/2", "forwards": "2/2", "reservations": "2/2", "forms": "1/2"}
    assert history.events[1][1] == {"pass": 2}


def test_a_committed_run_that_does_not_converge_reports_how_it_ended():
    history = FakeHistory()
    result, _, _, _ = harness(
        Fetcher(reset_pages()), AutorestoreOptions(commit=True, max_passes=2, wait_seconds=30), history=history
    )
    assert result.status == "not-converged"
    assert history.events[1:] == [("restore-not-converged", {"status": "not-converged", "passes": 2})]
    assert history.names[0] == "restore-started"


def test_a_resumed_recovery_reports_only_its_end(tmp_path):
    history = FakeHistory()
    result, _ = _resume(full_pages(), _stuck_store(tmp_path), history)
    assert result.status == "converged"
    assert history.events == [("restore-converged", {"pass": 0})]


def test_a_recovery_dropped_for_idle_runs_is_reported_after_the_run_end(tmp_path):
    store = _stuck_store(tmp_path)
    for _ in range(1, RECOVERY_IDLE_RUN_LIMIT):
        history = FakeHistory()
        _resume(_offline_forward_pages(), store, history)
        assert history.events == [("restore-not-converged", {"status": "not-converged", "passes": 1})]
    history = FakeHistory()
    result, _ = _resume(_offline_forward_pages(), store, history)
    assert "recovery dropped" in result.warnings[0]
    assert history.events == [
        ("restore-not-converged", {"status": "not-converged", "passes": 1}),
        ("restore-dropped", {"cause": "idle-runs", "runs": RECOVERY_IDLE_RUN_LIMIT}),
    ]


def test_a_recovery_dropped_for_age_is_reported_only_by_a_committed_run(tmp_path, monkeypatch):
    monkeypatch.setattr(recovery_state, "_now", lambda: 1_000_000.0)
    store = _stuck_store(tmp_path)
    monkeypatch.undo()
    pages = _offline_forward_pages()
    history = FakeHistory()
    _resume(pages, store, history, commit=False)
    assert history.events == [] and store.is_active()
    result, _ = _resume(pages, store, history)
    assert result.status == "no-reset" and not store.is_active()
    assert history.names == ["restore-dropped"]
    fields = history.events[0][1]
    assert fields["cause"] == "age" and re.fullmatch(r"\d+", str(fields["hours"]))


def test_restore_events_carry_counts_and_statuses_only(tmp_path):
    history = FakeHistory()
    harness(Fetcher(reset_pages()), AutorestoreOptions(commit=True, max_passes=1), history=history)
    _resume(_offline_forward_pages(), _stuck_store(tmp_path), history)
    assert history.events
    for _name, fields in history.events:
        for key, value in fields.items():
            assert re.fullmatch(r"[a-z]+", key) and re.fullmatch(r"[0-9a-z/-]+", str(value)), (key, value)


@pytest.mark.parametrize("pages", [full_pages, reset_pages], ids=["routine", "reset"])
@pytest.mark.parametrize("commit", [False, True])
def test_a_history_that_fails_on_every_call_changes_nothing(pages, commit):
    options = AutorestoreOptions(commit=commit, max_passes=2, wait_seconds=1)
    plain, plain_router, plain_sleeps, plain_logs = harness(Fetcher(pages()), options)
    broken, broken_router, broken_sleeps, broken_logs = harness(Fetcher(pages()), options, history=BrokenHistory())
    assert (broken.status, broken.reason, broken.exit_code, broken.passes) == (
        plain.status, plain.reason, plain.exit_code, plain.passes
    )
    assert broken_router.posts == plain_router.posts and broken_sleeps == plain_sleeps and broken_logs == plain_logs


# ---------------------------------------------------------------------------------------------
# the command


def _autorestore(tmp_env, monkeypatch, capsys, *extra, label="a"):
    """`bgwcli autorestore` against a gateway that rejects the dosprotect Save: not converged, exit 1."""
    monkeypatch.setenv("BGW_SESSION_CACHE_DIR", str(tmp_env / f"cache-{label}"))
    dump = Snapshot(SnapshotMeta("", "", "router.local"), forms={"dosprotect": {"setting": "new"}})
    path = tmp_env / "baseline.json"
    write_dump_file(path, dump)

    def handler(request, _number):
        if request.method == "POST":
            return html(ERROR + "<p>rejected</p>")
        return html(form("dosprotect", "old"))

    client, _wire = client_with(handler)
    monkeypatch.setattr(cli, "_client_factory", lambda *a, **k: client)
    monkeypatch.setattr(autorestore, "_sleep", lambda _: None)
    monkeypatch.setattr(recovery_state, "_now", lambda: 1_790_000_000.0)
    code = cli.main(["autorestore", str(path), "--include", "dosprotect", "--host", "router.local", *extra])
    captured = capsys.readouterr()
    return code, captured.out, captured.err


COMMIT = ("--commit", "--confirm", "RESTORE", "--max-passes", "1")


def _history_dir(tmp_env):
    return tmp_env / "state" / "bgw" / "history"


def test_a_committed_run_writes_its_restore_events_owner_only(tmp_env, monkeypatch, capsys, clock):
    code, _out, err = _autorestore(tmp_env, monkeypatch, capsys, *COMMIT)
    assert code == 1 and err == ""
    directory = _history_dir(tmp_env)
    assert stat.S_IMODE(directory.stat().st_mode) == 0o700
    files = sorted(directory.iterdir())
    assert [path.name.split(".", 1)[1] for path in files] == ["log", "state.json"]
    assert all(stat.S_IMODE(path.stat().st_mode) == 0o600 for path in files)
    written = files[0].read_text().splitlines()
    assert [line.split(" ", 2)[1:] for line in written] == [
        ["restore-started", "services=0/0 forwards=0/0 reservations=0/0 forms=1/1"],
        ["restore-not-converged", "status=not-converged passes=1"],
    ]
    assert all(re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", line.split(" ", 1)[0]) for line in written)


def test_a_dry_run_writes_no_history(tmp_env, monkeypatch, capsys, clock):
    code, _out, err = _autorestore(tmp_env, monkeypatch, capsys)
    assert code == 1 and err == ""
    assert not _history_dir(tmp_env).exists()


@pytest.mark.parametrize("json_mode", [False, True], ids=["text", "json"])
def test_output_and_exit_code_are_the_same_with_without_and_with_a_failing_history(
    tmp_env, monkeypatch, capsys, clock, json_mode
):
    extra = (*COMMIT, "--json") if json_mode else COMMIT
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_env / "state-healthy"))
    healthy = _autorestore(tmp_env, monkeypatch, capsys, *extra, label="healthy")

    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_env / "state-off"))
    with monkeypatch.context() as patch:
        patch.setattr(cli, "open_history", lambda _host: None)
        without = _autorestore(tmp_env, monkeypatch, capsys, *extra, label="off")
    assert not (tmp_env / "state-off" / "bgw" / "history").exists()

    blocked = tmp_env / "state-blocked" / "bgw"
    blocked.mkdir(parents=True)
    (blocked / "history").write_text("not a directory")
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_env / "state-blocked"))
    failing = _autorestore(tmp_env, monkeypatch, capsys, *extra, label="blocked")

    assert healthy[0] == without[0] == failing[0] == 1
    assert healthy[1] == without[1] == failing[1] and healthy[1]
    assert healthy[2] == without[2] == ""
    assert failing[2].count("\n") == 1 and failing[2].startswith("warning: autorestore history not updated: ")
    assert (blocked / "history").read_text() == "not a directory"


# ---------------------------------------------------------------------------------------------
# restore-started is on disk before the first change is sent



def _real_history(tmp_path, warnings=None):
    return AutorestoreHistory(
        "router.local", root=tmp_path / "state" / "bgw" / "history",
        warn=warnings.append if warnings is not None else None,
    )


def _events(tmp_path):
    logs = sorted((tmp_path / "state" / "bgw" / "history").glob("*.log"))
    return [line.split(" ", 2)[1] for line in logs[0].read_text().splitlines()] if logs else []


class _WatchingRouter(FakeRouter):
    """Records what the history log holds at the moment each POST arrives; can die on a POST."""

    def __init__(self, tmp_path, die_on=None):
        super().__init__()
        self.tmp_path, self.die_on, self.seen = tmp_path, die_on, []

    def post_cgi_page(self, page, fields):
        self.seen.append(_events(self.tmp_path))
        if self.die_on is not None and len(self.seen) >= self.die_on:
            raise SystemExit("killed")
        return super().post_cgi_page(page, fields)


def _watched_run(tmp_path, pages, history, *, commit=True, die_on=None, checkpoint=None):
    router = _WatchingRouter(tmp_path, die_on)
    result = run_autorestore(
        lambda: (router, False), make_dump(), AutorestoreOptions(commit=commit, max_passes=1),
        fetch_pages=Fetcher(*pages), checkpoint=checkpoint, log=lambda _line: None, sleep=lambda _s: None,
        history=history,
    )
    return result, router


def test_restore_started_is_on_disk_before_the_first_post_and_written_once(tmp_path):
    history = _real_history(tmp_path)
    result, router = _watched_run(tmp_path, [reset_pages(), full_pages()], history)
    assert result.status == "converged" and router.seen
    assert all(seen == ["restore-started"] for seen in router.seen), "only that line, and before every POST"
    history.flush()
    assert _events(tmp_path) == ["restore-started", "history-started", "restore-converged"]


def test_a_run_killed_after_its_first_post_leaves_restore_started(tmp_path):
    history = _real_history(tmp_path)
    with pytest.raises(SystemExit):
        _watched_run(tmp_path, [reset_pages()], history, die_on=1)
    assert _events(tmp_path) == ["restore-started"]  # never flushed: the process is gone


def test_the_early_line_is_written_with_the_recovery_intent(tmp_path):
    store = RecoveryCheckpoint("router.local", make_dump(), None, root=tmp_path / "recovery")
    history = _real_history(tmp_path)
    router = _WatchingRouter(tmp_path)
    intents = []
    real_post = router.post_cgi_page
    router.post_cgi_page = lambda page, fields: (intents.append(store.is_active()), real_post(page, fields))[1]
    run_autorestore(
        lambda: (router, False), make_dump(), AutorestoreOptions(commit=True, max_passes=1),
        fetch_pages=Fetcher(reset_pages(), full_pages()), checkpoint=store, log=lambda _line: None, history=history,
    )
    assert intents and all(intents) and all(seen == ["restore-started"] for seen in router.seen)


def test_a_resumed_recovery_writes_no_early_line(tmp_path):
    store = _stuck_store(tmp_path)
    history = _real_history(tmp_path)
    pages = reset_pages()
    result, router = _watched_run(tmp_path, [pages], history, checkpoint=store)
    assert result.detected and router.seen and all(seen == [] for seen in router.seen)
    history.flush()
    assert "restore-started" not in _events(tmp_path)


def test_a_dry_run_writes_no_early_line(tmp_path):
    history = _real_history(tmp_path)
    result, router = _watched_run(tmp_path, [reset_pages()], history, commit=False)
    assert result.status == "restore-needed" and router.seen == []
    assert _events(tmp_path) == []
    history.flush()
    assert _events(tmp_path) == ["history-started"]


def test_a_failing_early_write_changes_nothing_and_is_retried_at_the_end(tmp_path, monkeypatch):
    from bgwcli import history as history_module

    plain, plain_router = _watched_run(tmp_path / "plain", [reset_pages(), full_pages()], None)
    real_append, calls = history_module._append, []

    def failing_once(path, lines):
        calls.append(lines)
        if len(calls) == 1:
            raise OSError(28, "No space left on device")
        real_append(path, lines)

    monkeypatch.setattr(history_module, "_append", failing_once)
    warnings: list[str] = []
    history = _real_history(tmp_path, warnings)
    result, router = _watched_run(tmp_path, [reset_pages(), full_pages()], history)
    assert (result.status, result.reason, result.passes) == (plain.status, plain.reason, plain.passes)
    assert router.posts == plain_router.posts and all(seen == [] for seen in router.seen)
    history.flush()
    assert len(warnings) == 1 and "No space left" in warnings[0]
    assert _events(tmp_path) == ["history-started", "restore-started", "restore-converged"]


def test_a_recovery_that_restarts_and_fails_the_same_way_every_run_writes_its_start_once(tmp_path):
    for _ in range(3):
        history = _real_history(tmp_path)
        result, router = _watched_run(tmp_path, [reset_pages()], history)
        assert result.status == "not-converged" and router.posts
        history.flush()
    assert _events(tmp_path) == ["restore-started", "history-started", "restore-not-converged"]
    # A different end is a new record; its start was already on disk from the first of these runs.
    history = _real_history(tmp_path)
    _watched_run(tmp_path, [reset_pages(), full_pages()], history)
    history.flush()
    assert _events(tmp_path)[3:] == ["restore-started", "restore-converged"]


def test_the_command_writes_restore_started_before_its_first_post(tmp_env, monkeypatch, capsys, clock):
    seen = []
    real_client_with = client_with

    def watching(handler):
        def watched(request, number):
            if request.method == "POST":
                seen.append(_events(tmp_env))
            return handler(request, number)

        return real_client_with(watched)

    monkeypatch.setattr("test_autorestore_history.client_with", watching)
    code, _out, err = _autorestore(tmp_env, monkeypatch, capsys, *COMMIT)
    assert code == 1 and err == "" and seen == [["restore-started"]]
    assert _events(tmp_env) == ["restore-started", "restore-not-converged"]
