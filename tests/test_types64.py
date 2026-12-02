"""Pointer typing: the worklist's diagnostic parsing and what a session's check compiles."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from rematch.naming import types64 as T


def diag(path: str, line: int, text: str, kind: str = "warning") -> str:
    return f"{path}:{line}:5: {kind}: {text}"


def test_parse_keeps_pointer_sites_inside_the_worktree(tmp_path: Path) -> None:
    wt = tmp_path / "wt"
    (wt / "src").mkdir(parents=True)
    cast = "cast to smaller integer type 'u32' from 'void *' [-Wpointer-to-int-cast]"
    lost = "implicit conversion loses integer precision: 'uintptr_t' to 'u32' [-Wshorten-64-to-32]"
    wide = "implicit conversion loses integer precision: 's64' to 'int' [-Wshorten-64-to-32]"
    err = "\n".join(
        [
            diag(f"{wt}/src/a.c", 3, cast),
            diag(f"{wt}/src/a.c", 3, cast),  # a second expansion of one line
            diag("../wt/include/a.h", 7, lost),  # relative to the compile's directory
            diag(f"{wt}/src/a.c", 9, wide),
            diag("/elsewhere/sdk.h", 1, cast),
            diag(f"{wt}/src/a.c", 11, "unused variable 'x' [-Wunused-variable]"),
            diag(f"{wt}/src/a.c", 12, "conflicting types for 'memset'", "error"),
            diag(f"{wt}/src/a.c", 12, "previous declaration is here", "note"),
        ]
    )
    cwd = str(tmp_path / "build")
    sites, errors = T.parse_diagnostics(err, wt, cwd, ["uintptr_t"])
    assert [(s.file, s.line) for s in sites] == [("src/a.c", 3), ("include/a.h", 7)]
    assert errors == [f"{wt}/src/a.c:12: conflicting types for 'memset'"]
    everything, _ = T.parse_diagnostics(err, wt, cwd, None)
    assert [s.line for s in everything] == [3, 7, 9]


def test_a_header_site_is_listed_once() -> None:
    own = T.Site("src/b.c", 1, "m")
    shared = T.Site("include/a.h", 2, "m")
    found = T.assign({"src/b.c": ([own, shared], []), "src/a.c": ([shared], ["boom"])})
    assert found.files == {"src/a.c": [shared], "src/b.c": [own]}
    assert found.total() == 2 and found.errors == {"src/a.c": ["boom"]}


def test_port_config_points_the_native_flags_at_a_worktree(tmp_path: Path) -> None:
    db = tmp_path / "compile_commands.json"
    command = (
        "clang -DX -I/port/shim -I/port/mirror/include -I/port/root/lib -I/port/root/sub/inc"
        " -include /port/shim/p.h -Wno-everything -o a.o -c /port/mirror/src/a.c"
    )
    db.write_text(
        json.dumps([{"directory": "/port", "command": command, "file": "/port/mirror/src/a.c"}])
    )
    config = tmp_path / "port.toml"
    config.write_text(
        f'compile_db = "{db}"\nentry = "src/a.c"\n'
        'reroot = [["/port/mirror/include", "{worktree}/include"],'
        ' ["/port/root/sub", "/port/root/sub"], ["/port/root", "{worktree}"]]\n'
    )
    argv, cwd = T.PortConfig.load(config).command(Path("/wt"))
    assert cwd == "/port"
    assert argv[:7] == [
        "clang",
        "-DX",
        "-I/port/shim",
        "-I/wt/include",
        "-I/wt/lib",
        "-I/port/root/sub/inc",
        "-include",
    ]
    assert "-Wno-everything" in argv and "-Wint-to-pointer-cast" in argv
    assert "-o" not in argv and "/port/mirror/src/a.c" not in argv


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    files = {
        "include/base.h": "typedef struct T { int x; } T;\n",
        "include/mid.h": '#include "base.h"\n',
        "include/other.h": "int y;\n",
        "src/own.c": '#include "mid.h"\n',
        "src/direct.c": "#include <base.h>\n",
        "src/up.c": '#include "../include/mid.h"\n',
        "src/none.c": '#include "other.h"\n',
        ".gitignore": "build/\n",
    }
    for rel, text in files.items():
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text(text)
    for args in (["init", "-q"], ["add", "-A"], ["commit", "-qm", "base"]):
        subprocess.run(
            ["git", "-C", str(tmp_path), "-c", "user.name=t", "-c", "user.email=t@t", *args],
            check=True,
        )
    return tmp_path


def test_check_covers_the_includers_that_use_a_changed_header(repo: Path) -> None:
    (repo / "src/direct.c").write_text("#include <base.h>\nT t;\n")
    (repo / "src/up.c").write_text('#include "../include/mid.h"\nint T_size = sizeof(T);\n')
    subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@t",
            "commit",
            "-qam",
            "users",
        ],
        check=True,
    )
    assert T.files_to_check(repo, "src/own.c", "HEAD") == (["src/own.c"], [])
    (repo / "include/base.h").write_text("typedef struct T { void *x; } T;\n")
    files, refused = T.files_to_check(repo, "src/own.c", "HEAD")
    assert files == ["src/own.c", "src/direct.c", "src/up.c"] and not refused
    (repo / "include/base.h").write_text('#include "other.h"\ntypedef struct T { int x; } T;\n')
    files, refused = T.files_to_check(repo, "src/own.c", "HEAD")
    assert files == ["src/own.c", "src/direct.c", "src/up.c"] and not refused  # an include: all
    (repo / "include/base.h").write_text("typedef struct T { int x; } T;\nint unused;\n")
    assert T.files_to_check(repo, "src/own.c", "HEAD") == (["src/own.c"], [])


def test_check_refuses_new_and_deleted_files_and_compiles_other_c_files(repo: Path) -> None:
    (repo / "src/none.c").write_text("int z;\n")  # a caller of a retyped function
    (repo / "include/new.h").write_text("int n;\n")
    (repo / "include/other.h").unlink()
    (repo / "build").mkdir()
    (repo / "build/ignored.h").write_text("")
    files, refused = T.files_to_check(repo, "src/own.c", "HEAD")
    assert sorted(r.split(":")[0] for r in refused) == ["include/new.h", "include/other.h"]
    assert "src/none.c" in files


def test_function_types_split_at_top_level_commas() -> None:
    assert T.function_type("void (*)(void)") == ("void", [])
    assert T.function_type("int (*)(Window *, void (*)(int, int), u8)") == (
        "int",
        ["Window *", "void (*)(int, int)", "u8"],
    )
    assert T.function_type("u16") is None


def cast_msg(src: str, dst: str) -> str:
    return (
        f"cast from '{src}' (aka '{src}') to '{dst}' converts to incompatible function type"
        " [-Wcast-function-type-mismatch]"
    )


@pytest.mark.parametrize(
    ("src", "dst", "hazard"),
    [
        ("void (*)(Obj *)", "int (*)(Obj *)", True),  # reads a return value never set
        ("void (*)(Obj *)", "void (*)(void)", True),  # the argument passes through a register
        ("int (*)(Obj *, int)", "int (*)(Obj *, Obj *)", True),  # integer slot gets a pointer
        ("u32 (*)(int)", "void *(*)(int)", True),
        ("void (*)(u16)", "void (*)(u32)", False),  # widths differ, both integers
        ("void (*)(Obj *)", "void (*)(Obj *, int)", False),  # an extra argument is ignored
        ("int (*)(Obj *)", "void (*)(Obj *)", False),  # the result is dropped
        ("Obj *(*)(void)", "void *(*)(void)", False),
    ],
)
def test_call_hazards(src: str, dst: str, hazard: bool) -> None:
    assert T.call_hazard(cast_msg(src, dst)) is hazard


def test_a_typedef_cast_is_judged_by_its_canonical_type() -> None:
    message = (
        "cast from 'void (*)(Obj *, u32)' (aka 'void (*)(struct Obj *, unsigned int)') to"
        " 'GridCallback' (aka 'void (*)(void *, int, int)') converts to incompatible function"
        " type [-Wcast-function-type-mismatch]"
    )
    assert T.call_hazard(message) is False
    assert T.call_hazard(message.replace("(void *, int, int)", "(void *)")) is True


def test_the_calls_check_keeps_only_hazardous_function_casts(tmp_path: Path) -> None:
    wt = tmp_path / "wt"
    err = "\n".join(
        [
            diag(f"{wt}/src/a.c", 4, cast_msg("void (*)(Obj *)", "void (*)(void)")),
            diag(f"{wt}/src/a.c", 5, cast_msg("void (*)(u16)", "void (*)(u32)")),
            diag(
                f"{wt}/src/a.c",
                6,
                "cast to smaller integer type 'u32' from 'void *' [-Wpointer-to-int-cast]",
            ),
        ]
    )
    sites, _ = T.parse_diagnostics(err, wt, str(tmp_path), None, T.CALLS)
    assert [s.line for s in sites] == [4]
    pointers, _ = T.parse_diagnostics(err, wt, str(tmp_path), None)
    assert [s.line for s in pointers] == [6]


def test_port_config_names_its_check(tmp_path: Path) -> None:
    path = tmp_path / "port.toml"
    path.write_text('compile_db = "db.json"\nentry = "a.c"\ncheck = "calls"\n')
    assert T.PortConfig.load(path).kind is T.CALLS
    path.write_text('compile_db = "db.json"\nentry = "a.c"\ncheck = "both"\n')
    with pytest.raises(T.ScanError):
        T.PortConfig.load(path)


IR = """
define dso_local void @Show(ptr noundef %0) #0 {
  ret void
}
define dso_local ptr @Get(i32 noundef %0, ptr noundef %1) #0 {
  call void @Draw(ptr noundef %1)
  %3 = call i32 @Count()
  ret ptr null
}
declare void @Draw(ptr noundef) #1
declare i32 @Count(...) #1
declare void @OnlyReferenced(i32 noundef) #1
"""


def test_ir_signatures_list_definitions_and_called_declarations() -> None:
    defined, called = T.ir_signatures(IR)
    assert defined == {
        "Show": T.Signature("void", ("ptr",)),
        "Get": T.Signature("ptr", ("i32", "ptr")),
    }
    assert called == {
        "Draw": T.Signature("void", ("ptr",)),
        "Count": T.Signature("i32", (), True),
    }  # OnlyReferenced is never called here


@pytest.mark.parametrize(
    ("called", "defined", "hazard"),
    [
        (T.Signature("i32", ("ptr",)), T.Signature("void", ("ptr",)), True),
        (T.Signature("void", ()), T.Signature("void", ("ptr",)), True),
        (T.Signature("void", ("i32",)), T.Signature("void", ("ptr",)), True),
        (T.Signature("i32", ()), T.Signature("ptr", ()), True),
        (T.Signature("void", ("i16",)), T.Signature("void", ("i32",)), False),
        (T.Signature("void", ("ptr", "i32")), T.Signature("void", ("ptr",)), False),
        (T.Signature("void", ()), T.Signature("i32", ()), False),
        (T.Signature("i32", (), True), T.Signature("void", ("ptr",)), False),
    ],
)
def test_decl_hazards(called: T.Signature, defined: T.Signature, hazard: bool) -> None:
    assert (T.decl_hazard(called, defined) is not None) is hazard


def test_a_decl_site_points_at_the_local_prototype() -> None:
    text = '#include "a.h"\n\nint Draw(void);\n\nvoid f(void) {\n    Draw();\n}\n'
    assert T._decl_line(text, "Draw") == 3
    assert T._decl_line("void f(void) {\n    Draw(x);\n}\n", "Draw") == 2


def test_returns_check_keeps_only_missing_returns(tmp_path: Path) -> None:
    from rematch.naming.types64 import RETURNS, parse_diagnostics

    (tmp_path / "a.c").write_text("")
    stderr = (
        "a.c:3:1: warning: non-void function does not return a value [-Wreturn-type]\n"
        "a.c:4:9: warning: cast to smaller integer type 'u32' from 'void *' "
        "[-Wvoid-pointer-to-int-cast]\n"
    )
    sites, errors = parse_diagnostics(stderr, tmp_path, str(tmp_path), None, RETURNS)
    assert [(s.file, s.line) for s in sites] == [("a.c", 3)] and errors == []
