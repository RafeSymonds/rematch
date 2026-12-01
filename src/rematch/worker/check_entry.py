"""`rematch cd` / `./check`: compile candidate.c, diff against the vanilla target (SPEC §6.4).

Reads the sandbox (`ctx*.h`, `candidate.c`) and its control directory (`task.json`,
`.target/`), which lives outside the sandbox so workers never see it. Writes only `.history/`.
Exit codes: 0 MATCH, 1 no match, 3 STOP.
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

from rematch.context.protos import (
    ProtosError,
    declared_prototype,
    parameter_types,
    strip_declarations,
)
from rematch.context.protos import extract as extract_protos
from rematch.diff.hints import hints
from rematch.diff.match import (
    FunctionView,
    RelocEntry,
    binary_match,
    function_view,
    with_aliases,
)
from rematch.diff.objdump_backend import Line, disassemble, run_objdump
from rematch.diff.render import VersionResult, display_score, render_match, render_result
from rematch.diff.score import align, score
from rematch.inventory.c_parser import mask, parse_c_functions
from rematch.toolchain.compile import compile_candidate, scratch_source
from rematch.toolchain.objects import read_object
from rematch.toolchain.runner import ToolchainRunner
from rematch.types.provisional import TypesError, check_block, extract_block
from rematch.worker.task import Task

HISTORY = ".history"
TARGET_CACHE = ".target"
EXIT_MATCH, EXIT_NO_MATCH, EXIT_STOP = 0, 1, 3

_FORBIDDEN = (
    (re.compile(r"\b__asm\b|\basm\b"), "inline asm"),
    (
        re.compile(
            r"^\s*#\s*pragma\b(?!\s+(?:push|pop|optimization_level\s+(?:\d|reset)|opt_[a-z_]+\s+(?:on|off|reset)|force_active\s+(?:on|off|reset)|explicit_zero_data\s+(?:on|off|reset))\s*$)",
            re.MULTILINE,
        ),
        "#pragma",
    ),
)
_INCLUDE = re.compile(r'^\s*#\s*include\s*(?P<what>[<"][^>"]*[>"])', re.MULTILINE)
_COMMENTS = re.compile(r"/\*.*?\*/|//[^\n]*", re.DOTALL)
_OWN_CTX_INCLUDE = re.compile(r'^[ \t]*#[ \t]*include[ \t]*"ctx\.h"[^\n]*$', re.MULTILINE)


# --- target cache (written by the sandbox builder) -----------------------------------


def save_target(control: Path, version: str, lines: list[Line], view: FunctionView) -> None:
    path = control / TARGET_CACHE / f"{version}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    data = {
        "lines": [asdict(line) for line in lines],
        "view": {
            "name": view.name,
            "size": view.size,
            "code": view.code.hex(),
            "relocs": [asdict(r) for r in view.relocs],
        },
    }
    path.write_text(json.dumps(data), encoding="utf-8")


def load_target(control: Path, version: str) -> tuple[list[Line], FunctionView]:
    data = json.loads((control / TARGET_CACHE / f"{version}.json").read_text(encoding="utf-8"))
    lines = [Line(**item) for item in data["lines"]]
    v = data["view"]
    view = FunctionView(
        v["name"], v["size"], bytes.fromhex(v["code"]), tuple(RelocEntry(**r) for r in v["relocs"])
    )
    return lines, view


# --- pre-filter ----------------------------------------------------------------------


def prefilter(candidate: str, symbol: str) -> str | None:
    """Reason to reject without compiling (SPEC §6.4 step 1), or None."""
    no_comments = _COMMENTS.sub(" ", candidate)
    masked = mask(candidate)
    for pattern, what in _FORBIDDEN:
        text = no_comments if what == "#pragma" else masked
        if pattern.search(text):
            return f"{what} is not allowed"
    for m in _INCLUDE.finditer(no_comments):
        if m.group("what") != '"ctx.h"':
            return f"#include {m.group('what')} is not allowed (ctx.h is already included)"
    count = sum(1 for f in parse_c_functions(candidate) if f.name == symbol)
    if count == 0:
        return f"candidate.c does not define {symbol}"
    if count > 1:
        return f"candidate.c defines {symbol} {count} times"
    return None


def protos_rejection(protos: dict[str, str], task: Task, ctx: str = "") -> str | None:
    """Reason to reject a rematch:protos block, or None."""
    bad = sorted(set(protos) - set(task.protos_allowed))
    if bad:
        allowed = ", ".join(task.protos_allowed) or "nothing in this task"
        return (
            f"rematch:protos may only redeclare the target and assembly-only callees ({allowed});"
            f" not {', '.join(bad)}"
        )
    for name in sorted(set(protos) & set(task.protos_keep_params)):
        old = declared_prototype(ctx, name)
        if old is not None and parameter_types(old) != parameter_types(protos[name]):
            return (
                f"C files call {name} with the header's parameters ({old}): keep them; a"
                " rematch:protos block may change only its return type"
            )
    return None


def private_types(protos: dict[str, str], candidate: str) -> str | None:
    """Reason to reject overrides that use this file's provisional types: the prototypes go
    into a shared header, which can't see them."""
    try:
        body = extract_block(candidate) or ""
    except TypesError:
        return None
    names = set(re.findall(r"\b(?:struct|union|enum)\s+([A-Za-z_]\w*)", body))
    names |= set(re.findall(r"\}\s*([A-Za-z_]\w*)\s*;", body))
    used = sorted(
        {n for decl in protos.values() for n in re.findall(r"[A-Za-z_]\w*", decl) if n in names}
    )
    if not used:
        return None
    return (
        f"rematch:protos uses {', '.join(used)}, which only this file declares; the prototype"
        " goes into a shared header. Use a type ctx.h declares (void * for an unknown struct)"
        " in both the prototype and the definition, and cast in the body."
    )


