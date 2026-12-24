"""
Integration tests of the task invariant daemon (TID) `ensure_task_invariants` (memory.tasks.prd.md §4-§6):
start gating, antecedents, success / autofail / manual / partial / expiry stamps, the abandoned slice reaper,
no-op suppression and keyset paging without starvation. Time is moved with `clock_shift`, no sleeping

Copyright (C) 2020 - 2026 Azist, MIT License
"""

import pytest

import azos.sky.constraints as sz
from azos.sky.pgsgamemory import PgSGAMemory

from pgsgamemory_harness import PgSGAMemoryTestHarness


class TestPgSGAMemoryTaskTid(PgSGAMemoryTestHarness):

    async def _finish_all(self, mem: PgSGAMemory, ok: bool = True) -> int:
        """Acquires and releases every currently acquirable slice; returns how many"""
        n = 0
        while (acq := await self.acquire(mem)) is not None:
            if ok:
                await mem.task_slice_release_success(acq, "ok", None)
            else:
                await mem.task_slice_release_failed(acq, "fail", RuntimeError("x"))
            n += 1
        return n


    #region start (R-NEW-*)

    def test_start_01(self):
        """R-NEW-7: a startable task goes 0 -> 100 'started', stamped by this host"""
        async def body(mem: PgSGAMemory):
            h = await self.create_task(mem)
            await self.tid(mem)
            t = await self.task_row(mem, h.g_task)
            assert t["status"] == sz.TASK_STATUS_RUNNING and t["status_msg"] == "started"
            assert t["status_host"] == mem.chassis.host
        self.run(body)


    def test_start_waits_for_start_date_01(self):
        """R-NEW-6: stays 0 before sd_utc, starts once the clock passes it"""
        async def body(mem: PgSGAMemory):
            h = await self.create_task(mem, start_in=120)
            await self.tid(mem)
            assert await self.task_status(mem, h.g_task) == 0
            with self.clock_shift(121):
                await self.tid(mem)
            assert await self.task_status(mem, h.g_task) == 100
        self.run(body)


    def test_expired_before_start_01(self):
        """R-NEW-2: never started before ed_utc -> 600"""
        async def body(mem: PgSGAMemory):
            h = await self.create_task(mem, start_in=60, duration=60)
            with self.clock_shift(121):
                await self.tid(mem)
            t = await self.task_row(mem, h.g_task)
            assert t["status"] == sz.TASK_STATUS_STALE and t["status_msg"] == "expired before start"
        self.run(body)


    def test_no_slices_01(self):
        """R-NEW-1: a task without slices (foreign insert) -> 400"""
        async def body(mem: PgSGAMemory):
            h = await self.create_task(mem, slices=1)
            await self.execute(mem, 'DELETE FROM tbl_taskslice WHERE "g_task" = $1', h.g_task)
            await self.tid(mem)
            t = await self.task_row(mem, h.g_task)
            assert t["status"] == sz.TASK_STATUS_BAD_REQUEST and t["status_msg"] == "no slices"
        self.run(body)

    #endregion


    #region antecedent (§4.3)

    def test_antecedent_missing_01(self):
        async def body(mem: PgSGAMemory):
            h = await self.create_task(mem, g_antecedent=987654321)
            await self.tid(mem)
            t = await self.task_row(mem, h.g_task)
            assert t["status"] == sz.TASK_STATUS_STALE and t["status_msg"] == "antecedent missing"
        self.run(body)


    def test_antecedent_wait_then_success_01(self):
        """Waits while the antecedent runs, starts once it succeeded"""
        async def body(mem: PgSGAMemory):
            a = await self.create_task(mem, slices=1)
            b = await self.create_task(mem, g_antecedent=a.g_task, component="other-cmp")
            await self.tid(mem)
            assert await self.task_status(mem, a.g_task) == 100
            assert await self.task_status(mem, b.g_task) == 0          # antecedent running
            await self._finish_all(mem)
            await self.tid(mem)
            assert await self.task_status(mem, a.g_task) == 200
            await self.tid(mem)                                        # B sees A terminal
            assert await self.task_status(mem, b.g_task) == 100
        self.run(body)


    @pytest.mark.parametrize("ant_success, expected", [(True, sz.TASK_STATUS_STALE), (False, sz.TASK_STATUS_RUNNING)])
    def test_antecedent_killed_01(self, ant_success, expected):
        """Killed antecedent: rejected when success is required, accepted otherwise"""
        async def body(mem: PgSGAMemory):
            a = await self.create_task(mem)
            assert await mem.task_kill(a, "kill", None)
            b = await self.create_task(mem, g_antecedent=a.g_task, antecedent_success=ant_success)
            await self.tid(mem)
            t = await self.task_row(mem, b.g_task)
            assert t["status"] == expected
            if expected == sz.TASK_STATUS_STALE:
                assert t["status_msg"] == "antecedent outcome"
        self.run(body)


    def test_antecedent_self_reference_goes_stale_at_end_01(self):
        """A self-referencing task never starts; it goes stale at ed_utc (R-NEW-2)"""
        async def body(mem: PgSGAMemory):
            h = await self.create_task(mem, duration=60)
            await self.execute(mem, 'UPDATE tbl_task SET "g_antecedent" = "gdid" WHERE "gdid" = $1', h.g_task)
            await self.tid(mem)
            assert await self.task_status(mem, h.g_task) == 0
            with self.clock_shift(61):
                await self.tid(mem)
            assert await self.task_status(mem, h.g_task) == sz.TASK_STATUS_STALE
        self.run(body)

    #endregion


    #region running (R-RUN-*)

    def test_success_01(self):
        """R-RUN-2: all slices succeeded -> 200 'all slices ok'"""
        async def body(mem: PgSGAMemory):
            h = await self.create_started(mem, slices=3)
            assert await self._finish_all(mem) == 3
            await self.tid(mem)
            t = await self.task_row(mem, h.g_task)
            assert t["status"] == sz.TASK_STATUS_SUCCEEDED and t["status_msg"] == "all slices ok"
        self.run(body)


    def test_success_after_end_date_01(self):
        """R-RUN-2 beats expiry: finished work is success even after ed_utc + grace"""
        async def body(mem: PgSGAMemory):
            h = await self.create_started(mem, slices=1, duration=60)
            acq = await self.acquire(mem)
            with self.clock_shift(3600):
                await mem.task_slice_release_success(acq, "late but ok", None)
                await self.tid(mem)
            assert await self.task_status(mem, h.g_task) == sz.TASK_STATUS_SUCCEEDED
        self.run(body)


    def test_autofail_01(self):
        """R-RUN-3: autofail mode, a permanently failed slice fails the task at once (others still pending)"""
        async def body(mem: PgSGAMemory):
            h = await self.create_started(mem, slices=3, retry_limit=0, mode=sz.TASK_MODE_AUTOFAIL)
            acq = await self.acquire(mem)
            await mem.task_slice_release_failed(acq, "boom", RuntimeError("x"))
            await self.tid(mem)
            t = await self.task_row(mem, h.g_task)
            assert t["status"] == sz.TASK_STATUS_FAILED and t["status_msg"] == "slice failed"
            assert await self.acquire(mem) is None  # remaining slices are never handed out
        self.run(body)


    def test_partial_retrying_01(self):
        """R-RUN-5: a failed slice with retries left -> 120, which is sticky and then succeeds"""
        async def body(mem: PgSGAMemory):
            h = await self.create_started(mem, slices=2, retry_limit=2)
            acq = await self.acquire(mem)
            await mem.task_slice_release_failed(acq, "f", RuntimeError("x"))
            await self.tid(mem)
            t = await self.task_row(mem, h.g_task)
            assert t["status"] == sz.TASK_STATUS_RETRYING and t["status_msg"] == "retries/failures"
            with self.clock_shift(400):
                assert await self._finish_all(mem) == 2
                await self.tid(mem)
            assert await self.task_status(mem, h.g_task) == sz.TASK_STATUS_SUCCEEDED
        self.run(body)


    def test_manual_mode_stays_running_01(self):
        """Manual mode: a failed slice never fails the task nor makes it stale; an admin must kill it"""
        async def body(mem: PgSGAMemory):
            h = await self.create_started(mem, slices=2, retry_limit=0, mode=sz.TASK_MODE_MANUAL, duration=60)
            acq = await self.acquire(mem)
            await mem.task_slice_release_failed(acq, "f", RuntimeError("x"))
            await self.tid(mem)
            assert await self.task_status(mem, h.g_task) == sz.TASK_STATUS_RETRYING
            with self.clock_shift(24 * 3600):
                await self.tid(mem, 2)
            assert await self.task_status(mem, h.g_task) == sz.TASK_STATUS_RETRYING
            assert await mem.task_kill(h, "admin stop", None)
        self.run(body)


    def test_expired_while_running_01(self):
        """R-RUN-4: past ed + grace with nothing in flight and no failure -> 600"""
        async def body(mem: PgSGAMemory):
            h = await self.create_started(mem, slices=2, duration=60)
            with self.clock_shift(60 + 50):                 # past ed, within grace (exact boundary: eval tests)
                await self.tid(mem)
            assert await self.task_status(mem, h.g_task) == 100
            with self.clock_shift(60 + 70):
                await self.tid(mem)
            t = await self.task_row(mem, h.g_task)
            assert t["status"] == sz.TASK_STATUS_STALE and t["status_msg"] == "expired while running"
        self.run(body)


    def test_expiry_waits_for_in_flight_01(self):
        """R-RUN-4 does not fire while a slice is in flight; it fires once the slice is released"""
        async def body(mem: PgSGAMemory):
            h = await self.create_started(mem, slices=2, duration=60, slice_timeout_sec=3600)
            acq = await self.acquire(mem)
            with self.clock_shift(200):
                await self.tid(mem)
                assert await self.task_status(mem, h.g_task) == 100
                await mem.task_slice_release_success(acq, "ok", None)
                await self.tid(mem)
            assert await self.task_status(mem, h.g_task) == sz.TASK_STATUS_STALE
        self.run(body)

    #endregion


    #region reaper (§5.3)

    def test_reaper_retry_01(self):
        """A slice in flight past slice_timeout_sec is reaped to 120 'abandoned' and the task becomes 120"""
        async def body(mem: PgSGAMemory):
            h = await self.create_started(mem, slices=1, slice_timeout_sec=30, retry_limit=1)
            acq = await self.acquire(mem)
            with self.clock_shift(29):
                await self.tid(mem)
            assert (await self.slice_row(mem, acq.slice.gdid))["status"] == 100
            with self.clock_shift(31):
                await self.tid(mem)
            row = await self.slice_row(mem, acq.slice.gdid)
            assert row["status"] == 120 and row["status_msg"] == "abandoned"
            assert row["result"] == {"error": "abandoned: slice timeout"}
            assert await self.task_status(mem, h.g_task) == sz.TASK_STATUS_RETRYING
        self.run(body)


    def test_reaper_exhausted_fails_task_01(self):
        """Reaping the last allowed run -> slice 500 -> autofail task 500 in the same cycle"""
        async def body(mem: PgSGAMemory):
            h = await self.create_started(mem, slices=2, slice_timeout_sec=30, retry_limit=0)
            acq = await self.acquire(mem)
            with self.clock_shift(31):
                await self.tid(mem)
            assert (await self.slice_row(mem, acq.slice.gdid))["status"] == 500
            assert await self.task_status(mem, h.g_task) == sz.TASK_STATUS_FAILED
        self.run(body)


    def test_reaper_per_task_timeout_01(self):
        """Each task's own slice_timeout_sec is honored"""
        async def body(mem: PgSGAMemory):
            await self.create_started(mem, slices=1, slice_timeout_sec=30, start_in=-20)
            await self.create_started(mem, slices=1, slice_timeout_sec=300, start_in=-10)
            fast = await self.acquire(mem)
            slow = await self.acquire(mem)
            assert fast.task.slice_timeout_sec == 30 and slow.task.slice_timeout_sec == 300
            with self.clock_shift(60):
                await self.tid(mem)
            assert (await self.slice_row(mem, fast.slice.gdid))["status"] == 120
            assert (await self.slice_row(mem, slow.slice.gdid))["status"] == 100
        self.run(body, task_acquire_spread=1)


    def test_reaper_then_full_recovery_01(self):
        """Killed worker: slice reaped -> retried by another worker -> task reaches 200"""
        async def body(mem: PgSGAMemory):
            h = await self.create_started(mem, slices=2, slice_timeout_sec=30, retry_limit=2)
            await self.acquire(mem)                         # worker dies holding it
            other = await self.acquire(mem)
            await mem.task_slice_release_success(other, "ok", None)
            with self.clock_shift(31):
                await self.tid(mem)
            with self.clock_shift(31 + 10):
                assert await self._finish_all(mem) == 1
                await self.tid(mem)
            assert await self.task_status(mem, h.g_task) == sz.TASK_STATUS_SUCCEEDED
        self.run(body)


    def test_reaper_handles_terminal_task_slices_01(self):
        """In-flight slices of a killed task are still reaped (§7.2), the task stays killed"""
        async def body(mem: PgSGAMemory):
            h = await self.create_started(mem, slices=1, slice_timeout_sec=30)
            acq = await self.acquire(mem)
            assert await mem.task_kill(h, "kill", None)
            with self.clock_shift(31):
                await self.tid(mem)
            assert (await self.slice_row(mem, acq.slice.gdid))["status"] == 120
            assert await self.task_status(mem, h.g_task) == sz.TASK_STATUS_KILLED
        self.run(body)

    #endregion


    #region no-op suppression and paging (§4.0, §6.2)

    def test_no_op_suppression_01(self):
        """R-G3: repeated cycles do not rewrite an unchanged status (status_utc stays)"""
        async def body(mem: PgSGAMemory):
            h = await self.create_started(mem, slices=2)
            before = await self.task_row(mem, h.g_task)
            with self.clock_shift(5):
                await self.tid(mem, 3)
            after = await self.task_row(mem, h.g_task)
            assert after["status"] == before["status"] and after["status_utc"] == before["status_utc"]
        self.run(body)


    def test_paging_no_starvation_01(self):
        """
        More permanently-waiting tasks than one page do not starve later ones: with batch size 2 and 5 waiting tasks
        created first, a startable task created last starts within one full sweep (§11.5)
        """
        async def body(mem: PgSGAMemory):
            waiting = [await self.create_task(mem, start_in=3600) for _ in range(5)]
            last = await self.create_task(mem)
            cycles = 0
            while await self.task_status(mem, last.g_task) == 0:
                await self.tid(mem)
                cycles += 1
                assert cycles <= 4, "the last task was never reached"
            assert cycles == 3                              # pages: [w1 w2] [w3 w4] [w5 last]
            assert all([await self.task_status(mem, w.g_task) == 0 for w in waiting])
        self.run(body, tid_batch_size=2)

    #endregion
