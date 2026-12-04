"""``mnemo update``: an update that keeps the tool environment in place (#845).

Recreating the environment while a session is open — ``uv tool install
--reinstall --force`` — deletes ``Lib\\`` and then stops at the interpreter
Windows will not let go of, which leaves every hook and MCP server failing on
``No module named 'mnemo'``. These tests pin what the command does instead:

- each installer is recognised from a synthetic environment layout, and each
  maps to a command that updates in place — never to ``--reinstall``;
- a copy that cannot be updated in place is refused, and nothing runs;
- hook drift is repaired after a successful update, never after a failed one;
- a failed update that leaves mnemo unimportable says so, with the recovery;
- the processes still on the previous version are named.

Nothing here touches the network, the real ``~/.claude``, the real vault or a
real uv tool directory: the installer, the probe, the hook refresh and the
process table are all stubbed, and every layout lives under ``tmp_path``.
"""
from __future__ import annotations

import dataclasses
import json
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

from mnemo.install import update as upd

GIT_URL = "https://github.com/xyrlan/mnemo.git"
OLD_COMMIT = "581ee3ae28d8e38cac8e777f4fad5bcfece83e47"
NEW_COMMIT = "f6439ee2f5adb48a796545e04fee80eed5802093"


# --------------------------------------------------------------------------
# synthetic layouts
# --------------------------------------------------------------------------


def _dist_info(site: Path, *, version: str = "1.14.0", installer: str = "uv",
               direct_url: Optional[Dict[str, Any]] = None) -> Path:
    dist = site / f"mnemo_claude-{version}.dist-info"
    dist.mkdir(parents=True)
    (dist / "METADATA").write_text(f"Name: mnemo-claude\nVersion: {version}\n", encoding="utf-8")
    (dist / "INSTALLER").write_text(installer + "\n", encoding="utf-8")
    if direct_url is not None:
        (dist / "direct_url.json").write_text(json.dumps(direct_url), encoding="utf-8")
    return dist


def _package(site: Path) -> Path:
    pkg = site / "mnemo"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text('__version__ = "1.14.0"\n', encoding="utf-8")
    return pkg


def _venv(root: Path) -> Dict[str, Path]:
    """A venv laid out the way uv and pipx lay one out on Windows."""
    scripts = root / "Scripts"
    scripts.mkdir(parents=True)
    (scripts / "python.exe").write_bytes(b"MZ")
    (scripts / "pythonw.exe").write_bytes(b"MZ")
    (root / "pyvenv.cfg").write_text("home = C:/py\n", encoding="utf-8")
    site = root / "Lib" / "site-packages"
    site.mkdir(parents=True)
    return {"scripts": scripts, "site": site}


def _receipt(env: Path, bin_dir: Path, *, requirement: str) -> None:
    launcher = (bin_dir / "mnemo.exe").as_posix()
    (env / "uv-receipt.toml").write_text(
        "[tool]\n"
        f"requirements = [{requirement}]\n"
        "entrypoints = [\n"
        f'    {{ name = "mnemo", install-path = "{launcher}", from = "mnemo-claude" }},\n'
        "]\n",
        encoding="utf-8",
    )


def uv_tool_layout(tmp_path: Path, *, git: bool = False,
                   requirement: Optional[str] = None) -> Dict[str, Any]:
    tools, bin_dir = tmp_path / "tools", tmp_path / "bin"
    env = tools / "mnemo-claude"
    v = _venv(env)
    bin_dir.mkdir()
    (bin_dir / "mnemo.exe").write_bytes(b"MZ launcher")
    if requirement is None:
        requirement = (f'{{ name = "mnemo-claude", git = "{GIT_URL}" }}' if git
                       else '{ name = "mnemo-claude" }')
    _receipt(env, bin_dir, requirement=requirement)
    direct = ({"url": GIT_URL, "vcs_info": {"vcs": "git", "commit_id": OLD_COMMIT}}
              if git else None)
    _dist_info(v["site"], direct_url=direct)
    pkg = _package(v["site"])
    return dict(executable=str(v["scripts"] / "python.exe"), prefix=str(env),
                base_prefix="C:/py", frozen=False, package_dir=pkg,
                version="1.14.0", user_site=None)


