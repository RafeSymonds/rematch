"""Object equality modulo renames: the naming pass's fast check (SPEC §16.5).

A rename or a named constant must not change code. Two objects are equal when every allocated
section has the same bytes, size and alignment, the same relocations (offset, type, addend and
symbol, the old symbol names mapped through the session's renames), and the same symbols (name
mapped, section, value, size, type, binding). The FILE symbol and symbols in non-allocated
(debug) sections are ignored.
"""

from __future__ import annotations

import re
from pathlib import Path

from rematch.toolchain.objects import ObjectFile, Symbol, read_object

_LOCAL_SERIAL = re.compile(r"\$\d+$|^@\d+$")  # name$<serial>, or @<serial> for anonymous data


def _name(sym: Symbol, obj: ObjectFile, renames: dict[str, str]) -> str:
    if sym.type == "SECTION" and sym.section is not None:
        return f"<section {obj.sections[sym.section].name}>"
    name = renames.get(sym.name, sym.name)
    # a function-local static is `name$<serial>` and anonymous data `@<serial>`, numbered by
    # the declarations before them: one added to a header renumbers them, code unchanged
    return _LOCAL_SERIAL.sub(lambda m: m.group(0)[0], name) if sym.bind == "LOCAL" else name


def differences(before: Path, after: Path, renames: dict[str, str], limit: int = 12) -> list[str]:
    """What differs between two objects, `before`'s symbol names renamed; empty if equal."""
    a, b = read_object(before), read_object(after)
    out: list[str] = []
    # a compiler may emit one section per function, so sections compare in order, not by name
    sa = [s for _, s in sorted(a.sections.items()) if s.alloc]
    sb = [s for _, s in sorted(b.sections.items()) if s.alloc]
    if [s.name for s in sa] != [s.name for s in sb]:
        out.append(f"sections differ: {[s.name for s in sa]} vs {[s.name for s in sb]}")
    for i, (x, y) in enumerate(zip(sa, sb, strict=False)):
        name = f"{x.name}#{i}"
        if (x.size, x.align) != (y.size, y.align):
            out.append(f"{name}: size/align {x.size}/{x.align} vs {y.size}/{y.align}")
        elif x.data != y.data:
            pairs = enumerate(zip(x.data, y.data, strict=False))
            at = next((i for i, (p, q) in pairs if p != q), min(len(x.data), len(y.data)))
            out.append(f"{name}: bytes differ from offset {at:#x}")
        ra = [(r.offset, r.type, r.addend, _name(r.symbol, a, renames)) for r in x.relocs]
        rb = [(r.offset, r.type, r.addend, _name(r.symbol, b, {})) for r in y.relocs]
        for p, q in zip(ra, rb, strict=False):
            if p != q:
                out.append(
                    f"{name}: relocation at {p[0]:#x} was {p[3]} ({p[1]}), now {q[3]} ({q[1]})"
                )
                break
        if len(ra) != len(rb):
            out.append(f"{name}: {len(ra)} relocations, now {len(rb)}")

    def table(obj: ObjectFile, ren: dict[str, str]) -> list[tuple[object, ...]]:
        rows = []
        for s in obj.symbols:
            if s.type == "FILE" or not s.name:
                continue
            if s.section is not None and not obj.sections[s.section].alloc:
                continue  # debug information: names change it, and it never reaches the ROM
            sec = obj.sections[s.section].name if s.section is not None else None
            rows.append((_name(s, obj, ren), sec, s.value, s.size, s.type, s.bind))
        return sorted(rows, key=repr)

    ta, tb = table(a, renames), table(b, {})
    if ta != tb:
        gone = [r for r in ta if r not in tb][:3]
        new = [r for r in tb if r not in ta][:3]
        out.append(f"symbols differ: was {gone}, now {new}")
    return out[:limit]
