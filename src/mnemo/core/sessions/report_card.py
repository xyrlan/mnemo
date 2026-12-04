"""What the parent is told when a dispatched child finishes (#426).

Since #357 a child that exits posts a notice into the session that dispatched
it. That notice said only "finished" and pointed at ``mnemo sessions``, so the
parent fetched the rest itself, every time: on 2026-09-22, 56 of 58 notices on
disk were followed by a lookup of the queue, the PR or its checks, and 12 by a
wait for CI (``tools/measure_notice_followups.py``). The facts it went for are
the same each time — which PR, is it a draft, how big, are the checks green,
what did the child say — and every one of them is on disk or one ``gh`` call
away at the moment the child exits. So the notice carries them.

**A card is facts, never a verdict on the work.** Each line is read from git,
from ``gh`` or from the child's transcript, and a line whose source failed is
left out rather than filled in (#306: a notice that guessed would be the
unbacked report that issue exists to prevent). :func:`state` names the
situation those facts add up to — ``ready`` means the PR is open, not a draft
and every check passed, not that the change is right. Whether it is right is
the review, and a card cannot replace review.

**The closing report is the child's own words.** Its prompt tells it to write
one last, as "the only copy", so the last text it wrote is that report. It is
quoted as the child's and bounded; mnemo does not check it.

**Nothing here approves anything.** The text rides a peer socket, and #309
settled that a socket message is never the maintainer. Every notice opens
with :data:`~mnemo.core.sessions.inbox.NOTICE_PREFIX`, which also keeps it out
of the unblock detector.

**Outside readers.** mnemo-desktop reads ``child-reports.jsonl``
(``src-tauri/src/mission.rs``, ``notices_from``) with ``held-notices.jsonl`` to
tell whether a child's notice was delivered or is held. Its ``short_id`` comes
from :mod:`mnemo.cli.commands.child_report`. The fields it takes are pinned in
``tests/contracts/vault-files.released.json``: renaming one, dropping it or
changing its type fails ``tests/unit/test_vault_file_contract.py`` unless that
file changes in the same commit. Adding a field is free.
"""
from __future__ import annotations

import json
import re
import subprocess
import time
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Tuple

#: ``run(argv, cwd) -> (returncode, stdout, stderr)``. Raises nothing: a
#: missing binary is a non-zero return. Injected so tests never touch git or
#: ``gh``.
Runner = Callable[[Sequence[str], Optional[str]], Tuple[int, str, str]]

#: How much of the closing report rides in the notice. Reports on disk run
#: 2,500-3,600 characters and open with the summary; the rest is a path away.
REPORT_CHARS = 1500

#: ``gh pr checks --json bucket`` vocabulary. Pending is the only unsettled one.
BUCKETS = ("pass", "fail", "pending", "skipping", "cancel")

#: The states a card can be in, in the order :func:`state` checks them.
STATES = (
    "unknown", "no-change", "unpublished", "merged", "closed", "draft",
    "conflict", "ci-red", "ci-running", "ready",
)

_PR_URL = re.compile(r"https://github\.com/[\w.-]+/[\w.-]+/pull/\d+")
_PR_FIELDS = ("number,url,state,isDraft,additions,deletions,changedFiles,headRefOid,"
              "headRefName,mergeable")
_PR_CREATE = re.compile(r"\bgh\s+pr\s+create\b")