def pipx_layout(tmp_path: Path, *, git: bool = False) -> Dict[str, Any]:
    env = tmp_path / "pipx" / "venvs" / "mnemo-claude"
    v = _venv(env)
    spec = f"git+{GIT_URL}" if git else "mnemo-claude"
    (env / "pipx_metadata.json").write_text(json.dumps({
        "main_package": {"package": "mnemo-claude", "package_or_url": spec,
                         "apps": ["mnemo.exe"]},
        "pipx_metadata_version": "0.5",
    }), encoding="utf-8")
    direct = ({"url": GIT_URL, "vcs_info": {"vcs": "git", "commit_id": OLD_COMMIT}}
              if git else None)
    _dist_info(v["site"], installer="pip", direct_url=direct)
    pkg = _package(v["site"])
    return dict(executable=str(v["scripts"] / "python.exe"), prefix=str(env),
                base_prefix="C:/py", frozen=False, package_dir=pkg,
                version="1.14.0", user_site=None)


def pip_user_layout(tmp_path: Path, *, git: bool = False) -> Dict[str, Any]:
    python = tmp_path / "Python313"
    python.mkdir()
    (python / "python.exe").write_bytes(b"MZ")
    user_site = tmp_path / "AppData" / "Roaming" / "Python" / "Python313" / "site-packages"
    user_site.mkdir(parents=True)
    direct = ({"url": GIT_URL, "vcs_info": {"vcs": "git", "commit_id": OLD_COMMIT,
                                            "requested_revision": "master"}}
              if git else None)
    _dist_info(user_site, installer="pip", direct_url=direct)
    pkg = _package(user_site)
    return dict(executable=str(python / "python.exe"), prefix=str(python),
                base_prefix=str(python), frozen=False, package_dir=pkg,
                version="1.14.0", user_site=str(user_site))


def frozen_layout(tmp_path: Path) -> Dict[str, Any]:
    exe = tmp_path / "plugin-data" / "bin" / "1.14.2" / "mnemo.exe"
    exe.parent.mkdir(parents=True)
    exe.write_bytes(b"MZ")
    return dict(executable=str(exe), prefix=str(exe.parent), base_prefix=str(exe.parent),
                frozen=True, package_dir=exe.parent / "mnemo", version="1.14.2",
                user_site=None)


def editable_layout(tmp_path: Path) -> Dict[str, Any]:
    checkout = tmp_path / "github" / "mnemo"
    pkg = checkout / "src" / "mnemo"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text('__version__ = "1.14.2"\n', encoding="utf-8")
    env = tmp_path / "venv"
    v = _venv(env)
    _dist_info(v["site"], version="1.14.2", installer="pip",
               direct_url={"url": checkout.as_uri(), "dir_info": {"editable": True}})
    return dict(executable=str(v["scripts"] / "python.exe"), prefix=str(env),
                base_prefix="C:/py", frozen=False, package_dir=pkg,
                version="1.14.2", user_site=None, search_path=[str(v["site"])])


# --------------------------------------------------------------------------
# detection
# --------------------------------------------------------------------------


def test_uv_tool_is_detected_from_its_receipt(tmp_path: Path):
    layout = uv_tool_layout(tmp_path)
    install = upd.detect(**layout)
    assert install.kind == upd.UV_TOOL
    assert install.source == upd.INDEX
    assert install.name == "mnemo-claude"
    assert install.env == Path(layout["prefix"])
    assert install.interpreter == Path(layout["executable"])
    # The launcher uv copies out of the environment: the file a running
    # `mnemo update` holds open, and the one uv failed to overwrite.
    assert install.launchers == (tmp_path / "bin" / "mnemo.exe",)


