"""Prototype overrides: the protos block, declaration stripping and header edits."""

from __future__ import annotations

import shutil
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from rematch.context.protos import (
    ProtosError,
    extract,
    parameter_types,
    remove_block,
    replace_declarations,
    strip_declarations,
)
from rematch.integrate.compose import compose_piece
from rematch.integrate.headers import header_edits, rewrite_includes
from rematch.worker.check_entry import protos_rejection

CANDIDATE = """/* rematch:types */
typedef struct UnkStruct_0205 { int unk_00; } UnkStruct_0205;
/* rematch:end-types */
/* rematch:protos */
BOOL f(u16 a, void (*cb)(int, u8 *));
// a callee whose header narrows its argument
void g(int x);
/* rematch:end-protos */
BOOL f(u16 a, void (*cb)(int, u8 *)) {
    g(a);
    return TRUE;
}
"""

HEADER = """#ifndef X_H
#define X_H
#define CALL(x) do { f(x); } while (0)
// f is still assembly
void f(void);
static inline int h(void) { return f2(); }
void (*table[2])(void);
void g(u8 x), other(void);
typedef void f_t(void);
#endif
"""


def test_extract_reads_prototypes_with_function_pointer_parameters() -> None:
    assert extract(CANDIDATE) == {
        "f": "BOOL f(u16 a, void (*cb)(int, u8 *));",
        "g": "void g(int x);",
    }
    assert "rematch:protos" not in remove_block(CANDIDATE)
    assert extract("int x;") == {}


@pytest.mark.parametrize(
    ("block", "error"),
    [
        ("/* rematch:protos */ int f(void);", "end-protos"),
        ("/* rematch:protos */ int x; /* rematch:end-protos */", "only function prototypes"),
        ("/* rematch:protos */ int f(void); int f(int); /* rematch:end-protos */", "twice"),
    ],
)
def test_extract_rejects_malformed_blocks(block: str, error: str) -> None:
    with pytest.raises(ProtosError, match=error):
        extract(block)


def test_strip_removes_declarations_not_definitions_macros_or_typedefs() -> None:
    text, found = strip_declarations(HEADER, ["f", "f2", "g"])
    assert found == {"f", "g"}
    assert "void f(void);" not in text and "g(u8 x)" not in text
    assert "#define CALL(x) do { f(x); } while (0)" in text  # a directive, kept
    assert "static inline int h(void) { return f2(); }" in text  # a definition, kept
    assert "typedef void f_t(void);" in text and "// f is still assembly" in text


def test_replace_keeps_the_rest_of_the_header() -> None:
    out = replace_declarations(HEADER, "f", "BOOL f(u16 a);")
    assert out is not None and "BOOL f(u16 a);" in out and "void f(void);" not in out
    assert out.count("\n") == HEADER.count("\n")
    assert replace_declarations(HEADER, "missing", "void missing(int);") is None


def test_header_edits_only_touch_headers_with_a_different_prototype(tmp_path: Path) -> None:
    (tmp_path / "include" / "sub").mkdir(parents=True)
    (tmp_path / "include" / "a.h").write_text("void f(void);\n")
    (tmp_path / "include" / "sub" / "b.h").write_text("int unrelated(void);\n")
    (tmp_path / "include" / "c.h").write_text("BOOL f(u16 a);\n")
    edits = header_edits(tmp_path, ["include"], {"f": "BOOL f(u16 a);"})
    assert edits == {"include/a.h": "BOOL f(u16 a);\n"}


def test_rewrite_includes_points_header_dirs_at_the_copy(tmp_path: Path) -> None:
    worktree = tmp_path / "repo"
    build = worktree / "build" / "v1"
    build.mkdir(parents=True)
    (worktree / "include").mkdir()
    headers = tmp_path / "headers"
    argv = ["cc", "-I../../include", "-I", "../../include", "-I../../src", "-Ifiles"]
    out = rewrite_includes(argv, build, worktree, headers, ["include"])
    assert out == ["cc", f"-I{headers / 'include'}", "-I", str(headers / "include"),
                   "-I../../src", "-Ifiles"]  # fmt: skip


def test_compose_drops_the_block_from_pieces() -> None:
    piece = compose_piece(["global.h"], [("f", CANDIDATE)])
    assert "rematch:protos" not in piece and "void g(int x);" not in piece
    assert "BOOL f(u16 a, void (*cb)(int, u8 *));" in piece  # from the definition


def test_functions_c_calls_keep_their_parameters() -> None:
    task: Any = SimpleNamespace(protos_allowed=["f", "g"], protos_keep_params=["f"])
    ctx = "void f(void);\nvoid g(u8 x);\n"
    assert protos_rejection({"f": "BOOL f(void);"}, task, ctx) is None  # return type only
    reason = protos_rejection({"f": "BOOL f(u16 a);"}, task, ctx)
    assert reason is not None and "keep them" in reason
    assert protos_rejection({"g": "void g(int x);"}, task, ctx) is None  # nobody calls g
    assert parameter_types("void h(unsigned int, Foo *p);") == ["unsigned int", "Foo *"]


def test_only_the_target_and_listed_callees_may_be_redeclared() -> None:
    task: Any = SimpleNamespace(protos_allowed=["f", "g"], protos_keep_params=[])
    assert protos_rejection({"f": "", "g": ""}, task) is None
    reason = protos_rejection({"memset": ""}, task)
    assert reason is not None and "not memset" in reason and "(f, g)" in reason


