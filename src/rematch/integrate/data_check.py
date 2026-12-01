"""`tu_data` check: a C file that defines a TU's functions and its data (SPEC §10, Phase 4b).

The target is the vanilla assembly object of the TU, which holds the functions in `.text` and
the data in one section per type. The candidate is an mwcc object, which may split a type
over several sections; the linker concatenates them in object order, each aligned, so they
are compared as one concatenation per type.

References into data compare by location (section type and offset), never by name: a label
in the assembly may become a static, an anonymous string literal, or keep its name, and two
same-size objects that trade places must not pass. Everything the vanilla side needs is
computed once with a Session (`prepare_data`) and saved in the control directory, so the
sandbox's `./check` (`check_data`) needs only that directory.
"""

from __future__ import annotations

import json
import re
import subprocess
import tempfile
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from rematch.diff.match import FunctionView, RelocEntry, Resolver, binary_match, function_view
from rematch.diff.objdump_backend import describe_target, disassemble, run_objdump
from rematch.integrate.data_order import UNINITIALIZED, DataObject, definition_order, size_drops
from rematch.integrate.headers import (
    apply_renames,
    committed_headers,
    compile_spec,
    symbol_renames,
)
from rematch.integrate.labels import Labels, label_table, name_at
from rematch.integrate.piece import FunctionStatus, PieceResult, linked_offsets, undefined_symbols
from rematch.session import Session
from rematch.toolchain.compile import CompileResult, compile_candidate
from rematch.toolchain.compile_db import CompileDB
from rematch.toolchain.objects import ObjectFile, Symbol, read_object
from rematch.toolchain.runner import ToolchainRunner
from rematch.worker.task import CompileSpec

DATA_TYPES = (".data", ".rodata", ".bss", ".sdata", ".sbss")
COMPILE_JOBS = 4  # a check's compiles (versions x files) at once
LINK_ALIGN = 4  # where the linker starts each compiled data section (see layouts)
DATA_FILE = "data.json"
FILE_MARK = re.compile(r"^[ \t]*/\*[ \t]*rematch: next file[ \t]*\*/[ \t]*$", re.M)


RAW_MARK = re.compile(
    r"/\*[ \t]*rematch:[ \t]*(?P<unit>bytes|halves|words)[ \t]+(?P<label>[A-Za-z_.$][\w.$]*)"
    r"(?:[ \t]+(?P<size>0x[0-9a-fA-F]+|\d+))?[ \t]*\*/"
)
RAW_UNITS = {"bytes": (1, 16), "halves": (2, 8), "words": (4, 4)}  # width, values per line


def _raw_values(spec: DataSpec, label: str, size: int | None, width: int) -> list[int] | str:
    """The values data.s holds from `label` (to the next label, or `size` bytes), in units of
    `width` bytes, the same in every version; or why not."""
    found: list[int] | None = None
    for data in spec.data.values():
        for kind, raw in data.items():
            lay: dict[str, Any] = dict(raw)
            offs = sorted(int(o) for o, _, _ in lay["symbols"])
            start = next((int(o) for o, n, _ in lay["symbols"] if n == label), None)
            if start is None:
                continue
            if not lay["data"]:
                return f"{label} is in {kind}, which holds no bytes: define it zero-filled"
            end = (
                start + size
                if size is not None
                else next((o for o in offs if o > start), int(lay["size"]))
            )
            if (end - start) % width:
                return (
                    f"{label}: {end - start:#x} bytes is not a whole number of {width}-byte values"
                )
            pointers = [r for r in lay["relocs"] if start <= int(r[0]) < end]
            if pointers:
                off, _, target = pointers[0]
                return (
                    f"{label}+{int(off) - start:#x} holds a pointer ({target}): write ranges"
                    " with pointers yourself"
                )
            blob = bytes.fromhex(str(lay["data"]))[start:end]
            values = [
                int.from_bytes(blob[i : i + width], "little") for i in range(0, len(blob), width)
            ]
            if found is not None and values != found:
                return f"{label} differs between versions: write it with #if"
            found = values
            break
        else:
            return f"{label} is not a data label of data.s"
    return found if found is not None else f"{label} is not a data label of data.s"


