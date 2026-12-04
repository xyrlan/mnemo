"""``tools/measure_hook_durations.py`` over synthetic logs and transcripts (#593).

The judge count is the number #593 was filed on (7 ``ok`` rows over the
2,500 ms wall), and the per-hook p99s are what the timeouts in ``hooks.json``
were chosen from, so the arithmetic behind both is pinned here. Everything is
built in ``tmp_path``: a vault with a reflex log and its rotation, and a
projects tree holding one transcript per case.
"""
from __future__ import annotations

import importlib.util
import json
import os
import sys
from pathlib import Path

_TOOL = Path(__file__).resolve().parents[2] / "tools" / "measure_hook_durations.py"
_spec = importlib.util.spec_from_file_location("measure_hook_durations", _TOOL)
mhd = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(mhd)


def _judge_row(ms, status="ok", ts="2026-10-01T00:00:00Z"):
    return {"ts": ts, "judge": {"status": status, "asked": 3, "injected": 0, "ms": ms,
                                "scores": []}}


def _write_jsonl(path: Path, rows) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")


def _attachment(command, ms, *, kind="hook_success", event="SessionStart",
                timed_out=None, timeout_ms=None, ts="2026-10-01T00:00:00.000Z"):
    att = {"type": kind, "hookEvent": event, "command": command, "durationMs": ms}
    if timed_out is not None:
        att["timedOut"] = timed_out
        att["timeoutMs"] = timeout_ms
    return {"type": "attachment", "timestamp": ts, "attachment": att}


# --- the judge count ----------------------------------------------------------

def test_only_ok_rows_over_the_wall_are_counted():
    rows = [_judge_row(ms) for ms in (400, 2500, 2501, 3517)]
    rows += [_judge_row(2600, status="timeout"), {"ts": "x", "no": "judge"}]
    report = mhd.judge_rows(rows, wall_ms=2500)
    # 2500 is at the wall, not over it; the timeout row is not an ``ok`` row.
    assert report["over_wall"] == 2
    assert report["over_wall_ms"] == [2501.0, 3517.0]
    assert report["ok"]["n"] == 4 and report["ok"]["max"] == 3517.0
    assert report["by_status"] == {"ok": 4, "timeout": 1}


def test_the_judge_count_reads_the_rotated_log_too(tmp_path):
    log = tmp_path / "vault" / ".mnemo" / "reflex-log.jsonl"
    _write_jsonl(log, [_judge_row(3000)])
    _write_jsonl(Path(str(log) + ".1"), [_judge_row(2800), _judge_row(100)])
    report = mhd.measure(str(tmp_path / "vault"), str(tmp_path / "projects"))
    assert report["judge"]["over_wall"] == 2
    assert report["judge"]["ok"]["n"] == 3


def test_days_drops_older_judge_rows():
    rows = [_judge_row(3000, ts="2020-01-01T00:00:00Z"), _judge_row(3000)]
    assert mhd.judge_rows(rows, since="2026-01-01T00:00:00")["over_wall"] == 1


def test_percentiles_are_nearest_rank_like_mnemo_rerank():
    report = mhd.judge_rows([_judge_row(ms) for ms in range(1, 101)])
    assert report["ok"]["p50"] == 51.0 and report["ok"]["p99"] == 99.0


# --- which hooks are mnemo's --------------------------------------------------

def test_both_install_forms_name_their_hook():
    assert mhd.mnemo_hook("/usr/bin/python3 -m mnemo.hooks.session_start") == "session_start"
    assert mhd.mnemo_hook('"${CLAUDE_PLUGIN_ROOT}/bin/mnemo.cmd" hook pre_tool_use') == "pre_tool_use"
    assert mhd.mnemo_hook("/opt/mnemo hook session_end") == "session_end"


def test_the_desktop_hook_and_strangers_are_not_mnemos():
    assert mhd.mnemo_hook("'/Users/you/.mnemo-desktop/bin/mnemo-desktop-hook' "
                          "SessionStart 2>/dev/null || true") is None
    assert mhd.mnemo_hook("Loading caveman mode...") is None
    assert mhd.mnemo_hook(None) is None


# --- hook durations -----------------------------------------------------------

