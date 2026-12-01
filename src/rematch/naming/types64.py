"""Pointer typing for 64-bit hosts (SPEC §16.6): find the places where code keeps a pointer in
a 32-bit integer, and check that a session which retyped them changed no compiled code.

The sites come from a host clang run over the decompiled C, using the include setup of a native
build of the target: a TOML file names that build's compile database, one of its entries as the
flag template, and the path prefixes to point at the worktree being scanned.

    compile_db = "/path/to/native/compile_commands.json"
    entry = "src/some_game_file.c"      # substring of that entry's source path
    reroot = [["/path/to/native/include", "{worktree}/include"]]   # first match wins
    files = ["src/*.c"]                 # git pathspecs of the C files to scan
    pointer_ints = ["uintptr_t", "intptr_t"]   # optional
"""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import tomllib
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from pathlib import Path

from rematch.naming.rename import Renamer

WARNINGS = (
    "int-to-pointer-cast",
    "pointer-to-int-cast",
    "void-pointer-to-int-cast",
    "shorten-64-to-32",
    "int-conversion",
    "int-to-void-pointer-cast",
    "pointer-to-enum-cast",
    "void-pointer-to-enum-cast",
)
_DIAG = re.compile(r"^(?P<file>[^:\n]+):(?P<line>\d+):\d+: (?P<kind>[a-z ]+): (?P<msg>.*)$")
_FLAG = re.compile(r"\[-W([\w-]+)\]$")
_PATH_FLAGS = ("-isystem", "-iquote", "-I")
SCAN_JOBS = 8


class ScanError(Exception):
    pass


@dataclass(frozen=True, order=True)
class Site:
    file: str  # repo-relative: the C file itself or a header it includes
    line: int
    message: str


