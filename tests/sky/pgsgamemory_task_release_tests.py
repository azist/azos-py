"""
Integration tests of slice release (memory.tasks.prd.md §5.1, §7.3): success, atomic 120/500 failure classification
by `retry_limit`, the release guard (status 100 AND run_count), oversized and invalid results

Copyright (C) 2020 - 2026 Azist, MIT License
"""

from contextlib import asynccontextmanager
import json
import secrets

import asyncpg
import pytest

import azos.sky.constraints as sz
from azos.exceptions import AzosError, dump_error_into_dict
import azos.sky.pgsgamemory as pgm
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
            err = row["result"]["error"]
            assert err["type"] == "ValueError" and err["msg"] == "bad value"
            assert "frame" not in err  # never raised, so there is no traceback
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
                assert row["status"] == 100 and row["run_count"] == 2 and row["result"] == {"error": {"type": "SliceTimeout", "msg": "abandoned: slice timeout"}}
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


    def test_release_returns_status_01(self):
        """Release returns the resulting slice status (200/120/500), or None when it is dropped as stale"""
        async def body(mem: PgSGAMemory):
            await self.create_started(mem, slices=2, retry_limit=1)
            a, b = await self.acquire(mem), await self.acquire(mem)
            assert await mem.task_slice_release_success(a, "ok", {"x": 1}) == sz.SLICE_STATUS_SUCCEEDED
            assert await mem.task_slice_release_success(a, "again", {"x": 2}) is None
            assert await mem.task_slice_release_failed(b, "f1", RuntimeError("x")) == sz.SLICE_STATUS_RETRYING
            assert await mem.task_slice_release_failed(b, "again", RuntimeError("x")) is None
            with self.clock_shift(600):
                b2 = await self.acquire(mem)
                assert b2 is not None and b2.slice.gdid == b.slice.gdid
                assert await mem.task_slice_release_success(b, "late", None) is None  # superseded by b2
                assert await mem.task_slice_release_failed(b2, "f2", RuntimeError("x")) == sz.SLICE_STATUS_FAILED
        self.run(body)


    def test_release_invalid_result_stale_01(self):
        """An unserializable result of a stale attempt is dropped (None), it does not claim that the slice was failed"""
        async def body(mem: PgSGAMemory):
            await self.create_started(mem, slices=1)
            acq = await self.acquire(mem)
            await mem.task_slice_release_success(acq, "ok", {"x": 1})
            assert await mem.task_slice_release_success(acq, "bad", {"v": {1}}) is None
            assert (await self.slice_row(mem, acq.slice.gdid))["result"] == {"x": 1}
        self.run(body)


    @pytest.mark.parametrize("applied", [True, False], ids=["committed", "stale"])
    @pytest.mark.parametrize("ok", [True, False], ids=["success", "failed"])
    def test_release_lost_response_01(self, monkeypatch, ok, applied):
        """
        The first try loses its connection. When it had committed, the retry returns the committed status; when somebody else
        had ended the attempt instead (the reaper), the retry returns None
        """
        monkeypatch.setattr(pgm, "RELEASE_RETRY_DELAYS_SEC", (0.0,))
        monkeypatch.setattr(pgm, "RELEASE_RETRY_JITTER_SEC", 0.0)

        async def body(mem: PgSGAMemory):
            await self.create_started(mem, slices=1, retry_limit=1)
            acq = await self.acquire(mem)
            pgc = mem._pgc

            async def reap():
                with self.clock_shift(61):
                    assert await mem._tid_reap_slices() == 1

            class LossyPgc:
                """Loses the connection of the first use: after the statement committed, or before it while the slice is reaped"""
                uses = 0
                def get_connection(self, name):
                    self.uses += 1
                    return pgc.get_connection(name) if self.uses > 1 else self
                async def __aenter__(self): return self
                async def __aexit__(self, *a): return False
                async def fetchval(self, *stmt):
                    if applied:
                        async with pgc.get_connection(pgm.SGA_MEMORY_POOL_NAME) as conn:
                            assert await conn.fetchval(*stmt) is not None
                    else:
                        await reap()
                    raise asyncpg.exceptions.ConnectionDoesNotExistError("lost")

            mem._pgc = LossyPgc()  # type: ignore[assignment]
            try:
                got = await (mem.task_slice_release_success(acq, "ok", {"x": 1}) if ok else
                             mem.task_slice_release_failed(acq, "f", RuntimeError("x")))
            finally:
                mem._pgc = pgc
            expected = sz.SLICE_STATUS_SUCCEEDED if ok else sz.SLICE_STATUS_RETRYING
            assert got == (expected if applied else None)
        self.run(body)


    def test_release_read_only_node_01(self, monkeypatch):
        """
        Failover: the pooled connection leads to a node which became read-only. The release drops that connection (the pool
        would hand it out again) and the retry succeeds on a new one
        """
        monkeypatch.setattr(pgm, "RELEASE_RETRY_DELAYS_SEC", (0.0,))
        monkeypatch.setattr(pgm, "RELEASE_RETRY_JITTER_SEC", 0.0)

        async def body(mem: PgSGAMemory):
            await self.create_started(mem, slices=1)
            acq = await self.acquire(mem)
            pgc, pids = mem._pgc, []

            class DemotedPgc:
                """Makes the session of the first connection read-only"""
                @asynccontextmanager
                async def get_connection(self, name):
                    async with pgc.get_connection(name) as conn:
                        pids.append(await conn.fetchval("SELECT pg_backend_pid()"))
                        if pids[-1] == pids[0]: await conn.execute("SET default_transaction_read_only = on")
                        yield conn

            mem._pgc = DemotedPgc()  # type: ignore[assignment]
            try:
                assert await mem.task_slice_release_success(acq, "ok", {"x": 1}) == sz.SLICE_STATUS_SUCCEEDED
            finally:
                mem._pgc = pgc
            assert len(pids) == 2 and pids[0] != pids[1]
            assert (await self.slice_row(mem, acq.slice.gdid))["result"] == {"x": 1}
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
        A success release with a result over the 256 KB limit is an implementation bug: the slice is FAILED (500)
        permanently even with retries left, the result holds the structured error and a head ... tail snippet,
        and the caller gets AzosError 500
        """
        async def body(mem: PgSGAMemory):
            await self.create_started(mem, slices=1, retry_limit=5)
            acq = await self.acquire(mem)
            blob = secrets.token_hex(200_000)
            with pytest.raises(AzosError) as e:
                await mem.task_slice_release_success(acq, "big", {"blob": blob})
            assert e.value.src == 500 and "over the size limit" in e.value.message
            assert isinstance(e.value.__cause__, asyncpg.exceptions.CheckViolationError)

            row = await self.slice_row(mem, acq.slice.gdid)
            assert row["status"] == sz.SLICE_STATUS_FAILED and row["status_msg"] == "result too large"
            err = row["result"]["error"]
            assert err["type"] == "azos.exceptions.AzosError" and err["azos"]["src"] == 500
            assert err["cause"]["type"] == "asyncpg.exceptions.CheckViolationError"
            snippet = row["result"]["snippet"]
            assert snippet.startswith('{"blob": "' + blob[:100]) and " ... " in snippet and snippet.endswith(blob[-100:] + '"}')
            assert len(snippet) <= 2 * 1024 + 5

            # the worker's own failure release after that is a stale no-op
            await mem.task_slice_release_failed(acq, "after", e.value)
            assert (await self.slice_row(mem, acq.slice.gdid))["status"] == sz.SLICE_STATUS_FAILED
        self.run(body)


    def test_release_result_too_big_fails_task_01(self):
        """AUTOFAIL: the permanently failed slice fails the task at the next sweep; MANUAL: the task stays 120"""
        async def body(mem: PgSGAMemory):
            auto = await self.create_started(mem, slices=2, mode=sz.TASK_MODE_AUTOFAIL, retry_limit=5, nice=-1)
            manual = await self.create_started(mem, slices=2, mode=sz.TASK_MODE_MANUAL, retry_limit=5)
            for _ in range(4):  # all slices of both tasks
                acq = await self.acquire(mem)
                assert acq is not None
                with pytest.raises(AzosError):
                    await mem.task_slice_release_success(acq, "big", {"blob": secrets.token_hex(200_000)})
            await self.tid(mem)
            assert await self.task_status(mem, auto.g_task) == sz.TASK_STATUS_FAILED
            assert await self.task_status(mem, manual.g_task) == sz.TASK_STATUS_RETRYING
        self.run(body)


    def test_release_result_too_big_stale_01(self):
        """An oversized success release of an attempt which is no longer current is dropped silently, nothing changes"""
        async def body(mem: PgSGAMemory):
            await self.create_started(mem, slices=1)
            acq = await self.acquire(mem)
            await mem.task_slice_release_success(acq, "ok", {"x": 1})
            await mem.task_slice_release_success(acq, "big", {"blob": secrets.token_hex(200_000)})  # no raise
            row = await self.slice_row(mem, acq.slice.gdid)
            assert row["status"] == sz.SLICE_STATUS_SUCCEEDED and row["result"] == {"x": 1}
        self.run(body)


    @pytest.mark.parametrize("bad, in_snippet", [
        ("a\x00b", "a\\u0000b"), ("f\udcff", "f\\udcff"), (float("nan"), "NaN"), ({1}, "{1}"), ({"\udcff"}, "\\udcff"),
    ], ids=["nul", "surrogate", "nan", "not-json", "not-json-surrogate"])
    def test_release_result_invalid_01(self, bad, in_snippet):
        """A result which can not be stored fails the slice permanently at once, even with retries left, and raises 500"""
        async def body(mem: PgSGAMemory):
            await self.create_started(mem, slices=1, retry_limit=5)
            acq = await self.acquire(mem)
            with pytest.raises(AzosError) as e:
                await mem.task_slice_release_success(acq, "ok", {"v": bad})
            assert e.value.src == 500 and "can not be stored" in e.value.message
            row = await self.slice_row(mem, acq.slice.gdid)
            assert row["status"] == sz.SLICE_STATUS_FAILED and row["status_msg"] == "invalid result"
            assert in_snippet in row["result"]["snippet"]
            assert row["result"]["error"]["cause"]["type"].startswith("asyncpg.")
        self.run(body)


    @pytest.mark.parametrize("bad, escaped", [("\x00", "\\x00"), ("\udcff", "\\udcff")], ids=["nul", "surrogate"])
    def test_release_bad_chars_in_text_01(self, bad, escaped):
        """Bad characters in the message or the error never fail a release: they are stored escaped"""
        async def body(mem: PgSGAMemory):
            await self.create_started(mem, slices=2, retry_limit=1)
            a, b = await self.acquire(mem), await self.acquire(mem)
            await mem.task_slice_release_failed(a, f"m{bad}", ValueError(f"e{bad}"))
            row = await self.slice_row(mem, a.slice.gdid)
            assert row["status"] == sz.SLICE_STATUS_RETRYING and row["status_msg"] == f"m{escaped}"
            assert row["result"]["error"]["msg"] == f"e{escaped}"

            await mem.task_slice_release_success(b, bad * 64, {"x": 1})  # escapes make it longer: still fits the column
            row = await self.slice_row(mem, b.slice.gdid)
            assert row["status"] == sz.SLICE_STATUS_SUCCEEDED
            assert row["status_msg"] == (escaped * 64)[:sz.TASK_STATUS_MSG_MAX_LEN]
        self.run(body)


    def test_kill_bad_chars_in_text_01(self):
        """Task-level calls escape the message too; an error dump is always storable as status data"""
        async def body(mem: PgSGAMemory):
            h = await self.create_started(mem)
            assert await mem.task_set_bad_request(h, "m\x00", dump_error_into_dict(ValueError("e\x00")))
            t = await self.task_row(mem, h.g_task)
            assert t["status_msg"] == "m\\x00" and t["status_data"]["msg"] == "e\\x00"
        self.run(body)


    def test_release_failed_huge_error_01(self):
        """A failure with a huge error message stores a structured, size-limited error"""
        async def body(mem: PgSGAMemory):
            await self.create_started(mem, slices=1, retry_limit=1)
            acq = await self.acquire(mem)
            try:
                raise RuntimeError("x" * 1_000_000)
            except RuntimeError as err:
                await mem.task_slice_release_failed(acq, "huge", err)
            row = await self.slice_row(mem, acq.slice.gdid)
            assert row["status"] == sz.SLICE_STATUS_RETRYING
            err = row["result"]["error"]
            assert err["type"] == "RuntimeError" and " ... " in err["msg"] and len(err["msg"]) < 9000
            assert err["frame"]["func"] == "body" and "trace" in err
            assert len(json.dumps(row["result"])) < 10_000
        self.run(body)
