"""Headers as rematch/live has them (SPEC §10, prototype overrides).

Integration may change a header: a rematch:protos block replaces a placeholder prototype.
Every compile that depends on headers (worker contexts, piece, types and data checks) then
reads the header directories named in target.toml `[build] header_dirs` from a copy of
rematch/live's committed tree, never from the working tree a batch may be writing. A piece
whose own overrides haven't landed yet compiles against a copy with its edits applied.
"""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import subprocess
import tarfile
import tempfile
from pathlib import Path

from rematch.context.protos import replace_declarations
from rematch.session import Session
from rematch.toolchain.compile import compile_candidate
from rematch.toolchain.compile_db import CompileEntry
from rematch.toolchain.runner import ToolchainRunner
from rematch.worker.task import CompileSpec

LIVE_REF = "rematch/live"


def _dirs(s: Session) -> list[str]:
    build = s.definition.build_info
    return list(build.header_dirs) if build else []


def header_moves(live: Path) -> list[tuple[str, str]]:
    """Headers the naming pass moved, oldest first (`file OLD.h -> NEW.h` lines of `names:`
    commits on rematch/live)."""
    out = subprocess.run(
        ["git", "-C", str(live), "log", "--reverse", "--format=%b", "--grep=^names: ", LIVE_REF],
        capture_output=True,
        text=True,
        timeout=120,
    ).stdout
    moves = []
    for line in out.splitlines():
        if line.startswith("file ") and " -> " in line and line.endswith(".h"):
            old, new = line[len("file ") :].split(" -> ", 1)
            moves.append((old.strip(), new.strip()))
    return moves


def symbol_renames(live: Path, since: str | None = None) -> list[tuple[str, str]]:
    """File-scope names the naming pass changed, oldest first (`symbol OLD -> NEW` lines of
    `names:` commits on rematch/live); with `since` (a timestamp), only the commits that
    landed after it. A text written after a rename must not see it again: a session's log
    also lists renames it undid, a swap through a temporary name say, which would swap back."""
    after = [f"--since={since}"] if since else []
    out = subprocess.run(
        [
            "git",
            "-C",
            str(live),
            "log",
            "--reverse",
            *after,
            "--format=%b",
            "--grep=^names: ",
            LIVE_REF,
        ],
        capture_output=True,
        text=True,
        timeout=120,
    ).stdout
    pairs = []
    for line in out.splitlines():
        if line.startswith("symbol ") and " -> " in line:
            old, new = line[len("symbol ") :].split(" -> ", 1)
            if old.strip() and new.strip():
                pairs.append((old.strip(), new.strip()))
    return pairs


def apply_renames(text: str, renames: list[tuple[str, str]]) -> str:
    """Stored sources and assembly rendered from the original TU name symbols as they were:
    apply the naming pass's renames, in order, to whole identifiers (not after `.` or `->`)."""
    for old, new in renames:
        if old in text:
            text = re.sub(rf"(?<![\w$.])(?<!->){re.escape(old)}(?![\w$])", new, text)
    return text


def rename_aliases(renames: list[tuple[str, str]]) -> dict[str, str]:
    """Current name -> the original name, for comparing against the original objects."""
    origin: dict[str, str] = {}
    for old, new in renames:
        origin[new] = origin.pop(old, old)
    return origin


def respell_includes(
    text: str, moves: list[tuple[str, str]], dirs: list[str], root: Path | None = None
) -> str:
    """`#include "old.h"` -> the header's current name, following every header move in order.
    With `root`, an include of a header that exists there stays as it is: a session's log also
    lists the moves it undid, so a source already using the current name must not follow them."""

    def respell(m: re.Match[str]) -> str:
        name = m.group(2)
        if root is not None and any((root / d / name).is_file() for d in dirs):
            return m.group(0)
        for old, new in moves:
            d = next((d for d in dirs if old.startswith(d + "/") and new.startswith(d + "/")), None)
            if d is not None and name == old[len(d) + 1 :]:
                name = new[len(d) + 1 :]
        return m.group(1) + name + m.group(3)

    return re.sub(r'^(\s*#\s*include\s*")([^"]+)(")', respell, text, flags=re.M)


def forward_moved_headers(live: Path, root: Path, dirs: list[str]) -> None:
    """In a header snapshot, a one-line header at each moved header's old path that includes
    it from the new one: matched sources and context stubs still name the old headers."""
    final: dict[str, str] = {}
    for old, new in header_moves(live):
        for k, v in final.items():
            if v == old:
                final[k] = new
        final.setdefault(old, new)
    for old, new in final.items():
        d = next((d for d in dirs if old.startswith(d + "/") and new.startswith(d + "/")), None)
        if d is None or (root / old).exists() or not (root / new).exists():
            continue
        (root / old).parent.mkdir(parents=True, exist_ok=True)
        (root / old).write_text(f'#include "{new[len(d) + 1 :]}"\n', encoding="utf-8")


