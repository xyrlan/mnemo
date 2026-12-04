"""``mnemo update``: update this copy without recreating its environment (#845).

Every open Claude Code session runs mnemo's MCP server on the tool
environment's own interpreter (``<env>/Scripts/python.exe -m mnemo
mcp-server``), and so do the hooks, the statusline and the detached
``pr-follow`` watcher. Windows will not delete an executable that is running.
An update that *recreates* the environment — ``uv tool install --reinstall
--force``, the command the maintainer's sessions had been using — deletes
``Lib\\`` (mnemo itself), then stops at the interpreter with "Access denied"
and leaves ``No module named 'mnemo'`` behind for every hook in every open
session. An update that keeps the environment in place never touches the
interpreter, so it goes through with sessions open.

Measured by hand on Windows 11 with uv 0.13.1 (2026-12-04), in a throwaway
``UV_TOOL_DIR``, with the environment's interpreter held by a running
process:

- ``uv tool upgrade mnemo-claude`` updates in place, a git-sourced install
  included: it moved a ``git+file://`` install to its branch's new head;
- what it cannot do is overwrite the copied launcher (``~/.local/bin/
  mnemo.exe``) while that is running — os error 32 — and a ``mnemo update``
  typed in a terminal *is* running through it. Windows does allow renaming a
  running executable, so the launcher is moved aside for the installer and
  put back if the installer did not write a new one;
- after a failed ``--reinstall`` (the broken state), a plain ``uv tool
  install`` breaks it again, while ``uv tool upgrade`` puts mnemo back into
  the same environment with the interpreter still held. That is the recovery
  this module prints.

So :func:`plan` maps each installer to its in-place command and nothing
else: no ``--reinstall``, no ``--force``, and no falling back to either. A
copy no installer updates in place — a frozen build, an editable checkout, a
directory or file source, an environment nothing claims — is refused before
anything runs.

**After the installer.** This process still holds the old version's modules,
so everything that has to see the new version runs in a fresh interpreter: the
import check (:func:`_probe`) and the hook refresh (``mnemo init
--hooks-only``, :func:`_repair_hooks`), which writes the *new* version's hook
definitions. Every module this file needs is imported at the top, before the
installer runs; nothing is imported lazily afterwards.

**Processes on the previous version.** A running MCP server or ``pr-follow``
watcher keeps the modules it loaded at start and imports anything else from
disk when it first reaches it — after an in-place update, from the new
version. Both do import lazily (the MCP server loads more of mnemo on its
first tool calls than at startup; ``pr-follow`` imports inside its passes),
and neither catches the error a mismatch raises: the MCP server's loop exits
and the session loses mnemo's tools, and the watcher logs it and ends. So
:func:`run` names those processes, from a process listing taken before the
installer ran and again after, and says how to restart each.
"""
from __future__ import annotations

import errno
import glob
import json
import ntpath
import os
import posixpath
import re
import shlex
import shutil
import subprocess
import sys
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Set, Tuple, Union

DIST_NAME = "mnemo-claude"

# How this copy was installed.
UV_TOOL = "uv tool"
PIPX = "pipx"
PIP_USER = "pip --user"
FROZEN = "frozen"
EDITABLE = "editable"
UNKNOWN = "unknown"

# Where it was installed from (PEP 610's ``direct_url.json``; absent = an index).
INDEX = "index"
GIT = "git"
DIRECTORY = "directory"
ARCHIVE = "archive"
OTHER = "other"
NO_SOURCE = "none"

#: Suffix a launcher moved aside carries; the next run sweeps them.
ASIDE_GLOB = ".update-*.old"


@dataclass(frozen=True)
class Install:
    """What :func:`detect` found about the running copy."""

    kind: str
    source: str
    version: str
    env: Optional[Path] = None           # the environment's root (``sys.prefix``)
    interpreter: Optional[Path] = None   # the Python every mnemo process here runs on
    name: Optional[str] = None           # the uv tool's / pipx venv's name
    url: Optional[str] = None
    commit: Optional[str] = None
    revision: Optional[str] = None       # the git ref the install asked for
    constraint: Optional[str] = None     # a version specifier the uv receipt holds
    location: Optional[Path] = None      # the checkout, the binary, or the user site
    launchers: Tuple[Path, ...] = ()     # copied launchers the installer rewrites


