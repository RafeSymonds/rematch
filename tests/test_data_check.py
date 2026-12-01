"""tu_data check: data sections compare as linker concatenations, references by location."""

from __future__ import annotations

from dataclasses import asdict
from pathlib import Path

from rematch.integrate.data_check import _compare_layout, data_relocs, export_problems, layouts
from rematch.integrate.data_check import locator as make_locator
from rematch.toolchain.objects import ObjectFile, Reloc, Section, Symbol

ALLOC = 0x2


def sec(
    index: int, name: str, data: bytes, align: int, relocs: list[Reloc] | None = None
) -> Section:
    return Section(index, name, data, relocs or [], False, align, ALLOC, len(data))


def target_object() -> ObjectFile:
    """Vanilla asm object: one .rodata with a 2-byte value at 0 and a pointer at 4 to it."""
    rodata_sym = Symbol(".rodata", 0, 0, "SECTION", "LOCAL", 1)
    data = b"\x07\x00\x00\x00" + bytes(4)
    return ObjectFile(
        Path("t.o"),
        {1: sec(1, ".rodata", data, 4, [Reloc(4, "R_ARM_ABS32", rodata_sym, 0)])},
        [rodata_sym],
    )


def candidate() -> ObjectFile:
    """mwcc-like: the 2-byte object in its own section, the pointer table in another."""
    small = Symbol("sSmall", 0, 2, "OBJECT", "LOCAL", 2)
    table = Symbol("sTable", 0, 4, "OBJECT", "GLOBAL", 1)
    target = small
    return ObjectFile(
        Path("c.o"),
        {
            2: sec(2, ".rodata", b"\x07\x00", 4),
            1: sec(1, ".rodata", bytes(4), 4, [Reloc(0, "R_ARM_ABS32", target, 0)]),
        },
        [table, small],
    )


def saved(obj: ObjectFile) -> dict[str, dict[str, object]]:
    lays = layouts(obj)
    data_relocs(obj, lays, make_locator(lays))
    return {k: {kk: vv for kk, vv in asdict(v).items() if kk != "base"} for k, v in lays.items()}


def test_sections_concatenate_in_index_order_with_alignment() -> None:
    lays = layouts(candidate())
    assert lays[".rodata"].base == {1: 0, 2: 4}
    assert lays[".rodata"].size == 6


def test_reference_by_location_matches_and_wrong_object_fails() -> None:
    tgt = saved(target_object())[".rodata"]
    # the target has the value first; this candidate is laid out the other way round
    c = layouts(candidate())
    data_relocs(candidate(), c, make_locator(c))
    problems = _compare_layout(".rodata", tgt, c[".rodata"])
    assert any("size 0x6, target 0x8" in p for p in problems)
    assert any("layout" in p for p in problems)


def test_matching_layout_has_no_problems() -> None:
    tgt = saved(target_object())[".rodata"]
    same = target_object()
    lays = layouts(same)
    data_relocs(same, lays, make_locator(lays))
    assert _compare_layout(".rodata", tgt, lays[".rodata"]) == []


def test_exports_stay_global_in_place() -> None:
    target = {".data": {"symbols": [(0, "gTable", 0), (8, "_0223B330", 0)]}}
    good = {"gTable": (".data", 0), "_0223B330": (".data", 8)}
    assert export_problems(["gTable"], target, good, {"gTable": "GLOBAL"}) == []
    hidden = export_problems(["gTable"], target, good, {"gTable": "LOCAL"})
    assert hidden == ["gTable is used by other files: define it global at .data+0x0"]
    # other data may be global as well (another data file of the TU refers to it)
    both = {"gTable": "GLOBAL", "_0223B330": "GLOBAL"}
    assert export_problems(["gTable"], target, good, both) == []


