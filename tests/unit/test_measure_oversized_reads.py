"""``tools/measure_oversized_reads.py`` over synthetic transcripts (#837)."""
from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List

import pytest

TOOL = Path(__file__).resolve().parents[2] / "tools" / "measure_oversized_reads.py"
BIG = "src/pkg/big.py"
SMALL = "src/pkg/small.py"


@pytest.fixture(scope="module")
def tool():
    spec = importlib.util.spec_from_file_location("measure_oversized_reads", TOOL)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # a dataclass looks its module up there
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def cwd(tmp_path: Path) -> Path:
    return tmp_path / "repo-wt-12"


def _use(uid: str, name: str, **input_: Any) -> Dict[str, Any]:
    return {"type": "assistant", "message": {"content": [
        {"type": "tool_use", "id": uid, "name": name, "input": input_}]}}


def _result(uid: str, *, error: str = "", file: Any = None) -> Dict[str, Any]:
    event: Dict[str, Any] = {"type": "user", "message": {"content": [
        {"type": "tool_result", "tool_use_id": uid, "content": error or "1\tx",
         "is_error": bool(error)}]}}
    if file is not None:
        event["toolUseResult"] = {"type": "text", "file": file}
    return event


def _file(start: int, num: int, total: int, **extra: Any) -> Dict[str, Any]:
    return {"filePath": "x", "content": "", "startLine": start, "numLines": num,
            "totalLines": total, **extra}


def _scan(tool, cwd: Path, events: List[Dict[str, Any]]):
    return tool.scan(events, str(cwd), {BIG, SMALL})


def test_a_read_returning_every_line_is_whole(tool, cwd) -> None:
    pairs = _scan(tool, cwd, [_use("a", "Read", file_path=str(cwd / "src" / "pkg" / "small.py")),
                              _result("a", file=_file(1, 40, 40))])
    assert pairs[SMALL].whole == 1 and pairs[SMALL].seen_whole()


def test_the_token_cap_error_of_older_claude_code_is_capped(tool, cwd) -> None:
    error = ("File content (41235 tokens) exceeds maximum allowed tokens (25000). "
             "Use offset and limit parameters to read specific portions of the file.")
    pairs = _scan(tool, cwd, [_use("a", "Read", file_path=str(cwd / "src" / "pkg" / "big.py")),
                              _result("a", error=error)])
    assert pairs[BIG].capped == 1 and pairs[BIG].whole == 0
    assert not pairs[BIG].seen_whole()


def test_a_silent_truncation_is_capped_and_the_rest_read_covers_the_file(tool, cwd) -> None:
    big = str(cwd / "src" / "pkg" / "big.py")
    pairs = _scan(tool, cwd, [
        _use("a", "Read", file_path=big),
        _result("a", file=_file(1, 1240, 2000, truncatedByTokenCap=True)),
        _use("b", "Read", file_path=big, offset=1241, limit=800),
        _result("b", file=_file(1241, 760, 2000)),
    ])
    assert (pairs[BIG].capped, pairs[BIG].windowed) == (1, 1)
    assert pairs[BIG].seen_whole()


def test_a_read_that_stops_short_unasked_is_capped_without_the_flag(tool, cwd) -> None:
    pairs = _scan(tool, cwd, [_use("a", "Read", file_path=str(cwd / "src" / "pkg" / "big.py")),
                              _result("a", file=_file(1, 1240, 2000))])
    assert pairs[BIG].capped == 1


def test_a_limit_asked_for_is_a_window_not_a_cap(tool, cwd) -> None:
    pairs = _scan(tool, cwd, [_use("a", "Read", file_path=str(cwd / "src" / "pkg" / "big.py"),
                                   offset=100, limit=50),
                              _result("a", file=_file(100, 50, 2000))])
    assert (pairs[BIG].windowed, pairs[BIG].capped) == (1, 0)
    assert not pairs[BIG].seen_whole()


def test_a_missing_file_error_counts_no_read(tool, cwd) -> None:
    pairs = _scan(tool, cwd, [_use("a", "Read", file_path=str(cwd / "src" / "pkg" / "big.py")),
                              _result("a", error="File does not exist.")])
    assert pairs[BIG].reads == 0


def test_a_call_logged_twice_counts_once(tool, cwd) -> None:
    use = _use("a", "Grep", pattern="def", path=str(cwd / "src" / "pkg" / "big.py"))
    pairs = _scan(tool, cwd, [use, use])
    assert pairs[BIG].grep == 1


def test_grep_tool_and_shell_lookups_are_filed_by_kind(tool, cwd) -> None:
    pairs = _scan(tool, cwd, [
        _use("a", "Grep", pattern="def", path="src/pkg/big.py"),
        _use("b", "Bash", command="grep -n 'def ' src/pkg/big.py | head -5"),
        _use("c", "Bash", command="sed -n '10,80p' src/pkg/big.py"),
        _use("d", "PowerShell", command="Select-String -Path src/pkg/small.py -Pattern x"),
        _use("e", "Bash", command="cat src/pkg/small.py"),
        _use("f", "Bash", command="cat src/pkg/big.py | head -40"),
    ])
    assert (pairs[BIG].grep, pairs[BIG].slice) == (2, 2)
    assert (pairs[SMALL].grep, pairs[SMALL].whole) == (1, 1)


