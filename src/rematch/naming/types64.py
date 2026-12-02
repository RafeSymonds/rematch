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
    check = "pointers"                  # or "calls" (see CHECKS)

The "calls" check finds the other way 32-bit code breaks there: a function cast to an
incompatible function type, which on the original CPU lets arguments or a return value pass
through registers the C never names. The "decls" check finds the same reliance without a cast:
a file declares a function differently from its definition in another file. clang cannot see
across files, so this check compares each file's LLVM IR: the signatures of the functions it
calls against the definitions elsewhere (`ir_cache` names a directory to keep that IR in).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import subprocess
import tomllib
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from pathlib import Path

from rematch.naming import affected, views64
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
CALL_WARNINGS = ("cast-function-type-mismatch",)


@dataclass(frozen=True)
class Check:
    """What one 64-bit pass looks for and what it is called."""

    name: str  # PortConfig.check
    label: str  # commit subject prefix and log label
    task_kind: str  # prompt template and run config key
    warnings: tuple[str, ...]
    site: str  # "pointer site": how the task and ./check name one finding
    goal: str  # the task's title, with {rel}


POINTERS = Check(
    "pointers",
    "types64",
    "tu_types64",
    WARNINGS,
    "pointer site",
    "give {rel}'s pointers pointer types",
)
CALLS = Check(
    "calls",
    "calls64",
    "tu_calls64",
    CALL_WARNINGS,
    "call site",
    "make {rel}'s calls pass and return what each function really takes and returns",
)
DECLS = Check(
    "decls",
    "decls64",
    "tu_decls64",
    (),
    "call site",
    "make {rel}'s calls match the definitions of the functions it calls",
)
VIEWS = Check(
    "views",
    "views64",
    "tu_views64",
    (),
    "view site",
    "make {rel} read each object through one struct that matches it on 64-bit hosts",
)
RETURNS = Check(
    "returns",
    "returns64",
    "tu_returns64",
    ("return-type",),
    "return site",
    "make every function in {rel} return the value its callers read",
)
CHECKS = {c.name: c for c in (POINTERS, CALLS, DECLS, VIEWS, RETURNS)}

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
    check: str = POINTERS.name
    ir_cache: str = ""  # decls check: a directory for each file's IR signatures

    @classmethod
    def load(cls, path: Path) -> PortConfig:
        try:
            raw = tomllib.loads(path.read_text(encoding="utf-8"))
            raw["reroot"] = [(str(a), str(b)) for a, b in raw.get("reroot", [])]
            config = cls(**raw)
        except (OSError, tomllib.TOMLDecodeError, TypeError, ValueError) as exc:
            raise ScanError(f"{path}: {exc}") from exc
        if config.check not in CHECKS:
            raise ScanError(f"{path}: check must be one of {sorted(CHECKS)}")
        return config

    @property
    def kind(self) -> Check:
        return CHECKS[self.check]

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
        if self.kind is DECLS:
            out += ["-S", "-emit-llvm", "-O0", "-o", "-", "-ferror-limit=0", "-Wno-everything"]
        else:
            out += ["-fsyntax-only", "-ferror-limit=0", "-Wno-everything"]
        out += [f"-W{w}" for w in self.kind.warnings]
        return out, found["directory"]

    def _rerooted(self, arg: str, worktree: Path) -> str:
        flag = next((f for f in _PATH_FLAGS if arg.startswith(f)), "")
        path = arg[len(flag) :]
        for old, new in self.reroot:
            if path == old or path.startswith(old.rstrip("/") + "/"):
                return flag + new.replace("{worktree}", str(worktree)) + path[len(old) :]
        return arg


def _split_top(text: str) -> list[str]:
    """`text` split at commas outside parentheses."""
    parts, depth, start = [], 0, 0
    for i, ch in enumerate(text):
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        elif ch == "," and depth == 0:
            parts.append(text[start:i].strip())
            start = i + 1
    parts.append(text[start:].strip())
    return [p for p in parts if p]


def function_type(text: str) -> tuple[str, list[str]] | None:
    """(return type, parameter types) of a pointer-to-function type such as
    `int (*)(void *, u16)`, or None when it is not one."""
    text = text.strip()
    at = text.find("(*)(")
    if at < 0 or not text.endswith(")"):
        return None
    params = _split_top(text[at + 4 : -1])
    return text[:at].strip(), [] if params in ([], ["void"]) else params


_CAST = re.compile(
    r"cast from '(?P<src>[^']*)'(?: \(aka '(?P<src_aka>[^']*)'\))?"
    r" to '(?P<dst>[^']*)'(?: \(aka '(?P<dst_aka>[^']*)'\))?"
)


def _is_ptr(type_: str) -> bool:
    return "*" in type_


