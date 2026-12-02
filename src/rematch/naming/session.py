"""The naming pass, one C file per session (SPEC §16.5).

An agent names one file in a naming worktree (a branch of rematch/live): identifiers only
through `./rename`, constants and one-line comments by editing the file. `./check` compiles the
file and the C files its renames touched, before and after, and requires equal objects modulo
the renames. The session then lands only if the full build of every version matches its hash;
otherwise every change it made is reverted.
"""

from __future__ import annotations

import dataclasses
import json
import os
import re
import shlex
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from pathlib import Path

from rematch import prompts
from rematch.doctor import sha1_file
from rematch.naming import types64
from rematch.naming.objcheck import differences
from rematch.naming.rename import RenameError, Renamer
from rematch.session import Session
from rematch.toolchain.compile import compile_candidate
from rematch.toolchain.compile_db import CompileDB, CompileDBError, CompileEntry
from rematch.toolchain.runner import ToolchainRunner
from rematch.worker.task import CompileSpec

SPEC = "names.json"
LOG = "renames.jsonl"
PROMPT_VERSION = 3
TYPES_PROMPT_VERSION = 4
CALLS_PROMPT_VERSION = 1
DECLS_PROMPT_VERSION = 1
VIEWS_PROMPT_VERSION = 1
RETURNS_PROMPT_VERSION = 1
HEADER_EXTS = ("h", "inc", "naix")  # what C files include
MAX_COMPILED = 400  # touched C files ./check compiles; the final build covers the rest
CHECK_JOBS = 2  # compiles at once per ./check (sessions run side by side)
MAX_INCLUDERS = 100  # a typing session may not change a header more C files than this include
# (at 800 one ./check of a central header took an hour)
SHOWN_SITES = 60


@dataclass
class NamesSpec:
    worktree: str
    session_file: str
    base: str  # commit the session started from
    compile: dict[str, object]  # CompileSpec of a C file in the worktree's build
    toolchain_exec: str
    timeout: float
    clang_args: list[str] = field(default_factory=list)
    text_files: list[str] = field(default_factory=list)
    frozen: list[str] = field(default_factory=list)  # names pending matches still use
    template_globs: list[str] = field(default_factory=list)
    # a pointer-typing session (SPEC §16.6) has both; a naming session neither
    port_config: str = ""  # the host clang setup its sites come from
    compile_db: str = ""  # each included file compiles with its own entry
    base_cache: str = ""  # start-of-session objects, shared by sessions from one commit
    max_includers: int = MAX_INCLUDERS  # C files a changed header may have

    def save(self, control: Path) -> None:
        (control / SPEC).write_text(json.dumps(asdict(self), indent=2), encoding="utf-8")

    @classmethod
    def load(cls, control: Path) -> NamesSpec:
        return cls(**json.loads((control / SPEC).read_text(encoding="utf-8")))

    def renamer(self) -> Renamer:
        return Renamer(
            Path(self.worktree),
            self.session_file,
            self.clang_args,
            self.text_files,
            template_globs=self.template_globs,
        )


_PLACEHOLDER_USE = re.compile(r"\b[A-Za-z_]\w*_[0-9A-F]{8}\b")


def frozen_names(conn: sqlite3.Connection) -> list[str]:
    """Placeholder names that matched-but-unintegrated sources use: integration composes
    those sources as written, so renaming one of these names now would break it."""
    names: set[str] = set()
    for (source,) in conn.execute(
        "SELECT m.c_source FROM matches m JOIN functions f ON f.id = m.function_id"
        " WHERE m.integrated_commit IS NULL"
    ):
        names.update(_PLACEHOLDER_USE.findall(source))
    for (name,) in conn.execute(
        "SELECT name FROM functions WHERE status IN ('matched', 'stuck', 'failed')"
    ):
        names.add(name)
    return sorted(names)


def record_moves(conn: sqlite3.Connection, moves: list[tuple[str, str]]) -> None:
    """Keep the integration records' piece paths in step with moved C files."""
    with conn:
        for old, new in moves:
            if old.endswith(".c"):
                conn.execute(
                    "UPDATE integrations SET pieces_json = replace(pieces_json, ?, ?)",
                    (json.dumps(old), json.dumps(new)),
                )