def users_rejection(task: Task, protos: dict[str, str], control: Path, work: Path) -> str | None:
    """Reason to reject a matching candidate whose overrides break C files that use the
    redeclared functions (SPEC §6.4), or None."""
    from rematch.integrate.headers import code_change, header_edits, relabel, with_edits

    names = [n for n in protos if task.protos_users.get(n)]
    if not names or task.users_compile is None or not task.header_base:
        return None
    base = Path(task.header_base)
    edits = header_edits(base, task.header_dirs, {n: protos[n] for n in names})
    if not edits:
        return None
    edited = str(with_edits(base, edits))
    argv = [a.replace(str(base), edited) for a in task.users_compile.argv]
    entry = task.users_compile.model_copy(update={"argv": argv}).entry()
    committed = task.users_compile.entry()
    runner = ToolchainRunner.from_spec(task.toolchain_exec)
    work.mkdir(parents=True, exist_ok=True)
    for i, path in enumerate(sorted({f for n in names for f in task.protos_users[n]})):
        src = work / f"user{i}_{Path(path).name}"
        src.write_text((control / "users" / path).read_text(encoding="utf-8"), encoding="utf-8")
        compiled = compile_candidate(
            entry, runner, src, src.with_suffix(".o"), task.compile_timeout * 4
        )
        used = ", ".join(n for n in names if path in task.protos_users[n])
        if not compiled.ok:
            return (
                f"the code matches, but the rematch:protos prototype of {used} breaks {path},"
                f" which uses it: {relabel(compiled.errors, src, path)}. Keep the prototype"
                " compatible with that use (its return type, and its parameters where C calls"
                " it), or drop the override"
            )
        changed = code_change(
            committed, runner, src, src.with_suffix(".o"), task.compile_timeout * 4
        )
        if changed:
            return (
                f"the code matches, but the rematch:protos prototype of {used} changes the"
                f" compiled code of {path}, which uses it ({changed}). Keep the types that file"
                " sees (return type and parameters), or drop the override"
            )
    return None


def keep_reference(candidate: str, symbol: str) -> str:
    """Force a static definition to be emitted: nothing references it in isolation."""
    for f in parse_c_functions(candidate):
        if f.name == symbol and re.search(r"\bstatic\b", f.header(candidate)):
            return f"\nvoid *const rematch_keep_{symbol} = (void *){symbol};\n"
    return ""


# --- state ---------------------------------------------------------------------------


