"""``tools/measure_wake_starts.py``: did a wake that returned success start
the child's turn, on synthetic ledgers and transcripts shaped like the real
ones (#836)."""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from tools import measure_wake_starts as tool  # noqa: E402

from mnemo.core.sessions import wake  # noqa: E402

SID = "0996f926-0a42-4b4b-8b6b-c9a85a855a45"
OTHER = "1cdabb65-f8e1-4122-b756-77a634d7bac0"
T0 = 1796239010.0  # 2026-12-02T...: a pr-follow pass's clock


def _iso(epoch: float) -> str:
    from datetime import datetime, timezone

    return datetime.fromtimestamp(epoch, tz=timezone.utc).isoformat().replace("+00:00", "Z")


def _user(at: float, text: str, *, blocks: bool = False, side: bool = False) -> str:
    content = [{"type": "text", "text": text}] if blocks else text
    return json.dumps({"type": "user", "timestamp": _iso(at), "isSidechain": side,
                       "message": {"role": "user", "content": content}})


def _assistant(at: float, *, error: bool = False, side: bool = False) -> str:
    row = {"type": "assistant", "timestamp": _iso(at), "isSidechain": side,
           "message": {"model": "<synthetic>" if error else "claude-opus-5-5",
                       "content": [{"type": "text", "text": "ok"}]}}
    if error:
        row["isApiErrorMessage"] = True
    return json.dumps(row)


def _pr_nudge() -> str:
    return wake.pr_nudge(824, ["conflict"])


def test_prefixes_are_wakes_own():
    assert tool.RESUME_PREFIX == wake.NUDGE_PREFIX
    assert tool.PR_PREFIX == wake.PR_NUDGE_PREFIX
    assert wake.NUDGE.startswith(tool.RESUME_PREFIX)
    assert _pr_nudge().startswith(tool.PR_PREFIX)


def test_read_turns_keeps_the_main_chain_and_tags_nudges():
    turns = tool.read_turns([
        _user(T0, "do the task"),
        _assistant(T0 + 1),
        json.dumps({"type": "attachment", "timestamp": _iso(T0 + 2)}),
        json.dumps({"type": "api-request-blob", "message": {"role": "user", "content": _pr_nudge()}}),
        "not json",
        _user(T0 + 3, wake.NUDGE),
        _user(T0 + 4, _pr_nudge(), blocks=True),
        _assistant(T0 + 5, side=True),
        _assistant(T0 + 6, error=True),
        json.dumps({"type": "user", "message": {"content": "no timestamp"}}),
    ])
    assert [(t["role"], t["nudge"], t["error"]) for t in turns] == [
        ("user", None, False), ("assistant", None, False),
        ("user", "resume", False), ("user", "pr-follow", False),
        ("assistant", None, True),
    ]


def test_a_quoted_prefix_in_a_tool_result_is_not_a_nudge():
    row = json.dumps({"type": "user", "timestamp": _iso(T0), "message": {"content": [
        {"type": "tool_result", "content": wake.NUDGE}]}})
    assert tool.read_turns([row])[0]["nudge"] is None


def test_answer_groups_and_delay():
    turns = tool.read_turns([_user(T0, _pr_nudge()), _assistant(T0 + 4.5)])
    assert tool.answer(turns, 0) == {"group": tool.STARTED, "delay": 4.5}
    turns = tool.read_turns([_user(T0, _pr_nudge()), _assistant(T0 + 2, error=True)])
    assert tool.answer(turns, 0)["group"] == tool.ERRORED
    turns = tool.read_turns([_user(T0, _pr_nudge())])
    assert tool.answer(turns, 0) == {"group": tool.NO_REPLY, "delay": None}
    # A second nudge before any reply: the first one went unanswered.
    turns = tool.read_turns([_user(T0, _pr_nudge()), _user(T0 + 300, _pr_nudge()),
                             _assistant(T0 + 303)])
    assert tool.answer(turns, 0)["group"] == tool.NO_REPLY
    assert tool.answer(turns, 1)["group"] == tool.STARTED


def test_recorded_wakes_reads_both_ledgers():
    pr_follow = {"children": {
        "0996f926": {"session_id": SID, "attempts": [
            {"at": T0, "events": ["ci-red"]}, {"at": T0 + 320, "events": ["ci-red"]}]},
        "1cdabb65": {"session_id": OTHER, "attempts": []},
        "broken": "not a dict",
    }}
    rewake = {"wakes": {OTHER: {"short_id": "1cdabb65", "at": "2026-09-19T06:29:00Z"}}}
    wakes = tool.recorded_wakes(pr_follow, rewake)
    assert [(w["source"], w["kind"], w["short_id"]) for w in wakes] == [
        ("pr-follow", "pr-follow", "0996f926"), ("pr-follow", "pr-follow", "0996f926"),
        ("rewake", "resume", "1cdabb65"),
    ]
    assert tool.recorded_wakes(None, None) == []