def clang_args(entry: CompileEntry, worktree: Path, extra: list[str]) -> list[str]:
    """-I and -D of a compile entry (made absolute), then the target's own arguments."""
    out: list[str] = []
    argv = list(entry.argv)
    for i, arg in enumerate(argv):
        if arg in ("-I", "-D") and i + 1 < len(argv):
            arg = arg + argv[i + 1]
        if arg.startswith("-I") and len(arg) > 2:
            out.append("-I" + str((entry.directory / arg[2:]).resolve()))
        elif arg.startswith("-D") and len(arg) > 2:
            out.append(arg)
    return out + [a.replace("{worktree}", str(worktree)) for a in extra]


def _log(control: Path) -> list[dict[str, object]]:
    path = control / LOG
    if not path.is_file():
        return []
    return [json.loads(ln) for ln in path.read_text(encoding="utf-8").splitlines() if ln]


def symbol_map(entries: list[dict[str, object]]) -> dict[str, str]:
    """Old symbol name -> current name, following chains (a -> b -> c)."""
    out: dict[str, str] = {}
    for e in entries:
        if e["op"] != "symbol":
            continue
        old, new = str(e["old"]), str(e["new"])
        for k, v in out.items():
            if v == old:
                out[k] = new
        out.setdefault(old, new)
    return out


def file_moves(entries: list[dict[str, object]]) -> list[tuple[str, str]]:
    return [(str(e["old"]), str(e["new"])) for e in entries if e["op"] == "file"]


def moved_to(moves: list[tuple[str, str]], path: str) -> str:
    """Where a path recorded before some moves is now."""
    for old, new in moves:
        if path == old:
            path = new
    return path


def moved_from(moves: list[tuple[str, str]], path: str) -> str:
    """Where a current path was at the session's start."""
    for old, new in reversed(moves):
        if path == new:
            path = old
    return path


def rename_cli(control: Path, argv: list[str]) -> tuple[str, int]:
    """`./rename symbol OLD NEW | field STRUCT OLD NEW | var FUNC OLD NEW | file OLD NEW`."""
    spec = NamesSpec.load(control)
    usage = (
        "usage: ./rename symbol OLD NEW | field STRUCT OLD NEW | var FUNC OLD NEW | file OLD NEW"
    )
    if not argv or argv[0] not in ("symbol", "field", "var", "file"):
        return usage, 2
    op, args = argv[0], argv[1:]
    if (op in ("symbol", "file") and len(args) != 2) or (op in ("field", "var") and len(args) != 3):
        return usage, 2
    r = spec.renamer()
    entry: dict[str, object]
    try:
        if op == "file":
            own = Path(spec.session_file)
            if args[0] != spec.session_file and not (
                args[0].endswith(".h") and Path(args[0]).stem == own.stem
            ):
                raise RenameError(
                    f"only this session's file ({spec.session_file}) or its own header"
                    f" ({own.stem}.h) can move"
                )
            edits, skipped = r.file(args[0], args[1]), 0
            entry = {"op": op, "old": args[0], "new": args[1]}
            with (control / LOG).open("a", encoding="utf-8") as handle:
                for old, new in r.moves[1:]:  # the header that moved with it
                    handle.write(
                        json.dumps({"op": op, "old": old, "new": new, "files": [new]}) + "\n"
                    )
            if r.session_file != spec.session_file:
                spec.session_file = r.session_file
                spec.save(control)
        elif op == "symbol":
            if args[0] in set(spec.frozen):
                raise RenameError(
                    f"{args[0]} is still used by code waiting to be integrated; leave it for now"
                )
            edits, skipped = r.symbol(args[0], args[1]), 0
            entry = {"op": op, "old": args[0], "new": args[1]}
        elif op == "field":
            edits, skipped = r.field(*args)
            entry = {"op": op, "struct": args[0], "old": args[1], "new": args[2]}
        else:
            edits, skipped = r.var(*args)
            entry = {"op": op, "func": args[0], "old": args[1], "new": args[2]}
    except RenameError as exc:
        return f"REFUSED: {exc}", 1
    entry["files"] = [e.path for e in edits]
    with (control / LOG).open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry) + "\n")
    total = sum(e.count for e in edits)
    where = ", ".join(f"{e.path} ({e.count})" for e in edits[:8])
    more = f" and {len(edits) - 8} more files" if len(edits) > 8 else ""
    note = (
        f"\nWARNING: {skipped} reference(s) sit inside macro expansions and were not renamed;"
        " ./check or the final build will show them."
        if skipped
        else ""
    )
    return f"renamed {args[-2]} -> {args[-1]}: {total} reference(s) in {where}{more}{note}", 0