@dataclass(frozen=True)
class Plan:
    """The one command that updates in place, or why there is none."""

    argv: Tuple[str, ...] = ()
    env: Dict[str, str] = field(default_factory=dict)
    refusal: Optional[str] = None


@dataclass(frozen=True)
class Probe:
    """What a fresh interpreter in the environment says after the installer."""

    importable: bool
    version: Optional[str] = None
    commit: Optional[str] = None
    error: Optional[str] = None


@dataclass(frozen=True)
class Process:
    pid: int
    ppid: int
    exe: Optional[str]   # the image path (Windows); ``None`` where ``ps`` gives argv only
    command: str


# ---------------------------------------------------------------------------
# detection
# ---------------------------------------------------------------------------


def _read_text(path: Path) -> Optional[str]:
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None


def _read_json(path: Path) -> Optional[object]:
    text = _read_text(path)
    if text is None:
        return None
    try:
        return json.loads(text)
    except ValueError:
        return None


def _same(a: Union[str, Path], b: Union[str, Path]) -> bool:
    def norm(p: Union[str, Path]) -> str:
        return os.path.normcase(os.path.realpath(str(p)))
    return norm(a) == norm(b)


def _inside(path: Union[str, Path], root: Union[str, Path]) -> bool:
    inner = os.path.normcase(os.path.realpath(str(path)))
    outer = os.path.normcase(os.path.realpath(str(root)))
    return inner == outer or inner.startswith(outer.rstrip(os.sep) + os.sep)


def _dist_info(site_dir: Path, version: str) -> Optional[Path]:
    """``mnemo_claude-*.dist-info`` in ``site_dir``, the running version's first."""
    try:
        found = sorted(p for p in site_dir.glob("mnemo_claude-*.dist-info") if p.is_dir())
    except OSError:
        return None
    for path in found:
        if path.name.lower() == f"mnemo_claude-{version}.dist-info".lower():
            return path
    return found[0] if found else None


def _file_url_path(url: Optional[str]) -> Optional[Path]:
    if not url or not url.startswith("file:"):
        return None
    parsed = urllib.parse.urlparse(url)
    return Path(urllib.request.url2pathname(parsed.path))


def _source(direct: Optional[object]) -> Dict[str, object]:
    """PEP 610 ``direct_url.json`` → source fields. ``None`` means an index."""
    if direct is None:
        return {"source": INDEX}
    if not isinstance(direct, dict):
        return {"source": OTHER}
    url = direct.get("url") if isinstance(direct.get("url"), str) else None
    vcs = direct.get("vcs_info")
    if isinstance(vcs, dict):
        if vcs.get("vcs") != "git":
            return {"source": OTHER, "url": url}
        commit = vcs.get("commit_id")
        revision = vcs.get("requested_revision")
        return {"source": GIT, "url": url,
                "commit": commit if isinstance(commit, str) else None,
                "revision": revision if isinstance(revision, str) else None}
    dir_info = direct.get("dir_info")
    if isinstance(dir_info, dict):
        return {"source": DIRECTORY, "url": url,
                "editable": _file_url_path(url) if dir_info.get("editable") else None}
    if isinstance(direct.get("archive_info"), dict):
        return {"source": ARCHIVE, "url": url}
    return {"source": OTHER, "url": url}


def _toml_string(raw: str) -> str:
    try:
        value = json.loads(f'"{raw}"')
    except ValueError:
        return raw
    return value if isinstance(value, str) else raw


_INSTALL_PATH = re.compile(r'install-path\s*=\s*"((?:[^"\\]|\\.)*)"')
_OWN_REQUIREMENT = re.compile(r'\{[^{}]*name\s*=\s*"mnemo-claude"[^{}]*\}')
_SPECIFIER = re.compile(r'specifier\s*=\s*"((?:[^"\\]|\\.)*)"')


def _receipt_launchers(text: str) -> Tuple[Path, ...]:
    return tuple(Path(_toml_string(m)) for m in _INSTALL_PATH.findall(text))


def _receipt_constraint(text: str) -> Optional[str]:
    own = _OWN_REQUIREMENT.search(text)
    if not own:
        return None
    spec = _SPECIFIER.search(own.group(0))
    return _toml_string(spec.group(1)) if spec else None