def expand_raw(source: str, spec: DataSpec) -> tuple[str, list[str]]:
    """Replace each `/* rematch: bytes|halves|words LABEL [SIZE] */` with data.s's values, so
    large blobs need not be typed out; and the problems found."""
    errors: list[str] = []

    def one(m: re.Match[str]) -> str:
        width, per_line = RAW_UNITS[m.group("unit")]
        size = int(m.group("size"), 0) if m.group("size") else None
        values = _raw_values(spec, m.group("label"), size, width)
        if isinstance(values, str):
            errors.append(values)
            return m.group(0)
        cells = [f"0x{v:0{width * 2}X}," for v in values]
        lines = [" ".join(cells[i : i + per_line]) for i in range(0, len(cells), per_line)]
        return "\n    ".join(lines)

    return RAW_MARK.sub(one, source), errors


def split_files(source: str) -> list[str]:
    """The C files of a data source, in link order: `/* rematch: next file */` lines
    separate them (a TU whose data came from several original files)."""
    return [part.strip("\n") + "\n" for part in FILE_MARK.split(source)]


@dataclass
class Layout:
    """One section type of an object, as the linker lays it out."""

    size: int = 0
    align: int = 1  # of the first section: where the linker starts this object's part
    data: str = ""  # hex, relocation sites zeroed; empty for NOBITS
    relocs: list[tuple[int, str, str]] = field(default_factory=list)  # offset, type, target
    symbols: list[tuple[int, str, int]] = field(default_factory=list)  # offset, name, size
    base: dict[int, int] = field(default_factory=dict)  # section index -> offset (not saved)


def dead_sections(obj: ObjectFile, keep: set[str]) -> dict[int, list[str]]:
    """Data sections the linker drops (dead stripping), with the symbols in each: no code,
    no live data and no symbol in `keep` (names other files use) refers to them. mwcc emits
    some data objects in a section of their own, and an unreferenced one disappears."""
    data = {i for i, sec in obj.sections.items() if sec.alloc and sec.name in DATA_TYPES}
    live = {i for i, sec in obj.sections.items() if sec.alloc and i not in data}
    live |= {s.section for s in obj.symbols if s.name in keep and s.section in data}
    todo = list(live)
    while todo:
        for r in obj.sections[todo.pop()].relocs:
            target = r.symbol.section
            if target in data and target not in live:
                live.add(target)
                todo.append(target)
    dead: dict[int, list[str]] = {}
    for i in sorted(data - live):
        names = [s.name for s in obj.symbols if s.section == i and s.type != "SECTION" and s.name]
        dead[i] = sorted(names)
    return dead


