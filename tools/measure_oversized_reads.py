"""What oversized modules cost dispatched children, read by read (#837).

Usage:
    PYTHONPATH=src python3 tools/measure_oversized_reads.py [--projects ~/.claude/projects]
        [--root .] [--repo NAME] [--cap-kb 48] [--list] [--json]

Read-only: no LLM calls, no writes, no behaviour change.

The population is every dispatched child of one repo: a transcript whose
``cwd`` parses as a dispatch worktree (:func:`mnemo.core.dispatch.issue_for_cwd`)
named ``<repo>-wt-…``, pytest's live trees excluded. ``--repo`` defaults to
the name of the checkout ``--root`` belongs to, so a run from any worktree of
mnemo measures mnemo's children and no other project's.

For every (child, file) pair — a file of the repo the child touched — it
records what the child did with it:

- **whole**: a ``Read`` that returned the file from line 1 to its last line;
- **capped**: a ``Read`` the tool cut short on its own — an error saying the
  content "exceeds maximum allowed" tokens or size (older Claude Code), or a
  result flagged ``truncatedByTokenCap`` or ending before ``totalLines``
  although no ``limit`` was asked (newer Claude Code). The child saw part of
  the file and was told so, or was not;
- **windowed**: a ``Read`` with an ``offset`` or a ``limit`` that the tool
  honoured;
- **grep**: a ``Grep`` whose ``path`` is the file, or a shell ``grep``/``rg``/
  ``Select-String`` naming it;
- **slice**: a shell ``sed``/``head``/``tail``/``awk`` or a ``Get-Content``
  cut short, naming it;
- **edited**: an ``Edit``/``MultiEdit``/``Write`` of it.

A pair is **seen whole** when a whole read happened or the windows read
cover every line (``totalLines`` comes from the tool's own result). A pair
that was grepped or sliced and never seen whole is the shape the issue asks
about; one that was also edited is the risky one.

Pairs are split by the file's size **today**, in ``--root``: over the cap
(default 48 KB, the hard cap herdr-core's ``AGENTS.md`` sets because read
tools stop near 50), 32 KB to the cap, and under 32 KB. That is a blind
spot: a file that grew since a child read it is filed by its current size,
and a file since deleted or renamed lands in ``unknown``.

``--list`` prints every oversized pair a child never saw whole, with its
transcript, so whether it went with a wrong claim or a refused change is read
rather than guessed — no counter can tell a wrong claim from a right one.

Measured 2026-12-03 on one Windows machine (61 children of mnemo, issues
#675 to #837; the transcripts of children run elsewhere are not on it):

    size       pairs reads capped grep slice | seen whole  grepped¬whole  edited¬whole
    > 48 KB       45    10      1   80    79 |          3             42          9/11
    32–48 KB      51    10      0   60    69 |          6             45          5/9
    < 32 KB      261    61      0  209   227 |         49            210         26/37

One read hit the cap: #818's first ``Read`` of ``core/dispatch.py`` stopped
at line 1240 of 1924, and its next call read 1241 onward. Children of this
repo look files up with ``grep`` and ``sed -n`` whatever their size — four
pairs in five under 32 KB are never seen whole either — and of the nine
children that edited a module over the cap without seeing it whole, eight
opened a PR that merged and the ninth was #675's twin that lost the pick. About one more grep and one more slice per pair over the cap is the
only difference, and it is confounded with which modules every change goes
through.
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Optional, Set, Tuple

from mnemo.core.activity.exploration_kinds import _head, _segments
from mnemo.core.dispatch import issue_for_cwd

try:
    from tools import _provenance
except ImportError:  # run as a script: tools/ is sys.path[0]
    import _provenance  # type: ignore[no-redef]

SOFT_KB = 32
BUCKETS = ("over_cap", "soft_to_cap", "under_soft", "unknown")

_CAP_ERROR = "exceeds maximum allowed"
_SEARCH = {"grep", "rg", "egrep", "fgrep", "select-string", "sls", "findstr"}
_SLICE = {"sed", "head", "tail", "awk"}
_WHOLE = {"cat", "type", "get-content", "gc"}
_CUT = re.compile(r"-(TotalCount|Tail|First|Last|Skip|Head)\b", re.I)
_EDITS = {"Edit", "MultiEdit", "Write", "NotebookEdit"}


@dataclass
class Pair:
    """What one child did with one file."""

    whole: int = 0
    capped: int = 0
    windowed: int = 0
    grep: int = 0
    slice: int = 0
    edited: int = 0
    total_lines: Optional[int] = None
    ranges: List[Tuple[int, int]] = field(default_factory=list)

    @property
    def reads(self) -> int:
        return self.whole + self.capped + self.windowed

    def seen_whole(self) -> bool:
        if self.whole:
            return True
        if not self.total_lines or not self.ranges:
            return False
        upto = 0
        for start, end in sorted(self.ranges):
            if start > upto + 1:
                return False
            upto = max(upto, end)
        return upto >= self.total_lines

    def as_dict(self) -> Dict[str, Any]:
        return {"whole": self.whole, "capped": self.capped, "windowed": self.windowed,
                "grep": self.grep, "slice": self.slice, "edited": self.edited,
                "total_lines": self.total_lines, "seen_whole": self.seen_whole()}


# --- paths --------------------------------------------------------------------

def _norm(path: str) -> str:
    return os.path.normcase(os.path.normpath(path.replace("\\", "/")))


def relative(target: Any, cwd: str) -> Optional[str]:
    """*target* as a ``/``-separated path inside *cwd*, or ``None`` when outside."""
    if not isinstance(target, str) or not target.strip():
        return None
    raw = target.strip().strip("'\"")
    if raw.startswith("~"):
        return None
    if not os.path.isabs(raw) and not re.match(r"^[A-Za-z]:[\\/]", raw) and not raw.startswith("/"):
        raw = os.path.join(cwd, raw)
    full, base = _norm(raw), _norm(cwd)
    if full == base or not full.startswith(base.rstrip(os.sep) + os.sep):
        return None
    return full[len(base.rstrip(os.sep)) + 1:].replace(os.sep, "/")


# --- one transcript -----------------------------------------------------------

def _events(path: str) -> Iterator[Dict[str, Any]]:
    try:
        with open(path, "rb") as fh:
            for raw in fh:
                try:
                    event = json.loads(raw.decode("utf-8", "replace"))
                except ValueError:
                    continue
                if isinstance(event, dict):
                    yield event
    except OSError:
        return


def _blocks(event: Dict[str, Any]) -> List[Dict[str, Any]]:
    message = event.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    return [b for b in content if isinstance(b, dict)] if isinstance(content, list) else []


def _text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(b.get("text", "") for b in content if isinstance(b, dict)
                        and isinstance(b.get("text"), str))
    return ""


def _int(value: Any) -> Optional[int]:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _read_result(pair: Pair, input_: Dict[str, Any], block: Dict[str, Any], event: Dict[str, Any]) -> None:
    """File one ``Read``'s result into *pair*."""
    asked = input_.get("offset") is not None or input_.get("limit") is not None
    if block.get("is_error"):
        if _CAP_ERROR in _text(block.get("content")):
            pair.capped += 1
        return  # any other error (missing file) read nothing
    result = event.get("toolUseResult")
    info = result.get("file") if isinstance(result, dict) else None
    if not isinstance(info, dict):
        pair.windowed += 1 if asked else 0
        pair.whole += 0 if asked else 1
        return
    start = _int(info.get("startLine")) or 1
    count = _int(info.get("numLines"))
    total = _int(info.get("totalLines"))
    if total is not None:
        pair.total_lines = total
    if count is not None and count > 0:
        pair.ranges.append((start, start + count - 1))
    ended_early = total is not None and count is not None and start + count - 1 < total
    if info.get("truncatedByTokenCap") or (ended_early and input_.get("limit") is None):
        pair.capped += 1
    elif asked:
        pair.windowed += 1
    else:
        pair.whole += 1


