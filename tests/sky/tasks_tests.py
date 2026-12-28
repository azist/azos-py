"""
Tests of `TaskDaemon` with a fake memory (no DB): naming, config, execution outcomes, timeout, parallelism, acquire/release
errors and stopping; plus end-to-end tests against a local PostgreSQL (see `pgsgamemory_harness.py`)

Copyright (C) 2020 - 2026 Azist, MIT License
"""

import asyncio
from configparser import ConfigParser
from datetime import datetime
import logging

import pytest

from azos.ambient import Ambient
from azos.chassis import AppChassis
from azos.descriptor import Descriptor
from azos.exceptions import AzosError
from azos.sec.user import Session
import azos.sky.constraints as sz
from azos.sky.pgsgamemory import PgSGAMemory
from azos.sky.sgamemory import SGAMemory, TaskAcquiredSlice, TaskDetailedInfo, TaskSliceDetailedInfo
from azos.sky.tasks import ACQUIRE_MAX_FAILURES, SliceContext, TaskBadRequestError, TaskDaemon

from pgsgamemory_harness import PgSGAMemoryTestHarness


CTAG = "0f8fad5b-d9cb-469f-a165-70867728950e"
NOW = datetime(2026, 1, 1)


def _acquired(i: int = 1, timeout: int = 60) -> TaskAcquiredSlice:
    task = TaskDetailedInfo(
        gdid=100, ctag=CTAG, title="t", app="a", component="c", nice=0, start_utc=NOW, end_utc=NOW, mode=0, retry_limit=1,
        slice_timeout_sec=timeout, g_antecedent=None, antecedent_success=True, principal_id=None, status=100, status_msg=None,
        status_utc=NOW, target_id="", args_snippet="", status_host="", status_data=None, args={}, crt_app="", crt_cmp="",
        crt_host="", crt_utc=NOW, crt_actor="", crt_origin=0)
    slc = TaskSliceDetailedInfo(
        gdid=i, g_task=100, ctag=CTAG, seq=i, title=f"s{i}", start_host="", start_utc=NOW, status=100, status_host="",
        status_msg=None, status_utc=NOW, run_count=1, args={"i": i}, result=None)
    return TaskAcquiredSlice(task=task, slice=slc)


class _FakeMemory(PgSGAMemory):
    """Hands out queued slices (or raises queued errors) and records all calls in order"""

    def __init__(self, chassis):
        super().__init__(chassis, None, Descriptor({}, chassis))
        self.active = True
        self.queue: list = []
        self.calls: list[tuple] = []
        self.release_status: int | None | Exception = -1  # -1 = the natural one
        self.bad_request_error: Exception | None = None
        self.acquired_for: set = set()

    @property
    def is_daemon_active(self): return self.active

    async def task_slice_acquire(self, app, component):
        self.acquired_for.add((app, component))
        item = self.queue.pop(0) if self.queue else None
        if isinstance(item, Exception): raise item
        return item

    def _status(self, natural: int):
        if isinstance(self.release_status, Exception): raise self.release_status
        return natural if self.release_status == -1 else self.release_status

    async def task_slice_release_success(self, acquired, message, result):
        self.calls.append(("success", acquired.slice.gdid, result))
        return self._status(200)

    async def task_slice_release_failed(self, acquired, message, error):
        self.calls.append(("failed", acquired.slice.gdid, error, message))
        return self._status(120)

    async def task_set_bad_request(self, handle, message, data=None):
        self.calls.append(("bad_request", handle.g_task, message, data))
        if self.bad_request_error: raise self.bad_request_error
        return True


class _Daemon(TaskDaemon):
    COMPONENT_NAME = "my-task"
    interval_s = 0.01  # type: ignore[assignment]  # idle polling

    def __init__(self, chassis, body=None, **config):
        super().__init__(chassis, None, Descriptor(config, chassis))
        self.body = body

    async def execute_slice(self, ctx: SliceContext) -> dict | None:
        return await self.body(ctx)


@pytest.fixture
def chassis():
    result = AppChassis(app_id="tasks-test", ep_path=__file__, config=ConfigParser())
    yield result
    result.dispose()


