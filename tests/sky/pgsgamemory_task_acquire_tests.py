"""
Integration tests of `PgSGAMemory.task_slice_acquire` (memory.tasks.prd.md §7.1): eligibility gates, seq order,
priority (nice, sd_utc), spread rotation, retry back-off (§5.2) and concurrent workers (SKIP LOCKED)

Copyright (C) 2020 - 2026 Azist, MIT License
"""

import asyncio

import azos.sky.constraints as sz
from azos.sky.pgsgamemory import PgSGAMemory

from pgsgamemory_harness import TEST_APP, TEST_CMP, PgSGAMemoryTestHarness


class TestPgSGAMemoryTaskAcquire(PgSGAMemoryTestHarness):

    #region eligibility gates

    def test_created_not_acquirable_01(self):
        """Status 0 is not acquirable: the TID gates the start"""
        async def body(mem: PgSGAMemory):
            await self.create_task(mem)
            assert await self.acquire(mem) is None
        self.run(body)


    def test_acquire_01(self):
        """Acquire sets slice 100, run_count 1, start/status stamps and returns slice + task details"""
        async def body(mem: PgSGAMemory):
            h = await self.create_started(mem, slices=2, args={"task": "args"})
            acq = await self.acquire(mem)
            assert acq is not None
            assert acq.slice.g_task == h.g_task and acq.slice.seq == 0 and acq.slice.ctag == h.ctag
            assert acq.slice.status == sz.SLICE_STATUS_RUNNING and acq.slice.run_count == 1
            assert acq.slice.args == {"i": 0} and acq.slice.start_utc is not None
            assert acq.task.gdid == h.g_task and acq.task.args == {"task": "args"} and acq.task.slice_timeout_sec == 60
            row = await self.slice_row(mem, acq.slice.gdid)
            assert row["status"] == 100 and row["run_count"] == 1 and row["start_utc"] == row["status_utc"]
            assert row["start_host"] == mem.chassis.host
        self.run(body)


    def test_seq_order_then_none_01(self):
        """Slices of one task come in seq order, then nothing"""
        async def body(mem: PgSGAMemory):
            await self.create_started(mem, slices=3)
            got = [await self.acquire(mem) for _ in range(4)]
            assert [a.slice.seq for a in got[:3]] == [0, 1, 2]
            assert got[3] is None
        self.run(body)


    def test_app_cmp_match_01(self):
        """Only the matching app:component gets the slices"""
        async def body(mem: PgSGAMemory):
            await self.create_started(mem)
            assert await self.acquire(mem, app="other-app") is None
            assert await self.acquire(mem, cmp="other-cmp") is None
            assert await self.acquire(mem, TEST_APP, TEST_CMP) is not None
        self.run(body)


    def test_past_end_date_not_acquirable_01(self):
        """A running task past ed_utc gives no new work"""
        async def body(mem: PgSGAMemory):
            await self.create_started(mem, duration=60)
            with self.clock_shift(61):
                assert await self.acquire(mem) is None
            assert await self.acquire(mem) is not None
        self.run(body)


    def test_terminal_task_not_acquirable_01(self):
        """Killed / bad-request tasks give no new work (§7.2)"""
        async def body(mem: PgSGAMemory):
            h1 = await self.create_started(mem)
            h2 = await self.create_started(mem)
            assert await mem.task_kill(h1, "k", None)
            assert await mem.task_set_bad_request(h2, "b", None)
            assert await self.acquire(mem) is None
        self.run(body)


    def test_retrying_task_acquirable_01(self):
        """A task in 120 still gives work"""
        async def body(mem: PgSGAMemory):
            h = await self.create_started(mem, slices=2)
            await self.execute(mem, 'UPDATE tbl_task SET "status" = 120 WHERE "gdid" = $1', h.g_task)
            assert await self.acquire(mem) is not None
        self.run(body)

    #endregion


    #region priority and spread

    def test_nice_priority_01(self):
        """A lower nice task is fully drained before a higher nice one, even with spread on"""
        async def body(mem: PgSGAMemory):
            low = await self.create_started(mem, slices=3, nice=5)
            high = await self.create_started(mem, slices=3, nice=-5)
            got = [(await self.acquire(mem)).slice.g_task for _ in range(6)]
            assert got == [high.g_task] * 3 + [low.g_task] * 3
        self.run(body)


    def test_spread_off_strict_order_01(self):
        """spread = 1: strict (nice, sd_utc) order, the earliest task is drained first"""
        async def body(mem: PgSGAMemory):
            later = await self.create_started(mem, slices=2, start_in=-10)
            earlier = await self.create_started(mem, slices=2, start_in=-20)
            got = [(await self.acquire(mem)).slice.g_task for _ in range(4)]
            assert got == [earlier.g_task] * 2 + [later.g_task] * 2
        self.run(body, task_acquire_spread=1)


    def test_spread_rotates_tasks_01(self):
        """spread = 4 with 4 equal-priority tasks: 4 consecutive acquires of one process hit 4 different tasks"""
        async def body(mem: PgSGAMemory):
            tasks = {(await self.create_started(mem, slices=4, start_in=-10 - i)).g_task for i in range(4)}
            got = [(await self.acquire(mem)).slice.g_task for _ in range(4)]
            assert set(got) == tasks
            # and the next round again covers all of them
            got = [(await self.acquire(mem)).slice.g_task for _ in range(4)]
            assert set(got) == tasks
        self.run(body, task_acquire_spread=4)


    def test_spread_never_jumps_priority_01(self):
        """With spread on, a single best-nice task gets all the picks while it has work"""
        async def body(mem: PgSGAMemory):
            best = await self.create_started(mem, slices=4, nice=0)
            for _ in range(3):
                await self.create_started(mem, slices=4, nice=1)
            got = [(await self.acquire(mem)).slice.g_task for _ in range(4)]
            assert got == [best.g_task] * 4
        self.run(body, task_acquire_spread=4)


    def test_spread_skips_tasks_without_work_01(self):
        """A task whose slices are all in flight does not block the queue"""
        async def body(mem: PgSGAMemory):
            first = await self.create_started(mem, slices=1, start_in=-20)
            second = await self.create_started(mem, slices=2, start_in=-10)
            a1 = await self.acquire(mem)
            a2 = await self.acquire(mem)
            a3 = await self.acquire(mem)
            assert {a.slice.g_task for a in (a1, a2, a3)} == {first.g_task, second.g_task}
            assert await self.acquire(mem) is None
        self.run(body, task_acquire_spread=1)

    #endregion


    #region back-off (§5.2)

    def test_backoff_01(self):
        """A failed slice (120) is not re-acquirable before back-off, then it is with run_count 2"""
        async def body(mem: PgSGAMemory):
            await self.create_started(mem, slices=1, retry_limit=3)
            acq = await self.acquire(mem)
            await mem.task_slice_release_failed(acq, "fail", RuntimeError("x"))
            assert (await self.slice_row(mem, acq.slice.gdid))["status"] == sz.SLICE_STATUS_RETRYING
            assert await self.acquire(mem) is None                  # base 5 s * 0.8..1.2 jitter >= 4 s
            with self.clock_shift(3):
                assert await self.acquire(mem) is None
            with self.clock_shift(7):
                again = await self.acquire(mem)
            assert again is not None and again.slice.gdid == acq.slice.gdid and again.slice.run_count == 2
        self.run(body)


    def test_backoff_grows_and_caps_01(self):
        """Back-off doubles per run (base 10: run 2 waits >= 16 s) and is capped (cap 20 s: <= 24 s with jitter)"""
        async def body(mem: PgSGAMemory):
            await self.create_started(mem, slices=1, retry_limit=5)
            acq = await self.acquire(mem)
            await mem.task_slice_release_failed(acq, "f1", RuntimeError("x"))
            with self.clock_shift(13):                      # run 1 back-off = 10 * 0.8..1.2 <= 12 s
                acq = await self.acquire(mem)
                assert acq is not None and acq.slice.run_count == 2
                await mem.task_slice_release_failed(acq, "f2", RuntimeError("x"))
            with self.clock_shift(13 + 15):                 # run 2 = min(20, 10 * 2) = 20 * 0.8 >= 16 s
                assert await self.acquire(mem) is None
            with self.clock_shift(13 + 25):                 # cap 20 * 1.2 = 24 s
                acq = await self.acquire(mem)
                assert acq is not None and acq.slice.run_count == 3
                await mem.task_slice_release_failed(acq, "f3", RuntimeError("x"))
            with self.clock_shift(13 + 25 + 25):            # run 3 = min(20, 40) = 20: capped, <= 24 s
                acq = await self.acquire(mem)
                assert acq is not None and acq.slice.run_count == 4
        self.run(body, slice_backoff_base_sec=10, slice_backoff_cap_sec=20)


    def test_backoff_does_not_block_fresh_slices_01(self):
        """While one slice backs off, the task's fresh slices are still handed out"""
        async def body(mem: PgSGAMemory):
            await self.create_started(mem, slices=2)
            a0 = await self.acquire(mem)
            await mem.task_slice_release_failed(a0, "f", RuntimeError("x"))
            a1 = await self.acquire(mem)
            assert a1 is not None and a1.slice.seq == 1
        self.run(body)

    #endregion


    #region concurrency

    def test_concurrent_workers_distinct_01(self):
        """Concurrent acquires never hand out the same slice; every slice is handed out exactly once overall"""
        async def body(mem: PgSGAMemory):
            await self.create_started(mem, slices=8)
            await self.create_started(mem, slices=8)
            got = await asyncio.gather(*(self.acquire(mem) for _ in range(12)))
            ids = [a.slice.gdid for a in got if a is not None]
            assert len(ids) == len(set(ids))
            # a transient None under contention is accepted; sequential calls pick up the rest
            while (a := await self.acquire(mem)) is not None:
                ids.append(a.slice.gdid)
            assert len(ids) == len(set(ids)) == 16
            assert await self.count(mem, "tbl_taskslice", '"status" = 100 AND "run_count" = 1') == 16
        self.run(body)

    #endregion
