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


def test_check_covers_every_includer_of_a_changed_header(repo: Path) -> None:
    assert T.files_to_check(repo, "src/own.c", "HEAD") == (["src/own.c"], [])
    (repo / "include/base.h").write_text("typedef struct T { void *x; } T;\n")
    files, refused = T.files_to_check(repo, "src/own.c", "HEAD")
    assert files == ["src/own.c", "src/direct.c", "src/up.c"] and not refused


def test_check_refuses_new_and_deleted_files_and_compiles_other_c_files(repo: Path) -> None:
    (repo / "src/none.c").write_text("int z;\n")  # a caller of a retyped function
    (repo / "include/new.h").write_text("int n;\n")
    (repo / "include/other.h").unlink()
    (repo / "build").mkdir()
    (repo / "build/ignored.h").write_text("")
    files, refused = T.files_to_check(repo, "src/own.c", "HEAD")
    assert sorted(r.split(":")[0] for r in refused) == ["include/new.h", "include/other.h"]
    assert "src/none.c" in files