@pytest.fixture
def mem(chassis):
    result = _FakeMemory(chassis)
    chassis.deps.register(SGAMemory, result)
    return result


@pytest.fixture
def logs(monkeypatch):
    """Records of all loggers, captured at the root logger level"""
    records: list[logging.LogRecord] = []
    original = logging.Logger.handle
    monkeypatch.setattr(logging.Logger, "handle", lambda self, rec: (records.append(rec), original(self, rec))[1])
    return records


async def _until(cond, sec: float = 5.0):
    async with asyncio.timeout(sec):
        while not cond(): await asyncio.sleep(0.002)


def _run(daemon: TaskDaemon, until, then=None):
    """Starts the daemon, waits for the condition, runs optional `then()`, stops the daemon"""
    async def go():
        async with daemon:
            await _until(until)
            if then: await then()
    asyncio.run(go())


def _one(chassis, mem, body, **kw):
    """Executes one slice; returns the recorded memory calls"""
    mem.queue.append(_acquired(**kw))
    _run(_Daemon(chassis, body), lambda: any(c[0] in ("success", "failed") for c in mem.calls))
    return mem.calls


#region naming and config

@pytest.mark.parametrize("name", ["", " ", " x", "x ", None, 5, "x" * (sz.APP_COMPONENT_MAX_LEN + 1)])
def test_component_name_invalid_01(chassis, name):
    """A class without a proper COMPONENT_NAME can not be created and leaves nothing registered in the chassis"""
    cls = type("Bad", (_Daemon,), {"COMPONENT_NAME": name})
    before = len(chassis.components)
    with pytest.raises(AzosError, match="Bad.COMPONENT_NAME"):
        cls(chassis)
    assert len(chassis.components) == before


def test_component_name_not_set_01(chassis):
    class Unnamed(TaskDaemon):
        async def execute_slice(self, ctx): return None
    with pytest.raises(AzosError, match="Unnamed.COMPONENT_NAME"):
        Unnamed(chassis, None, Descriptor({}, chassis))


def test_component_name_inherited_01(chassis):
    class Special(_Daemon): pass
    assert Special(chassis).COMPONENT_NAME == "my-task"


@pytest.mark.parametrize("cfg, expected", [({}, 1), ({"parallelism": 4}, 4), ({"parallelism": 0}, 1), ({"parallelism": -3}, 1)])
def test_parallelism_config_01(chassis, cfg, expected):
    assert _Daemon(chassis, **cfg).parallelism == expected


def test_memory_unavailable_when_not_running_01(chassis, mem):
    d = _Daemon(chassis)
    with pytest.raises(AzosError): d.memory
    _run(d, lambda: d.memory is mem)
    with pytest.raises(AzosError): d.memory


def test_memory_must_be_started_first_01(chassis, mem):
    mem.active = False
    with pytest.raises(AzosError, match="must be created before"):
        _run(_Daemon(chassis), lambda: True)

#endregion


#region outcomes

@pytest.mark.parametrize("result", [None, {}, {"x": 1}])
def test_success_01(chassis, mem, result):
    seen = []
    async def body(ctx):
        seen.append(ctx)
        return result
    assert _one(chassis, mem, body) == [("success", 1, result)]
    assert seen[0].slice.args == {"i": 1} and seen[0].task.gdid == 100 and seen[0].log is not None
    assert mem.acquired_for == {("tasks-test", "my-task")}


def test_failure_01(chassis, mem):
    err = ValueError("boom")
    async def body(ctx): raise err
    assert _one(chassis, mem, body) == [("failed", 1, err, "ValueError: boom")]


def test_bad_result_type_01(chassis, mem):
    async def body(ctx): return [1]
    (call,) = _one(chassis, mem, body)
    assert call[0] == "failed" and isinstance(call[2], TypeError)


def test_broken_error_text_01(chassis, mem):
    """An error whose __str__ raises is still released"""
    class Broken(Exception):
        def __str__(self): raise RuntimeError("no text")
    async def body(ctx): raise Broken()
    (call,) = _one(chassis, mem, body)
    assert call[0] == "failed" and isinstance(call[2], Broken)


