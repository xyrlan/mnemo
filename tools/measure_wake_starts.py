"""Did a wake that returned success start the child's turn? (#836)

Usage:
    PYTHONPATH=src python3 tools/measure_wake_starts.py [--vault DIR] [--json] [--list]

Read-only: no LLM calls, no network, no writes.

``wake.wake`` and ``wake.wake_for_pr`` return ``None`` once
``claude --bg --resume <id> <text>`` exits 0 without the copy note, and every
caller takes that ``None`` as "the child is working again". This counts how
often that was true, from two sides.

**The recorded side.** Every wake mnemo wrote down as a success:

- ``<vault>/.mnemo/pr-follow.json``: each child's ``attempts`` (one per wake
  that returned ``None``; the ``follow-woke`` notice went out for each);
- ``<vault>/.mnemo/resume-wakes.json``: ``wakes`` (rewake's, the *last* wake
  per session only — the ledger overwrites).

Each is looked up in the child's transcript and lands in one group:

- ``started``      — the nudge turn is there, and an assistant entry follows it;
- ``errored``      — the nudge is there and the reply is an API error message
  (Claude Code's synthetic assistant entry): a turn started and failed;
- ``no reply``     — the nudge is there and nothing answered it;
- ``no nudge``     — the transcript is there and holds no nudge for this wake:
  the success the caller believed did not reach the child at all;
- ``no transcript``— the transcript is gone (``cleanupPeriodDays``): unknown.

A recorded wake's ``at`` is the pass's clock, taken before the pass polled
anything, so its nudge lands *after* it. The nudge is the first one of that
kind at or after ``at - SLACK`` and before the next recorded wake of the same
session (or ``at + WINDOW``); the delays are printed so the window can be
judged.

**The transcript side.** Every nudge turn in every transcript
(``<mnemo-resume`` and ``<mnemo-pr-follow``), whoever sent it — this is the
only trace ``mnemo resume`` leaves. It sees only wakes whose input arrived,
so it answers "did the turn run" and never "did the input arrive".

The delay from each nudge to the first assistant entry is reported too:
herdr calls a prompt stalled when the agent has not reached ``working``
within 5 s, and the delays say what such a bound would have caught here.
"""
from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence

try:
    from tools import _provenance
except ImportError:  # run as a script: tools/ is sys.path[0]
    import _provenance  # type: ignore[no-redef]

#: Mirrors ``wake.NUDGE_PREFIX`` and ``wake.PR_NUDGE_PREFIX``; a test pins them.
RESUME_PREFIX = "<mnemo-resume"
PR_PREFIX = "<mnemo-pr-follow"
KINDS = {RESUME_PREFIX: "resume", PR_PREFIX: "pr-follow"}

STARTED = "started"
ERRORED = "errored"
NO_REPLY = "no reply"
NO_NUDGE = "no nudge"
NO_TRANSCRIPT = "no transcript"
GROUPS = (STARTED, ERRORED, NO_REPLY, NO_NUDGE, NO_TRANSCRIPT)

#: How far before a recorded wake's ``at`` its nudge may land (clock jitter).
SLACK = 60.0
#: How far after it, when no later wake of the same session bounds it.
WINDOW = 3600.0
#: herdr's ``AGENT_PROMPT_EFFECT_TIMEOUT_MS``, for comparison only.
HERDR_BOUND = 5.0


def _epoch(value: Any) -> Optional[float]:
    if isinstance(value, (int, float)):
        return float(value)
    if not isinstance(value, str) or not value:
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        return datetime.fromisoformat(text).timestamp()
    except ValueError:
        return None


def _text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        for block in content:
            if isinstance(block, dict) and block.get("type") == "text":
                return str(block.get("text") or "")
    return ""


def read_turns(lines: Iterable[str]) -> List[Dict[str, Any]]:
    """The main chain's user and assistant entries, in file order.

    Each is ``{"at", "role", "nudge", "error"}``: ``nudge`` is ``"resume"``,
    ``"pr-follow"`` or ``None``; ``error`` marks Claude Code's synthetic
    API-error reply. Sidechains (subagents) and every other entry type are
    left out; a line that is not JSON is skipped.
    """
    out: List[Dict[str, Any]] = []
    for line in lines:
        try:
            row = json.loads(line)
        except (ValueError, TypeError):
            continue
        if not isinstance(row, dict) or row.get("isSidechain"):
            continue
        role = row.get("type")
        if role not in ("user", "assistant"):
            continue
        at = _epoch(row.get("timestamp"))
        if at is None:
            continue
        message = row.get("message") if isinstance(row.get("message"), dict) else {}
        nudge = None
        if role == "user":
            text = _text(message.get("content")).lstrip()
            for prefix, kind in KINDS.items():
                if text.startswith(prefix):
                    nudge = kind
        error = role == "assistant" and bool(
            row.get("isApiErrorMessage") or message.get("model") == "<synthetic>")
        out.append({"at": at, "role": role, "nudge": nudge, "error": error})
    return out