def committed_headers(s: Session) -> Path | None:
    """A directory holding the header dirs of rematch/live's last commit (cached by tree), or
    None when the target names no header dirs or has no live worktree."""
    dirs, live = _dirs(s), s.settings.live_worktree
    if not dirs or live is None or not (live / ".git").exists():
        return None
    trees = []
    for d in dirs:
        out = subprocess.run(
            ["git", "-C", str(live), "rev-parse", f"{LIVE_REF}:{d}"],
            capture_output=True,
            text=True,
            timeout=60,
        )
        if out.returncode != 0:
            return None
        trees.append(out.stdout.strip())
    key = hashlib.sha256("\n".join(trees).encode()).hexdigest()[:16]
    root = s.settings.rematch_workdir.expanduser() / "headers"
    dest = root / key
    if dest.is_dir():
        return dest
    root.mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(dir=root, prefix=".tmp-"))
    archive = subprocess.run(
        ["git", "-C", str(live), "archive", "--format=tar", LIVE_REF, *dirs],
        capture_output=True,
        timeout=300,
        check=True,
    )
    tar_path = tmp / ".headers.tar"
    tar_path.write_bytes(archive.stdout)
    with tarfile.open(tar_path) as tar:
        tar.extractall(tmp, filter="data")
    tar_path.unlink()
    forward_moved_headers(live, tmp, dirs)
    try:
        tmp.rename(dest)
    except OSError:  # another thread extracted the same tree first
        shutil.rmtree(tmp, ignore_errors=True)
    return dest


def header_edits(base: Path, dirs: list[str], overrides: dict[str, str]) -> dict[str, str]:
    """Header path (relative to the repo) -> new text, for every header under `base` that
    declares an overridden function with a different prototype."""
    edits: dict[str, str] = {}
    if not overrides:
        return edits
    for d in dirs:
        for path in sorted((base / d).rglob("*.h")):
            rel = path.relative_to(base).as_posix()
            text = original = path.read_text(encoding="utf-8", errors="replace")
            for name, decl in overrides.items():
                if name in text:
                    text = replace_declarations(text, name, decl) or text
            if text != original:
                edits[rel] = text
    return edits


def with_edits(base: Path, edits: dict[str, str]) -> Path:
    """A copy of `base` with `edits` applied (cached by content)."""
    if not edits:
        return base
    key = hashlib.sha256(json.dumps([base.name, sorted(edits.items())]).encode()).hexdigest()[:16]
    dest = base.parent / f"{base.name}-{key}"
    if dest.is_dir():
        return dest
    tmp = Path(tempfile.mkdtemp(dir=base.parent, prefix=".tmp-"))
    shutil.copytree(base, tmp, dirs_exist_ok=True)
    for rel, text in edits.items():
        (tmp / rel).write_text(text, encoding="utf-8")
    try:
        tmp.rename(dest)
    except OSError:
        shutil.rmtree(tmp, ignore_errors=True)
    return dest


def rewrite_includes(
    argv: list[str], directory: Path, worktree: Path, headers: Path, dirs: list[str]
) -> list[str]:
    """`argv` with every -I that resolves to `worktree/<dir>` pointed at `headers/<dir>`."""
    targets = {(worktree / d).resolve(): (headers / d) for d in dirs}
    out: list[str] = []
    take_next = False
    for arg in argv:
        if take_next:
            hit = targets.get((directory / arg).resolve())
            out.append(str(hit) if hit else arg)
            take_next = False
            continue
        if arg == "-I":
            take_next = True
            out.append(arg)
            continue
        if arg.startswith("-I") and len(arg) > 2:
            hit = targets.get((directory / arg[2:]).resolve())
            out.append(f"-I{hit}" if hit else arg)
            continue
        out.append(arg)
    return out


def compile_spec(s: Session, entry: CompileEntry, headers: Path | None) -> dict[str, object]:
    """The compile entry as a CompileSpec dict, its header -I flags pointed at `headers`."""
    spec = CompileSpec.of(entry)
    if headers is not None:
        argv = rewrite_includes(spec.argv, Path(spec.directory), s.worktree, headers, _dirs(s))
        spec = spec.model_copy(update={"argv": argv})
    return spec.model_dump()


INCLUDERS_PER_HEADER = 2  # a header error shows in any includer; users are all compiled
MAX_DEPENDENT_COMPILES = 40