@pytest.mark.parametrize("kill_fails", [False, True])
def test_bad_request_01(chassis, mem, kill_fails):
    """The task is terminated first, then the slice is released, even if the former fails"""
    mem.bad_request_error = AzosError("db") if kill_fails else None
    async def body(ctx): raise TaskBadRequestError("wrong args")
    calls = _one(chassis, mem, body)
    assert [c[0] for c in calls] == ["bad_request", "failed"]
    assert calls[0][1] == 100 and "wrong args" in calls[0][2] and calls[0][3]["msg"] == "wrong args"


def test_timeout_01(chassis, mem):
    """Slice code is interrupted at `slice_timeout_sec`"""
    async def body(ctx): await asyncio.sleep(30)
    (call,) = _one(chassis, mem, body, timeout=0.02)
    assert call[0] == "failed" and call[2].src == 408 and "Slice timeout" in call[3]


def test_own_timeout_error_is_not_slice_timeout_01(chassis, mem):
    async def body(ctx): raise TimeoutError("http")
    (call,) = _one(chassis, mem, body)
    assert call[3] == "TimeoutError: http"


def test_cancelled_from_inside_01(chassis, mem):
    """A stray CancelledError of slice code fails the slice and does not stop the daemon"""
    async def body(ctx):
        if ctx.slice.gdid == 1: raise asyncio.CancelledError()
    mem.queue = [_acquired(1), _acquired(2)]
    _run(_Daemon(chassis, body), lambda: len(mem.calls) == 2)
    assert [c[:2] for c in mem.calls] == [("failed", 1), ("success", 2)]


@pytest.mark.parametrize("release", [None, AzosError("release", src=500)])
def test_release_dropped_or_failed_01(chassis, mem, release):
    """The daemon goes on after a stale or failed release"""
    mem.release_status = release
    async def body(ctx): return None
    mem.queue = [_acquired(1), _acquired(2)]
    d = _Daemon(chassis, body)
    _run(d, lambda: len(mem.calls) == 2)
    assert d.daemon_failure is None


def test_session_does_not_leak_01(chassis, mem):
    """A session set by one slice is not seen by the next one"""
    seen, mine = [], Session.__new__(Session)
    async def body(ctx):
        seen.append(Ambient.get_session() is mine)
        Ambient.set_session(mine)
        assert Ambient.get_session() is mine
    mem.queue = [_acquired(1), _acquired(2)]
    _run(_Daemon(chassis, body), lambda: len(mem.calls) == 2)
    assert seen == [False, False] and [c[0] for c in mem.calls] == ["success"] * 2


def test_session_default_is_nop_01(chassis, mem):
    """The context has the ambient session; its user is invalid as nobody was authenticated"""
    seen = []
    async def body(ctx): seen.append((ctx.session is Ambient.get_session(), ctx.session.origin))
    mem.queue = [_acquired()]
    _run(_Daemon(chassis, body), lambda: len(mem.calls) == 1)
    assert seen == [(True, "sys::nop")]


def test_session_scope_01(chassis, mem):
    """The made session is ambient only while the slice code runs: neither while it is being made, nor for the release"""
    seen, mine = [], Session(user=None, origin="mine")
    def look(where): seen.append((where, Ambient.get_session().origin))

    class Daemon(_Daemon):
        async def _make_session(self, task):
            look(f"make {task.gdid}")
            return mine

    async def body(ctx):
        assert ctx.session is mine
        look("execute")

    release = mem.task_slice_release_success
    async def spy(*args):
        look("release")
        return await release(*args)
    mem.task_slice_release_success = spy

    mem.queue = [_acquired()]
    _run(Daemon(chassis, body), lambda: len(mem.calls) == 1)
    assert seen == [("make 100", "sys::nop"), ("execute", "mine"), ("release", "sys::nop")]


def test_session_error_fails_slice_01(chassis, mem):
    """When the session can not be made the slice code does not run, the slice is released as failed"""
    ran, err = [], PermissionError("no such principal")
    class Daemon(_Daemon):
        async def _make_session(self, task): raise err
    async def body(ctx): ran.append(1)
    mem.queue = [_acquired()]
    _run(Daemon(chassis, body), lambda: len(mem.calls) == 1)
    assert not ran and mem.calls[0][:3] == ("failed", 1, err)