def detect(*, executable: str, prefix: str, base_prefix: str, frozen: bool,
           package_dir: Union[str, Path], version: str, user_site: Optional[str],
           search_path: Sequence[str] = ()) -> Install:
    """Say how the copy whose code lives in ``package_dir`` was installed.

    Read from the environment's own files, so a synthetic layout is enough to
    test it: ``uv-receipt.toml`` at the root is uv's tool environment,
    ``pipx_metadata.json`` is pipx's, a ``site-packages`` that is pip's user
    site under a non-venv interpreter is ``pip --user``. The source comes from
    the distribution's ``direct_url.json``. ``search_path`` is where an
    editable install's metadata is looked for when ``package_dir`` sits in a
    checkout rather than beside its ``dist-info``.
    """
    package_dir = Path(package_dir)
    if frozen:
        return Install(kind=FROZEN, source=NO_SOURCE, version=version,
                       location=Path(executable))
    interpreter = Path(executable)
    env = Path(prefix)
    site_dir = package_dir.parent
    dist = _dist_info(site_dir, version)
    if dist is None:
        for entry in search_path:
            dist = _dist_info(Path(entry), version) if entry else None
            if dist is not None:
                break
    if dist is None:
        return Install(kind=UNKNOWN, source=NO_SOURCE, version=version, env=env,
                       interpreter=interpreter, location=package_dir)

    src = _source(_read_json(dist / "direct_url.json"))
    common = dict(source=str(src["source"]), version=version, env=env, interpreter=interpreter,
                  url=src.get("url"), commit=src.get("commit"), revision=src.get("revision"))
    editable = src.get("editable")
    if isinstance(editable, Path):
        # Only if the running code is that checkout's: a tree imported through
        # PYTHONPATH beside someone else's editable install is neither.
        if _inside(package_dir, editable):
            return Install(kind=EDITABLE, location=editable, **common)  # type: ignore[arg-type]
        return Install(kind=UNKNOWN, location=package_dir, **common)  # type: ignore[arg-type]

    receipt = _read_text(env / "uv-receipt.toml")
    if receipt is not None:
        return Install(kind=UV_TOOL, name=env.name, constraint=_receipt_constraint(receipt),
                       launchers=_receipt_launchers(receipt), **common)  # type: ignore[arg-type]

    metadata = _read_json(env / "pipx_metadata.json")
    if isinstance(metadata, dict):
        main = metadata.get("main_package")
        apps = main.get("apps") if isinstance(main, dict) else None
        bin_dir = Path(os.environ.get("PIPX_BIN_DIR") or Path.home() / ".local" / "bin")
        launchers = tuple(bin_dir / app for app in (apps or []) if isinstance(app, str))
        return Install(kind=PIPX, name=env.name, launchers=launchers, **common)  # type: ignore[arg-type]

    if user_site and _same(site_dir, user_site) and _same(prefix, base_prefix):
        return Install(kind=PIP_USER, location=site_dir, **common)  # type: ignore[arg-type]
    return Install(kind=UNKNOWN, location=site_dir, **common)  # type: ignore[arg-type]


def detect_running() -> Install:
    """:func:`detect` for this process."""
    import site

    import mnemo

    try:
        user_site: Optional[str] = site.getusersitepackages()
    except (AttributeError, OSError):
        user_site = None
    return detect(
        executable=sys.executable, prefix=sys.prefix,
        base_prefix=getattr(sys, "base_prefix", sys.prefix),
        frozen=bool(getattr(sys, "frozen", False)),
        package_dir=Path(mnemo.__file__).resolve().parent,
        version=mnemo.__version__, user_site=user_site, search_path=list(sys.path),
    )


# ---------------------------------------------------------------------------
# the plan
# ---------------------------------------------------------------------------


def _git_spec(install: Install) -> str:
    rev = f"@{install.revision}" if install.revision else ""
    return f"git+{install.url}{rev}"