def _shell(pairs: Dict[str, Pair], command: Any, cwd: str, known: Set[str]) -> None:
    """File the ``grep``/``sed``/``cat`` segments of one shell command."""
    if not isinstance(command, str):
        return
    segments = _segments(command)
    for index, (segment, _piped) in enumerate(segments):
        head, args = _head(segment)
        head = head.lower()
        if head == "git" and args[:1] == ["grep"]:
            head, args = "grep", args[1:]
        if head in _SEARCH:
            kind = "grep"
        elif head in _SLICE:
            kind = "slice"
        elif head in _WHOLE:
            after = segments[index + 1] if index + 1 < len(segments) else None
            cut = bool(_CUT.search(segment)) or bool(
                after and after[1] and (_head(after[0])[0].lower() in _SLICE or _CUT.search(after[0])))
            kind = "slice" if cut else "whole"
        else:
            continue
        for arg in args:
            if arg.startswith("-"):
                continue
            rel = relative(arg.strip("'\"(),;"), cwd)
            if rel is None or rel not in known:
                continue
            pair = pairs.setdefault(rel, Pair())
            setattr(pair, kind, getattr(pair, kind) + 1)


def scan(events: Iterable[Dict[str, Any]], cwd: str, known: Set[str]) -> Dict[str, Pair]:
    """Every file of *known* (repo-relative paths) one child touched, and how."""
    pairs: Dict[str, Pair] = {}
    reads: Dict[str, Tuple[str, Dict[str, Any]]] = {}
    seen: Set[Any] = set()
    for event in events:
        for block in _blocks(event):
            kind = block.get("type")
            if kind in ("tool_use", "tool_result"):
                # A transcript can log one call twice (a resumed or streamed
                # turn); the id is what makes it one call.
                key = (kind, block.get("id") or block.get("tool_use_id"))
                if key[1] is not None:
                    if key in seen:
                        continue
                    seen.add(key)
            if kind == "tool_use":
                name, input_ = block.get("name"), block.get("input")
                if not isinstance(input_, dict):
                    continue
                if name == "Read":
                    rel = relative(input_.get("file_path"), cwd)
                    if rel in known and isinstance(block.get("id"), str):
                        reads[block["id"]] = (rel, input_)
                elif name == "Grep":
                    rel = relative(input_.get("path"), cwd)
                    if rel in known:
                        pairs.setdefault(rel, Pair()).grep += 1
                elif name in _EDITS:
                    rel = relative(input_.get("file_path") or input_.get("notebook_path"), cwd)
                    if rel in known:
                        pairs.setdefault(rel, Pair()).edited += 1
                elif name in ("Bash", "PowerShell"):
                    _shell(pairs, input_.get("command"), cwd, known)
            elif kind == "tool_result" and block.get("tool_use_id") in reads:
                rel, input_ = reads.pop(block["tool_use_id"])
                _read_result(pairs.setdefault(rel, Pair()), input_, block, event)
    return pairs


