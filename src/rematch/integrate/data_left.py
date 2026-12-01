"""`rematch data-left`: the data that still lives only in assembly (SPEC §10).

An assembly file in the live link order holds data when its live text has data sections.
Its symbols, sizes and relocations come from the original object of the same file (the data
step's answer key), named as the live branch names them.
"""

from __future__ import annotations

import sqlite3
import subprocess
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from rematch.integrate.data_check import data_relocs, layouts, locator
from rematch.integrate.data_split import c_references, data_labels
from rematch.integrate.headers import apply_renames, symbol_renames
from rematch.integrate.labels import Labels, label_table
from rematch.integrate.pret_asm import SplitError, parse_tu
from rematch.integrate.run import current_pieces
from rematch.inventory import link_order as link_order_parsers
from rematch.inventory.asm_parser import AsmParseError
from rematch.session import Session
from rematch.toolchain.compile_db import CompileDB
from rematch.toolchain.objects import ObjectFile, read_object

GROUPS = {
    "stuck": "TUs with functions not in C",
    "failed": "failed data moves",
    "other": "others",
}


@dataclass
class DataSymbol:
    name: str  # "" for bytes before a section's first label
    section: str
    offset: int
    size: int
    pointers: int  # relocations inside it
    users: list[str] = field(default_factory=list)  # C files naming it


@dataclass
class AsmData:
    path: str
    tu: str
    group: str
    detail: str = ""  # stuck: function counts; failed: the last failure
    symbols: list[DataSymbol] = field(default_factory=list)
    error: str = ""  # why the symbols could not be read


@dataclass
class DataReport:
    files: list[AsmData]  # assembly files with data
    text_only: list[str]


def symbols_of(obj: ObjectFile, labels: Labels) -> list[DataSymbol]:
    """Each label's extent (to the next label or the section's end) with its relocations."""
    lays = layouts(obj)
    data_relocs(obj, lays, locator(lays))
    out: list[DataSymbol] = []
    for section, lay in lays.items():
        rows = [(o, n) for o, n in labels.get(section, []) if o < lay.size]
        if lay.size and (not rows or rows[0][0] > 0):
            rows.insert(0, (0, ""))
        ends = [o for o, _ in rows[1:]] + [lay.size]
        for (start, name), end in zip(rows, ends, strict=True):
            pointers = sum(start <= r[0] < end for r in lay.relocs)
            out.append(DataSymbol(name, section, start, end - start, pointers))
    return out


def classify(conn: sqlite3.Connection, tu: str) -> tuple[str, str]:
    """(group, detail) for a TU whose data is still assembly."""
    counts = dict(
        conn.execute(
            "SELECT status, COUNT(*) FROM functions WHERE tu_path = ? AND source_kind = 'asm'"
            " AND status != 'integrated' GROUP BY status",
            (tu,),
        ).fetchall()
    )
    if counts:
        return "stuck", ", ".join(f"{n} {status}" for status, n in sorted(counts.items()))
    row = conn.execute(
        "SELECT detail FROM integrations WHERE tu_path = ? AND status = 'failed'"
        " AND detail NOT LIKE 'types:%' AND detail NOT LIKE 'piece check:%'"
        " AND id > COALESCE((SELECT MAX(id) FROM integrations WHERE tu_path = ?"
        " AND status = 'committed'), 0) ORDER BY id DESC LIMIT 1",
        (tu, tu),
    ).fetchone()
    return ("failed", str(row[0])) if row else ("other", "")


def _c_users(live: Path, names: set[str]) -> dict[str, list[str]]:
    files = subprocess.run(
        ["git", "-C", str(live), "ls-files", "*.c"], capture_output=True, text=True, timeout=120
    ).stdout.split()
    out: dict[str, list[str]] = {}
    for path in files:
        if not (live / path).is_file():
            continue
        text = (live / path).read_text(encoding="utf-8", errors="replace")
        for name in names & c_references(text):
            out.setdefault(name, []).append(path)
    return out


def data_left(s: Session, conn: sqlite3.Connection, log: Callable[[str], None]) -> DataReport:
    live = s.settings.live_worktree
    if live is None:
        raise ValueError("LIVE_WORKTREE is not set")
    link = s.definition.require(s.definition.link_order, "link_order")
    build = s.definition.require(s.definition.build_info, "build")
    linked = link_order_parsers.PARSERS[link.format]((live / link.file).read_text("utf-8"))
    functions = {str(r[0]) for r in conn.execute("SELECT DISTINCT tu_path FROM functions")}
    owner = {p: tu for tu in sorted(functions) for p in current_pieces(conn, tu)}
    version = s.target.versions()[0]
    db = CompileDB.load(
        s.definition.build_dir(s.worktree, version) / build.compile_commands, s.worktree
    )
    renames = symbol_renames(live)
    report = DataReport([], [])
    for path in dict.fromkeys(t.path for t in linked if t.path.endswith(".s")):
        tu = path if path in functions else owner.get(path, path)
        text = (live / path).read_text(encoding="utf-8", errors="replace")
        try:
            live_labels: set[str] | None = data_labels(parse_tu(text))
        except (SplitError, AsmParseError):
            live_labels = None  # other macros than the TU format: ask the object
        if live_labels is not None and not live_labels:
            report.text_only.append(path)
            continue
        item = AsmData(path, tu, *classify(conn, tu))
        try:
            log(f"reading {path}")
            entry = db.entry(path)
            item.symbols = symbols_of(read_object(entry.object_path), label_table(s, entry))
        except Exception as exc:  # one unreadable file must not hide the rest
            item.error = f"{type(exc).__name__}: {exc}"[:500]
        for sym in item.symbols:
            sym.name = apply_renames(sym.name, renames)
        if not item.symbols and not item.error and live_labels is None:
            report.text_only.append(path)
            continue
        report.files.append(item)
    users = _c_users(live, {y.name for f in report.files for y in f.symbols if y.name})
    for f in report.files:
        for sym in f.symbols:
            sym.users = users.get(sym.name, [])
    return report


def render_report(report: DataReport) -> str:
    def totals(files: list[AsmData]) -> str:
        syms = [y for f in files for y in f.symbols]
        unread = sum(bool(f.error) for f in files)
        return (
            f"{len(files)} files, {len(syms)} symbols, {sum(y.size for y in syms)} bytes,"
            f" {sum(bool(y.pointers) for y in syms)} symbols with pointers"
            + (f", {unread} unread" if unread else "")
        )

    out: list[str] = []
    for group, title in GROUPS.items():
        files = [f for f in report.files if f.group == group]
        out += ["", f"== {title}: {totals(files)}"]
        for f in files:
            sizes: dict[str, int] = {}
            for y in f.symbols:
                sizes[y.section] = sizes.get(y.section, 0) + y.size
            shape = " ".join(f"{k}={v:#x}" for k, v in sizes.items())
            out.append(f"{f.path} [{shape}]" + (f" {f.detail[:200]}" if f.detail else ""))
            if f.error:
                out.append(f"  unread: {f.error}")
            for y in f.symbols:
                users = ", ".join(y.users) or "-"
                out.append(
                    f"  {y.name or '(unlabelled)'} {y.section}+{y.offset:#x} size {y.size:#x}"
                    f" pointers {y.pointers} C: {users}"
                )
    out += [
        "",
        f"total: {totals(report.files)}",
        f"{len(report.text_only)} linked assembly files hold no data",
    ]
    return "\n".join(out).lstrip("\n")