@dataclass(frozen=True)
class PortConfig:
    compile_db: str
    entry: str
    reroot: list[tuple[str, str]] = field(default_factory=list)
    files: list[str] = field(default_factory=lambda: ["*.c"])
    pointer_ints: list[str] = field(default_factory=lambda: ["uintptr_t", "intptr_t"])

    @classmethod
    def load(cls, path: Path) -> PortConfig:
        try:
            raw = tomllib.loads(path.read_text(encoding="utf-8"))
            raw["reroot"] = [(str(a), str(b)) for a, b in raw.get("reroot", [])]
            return cls(**raw)
        except (OSError, tomllib.TOMLDecodeError, TypeError, ValueError) as exc:
            raise ScanError(f"{path}: {exc}") from exc

    def command(self, worktree: Path) -> tuple[list[str], str]:
        """(clang argv without the source, working directory) for scanning `worktree`."""
        try:
            entries = json.loads(Path(self.compile_db).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ScanError(f"{self.compile_db}: {exc}") from exc
        found = next((e for e in entries if self.entry in e["file"]), None)
        if found is None:
            raise ScanError(f"{self.compile_db}: no entry matches {self.entry!r}")
        argv = list(found.get("arguments") or shlex.split(found["command"]))
        out, skip = [argv[0]], False
        for arg in argv[1:]:
            if skip:
                skip = False
            elif arg in ("-o", "-c"):
                skip = True  # with its operand: the output, and the entry's own source
            elif not arg.startswith("-W"):
                out.append(self._rerooted(arg, worktree))
        out += ["-fsyntax-only", "-ferror-limit=0", "-Wno-everything"]
        out += [f"-W{w}" for w in WARNINGS]
        return out, found["directory"]

    def _rerooted(self, arg: str, worktree: Path) -> str:
        flag = next((f for f in _PATH_FLAGS if arg.startswith(f)), "")
        path = arg[len(flag) :]
        for old, new in self.reroot:
            if path == old or path.startswith(old.rstrip("/") + "/"):
                return flag + new.replace("{worktree}", str(worktree)) + path[len(old) :]
        return arg


def parse_diagnostics(
    stderr: str, worktree: Path, cwd: str, pointer_ints: list[str] | None
) -> tuple[list[Site], list[str]]:
    """(sites inside the worktree, error messages) of one clang run. With `pointer_ints`, a
    narrowing from any other integer type is dropped: it loses no pointer."""
    root = os.path.realpath(worktree)
    sites: dict[Site, None] = {}
    errors: list[str] = []
    for line in stderr.splitlines():
        m = _DIAG.match(line)
        if m is None:
            continue
        kind, msg = m["kind"], m["msg"]
        if kind in ("error", "fatal error"):
            errors.append(f"{m['file']}:{m['line']}: {msg}")
            continue
        flag = _FLAG.search(msg)
        if kind != "warning" or flag is None or flag[1] not in WARNINGS:
            continue
        if flag[1] == "shorten-64-to-32" and pointer_ints is not None:
            source = msg.split(" to ", 1)[0]
            if not any(f"'{t}'" in source for t in pointer_ints):
                continue
        full = os.path.realpath(os.path.join(cwd, m["file"]))
        if full.startswith(root + os.sep):
            sites[Site(full[len(root) + 1 :], int(m["line"]), msg)] = None
    return list(sites), errors


def scan_files(
    config: PortConfig, worktree: Path, files: list[str], keep_all: bool = False
) -> dict[str, tuple[list[Site], list[str]]]:
    """clang over each file: its sites and errors."""
    argv, cwd = config.command(worktree)

    def one(rel: str) -> tuple[str, tuple[list[Site], list[str]]]:
        out = subprocess.run(
            [*argv, str(worktree / rel)],
            capture_output=True,
            text=True,
            errors="replace",
            cwd=cwd,
            timeout=600,
        )
        found = parse_diagnostics(
            out.stderr, worktree, cwd, None if keep_all else config.pointer_ints
        )
        if out.returncode != 0 and not found[1]:
            raise ScanError(f"clang failed on {rel}: {out.stderr.strip()[:600]}")
        return rel, found

    with ThreadPoolExecutor(SCAN_JOBS) as pool:
        return dict(pool.map(one, files))


@dataclass
class Worklist:
    files: dict[str, list[Site]]  # C file -> its sites (a header's go to its first includer)
    errors: dict[str, list[str]]  # C files clang could not parse fully
    scanned: int

    def total(self) -> int:
        return sum(len(v) for v in self.files.values())

    def to_json(self) -> str:
        return json.dumps(
            {
                "scanned": self.scanned,
                "total": self.total(),
                "files": {f: [asdict(s) for s in v] for f, v in self.files.items()},
                "errors": self.errors,
            },
            indent=1,
        )


def assign(results: dict[str, tuple[list[Site], list[str]]]) -> Worklist:
    """Each site once: under its own file when that was scanned, else the first reporter."""
    seen: set[Site] = set()
    files: dict[str, list[Site]] = {}
    for rel in sorted(results):
        for site in results[rel][0]:
            owner = site.file if site.file in results else rel
            if site not in seen:
                seen.add(site)
                files.setdefault(owner, []).append(site)
    return Worklist(
        {f: sorted(files[f]) for f in sorted(files)},
        {f: r[1] for f, r in sorted(results.items()) if r[1]},
        len(results),
    )


def worklist(config: PortConfig, worktree: Path, keep_all: bool = False) -> Worklist:
    listed = subprocess.run(
        ["git", "-C", str(worktree), "ls-files", "--", *config.files],
        capture_output=True,
        text=True,
        timeout=120,
        check=True,
    ).stdout.split()
    return assign(scan_files(config, worktree, listed, keep_all))


# --- what a typing session's ./check must compile ----------------------------------------


def changed_paths(worktree: Path, base: str) -> tuple[list[str], list[str]]:
    """(tracked files that differ from `base`, new files git does not ignore)."""

    def git(*args: str) -> list[str]:
        return subprocess.run(
            ["git", "-C", str(worktree), *args],
            capture_output=True,
            text=True,
            timeout=300,
            check=True,
        ).stdout.splitlines()

    return (
        git("diff", "--name-only", "--no-renames", base, "--"),
        git("ls-files", "--others", "--exclude-standard"),
    )


def files_to_check(worktree: Path, session_file: str, base: str) -> tuple[list[str], list[str]]:
    """(C files that must compile identically, edits a typing session may not make): the
    session's file, then every other C file it changed (callers and definers of a retyped
    function) and every C file that includes a changed header."""
    changed, new = changed_paths(worktree, base)
    refused = [f"{p}: a new file" for p in new]
    headers, sources = [], set()
    for path in changed:
        if not (worktree / path).is_file():
            refused.append(f"{path}: deleted")
        elif path.endswith(".h"):
            headers.append(path)
        elif path.endswith(".c"):
            sources.add(path)
        else:
            refused.append(f"{path}: only C files and headers may change")
    includers = Renamer(worktree, session_file)._includers(*headers) if headers else set()
    return [session_file, *sorted((includers | sources) - {session_file})], refused
