"""#426: the report card a finished child's parent receives, and the watch on
its checks. Every git and ``gh`` call goes through a fake runner that answers
from a table, so what each fact is read from is part of the test."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

import pytest

from mnemo.core.sessions import inbox, report_card as rc

REPORT = "## Closing report — #7\n\nFixed the thing.\n\nSuite: 12 passed."


class Fake:
    """Answers ``(code, stdout, stderr)`` by the first matching argv prefix."""

    def __init__(self, table: Dict[Tuple[str, ...], Tuple[int, str, str]]) -> None:
        self.table = table
        self.calls: List[Tuple[Sequence[str], Optional[str]]] = []

    def __call__(self, argv: Sequence[str], cwd: Optional[str]) -> Tuple[int, str, str]:
        self.calls.append((tuple(argv), cwd))
        for prefix, answer in self.table.items():
            if tuple(argv[: len(prefix)]) == prefix:
                return answer
        return 1, "", "unexpected call"


def _pr_json(**over) -> str:
    row = {
        "number": 12, "url": "https://github.com/o/r/pull/12", "state": "OPEN",
        "isDraft": False, "additions": 40, "deletions": 3, "changedFiles": 2,
        "headRefOid": "abc123",
    }
    row.update(over)
    return json.dumps(row)


def _checks_json(*buckets: str) -> str:
    return json.dumps([{"name": f"job{i}", "bucket": b} for i, b in enumerate(buckets)])


def _transcript(tmp_path: Path, *texts: str, pr_output: str = "") -> Path:
    records = []
    if pr_output:
        records.append({"type": "assistant", "message": {"content": [
            {"type": "tool_use", "id": "p1", "name": "Bash",
             "input": {"command": "gh pr create --fill"}}]}})
        records.append({"type": "user", "message": {"content": [
            {"type": "tool_result", "tool_use_id": "p1", "content": pr_output}]}})
    for text in texts:
        records.append({"type": "assistant", "message": {"content": [
            {"type": "text", "text": text}]}})
    records.append({"type": "assistant", "message": {"content": [
        {"type": "tool_use", "id": "s1", "name": "Bash",
         "input": {"command": "claude stop ${CLAUDE_CODE_SESSION_ID:0:8}"}}]}})
    path = tmp_path / "child.jsonl"
    path.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")
    return path


def _tree(tmp_path: Path) -> Path:
    tree = tmp_path / "app-wt-7"
    tree.mkdir()
    return tree


def _open_pr_runner(*buckets: str, status: str = "", head: str = "abc123",
                    checks_code: int = 0, **pr) -> Fake:
    return Fake({
        ("git", "rev-parse", "--abbrev-ref", "HEAD"): (0, "fix/issue-7\n", ""),
        ("git", "status", "--porcelain"): (0, status, ""),
        ("git", "rev-parse", "HEAD"): (0, head + "\n", ""),
        ("gh", "pr", "list"): (0, "[" + _pr_json(**pr) + "]", ""),
        ("gh", "pr", "checks"): (checks_code, _checks_json(*buckets), ""),
    })


# --- gathering -----------------------------------------------------------------

def test_a_finished_child_with_an_open_pr_and_green_checks_is_ready(tmp_path: Path) -> None:
    run = _open_pr_runner("pass", "pass", "skipping")
    card = rc.gather("c0da0f55", cwd=str(_tree(tmp_path)),
                     transcript=_transcript(tmp_path, "Working on it.", REPORT), run=run)

    assert card.target == 7
    assert card.pr is not None and card.pr.number == 12
    assert card.checks == {"pass": 2, "skipping": 1}
    assert card.report == REPORT
    assert rc.state(card) == "ready"
    # The PR is looked up by the branch the tree has checked out.
    lookups = [argv for argv, _ in run.calls if argv[:3] == ("gh", "pr", "list")]
    assert [argv[3:5] for argv in lookups] == [("--head", "fix/issue-7")]


# Measured on gh 2.92: with `--json`, a failing check still exits 0 (PRs
# #414, #422, #424); 8 is accepted too, as `landing.failing_checks` does.
@pytest.mark.parametrize("buckets, code, expected", [
    (("pass", "fail"), 0, "ci-red"),
    (("pass", "pending"), 8, "ci-running"),
    (("pass", "pending"), 0, "ci-running"),
])
def test_the_checks_decide_between_red_and_running(
    tmp_path: Path, buckets, code, expected,
) -> None:
    run = _open_pr_runner(*buckets, checks_code=code)
    card = rc.gather("c0da0f55", cwd=str(_tree(tmp_path)), run=run)

    assert rc.state(card) == expected
    if expected == "ci-red":
        assert card.failing == ["job1"]


def test_a_pr_with_no_checks_yet_is_running_not_ready(tmp_path: Path) -> None:
    run = _open_pr_runner()
    run.table[("gh", "pr", "checks")] = (1, "", "no checks reported on the 'fix/issue-7' branch")
    card = rc.gather("c0da0f55", cwd=str(_tree(tmp_path)), run=run)

    assert card.checks == {}
    assert rc.state(card) == "ci-running"


def test_a_failure_to_ask_for_checks_is_not_read_as_none(tmp_path: Path) -> None:
    run = _open_pr_runner()
    run.table[("gh", "pr", "checks")] = (1, "", "HTTP 502: Bad Gateway")
    card = rc.gather("c0da0f55", cwd=str(_tree(tmp_path)), run=run)

    assert card.checks is None
    assert rc.state(card) == "unknown"


def test_local_work_the_pr_lacks_outranks_green_checks(tmp_path: Path) -> None:
    dirty = rc.gather("c0da0f55", cwd=str(_tree(tmp_path)),
                      run=_open_pr_runner("pass", status=" M src/app.py\n"))
    unpushed = rc.gather("c0da0f55", cwd=str(tmp_path / "app-wt-7"),
                         run=_open_pr_runner("pass", head="def456"))

    assert rc.state(dirty) == "unpublished"
    assert rc.state(unpushed) == "unpublished"


def test_draft_merged_and_closed_prs_are_named_as_such(tmp_path: Path) -> None:
    tree = str(_tree(tmp_path))

    assert rc.state(rc.gather("x", cwd=tree, run=_open_pr_runner("pass", isDraft=True))) == "draft"
    assert rc.state(rc.gather("x", cwd=tree, run=_open_pr_runner(state="MERGED"))) == "merged"
    assert rc.state(rc.gather("x", cwd=tree, run=_open_pr_runner(state="CLOSED"))) == "closed"


def test_a_merged_pr_is_not_asked_for_checks(tmp_path: Path) -> None:
    run = _open_pr_runner(state="MERGED")
    rc.gather("x", cwd=str(_tree(tmp_path)), run=run)

    assert not any(argv[:3] == ("gh", "pr", "checks") for argv, _ in run.calls)


def test_no_pr_and_no_commits_is_no_change_and_commits_are_unpublished(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from mnemo.core.sessions import delivery

    monkeypatch.setattr(delivery, "base_branch", lambda **k: "master")
    tree = str(_tree(tmp_path))

    def runner(ahead: str) -> Fake:
        return Fake({
            ("git", "rev-parse", "--abbrev-ref", "HEAD"): (0, "fix/issue-7\n", ""),
            ("git", "status", "--porcelain"): (0, "", ""),
            ("gh", "pr", "list"): (0, "[]", ""),
            ("git", "rev-list", "--count", "master..fix/issue-7"): (0, ahead, ""),
        })

    refused = rc.gather("x", cwd=tree, run=runner("0\n"))
    unpublished = rc.gather("x", cwd=tree, run=runner("2\n"))

    assert rc.state(refused) == "no-change"
    assert rc.state(unpublished) == "unpublished"
    assert unpublished.ahead == 2


def test_a_removed_tree_falls_back_to_the_url_gh_pr_create_printed(tmp_path: Path) -> None:
    transcript = _transcript(
        tmp_path, "See https://github.com/o/r/pull/99 for the old one.", REPORT,
        pr_output="https://github.com/o/r/pull/12\n",
    )
    run = Fake({
        ("gh", "pr", "view", "https://github.com/o/r/pull/12"): (0, _pr_json(), ""),
        ("gh", "pr", "checks"): (0, _checks_json("pass"), ""),
    })

    card = rc.gather("x", cwd=str(tmp_path / "gone-wt-7"), transcript=transcript, run=run)

    assert not card.tree_seen
    assert card.pr is not None and card.pr.number == 12
    # A URL the child only mentioned in prose is not the PR it created.
    assert rc.pr_urls_in(transcript) == ["https://github.com/o/r/pull/12"]
    assert rc.state(card) == "ready"


def _calls(tool_use_id: str, command: str, output: str, branch: str = "") -> List[dict]:
    """One Bash call and its result, as a Claude transcript records them."""
    extra = {"gitBranch": branch} if branch else {}
    return [
        {"type": "assistant", **extra, "message": {"content": [
            {"type": "tool_use", "id": tool_use_id, "name": "Bash",
             "input": {"command": command}}]}},
        {"type": "user", **extra, "message": {"content": [
            {"type": "tool_result", "tool_use_id": tool_use_id, "content": output}]}},
    ]


def _write(tmp_path: Path, records: List[dict]) -> Path:
    records = records + [{"type": "assistant", "message": {"content": [
        {"type": "text", "text": REPORT}]}}]
    path = tmp_path / "child.jsonl"
    path.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")
    return path


OTHER = "https://github.com/someone/elsewhere/pull/179"


def test_a_pr_another_command_printed_is_not_the_childs(tmp_path: Path) -> None:
    # #769: a read-only child looked at other repositories' PRs; the last URL
    # one of those commands printed was reported as its own merged PR.
    transcript = _write(tmp_path, [
        *_calls("v1", f"gh pr view {OTHER} --json state", f'{{"url": "{OTHER}"}}'),
        *_calls("v2", "gh pr list --repo someone/elsewhere", OTHER + "\n"),
        *_calls("v3", "gh api repos/someone/elsewhere/pulls/179", OTHER),
    ])
    run = Fake({("gh", "pr", "view"): (0, _pr_json(url=OTHER, number=179, state="MERGED"), "")})

    card = rc.gather("d739dbe1", cwd=str(tmp_path / "gone-wt-768"), transcript=transcript, run=run)

    assert rc.pr_urls_in(transcript) == []
    assert card.pr is None
    assert not any(argv[:3] == ("gh", "pr", "view") for argv, _ in run.calls)


def test_a_tree_whose_branch_has_no_pr_does_not_read_the_transcript(tmp_path: Path) -> None:
    # A tree that is there was asked by its branch; "no PR" is the answer,
    # even beside a `gh pr create` the child ran somewhere else.
    transcript = _write(tmp_path, _calls(
        "p1", "gh pr create --fill", "https://github.com/o/r/pull/12\n"))
    run = Fake({
        ("git", "rev-parse", "--abbrev-ref", "HEAD"): (0, "fix/issue-7\n", ""),
        ("git", "status", "--porcelain"): (0, "", ""),
        ("gh", "pr", "list"): (0, "[]", ""),
        ("gh", "pr", "view"): (0, _pr_json(), ""),
    })

    card = rc.gather("x", cwd=str(_tree(tmp_path)), transcript=transcript, run=run)

    assert card.tree_seen and card.pr is None
    assert not any(argv[:3] == ("gh", "pr", "view") for argv, _ in run.calls)


def test_a_gone_tree_finds_the_pr_its_own_branch_opened(tmp_path: Path) -> None:
    transcript = _write(tmp_path, [
        *_calls("v1", f"gh pr view {OTHER}", OTHER, branch="fix/issue-7"),
        *_calls("p1", "git push -u origin HEAD && gh pr create --fill",
                "https://github.com/o/r/pull/12\n", branch="fix/issue-7"),
    ])
    run = Fake({
        ("gh", "pr", "view", "https://github.com/o/r/pull/12"):
            (0, _pr_json(headRefName="fix/issue-7"), ""),
        ("gh", "pr", "checks"): (0, _checks_json("pass"), ""),
    })

    card = rc.gather("x", cwd=str(tmp_path / "gone-wt-7"), transcript=transcript, run=run)

    assert rc.created_prs(transcript) == [("https://github.com/o/r/pull/12", "fix/issue-7")]
    assert card.pr is not None and card.pr.number == 12
    assert rc.state(card) == "ready"


def test_a_created_pr_from_another_branch_is_not_the_childs(tmp_path: Path) -> None:
    # The child's session was on fix/issue-7; the PR its command printed was
    # opened from another branch (a `cd` into another checkout, say).
    transcript = _write(tmp_path, _calls(
        "p1", "cd ../other && gh pr create --fill", OTHER + "\n", branch="fix/issue-7"))
    run = Fake({("gh", "pr", "view"): (0, _pr_json(url=OTHER, headRefName="main"), "")})

    card = rc.gather("x", cwd=str(tmp_path / "gone-wt-7"), transcript=transcript, run=run)

    assert card.pr is None


def test_nothing_readable_is_unknown_and_gathering_never_raises(tmp_path: Path) -> None:
    def broken(argv, cwd):
        raise RuntimeError("boom")

    card = rc.gather("x", cwd=str(_tree(tmp_path)), run=broken)

    assert rc.state(card) == "unknown"


def test_the_closing_report_is_the_last_text_the_child_wrote(tmp_path: Path) -> None:
    limit = "You've hit your session limit · resets 1:20pm"
    assert rc.closing_report(_transcript(tmp_path, "first", REPORT)) == REPORT
    assert rc.closing_report(_transcript(tmp_path, REPORT, limit)) == limit
    assert rc.closing_report(tmp_path / "missing.jsonl") == ""


# --- the text --------------------------------------------------------------------

def test_the_card_opens_with_the_marker_and_says_it_is_not_the_user(tmp_path: Path) -> None:
    card = rc.gather("c0da0f55", cwd=str(_tree(tmp_path)),
                     transcript=_transcript(tmp_path, REPORT),
                     run=_open_pr_runner("pass", "pending", checks_code=8))
    text = rc.render(card, watch_minutes=30)

    assert text.startswith(inbox.NOTICE_PREFIX)
    assert text.splitlines()[0] == '<mnemo-child-finished id="c0da0f55" state="ci-running">'
    assert "not your user speaking" in text
    assert "c0da0f55 finished (r#7)" in text  # r: the PR URL's repository (#842)
    assert "PR #12 open, ready for review, +40 −3 in 2 files" in text
    assert "checks: 1 pass, 1 pending; mnemo will post again when they settle" in text
    assert "the child's own words (mnemo did not check them)" in text
    assert "  > Fixed the thing." in text
    assert "maintainer" in text


def test_the_card_does_not_promise_a_follow_up_nobody_will_send(tmp_path: Path) -> None:
    card = rc.gather("x", cwd=str(_tree(tmp_path)),
                     run=_open_pr_runner("pending", checks_code=8))

    text = rc.render(card, watch_minutes=0)

    assert "will post again" not in text
    assert "not watching" in text


def test_a_long_report_is_cut_on_a_line_and_points_at_the_rest(tmp_path: Path) -> None:
    long_report = "\n".join(f"line {i} " + "x" * 60 for i in range(60))
    transcript = _transcript(tmp_path, long_report)
    card = rc.gather("x", cwd=str(_tree(tmp_path)), transcript=transcript,
                     run=_open_pr_runner("pass"))

    text = rc.render(card)
    quoted = [line for line in text.splitlines() if line.startswith("  > ")]

    assert sum(len(line) - 4 for line in quoted) <= rc.REPORT_CHARS
    assert all(line.endswith("x") for line in quoted)
    assert f"of {len(long_report)} characters" in text
    assert str(transcript) in text


def test_the_checks_notice_names_what_failed(tmp_path: Path) -> None:
    card = rc.gather("x", cwd=str(_tree(tmp_path)), run=_open_pr_runner("pending", checks_code=8))

    red = rc.render_checks(card, {"pass": 3, "fail": 1}, ["windows / py3.11"])
    green = rc.render_checks(card, {"pass": 4}, [])
    none = rc.render_checks(card, {}, [])
    late = rc.render_checks(card, {"pending": 2}, [], timed_out_after=30)

    assert red.splitlines()[0] == '<mnemo-child-finished id="x" state="ci-red" event="checks">'
    assert "- failing: windows / py3.11" in red
    assert 'state="ready"' in green and "3 pass" not in green and "4 pass" in green
    assert "no checks reported" in none
    assert "still running after 30 min" in late
    for text in (red, green, none, late):
        assert text.startswith(inbox.NOTICE_PREFIX)
        assert "not your user speaking" in text


# --- the watch -------------------------------------------------------------------

class Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


def _watched_card(tmp_path: Path) -> rc.Card:
    return rc.gather("x", cwd=str(_tree(tmp_path)), run=_open_pr_runner("pending", checks_code=8))


def _answers(*replies: Tuple[int, str, str]):
    queue = list(replies)

    def run(argv, cwd):
        return queue.pop(0) if len(queue) > 1 else queue[0]

    return run


def test_the_watch_posts_once_when_the_checks_settle(tmp_path: Path) -> None:
    clock, posted = Clock(), []
    run = _answers((8, _checks_json("pass", "pending"), ""), (0, _checks_json("pass", "fail"), ""))

    ended = rc.watch_checks(_watched_card(tmp_path), minutes=30, alive=lambda: True,
                            post=lambda t: posted.append(t) or True, run=run,
                            sleep=clock.sleep, clock=clock)

    assert ended == "settled"
    assert len(posted) == 1 and 'state="ci-red"' in posted[0]
    assert clock.now == 2 * rc.POLL_SECONDS


def test_the_watch_waits_out_the_grace_before_calling_a_pr_checkless(tmp_path: Path) -> None:
    clock, posted = Clock(), []
    run = _routed([(1, "", "no checks reported on the 'b' branch")], [_view("MERGEABLE")])

    ended = rc.watch_checks(_watched_card(tmp_path), minutes=30, alive=lambda: True,
                            post=lambda t: posted.append(t) or True, run=run,
                            sleep=clock.sleep, clock=clock)

    assert ended == "no-checks"
    assert clock.now >= rc.NO_CHECKS_GRACE_SECONDS
    assert len(posted) == 1 and "no checks reported" in posted[0]


def test_the_watch_says_so_when_it_gives_up(tmp_path: Path) -> None:
    clock, posted = Clock(), []
    run = _answers((8, _checks_json("pending"), ""))

    ended = rc.watch_checks(_watched_card(tmp_path), minutes=2, alive=lambda: True,
                            post=lambda t: posted.append(t) or True, run=run,
                            sleep=clock.sleep, clock=clock)

    assert ended == "timeout"
    assert clock.now <= 2 * 60
    assert len(posted) == 1 and "still running after 2 min" in posted[0]


def test_the_watch_stops_silently_when_the_parent_exits(tmp_path: Path) -> None:
    clock, posted = Clock(), []
    run = _answers((8, _checks_json("pending"), ""))

    ended = rc.watch_checks(_watched_card(tmp_path), minutes=30, alive=lambda: False,
                            post=lambda t: posted.append(t) or True, run=run,
                            sleep=clock.sleep, clock=clock)

    assert ended == "parent-gone"
    assert posted == []


def test_the_watch_stops_after_repeated_unreadable_answers(tmp_path: Path) -> None:
    clock, posted = Clock(), []
    run = _answers((1, "", "HTTP 401"))

    ended = rc.watch_checks(_watched_card(tmp_path), minutes=30, alive=lambda: True,
                            post=lambda t: posted.append(t) or True, run=run,
                            sleep=clock.sleep, clock=clock)

    assert ended == "unreadable"
    assert clock.now == rc.MAX_READ_FAILURES * rc.POLL_SECONDS
    assert len(posted) == 1 and "could not be read" in posted[0]


# --- mergeability (#623) -----------------------------------------------------------
# GitHub runs no `pull_request` workflow while a PR conflicts with its base, so
# "no checks" on a conflicting PR is the conflict, not a green light.

def _view(mergeable: str, **over) -> Tuple[int, str, str]:
    return 0, json.dumps({**json.loads(_pr_json(**over)), "mergeable": mergeable}), ""


def _routed(checks: Sequence[Tuple[int, str, str]], views: Sequence[Tuple[int, str, str]]):
    """``gh pr checks`` and ``gh pr view`` each answer from their own queue; the
    last answer of each repeats."""
    queues = {"checks": list(checks), "view": list(views)}
    calls: List[str] = []

    def run(argv, cwd):
        kind = argv[2]
        calls.append(kind)
        queue = queues[kind]
        return queue.pop(0) if len(queue) > 1 else queue[0]

    run.calls = calls
    return run


NONE_YET = (1, "", "no checks reported on the 'fix/issue-7' branch")


def _watch(tmp_path: Path, run, *, minutes: int = 30, stand_down=None):
    clock, posted = Clock(), []
    kw = {} if stand_down is None else {"stand_down": stand_down}
    ended = rc.watch_checks(_watched_card(tmp_path), minutes=minutes, alive=lambda: True,
                            post=lambda t: posted.append(t) or True, run=run,
                            sleep=clock.sleep, clock=clock, **kw)
    return ended, posted, clock


def test_no_checks_on_a_conflicting_pr_is_a_conflict_not_ready(tmp_path: Path) -> None:
    ended, posted, _ = _watch(tmp_path, _routed([NONE_YET], [_view("CONFLICTING")]))

    assert ended == "conflict"
    [text] = posted
    assert text.splitlines()[0] == '<mnemo-child-finished id="x" state="conflict" event="checks">'
    assert "CI cannot run until the conflict is resolved" in text
    assert 'state="ready"' not in text


def test_no_checks_on_a_mergeable_ready_pr_is_still_ready(tmp_path: Path) -> None:
    ended, posted, _ = _watch(tmp_path, _routed([NONE_YET], [_view("MERGEABLE")]))

    assert ended == "no-checks"
    [text] = posted
    assert 'state="ready"' in text and "no checks reported" in text


def test_green_checks_on_a_pr_that_now_conflicts_are_not_ready(tmp_path: Path) -> None:
    ended, posted, _ = _watch(tmp_path, _routed(
        [(0, _checks_json("pass", "pass"), "")], [_view("CONFLICTING")]))

    assert ended == "conflict"
    assert 'state="conflict"' in posted[0] and "2 pass" in posted[0]


def test_unknown_mergeability_keeps_the_watch_polling(tmp_path: Path) -> None:
    run = _routed([NONE_YET], [_view("UNKNOWN"), _view("UNKNOWN"), _view("MERGEABLE")])
    ended, posted, clock = _watch(tmp_path, run)

    assert ended == "no-checks"
    assert run.calls.count("view") == 3
    assert len(posted) == 1 and 'state="ready"' in posted[0]


def test_an_unreadable_mergeability_ends_the_watch_as_unreadable(tmp_path: Path) -> None:
    ended, posted, _ = _watch(tmp_path, _routed([NONE_YET], [(1, "", "HTTP 401")]))

    assert ended == "unreadable"
    assert len(posted) == 1 and "could not be read" in posted[0]


def test_mergeability_that_stays_unknown_never_reads_as_ready(tmp_path: Path) -> None:
    ended, posted, _ = _watch(tmp_path, _routed([NONE_YET], [_view("UNKNOWN")]), minutes=10)

    assert ended == "timeout"
    assert len(posted) == 1 and 'state="ready"' not in posted[0]


def test_the_watch_stands_down_once_pr_follow_woke_the_child(tmp_path: Path) -> None:
    woke = []
    run = _routed([(8, _checks_json("pending"), ""), NONE_YET], [_view("CONFLICTING")])

    ended, posted, _ = _watch(tmp_path, run, stand_down=lambda: bool(woke) or woke.append(1))

    assert ended == "stood-down"
    assert posted == []


def test_the_first_card_calls_a_conflicting_green_pr_a_conflict(tmp_path: Path) -> None:
    run = _open_pr_runner("pass", mergeable="CONFLICTING")
    card = rc.gather("c0da0f55", cwd=str(_tree(tmp_path)), run=run)

    assert rc.state(card) == "conflict"
    assert "conflicts with its base" in rc.render(card)


@pytest.mark.parametrize("configured, expected", [
    (None, rc.DEFAULT_WATCH_MINUTES), (0, 0), (15, 15), (-5, 0),
    (10_000, rc.MAX_WATCH_MINUTES), ("soon", rc.DEFAULT_WATCH_MINUTES),
    (True, rc.DEFAULT_WATCH_MINUTES),
])
def test_the_configured_watch_is_bounded(configured, expected) -> None:
    cfg = {} if configured is None else {"dispatch": {"watchChecksMinutes": configured}}
    assert rc.watch_minutes(cfg) == expected


def test_what_was_sent_is_recorded_one_row_per_event(tmp_path: Path) -> None:
    rc.record(tmp_path, {"short_id": "x", "event": "finished", "delivered": True})
    rc.record(tmp_path, {"short_id": "x", "event": "settled", "delivered": False})

    raw = (tmp_path / ".mnemo" / rc.LOG_NAME).read_bytes()
    rows = [json.loads(line) for line in raw.decode("utf-8").splitlines()]

    assert b"\r\n" not in raw
    assert [r["event"] for r in rows] == ["finished", "settled"]
    assert all("ts" in r for r in rows)


# --- a branch with no PR: was it pushed? (#771) --------------------------------


def _no_pr_runner(origin: Tuple[int, str, str], behind: str = "0\n") -> Fake:
    return Fake({
        ("git", "rev-parse", "--abbrev-ref", "HEAD"): (0, "feat/f/roles\n", ""),
        ("git", "status", "--porcelain"): (0, "", ""),
        ("gh", "pr", "list"): (0, "[]", ""),
        ("git", "rev-list", "--count", "master..feat/f/roles"): (0, "2\n", ""),
        ("git", "for-each-ref"): origin,
        ("git", "rev-list", "--count",
         "refs/remotes/origin/feat/f/roles..feat/f/roles"): (0, behind, ""),
    })


@pytest.fixture
def _master(monkeypatch: pytest.MonkeyPatch) -> None:
    from mnemo.core.sessions import delivery

    monkeypatch.setattr(delivery, "base_branch", lambda **k: "master")


def test_a_branch_never_pushed_is_said_so(tmp_path: Path, _master) -> None:
    """#616: `git commit … ; claude stop`, nothing on origin."""
    card = rc.gather("x", cwd=str(_tree(tmp_path)), run=_no_pr_runner((0, "", "")))

    assert card.never_pushed and card.not_pushed == 2
    assert rc.state(card) == "unpublished"
    assert ("- tree: 2 commits not in any PR, and the branch was never pushed"
            in rc.render(card))