def base_headers(spec: NamesSpec, control: Path, dirs: list[str] | None = None) -> Path:
    """The include directories as they were at the session's start, extracted once: a file's
    starting text compiles against these, not against headers the session renamed or moved."""
    tree = control / "base_tree"
    if not tree.is_dir():
        part = control / "base_tree.part"
        shutil.rmtree(part, ignore_errors=True)
        part.mkdir(parents=True)
        dirs = dirs or spec.renamer()._include_dirs()
        listed = subprocess.run(
            ["git", "-C", spec.worktree, "ls-tree", "-r", "--name-only", spec.base, "--", *dirs],
            capture_output=True,
            text=True,
            timeout=120,
        ).stdout.split("\n")
        # headers only: an include directory can also hold megabytes of data
        paths = [p for p in listed if p.rsplit(".", 1)[-1] in HEADER_EXTS]
        if paths:
            blobs = subprocess.run(
                ["git", "-C", spec.worktree, "cat-file", "--batch"],
                input="".join(f"{spec.base}:{p}\n" for p in paths).encode(),
                capture_output=True,
                timeout=300,
                check=True,
            ).stdout
            at = 0
            for p in paths:
                header_end = blobs.index(b"\n", at)
                size = int(blobs[at:header_end].split()[2])
                body = blobs[header_end + 1 : header_end + 1 + size]
                at = header_end + 1 + size + 1
                dest = part / p
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(body)
        part.rename(tree)
    return tree


def _object(
    spec: NamesSpec,
    text: str,
    work: Path,
    name: str,
    headers: Path | None = None,
    entry: CompileEntry | None = None,
) -> tuple[Path | None, str]:
    """Compile `text`; with `headers`, include paths into the worktree point there instead."""
    work.mkdir(parents=True, exist_ok=True)
    src = work / name
    src.write_text(text, encoding="utf-8", errors="surrogateescape")
    entry = entry or CompileSpec.model_validate(spec.compile).entry()
    if headers is not None:
        wt = spec.worktree.rstrip("/") + "/"
        swapped = []
        for arg in entry.argv:
            flag = next((f for f in ("-I", "-isystem", "-iquote") if arg.startswith(f)), None)
            if flag is not None:
                full = os.path.normpath(os.path.join(entry.directory, arg[len(flag) :]))
                inside = full[len(wt) :] if full.startswith(wt) else ""
                # a typing session extracts the whole tree, so the root itself swaps too
                root = bool(spec.port_config) and full == wt.rstrip("/")
                if (inside or root) and (headers / inside).is_dir():
                    arg = f"{flag}{headers / inside}"
            swapped.append(arg)
        entry = dataclasses.replace(entry, argv=tuple(swapped))
    result = compile_candidate(
        entry,
        ToolchainRunner.from_spec(spec.toolchain_exec),
        src,
        src.with_suffix(".o"),
        spec.timeout,
    )
    return (src.with_suffix(".o") if result.ok else None), " | ".join(result.errors[:4])


def _compare(
    spec: NamesSpec,
    control: Path,
    rel: str,
    base_rel: str,
    name: str,
    base_tree: Path,
    renames: dict[str, str],
    entry: CompileEntry | None = None,
) -> tuple[list[str], str | None]:
    """(problems, a fatal error) for one C file: its object now against the one its text and
    headers at the session's start compile to."""
    wt = Path(spec.worktree)
    base_obj = control / "base" / name.replace(".c", ".o")
    shared = Path(spec.base_cache) / spec.base / base_obj.name if spec.base_cache else None
    if shared is not None and shared.is_file() and not base_obj.is_file():
        base_obj.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(shared, base_obj)
    if not base_obj.is_file():
        base_text = subprocess.run(
            ["git", "-C", str(wt), "show", f"{spec.base}:{base_rel}"],
            capture_output=True,
            text=True,
            errors="surrogateescape",
            timeout=60,
        ).stdout
        obj, err = _object(spec, base_text, control / "base", name, base_tree, entry)
        if obj is None:
            return [], f"ERROR: {rel} did not compile at the session's start: {err}"
        if shared is not None:
            shared.parent.mkdir(parents=True, exist_ok=True)
            part = shared.with_name(f"{shared.name}.{control.name}.part")
            shutil.copyfile(obj, part)
            part.replace(shared)  # atomic: other sessions read it while this one writes
    now_text = (wt / rel).read_text(encoding="utf-8", errors="surrogateescape")
    obj, err = _object(spec, now_text, control / "now", name, entry=entry)
    if obj is None:
        return [f"{rel}: does not compile: {err}"], None
    return [f"{rel}: {d}" for d in differences(base_obj, obj, renames)], None