def test_context_headers_get_the_headers_defining_their_types_first(tmp_path: Path) -> None:
    from rematch.context.header_index import Declaration, HeaderIndex
    from rematch.worker.sandbox import with_type_dependencies

    inc = tmp_path / "include"
    (inc / "constants").mkdir(parents=True)
    (inc / "widget.h").write_text(
        "typedef struct Widget Widget;\nWidget *Widget_New(enum PoolID id, World *f);\n"
    )
    (inc / "constants" / "pool.h").write_text("enum PoolID { POOL_0 };\n")
    (inc / "types.h").write_text("typedef struct World World;\n")
    index = HeaderIndex(
        [
            Declaration("Widget", "include/widget.h", "typedef"),
            Declaration("PoolID", "include/constants/pool.h", "enum"),
            Declaration("World", "include/world.h", "struct"),
            Declaration("World", "include/types.h", "typedef"),
        ]
    )
    out = with_type_dependencies(["include/widget.h"], index, tmp_path)
    assert out == ["include/constants/pool.h", "include/types.h", "include/widget.h"]


def test_overrides_may_not_use_the_files_own_provisional_types() -> None:
    from rematch.worker.check_entry import private_types

    protos = extract(CANDIDATE)
    assert private_types(protos, CANDIDATE) is None  # f and g use only ctx types
    leaky = CANDIDATE.replace("void g(int x);", "void g(UnkStruct_0205 *p);")
    reason = private_types(extract(leaky), leaky)
    assert reason is not None and "UnkStruct_0205" in reason and "void *" in reason


FAKE_CC = """#!/bin/sh
# fails when the header declares f returning u32 and the source stores f in a table
for a in "$@"; do
  case "$a" in -I*) inc="${a#-I}";; -o) next=out;; *) [ "$next" = out ] && out="$a"; next=;;
  esac
  case "$a" in *.c) src="$a";; esac
done
if grep -q "u32 f(" "$inc/x.h" && grep -q "{ f," "$src"; then
  echo "$src:3: illegal implicit conversion"; exit 1
fi
# a char return type changes the caller's code; anything else compiles the same
if grep -q "char f(" "$inc/x.h"; then v=1; else v=0; fi
printf 'int v = %d;\n' "$v" | clang -target armv5te-none-eabi -x c -c - -o "$out"
"""


@pytest.mark.skipif(shutil.which("clang") is None, reason="needs clang to make objects")
def test_a_matching_override_that_breaks_a_c_user_is_rejected(tmp_path: Path) -> None:
    from rematch.worker.check_entry import users_rejection
    from rematch.worker.task import CompileSpec, Task

    cc = tmp_path / "cc"
    cc.write_text(FAKE_CC)
    cc.chmod(0o755)
    base = tmp_path / "headers" / "base"
    (base / "include").mkdir(parents=True)
    (base / "include" / "x.h").write_text("void f(void);\n")
    control = tmp_path / "control"
    (control / "users" / "src").mkdir(parents=True)
    (control / "users" / "src" / "table.c").write_text('#include "x.h"\nT t[] = {\n{ f, 0 }};\n')
    spec = CompileSpec(
        file="src/a.c",
        directory=str(tmp_path),
        argv=[str(cc), f"-I{base / 'include'}", "-c", "src/a.c", "-o", "a.o"],
        source_arg="src/a.c",
        output="a.o",
    )
    task = Task(
        symbol="f", target_symbol="f", tu="asm/a.s", module="main", mode="thumb", versions=[],
        max_checks=5, stagnation_limit=5, toolchain_exec="", objdump="", compile_timeout=10,
        protos_allowed=["f"], protos_users={"f": ["src/table.c"]}, users_compile=spec,
        header_base=str(base), header_dirs=["include"],
    )  # fmt: skip
    work = tmp_path / "work"
    reason = users_rejection(task, {"f": "u32 f(int a);"}, control, work)
    assert reason is not None and "breaks src/table.c" in reason
    assert "src/table.c:3: illegal implicit conversion" in reason
    assert users_rejection(task, {"f": "void f(int a);"}, control, work) is None
    assert users_rejection(task, {"f": "void f(void);"}, control, work) is None  # no edit
    changed = users_rejection(task, {"f": "char f(void);"}, control, work)
    assert changed is not None and "changes the compiled code of src/table.c" in changed


def test_a_definition_decides_its_own_prototype_over_callers_blocks() -> None:
    from rematch.integrate.run import piece_overrides

    def block(*protos: str) -> str:
        return "/* rematch:protos */\n" + "\n".join(protos) + "\n/* rematch:end-protos */\n"

    sources = {
        "caller": block("int f(int a, void *b);", "void g(u8 x);"),
        "f": block("void f(int a, void *b);"),
        "h": "void h(void) {}\n",  # defined here without a block: the header stays
        "caller2": block("int h(int a);"),
    }
    out = piece_overrides(sources)
    assert out == {"f": "void f(int a, void *b);", "g": "void g(u8 x);"}


def test_only_optimization_pragmas_around_a_function_are_allowed() -> None:
    from rematch.lint.readability import lint
    from rematch.worker.check_entry import prefilter

    low = (
        "#pragma push\n#pragma optimization_level 2\n#pragma opt_common_subs off\n"
        "#pragma opt_propagation off\n#pragma opt_rebuildlogicals off\n#pragma force_active on\n"
        "void f(void) {}\n#pragma pop\n"
    )
    assert not lint(low).fail and prefilter(low, "f") is None
    assert lint("#pragma thumb off\nvoid f(void) {}\n").fail
    assert prefilter("#pragma thumb off\nvoid f(void) {}\n", "f") is not None