def test_commits_ahead_of_origin_are_counted(tmp_path: Path, _master) -> None:
    ref = (0, "refs/remotes/origin/feat/f/roles\n", "")
    card = rc.gather("x", cwd=str(_tree(tmp_path)), run=_no_pr_runner(ref, "1\n"))

    assert not card.never_pushed and card.not_pushed == 1
    assert "- tree: 2 commits not in any PR, 1 of them not pushed" in rc.render(card)


def test_a_pushed_branch_without_a_pr_says_all_pushed(tmp_path: Path, _master) -> None:
    """The `may: push` child: pushed, the PR left for `mnemo deliver`."""
    ref = (0, "refs/remotes/origin/feat/f/roles\n", "")
    card = rc.gather("x", cwd=str(_tree(tmp_path)), run=_no_pr_runner(ref, "0\n"))

    assert card.not_pushed == 0
    assert "- tree: 2 commits not in any PR, all pushed" in rc.render(card)


def test_a_failed_ref_read_is_not_read_as_never_pushed(tmp_path: Path, _master) -> None:
    """A fact whose source failed is left out, never filled in (#306)."""
    card = rc.gather("x", cwd=str(_tree(tmp_path)), run=_no_pr_runner((128, "", "boom")))

    assert card.not_pushed is None and not card.never_pushed
    assert "- tree: 2 commits not in any PR\n" in rc.render(card) + "\n"
    assert "pushed" not in rc._tree_line(card)


