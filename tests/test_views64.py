"""Views check of the 64-bit pass: record layouts under both pointer sizes, ties, sites."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from rematch.naming import views64

# (original offset, size, padding?, kind, host offset, name)
REAL = [
    [0, 4, False, "ptr", 0, "heap"],
    [4, 4, False, "ptr", 8, "sprite"],
    [8, 4, False, "val", 16, "count"],
]
VIEW = [
    [0, 8, True, "pad", 0, "unk_00"],
    [8, 4, False, "val", 8, "unk_08"],
]
SAME = [
    [0, 4, False, "ptr", 0, "a"],
    [4, 4, False, "ptr", 8, "b"],
]


def _scan(**parts: object) -> dict[str, object]:
    out: dict[str, object] = {
        "records": {},
        "pointees": {},
        "params": {},
        "calls": [],
        "casts": [],
        "globals": [],
        "vcasts": [],
        "flows": [],
        "deps": [],
        "error": "",
    }
    out.update(parts)
    return out


def test_disagreements_finds_a_field_the_view_puts_at_its_original_offset() -> None:
    assert views64.disagreements(REAL, VIEW) == [(8, "count", 16, "unk_08", 8)]


def test_disagreements_accepts_records_that_agree() -> None:
    assert views64.disagreements(REAL, SAME) == []


def test_flags_drop_outputs_targets_and_warnings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(views64, "_driver_flags", lambda compiler: ["-resource-dir", "/r"])
    argv = ["clang", "-Iinc", "-arch", "arm64", "-Wall", "-fsyntax-only", "-DX=1", "-o", "x.o"]
    assert views64._flags(argv) == [
        "-resource-dir",
        "/r",
        "-Iinc",
        "-DX=1",
        "-Wno-everything",
        "-ferror-limit=0",
    ]


def test_sites_for_a_cast_between_disagreeing_records() -> None:
    scans = {
        "src/a.c": _scan(
            records={"Real@src/a.c:1": REAL, "View@src/a.c:9": VIEW},
            casts=[["Real@src/a.c:1", "View@src/a.c:9", 20]],
        )
    }
    found = views64.sites(scans, ["src/a.c"])["src/a.c"]
    assert len(found) == 1
    line, message = found[0]
    assert line == 20
    assert "offset 0x8" in message and "Real.count at 0x10" in message


def test_sites_follow_void_parameters_into_other_files() -> None:
    scans = {
        "src/a.c": _scan(
            records={"Real@inc/a.h:1": REAL},
            calls=[["Wrapper", ["Real@inc/a.h:1"], 30]],
        ),
        "src/b.c": _scan(
            records={"View@src/b.c:3": VIEW},
            flows=[["Reader", 0, "Wrapper", 0]],
            vcasts=[["Reader", 0, "View@src/b.c:3", 12]],
        ),
    }
    found = views64.sites(scans, ["src/a.c", "src/b.c"])
    assert [line for line, _ in found["src/a.c"]] == [30]
    assert "reads it as a View" in found["src/a.c"][0][1]
    assert found["src/b.c"] == []


def test_sites_compare_objects_behind_pointer_members_at_one_offset() -> None:
    outer = [[0, 4, False, "ptr", 0, "p"]]
    scans = {
        "src/a.c": _scan(
            records={
                "OuterA@src/a.c:1": outer,
                "OuterB@src/a.c:2": outer,
                "Real@src/a.c:3": REAL,
                "View@src/a.c:4": VIEW,
            },
            pointees={
                "OuterA@src/a.c:1": {"0": "Real@src/a.c:3"},
                "OuterB@src/a.c:2": {"0": "View@src/a.c:4"},
            },
            casts=[["OuterA@src/a.c:1", "OuterB@src/a.c:2", 7]],
        )
    }
    found = views64.sites(scans, ["src/a.c"])["src/a.c"]
    assert len(found) == 1 and "through the pointers at offset 0x0" in found[0][1]


def test_sites_report_a_line_once_per_pair() -> None:
    scans = {
        "src/a.c": _scan(
            records={"Real@src/a.c:1": REAL, "View@src/a.c:9": VIEW},
            params={"Use": ["View@src/a.c:9"]},
            calls=[["Use", ["Real@src/a.c:1"], 20]],
            casts=[["Real@src/a.c:1", "View@src/a.c:9", 20]],
        )
    }
    assert len(views64.sites(scans, ["src/a.c"])["src/a.c"]) == 1


@pytest.mark.skipif(shutil.which("clang") is None, reason="needs a clang driver")
def test_scan_file_lays_out_records_for_both_pointer_sizes(tmp_path: Path) -> None:
    (tmp_path / "a.c").write_text(
        "typedef struct Real { void *heap; void *sprite; int count; } Real;\n"
        "typedef struct View { unsigned char unk_00[8]; int unk_08; } View;\n"
        "int Get(void *p) { View *v = p; return v->unk_08; }\n"
        "int Use(Real *r) { return Get(r) + ((View *)r)->unk_08; }\n"
    )
    flags = views64._flags([shutil.which("clang") or "clang"])
    scan = views64.scan_file(flags, str(tmp_path), "a.c")
    assert scan["error"] == ""
    real = scan["records"]["Real@a.c:1"]
    assert [(r[0], r[4]) for r in real] == [(0, 0), (4, 8), (8, 16)]
    assert scan["vcasts"] == [["Get", 0, "View@a.c:2", 3]]
    assert ["Real@a.c:1", "View@a.c:2", 4] in scan["casts"]
    found = views64.sites({"a.c": scan}, ["a.c"])["a.c"]
    assert [line for line, _ in found] == [4]


@pytest.mark.skipif(shutil.which("clang") is None, reason="needs a clang driver")
def test_scan_all_reuses_cached_scans_and_shares_layouts(tmp_path: Path) -> None:
    tree = tmp_path / "tree"
    tree.mkdir()
    (tree / "a.h").write_text("typedef struct Real { void *heap; int count; } Real;\n")
    (tree / "a.c").write_text('#include "a.h"\nint A(Real *r) { return r->count; }\n')
    (tree / "b.c").write_text('#include "a.h"\nint B(Real *r) { return r->count; }\n')
    argv = [shutil.which("clang") or "clang", f"-I{tree}"]
    cache = tmp_path / "cache"
    first = views64.scan_all(argv, tree, ["a.c", "b.c"], cache, 2)
    assert first["a.c"]["deps"] == ["a.h"]
    assert len(list((cache / "views" / "layouts").glob("*.json"))) == 1
    again = views64.scan_all(argv, tree, ["a.c", "b.c"], cache, 2)
    assert again == first
    (tree / "a.h").write_text("typedef struct Real { int count; void *heap; } Real;\n")
    changed = views64.scan_all(argv, tree, ["a.c"], cache, 2)
    assert changed["a.c"]["records"]["Real@a.h:1"] != first["a.c"]["records"]["Real@a.h:1"]


@pytest.mark.skipif(shutil.which("clang") is None, reason="needs a clang driver")
def test_scan_ties_void_returns_and_callback_contexts(tmp_path: Path) -> None:
    (tmp_path / "a.c").write_text(
        "typedef struct Real { void *a; void *b; int n; } Real;\n"
        "typedef struct View { unsigned char pad[8]; int n; } View;\n"
        "static Real gReal;\n"
        "void *GetWork(int x) { return &gReal; }\n"
        "int Use(void) { View *v = GetWork(0); return v->n; }\n"
        "typedef void (*Cb)(void *task, void *data);\n"
        "void Create(Cb cb, void *data);\n"
        "void Task(void *task, void *data) { View *v = data; v->n = 1; }\n"
        "void Start(Real *r) { Create(Task, r); }\n"
    )
    flags = views64._flags([shutil.which("clang") or "clang"])
    scan = views64.scan_file(flags, str(tmp_path), "a.c")
    assert scan["rsources"] == [["GetWork", "Real@a.c:1", 4]]
    assert scan["rviews"] == [["GetWork", "View@a.c:2", 5]]
    assert scan["contexts"] == [["Task", "Real@a.c:1", 9]]
    found = views64.sites({"a.c": scan}, ["a.c"])["a.c"]
    assert [line for line, _ in found] == [4, 5, 9]
    assert "callback Task" in found[2][1]


@pytest.mark.skipif(shutil.which("clang") is None, reason="needs a clang driver")
def test_scan_does_not_tie_allocations_or_different_getters(tmp_path: Path) -> None:
    (tmp_path / "a.c").write_text(
        "typedef struct A { void *p; int n; } A;\n"
        "typedef struct B { unsigned char pad[4]; int n; } B;\n"
        "void *Alloc(int size);\n"
        "void *GetA(void *fs);\n"
        "void *GetB(void *fs);\n"
        "int F(void *fs) {\n"
        "    A *a = GetA(fs); B *b = GetB(fs); A *x = Alloc(8); B *y = Alloc(8);\n"
        "    return a->n + b->n + x->n + y->n;\n"
        "}\n"
    )
    flags = views64._flags([shutil.which("clang") or "clang"])
    scan = views64.scan_file(flags, str(tmp_path), "a.c")
    assert views64.sites({"a.c": scan}, ["a.c"])["a.c"] == []