def call_hazard(message: str) -> bool:
    """Whether a function cast can change what a call passes or returns on a 64-bit host: the
    cast-to type returns a value the function does not (or a pointer where it returns an
    integer, or the reverse), takes fewer parameters, or has a pointer where the function
    has an integer. Extra parameters and integer width differences are harmless there."""
    m = _CAST.search(message)  # a typedef's canonical spelling (aka) shows the function shape
    src = function_type(m["src_aka"] or m["src"]) if m else None
    dst = function_type(m["dst_aka"] or m["dst"]) if m else None
    if src is None or dst is None:
        return True  # unparsed: let a session look
    (src_ret, src_params), (dst_ret, dst_params) = src, dst
    if src_ret == "void" and dst_ret != "void":
        return True
    if "void" not in (src_ret, dst_ret) and _is_ptr(src_ret) != _is_ptr(dst_ret):
        return True
    if len(dst_params) < len(src_params) and "..." not in src_params:
        return True
    return any(
        _is_ptr(a) != _is_ptr(b)
        for a, b in zip(src_params, dst_params, strict=False)
        if "..." not in (a, b)
    )


def parse_diagnostics(
    stderr: str,
    worktree: Path,
    cwd: str,
    pointer_ints: list[str] | None,
    check: Check = POINTERS,
) -> tuple[list[Site], list[str]]:
    """(sites inside the worktree, error messages) of one clang run. With `pointer_ints`, a
    narrowing from any other integer type is dropped: it loses no pointer. Under the calls
    check, only casts that `call_hazard` flags count."""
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
        if kind != "warning" or flag is None or flag[1] not in check.warnings:
            continue
        if check is CALLS and not call_hazard(msg):
            continue
        if flag[1] == "shorten-64-to-32" and pointer_ints is not None:
            source = msg.split(" to ", 1)[0]
            if not any(f"'{t}'" in source for t in pointer_ints):
                continue
        full = os.path.realpath(os.path.join(cwd, m["file"]))
        if full.startswith(root + os.sep):
            sites[Site(full[len(root) + 1 :], int(m["line"]), msg)] = None
    return list(sites), errors


@dataclass(frozen=True)
class Signature:
    """A function's LLVM IR signature: `ptr`, `void`, `i32`, ... per return and parameter."""

    ret: str
    params: tuple[str, ...]
    variadic: bool = False

    def __str__(self) -> str:
        return f"{self.ret} ({', '.join(self.params) + (', ...' if self.variadic else '')})"


_IR_HEAD = re.compile(r'^(define|declare)\b([^@\n]*)@"?([\w.$]+)"?\(', re.M)
_IR_ATTRS = {"noundef", "signext", "zeroext", "nonnull", "noalias", "nocapture", "readonly"}


def _ir_type(param: str) -> str:
    words = [w for w in param.split() if w not in _IR_ATTRS]
    return words[0] if words else param


def ir_signatures(ir: str) -> tuple[dict[str, Signature], dict[str, Signature]]:
    """(functions one file defines, functions it calls that another file defines) from its
    LLVM IR. A function declared but only referenced (a table entry) is not counted."""
    defined: dict[str, Signature] = {}
    called: dict[str, Signature] = {}
    for m in _IR_HEAD.finditer(ir):
        depth, i = 1, m.end()
        while i < len(ir) and depth:
            depth += {"(": 1, ")": -1}.get(ir[i], 0)
            i += 1
        params = _split_top(ir[m.end() : i - 1])
        variadic = "..." in params
        types = tuple(_ir_type(p) for p in params if p != "...")
        ret = m[2].split()[-1] if m[2].split() else "void"
        sig = Signature(ret, types, variadic)
        if m[1] == "define":
            defined[m[3]] = sig
        elif re.search(r'call [^\n]*@"?' + re.escape(m[3]) + r'"?\(', ir):
            called[m[3]] = sig
    return defined, called


def decl_hazard(called: Signature, defined: Signature) -> str | None:
    """Why a call through `called` breaks on a 64-bit host when the function is `defined`,
    or None. Integer width differences and extra arguments are harmless there."""
    if called.variadic or defined.variadic:
        return None
    if defined.ret == "void" and called.ret != "void":
        return "reads a result the definition never returns"
    if "void" not in (called.ret, defined.ret) and (called.ret == "ptr") != (defined.ret == "ptr"):
        return "a pointer return on one side and an integer on the other"
    if len(called.params) < len(defined.params):
        return f"passes {len(called.params)} of the {len(defined.params)} arguments"
    for i, (a, b) in enumerate(zip(called.params, defined.params, strict=False), 1):
        if (a == "ptr") != (b == "ptr"):
            return f"argument {i} is a pointer on one side and an integer on the other"
    return None


def _headers_digest(worktree: Path) -> str:
    def git(*args: str) -> str:
        return subprocess.run(
            ["git", "-C", str(worktree), *args], capture_output=True, text=True, timeout=120
        ).stdout

    return hashlib.sha1(
        (git("ls-files", "-s", "--", "*.h") + git("diff", "HEAD", "--", "*.h")).encode()
    ).hexdigest()


