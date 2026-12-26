"""
Query plan tests of the hot task SQL (memory.tasks.prd.md §7.1 "Status values are SQL literals, never parameters"):
the partial indexes `idx_task_runq`, `idx_taskslice_pending`, `idx_taskslice_inflight` and `idx_task_active` are only
usable when the planner can PROVE the query predicate implies the index predicate. asyncpg prepared statements may run
with a GENERIC plan built before parameter values are known, so a status bound as a parameter silently degrades to a
full table scan. Nothing else would catch that regression: results stay correct, only slower.

How: the real statement is `PREPARE`d and explained (`EXPLAIN EXECUTE`, never executed) with
`plan_cache_mode = force_generic_plan`, i.e. exactly the generic plan a prepared statement may use.
`enable_seqscan = off` (transaction local) makes the planner leave the partial index ONLY when it can not prove it usable,
so the test checks index provability, not cost choices of a tiny test DB. `test_self_check_bound_status_degrades_01`
proves the check bites: the same SQL with the status bound as a parameter loses the partial index.

Copyright (C) 2020 - 2026 Azist, MIT License
"""

import json
from datetime import datetime

from azos.db.pgconnector import bind
from azos.sky import pgsgamemory as pgm
from azos.sky.pgsgamemory import PgSGAMemory

from pgsgamemory_harness import PgSGAMemoryTestHarness

NOW = datetime(2026, 6, 1, 10, 0, 0)

# Placeholder values for `bind` (it maps `$name` -> `$n` and ignores the extras); the generic plan does not depend on them
PARAMS = dict(app="app", cmp="cmp", now=NOW, host="h", bo_base=5.0, bo_cap=300.0, spread=4, skip=0, batch=200, cursor=0,
              gdid=1, g_task=1, g_slice=1, run_count=1, observed=100, status=120, msg="m", result=None, data=None)


def _scans(plan: dict) -> set[str]:
    """Index and relation names scanned anywhere in the plan subtree"""
    return {n.get("Index Name") or n.get("Relation Name") or "" for n in _nodes(plan)} - {""}


def _nodes(plan: dict):
    """Yields every node of an EXPLAIN JSON plan tree (depth first), incl. CTE/sub-plan children"""
    yield plan
    for child in plan.get("Plans", ()):
        yield from _nodes(child)


