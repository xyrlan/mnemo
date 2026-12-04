"""Command sub-package — one module per CLI command.

Each module decorates its handler with ``@command("<name>")`` from
:mod:`mnemo.cli.parser`. The decorator runs at import time, so we
must import every command module here for the registry to be
populated by the time :func:`mnemo.cli.runtime.main` looks up a
handler.
"""
from __future__ import annotations

from mnemo.cli.commands import (  # noqa: F401  — trigger @command registration
    autopilot,
    backfill,
    briefing,
    child_notices,
    child_report,
    dedup_rules,
    deliver,
    disable_rule,
    dispatch,
    doctor,
    export,
    extract,
    grok,
    hook,
    import_rules,
    inbox,
    init,
    land,
    learn,
    list_enforced,
    migrate_plugin,
    migrate_worktree_briefings,
    misc,
    pr_follow,
    procedures,
    publish,
    recall,
    recall_sessions,
    reclassify,
    redact,
    regen_graph_edges,
    replay,
    rerank,
    resume,
    reverify,
    rewrites,
    session,
    session_start_deferred,
    sessions,
    stale,
    statusline,
    status,
    sync,
    telemetry,
    tree_sweep,
    twins,
    update,
    why,
)