def test_uv_tool_from_git_carries_url_and_commit(tmp_path: Path):
    install = upd.detect(**uv_tool_layout(tmp_path, git=True))
    assert (install.kind, install.source) == (upd.UV_TOOL, upd.GIT)
    assert install.url == GIT_URL
    assert install.commit == OLD_COMMIT


def test_uv_tool_version_constraint_is_read_from_the_receipt(tmp_path: Path):
    layout = uv_tool_layout(
        tmp_path, requirement='{ name = "mnemo-claude", specifier = ">=1.14, <1.15" }')
    assert upd.detect(**layout).constraint == ">=1.14, <1.15"


def test_pipx_is_detected_from_its_metadata(tmp_path: Path):
    install = upd.detect(**pipx_layout(tmp_path))
    assert (install.kind, install.source, install.name) == (upd.PIPX, upd.INDEX, "mnemo-claude")


def test_pipx_from_git(tmp_path: Path):
    install = upd.detect(**pipx_layout(tmp_path, git=True))
    assert (install.kind, install.source, install.url) == (upd.PIPX, upd.GIT, GIT_URL)


def test_pip_user_is_detected_from_the_user_site(tmp_path: Path):
    install = upd.detect(**pip_user_layout(tmp_path))
    assert (install.kind, install.source) == (upd.PIP_USER, upd.INDEX)
    assert install.interpreter == tmp_path / "Python313" / "python.exe"


def test_frozen_build_is_detected(tmp_path: Path):
    assert upd.detect(**frozen_layout(tmp_path)).kind == upd.FROZEN


def test_code_outside_an_editable_checkout_is_not_that_checkout(tmp_path: Path):
    # A worktree imported through PYTHONPATH=src, beside the main checkout's
    # editable install: refusing it as "the checkout at <main>" would be wrong.
    layout = editable_layout(tmp_path)
    worktree = tmp_path / "worktree" / "src" / "mnemo"
    worktree.mkdir(parents=True)
    layout["package_dir"] = worktree
    assert upd.detect(**layout).kind == upd.UNKNOWN


def test_editable_install_is_detected_through_the_search_path(tmp_path: Path):
    install = upd.detect(**editable_layout(tmp_path))
    assert install.kind == upd.EDITABLE
    assert install.location == tmp_path / "github" / "mnemo"


def test_a_venv_no_installer_claims_is_unknown(tmp_path: Path):
    env = tmp_path / "somevenv"
    v = _venv(env)
    _dist_info(v["site"], installer="pip")
    pkg = _package(v["site"])
    install = upd.detect(executable=str(v["scripts"] / "python.exe"), prefix=str(env),
                         base_prefix="C:/py", frozen=False, package_dir=pkg,
                         version="1.14.0", user_site=None)
    assert install.kind == upd.UNKNOWN


@pytest.mark.parametrize("direct, source", [
    ({"url": "file:///C:/wheels/mnemo_claude-1.14.0-py3-none-any.whl", "archive_info": {}},
     upd.ARCHIVE),
    ({"url": "file:///C:/src/mnemo", "dir_info": {}}, upd.DIRECTORY),
])
def test_fixed_sources_are_recognised(tmp_path: Path, direct, source):
    layout = uv_tool_layout(tmp_path)
    dist = next(Path(layout["package_dir"]).parent.glob("mnemo_claude-*.dist-info"))
    (dist / "direct_url.json").write_text(json.dumps(direct), encoding="utf-8")
    assert upd.detect(**layout).source == source


# --------------------------------------------------------------------------
# the plan: in place, every time
# --------------------------------------------------------------------------

#: Spellings that recreate an environment (or overwrite one wholesale).
FORBIDDEN = {"--reinstall", "--force", "reinstall", "--force-reinstall", "uninstall"}