def _live_grep(live: Path, args: list[str]) -> list[str]:
    out = subprocess.run(
        ["git", "-C", str(live), "grep", "-l", *args, LIVE_REF, "--", "*.c"],
        capture_output=True,
        text=True,
        timeout=120,
    )
    return sorted(ln.split(":", 1)[1] for ln in out.stdout.splitlines() if ":" in ln)


def live_text(live: Path, path: str) -> str:
    out = subprocess.run(
        ["git", "-C", str(live), "show", f"{LIVE_REF}:{path}"],
        capture_output=True,
        text=True,
        timeout=60,
    )
    return out.stdout


def c_users(
    s: Session, names: list[str], limit: int = MAX_DEPENDENT_COMPILES
) -> dict[str, list[str]]:
    """name -> rematch/live C files naming it: a call, a declaration or a function-pointer
    table entry, each compiled against the header's prototype."""
    live = s.settings.live_worktree
    out: dict[str, list[str]] = {}
    if live is None or not (live / ".git").exists():
        return out
    total = 0
    for name in names:
        files = _live_grep(
            live, ["-E", "-e", rf"(^|[^A-Za-z0-9_$]){re.escape(name)}([^A-Za-z0-9_$]|$)"]
        )
        if files and total < limit:
            out[name] = files[: limit - total]
            total += len(out[name])
    return out


def relabel(errors: tuple[str, ...], scratch: Path, path: str) -> str:
    """Compile errors of a scratch copy, reported against the repo path it copies."""
    kept = [e for e in errors if not e.startswith("Errors caused tool to abort")]
    return " | ".join(re.sub(rf"^.*{re.escape(scratch.name)}:", f"{path}:", e) for e in kept[:3])


def dependents(
    s: Session, overrides: dict[str, str], edited: list[str], skip: set[str]
) -> list[str]:
    """rematch/live C files an override can break: every file naming an overridden function,
    then a few includers of each edited header (a header that no longer parses fails in any)."""
    live = s.settings.live_worktree
    if live is None:
        return []
    users = c_users(s, list(overrides), limit=10**6)
    out = sorted({f for files in users.values() for f in files} - skip)
    for header in edited:
        rel = next((header[len(d) + 1 :] for d in _dirs(s) if header.startswith(d + "/")), header)
        includers = _live_grep(live, ["-F", "-e", f'#include "{rel}"'])
        out += [f for f in includers if f not in skip and f not in out][:INCLUDERS_PER_HEADER]
    return out[:MAX_DEPENDENT_COMPILES]


def override_problems(
    s: Session,
    template: CompileEntry,
    overrides: dict[str, str],
    skip: set[str],
    work: Path,
) -> list[str]:
    """Compile errors the overrides' header edits cause in other C files on rematch/live.
    `template` is a C compile entry of the target; `skip` names the files the step replaces."""
    base = committed_headers(s)
    live = s.settings.live_worktree
    if base is None or live is None or not overrides:
        return []
    edits = header_edits(base, _dirs(s), overrides)
    if not edits:
        return []
    headers = with_edits(base, edits)
    entry = CompileSpec.model_validate(compile_spec(s, template, headers)).entry()
    before = CompileSpec.model_validate(compile_spec(s, template, base)).entry()
    runner = ToolchainRunner.from_spec(s.settings.toolchain_exec)
    work.mkdir(parents=True, exist_ok=True)
    problems: list[str] = []
    timeout = s.settings.piece_compile_timeout_sec
    for i, path in enumerate(dependents(s, overrides, sorted(edits), skip)):
        src = work / f"dep{i}_{Path(path).name}"
        src.write_text(live_text(live, path), encoding="utf-8")
        result = compile_candidate(entry, runner, src, src.with_suffix(".o"), timeout)
        if not result.ok:
            problems.append(relabel(result.errors, src, path))
            continue
        changed = code_change(before, runner, src, src.with_suffix(".o"), timeout)
        if changed:
            problems.append(f"{path}: the new prototype changes its code ({changed})")
    return problems


def code_change(
    entry: CompileEntry, runner: ToolchainRunner, src: Path, after: Path, timeout: float
) -> str | None:
    """How `after` (src compiled against edited headers) differs from src compiled with
    `entry` (the committed headers); None if the code is identical."""
    from rematch.naming.objcheck import differences

    base = src.with_name(src.stem + ".base.o")
    result = compile_candidate(entry, runner, src, base, timeout)
    if not result.ok:
        return None  # it doesn't compile against the committed headers either: not ours
    diffs = differences(base, after, {})
    return "; ".join(diffs[:2]) if diffs else None