def test_a_cancelled_run_is_kept_out_of_the_completed_spread(tmp_path):
    projects = tmp_path / "projects"
    cmd_start = "/usr/bin/python3 -m mnemo.hooks.session_start"
    cmd_prompt = "/usr/bin/python3 -m mnemo.hooks.user_prompt_submit"
    _write_jsonl(projects / "-p" / "a.jsonl", [
        _attachment(cmd_start, 1000),
        _attachment(cmd_start, 3000),
        _attachment(cmd_start, 600000, kind="hook_cancelled", timed_out=True,
                    timeout_ms=600000),
        _attachment(cmd_prompt, 31000, kind="hook_cancelled", event="UserPromptSubmit",
                    timed_out=True, timeout_ms=30000),
        _attachment(cmd_prompt, 900, kind="hook_cancelled", event="UserPromptSubmit"),
        _attachment("'/x/.mnemo-desktop/bin/mnemo-desktop-hook' SessionStart", 7000),
    ])
    _write_jsonl(projects / "-p" / "s" / "subagents" / "b.jsonl",
                 [_attachment(cmd_start, 2000)])
    report = mhd.measure(str(tmp_path / "vault"), str(projects))
    start = report["hooks"]["session_start"]
    assert start["completed"]["n"] == 3 and start["completed"]["max"] == 3000.0
    assert start["all"]["n"] == 4
    assert start["timed_out"] == 1 and start["timeouts_ms"] == {"600000": 1}
    prompt = report["hooks"]["user_prompt_submit"]
    # A cancellation with no ``timedOut`` (the user interrupting) is a
    # cancellation, not a timeout.
    assert prompt["completed"]["n"] == 0
    assert prompt["cancelled"] == 2 and prompt["timed_out"] == 1
    assert report["hooks"]["session_end"]["completed"]["n"] == 0
    assert "SessionEnd" in mhd.render(report)


def test_days_drops_older_hook_rows():
    cmd = "/usr/bin/python3 -m mnemo.hooks.pre_tool_use"
    rows = [_attachment(cmd, 50, ts="2020-01-01T00:00:00Z"), _attachment(cmd, 70)]
    out = mhd.hook_durations(rows, since="2026-01-01T00:00:00")
    assert out["pre_tool_use"]["completed"]["n"] == 1


# --- timed runs ---------------------------------------------------------------

def test_a_timed_run_measures_the_whole_process(tmp_path):
    ms = mhd.time_command([sys.executable, "-c", "import sys; sys.stdin.read()"],
                          stdin="{}", env={}, cwd=str(tmp_path))
    assert ms > 0


def test_the_scratch_clone_points_the_config_at_itself_and_turns_the_judge_off(tmp_path):
    vault = tmp_path / "vault"
    (vault / ".mnemo").mkdir(parents=True)
    (vault / "mnemo.config.json").write_text(json.dumps(
        {"vaultRoot": str(vault), "reflex": {"judge": {"provider": "typesafe"}}}),
        encoding="utf-8")
    env = mhd.prepare_scratch(str(vault), str(tmp_path / "scratch"))
    cfg = json.loads(Path(env["MNEMO_CONFIG_PATH"]).read_text(encoding="utf-8"))
    assert cfg["vaultRoot"] == str(tmp_path / "scratch" / "vault")
    assert cfg["reflex"]["judge"]["provider"] == "none"
    assert env["TMPDIR"].startswith(str(tmp_path / "scratch"))
    assert "MNEMO_HOOKS_OFF" not in env
    # The real vault's config is untouched.
    original = json.loads((vault / "mnemo.config.json").read_text(encoding="utf-8"))
    assert original["vaultRoot"] == str(vault)
    assert original["reflex"]["judge"]["provider"] == "typesafe"


def test_a_timed_hook_imports_the_mnemo_this_tool_imported(tmp_path):
    """#610: a relative PYTHONPATH=src resolved in --cwd, so a run from a
    worktree against the main checkout timed the main checkout's code."""
    import mnemo

    vault = tmp_path / "vault"
    vault.mkdir()
    env = mhd.prepare_scratch(str(vault), str(tmp_path / "scratch"))
    assert os.path.isabs(env["PYTHONPATH"])
    root = os.path.realpath(env["PYTHONPATH"])
    here = os.path.realpath(mnemo.__file__)
    assert os.path.commonpath([root, here]) == root
    # and the clone never writes the real settings.json
    cfg = json.loads(Path(env["MNEMO_CONFIG_PATH"]).read_text(encoding="utf-8"))
    assert cfg["install"]["autoRepairHooks"] is False
    assert env[mhd.PHASES_ENV]