def layouts(obj: ObjectFile, skip: set[int] | None = None, min_align: int = 1) -> dict[str, Layout]:
    """Each data section type's sections laid end to end. `min_align` is the alignment the
    linker gives every section regardless of its own (mwldarm starts each compiled data
    section on a 4-byte boundary even when sh_addralign is 1)."""
    out: dict[str, Layout] = {}
    raw: dict[str, bytearray] = {}
    for sec in sorted(obj.sections.values(), key=lambda s: s.index):
        if sec.name not in DATA_TYPES or not sec.alloc or sec.index in (skip or set()):
            continue
        align = max(sec.align, min_align)
        lay = out.setdefault(sec.name, Layout(align=align))
        lay.align = max(lay.align, align)
        buf = raw.setdefault(sec.name, bytearray())
        start = -(-lay.size // align) * align
        lay.base[sec.index] = start
        size = sec.size if sec.nobits else len(sec.data)
        if not sec.nobits:
            buf.extend(bytes(start - len(buf)))
            buf.extend(sec.data)
        lay.size = start + size
    for name, lay in out.items():
        if min_align > 1 and lay.size % min_align:
            pad = min_align - lay.size % min_align
            lay.size += pad
            if raw[name]:
                raw[name].extend(bytes(pad))
        lay.data = raw[name].hex() if raw[name] else ""
    for sym in obj.symbols:
        index = sym.section
        if index is None or sym.type == "SECTION" or not sym.name:
            continue
        for lay in out.values():
            if index in lay.base:
                lay.symbols.append((lay.base[index] + sym.value, sym.name, sym.size))
    for lay in out.values():
        lay.symbols.sort()
    return out


def locator(lays: dict[str, Layout], labels: Labels | None = None) -> Resolver:
    """Name a target by location when it lies in a data section; else by a `.text` label."""
    where = {idx: (name, base) for name, lay in lays.items() for idx, base in lay.base.items()}

    def resolve(sym: Symbol, addend: int) -> str | None:
        if sym.section in where:
            kind, base = where[sym.section]
            return f"<{kind}+{base + sym.value + addend:#x}>"
        if labels is not None and sym.section is not None and sym.type == "SECTION":
            return name_at(labels, sym.name, sym.value + addend)
        return None

    return resolve


def data_relocs(obj: ObjectFile, lays: dict[str, Layout], resolve: Resolver) -> None:
    """Fill each layout's relocations (resolved targets) and zero their sites in `data`."""
    for lay in lays.values():
        buf = bytearray.fromhex(lay.data) if lay.data else bytearray()
        for idx, base in lay.base.items():
            for r in obj.sections[idx].relocs:
                off = base + r.offset
                target = resolve(r.symbol, r.addend) or describe_target(
                    obj, r.symbol, r.addend, None
                )
                lay.relocs.append((off, r.type, target))
                buf[off : off + r.width] = bytes(r.width)
        lay.relocs.sort()
        lay.data = buf.hex() if buf else ""


def _view_json(v: FunctionView) -> dict[str, object]:
    return {
        "name": v.name,
        "size": v.size,
        "code": v.code.hex(),
        "relocs": [asdict(e) for e in v.relocs],
    }


def _view(d: dict[str, object]) -> FunctionView:
    relocs = tuple(RelocEntry(**e) for e in d["relocs"])  # type: ignore[attr-defined]
    return FunctionView(str(d["name"]), int(d["size"]), bytes.fromhex(str(d["code"])), relocs)  # type: ignore[call-overload]


@dataclass
class DataSpec:
    tu: str
    functions: list[str]
    compile: dict[str, dict[str, object]]  # version -> CompileSpec fields
    offsets: dict[str, dict[str, int]]  # version -> function -> offset from the first
    views: dict[str, dict[str, dict[str, object]]]  # version -> function -> resolved view
    data: dict[str, dict[str, dict[str, object]]]  # version -> section type -> Layout fields
    exports: list[str]  # labels other files use: must stay global, same name and place
    toolchain_exec: str
    objdump: str
    timeout: float
    max_checks: int = 40
    # version -> special allocated section (.sinit, .ctors, ...) -> the symbols its words name
    special: dict[str, dict[str, list[str]]] = field(default_factory=dict)

    def save(self, control: Path) -> None:
        control.mkdir(parents=True, exist_ok=True)
        (control / DATA_FILE).write_text(json.dumps(asdict(self)), encoding="utf-8")

    @classmethod
    def load(cls, control: Path) -> DataSpec:
        return cls(**json.loads((control / DATA_FILE).read_text(encoding="utf-8")))


def export_problems(
    exports: list[str],
    target_data: dict[str, Any],
    placed: dict[str, tuple[str, int]],
    bind: dict[str, str],
) -> list[str]:
    """Labels global in the original must be global at the same place. Other data may be
    global too (another of the TU's data files refers to it, or a static nothing refers to
    would be dropped): a clash with another file's name fails the build."""
    out: list[str] = []
    for label in exports:
        want = next(
            ((k, int(o)) for k, d in target_data.items() for o, n, _ in d["symbols"] if n == label),
            None,
        )
        if placed.get(label) != want or bind.get(label) != "GLOBAL":
            out.append(
                f"{label} is used by other files: define it global at"
                f" {want[0] if want else '?'}+{want[1] if want else 0:#x}"
            )
    return out


def data_label_order(text: str) -> list[str]:
    """The labels an assembly TU defines in its data sections, in file order."""
    from rematch.integrate.pret_asm import _LABEL_DEF, parse_tu

    return [
        m.group(1)
        for seg in parse_tu(text).segments
        if not seg.is_text
        for line in seg.lines
        if (m := _LABEL_DEF.match(line))
    ]


def own_label_renames(
    vanilla: str, live: str, renames: list[tuple[str, str]]
) -> list[tuple[str, str]]:
    """`renames` with the TU's own data labels named by position: its live assembly defines
    the same labels in the same order. The naming log can't be trusted for them, since a
    session's log also lists renames it undid (a swap through a temporary name, say)."""
    old, new = data_label_order(vanilla), data_label_order(live)
    if len(old) != len(new):
        return renames
    mine = {*old, *new}
    tmp = [f"rematch_label_{i}" for i in range(len(old))]
    return [
        *((o, t) for o, t, n in zip(old, tmp, new, strict=True) if o != n),
        *((t, n) for o, t, n in zip(old, tmp, new, strict=True) if o != n),
        *((o, n) for o, n in renames if o not in mine and n not in mine),
    ]


def rename_spec(spec: DataSpec, renames: list[tuple[str, str]]) -> None:
    """Name the vanilla side as the live sources do after the naming pass's renames."""
    if not renames:
        return
    for part in ("functions", "exports", "offsets", "views", "data", "special"):
        text = apply_renames(json.dumps(getattr(spec, part)), renames)
        setattr(spec, part, json.loads(text))


def used_elsewhere(live: Path, names: list[str], own: set[str]) -> list[str]:
    """The names some tracked file outside `own` uses: other TUs refer to data by name. An
    assembler `.public`/`.extern`/`.global` line only declares a name (pret include files
    declare every symbol of a module), so it is no use."""
    if not names:
        return []
    with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False) as f:
        f.write("\n".join(names) + "\n")
    try:
        out = subprocess.run(
            ["git", "-C", str(live), "grep", "-w", "-F", "-f", f.name, "--", "."],
            capture_output=True,
            text=True,
        ).stdout
    finally:
        Path(f.name).unlink()
    wanted, found = set(names), set()
    for line in out.splitlines():
        path, _, text = line.partition(":")
        if path in own or _ASM_DECLARATION.match(text):
            continue
        found |= wanted.intersection(_WORD.findall(text))
    return [n for n in names if n in found]