# --- the population -----------------------------------------------------------

def _cwd_of(path: str) -> Optional[str]:
    for index, event in enumerate(_events(path)):
        if index > 200:
            return None
        if isinstance(event.get("cwd"), str):
            return event["cwd"]
    return None


def _is_test_tree(cwd: str) -> bool:
    return "/pytest-of-" in cwd.replace("\\", "/")


def repo_name(root: str) -> str:
    """The main checkout's directory name, from any of its worktrees."""
    try:
        proc = subprocess.run(["git", "-C", root, "rev-parse", "--path-format=absolute",
                               "--git-common-dir"], capture_output=True, text=True, timeout=10)
        if proc.returncode == 0 and proc.stdout.strip():
            return Path(proc.stdout.strip()).parent.name
    except (OSError, subprocess.SubprocessError):
        pass
    return Path(root).resolve().name


def children(projects: str, repo: str) -> List[Tuple[str, str]]:
    """``(transcript, worktree cwd)`` for every dispatched child of *repo*."""
    prefix = (repo + "-wt-").lower()
    out = []
    for directory in sorted(glob.glob(os.path.join(projects, "*"))):
        for path in sorted(glob.glob(os.path.join(directory, "*.jsonl"))):
            cwd = _cwd_of(path)
            if (cwd and issue_for_cwd(cwd) is not None and not _is_test_tree(cwd)
                    and os.path.basename(cwd.rstrip("\\/")).lower().startswith(prefix)):
                out.append((path, cwd))
    return out


