"""The ``.mnemo/`` files another program reads, pinned against their writers (#835).

mnemo-desktop reads a dozen of the vault's ``.mnemo/`` logs and ledgers
directly, row by row, with parsers of its own. Nothing in mnemo's suite used
to know: a renamed field passed here and broke the desktop on its next
release. ``tests/contracts/vault-files.released.json`` is the released
description of what those readers rely on — per file, per kind of row, each
field the readers take and the JSON type they accept — and this module holds
mnemo's writers to it.

How a field is checked: every writer in the description is *run* here, into a
temporary vault, the way mnemo runs it (the reflex hook, the MCP server's tool
call, ``mnemo child-report``, …), and the rows it appends are read back. A
contracted field the row no longer carries, or carries with a type the
description does not allow, fails :func:`test_every_writer_still_writes_what_its_readers_take`.
A field the description does not name is free: adding one breaks nothing.

Breaking the contract on purpose means editing the released description in
the same change, which is what a reviewer — and the desktop's maintainer —
then sees in the diff. The comparison itself is pinned on fixtures at the
bottom of this file: a renamed field, a removed one, a widened type, a time
written in another format, and an added field that must stay free.
"""
from __future__ import annotations

import argparse
import importlib
import io
import json
import re
from pathlib import Path
from typing import Any, Callable, Dict, List
from unittest.mock import patch

import pytest

RELEASED = Path(__file__).resolve().parents[1] / "contracts" / "vault-files.released.json"


def _released() -> dict:
    return json.loads(RELEASED.read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# The comparison
# ---------------------------------------------------------------------------

def _alternatives(expr: str) -> List[str]:
    """``a|array<b|c>|d`` → ``[a, array<b|c>, d]``: split on ``|`` outside ``<>``."""
    out, depth, start = [], 0, 0
    for i, ch in enumerate(expr):
        if ch == "<":
            depth += 1
        elif ch == ">":
            depth -= 1
        elif ch == "|" and depth == 0:
            out.append(expr[start:i])
            start = i + 1
    out.append(expr[start:])
    return [a.strip() for a in out]


_FORMAT = re.compile(r"^string\((?P<name>[a-z0-9-]+)\)$")


def fits(expr: str, value: Any, formats: Dict[str, str]) -> bool:
    """Whether *value* is one of the JSON types *expr* allows.

    ``integer`` is a whole number, and ``number`` is any number: a reader that
    takes a float takes an integer too, never the other way round (the
    desktop reads ``seq`` and ``result_count`` with ``as_u64``).
    ``string(<format>)`` is a string matching the released ``formats`` regex:
    the desktop parses times with format-specific code, so a time written in
    another shape is as broken as a missing one.
    """
    for alt in _alternatives(expr):
        if alt == "null" and value is None:
            return True
        if alt == "boolean" and isinstance(value, bool):
            return True
        if isinstance(value, bool):
            continue
        if alt == "integer" and isinstance(value, int):
            return True
        if alt == "number" and isinstance(value, (int, float)):
            return True
        if alt == "string" and isinstance(value, str):
            return True
        m = _FORMAT.match(alt)
        if m and isinstance(value, str) and re.fullmatch(formats[m.group("name")], value):
            return True
        if alt == "object" and isinstance(value, dict):
            return True
        if alt == "array" and isinstance(value, list):
            return True
        if alt.startswith("array<") and alt.endswith(">") and isinstance(value, list):
            inner = alt[len("array<"):-1]
            if all(fits(inner, item, formats) for item in value):
                return True
    return False


def shape(value: Any) -> str:
    """The type *value* has, spelled the way the description spells types."""
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int):
        return "integer"
    if isinstance(value, float):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, dict):
        return "object"
    if isinstance(value, list):
        inner = sorted({shape(v) for v in value})
        return "array<%s>" % "|".join(inner) if inner else "array"
    return type(value).__name__


_MISSING = object()


def _get(row: Any, dotted: str) -> Any:
    for part in dotted.split("."):
        if not isinstance(row, dict) or part not in row:
            return _MISSING
        row = row[part]
    return row