def test_a_roaming_grep_over_a_directory_touches_no_file(tool, cwd) -> None:
    pairs = _scan(tool, cwd, [_use("a", "Grep", pattern="def", path="src"),
                              _use("b", "Bash", command="grep -rn def src/")])
    assert pairs == {}


def test_files_outside_the_worktree_or_unknown_are_ignored(tool, cwd, tmp_path) -> None:
    pairs = _scan(tool, cwd, [
        _use("a", "Read", file_path=str(tmp_path / "elsewhere" / "src" / "pkg" / "big.py")),
        _result("a", file=_file(1, 1, 1)),
        _use("b", "Edit", file_path=str(cwd / "README.md"), old_string="a", new_string="b"),
    ])
    assert pairs == {}


def test_edits_are_counted(tool, cwd) -> None:
    pairs = _scan(tool, cwd, [_use("a", "Edit", file_path=str(cwd / "src" / "pkg" / "big.py"),
                                   old_string="a", new_string="b")])
    assert pairs[BIG].edited == 1 and not pairs[BIG].seen_whole()


@pytest.mark.parametrize("size,expected", [
    (None, "unknown"), (10 * 1024, "under_soft"), (40 * 1024, "soft_to_cap"),
    (48 * 1024, "soft_to_cap"), (48 * 1024 + 1, "over_cap"),
])
def test_bucket_edges(tool, size, expected) -> None:
    assert tool.bucket(size, 48) == expected


def _write(projects: Path, name: str, events: List[Dict[str, Any]]) -> None:
    directory = projects / name
    directory.mkdir(parents=True)
    (directory / "s.jsonl").write_text("\n".join(json.dumps(e) for e in events) + "\nnot json\n",
                                       encoding="utf-8")


def test_measure_keeps_one_repos_children_and_buckets_by_size(tool, tmp_path, monkeypatch) -> None:
    # Not under tmp_path: a pytest temp dir is the shape the tool excludes as a
    # live-test tree, so a child there would never be counted.
    child = str(Path("/work") / "repo-wt-12")
    other = str(Path("/work") / "other-wt-3")
    plain = str(Path("/work") / "repo")
    big = str(Path(child) / "src" / "pkg" / "big.py")
    projects = tmp_path / "projects"
    _write(projects, "a", [
        {"type": "user", "cwd": child, "message": {"content": "go"}},
        _use("a", "Read", file_path=big), _result("a", file=_file(1, 900, 2000)),
        _use("b", "Bash", command=f"grep -n x {Path(big).as_posix()}"),
        _use("c", "Edit", file_path=big, old_string="a", new_string="b"),
        _use("d", "Read", file_path=str(Path(child) / "src" / "pkg" / "small.py")),
        _result("d", file=_file(1, 5, 5)),
    ])
    _write(projects, "b", [{"type": "user", "cwd": other, "message": {"content": "go"}},
                           _use("a", "Grep", pattern="x", path=str(Path(other) / BIG))])
    _write(projects, "c", [{"type": "user", "cwd": plain, "message": {"content": "go"}},
                           _use("a", "Grep", pattern="x", path=str(Path(plain) / BIG))])
    monkeypatch.setattr(tool, "sizes", lambda root: {BIG: 60 * 1024, SMALL: 1024, "README.md": 9})

    report = tool.measure(str(projects), str(tmp_path), repo="repo")

    assert report["children"] == 1
    over, small = report["by_bucket"]["over_cap"], report["by_bucket"]["under_soft"]
    assert (over["pairs"], over["capped"], over["grep"]) == (1, 1, 1)
    assert (over["pairs_grepped_never_whole"], over["pairs_edited_never_whole"]) == (1, 1)
    assert (small["pairs"], small["whole"], small["pairs_seen_whole"]) == (1, 1, 1)
    text = tool.format_report(report, listing=True)
    assert "src/pkg/big.py" in text and "1 dispatched children of repo" in text


def test_sizes_are_blob_sizes_at_head(tool, tmp_path) -> None:
    git = ["git", "-C", str(tmp_path), "-c", "user.name=t", "-c", "user.email=t@t",
           "-c", "core.autocrlf=false"]
    subprocess.run(git[:3] + ["init", "-q"], check=True)
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "a.py").write_bytes(b"x = 1\n" * 10)
    subprocess.run(git + ["add", "."], check=True)
    subprocess.run(git + ["commit", "-q", "-m", "c"], check=True)
    (tmp_path / "src" / "a.py").write_bytes(b"x = 1\r\n" * 10)  # the work tree differs

    assert tool.sizes(str(tmp_path)) == {"src/a.py": 60}