def test_match_pairs_each_wake_with_its_own_nudge():
    wakes = tool.recorded_wakes({"children": {"0996f926": {"session_id": SID, "attempts": [
        {"at": T0}, {"at": T0 + 320}, {"at": T0 + 640}]}}}, None)
    turns = tool.read_turns([
        _user(T0 - 3600, "do the task"), _assistant(T0 - 3590),
        _user(T0 + 7, _pr_nudge()), _assistant(T0 + 12),          # first: started
        _user(T0 + 330, _pr_nudge()),                             # second: no reply
        # third: nothing arrived
    ])
    rows = tool.match(wakes, lambda sid: turns if sid == SID else None)
    assert [(r["group"], r["lag"], r["delay"]) for r in rows] == [
        (tool.STARTED, 7.0, 5.0), (tool.NO_REPLY, 10.0, None), (tool.NO_NUDGE, None, None),
    ]


def test_match_without_a_transcript_is_unknown():
    wakes = tool.recorded_wakes({"children": {"x": {"session_id": SID, "attempts": [{"at": T0}]}}},
                                None)
    assert tool.match(wakes, lambda sid: None)[0]["group"] == tool.NO_TRANSCRIPT


def test_a_nudge_of_the_other_kind_does_not_answer_a_wake():
    wakes = tool.recorded_wakes(None, {"wakes": {SID: {"at": _iso(T0)}}})
    turns = tool.read_turns([_user(T0 + 5, _pr_nudge()), _assistant(T0 + 8)])
    assert tool.match(wakes, lambda sid: turns)[0]["group"] == tool.NO_NUDGE


def test_census_and_summary():
    seen = tool.census([
        (SID, tool.read_turns([_user(T0, wake.NUDGE), _assistant(T0 + 2)])),
        (OTHER, tool.read_turns([_user(T0, _pr_nudge()), _assistant(T0 + 9),
                                 _user(T0 + 100, _pr_nudge())])),
    ])
    s = tool.summarize(seen)
    assert s["total"] == 3
    assert s["groups"][tool.STARTED] == 2 and s["groups"][tool.NO_REPLY] == 1
    assert s["by_kind"]["resume"][tool.STARTED] == 1
    assert s["by_kind"]["pr-follow"][tool.NO_REPLY] == 1
    assert s["delay"] == {"min": 2.0, "median": 5.5, "max": 9.0}
    assert s["over_herdr_bound"] == 1
    text = tool.render(s, tool.summarize([]))
    assert "nudges in transcripts: 0" in text and "over 5s: 1" in text


def test_main_on_a_synthetic_vault(tmp_path, monkeypatch, capsys):
    home = tmp_path / "home"
    projects = home / ".claude" / "projects" / "proj"
    projects.mkdir(parents=True)
    (projects / f"{SID}.jsonl").write_text(
        "\n".join([_user(T0 + 6, _pr_nudge()), _assistant(T0 + 9)]) + "\n", encoding="utf-8")
    vault = tmp_path / "vault"
    (vault / ".mnemo").mkdir(parents=True)
    (vault / ".mnemo" / "pr-follow.json").write_text(json.dumps({"children": {
        "0996f926": {"session_id": SID, "attempts": [{"at": T0}]},
        "1cdabb65": {"session_id": OTHER, "attempts": [{"at": T0}]},
    }}), encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    assert tool.main(["--vault", str(vault), "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["recorded"]["groups"][tool.STARTED] == 1
    assert report["recorded"]["groups"][tool.NO_TRANSCRIPT] == 1
    assert report["transcripts"]["total"] == 1
    assert "provenance" in report


def test_homes_reads_the_remembered_config_dirs(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    vault = tmp_path / "vault"
    (vault / ".mnemo").mkdir(parents=True)
    other = tmp_path / ".claude-other"
    (vault / ".mnemo" / "claude-config-dirs.jsonl").write_text(
        json.dumps({"config_dir": str(other)}) + "\nnot json\n"
        + json.dumps({"config_dir": str(tmp_path / ".claude")}) + "\n", encoding="utf-8")
    assert tool.homes(vault) == [tmp_path / ".claude", other]
