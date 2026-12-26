"""
Integration tests of `PgSGAMemory` task create / read / list and the task-level terminal calls
`task_kill` / `task_set_bad_request` (memory.tasks.prd.md §5.4, §7.5) against a local PostgreSQL

Copyright (C) 2020 - 2026 Azist, MIT License
"""

import asyncio
import secrets
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from uuid import UUID, uuid4

import pytest

import azos.sky.constraints as sz
from azos.db.filters import Filter
from azos.exceptions import AzosError, ValidolBatchError
from azos.sky.pgsgamemory import PgSGAMemory
from azos.sky.sgamemory import TaskCreateArgs, TaskDetailedInfo, TaskHandle, TaskInfo, TaskSliceDetailedInfo, TaskSliceHandle

from pgsgamemory_harness import TEST_APP, TEST_CMP, PgSGAMemoryTestHarness


class TestPgSGAMemoryTaskCrud(PgSGAMemoryTestHarness):

    #region create

    def test_create_01(self):
        """Task row + all slices in one go: task 0, slices 0 with seq 0..N-1, run_count 0, start_utc NULL (§5.4)"""
        async def body(mem: PgSGAMemory):
            h = await self.create_task(mem, slices=4, nice=3, retry_limit=5, slice_timeout_sec=90)
            t = await self.task_row(mem, h.g_task)
            assert t["status"] == sz.TASK_STATUS_CREATED
            assert str(t["ctag"]) == h.ctag
            assert (t["app"], t["cmp"], t["nice"], t["retry_limit"], t["slice_timeout_sec"]) == (TEST_APP, TEST_CMP, 3, 5, 90)
            assert t["args"] == {"a": 1} and t["status_data"] is None
            assert t["crt_cmp"] == "test-creator" and t["crt_app"] == "sga-test"
            rows = await self.slice_rows(mem, h.g_task)
            assert [r["seq"] for r in rows] == [0, 1, 2, 3]
            assert all(r["status"] == sz.SLICE_STATUS_CREATED and r["run_count"] == 0 and r["start_utc"] is None
                       and r["result"] is None for r in rows)
            assert [r["args"] for r in rows] == [{"i": i} for i in range(4)]
            assert len({r["gdid"] for r in rows}) == 4
        self.run(body)


    def test_create_max_slices_01(self):
        """The max slice count is accepted"""
        async def body(mem: PgSGAMemory):
            h = await self.create_task(mem, slices=sz.TASK_MAX_SLICE_COUNT)
            assert await self.count(mem, "tbl_taskslice", '"g_task" = $1', h.g_task) == sz.TASK_MAX_SLICE_COUNT
        self.run(body)


    def test_create_validation_01(self):
        """Client-side validation: at least one slice, end after start, valid mode"""
        with pytest.raises(Exception):
            self.task_args(slices=0)
        with pytest.raises(Exception):
            self.task_args(duration=-1)
        with pytest.raises(Exception):
            self.task_args(mode=7)


    @pytest.mark.parametrize("ctag", [None, "", "8f14e45f-ceea-467f-a1d6-0f1d2c3b4a59", 1, UUID(int=0)])
    def test_create_ctag_validation_01(self, ctag):
        """`ctag` must be a non-zero UUID object"""
        with pytest.raises(ValidolBatchError):
            self.task_args(ctag=ctag)


    def test_create_ctag_supplied_01(self):
        """The caller's ctag is stored, returned in the handle and finds the task"""
        async def body(mem: PgSGAMemory):
            ctag = uuid4()
            h = await self.create_task(mem, ctag=ctag)
            assert h.ctag == str(ctag) and (await self.task_row(mem, h.g_task))["ctag"] == ctag
            assert [t.to_handle() for t in await mem.task_list(Filter(where=f"ctag == '{ctag}'"))] == [h]
        self.run(body)


    def test_create_duplicate_ctag_01(self):
        """A second create with the same ctag fails with 409 and inserts nothing, even once the task is terminal"""
        async def body(mem: PgSGAMemory):
            args = self.task_args(slices=2)
            h = await mem.task_create(args)
            for _ in range(2):
                with pytest.raises(AzosError) as e:
                    await mem.task_create(args)
                assert e.value.src == 409 and e.value.status_code == 409 and str(args.ctag) in e.value.message
                assert await self.count(mem, "tbl_task") == 1 and await self.count(mem, "tbl_taskslice") == 2
                await mem.task_kill(h, "kill")
            assert await mem.task_create(self.task_args()) is not None  # another ctag is fine
        self.run(body)


    def test_create_duplicate_ctag_race_01(self):
        """Racing creates of one ctag: exactly one wins, all others get 409"""
        async def body(mem: PgSGAMemory):
            args = self.task_args(slices=2)
            got = await asyncio.gather(*(mem.task_create(args) for _ in range(8)), return_exceptions=True)
            assert sum(isinstance(g, TaskHandle) for g in got) == 1
            assert [g.src for g in got if isinstance(g, AzosError)] == [409] * 7
            assert await self.count(mem, "tbl_task") == 1 and await self.count(mem, "tbl_taskslice") == 2
        self.run(body)


    def test_create_args_too_big_01(self):
        """Task args over 256 KB violate the check constraint -> AzosError 400, nothing is inserted"""
        async def body(mem: PgSGAMemory):
            with pytest.raises(AzosError) as e:
                await self.create_task(mem, args={"blob": secrets.token_hex(200_000)})  # 400 KB, incompressible
            assert e.value.src == 400
            assert await self.count(mem, "tbl_task") == 0 and await self.count(mem, "tbl_taskslice") == 0
        self.run(body)


    def test_create_slice_args_too_big_rolls_back_01(self):
        """A bad slice rolls back the whole task (one transaction)"""
        async def body(mem: PgSGAMemory):
            slices = [TaskCreateArgs.SliceCreateArgs(title="ok", args={}),
                      TaskCreateArgs.SliceCreateArgs(title="big", args={"blob": secrets.token_hex(200_000)})]
            with pytest.raises(AzosError) as e:
                await mem.task_create(self.task_args(slices=slices))
            assert e.value.src == 400
            assert await self.count(mem, "tbl_task") == 0 and await self.count(mem, "tbl_taskslice") == 0
        self.run(body)

    @staticmethod
    @contextmanager
    def _validol_error(text: str):
        """Expects a `ValidolBatchError` with an error whose message contains `text`"""
        with pytest.raises(ValidolBatchError) as e:
            yield
        assert any(text in str(err) for err in e.value.errors), [str(err) for err in e.value.errors]


    def test_create_utc_dates_validation_01(self):
        """start_utc / end_utc must be UTC: naive and UTC-aware pass, a non-zero offset is rejected (no conversion)"""
        est = timezone(timedelta(hours=-5))
        t0 = datetime(2026, 1, 1, 9, 0)
        self.task_args(start_utc=t0, end_utc=t0 + timedelta(hours=1))
        self.task_args(start_utc=t0.replace(tzinfo=timezone.utc), end_utc=t0 + timedelta(hours=1))  # aware vs naive mix ok
        with self._validol_error("must be UTC"):
            self.task_args(start_utc=t0.replace(tzinfo=est), end_utc=t0 + timedelta(hours=1))
        with self._validol_error("must be UTC"):
            self.task_args(start_utc=t0, end_utc=(t0 + timedelta(hours=1)).replace(tzinfo=est))


    def test_create_utc_dates_date_and_datetime_01(self):
        """A plain date is 00:00:00 and mixes with datetimes, including in the end > start check"""
        self.task_args(start_utc=datetime(2026, 1, 1, 9, 0), end_utc=date(2026, 1, 2))
        self.task_args(start_utc=date(2026, 1, 1), end_utc=datetime(2026, 1, 1, 0, 0, 1, tzinfo=timezone.utc))
        with self._validol_error("End date must greater than start date"):
            self.task_args(start_utc=datetime(2026, 1, 1, 9, 0), end_utc=date(2026, 1, 1))  # end = 00:00 < 09:00
        with self._validol_error("End date must greater than start date"):
            self.task_args(start_utc=date(2026, 1, 1), end_utc=date(2026, 1, 1))


    def test_create_utc_dates_stored_01(self):
        """UTC-aware and plain date values are stored as naive UTC without any shift"""
        async def body(mem: PgSGAMemory):
            sd = datetime(2026, 1, 1, 9, 30, tzinfo=timezone.utc)
            h = await self.create_task(mem, start_utc=sd, end_utc=date(2026, 1, 2))
            row = await self.task_row(mem, h.g_task)
            assert row["sd_utc"] == datetime(2026, 1, 1, 9, 30)
            assert row["ed_utc"] == datetime(2026, 1, 2, 0, 0)
        self.run(body)


    #endregion


    #region read

    def test_task_info_01(self):
        async def body(mem: PgSGAMemory):
            h = await self.create_task(mem, title="my task", target_id="file-7")
            info = await mem.task_info(h)
            assert type(info) is TaskInfo
            assert info.gdid == h.g_task and info.ctag == h.ctag and info.title == "my task"
            assert info.component == TEST_CMP and info.target_id == "file-7" and info.status == 0
            assert info.args_snippet == '{"a": 1}'
            assert info.to_handle() == h
        self.run(body)


    def test_task_info_detailed_01(self):
        async def body(mem: PgSGAMemory):
            h = await self.create_task(mem, args={"x": [1, 2, 3]})
            info = await mem.task_info(h, details=True)
            assert isinstance(info, TaskDetailedInfo)
            assert info.args == {"x": [1, 2, 3]} and info.crt_cmp == "test-creator"
        self.run(body)


    def test_task_info_args_snippet_truncated_01(self):
        async def body(mem: PgSGAMemory):
            h = await self.create_task(mem, args={"long": "z" * 500})
            info = await mem.task_info(h)
            assert info is not None and len(info.args_snippet) == 128
        self.run(body)


    def test_task_info_missing_01(self):
        async def body(mem: PgSGAMemory):
            assert await mem.task_info(TaskHandle(g_task=123456789, ctag="nope")) is None
        self.run(body)


    def test_slice_list_01(self):
        """Slices in seq order; unknown task -> None"""
        async def body(mem: PgSGAMemory):
            h = await self.create_task(mem, slices=3)
            got = await mem.task_slice_list(h)
            assert got is not None and [s.seq for s in got] == [0, 1, 2]
            assert all(s.g_task == h.g_task and s.ctag == h.ctag for s in got)
            assert await mem.task_slice_list(TaskHandle(g_task=123456789, ctag="nope")) is None
        self.run(body)


    def test_slice_info_01(self):
        async def body(mem: PgSGAMemory):
            h = await self.create_task(mem, slices=2)
            s1 = (await mem.task_slice_list(h))[1]
            got = await mem.task_slice_info(s1.to_handle(), details=True)
            assert isinstance(got, TaskSliceDetailedInfo) and got.gdid == s1.gdid and got.args == {"i": 1}
            # wrong task id for the slice -> not found
            assert await mem.task_slice_info(TaskSliceHandle(g_task=1, ctag=h.ctag, g_slice=s1.gdid)) is None
        self.run(body)


    def test_task_list_01(self):
        """List filters by allowed DB columns, orders, pages"""
        async def body(mem: PgSGAMemory):
            for nice in (5, 1, 3):
                await self.create_task(mem, nice=nice)
            await self.create_task(mem, component="other-cmp")
            got = await mem.task_list(Filter(where=f'cmp == "{TEST_CMP}"', order="nice desc"))
            assert [t.nice for t in got] == [5, 3, 1]
            page = await mem.task_list(Filter(where=f'cmp == "{TEST_CMP}"', order="nice asc", paging_limit=2, paging_offset=1))
            assert [t.nice for t in page] == [3, 5]
        self.run(body)

    #endregion


    #region kill / bad request (§7.5)

    @pytest.mark.parametrize("call, target", [("task_kill", sz.TASK_STATUS_KILLED),
                                              ("task_set_bad_request", sz.TASK_STATUS_BAD_REQUEST)])
    def test_terminate_created_01(self, call, target):
        """A created task is terminated, status_data stored, slices untouched"""
        async def body(mem: PgSGAMemory):
            h = await self.create_task(mem, slices=2)
            assert await getattr(mem, call)(h, "stop it", {"why": "test"}) is True
            t = await self.task_row(mem, h.g_task)
            assert t["status"] == target and t["status_msg"] == "stop it" and t["status_data"] == {"why": "test"}
            assert [r["status"] for r in await self.slice_rows(mem, h.g_task)] == [0, 0]
        self.run(body)


    @pytest.mark.parametrize("call, target", [("task_kill", sz.TASK_STATUS_KILLED),
                                              ("task_set_bad_request", sz.TASK_STATUS_BAD_REQUEST)])
    def test_terminate_running_01(self, call, target):
        """A running task with an in-flight slice is terminated; the in-flight slice is left alone"""
        async def body(mem: PgSGAMemory):
            h = await self.create_started(mem, slices=2)
            acq = await self.acquire(mem)
            assert acq is not None
            assert await getattr(mem, call)(h, "stop", None) is True
            assert await self.task_status(mem, h.g_task) == target
            assert (await self.slice_row(mem, acq.slice.gdid))["status"] == sz.SLICE_STATUS_RUNNING
        self.run(body)


    def test_terminate_terminal_is_noop_01(self):
        """A terminal task is never overwritten: second call -> False, first status/msg kept"""
        async def body(mem: PgSGAMemory):
            h = await self.create_task(mem)
            assert await mem.task_kill(h, "first", None) is True
            assert await mem.task_set_bad_request(h, "second", {"x": 1}) is False
            assert await mem.task_kill(h, "third", None) is False
            t = await self.task_row(mem, h.g_task)
            assert t["status"] == sz.TASK_STATUS_KILLED and t["status_msg"] == "first" and t["status_data"] is None
        self.run(body)


    def test_terminate_unknown_01(self):
        async def body(mem: PgSGAMemory):
            assert await mem.task_kill(TaskHandle(g_task=123456789, ctag="x"), "kill", None) is False
        self.run(body)


    def test_terminate_msg_truncated_01(self):
        """status_msg is truncated to 64 chars"""
        async def body(mem: PgSGAMemory):
            h = await self.create_task(mem)
            assert await mem.task_kill(h, "m" * 200, None) is True
            assert (await self.task_row(mem, h.g_task))["status_msg"] == "m" * sz.TASK_STATUS_MSG_MAX_LEN
        self.run(body)


    def test_terminate_status_data_too_big_01(self):
        """status_data over 256 KB -> AzosError 400, task unchanged"""
        async def body(mem: PgSGAMemory):
            h = await self.create_task(mem)
            with pytest.raises(AzosError) as e:
                await mem.task_set_bad_request(h, "bad", {"blob": secrets.token_hex(200_000)})
            assert e.value.src == 400
            assert await self.task_status(mem, h.g_task) == sz.TASK_STATUS_CREATED
        self.run(body)


    def test_kill_not_overwritten_by_tid_01(self):
        """After a kill the TID never touches the task (R-G1)"""
        async def body(mem: PgSGAMemory):
            h = await self.create_task(mem)
            assert await mem.task_kill(h, "kill", None) is True
            before = await self.task_row(mem, h.g_task)
            await self.tid(mem, 2)
            after = await self.task_row(mem, h.g_task)
            assert after["status"] == sz.TASK_STATUS_KILLED and after["status_utc"] == before["status_utc"]
        self.run(body)

    #endregion
