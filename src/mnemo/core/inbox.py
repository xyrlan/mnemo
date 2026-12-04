"""The ``shared/_inbox/`` review queue: what waits there, and the acts that clear it.

Not :mod:`mnemo.core.extract.inbox`, which is the *writer* — the dispatch that
decides what stages. This is the reader: the queue a maintainer sees, the offer
that puts a page in front of them at session start, and ``promote`` / ``drop``,
the two decisions that take one out.

Why it exists (#380). ``shared/_inbox/`` fills by itself and drained only by a
hand ``mv``: 194 plain staged pages on the real vault on 2026-09-19, median age
5.3 days, oldest 16.2. A staged page is invisible to recall
(``filters.is_consumer_visible`` treats location as the authority on
draft-ness), so everything it holds carries nothing while it waits, and the only
surface that counted them was ``mnemo doctor`` (#375) — which you had to think
to run.

Three bounds keep the offer from becoming a nag. It rides on the session-start
prompt beside a briefing that already costs ~1783 tokens at 90.9% of starts, so
the budget is real:

* at most ``inbox.offerMax`` bullets per block (default 2);
* at most one block per project per ``inbox.offerIntervalHours`` (default 24);
* a page offered is not offered again for ``inbox.offerCooldownDays`` (default
  7), so the queue rotates rather than repeating its head at whoever is
  unlucky enough to start a session.

Every offer and every decision is appended to ``.mnemo/inbox-offers.jsonl``.
That ledger is not bookkeeping for its own sake: before it there was no record
that a page had ever been put in front of anyone, so "pages resolved per week"
and "how long from being shown to being judged" were not answerable questions.
:func:`stats` answers them from it.

The decision stays human, with three exceptions. A page the reference judge held
(#417 — it carries ``reference_gate: generic|narrative``) is archived by
:func:`expire_held` once ``inbox.heldExpiryDays`` have passed since it first
entered the inbox (#429, #518): 44 offers over four days produced 0
decisions, so without an exit "held" meant "kept forever, invisible". It
rests on the judge's measurement, and it is the verdict, not the reason a
page was staged, that decides: a live-capture demotion or a multi-source
page the judge called generic or narrative expires like any other. The
second is a page with the backfill origin (#496): the install review asks the
user once to keep or drop what the backfill learned, and a page they skipped
or never saw expires on the same clock, as the install-review spec
(``design/specs/2026-09-24-install-review-design.md``) decided. The third is
an evidence-gate demotion (#762), on its own window,
``inbox.demotionExpiryDays``: 344 of 512 staged pages on a vault on
2026-10-27 were demotions, against 0 promoted and 0 dropped in two weeks of
offers, so "waits for a human" had come to mean "waits forever" — and they
arrive at ~10 a day against an offer of 2 per block. Most that expire are
ones the judge would keep (#465 measured that population at 72.5% good under
two blind raters, too low to promote unseen), which is why the archive is
undoable rather than a delete: an archived page and a staged one are equally
invisible to recall, and only the archived one stops costing the queue.
Nothing else expires — a multi-source or other page the judge would keep, or
never judged, waits for a human however old. The expiry is logged as
``expired``, never as a decision, and :func:`restore` undoes it (or a drop).

**Outside readers.** mnemo-desktop reads ``inbox-offers.jsonl`` and its ``.1``
(``src-tauri/src/install_review.rs``) for a project's ``promoted`` or
``dropped`` row ``via`` a review. The fields it takes are pinned in
``tests/contracts/vault-files.released.json``: renaming one, dropping it or
changing its type fails ``tests/unit/test_vault_file_contract.py`` unless that
file changes in the same commit. Adding a field is free.
"""
from __future__ import annotations

import json
import shutil
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from mnemo.core.log_utils import iter_rotated_rows, rotate_if_needed

#: Append-only record of offers and decisions, under the vault's ``.mnemo/``.
LEDGER_REL = ".mnemo/inbox-offers.jsonl"
#: Same cap and shape as ``learned.jsonl``; ``log_utils`` rotates to ``.1``.
MAX_BYTES = 1_048_576

#: Ledger event names. ``offered`` is written by the session-start block,
#: ``expired`` by the extraction run, the rest by ``mnemo inbox``.
OFFERED = "offered"
PROMOTED = "promoted"
DROPPED = "dropped"
EXPIRED = "expired"
RESTORED = "restored"

#: Where a dropped page is archived before it is unlinked.
DROPPED_ARCHIVE_PREFIX = "dropped-"
#: Where an expired page is archived. Its own prefix, so an archive listing
#: says which pages a human threw away and which ran out of time.
EXPIRED_ARCHIVE_PREFIX = "expired-"
#: ``inbox.heldExpiryDays`` when config does not say (#429). The one window
#: both expiring kinds share — judge-held and undecided backfill pages (#496) —
#: so read it through :func:`held_expiry_days` or :func:`expires_at`, never
#: restate it.
HELD_EXPIRY_DAYS = 14
#: ``inbox.demotionExpiryDays`` when config does not say (#762): the window
#: for an evidence-gate demotion the judge did not hold. Read it through
#: :func:`demotion_expiry_days` or :func:`expires_at`, never restate it.
DEMOTION_EXPIRY_DAYS = 14

#: Why :func:`expire_held` archived a page, on :attr:`DecisionResult.why`.
WHY_HELD = "held"
WHY_BACKFILL = "backfill"
WHY_DEMOTION = "demotion"

#: Frontmatter key the extractor stamps on a page the first time it stages it
#: (#518), and carries over on every later rewrite of the same staged key.
#: What the expiry window is counted from; see :func:`first_staged`.
STAGED_AT = "staged_at"

