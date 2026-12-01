"""Batched integration: one build per batch, culprit by name or by halves (SPEC §10)."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from rematch.db import store
from rematch.integrate import run as R
from rematch.integrate.linkspec import WRITERS
from tests.helpers import git

LINK = "link.txt"


def writer(text: str, old: list[str], new: list[str]) -> str:
    lines = [ln for ln in text.splitlines() if ln not in old]
    return "\n".join([*lines, *new]) + "\n"


def prepared(tu: str) -> R.PreparedTU:
    path = f"src/{tu}.c"
    plan = R.TUPlan(f"asm/{tu}.s", [f"{tu}_f"], [f"{tu}_f"], [], [f"asm/{tu}.s"])
    return R.PreparedTU(plan, {path: f"int {tu};\n"}, [path], f"hash-{tu}", f"{tu} to C")


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    live = tmp_path / "live"
    (live / "src").mkdir(parents=True)
    (live / "asm").mkdir()
    git(live, "init", "-q", "-b", "rematch/live")
    for tu in "abcd":
        (live / "asm" / f"{tu}.s").write_text(f"; {tu}\n")
    (live / LINK).write_text("".join(f"asm/{tu}.s\n" for tu in "abcd"))
    git(live, "add", "-A")
    git(live, "commit", "-q", "-m", "init")
    s = SimpleNamespace(
        settings=SimpleNamespace(rematch_var=tmp_path, live_worktree=live),
        definition=SimpleNamespace(versions={}, build_info=None),
    )
    conn = store.connect(tmp_path / "db.sqlite")
    builds: list[list[str]] = []
    bad: set[str] = set()
    name_in_error: list[bool] = [False]

    def fake_build(_s: Any, worktree: Path, _log: Any) -> list[str]:
        present = sorted(p.stem for p in (worktree / "src").glob("*.c"))
        builds.append(present)
        broken = [t for t in present if t in bad]
        if not broken:
            return []
        where = f" in src_{broken[0]}.c.o" if name_in_error[0] else ""
        return [f"v1: link failed{where}"]

    monkeypatch.setattr(R, "_build_all", fake_build)
    return SimpleNamespace(
        s=s, conn=conn, live=live, builds=builds, bad=bad, name_in_error=name_in_error
    )


def land(env: Any, tus: str) -> list[R.Outcome]:
    out: list[R.Outcome] = []
    R._land(env.s, env.conn, env.live, LINK, writer, [prepared(t) for t in tus], out, print)
    return out


def commits(live: Path) -> list[str]:
    return git(live, "log", "--format=%s").splitlines()


def test_whole_batch_lands_in_one_build_and_one_commit(env: Any) -> None:
    out = land(env, "abc")
    assert [o.status for o in out] == ["committed"] * 3
    assert len(env.builds) == 1
    assert commits(env.live)[0] == "rematch: integrate 3 TUs (3 functions)"
    shas = {r[0] for r in env.conn.execute("SELECT commit_sha FROM integrations")}
    assert len(shas) == 1
    assert not git(env.live, "status", "--porcelain")
    assert (env.live / LINK).read_text().splitlines() == ["asm/d.s", *[f"src/{t}.c" for t in "abc"]]


def test_bisect_commits_each_passing_half_before_the_next(env: Any) -> None:
    env.bad.add("b")
    out = land(env, "abcd")
    status = {o.tu: o.status for o in out}
    assert status == {
        "asm/a.s": "committed",
        "asm/b.s": "failed",
        "asm/c.s": "committed",
        "asm/d.s": "committed",
    }
    # abcd fails, ab fails, a passes (committed), b fails alone, cd passes on top of a
    assert env.builds == [["a", "b", "c", "d"], ["a", "b"], ["a"], ["a", "b"], ["a", "c", "d"]]
    assert commits(env.live)[:2] == ["rematch: integrate 2 TUs (2 functions)", "rematch: a to C"]
    assert not (env.live / "src" / "b.c").exists()
    row = env.conn.execute("SELECT plan_hash FROM integrations WHERE status = 'failed'").fetchone()
    assert row[0] == "hash-b"


def test_culprit_named_in_the_build_output_is_dropped_without_bisecting(env: Any) -> None:
    env.bad.add("c")
    env.name_in_error[0] = True
    out = land(env, "abcd")
    assert {o.tu for o in out if o.status == "failed"} == {"asm/c.s"}
    assert env.builds == [["a", "b", "c", "d"], ["a", "b", "d"]]


def test_exception_restores_the_worktree(env: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*_: Any) -> list[str]:
        raise RuntimeError("container died")

    monkeypatch.setattr(R, "_build_all", boom)
    with pytest.raises(RuntimeError):
        land(env, "ab")
    assert not git(env.live, "status", "--porcelain")
    assert not (env.s.settings.rematch_var / "integrate.journal").exists()


def test_journal_replay_cleans_a_killed_batch(env: Any) -> None:
    R._apply(env.s, env.live, LINK, writer, [prepared("a")])  # written, never built
    assert git(env.live, "status", "--porcelain")
    R.recover_journal(env.s, print)  # type: ignore[arg-type]
    assert not git(env.live, "status", "--porcelain")
    assert not (env.s.settings.rematch_var / "integrate.journal").exists()


def test_failed_before_sees_failures_behind_later_rows(env: Any) -> None:
    plan = prepared("a").plan
    R._record(env.conn, plan, "failed", None, "data", "h-data")
    R._record(env.conn, plan, "failed", None, "types", "h-types")  # the other step, later
    assert R.failed_before(env.conn, "asm/a.s", "h-data")
    assert R.failed_before(env.conn, "asm/a.s", "h-types")
    R._record(env.conn, plan, "committed", "abc", "y", "h2")
    assert not R.failed_before(env.conn, "asm/a.s", "h2")
    assert not R.failed_before(env.conn, "asm/b.s", "h-data")


def test_culprit_needs_a_unique_name() -> None:
    batch = [prepared("a"), prepared("ab")]
    assert R.culprit(["undefined in src_ab.c.o"], batch) is batch[1]
    assert R.culprit(["hash mismatch"], batch) is None
    assert json.dumps(sorted(batch[0].files)) == '["src/a.c"]'


def test_culprit_of_an_undefined_symbol_is_its_old_definer(tmp_path: Path) -> None:
    # "Referenced from" names the user (b); the TU whose removed asm defined it is to blame (a)
    (tmp_path / "asm").mkdir()
    (tmp_path / "asm/a.s").write_text("_020FD198:\n\t.word 0\n")
    (tmp_path / "asm/b.s").write_text("\tldr r0, =_020FD198\n")
    batch = [prepared("a"), prepared("b")]
    err = ['mwldarm: Undefined : "_020FD198"', 'mwldarm: Referenced from "f" in src_b.c.o']
    assert R.culprit(err, batch, tmp_path) is batch[0]
    assert R.culprit(err, batch) is None  # without the tree, no name is left to go by


def test_culprit_by_an_overridden_function_another_file_fails_on() -> None:
    batch = [prepared("a"), prepared("b")]
    batch[1].overrides["sub_02034044"] = "void sub_02034044(int a);"
    assert R.culprit(["src/caller.c:12: 'sub_02034044(long)'"], batch) is batch[1]
    assert R.culprit(["src/caller.c:12: 'sub_020340440(long)'"], batch) is None


def test_a_step_that_rewrites_one_piece_keeps_the_others(env: Any) -> None:
    # types step: the TU keeps its pieces; only the C file changes
    plan = R.TUPlan("asm/a.s", ["a_f"], [], [], ["asm/a.s"])
    step = R.PreparedTU(plan, {"src/a.c": "int a2;\n"}, ["asm/a.s"], "h", "a types merged")
    out: list[R.Outcome] = []
    R._land(env.s, env.conn, env.live, LINK, writer, [step], out, print)
    assert out[0].status == "committed"
    assert (env.live / "asm" / "a.s").is_file()


def test_steps_share_one_pool_and_finish_falls_through_to_data(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[str, str]] = []

    def fn_step(_s: Any, _c: Any, tu: str, **_k: Any) -> Any:
        calls.append(("functions", tu))
        return prepared(tu[4:5])

    def types_step(_s: Any, _c: Any, tu: str, **_k: Any) -> Any:
        calls.append(("types", tu))
        if tu == "asm/b.s":
            return prepared("b")  # types land; data waits for the next cycle
        return R.Outcome(tu, "skipped", "types already merged")

    def data_step(_s: Any, _c: Any, tu: str, **_k: Any) -> Any:
        calls.append(("data", tu))
        return prepared(tu[4:5])

    monkeypatch.setattr(R, "prepare_tu", fn_step)
    monkeypatch.setattr(R, "prepare_types_tu", types_step)
    monkeypatch.setattr(R, "prepare_data_tu", data_step)
    monkeypatch.setattr(R, "live_worktree", lambda _s: env.live)
    monkeypatch.setitem(WRITERS, "test", writer)
    monkeypatch.setitem(R._batch, "size", R.BATCH_START)
    link = SimpleNamespace(format="test", file=LINK)
    env.s.definition = SimpleNamespace(
        asm=SimpleNamespace(format="pret-macros"), link_order=link, require=lambda v, _n: v
    )
    env.s.settings.integrate_workers = 2
    env.s.db_path = env.s.settings.rematch_var / "db.sqlite"
    out = R.integrate(
        env.s,
        env.conn,
        [],
        dry_run=False,
        log=lambda _m: None,
        steps=[("functions", ["asm/a.s"]), ("finish", ["asm/b.s", "asm/c.s"])],
    )
    assert sorted(calls) == [
        ("data", "asm/c.s"),
        ("functions", "asm/a.s"),
        ("types", "asm/b.s"),
        ("types", "asm/c.s"),
    ]
    assert sorted(o.tu for o in out if o.status == "committed") == ["asm/a.s", "asm/b.s", "asm/c.s"]
    assert len(env.builds) == 1  # one batch, one build


def test_landing_applies_prototype_overrides_to_live_headers(env: Any) -> None:
    (env.live / "include").mkdir()
    (env.live / "include" / "x.h").write_text("// x\nvoid f(void);\nint g(void);\n")
    git(env.live, "add", "-A")
    git(env.live, "commit", "-q", "-m", "header")
    env.s.definition = SimpleNamespace(build_info=SimpleNamespace(header_dirs=["include"]))
    p = prepared("a")
    p.overrides = {"f": "BOOL f(u16 a);"}
    out: list[R.Outcome] = []
    assert R._land(env.s, env.conn, env.live, LINK, writer, [p], out, print)  # type: ignore[arg-type]
    assert (env.live / "include" / "x.h").read_text() == "// x\nBOOL f(u16 a);\nint g(void);\n"
    assert "include/x.h" in git(env.live, "show", "--name-only", "--format=", "HEAD")


XMAP = """# .main
  02000000 00000010 .text   Main\t(src_main.c.o)