def _which(name: str) -> Optional[str]:
    return {"uv": "C:/bin/uv.exe", "pipx": "C:/bin/pipx.exe"}.get(name)


@pytest.mark.parametrize("layout_fn", [uv_tool_layout, pipx_layout, pip_user_layout])
@pytest.mark.parametrize("git", [False, True])
def test_every_installer_maps_to_an_in_place_command(tmp_path: Path, layout_fn, git):
    install = upd.detect(**layout_fn(tmp_path, git=git))
    plan = upd.plan(install, which=_which)
    assert plan.refusal is None
    assert plan.argv
    assert not FORBIDDEN & set(plan.argv), plan.argv


def test_uv_tool_maps_to_uv_tool_upgrade(tmp_path: Path):
    install = upd.detect(**uv_tool_layout(tmp_path, git=True))
    plan = upd.plan(install, which=_which)
    assert list(plan.argv) == ["C:/bin/uv.exe", "tool", "upgrade", "mnemo-claude"]
    # Pinned to the environment that was detected, not whatever the shell's
    # UV_TOOL_DIR happens to say.
    assert Path(plan.env["UV_TOOL_DIR"]) == tmp_path / "tools"
    assert Path(plan.env["UV_TOOL_BIN_DIR"]) == tmp_path / "bin"


def test_pipx_maps_to_pipx_upgrade(tmp_path: Path):
    plan = upd.plan(upd.detect(**pipx_layout(tmp_path)), which=_which)
    assert list(plan.argv) == ["C:/bin/pipx.exe", "upgrade", "mnemo-claude"]
    assert Path(plan.env["PIPX_HOME"]) == tmp_path / "pipx"


def test_pip_user_maps_to_pip_install_user_upgrade(tmp_path: Path):
    layout = pip_user_layout(tmp_path)
    plan = upd.plan(upd.detect(**layout), which=_which)
    assert list(plan.argv) == [layout["executable"], "-m", "pip", "install", "--user",
                               "--upgrade", "mnemo-claude"]


def test_pip_user_from_git_keeps_the_requested_revision(tmp_path: Path):
    plan = upd.plan(upd.detect(**pip_user_layout(tmp_path, git=True)), which=_which)
    assert plan.argv[-1] == f"mnemo-claude @ git+{GIT_URL}@master"


@pytest.mark.parametrize("layout_fn, needle", [
    (frozen_layout, "/plugin"),
    (editable_layout, "git"),
])
def test_copies_that_are_not_updated_by_an_installer_are_refused(tmp_path: Path, layout_fn, needle):
    plan = upd.plan(upd.detect(**layout_fn(tmp_path)), which=_which)
    assert not plan.argv
    assert plan.refusal and needle in plan.refusal


def test_a_missing_installer_is_a_refusal_not_a_fallback(tmp_path: Path):
    plan = upd.plan(upd.detect(**uv_tool_layout(tmp_path)), which=lambda _n: None)
    assert not plan.argv
    assert "uv" in (plan.refusal or "")


# --------------------------------------------------------------------------
# running it
# --------------------------------------------------------------------------