#: The ``reference_gate`` frontmatter values a staged page may carry: the
#: reference judge's category, written on a page it staged (#417) or on an
#: evidence-gate demotion it rated (#432). Anything else reads as unjudged.
GATE_VERDICTS = ("generic", "narrative", "technique", "system")
#: Verdicts the judge would keep live — the pages a decision is worth most on.
_GATE_KEEP = ("technique", "system")
#: Verdicts the judge would let expire.
_GATE_LET_GO = ("generic", "narrative")
#: How a verdict reads next to a page's age and reason.
_GATE_LABELS = {
    "generic": "generic",
    "narrative": "narrative",
    "technique": "technique",
    "system": "system knowledge",
}


@dataclass(frozen=True)
class StagedPage:
    """One plain page waiting in ``shared/_inbox/<type>/``.

    ``key`` is ``<type>/<slug>`` — the same spelling ``mnemo rewrites`` uses
    for a staged rewrite, so the two review surfaces name a page the same way.
    """

    path: Path
    key: str
    type: str
    slug: str
    name: str
    description: str
    projects: tuple[str, ...]
    reason: str
    mtime: float
    #: Staged on the reference judge's G/N verdict (#429) — the only pages
    #: :func:`expire_held` may archive.
    gate_held: bool = False
    #: The judge's ``reference_gate`` verdict — one of :data:`GATE_VERDICTS`,
    #: or ``""`` when the page was never judged (#433).
    gate_verdict: str = ""
    #: Carries the backfill origin stamp (#496), whatever else happened to it
    #: since — :func:`expire_held` archives it once nobody decided it.
    backfill: bool = False
    #: Carries the evidence-gate demotion marker (#762) — expires on
    #: ``inbox.demotionExpiryDays`` unless the judge held it first.
    demoted: bool = False
    #: When the page first entered the inbox (#518), as :func:`first_staged`
    #: reads it. None on a page built without one: :attr:`staged_since` then
    #: falls back to :attr:`mtime`.
    staged_at: float | None = None

    @property
    def staged_since(self) -> float:
        """When the page first entered the inbox — what its expiry counts from."""
        return self.mtime if self.staged_at is None else self.staged_at

    @property
    def expiry_why(self) -> str:
        """:data:`WHY_HELD`, :data:`WHY_BACKFILL`, :data:`WHY_DEMOTION`, or ``""``.

        ``""`` is a page that never expires. First match wins, and the order
        decides the window: a demotion the judge held expires as a held page.
        """
        if self.gate_held:
            return WHY_HELD
        if self.backfill:
            return WHY_BACKFILL
        if self.demoted:
            return WHY_DEMOTION
        return ""

    @property
    def gate_label(self) -> str:
        """``judge: <verdict>`` for a judged page, ``""`` for an unjudged one."""
        label = _GATE_LABELS.get(self.gate_verdict, "")
        return f"judge: {label}" if label else ""

    def age_days(self, now: float | None = None) -> int:
        import time

        ref = time.time() if now is None else now
        return max(0, int((ref - self.mtime) // 86400))


def median(values: list) -> float | None:
    """The median of *values*, or None when there are none.

    Module-level because two surfaces quote it — the ``mnemo inbox`` listing
    and ``--stats`` — and a queue that reports two different medians of the
    same pages is a queue nobody trusts.
    """
    if not values:
        return None
    ordered = sorted(values)
    mid = len(ordered) // 2
    if len(ordered) % 2:
        return float(ordered[mid])
    return (float(ordered[mid - 1]) + float(ordered[mid])) / 2


def _mtime(path: Path) -> float:
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


def first_staged(fm: dict, mtime: float) -> float:
    """When a page first entered the inbox, as an epoch. Never raises.

    Its :data:`STAGED_AT` stamp, which the extractor writes on first staging
    and carries over on every rewrite (#518). A page staged before the stamp
    existed has only its mtime, so that is the fallback — and the stamp a
    later rewrite writes on it (:func:`staged_at_for`), so the two agree.
    Never later than *mtime*: a file cannot have entered the inbox after it
    was last written, and a hand-edited future stamp must not postpone an
    expiry.
    """
    ts = _parse_ts(str((fm or {}).get(STAGED_AT) or ""))
    if ts is None:
        return mtime
    try:
        return min(ts.timestamp(), mtime)
    except (OverflowError, OSError, ValueError):
        return mtime


def staged_at_for(target: Path, now: datetime | None = None) -> str:
    """The :data:`STAGED_AT` stamp to write on *target*, which is about to be (re)staged.

    A rewrite of a page already staged keeps the time it first entered the
    inbox (#518) — its stamp, or its mtime when it has none — so re-deriving
    a recurring lesson does not restart its expiry. A page not on disk is
    entering the inbox now. Local time, second precision, the same spelling
    the ledger writes.
    """
    from mnemo.core.filters import parse_frontmatter

    target = Path(target)
    try:
        mtime = target.stat().st_mtime
    except OSError:
        return (now or datetime.now()).isoformat(timespec="seconds")
    try:
        fm = parse_frontmatter(target.read_text(encoding="utf-8", errors="replace")) or {}
    except OSError:
        fm = {}
    return datetime.fromtimestamp(first_staged(fm, mtime)).isoformat(timespec="seconds")


def _reason_for(fm: dict) -> str:
    """Why this page is staged — which decides what a reviewer does with it.

    Same order and same predicates as the ``doctor`` line (#375), so the two
    surfaces cannot disagree about a page's bucket: a demoted page carries the
    backfill stamp too when it came from a transcript, and the demotion is what
    the evidence gate did to it last.
    """
    from mnemo.core.backfill.origin import is_backfill_frontmatter
    from mnemo.core.extract.demotion import is_demoted_frontmatter

    if is_demoted_frontmatter(fm):
        return "demotion"
    if is_backfill_frontmatter(fm):
        return "backfill"
    if len(fm.get("sources") or []) >= 2:
        return "multi-source"
    return "other"


def _gate_verdict(fm: dict) -> str:
    value = str(fm.get("reference_gate") or "").strip().lower()
    return value if value in GATE_VERDICTS else ""


def _offer_rank(page: StagedPage) -> int:
    """Which pages the offer spends its slots on first (#433).

    The judge's keeps (``technique``/``system``) first: they are invisible to
    recall until a human promotes them and nothing else will ever move them.
    Its let-gos (``generic``/``narrative``) last: they expire on their own
    after ``inbox.heldExpiryDays``, so a slot spent on one is a slot spent on
    a page the queue was going to shed anyway. Unjudged pages sit between —
    no verdict says which side they fall on.
    """
    if page.gate_verdict in _GATE_KEEP:
        return 0
    if page.gate_verdict in _GATE_LET_GO:
        return 2
    return 1


def staged_pages(vault_root: Path, *, project: str | None = None) -> list[StagedPage]:
    """Every plain staged page, oldest first. Never raises.

    Scope is :func:`filters.iter_staged_pages` — the ``_inbox/<type>/`` dirs
    every writer targets, not an ``rglob`` of ``_inbox``, which would count the
    archive copies an older ``mnemo rewrites`` left behind.

    ``.proposed.md`` siblings are excluded: they are rewrites of a live rule and
    ``mnemo rewrites`` already owns them. Oldest first because age is what this
    queue is judged on; promoting the head is what moves the median.

    ``project`` filters to pages attributable to it, by the same rule the
    activation index uses (``bots/<name>/`` in a source path, else a
    ``project``/``projects`` key). A page with no attributable project — 2 of
    194 on the real vault — is returned only when ``project`` is None.
    """
    from mnemo.core.backfill.origin import is_backfill_frontmatter
    from mnemo.core.extract.demotion import is_demoted_frontmatter
    from mnemo.core.extract.reference_gate import is_held_frontmatter
    from mnemo.core.filters import is_proposed_sibling, iter_staged_pages, parse_frontmatter
    from mnemo.core.rule_activation.index import projects_for_rule

    out: list[StagedPage] = []
    for path in iter_staged_pages(Path(vault_root)):
        if is_proposed_sibling(path):
            continue
        try:
            fm = parse_frontmatter(path.read_text(encoding="utf-8", errors="replace")) or {}
        except OSError:
            continue
        page_type = path.parent.name
        slug = path.stem
        mtime = _mtime(path)
        projects = tuple(projects_for_rule(fm.get("sources") or [], frontmatter=fm))
        if project is not None and project not in projects:
            continue
        out.append(StagedPage(
            path=path,
            key=f"{page_type}/{slug}",
            type=page_type,
            slug=slug,
            name=str(fm.get("name") or slug),
            description=str(fm.get("description") or ""),
            projects=projects,
            reason=_reason_for(fm),
            mtime=mtime,
            gate_held=is_held_frontmatter(fm),
            gate_verdict=_gate_verdict(fm),
            backfill=is_backfill_frontmatter(fm),
            demoted=is_demoted_frontmatter(fm),
            staged_at=first_staged(fm, mtime),
        ))
    out.sort(key=lambda p: (p.mtime, p.key))
    return out


# ---------------------------------------------------------------------------
# The ledger
# ---------------------------------------------------------------------------


def ledger_path(vault_root: Path) -> Path:
    return Path(vault_root) / LEDGER_REL


def read_ledger(vault_root: Path) -> list[dict]:
    """Every ledger row, oldest first, rotated file included. Never raises."""
    try:
        return [
            row for row in iter_rotated_rows(ledger_path(vault_root))
            if row.get("key") and row.get("event")
        ]
    except Exception:  # noqa: BLE001 — every caller is on a hook or CLI path
        return []


def record(
    vault_root: Path,
    *,
    event: str,
    key: str,
    project: str | None = None,
    session_id: str | None = None,
    via: str | None = None,
) -> None:
    """Append one row. Never raises — a ledger row is not worth a session.

    ``via`` is written only when given (:data:`VIA_REVIEW`), so every row
    written before it existed, and every one written without it, keeps its
    shape.

    ``newline=""``: no CRLF translation on Windows. The rotation cap is a byte
    budget, and a row costing one more byte per line there would rotate the
    same ledger at a different record on a different platform.
    """
    try:
        path = ledger_path(vault_root)
        path.parent.mkdir(parents=True, exist_ok=True)
        rotate_if_needed(path, MAX_BYTES)
        row = {
            "ts": datetime.now().isoformat(timespec="seconds"),
            "event": event,
            "key": key,
            "project": project or "",
            "session_id": session_id or "",
        }
        if via:
            row["via"] = via
        with open(path, "a", encoding="utf-8", newline="") as fh:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
            fh.flush()
    except Exception:  # noqa: BLE001 — runs inside the session-start hook
        return None


def _parse_ts(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def last_offered(vault_root: Path) -> dict[str, datetime]:
    """Newest ``offered`` timestamp per page key. Never raises."""
    out: dict[str, datetime] = {}
    for row in read_ledger(vault_root):
        if row.get("event") != OFFERED:
            continue
        ts = _parse_ts(row.get("ts"))
        if ts is None:
            continue
        key = str(row["key"])
        if key not in out or ts > out[key]:
            out[key] = ts
    return out


def last_block_at(vault_root: Path, project: str) -> datetime | None:
    """When this project was last shown a block, from its newest offer row."""
    return _newest_offer(read_ledger(vault_root), project)


def _newest_offer(rows: list[dict], project: str | None) -> datetime | None:
    """Newest ``offered`` time in *rows* for *project*, or for any project when None."""
    newest: datetime | None = None
    for row in rows:
        if row.get("event") != OFFERED:
            continue
        if project is not None and str(row.get("project") or "") != project:
            continue
        ts = _parse_ts(row.get("ts"))
        if ts is not None and (newest is None or ts > newest):
            newest = ts
    return newest


# ---------------------------------------------------------------------------
# The offer
# ---------------------------------------------------------------------------


#: Ledger events a human wrote: any of them in the idle window means someone is
#: reviewing, and the offer goes back to its daily pace (#762).
_HUMAN_EVENTS = (PROMOTED, DROPPED, RESTORED)


def offer_settings(cfg: dict) -> dict:
    """The bounds, resolved from config with the documented defaults."""
    raw = (cfg or {}).get("inbox") or {}

    def _int(key: str, default: int) -> int:
        try:
            return int(raw.get(key, default))
        except (TypeError, ValueError):
            return default

    return {
        "enabled": bool(raw.get("offerOnSessionStart", True)),
        "max": max(0, _int("offerMax", 2)),
        "cooldown_days": max(0, _int("offerCooldownDays", 7)),
        "interval_hours": max(0, _int("offerIntervalHours", 24)),
        "idle_days": max(0, _int("offerIdleDays", 7)),
        "idle_interval_hours": max(0, _int("offerIdleIntervalHours", 168)),
    }


def _idle(rows: list[dict], *, idle_days: int, ref: datetime) -> bool:
    """Has the queue been offered for *idle_days* with no human decision in them?

    Both halves are needed. Without the first, a vault whose first block went
    out an hour ago would read as ignored; without the second, as reviewed.
    """
    if idle_days <= 0:
        return False
    since = ref - timedelta(days=idle_days)
    first_offer: datetime | None = None
    for row in rows:
        ts = _parse_ts(row.get("ts"))
        if ts is None:
            continue
        if row.get("event") in _HUMAN_EVENTS and ts >= since:
            return False
        if row.get("event") == OFFERED and (first_offer is None or ts < first_offer):
            first_offer = ts
    return first_offer is not None and first_offer <= since


def offer_idle(vault_root: Path, *, cfg: dict, now: datetime | None = None) -> bool:
    """True while the offer is backed off (#762): offered, and nobody deciding. Never raises."""
    try:
        settings = offer_settings(cfg)
        return _idle(read_ledger(vault_root), idle_days=settings["idle_days"],
                     ref=now or datetime.now())
    except Exception:  # noqa: BLE001 — runs inside the session-start hook
        return False


def pick_offers(
    vault_root: Path,
    project: str,
    *,
    cfg: dict,
    now: datetime | None = None,
) -> tuple[list[StagedPage], int]:
    """``(pages to offer, total staged for this project)``. Never raises.

    The bounds are checked cheapest first, and the order is load-bearing: this
    runs on every session start, while the block it feeds is emitted at most
    once a day per project. Reading the ledger is a few kilobytes; walking the
    queue means parsing the frontmatter of every staged page — 40 ms over the
    195 on the maintainer's vault — so a session the interval will silence must
    never pay for it. A silenced call therefore reports ``0`` waiting: nobody
    reads a total that comes with no pages, and counting it would cost exactly
    what this ordering saves.

    The pages offered are not the queue's head but the fresh pages ordered by
    :func:`_offer_rank` — the judge's keeps, then the unjudged, then the pages
    it would let expire — oldest first within each. By age alone, the
    130 evidence-gate demotions the judge rated on 2026-09-22 (G 69, N 3,
    S 41, T 17) would spend most slots on the 72 that expire regardless.

    The backoff (#762). While :func:`_idle` — offered for ``offerIdleDays``
    and nothing promoted, dropped or restored in them — the vault gets one
    block per ``offerIdleIntervalHours`` across every project, not one per
    project per day: 36 blocks over 2026-10-13..28 on a vault with 0
    decisions, each one context in a session that was told not to act on it.
    The first decision restores the daily pace.
    """
    try:
        settings = offer_settings(cfg)
        if not settings["enabled"] or settings["max"] == 0:
            return [], 0
        ref = now or datetime.now()
        rows = read_ledger(vault_root)
        interval = settings["interval_hours"]
        if interval:
            previous = _newest_offer(rows, project)
            if previous is not None and ref - previous < timedelta(hours=interval):
                return [], 0
        idle_interval = settings["idle_interval_hours"]
        if idle_interval and _idle(rows, idle_days=settings["idle_days"], ref=ref):
            previous = _newest_offer(rows, None)
            if previous is not None and ref - previous < timedelta(hours=idle_interval):
                return [], 0
        waiting = staged_pages(vault_root, project=project)
        if not waiting:
            return [], 0
        cooldown = timedelta(days=settings["cooldown_days"])
        offered = last_offered(vault_root)
        fresh = [
            page for page in waiting
            if settings["cooldown_days"] == 0
            or page.key not in offered
            or ref - offered[page.key] >= cooldown
        ]
        # Stable sort: oldest first within each group, as ``waiting`` is.
        fresh.sort(key=_offer_rank)
        return fresh[: settings["max"]], len(waiting)
    except Exception:  # noqa: BLE001 — runs inside the session-start hook
        return [], 0


# ---------------------------------------------------------------------------
# The two decisions
# ---------------------------------------------------------------------------


@dataclass
class DecisionResult:
    """What a :func:`promote` or :func:`drop` actually did."""

    ok: bool
    message: str
    moved_to: Path | None = None
    state_updated: bool = False
    #: Set by :func:`expire_held`: which rule expired the page.
    why: str = ""


def _state_path(vault_root: Path) -> Path:
    return Path(vault_root) / ".mnemo" / "extraction-state.json"


def _update_state_entry(vault_root: Path, key: str, *, status: str, page: Path | None) -> bool:
    """Set the extraction entry's ``status`` (and hash) to match what is on disk.

    The extractor's ledger is how it decides what to do with a slug next run.
    Left alone, a promoted page's entry still says ``inbox``: the next run finds
    the staging file gone and the sacred one present, flips the status itself
    and stages an ``.update-proposed.md`` for a source that has not changed
    (``branches/inbox_flow._handle_inbox_status``). Writing the status here is
    what makes ``promote`` different from the ``mv`` it replaces.

    A ``drop`` writes ``dismissed``, which ``_handle_dismissed`` honours: the
    page does not come back unless the user runs ``mnemo extract --force``.

    Returns False when there is no entry for the key — imported and
    hand-written pages have none, and inventing one would give the extractor a
    source hash no source ever produced. Never raises.
    """
    from mnemo.core.extract.inbox.io import content_hash
    from mnemo.core.extract.inbox.state_io import write_state_bytes

    path = _state_path(vault_root)
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    entries = state.get("entries")
    if not isinstance(entries, dict):
        return False
    entry = entries.get(key)
    if not isinstance(entry, dict):
        return False
    entry["status"] = status
    if page is not None:
        try:
            entry["written_hash"] = content_hash(page)
        except OSError:
            pass
    try:
        write_state_bytes(path, json.dumps(state, indent=2).encode("utf-8"))
    except OSError:
        return False
    return True


def _rebuild_indexes(vault_root: Path) -> None:
    """Make a promoted page reachable now, not after the next session start.

    Best-effort, and each index on its own: the page is already in the sacred
    dir, so a failed rebuild costs it visibility until the next hook rebuild,
    never the promotion. Same shape as ``reclassify_apply``.
    """
    from mnemo.core import errors

    try:
        from mnemo.core import rule_activation
        rule_activation.write_index(vault_root, rule_activation.build_index(vault_root))
    except Exception as exc:  # noqa: BLE001
        errors.log_error(vault_root, "inbox.rule_activation_index", exc)
    try:
        from mnemo.core.reflex import index as reflex_index
        reflex_index.write_index(vault_root, reflex_index.build_index(vault_root))
    except Exception as exc:  # noqa: BLE001
        errors.log_error(vault_root, "inbox.reflex_index", exc)


def promote(
    vault_root: Path, page: StagedPage, *, project: str | None = None,
    via: str | None = None, rebuild: bool = True, session_id: str | None = None,
) -> DecisionResult:
    """Move a staged page into ``shared/<type>/`` and make it reachable.

    Refuses when a live page already holds the destination: that is two texts
    with one identity, and picking a winner here would silently drop one of
    them. ``mnemo rewrites`` is the surface for reconciling the two.

    The page's bytes are not touched. A demoted page keeps its
    ``demoted_from:`` line and a staged one keeps ``needs-review`` in ``tags``;
    both are history, and neither decides visibility — location does
    (``filters.is_consumer_visible``), which is exactly what this changes.

    ``rebuild=False`` leaves the indexes to the caller: :func:`decide_many`
    rebuilds once after a batch rather than once per page.
    """
    vault_root = Path(vault_root)
    dest = vault_root / "shared" / page.type / f"{page.slug}.md"
    if dest.exists():
        return DecisionResult(
            ok=False,
            message=(
                f"shared/{page.type}/{page.slug}.md already exists — two texts, one "
                "identity. Compare them and keep one; `mnemo rewrites` merges a "
                "staged rewrite of a live rule."
            ),
        )
    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(page.path), str(dest))
    except OSError as exc:
        return DecisionResult(ok=False, message=f"could not move {page.key}: {exc}")

    state_updated = _update_state_entry(vault_root, page.key, status="promoted", page=dest)
    if rebuild:
        _rebuild_indexes(vault_root)
    record(vault_root, event=PROMOTED, key=page.key, project=project, via=via,
           session_id=session_id)
    return DecisionResult(
        ok=True,
        message=f"promoted {page.key} → shared/{page.type}/{page.slug}.md",
        moved_to=dest,
        state_updated=state_updated,
    )


def _archive_out(
    vault_root: Path, page: StagedPage, *, prefix: str, event: str,
    project: str | None, verb: str, via: str | None = None, session_id: str | None = None,
) -> DecisionResult:
    """Copy *page* under ``shared/_archive/<prefix><stamp>/``, then unlink it.

    Shared by :func:`drop` and :func:`expire_held`, which differ only in who
    decided: the entry goes ``dismissed`` either way, so a later extraction
    does not stage the same slug again from an unchanged source.
    """
    vault_root = Path(vault_root)
    stamp = datetime.now().strftime("%Y%m%dT%H%M%S")
    arch = vault_root / "shared" / "_archive" / f"{prefix}{stamp}" / page.type
    try:
        arch.mkdir(parents=True, exist_ok=True)
        dest = arch / page.path.name
        dest.write_bytes(page.path.read_bytes())
        page.path.unlink()
    except OSError as exc:
        return DecisionResult(ok=False, message=f"could not archive {page.key}: {exc}")

    state_updated = _update_state_entry(vault_root, page.key, status="dismissed", page=None)
    record(vault_root, event=event, key=page.key, project=project, via=via,
           session_id=session_id)
    return DecisionResult(
        ok=True,
        message=f"{verb} {page.key}; archived to {dest.relative_to(vault_root).as_posix()}",
        moved_to=dest,
        state_updated=state_updated,
    )


def drop(
    vault_root: Path, page: StagedPage, *, project: str | None = None, via: str | None = None,
    session_id: str | None = None,
) -> DecisionResult:
    """Archive a staged page, then delete it from the queue.

    Archived first, always. Extraction re-derives a page from its source, so a
    drop is reversible only while that source still says the same thing — which
    makes "reject is not permanent" true of the decision and false of the text.
    ``mnemo rewrites --reject`` archives for the same reason, and
    :func:`restore` brings the archived copy back.
    """
    return _archive_out(vault_root, page, prefix=DROPPED_ARCHIVE_PREFIX,
                        event=DROPPED, project=project, verb="dropped", via=via,
                        session_id=session_id)


def held_expiry_days(cfg: dict) -> int:
    """``inbox.heldExpiryDays``, or :data:`HELD_EXPIRY_DAYS`. ``0`` turns expiry off."""
    raw = ((cfg or {}).get("inbox") or {}).get("heldExpiryDays", HELD_EXPIRY_DAYS)
    try:
        return max(0, int(raw))
    except (TypeError, ValueError):
        return HELD_EXPIRY_DAYS


def demotion_expiry_days(cfg: dict) -> int:
    """``inbox.demotionExpiryDays``, or :data:`DEMOTION_EXPIRY_DAYS`. ``0`` turns it off."""
    raw = ((cfg or {}).get("inbox") or {}).get("demotionExpiryDays", DEMOTION_EXPIRY_DAYS)
    try:
        return max(0, int(raw))
    except (TypeError, ValueError):
        return DEMOTION_EXPIRY_DAYS


def expiry_days(cfg: dict, why: str) -> int:
    """The window a page expiring for *why* gets; ``0`` when it never expires."""
    if why == WHY_DEMOTION:
        return demotion_expiry_days(cfg)
    if why in (WHY_HELD, WHY_BACKFILL):
        return held_expiry_days(cfg)
    return 0


def restored_keys(vault_root: Path) -> frozenset:
    """Keys a human pulled back out of the archive — they never expire again."""
    return frozenset(str(r["key"]) for r in read_ledger(vault_root) if r.get("event") == RESTORED)


def expires_at(
    page: StagedPage, cfg: dict | None = None, *, restored: frozenset = frozenset(),
) -> datetime | None:
    """When :func:`expire_held` will archive *page*, or None if it never will.

    The one place the rule is spelled for a reader (#496): the install-review
    listing's ``expires_at`` comes from here, and :func:`expire_held` archives
    a page once this time has passed, so the two cannot drift. The window
    counts from :attr:`StagedPage.staged_since` — when the page first entered
    the inbox, not its last write (#518).
    Pass :func:`restored_keys` as *restored* so a restored page reads None.
    The sweep runs at the end of an extraction, so a page is archived at the
    first extraction on or after this time, not at it. The window is
    :func:`expiry_days` for the page's :attr:`StagedPage.expiry_why`.
    """
    days = expiry_days(cfg or {}, page.expiry_why)
    if days <= 0 or page.key in restored:
        return None
    return datetime.fromtimestamp(page.staged_since) + timedelta(days=days)


def expire_held(
    vault_root: Path, *, days: int, demotion_days: int = 0, now: datetime | None = None,
) -> list[DecisionResult]:
    """Archive every expiring page whose window has passed. Never raises.

    *days* is the held and backfill window (``inbox.heldExpiryDays``),
    *demotion_days* the demotion one (``inbox.demotionExpiryDays``, #762);
    ``0`` turns that kind off, and the default keeps a caller that predates
    demotion expiry from archiving demotions.

    Nothing on a sync satellite (#643): ``shared/_inbox`` is the primary's.

    Counted from when the page first entered the inbox (:func:`first_staged`),
    not from its last write (#518). This used to be the file's mtime, on the
    reasoning that a rewrite is new evidence the judge has just looked at. It
    is, and the judge's new verdict is honoured — a page it now keeps stops
    expiring — but restarting the clock on it was wrong: the extractor
    rewrites a staged page whenever the lesson is re-derived, and the pages
    the judge calls ``generic`` (standard practice) are the ones re-derived
    most, so they reset their own window and never left the queue.

    Two kinds expire, on one window: the judge-held pages
    (:attr:`StagedPage.gate_held`, #429) and the backfill-origin pages nobody
    decided (:attr:`StagedPage.backfill`, #496). Never one a human restored —
    pulling a page back out of the archive is a decision to keep it waiting.
    Offered or not makes no difference: at ``inbox.offerMax`` = 2 offers a
    day per project, most held pages would never be shown, and an exit gated
    on being shown would not bound the queue. Each result's ``why`` says
    which rule archived it. A demotion expires on *demotion_days* (#762),
    unless the judge held it, which makes it a held page on *days*.
    """
    days, demotion_days = max(0, days), max(0, demotion_days)
    if not days and not demotion_days:
        return []
    from mnemo.core.sync import roles as sync_roles

    if sync_roles.is_satellite(vault_root):
        return []
    try:
        ref = now or datetime.now()
        cfg = {"inbox": {"heldExpiryDays": days, "demotionExpiryDays": demotion_days}}
        restored = restored_keys(vault_root)
        out: list[DecisionResult] = []
        for page in staged_pages(vault_root):
            # The listing's own function (#496), so the sweep archives exactly
            # what ``mnemo inbox --json`` says is due.
            due = expires_at(page, cfg, restored=restored)
            if due is None or due > ref:
                continue
            why = page.expiry_why
            project = page.projects[0] if page.projects else None
            result = _archive_out(vault_root, page, prefix=EXPIRED_ARCHIVE_PREFIX,
                                  event=EXPIRED, project=project, verb="expired")
            result.why = why
            out.append(result)
        return out
    except Exception:  # noqa: BLE001 — runs at the end of every extraction
        return []


def _archived_copies(vault_root: Path, key: str) -> list[Path]:
    """Every archived copy of *key* a drop or an expiry left, newest first."""
    page_type, _, slug = key.partition("/")
    archive = Path(vault_root) / "shared" / "_archive"
    found = []
    for prefix in (DROPPED_ARCHIVE_PREFIX, EXPIRED_ARCHIVE_PREFIX):
        for path in archive.glob(f"{prefix}*/{page_type}/{slug}.md"):
            # The stamp, not the prefix, orders them: a page dropped after it
            # was restored from an expiry is newer than the expiry.
            found.append((path.parent.parent.name[len(prefix):], path))
    return [p for _, p in sorted(found, reverse=True)]


def restore(vault_root: Path, key: str, *, project: str | None = None) -> DecisionResult:
    """Put the newest archived copy of *key* back in ``shared/_inbox/``.

    Undoes an expiry or a drop. The state entry goes back to ``inbox`` so the
    extractor treats the page as staged again, and the ``restored`` row keeps
    :func:`expire_held` off it for good. Refuses when the slug is staged or
    live again already: two texts, one identity, same as :func:`promote`.
    """
    vault_root = Path(vault_root)
    page_type, _, slug = key.partition("/")
    if not page_type or not slug:
        return DecisionResult(ok=False, message=f"{key}: expected <type>/<slug>")
    copies = _archived_copies(vault_root, key)
    if not copies:
        return DecisionResult(ok=False, message=f"no dropped or expired copy of {key} in shared/_archive/")
    for where in (f"_inbox/{page_type}", page_type):
        if (vault_root / "shared" / where / f"{slug}.md").exists():
            return DecisionResult(
                ok=False,
                message=f"shared/{where}/{slug}.md already exists — {key} is back; nothing restored",
            )
    dest = vault_root / "shared" / "_inbox" / page_type / f"{slug}.md"
    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(copies[0]), str(dest))
    except OSError as exc:
        return DecisionResult(ok=False, message=f"could not restore {key}: {exc}")

    state_updated = _update_state_entry(vault_root, key, status="inbox", page=dest)
    record(vault_root, event=RESTORED, key=key, project=project)
    return DecisionResult(
        ok=True,
        message=f"restored {key} → shared/_inbox/{page_type}/{slug}.md",
        moved_to=dest,
        state_updated=state_updated,
    )


# ---------------------------------------------------------------------------
# The review: one listing, many decisions (#495)
# ---------------------------------------------------------------------------

#: ``via`` on a ledger row a batch or terminal review wrote (#495). A single
#: ``mnemo inbox --promote KEY`` typed in a terminal writes no ``via``
#: (:data:`VIA_SESSION` when a session typed it), so the install review's
#: drain can be told apart from the one the session-start offer drives.
VIA_REVIEW = "review"
#: ``via`` on a single decision run from inside a Claude Code session (#762):
#: the session-start offer relayed, the maintainer answered, the session typed
#: the command. Read from :data:`SESSION_ENV`, which Claude Code exports to
#: every command it runs.
VIA_SESSION = "session"
SESSION_ENV = "CLAUDE_CODE_SESSION_ID"


def session_via() -> tuple[str | None, str | None]:
    """``(via, session_id)`` for a single decision: who is typing it. Never raises."""
    import os

    sid = (os.environ.get(SESSION_ENV) or "").strip()
    return (VIA_SESSION, sid) if sid else (None, None)
#: How much of a page's body the JSON listing carries (#495).
EXCERPT_CHARS = 300


def match(pages: list[StagedPage], key: str) -> tuple[StagedPage | None, str]:
    """Find one page by ``<type>/<slug>`` or by a bare slug. ``(page, error)``.

    A bare slug is accepted only while it is unambiguous. Two types can hold
    the same slug — the cross-type duplicates #187 measured are exactly that —
    and guessing between them would act on the wrong page silently.
    """
    exact = [p for p in pages if p.key == key]
    if len(exact) == 1:
        return exact[0], ""
    by_slug = [p for p in pages if p.slug == key]
    if len(by_slug) == 1:
        return by_slug[0], ""
    if len(by_slug) > 1:
        names = ", ".join(sorted(p.key for p in by_slug))
        return None, f"{key} is staged under more than one type: {names}"
    return None, f"no staged page for {key}"


def _excerpt(path: Path) -> str:
    """The first :data:`EXCERPT_CHARS` of the body, secrets redacted.

    Redacted *before* it is cut: a cut can halve a token, and half a token is
    no longer a shape the patterns recognise but is still half a secret.
    """
    from mnemo.core.extract.scanner import parse_frontmatter
    from mnemo.core.redact import redact_secrets

    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    _, body = parse_frontmatter(text)
    clean, _ = redact_secrets(body.strip())
    return clean[:EXCERPT_CHARS]


#: The version of the two ``--json`` documents below (#673). A document
#: without it came from a mnemo that predates the field — one whose listing
#: has no reason, age or header, and whose ``--stats --json`` is not JSON.
JSON_SCHEMA_VERSION = 1


def _local_iso(epoch: float) -> str:
    """Naive local time, second precision — how every mnemo time is spelled."""
    return datetime.fromtimestamp(epoch).isoformat(timespec="seconds")


def page_record(
    page: StagedPage, *, cfg: dict, restored: frozenset, now: float | None = None,
) -> dict:
    """One ``pages[]`` row of the ``--json`` listing — the shape the desktop reads.

    ``expires_at`` is :func:`expires_at`'s answer, the rule the sweep itself
    runs (#496), so the date shown is the date it happens.

    Two times, because a rewritten page has two ages (#673): ``staged_at`` is
    when it first entered the inbox, which the expiry counts from;
    ``modified_at`` is its last write, which the text listing's age counts
    from. ``age_days`` is that age as the text prints it, against *now* — the
    document's ``generated_at`` — and a reader that outlives the moment
    recounts it from ``modified_at``. ``reason`` and ``judge`` are values, not
    the labels the terminal prints: ``judge`` is the ``reference_gate``
    verdict, or None for a page the judge never answered.
    """
    ends = expires_at(page, cfg, restored=restored)
    return {
        "key": page.key,
        "type": page.type,
        "name": page.name,
        "description": page.description,
        "excerpt": _excerpt(page.path),
        "staged_at": _local_iso(page.staged_since),
        "expires_at": ends.isoformat(timespec="seconds") if ends else None,
        "reason": page.reason,
        "judge": page.gate_verdict or None,
        "modified_at": _local_iso(page.mtime),
        "age_days": page.age_days(now),
    }


def listing(
    vault_root: Path, pages: list[StagedPage], *, project: str | None, origin: str, cfg: dict,
    other: int = 0, now: float | None = None,
) -> dict:
    """The ``mnemo inbox --json`` document for *pages*, already scoped by the caller.

    ``median_age_days``/``oldest_age_days`` are the text header's, over the
    pages listed; ``other_projects`` is the count the text sends to
    ``mnemo inbox --all`` — 0 under ``--all``, where nothing is left out.
    """
    import time

    ref = time.time() if now is None else now
    restored = restored_keys(vault_root)
    counts: dict[str, int] = {}
    for page in pages:
        counts[page.type] = counts.get(page.type, 0) + 1
    ages = sorted(p.age_days(ref) for p in pages)
    return {
        "schema_version": JSON_SCHEMA_VERSION,
        "generated_at": _local_iso(ref),
        "project": project,
        "origin": origin,
        "pages": [page_record(p, cfg=cfg, restored=restored, now=ref) for p in pages],
        "counts": counts,
        "median_age_days": median(ages),
        "oldest_age_days": ages[-1] if ages else None,
        "other_projects": other,
    }


@dataclass
class Outcome:
    """One key of a batch: what was asked, which page it named, what happened."""

    key: str
    page_key: str | None
    result: DecisionResult


def decide_many(
    vault_root: Path, keys: list[str], *, action: str, via: str | None = VIA_REVIEW,
) -> list[Outcome]:
    """Promote or drop every key in *keys*, in order. Never raises.

    A failure on one key never stops the rest: each is matched against the
    queue as it stands after the ones before it, and anything a single
    decision raises is that key's failure. A key repeated in the batch is
    decided once. The indexes are rebuilt once at the end when anything was
    promoted — once per page would cost a 56-page review 56 rebuilds.
    """
    if action not in (PROMOTED, DROPPED):
        raise ValueError(f"action must be {PROMOTED!r} or {DROPPED!r}, got {action!r}")
    vault_root = Path(vault_root)
    pool = staged_pages(vault_root)
    out: list[Outcome] = []
    for key in dict.fromkeys(keys):
        page, err = match(pool, key)
        if page is None:
            out.append(Outcome(key, None, DecisionResult(ok=False, message=err)))
            continue
        project = page.projects[0] if page.projects else None
        try:
            if action == PROMOTED:
                result = promote(vault_root, page, project=project, via=via, rebuild=False)
            else:
                result = drop(vault_root, page, project=project, via=via)
        except Exception as exc:  # noqa: BLE001 — one key's failure is that key's
            result = DecisionResult(ok=False, message=f"could not decide {page.key}: {exc}")
        if result.ok:
            pool.remove(page)
        out.append(Outcome(key, page.key, result))
    if action == PROMOTED and any(o.result.ok for o in out):
        _rebuild_indexes(vault_root)
    return out


def batch_json(action: str, outcomes: list[Outcome]) -> dict:
    """``{"promoted"|"dropped": [...], "failed": [{"key", "error"}]}``.

    A decided key is reported as the page's full ``<type>/<slug>``, even when
    it was asked for by bare slug; a failed one as it was asked for.
    """
    return {
        action: [o.page_key for o in outcomes if o.result.ok],
        "failed": [{"key": o.key, "error": o.result.message} for o in outcomes if not o.result.ok],
    }



# ---------------------------------------------------------------------------
# The numbers
# ---------------------------------------------------------------------------


def stats(vault_root: Path, *, window_days: int = 7, now: datetime | None = None) -> dict:
    """What the queue is doing: depth, age, and drain over a window.

    ``resolved`` counts promotions and drops — both take a page out of the
    queue, and a reviewer who reads a page and throws it away has done the work
    this issue is about just as much as one who keeps it. ``expired`` is kept
    apart: nobody decided those (#429).

    ``median_decision_days`` is measured from a page's *first* offer to the
    decision that closed it, and is None until a page has been through both.
    That is the number that says whether the offer is what drained the queue,
    rather than someone sitting down with the directory again.
    """
    ref = now or datetime.now()
    since = ref - timedelta(days=window_days)
    waiting = staged_pages(vault_root)
    ages = sorted(p.age_days(ref.timestamp()) for p in waiting)

    first_offer: dict[str, datetime] = {}
    latencies: list[float] = []
    offered = promoted = dropped = expired = restored = 0
    for row in read_ledger(vault_root):
        ts = _parse_ts(row.get("ts"))
        event = row.get("event")
        key = str(row.get("key") or "")
        if ts is None or not key:
            continue
        if event == OFFERED and key not in first_offer:
            first_offer[key] = ts
        if event in (PROMOTED, DROPPED) and key in first_offer:
            latencies.append((ts - first_offer[key]).total_seconds() / 86400)
        if ts < since:
            continue
        if event == OFFERED:
            offered += 1
        elif event == PROMOTED:
            promoted += 1
        elif event == DROPPED:
            dropped += 1
        elif event == EXPIRED:
            expired += 1
        elif event == RESTORED:
            restored += 1

    return {
        "window_days": window_days,
        "staged": len(waiting),
        "median_age_days": median(ages),
        "oldest_age_days": ages[-1] if ages else None,
        "offered": offered,
        "promoted": promoted,
        "dropped": dropped,
        "resolved": promoted + dropped,
        "expired": expired,
        "restored": restored,
        "median_decision_days": median(latencies),
    }


def stats_json(numbers: dict, *, now: datetime | None = None) -> dict:
    """The ``mnemo inbox --stats --json`` document: every number the text prints.

    Mapped key by key rather than dumping :func:`stats`, so a rename inside
    :func:`stats` breaks this function — and its test — instead of silently
    changing what a program reads. ``median_age_days`` and
    ``median_decision_days`` are None where the text says there is nothing to
    measure; ``expired`` and ``restored`` are always present, though the text
    prints their line only when one is nonzero.
    """
    return {
        "schema_version": JSON_SCHEMA_VERSION,
        "generated_at": (now or datetime.now()).isoformat(timespec="seconds"),
        "window_days": numbers["window_days"],
        "staged": numbers["staged"],
        "median_age_days": numbers["median_age_days"],
        "oldest_age_days": numbers["oldest_age_days"],
        "offered": numbers["offered"],
        "promoted": numbers["promoted"],
        "dropped": numbers["dropped"],
        "resolved": numbers["resolved"],
        "expired": numbers["expired"],
        "restored": numbers["restored"],
        "median_decision_days": numbers["median_decision_days"],
    }