def session_sites(spec: NamesSpec) -> list[types64.Site]:
    """The 64-bit pointer sites clang reports when compiling the session's file now."""
    config = types64.PortConfig.load(Path(spec.port_config))
    found = types64.scan_files(config, Path(spec.worktree), [spec.session_file])
    return sorted(found[spec.session_file][0])


def _site_lines(sites: list[types64.Site]) -> str:
    lines = [f"{s.file}:{s.line}: {s.message}" for s in sites[:SHOWN_SITES]]
    if len(sites) > SHOWN_SITES:
        lines.append(f"... and {len(sites) - SHOWN_SITES} more")
    return "\n".join(lines)


def check_types(spec: NamesSpec, control: Path) -> tuple[str, int]:
    """./check of a typing session: the session file and every C file that includes a changed
    header compile to the same objects as at the start; then the sites still left."""
    wt = Path(spec.worktree)
    files, refused = types64.files_to_check(wt, spec.session_file, spec.base)
    if refused:
        return "REFUSED: undo these changes:\n" + "\n".join(refused[:12]), 1
    if len(files) > spec.max_includers:
        return (
            f"REFUSED: {len(files)} C files include the changed headers"
            f" (limit {spec.max_includers});"
            " undo the widely included header's change and leave its sites."
        ), 1
    started = time.monotonic()
    db = CompileDB.load(Path(spec.compile_db), wt)
    base_tree = base_headers(spec, control, ["."])
    entries: dict[str, CompileEntry | None] = {spec.session_file: None}
    unbuilt = []
    for rel in files[1:]:
        try:
            entries[rel] = db.entry(rel)
        except CompileDBError:
            unbuilt.append(rel)

    failed = threading.Event()  # one changed object settles it: skip the rest

    def one(rel: str) -> tuple[list[str], str | None]:
        if failed.is_set():
            return [], None
        name = rel.replace("/", "__")
        found = _compare(spec, control, rel, rel, name, base_tree, {}, entries[rel])
        if found[0]:
            failed.set()
        return found

    own = one(spec.session_file)  # first: most changes show here
    if own[1]:
        return own[1], 1
    with ThreadPoolExecutor(CHECK_JOBS) as pool:
        rest = [rel for rel in entries if rel != spec.session_file]
        results = {spec.session_file: own, **dict(zip(rest, pool.map(one, rest), strict=True))}
    # an includer that never compiled on its own is left to the full build, and said so
    unbuilt += [rel for rel, (_, f) in results.items() if f]
    problems = [p for ps, _ in results.values() for p in ps]
    if problems:
        return "CHANGED: the code is no longer identical:\n" + "\n".join(problems[:12]), 1
    done = len(entries) - sum(1 for _, f in results.values() if f)
    tail = f" ({len(unbuilt)} includers are left to the full build)" if unbuilt else ""
    sites = session_sites(spec)
    what = types64.PortConfig.load(Path(spec.port_config)).kind.site
    return (
        f"OK: {done} file(s) compile to identical code{tail}"
        f" in {time.monotonic() - started:.0f}s\n"
        f"{len(sites)} {what}(s) left:\n{_site_lines(sites)}"
    ).rstrip(), 0


