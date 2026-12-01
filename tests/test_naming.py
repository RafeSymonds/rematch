"""Naming pass: exact renames, object equality modulo renames (SPEC §16.5)."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from rematch.naming.rename import RenameError, Renamer
from rematch.naming.session import symbol_map

HEADER = """#ifndef A_H
#define A_H
typedef struct Thing {
    int unk_00;
    int unk_04;
} Thing;
typedef struct Other {
    int unk_04;
} Other;
void sub_02000000(Thing *a0, int a1);
#endif
"""

A_C = """#include "a.h"
static int sCount;
void sub_02000000(Thing *a0, int a1) {
    Other o = { .unk_04 = 1 };
    int var0 = a0->unk_04 + o.unk_04;
    a0->unk_04 = var0 + a1;
    sCount++;
}
"""

B_C = """#include "a.h"
static int sCount;
int sub_02000100(Thing *t) {
    sub_02000000(t, 2);
    return t->unk_04 + sCount;
}
"""


@pytest.fixture
def repo(tmp_path: Path) -> Renamer:
    (tmp_path / "include").mkdir()
    (tmp_path / "src").mkdir()
    (tmp_path / "asm").mkdir()
    (tmp_path / "include" / "a.h").write_text(HEADER)
    (tmp_path / "src" / "a.c").write_text(A_C)
    (tmp_path / "src" / "b.c").write_text(B_C)
    (tmp_path / "asm" / "c.s").write_text("\tbl sub_02000000\n\t.word sub_02000000+1\n")
    (tmp_path / "main.lsf").write_text("Object src/a.c\n")
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "add", "-A"], check=True)
    return Renamer(tmp_path, "src/a.c", [f"-I{tmp_path / 'include'}"], ["main.lsf"])


def text(r: Renamer, rel: str) -> str:
    return (r.worktree / rel).read_text()


def test_symbol_renames_every_reference_but_not_fields(repo: Renamer) -> None:
    edits = repo.symbol("sub_02000000", "Thing_Update")
    assert {e.path for e in edits} == {"include/a.h", "src/a.c", "src/b.c", "asm/c.s"}
    assert "bl Thing_Update" in text(repo, "asm/c.s")
    assert "Thing_Update(t, 2)" in text(repo, "src/b.c")
    with pytest.raises(RenameError, match="already appears"):
        repo.symbol("sub_02000100", "Thing_Update")


def test_a_static_is_renamed_only_in_its_own_file(repo: Renamer) -> None:
    repo.symbol("sCount", "sUpdateCount")
    assert "sUpdateCount++" in text(repo, "src/a.c")
    assert "sCount" in text(repo, "src/b.c")


def test_field_rename_is_type_aware(repo: Renamer) -> None:
    pytest.importorskip("clang.cindex")
    edits, skipped = repo.field("Thing", "unk_04", "value")
    assert skipped == 0
    a = text(repo, "src/a.c")
    assert "a0->value + o.unk_04" in a and "a0->value = var0" in a
    assert ".unk_04 = 1" in a  # Other's field, untouched
    assert "t->value" in text(repo, "src/b.c")
    h = text(repo, "include/a.h")
    assert "int value;" in h and h.count("unk_04") == 1
    assert {e.path for e in edits} == {"include/a.h", "src/a.c", "src/b.c"}
    with pytest.raises(RenameError, match="already has a field"):
        repo.field("Thing", "unk_00", "value")


def test_var_rename_covers_uses_and_prototypes(repo: Renamer) -> None:
    pytest.importorskip("clang.cindex")
    repo.var("sub_02000000", "a0", "thing")
    a = text(repo, "src/a.c")
    assert "Thing *thing, int a1" in a and "thing->unk_04 = var0" in a
    assert "Thing *thing, int a1);" in text(repo, "include/a.h")
    repo.var("sub_02000000", "var0", "sum")
    assert "int sum = " in text(repo, "src/a.c")
    with pytest.raises(RenameError, match="already appears"):
        repo.var("sub_02000000", "a1", "sum")


def test_symbol_map_follows_chains() -> None:
    log = [
        {"op": "symbol", "old": "a", "new": "b"},
        {"op": "var", "old": "x", "new": "y"},
        {"op": "symbol", "old": "b", "new": "c"},
    ]
    assert symbol_map(log) == {"a": "c", "b": "c"}  # type: ignore[arg-type]


def test_field_in_a_macro_argument_is_renamed_but_not_in_a_macro_body(repo: Renamer) -> None:
    pytest.importorskip("clang.cindex")
    (repo.worktree / "src" / "a.c").write_text(
        A_C
        + "#define TWICE(x) ((x) * 2)\n#define GET4(p) ((p)->unk_04)\n"
        + "int f(Thing *t) {\n    return TWICE(t->unk_04) + GET4(t);\n}\n"
    )
    _, skipped = repo.field("Thing", "unk_04", "value")
    a = text(repo, "src/a.c")
    assert "TWICE(t->value)" in a
    assert "((p)->unk_04)" in a and skipped == 1  # left for ./check and the build to report


def test_file_moves_a_c_file_and_its_link_order_line(repo: Renamer) -> None:
    edits = repo.file("src/a.c", "src/things/thing_update.c")
    assert (repo.worktree / "src/things/thing_update.c").is_file()
    assert not (repo.worktree / "src/a.c").exists()
    assert text(repo, "main.lsf") == "Object src/things/thing_update.c\n"
    assert repo.session_file == "src/things/thing_update.c"
    assert {"main.lsf", "src/things/thing_update.c"} <= {e.path for e in edits}


def test_a_moved_c_file_takes_its_mirrored_header(repo: Renamer) -> None:
    repo.file("src/a.c", "src/things/thing_update.c")
    assert (repo.worktree / "include/things/thing_update.h").is_file()
    assert repo.moves == [
        ("src/a.c", "src/things/thing_update.c"),
        ("include/a.h", "include/things/thing_update.h"),
    ]
    assert text(repo, "src/b.c").startswith('#include "things/thing_update.h"')


def test_file_moves_a_header_and_every_include_of_it(repo: Renamer) -> None:
    repo.file("include/a.h", "include/things/thing.h")
    assert text(repo, "src/a.c").startswith('#include "things/thing.h"')
    assert text(repo, "src/b.c").startswith('#include "things/thing.h"')


def test_file_refuses_bad_or_taken_paths(repo: Renamer) -> None:
    for new in ("src/A.c", "src/a.h", "include/a.c", "src/b.c", "../a.c"):
        with pytest.raises(RenameError):
            repo.file("src/a.c", new)
    with pytest.raises(RenameError):
        repo.file("src/missing.c", "src/x.c")


def test_check_paths_follow_moves() -> None:
    from rematch.naming.session import moved_from, moved_to

    moves = [("src/a.c", "src/x.c"), ("src/x.c", "src/y/z.c")]
    assert moved_to(moves, "src/a.c") == "src/y/z.c"
    assert moved_from(moves, "src/y/z.c") == "src/a.c"
    assert moved_from(moves, "src/b.c") == "src/b.c"


def test_session_start_compiles_against_the_starting_headers(repo: Renamer, tmp_path: Path) -> None:
    from rematch.naming import session as S

    subprocess.run(
        [
            "git",
            "-C",
            str(repo.worktree),
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@t",
            "commit",
            "-qm",
            "base",
        ],
        check=True,
    )
    base = subprocess.run(
        ["git", "-C", str(repo.worktree), "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    spec = S.NamesSpec(str(repo.worktree), "src/a.c", base, {}, "x", 1.0, repo.clang_args)
    tree = S.base_headers(spec, tmp_path)
    assert (tree / "include/a.h").read_text() == HEADER


def test_a_static_of_a_renamed_type_does_not_make_the_type_static(repo: Renamer) -> None:
    a = text(repo, "src/a.c") + "static Thing *sThing;\n"
    (repo.worktree / "src/a.c").write_text(a)
    repo.symbol("Thing", "Widget")
    assert "} Widget;" in text(repo, "include/a.h")
    assert "static Widget *sThing;" in text(repo, "src/a.c")


def test_field_and_symbol_renames_reach_data_templates(repo: Renamer) -> None:
    (repo.worktree / "files").mkdir()
    tmpl = repo.worktree / "files/things.json.txt"
    tmpl.write_text('#include "a.h"\nconst Thing t = {\n    .unk_04 = {{x}},\n};\n')
    subprocess.run(["git", "-C", str(repo.worktree), "add", "-A"], check=True)
    repo.template_globs = ["files/*.json.txt"]
    repo.field("Thing", "unk_04", "count")
    assert ".count = {{x}}" in tmpl.read_text()
    repo.symbol("Thing", "Widget")
    assert "const Widget t" in tmpl.read_text()


def test_a_static_defined_in_a_header_renames_in_the_header_and_its_users(repo: Renamer) -> None:
    (repo.worktree / "include/data.h").write_text("static const int sTable_X[2] = {1, 2};\n")
    (repo.worktree / "src/a.c").write_text(
        '#include "data.h"\nint f(void) { return sTable_X[0]; }\n'
    )
    subprocess.run(["git", "-C", str(repo.worktree), "add", "-A"], check=True)
    repo.symbol("sTable_X", "sPageTable")
    assert "sPageTable[2]" in text(repo, "include/data.h")
    assert "return sPageTable[0]" in text(repo, "src/a.c")
