"""Exact renames for the naming pass (SPEC §16.5).

A naming agent never edits identifiers by hand: it calls `./rename`, which changes every
reference or none.

- `symbol OLD NEW`: a file-scope name (function, global, type, enum constant, macro). These are
  unique in the repo unless `static`, so every identifier token is replaced in C, headers,
  assembly and the link order file. A name some file defines `static` is renamed only in the
  session's own file when that file defines it, and never in the files defining their own.
- `field STRUCT OLD NEW`: libclang resolves every member reference to that struct's field, in
  the C files that can see the struct (they mention the field and include its header).
- `var FUNC OLD NEW`: a parameter or local of FUNC's definition in the session's file; a
  parameter is also renamed in FUNC's prototypes.
- `file OLD NEW`: moves a C file or a header (`git mv`). A C file's path changes in the link
  order file; a header's include spelling changes in every `#include` of it.

Each call refuses a NEW that already names something in that scope. The caller's checks
(object equality, then the full build and hash) verify the result.
"""

from __future__ import annotations

import re
import subprocess
from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

C_KEYWORDS = frozenset(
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
        "asm",
    ]
)
_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_INCLUDE = re.compile(r'^\s*#\s*include\s*"([^"]+)"', re.M)
_ANY_INCLUDE = re.compile(r'^\s*#\s*include\s*["<]([^">]+)[">]', re.M)
_UP = re.compile(r"^(?:\.\.?/)+")
_PATH = re.compile(r"^[a-z0-9_]+(?:/[a-z0-9_]+)*\.(?:c|h)$")


def _records() -> tuple[Any, Any]:
    import clang.cindex as ci

    return (ci.CursorKind.STRUCT_DECL, ci.CursorKind.UNION_DECL)


def spelling(cur: Any) -> tuple[str, int] | None:
    """(file, offset) where the cursor's name is written: inside a macro argument, the
    argument's text, not the macro's name (which is where `cursor.location` points)."""
    import ctypes

    import clang.cindex as ci

    f = ci.c_object_p()
    line, col, off = ctypes.c_uint(), ctypes.c_uint(), ctypes.c_uint()
    ci.conf.lib.clang_getSpellingLocation(
        cur.location, ctypes.byref(f), ctypes.byref(line), ctypes.byref(col), ctypes.byref(off)
    )
    if not f:
        return None
    return str(ci.File(f).name), off.value


class RenameError(Exception):
    pass


def _below(path: str, directory: str) -> str | None:
    prefix = directory.rstrip("/") + "/"
    return path[len(prefix) :] if path.startswith(prefix) else None


def _token(name: str, members: bool = False) -> re.Pattern[str]:
    """`name` as a whole identifier; unless `members`, not after `.` or `->` (a field)."""
    guard = r"(?<![\w$])" if members else r"(?<![\w$.])(?<!->)(?<!-> )(?<!\. )"
    return re.compile(guard + re.escape(name) + r"(?![\w$])")


def valid_name(name: str) -> None:
    if not _IDENT.match(name) or name in C_KEYWORDS:
        raise RenameError(f"{name!r} is not a usable C identifier")


@dataclass
class Edit:
    path: str
    count: int