def check_cli(control: Path) -> tuple[str, int]:
    """./check: the session file and touched C files compile to the same objects as at the
    start, modulo the renames."""
    spec = NamesSpec.load(control)
    if spec.port_config:
        return check_types(spec, control)
    entries = _log(control)
    renames = symbol_map(entries)
    moves = file_moves(entries)
    touched = [spec.session_file]
    for e in entries:
        files = e.get("files")
        for f in files if isinstance(files, list) else []:
            cur = moved_to(moves, str(f))
            if cur.endswith(".c") and cur not in touched:
                touched.append(cur)
    base_tree = base_headers(spec, control)

    def one(i: int, rel: str) -> tuple[list[str], str | None]:
        name = f"f{i}_{Path(rel).name}"
        return _compare(spec, control, rel, moved_from(moves, rel), name, base_tree, renames)

    with ThreadPoolExecutor(CHECK_JOBS) as pool:
        results = list(pool.map(lambda a: one(*a), enumerate(touched[:MAX_COMPILED])))
    fatal = next((f for _, f in results if f), None)
    if fatal:
        return fatal, 1
    problems = [p for ps, _ in results for p in ps]
    left = len(touched) - MAX_COMPILED
    tail = f" ({left} more touched files are left to the final build)" if left > 0 else ""
    if problems:
        return "CHANGED: the code is no longer identical:\n" + "\n".join(problems[:12]), 1
    return f"OK: {min(len(touched), MAX_COMPILED)} file(s) compile to identical code{tail}", 0


# --- the session -------------------------------------------------------------------------


def _git(wt: Path, *args: str) -> str:
    out = subprocess.run(["git", "-C", str(wt), *args], capture_output=True, text=True, timeout=300)
    if out.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)}: {out.stderr.strip()}")
    return out.stdout.strip()


def _task_md(rel: str, functions: list[str], max_checks: int) -> str:
    listing = ", ".join(functions[:80]) + (" ..." if len(functions) > 80 else "")
    return (
        f"# Task: make {rel} readable\n\n"
        f"The file is {rel} in the repo at the path in names.txt. It defines: {listing}.\n\n"
        "Name what the evidence supports (functions, types, fields, parameters, locals),"
        " replace literals with named constants, and add one-line comments where they help."
        " Every identifier change goes through ./rename. Run ./check after editing constants"
        f" and before you finish (at most {max_checks} runs). Last, give the file a descriptive"
        " path with ./rename file if its purpose is clear. Then write SUMMARY.json.\n"
    )


def _types_task_md(
    rel: str, sites: list[types64.Site], max_checks: int, check: types64.Check = types64.POINTERS
) -> str:
    return (
        f"# Task: {check.goal.format(rel=rel)}\n\n"
        f"The file is {rel} in the repo at the path in names.txt. A 64-bit host compile of it"
        f" reports {len(sites)} site(s):\n\n```\n{_site_lines(sites)}\n```\n\n"
        "Retype declarations in this file and in headers until the sites are gone or you can"
        f" say why they must stay. Run ./check often (at most {max_checks} runs; it lists the"
        " sites left). Then write SUMMARY.json.\n"
    )


def build_problems(s: Session, worktree: Path, say: object) -> list[str]:
    """Build every version in `worktree`; the problems (empty when every hash matches)."""
    log = say if callable(say) else print
    for v in s.target.versions():
        log(f"names: building {v}")
        try:
            rom = s.target.build(worktree, v)
        except Exception as exc:
            text = str(exc)
            errors = [
                ln.strip()
                for ln in text.splitlines()
                if re.search(r"error|Undefined|undefined|redeclared|FAILED:|^#\s", ln)
            ]
            return [f"{v}: " + (" | ".join(errors[-8:]) or text[-600:])[:1200]]
        if sha1_file(rom) != s.target.expected_sha1(v):
            return [f"{v}: sha1 mismatch"]
    return []


