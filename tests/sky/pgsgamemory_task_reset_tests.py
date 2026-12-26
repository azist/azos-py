"""
Integration tests of the admin slice rerun `task_slice_reset` (memory.tasks.prd.md §7.6): a FAILED (500) slice of a
running MANUAL task goes back to RETRYING (120) for exactly one more execution; everything else is refused (False)

Copyright (C) 2020 - 2026 Azist, MIT License
"""

import azos.sky.constraints as sz
from azos.sky.pgsgamemory import PgSGAMemory
from azos.sky.sgamemory import TaskAcquiredSlice, TaskHandle, TaskSliceHandle

from pgsgamemory_harness import PgSGAMemoryTestHarness

BACKOFF_PASSED = 400  # seconds: past any retry back-off (cap 300 s + 20% jitter)


def _handle(acq: TaskAcquiredSlice) -> TaskSliceHandle:
    return TaskSliceHandle(g_task=acq.slice.g_task, ctag=acq.slice.ctag, g_slice=acq.slice.gdid)


class TestPgSGAMemoryTaskReset(PgSGAMemoryTestHarness):

    async def failed_manual(self, mem: PgSGAMemory, **kw) -> TaskAcquiredSlice:
        """Creates a running MANUAL task (no retries) whose single slice is FAILED (500); returns the failed attempt"""
        kw.setdefault("slices", 1)
        await self.create_started(mem, mode=sz.TASK_MODE_MANUAL, retry_limit=0, **kw)
        acq = await self.acquire(mem)
        assert acq is not None
        await mem.task_slice_release_failed(acq, "boom", RuntimeError("boom"))
        assert (await self.slice_row(mem, acq.slice.gdid))["status"] == sz.SLICE_STATUS_FAILED
        await self.tid(mem)  # manual: the task stays running with F > 0
        assert await self.task_status(mem, acq.slice.g_task) == sz.TASK_STATUS_RETRYING
        return acq


    def test_reset_01(self):
        """500 -> 120: message stored, run_count and previous result kept"""
        async def body(mem: PgSGAMemory):
            acq = await self.failed_manual(mem)
            before = await self.slice_row(mem, acq.slice.gdid)
            with self.clock_shift(5):
                assert await mem.task_slice_reset(_handle(acq), "admin rerun") is True
            row = await self.slice_row(mem, acq.slice.gdid)
            assert row["status"] == sz.SLICE_STATUS_RETRYING and row["status_msg"] == "admin rerun"
            assert row["run_count"] == 1
            assert row["result"] == before["result"] and row["result"]["error"]["msg"] == "boom"
            assert (row["status_utc"] - before["status_utc"]).total_seconds() >= 5
        self.run(body)


    def test_reset_rerun_succeeds_task_01(self):
        """The reset slice is acquired again (run_count 2) and its success lets the task succeed"""
        async def body(mem: PgSGAMemory):
            acq = await self.failed_manual(mem)
            assert await mem.task_slice_reset(_handle(acq), "rerun")
            with self.clock_shift(BACKOFF_PASSED):
                again = await self.acquire(mem)
                assert again is not None and again.slice.gdid == acq.slice.gdid and again.slice.run_count == 2
                await mem.task_slice_release_success(again, "ok", {"r": 1})
                await self.tid(mem)
                assert await self.task_status(mem, acq.slice.g_task) == sz.TASK_STATUS_SUCCEEDED
        self.run(body)


    def test_reset_grants_one_more_try_01(self):
        """A failure of the rerun is permanent at once (500) even with retry_limit > 0; the task stays stuck in 120"""
        async def body(mem: PgSGAMemory):
            await self.create_started(mem, slices=1, mode=sz.TASK_MODE_MANUAL, retry_limit=1)
            shift = 0
            for _ in range(2):  # 120, then 500
                with self.clock_shift(shift):
                    acq = await self.acquire(mem)
                    assert acq is not None
                    await mem.task_slice_release_failed(acq, "x", RuntimeError("x"))
                shift += BACKOFF_PASSED
            assert (await self.slice_row(mem, acq.slice.gdid))["status"] == sz.SLICE_STATUS_FAILED

            with self.clock_shift(shift):
                assert await mem.task_slice_reset(_handle(acq), "rerun")
            with self.clock_shift(shift + BACKOFF_PASSED):
                again = await self.acquire(mem)
                assert again is not None and again.slice.run_count == 3
                await mem.task_slice_release_failed(again, "again", RuntimeError("again"))
                assert (await self.slice_row(mem, acq.slice.gdid))["status"] == sz.SLICE_STATUS_FAILED
                await self.tid(mem)
                assert await self.task_status(mem, acq.slice.g_task) == sz.TASK_STATUS_RETRYING
        self.run(body)


    def test_reset_repeatable_01(self):
        """The admin can reset the same slice again after each failed rerun (run_count keeps growing)"""
        async def body(mem: PgSGAMemory):
            acq = await self.failed_manual(mem)
            shift = 0
            for run in (2, 3):
                with self.clock_shift(shift):
                    assert await mem.task_slice_reset(_handle(acq), "rerun")
                shift += BACKOFF_PASSED
                with self.clock_shift(shift):
                    again = await self.acquire(mem)
                    assert again is not None and again.slice.run_count == run
                    await mem.task_slice_release_failed(again, "x", RuntimeError("x"))
                    assert (await self.slice_row(mem, acq.slice.gdid))["status"] == sz.SLICE_STATUS_FAILED
        self.run(body)


    def test_reset_tid_keeps_task_running_01(self):
        """After the reset (F = 0) and before the rerun the TID leaves the task running"""
        async def body(mem: PgSGAMemory):
            acq = await self.failed_manual(mem)
            assert await mem.task_slice_reset(_handle(acq), "rerun")
            await self.tid(mem)
            assert await self.task_status(mem, acq.slice.g_task) == sz.TASK_STATUS_RETRYING
        self.run(body)


    def test_reset_past_end_utc_goes_stale_01(self):
        """Past end_utc the reset is accepted but too late: no new work is handed out and the TID stamps 600"""
        async def body(mem: PgSGAMemory):
            acq = await self.failed_manual(mem, duration=600)
            with self.clock_shift(3600):
                assert await mem.task_slice_reset(_handle(acq), "too late")
                assert (await self.slice_row(mem, acq.slice.gdid))["status"] == sz.SLICE_STATUS_RETRYING
                assert await self.acquire(mem) is None
                await self.tid(mem)
                assert await self.task_status(mem, acq.slice.g_task) == sz.TASK_STATUS_STALE
        self.run(body)


    def test_reset_message_truncated_and_none_01(self):
        async def body(mem: PgSGAMemory):
            acq = await self.failed_manual(mem)
            assert await mem.task_slice_reset(_handle(acq), "m" * 500)
            assert (await self.slice_row(mem, acq.slice.gdid))["status_msg"] == "m" * sz.TASK_STATUS_MSG_MAX_LEN

            acq2 = await self.failed_manual(mem)
            assert await mem.task_slice_reset(_handle(acq2), "")
            assert (await self.slice_row(mem, acq2.slice.gdid))["status_msg"] is None
        self.run(body)


    #region refused (False, nothing changed)

    def test_reset_autofail_refused_01(self):
        """AUTOFAIL: a failed slice fails the task; reset is refused even before the TID stamps the task 500"""
        async def body(mem: PgSGAMemory):
            await self.create_started(mem, slices=2, retry_limit=0)
            acq = await self.acquire(mem)
            assert acq is not None
            await mem.task_slice_release_failed(acq, "x", RuntimeError("x"))
            assert await self.task_status(mem, acq.slice.g_task) == sz.TASK_STATUS_RUNNING  # not stamped yet
            assert await mem.task_slice_reset(_handle(acq), "rerun") is False
            assert (await self.slice_row(mem, acq.slice.gdid))["status"] == sz.SLICE_STATUS_FAILED
        self.run(body)


    def test_reset_not_failed_slice_refused_01(self):
        """Only 500 can be reset: 0 (created), 100 (running), 120 (retrying) and 200 (succeeded) are refused"""
        async def body(mem: PgSGAMemory):
            await self.create_started(mem, slices=4, mode=sz.TASK_MODE_MANUAL, retry_limit=1)
            running = await self.acquire(mem)
            retrying = await self.acquire(mem)
            done = await self.acquire(mem)
            assert running and retrying and done
            await mem.task_slice_release_failed(retrying, "x", RuntimeError("x"))
            await mem.task_slice_release_success(done, "ok", None)
            created = (await self.slice_rows(mem, running.slice.g_task))[3]
            assert created["status"] == sz.SLICE_STATUS_CREATED

            handles = {sz.SLICE_STATUS_RUNNING: _handle(running), sz.SLICE_STATUS_RETRYING: _handle(retrying),
                       sz.SLICE_STATUS_SUCCEEDED: _handle(done),
                       sz.SLICE_STATUS_CREATED: TaskSliceHandle(g_task=created["g_task"], ctag=running.slice.ctag,
                                                                g_slice=created["gdid"])}
            for status, h in handles.items():
                assert await mem.task_slice_reset(h, "rerun") is False, status
                row = await self.slice_row(mem, h.g_slice)
                assert row["status"] == status and row["status_msg"] != "rerun"
        self.run(body)


    def test_reset_terminal_task_refused_01(self):
        """A killed (terminal) manual task: its failed slice stays 500"""
        async def body(mem: PgSGAMemory):
            acq = await self.failed_manual(mem)
            assert await mem.task_kill(TaskHandle(g_task=acq.slice.g_task, ctag=acq.slice.ctag), "stop")
            assert await mem.task_slice_reset(_handle(acq), "rerun") is False
            assert (await self.slice_row(mem, acq.slice.gdid))["status"] == sz.SLICE_STATUS_FAILED
        self.run(body)


    def test_reset_unknown_or_mismatched_refused_01(self):
        """Unknown slice, or a slice handle with another task id, is refused"""
        async def body(mem: PgSGAMemory):
            acq = await self.failed_manual(mem)
            assert await mem.task_slice_reset(
                TaskSliceHandle(g_task=acq.slice.g_task, ctag=acq.slice.ctag, g_slice=acq.slice.gdid + 999_999), "x") is False
            assert await mem.task_slice_reset(
                TaskSliceHandle(g_task=acq.slice.g_task + 999_999, ctag=acq.slice.ctag, g_slice=acq.slice.gdid), "x") is False
            assert (await self.slice_row(mem, acq.slice.gdid))["status"] == sz.SLICE_STATUS_FAILED
        self.run(body)

    #endregion