@dataclass
class State:
    checks: int = 0
    best_score: float = -1.0
    best_check: int = 0
    since_best: int = 0

    @classmethod
    def load(cls, sandbox: Path) -> State:
        path = sandbox / HISTORY / "state.json"
        if not path.is_file():
            return cls()
        return cls(**json.loads(path.read_text(encoding="utf-8")))

    def save(self, sandbox: Path) -> None:
        path = sandbox / HISTORY / "state.json"
        path.write_text(json.dumps(asdict(self)), encoding="utf-8")


@dataclass
class CheckResult:
    check: int
    status: str  # match | nonmatch | compile_fail | rejected
    score: float
    match: bool
    seconds: float
    versions: dict[str, dict[str, object]] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)
    reason: str | None = None
    stop: str | None = None


def _stop_reason(state: State, task: Task) -> str | None:
    if state.checks >= task.max_checks:
        return f"check limit ({task.max_checks}) reached"
    if state.since_best >= task.stagnation_limit:
        return f"no new best score in {task.stagnation_limit} checks"
    return None


def stop_line(reason: str) -> str:
    return f"STOP: {reason}. Write SUMMARY.json and end."


# --- the check -----------------------------------------------------------------------


def evaluate(
    sandbox: Path, task: Task, candidate: str, build: Path, control: Path | None = None
) -> tuple[str | None, list[str], list[VersionResult]]:
    """Pre-filter, compile and diff `candidate` for every required version.

    Returns (rejection reason, compile errors, per-version results). No state is touched, so
    the orchestrator can re-verify a candidate this way (SPEC §7.4).
    """
    rejected = prefilter(candidate, task.symbol)
    protos: dict[str, str] = {}
    if rejected is None:
        ctx_text = (sandbox / task.versions[0].ctx).read_text(encoding="utf-8", errors="replace")
        rejected = check_block(candidate, ctx_text)
    if rejected is None:
        try:
            protos = extract_protos(candidate)
        except ProtosError as exc:
            rejected = str(exc)
        else:
            rejected = protos_rejection(protos, task, ctx_text) or private_types(protos, candidate)
    if rejected is not None:
        return rejected, [], []
    runner = ToolchainRunner.from_spec(task.toolchain_exec)
    build.mkdir(parents=True, exist_ok=True)
    rel_ctx = Path(*([".."] * len(build.relative_to(sandbox).parts)))
    results: list[VersionResult] = []
    # The scratch file includes the context itself; a candidate's own `#include "ctx.h"`
    # (allowed, and common) would resolve from the build directory, so blank it out in place.
    body = _OWN_CTX_INCLUDE.sub("", candidate)
    for vt in task.versions:
        scratch = build / f"scratch.{vt.version}.c"
        ctx_ref = (rel_ctx / vt.ctx).as_posix()
        if protos:  # the block replaces ctx.h's declarations of these names
            text = (sandbox / vt.ctx).read_text(encoding="utf-8", errors="replace")
            stripped, found = strip_declarations(text, list(protos))
            missing = sorted(set(protos) - found)
            if missing:
                return (
                    f"rematch:protos redeclares {', '.join(missing)}, which {vt.ctx} does not"
                    " declare: write an ordinary prototype instead",
                    [],
                    [],
                )
            ctx_ref = f"ctx.protos.{vt.version}.h"
            (build / ctx_ref).write_text(stripped, encoding="utf-8")
        scratch.write_text(
            scratch_source(body, ctx_ref, task.prologue, task.epilogue)
            + keep_reference(candidate, task.symbol),
            encoding="utf-8",
        )
        compiled = compile_candidate(
            vt.compile.entry(),
            runner,
            scratch,
            build / f"candidate.{vt.version}.o",
            task.compile_timeout,
        )
        if not compiled.ok:
            return None, list(compiled.errors), []
        cobj = read_object(compiled.object_path)
        clines = disassemble(
            run_objdump(task.objdump, compiled.object_path), cobj, {task.symbol: task.symbol}
        ).get(task.symbol)
        if clines is None:
            return None, [f"{task.symbol} was not emitted by the compiler"], []
        tlines, tview = load_target(control or sandbox, vt.version)
        # a reference to the function itself reads `<self>` on one side and its name (from
        # the assembly's pool words) on the other
        tview = with_aliases(tview, {task.target_symbol: "<self>"})
        cview = with_aliases(
            function_view(cobj, task.symbol, clines, task.symbol),
            {**task.reloc_aliases, task.symbol: "<self>"},
        )
        m = binary_match(tview, cview)
        ops = align(tlines, clines)
        results.append(
            VersionResult(
                vt.version,
                m.match,
                score(ops, len(tlines), len(clines)),
                sum(1 for x in tlines if not x.is_data),
                sum(1 for x in clines if not x.is_data),
                ops,
                hints(ops, task.mode),
                m.reasons,
            )
        )
    return None, [], results


