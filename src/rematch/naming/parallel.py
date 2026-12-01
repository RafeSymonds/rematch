"""The naming pass over many files at once (SPEC §16.5).

Sessions run side by side, each in its own worktree from a pool, starting from the live
worktree's current HEAD. A finished session's commit is cherry-picked onto the live worktree
under the integration lock; every few picks, every version is built there and must match its
hash. A failing build is narrowed down by re-picking that batch one session at a time, and the
sessions that break it are dropped. A pick that conflicts (another session touched the same
lines meanwhile) is dropped and the file goes back in the queue once.
"""

from __future__ import annotations

import json
import os
import queue
import re
import shlex
import sqlite3
import subprocess
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path

from rematch.db import store
from rematch.integrate.run import _lock, copy_untracked, current_pieces
from rematch.naming.rename import _token
from rematch.naming.session import build_problems, record_moves, run_session
from rematch.session import Session

Log = Callable[[str], None]
_PLACEHOLDER_DEF = re.compile(r"^[A-Za-z_][^;\n]*[ *]\w+_[0-9A-F]{8}\([^;]*\)\s*\{", re.M)


def _git(wt: Path, *args: str, check: bool = True) -> str:
    out = subprocess.run(["git", "-C", str(wt), *args], capture_output=True, text=True, timeout=600)
    if check and out.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)}: {out.stderr.strip()}")
    return out.stdout.strip()


def busy_files(conn: sqlite3.Connection) -> set[str]:
    """C pieces of TUs that still have matched functions to integrate: integration rewrites
    them, so they wait."""
    tus = [
        r[0]
        for r in conn.execute("SELECT DISTINCT tu_path FROM functions WHERE status = 'matched'")
    ]
    return {p for tu in tus for p in current_pieces(conn, tu) if p.endswith(".c")}


def placeholder_files(wt: Path) -> list[str]:
    """Tracked C files defining functions with address names, fewest first."""
    files = _git(wt, "ls-files", "*.c").split()
    counted = []
    for rel in files:
        n = len(_PLACEHOLDER_DEF.findall((wt / rel).read_text(encoding="utf-8", errors="replace")))
        if n:
            counted.append((n, rel))
    return [rel for _, rel in sorted(counted)]


def borrow_compile_db(live: Path, wt: Path, build_dir: Path, src: Path, dest: Path) -> None:
    """The live worktree's compile database, pointed at `wt`'s sources: every path into the
    live tree outside its build directory is re-rooted in `wt`, while generated files and
    the compiler's working directory stay the live build's. Saves each session worktree a
    full build of its own (and the memory six at once need)."""
    root = (live / build_dir.relative_to(live).parts[0]).as_posix()
    live_s, wt_s = live.as_posix(), wt.as_posix()

    def reroot(token: str, directory: str) -> str:
        flag = next((f for f in ("-I", "-isystem", "-iquote") if token.startswith(f)), "")
        path = token[len(flag) :]
        if not path or path.startswith("-"):
            return token
        full = os.path.normpath(os.path.join(directory, path))
        if full.startswith(live_s + "/") and not full.startswith(root + "/"):
            return flag + wt_s + full[len(live_s) :]
        return token

    entries = json.loads(src.read_text(encoding="utf-8"))
    for e in entries:
        d = e["directory"]
        argv = e.get("arguments") or shlex.split(e["command"])
        e["arguments"] = [reroot(t, d) for t in argv]
        e.pop("command", None)
        e["file"] = reroot(e["file"], d)
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(json.dumps(entries), encoding="utf-8")


def named_files(wt: Path, label: str = "names") -> set[str]:
    """Files a naming session already landed: the subjects of `names:` commits and the paths
    their `file OLD -> NEW` lines moved them to. `label` selects another session kind's."""
    prefix = f"{label}: "
    log = _git(wt, "log", "--format=%x00%s%n%b", f"--grep=^{prefix}", "--extended-regexp")
    out: set[str] = set()
    for chunk in log.split("\x00"):
        lines = chunk.strip().splitlines()
        if not lines or not lines[0].startswith(prefix):
            continue
        out.add(lines[0][len(prefix) :].strip())
        for line in lines[1:]:
            if line.startswith("file ") and " -> " in line:
                old, new = line[len("file ") :].split(" -> ", 1)
                out.update((old.strip(), new.strip()))
    return out