def test_unreferenced_data_sections_are_dropped_like_the_linker_does() -> None:
    from rematch.integrate.data_check import dead_sections

    obj = candidate()  # sTable (section 1) points at sSmall (section 2); nothing points at 1
    text = sec(3, ".text", bytes(4), 4)
    lone = sec(4, ".rodata", bytes(8), 4)
    table_ref = Reloc(0, "R_ARM_ABS32", Symbol("sTable", 0, 4, "OBJECT", "GLOBAL", 1), 0)
    used = ObjectFile(
        obj.path,
        {**obj.sections, 3: Section(3, ".text", bytes(4), [table_ref], False, 4, 0x6, 4), 4: lone},
        [*obj.symbols, Symbol("sLone", 0, 8, "OBJECT", "GLOBAL", 4)],
    )
    assert dead_sections(used, set()) == {4: ["sLone"]}  # sSmall lives through sTable
    assert dead_sections(used, {"sLone"}) == {}  # another file uses it
    assert dead_sections(ObjectFile(obj.path, {**obj.sections, 3: text}, obj.symbols), set()) == {
        1: ["sTable"],
        2: ["sSmall"],
    }
    assert 4 not in layouts(used, {4})[".rodata"].base


def test_static_initializer_tables_are_part_of_the_data() -> None:
    from pathlib import Path

    from rematch.integrate.data_check import special_sections
    from rematch.toolchain.objects import ObjectFile, Reloc, Section, Symbol

    fn = Symbol("ov12_022399BC", 0, 0x18, "FUNC", "GLOBAL", 1)
    sinit = Section(2, ".sinit", b"\0" * 4, [Reloc(0, "R_ARM_ABS32", fn, 0)], flags=0x3)
    text = Section(1, ".text", b"\0" * 0x18, flags=0x6)
    rodata = Section(3, ".rodata", b"\1", flags=0x2)
    obj = ObjectFile(Path("x.o"), {1: text, 2: sinit, 3: rodata}, [fn])
    assert special_sections(obj) == {".sinit": ["ov12_022399BC"]}


def test_compiled_data_sections_start_on_the_linkers_boundary() -> None:
    from pathlib import Path

    from rematch.integrate.data_check import layouts
    from rematch.toolchain.objects import ObjectFile, Section

    a = Section(1, ".rodata", b"\1" * 0x11, align=1, flags=0x2)
    b = Section(2, ".rodata", b"\2" * 0x3, align=1, flags=0x2)
    obj = ObjectFile(Path("x.o"), {1: a, 2: b}, [])
    packed = layouts(obj)[".rodata"]
    assert packed.base == {1: 0, 2: 0x11} and packed.size == 0x14
    linked = layouts(obj, min_align=4)[".rodata"]
    assert linked.base == {1: 0, 2: 0x14} and linked.size == 0x18 and linked.align == 4


def test_split_files_at_marker_lines() -> None:
    from rematch.integrate.data_check import split_files

    src = '#include "a.h"\nconst int x = 1;\n/* rematch: next file */\n#include "a.h"\nint y;\n'
    assert split_files(src) == ['#include "a.h"\nconst int x = 1;\n', '#include "a.h"\nint y;\n']
    assert split_files("int z;\n") == ["int z;\n"]


def test_files_lay_out_one_after_another_with_references_between_them() -> None:
    from rematch.integrate.data_check import place_parts

    first = Symbol("gFirst", 0, 2, "OBJECT", "GLOBAL", 1)
    one = ObjectFile(Path("1.o"), {1: sec(1, ".rodata", b"\x05\x00", 4)}, [first])
    extern = Symbol("gFirst", 0, 0, "NOTYPE", "GLOBAL", None)
    table = Symbol("gTable", 0, 4, "OBJECT", "GLOBAL", 1)
    two = ObjectFile(
        Path("2.o"),
        {1: sec(1, ".rodata", bytes(4), 4, [Reloc(0, "R_ARM_ABS32", extern, 2)])},
        [table, extern],
    )
    lays, parts = place_parts([one, two], ["gTable"])
    rodata = lays[".rodata"]
    assert rodata.size == 8  # the first file's 2 bytes end on the link boundary
    assert rodata.symbols == [(0, "gFirst", 2), (4, "gTable", 4)]
    assert rodata.relocs == [(4, "R_ARM_ABS32", "<.rodata+0x2>")]
    assert [p.shift for p in parts] == [{".rodata": 0}, {".rodata": 4}]


def test_hint_gives_the_definition_order_for_tied_objects() -> None:
    from rematch.integrate.data_check import Part, order_hints

    a = Symbol("gA", 0, 4, "OBJECT", "GLOBAL", 1)
    b = Symbol("gB", 0, 4, "OBJECT", "GLOBAL", 2)
    obj = ObjectFile(
        Path("c.o"), {1: sec(1, ".rodata", bytes(4), 4), 2: sec(2, ".rodata", bytes(4), 4)}, [a, b]
    )
    lays = layouts(obj, min_align=4)
    target = {".rodata": {"symbols": [(0, "gB", 0), (4, "gA", 0)]}}
    hints = order_hints([Part(obj, lays, {".rodata": 0}, {})], target)
    assert len(hints) == 1 and hints[0].endswith(": gB, gA")  # two equal objects: as defined


