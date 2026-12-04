"""``mnemo child-report`` — hidden, spawned detached by a child's ``SessionEnd``.

Posts the finished child's report card to the session that dispatched it
(#426), then, while that PR's checks are still running and the parent is
still live, waits for them to settle and posts once more. Detached because the
card costs a few ``gh`` calls and the watch costs minutes, and neither may hold
a ``SessionEnd`` open.

It runs ``git`` and ``gh`` and nothing else — never ``claude`` — so it cannot
fire a hook of its own (#329).

**Outside readers.** The ``short_id`` this command puts on every
``child-reports.jsonl`` row is what mnemo-desktop keys a child's notice by
(``src-tauri/src/mission.rs``, ``notices_from``). The fields it takes are
pinned in ``tests/contracts/vault-files.released.json``: renaming one, dropping
it or changing its type fails ``tests/unit/test_vault_file_contract.py`` unless
that file changes in the same commit. Adding a field is free.
"""
from __future__ import annotations

import argparse
import contextlib
import time
from pathlib import Path

from mnemo.cli.parser import command


@command("child-report")
def cmd_child_report(args: argparse.Namespace) -> int:
    import os

    from mnemo.core import config as cfg_mod, errors as err_mod, paths
    from mnemo.core.sessions import inbox, report_card

    cfg = cfg_mod.load_config()
    vault_root = paths.vault_root(cfg)
    # Every row this process writes names it, so ``mnemo doctor`` can pair the
    # hook's ``spawned`` row with what came of it even when this row lands
    # first (#460). The pid alone does not pair them on Windows, where the
    # hook sees the venv launcher's pid, not this one; ``run`` does (#755).
    base = {"short_id": args.short_id, "parent": args.parent, "reporter": os.getpid()}
    if getattr(args, "run", None):
        base["run"] = args.run
    devnull = open(os.devnull, "w", encoding="utf-8")
    try:
        with contextlib.redirect_stdout(devnull), contextlib.redirect_stderr(devnull), \
                _signals_raise():
            try:
                return _report(args, cfg, vault_root, base, inbox, report_card)
            except (Exception, Killed) as exc:  # noqa: BLE001 — detached; nobody reads a traceback
                err_mod.log_error(vault_root, "child_report.cli", exc)
                # A crash leaves a row too (#454): a missing row is not a symptom
                # anyone can read. So does a catchable signal (#460).
                why = (f"child-report killed by {exc}" if isinstance(exc, Killed)
                       else f"child-report crashed: {type(exc).__name__}: {exc}")
                report_card.record(vault_root, {
                    **base, "event": "finished", "delivered": False, "reason": why,
                })
                return 1
    finally:
        devnull.close()


class Killed(BaseException):
    """A signal that would otherwise end the reporter without a row (#460).

    A ``BaseException``, as ``KeyboardInterrupt`` is, so the ``except
    Exception`` that keeps :func:`report_card.gather` from failing the notice
    cannot swallow it into a card.
    """


@contextlib.contextmanager
def _signals_raise():
    """Turn SIGTERM, SIGHUP and SIGINT into :class:`Killed` while reporting.

    Their default action ends the process before any ``except`` runs, so a
    reporter stopped that way used to leave only the hook's ``spawned`` row.
    SIGKILL cannot be caught; ``mnemo doctor`` is what names that one. The
    previous handlers come back on the way out.
    """
    import signal

    def _raise(signum, _frame):
        raise Killed(signal.Signals(signum).name)

    saved = {}
    for name in ("SIGTERM", "SIGHUP", "SIGINT"):
        signum = getattr(signal, name, None)
        if signum is None:
            continue
        try:
            saved[signum] = signal.signal(signum, _raise)
        except (OSError, ValueError):  # not the main thread, or not settable here
            pass
    try:
        yield
    finally:
        for signum, handler in saved.items():
            signal.signal(signum, handler)


def _report(args, cfg, vault_root, base, inbox, report_card) -> int:
    transcript = Path(args.transcript) if args.transcript else None
    card = report_card.gather(args.short_id, cwd=args.cwd, transcript=transcript)
    minutes = report_card.watch_minutes(cfg)
    name = report_card.state(card)
    from mnemo.core import config as cfg_mod
    from mnemo.core.sessions import pr_follow

    auto_merge = card.pr is not None and pr_follow.will_merge(
        cfg, vault_root=vault_root, short_id=args.short_id, cwd=args.cwd,
        url=card.pr.url, config_path=cfg_mod.default_config_path())
    text = report_card.render(card, watch_minutes=minutes, auto_merge=auto_merge)
    from mnemo.core.sessions import inbound_policy

    # Written is not delivered (#732): Claude Code's inbound policy may hold
    # the turn for the parent's approval. The child's own mode is what its
    # transcript last recorded; it is attested only where that helps.
    child_mode = inbound_policy.last_mode(transcript)
    look = inbox.outlook(vault_root, args.parent, text, child_mode=child_mode)
    why = inbox.deliver(vault_root, args.parent, text, attest=look.attest)
    pr = card.pr.number if card.pr else None
    row = {**base, "event": "finished", "state": name, "pr": pr}
    if why:
        # Held for the parent's next prompt (#586). Without a live parent
        # there is no watch, so the card as rendered now is the whole notice.
        report_card.undelivered(vault_root, row, why, text=text)
        return 0
    report_card.sent(vault_root, row, look, text=text)
    if name != "ci-running" or minutes <= 0 or look.cause == inbound_policy.REFUSE:
        return 0

    def alive() -> bool:
        return inbox.resolve(vault_root, args.parent)[0] is not None

    sent = []
    failed = []
    looks = []

    def post(text: str) -> bool:
        seen = inbox.outlook(vault_root, args.parent, text, child_mode=child_mode)
        ok = inbox.deliver(vault_root, args.parent, text, attest=seen.attest) == ""
        sent.append(ok)
        looks.append((seen, text))
        if not ok:
            failed.append(text)
        return ok

    started = time.time()

    def stand_down() -> bool:
        return pr_follow.woken_since(vault_root, args.short_id, pr=pr, since=started)

    ended = report_card.watch_checks(card, minutes=minutes, alive=alive, post=post,
                                     stand_down=stand_down)
    row = {**base, "event": ended, "pr": pr}
    if ended == "stood-down":
        # pr-follow woke the child for this PR (#623): its next card reports.
        report_card.record(vault_root, {
            **row, "delivered": False,
            "reason": "pr-follow woke the child; its next card reports",
        })
        return 0
    if sent and sent[-1]:
        seen, last = looks[-1]
        report_card.sent(vault_root, row, seen, text=last)
    else:
        report_card.undelivered(
            vault_root, row,
            "parent not live when checks were due" if not sent else "socket write failed",
            text=failed[-1] if failed else None,
        )
    return 0