def _refusal(install: Install) -> Optional[str]:
    if install.kind == FROZEN:
        return (f"This is a standalone build ({install.location}), the one the Claude Code "
                f"plugin fetches. It is replaced, not updated in place: update the plugin with "
                f"/plugin in Claude Code, and the next session fetches the build for its version.")
    if install.kind == EDITABLE:
        return (f"This is an editable install: the code is the checkout at {install.location}. "
                f"Update it with git there; there is nothing for an installer to do.")
    if install.kind == UNKNOWN:
        return (f"Cannot tell how this copy was installed: {install.location or install.env} "
                f"is not a uv tool environment, a pipx venv or pip's user site. Update it "
                f"with the tool that installed it, in place (no --reinstall).")
    if install.source in (DIRECTORY, ARCHIVE):
        what = "a directory" if install.source == DIRECTORY else "a fixed file"
        return (f"This copy was installed from {what} ({install.url}), which has no newer "
                f"version to fetch, so there is nothing to update in place. Install from "
                f"PyPI or git to use `mnemo update`.")
    if install.source not in (INDEX, GIT):
        return (f"This copy was installed from {install.url or 'a source'} that "
                f"`mnemo update` does not know how to update in place.")
    return None


def plan(install: Install, *, which: Optional[Callable[[str], Optional[str]]] = None) -> Plan:
    """The in-place update for ``install``, or a refusal. Never ``--reinstall``."""
    which = which or shutil.which
    refusal = _refusal(install)
    if refusal:
        return Plan(refusal=refusal)
    if install.kind == UV_TOOL:
        uv = which("uv")
        if not uv:
            return Plan(refusal=f"uv is not on PATH. It installed this copy ({install.env}) "
                                f"and is what updates it in place; put it back on PATH and "
                                f"rerun `mnemo update`.")
        assert install.env is not None and install.name
        # Pinned to the environment detected, whatever the shell's UV_TOOL_DIR
        # says now; the launchers go back where the receipt says they were.
        env = {"UV_TOOL_DIR": str(install.env.parent)}
        bins = {str(p.parent) for p in install.launchers}
        if len(bins) == 1:
            env["UV_TOOL_BIN_DIR"] = bins.pop()
        return Plan(argv=(uv, "tool", "upgrade", install.name), env=env)
    if install.kind == PIPX:
        pipx = which("pipx")
        if not pipx:
            return Plan(refusal=f"pipx is not on PATH. It installed this copy ({install.env}) "
                                f"and is what updates it in place; put it back on PATH and "
                                f"rerun `mnemo update`.")
        assert install.env is not None and install.name
        env = {}
        if install.env.parent.name == "venvs":
            env["PIPX_HOME"] = str(install.env.parent.parent)
        return Plan(argv=(pipx, "upgrade", install.name), env=env)
    # pip --user: pip replaces files inside the user site; there is no
    # environment to recreate and the interpreter is not its to touch.
    assert install.interpreter is not None
    requirement = (DIST_NAME if install.source == INDEX
                   else f"{DIST_NAME} @ {_git_spec(install)}")
    return Plan(argv=(str(install.interpreter), "-m", "pip", "install", "--user",
                      "--upgrade", requirement))


def recovery(install: Install) -> List[str]:
    """How to put mnemo back after an update left it unimportable."""
    if install.kind == UV_TOOL:
        spec = _git_spec(install) if install.source == GIT else DIST_NAME
        return [
            "To put it back with sessions still open, run:",
            f"    uv tool upgrade {install.name}",
            "It installs into the same environment, with the interpreter still running.",
            "If that fails too, close every Claude Code session first (a reinstall",
            "deletes the environment, and Windows keeps a running interpreter), then run:",
            f"    uv tool install --reinstall {spec}",
        ]
    if install.kind == PIPX:
        return [
            "To put it back, run:",
            f"    pipx upgrade {install.name}",
            "If pipx refuses, close every Claude Code session first, then run:",
            f"    pipx reinstall {install.name}",
        ]
    requirement = DIST_NAME if install.source == INDEX else f"{DIST_NAME} @ {_git_spec(install)}"
    return [
        "To put it back, run:",
        f"    {install.interpreter} -m pip install --user --upgrade --force-reinstall "
        f'"{requirement}"',
    ]


# ---------------------------------------------------------------------------
# the outside world: four seams the tests stub
# ---------------------------------------------------------------------------


def _run_installer(p: Plan) -> int:
    """Run the installer with this terminal's stdio, so its progress shows."""
    env = dict(os.environ)
    env.update(p.env)
    sys.stdout.flush()
    sys.stderr.flush()
    try:
        return subprocess.run(list(p.argv), env=env).returncode
    except OSError as exc:
        print(f"could not start {p.argv[0]}: {exc}", file=sys.stderr)
        return 127