def raw_spec() -> object:
    from rematch.integrate.data_check import DataSpec

    rodata = {
        "size": 12,
        "align": 4,
        "data": "0102030405060708" + "00000000",
        "relocs": [(8, "R_ARM_ABS32", "gOther")],
        "symbols": [(0, "sBlob", 0), (8, "sPtr", 0)],
    }
    data = {".rodata": rodata}
    return DataSpec("asm/x.s", [], {}, {}, {}, {"a": data, "b": data}, [], "", "", 1.0)


def test_raw_markers_expand_to_the_labels_values() -> None:
    from rematch.integrate.data_check import expand_raw

    spec = raw_spec()
    text, errors = expand_raw("u8 a[] = { /* rematch: bytes sBlob */ };", spec)  # type: ignore[arg-type]
    assert errors == []
    assert text == "u8 a[] = { 0x01, 0x02, 0x03, 0x04, 0x05, 0x06, 0x07, 0x08, };"
    text, _ = expand_raw("/* rematch: words sBlob 4 */", spec)  # type: ignore[arg-type]
    assert text == "0x04030201,"


def test_raw_markers_refuse_pointers_and_unknown_labels() -> None:
    from rematch.integrate.data_check import expand_raw

    _, errors = expand_raw("/* rematch: words sPtr */ /* rematch: bytes sNone */", raw_spec())  # type: ignore[arg-type]
    assert "holds a pointer (gOther)" in errors[0]
    assert "not a data label" in errors[1]


def test_static_initializer_against_the_text_section_names_the_function() -> None:
    from rematch.integrate.data_check import special_sections

    text = Symbol(".text", 0, 0, "SECTION", "LOCAL", 1)
    init = Symbol("Mod_StaticInit", 8, 4, "FUNC", "LOCAL", 1)
    thumb = Symbol("$t", 8, 0, "FUNC", "LOCAL", 1)  # a mapping symbol at the same place
    obj = ObjectFile(
        Path("t.o"),
        {
            1: sec(1, ".text", bytes(12), 4),
            2: sec(2, ".sinit", bytes(4), 4, [Reloc(0, "R_ARM_ABS32", text, 9)]),
        },
        [text, thumb, init],
    )
    assert special_sections(obj) == {".sinit": ["Mod_StaticInit"]}


def test_original_globals_stay_required_only_when_other_files_name_them(tmp_path: Path) -> None:
    import subprocess

    from rematch.integrate.data_check import used_elsewhere

    (tmp_path / "a.s").write_text(".global gUsed\n.global gUnused\ngUsed:\ngUnused:\n")
    (tmp_path / "b.c").write_text("extern int gUsed;\nint f(void) { return gUsed; }\n")
    (tmp_path / "m.inc").write_text(".public gUsed\n.public gUnused ; declared, not used\n")
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "add", "."], check=True)
    assert used_elsewhere(tmp_path, ["gUsed", "gUnused"], {"a.s"}) == ["gUsed"]


def test_own_labels_follow_the_live_assembly_not_the_log() -> None:
    from rematch.integrate.data_check import own_label_renames
    from rematch.integrate.headers import apply_renames

    vanilla = (
        ".rodata\n\nov49_0226A83C: ; 0x0226A83C\n\t.byte 1\n"
        "ov49_0226A83D: ; 0x0226A83D\n\t.byte 2\n"
    )
    live = vanilla.replace("ov49_0226A83C", "gOff").replace("ov49_0226A83D", "gOn")
    log = [
        ("ov49_0226A83C", "gOff"),
        ("ov49_0226A83D", "gOn"),
        ("gOff", "gTmp"),  # a swap the session undid, still in its log
        ("gOn", "gOff"),
        ("gTmp", "gOn"),
        ("sub_02000000", "Other_Func"),
    ]
    got = own_label_renames(vanilla, live, log)
    text = apply_renames("ov49_0226A83C ov49_0226A83D sub_02000000", got)
    assert text == "gOff gOn Other_Func"