def sizes(root: str) -> Dict[str, int]:
    """Bytes of every file committed at *root*'s ``HEAD``, by ``/``-separated path.

    Blob sizes, not the working tree's: a Windows checkout with
    ``core.autocrlf`` adds a byte per line, and the cap is about the file.
    """
    out: Dict[str, int] = {}
    try:
        proc = subprocess.run(["git", "-C", root, "ls-tree", "-r", "-l", "-z", "HEAD"],
                              capture_output=True, timeout=30)
        entries = proc.stdout.decode("utf-8", "replace").split(chr(0)) if proc.returncode == 0 else []
    except (OSError, subprocess.SubprocessError):
        entries = []
    for entry in entries:
        meta, _, name = entry.partition(chr(9))
        parts = meta.split()
        if name and len(parts) == 4 and parts[1] == "blob" and parts[3].isdigit():
            out[name] = int(parts[3])
    return out


def bucket(size: Optional[int], cap_kb: int) -> str:
    if size is None:
        return "unknown"
    if size > cap_kb * 1024:
        return "over_cap"
    return "soft_to_cap" if size > SOFT_KB * 1024 else "under_soft"


def measure(projects: str, root: str, repo: Optional[str] = None, cap_kb: int = 48,
            source: str = "src/") -> Dict[str, Any]:
    repo = repo or repo_name(root)
    have = sizes(root)
    rows = []
    population = children(projects, repo)
    for transcript, cwd in population:
        known = {name for name in _tracked_under(cwd, have, source)}
        for rel, pair in sorted(scan(_events(transcript), cwd, known).items()):
            size = have.get(rel)
            rows.append({"transcript": transcript, "worktree": os.path.basename(cwd.rstrip("\\/")),
                         "file": rel, "bytes": size, "bucket": bucket(size, cap_kb),
                         **pair.as_dict()})
    return {"repo": repo, "cap_kb": cap_kb, "children": len(population),
            "by_bucket": summarize(rows), "rows": rows}


def _tracked_under(cwd: str, have: Dict[str, int], source: str) -> Iterable[str]:
    """Files a child may have touched: today's source files, plus whatever its
    own tree still holds under *source* (a file since deleted counts as unknown)."""
    for name in have:
        if name.startswith(source):
            yield name
    base = os.path.join(cwd, source)
    if os.path.isdir(base):
        for dirpath, _dirs, files in os.walk(base):
            for f in files:
                yield os.path.relpath(os.path.join(dirpath, f), cwd).replace(os.sep, "/")