@dataclass
class Renamer:
    worktree: Path
    session_file: str  # repo-relative path of the C file this session names
    clang_args: list[str] = field(default_factory=list)  # -I/-D/-target... for libclang
    text_files: list[str] = field(default_factory=list)  # extra files with symbols (link order)
    include_dirs: list[str] = field(default_factory=list)  # repo-relative, for the include graph
    moves: list[tuple[str, str]] = field(default_factory=list)  # files moved by file(), in order
    # files that generate C at build time (data templates): plain text to the renamer
    template_globs: list[str] = field(default_factory=list)

    # --- helpers ---------------------------------------------------------------------------

    def _grep(self, name: str, globs: Iterable[str]) -> list[str]:
        out = subprocess.run(
            ["git", "-C", str(self.worktree), "grep", "-l", "-w", "-e", name, "--", *globs],
            capture_output=True,
            text=True,
            timeout=120,
        )
        return sorted(out.stdout.split())

    def _read(self, rel: str) -> str:
        return (self.worktree / rel).read_text(encoding="utf-8", errors="surrogateescape")

    def _write(self, rel: str, text: str) -> None:
        (self.worktree / rel).write_text(text, encoding="utf-8", errors="surrogateescape")

    def _symbol_files(self) -> list[str]:
        return ["*.c", "*.h", "*.s", "*.inc", *self.text_files, *self.template_globs]

    # --- symbol ----------------------------------------------------------------------------

    def symbol(self, old: str, new: str) -> list[Edit]:
        valid_name(new)
        if old == new:
            raise RenameError("the new name is the old name")
        files = self._grep(old, self._symbol_files())
        if not files:
            raise RenameError(f"{old} does not appear in the repo")
        if taken := self._grep(new, self._symbol_files()):
            raise RenameError(f"{new} already appears in {', '.join(taken[:5])}")
        # a static *named* old (its declarator, followed by `(`, `[`, `=`, `;` or `,`), not a
        # static whose type is old (`static Old *sFoo;` uses the global type)
        static = re.compile(rf"^static\b[^;{{=]*?(?<![\w$]){re.escape(old)}\s*[\[=;(,]", re.M)
        # a static in a header is part of every includer, so it renames like a global; only a
        # .c file's static is that file's own
        statics = {f for f in files if f.endswith(".c") and static.search(self._read(f))}
        if self.session_file in statics:
            scope = [self.session_file]
        else:
            scope = [f for f in files if f not in statics]
        if not scope:
            raise RenameError(f"{old} is static in {', '.join(sorted(statics))}, not in this file")
        edits = []
        pattern = _token(old)
        for rel in scope:
            text, n = pattern.subn(new, self._read(rel))
            if n:
                self._write(rel, text)
                edits.append(Edit(rel, n))
        return edits

    # --- file ------------------------------------------------------------------------------

    def file(self, old: str, new: str) -> list[Edit]:
        """Move a C file or header; every path or include spelling of it follows."""
        tracked = subprocess.run(
            ["git", "-C", str(self.worktree), "ls-files", "--error-unmatch", old],
            capture_output=True,
            text=True,
            timeout=60,
        )
        if tracked.returncode != 0:
            raise RenameError(f"{old} is not a file in the repo")
        if not _PATH.match(new) or Path(new).suffix != Path(old).suffix:
            raise RenameError(
                f"{new!r}: use lower_snake_case path parts and keep the {Path(old).suffix} suffix"
            )
        if Path(new).parts[0] != Path(old).parts[0]:
            raise RenameError(f"{new} must stay under {Path(old).parts[0]}/")
        if (self.worktree / new).exists():
            raise RenameError(f"{new} already exists")
        edits: list[Edit] = []
        if old.endswith(".h"):
            spellings = [(_below(old, d), _below(new, d)) for d in self._include_dirs()]
            pairs = [(a, b) for a, b in spellings if a and b]
            if not pairs:
                raise RenameError(f"{old} and {new} must both sit in one include directory")
            for spell_old, spell_new in pairs:
                inc = re.compile(rf'^(\s*#\s*include\s*"){re.escape(spell_old)}(")', re.M)
                for rel in self._grep(spell_old, ["*.c", "*.h"]):
                    text, n = inc.subn(rf"\g<1>{spell_new}\g<2>", self._read(rel))
                    if n:
                        self._write(rel, text)
                        edits.append(Edit(new if rel == old else rel, n))
        else:
            path = re.compile(rf"(?<![\w./-]){re.escape(old)}(?![\w./-])")
            for rel in self.text_files:
                text, n = path.subn(new, self._read(rel))
                if n:
                    self._write(rel, text)
                    edits.append(Edit(rel, n))
        (self.worktree / new).parent.mkdir(parents=True, exist_ok=True)
        moved = subprocess.run(
            ["git", "-C", str(self.worktree), "mv", old, new],
            capture_output=True,
            text=True,
            timeout=60,
        )
        if moved.returncode != 0:
            raise RenameError(f"git mv: {moved.stderr.strip()}")
        if self.session_file == old:
            self.session_file = new
        self.moves.append((old, new))
        edits.append(Edit(new, 1))
        if old.endswith(".c"):  # its header, mirrored under an include directory, follows
            stem_old = Path(*Path(old).parts[1:]).with_suffix(".h").as_posix()
            stem_new = Path(*Path(new).parts[1:]).with_suffix(".h").as_posix()
            for d in self._include_dirs():
                h_old, h_new = f"{d}/{stem_old}", f"{d}/{stem_new}"
                if (self.worktree / h_old).is_file() and not (self.worktree / h_new).exists():
                    edits += self.file(h_old, h_new)
                    break
        return edits

    def _include_dirs(self) -> list[str]:
        """Repo-relative include directories: the configured ones, then the -I arguments."""
        dirs = list(self.include_dirs)
        for arg in self.clang_args:
            if arg.startswith("-I") and (rel := self._rel(arg[2:])) is not None:
                dirs.append(rel)
        return list(dict.fromkeys(d.rstrip("/") for d in dirs if d not in ("", ".")))

    # --- libclang --------------------------------------------------------------------------

    def _parse(self, rel: str):  # type: ignore[no-untyped-def]
        import clang.cindex as ci

        index = ci.Index.create()
        return index.parse(
            str(self.worktree / rel),
            args=["-fsyntax-only", "-w", "-ferror-limit=0", *self.clang_args],
        )

    def _includers(self, *headers: str) -> set[str]:
        """Repo C files that include one of `headers` directly or through other files. A
        spelling matches every file whose path ends with it, so this can only over-count."""
        graph: dict[str, set[str]] = {}
        files = subprocess.run(
            ["git", "-C", str(self.worktree), "ls-files", "*.c", "*.h", "*.inc"],
            capture_output=True,
            text=True,
            timeout=120,
        ).stdout.split()
        by_name: dict[str, list[str]] = {}
        for rel in files:
            by_name.setdefault(Path(rel).name, []).append(rel)
        for rel in files:
            for spelled in _ANY_INCLUDE.findall(self._read(rel)):
                inc = _UP.sub("", spelled)
                for cand in by_name.get(Path(inc).name, []):
                    if cand.endswith(inc):
                        graph.setdefault(cand, set()).add(rel)
        seen, todo = set(headers), list(headers)
        while todo:
            for user in graph.get(todo.pop(), ()):
                if user not in seen:
                    seen.add(user)
                    todo.append(user)
        return {f for f in seen if f.endswith(".c")}

    def _rel(self, path: str) -> str | None:
        try:
            return Path(path).resolve().relative_to(self.worktree.resolve()).as_posix()
        except ValueError:
            return None

    def _apply(self, spots: dict[str, set[int]], old: str, new: str) -> tuple[list[Edit], int]:
        """Replace `old` at each offset; returns the edits and the spots whose text differs
        (a reference inside a macro expansion)."""
        edits, skipped = [], 0
        for rel, offsets in sorted(spots.items()):
            raw = (self.worktree / rel).read_bytes()
            done = 0
            for off in sorted(offsets, reverse=True):
                if raw[off : off + len(old)] == old.encode():
                    raw = raw[:off] + new.encode() + raw[off + len(old) :]
                    done += 1
                else:
                    skipped += 1
            if done:
                (self.worktree / rel).write_bytes(raw)
                edits.append(Edit(rel, done))
        return edits, skipped

    # --- field -----------------------------------------------------------------------------

    def field(self, struct: str, old: str, new: str) -> tuple[list[Edit], int]:
        import clang.cindex as ci

        _RECORDS = _records()
        valid_name(new)
        home = self._struct_home(struct)
        if home is None:
            raise RenameError(f"no definition of struct {struct} in the repo")
        candidates = {home} if home.endswith(".c") else self._includers(home)
        mentions = set(self._grep(old, ["*.c"]))
        files = sorted((candidates & mentions) | ({home} if home.endswith(".c") else set()))
        if not files:
            files = [self.session_file]

        macro: set[tuple[str, int]] = set()

        def scan(rel: str) -> tuple[str | None, bool, dict[str, set[int]]]:
            tu = self._parse(rel)
            target = None
            for cur in tu.cursor.get_children():
                if cur.kind == ci.CursorKind.TYPEDEF_DECL and cur.spelling == struct:
                    decl = cur.underlying_typedef_type.get_canonical().get_declaration()
                    if decl is not None and decl.kind in _RECORDS:
                        target = decl.get_definition() or decl
                elif cur.kind in _RECORDS and cur.spelling == struct and cur.is_definition():
                    target = cur
            usr: str | None = None
            clash = False
            for f in target.get_children() if target is not None else []:
                if f.kind == ci.CursorKind.FIELD_DECL:
                    if f.spelling == old:
                        usr = f.get_usr()
                    elif f.spelling == new:
                        clash = True
            spots: dict[str, set[int]] = {}
            if usr is None:
                return None, clash, spots
            for cur in tu.cursor.walk_preorder():
                if cur.kind == ci.CursorKind.FIELD_DECL:
                    hit = cur.get_usr() == usr
                elif cur.kind in (ci.CursorKind.MEMBER_REF_EXPR, ci.CursorKind.MEMBER_REF):
                    ref = cur.referenced
                    hit = ref is not None and ref.get_usr() == usr
                else:
                    continue
                where = spelling(cur) if hit else None
                if where is None or (path := self._rel(where[0])) is None:
                    continue
                if self._in_define(path, where[1]):
                    macro.add((path, where[1]))  # a macro body: other types may use it too
                    continue
                spots.setdefault(path, set()).add(where[1])
            return usr, clash, spots

        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(scan, files))
        if any(clash for _, clash, _ in results):
            raise RenameError(f"{struct} already has a field named {new}")
        if not any(usr for usr, _, _ in results):
            raise RenameError(f"{struct} has no field {old}")
        spots: dict[str, set[int]] = {}
        for _, _, found in results:
            for rel, offs in found.items():
                spots.setdefault(rel, set()).update(offs)
        edits, skipped = self._apply(spots, old, new)
        edits += self._template_fields(home, old, new)
        return edits, skipped + len(macro)

    def _template_fields(self, home: str, old: str, new: str) -> list[Edit]:
        """Designated initializers `.old =` in data templates that include the struct's header:
        the build renders them into C, so libclang never sees them."""
        if not self.template_globs or not home.endswith(".h"):
            return []
        spellings = {b for d in self._include_dirs() if (b := _below(home, d))}
        include = re.compile(
            r'^\s*#\s*include\s*"(' + "|".join(re.escape(x) for x in spellings) + r')"', re.M
        )
        designator = re.compile(rf"(?<=\.){re.escape(old)}(?=\s*=)")
        edits = []
        for rel in self._grep(old, self.template_globs):
            text = self._read(rel)
            if spellings and include.search(text):
                text, n = designator.subn(new, text)
                if n:
                    self._write(rel, text)
                    edits.append(Edit(rel, n))
        return edits

    def _in_define(self, rel: str, offset: int) -> bool:
        """True if `offset` in `rel` lies in a #define (following line continuations)."""
        raw = (self.worktree / rel).read_bytes()
        start = raw.rfind(b"\n", 0, offset) + 1
        while True:
            if raw[start:].lstrip(b" \t").startswith(b"#"):
                return True
            prev = raw.rfind(b"\n", 0, max(0, start - 1)) + 1
            if start == 0 or not raw[prev : start - 1].rstrip(b"\r").endswith(b"\\"):
                return False
            start = prev

    def _struct_home(self, struct: str) -> str | None:
        """The repo file defining `struct` (as a tag or a typedef name)."""
        pattern = re.compile(
            rf"(struct|union)\s+{re.escape(struct)}\s*\{{|\}}\s*{re.escape(struct)}\s*;", re.M
        )
        for rel in [self.session_file, *self._grep(struct, ["*.h", "*.c"])]:
            if (self.worktree / rel).is_file() and pattern.search(self._read(rel)):
                return rel
        return None

    # --- var -------------------------------------------------------------------------------

    def var(self, func: str, old: str, new: str) -> tuple[list[Edit], int]:
        import clang.cindex as ci

        valid_name(new)
        tu = self._parse(self.session_file)
        target = (self.worktree / self.session_file).resolve()
        definition = None
        for cur in tu.cursor.get_children():
            if (
                cur.kind == ci.CursorKind.FUNCTION_DECL
                and cur.spelling == func
                and cur.is_definition()
                and cur.location.file is not None
                and Path(cur.location.file.name).resolve() == target
            ):
                definition = cur
        if definition is None:
            raise RenameError(f"{self.session_file} does not define {func}")
        start, end = definition.extent.start.offset, definition.extent.end.offset
        body = (
            (self.worktree / self.session_file)
            .read_bytes()[start:end]
            .decode("utf-8", errors="replace")
        )
        if _token(new, members=True).search(body):
            raise RenameError(f"{new} already appears in {func}")
        decl = None
        params = [c for c in definition.get_children() if c.kind == ci.CursorKind.PARM_DECL]
        for cur in definition.walk_preorder():
            if (
                cur.kind in (ci.CursorKind.PARM_DECL, ci.CursorKind.VAR_DECL)
                and cur.spelling == old
            ):
                decl = cur
                break
        if decl is None:
            raise RenameError(f"{func} has no parameter or local {old}")
        spots: dict[str, set[int]] = {self.session_file: {decl.location.offset}}
        for cur in definition.walk_preorder():
            if (
                cur.kind == ci.CursorKind.DECL_REF_EXPR
                and cur.referenced is not None
                and cur.referenced == decl
                and (where := spelling(cur)) is not None
                and self._rel(where[0]) == self.session_file
            ):
                spots[self.session_file].add(where[1])
        if decl.kind == ci.CursorKind.PARM_DECL:  # the prototypes' parameter of the same index
            index = [p.spelling for p in params].index(old)
            for cur in tu.cursor.walk_preorder():
                if cur.kind != ci.CursorKind.FUNCTION_DECL or cur.spelling != func:
                    continue
                if cur.is_definition() or cur.location.file is None:
                    continue
                ps = [c for c in cur.get_children() if c.kind == ci.CursorKind.PARM_DECL]
                if index < len(ps) and ps[index].spelling == old:
                    path = self._rel(cur.location.file.name)
                    if path is not None:
                        spots.setdefault(path, set()).add(ps[index].location.offset)
        return self._apply(spots, old, new)