class TestPgSGAMemoryTaskPlan(PgSGAMemoryTestHarness):

    async def plan(self, mem: PgSGAMemory, sql: str, **params) -> list[dict]:
        """
        GENERIC plan of `sql` (with `$name` params) as a flat list of plan nodes; nothing is executed (no ANALYZE).
        The statement is `PREPARE`d server side and explained with `plan_cache_mode = force_generic_plan`, the same plan
        an asyncpg prepared statement may switch to. `EXECUTE` gets NULLs: a forced generic plan does not depend on values.
        (`EXPLAIN (GENERIC_PLAN)` does not work from asyncpg: it must send values for the `$n` placeholders and the
        planner then plans with them - the self check passed with the broken SQL that way)
        """
        text, *args = bind(sql, **params)
        nulls = ", ".join("NULL" for _ in args)  # values are irrelevant to a forced generic plan
        async with self._pool(mem) as conn:
            async with conn.transaction():
                await conn.execute("SET LOCAL enable_seqscan = off")
                await conn.execute("SET LOCAL plan_cache_mode = force_generic_plan")
                await conn.execute(f"PREPARE plan_probe AS {text}")
                try:
                    raw = await conn.fetchval(f"EXPLAIN (FORMAT JSON) EXECUTE plan_probe{f'({nulls})' if args else ''}")
                finally:
                    await conn.execute("DEALLOCATE plan_probe")
        doc = json.loads(raw) if isinstance(raw, str) else raw
        return list(_nodes(doc[0]["Plan"]))

    @staticmethod
    def index_names(nodes: list[dict]) -> set[str]:
        return {n["Index Name"] for n in nodes if "Index Name" in n}

    @staticmethod
    def seq_scans(nodes: list[dict]) -> set[str]:
        return {n.get("Relation Name", "?") for n in nodes if n["Node Type"] == "Seq Scan"}

    @staticmethod
    def show(nodes: list[dict]) -> str:
        """Compact plan rendering for assertion messages"""
        return "; ".join(f'{n["Node Type"]}({n.get("Index Name") or n.get("Relation Name") or ""})' for n in nodes)


    def assert_indexed(self, nodes: list[dict], *indexes: str) -> None:
        """Every index in `indexes` is used and no task/slice table is read by a sequential scan"""
        got = self.index_names(nodes)
        assert set(indexes) <= got, f"missing {set(indexes) - got}: {self.show(nodes)}"
        assert not self.seq_scans(nodes) & {"tbl_task", "tbl_taskslice"}, self.show(nodes)


    def test_acquire_uses_partial_indexes_01(self):
        """Acquire walks `idx_task_runq` and probes `idx_taskslice_pending`: no table scan"""
        async def body(mem: PgSGAMemory):
            nodes = await self.plan(mem, pgm.SQL_TASK_SLICE_ACQUIRE, **PARAMS)
            self.assert_indexed(nodes, "idx_task_runq", "idx_taskslice_pending")
        self.run(body)


    def test_acquire_never_sorts_the_backlog_01(self):
        """
        The task walk follows `idx_task_runq` order and stops after `spread` hits: no Sort may sit above it (a sort of
        all runnable tasks). Small sorts elsewhere are fine: the <= `spread` top tasks, one task's eligible slices
        """
        async def body(mem: PgSGAMemory):
            nodes = await self.plan(mem, pgm.SQL_TASK_SLICE_ACQUIRE, **PARAMS)
            for n in nodes:
                if n["Node Type"] in ("Sort", "Incremental Sort"):
                    assert not {"idx_task_runq", "tbl_task"} & _scans(n), f"backlog sort: {self.show(list(_nodes(n)))}"
        self.run(body)


    def test_reaper_uses_inflight_index_01(self):
        """TID phase 1 finds running slices via `idx_taskslice_inflight`"""
        async def body(mem: PgSGAMemory):
            nodes = await self.plan(mem, pgm.SQL_TID_REAP_SLICES, **PARAMS)
            self.assert_indexed(nodes, "idx_taskslice_inflight")
        self.run(body)


    def test_tid_page_uses_active_index_01(self):
        """TID phase 2 pages live tasks via `idx_task_active` (keyset by gdid) and aggregates slices by task"""
        async def body(mem: PgSGAMemory):
            nodes = await self.plan(mem, pgm.SQL_TID_TASK_PAGE, **PARAMS)
            self.assert_indexed(nodes, "idx_task_active")
        self.run(body)


    def test_point_statements_use_index_01(self):
        """
        Release, reset, terminal calls and the TID stamp touch one row found by an index (the primary key, or for the
        release guard `status = 100` possibly `idx_taskslice_inflight` - both are single row lookups), never a table scan
        """
        async def body(mem: PgSGAMemory):
            for name in ("SQL_TASK_SLICE_RELEASE_SUCCESS", "SQL_TASK_SLICE_RELEASE_FAILED",
                         "SQL_TASK_SLICE_RELEASE_FAILED_PERMANENTLY", "SQL_TASK_SLICE_RELEASE_CONFIRM", "SQL_TASK_SLICE_RESET",
                         "SQL_TASK_KILL", "SQL_TASK_SET_BAD_REQUEST", "SQL_TID_STAMP_TASK"):
                nodes = await self.plan(mem, getattr(pgm, name), **PARAMS)
                assert self.index_names(nodes), f"{name}: {self.show(nodes)}"
                assert not self.seq_scans(nodes) & {"tbl_task", "tbl_taskslice"}, f"{name}: {self.show(nodes)}"
        self.run(body)


    def test_self_check_bound_status_degrades_01(self):
        """
        Proves the check catches the regression: the acquire SQL with the slice status predicate bound as a parameter
        (`= ANY($statuses)`) can not use `idx_taskslice_pending` in a generic plan
        """
        async def body(mem: PgSGAMemory):
            lit = f'IN ({pgm.sz.SLICE_STATUS_CREATED}, {pgm.sz.SLICE_STATUS_RETRYING})'
            assert lit in pgm.SQL_TASK_SLICE_ACQUIRE
            broken = pgm.SQL_TASK_SLICE_ACQUIRE.replace(lit, "= ANY($statuses::smallint[])")
            nodes = await self.plan(mem, broken, statuses=[0, 120], **PARAMS)
            # with enable_seqscan off the planner falls back to any other slice index (e.g. uk_taskslice), not the partial one
            assert "idx_taskslice_pending" not in self.index_names(nodes), self.show(nodes)
        self.run(body)