def breaks(fields: Dict[str, str], row: dict, formats: Dict[str, str]) -> List[str]:
    """What *row* breaks of the contracted *fields*; empty when it keeps them all."""
    out = []
    for name, expr in fields.items():
        value = _get(row, name)
        if value is _MISSING:
            out.append(f"{name}: missing (readers take it as {expr})")
        elif not fits(expr, value, formats):
            out.append(f"{name}: written as {shape(value)} {value!r:.60}, readers take {expr}")
    return out


# ---------------------------------------------------------------------------
# The writers, run
# ---------------------------------------------------------------------------

def _rows(vault: Path, name: str) -> List[dict]:
    path = vault / ".mnemo" / name
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip()]


def _configure(vault: Path, monkeypatch, **extra) -> None:
    cfg = {"vaultRoot": str(vault)}
    cfg.update(extra)
    (vault / "mnemo.config.json").write_text(json.dumps(cfg), encoding="utf-8")
    monkeypatch.setenv("MNEMO_CONFIG_PATH", str(vault / "mnemo.config.json"))


def _reflex(vault: Path, monkeypatch, synthetic_index) -> Dict[str, dict]:
    """Two prompts through the real ``UserPromptSubmit`` hook, the judge on,
    its provider a stub: one it injects, one it silences."""
    from mnemo.core.reflex import judge
    from mnemo.hooks import user_prompt_submit as hook

    _configure(vault, monkeypatch, reflex={"enabled": True, "judge": {"provider": "typesafe"}})
    synthetic_index(vault)
    verdict = {"noul": 0.9}

    def client(_state, questions):
        return {"answers": {k: dict(verdict) for k in questions}}

    real_ask = judge.ask

    def ask(vault_root, **kw):
        kw.update(client=client, read_text=lambda slug: f"text of {slug}")
        return real_ask(vault_root, **kw)

    monkeypatch.setattr(judge, "ask", ask)
    prompt = "How do I mock prisma in a jest test with typescript"
    # Two sessions: a second prompt in one session would be ``deduped``
    # before the judge was asked.
    for session, noul in (("s-reflex-1", 0.9), ("s-reflex-2", 0.01)):
        verdict["noul"] = noul
        payload = {"cwd": str(vault), "session_id": session, "prompt": prompt}
        with patch("sys.stdin", io.StringIO(json.dumps(payload))), \
                patch("sys.stdout", io.StringIO()):
            assert hook.main() == 0
    emission, silence = _rows(vault, "reflex-log.jsonl")
    assert emission["emitted"] and silence["silence_reason"] == judge.SILENCE_REASON, (
        emission, silence)
    return {"emission": emission, "silence": silence}


def _access(vault: Path, monkeypatch, synthetic_index) -> Dict[str, dict]:
    """Two tool calls through the real MCP server, and a SessionStart inject row."""
    from mnemo.core.mcp import access_log, server

    _configure(vault, monkeypatch)
    synthetic_index(vault)
    monkeypatch.chdir(vault)  # the server scopes a call to the project of its cwd
    monkeypatch.setenv(server.SESSION_ENV, "s-mcp")
    monkeypatch.delenv(server.SOCKET_ENV, raising=False)
    calls = [("read_mnemo_rule", {"slug": "use-prisma-mock", "scope": "vault"}),
             ("list_rules_by_topic", {"topic": "testing", "query": "prisma mock",
                                      "scope": "vault"})]
    for i, (name, args) in enumerate(calls):
        server.handle_request({"jsonrpc": "2.0", "id": i, "method": "tools/call",
                               "params": {"name": name, "arguments": args}}, vault)
    access_log.record_session_start_inject(
        vault, envelope_bytes=100, included_briefing=True, project="app", agent="app",
        source="startup", session_id="s-start", envelope_chars=90)
    read, listed, inject = _rows(vault, "mcp-access-log.jsonl")
    assert (read["tool"], listed["tool"], inject["tool"]) == (
        "read_mnemo_rule", "list_rules_by_topic", "session_start.inject")
    assert read["hit_slugs"] and listed["hit_slugs"], (read, listed)
    return {"read_mnemo_rule": read, "list_rules_by_topic": listed,
            "session_start.inject": inject}