# --- which repository the target is in (#842) ----------------------------------
#
# A parent can dispatch into another repository than its own. "#579" alone
# reads as an issue of the parent's repo; the headline names the repository
# whenever it can be read, and the tag line never changes.

ORIGIN = ("git", "remote", "get-url", "origin")


def _origin_asked(run: Fake) -> List[Optional[str]]:
    return [cwd for argv, cwd in run.calls if tuple(argv[:4]) == ORIGIN]


def _no_pr(origin: Tuple[int, str, str]) -> Fake:
    return Fake({
        ("git", "rev-parse", "--abbrev-ref", "HEAD"): (0, "fix/issue-579\n", ""),
        ("git", "status", "--porcelain"): (0, "", ""),
        ("gh", "pr", "list"): (0, "[]", ""),
        ("git", "rev-list", "--count"): (0, "0\n", ""),
        ORIGIN: origin,
    })


def test_an_issue_child_with_a_pr_is_named_by_the_repository_of_its_pr(tmp_path: Path) -> None:
    # The PR's URL outranks origin: a PR opened from a fork lives upstream,
    # where the issue is.
    tree = tmp_path / "desk-wt-579"
    tree.mkdir()
    run = _open_pr_runner("pass", url="https://github.com/you/mnemo-desktop/pull/12")
    run.table[ORIGIN] = (0, "https://github.com/you/a-fork.git\n", "")

    text = rc.render(rc.gather("f6f12d85", cwd=str(tree), run=run))

    assert text.splitlines()[1].startswith("f6f12d85 finished (mnemo-desktop#579). ")
    assert _origin_asked(run) == []


