"""The views check of the 64-bit pass (SPEC §16.6): code that reads one object through several
struct types ("views") whose fields line up only while pointers are 4 bytes.

Decompiled C often describes an object once per function: `struct { u8 unk_00[0xC0]; T *unk_C0; }`
next to the full struct. On the original CPU both put `unk_C0` at offset 0xC0. On a 64-bit host
every pointer before 0xC0 in the real object grows, so the view reads the wrong bytes.

Each file is parsed twice with libclang, once for an ILP32 target (the original layout) and
once for the 64-bit host, and yields its records' field offsets under both, plus the places
that tie two record types to one object:
- a call that passes one record pointer where the callee's parameter is another;
- a call that passes a record pointer to a `void *` parameter the callee casts to another
  record (followed through `void *` parameters the callee passes on);
- a cast from one record pointer to another;
- a global declared with different record types in different files;
- pointer members at the same original offset of two tied records.
A tie is a site when some field sits at the same original offset in both records but at
different host offsets. Results per file are cached by the file's text, the text of every
header it included, and the flags.
"""

from __future__ import annotations

import hashlib
import json
import os
import shlex
import subprocess
import uuid
from collections import defaultdict
from collections.abc import Iterable
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from typing import Any

ORIGINAL_TARGET = "--target=arm64_32-apple-watchos"  # ILP32 with the host's other rules
HOST_TARGET = "--target=arm64-apple-macos"
MAX_ARRAY = 64  # array elements laid out one by one
MAX_DEPTH = 6  # nested records followed
SCAN_VERSION = "4"

# One field of a record, flattened: original offset, original size, padding?, "ptr"/"val"/"pad",
# host offset, dotted name.
Leaf = tuple[int, int, bool, str, int, str]
Scan = dict[str, Any]


def _driver_flags(compiler: str) -> list[str]:
    """The builtin-header and SDK flags the compiler driver would add, which libclang lacks."""
    try:
        shown = subprocess.run(
            [compiler, "-###", "-fsyntax-only", "-x", "c", os.devnull],
            capture_output=True,
            text=True,
            timeout=60,
        ).stderr
    except OSError:
        return []
    words = [w.strip('"') for line in shown.splitlines() for w in shlex.split(line, posix=False)]
    out = []
    for flag in ("-resource-dir", "-isysroot"):
        if flag in words[:-1]:
            out += [flag, words[words.index(flag) + 1]]
    return out


def _flags(argv: list[str]) -> list[str]:
    """libclang flags from a clang argv without the source: the driver's builtin-header and SDK
    flags, then the argv's own flags minus outputs, targets and warnings."""
    out, skip = _driver_flags(argv[0]), False
    for arg in argv[1:]:
        if skip:
            skip = False
        elif arg in ("-arch", "-o"):
            skip = True
        elif arg.startswith(("-W", "--target", "-target")) or arg in (
            "-fsyntax-only",
            "-S",
            "-emit-llvm",
            "-c",
        ):
            continue
        else:
            out.append(arg)
    return [*out, "-Wno-everything", "-ferror-limit=0"]