def answer(turns: Sequence[Dict[str, Any]], index: int) -> Dict[str, Any]:
    """What followed the nudge at ``turns[index]``: group and delay.

    The first assistant entry after it, before the next nudge, decides:
    ``started`` (or ``errored`` for a synthetic API error), else ``no reply``.
    """
    nudge = turns[index]
    for turn in turns[index + 1:]:
        if turn["nudge"]:
            break
        if turn["role"] == "assistant":
            return {"group": ERRORED if turn["error"] else STARTED,
                    "delay": round(turn["at"] - nudge["at"], 3)}
    return {"group": NO_REPLY, "delay": None}


def recorded_wakes(pr_follow: Optional[Dict[str, Any]],
                   rewake: Optional[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Every wake the two ledgers recorded as a success, oldest first."""
    out: List[Dict[str, Any]] = []
    children = (pr_follow or {}).get("children") if isinstance(pr_follow, dict) else None
    for short, entry in (children or {}).items():
        if not isinstance(entry, dict):
            continue
        for attempt in entry.get("attempts") or []:
            at = _epoch(attempt.get("at")) if isinstance(attempt, dict) else None
            if at is not None and entry.get("session_id"):
                out.append({"source": "pr-follow", "kind": "pr-follow",
                            "session_id": entry["session_id"], "short_id": short, "at": at})
    wakes = (rewake or {}).get("wakes") if isinstance(rewake, dict) else None
    for session_id, entry in (wakes or {}).items():
        at = _epoch(entry.get("at")) if isinstance(entry, dict) else None
        if at is not None:
            out.append({"source": "rewake", "kind": "resume", "session_id": session_id,
                        "short_id": entry.get("short_id") or session_id[:8], "at": at})
    out.sort(key=lambda w: (w["session_id"], w["at"]))
    return out


def match(wakes: Sequence[Dict[str, Any]],
          transcript: Callable[[str], Optional[List[Dict[str, Any]]]]) -> List[Dict[str, Any]]:
    """Each recorded wake with its group, its nudge's lag and its reply delay.

    *transcript* maps a full session id to :func:`read_turns`'s output, or
    ``None`` when no transcript is on disk.
    """
    rows: List[Dict[str, Any]] = []
    cache: Dict[str, Optional[List[Dict[str, Any]]]] = {}
    used: Dict[str, set] = {}
    for i, wake in enumerate(wakes):
        sid = wake["session_id"]
        if sid not in cache:
            cache[sid] = transcript(sid)
        turns = cache[sid]
        row = dict(wake, group=NO_TRANSCRIPT, lag=None, delay=None)
        rows.append(row)
        if turns is None:
            continue
        nxt = next((w["at"] for w in wakes[i + 1:] if w["session_id"] == sid), None)
        end = nxt if nxt is not None else wake["at"] + WINDOW
        taken = used.setdefault(sid, set())
        found = next((j for j, t in enumerate(turns)
                      if t["nudge"] == wake["kind"] and j not in taken
                      and wake["at"] - SLACK <= t["at"] < end), None)
        if found is None:
            row["group"] = NO_NUDGE
            continue
        taken.add(found)
        row["lag"] = round(turns[found]["at"] - wake["at"], 3)
        row.update(answer(turns, found))
    return rows


def census(transcripts: Iterable[Any]) -> List[Dict[str, Any]]:
    """Every nudge in *transcripts* (``(session_id, turns)`` pairs) and its answer."""
    rows: List[Dict[str, Any]] = []
    for session_id, turns in transcripts:
        for j, turn in enumerate(turns):
            if turn["nudge"]:
                rows.append(dict({"session_id": session_id, "kind": turn["nudge"],
                                  "at": turn["at"]}, **answer(turns, j)))
    return rows


def summarize(rows: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    """Counts per group, per kind, and the reply-delay spread."""
    by: Dict[str, Dict[str, int]] = {}
    for row in rows:
        counts = by.setdefault(row["kind"], {g: 0 for g in GROUPS})
        counts[row["group"]] += 1
    delays = sorted(r["delay"] for r in rows if r.get("delay") is not None)
    lags = sorted(r["lag"] for r in rows if r.get("lag") is not None)
    return {
        "total": len(rows),
        "groups": {g: sum(1 for r in rows if r["group"] == g) for g in GROUPS},
        "by_kind": by,
        "delay": _spread(delays),
        "over_herdr_bound": sum(1 for d in delays if d > HERDR_BOUND),
        "lag": _spread(lags),
    }


def _spread(values: Sequence[float]) -> Optional[Dict[str, float]]:
    if not values:
        return None
    return {"min": values[0], "median": round(statistics.median(values), 3),
            "max": values[-1]}


def render(recorded: Dict[str, Any], seen: Dict[str, Any]) -> str:
    out = []
    for title, s in (("recorded wakes (ledgers)", recorded),
                     ("nudges in transcripts", seen)):
        out.append(f"{title}: {s['total']}")
        for kind, counts in sorted(s["by_kind"].items()):
            body = ", ".join(f"{g} {n}" for g, n in counts.items() if n)
            out.append(f"  {kind:10} {body}")
        if s["delay"]:
            d = s["delay"]
            out.append(f"  nudge -> first reply: min {d['min']}s, median {d['median']}s, "
                       f"max {d['max']}s; over {HERDR_BOUND:g}s: {s['over_herdr_bound']}")
        if s.get("lag"):
            g = s["lag"]
            out.append(f"  recorded at -> nudge: min {g['min']}s, median {g['median']}s, "
                       f"max {g['max']}s")
    return "\n".join(out)


def _load(path: Path) -> Optional[Dict[str, Any]]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _read(path: Path) -> List[Dict[str, Any]]:
    with open(path, "r", encoding="utf-8", errors="replace") as fh:
        return read_turns(fh)


def homes(vault: Path) -> List[Path]:
    """``~/.claude`` and every other config dir the vault has on file."""
    out = [Path(os.path.expanduser("~/.claude"))]
    try:
        lines = (vault / ".mnemo" / "claude-config-dirs.jsonl").read_text(encoding="utf-8")
    except OSError:
        lines = ""
    for line in lines.splitlines():
        try:
            path = Path(json.loads(line).get("config_dir"))
        except (ValueError, TypeError, AttributeError):
            continue
        if os.path.normcase(str(path)) not in {os.path.normcase(str(h)) for h in out}:
            out.append(path)
    return out


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--vault", default=None, help="vault root (default: mnemo's configured vault)")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--list", action="store_true",
                    help="one line per recorded wake that did not start")
    args = ap.parse_args(argv)

    if args.vault:
        vault = Path(os.path.expanduser(args.vault))
    else:
        from mnemo.core import config, paths

        vault = Path(paths.vault_root(config.load_config()))
    roots = homes(vault)
    files: Dict[str, Path] = {}
    for home in roots:
        for path in sorted((home / "projects").glob("*/*.jsonl")):
            files.setdefault(path.stem, path)

    wakes = recorded_wakes(_load(vault / ".mnemo" / "pr-follow.json"),
                           _load(vault / ".mnemo" / "resume-wakes.json"))
    rows = match(wakes, lambda sid: _read(files[sid]) if sid in files else None)
    seen_rows = census((sid, _read(path)) for sid, path in files.items()
                       if _mentions_nudge(path))
    report = {"recorded": summarize(rows), "transcripts": summarize(seen_rows)}
    prov = _provenance.provenance(
        __file__, argv, vault=str(vault),
        blind_spots=[_provenance.transcripts_blind_spot(h / "projects") for h in roots] + [
            "resume-wakes.json keeps only the last rewake per session",
            "`mnemo resume` records nothing: its wakes are seen only when the nudge arrived",
        ])
    if args.json:
        print(json.dumps(_provenance.stamp(dict(report, wakes=rows), prov), indent=2))
        return 0
    print(_provenance.line(prov))
    print(render(report["recorded"], report["transcripts"]))
    if args.list:
        for row in rows:
            if row["group"] != STARTED:
                print(f"  {row['group']:13} {row['source']:9} {row['short_id']} at {row['at']:.0f}")
    return 0


def _mentions_nudge(path: Path) -> bool:
    """Cheap pre-filter: only transcripts holding a nudge prefix get parsed."""
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            return any(p in line for line in fh for p in KINDS)
    except OSError:
        return False


if __name__ == "__main__":
    sys.exit(main())