#endregion


#region logging

@pytest.mark.parametrize("error, release, level, text", [
    (None, -1, "INFO", "succeeded"),
    (ValueError("boom"), 120, "WARNING", "will be retried"),
    (ValueError("boom"), 500, "ERROR", "permanently"),
    (TaskBadRequestError("boom"), 120, "ERROR", "permanently"),
    (None, None, "WARNING", "dropped"),
    (None, AzosError("invalid result", src=500), "CRITICAL", "release failed"),
])
def test_outcome_logged_01(chassis, mem, logs, error, release, level, text):
    """Start and outcome are logged with the task ctag as rel and ids as data"""
    mem.release_status = release
    async def body(ctx):
        ctx.log.info("from slice code")
        if error: raise error
    _one(chassis, mem, body)
    mine = [r for r in logs if getattr(r, "sys_rel", None) == CTAG]
    assert "started" in mine[0].getMessage() and mine[1].getMessage() == "from slice code"
    assert mine[-1].levelname == level and text in mine[-1].getMessage()
    assert all(r.g_task == 100 and r.g_slice == 1 and r.run == 1 for r in mine)  # type: ignore[attr-defined]

#endregion


#region acquire errors, parallelism, stop

def test_acquire_errors_escalate_and_recover_01(chassis, mem):
    """The daemon goes on; `daemon_failure` is set after several failures in a row and cleared on recovery"""
    async def body(ctx): return None
    d = _Daemon(chassis, body)
    errors = [AzosError(f"db{i}") for i in range(ACQUIRE_MAX_FAILURES)]
    seen = []
    mem.queue = errors[:-1] + [None] + errors[:]
    async def then():
        seen.append(d.daemon_failure)
        mem.queue.append(_acquired())
        await _until(lambda: mem.calls and d.daemon_failure is None)
    # hold the recovery off: an empty queue would recover at once
    original = mem.task_slice_acquire
    async def acquire(app, cmp):
        if not mem.queue and not seen: raise AzosError("still down")
        return await original(app, cmp)
    mem.task_slice_acquire = acquire
    _run(d, lambda: d.daemon_failure is not None, then)
    assert seen == [errors[-1]]  # the first streak of N-1 failures did not escalate


@pytest.mark.parametrize("n", [1, 3])
def test_parallelism_01(chassis, mem, n):
    """Exactly `parallelism` slices run at once and a long one does not hold up the others"""
    running, peak, gate = 0, 0, asyncio.Event()
    async def body(ctx):
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        if ctx.slice.gdid == 1 and n > 1: await gate.wait()  # a long slice
        else: await asyncio.sleep(0.005)
        running -= 1
    mem.queue = [_acquired(i) for i in range(1, 10)]
    async def then(): gate.set()
    _run(_Daemon(chassis, body, parallelism=n), lambda: len(mem.calls) == (8 if n > 1 else 9), then)
    assert peak == n and len(mem.calls) == 9 and mem.calls[-1][1] == (1 if n > 1 else 9)


def test_parallelism_overridden_01(chassis, mem):
    """The property override wins over config; below 1 it means 1"""
    class Fixed(_Daemon):
        value = 2
        @property
        def parallelism(self): return self.value
    for value, expected in ((2, 2), (0, 1)):
        peak, running = 0, 0
        async def body(ctx):
            nonlocal running, peak
            running += 1
            peak = max(peak, running)
            await asyncio.sleep(0.005)
            running -= 1
        mem.calls.clear()
        mem.queue = [_acquired(i) for i in range(6)]
        d = Fixed(chassis, body, parallelism=5)
        d.value = value
        _run(d, lambda: len(mem.calls) == 6)
        assert peak == expected


def test_new_work_picked_while_another_slice_runs_01(chassis, mem):
    """With room for more, new work is found while a long slice runs"""
    gate = asyncio.Event()
    async def body(ctx):
        if ctx.slice.gdid == 1: await gate.wait()
    mem.queue = [_acquired(1)]
    async def then():
        await asyncio.sleep(0.05)
        mem.queue.append(_acquired(2))
        await _until(lambda: [c[1] for c in mem.calls] == [2])
        gate.set()
    _run(_Daemon(chassis, body, parallelism=2), lambda: not mem.queue, then)
    assert [c[1] for c in mem.calls] == [2, 1]