class _Side:
    """One parse of a file for one target: record layouts, and (for the original target) the
    ties its function bodies make."""

    def __init__(self, ci: Any, root: str, here: str, original: bool, out: Scan) -> None:
        self.ci, self.root, self.here, self.original, self.out = ci, root, here, original, out
        self.strip = (ci.CursorKind.UNEXPOSED_EXPR, ci.CursorKind.PAREN_EXPR)
        self.records: dict[str, list[Leaf] | None] = {}
        self.pending: list[tuple[str, int, str]] = []

    def where(self, path: str) -> str:
        real = os.path.realpath(path)
        if real.startswith(self.root + os.sep):
            return os.path.relpath(real, self.root)
        return os.path.basename(real)

    def record_of(self, t: Any) -> Any:
        kinds = self.ci.TypeKind
        t = t.get_canonical()
        if t.kind != kinds.POINTER:
            return None
        t = t.get_pointee().get_canonical()
        while t.kind in (kinds.CONSTANTARRAY, kinds.INCOMPLETEARRAY):
            t = t.element_type.get_canonical()
        return t if t.kind == kinds.RECORD else None

    def key(self, t: Any, is_record: bool = False) -> str | None:
        """The record a pointer type points to (or `t` itself), laid out on first sight."""
        r = t if is_record else self.record_of(t)
        if r is None:
            return None
        decl = r.get_declaration()
        if not decl.location.file:
            return None
        place = f"{self.where(decl.location.file.name)}:{decl.location.line}"
        k = f"{decl.spelling or r.spelling}@{place}"
        if k not in self.records and r.get_size() > 0:
            self.records[k] = None
            acc: list[Leaf] = []
            self.fields(r, 0, acc, 0, k)
            self.records[k] = acc
        return k

    def fields(self, r: Any, base: int, acc: list[Leaf], depth: int, owner: str) -> None:
        for f in r.get_fields():
            off = f.get_field_offsetof()
            if off >= 0 and not f.is_bitfield():
                self.add(f.type.get_canonical(), base + off // 8, f.spelling, acc, depth, owner)

    def add(self, t: Any, off: int, name: str, acc: list[Leaf], depth: int, owner: str) -> None:
        kinds = self.ci.TypeKind
        if t.kind == kinds.RECORD and depth < MAX_DEPTH:
            n = len(acc)
            self.fields(t, off, acc, depth + 1, owner)
            acc[n:] = [(a, b, c, d, e, f"{name}.{q}") for a, b, c, d, e, q in acc[n:]]
        elif t.kind == kinds.CONSTANTARRAY:
            elem = t.element_type.get_canonical()
            if elem.get_size() == 1:
                acc.append((off, max(t.get_size(), 0), True, "pad", off, name))
            else:
                for i in range(min(t.element_count, MAX_ARRAY)):
                    self.add(elem, off + i * elem.get_size(), f"{name}[{i}]", acc, depth, owner)
        else:
            ptr = t.kind == kinds.POINTER
            target = self.record_of(t) if ptr else None
            if target is not None:
                pk = self.key(target, is_record=True)
                if pk and self.original:
                    self.pending.append((owner, off, pk))
            acc.append((off, max(t.get_size(), 1), False, "ptr" if ptr else "val", off, name))

    def bare(self, x: Any, casts: bool) -> Any:
        kinds = (*self.strip, self.ci.CursorKind.CSTYLE_CAST_EXPR) if casts else self.strip
        while x.kind in kinds:
            inner = [y for y in x.get_children() if y.kind.is_expression()]
            if not inner:
                break
            x = inner[-1]
        return x

    def emit(self, what: str, row: list[Any]) -> None:
        if self.original:
            self.out[what].append(row)

    def function(self, fn: Any) -> None:
        cursors = self.ci.CursorKind
        params = {a.hash: i for i, a in enumerate(fn.get_arguments())}
        loose = {
            a.hash: i
            for i, a in enumerate(fn.get_arguments())
            if a.type.get_canonical().kind == self.ci.TypeKind.POINTER
            and self.record_of(a.type) is None
        }
        returns_loose = (
            fn.result_type.get_canonical().kind == self.ci.TypeKind.POINTER
            and self.record_of(fn.result_type) is None
        )

        def param_index(x: Any, among: dict[int, int]) -> int | None:
            x = self.bare(x, True)
            if x.kind == cursors.DECL_REF_EXPR and x.referenced is not None:
                return among.get(x.referenced.hash)
            return None

        def read_as(source: Any, to: str, line: int) -> None:
            """`source` (a `void *` expression) is read as record `to`."""
            j = param_index(source, loose)
            if j is not None:
                self.emit("vcasts", [fn.spelling, j, to, line])
                return
            call = self.bare(source, True)
            if call.kind == cursors.CALL_EXPR and call.referenced is not None:
                self.emit("rviews", [call.referenced.spelling, to, line])
                args = list(call.get_arguments())
                if len(args) == 1 and param_index(args[0], params) == 0:
                    # a getter of the first parameter: a task's data, a manager's environment
                    self.emit("cviews", [fn.spelling, to, line])

        for node in fn.walk_preorder():
            line = node.location.line
            if node.kind == cursors.CALL_EXPR and node.referenced is not None:
                callee = node.referenced.spelling
                declared = (
                    [a.type for a in node.referenced.get_arguments()]
                    if node.referenced.kind == cursors.FUNCTION_DECL
                    else []
                )
                got: list[str | None] = []
                handed: list[str | None] = []  # record arguments in `void *` parameters
                callbacks: list[str] = []
                for i, arg in enumerate(node.get_arguments()):
                    x, best = arg, self.key(arg.type)
                    while x.kind in (*self.strip, cursors.CSTYLE_CAST_EXPR):
                        inner = [y for y in x.get_children() if y.kind.is_expression()]
                        if not inner:
                            break
                        x = inner[-1]
                        best = self.key(x.type) or best
                    got.append(best)
                    loose_slot = (
                        i < len(declared)
                        and declared[i].get_canonical().kind == self.ci.TypeKind.POINTER
                        and self.record_of(declared[i]) is None
                    )
                    handed.append(best if loose_slot else None)
                    if (
                        x.kind == cursors.DECL_REF_EXPR
                        and x.referenced is not None
                        and x.referenced.kind == cursors.FUNCTION_DECL
                    ):
                        callbacks.append(x.referenced.spelling)
                    j = param_index(arg, loose)
                    if j is not None:
                        self.emit("flows", [callee, i, fn.spelling, j])
                self.emit("calls", [callee, got, line])
                for cb in callbacks:
                    for a in handed:
                        if a:
                            self.emit("contexts", [cb, a, line])
            elif node.kind == cursors.CSTYLE_CAST_EXPR:
                to = self.key(node.type)
                inner = [y for y in node.get_children() if y.kind.is_expression()]
                if not to or not inner:
                    continue
                source = self.key(self.bare(inner[-1], False).type)
                if source is None:
                    read_as(inner[-1], to, line)
                elif source != to:
                    self.emit("casts", [source, to, line])
            elif node.kind == cursors.VAR_DECL:
                to = self.key(node.type)
                inner = [y for y in node.get_children() if y.kind.is_expression()]
                if to and inner and self.key(self.bare(inner[-1], True).type) is None:
                    read_as(inner[-1], to, line)
            elif node.kind == cursors.RETURN_STMT and returns_loose:
                inner = [y for y in node.get_children() if y.kind.is_expression()]
                if inner:
                    source = self.key(self.bare(inner[-1], True).type)
                    if source:
                        self.emit("rsources", [fn.spelling, source, line])

    def unit(self, tu: Any) -> None:
        cursors = self.ci.CursorKind
        for c in tu.cursor.get_children():
            if not c.location.file:
                continue
            if os.path.realpath(c.location.file.name) != self.here:
                continue  # headers' declarations: their records are laid out where used
            if c.kind == cursors.VAR_DECL:
                t = c.type.get_canonical()
                k = self.key(c.type)
                if k is None and t.kind == self.ci.TypeKind.RECORD:
                    k = self.key(t, is_record=True)
                if k:
                    self.emit("globals", [c.spelling, k, c.location.line])
            elif c.kind == cursors.FUNCTION_DECL and c.is_definition():
                params = [self.key(a.type) for a in c.get_arguments()]
                if self.original:
                    self.out["params"][c.spelling] = params
                self.function(c)


def scan_file(flags: list[str], worktree: str, rel: str) -> Scan:
    """One file's records, ties and included headers. Runs in a worker process."""
    import clang.cindex as ci

    root = os.path.realpath(worktree)
    src = os.path.join(worktree, rel)
    out: Scan = {
        "records": {},
        "pointees": {},
        "params": {},
        "calls": [],
        "casts": [],
        "globals": [],
        "vcasts": [],
        "flows": [],
        "rviews": [],
        "rsources": [],
        "cviews": [],
        "contexts": [],
        "deps": [],
        "error": "",
    }
    sides = []
    for original in (True, False):
        side = _Side(ci, root, os.path.realpath(src), original, out)
        try:
            tu = ci.Index.create().parse(
                src, args=[*flags, ORIGINAL_TARGET if original else HOST_TARGET]
            )
        except ci.TranslationUnitLoadError as exc:
            out["error"] = f"libclang could not parse {rel}: {exc}"
            return out
        side.unit(tu)
        if original:
            for owner, off, pk in side.pending:
                out["pointees"].setdefault(owner, {})[str(off)] = pk
            out["deps"] = sorted(
                {
                    side.where(inc.include.name)
                    for inc in tu.get_includes()
                    if os.path.realpath(inc.include.name).startswith(root + os.sep)
                }
            )
            errors = [d for d in tu.diagnostics if d.severity >= ci.Diagnostic.Error]
            if errors:
                out["error"] = f"{rel}: {errors[0].spelling}"
        sides.append(side.records)
    for k, ds in sides[0].items():
        host = sides[1].get(k)
        if ds is None or host is None or len(ds) != len(host):
            continue
        out["records"][k] = [
            [a[0], a[1], a[2], a[3], b[0], a[5]] for a, b in zip(ds, host, strict=True)
        ]
    return out


def _sha(text: str) -> str:
    return hashlib.sha1(text.encode()).hexdigest()


def scan_all(
    argv: list[str], worktree: Path, files: Iterable[str], cache: Path | None, jobs: int
) -> dict[str, Scan]:
    """Every file's scan, from `cache` when its text, its headers and the flags are unchanged.
    The cache keeps each record layout once (by its hash) for all the files that use it."""
    flags = _flags(argv)
    salt = _sha(SCAN_VERSION + "\0".join(flags).replace(str(worktree), "{worktree}"))
    texts: dict[str, str | None] = {}

    def text_sha(rel: str) -> str | None:
        if rel not in texts:
            try:
                texts[rel] = _sha((worktree / rel).read_text(errors="replace"))
            except OSError:
                texts[rel] = None
        return texts[rel]

    store = cache / "views" if cache else None
    layouts: dict[str, Any] = {}  # layout hash -> leaves, shared by every file's scan

    def load(entry: dict[str, Any]) -> Scan | None:
        assert store is not None
        scan: Scan = dict(entry["scan"])
        records = {}
        for k, h in scan["records"].items():
            if h not in layouts:
                try:
                    layouts[h] = json.loads((store / "layouts" / f"{h}.json").read_text())
                except (OSError, ValueError):
                    return None
            records[k] = layouts[h]
        scan["records"] = records
        return scan

    def save(rel: str, scan: Scan) -> None:
        assert store is not None
        hashes = {}
        for k, leaves in scan["records"].items():
            text = json.dumps(leaves)
            h = _sha(text)
            hashes[k] = h
            path = store / "layouts" / f"{h}.json"
            if h not in layouts and not path.is_file():
                path.parent.mkdir(parents=True, exist_ok=True)
                tmp = path.with_suffix(f".{uuid.uuid4().hex}.tmp")
                tmp.write_text(text)
                os.replace(tmp, path)
            layouts[h] = leaves
        entry = {
            "salt": salt,
            "text": text_sha(rel),
            "deps": {d: text_sha(d) for d in scan["deps"]},
            "scan": {**scan, "records": hashes},
        }
        path = store / f"{_sha(rel)}.json"
        tmp = path.with_suffix(f".{uuid.uuid4().hex}.tmp")
        tmp.write_text(json.dumps(entry))
        os.replace(tmp, path)

    found: dict[str, Scan] = {}
    todo: list[str] = []
    for rel in sorted(set(files)):
        hit = store / f"{_sha(rel)}.json" if store else None
        if hit is not None and hit.is_file():
            entry = json.loads(hit.read_text())
            if (
                entry["salt"] == salt
                and entry["text"] == text_sha(rel)
                and all(text_sha(d) == s for d, s in entry["deps"].items())
            ):
                scan = load(entry)
                if scan is not None:
                    found[rel] = scan
                    continue
        todo.append(rel)
    if todo:
        with ProcessPoolExecutor(jobs) as pool:
            fresh = pool.map(scan_file, [flags] * len(todo), [str(worktree)] * len(todo), todo)
            for rel, scan in zip(todo, fresh, strict=True):
                found[rel] = scan
                if store is not None:
                    save(rel, scan)
    return found


# --- ties between records, and the ones that break on 64-bit hosts ------------------------


def _locate(leaves: list[list[Any]], off: int) -> tuple[int, str, bool] | None:
    """Host offset and name of what a record keeps at original offset `off`, and whether that
    is padding."""
    for ds, _size, pad, _kind, host, name in leaves:
        if ds == off and not pad:
            return host, name, False
    for ds, size, pad, _kind, host, name in leaves:
        if ds <= off < ds + size:
            return host + off - ds, name, pad
    return None


def disagreements(a: list[list[Any]], b: list[list[Any]]) -> list[tuple[int, str, int, str, int]]:
    """(original offset, a's field, its host offset, b's field, its host offset) wherever one
    record names a field the other puts at a different host offset. Padding of the other
    record counts only where its layout has already moved (a pointer before it grew): a view's
    leading padding says nothing about where the object keeps those bytes."""
    found = set()
    for mine, other, flip in ((a, b, False), (b, a, True)):
        for ds, _size, pad, _kind, host, name in mine:
            if pad:
                continue
            hit = _locate(other, ds)
            if hit is None or hit[0] == host or (hit[2] and hit[0] == ds):
                continue
            row = (ds, hit[1], hit[0], name, host) if flip else (ds, name, host, hit[1], hit[0])
            found.add(row)
    return sorted(found)


def _name(key: str) -> str:
    return key.split("@")[0]


def _show(key: str) -> str:
    name, _, place = key.partition("@")
    return f"{name} ({place})"


def sites(scans: dict[str, Scan], files: Iterable[str]) -> dict[str, list[tuple[int, str]]]:
    """(line, message) per file in `files`: every tie made there whose records disagree."""
    records: dict[str, list[list[Any]]] = {}
    pointees: dict[str, dict[int, str]] = {}
    params: dict[str, list[str | None]] = {}
    views: dict[tuple[str, int], set[str]] = defaultdict(set)
    flows: list[tuple[str, int, str, int]] = []
    declared: dict[str, dict[str, list[tuple[str, int]]]] = defaultdict(lambda: defaultdict(list))
    rviews: dict[str, set[str]] = defaultdict(set)  # function -> records its result is read as
    rsources: dict[str, set[str]] = defaultdict(set)  # function -> records it returns as void *
    cviews: dict[str, set[str]] = defaultdict(set)  # callback -> records its context is read as
    for rel, scan in scans.items():
        for fn, k, _line in scan.get("rviews", []):
            rviews[fn].add(k)
        for fn, k, _line in scan.get("rsources", []):
            rsources[fn].add(k)
        for fn, k, _line in scan.get("cviews", []):
            cviews[fn].add(k)
        for k, leaves in scan["records"].items():
            records.setdefault(k, leaves)
        for k, ptrs in scan["pointees"].items():
            pointees.setdefault(k, {}).update({int(o): p for o, p in ptrs.items()})
        params.update(scan["params"])
        for fn, i, k, _line in scan["vcasts"]:
            views[(fn, i)].add(k)
        flows += [tuple(f) for f in scan["flows"]]
        for name, k, line in scan["globals"]:
            declared[name][k].append((rel, line))
    changed = True
    while changed:  # a void * parameter passed on to another function carries its views back
        changed = False
        for callee, i, fn, j in flows:
            extra = views.get((callee, i), set()) - views[(fn, j)]
            if extra:
                views[(fn, j)] |= extra
                changed = True

    context: dict[str, set[str]] = defaultdict(
        set
    )  # callback -> every record its context is read as
    for (fn, _i), ks in views.items():
        context[fn] |= ks
    for fn, ks in cviews.items():
        context[fn] |= ks
    handed: dict[str, set[str]] = defaultdict(set)  # callback -> records handed to it as context
    for scan in scans.values():
        for cb, k, _line in scan.get("contexts", []):
            handed[cb].add(k)

    memo: dict[tuple[str, str], list[str]] = {}

    def problems(a: str, b: str, seen: frozenset[tuple[str, str]] = frozenset()) -> list[str]:
        """What breaks when records a and b describe one object, including the objects their
        pointer members at the same original offsets point to."""
        pair = (a, b) if a < b else (b, a)
        if pair in memo:
            return memo[pair]
        if pair in seen or a not in records or b not in records:
            return []
        rows = disagreements(records[a], records[b])
        found = []
        if rows:
            ds, fa, ha, fb, hb = rows[0]
            more = f" (and {len(rows) - 1} more offsets)" if len(rows) > 1 else ""
            found.append(
                f"{_show(a)} and {_show(b)} describe one object, but on 64-bit hosts what "
                f"they keep at offset {ds:#x} is {a.split('@')[0]}.{fa} at {ha:#x} and "
                f"{b.split('@')[0]}.{fb} at {hb:#x}{more}"
            )
        for off, pa in sorted(pointees.get(a, {}).items()):
            pb = pointees.get(b, {}).get(off)
            if pb and pb != pa:
                for p in problems(pa, pb, seen | {pair}):
                    found.append(f"through the pointers at offset {off:#x}: {p}")
        memo[pair] = found[:4]
        return memo[pair]

    out: dict[str, list[tuple[int, str]]] = {}
    for rel in files:
        if rel not in scans:
            continue
        scan = scans[rel]
        found: dict[tuple[int, str, str], str] = {}

        def tie(
            a: str | None,
            b: str | None,
            line: int,
            how: str,
            found: dict[tuple[int, str, str], str] = found,
        ) -> None:
            """One site per line and pair of records, however many ties the line makes."""
            if not a or not b or a == b:
                return
            slot = (line, min(a, b), max(a, b))
            if slot not in found:
                broken = problems(a, b)
                if broken:
                    found[slot] = f"{how}: " + "; ".join(broken)

        for callee, got, line in scan["calls"]:
            ps = params.get(callee) or []
            for i, a in enumerate(got):
                if a is None:
                    continue
                arg = a.split("@")[0]
                if i < len(ps):
                    tie(a, ps[i], line, f"passes a {arg} to {callee}")
                for b in sorted(views.get((callee, i), ())):
                    reads = b.split("@")[0]
                    tie(a, b, line, f"passes a {arg} to {callee}, which reads it as a {reads}")
        for a, b, line in scan["casts"]:
            tie(a, b, line, "casts")
        for fn, i, k, line in scan["vcasts"]:
            for other in sorted(views[(fn, i)] - {k}):
                tie(
                    k,
                    other,
                    line,
                    f"reads {fn}'s parameter {i} as a {_name(k)}, "
                    f"and other code reads it as a {_name(other)}",
                )
        for fn, k, line in scan.get("rviews", []):
            for other in sorted(rsources[fn] - {k}):
                tie(k, other, line, f"reads the result of {fn}, a {_name(other)}, as a {_name(k)}")
        for fn, k, line in scan.get("rsources", []):
            for other in sorted(rviews[fn] - {k}):
                tie(
                    k,
                    other,
                    line,
                    f"{fn} returns a {_name(k)}, which callers read as a {_name(other)}",
                )
        for fn, k, line in scan.get("cviews", []):
            for other in sorted(handed[fn] - {k}):
                tie(k, other, line, f"{fn} reads its context, a {_name(other)}, as a {_name(k)}")
        for cb, a, line in scan.get("contexts", []):
            for other in sorted(context[cb] - {a}):
                how = f"hands a {_name(a)} to the callback {cb}, which reads it as a {_name(other)}"
                tie(a, other, line, how)
        out[rel] = sorted((line, msg) for (line, _a, _b), msg in found.items())
    return out