_ASM_DECLARATION = re.compile(r"^\s*\.(?:public|extern|global)\s+[\w.$]+\s*(?:[;@].*)?$")
_WORD = re.compile(r"[A-Za-z_.$][\w.$]*")


def prepare_data(
    s: Session,
    tu: str,
    functions: list[str],
    control: Path,
    required: list[str] | None = None,
    own: list[str] | None = None,
) -> DataSpec:
    """Compute the vanilla side for every version and save it in `control`, under the live
    branch's symbol names. `required`: more labels (live names) that must be global, because
    code outside the C file refers to them. `own`: the TU's files; with it, a label global in
    the original stays required only if a file outside them names it."""
    from rematch.worker.sandbox import _vanilla_lines  # avoid an import cycle

    build = s.definition.require(s.definition.build_info, "build")
    tu_text = (s.worktree / tu).read_text(encoding="utf-8", errors="replace")
    spec = DataSpec(
        tu,
        functions,
        {},
        {},
        {},
        {},
        [],
        s.settings.toolchain_exec,
        s.settings.objdump,
        s.settings.piece_compile_timeout_sec,
        s.settings.max_checks,
    )
    headers = committed_headers(s)  # the functions' landed prototype overrides
    for version in s.target.versions():
        db = CompileDB.load(
            s.definition.build_dir(s.worktree, version) / build.compile_commands, s.worktree
        )
        entry = db.entry(tu)
        spec.compile[version] = compile_spec(s, db.c_template_for(tu), headers)
        vobj = read_object(entry.object_path)
        labels = label_table(s, entry)
        lays = layouts(vobj)
        resolve = locator(lays, labels)
        data_relocs(vobj, lays, resolve)
        spec.data[version] = {
            k: {kk: vv for kk, vv in asdict(v).items() if kk != "base"} for k, v in lays.items()
        }
        spec.special[version] = special_sections(vobj)
        for kind, lay_d in spec.data[version].items():
            lay_d["symbols"] = [(o, n, 0) for o, n in labels.get(kind, [])]
        spec.views[version] = {}
        spec.offsets[version] = {}
        first: int | None = None
        for name in functions:
            asm = _function_asm(tu_text, name)
            _, lines = _vanilla_lines(s, entry.object_path, name, asm, entry)
            view = function_view(vobj, name, lines, name, resolve)
            spec.views[version][name] = _view_json(view)
            sym = vobj.function(name)
            assert sym is not None
            first = sym.value if first is None else first
            spec.offsets[version][name] = sym.value - first
        data_labels = [n for kind in DATA_TYPES for _, n in labels.get(kind, [])]
        # global in the original object: its own .global lines and the .public lines of the
        # include files it pulls in (a .public of a label the file defines exports it)
        vbind = {sym.name: sym.bind for sym in vobj.symbols}
        spec.exports = list(dict.fromkeys(n for n in data_labels if vbind.get(n) == "GLOBAL"))
    live = s.settings.live_worktree
    if live is not None:
        renames = symbol_renames(live)
        if (live / tu).is_file():
            renames = own_label_renames(tu_text, (live / tu).read_text(encoding="utf-8"), renames)
        rename_spec(spec, renames)
        if own is not None:
            spec.exports = used_elsewhere(live, spec.exports, set(own))
    spec.exports = list(dict.fromkeys([*spec.exports, *(required or [])]))
    spec.save(control)
    return spec


