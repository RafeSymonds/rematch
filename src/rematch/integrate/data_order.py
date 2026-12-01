"""Where mwcc places the objects of a C file that holds only data (SPEC §10, Phase 4b).

Measured on mwccarm 2.0 (-O4,p), data-only files: the compiler collects the file's objects in
one list, the uninitialized ones in definition order followed by the initialized ones in
reverse definition order, and heapsorts that list by size (ascending). It then emits each
object in that order: an object something in the file refers to (other data, code, even an
unused static table the compiler drops) joins the one shared section of its kind, created at
its first member's turn, unless it is a one-dimensional byte array (a 2-D byte array or a
struct of bytes is pooled); every other object gets a section of its
own. The linker starts every section on a 4-byte boundary. A file's data is therefore sorted
by size, so data whose sizes go down again came from separate files, and ties follow
definition order in a way `definition_order` inverts.
"""

from __future__ import annotations

import itertools
from collections.abc import Callable, Sequence
from dataclasses import dataclass

UNINITIALIZED = ".bss"


@dataclass(frozen=True)
class DataObject:
    name: str
    kind: str  # the section it is in: ".rodata", ".data", ".bss"
    size: int
    pooled: bool = False  # in its kind's shared section (something in the file refers to it)


def heapsort[T](items: Sequence[T], key: Callable[[T], int]) -> list[T]:
    """Heapsort, ascending, with a max-heap: the order mwcc leaves equal keys in."""
    a = list(items)

    def sift(root: int, end: int) -> None:
        while 2 * root + 1 <= end:
            child, swap = 2 * root + 1, root
            if key(a[swap]) < key(a[child]):
                swap = child
            if child + 1 <= end and key(a[swap]) < key(a[child + 1]):
                swap = child + 1
            if swap == root:
                return
            a[root], a[swap] = a[swap], a[root]
            root = swap

    for start in range((len(a) - 2) // 2, -1, -1):
        sift(start, len(a) - 1)
    for end in range(len(a) - 1, 0, -1):
        a[0], a[end] = a[end], a[0]
        sift(0, end - 1)
    return a


def _input_list(objs: Sequence[DataObject]) -> list[DataObject]:
    uninit = [o for o in objs if o.kind == UNINITIALIZED]
    init = [o for o in objs if o.kind != UNINITIALIZED]
    return uninit + init[::-1]


def emission_order(objs: Sequence[DataObject]) -> list[DataObject]:
    """The order mwcc emits objects defined in the order of `objs`."""
    return heapsort(_input_list(objs), key=lambda o: o.size)


def layout_order(objs: Sequence[DataObject]) -> dict[str, list[str]]:
    """Each kind's object names in address order, for objects defined in the order of `objs`."""
    out: dict[str, list[list[str]]] = {}
    pools: dict[str, list[str]] = {}
    for o in emission_order(objs):
        sections = out.setdefault(o.kind, [])
        if not o.pooled:
            sections.append([o.name])
        elif o.kind in pools:
            pools[o.kind].append(o.name)
        else:
            pools[o.kind] = [o.name]
            sections.append(pools[o.kind])
    return {k: [n for sec in secs for n in sec] for k, secs in out.items()}


def _emission_sequence(objs: list[DataObject], want: list[str]) -> list[DataObject] | None:
    """One kind's objects in an emission order that lays them out as `want`, or None. The
    pooled ones keep their order, the others too, and the pool sits where its first member
    does."""
    by_name = {o.name: o for o in objs}
    pooled = [by_name[n] for n in want if by_name[n].pooled]
    alone = [by_name[n] for n in want if not by_name[n].pooled]
    if not pooled:
        seq = alone
    else:
        first = want.index(pooled[0].name)
        before = [by_name[n] for n in want[:first]]  # all alone
        rest_p, rest_a = pooled[1:], alone[len(before) :]
        seq = [*before, pooled[0]]
        while rest_p or rest_a:
            if rest_a and (not rest_p or rest_a[0].size < rest_p[0].size):
                seq.append(rest_a.pop(0))
            else:
                seq.append(rest_p.pop(0))
    if any(a.size > b.size for a, b in itertools.pairwise(seq)):
        return None
    return seq


def definition_order(objs: Sequence[DataObject], want: dict[str, list[str]]) -> list[str] | None:
    """A definition order that lays each kind's objects out in `want` order (every object
    named once), or None when no order of one file can."""
    by_kind: dict[str, list[DataObject]] = {}
    for o in objs:
        by_kind.setdefault(o.kind, []).append(o)
    if {k: sorted(o.name for o in v) for k, v in by_kind.items()} != {
        k: sorted(v) for k, v in want.items() if v
    }:
        return None
    seqs: dict[str, list[DataObject]] = {}
    for kind, members in by_kind.items():
        seq = _emission_sequence(members, want[kind])
        if seq is None:
            return None
        seqs[kind] = seq
    # place sizes on the input list, run the sort on positions, then put the objects where the
    # sort takes each position
    uninit = sorted(o.size for o in objs if o.kind == UNINITIALIZED)
    init = sorted(o.size for o in objs if o.kind != UNINITIALIZED)
    sizes = uninit + init
    positions = heapsort(range(len(sizes)), key=lambda p: sizes[p])
    heads = {k: 0 for k in seqs}
    at: dict[int, DataObject] = {}
    for p in positions:
        uninitialized = p < len(uninit)
        for kind, seq in seqs.items():
            i = heads[kind]
            if (
                (kind == UNINITIALIZED) == uninitialized
                and i < len(seq)
                and seq[i].size == sizes[p]
            ):
                at[p] = seq[i]
                heads[kind] = i + 1
                break
        else:
            return None
    order = [at[p].name for p in range(len(uninit))]
    order += [at[p].name for p in reversed(range(len(uninit), len(sizes)))]
    by_name = {o.name: o for o in objs}
    if layout_order([by_name[n] for n in order]) != {k: v for k, v in want.items() if v}:
        return None
    return order


def size_drops(objs: Sequence[DataObject], want: dict[str, list[str]]) -> list[tuple[str, str]]:
    """(bigger, smaller) neighbours in `want` that one file cannot hold in that order: the
    places to start a new file. Pooled objects count from the pool's own order."""
    by_name = {o.name: o for o in objs}
    out: list[tuple[str, str]] = []
    for names in want.values():
        for group in (
            [n for n in names if n in by_name and by_name[n].pooled],
            [n for n in names if n in by_name and not by_name[n].pooled],
        ):
            for a, b in itertools.pairwise(group):
                if by_name[a].size > by_name[b].size:
                    out.append((a, b))
    return out
