"""Where a slow PreToolUse run spent its time (#841).

PreToolUse is fail-open, but a run that overruns its declared ``timeout``
still holds the tool call for the whole bound before Claude Code gives up on
it. In 60 days it did that to 14 calls, while its completed runs top out at
9.3 s, and nothing on disk said whether the time went before the hook's own
code ran (a starved interpreter start-up, a scan of the interpreter) or
inside one of its stages (a contended vault read, the index load).

:class:`Stages` times the stages of one run and costs a normal run nothing
it can notice: a few clock reads, and one thread from ``_thread``, which is
built into the interpreter, so there is nothing to import. Nothing is
written unless the run is slow, ``SLOW_MS`` past ``main()``. Then the run
appends one row to :data:`SLOW_LOG`:

- ``"watchdog"``, from the watchdog thread at ``SLOW_MS``, while the run is
  still going: the stages already done, the one still running and how long
  it has run. A run Claude Code goes on to kill has said where it was.
- ``"done"``, from the run itself when it ends past ``SLOW_MS`` (or after
  its watchdog wrote): every stage, finished.

Each row carries ``startup_ms``, the time from this process's creation to
``main()``: the interpreter's start and the imports. It is read only for a
row, because reading it costs ``ctypes`` on Windows (about 6 ms to import,
measured with ``python -X importtime``). For the same reason a run whose
start-up alone was slow, and whose stages were not, writes no row; one that
is killed before its watchdog wrote leaves no row at all, and
``tools/measure_hook_durations.py`` lists it as a timed-out run with none.

Both halves are fail-open: a row that cannot be written, a thread that
cannot start, a clock that raises, and the hook runs as it would have.
"""
from __future__ import annotations

import _thread
import json
import os
import sys
import time
from typing import TYPE_CHECKING, Any, Dict, Optional

if TYPE_CHECKING:  # imported where a row is written, not by every run
    from pathlib import Path

#: How far past ``main()`` a run counts as slow. A tenth of the old 30 s
#: bound and half the new one (#841): the watchdog has to write before
#: Claude Code cuts the run, with the interpreter's own start-up in front.
SLOW_MS = 5000

SLOW_LOG = ".mnemo/pre-tool-use-slow.jsonl"

#: Rows are rare (one per slow run), so this is a backstop, not a budget.
_MAX_BYTES = 1 << 20

#: Patched by tests: the stage clock and the wall clock.
_now = time.perf_counter
_wall = time.time
_start_thread = _thread.start_new_thread


