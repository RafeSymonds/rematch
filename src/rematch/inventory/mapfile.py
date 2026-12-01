"""Linker map parsers (target.toml `[build] map_format`)."""

from __future__ import annotations

import re
from dataclasses import dataclass

# "  02000CA4 000001C8 .text   GameMain\t(src_game.c.o)"
_XMAP_LINE = re.compile(
    r"^\s+(?P<addr>[0-9A-Fa-f]{8}) (?P<size>[0-9A-Fa-f]{8}) (?P<section>\.\S+)\s+"
    r"(?P<name>\S+)\t\((?P<object>[^)]+)\)\s*$"
)


@dataclass(frozen=True)
class MapSymbol:
    name: str
    address: int
    size: int
    section: str
    object: str  # object file name as the linker reports it (library members: "lib.a member")


def parse_mwld_xmap(text: str) -> list[MapSymbol]:
    """Metrowerks linker xMAP symbol lines. Mapping symbols ($t, $a, $d, $b) are skipped."""
    out: list[MapSymbol] = []
    for line in text.splitlines():
        m = _XMAP_LINE.match(line)
        if m is None or m.group("name").startswith("$"):
            continue
        out.append(
            MapSymbol(
                name=m.group("name"),
                address=int(m.group("addr"), 16),
                size=int(m.group("size"), 16),
                section=m.group("section"),
                object=m.group("object"),
            )
        )
    return out


def mwld_sections(text: str) -> dict[str, list[MapSymbol]]:
    """Section name (without the dot) -> its symbol lines in address order, from an xMAP's
    memory map (`# .NAME` headers, then symbol lines naming their object)."""
    out: dict[str, list[MapSymbol]] = {}
    current: list[MapSymbol] | None = None
    for line in text.splitlines():
        if line.startswith("# ."):
            current = out.setdefault(line[3:].strip(), [])
            continue
        if current is not None:
            m = _XMAP_LINE.match(line)
            if m is not None:
                current.append(
                    MapSymbol(
                        m.group("name"),
                        int(m.group("addr"), 16),
                        int(m.group("size"), 16),
                        m.group("section"),
                        m.group("object"),
                    )
                )
    return out


def mwld_section_objects(text: str) -> dict[str, set[str]]:
    """Section name (without the dot) -> the object files placed in it."""
    return {name: {s.object for s in syms} for name, syms in mwld_sections(text).items()}


PARSERS = {"mwld-xmap": parse_mwld_xmap}
SECTION_PARSERS = {"mwld-xmap": mwld_sections}