def run_check(
    sandbox: Path, json_out: Path | None = None, control: Path | None = None
) -> tuple[str, int, CheckResult | None]:
    start = time.perf_counter()
    control = control or sandbox
    task = Task.load(control)
    (sandbox / HISTORY).mkdir(exist_ok=True)
    state = State.load(sandbox)
    reason = _stop_reason(state, task)
    if reason is not None:
        return stop_line(reason), EXIT_STOP, None

    state.checks += 1
    n = state.checks
    candidate = (sandbox / "candidate.c").read_text(encoding="utf-8", errors="replace")
    (sandbox / HISTORY / f"{n:03d}.c").write_text(candidate, encoding="utf-8")

    rejected, errors, results = evaluate(
        sandbox, task, candidate, sandbox / HISTORY / "build", control
    )
    if rejected is not None:
        result = CheckResult(n, "rejected", 0.0, False, 0.0, reason=rejected)
        text = f"check {n}/{task.max_checks} | REJECTED: {rejected}"
        return _finish(sandbox, task, state, result, text, start, json_out)

    if errors:
        result = CheckResult(n, "compile_fail", 0.0, False, 0.0, errors=errors)
        text = "\n".join([f"check {n}/{task.max_checks} | COMPILE ERROR", *errors])
        return _finish(sandbox, task, state, result, text, start, json_out)

    current = min(display_score(r) for r in results)
    matched = all(r.match for r in results)
    if matched and task.protos_users:
        broken = users_rejection(
            task, extract_protos(candidate), control, sandbox / HISTORY / "build" / "users"
        )
        if broken is not None:
            result = CheckResult(n, "rejected", 0.0, False, 0.0, reason=broken)
            text = f"check {n}/{task.max_checks} | REJECTED: {broken}"
            return _finish(sandbox, task, state, result, text, start, json_out)
    result = CheckResult(
        n,
        "match" if matched else "nonmatch",
        100.0 if matched else current,
        matched,
        0.0,
        versions={
            r.version: {
                "match": r.match,
                "score": display_score(r),
                "reasons": list(r.reasons),
                "hints": [rule for rule, _ in r.hints],
            }
            for r in results
        },
    )
    best = max(state.best_score, result.score)
    text = (
        render_match(n, task.max_checks)
        if matched
        else render_result(n, task.max_checks, current, best, results)
    )
    return _finish(sandbox, task, state, result, text, start, json_out)


def _finish(
    sandbox: Path,
    task: Task,
    state: State,
    result: CheckResult,
    text: str,
    start: float,
    json_out: Path | None,
) -> tuple[str, int, CheckResult]:
    if result.score > state.best_score:
        state.best_score, state.best_check, state.since_best = result.score, result.check, 0
    else:
        state.since_best += 1
    state.save(sandbox)
    result.seconds = round(time.perf_counter() - start, 3)
    if not result.match:
        result.stop = _stop_reason(state, task)
    payload = json.dumps(asdict(result), indent=2)
    (sandbox / HISTORY / f"{result.check:03d}.json").write_text(payload, encoding="utf-8")
    if json_out is not None:
        json_out.write_text(payload, encoding="utf-8")
    if result.match:
        return text, EXIT_MATCH, result
    if result.stop is not None:
        return f"{text}\n{stop_line(result.stop)}", EXIT_STOP, result
    return text, EXIT_NO_MATCH, result