def _halves(commits: list[str], ours: dict[str, Picked]) -> tuple[list[str], list[str]]:
    """Split a commit run so each half holds about half of our picks (others stay in order)."""
    picks = [c for c in commits if c in ours]
    if len(picks) < 2:
        return commits, []
    cut = commits.index(picks[len(picks) // 2])
    return commits[:cut], commits[cut:]


@dataclass
class Picked:
    file: str
    sha: str  # the commit on the live worktree
    source: str  # the session's own commit (to re-pick)
    moves: list[tuple[str, str]] = field(default_factory=list)


class Driver:
    def __init__(
        self,
        s: Session,
        live: Path,
        pool: Path,
        files: list[str],
        model: str,
        effort: str,
        workers: int,
        build_every: int,
        log: Log,
        label: str = "names",
        port_config: Path | None = None,  # set: pointer-typing sessions instead of naming
        max_includers: int = 100,  # a typing session's changed headers: C files including them
    ) -> None:
        self.label, self.port_config = label, port_config
        self.max_includers = max_includers
        self.s, self.live, self.pool = s, live, pool
        self.queue = list(files)
        self.model, self.effort = model, effort
        self.workers, self.build_every, self.log = workers, build_every, log
        self.qlock = threading.Lock()  # the queue
        self.land = threading.Lock()  # the live worktree and the pending picks
        self.pending: list[Picked] = []  # picked since the last good build
        self.retried: set[str] = set()
        self.stats = {"landed": 0, "nonmatch": 0, "conflict": 0, "broke": 0}
        self.lock_path = s.settings.rematch_var / "integrate.lock"
        self.inbox: queue.Queue[tuple[str, str, list[tuple[str, str]]]] = queue.Queue()
        self.workers_done = threading.Event()

    # --- worktrees -------------------------------------------------------------------------

    def _worktree(self, i: int) -> Path:
        wt = self.pool / f"w{i}"
        if not wt.is_dir():
            self.pool.mkdir(parents=True, exist_ok=True)
            _git(self.live, "worktree", "add", "-q", "--detach", str(wt), "HEAD")
        copy_untracked(self.s, self.live, wt)
        _git(wt, "reset", "-q", "--hard", _git(self.live, "rev-parse", "HEAD"))
        build = self.s.definition.require(self.s.definition.build_info, "build")
        for version in self.s.target.versions():
            src_dir = self.s.definition.build_dir(self.live, version)
            dest = self.s.definition.build_dir(wt, version) / build.compile_commands
            borrow_compile_db(self.live, wt, src_dir, src_dir / build.compile_commands, dest)
        return wt

    # --- landing ---------------------------------------------------------------------------

    def _pick(self, source: str, rel: str, moves: list[tuple[str, str]]) -> bool:
        """Cherry-pick a session commit onto the live worktree (lock held by the caller)."""
        out = subprocess.run(
            ["git", "-C", str(self.live), "cherry-pick", "--allow-empty", source],
            capture_output=True,
            text=True,
            timeout=300,
        )
        if out.returncode != 0:
            _git(self.live, "cherry-pick", "--abort", check=False)
            _git(self.live, "reset", "-q", "--hard", check=False)
            if not self._apply_without_context(source):
                return False
        self._follow_renames(source)
        self.pending.append(Picked(rel, _git(self.live, "rev-parse", "HEAD"), source, moves))
        return True

    def _apply_without_context(self, source: str) -> bool:
        """Most pick conflicts are two sessions renaming neighbouring lines of one header:
        apply the session's diff with no context lines required (each changed line must still
        match exactly), then commit it with the session's message. False if a line itself
        changed meanwhile."""
        diff = subprocess.run(
            ["git", "-C", str(self.live), "diff", "--binary", "-M", f"{source}~1", source],
            capture_output=True,
            timeout=300,
        ).stdout
        applied = subprocess.run(
            ["git", "-C", str(self.live), "apply", "-C0", "--index", "-"],
            input=diff,
            capture_output=True,
            timeout=300,
        )
        if applied.returncode != 0:
            _git(self.live, "reset", "-q", "--hard", check=False)
            return False
        _git(self.live, "commit", "-q", "--allow-empty", "-C", source)
        return True

    def _follow_renames(self, source: str) -> None:
        """Files that changed after the session started can still use a name it renamed (a
        session landed meanwhile and wrote the old name there): rename those too, in the
        picked commit."""
        body = _git(self.live, "log", "-1", "--format=%b", source)
        pairs = [
            (a.strip(), b.strip())
            for line in body.splitlines()
            if line.startswith("symbol ") and " -> " in line
            for a, b in [line[len("symbol ") :].split(" -> ", 1)]
        ]
        order = getattr(getattr(self.s, "definition", None), "link_order", None)
        link = order.file if order else None
        globs = ["*.c", "*.h", "*.s", "*.inc", *([link] if link else [])]
        changed = False
        for old, new in pairs:
            hits = _git(self.live, "grep", "-l", "-w", "-e", old, "--", *globs, check=False)
            static = re.compile(rf"^static\b[^;{{=]*?(?<![\w$]){re.escape(old)}\s*[\[=;(,]", re.M)
            for rel in hits.split():
                path = self.live / rel
                text = path.read_text(encoding="utf-8", errors="surrogateescape")
                if rel.endswith(".c") and static.search(text):
                    continue  # that file's own static of the same name
                updated = _token(old).sub(new, text)
                if updated != text:
                    path.write_text(updated, encoding="utf-8", errors="surrogateescape")
                    changed = True
        if changed:
            _git(self.live, "commit", "-q", "--amend", "--no-edit", "-a")

    def _builds(self) -> bool:
        problems = build_problems(self.s, self.live, self.log)
        if problems:
            self.log(f"{self.label}: build failed: " + " | ".join(problems)[:1200])
            return False
        if _git(self.live, "status", "--porcelain", "--untracked-files=no"):
            # files the build regenerates from moved paths (lists of sources)
            _git(self.live, "add", "-A")
            _git(self.live, "commit", "-q", "-m", f"{self.label}: regenerated build files")
        return True

    def _verify(self, conn: sqlite3.Connection) -> None:
        """Build the pending picks; on failure bisect them and drop only the culprits."""
        if not self.pending:
            return
        batch, self.pending = self.pending, []
        if self._builds():
            self._landed(conn, batch)
            return
        # replay everything since the batch began: other commits (integration, landed under
        # the same lock between picks) go back unchanged; picks are bisected by halves
        base = f"{batch[0].sha}~1"
        since = _git(self.live, "rev-list", "--reverse", f"{base}..HEAD").split()
        ours = {p.sha: p for p in batch}
        _git(self.live, "reset", "-q", "--hard", base)
        first, second = _halves(since, ours)
        self._settle(conn, first, ours)
        self._settle(conn, second, ours)

    def _settle(
        self, conn: sqlite3.Connection, commits: list[str], ours: dict[str, Picked]
    ) -> None:
        """Apply `commits` on HEAD and build; a failing group splits in two until the picks
        that break the build are found and dropped."""
        if not commits:
            return
        base = _git(self.live, "rev-parse", "HEAD")
        picked = self._apply(commits, ours)
        if not picked:
            return
        if self._builds():
            self._landed(conn, picked)
            return
        _git(self.live, "reset", "-q", "--hard", base)
        if len(picked) == 1:
            self._apply([c for c in commits if c not in ours], ours)  # keep the others
            self.stats["broke"] += 1
            why = "it breaks the build on top of the others"
            self.log(f"{self.label}: {picked[0].file} dropped: {why}")
            return
        first, second = _halves(commits, ours)
        self._settle(conn, first, ours)
        self._settle(conn, second, ours)

    def _apply(self, commits: list[str], ours: dict[str, Picked]) -> list[Picked]:
        for sha in commits:
            p = ours.get(sha)
            if p is None:
                _git(self.live, "cherry-pick", "--allow-empty", sha)
            elif not self._pick(p.source, p.file, p.moves):
                self.stats["conflict"] += 1
        picked, self.pending = self.pending, []
        return picked

    def _landed(self, conn: sqlite3.Connection, batch: list[Picked]) -> None:
        record_moves(conn, [m for p in batch for m in p.moves])
        self.stats["landed"] += len(batch)
        self.log(f"{self.label}: {len(batch)} file(s) verified ({self.stats['landed']} landed)")

    # --- the loop --------------------------------------------------------------------------

    def _next(self) -> str | None:
        if (self.pool / "STOP").exists():  # touch it to finish the running sessions and stop
            return None
        with self.qlock:
            return self.queue.pop(0) if self.queue else None

    def _worker(self, i: int) -> None:
        conn = store.connect(self.s.db_path)
        try:
            wt = self._worktree(i)
            while (rel := self._next()) is not None:
                head = _git(self.live, "rev-parse", "HEAD")  # any commit will do as a base
                _git(wt, "reset", "-q", "--hard", head)
                if not (wt / rel).is_file():
                    continue
                session = run_session
                if self.port_config is not None:
                    session = partial(
                        run_session,
                        port_config=self.port_config,
                        max_includers=self.max_includers,
                    )
                result = session(
                    self.s, conn, wt, rel, self.model, self.effort, self.log, full_build=False
                )
                if result["outcome"] != "match":
                    self.stats["nonmatch"] += 1
                    continue
                source = _git(wt, "rev-parse", "HEAD")
                raw = result.get("moves")
                moves = [(str(a), str(b)) for a, b in raw] if isinstance(raw, list) else []
                self.inbox.put((source, rel, moves))  # the lander picks it; this worker moves on
        except Exception as exc:  # one worker's failure must not stop the others
            self.log(f"{self.label}: worker {i} stopped: {exc}")
        finally:
            conn.close()

    def _lander(self) -> None:
        """Picks finished sessions onto the live worktree and verifies them in batches, so a
        long build or bisect never holds up the sessions."""
        conn = store.connect(self.s.db_path)
        try:
            while True:
                try:
                    source, rel, moves = self.inbox.get(timeout=20)
                except queue.Empty:
                    if self.workers_done.is_set():
                        break
                    continue
                with self.land, _lock(self.lock_path, wait=True):
                    if not self._pick(source, rel, moves):
                        self.stats["conflict"] += 1
                        if rel not in self.retried:
                            self.retried.add(rel)
                            with self.qlock:
                                self.queue.append(rel)
                        continue
                    if len(self.pending) >= self.build_every:
                        self._verify(conn)
            with self.land, _lock(self.lock_path, wait=True):
                self._verify(conn)
        except Exception as exc:
            self.log(f"{self.label}: lander stopped: {exc}")
        finally:
            conn.close()

    def run(self) -> dict[str, int]:
        threads = [threading.Thread(target=self._worker, args=(i,)) for i in range(self.workers)]
        lander = threading.Thread(target=self._lander)
        lander.start()
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.workers_done.set()
        lander.join()
        self.log(f"{self.label}: " + json.dumps(self.stats))
        return self.stats