class Stubs:
    """The four seams `run` reaches the outside through, recorded."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, *, installer_rc: int = 0,
                 after: Optional[upd.Probe] = None,
                 before_procs: Optional[List[upd.Process]] = None,
                 after_procs: Optional[List[upd.Process]] = None,
                 hooks_rc: int = 0) -> None:
        self.installer_calls: List[upd.Plan] = []
        self.repair_calls: List[Path] = []
        self.probe_calls: List[Path] = []
        self.moved: List[Path] = []
        tables = [before_procs or [], after_procs or []]

        def run_installer(plan):
            self.installer_calls.append(plan)
            return installer_rc

        def probe(interpreter):
            self.probe_calls.append(interpreter)
            return after or upd.Probe(importable=True, version="1.14.2", commit=None)

        def repair(interpreter):
            self.repair_calls.append(interpreter)
            return hooks_rc, "Hooks refreshed in ~/.claude/settings.json"

        def read_processes():
            return tables.pop(0) if tables else []

        monkeypatch.setattr(upd, "_run_installer", run_installer)
        monkeypatch.setattr(upd, "_probe", probe)
        monkeypatch.setattr(upd, "_repair_hooks", repair)
        monkeypatch.setattr(upd, "_read_processes", read_processes)
        monkeypatch.setattr(upd.shutil, "which", _which)


@pytest.fixture
def settings(tmp_home: Path) -> Path:
    return tmp_home / ".claude" / "settings.json"


def _tree(root: Path) -> Dict[str, bytes]:
    return {p.relative_to(root).as_posix(): p.read_bytes()
            for p in sorted(root.rglob("*")) if p.is_file()}


@pytest.mark.parametrize("layout_fn", [frozen_layout, editable_layout])
def test_a_refused_copy_changes_nothing(tmp_path: Path, monkeypatch, capsys, settings,
                                       layout_fn):
    install = upd.detect(**layout_fn(tmp_path))
    before = _tree(tmp_path)
    stubs = Stubs(monkeypatch)
    rc = upd.run(install, hooks_settings=settings, windows=True)
    assert rc == 1
    assert stubs.installer_calls == [] and stubs.repair_calls == []
    assert _tree(tmp_path) == before
    assert "nothing was changed" in capsys.readouterr().err.lower()


def test_a_fixed_source_changes_nothing(tmp_path: Path, monkeypatch, capsys, settings):
    layout = uv_tool_layout(tmp_path)
    dist = next(Path(layout["package_dir"]).parent.glob("mnemo_claude-*.dist-info"))
    (dist / "direct_url.json").write_text(json.dumps(
        {"url": "file:///C:/src/mnemo", "dir_info": {}}), encoding="utf-8")
    install = upd.detect(**layout)
    before = _tree(tmp_path)
    stubs = Stubs(monkeypatch)
    assert upd.run(install, hooks_settings=settings, windows=True) == 1
    assert stubs.installer_calls == [] and stubs.repair_calls == []
    assert _tree(tmp_path) == before
    assert "nothing was changed" in capsys.readouterr().err.lower()


def test_drift_repair_runs_after_a_successful_update(tmp_path: Path, monkeypatch, capsys,
                                                     settings):
    install = upd.detect(**uv_tool_layout(tmp_path))
    stubs = Stubs(monkeypatch, installer_rc=0)
    assert upd.run(install, hooks_settings=settings, windows=False) == 0
    assert len(stubs.installer_calls) == 1
    # On the updated environment's interpreter: the new version's hook
    # definitions, not the ones this process loaded before the update.
    assert stubs.repair_calls == [install.interpreter]
    out = capsys.readouterr().out
    assert "1.14.0 → 1.14.2" in out
    assert "Hooks refreshed" in out


def test_drift_repair_does_not_run_after_a_failed_update(tmp_path: Path, monkeypatch,
                                                        capsys, settings):
    install = upd.detect(**uv_tool_layout(tmp_path))
    stubs = Stubs(monkeypatch, installer_rc=2,
                  after=upd.Probe(importable=True, version="1.14.0", commit=None))
    assert upd.run(install, hooks_settings=settings, windows=False) == 1
    assert stubs.repair_calls == []
    err = capsys.readouterr().err
    assert "still imports" in err


def test_without_global_hooks_there_is_nothing_to_repair(tmp_path: Path, monkeypatch, capsys):
    install = upd.detect(**uv_tool_layout(tmp_path))
    stubs = Stubs(monkeypatch)
    assert upd.run(install, hooks_settings=None, windows=False) == 0
    assert stubs.repair_calls == []
    assert "no mnemo hooks" in capsys.readouterr().out


def test_a_failed_hook_refresh_is_reported(tmp_path: Path, monkeypatch, capsys, settings):
    install = upd.detect(**uv_tool_layout(tmp_path))
    Stubs(monkeypatch, hooks_rc=1)
    assert upd.run(install, hooks_settings=settings, windows=False) == 1
    assert "mnemo init --hooks-only" in capsys.readouterr().err


def test_a_failed_update_that_leaves_mnemo_unimportable_reports_recovery(
        tmp_path: Path, monkeypatch, capsys, settings):
    install = upd.detect(**uv_tool_layout(tmp_path, git=True))
    stubs = Stubs(monkeypatch, installer_rc=2, after=upd.Probe(
        importable=False, error="ModuleNotFoundError: No module named 'mnemo'"))
    assert upd.run(install, hooks_settings=settings, windows=True) == 1
    assert stubs.repair_calls == []
    err = capsys.readouterr().err
    assert "can no longer be imported" in err
    assert "No module named 'mnemo'" in err
    # The recovery measured to work with the interpreter still held …
    assert "uv tool upgrade mnemo-claude" in err
    # … and the last resort, which is only safe with nothing holding it.
    assert "close every Claude Code session" in err
    assert f"uv tool install --reinstall git+{GIT_URL}" in err


def test_success_reported_by_the_installer_is_checked_against_an_import(
        tmp_path: Path, monkeypatch, capsys, settings):
    install = upd.detect(**pipx_layout(tmp_path))
    stubs = Stubs(monkeypatch, installer_rc=0, after=upd.Probe(
        importable=False, error="ModuleNotFoundError: No module named 'mnemo'"))
    assert upd.run(install, hooks_settings=settings, windows=False) == 1
    assert stubs.repair_calls == []
    assert "pipx upgrade mnemo-claude" in capsys.readouterr().err


def test_nothing_newer_is_said_plainly(tmp_path: Path, monkeypatch, capsys, settings):
    install = upd.detect(**uv_tool_layout(tmp_path))
    Stubs(monkeypatch, after=upd.Probe(importable=True, version="1.14.0", commit=None))
    assert upd.run(install, hooks_settings=settings, windows=False) == 0
    assert "already up to date" in capsys.readouterr().out.lower()


def test_dry_run_runs_nothing(tmp_path: Path, monkeypatch, capsys, settings):
    install = upd.detect(**uv_tool_layout(tmp_path))
    stubs = Stubs(monkeypatch)
    assert upd.run(install, hooks_settings=settings, dry_run=True, windows=True) == 0
    assert stubs.installer_calls == [] and stubs.repair_calls == []
    assert "tool upgrade mnemo-claude" in capsys.readouterr().out


# --------------------------------------------------------------------------
# the launcher a running `mnemo update` holds (Windows)
# --------------------------------------------------------------------------


def test_a_launcher_in_use_is_moved_aside_while_the_installer_runs(tmp_path: Path, monkeypatch,
                                                                  settings):
    install = upd.detect(**uv_tool_layout(tmp_path))
    launcher = install.launchers[0]
    monkeypatch.setattr(upd, "_in_use", lambda p: Path(p) == launcher)
    seen: List[bool] = []
    Stubs(monkeypatch)

    def run_installer(plan):
        seen.append(launcher.exists())
        launcher.write_bytes(b"MZ new launcher")  # what uv does once the name is free
        return 0

    monkeypatch.setattr(upd, "_run_installer", run_installer)
    assert upd.run(install, hooks_settings=settings, windows=True) == 0
    assert seen == [False]
    assert launcher.read_bytes() == b"MZ new launcher"
    aside = list(launcher.parent.glob("mnemo.exe.update-*.old"))
    assert [p.read_bytes() for p in aside] == [b"MZ launcher"]


def test_a_launcher_the_installer_did_not_replace_is_put_back(tmp_path: Path, monkeypatch,
                                                              settings):
    install = upd.detect(**uv_tool_layout(tmp_path))
    launcher = install.launchers[0]
    monkeypatch.setattr(upd, "_in_use", lambda p: True)
    Stubs(monkeypatch, installer_rc=1,
          after=upd.Probe(importable=True, version="1.14.0", commit=None))
    assert upd.run(install, hooks_settings=settings, windows=True) == 1
    assert launcher.read_bytes() == b"MZ launcher"
    assert not list(launcher.parent.glob("*.old"))


def test_launchers_left_aside_by_an_earlier_run_are_swept(tmp_path: Path, monkeypatch, settings):
    install = upd.detect(**uv_tool_layout(tmp_path))
    stale = install.launchers[0].with_name("mnemo.exe.update-4242.old")
    stale.write_bytes(b"MZ")
    monkeypatch.setattr(upd, "_in_use", lambda p: False)
    Stubs(monkeypatch)
    upd.run(install, hooks_settings=settings, windows=True)
    assert not stale.exists()


def test_launchers_are_left_alone_off_windows(tmp_path: Path, monkeypatch, settings):
    install = upd.detect(**uv_tool_layout(tmp_path))
    monkeypatch.setattr(upd, "_in_use", lambda p: True)
    Stubs(monkeypatch)
    upd.run(install, hooks_settings=settings, windows=False)
    assert not list(install.launchers[0].parent.glob("*.old"))


# --------------------------------------------------------------------------
# what is still running the previous version
# --------------------------------------------------------------------------

ENV_PY = r"C:\Users\you\.local\share\uv\tools\mnemo-claude\Scripts\python.exe"


def _win_table(rows: List[Dict[str, Any]]) -> str:
    return json.dumps([{"ProcessId": r["pid"], "ParentProcessId": r.get("ppid", 1),
                        "ExecutablePath": r.get("exe"), "CommandLine": r.get("cmd")}
                       for r in rows])


def test_windows_table_is_parsed_and_classified():
    table = upd.parse_windows(_win_table([
        {"pid": 10, "exe": ENV_PY, "cmd": f'"{ENV_PY}" -m mnemo mcp-server'},
        {"pid": 11, "exe": ENV_PY,
         "cmd": f'"{ENV_PY}" "C:\\Users\\you\\.local\\bin\\mnemo.exe" pr-follow'},
        {"pid": 12, "exe": ENV_PY, "cmd": f'{ENV_PY} -m mnemo.hooks.pre_tool_use'},
        # The base interpreter a venv's python.exe redirects to: not this env.
        {"pid": 13, "exe": r"C:\py\python.exe", "cmd": r'"C:\py\python.exe" -m mnemo mcp-server'},
        {"pid": 14, "exe": ENV_PY, "cmd": f'"{ENV_PY}" -c "print(1)"'},
        {"pid": 15, "exe": None, "cmd": None},
    ]))
    roles = {p.pid: upd.mnemo_role(p, Path(ENV_PY), windows=True) for p in table}
    assert roles == {10: "mcp-server", 11: "pr-follow", 12: "hook",
                     13: None, 14: None, 15: None}


def test_a_single_process_table_is_still_a_list():
    rows = upd.parse_windows(json.dumps({"ProcessId": 1, "ParentProcessId": 0,
                                         "ExecutablePath": None, "CommandLine": None}))
    assert [p.pid for p in rows] == [1]


def test_posix_table_is_parsed_and_classified():
    py = "/Users/you/.local/share/uv/tools/mnemo-claude/bin/python"
    table = upd.parse_posix(
        f"  20     1 {py} -m mnemo mcp-server\n"
        f"  21     1 {py}3 -m mnemo pr-follow\n"
        f"  22     1 /usr/bin/python3 -m mnemo mcp-server\n"
        f"garbage\n"
    )
    roles = {p.pid: upd.mnemo_role(p, Path(py), windows=False) for p in table}
    assert roles == {20: "mcp-server", 21: "pr-follow", 22: None}


def _proc(pid: int, sub: str, ppid: int = 1) -> upd.Process:
    return upd.Process(pid=pid, ppid=ppid, exe=ENV_PY, command=f'"{ENV_PY}" -m mnemo {sub}')


def test_processes_on_the_previous_version_are_named(tmp_path: Path, monkeypatch, capsys,
                                                     settings):
    install = upd.detect(**uv_tool_layout(tmp_path))
    install = dataclasses.replace(install, interpreter=Path(ENV_PY))
    monkeypatch.setattr(upd.os, "getpid", lambda: 900)
    me = upd.Process(pid=900, ppid=899, exe=r"C:\py\python.exe", command="python -m mnemo update")
    my_redirector = _proc(899, "update", ppid=1)
    before = [_proc(10, "mcp-server"), _proc(11, "mcp-server"), _proc(12, "pr-follow"),
              _proc(13, "mcp-server"), _proc(14, "resume --watch"),
              upd.Process(pid=15, ppid=1, exe=ENV_PY,
                          command=f'"{ENV_PY}" -m mnemo.hooks.pre_tool_use'),
              me, my_redirector]
    after = [p for p in before if p.pid != 13] + [_proc(30, "mcp-server")]
    Stubs(monkeypatch, before_procs=before, after_procs=after)
    assert upd.run(install, hooks_settings=settings, windows=True) == 0
    out = capsys.readouterr().out
    assert "2 MCP servers" in out and "10, 11" in out
    assert "13" not in out.split("previous version", 1)[1]   # exited during the update
    assert "30" not in out.split("previous version", 1)[1]   # started on the new one
    assert "pr-follow watcher (pid 12)" in out
    assert "resume --watch (pid 14)" in out
    assert "/mcp" in out
    assert "899" not in out and "900" not in out             # the update itself
    assert "pre_tool_use" not in out                         # hooks start fresh


def test_nothing_is_listed_when_nothing_changed(tmp_path: Path, monkeypatch, capsys, settings):
    install = upd.detect(**uv_tool_layout(tmp_path))
    Stubs(monkeypatch, after=upd.Probe(importable=True, version="1.14.0", commit=None),
          before_procs=[_proc(10, "mcp-server")], after_procs=[_proc(10, "mcp-server")])
    upd.run(install, hooks_settings=settings, windows=False)
    assert "MCP server" not in capsys.readouterr().out


def test_an_unreadable_process_table_is_said(tmp_path: Path, monkeypatch, capsys, settings):
    install = upd.detect(**uv_tool_layout(tmp_path))
    Stubs(monkeypatch)
    monkeypatch.setattr(upd, "_read_processes", lambda: None)
    assert upd.run(install, hooks_settings=settings, windows=False) == 0
    assert "could not list" in capsys.readouterr().out.lower()


# --------------------------------------------------------------------------
# the probe and the CLI
# --------------------------------------------------------------------------


def test_probe_output_is_parsed():
    ok = upd.parse_probe(0, json.dumps({"version": "1.14.2", "direct_url": json.dumps(
        {"url": GIT_URL, "vcs_info": {"vcs": "git", "commit_id": NEW_COMMIT}})}), "")
    assert ok == upd.Probe(importable=True, version="1.14.2", commit=NEW_COMMIT)
    broken = upd.parse_probe(1, "", "Traceback …\nModuleNotFoundError: No module named 'mnemo'\n")
    assert broken.importable is False
    assert broken.error == "ModuleNotFoundError: No module named 'mnemo'"


def test_update_is_a_cli_command():
    import mnemo.cli.commands  # noqa: F401 — populates COMMANDS
    from mnemo.cli.parser import ADVANCED_COMMANDS, COMMANDS, INTERNAL_COMMANDS, _build_parser

    assert "update" in COMMANDS
    assert "update" not in ADVANCED_COMMANDS | INTERNAL_COMMANDS
    assert _build_parser().parse_args(["update", "--dry-run"]).dry_run is True