def special_sections(obj: ObjectFile) -> dict[str, list[str]]:
    """Allocated sections other than code and data (static initializers and the like), with
    the symbols their relocations name."""
    out: dict[str, list[str]] = {}
    for sec in obj.sections.values():
        if sec.alloc and not sec.name.startswith(".text") and sec.name not in DATA_TYPES:
            out.setdefault(sec.name, []).extend(
                _target_name(obj, r.symbol, r.addend) for r in sec.relocs
            )
    return out


def _target_name(obj: ObjectFile, sym: Symbol, addend: int) -> str:
    """A relocation target by name: one against a section (an assembler's reference to a
    local function) names the symbol at that offset, so it compares with C's reference."""
    if sym.type != "SECTION" or sym.section is None:
        return sym.name
    for other in obj.symbols:
        if (
            other.section == sym.section
            and other.name
            and not other.is_mapping  # $t/$a/$d mark code and data, not a target
            and other.type in ("FUNC", "OBJECT")
            and other.value in (addend, addend & ~1)  # a Thumb address has bit 0 set
        ):
            return other.name
    return sym.name


SINIT_HINT = (
    "the original registers {names} as static initializers in {section}; define the table in"
    ' C: `#pragma define_section SINIT ".sinit" abs32 RWX`, `#pragma section SINIT begin`,'
    " `static void *sinit_table[] = {{ {first} }};`, `#pragma section SINIT end` (as the SDK's"
    " nitro/sinit.h does), so the linker keeps the function and the table entry"
)


def _function_asm(tu_text: str, name: str) -> str:
    from rematch.integrate.pret_asm import parse_tu

    return {f.name: f.text for f in parse_tu(tu_text).functions}.get(name, "")