def _briefings(vault: Path, monkeypatch, _index) -> Dict[str, dict]:
    from mnemo.core.briefing import BriefingRecord
    from mnemo.core.mcp import access_log

    _configure(vault, monkeypatch)
    path = vault / "bots" / "app" / "briefings" / "sessions" / "w.md"
    record = BriefingRecord(path=path, frontmatter={"session_id": "w", "date": "2026-12-01"},
                            body="## TL;DR\nDone.\n")
    access_log.record_briefing_read(vault, record, reader_session_id="s-reader",
                                    source="startup", mode="index", entries=3, index_bytes=400)
    (row,) = _rows(vault, "briefing-log.jsonl")
    return {"read": row}


def _frictions(vault: Path, monkeypatch, _index) -> Dict[str, dict]:
    from mnemo.core.friction import ledger

    _configure(vault, monkeypatch)
    assert ledger.record(vault, ledger.FrictionRecord(
        session_id="s-friction", project="app", quote="no, use the fixture",
        rule_text="Use the fixture.", briefing="bots/app/briefings/sessions/w.md"))
    (row,) = _rows(vault, ledger.LEDGER_NAME)
    return {"correction": row}


def _learned(vault: Path, monkeypatch, _index) -> Dict[str, dict]:
    from mnemo.core import learned

    learned.record(vault, run_id="r1", entries=[
        {"slug": "use-the-fixture", "type": "feedback", "name": "Use the fixture",
         "projects": ["app"], "confidence": 0.9, "quote": "no, use the fixture"}])
    (row,) = _rows(vault, "learned.jsonl")
    return {"promoted": row}


def _activity(vault: Path, monkeypatch, _index) -> Dict[str, dict]:
    from mnemo.core.rule_activation import activity_log
    from mnemo.core.rule_activation.matching import EnforceHit, EnrichHit

    _configure(vault, monkeypatch)
    activity_log.log_denial(vault, EnforceHit(slug="no-force-push", project="app",
                                              reason="force push"),
                            {"command": "git push --force"})
    activity_log.log_enrichment(vault, [EnrichHit(slug="use-the-fixture", project="app",
                                                  rule_body_preview="Use it.")],
                                "Edit", {"file_path": "src/a.py"})
    (denial,) = _rows(vault, "denial-log.jsonl")
    (enrich,) = _rows(vault, "enrichment-log.jsonl")
    return {"denial": denial, "enrichment": enrich}


def _offers(vault: Path, monkeypatch, _index) -> Dict[str, dict]:
    from mnemo.core import inbox

    inbox.record(vault, event=inbox.PROMOTED, key="k1", project="app",
                 session_id="s-review", via=inbox.VIA_REVIEW)
    (row,) = _rows(vault, "inbox-offers.jsonl")
    return {"review_decision": row}


def _parents(vault: Path, monkeypatch, _index) -> Dict[str, dict]:
    from mnemo.core.sessions import parents

    assert parents.record("c0da0f55", vault_root=vault,
                          env={parents.PARENT_ENV: "p-session"}) == "p-session"
    (row,) = _rows(vault, parents.LOG_NAME)
    return {"link": row}


def _agents(vault: Path, monkeypatch, _index) -> Dict[str, dict]:
    from mnemo.core.sessions import child_agents

    child_agents.record(child_agents.ChildAgent(
        short_id="0a1b2c3d", agent="grok", session_id="019a0000-0000-7000-8000-00000a1b2c3d",
        home="/Users/you/.grok", cwd="/Users/you/app-wt-7"), vault_root=vault)
    (row,) = _rows(vault, child_agents.LOG_NAME)
    return {"agent": row}


def _child_reports(vault: Path, monkeypatch, _index) -> Dict[str, dict]:
    """``mnemo child-report`` twice, the way the stop hook launches it: once
    delivered, once to a parent that is not live, which holds the notice;
    then the parent's next prompt claims it."""
    from mnemo.cli.runtime import main as cli_main
    from mnemo.core.sessions import held_notices, inbound_policy, inbox, report_card as rc

    _configure(vault, monkeypatch)
    card = rc.Card(short_id="c0da0f55", target=7,
                   pr=rc.PR(number=12, url="https://github.com/o/r/pull/12", state="OPEN"),
                   checks={"pass": 3}, tree_seen=True)
    monkeypatch.setattr(rc, "gather", lambda *a, **k: card)
    monkeypatch.setattr(inbox, "outlook", lambda *a, **k: inbound_policy.ACCEPTED)
    for why in ("", "parent not live"):
        monkeypatch.setattr(inbox, "deliver", lambda *a, _why=why, **k: _why)
        assert cli_main(["child-report", "c0da0f55", "--parent", "P1",
                         "--cwd", "/x/app-wt-7", "--transcript", "/t/c.jsonl"]) == 0
    delivered, held = _rows(vault, rc.LOG_NAME)
    assert (delivered["delivered"], held["delivered"]) == (True, False)
    assert held_notices.claim(vault, "P1")
    notice, claim = _rows(vault, held_notices.LOG_NAME)
    return {"finished": delivered, "finished_undelivered": held,
            "_held:notice": notice, "_held:claim": claim}