def summarize(rows: List[Dict[str, Any]]) -> Dict[str, Dict[str, int]]:
    out: Dict[str, Dict[str, int]] = {}
    for name in BUCKETS:
        mine = [r for r in rows if r["bucket"] == name]
        unseen = [r for r in mine if not r["seen_whole"]]
        out[name] = {
            "pairs": len(mine),
            "files": len({r["file"] for r in mine}),
            "reads": sum(r["whole"] + r["capped"] + r["windowed"] for r in mine),
            "whole": sum(r["whole"] for r in mine),
            "capped": sum(r["capped"] for r in mine),
            "windowed": sum(r["windowed"] for r in mine),
            "grep": sum(r["grep"] for r in mine),
            "slice": sum(r["slice"] for r in mine),
            "pairs_capped": sum(1 for r in mine if r["capped"]),
            "pairs_read": sum(1 for r in mine if r["whole"] + r["capped"] + r["windowed"]),
            "pairs_seen_whole": len(mine) - len(unseen),
            "pairs_grepped_never_whole": sum(1 for r in unseen if r["grep"] + r["slice"]),
            "pairs_edited": sum(1 for r in mine if r["edited"]),
            "pairs_edited_never_whole": sum(1 for r in unseen if r["edited"]),
        }
    return out


# --- report -------------------------------------------------------------------

_LABEL = {"over_cap": "> cap", "soft_to_cap": "32 KB–cap", "under_soft": "< 32 KB", "unknown": "unknown"}


def format_report(report: Dict[str, Any], *, listing: bool = False) -> str:
    lines = []
    if listing:
        for r in report["rows"]:
            if r["bucket"] != "over_cap" or r["seen_whole"]:
                continue
            lines.append(
                f"{r['worktree']:<24} {r['file']:<40} whole={r['whole']} capped={r['capped']} "
                f"win={r['windowed']} grep={r['grep']} slice={r['slice']} edit={r['edited']}  "
                f"{r['transcript']}"
            )
        lines.append("")
    lines.append(f"{report['children']} dispatched children of {report['repo']}; "
                 f"(child, file) pairs by the file's size today, cap {report['cap_kb']} KB:")
    head = (f"  {'size':<11}{'pairs':>6}{'files':>6}{'reads':>6}{'whole':>6}{'capped':>7}"
            f"{'win':>5}{'grep':>5}{'slice':>6} | {'read':>5}{'capd':>5}{'seen':>5}"
            f"{'grep¬w':>7}{'edit':>5}{'edit¬w':>7}")
    lines.append(head)
    for name in BUCKETS:
        b = report["by_bucket"][name]
        if not b["pairs"]:
            continue
        lines.append(
            f"  {_LABEL[name]:<11}{b['pairs']:>6}{b['files']:>6}{b['reads']:>6}{b['whole']:>6}"
            f"{b['capped']:>7}{b['windowed']:>5}{b['grep']:>5}{b['slice']:>6} | "
            f"{b['pairs_read']:>5}{b['pairs_capped']:>5}{b['pairs_seen_whole']:>5}"
            f"{b['pairs_grepped_never_whole']:>7}{b['pairs_edited']:>5}{b['pairs_edited_never_whole']:>7}"
        )
    lines.append("  left of | counts uses; right counts pairs: read at all, read capped at least once,")
    lines.append("  seen whole, grepped or sliced but never seen whole, edited, edited never seen whole.")
    return "\n".join(lines) + "\n"


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--projects", default=os.path.expanduser("~/.claude/projects"))
    parser.add_argument("--root", default=str(Path(__file__).resolve().parents[1]),
                        help="checkout whose files are sized (default: this one)")
    parser.add_argument("--repo", default=None, help="repo name of the children (default: --root's)")
    parser.add_argument("--cap-kb", type=int, default=48)
    parser.add_argument("--list", action="store_true",
                        help="print every oversized pair a child never saw whole")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    report = measure(args.projects, args.root, args.repo, args.cap_kb)
    prov = _provenance.provenance(__file__, argv, blind_spots=[
        _provenance.transcripts_blind_spot(args.projects),
        "files are sized as committed at --root's HEAD today, not as the child saw them",
    ])
    if args.json:
        print(json.dumps(_provenance.stamp(report, prov), indent=2, ensure_ascii=False))
    else:
        print(_provenance.line(prov))
        print(format_report(report, listing=args.list), end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