def _compare_layout(kind: str, t: dict[str, object], c: Layout | None) -> list[str]:
    tsize, talign = int(t["size"]), int(t["align"])  # type: ignore[call-overload]
    if c is None:
        return [f"{kind}: missing (target has {tsize:#x} bytes)"] if tsize else []
    out: list[str] = []
    if c.size != tsize:
        out.append(f"{kind}: size {c.size:#x}, target {tsize:#x}")
    if c.align != talign:
        out.append(f"{kind}: starts with alignment {c.align}, target {talign}")
    tdata = bytes.fromhex(str(t["data"]))
    cdata = bytes.fromhex(c.data)
    if tdata != cdata:
        first = next(
            (i for i, (a, b) in enumerate(zip(tdata, cdata, strict=False)) if a != b),
            min(len(tdata), len(cdata)),
        )
        out.append(f"{kind}: bytes differ from offset {first:#x}")
    trel = {tuple(r) for r in t["relocs"]}  # type: ignore[attr-defined]
    crel = {tuple(r) for r in c.relocs}
    if trel != crel:
        out.append(
            f"{kind}: relocations differ (missing {sorted(trel - crel)[:3]},"
            f" extra {sorted(crel - trel)[:3]})"
        )
    if out:
        out.append(f"{kind} layout (target labels | candidate symbols):")
        trows = [(int(o), str(n)) for o, n, _ in t["symbols"]]  # type: ignore[attr-defined]
        crows = [(o, f"{n} ({sz})") for o, n, sz in c.symbols]
        for off in sorted({o for o, _ in trows} | {o for o, _ in crows})[:40]:
            tn = ", ".join(n for o, n in trows if o == off) or "-"
            cn = ", ".join(n for o, n in crows if o == off) or "-"
            out.append(f"    +{off:#06x}  {tn:28} | {cn}")
    return out


@dataclass
class Part:
    """One compiled C file of a data source, placed after the files before it."""

    obj: ObjectFile
    lays: dict[str, Layout]
    shift: dict[str, int]  # section type -> where this file's part starts in the whole
    dead: dict[int, list[str]]


def place_parts(objs: list[ObjectFile], exports: list[str]) -> tuple[dict[str, Layout], list[Part]]:
    """The data of several compiled files as the linker lays them out, one after the other
    (each file's sections start on the link boundary), with references resolved by location,
    also between the files."""
    parts: list[Part] = []
    total: dict[str, int] = {}
    for i, obj in enumerate(objs):
        others = set().union(*(undefined_symbols(o) for j, o in enumerate(objs) if j != i))
        dead = dead_sections(obj, set(exports) | others)
        lays = layouts(obj, set(dead), min_align=LINK_ALIGN)
        shift = {k: total.get(k, 0) for k in lays}
        for k, lay in lays.items():
            total[k] = shift[k] + lay.size
        parts.append(Part(obj, lays, shift, dead))
    at: dict[str, tuple[str, int]] = {}  # global data symbol -> where it ends up
    for part in parts:
        for k, lay in part.lays.items():
            for sym in part.obj.symbols:
                if sym.bind == "GLOBAL" and sym.name and sym.section in lay.base:
                    at[sym.name] = (k, part.shift[k] + lay.base[sym.section] + sym.value)
    merged: dict[str, Layout] = {}
    for part in parts:
        where = {
            idx: (k, part.shift[k] + base)
            for k, lay in part.lays.items()
            for idx, base in lay.base.items()
        }

        def resolve(
            sym: Symbol,
            addend: int,
            where: dict[int, tuple[str, int]] = where,
        ) -> str | None:
            if sym.section in where:
                kind, base = where[sym.section]
                return f"<{kind}+{base + sym.value + addend:#x}>"
            if sym.section is None and sym.name in at:
                kind, off = at[sym.name]
                return f"<{kind}+{off + addend:#x}>"
            return None

        data_relocs(part.obj, part.lays, resolve)
        for k, lay in part.lays.items():
            out = merged.setdefault(k, Layout(align=lay.align))
            start = part.shift[k]
            out.size = start + lay.size
            out.data += lay.data
            out.relocs += [(o + start, ty, tgt) for o, ty, tgt in lay.relocs]
            out.symbols += [(o + start, n, sz) for o, n, sz in lay.symbols]
    return merged, parts


def _objects(part: Part) -> list[DataObject] | None:
    """The file's data objects (None when one has no name the order can be given by)."""
    data = {idx: k for k, lay in part.lays.items() for idx in lay.base}
    syms = [
        (s, s.section)
        for s in part.obj.symbols
        if s.section is not None and s.section in data and s.type == "OBJECT"
    ]
    if any(not s.name or s.name.startswith("@") for s, _ in syms):
        return None
    count: dict[int, int] = {}
    for _, idx in syms:
        count[idx] = count.get(idx, 0) + 1
    return [DataObject(s.name, data[idx], s.size, count[idx] > 1) for s, idx in syms]