def test_the_phase_breakdown_names_the_p50_and_p95_runs(tmp_path):
    vault = tmp_path / "vault"
    (vault / ".mnemo").mkdir(parents=True)
    rows = [{"session_id": "s%d" % i, "total_ms": float(t),
             "phases": {"config": 1.0, "reflex_index": float(t) - 1}}
            for i, t in enumerate([100, 300, 200, 900, 400])]
    rows.append({"session_id": "other", "total_ms": 5.0, "phases": {}})
    (vault / mhd.PHASES_LOG).write_text(
        "".join(json.dumps(r) + "\n" for r in rows) + "not json\n", encoding="utf-8")
    picked = mhd.phase_rows(str(vault), ["s0", "s1", "s2", "s3", "s4"])
    assert len(picked) == 5
    out = mhd.phase_breakdown(picked)
    assert out["p50_run"]["total_ms"] == 300.0
    assert out["p95_run"]["total_ms"] == 900.0
    assert out["per_phase"]["reflex_index"]["max"] == 899.0
    assert "reflex_index" in mhd.render_phases(out)
    assert mhd.phase_breakdown([]) == {}


def _prompt(ts, text="fix the bug"):
    return {"type": "user", "timestamp": ts, "message": {"content": text}}


def _start_done(ts, ms):
    return {"type": "attachment", "timestamp": ts, "attachment": {
        "type": "hook_success", "hookName": "SessionStart:startup", "durationMs": ms,
        "command": "/usr/bin/python3 -m mnemo.hooks.session_start"}}


def test_the_first_prompt_gap_is_measured_from_the_hook_returning():
    held = [_start_done("2026-10-07T10:00:30.000Z", 30000),
            _prompt("2026-10-07T10:00:30.200Z")]
    gap = mhd.first_prompt_gap(held)
    assert gap == {"gap_s": 0.2, "hook_ms": 30000.0}
    early = [_start_done("2026-10-07T10:00:30.000Z", 30000),
             _prompt("2026-10-07T10:00:10.000Z")]
    # The prompt row may come after the attachment in the file yet carry an
    # earlier stamp: that is a prompt Claude Code let through mid-hook.
    assert mhd.first_prompt_gap(early)["gap_s"] == -20.0
    # A meta row is not a prompt; no hook run, no gap.
    assert mhd.first_prompt_gap([{"type": "user", "isMeta": True, "timestamp": "x"}]) is None
    assert mhd.first_prompt_gap([_prompt("2026-10-07T10:00:00Z")]) is None


def test_prompt_holds_counts_slow_runs_only():
    gaps = [{"gap_s": 0.1, "hook_ms": 20000}, {"gap_s": 0.3, "hook_ms": 15000},
            {"gap_s": -5.0, "hook_ms": 12000}, {"gap_s": 40.0, "hook_ms": 11000},
            {"gap_s": -1.0, "hook_ms": 500}]
    out = mhd.prompt_holds(gaps)
    assert out["sessions"] == 5 and out["prompt_before_hook_end"] == 2
    assert out["slow"] == 4 and out["slow_prompt_within"] == 2
    assert out["slow_prompt_before_hook_end"] == 1


# --- what the slow starts follow (#763) ---------------------------------------

def test_the_first_start_after_each_stamp_is_split_from_the_rest():
    cmd = "/usr/bin/python3 -m mnemo.hooks.session_start"
    rows = [
        _attachment(cmd, 900, ts="2026-10-01T00:00:00Z"),       # before any stamp
        _attachment(cmd, 20000, ts="2026-10-02T10:00:00Z"),     # first after stamp 1
        _attachment(cmd, 20000, ts="2026-10-02T10:00:00Z"),     # the same row twice
        _attachment(cmd, 1000, ts="2026-10-02T11:00:00Z"),
        _attachment(cmd, 9000, ts="2026-10-03T10:00:01Z"),      # first after stamp 2
        _attachment(cmd, 2000, ts="2026-10-03T12:00:00Z"),
        _attachment(cmd, 30000, kind="hook_cancelled", timed_out=True,
                    timeout_ms=30000, ts="2026-10-03T13:00:00Z"),
        _attachment("/usr/bin/python3 -m mnemo.hooks.pre_tool_use", 5000,
                    ts="2026-10-03T14:00:00Z"),
    ]
    runs = mhd.start_runs(rows)
    assert [r["ms"] for r in runs] == [900, 20000, 1000, 9000, 2000]
    out = mhd.first_after(runs, ["2026-10-03T10:00:00", "2026-10-02T09:00:00Z", ""])
    assert out["stamps"] == 2
    assert out["first"]["n"] == 2 and out["first"]["max"] == 20000
    assert out["first_slow"] == 2
    assert out["rest"]["n"] == 2 and out["rest_slow"] == 0
    # A stamp with no run after it adds nothing to either side.
    late = mhd.first_after(runs, ["2026-10-02T09:00:00", "2027-01-01T00:00:00"])
    assert late["first"]["n"] == 1 and late["rest"]["n"] == 3