def _decl_line(text: str, name: str) -> int:
    """The line of `name`'s declaration in a file (where a fix goes), else of its first call."""
    for pattern in (
        rf"^[^\n;{{}}()]*\b{re.escape(name)}\s*\([^;{{]*\)\s*;",
        rf"\b{re.escape(name)}\s*\(",
    ):
        m = re.search(pattern, text, re.M)
        if m:
            return text.count("\n", 0, m.start()) + 1
    return 1


def scan_decls(
    config: PortConfig, worktree: Path, files: list[str]
) -> dict[str, tuple[list[Site], list[str]]]:
    """Each of `files`: the calls in it whose signature differs from the definition in
    another file in a way that breaks on a 64-bit host. Definitions come from every file
    `config.files` lists; each file's IR signatures are cached by its text, the headers and
    the flags when `config.ir_cache` is set."""
    argv, cwd = config.command(worktree)
    listed = subprocess.run(
        ["git", "-C", str(worktree), "ls-files", "--", *config.files],
        capture_output=True,
        text=True,
        timeout=120,
        check=True,
    ).stdout.split()
    salt = _headers_digest(worktree) + "\0".join(argv).replace(str(worktree), "{worktree}")
    cache = Path(config.ir_cache) if config.ir_cache else None

    def one(rel: str) -> tuple[str, tuple[dict[str, Signature], dict[str, Signature], str]]:
        src = worktree / rel
        key = hashlib.sha1((salt + src.read_text(errors="replace")).encode()).hexdigest()
        hit = cache / f"{key}.json" if cache else None
        if hit is not None and hit.is_file():
            raw = json.loads(hit.read_text())
            sig = {
                k: {n: Signature(s[0], tuple(s[1]), s[2]) for n, s in raw[k].items()}
                for k in ("defined", "called")
            }
            return rel, (sig["defined"], sig["called"], raw["error"])
        out = subprocess.run(
            [*argv, str(src)],
            capture_output=True,
            text=True,
            errors="replace",
            cwd=cwd,
            timeout=600,
        )
        defined, called = ir_signatures(out.stdout)
        error = "" if out.returncode == 0 else out.stderr.strip()[-600:]
        if hit is not None:
            hit.parent.mkdir(parents=True, exist_ok=True)
            hit.write_text(
                json.dumps(
                    {
                        "defined": {
                            n: [s.ret, list(s.params), s.variadic] for n, s in defined.items()
                        },
                        "called": {
                            n: [s.ret, list(s.params), s.variadic] for n, s in called.items()
                        },
                        "error": error,
                    }
                )
            )
        return rel, (defined, called, error)

    with ThreadPoolExecutor(SCAN_JOBS) as pool:
        irs = dict(pool.map(one, sorted(set(listed) | set(files))))
    owner = {n: (rel, s) for rel, (d, _, _) in irs.items() for n, s in d.items()}
    results: dict[str, tuple[list[Site], list[str]]] = {}
    for rel in files:
        defined, called, error = irs[rel]
        text = (worktree / rel).read_text(errors="replace")
        sites = []
        for name, sig in sorted(called.items()):
            if name in defined or name not in owner:
                continue
            where, real = owner[name]
            why = decl_hazard(sig, real)
            if why:
                msg = f"{name} is called here as {sig} but {where} defines it as {real}: {why}"
                sites.append(Site(rel, _decl_line(text, name), msg))
        results[rel] = (sites, [error] if error else [])
    return results


def scan_views(
    config: PortConfig, worktree: Path, files: list[str]
) -> dict[str, tuple[list[Site], list[str]]]:
    """Each of `files`: the places that tie two struct types to one object whose fields sit at
    different offsets on 64-bit hosts (views64.py). Ties come from every file `config.files`
    lists; each file's scan is cached under `config.ir_cache` when it is set."""
    argv, _cwd = config.command(worktree)
    listed = subprocess.run(
        ["git", "-C", str(worktree), "ls-files", "--", *config.files],
        capture_output=True,
        text=True,
        timeout=120,
        check=True,
    ).stdout.split()
    cache = Path(config.ir_cache) if config.ir_cache else None
    scans = views64.scan_all(argv, worktree, set(listed) | set(files), cache, SCAN_JOBS)
    found = views64.sites(scans, files)
    return {
        rel: (
            [Site(rel, line, msg) for line, msg in found.get(rel, [])],
            [scans[rel]["error"]] if scans[rel]["error"] else [],
        )
        for rel in files
    }


def scan_files(
    config: PortConfig, worktree: Path, files: list[str], keep_all: bool = False
) -> dict[str, tuple[list[Site], list[str]]]:
    """clang over each file: its sites and errors."""
    if config.kind is DECLS:
        return scan_decls(config, worktree, files)
    if config.kind is VIEWS:
        return scan_views(config, worktree, files)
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
            out.stderr, worktree, cwd, None if keep_all else config.pointer_ints, config.kind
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
    function) and every C file that includes a changed header and mentions what changed in it
    (affected.py)."""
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
    if includers:
        narrowed = affected.affected(worktree, base, headers, includers)
        if narrowed is not None:
            includers = narrowed
    return [session_file, *sorted((includers | sources) - {session_file})], refused