def order_hints(parts: list[Part], target: dict[str, Any]) -> list[str]:
    """How to define each file's objects so they land in the target's order, or where the
    sizes say a new file starts. mwcc sorts a file's data by size (see data_order)."""
    out: list[str] = []
    many = len(parts) > 1
    for i, part in enumerate(parts):
        name = f"file {i + 1}: " if many else ""
        objs = _objects(part)
        if objs is None:
            out.append(f"{name}no order hint: name every object (no string literals in tables)")
            continue
        labels = {
            k: [(int(o), str(n)) for o, n, _ in d.get("symbols", [])] for k, d in target.items()
        }
        mine = {o.name for o in objs}
        want = {k: [n for _, n in labels.get(k, []) if n in mine] for k in part.lays}
        unknown = sorted(mine - {n for v in want.values() for n in v})
        if unknown:
            out.append(f"{name}no order hint: {', '.join(unknown[:6])} named after no target label")
            continue
        for o in objs:
            off = next((a for a, n in labels.get(o.kind, []) if n == o.name), 0)
            if not o.pooled and off % LINK_ALIGN:
                out.append(
                    f"{name}{o.name} starts at +{off:#x}, not a multiple of {LINK_ALIGN}: an"
                    " object in a section of its own cannot start there. It is part of the"
                    " object before it, or it shares its kind's section, which takes the"
                    " objects (but not one-dimensional byte arrays; a 2-D byte array or an array"
                    " of a struct of bytes is fine) that something in the file refers to: other"
                    " data, or an unused `static const void *const` table listing them"
                )
        have = {
            k: [n for _, n, _ in sorted(lay.symbols) if n in mine] for k, lay in part.lays.items()
        }
        if have == want:
            continue
        order = definition_order(objs, want)
        if order is not None:
            out.append(
                f"{name}mwcc sorts a file's data by size and breaks ties by definition order;"
                f" define the objects in this order to get the target's: {', '.join(order)}"
            )
            continue
        drops = size_drops(objs, want)
        sizes = {o.name: o.size for o in objs}
        if drops:
            out.append(
                f"{name}mwcc sorts a file's data by size (the objects in the shared section"
                " among themselves), so one file cannot hold "
                + "; ".join(
                    f"{b} ({sizes[b]:#x} bytes) after {a} ({sizes[a]:#x})" for a, b in drops[:5]
                )
                + ". The original was several files: put `/* rematch: next file */` on a line"
                " of its own before each such object's definition, and give each file the"
                " #include lines of the first"
            )
    return out


