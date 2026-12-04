"""``mnemo update`` — update this copy in place, with sessions open (#845).

The work is in :mod:`mnemo.install.update`; this adapter only finds the
running copy and the settings file whose hooks a successful update refreshes.
"""
from __future__ import annotations

import argparse

from mnemo.cli.parser import command


@command("update")
def cmd_update(args: argparse.Namespace) -> int:
    import os
    from pathlib import Path

    from mnemo.cli.commands.init import _has_global_mnemo_install
    from mnemo.install import update as upd

    install = upd.detect_running()
    settings = Path(os.path.expanduser("~/.claude/settings.json"))
    hooks = settings if _has_global_mnemo_install(settings) else None
    return upd.run(install, hooks_settings=hooks, dry_run=bool(getattr(args, "dry_run", False)))