def run_session(
    s: Session,
    conn: sqlite3.Connection,
    worktree: Path,
    rel: str,
    model: str,
    effort: str,
    log: object,
    max_turns: int = 300,
    timeout_sec: float = 5400,
    full_build: bool = True,
    port_config: Path | None = None,
    max_includers: int = MAX_INCLUDERS,
) -> dict[str, object]:
    """One agent session on `rel`: naming it, or with `port_config` typing its pointers."""
    from rematch.context import CONTEXT_VERSION
    from rematch.worker.attempt import (
        AttemptSpec,
        _run_segments,
        deny_roots,
        finish_run,
        now,
        run_config,
        start_run,
    )
    from rematch.worker.invoke import InvokeConfig
    from rematch.worker.sandbox import FunctionRecord

    say = log if callable(log) else print
    if _git(worktree, "status", "--porcelain", "--untracked-files=no"):
        raise RuntimeError(f"{worktree} has uncommitted changes")
    base = _git(worktree, "rev-parse", "HEAD")
    build = s.definition.require(s.definition.build_info, "build")
    version = s.target.versions()[0]
    db_path = s.definition.build_dir(worktree, version) / build.compile_commands
    db = CompileDB.load(db_path, worktree)
    entry = db.c_entry_near(rel)  # a file newer than the worktree's build borrows a sibling's
    check = types64.PortConfig.load(port_config).kind if port_config else types64.POINTERS
    kind = check.task_kind if port_config else "tu_names"
    label = check.label if port_config else "names"
    version_ = (
        {
            "tu_types64": TYPES_PROMPT_VERSION,
            "tu_calls64": CALLS_PROMPT_VERSION,
            "tu_decls64": DECLS_PROMPT_VERSION,
            "tu_views64": VIEWS_PROMPT_VERSION,
            "tu_returns64": RETURNS_PROMPT_VERSION,
        }[kind]
        if port_config
        else PROMPT_VERSION
    )
    spec = NamesSpec(
        worktree=str(worktree),
        session_file=rel,
        base=base,
        compile=CompileSpec.of(entry).model_dump(),
        toolchain_exec=s.settings.toolchain_exec,
        timeout=s.settings.piece_compile_timeout_sec,
        clang_args=clang_args(entry, worktree, s.definition.naming.clang_args),
        text_files=[s.definition.link_order.file] if s.definition.link_order else [],
        frozen=[] if port_config else frozen_names(conn),
        template_globs=list(s.definition.naming.template_globs),
        port_config=str(port_config.resolve()) if port_config else "",
        compile_db=str(db_path) if port_config else "",
        base_cache=str(s.settings.rematch_workdir.expanduser() / "types64_base")
        if port_config
        else "",
        max_includers=max_includers,
    )
    sites = session_sites(spec) if port_config else []
    if port_config and not sites:
        say(f"{label} {rel}: no sites")
        return {"file": rel, "outcome": "skip", "detail": "no sites", "cost": 0.0, "moves": []}
    run_id = start_run(conn, "live", run_config(s, model, effort, {kind: rel}), None)
    with conn:
        cur = conn.execute(
            "INSERT INTO attempts (run_id, function_id, task_kind, model, effort, escalation,"
            " prompt_version, context_version, started_at) VALUES (?, NULL, 'naming', ?, ?, 0,"
            " ?, ?, ?)",
            (run_id, model, effort, version_, CONTEXT_VERSION, now()),
        )
    attempt_id = int(cur.lastrowid or 0)
    sandbox = s.settings.rematch_workdir.expanduser() / kind / str(attempt_id)
    control = s.settings.rematch_workdir.expanduser() / f"{kind}_control" / str(attempt_id)
    for d in (sandbox, control):
        shutil.rmtree(d, ignore_errors=True)
        d.mkdir(parents=True)
    spec.save(control)
    from rematch.inventory.c_parser import parse_c_functions

    text = (worktree / rel).read_text(encoding="utf-8", errors="replace")
    functions = [f.name for f in parse_c_functions(text)]
    rematch_bin = Path(sys.executable).parent / "rematch"
    scripts = [("check", "names-check", "")]
    if not port_config:
        scripts.append(("rename", "names-rename", ' "$@"'))
    for name, sub, extra in scripts:
        script = sandbox / name
        script.write_text(
            f'#!/bin/sh\nexec "{rematch_bin}" {sub} --control "{control}"{extra}\n',
            encoding="utf-8",
        )
        script.chmod(0o755)
    (sandbox / "names.txt").write_text(f"{worktree / rel}\n", encoding="utf-8")
    task = _types_task_md(rel, sites, 30, check) if port_config else _task_md(rel, functions, 30)
    (sandbox / "TASK.md").write_text(task, encoding="utf-8")
    (sandbox / "NOTES.md").write_text("", encoding="utf-8")
    (sandbox / "SUMMARY.json").write_text("{}\n", encoding="utf-8")
    system = control / "system.md"
    system.write_text(
        prompts.render(
            f"{kind}.md", target_intro=s.definition.worker.intro, file=str(worktree / rel)
        ),
        encoding="utf-8",
    )
    target = f"//{str((worktree / rel).resolve()).lstrip('/')}"
    editable = [f"Edit({target})"]
    commands = ["Bash(./check)"]
    if port_config:
        root = str(worktree.resolve()).lstrip("/")
        editable += [f"Edit(//{root}/**/*.h)", f"Edit(//{root}/**/*.c)"]  # callers, definers
    else:
        commands.insert(0, "Bash(./rename:*)")
    cfg = InvokeConfig(
        claude_bin=s.settings.claude_bin,
        model=model,
        effort=effort,
        auth_mode=s.settings.worker_auth_mode,
        max_turns=max_turns,
        timeout_sec=timeout_sec,
        max_budget_usd=s.settings.max_budget_usd_per_attempt * 10,
        system_prompt_file=system,
        deny_read_roots=deny_roots(s),
        api_key=s.settings.anthropic_api_key.get_secret_value(),
        tools="Read,Edit,Write,Bash,Grep,Glob",
        allowed_tools=(
            "Read",
            "Grep",
            "Glob",
            *editable,
            "Edit(NOTES.md)",
            "Write(NOTES.md)",
            "Edit(SUMMARY.json)",
            "Write(SUMMARY.json)",
            *commands,
        ),
    )
    stream = s.settings.rematch_var / "logs" / str(run_id) / f"{attempt_id}.jsonl"
    fake = FunctionRecord(0, rel, 0, "", rel, "c", "thumb", False)
    attempt = AttemptSpec(run_id, "live", fake, None, model, effort, system)  # type: ignore[arg-type]
    _, totals = _run_segments(cfg, sandbox, stream, attempt, say)

    # the gate: identical objects, then every version's hash
    changed = _git(worktree, "status", "--porcelain", "--untracked-files=no")
    outcome, detail = "nonmatch", ""
    entries = _log(control)
    left = len(sites)
    if not changed:
        detail = "no changes"
    else:
        message, code = check_cli(control)
        detail = message.splitlines()[0]
        if code == 0 and port_config:
            left = len(session_sites(spec))
            if left >= len(sites):
                code, detail = 1, f"no site removed ({len(sites)} -> {left})"
        if code == 0 and not full_build:
            outcome = "match"  # the caller builds after the last file
        elif code == 0:
            problems = build_problems(s, worktree, say)
            if problems:
                detail = "build: " + " | ".join(problems)
            else:
                outcome = "match"
    if outcome == "match":
        summary = (sandbox / "SUMMARY.json").read_text(encoding="utf-8", errors="replace")
        body = "\n".join(
            f"{e['op']} {e.get('struct') or e.get('func') or ''} {e['old']} -> {e['new']}".replace(
                "  ", " "
            )
            for e in entries
        )
        counts = f"{len(sites)} -> {left} {check.site}s"
        if port_config:
            body = counts
        _git(worktree, "add", "-A")
        message = body or "constants and comments"
        _git(worktree, "commit", "-q", "-m", f"{label}: {rel}", "-m", message)
        done = counts if port_config else f"{len(entries)} renames"
        detail = f"committed {_git(worktree, 'rev-parse', '--short', 'HEAD')}: {done}"
        (control / "summary.json").write_text(summary, encoding="utf-8")
    else:
        _git(worktree, "reset", "-q", "--hard", base)
    shutil.rmtree(control / "base_tree", ignore_errors=True)
    with conn:
        conn.execute(
            "UPDATE attempts SET ended_at = ?, outcome = ?, num_turns = ?, input_tokens = ?,"
            " output_tokens = ?, cache_read_tokens = ?, cost_usd = ?, sandbox_path = ?,"
            " transcript_path = ? WHERE id = ?",
            (
                now(),
                outcome,
                totals.turns,
                totals.input_tokens,
                totals.output_tokens,
                totals.cache_read_tokens,
                totals.cost_usd,
                str(sandbox),
                str(stream),
                attempt_id,
            ),
        )
    finish_run(conn, run_id, notes=f"{kind} {rel}: {detail}")
    say(f"{label} {rel} ({model}:{effort}): {outcome}, {detail}, ${totals.cost_usd:.2f}")
    return {
        "file": rel,
        "outcome": outcome,
        "detail": detail,
        "renames": len(entries),
        "sites_before": len(sites),
        "sites_after": left,
        "moves": file_moves(entries),
        "cost": totals.cost_usd,
        "attempt": attempt_id,
        "argv": shlex.join([model, effort]),
    }