def _run(argv: Sequence[str], cwd: Optional[str]) -> Tuple[int, str, str]:
    try:
        result = subprocess.run(
            list(argv), cwd=cwd, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=60,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return 1, "", str(exc)
    return result.returncode, result.stdout or "", result.stderr or ""


@dataclass
class PR:
    number: int
    url: str
    state: str  # gh's own: OPEN, MERGED, CLOSED
    draft: bool = False
    additions: Optional[int] = None
    deletions: Optional[int] = None
    files: Optional[int] = None
    head: str = ""
    #: The branch the PR was opened from; ``""`` when it was not read.
    head_ref: str = ""
    #: gh's own: MERGEABLE, CONFLICTING, or UNKNOWN while GitHub computes it;
    #: ``""`` when it was not read.
    mergeable: str = ""


@dataclass
class Card:
    short_id: str
    target: object = None  # issue number, piece slug, or None
    pr: Optional[PR] = None
    #: bucket -> count, or ``None`` when the checks could not be read.
    checks: Optional[Dict[str, int]] = None
    failing: List[str] = field(default_factory=list)
    #: False when the tree is gone or unreadable; the flags below are git
    #: facts only when it is True.
    tree_seen: bool = False
    clean: bool = True
    ahead: int = 0
    unpushed: bool = False
    #: Of the ``ahead`` commits a branch with no PR carries, how many
    #: ``origin/<branch>`` lacks — all of them when it was never pushed
    #: (``never_pushed``). ``None`` when it was not read (#771).
    not_pushed: Optional[int] = None
    never_pushed: bool = False
    report: str = ""
    report_chars: int = 0
    transcript: str = ""
    #: The repository *target* is in, by the name GitHub knows it, or ``""``
    #: when no name could be read (#842). See :func:`checkout_repo`.
    repo: str = ""

    @property
    def label(self) -> str:
        return target_label(self.target, self.repo)


def target_label(target: object, repo: str = "") -> str:
    """What a notice's headline calls a child's target (#842).

    ``mnemo-desktop#579`` for an issue, ``mnemo-desktop: <slug>`` for a piece,
    the repository alone for neither. A parent can dispatch into another
    repository than its own, and ``#579`` alone reads as an issue of the
    parent's. Without a *repo*, the label is what it was before: ``#579``.
    """
    if isinstance(target, int) and not isinstance(target, bool):
        return f"{repo}#{target}"
    if target:
        return f"{repo}: {target}" if repo else str(target)
    return repo


# ---------------------------------------------------------------------------
# Reading the facts
# ---------------------------------------------------------------------------


def _grok_events(transcript: Optional[Path]) -> Optional[List[dict]]:
    """A Grok child's history as Claude-shaped events; ``None`` for a Claude
    transcript, which is read line by line as it always was.

    Every Grok history is ``chat_history.jsonl`` and no Claude transcript is
    (:func:`mnemo.core.grok.transcript.is_grok_history`); its records carry
    no ``message`` and its tool results are records of their own, so it is
    read through the converter every other reader of a Grok session uses.
    """
    if not transcript:
        return None
    from mnemo.core.grok import transcript as grok_transcript

    try:
        if not grok_transcript.is_grok_history(Path(transcript)):
            return None
    except (OSError, ValueError):
        return None
    return grok_transcript.load_events(Path(transcript))


def _texts(record: dict) -> List[str]:
    out = []
    for block in (record.get("message") or {}).get("content") or []:
        if isinstance(block, dict) and block.get("type") == "text":
            text = str(block.get("text") or "").strip()
            if text:
                out.append(text)
    return out


def closing_report(transcript: Optional[Path]) -> str:
    """The last text the child wrote, or ``""``.

    The dispatch prompt's closing steps are: write the report, publish, stop.
    The report is therefore the last text block; what follows it is tool
    calls (push, ``gh pr create``, ``claude stop``) with no prose. A child cut
    off by a rate limit ends on Claude Code's own "You've hit your session
    limit" line instead, which is exactly what a parent should read then.

    A Grok child ends its last turn with the report instead of stopping, so
    its last assistant text is the report too, read from ``chat_history.jsonl``.
    """
    if not transcript:
        return ""
    grok = _grok_events(transcript)
    if grok is not None:
        last = ""
        for record in grok:
            if record.get("type") == "assistant":
                for text in _texts(record):
                    last = text
        return last
    last = ""
    try:
        with open(transcript, encoding="utf-8") as fh:
            for line in fh:
                if '"assistant"' not in line:
                    continue
                try:
                    record = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(record, dict) or record.get("type") != "assistant":
                    continue
                for text in _texts(record):
                    last = text
    except OSError:
        return ""
    return last


def pr_urls_in(transcript: Optional[Path]) -> List[str]:
    """PR URLs ``gh pr create`` printed in the transcript, oldest first."""
    return [url for url, _ in created_prs(transcript)]


def created_prs(transcript: Optional[Path]) -> List[Tuple[str, str]]:
    """``(url, branch)`` for each PR the child's own ``gh pr create`` printed,
    oldest first; *branch* is the one the child's session had checked out
    when it ran the command, ``""`` when the transcript does not say.

    The fallback when the tree is gone and the branch cannot be read: the
    child's own ``gh pr create`` output is the one place the URL is on disk.
    Only the result of a ``gh pr create`` call counts, matched to its
    ``tool_use`` by id (#769): a child that ran ``gh pr view`` on another
    repository's PR, or quoted a URL, did not open that PR.
    """
    if not transcript:
        return []
    creates: Dict[str, str] = {}
    found: List[Tuple[str, str]] = []
    grok = _grok_events(transcript)
    if grok is not None:
        for record in grok:
            _created_urls(record, creates, found)
        return found
    try:
        with open(transcript, encoding="utf-8") as fh:
            for line in fh:
                if "create" not in line and "/pull/" not in line:
                    continue
                try:
                    record = json.loads(line)
                except ValueError:
                    continue
                if isinstance(record, dict):
                    _created_urls(record, creates, found)
    except OSError:
        return []
    return found


def _created_urls(record: dict, creates: Dict[str, str],
                  found: List[Tuple[str, str]]) -> None:
    """Note *record*'s ``gh pr create`` calls in *creates* (id -> branch), and
    add the PR URLs their results printed to *found*, in order."""
    content = (record.get("message") or {}).get("content")
    if not isinstance(content, list):
        return
    branch = str(record.get("gitBranch") or "")
    if branch == "HEAD":
        branch = ""
    for block in content:
        if not isinstance(block, dict):
            continue
        if block.get("type") == "tool_use":
            args = block.get("input")
            command = args.get("command") if isinstance(args, dict) else None
            if isinstance(command, str) and _PR_CREATE.search(command):
                creates[str(block.get("id") or "")] = branch
            continue
        if block.get("type") != "tool_result":
            continue
        use_id = str(block.get("tool_use_id") or "")
        if not use_id or use_id not in creates:
            continue
        body = block.get("content")
        text = body if isinstance(body, str) else json.dumps(body)
        for url in _PR_URL.findall(text):
            if all(url != seen for seen, _ in found):
                found.append((url, creates[use_id]))


def _pr_from(row: object) -> Optional[PR]:
    if not isinstance(row, dict):
        return None
    try:
        number = int(row.get("number"))
    except (TypeError, ValueError):
        return None

    def _int(key: str) -> Optional[int]:
        value = row.get(key)
        return value if isinstance(value, int) and not isinstance(value, bool) else None

    return PR(
        number=number,
        url=str(row.get("url") or f"#{number}"),
        state=str(row.get("state") or ""),
        draft=bool(row.get("isDraft")),
        additions=_int("additions"),
        deletions=_int("deletions"),
        files=_int("changedFiles"),
        head=str(row.get("headRefOid") or ""),
        head_ref=str(row.get("headRefName") or ""),
        mergeable=str(row.get("mergeable") or ""),
    )


def pr_for_branch(branch: str, *, cwd: str, run: Runner = _run) -> Optional[PR]:
    """The newest PR opened from *branch*, any state, or ``None``."""
    code, out, _ = run(
        ["gh", "pr", "list", "--head", branch, "--state", "all",
         "--json", _PR_FIELDS, "--limit", "1"],
        cwd,
    )
    if code != 0:
        return None
    try:
        rows = json.loads(out or "[]")
    except ValueError:
        return None
    return _pr_from(rows[0]) if isinstance(rows, list) and rows else None


def pr_by_url(url: str, *, run: Runner = _run) -> Optional[PR]:
    code, out, _ = run(["gh", "pr", "view", url, "--json", _PR_FIELDS], None)
    if code != 0:
        return None
    try:
        return _pr_from(json.loads(out or "{}"))
    except ValueError:
        return None


def checks(pr: str, *, cwd: Optional[str] = None, run: Runner = _run
           ) -> Tuple[Optional[Dict[str, int]], List[str]]:
    """``(bucket counts, failing check names)`` for *pr*, or ``(None, [])``.

    Read check by check, as ``landing.failing_checks`` does, never from the
    rollup: a non-blocking job fails while the rollup reports success. Exit 8
    is ``gh``'s "some checks pending" and still carries the rows. A PR with no
    checks at all is ``{}`` — known and empty — which is not the same answer
    as ``None``, which is "could not ask".
    """
    code, out, err = run(["gh", "pr", "checks", pr, "--json", "name,bucket"], cwd)
    if code not in (0, 8):
        # gh exits 1 and says "no checks reported" on a PR that has none (yet).
        # Any other exit is a failure to ask, and must not read as "none".
        return ({}, []) if "no checks reported" in err else (None, [])
    try:
        rows = json.loads(out or "[]")
    except ValueError:
        return None, []
    if not isinstance(rows, list):
        return None, []
    counts: Dict[str, int] = {}
    failing: List[str] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        bucket = str(row.get("bucket") or "pending")
        counts[bucket] = counts.get(bucket, 0) + 1
        if bucket == "fail":
            failing.append(str(row.get("name") or "?"))
    return counts, failing


_NAME = re.compile(r"[\w.-]+")


def origin_name(url: str) -> str:
    """The repository name a remote URL ends in, or ``""`` (#842).

    ``https://github.com/you/app.git``, ``git@github.com:you/app.git`` and a
    local path all end in it, with ``.git`` or without. Anything that does
    not end in a name is no answer.
    """
    tail = re.split(r"[/\\:]", (url or "").strip().rstrip("/\\"))[-1]
    if tail.endswith(".git"):
        tail = tail[: -len(".git")]
    return tail if _NAME.fullmatch(tail) else ""


def _pr_repo(pr: Optional[PR]) -> str:
    from mnemo.core.sessions.check_runs import repo_of

    full = repo_of(pr.url) if pr is not None else None
    return full.split("/", 1)[1] if full else ""


def checkout_repo(cwd: Optional[str], *, run: Optional[Runner] = None) -> str:
    """The name of the repository checked out at *cwd*, or ``""`` (#842).

    Asked of ``origin`` first, which is the name GitHub knows. A dispatch
    tree is ``<repo>-wt-<target>`` beside the checkout it was cut from
    (:func:`mnemo.core.dispatch.worktree_path`), so once the tree is removed
    that checkout is where ``origin`` is asked.

    When git has no answer, a dispatch tree's name stands in for the checkout
    it was cut from (``desk`` for ``desk-wt-579``): a last resort, since a
    checkout is often named otherwise than its repository. Any other
    directory gets no name at all. Its name was written by nobody who meant
    it to name a repository: the vault is ``~/mnemo`` on the machine #842
    was measured on, and it is not the mnemo repository.

    *run* is resolved when called, so the hook's caller is stubbed by
    patching :func:`_run`. Never raises.
    """
    if not cwd:
        return ""
    try:
        from mnemo.core.dispatch import WORKTREE_SUFFIX, issue_for_cwd

        tree = Path(cwd)
        root = None
        if issue_for_cwd(cwd) is not None:
            # `-wt-` cannot be absent here: issue_for_cwd matched on it.
            root = Path(str(cwd).rstrip("/\\").rsplit(WORKTREE_SUFFIX, 1)[0])
        where = tree if tree.is_dir() else root if root and root.is_dir() else None
        if where is not None:
            code, out, _ = (run or _run)(["git", "remote", "get-url", "origin"], str(where))
            name = origin_name(out) if code == 0 else ""
            if name:
                return name
        return root.name if root is not None else ""
    except Exception:  # noqa: BLE001 — a name is a convenience; never fail the notice
        return ""


def _git(args: Sequence[str], tree: Path, run: Runner) -> Tuple[int, str]:
    code, out, _ = run(["git", *args], str(tree))
    return code, out


def gather(
    short_id: str,
    *,
    cwd: Optional[str],
    transcript: Optional[Path] = None,
    run: Runner = _run,
) -> Card:
    """Every fact the notice can carry about *short_id*'s work. Never raises.

    The branch comes from the tree when it still exists; a child that ran in
    a tree someone already removed falls back to the PR URL its own ``gh pr
    create`` printed, and only to a PR opened from the branch the child had
    checked out. A tree that exists and whose branch has no PR has none: a
    read-only child, or one that stopped before publishing (#769). Each
    lookup that fails leaves its field empty.
    """
    from mnemo.core.dispatch import issue_for_cwd

    card = Card(short_id=short_id, transcript=str(transcript or ""))
    try:
        card.target = issue_for_cwd(cwd)
        report = closing_report(transcript)
        card.report_chars = len(report)
        card.report = report

        tree = Path(cwd) if cwd else None
        branch = None
        if tree is not None and tree.is_dir():
            code, out = _git(["rev-parse", "--abbrev-ref", "HEAD"], tree, run)
            name = out.strip()
            if code == 0 and name and name != "HEAD":
                branch = name
                card.tree_seen = True
                code, out = _git(["status", "--porcelain"], tree, run)
                card.clean = code == 0 and not out.strip()

        if branch:
            card.pr = pr_for_branch(branch, cwd=str(tree), run=run)
        if card.pr is None and (tree is None or not tree.is_dir()):
            created = created_prs(transcript)
            if created:
                url, own = created[-1]
                pr = pr_by_url(url, run=run)
                if pr is not None and (not own or pr.head_ref == own):
                    card.pr = pr
        # The PR's URL first: a PR opened from a fork lives upstream, where
        # the issue is, while the tree's origin is the fork.
        card.repo = _pr_repo(card.pr) or checkout_repo(cwd, run=run)

        if card.tree_seen and tree is not None:
            if card.pr is not None and card.pr.head:
                code, out = _git(["rev-parse", "HEAD"], tree, run)
                card.unpushed = code == 0 and out.strip() != card.pr.head
            elif card.pr is None:
                card.ahead = _ahead(tree, branch or "", run)
                if card.ahead > 0 and branch:
                    card.not_pushed, card.never_pushed = _not_pushed(
                        tree, branch, card.ahead, run,
                    )

        if card.pr is not None and card.pr.state == "OPEN":
            card.checks, card.failing = checks(
                card.pr.url, cwd=str(tree) if card.tree_seen else None, run=run,
            )
    except Exception:  # noqa: BLE001 — a card is a convenience; never fail the notice
        pass
    return card


def _ahead(tree: Path, branch: str, run: Runner) -> int:
    """Commits on *branch* that its upstream's default branch lacks, or 0."""
    from mnemo.core.sessions.delivery import base_branch

    try:
        base = base_branch(repo_root=tree)
    except Exception:  # noqa: BLE001
        return 0
    for ref in (base, f"origin/{base}"):
        code, out = _git(["rev-list", "--count", f"{ref}..{branch}"], tree, run)
        if code == 0:
            try:
                return int(out.strip())
            except ValueError:
                return 0
    return 0


def _not_pushed(tree: Path, branch: str, ahead: int, run: Runner) -> Tuple[Optional[int], bool]:
    """``(commits origin/<branch> lacks, never pushed)``; ``(None, False)`` unread.

    The case #771 names: a piece that ran ``git commit … ; claude stop``
    (#616) read as "2 commits not in any PR", the same words a ``may: push``
    child that pushed and left the PR to ``mnemo deliver`` gets. Read from the
    local remote-tracking ref, as :func:`delivery.unpushed` does, so it costs
    no network. ``for-each-ref`` rather than ``rev-parse --verify``: a missing
    ref is an empty answer there, not a failure, so a git that failed is never
    read as a branch that was never pushed.
    """
    remote = f"refs/remotes/origin/{branch}"
    code, out = _git(["for-each-ref", "--format=%(refname)", remote], tree, run)
    if code != 0:
        return None, False
    if not out.strip():
        return ahead, True
    code, out = _git(["rev-list", "--count", f"{remote}..{branch}"], tree, run)
    if code != 0:
        return None, False
    try:
        return int(out.strip()), False
    except ValueError:
        return None, False


# ---------------------------------------------------------------------------
# What the facts add up to
# ---------------------------------------------------------------------------


def state(card: Card) -> str:
    """One name for the situation the facts describe. See :data:`STATES`.

    Local work outranks the PR: a tree with uncommitted changes, or a branch
    whose head the PR does not have, means the PR is not the whole of what the
    child did, whatever its checks say.

    ``ready`` means open, not a draft, mergeable, and every reported check
    green (#623). A PR that conflicts with its base is ``conflict`` whatever
    its checks say: GitHub runs no ``pull_request`` workflow on it, so its
    checks are either absent or about a merge that can no longer happen. The
    first card reads ``mergeable`` with the PR and demotes only a known
    conflict; the checks watch (:func:`watch_checks`), which can wait, holds
    ``ready`` to a ``MERGEABLE`` answer and polls through ``UNKNOWN``.
    """
    if card.tree_seen and (not card.clean or card.unpushed):
        return "unpublished"
    pr = card.pr
    if pr is None:
        if card.tree_seen:
            return "unpublished" if card.ahead > 0 else "no-change"
        return "unknown"
    if pr.state == "MERGED":
        return "merged"
    if pr.state == "CLOSED":
        return "closed"
    if pr.draft:
        return "draft"
    if pr.mergeable == "CONFLICTING":
        return "conflict"
    if card.checks is None:
        return "unknown"
    if card.checks.get("fail"):
        return "ci-red"
    if card.checks.get("pending") or not card.checks:
        # No checks yet, a few seconds after `gh pr create`, is CI that has
        # not registered — not a repository without CI. The watch settles it.
        return "ci-running"
    return "ready"


def settled(counts: Optional[Dict[str, int]]) -> bool:
    return bool(counts) and not counts.get("pending")


# ---------------------------------------------------------------------------
# The text
# ---------------------------------------------------------------------------


def _counts(counts: Dict[str, int]) -> str:
    parts = [f"{counts[b]} {b}" for b in BUCKETS if counts.get(b)]
    return ", ".join(parts) if parts else "none reported"


def _size(pr: PR) -> str:
    if pr.additions is None or pr.deletions is None:
        return ""
    files = f" in {pr.files} file{'s' if pr.files != 1 else ''}" if pr.files is not None else ""
    return f", +{pr.additions} −{pr.deletions}{files}"


def _pr_line(pr: PR) -> str:
    if pr.state == "OPEN":
        status = "open, draft" if pr.draft else "open, ready for review"
        if pr.mergeable == "CONFLICTING":
            status += ", conflicts with its base"
    else:
        status = pr.state.lower() or "state unknown"
    return f"- PR #{pr.number} {status}{_size(pr)} — {pr.url}"


def _tree_line(card: Card) -> str:
    if not card.tree_seen:
        return "- tree: gone or unreadable"
    facts = []
    if not card.clean:
        facts.append("uncommitted changes")
    if card.unpushed:
        facts.append("HEAD is not the PR's head")
    if card.pr is None:
        if not card.ahead:
            facts.append("no commits ahead")
        else:
            commits = f"{card.ahead} commit{'s' if card.ahead != 1 else ''} not in any PR"
            if card.never_pushed:
                commits += ", and the branch was never pushed"
            elif card.not_pushed:
                commits += f", {card.not_pushed} of them not pushed"
            elif card.not_pushed == 0:
                commits += ", all pushed"
            facts.append(commits)
    return "- tree: " + (", ".join(facts) if facts else "clean, pushed")


def _report_lines(card: Card) -> List[str]:
    if not card.report:
        return ["- closing report: none found in the transcript"]
    text = card.report
    cut = len(text) > REPORT_CHARS
    if cut:
        head = text[:REPORT_CHARS]
        # End on a line boundary when there is one in the second half.
        nl = head.rfind("\n")
        text = head[:nl] if nl > REPORT_CHARS // 2 else head
    lead = "- closing report, the child's own words (mnemo did not check them)"
    lead += f", first {len(text)} of {card.report_chars} characters:" if cut else ":"
    lines = [lead]
    lines.extend(f"  > {line}" if line else "  >" for line in text.splitlines())
    if cut and card.transcript:
        lines.append(f"  (the rest: {card.transcript})")
    return lines


#: The card's last line: who merges. The second is said only where the
#: maintainer turned ``dispatch.autoMerge`` on and the child's PR is one the
#: follow would merge (``pr_follow.will_merge``, #638).
MAINTAINER_MERGES = "Review and merge stay with the maintainer; `mnemo sessions` has the queue."
MNEMO_MERGES = (
    "Review stays with the maintainer. mnemo merges this PR itself once it is open, "
    "mergeable and every check has passed (`dispatch.autoMerge`), and says so here; "
    "do not merge it yourself. `mnemo sessions` has the queue."
)


def render(card: Card, *, watch_minutes: int = 0, auto_merge: bool = False) -> str:
    """The notice for a child that just finished.

    *auto_merge* says the ``pr-follow`` watcher will merge this child's PR
    once it is ready, so the last line does not hand the parent a merge that
    is not the maintainer's to type any more.
    """
    from mnemo.core.sessions.inbox import NOTICE_PREFIX

    name = state(card)
    target = f" ({card.label})" if card.label else ""
    lines = [
        f'{NOTICE_PREFIX} id="{card.short_id}" state="{name}">',
        f"{card.short_id} finished{target}. mnemo is reporting a dispatched "
        f"child's exit; this is not your user speaking.",
    ]
    if card.pr is not None:
        lines.append(_pr_line(card.pr))
        if card.checks is not None:
            line = f"- checks: {_counts(card.checks)}"
            if card.failing:
                line += " — failing: " + ", ".join(card.failing)
            if name == "ci-running":
                line += (
                    f"; mnemo will post again when they settle (watching up to "
                    f"{watch_minutes} min)" if watch_minutes > 0
                    else "; mnemo is not watching them (dispatch.watchChecksMinutes is 0)"
                )
            lines.append(line)
        elif card.pr.state == "OPEN":
            lines.append("- checks: could not be read")
    else:
        lines.append("- PR: none found for this child")
    lines.append(_tree_line(card))
    lines.extend(_report_lines(card))
    lines.append(MNEMO_MERGES if auto_merge and card.pr is not None
                 and card.pr.state == "OPEN" else MAINTAINER_MERGES)
    return "\n".join(lines)


def render_checks(
    card: Card, counts: Optional[Dict[str, int]], failing: Sequence[str],
    *, timed_out_after: int = 0,
) -> str:
    """The follow-up once the checks settle, or once the watch gives up.

    The state follows :func:`state`'s rule: ``ready`` only for a PR that is
    not a draft, not conflicting, and has no failing check. *card*'s PR is
    the watch's latest read of it, ``mergeable`` included.
    """
    from mnemo.core.sessions.inbox import NOTICE_PREFIX

    pr = card.pr
    number = f"PR #{pr.number}" if pr else "its PR"
    if timed_out_after and settled(counts):
        name = "unknown"
        head = (
            f"{card.short_id}'s {number}: checks settled — {_counts(counts)} — but "
            f"GitHub had not decided whether it merges cleanly after "
            f"{timed_out_after} min; mnemo stopped watching."
        )
    elif timed_out_after and counts == {} and pr and pr.mergeable == "UNKNOWN":
        name = "unknown"
        head = (
            f"{card.short_id}'s {number}: no checks reported, and GitHub had not "
            f"decided whether it merges cleanly after {timed_out_after} min; "
            f"mnemo stopped watching."
        )
    elif timed_out_after:
        name = "ci-running"
        head = (
            f"{card.short_id}'s {number}: checks still running after "
            f"{timed_out_after} min; mnemo stopped watching."
        )
    elif counts is None:
        name = "unknown"
        head = f"{card.short_id}'s {number}: checks could not be read; mnemo stopped watching."
    elif pr and pr.state == "OPEN" and pr.mergeable == "CONFLICTING":
        name = "conflict"
        head = (
            f"{card.short_id}'s {number}: conflicts with its base — CI cannot run "
            f"until the conflict is resolved."
        )
        if counts:
            head += f" Checks reported: {_counts(counts)}."
    elif not counts:
        name = "ready" if pr and not pr.draft else state(card)
        head = f"{card.short_id}'s {number}: no checks reported."
    else:
        name = "ci-red" if counts.get("fail") else "ready"
        head = f"{card.short_id}'s {number}: checks settled — {_counts(counts)}."
    lines = [
        f'{NOTICE_PREFIX} id="{card.short_id}" state="{name}" event="checks">',
        head + " mnemo is reporting CI, not your user speaking.",
    ]
    if failing:
        lines.append("- failing: " + ", ".join(failing))
    if pr:
        lines.append(f"- {pr.url}")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# The watch, and the record of what was sent
# ---------------------------------------------------------------------------

#: ``dispatch.watchChecksMinutes``: how long the detached reporter waits for a
#: child's checks to settle before it gives up and says so. 0 turns it off.
DEFAULT_WATCH_MINUTES = 30
#: A bound on a typo: nothing should hold a poller for a day.
MAX_WATCH_MINUTES = 180
#: Between polls. mnemo's own suite takes ~5 minutes on the slowest runner,
#: so a 30 s grain costs ten ``gh`` calls a PR and reports within half a minute.
POLL_SECONDS = 30.0
#: A PR that still has no checks this long after it opened has none coming —
#: a repository without CI — as opposed to CI that has not registered yet.
NO_CHECKS_GRACE_SECONDS = 180.0
#: Consecutive unreadable answers before the watch stops: a lost network or a
#: revoked token must not keep a process polling for half an hour.
MAX_READ_FAILURES = 5

LOG_NAME = "child-reports.jsonl"


def watch_minutes(cfg: Optional[dict]) -> int:
    """The configured watch, bounded; a value nobody meant is the default."""
    raw = ((cfg or {}).get("dispatch") or {}).get("watchChecksMinutes", DEFAULT_WATCH_MINUTES)
    if isinstance(raw, bool):
        return DEFAULT_WATCH_MINUTES
    try:
        minutes = int(raw)
    except (TypeError, ValueError):
        return DEFAULT_WATCH_MINUTES
    return max(0, min(minutes, MAX_WATCH_MINUTES))


def watch_checks(
    card: Card,
    *,
    minutes: int,
    alive: Callable[[], bool],
    post: Callable[[str], bool],
    run: Runner = _run,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    interval: float = POLL_SECONDS,
    grace: float = NO_CHECKS_GRACE_SECONDS,
    stand_down: Callable[[], bool] = lambda: False,
) -> str:
    """Poll *card*'s PR checks until they settle, then post once.

    Returns what ended the watch: ``settled``, ``no-checks``, ``conflict``,
    ``timeout``, ``unreadable``, ``parent-gone`` or ``stood-down``. Exactly
    one notice is posted on every ending except ``parent-gone``, where nobody
    is left to read it, and ``stood-down`` — so a parent is never promised a
    follow-up that silently fails to come.

    Before any verdict that could say ``ready`` — checks all green, or none
    at all after the grace — the PR is read again for ``mergeable`` (#623):
    a PR that conflicts with its base gets no ``pull_request`` run, so an
    empty list there is the conflict, and the notice says ``conflict``.
    ``UNKNOWN`` is GitHub still computing: no verdict yet, poll again.

    *stand_down* is asked after every sleep: true once ``pr-follow`` has woken
    the child for this PR, which is now changing it. Its next stop posts a
    card of its own; a verdict from here would be about a PR that no longer
    exists in that shape.
    """
    if card.pr is None or minutes <= 0:
        return "not-watched"
    start = clock()
    deadline = start + minutes * 60
    failures = 0
    unread_merges = 0  # its own count: a checks read in between must not reset it
    counts: Optional[Dict[str, int]] = card.checks
    failing: List[str] = list(card.failing)
    while True:
        if clock() + interval > deadline:
            post(render_checks(card, counts, failing, timed_out_after=minutes))
            return "timeout"
        sleep(interval)
        if not alive():
            return "parent-gone"
        if stand_down():
            return "stood-down"
        counts, failing = checks(card.pr.url, run=run)
        if counts is None:
            failures += 1
            if failures >= MAX_READ_FAILURES:
                post(render_checks(card, None, []))
                return "unreadable"
            continue
        failures = 0
        due = settled(counts) or (not counts and clock() - start >= grace)
        if not due:
            continue
        if not counts.get("fail"):
            # Green or empty could read as ``ready``: ask whether it merges.
            fresh = pr_by_url(card.pr.url, run=run)
            if fresh is None:
                unread_merges += 1
                if unread_merges >= MAX_READ_FAILURES:
                    post(render_checks(card, None, []))
                    return "unreadable"
                continue
            unread_merges = 0
            card = replace(card, pr=fresh)
            if fresh.state == "OPEN" and fresh.mergeable not in ("MERGEABLE", "CONFLICTING"):
                continue  # UNKNOWN: GitHub is still computing it
            if fresh.state == "OPEN" and fresh.mergeable == "CONFLICTING":
                post(render_checks(card, counts, failing))
                return "conflict"
        post(render_checks(card, counts, failing))
        return "settled" if counts else "no-checks"


def record(vault_root: Path, row: Dict[str, object]) -> None:
    """Append one row to ``.mnemo/child-reports.jsonl``. Never raises.

    What was sent, to whom, in which state, and whether it went onto a socket
    — so a later run of ``tools/measure_notice_followups.py`` can be read
    against what the parents were actually told.
    """
    try:
        path = Path(vault_root) / ".mnemo" / LOG_NAME
        path.parent.mkdir(parents=True, exist_ok=True)
        stamped = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"), **row}
        with open(path, "a", encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps(stamped, ensure_ascii=False) + "\n")
    except Exception:  # noqa: BLE001
        pass


#: ``errors.log`` home of a report that did not reach its parent. Excluded from
#: the hook breaker (:func:`mnemo.core.errors._breaker_relevant`): a parent the
#: maintainer closed is a normal end, and it must not pause every hook.
UNDELIVERED_WHERE = "child_report.undelivered"


class Undelivered(Exception):
    """A report card that did not reach the session that dispatched it."""


def undelivered(vault_root: Path, row: Dict[str, object], reason: str,
                text: Optional[str] = None) -> None:
    """Record a report that could not be built or delivered, loudly (#454).

    Before #454 an undelivered report was a *missing* row: on 2026-09-22 three
    of one parent's four children finished, the hook decided their parent was
    gone, and nothing anywhere said so. Now the row is written with
    ``delivered: false`` and the *reason*, and ``errors.log`` gets an entry
    naming the child. Never raises.

    With *text*, the notice itself is held for the parent's next prompt
    (#586, :mod:`.held_notices`): a row saying it was lost did not bring it
    back, and on 2026-10-07 five such rows left a parent deaf for an hour.
    """
    record(vault_root, {**row, "delivered": False, "reason": reason})
    if text:
        try:
            from mnemo.core.sessions import held_notices

            held_notices.hold(vault_root, str(row.get("parent") or ""), text,
                              short_id=str(row.get("short_id") or ""))
        except Exception:  # noqa: BLE001
            pass
    try:
        from mnemo.core import errors

        parent = str(row.get("parent") or "")[:8] or "?"
        errors.log_error(
            vault_root, UNDELIVERED_WHERE,
            Undelivered(f"{row.get('short_id')} -> {parent} ({row.get('event')}): {reason}"),
        )
    except Exception:  # noqa: BLE001
        pass


def sent(vault_root: Path, row: Dict[str, object], look, text: Optional[str] = None) -> bool:
    """Record a notice the parent's inbox took, as what it became (#732).

    *look* is :func:`mnemo.core.sessions.inbox.outlook`'s verdict. Accepted:
    ``delivered: true``. Held or refused by Claude Code's inbound policy:
    ``delivered: false`` with the cause, ``held``, and both sessions' modes, so
    ``mnemo doctor`` can name the setting. Not known: ``delivered: null`` and
    "delivery not confirmed". In both of those the notice is also held for the
    parent's next prompt (#586), so a declined approval loses nothing. A
    policy outcome is not an error, so nothing goes to ``errors.log``.
    Returns whether it was delivered. Never raises.
    """
    if look is None or look.accepted:
        record(vault_root, {**row, "delivered": True})
        return True
    extra: Dict[str, object] = {"reason": look.reason}
    for key in ("parent_mode", "child_mode"):
        if getattr(look, key, ""):
            extra[key] = getattr(look, key)
    if look.cause:
        extra["held"] = look.cause
    record(vault_root, {**row, "delivered": look.accepted, **extra})
    if text:
        try:
            from mnemo.core.sessions import held_notices

            held_notices.hold(vault_root, str(row.get("parent") or ""), text,
                              short_id=str(row.get("short_id") or ""))
        except Exception:  # noqa: BLE001
            pass
    return False


#: How long a ``spawned`` row may go unanswered before it counts as lost. The
#: reporter writes ``finished`` once :func:`gather` returns: a few ``git`` and
#: ``gh`` calls, each bounded by :func:`_run`'s 60 s timeout.
LOST_AFTER_MINUTES = 10

#: How far back ``mnemo doctor`` looks for a lost reporter.
LOST_WINDOW_DAYS = 7


def _stamp(row: Dict[str, object]) -> Optional[float]:
    from datetime import datetime

    try:
        return datetime.strptime(str(row.get("ts")), "%Y-%m-%dT%H:%M:%S%z").timestamp()
    except (TypeError, ValueError, OverflowError):
        return None


def lost(
    vault_root: Path,
    *,
    now: Optional[float] = None,
    after_minutes: int = LOST_AFTER_MINUTES,
    window_days: int = LOST_WINDOW_DAYS,
) -> List[Dict[str, object]]:
    """``spawned`` rows whose reporter never wrote a row of its own (#460).

    The hook writes ``spawned`` once the reporter is started; the reporter
    then writes ``finished`` — or, since #454, a crash row, and since #460 a
    ``killed by SIG…`` row. A ``spawned`` with nothing after it is a reporter
    that died where no ``except`` could run, and a parent that was never told.

    Since #755 the hook gives each reporter a ``run`` id that both rows
    carry, and that pairs them exactly, whichever lands first. Rows from
    before it pair by pid — the reporter's rows carry its own as
    ``reporter`` — but on Windows the pid the hook gets is the venv
    launcher's, never the reporter's, so a ``spawned`` row no reporter pid
    matches is answered by a reporter of the same child that no other
    ``spawned`` claimed, between that child's previous ``spawned`` and its
    next one. Reporters before #460 stamped nothing, so a ``spawned`` row
    older than the first stamped row is answered by any later row for the
    same child before its next ``spawned``. Never raises.
    """
    try:
        text = (Path(vault_root) / ".mnemo" / LOG_NAME).read_text(encoding="utf-8")
    except (OSError, ValueError):
        return []
    rows: List[Dict[str, object]] = []
    for line in text.splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            rows.append(row)
    now = time.time() if now is None else now
    runs = {row.get("run") for row in rows if row.get("event") != "spawned" and row.get("run")}
    # A reporter is its child and its pid: Windows hands a pid out again
    # within days, to another child's reporter or launcher.
    reporters = {_reporter(row) for row in rows if row.get("reporter") is not None}
    spawned_at = [i for i, row in enumerate(rows) if row.get("event") == "spawned"]
    # A reporter its ``spawned`` row names exactly, by run or by pid, answers
    # nothing else.
    claimed = {
        _reporter(row) for row in rows
        if row.get("reporter") is not None and row.get("run") in runs
    } | {_launched(rows[i]) for i in spawned_at} & reporters
    stamped_from = next(
        (i for i, row in enumerate(rows) if row.get("reporter") is not None), len(rows),
    )
    found = []
    for k, i in enumerate(spawned_at):
        row = rows[i]
        at = _stamp(row)
        shown = at is not None and after_minutes * 60 <= now - at <= window_days * 86400
        if row.get("run"):
            answered = row.get("run") in runs
        elif row.get("pid") is not None and _launched(row) in reporters:
            answered = True
        elif _claim(rows, spawned_at, k, claimed):
            answered = True
        elif i > stamped_from:
            answered = False
        else:
            answered = False
            for later in rows[i + 1:]:
                if later.get("short_id") != row.get("short_id"):
                    continue
                if later.get("event") == "spawned":
                    break
                if later.get("reporter") is None:
                    answered = True
                    break
        if shown and not answered:
            found.append(row)
    return found


def _reporter(row) -> tuple:
    return (row.get("short_id"), row.get("reporter"))


def _launched(row) -> tuple:
    return (row.get("short_id"), row.get("pid"))


def _claim(rows, spawned_at: List[int], k: int, claimed: set) -> bool:
    """Pair ``rows[spawned_at[k]]`` with a reporter no pid matched (#755).

    The candidates are reporters of the same child that nothing claimed yet,
    with a row between that child's previous ``spawned`` and its next one —
    a reporter's first row can land before the hook's ``spawned``. The
    earliest one is taken, so each ``spawned`` in log order gets the reporter
    that started first. Adds it to *claimed*.
    """
    i = spawned_at[k]
    sid = rows[i].get("short_id")
    same = [j for j in spawned_at if rows[j].get("short_id") == sid]
    at = same.index(i)
    lo = same[at - 1] if at else -1
    hi = same[at + 1] if at + 1 < len(same) else len(rows)
    for later in rows[lo + 1:hi]:
        reporter = _reporter(later)
        if later.get("short_id") != sid or later.get("reporter") is None or reporter in claimed:
            continue
        claimed.add(reporter)
        return True
    return False