def _work_once(chassis, mem, body, **config) -> None:
    """Calls `do_work` once, without the daemon loop"""
    async def go():
        d = _Daemon(chassis, body, **config)
        d._memory = mem
        async with asyncio.timeout(5): await d.do_work(asyncio.Event())
    asyncio.run(go())


@pytest.mark.parametrize("n", [1, 3])
def test_do_work_returns_when_idle_01(chassis, mem, n):
    """`do_work` returns once no slice is available or running; the base daemon loop does the idle polling"""
    async def body(ctx): await asyncio.sleep(0.002)
    _work_once(chassis, mem, body, parallelism=n)      # nothing at all
    assert mem.calls == []
    mem.queue = [_acquired(i) for i in range(5)]
    _work_once(chassis, mem, body, parallelism=n)      # drains everything in one call
    assert len(mem.calls) == 5
    mem.queue = [AzosError("db"), _acquired(9)]
    _work_once(chassis, mem, body, parallelism=n)      # an acquire error ends it too
    assert len(mem.calls) == 5 and len(mem.queue) == 1


@pytest.mark.parametrize("n", [1, 3])
def test_sprint_budget_01(chassis, mem, n):
    """`do_work` returns after `sprint_slices` slices although there is more work; every slice it acquired is released"""
    async def body(ctx): await asyncio.sleep(0.002)
    mem.queue = [_acquired(i) for i in range(10)]
    for done in (4, 8, 10):
        _work_once(chassis, mem, body, parallelism=n, sprint_slices=4)
        assert len(mem.calls) == done and len(mem.queue) == 10 - done


def test_sprints_rest_between_01(chassis, mem):
    """The daemon loop rests between sprints and comes back until all work is done"""
    log = []
    class Resting(_Daemon):
        @property
        def interval_s(self):
            log.append("rest")
            return 0.001
    async def body(ctx): log.append(ctx.slice.gdid)
    mem.queue = [_acquired(i) for i in range(5)]
    _run(Resting(chassis, body, sprint_slices=2), lambda: len(mem.calls) == 5)
    assert log[:8] == [0, 1, "rest", 2, 3, "rest", 4, "rest"][:len(log)] and log.count("rest") >= 2


@pytest.mark.parametrize("cfg, expected", [({}, 25), ({"sprint_slices": 3}, 3), ({"sprint_slices": 0}, 25), ({"sprint_slices": -1}, 1)])
def test_sprint_config_01(chassis, cfg, expected):
    assert _Daemon(chassis, **cfg).sprint_slices == expected


def test_interval_random_01(chassis):
    class Plain(TaskDaemon):
        COMPONENT_NAME = "plain"
        async def execute_slice(self, ctx): return None
    d = Plain(chassis, None, Descriptor({}, chassis))
    got = {d.interval_s for _ in range(50)}
    assert len(got) > 1 and all(2.5 <= x <= 7.5 for x in got)


def test_stop_waits_for_running_slice_01(chassis, mem):
    """Stop signals the slice, waits for its release and starts nothing new"""
    started = []
    async def body(ctx):
        started.append(ctx.slice.gdid)
        await ctx.stop_event.wait()
        await asyncio.sleep(0.01)
        raise RuntimeError("stopping")
    mem.queue = [_acquired(1), _acquired(2)]
    _run(_Daemon(chassis, body), lambda: bool(started))
    assert started == [1] and [c[:2] for c in mem.calls] == [("failed", 1)] and len(mem.queue) == 1


def test_stop_waits_for_all_parallel_slices_01(chassis, mem):
    """Slices which end at different times after the stop are all released; nothing new is started"""
    started = []
    async def body(ctx):
        started.append(ctx.slice.gdid)
        await ctx.stop_event.wait()
        await asyncio.sleep(0.005 * ctx.slice.gdid)
        raise RuntimeError("stopping")
    mem.queue = [_acquired(i) for i in (3, 1, 2, 4)]
    _run(_Daemon(chassis, body, parallelism=3), lambda: len(started) == 3)
    assert [c[:2] for c in mem.calls] == [("failed", 1), ("failed", 2), ("failed", 3)] and len(mem.queue) == 1


