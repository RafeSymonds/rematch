"""Which includers of a changed header can compile differently.

A typing session's ./check compiles every C file that includes a changed header. For a widely
included header that is hundreds of compiles per check, while a change to one struct or
prototype can only affect the files that use it. This module narrows the includers to those
that mention a name the change defines (a struct, typedef, function, macro, enumerator or
extern), or a name defined in any header by a declaration that mentions one of those. That is
followed a few levels, through struct members, typedefs, macros and externs but not through
prototypes, whose callers do not change with the types they point to. A change it cannot
attribute to names (an `#include`, `#if`, or a declaration it does not parse) keeps every
includer. The full build when a session lands is the final word on identical output; this only
decides what ./check compiles.
"""

from __future__ import annotations

import re
import subprocess
from collections.abc import Iterable
from pathlib import Path

ROUNDS = 4  # levels of declarations that mention a changed name

_COMMENT = re.compile(r"/\*.*?\*/|//[^\n]*", re.S)
_PROTOTYPE = re.compile(r"\)\s*;\s*$")
_KEYWORDS = frozenset(
    [
        "auto",
        "break",
        "case",
        "char",
        "const",
        "continue",
        "default",
        "do",
        "double",
        "else",
        "enum",
        "extern",
        "float",
        "for",
        "goto",
        "if",
        "inline",
        "int",
        "long",
        "register",
        "restrict",
        "return",
        "short",
        "signed",
        "sizeof",
        "static",
        "struct",
        "switch",
        "typedef",
        "union",
        "unsigned",
        "void",
        "volatile",
        "while",
        "define",
    ]
)


def chunks(text: str) -> list[str]:
    """Top-level declarations of a header: each preprocessor line (with continuations), and
    each run of text that ends with `;` or `}` outside braces (a struct body ends at its `;`)."""
    text = _COMMENT.sub(" ", text)
    out: list[str] = []
    lines = text.split("\n")
    buf: list[str] = []
    depth = 0
    i = 0
    while i < len(lines):
        line = lines[i]
        if depth == 0 and not "".join(buf).strip() and line.lstrip().startswith("#"):
            directive = [line]
            while directive[-1].rstrip().endswith("\\") and i + 1 < len(lines):
                i += 1
                directive.append(lines[i])
            out.append(" ".join(d.rstrip("\\").strip() for d in directive))
            i += 1
            continue
        start = 0
        for j, ch in enumerate(line):
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth = max(depth - 1, 0)
            elif ch == ";" and depth == 0:
                buf.append(line[start : j + 1])
                out.append(" ".join(buf).strip())
                buf, start = [], j + 1
        buf.append(line[start:])
        i += 1
    rest = " ".join(buf).strip()
    if rest:
        out.append(rest)
    return [" ".join(c.split()) for c in out if c.strip()]


def defined_names(chunk: str) -> set[str] | None:
    """Names a declaration defines, or None when it cannot say (then every includer counts)."""
    if chunk.startswith("#"):
        m = re.match(r"#\s*define\s+(\w+)", chunk)
        return {m[1]} if m else None
    names: set[str] = set()
    for m in re.finditer(r"\b(?:struct|union|enum)\s+(\w+)\s*\{", chunk):
        names.add(m[1])
    for body in re.findall(r"\benum\b[^{]*\{([^}]*)\}", chunk):
        names |= {e.split("=")[0].strip() for e in body.split(",") if e.strip()}
    head = re.sub(r"\{[^{}]*\}", "", chunk)  # bodies out, outermost last
    while "{" in head:
        head = re.sub(r"\{[^{}]*\}", "", head)
    if head.startswith("typedef"):
        pointer = re.search(r"\(\s*\*\s*(\w+)\s*\)", head)
        last = re.findall(r"(\w+)\s*(?:\[[^\]]*\]\s*)*;\s*$", head)
        names |= {pointer[1]} if pointer else set(last)
    else:
        func = re.search(r"(\w+)\s*\([^()]*(?:\([^()]*\)[^()]*)*\)\s*;\s*$", head)
        if func:
            names.add(func[1])
        else:
            var = re.findall(r"(\w+)\s*(?:\[[^\]]*\]\s*)*(?:=[^;]*)?;\s*$", head)
            names |= set(var)
    names = {n for n in names if n and n not in _KEYWORDS and not n.isdigit()}
    return names or None


def changed_names(old: str, new: str) -> set[str] | None:
    """Names defined by the declarations that differ between two versions of a header, or None
    when a differing declaration names nothing this module can follow."""
    before, after = set(chunks(old)), set(chunks(new))
    names: set[str] = set()
    for chunk in before ^ after:
        got = defined_names(chunk)
        if got is None:
            return None
        names |= got
    return names


def _mentions(names: Iterable[str]) -> re.Pattern[str]:
    alternation = "|".join(sorted({re.escape(n) for n in names}, key=len, reverse=True))
    return re.compile(rf"\b(?:{alternation})\b")


def affected(worktree: Path, base: str, headers: list[str], includers: set[str]) -> set[str] | None:
    """The includers that mention a changed name (see the module text), or None when every
    includer must be compiled."""

    def git(*args: str) -> str:
        return subprocess.run(
            ["git", "-C", str(worktree), *args], capture_output=True, text=True, timeout=120
        ).stdout

    names: set[str] = set()
    for header in headers:
        old = git("show", f"{base}:{header}")
        new = (worktree / header).read_text(errors="replace")
        got = changed_names(old, new)
        if got is None:
            return None
        names |= got
    if not names:
        return set()
    decls: list[tuple[str, set[str]]] = []
    for rel in git("ls-files", "*.h").split():
        try:
            text = (worktree / rel).read_text(errors="replace")
        except OSError:
            continue
        for chunk in chunks(text):
            if _PROTOTYPE.search(chunk) and not chunk.startswith("typedef"):
                continue  # a prototype that mentions a changed type does not change its callers
            got = defined_names(chunk)
            if got:
                decls.append((chunk, got))
    for _ in range(ROUNDS):
        pattern = _mentions(names)
        grown = set(names)
        for chunk, got in decls:
            if not got <= grown and pattern.search(chunk):
                grown |= got
        if grown == names:
            break
        names = grown
    pattern = _mentions(names)
    return {
        rel
        for rel in includers
        if pattern.search(_COMMENT.sub(" ", (worktree / rel).read_text(errors="replace")))
    }
