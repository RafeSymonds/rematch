"""Narrowing a typing session's ./check to the includers a header change can affect."""

from __future__ import annotations

import subprocess
from pathlib import Path

from rematch.naming import affected

HEADER = """#ifndef A_H
#define A_H
#include "b.h"
#define LIMIT 4
typedef struct Inner { int a; void *p; } Inner;
typedef struct Outer {
    Inner inner;
    int n;
} Outer;
enum Mode { MODE_A, MODE_B = 2 };
typedef void (*Callback)(Outer *o);
extern Outer gOuter;
Outer *Outer_New(int heapId);
#endif
"""


def test_chunks_split_top_level_declarations() -> None:
    got = affected.chunks(HEADER)
    assert got[0] == "#ifndef A_H"
    assert "typedef struct Outer { Inner inner; int n; } Outer;" in got
    assert "Outer *Outer_New(int heapId);" in got


def test_defined_names_per_declaration() -> None:
    names = {c: affected.defined_names(c) for c in affected.chunks(HEADER)}
    assert names["#define LIMIT 4"] == {"LIMIT"}
    assert names['#include "b.h"'] is None
    assert names["typedef struct Outer { Inner inner; int n; } Outer;"] == {"Outer"}
    assert names["enum Mode { MODE_A, MODE_B = 2 };"] == {"Mode", "MODE_A", "MODE_B"}
    assert names["typedef void (*Callback)(Outer *o);"] == {"Callback"}
    assert names["extern Outer gOuter;"] == {"gOuter"}
    assert names["Outer *Outer_New(int heapId);"] == {"Outer_New"}


def test_changed_names() -> None:
    new = HEADER.replace("int a; void *p;", "int a; void *p; int b;")
    assert affected.changed_names(HEADER, new) == {"Inner"}
    assert affected.changed_names(HEADER, HEADER.replace('"b.h"', '"c.h"')) is None


def _repo(tmp_path: Path) -> Path:
    def git(*args: str) -> None:
        subprocess.run(["git", "-C", str(tmp_path), *args], check=True, capture_output=True)

    (tmp_path / "a.h").write_text(HEADER)
    (tmp_path / "b.h").write_text("")
    (tmp_path / "uses_outer_field.c").write_text(
        '#include "a.h"\nint F(void) { return gOuter.n; }\n'
    )
    (tmp_path / "calls_new.c").write_text('#include "a.h"\nvoid G(void) { Outer_New(0); }\n')
    (tmp_path / "unrelated.c").write_text('#include "a.h"\nint H(void) { return LIMIT; }\n')
    git("init", "-q")
    git("add", ".")
    git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "base")
    return tmp_path


def test_affected_follows_embedded_structs_and_externs(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    (repo / "a.h").write_text(HEADER.replace("int a; void *p;", "int a; void *p; int b;"))
    includers = {"uses_outer_field.c", "calls_new.c", "unrelated.c"}
    # Inner changed -> Outer embeds it -> gOuter is an Outer; Outer_New only points to one.
    got = affected.affected(repo, "HEAD", ["a.h"], includers)
    assert got == {"uses_outer_field.c"}


def test_affected_keeps_every_includer_for_an_include_change(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    (repo / "a.h").write_text(HEADER.replace('"b.h"', '"c.h"'))
    assert affected.affected(repo, "HEAD", ["a.h"], {"unrelated.c"}) is None