#: File → the run that writes it; a run may write two files at once.
WRITERS: Dict[str, Callable[..., Dict[str, dict]]] = {
    "reflex-log.jsonl": _reflex,
    "mcp-access-log.jsonl": _access,
    "briefing-log.jsonl": _briefings,
    "friction-ledger.jsonl": _frictions,
    "learned.jsonl": _learned,
    "denial-log.jsonl": lambda *a: {k: v for k, v in _activity(*a).items() if k == "denial"},
    "enrichment-log.jsonl": lambda *a: {k: v for k, v in _activity(*a).items()
                                        if k == "enrichment"},
    "inbox-offers.jsonl": _offers,
    "dispatch-parents.jsonl": _parents,
    "child-agents.jsonl": _agents,
    "child-reports.jsonl": lambda *a: {k: v for k, v in _child_reports(*a).items()
                                       if not k.startswith("_held:")},
    "held-notices.jsonl": lambda *a: {k[len("_held:"):]: v for k, v in _child_reports(*a).items()
                                      if k.startswith("_held:")},
}


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError("a contract test reached the network")
    monkeypatch.setattr("urllib.request.urlopen", refuse)


# ---------------------------------------------------------------------------
# The contract, held
# ---------------------------------------------------------------------------

def test_every_released_file_has_a_writer_run_here():
    assert set(_released()["files"]) == set(WRITERS)


@pytest.mark.parametrize("name", sorted(_released()["files"]))
def test_every_writer_still_writes_what_its_readers_take(
        name, tmp_vault, monkeypatch, synthetic_index):
    released = _released()
    spec = released["files"][name]
    written = WRITERS[name](tmp_vault, monkeypatch, synthetic_index)
    assert set(written) == set(spec["rows"]), (
        f"{name}: the run here wrote rows of kinds {sorted(written)}, "
        f"the released description has {sorted(spec['rows'])}")
    found = {kind: breaks(fields, written[kind], released["formats"])
             for kind, fields in spec["rows"].items()}
    found = {kind: problems for kind, problems in found.items() if problems}
    assert not found, (
        f"{name} no longer writes what {', '.join(spec['readers'])} read:\n"
        + "\n".join(f"  {kind}: {p}" for kind, problems in found.items() for p in problems)
        + f"\nIf that is meant, change {RELEASED.name} in this same change, "
          "and tell the readers' maintainers.")


def _writer_modules() -> List[str]:
    return sorted({m for spec in _released()["files"].values() for m in spec["writers"]})


@pytest.mark.parametrize("module", _writer_modules())
def test_each_writer_module_names_its_outside_readers(module):
    """A maintainer about to rename a field reads the module, not this test."""
    doc = importlib.import_module(module).__doc__ or ""
    files = [n for n, spec in _released()["files"].items() if module in spec["writers"]]
    assert "mnemo-desktop" in doc and "vault-files.released.json" in doc, (
        f"{module} writes {', '.join(files)}, which mnemo-desktop reads; "
        "its docstring must say so and point at the released description")


def test_the_constants_the_readers_copy_still_hold():
    for dotted, value in _released()["constants"].items():
        module, _, attr = dotted.rpartition(".")
        assert getattr(importlib.import_module(module), attr) == value, dotted


