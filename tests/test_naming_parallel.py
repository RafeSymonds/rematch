"""Parallel naming: picks land on the live worktree; a failing build drops only its culprit."""

from __future__ import annotations

import sqlite3
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from rematch.naming import parallel as P


def git(wt: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(wt), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


@pytest.fixture
def live(tmp_path: Path) -> Path:
    wt = tmp_path / "live"
    (wt / "src").mkdir(parents=True)
    (wt / "src/a.c").write_text("void sub_02000000(void) {\n}\nint x;\n")
    (wt / "src/b.c").write_text("void Named(void) {\n}\n")
    git(tmp_path, "init", "-q", str(wt))
    git(wt, "-c", "user.name=t", "-c", "user.email=t@t", "add", "-A")
    git(wt, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "base")
    return wt


def session_commit(wt: Path, rel: str, text: str) -> str:
    base = git(wt, "rev-parse", "HEAD")
    git(wt, "checkout", "-q", "--detach", base)
    (wt / rel).write_text(text)
    git(wt, "add", "-A")
    git(wt, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", f"names: {rel}")
    sha = git(wt, "rev-parse", "HEAD")
    git(wt, "checkout", "-q", "-")
    return sha


def test_placeholder_files_are_the_address_named_ones(live: Path) -> None:
    assert P.placeholder_files(live) == ["src/a.c"]


def test_a_failing_build_drops_only_the_breaking_session(
    live: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    git(live, "checkout", "-q", "-b", "main")
    good1 = session_commit(live, "src/a.c", "void Thing_Init(void) {\n}\nint x;\n")
    bad = session_commit(live, "src/b.c", "BROKEN\n")
    good2 = session_commit(live, "src/new.c", "int y;\n")

    def problems(s: Any, wt: Path, log: Any) -> list[str]:
        return ["broken"] if "BROKEN" in (wt / "src/b.c").read_text() else []

    monkeypatch.setattr(P, "build_problems", problems)
    s = SimpleNamespace(settings=SimpleNamespace(rematch_var=tmp_path))
    d = P.Driver(s, live, tmp_path / "pool", [], "m", "e", 1, 3, lambda _: None)  # type: ignore[arg-type]
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE integrations (pieces_json TEXT)")
    assert d._pick(good1, "src/a.c", [])
    # an integration commit lands between two picks
    (live / "src/int.c").write_text("int z;\n")
    git(live, "add", "-A")
    git(live, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "integrate")
    for sha, rel in ((bad, "src/b.c"), (good2, "src/new.c")):
        assert d._pick(sha, rel, [])
    d._verify(conn)
    assert (live / "src/int.c").is_file()  # kept
    assert d.stats["landed"] == 2 and d.stats["broke"] == 1
    assert "Thing_Init" in (live / "src/a.c").read_text()
    assert (live / "src/b.c").read_text() == "void Named(void) {\n}\n"
    assert (live / "src/new.c").is_file()


def test_record_moves_rewrites_piece_paths() -> None:
    from rematch.naming.session import record_moves

    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE integrations (pieces_json TEXT)")
    conn.execute("""INSERT INTO integrations VALUES ('["asm/a.s", "src/a.c", "src/a2.c"]')""")
    record_moves(conn, [("src/a.c", "src/x/thing.c")])
    assert conn.execute("SELECT pieces_json FROM integrations").fetchone()[0] == (
        '["asm/a.s", "src/x/thing.c", "src/a2.c"]'
    )


def test_borrowed_compile_db_points_sources_at_the_session_worktree(tmp_path: Path) -> None:
    import json

    live, wt = tmp_path / "live", tmp_path / "w0"
    bdir = live / "build" / "v1"
    bdir.mkdir(parents=True)
    entry = {
        "directory": str(bdir),
        "command": f"{live}/tools/cc -Igen -I../../include -o out/a.o -c ../../src/a.c",
        "file": "../../src/a.c",
        "output": "out/a.o",
    }
    (bdir / "cc.json").write_text(json.dumps([entry]))
    P.borrow_compile_db(live, wt, bdir, bdir / "cc.json", wt / "build/v1/cc.json")
    got = json.loads((wt / "build/v1/cc.json").read_text())[0]
    assert got["directory"] == str(bdir)
    assert got["arguments"] == [
        f"{wt}/tools/cc",
        "-Igen",
        f"-I{wt}/include",
        "-o",
        "out/a.o",
        "-c",
        f"{wt}/src/a.c",
    ]
    assert got["file"] == f"{wt}/src/a.c"


def test_named_files_are_the_names_commits_and_their_moves(live: Path) -> None:
    (live / "src/a.c").write_text("void Thing_Init(void) {\n}\n")
    git(live, "add", "-A")
    git(
        live,
        "-c",
        "user.name=t",
        "-c",
        "user.email=t@t",
        "commit",
        "-qm",
        "names: src/a.c",
        "-m",
        "symbol sub_02000000 -> Thing_Init\nfile src/a.c -> src/thing.c",
    )
    assert P.named_files(live) == {"src/a.c", "src/thing.c"}


def test_bisect_by_halves_finds_one_bad_pick_in_few_builds(
    live: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    git(live, "checkout", "-q", "-b", "main")
    shas = [
        session_commit(live, f"src/n{i}.c", "int x;\n" if i != 5 else "BROKEN\n") for i in range(8)
    ]
    builds = []

    def problems(s: Any, wt: Path, log: Any) -> list[str]:
        builds.append(1)
        return ["broken"] if (wt / "src/n5.c").is_file() else []

    monkeypatch.setattr(P, "build_problems", problems)
    s = SimpleNamespace(settings=SimpleNamespace(rematch_var=tmp_path))
    d = P.Driver(s, live, tmp_path / "pool", [], "m", "e", 1, 8, lambda _: None)  # type: ignore[arg-type]
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE integrations (pieces_json TEXT)")
    for i, sha in enumerate(shas):
        assert d._pick(sha, f"src/n{i}.c", [])
    d._verify(conn)
    assert d.stats["landed"] == 7 and d.stats["broke"] == 1
    assert not (live / "src/n5.c").exists() and (live / "src/n7.c").is_file()
    assert len(builds) <= 7  # a linear replay needs 9


def test_a_pick_follows_its_renames_into_files_changed_meanwhile(
    live: Path, tmp_path: Path
) -> None:
    git(live, "checkout", "-q", "-b", "main")
    (live / "src/a.c").write_text("void Foo(void) {\n}\n")
    git(live, "add", "-A")
    git(live, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "base2")
    base = git(live, "rev-parse", "HEAD")
    git(live, "checkout", "-q", "--detach", base)
    (live / "src/a.c").write_text("void Bar(void) {\n}\n")
    git(
        live,
        "-c",
        "user.name=t",
        "-c",
        "user.email=t@t",
        "commit",
        "-qam",
        "names: src/a.c",
        "-m",
        "symbol Foo -> Bar",
    )
    session = git(live, "rev-parse", "HEAD")
    git(live, "checkout", "-q", "main")
    (live / "src/b.c").write_text("void Foo(void);\nvoid g(void) { Foo(); }\n")  # landed meanwhile
    git(live, "add", "-A")
    git(live, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "other")
    s = SimpleNamespace(
        settings=SimpleNamespace(rematch_var=tmp_path),
        definition=SimpleNamespace(link_order=None),
    )
    d = P.Driver(s, live, tmp_path / "pool", [], "m", "e", 1, 8, lambda _: None)  # type: ignore[arg-type]
    assert d._pick(session, "src/a.c", [])
    assert (live / "src/b.c").read_text() == "void Bar(void);\nvoid g(void) { Bar(); }\n"
    assert git(live, "status", "--porcelain") == ""


def test_a_pick_that_conflicts_only_on_neighbouring_lines_still_lands(
    live: Path, tmp_path: Path
) -> None:
    git(live, "checkout", "-q", "-b", "main")
    (live / "src/h.h").write_text("void sub_A(void);\nvoid sub_B(void);\n")
    git(live, "add", "-A")
    git(live, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "base2")
    base = git(live, "rev-parse", "HEAD")
    git(live, "checkout", "-q", "--detach", base)
    (live / "src/h.h").write_text("void sub_A(void);\nvoid Thing_B(void);\n")
    git(live, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qam", "names: b")
    session = git(live, "rev-parse", "HEAD")
    git(live, "checkout", "-q", "main")
    (live / "src/h.h").write_text("void Thing_A(void);\nvoid sub_B(void);\n")  # neighbour landed
    git(live, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qam", "names: a")
    s = SimpleNamespace(settings=SimpleNamespace(rematch_var=tmp_path))
    d = P.Driver(s, live, tmp_path / "pool", [], "m", "e", 1, 8, lambda _: None)  # type: ignore[arg-type]
    assert d._pick(session, "src/b.c", [])
    assert (live / "src/h.h").read_text() == "void Thing_A(void);\nvoid Thing_B(void);\n"
    assert git(live, "log", "-1", "--format=%s") == "names: b"