def test_an_issue_child_without_a_pr_is_named_by_its_checkouts_origin(
    tmp_path: Path, _master,
) -> None:
    # The notice #842 quotes: no PR, so nothing else in it says which repo.
    # The directory is named otherwise, so the name can only be origin's.
    tree = tmp_path / "desk-wt-579"
    tree.mkdir()
    run = _no_pr((0, "git@github.com:you/mnemo-desktop.git\n", ""))

    card = rc.gather("f6f12d85", cwd=str(tree), run=run)
    lines = rc.render(card).splitlines()

    assert lines[0] == '<mnemo-child-finished id="f6f12d85" state="no-change">'
    assert lines[1] == (
        "f6f12d85 finished (mnemo-desktop#579). mnemo is reporting a dispatched "
        "child's exit; this is not your user speaking."
    )
    assert lines[2] == "- PR: none found for this child"
    assert [Path(cwd) for cwd in _origin_asked(run)] == [tree]


def test_a_piece_is_named_by_its_repository_and_its_slug(tmp_path: Path, _master) -> None:
    tree = tmp_path / "desk-wt-c-notice-repo"
    tree.mkdir()
    run = _no_pr((0, "https://github.com/you/mnemo-desktop\n", ""))

    text = rc.render(rc.gather("f6f12d85", cwd=str(tree), run=run))

    assert text.splitlines()[1].startswith("f6f12d85 finished (mnemo-desktop: c-notice-repo). ")


