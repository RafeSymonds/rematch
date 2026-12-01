"""mwcc's placement of a data-only file's objects, and its inverse (cases measured on mwcc)."""

from __future__ import annotations

import random

from rematch.integrate.data_order import (
    DataObject,
    definition_order,
    layout_order,
    size_drops,
)


def objs(sizes: list[int], kind: str = ".rodata") -> list[DataObject]:
    return [DataObject(f"o{i}", kind, s) for i, s in enumerate(sizes, 1)]


def names(seq: list[str]) -> list[int]:
    return [int(n[1:]) for n in seq]


def test_equal_sizes_follow_the_heapsort_of_the_reversed_definitions() -> None:
    assert names(layout_order(objs([4] * 6))[".rodata"]) == [5, 4, 3, 2, 1, 6]
    assert names(layout_order(objs([4] * 8))[".rodata"]) == [7, 6, 5, 4, 3, 2, 1, 8]


def test_mixed_sizes_sort_ascending_with_heapsort_ties() -> None:
    got = layout_order(objs([4, 8, 4, 8, 4, 8, 4]))[".rodata"]
    assert names(got) == [1, 5, 7, 3, 2, 4, 6]
    got = layout_order(objs([12, 8, 4, 12, 8, 4]))[".rodata"]
    assert names(got) == [3, 6, 5, 2, 1, 4]


def test_uninitialized_objects_keep_definition_order_ahead_of_the_heap() -> None:
    got = layout_order(objs([4, 8, 4, 5, 4], ".bss"))[".bss"]
    assert names(got) == [5, 3, 1, 4, 2]


def test_shared_section_of_statics_sits_at_its_first_member() -> None:
    defs = [
        DataObject("big", ".rodata", 8),
        DataObject("s1", ".rodata", 4, pooled=True),
        DataObject("s2", ".rodata", 12, pooled=True),
        DataObject("mid", ".rodata", 6),
    ]
    assert layout_order(defs)[".rodata"] == ["s1", "s2", "mid", "big"]


def test_definition_order_reproduces_any_layout_one_file_can_have() -> None:
    rng = random.Random(5)
    for _ in range(200):
        pool = [
            DataObject(
                f"o{i}",
                kind := rng.choice([".rodata", ".data", ".bss"]),
                rng.choice([2, 4, 6, 8, 12]),
                pooled=kind != ".bss" and rng.random() < 0.3,
            )
            for i in range(rng.randint(1, 20))
        ]
        shuffled = pool[:]
        rng.shuffle(shuffled)
        want = layout_order(shuffled)
        order = definition_order(pool, want)
        assert order is not None
        by_name = {o.name: o for o in pool}
        assert layout_order([by_name[n] for n in order]) == want


def test_sizes_that_go_down_need_another_file() -> None:
    pool = objs([4, 16, 8])
    want = {".rodata": ["o1", "o2", "o3"]}
    assert definition_order(pool, want) is None
    assert size_drops(pool, want) == [("o2", "o3")]