def test_work_cancellation_propagates_01(chassis, mem):
    """Cancelling the daemon work cancels the slice code; nothing is released (the reaper recovers the slice)"""
    started, cancelled = [], []
    async def body(ctx):
        started.append(1)
        try: await asyncio.sleep(30)
        except asyncio.CancelledError:
            cancelled.append(1)
            raise
    async def go():
        d = _Daemon(chassis, body)
        d._memory = mem
        work = asyncio.create_task(d.do_work(asyncio.Event()))
        await _until(lambda: bool(started))
        work.cancel()
        with pytest.raises(asyncio.CancelledError): await work
    mem.queue = [_acquired()]
    asyncio.run(go())
    assert cancelled == [1] and mem.calls == []

#endregion


class TestTaskDaemonDb(PgSGAMemoryTestHarness):
    """End-to-end: real memory and TID, tasks addressed to [chassis app, COMPONENT_NAME]"""

    async def _execute(self, mem: PgSGAMemory, body, until, **config):
        mem.chassis.deps.register(SGAMemory, mem)
        async with _Daemon(mem.chassis, body, **config) as d:
            async with asyncio.timeout(10):
                while not await until(): await asyncio.sleep(0.01)
            return d

    def _task(self, mem, **kw):
        return self.create_started(mem, app=mem.chassis.app, component="my-task", **kw)

    def test_task_succeeds_01(self):
        """All slices are executed once by parallel workers and the task becomes 200"""
        async def body(mem: PgSGAMemory):
            h = await self._task(mem, slices=8)
            async def work(ctx):
                await asyncio.sleep(0.005)
                return {"i": ctx.slice.args["i"]}
            async def done(): return await self.count(mem, "tbl_taskslice", '"status" = 200') == 8
            await self._execute(mem, work, done, parallelism=3)
            rows = await self.slice_rows(mem, h.g_task)
            assert [r["result"] for r in rows] == [{"i": i} for i in range(8)] and all(r["run_count"] == 1 for r in rows)
            await self.tid(mem)
            assert await self.task_status(mem, h.g_task) == sz.TASK_STATUS_SUCCEEDED
        self.run(body)


    def test_failure_retried_then_succeeds_01(self):
        async def body(mem: PgSGAMemory):
            h = await self._task(mem, slices=1, retry_limit=1)
            async def work(ctx):
                if ctx.slice.run_count == 1: raise ValueError("first \x00")
                return {"run": ctx.slice.run_count}
            async def done(): return (await self.slice_rows(mem, h.g_task))[0]["status"] == 200
            await self._execute(mem, work, done)
            assert (await self.slice_rows(mem, h.g_task))[0]["result"] == {"run": 2}
        self.run(body, slice_backoff_base_sec=0.01, slice_backoff_cap_sec=0.01)


    def test_bad_request_terminates_task_01(self):
        """The task is 400 with the error in its status data; no slice stays in flight and the rest never run"""
        async def body(mem: PgSGAMemory):
            h = await self._task(mem, slices=3, retry_limit=5)
            async def work(ctx): raise TaskBadRequestError("wrong args")
            async def done(): return (await self.slice_rows(mem, h.g_task))[0]["status"] == 120
            await self._execute(mem, work, done)
            t = await self.task_row(mem, h.g_task)
            assert t["status"] == sz.TASK_STATUS_BAD_REQUEST and t["status_data"]["msg"] == "wrong args"
            assert [r["status"] for r in await self.slice_rows(mem, h.g_task)] == [120, 0, 0]
        self.run(body)


    def test_invalid_result_fails_permanently_01(self):
        async def body(mem: PgSGAMemory):
            h = await self._task(mem, slices=1, retry_limit=5)
            async def work(ctx): return {"text": "a\x00"}
            async def done(): return (await self.slice_rows(mem, h.g_task))[0]["status"] == 500
            d = await self._execute(mem, work, done)
            assert d.daemon_failure is None
        self.run(body)