def test_a_removed_tree_asks_the_repo_it_was_cut_from(tmp_path: Path) -> None:
    # `dispatch.worktree_path` puts `<repo>-wt-<n>` beside `<repo>`; once the
    # tree is gone, that sibling is the checkout whose origin names it.
    repo = tmp_path / "desk"
    repo.mkdir()
    run = Fake({ORIGIN: (0, "https://github.com/you/mnemo-desktop.git\n", "")})

    card = rc.gather("f6f12d85", cwd=str(tmp_path / "desk-wt-579"), run=run)

    assert "f6f12d85 finished (mnemo-desktop#579). " in rc.render(card)
    assert [Path(cwd) for cwd in _origin_asked(run)] == [repo]


def test_a_checkout_with_no_readable_remote_falls_back_to_its_directory_name(
    tmp_path: Path, _master,
) -> None:
    tree = tmp_path / "desk-wt-579"
    tree.mkdir()
    run = _no_pr((2, "", "error: No such remote 'origin'\n"))

    text = rc.render(rc.gather("f6f12d85", cwd=str(tree), run=run))

    # The directory the tree was cut from, not the tree's own `desk-wt-579`.
    assert text.splitlines()[1].startswith("f6f12d85 finished (desk#579). ")


def test_a_directory_dispatch_did_not_name_is_no_name_without_a_remote(tmp_path: Path) -> None:
    # The vault is `~/mnemo` and is not the mnemo repository: a name nobody
    # wrote to name a repository is not shown as one. The headline is what
    # it was before #842.
    vault = tmp_path / "mnemo"
    vault.mkdir()
    run = Fake({ORIGIN: (2, "", "error: No such remote 'origin'\n")})

    assert rc.checkout_repo(str(vault), run=run) == ""
    assert [Path(cwd) for cwd in _origin_asked(run)] == [vault]
    run.table[ORIGIN] = (0, "https://github.com/you/notes.git\n", "")
    assert rc.checkout_repo(str(vault), run=run) == "notes"