# .OVY_1
  021E0000 00000010 .text   ov1_A\t(src_a.c.o)
  021E0010 00000010 .text   ov1_B\t(asm_b.s.o)
# .OVY_1.bss
"""


def test_a_wrong_binary_points_at_the_tus_linked_into_it(tmp_path: Path) -> None:
    import hashlib

    from rematch.inventory.mapfile import mwld_section_objects

    assert mwld_section_objects(XMAP)["OVY_1"] == {"src_a.c.o", "asm_b.s.o"}
    build = tmp_path / "build"
    build.mkdir()
    (build / "main.nef.xMAP").write_text(XMAP)
    (build / "main.sbin").write_bytes(b"main")
    (build / "OVY_1.sbin").write_bytes(b"changed")
    good = hashlib.sha1(b"main").hexdigest()
    (tmp_path / "v1.sha1").write_text(f"{good} *main.sbin\n{'0' * 40} *OVY_1.sbin\n")
    vanilla = tmp_path / "vanilla"
    (vanilla / "build").mkdir(parents=True)
    (vanilla / "build" / "OVY_1.sbin").write_bytes(b"chXXXXX")
    s: Any = SimpleNamespace(
        worktree=vanilla,
        definition=SimpleNamespace(
            versions={"v1": SimpleNamespace(checksums=["v1.sha1"])},
            build_info=SimpleNamespace(map="main.nef.xMAP", map_format="mwld-xmap"),
            build_dir=lambda wt, v: wt / "build",
        ),
    )
    batch = [prepared("a"), prepared("c")]
    assert R.binary_culprits(s, tmp_path, ["v1: sha1 mismatch"], batch) == [batch[0]]
    assert R.binary_culprits(s, tmp_path, ["v2: sha1 mismatch"], batch) is None
    note = R.binary_diffs(s, tmp_path, "v1")
    assert note == {"OVY_1": "OVY_1.sbin first differs at 0x021e0002 in ov1_A+0x2 (src_a.c.o)"}


def test_reconcile_reads_function_and_data_steps_from_commit_bodies() -> None:
    m = R._STEP_LINE.match("asm/overlay_99.s to C (148 functions, 148 in C)")
    assert m is not None and m.group(1) == "asm/overlay_99.s" and m.group(3) is None
    m = R._STEP_LINE.match("rematch: asm/unk_0202C730.s data to C (asm/unk_0202C730.s removed)")
    assert m is not None and m.group(3) == "asm/unk_0202C730.s"
    assert R._STEP_LINE.match("asm/a.s provisional types merged (src/a.c: 3->1)") is None


def test_unreferenced_functions_are_kept_alive_in_c(tmp_path: Path) -> None:
    import subprocess

    tu = (
        "\t.public ov08_A\n"
        "\tthumb_func_start ov08_A\nov08_A:\n\tbl ov08_B\n\tthumb_func_end ov08_A\n"
        "\tthumb_func_start ov08_B\nov08_B:\n\tbx lr\n\tthumb_func_end ov08_B\n"
        "\tthumb_func_start ov08_C\nov08_C:\n\tbx lr\n\tthumb_func_end ov08_C\n"
    )
    (tmp_path / "asm").mkdir()
    (tmp_path / "src").mkdir()
    (tmp_path / "asm/ov08.s").write_text(tu)
    (tmp_path / "src/other.c").write_text("void ov08_C(void);\nvoid f(void) {\n    ov08_C();\n}\n")
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "add", "-A"], check=True)
    assert R.unreferenced(tmp_path, "asm/ov08.s", tu, ["ov08_A", "ov08_B", "ov08_C"]) == {"ov08_A"}
    wrap = ("#pragma force_active on", "#pragma force_active reset")
    piece = (
        '#include "global.h"\n\nvoid ov08_A(void) {\n    ov08_B();\n}\n\nvoid ov08_B(void) {\n}\n'
    )
    kept = R.keep_alive(piece, {"ov08_A"}, wrap)
    assert kept == (
        '#include "global.h"\n\n#pragma force_active on\nvoid ov08_A(void) {\n    ov08_B();\n}\n'
        "#pragma force_active reset\n\nvoid ov08_B(void) {\n}\n"
    )
    assert R.keep_alive(kept, {"ov08_A"}, wrap) == kept  # once


def test_unstatic_makes_the_tus_own_functions_global() -> None:
    text = (
        "static void ov49_A(int *p);\nstatic inline int helper(int x) {\n    return x;\n}\n"
        "static void ov49_A(int *p)\n{\n    *p = helper(1);\n}\n"
    )
    assert R.unstatic(text, {"ov49_A"}) == (
        "void ov49_A(int *p);\nstatic inline int helper(int x) {\n    return x;\n}\n"
        "void ov49_A(int *p)\n{\n    *p = helper(1);\n}\n"
    )


def test_piece_spec_carries_reloc_aliases(tmp_path: Path) -> None:
    from rematch.integrate.piece import PieceSpec

    spec = PieceSpec("asm/a.s", ["f"], {}, {}, "x", "objdump", 1.0)
    spec.reloc_aliases = {"ov112_021FFAA4+0x80": "ov112_021FFB24"}
    spec.save(tmp_path)
    assert PieceSpec.load(tmp_path).reloc_aliases == spec.reloc_aliases


def test_moved_headers_are_forwarded_in_the_header_snapshot(tmp_path: Path) -> None:
    import subprocess

    from rematch.integrate import headers as H

    live = tmp_path / "live"
    (live / "include").mkdir(parents=True)
    (live / "include/thing.h").write_text("void Thing(void);\n")
    g = ["git", "-C", str(live)]
    subprocess.run(["git", "init", "-q", "-b", H.LIVE_REF, str(live)], check=True)
    subprocess.run([*g, "add", "-A"], check=True)
    subprocess.run(
        [
            *g,
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@t",
            "commit",
            "-qm",
            "names: src/a.c",
            "-m",
            "file src/a.c -> src/thing.c\nfile include/unk_02000000.h -> include/thing.h",
        ],
        check=True,
    )
    snap = tmp_path / "snap"
    (snap / "include").mkdir(parents=True)
    (snap / "include/thing.h").write_text("void Thing(void);\n")
    H.forward_moved_headers(live, snap, ["include"])
    assert (snap / "include/unk_02000000.h").read_text() == '#include "thing.h"\n'


def test_includes_of_moved_headers_are_respelled() -> None:
    from rematch.integrate.headers import respell_includes

    text = '#include "global.h"\n#include "unk_0200A090.h"\n'
    moves = [("include/unk_0200A090.h", "include/sprite_resource.h")]
    assert respell_includes(text, moves, ["include"]) == (
        '#include "global.h"\n#include "sprite_resource.h"\n'
    )


def test_includes_of_existing_headers_stay(tmp_path: Path) -> None:
    from rematch.integrate.headers import respell_includes

    (tmp_path / "include").mkdir()
    (tmp_path / "include" / "trainer_record.h").write_text("")
    # a session moved the header, undid the move, then moved it again: its log lists the undo
    moves = [("include/trainer_record.h", "include/unk_02069528.h")]
    text = '#include "trainer_record.h"\n#include "unk_0200A090.h"\n'
    chain = [*moves, ("include/unk_0200A090.h", "include/a.h"), ("include/a.h", "include/b.h")]
    assert respell_includes(text, chain, ["include"], tmp_path) == (
        '#include "trainer_record.h"\n#include "b.h"\n'
    )


def test_naming_renames_reach_stored_sources() -> None:
    from rematch.integrate.headers import apply_renames, rename_aliases

    renames = [("sub_0200ABCD", "Pokepic_Tmp"), ("Pokepic_Tmp", "Pokepic_SetVisible")]
    src = "void sub_0200ABCD(int);\nvoid f(S *s) { sub_0200ABCD(s->sub_0200ABCD); }\n"
    assert apply_renames(src, renames) == (
        "void Pokepic_SetVisible(int);\nvoid f(S *s) { Pokepic_SetVisible(s->sub_0200ABCD); }\n"
    )
    assert rename_aliases(renames) == {"Pokepic_SetVisible": "sub_0200ABCD"}


def test_renames_since_a_time_skip_older_naming_commits(tmp_path: Path) -> None:
    import os
    import subprocess

    from rematch.integrate.headers import LIVE_REF, symbol_renames

    subprocess.run(["git", "init", "-q", "-b", LIVE_REF, str(tmp_path)], check=True)
    for when, body in [
        (
            "2026-11-29T10:00:00+00:00",
            "symbol gOff -> gTmp\nsymbol gOn -> gOff\nsymbol gTmp -> gOn",
        ),
        ("2026-11-30T10:00:00+00:00", "symbol sub_1 -> Foo_Init"),
    ]:
        env = {**os.environ, "GIT_COMMITTER_DATE": when, "GIT_AUTHOR_DATE": when}
        subprocess.run(
            [
                "git",
                "-C",
                str(tmp_path),
                "-c",
                "user.name=t",
                "-c",
                "user.email=t@t",
                "commit",
                "-q",
                "--allow-empty",
                "-m",
                f"names: x\n\n{body}",
            ],
            check=True,
            env=env,
        )
    assert len(symbol_renames(tmp_path)) == 4
    assert symbol_renames(tmp_path, since="2026-11-29T23:00:00+00:00") == [("sub_1", "Foo_Init")]