def check_data(spec: DataSpec, source: str, work: Path) -> PieceResult:
    runner = ToolchainRunner.from_spec(spec.toolchain_exec)
    result = PieceResult(True)
    worst: dict[str, FunctionStatus] = {}
    source, raw_errors = expand_raw(source, spec)
    if raw_errors:
        return PieceResult(False, raw_errors)
    files = split_files(source)
    if len(files) > 1 and spec.functions:
        return PieceResult(
            False, ["`/* rematch: next file */` splits only data: candidate.c holds functions"]
        )
    hinted = False

    def build(version: str, i: int) -> CompileResult:
        src = work / (f"data.{version}.c" if i == 0 else f"data.{version}.{i + 1}.c")
        src.parent.mkdir(parents=True, exist_ok=True)
        src.write_text(files[i], encoding="utf-8")
        cs = CompileSpec.model_validate(spec.compile[version])
        return compile_candidate(cs.entry(), runner, src, src.with_suffix(".o"), spec.timeout)

    jobs = [(v, i) for v in spec.compile for i in range(len(files))]
    with ThreadPoolExecutor(max_workers=min(COMPILE_JOBS, len(jobs) or 1)) as pool:
        built = dict(zip(jobs, pool.map(lambda j: build(*j), jobs), strict=True))
    for version in spec.compile:
        objs: list[ObjectFile] = []
        for i in range(len(files)):
            compiled = built[(version, i)]
            where = f"{version} file {i + 1}" if len(files) > 1 else version
            if not compiled.ok:
                return PieceResult(False, [f"{where}: {e}" for e in compiled.errors[:12]])
            objs.append(read_object(compiled.object_path))
        defined = {
            s.name for o in objs for s in o.symbols if s.section is not None and s.bind == "GLOBAL"
        }
        for obj in objs:
            result.undefined |= undefined_symbols(obj)
        result.undefined -= defined
        emitted = [f.name for o in objs for f in o.functions()]
        if emitted != spec.functions:
            result.errors.append(f"{version}: emits {emitted}, expected {spec.functions}")
        if common := [s.name for o in objs for s in o.symbols if s.common]:
            result.errors.append(f"{version}: COMMON symbols {common}; define them (= {{0}})")
        have_special: dict[str, list[str]] = {}
        for obj in objs:
            for section, names in special_sections(obj).items():
                have_special.setdefault(section, []).extend(names)
        want_special = spec.special.get(version, {})
        if extra := sorted(set(have_special) - set(want_special)):
            result.errors.append(f"{version}: unexpected sections {extra}")
        for section, names in sorted(want_special.items()):
            if sorted(have_special.get(section, [])) != sorted(names):
                hint = SINIT_HINT.format(
                    names=", ".join(names), section=section, first=names[0] if names else ""
                )
                result.errors.append(f"{version}: {section} differs: {hint}")
        lays, parts = place_parts(objs, spec.exports)
        for part in parts:
            for names in part.dead.values():
                result.errors.append(
                    f"{version}: nothing refers to {', '.join(names) or 'a data section'}, which"
                    " mwcc put in a section of its own, so the linker drops it and later data"
                    " moves. If target.s uses its value as a constant, the original code read it"
                    " at a constant index (mwcc folds that load): do the same where the value"
                    " appears, so it is referenced and placed with the other data."
                )
        target_data = spec.data[version]
        layout_errors: list[str] = []
        for kind in sorted(set(target_data) | set(lays)):
            t = target_data.get(
                kind, {"size": 0, "align": 1, "data": "", "relocs": [], "symbols": []}
            )
            if (
                kind == UNINITIALIZED
                and kind not in lays
                and not any(s[1] in spec.exports for s in t["symbols"])  # type: ignore[attr-defined]
            ):
                continue  # zeroed space no other file names: the build checks what follows it
            layout_errors += [
                f"{version}: {line}" for line in _compare_layout(kind, t, lays.get(kind))
            ]
        result.errors += layout_errors
        if layout_errors and not spec.functions and not hinted:
            hinted = True
            result.errors += [f"hint: {h}" for h in order_hints(parts, target_data)]
        placed = {n: (k, o) for k, lay in lays.items() for o, n, _ in lay.symbols}
        bind = {s.name: s.bind for o in objs for s in o.symbols}
        result.errors += [
            f"{version}: {e}" for e in export_problems(spec.exports, target_data, placed, bind)
        ]
        if not spec.functions:
            continue
        obj = objs[0]
        resolve = locator(parts[0].lays)
        clines = disassemble(run_objdump(spec.objdump, obj.path), obj)
        offsets = linked_offsets(obj)
        for name in spec.functions:
            if name not in clines or obj.function(name) is None:
                worst[name] = FunctionStatus(name, False, 0.0, [f"{version}: not emitted"])
                continue
            tview = _view(spec.views[version][name])
            cview = function_view(obj, name, clines[name], name, resolve)
            m = binary_match(tview, cview)
            st = FunctionStatus(name, m.match, 100.0 if m.match else 0.0)
            if not m.match:
                st.detail = [f"{version}: {r}" for r in m.reasons]
            if offsets.get(name) != spec.offsets[version][name]:
                st.match = False
                st.detail.insert(
                    0,
                    f"{version}: at +{offsets.get(name, -1):#x}, original"
                    f" +{spec.offsets[version][name]:#x}",
                )
            prev = worst.get(name)
            if prev is None or (prev.match and not st.match):
                worst[name] = st
    result.functions = [worst[n] for n in spec.functions if n in worst]
    result.ok = not result.errors and all(f.match for f in result.functions)
    return result