def test_with_no_name_readable_the_headline_is_what_it_was() -> None:
    issue = rc.render(rc.Card(short_id="f6f12d85", target=579))
    piece = rc.render(rc.Card(short_id="f6f12d85", target="c-notice-repo"))
    nothing = rc.render(rc.gather("f6f12d85", cwd=None, run=Fake({})))

    tail = " mnemo is reporting a dispatched child's exit; this is not your user speaking."
    assert issue.splitlines()[1] == "f6f12d85 finished (#579)." + tail
    assert piece.splitlines()[1] == "f6f12d85 finished (c-notice-repo)." + tail
    assert nothing.splitlines()[1] == "f6f12d85 finished." + tail


@pytest.mark.parametrize("url, name", [
    ("https://github.com/you/mnemo-desktop.git\n", "mnemo-desktop"),
    ("https://github.com/you/mnemo-desktop", "mnemo-desktop"),
    ("https://github.com/you/mnemo-desktop/", "mnemo-desktop"),
    ("git@github.com:you/mnemo-desktop.git", "mnemo-desktop"),
    ("ssh://git@github.com/you/mnemo.git", "mnemo"),
    ("file:///srv/git/mnemo.git", "mnemo"),
    (r"C:\git\mnemo.git", "mnemo"),
    ("", ""),
    ("   \n", ""),
    (".git", ""),
    ("https://github.com/you/what is this", ""),
])
def test_the_repository_name_is_the_last_part_of_origin(url: str, name: str) -> None:
    assert rc.origin_name(url) == name
