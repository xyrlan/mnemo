"""#841: a slow PreToolUse run records where its time went.

PreToolUse held 14 tool calls for 30 s or more in 60 days while its completed
runs top out at 9.3 s, and nothing it logs said whether the time went before
its own code ran (a starved interpreter start-up) or inside a stage (a
contended read). These tests pin the row a slow run leaves in
``<vault>/.mnemo/pre-tool-use-slow.jsonl``: written by the run itself once it
is past ``SLOW_MS``, by a watchdog while a stage is still running (so a run
Claude Code goes on to kill has already said where it was), and never by a
run that is not slow.

Time is a fake clock wherever the outcome depends on it: the hook's stages
read ``hook_stages._now``, and a stub advances it. The one real-thread test
waits on the row, not on a duration.
"""
from __future__ import annotations

import io
import json
import sys
import time
from pathlib import Path

import pytest

from mnemo.core import hook_stages
from mnemo.core.rule_activation import build_index, write_index


def _cfg(vault: Path) -> dict:
    return {"vaultRoot": str(vault), "enforcement": {"enabled": True},
            "enrichment": {"enabled": True}}


def _log(vault: Path) -> Path:
    return vault / hook_stages.SLOW_LOG


def _rows(vault: Path) -> list:
    path = _log(vault)
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


class _Clock:
    """``hook_stages._now``: stands still until a stage moves it."""

    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


@pytest.fixture
def clock(monkeypatch) -> _Clock:
    c = _Clock()
    monkeypatch.setattr(hook_stages, "_now", c)
    monkeypatch.setattr(hook_stages, "_wall", lambda: 1_800_000_000.0)
    # 250 ms from process creation to main(): what a row reports as start-up.
    monkeypatch.setattr(hook_stages, "process_started", lambda: 1_800_000_000.0 - 0.25)
    return c


def _project(vault: Path) -> Path:
    d = vault / "bots" / "mnemo"
    (d / ".git").mkdir(parents=True)
    write_index(vault, build_index(vault))
    return d


def _payload(cwd: Path, **extra) -> dict:
    payload = {"session_id": "sess-1", "tool_use_id": "toolu_A", "tool_name": "Bash",
               "tool_input": {"command": "ls"}, "cwd": str(cwd),
               "hook_event_name": "PreToolUse"}
    payload.update(extra)
    return payload


def _main(monkeypatch, payload: dict, load_config) -> tuple:
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))
    monkeypatch.setattr("mnemo.core.config.load_config", load_config)
    buf = io.StringIO()
    monkeypatch.setattr("sys.stdout", buf)
    from mnemo.hooks.pre_tool_use import main

    return main(), buf.getvalue()


def test_a_slow_stage_is_named_in_the_row(tmp_vault, monkeypatch, clock):
    cwd = _project(tmp_vault)

    def slow_config():
        clock.t += 6.0  # the config read takes 6 s
        return _cfg(tmp_vault)

    rc, out = _main(monkeypatch, _payload(cwd), slow_config)

    assert rc == 0 and out == ""
    (row,) = _rows(tmp_vault)
    assert row["kind"] == "done"
    assert (row["session_id"], row["tool_use_id"], row["tool"]) == ("sess-1", "toolu_A", "Bash")
    assert row["stages"]["config"] == 6000.0
    assert sum(ms for name, ms in row["stages"].items() if name != "config") == 0.0
    assert row["main_ms"] == 6000.0
    assert row["startup_ms"] == 250.0


def test_a_fast_run_writes_nothing(tmp_vault, monkeypatch, clock):
    cwd = _project(tmp_vault)

    rc, out = _main(monkeypatch, _payload(cwd), lambda: _cfg(tmp_vault))

    assert rc == 0
    assert not _log(tmp_vault).exists()