#: Run in a fresh interpreter in the environment. The script's directory
#: (``''`` under ``-c``) comes off ``sys.path`` first: run from a home whose
#: ``~/mnemo`` is the vault, ``import mnemo`` would otherwise find the vault.
_PROBE_SCRIPT = (
    "import sys\n"
    "if sys.path and sys.path[0] in ('', '.'):\n"
    "    del sys.path[0]\n"
    "import json\n"
    "import mnemo, mnemo.cli\n"
    "try:\n"
    "    from importlib import metadata\n"
    "    direct = metadata.distribution('mnemo-claude').read_text('direct_url.json')\n"
    "except Exception:\n"
    "    direct = None\n"
    "print(json.dumps({'version': getattr(mnemo, '__version__', None), 'direct_url': direct}))\n"
)


def parse_probe(returncode: int, stdout: str, stderr: str) -> Probe:
    if returncode == 0:
        lines = (stdout or "").strip().splitlines()
        try:
            data = json.loads(lines[-1]) if lines else None
        except ValueError:
            data = None
        if isinstance(data, dict) and isinstance(data.get("version"), str):
            commit = None
            direct = data.get("direct_url")
            if isinstance(direct, str):
                try:
                    vcs = json.loads(direct).get("vcs_info")
                except (ValueError, AttributeError):
                    vcs = None
                if isinstance(vcs, dict) and isinstance(vcs.get("commit_id"), str):
                    commit = vcs["commit_id"]
            return Probe(importable=True, version=data["version"], commit=commit)
        return Probe(importable=False,
                     error="mnemo imports, but without its version: its files are gone")
    lines = [line.strip() for line in (stderr or "").splitlines() if line.strip()]
    return Probe(importable=False, error=lines[-1] if lines else f"exit {returncode}")