def test_measure_reports_the_split_only_when_asked(tmp_path):
    projects = tmp_path / "projects"
    cmd = "/usr/bin/python3 -m mnemo.hooks.session_start"
    _write_jsonl(projects / "-p" / "a.jsonl", [
        _attachment(cmd, 15000, ts="2026-10-02T10:00:00Z"),
        _attachment(cmd, 1000, ts="2026-10-02T11:00:00Z"),
    ])
    assert "first_after" not in mhd.measure(str(tmp_path / "vault"), str(projects))
    report = mhd.measure(str(tmp_path / "vault"), str(projects),
                         stamps=["2026-10-02T09:00:00"])
    assert report["first_after"]["first"]["n"] == 1
    assert "first run after each" in mhd.render(report)


def _vault_with_rules(root: Path) -> Path:
    from mnemo.core import rule_activation as ra

    vault = root / "vault"
    (vault / "shared" / "feedback").mkdir(parents=True)
    (vault / "shared" / "feedback" / "r.md").write_text(
        "---\nname: r\nsources:\n  - bots/p/MEMORY.md\ntags:\n  - git\n---\n\nBody.\n",
        encoding="utf-8")
    (vault / "mnemo.config.json").write_text(json.dumps({"vaultRoot": str(vault)}),
                                             encoding="utf-8")
    key = ra.index_key(vault, universal_threshold=2)
    ra.write_index(vault, ra.build_index(vault, universal_threshold=2))
    ra.write_index_key(vault, key)
    return vault


def test_the_clone_gets_the_real_vaults_current_index_key(tmp_path):
    """#763: without the key a clone's first timed start rebuilds the index —
    opening every page — where a start in the real vault would not."""
    from mnemo.core import rule_activation as ra

    vault = _vault_with_rules(tmp_path)
    env = mhd.prepare_scratch(str(vault), str(tmp_path / "scratch"))
    clone = Path(env["MNEMO_CONFIG_PATH"]).parent
    assert ra.index_is_current(clone, ra.index_key(clone, universal_threshold=2))
    index = ra.load_index(clone)
    assert Path(index["vault_root"]) == clone
    assert Path(index["rules"]["r"]["path"]) == clone / "shared" / "feedback" / "r.md"


def test_a_stale_real_key_is_not_carried(tmp_path):
    from mnemo.core import rule_activation as ra

    vault = _vault_with_rules(tmp_path)
    (vault / "shared" / "feedback" / "s.md").write_text("---\nname: s\n---\n",
                                                        encoding="utf-8")
    env = mhd.prepare_scratch(str(vault), str(tmp_path / "scratch"))
    clone = Path(env["MNEMO_CONFIG_PATH"]).parent
    assert not (clone / ".mnemo" / ra.INDEX_KEY_FILENAME).exists() or not ra.index_is_current(
        clone, ra.index_key(clone, universal_threshold=2))
    # and a vault with no key at all is no error
    bare = tmp_path / "bare"
    bare.mkdir()
    assert mhd.carry_index_key(str(bare), str(tmp_path / "bare-clone")) is False


# --- each timed-out run (#841) -------------------------------------------------

_PRE = "C:/Users/you/.local/share/uv/tools/mnemo-claude/Scripts/python.exe -m mnemo.hooks.pre_tool_use"


def _timed_out(ts, ms, *, session, tool="Bash", use_id=None, command=_PRE, timeout_ms=30000):
    row = _attachment(command, ms, kind="hook_cancelled", event="PreToolUse",
                      timed_out=True, timeout_ms=timeout_ms, ts=ts)
    row["attachment"]["hookName"] = "PreToolUse:%s" % tool
    row["attachment"]["toolUseID"] = use_id or "toolu_%s_%s" % (session, ts)
    row["sessionId"] = session
    return row


def _incident_transcripts(projects: Path) -> None:
    # Two children whose calls were held from the same second, then a lone
    # one a day later; around them, what must not be listed.
    _write_jsonl(projects / "-a" / "a.jsonl", [
        _timed_out("2026-11-10T04:08:30.885Z", 30871, session="aaaa1111", tool="Read",
                   use_id="toolu_R"),
        _attachment(_PRE, 900, event="PreToolUse", ts="2026-11-10T04:09:00.000Z"),
        # The user interrupting: cancelled, not timed out.
        _attachment(_PRE, 4000, kind="hook_cancelled", event="PreToolUse",
                    ts="2026-11-10T04:10:00.000Z"),
    ])
    _write_jsonl(projects / "-b" / "b.jsonl", [
        _timed_out("2026-11-10T04:08:31.029Z", 30883, session="bbbb2222", tool="Write"),
        _timed_out("2026-11-11T02:11:50.607Z", 48117, session="bbbb2222", use_id="toolu_late"),
        # Claude Code wrote this one twice.
        _timed_out("2026-11-11T02:11:50.607Z", 48117, session="bbbb2222", use_id="toolu_late"),
        _timed_out("2026-11-11T02:20:00.000Z", 31000, session="bbbb2222",
                   command="'/x/.mnemo-desktop/bin/mnemo-desktop-hook' PreToolUse"),
    ])


