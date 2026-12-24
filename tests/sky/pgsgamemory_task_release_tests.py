"""
Integration tests of slice release (memory.tasks.prd.md §5.1, §7.3): success, atomic 120/500 failure classification
by `retry_limit`, the release guard (status 100 AND run_count) and oversized results

Copyright (C) 2020 - 2026 Azist, MIT License
"""

import secrets

import pytest

import azos.sky.constraints as sz
from azos.exceptions import AzosError
from azos.sky.pgsgamemory import PgSGAMemory

from pgsgamemory_harness import PgSGAMemoryTestHarness


class TestPgSGAMemoryTaskRelease(PgSGAMemoryTestHarness):

    def test_release_success_01(self):
        """Success: 200, message and result stored, status stamped"""
        async def body(mem: PgSGAMemory):
            await self.create_started(mem, slices=1)
            acq = await self.acquire(mem)
            with self.clock_shift(2):
                await mem.task_slice_release_success(acq, "done", {"rows": 42})
            row = await self.slice_row(mem, acq.slice.gdid)
            assert row["status"] == sz.SLICE_STATUS_SUCCEEDED and row["status_msg"] == "done"
            assert row["result"] == {"rows": 42} and row["run_count"] == 1
            assert (row["status_utc"] - row["start_utc"]).total_seconds() >= 2
        self.run(body)


    def test_release_success_no_result_01(self):
        async def body(mem: PgSGAMemory):
            await self.create_started(mem, slices=1)
            acq = await self.acquire(mem)
            await mem.task_slice_release_success(acq, "", None)
            row = await self.slice_row(mem, acq.slice.gdid)
            assert row["status"] == 200 and row["result"] is None and row["status_msg"] is None
        self.run(body)


    def test_release_failed_retry_01(self):
        """Failure with retries left -> 120, error in result"""
        async def body(mem: PgSGAMemory):
            await self.create_started(mem, slices=1, retry_limit=1)
            acq = await self.acquire(mem)
            await mem.task_slice_release_failed(acq, "oops", ValueError("bad value"))
            row = await self.slice_row(mem, acq.slice.gdid)
            assert row["status"] == sz.SLICE_STATUS_RETRYING and row["status_msg"] == "oops"
            assert row["result"] == {"error": "ValueError: bad value"}
        self.run(body)


    def test_release_failed_no_retries_01(self):
        """retry_limit 0: the first failure is permanent (500)"""
        async def body(mem: PgSGAMemory):
            await self.create_started(mem, slices=1, retry_limit=0)
            acq = await self.acquire(mem)
            await mem.task_slice_release_failed(acq, "oops", RuntimeError("x"))
            assert (await self.slice_row(mem, acq.slice.gdid))["status"] == sz.SLICE_STATUS_FAILED
        self.run(body)


    def test_release_failed_exhausts_retries_01(self):
        """retry_limit 2 = 3 executions: 120, 120, then 500"""
        async def body(mem: PgSGAMemory):
            await self.create_started(mem, slices=1, retry_limit=2)
            statuses = []
            shift = 0
            for run in (1, 2, 3):
                with self.clock_shift(shift):
                    acq = await self.acquire(mem)
                    assert acq is not None and acq.slice.run_count == run
                    await mem.task_slice_release_failed(acq, f"f{run}", RuntimeError("x"))
                statuses.append((await self.slice_row(mem, acq.slice.gdid))["status"])
                shift += 400  # past any back-off (cap 300 s * 1.2)
            assert statuses == [120, 120, 500]
            with self.clock_shift(shift):
                assert await self.acquire(mem) is None  # 500 is final
        self.run(body)


    def test_release_twice_is_dropped_01(self):
        """A second release of the same attempt is a no-op: the first outcome stays"""
        async def body(mem: PgSGAMemory):
            await self.create_started(mem, slices=1)
            acq = await self.acquire(mem)
            await mem.task_slice_release_success(acq, "first", {"n": 1})
            await mem.task_slice_release_failed(acq, "second", RuntimeError("late"))
            await mem.task_slice_release_success(acq, "third", {"n": 3})
            row = await self.slice_row(mem, acq.slice.gdid)
            assert row["status"] == 200 and row["status_msg"] == "first" and row["result"] == {"n": 1}
        self.run(body)


    def test_stale_release_after_reacquire_01(self):
        """
        Worker A's slice is reaped and re-acquired by worker B (run 2): A's late release is dropped and does not
        touch B's attempt; B's release works (§7.3)
        """
        async def body(mem: PgSGAMemory):
            await self.create_started(mem, slices=1, slice_timeout_sec=30, retry_limit=3)
            a = await self.acquire(mem)
            with self.clock_shift(31):
                await self.tid(mem)                       # reaper: 100 -> 120 'abandoned'
            row = await self.slice_row(mem, a.slice.gdid)
            assert row["status"] == 120 and row["status_msg"] == "abandoned"
            with self.clock_shift(31 + 10):               # past back-off
                b = await self.acquire(mem)
                assert b is not None and b.slice.gdid == a.slice.gdid and b.slice.run_count == 2
                await mem.task_slice_release_success(a, "late A", {"who": "A"})
                row = await self.slice_row(mem, a.slice.gdid)
                assert row["status"] == 100 and row["run_count"] == 2 and row["result"] == {"error": "abandoned: slice timeout"}
                await mem.task_slice_release_success(b, "B", {"who": "B"})
            row = await self.slice_row(mem, a.slice.gdid)
            assert row["status"] == 200 and row["result"] == {"who": "B"}
        self.run(body)


    def test_release_of_killed_task_slice_01(self):
        """An in-flight slice of a killed task still records its own outcome; the task stays killed"""
        async def body(mem: PgSGAMemory):
            h = await self.create_started(mem, slices=2)
            acq = await self.acquire(mem)
            assert await mem.task_kill(h, "kill", None)
            await mem.task_slice_release_success(acq, "done", None)
            assert (await self.slice_row(mem, acq.slice.gdid))["status"] == 200
            await self.tid(mem)
            assert await self.task_status(mem, h.g_task) == sz.TASK_STATUS_KILLED
        self.run(body)


    def test_release_msg_truncated_01(self):
        async def body(mem: PgSGAMemory):
            await self.create_started(mem, slices=1)
            acq = await self.acquire(mem)
            await mem.task_slice_release_success(acq, "x" * 300, None)
            assert (await self.slice_row(mem, acq.slice.gdid))["status_msg"] == "x" * sz.TASK_STATUS_MSG_MAX_LEN
        self.run(body)


    def test_release_result_too_big_01(self):
        """
        A result over 256 KB is rejected with AzosError 400 and NOT retried; the slice stays in flight (100) until
        the worker releases it as failed or the reaper picks it up (open issue #9)
        """
        async def body(mem: PgSGAMemory):
            await self.create_started(mem, slices=1)
            acq = await self.acquire(mem)
            with pytest.raises(AzosError) as e:
                await mem.task_slice_release_success(acq, "big", {"blob": secrets.token_hex(200_000)})
            assert e.value.src == 400
            assert (await self.slice_row(mem, acq.slice.gdid))["status"] == 100
            await mem.task_slice_release_failed(acq, "result too big", e.value)
            assert (await self.slice_row(mem, acq.slice.gdid))["status"] == 120
        self.run(body)