def _probe(interpreter: Path) -> Probe:
    try:
        proc = subprocess.run(
            [str(interpreter), "-E", "-c", _PROBE_SCRIPT],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            cwd=str(interpreter.parent), timeout=120,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return Probe(importable=False, error=f"{interpreter} did not start: {exc}")
    return parse_probe(proc.returncode, proc.stdout, proc.stderr)


def _repair_hooks(interpreter: Path) -> Tuple[int, str]:
    """``mnemo init --hooks-only`` on the *new* version, in a fresh process."""
    try:
        proc = subprocess.run(
            [str(interpreter), "-E", "-m", "mnemo", "init", "--hooks-only"],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            cwd=str(interpreter.parent), timeout=120,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return 1, str(exc)
    return proc.returncode, "\n".join(s for s in (proc.stdout.strip(), proc.stderr.strip()) if s)


def _read_processes() -> Optional[List[Process]]:
    """The machine's processes, or ``None`` when they cannot be listed. Never raises."""
    try:
        if sys.platform == "win32":
            script = ("[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; "
                      "Get-CimInstance Win32_Process | Select-Object ProcessId,"
                      "ParentProcessId,ExecutablePath,CommandLine | ConvertTo-Json -Compress")
            proc = subprocess.run(
                ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
                capture_output=True, timeout=60,
            )
            if proc.returncode != 0:
                return None
            return parse_windows(proc.stdout.decode("utf-8", errors="replace"))
        proc = subprocess.run(["ps", "-eo", "pid=,ppid=,command="], capture_output=True,
                              text=True, encoding="utf-8", errors="replace", timeout=30)
        return parse_posix(proc.stdout) if proc.returncode == 0 else None
    except (OSError, subprocess.SubprocessError, ValueError):
        return None


# ---------------------------------------------------------------------------
# process tables
# ---------------------------------------------------------------------------


def parse_windows(text: str) -> List[Process]:
    """``Get-CimInstance Win32_Process | ConvertTo-Json`` → processes."""
    data = json.loads(text) if text.strip() else []
    rows = [data] if isinstance(data, dict) else data if isinstance(data, list) else []
    out: List[Process] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        pid, ppid = row.get("ProcessId"), row.get("ParentProcessId")
        if not isinstance(pid, int):
            continue
        exe = row.get("ExecutablePath")
        cmd = row.get("CommandLine")
        out.append(Process(pid=pid, ppid=ppid if isinstance(ppid, int) else 0,
                           exe=exe if isinstance(exe, str) else None,
                           command=cmd if isinstance(cmd, str) else ""))
    return out


def parse_posix(text: str) -> List[Process]:
    """``ps -eo pid=,ppid=,command=`` → processes; lines that do not parse are skipped."""
    out: List[Process] = []
    for line in (text or "").splitlines():
        parts = line.split(None, 2)
        if len(parts) < 3:
            continue
        try:
            pid, ppid = int(parts[0]), int(parts[1])
        except ValueError:
            continue
        out.append(Process(pid=pid, ppid=ppid, exe=None, command=parts[2]))
    return out


def _after_interpreter(proc: Process, interpreter: str, windows: bool) -> Optional[str]:
    """The arguments ``proc`` gave this environment's Python, or ``None``.

    On Windows the image path says which interpreter runs; a venv's
    ``python.exe`` redirects to a base interpreter child, which is not counted
    (its parent is). Elsewhere ``ps`` has only argv, whose first word is the
    interpreter path as the spawner wrote it — what ``mnemo init`` registered.
    """
    if windows:
        if not proc.exe:
            return None
        if ntpath.normcase(ntpath.dirname(proc.exe)) != ntpath.normcase(ntpath.dirname(interpreter)):
            return None
        if not ntpath.basename(proc.exe).lower().startswith("python"):
            return None
        cmd = proc.command.lstrip()
        if cmd.startswith('"'):
            end = cmd.find('"', 1)
            return cmd[end + 1:] if end != -1 else ""
        parts = cmd.split(None, 1)
        return parts[1] if len(parts) > 1 else ""
    directory = posixpath.dirname(interpreter.replace("\\", "/")) + "/"
    cmd = proc.command.lstrip()
    if not cmd.startswith(directory):
        return None
    end = cmd.find(" ", len(directory))
    argv0 = cmd if end == -1 else cmd[:end]
    if not posixpath.basename(argv0).startswith("python"):
        return None
    return "" if end == -1 else cmd[end + 1:]


def _tokens(rest: str, windows: bool) -> List[str]:
    if not windows:
        return rest.split()
    try:
        tokens = shlex.split(rest, posix=False)
    except ValueError:
        tokens = rest.split()
    return [t[1:-1] if len(t) >= 2 and t[0] == t[-1] == '"' else t for t in tokens]


def mnemo_args(proc: Process, interpreter: Union[str, Path], *,
               windows: bool) -> Optional[List[str]]:
    """The mnemo arguments ``proc`` runs with on this environment's Python.

    ``-m mnemo mcp-server`` → ``["mcp-server"]``; a launcher script
    (``python.exe …\\mnemo.exe pr-follow``, which is how uv's launcher runs)
    → ``["pr-follow"]``; ``-m mnemo.hooks.<x>`` → ``["hook", x]``. Anything
    that is not mnemo on this interpreter → ``None``.
    """
    rest = _after_interpreter(proc, str(interpreter), windows)
    if rest is None:
        return None
    tokens = _tokens(rest, windows)
    i = 0
    while i < len(tokens) and tokens[i].startswith("-") and tokens[i] not in ("-m", "-c"):
        i += 2 if tokens[i] in ("-X", "-W") else 1
    if i >= len(tokens) or tokens[i] == "-c":
        return None
    if tokens[i] == "-m":
        module = tokens[i + 1] if i + 1 < len(tokens) else ""
        if module == "mnemo":
            return tokens[i + 2:]
        if module.startswith("mnemo.hooks."):
            return ["hook", module[len("mnemo.hooks."):]]
        if module.startswith("mnemo."):
            return [module]
        return None
    base = (ntpath if windows else posixpath).basename(tokens[i]).lower()
    if base in ("mnemo", "mnemo.exe", "mnemo-script.py"):
        return tokens[i + 1:]
    return None


def mnemo_role(proc: Process, interpreter: Union[str, Path], *, windows: bool) -> Optional[str]:
    args = mnemo_args(proc, interpreter, windows=windows)
    if args is None:
        return None
    return args[0] if args else "mnemo"


def _lineage(table: Sequence[Process]) -> Set[int]:
    """This process and its ancestors: the update itself and what launched it."""
    by_pid = {p.pid: p for p in table}
    seen: Set[int] = set()
    pid = os.getpid()
    while pid and pid not in seen:
        seen.add(pid)
        proc = by_pid.get(pid)
        if proc is None:
            break
        pid = proc.ppid
    return seen


def still_running(before: Optional[Sequence[Process]], after: Optional[Sequence[Process]],
                  interpreter: Union[str, Path], *,
                  windows: bool) -> Optional[List[Tuple[Process, List[str]]]]:
    """mnemo processes alive both before the installer ran and after it.

    Those started before it hold the previous version; those started after
    are on the new one; hooks are left out, since each starts fresh.
    """
    if before is None or after is None:
        return None
    mine = _lineage(before) | _lineage(after)
    old = {(p.pid, p.command) for p in before}
    found: List[Tuple[Process, List[str]]] = []
    for proc in after:
        if proc.pid in mine or (proc.pid, proc.command) not in old:
            continue
        args = mnemo_args(proc, interpreter, windows=windows)
        if args is None or args[:1] == ["hook"]:
            continue
        found.append((proc, args))
    return found


# ---------------------------------------------------------------------------
# launchers (Windows)
# ---------------------------------------------------------------------------


def _in_use(path: Path) -> bool:
    """True when ``path`` cannot be opened for writing: on Windows, running."""
    try:
        fd = os.open(str(path), os.O_WRONLY | getattr(os, "O_BINARY", 0))
    except FileNotFoundError:
        return False
    except PermissionError:
        return True
    except OSError as exc:
        return exc.errno in (errno.EACCES, getattr(errno, "ETXTBSY", -1))
    os.close(fd)
    return False


def _sweep(launchers: Sequence[Path]) -> None:
    """Delete launchers an earlier run moved aside, where nothing runs them now."""
    for path in launchers:
        try:
            leftovers = list(path.parent.glob(glob.escape(path.name) + ASIDE_GLOB))
        except OSError:
            continue
        for old in leftovers:
            try:
                old.unlink()
            except OSError:
                pass


def _move_aside(launchers: Sequence[Path]) -> List[Tuple[Path, Path]]:
    moved: List[Tuple[Path, Path]] = []
    for path in launchers:
        if not path.is_file() or not _in_use(path):
            continue
        aside = path.with_name(f"{path.name}.update-{os.getpid()}.old")
        try:
            os.rename(str(path), str(aside))
        except OSError:
            continue
        moved.append((path, aside))
    return moved


def _put_back(moved: Sequence[Tuple[Path, Path]]) -> None:
    """Restore a launcher the installer did not write anew; else leave it for the sweep."""
    for path, aside in moved:
        if not path.exists():
            try:
                os.rename(str(aside), str(path))
            except OSError:
                pass


# ---------------------------------------------------------------------------
# the command
# ---------------------------------------------------------------------------


def _label(version: Optional[str], commit: Optional[str]) -> str:
    return f"{version} ({commit[:7]})" if commit else str(version)


def describe(install: Install) -> str:
    if install.kind == FROZEN:
        return f"standalone build at {install.location}"
    if install.kind == EDITABLE:
        return f"editable install of {install.location}"
    where = {
        UV_TOOL: f"uv tool {install.name} in {install.env}",
        PIPX: f"pipx venv {install.name} in {install.env}",
        PIP_USER: f"pip --user in {install.location}",
    }.get(install.kind, f"installed in {install.location or install.env}")
    if install.source == INDEX:
        return f"{where}, from the package index"
    if install.source == GIT:
        rev = f"@{install.revision}" if install.revision else ""
        return f"{where}, from git {install.url}{rev}"
    if install.url:
        return f"{where}, from {install.url}"
    return where


def _plural(n: int, word: str) -> str:
    return f"{n} {word}{'' if n == 1 else 's'}"


def _report_processes(found: Optional[List[Tuple[Process, List[str]]]], *, previous: str,
                      windows: bool, say: Callable[[str], None]) -> None:
    if found is None:
        say("Could not list running processes, so any still on the previous version "
            "are not named.")
        return
    if not found:
        say("No mnemo process is still running the previous version.")
        return
    servers = [p for p, args in found if args[:1] == ["mcp-server"]]
    watchers = [p for p, args in found if args[:1] == ["pr-follow"]]
    others = [(p, args) for p, args in found if args[:1] not in (["mcp-server"], ["pr-follow"])]
    say(f"Still running the previous version, {previous}:")
    if servers:
        pids = ", ".join(str(p.pid) for p in servers)
        say(f"  {_plural(len(servers), 'MCP server')} (pid{'s' if len(servers) != 1 else ''} "
            f"{pids}), one per open session")
    for proc in watchers:
        say(f"  pr-follow watcher (pid {proc.pid})")
    for proc, args in others:
        say(f"  mnemo {' '.join(args) or '(no command)'} (pid {proc.pid})")
    say("Each keeps the code it loaded at start and imports the rest from the new version")
    say("when it first needs it; where the two do not fit, it stops on the error.")
    if servers:
        say("  MCP servers: reconnect mnemo with /mcp in each session, or restart the session.")
    if watchers:
        stop = "Stop-Process -Id" if windows else "kill"
        say(f"  pr-follow: it retires within a day and the next one starts on this version; "
            f"ending it now ({stop} {watchers[0].pid}) pauses PR follow-ups until a "
            f"finished child starts the next.")


def run(install: Install, *, hooks_settings: Optional[Path], dry_run: bool = False,
        windows: Optional[bool] = None) -> int:
    """Update ``install`` in place, repair hook drift, name what still runs the old code.

    ``hooks_settings`` is the settings file whose mnemo hooks are refreshed
    after a successful update, or ``None`` where it carries none.
    """
    if windows is None:
        windows = sys.platform == "win32"

    def say(line: str = "") -> None:
        print(line, flush=True)

    def warn(line: str = "") -> None:
        print(line, file=sys.stderr, flush=True)

    say(f"mnemo {_label(install.version, install.commit)}: {describe(install)}")
    p = plan(install)
    if p.refusal:
        warn(p.refusal)
        warn("Nothing was changed.")
        return 1
    say(f"Updating in place: {' '.join(p.argv)}")
    launchers = list(install.launchers) if windows else []
    if dry_run:
        for path in launchers:
            if path.is_file() and _in_use(path):
                say(f"  would move {path} aside first: it is running")
        say("Dry run: nothing was run.")
        return 0

    before = _read_processes()
    _sweep(launchers)
    moved = _move_aside(launchers)
    for path, _aside in moved:
        say(f"  moved {path} aside: it is running, and the installer could not overwrite it")
    try:
        returncode = _run_installer(p)
    finally:
        _put_back(moved)
    assert install.interpreter is not None
    after = _probe(install.interpreter)
    where = install.env or install.location

    if returncode != 0 or not after.importable:
        if returncode != 0:
            warn(f"The installer failed (exit {returncode}).")
        else:
            warn("The installer reported success.")
        if after.importable:
            warn(f"mnemo still imports from {where} ({_label(after.version, after.commit)}), "
                 f"so hooks and MCP servers keep working. Hooks were not refreshed.")
            return 1
        warn(f"mnemo can no longer be imported from {where}: {after.error}")
        warn("Every hook and MCP server that starts from it fails until it is put back.")
        for line in recovery(install):
            warn(line)
        return 1

    previous = _label(install.version, install.commit)
    current = _label(after.version, after.commit)
    changed = (after.version, after.commit) != (install.version, install.commit)
    if changed:
        say(f"Updated: mnemo {previous} → {current}")
    else:
        say(f"Already up to date: mnemo {current}")
        if install.constraint:
            say(f"  (the install is held to {install.constraint}; "
                f"`uv tool install {DIST_NAME}@latest` lifts that, in place)")

    hooks_ok = True
    if hooks_settings is None:
        say("Hooks: no mnemo hooks in ~/.claude/settings.json, so nothing to refresh "
            "(a project install refreshes with `mnemo init --project --hooks-only` there).")
    else:
        hooks_rc, output = _repair_hooks(install.interpreter)
        for line in output.splitlines():
            say(f"  {line}")
        if hooks_rc != 0:
            warn(f"Refreshing the hooks failed (exit {hooks_rc}); run "
                 f"`mnemo init --hooks-only` to retry.")
            hooks_ok = False

    if changed:
        found = still_running(before, _read_processes(), install.interpreter, windows=windows)
        _report_processes(found, previous=previous, windows=windows, say=say)
    return 0 if hooks_ok else 1