def test_the_watchdog_names_the_stage_still_running(tmp_vault, monkeypatch, clock):
    """What the watchdog thread does at ``SLOW_MS``, called while the run is
    inside the index load: the row says so before the run ever ends."""
    cwd = _project(tmp_vault)
    from mnemo.core import rule_activation as ra
    from mnemo.hooks import pre_tool_use

    real_load = ra.load_index
    seen = {}

    def stuck_index(vault):
        clock.t += 5.5
        pre_tool_use._clock.report("watchdog")
        seen["rows"] = _rows(tmp_vault)
        clock.t += 20.0
        return real_load(vault)

    monkeypatch.setattr(ra, "load_index", stuck_index)
    rc, _ = _main(monkeypatch, _payload(cwd), lambda: _cfg(tmp_vault))

    assert rc == 0
    (early,) = seen["rows"]
    assert early["kind"] == "watchdog"
    assert early["stage"] == "index" and early["stage_ms"] == 5500.0
    assert early["tool_use_id"] == "toolu_A" and early["startup_ms"] == 250.0
    # The run did finish, so it says how long the index took in the end.
    watchdog, done = _rows(tmp_vault)
    assert watchdog == early
    assert done["kind"] == "done" and done["stages"]["index"] == 25500.0


def test_the_watchdog_finds_the_vault_before_the_run_has(tmp_vault, monkeypatch, clock):
    """Stuck reading its payload, the run has not loaded the config yet; the
    watchdog loads it itself to know where to write."""
    cfg_path = tmp_vault / "mnemo.config.json"
    cfg_path.write_text(json.dumps(_cfg(tmp_vault)), encoding="utf-8")
    monkeypatch.setenv("MNEMO_CONFIG_PATH", str(cfg_path))

    stages = hook_stages.Stages(arm=False)
    clock.t += 7.0
    stages.report("watchdog")
    stages.finish()

    rows = _rows(tmp_vault)
    assert [r["kind"] for r in rows] == ["watchdog", "done"]
    assert rows[0]["stage"] == "payload" and rows[0]["stage_ms"] == 7000.0


def test_a_finished_run_wakes_its_watchdog_without_a_row(tmp_vault, clock):
    stages = hook_stages.Stages(arm=False)
    stages.vault = tmp_vault
    stages.finish()

    stages._watch()  # returns at once: the run has released it

    assert not _log(tmp_vault).exists()


def test_the_real_watchdog_thread_writes_while_the_run_is_stuck(tmp_vault):
    import threading

    stages = hook_stages.Stages(slow_ms=1, arm=False)
    stages.vault = tmp_vault
    stages.enter("index")
    stages.arm()
    try:
        # The suite stubs time.sleep out; an Event waits for real.
        pause = threading.Event()
        deadline = time.monotonic() + 30
        while not _rows(tmp_vault) and time.monotonic() < deadline:
            pause.wait(0.01)
        (row,) = _rows(tmp_vault)
        assert row["kind"] == "watchdog" and row["stage"] == "index"
    finally:
        stages.finish()


def test_a_row_that_cannot_be_written_never_reaches_the_tool_call(tmp_vault, monkeypatch, clock):
    cwd = _project(tmp_vault)
    blocker = tmp_vault / ".mnemo" / "pre-tool-use-slow.jsonl"
    blocker.mkdir(parents=True)  # a directory where the log should be

    def slow_config():
        clock.t += 6.0
        return _cfg(tmp_vault)

    rc, out = _main(monkeypatch, _payload(cwd), slow_config)
    assert rc == 0 and out == ""


def test_no_watchdog_thread_still_runs_the_hook(tmp_vault, monkeypatch, clock):
    """Starting a thread can fail on a starved machine, the very case this
    log is for; the hook goes on without its watchdog."""
    cwd = _project(tmp_vault)

    def no_thread(*_a, **_k):
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr(hook_stages, "_start_thread", no_thread)
    rc, out = _main(monkeypatch, _payload(cwd, tool_input={"command": "ls"}),
                    lambda: _cfg(tmp_vault))
    assert rc == 0 and out == ""


def test_this_process_knows_when_it_started():
    started = hook_stages.process_started()
    if sys.platform == "darwin":
        assert started is None
        return
    assert started is not None
    assert 0 <= time.time() - started < 7 * 86400