def test_a_rotated_log_is_the_name_the_readers_read(tmp_path):
    """The desktop reads ``<log>.1`` before ``<log>`` for every file the
    description marks ``rotates``."""
    from mnemo.core.log_utils import rotate_if_needed

    rotating = [n for n, spec in _released()["files"].items() if spec.get("rotates")]
    assert rotating
    for name in rotating:
        live = tmp_path / name
        live.write_text("{}\n", encoding="utf-8")
        rotate_if_needed(live, 1)
        assert (tmp_path / (name + ".1")).exists() and not live.exists(), name


def test_the_released_description_is_well_formed():
    released = _released()
    for name, spec in released["files"].items():
        assert spec["readers"] and spec["writers"] and spec["rows"], name
        for kind, fields in spec["rows"].items():
            assert fields, f"{name}: {kind} contracts no field"
            for field_name, expr in fields.items():
                for alt in _alternatives(expr):
                    m = _FORMAT.match(alt)
                    assert not m or m.group("name") in released["formats"], (name, field_name)


# ---------------------------------------------------------------------------
# The comparison, on fixtures
# ---------------------------------------------------------------------------

FORMATS = {"utc-z": r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d+)?Z"}
FIELDS = {"short_id": "string", "ts": "string(utc-z)", "delivered": "boolean|null",
          "seq": "integer", "score": "number", "emitted": "array<string>",
          "judge.scores": "array<array<number|string>>"}
ROW = {"short_id": "c0da0f55", "ts": "2026-12-03T10:00:00Z", "delivered": True, "seq": 3,
       "score": 5, "emitted": ["a"], "judge": {"scores": [["a", 0.75]]}}


def test_the_row_as_released_breaks_nothing():
    assert breaks(FIELDS, ROW, FORMATS) == []


def test_an_added_field_is_free():
    assert breaks(FIELDS, dict(ROW, reporter=4242, judge={"scores": [], "ms": 3}), FORMATS) == []


def test_a_renamed_field_breaks_the_contract():
    row = dict(ROW)
    row["short"] = row.pop("short_id")
    assert breaks(FIELDS, row, FORMATS) == ["short_id: missing (readers take it as string)"]


def test_a_removed_nested_field_breaks_the_contract():
    assert breaks(FIELDS, dict(ROW, judge={"ms": 3}), FORMATS) == [
        "judge.scores: missing (readers take it as array<array<number|string>>)"]


@pytest.mark.parametrize("field_name, value", [
    ("seq", 3.5),                       # the desktop reads it with as_u64
    ("seq", "3"),
    ("delivered", "yes"),
    ("score", True),                    # a bool is no number, in JSON or in serde
    ("emitted", "a"),
    ("emitted", [{"slug": "a"}]),
    ("judge.scores", [[{"a": 1}]]),
    ("ts", "2026-12-03T10:00:00+00:00"),  # iso_ms parses only the Z form
])
def test_a_changed_type_breaks_the_contract(field_name, value):
    row = json.loads(json.dumps(ROW))
    if field_name == "judge.scores":
        row["judge"]["scores"] = value
    else:
        row[field_name] = value
    (problem,) = breaks(FIELDS, row, FORMATS)
    assert problem.startswith(f"{field_name}: written as")


def test_a_narrower_type_than_released_still_reads():
    """An integer where readers take any number, a string where they take a
    string or null, an empty list where they take a list of strings."""
    assert breaks({"n": "number", "s": "string|null", "e": "array<string>"},
                  {"n": 3, "s": "x", "e": []}, FORMATS) == []


def test_a_fixture_renamed_in_the_released_file_fails_against_the_real_writer(
        tmp_vault, monkeypatch, synthetic_index):
    """The other direction: the description names a field the writer never
    wrote, as a rename in mnemo would look from the reader's side."""
    released = _released()
    spec = json.loads(json.dumps(released["files"]["dispatch-parents.jsonl"]))
    fields = spec["rows"]["link"]
    fields["parent"] = fields.pop("parent_session")
    row = WRITERS["dispatch-parents.jsonl"](tmp_vault, monkeypatch, synthetic_index)["link"]
    assert breaks(fields, row, released["formats"]) == [
        "parent: missing (readers take it as string)"]


def test_shape_spells_what_a_row_holds():
    assert [shape(v) for v in (None, True, 3, 2.5, "x", {}, [], [["a", 1.0], ["b", 2]])] == [
        "null", "boolean", "integer", "number", "string", "object", "array",
        "array<array<integer|string>|array<number|string>>"]