def _iso(epoch: float) -> str:
    from datetime import datetime, timezone

    stamp = datetime.fromtimestamp(epoch, timezone.utc)
    return stamp.strftime("%Y-%m-%dT%H:%M:%S.") + "%03dZ" % (stamp.microsecond // 1000)


def _ms(seconds: float) -> float:
    return round(seconds * 1000, 1)


class Stages:
    """The stage clock of one hook run, from ``main()`` on.

    ``enter(name)`` ends the stage in progress and starts *name*; the first
    stage, from construction on, is ``"payload"``. ``finish()`` ends the
    run. ``vault`` is where a row goes; until the run sets it, a row finds
    the vault from the config itself.
    """

    def __init__(self, *, slow_ms: float = SLOW_MS, arm: bool = True) -> None:
        self.slow_ms = slow_ms
        self.entered = _wall()
        self._t0 = _now()
        # One tuple, assigned whole: the watchdog reads it from its thread.
        self._current = ("payload", self._t0)
        self.laps: Dict[str, float] = {}
        self.context: Dict[str, Any] = {}
        self.vault: Optional[Path] = None
        self.reported = False
        self._finished = False
        self._write_lock = _thread.allocate_lock()
        self._done = _thread.allocate_lock()
        self._done.acquire()
        if arm:
            self.arm()

    def arm(self) -> None:
        """Start the watchdog thread. Without one, the hook runs the same."""
        try:
            _start_thread(self._watch, ())
        except Exception:  # noqa: BLE001
            pass

    def note(self, payload: dict) -> None:
        """Name the call the row is about: session, tool use and tool."""
        for key, field in (("session_id", "session_id"), ("tool_use_id", "tool_use_id"),
                           ("tool", "tool_name")):
            value = payload.get(field)
            if value:
                self.context[key] = str(value)

    def enter(self, name: str) -> None:
        now = _now()
        stage, since = self._current
        self.laps[stage] = _ms(self.laps.get(stage, 0.0) / 1000 + (now - since))
        self._current = (name, now)

    def finish(self) -> None:
        """End the run: book the last stage, release the watchdog, and
        write the ``"done"`` row if the run was slow. Never raises."""
        try:
            self.enter("")
            self.laps.pop("", None)
            with self._write_lock:
                self._finished = True
            self._done.release()
            if self.reported or (_now() - self._t0) * 1000 >= self.slow_ms:
                self._write(self.row("done"))
        except Exception:  # noqa: BLE001
            pass

    def _watch(self) -> None:
        """The watchdog thread: wait for the run to finish, and report the
        stage it is in if it has not after ``slow_ms``."""
        if self._done.acquire(timeout=self.slow_ms / 1000.0):
            return
        self.report("watchdog")

    def report(self, kind: str) -> None:
        """Write a row of *kind* now, unless the run has already finished
        (its own ``"done"`` row says more). Never raises."""
        try:
            with self._write_lock:
                if self._finished:
                    return
                self.reported = True
                self._write_locked(self.row(kind))
        except Exception:  # noqa: BLE001
            pass

    def row(self, kind: str) -> Dict[str, Any]:
        now = _now()
        stage, since = self._current
        row: Dict[str, Any] = {"ts": _iso(_wall()), "kind": kind, "pid": os.getpid()}
        row.update(self.context)
        row["main_at"] = _iso(self.entered)
        started = process_started()
        row["startup_ms"] = None if started is None else _ms(self.entered - started)
        row["main_ms"] = _ms(now - self._t0)
        if kind != "done":
            row["stage"] = stage
            row["stage_ms"] = _ms(now - since)
        row["stages"] = dict(self.laps)
        return row

    def _write(self, row: Dict[str, Any]) -> None:
        with self._write_lock:
            self._write_locked(row)

    def _write_locked(self, row: Dict[str, Any]) -> None:
        try:
            from pathlib import Path

            vault = self.vault if self.vault is not None else _vault()
            if vault is None:
                return
            path = Path(vault) / SLOW_LOG
            path.parent.mkdir(parents=True, exist_ok=True)
            from mnemo.core.log_utils import rotate_if_needed

            rotate_if_needed(path, _MAX_BYTES)
            with open(path, "a", encoding="utf-8") as handle:
                handle.write(json.dumps(row) + "\n")
        except Exception:  # noqa: BLE001 — a lost row, never a lost call
            pass


def _vault() -> Optional[Path]:
    try:
        from mnemo.core import config, paths

        return paths.vault_root(config.load_config())
    except Exception:  # noqa: BLE001
        return None


def process_started() -> Optional[float]:
    """When this process was created, as epoch seconds; ``None`` where the
    platform does not say cheaply (macOS) or on any error.

    Windows asks ``GetProcessTimes``; Linux reads ``/proc``. Called only for
    a row: on Windows it imports ``ctypes``.
    """
    try:
        if sys.platform == "win32":
            return _windows_started()
        if sys.platform.startswith("linux"):
            return _linux_started()
    except Exception:  # noqa: BLE001
        return None
    return None


def _windows_started() -> Optional[float]:
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    kernel32.GetCurrentProcess.argtypes = []
    kernel32.GetProcessTimes.restype = wintypes.BOOL
    kernel32.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(wintypes.FILETIME)] * 4
    times = [wintypes.FILETIME() for _ in range(4)]
    if not kernel32.GetProcessTimes(kernel32.GetCurrentProcess(),
                                    *(ctypes.byref(t) for t in times)):
        return None
    created = (times[0].dwHighDateTime << 32) | times[0].dwLowDateTime
    # FILETIME counts 100 ns ticks from 1601-01-01.
    return created / 1e7 - 11644473600.0


def _linux_started() -> Optional[float]:
    with open("/proc/self/stat", encoding="ascii", errors="replace") as handle:
        stat = handle.read()
    # Field 22, counted after the ``(comm)`` that may itself hold spaces.
    ticks = int(stat[stat.rindex(")") + 2:].split()[19])
    with open("/proc/uptime", encoding="ascii") as handle:
        uptime = float(handle.read().split()[0])
    now = time.time()
    return now - (uptime - ticks / os.sysconf("SC_CLK_TCK"))
