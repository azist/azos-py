"""
Integration tests of the task invariant daemon (TID) `ensure_task_invariants` (memory.tasks.prd.md §4-§6):
start gating, antecedents, success / autofail / manual / partial / expiry stamps, the abandoned slice reaper,
no-op suppression, full sweep per run and the TID sweep mutex. Time is moved with `clock_shift`, no sleeping

Copyright (C) 2020 - 2026 Azist, MIT License
"""

import asyncio

import pytest

import azos.sky.constraints as sz
from azos.sky.pgsgamemory import TID_MUTEX_KEY, TID_MUTEX_NS, PgSGAMemory
from azos.sky.sgamemory import MutexSetArgs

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


    @pytest.mark.parametrize("how", ["autofail", "kill"])
    @pytest.mark.parametrize("end", ["success", "retrying", "reaped"])
    def test_antecedent_terminal_in_flight_01(self, how, end):
        """
        R-NEW-5: a terminal antecedent still having a slice in flight (100) holds the dependent task, which starts once that
        slice ends in any way, including 120 (never acquired again as its task is terminal, so it must not be waited on)
        """
        async def body(mem: PgSGAMemory):
            a = await self.create_started(mem, slices=2, retry_limit=1, slice_timeout_sec=60)
            s1, s2 = await self.acquire(mem), await self.acquire(mem)
            assert s1 is not None and s2 is not None
            b = await self.create_task(mem, g_antecedent=a.g_task, antecedent_success=False, component="other-cmp")

            if how == "kill":
                assert await mem.task_kill(a, "kill")
                await mem.task_slice_release_success(s1, "ok", None)
            else:  # s1 exhausts its retries, s2 is still in flight
                await self.execute(mem, 'UPDATE tbl_taskslice SET "status" = 500 WHERE "gdid" = $1', s1.slice.gdid)

            await self.tid(mem, 2)
            assert await self.task_status(mem, a.g_task) == (sz.TASK_STATUS_KILLED if how == "kill" else sz.TASK_STATUS_FAILED)
            assert await self.task_status(mem, b.g_task) == sz.TASK_STATUS_CREATED
            assert await self.acquire(mem, cmp="other-cmp") is None

            shift = 0
            if end == "success":
                await mem.task_slice_release_success(s2, "ok", None)
            elif end == "retrying":
                await mem.task_slice_release_failed(s2, "fail", RuntimeError("x"))
            else:
                shift = 61  # abandoned: the reaper moves it to 120
            with self.clock_shift(shift):
                await self.tid(mem)

            row = await self.slice_row(mem, s2.slice.gdid)
            assert row["status"] == (sz.SLICE_STATUS_SUCCEEDED if end == "success" else sz.SLICE_STATUS_RETRYING)
            assert await self.task_status(mem, b.g_task) == sz.TASK_STATUS_RUNNING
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
            assert row["result"] == {"error": {"type": "SliceTimeout", "msg": "abandoned: slice timeout"}}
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


    def test_full_sweep_one_run_01(self):
        """
        One TID run sweeps ALL live tasks page by page: with batch size 2, 5 permanently waiting tasks created first
        do not delay a startable task created last, it starts in the same run (§6.1)
        """
        async def body(mem: PgSGAMemory):
            waiting = [await self.create_task(mem, start_in=3600) for _ in range(5)]
            last = await self.create_task(mem)
            await self.tid(mem)
            assert await self.task_status(mem, last.g_task) == sz.TASK_STATUS_RUNNING
            assert all([await self.task_status(mem, w.g_task) == 0 for w in waiting])
        self.run(body, tid_batch_size=2)


    def test_full_sweep_exact_pages_01(self):
        """A live set that is an exact multiple of the batch size is fully swept (last page full, then an empty one)"""
        async def body(mem: PgSGAMemory):
            tasks = [await self.create_task(mem) for _ in range(4)]
            await self.tid(mem)
            assert [await self.task_status(mem, t.g_task) for t in tasks] == [sz.TASK_STATUS_RUNNING] * 4
        self.run(body, tid_batch_size=2)


    def test_reaper_full_sweep_one_run_01(self):
        """The reaper also loops batches: 5 abandoned slices are all reaped in one run with batch size 2"""
        async def body(mem: PgSGAMemory):
            h = await self.create_started(mem, slices=5, slice_timeout_sec=30, retry_limit=3)
            acquired = [await self.acquire(mem) for _ in range(5)]
            assert all(a is not None for a in acquired)
            with self.clock_shift(31):
                await self.tid(mem)
            rows = await self.slice_rows(mem, h.g_task)
            assert [r["status"] for r in rows] == [sz.SLICE_STATUS_RETRYING] * 5
            assert await self.task_status(mem, h.g_task) == sz.TASK_STATUS_RETRYING
        self.run(body, tid_batch_size=2)

    #endregion


    #region sweep mutex (§6.3)

    async def _tid_mutex_rows(self, mem: PgSGAMemory):
        return await self.fetch(mem, 'SELECT * FROM tbl_mutex WHERE "ns" = $1 AND "key" = $2', TID_MUTEX_NS, TID_MUTEX_KEY)


    def test_mutex_released_after_sweep_01(self):
        """The sweep runs under the TID mutex and releases it right after; repeated runs each take it again"""
        async def body(mem: PgSGAMemory):
            seen = []
            orig = mem._tid_sweep
            async def spy():
                seen.append(len(await self._tid_mutex_rows(mem)))
                await orig()
            mem._tid_sweep = spy  # type: ignore[method-assign]
            h = await self.create_task(mem)
            await self.tid(mem, cycles=3)
            assert seen == [1, 1, 1]                       # held during every sweep
            assert await self._tid_mutex_rows(mem) == []   # released after
            assert await self.task_status(mem, h.g_task) == sz.TASK_STATUS_RUNNING
        self.run(body)


    def test_mutex_row_01(self):
        """The TID mutex row identifies the sweeping process and uses the configured lease"""
        async def body(mem: PgSGAMemory):
            rows = []
            orig = mem._tid_sweep
            async def spy():
                rows.extend(await self._tid_mutex_rows(mem))
                await orig()
            mem._tid_sweep = spy  # type: ignore[method-assign]
            await self.tid(mem)
            assert len(rows) == 1
            r = rows[0]
            assert r["owner_cmp"] == "sgamemory.tid" and r["description"] == "TID sweep"
            assert r["value"] == f"{mem.chassis.host}/{mem.chassis.instance_id}"
            assert 119 <= (r["end_utc"] - r["set_utc"]).total_seconds() <= 121
        self.run(body, tid_lease_sec=120)


    def test_mutex_held_by_other_skips_01(self):
        """While another process holds the live TID mutex the run does nothing (no error) and the mutex is untouched"""
        async def body(mem: PgSGAMemory):
            other = await mem.mutex_set(MutexSetArgs(owner_app="other", owner_cmp="other", ns=TID_MUTEX_NS,
                                                     key=TID_MUTEX_KEY, value="other", timeout=60, description="other"))
            assert other is not None
            h = await self.create_task(mem)
            await self.tid(mem)
            assert await self.task_status(mem, h.g_task) == 0
            rows = await self._tid_mutex_rows(mem)
            assert [r["gdid"] for r in rows] == [other.g_mutex]
            assert await mem.mutex_release(other) is True
            await self.tid(mem)
            assert await self.task_status(mem, h.g_task) == sz.TASK_STATUS_RUNNING
        self.run(body)


    def test_mutex_of_crashed_holder_expires_01(self):
        """A TID mutex left by a crashed holder blocks sweeps only until its timeout, then the next run takes over"""
        async def body(mem: PgSGAMemory):
            crashed = await mem.mutex_set(MutexSetArgs(owner_app="dead", owner_cmp="dead", ns=TID_MUTEX_NS,
                                                       key=TID_MUTEX_KEY, value="dead", timeout=60, description="dead"))
            assert crashed is not None
            h = await self.create_task(mem)
            with self.clock_shift(59):
                await self.tid(mem)
                assert await self.task_status(mem, h.g_task) == 0
            with self.clock_shift(61):
                await self.tid(mem)
                assert await self.task_status(mem, h.g_task) == sz.TASK_STATUS_RUNNING
            assert await self._tid_mutex_rows(mem) == []   # the dead one was dropped, ours released
        self.run(body)


    def test_mutex_released_on_error_01(self):
        """A failing sweep leaks its error (to `_run_step`) and still releases the mutex"""
        async def body(mem: PgSGAMemory):
            async def boom():
                raise RuntimeError("sweep failed")
            mem._tid_sweep = boom  # type: ignore[method-assign]
            with pytest.raises(RuntimeError, match="sweep failed"):
                await self.tid(mem)
            assert await self._tid_mutex_rows(mem) == []
        self.run(body)


    def test_mutex_released_on_shutdown_01(self):
        """
        A real daemon stop in the middle of a sweep: the sweep ends early, the stop waits for it, and the mutex is given back
        rather than left until its lease ends. No new mutex can be set while stopping
        """
        async def body(mem: PgSGAMemory):
            pgc = mem._pgc
            await mem.__aexit__(None, None, None)   # restart with only the TID step on
            mem._ensure_task_invariants = True
            entered, seen = asyncio.Event(), {}

            async def sweep():
                seen["held"] = await self.count(mem, "tbl_mutex")
                entered.set()
                while mem.is_daemon_active: await asyncio.sleep(0.005)
                seen["set"] = await mem.mutex_set(MutexSetArgs(owner_app="a", owner_cmp="c", ns="n", key="k", value="v",
                                                               timeout=60, description="d"))

            mem._tid_sweep = sweep  # type: ignore[method-assign]
            await mem.__aenter__()
            assert mem._pgc is pgc
            await asyncio.wait_for(entered.wait(), 10)
            await mem.__aexit__(None, None, None)
            assert seen == {"held": 1, "set": None}
            assert await self.count(mem, "tbl_mutex") == 0
            assert mem.daemon_failure is None
        self.run(body)


    def test_lease_config_01(self):
        """`tid_lease_sec` defaults to 60 and is clamped to 60..3600"""
        for cfg, expect in (({}, 60.0), ({"tid_lease_sec": 10}, 60.0), ({"tid_lease_sec": 300}, 300.0),
                            ({"tid_lease_sec": 99999}, 3600.0)):
            async def body(mem: PgSGAMemory, expect=expect):
                assert mem._tid_lease_sec == expect
            self.run(body, **cfg)


    def test_concurrent_runs_01(self):
        """Concurrent runs in one process: at most one sweeps at a time, the rest skip; nothing errors"""
        async def body(mem: PgSGAMemory):
            tasks = [await self.create_task(mem) for _ in range(6)]
            await asyncio.gather(*(self.tid(mem) for _ in range(4)))
            await self.tid(mem)  # in case all overlapped runs skipped
            assert [await self.task_status(mem, t.g_task) for t in tasks] == [sz.TASK_STATUS_RUNNING] * 6
            assert await self._tid_mutex_rows(mem) == []
        self.run(body)


    def test_concurrent_sweeps_without_mutex_01(self):
        """
        Overlapping sweeps (e.g. TID mutex lost on failover) stay correct without task row locks: every task is
        stamped exactly once per transition, the observed-status guard makes the loser a no-op (§6.3)
        """
        async def body(mem: PgSGAMemory):
            started = [await self.create_task(mem) for _ in range(10)]
            await asyncio.gather(*(mem._tid_sweep() for _ in range(4)))
            assert [await self.task_status(mem, t.g_task) for t in started] == [sz.TASK_STATUS_RUNNING] * 10

            # finish the slices of half of them and fail the other half, then race the sweeps again
            for i, t in enumerate(started):
                for _ in range(3):
                    acq = await self.acquire(mem)
                    assert acq is not None
                    if acq.task.gdid in {x.g_task for x in started[:5]}:
                        await mem.task_slice_release_success(acq, "ok", None)
                    else:
                        await mem.task_slice_release_failed(acq, "fail", RuntimeError("x"))
            await asyncio.gather(*(mem._tid_sweep() for _ in range(4)))
            statuses = [await self.task_status(mem, t.g_task) for t in started]
            assert statuses[:5] == [sz.TASK_STATUS_SUCCEEDED] * 5
            assert all(st in (sz.TASK_STATUS_RETRYING, sz.TASK_STATUS_FAILED) for st in statuses[5:])
        self.run(body)

    #endregion