def test_each_timed_out_run_is_listed_with_its_tool_and_session(tmp_path):
    projects = tmp_path / "projects"
    _incident_transcripts(projects)

    report = mhd.measure(str(tmp_path / "vault"), str(projects))

    runs = report["timed_out"]
    assert [(r["hook"], r["session"], r["duration_ms"]) for r in runs] == [
        ("PreToolUse:Read", "aaaa1111", 30871.0),
        ("PreToolUse:Write", "bbbb2222", 30883.0),
        ("PreToolUse:Bash", "bbbb2222", 48117.0),
    ]
    # Held from when the hook started: the attachment is stamped at its end.
    assert runs[0]["start"] == "2026-11-10T04:08:00.014Z"
    assert runs[1]["start"] == "2026-11-10T04:08:00.146Z"
    assert runs[2]["end"] == "2026-11-11T02:11:50.607Z"
    assert [r["timeout_ms"] for r in runs] == [30000.0] * 3
    # Starts within a minute of each other are one incident.
    assert [r["incident"] for r in runs] == [1, 1, 2]
    text = mhd.render(report)
    assert "3 timed out in 2 incidents" in text
    assert "2026-11-10T04:08:00.014Z" in text and "PreToolUse:Read" in text


def test_days_drops_older_timed_out_runs():
    rows = [_timed_out("2020-01-01T00:00:40.000Z", 31000, session="old"),
            _timed_out("2026-11-10T04:08:30.885Z", 30871, session="new")]
    runs = mhd.timed_out_runs(rows, since="2026-01-01T00:00:00")
    assert [r["session"] for r in runs] == ["new"]


def test_a_timed_out_run_is_joined_to_the_row_it_left(tmp_path):
    projects = tmp_path / "projects"
    _incident_transcripts(projects)
    vault = tmp_path / "vault"
    # toolu_R's hook process was created 2.0 s after Claude Code started it,
    # reached main() 0.3 s later, and was 5 s into its index load when its
    # watchdog wrote. Rows for other calls, and a torn line, are ignored.
    _write_jsonl(vault / ".mnemo" / "pre-tool-use-slow.jsonl", [
        {"kind": "watchdog", "tool_use_id": "toolu_R", "session_id": "aaaa1111",
         "main_at": "2026-11-10T04:08:02.314Z", "startup_ms": 300.0, "main_ms": 5000.0,
         "stage": "index", "stage_ms": 4990.0, "stages": {"payload": 10.0}},
        {"kind": "done", "tool_use_id": "toolu_other", "main_ms": 6000.0, "stages": {}},
    ])
    with open(vault / ".mnemo" / "pre-tool-use-slow.jsonl", "a", encoding="utf-8") as fh:
        fh.write('{"kind": "watch')

    report = mhd.measure(str(vault), str(projects))

    joined, no_row, _ = report["timed_out"]
    assert joined["slow_row"]["stage"] == "index"
    assert joined["slow_row"]["stage_ms"] == 4990.0
    assert joined["slow_row"]["startup_ms"] == 300.0
    assert joined["slow_row"]["before_process_ms"] == 2000.0
    assert no_row["slow_row"] is None
    text = mhd.render(report)
    assert "in index 4,990 ms" in text and "start-up 300" in text and "no row" in text


def test_a_finished_row_names_its_slowest_stage(tmp_path):
    row = {"kind": "done", "tool_use_id": "toolu_R", "main_at": "2026-11-10T04:08:00.100Z",
           "startup_ms": 50.0, "main_ms": 31000.0,
           "stages": {"payload": 5.0, "config": 30990.0, "index": 5.0}}
    run = {"start": "2026-11-10T04:08:00.014Z", "tool_use_id": "toolu_R"}
    where = mhd.slow_where(run, row)
    assert where["kind"] == "done"
    assert (where["stage"], where["stage_ms"]) == ("config", 30990.0)
    assert where["before_process_ms"] == 36.0
