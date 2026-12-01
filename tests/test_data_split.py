"""Data moving to C beside functions that stay assembly (SPEC §10, `data-left`)."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from rematch.db import store
from rematch.integrate import data_check, data_left
from rematch.integrate import run as R
from rematch.integrate.data_check import DataSpec, rename_spec
from rematch.integrate.data_split import (
    c_references,
    data_file_path,
    required_exports,
    strip_data,
)
from rematch.integrate.linkspec import replace_objects_nitro_lsf
from rematch.integrate.piece import PieceResult
from rematch.integrate.pret_asm import parse_tu, render_asm_pieces, text_only
from tests.helpers import git
from tests.test_data_check import target_object

TU = "asm/foo.s"
DATA = "src/foo_data.c"

ASM = """\t.include "global.inc"
\t.public FuncB
\t.global sTable

\t.text

\tthumb_func_start FuncA
FuncA: ; 0x02000000
\tbl FuncB
\tldr r0, _02000008 ; =sLocal
\t.balign 4, 0
_02000008: .word sLocal
\tthumb_func_end FuncA

\t.rodata

sTable:
\t.word FuncA
sLocal:
\t.word 1
sCOnly:
\t.word 2
sUnused:
\t.word 3
"""

C_PIECE = """#include "global.h"
extern int sUnused;
// sTable in a comment
void FuncB(void) { Use(&sCOnly, "sUnused"); }
"""


def live_tree(root: Path) -> Path:
    (root / "asm").mkdir(parents=True)
    (root / "src").mkdir()
    (root / TU).write_text(ASM)
    (root / "src/foo_c.c").write_text(C_PIECE)
    return root


def test_data_file_path_is_next_to_the_c_pieces() -> None:
    assert data_file_path("asm/overlay_07.s") == "src/overlay_07_data.c"


def test_c_references_skip_comments_and_unused_externs() -> None:
    refs = c_references(C_PIECE)
    assert "sCOnly" in refs and "sTable" not in refs and "sUnused" not in refs


def test_labels_any_piece_uses_must_stay_global(tmp_path: Path) -> None:
    live = live_tree(tmp_path)
    assert required_exports(live, TU, [TU, "src/foo_c.c"]) == ["sCOnly", "sLocal"]


def test_stripped_piece_keeps_functions_and_declares_what_crosses() -> None:
    out = strip_data(ASM, {"FuncA"})
    assert out is not None
    assert ".rodata" not in out and "sCOnly:" not in out and ".global sTable" not in out
    assert "\t.public sLocal" in out and "\t.global FuncA" in out
    assert "\t.public FuncB" in out and "thumb_func_end FuncA" in out
    assert [f.name for f in parse_tu(out).functions] == ["FuncA"]


def test_a_data_only_piece_is_removed() -> None:
    assert strip_data("\t.rodata\nsX:\n\t.word 1\n", set()) is None


def test_renames_apply_to_the_whole_vanilla_side() -> None:
    spec = DataSpec(
        TU,
        ["FuncA"],
        {},
        {"v": {"FuncA": 0}},
        {"v": {"FuncA": {"name": "FuncA", "relocs": [{"target": "sTable+0x4"}]}}},
        {"v": {".rodata": {"symbols": [[0, "sTable", 0]], "relocs": [[0, "X", "FuncA"]]}}},
        ["sTable"],
        "",
        "",
        1.0,
    )
    rename_spec(spec, [("sTable", "sIcons"), ("FuncA", "Icons_Init")])
    assert spec.exports == ["sIcons"] and spec.functions == ["Icons_Init"]
    assert spec.offsets == {"v": {"Icons_Init": 0}}
    assert spec.views["v"]["Icons_Init"]["relocs"] == [{"target": "sIcons+0x4"}]
    assert spec.data["v"][".rodata"]["symbols"] == [[0, "sIcons", 0]]
    assert spec.data["v"][".rodata"]["relocs"] == [[0, "X", "Icons_Init"]]


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    live = live_tree(tmp_path / "live")
    link = live / "main.lsf"
    link.write_text(f"Object {TU}\nObject src/foo_c.c\n")
    git(live, "init", "-q", "-b", "rematch/live")
    git(live, "add", "-A")
    git(live, "commit", "-q", "-m", "init")
    vanilla = tmp_path / "vanilla"
    (vanilla / "asm").mkdir(parents=True)
    (vanilla / TU).write_text(
        ASM.replace(
            "\n\t.rodata",
            "\n\tthumb_func_start FuncB\nFuncB: ; 0x0200000C\n\tbx lr\n"
            "\tthumb_func_end FuncB\n\n\t.rodata",
        )
    )
    s = SimpleNamespace(
        worktree=vanilla,
        settings=SimpleNamespace(
            live_worktree=live, rematch_workdir=tmp_path / "work", rematch_var=tmp_path
        ),
        definition=SimpleNamespace(versions={}, build_info=None),
    )
    conn = store.connect(tmp_path / "db.sqlite")
    with conn:
        for i, (name, status) in enumerate([("FuncA", "stuck"), ("FuncB", "integrated")]):
            conn.execute(
                "INSERT INTO functions (name, address, module, tu_path, source_kind, mode,"
                " status, updated_at) VALUES (?, ?, 'main', ?, 'asm', 'thumb', ?, 'now')",
                (name, i, TU, status),
            )
        conn.execute(
            "INSERT INTO integrations (tu_path, status, functions_json, pieces_json,"
            " created_at) VALUES (?, 'committed', '[]', ?, 'now')",
            (TU, json.dumps([TU, "src/foo_c.c"])),
        )
    monkeypatch.setattr(R, "data_only_tus", lambda _s, _c: [])
    monkeypatch.setattr(data_check, "prepare_data", lambda *a: a)
    monkeypatch.setattr(
        data_check, "check_data", lambda *_a: PieceResult(True, undefined={"FuncA"})
    )
    monkeypatch.setattr(R, "_build_all", lambda *_a: [])
    return SimpleNamespace(s=s, conn=conn, live=live)


def store_source(env: Any) -> None:
    with env.conn:
        env.conn.execute(
            "INSERT INTO piece_sources (tu_path, functions_json, source, created_at, kind)"
            " VALUES (?, '[]', 'const int sTable[1];\\n', 'now', 'data_split')",
            (TU,),
        )


def test_a_tu_with_only_stuck_functions_left_is_eligible(env: Any) -> None:
    assert R.data_ready_tus(env.conn, env.s) == [TU]
    out = R.prepare_data_tu(env.s, env.conn, TU, record=False)
    assert isinstance(out, R.Outcome) and out.status == "eligible"
    assert "1 stuck" in out.detail and "2 label(s)" in out.detail
    assert not git(env.live, "status", "--porcelain")
    assert env.conn.execute("SELECT COUNT(*) FROM integrations").fetchone()[0] == 1


def test_pending_functions_keep_the_data_in_assembly(env: Any) -> None:
    with env.conn:
        env.conn.execute("UPDATE functions SET status = 'untried' WHERE name = 'FuncA'")
    assert R.data_ready_tus(env.conn, env.s) == []
    out = R.prepare_data_tu(env.s, env.conn, TU, record=False)
    assert isinstance(out, R.Outcome) and out.status == "skipped"


def land_split(env: Any) -> str:
    store_source(env)
    step = R.prepare_data_tu(env.s, env.conn, TU, record=True)
    assert isinstance(step, R.PreparedTU)
    assert step.order == [TU, "src/foo_c.c", DATA]
    assert ".rodata" not in step.files[TU] and "\t.global FuncA" in step.files[TU]
    link = "main.lsf"
    assert R._land(env.s, env.conn, env.live, link, replace_objects_nitro_lsf, [step], [], print)
    return str(git(env.live, "log", "-1", "--format=%B"))


def test_split_data_step_lands_and_records_the_pieces(env: Any) -> None:
    assert f"{TU} data to C ({DATA} added)" in land_split(env)
    assert R.current_pieces(env.conn, TU) == [TU, "src/foo_c.c", DATA]
    assert (env.live / "main.lsf").read_text().split() == [
        "Object",
        TU,
        "Object",
        "src/foo_c.c",
        "Object",
        DATA,
    ]
    assert R.data_ready_tus(env.conn, env.s) == []
    # the stuck function matching later keeps the data file and renders no data
    with env.conn:
        env.conn.execute("UPDATE functions SET status = 'matched' WHERE name = 'FuncA'")
    parsed = parse_tu((env.s.worktree / TU).read_text())
    pieces = R._function_pieces(TU, parsed, {"FuncB"}, R.current_pieces(env.conn, TU))
    assert pieces[-1].path == DATA and not any(p.holds_data for p in pieces[1:])
    texts = render_asm_pieces(text_only(parsed), pieces, set(), {"sLocal"})
    assert ".rodata" not in texts[TU] and "\t.public sLocal" in texts[TU]


def test_an_unrecorded_split_commit_is_reconciled(env: Any) -> None:
    land_split(env)
    with env.conn:
        env.conn.execute("DELETE FROM integrations WHERE commit_sha IS NOT NULL")
    env.s.definition = SimpleNamespace(
        link_order=SimpleNamespace(file="main.lsf"),
        require=lambda value, _name: value,
    )
    assert R.reconcile(env.s, env.conn, env.live, print) == 1
    assert R.current_pieces(env.conn, TU) == [TU, "src/foo_c.c", DATA]


def test_data_left_extents_count_pointers() -> None:
    syms = data_left.symbols_of(target_object(), {".rodata": [(4, "sPtr")]})
    assert [(y.name, y.offset, y.size, y.pointers) for y in syms] == [
        ("", 0, 4, 0),
        ("sPtr", 4, 4, 1),
    ]


def test_data_left_groups_by_what_blocks_the_move(env: Any) -> None:
    assert data_left.classify(env.conn, TU) == ("stuck", "1 stuck")
    with env.conn:
        env.conn.execute("UPDATE functions SET status = 'integrated'")
    assert data_left.classify(env.conn, TU) == ("other", "")
    R._record_error(env.conn, TU, "data check: bytes differ")
    assert data_left.classify(env.conn, TU) == ("failed", "data check: bytes differ")


def test_a_new_tu_data_attempt_goes_on_from_the_last_unmatched_candidate(tmp_path: Path) -> None:
    from rematch.integrate.tu_data import SPLIT_TASK, previous_candidate

    conn = store.connect(tmp_path / "db.sqlite")
    tu = "asm/overlay_01.s"

    def attempt(outcome: str, task: str) -> None:
        box = tmp_path / f"box{outcome}{len(task)}"
        box.mkdir()
        (box / "candidate.c").write_text(f"/* {outcome} */\n")
        (box / "TASK.md").write_text(task)
        with conn:
            run = conn.execute(
                "INSERT INTO runs (kind, config_json, started_at, notes)"
                " VALUES ('live', '{}', '', ?)",
                (f"tu_data {tu}",),
            ).lastrowid
            conn.execute(
                "INSERT INTO attempts (run_id, task_kind, model, effort, escalation,"
                " prompt_version, context_version, started_at, outcome, sandbox_path)"
                " VALUES (?, 'tu_data', 'm', 'e', 0, 1, 1, '', ?, ?)",
                (run, outcome, str(box)),
            )

    assert previous_candidate(conn, tu, True) is None
    attempt("nonmatch", f"... {SPLIT_TASK}, so that ...")
    found = previous_candidate(conn, tu, True)
    assert found is not None and found[0] == "/* nonmatch */\n"
    assert previous_candidate(conn, tu, False) is None  # a whole-file attempt: not this kind
    attempt("match", f"... {SPLIT_TASK}, so that ...")
    assert previous_candidate(conn, tu, True) is None  # the last one matched
