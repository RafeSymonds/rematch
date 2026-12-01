"""Move a TU's data to C while some of its functions stay assembly (SPEC §10, Phase 4b).

The assembly piece that holds the data keeps only its functions, and the data goes into a C
file of its own, `src/<stem>_data.c`, listed last among the TU's pieces. The linker places
every object's `.text` first and then each data section type in object order, and no other
piece of the TU holds data, so the data keeps its address. A separate file leaves every
function's compile as it was. Labels any other piece of the TU refers to must stay global.
"""

from __future__ import annotations

import re
from pathlib import Path, PurePosixPath

from rematch.integrate.pret_asm import ParsedTU, defined_labels, parse_tu, used_tokens

_DECL = re.compile(r"^\s*\.(?P<kind>global|globl|public|extern)\s+(?P<name>[A-Za-z_.$][\w.$]*)")
_C_NOT_CODE = re.compile(r'"(?:\\.|[^"\\\n])*"|/\*.*?\*/|//[^\n]*', re.S)  # strings, comments
_C_EXTERN = re.compile(r"^\s*extern\b[^;{}()=]*;", re.M)  # an unused one makes no reference
_C_IDENT = re.compile(r"\b[A-Za-z_]\w*")


def data_file_path(tu: str) -> str:
    return f"src/{PurePosixPath(tu).stem}_data.c"


def data_file_paths(tu: str, count: int) -> list[str]:
    """The C files of a TU's data, in link order: its data came from `count` original files."""
    first = data_file_path(tu)
    return [first, *(f"{first[:-2]}_{i}.c" for i in range(2, count + 1))]


def data_labels(parsed: ParsedTU) -> set[str]:
    return set().union(*(defined_labels(seg.lines) for seg in parsed.segments if not seg.is_text))


def _function_lines(parsed: ParsedTU) -> list[str]:
    return [line for f in parsed.functions for line in f.text.splitlines() if not _DECL.match(line)]


def c_references(text: str) -> set[str]:
    """Identifiers C code names, outside strings, comments and `extern` objects."""
    code = _C_NOT_CODE.sub(" ", text)
    return set(_C_IDENT.findall(_C_EXTERN.sub("", code)))


def required_exports(live: Path, asm_piece: str, pieces: list[str]) -> list[str]:
    """Data labels of `asm_piece` that the TU's code refers to, from it or any other piece:
    once the data is a C object of its own, these must be global."""
    own = parse_tu((live / asm_piece).read_text(encoding="utf-8", errors="replace"))
    labels = data_labels(own)
    used = used_tokens(_function_lines(own))
    for piece in pieces:
        if piece == asm_piece:
            continue
        text = (live / piece).read_text(encoding="utf-8", errors="replace")
        if piece.endswith(".s"):
            used |= used_tokens(_function_lines(parse_tu(text)))
        else:
            used |= c_references(text)
    return sorted(labels & used)


def strip_data(asm_text: str, data_refs: set[str]) -> str | None:
    """The assembly piece without its data sections; None when it holds no function.
    `data_refs` are the symbols the C data file refers to: those defined here become
    `.global`, and the data labels the functions use become `.public`."""
    parsed = parse_tu(asm_text)
    if not parsed.functions:
        return None
    labels = data_labels(parsed)
    header: list[str] = []
    declared: set[tuple[str, str]] = set()
    for line in parsed.header:
        m = _DECL.match(line)
        if m:
            kind = "global" if m.group("kind") in ("global", "globl") else "public"
            if kind == "global" and m.group("name") in labels:
                continue  # defined in C now
            declared.add((kind, m.group("name")))
        header.append(line)
    body = _function_lines(parsed)
    imports = sorted(used_tokens(body) & labels)
    exports = sorted(defined_labels(body) & data_refs)
    decls = [f"\t.public {n}" for n in imports if ("public", n) not in declared]
    decls += [f"\t.global {n}" for n in exports if ("global", n) not in declared]
    out = [*header]
    if decls:
        out += ["", "\t; rematch: symbols shared with the TU's data in C", *decls]
    for seg in parsed.segments:
        if seg.is_text and seg.functions:
            out += ["", seg.directive, ""]
            for f in seg.functions:
                out += [*f.text.splitlines(), ""]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(out)).rstrip("\n") + "\n"
