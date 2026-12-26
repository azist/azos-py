"""
Pure unit tests of `PgSGAMemory` task helpers (no DB needed): transient error classification, splitting of the acquire
record, config clamping, acquire spread rotation and the slice release retry loop (fake connection, fake clock)

Copyright (C) 2020 - 2026 Azist, MIT License
"""

import re
import uuid
from datetime import datetime

import asyncpg
import pytest

import azos.sky.pgsgamemory as pgm
from azos.chassis import AppChassis
from azos.db.pgconnector import PgConnector  # imports azos.chassis before azos.descriptor
from azos.descriptor import Descriptor
from azos.exceptions import AzosError
from azos.sky.pgsgamemory import PgSGAMemory, _is_transient_db_error, _split_acquired
from azos.daemons import DaemonStatus
from azos.db.filters import Filter
from azos.sky.sgamemory import MutexHandle, MutexSetArgs, RamSlotGetArgs, TaskAcquiredSlice, TaskDetailedInfo, TaskSliceDetailedInfo


#region _is_transient_db_error

@pytest.mark.parametrize("err", [
    asyncpg.exceptions.ConnectionDoesNotExistError("x"),   # 08003, connection lost mid-call
    asyncpg.exceptions.ConnectionFailureError("x"),        # 08006
    asyncpg.exceptions.PostgresConnectionError("x"),       # 08000
    asyncpg.exceptions.AdminShutdownError("x"),            # 57P01 failover/switchover
    asyncpg.exceptions.CrashShutdownError("x"),            # 57P02
    asyncpg.exceptions.CannotConnectNowError("x"),         # 57P03 starting up
    asyncpg.exceptions.TooManyConnectionsError("x"),       # 53300
    asyncpg.exceptions.ReadOnlySQLTransactionError("x"),   # 25006 demoted node after failover
    asyncpg.exceptions.QueryCanceledError("x"),            # 57014 statement_timeout / canceled by admin
    ConnectionRefusedError("x"),                           # OSError
    TimeoutError("x"),                                     # OSError (client command/acquire timeout)
    OSError("x"),
])
def test_transient_01(err):
    assert _is_transient_db_error(err)


@pytest.mark.parametrize("err", [
    asyncpg.exceptions.UniqueViolationError("x"),
    asyncpg.exceptions.CheckViolationError("x"),           # e.g. result over 256 KB
    asyncpg.exceptions.DataError("x"),
    asyncpg.exceptions.UndefinedTableError("x"),
    asyncpg.exceptions.InterfaceError("x"),                # e.g. pool closed
    ValueError("x"),
    RuntimeError("x"),
])
def test_not_transient_01(err):
    assert not _is_transient_db_error(err)

#endregion


#region _split_acquired

T_START = datetime(2026, 6, 1, 10, 0, 0)

def _acquired_row(**over) -> dict:
    """A record as returned by SQL_TASK_SLICE_ACQUIRE: slice columns + `t_` prefixed task detail columns"""
    ctag = uuid.UUID("12345678-1234-5678-1234-567812345678")
    row = {
        # slice
        "gdid": 2001, "g_task": 1001, "ctag": ctag, "seq": 0, "title": "slice 0", "start_host": "h1",
        "start_utc": T_START, "status": 100, "status_host": "h1", "status_msg": None, "status_utc": T_START,
        "run_count": 1, "args": {"i": 0}, "result": None,
        # task
        "t_gdid": 1001, "t_ctag": ctag, "t_title": "task", "t_app": "app", "t_component": "cmp", "t_nice": 0,
        "t_start_utc": T_START, "t_end_utc": T_START, "t_mode": 0, "t_retry_limit": 2, "t_slice_timeout_sec": 60,
        "t_g_antecedent": None, "t_antecedent_success": True, "t_principal_id": None, "t_status": 100,
        "t_status_msg": "started", "t_status_utc": T_START, "t_target_id": "tgt", "t_args_snippet": '{"a": 1}',
        "t_status_host": "h0", "t_status_data": None, "t_args": {"a": 1}, "t_crt_app": "capp", "t_crt_cmp": "ccmp",
        "t_crt_host": "h0", "t_crt_utc": T_START, "t_crt_actor": "user", "t_crt_origin": 7,
    }
    row.update(over)
    return row


def test_split_acquired_01():
    """Slice and task columns land in their dataclasses; same-named columns (gdid/status/args) are not mixed up"""
    got = _split_acquired(_acquired_row())
    assert isinstance(got, TaskAcquiredSlice)
    assert isinstance(got.task, TaskDetailedInfo) and isinstance(got.slice, TaskSliceDetailedInfo)
    assert got.slice.gdid == 2001 and got.task.gdid == 1001
    assert got.slice.args == {"i": 0} and got.task.args == {"a": 1}
    assert got.slice.status == 100 and got.task.status_msg == "started"
    assert got.task.component == "cmp" and got.task.slice_timeout_sec == 60 and got.task.crt_origin == 7


def test_split_acquired_ctag_str_01():
    """ctag uuid is converted to str on both parts"""
    got = _split_acquired(_acquired_row())
    assert got.slice.ctag == got.task.ctag == "12345678-1234-5678-1234-567812345678"


def test_split_acquired_matches_sql_01():
    """Every task column aliased in the acquire SQL maps to a TaskDetailedInfo field (and back)"""
    aliased = set(re.findall(rf'AS "{pgm._ACQ_TASK_PREFIX}(\w+)"', pgm._SQL_ACQ_TASK_COLS))
    assert aliased == set(TaskDetailedInfo.__dataclass_fields__)

#endregion


#region config clamping and spread rotation

@pytest.fixture
def chassis():
    app = AppChassis(app_id="sga-unit-test", ep_path=__file__)
    try:
        yield app
    finally:
        app.dispose()


def _mem(chassis, **config) -> PgSGAMemory:
    return PgSGAMemory(chassis, None, Descriptor(config, chassis))


@pytest.mark.parametrize("cfg, expected", [
    (None, 4), (0, 4), (1, 1), (2, 2), (16, 16), (17, 16), (1000, 16), (-3, 1),
])
def test_cfg_acquire_spread_01(chassis, cfg, expected):
    """task_acquire_spread: default 4, clamped to 1..16"""
    mem = _mem(chassis, **({} if cfg is None else {"task_acquire_spread": cfg}))
    assert mem._task_acquire_spread == expected


@pytest.mark.parametrize("cfg, expected", [
    (None, 100.0), (0, 0.0), (5.5, 5.5), (600, 600.0), (601, 600.0), (-1, 0.0),
])
def test_cfg_release_budget_01(chassis, cfg, expected):
    """acquired_task_release_budget: default 100 s, 0 = no retries, max 600 s"""
    mem = _mem(chassis, **({} if cfg is None else {"acquired_task_release_budget": cfg}))
    assert mem._release_budget_sec == expected


def test_cfg_tid_and_backoff_defaults_01(chassis):
    mem = _mem(chassis)
    assert mem._tid_batch_size == 200
    assert mem._tid_grace.total_seconds() == 60
    assert mem._tid_statement_ms == 10000
    assert mem._slice_backoff_base_sec == 5.0 and mem._slice_backoff_cap_sec == 300.0


def test_cfg_backoff_cap_not_below_base_01(chassis):
    mem = _mem(chassis, slice_backoff_base_sec=50, slice_backoff_cap_sec=10)
    assert mem._slice_backoff_cap_sec == 50


@pytest.mark.parametrize("spread", [1, 3, 4, 16])
def test_acquire_skip_rotation_01(chassis, spread):
    """Skip starts at the instance phase and rotates 0..spread-1 covering every value once per period"""
    mem = _mem(chassis, task_acquire_spread=spread)
    start = int(chassis.instance_id, 16) % spread
    got = [mem._next_acquire_skip() for _ in range(spread * 3)]
    assert got[0] == start
    assert got == [(start + i) % spread for i in range(spread * 3)]

#endregion


#region release retry loop (fake connection + fake clock)

class _FakeConn:
    """Plays a script: each fetchval pops the next step, raising it if it is an exception"""
    def __init__(self, script: list):
        self.script = list(script)
        self.calls = 0
        self.terminated = 0

    def terminate(self): self.terminated += 1

    async def fetchval(self, *args):
        self.calls += 1
        step = self.script.pop(0)
        if isinstance(step, BaseException):
            raise step
        return step


class _FakePgc:
    def __init__(self, conn: _FakeConn):
        self.conn = conn

    def get_connection(self, name):
        conn = self.conn
        class _Ctx:
            async def __aenter__(self): return conn
            async def __aexit__(self, *a): return False
        return _Ctx()


@pytest.fixture
def fake_clock(monkeypatch):
    """Replaces monotonic() and asyncio.sleep() of pgsgamemory: sleeping advances the clock instantly"""
    state = {"now": 1000.0, "sleeps": []}

    async def fake_sleep(delay):
        state["sleeps"].append(delay)
        state["now"] += delay

    monkeypatch.setattr(pgm, "monotonic", lambda: state["now"])
    monkeypatch.setattr(pgm.asyncio, "sleep", fake_sleep)
    return state


def _release(chassis, script: list, *, success: bool = True, **config):
    """Runs one release against a scripted fake connection; returns (conn, error or None)"""
    import asyncio
    mem = _mem(chassis, **config)
    conn = _FakeConn(script)
    mem._pgc = _FakePgc(conn)  # type: ignore[assignment]
    acquired = _split_acquired(_acquired_row())

    async def go():
        if success:
            await mem.task_slice_release_success(acquired, "ok", {"r": 1})
        else:
            await mem.task_slice_release_failed(acquired, "bad", ValueError("boom"))

    try:
        asyncio.run(go())
        return conn, None
    except Exception as err:
        return conn, err


def _lost():
    return asyncpg.exceptions.ConnectionDoesNotExistError("connection lost")


def test_release_first_try_01(chassis, fake_clock):
    conn, err = _release(chassis, [200])
    assert err is None and conn.calls == 1 and fake_clock["sleeps"] == []


@pytest.mark.parametrize("success", [True, False])
def test_release_retries_then_ok_01(chassis, fake_clock, success):
    """Two transient errors, then success: 3 calls, delays 2 then 4 seconds (+ jitter <= 0.3)"""
    conn, err = _release(chassis, [_lost(), asyncpg.exceptions.AdminShutdownError("failover"), 120], success=success)
    assert err is None and conn.calls == 3
    d = fake_clock["sleeps"]
    assert len(d) == 2 and 2.0 <= d[0] <= 2.3 and 4.0 <= d[1] <= 4.3


def test_release_additive_backoff_01(chassis, fake_clock):
    """Delays 2, 4, 7, then 7 repeats (each + 0..0.3 jitter)"""
    conn, err = _release(chassis, [_lost()] * 6 + [200])
    assert err is None and conn.calls == 7
    assert [int(x) for x in fake_clock["sleeps"]] == [2, 4, 7, 7, 7, 7], fake_clock["sleeps"]
    assert all(0 <= x - b <= 0.3 for x, b in zip(fake_clock["sleeps"], [2, 4, 7, 7, 7, 7]))


def test_release_budget_exhausted_01(chassis, fake_clock):
    """Budget 20 s: sleeps 2+4+7 = 13 s, the next 7+ s delay would exceed 20 s, so the error leaks as AzosError 500"""
    conn, err = _release(chassis, [_lost()] * 10, acquired_task_release_budget=20)
    assert isinstance(err, AzosError) and err.src == 500
    assert isinstance(err.__cause__, asyncpg.exceptions.ConnectionDoesNotExistError)
    assert conn.calls == 4 and len(fake_clock["sleeps"]) == 3


def test_release_default_budget_bounds_time_01(chassis, fake_clock):
    """With the default 100 s budget the total time slept never exceeds 100 s"""
    conn, err = _release(chassis, [_lost()] * 100)
    assert isinstance(err, AzosError)
    assert sum(fake_clock["sleeps"]) <= 100.0
    assert conn.calls == len(fake_clock["sleeps"]) + 1


def test_release_budget_exhausted_oserror_01(chassis, fake_clock):
    """A network OSError exhausting the budget leaks wrapped as AzosError 500 (not raw OSError)"""
    conn, err = _release(chassis, [ConnectionResetError("reset")] * 10, acquired_task_release_budget=5)
    assert isinstance(err, AzosError) and err.src == 500
    assert isinstance(err.__cause__, ConnectionResetError)
    assert conn.calls == 2


def test_release_budget_zero_no_retry_01(chassis, fake_clock):
    conn, err = _release(chassis, [_lost(), 200], acquired_task_release_budget=0)
    assert isinstance(err, AzosError) and err.src == 500
    assert conn.calls == 1 and fake_clock["sleeps"] == []


def test_release_permanent_error_no_retry_01(chassis, fake_clock):
    """A check violation is bad data: AzosError 400 at once, no retry"""
    conn, err = _release(chassis, [asyncpg.exceptions.CheckViolationError("too big"), 200], success=False)
    assert isinstance(err, AzosError) and err.src == 400
    assert conn.calls == 1 and fake_clock["sleeps"] == []


def test_release_success_bad_result_fails_permanently_01(chassis, fake_clock):
    """A success release rejected as bad data is followed by one permanent failure release, then AzosError 500"""
    conn, err = _release(chassis, [asyncpg.exceptions.UntranslatableCharacterError("nul"), 500])
    assert isinstance(err, AzosError) and err.src == 500 and "can not be stored" in err.message
    assert conn.calls == 2 and fake_clock["sleeps"] == []


@pytest.mark.parametrize("err, terminated", [
    (asyncpg.exceptions.ReadOnlySQLTransactionError("read-only"), 1), (asyncpg.exceptions.QueryCanceledError("timeout"), 0)])
def test_release_retries_failover_errors_01(chassis, fake_clock, err, terminated):
    """Read-only node and canceled query are retried; only the connection to the read-only node is dropped"""
    conn, leaked = _release(chassis, [err, 200])
    assert leaked is None and conn.calls == 2 and conn.terminated == terminated and len(fake_clock["sleeps"]) == 1


def test_release_lost_response_confirmed_01(chassis, fake_clock):
    """A retry which updates 0 rows asks whether the earlier try did commit; the first try never does"""
    conn, err = _release(chassis, [_lost(), None, 200])
    assert err is None and conn.calls == 3 and conn.script == []


def test_release_stale_is_silent_01(chassis, fake_clock):
    """0 rows (attempt no longer current) is logged and dropped, not raised"""
    conn, err = _release(chassis, [None])
    assert err is None and conn.calls == 1


def test_release_without_connector_is_noop_01(chassis):
    """No connector (not entered / exited) -> silent no-op"""
    import asyncio
    mem = _mem(chassis)
    asyncio.run(mem.task_slice_release_success(_split_acquired(_acquired_row()), "ok", None))

#endregion


#region mutex/slot DB error wrapping (fake connection)

class _FailConn:
    """Every call raises `err`"""
    def __init__(self, err: BaseException):
        self.err = err

    async def _fail(self, *args):
        raise self.err

    execute = fetch = fetchrow = fetchval = _fail


class _FakeGdid:
    def generate(self, name): return 1


def _mem_failing(chassis, err: BaseException) -> PgSGAMemory:
    mem = _mem(chassis)
    mem._pgc = _FakePgc(_FailConn(err))  # type: ignore[assignment]
    mem._gdid = _FakeGdid()              # type: ignore[assignment]
    mem._daemon_status = DaemonStatus.RUNNING
    return mem


_MUTEX_ARGS = dict(owner_app="app", owner_cmp="cmp", ns="ns1", key="k1", value="v", timeout=10, description="d")

_CALLS = {
    "mutex_list":      lambda m: m.mutex_list(Filter()),
    "mutex_set":       lambda m: m.mutex_set(MutexSetArgs(**_MUTEX_ARGS)),
    "mutex_release":   lambda m: m.mutex_release(MutexHandle(g_mutex=1)),
    "ram_slot_list":   lambda m: m.ram_slot_list(Filter()),
    "ram_slot_get":    lambda m: m.ram_slot_get(RamSlotGetArgs(ns="ns1", key="k1")),
    "ram_slot_delete": lambda m: m.ram_slot_delete(RamSlotGetArgs(ns="ns1", key="k1")),
}


@pytest.mark.parametrize("call", list(_CALLS))
@pytest.mark.parametrize("err, src", [
    (ConnectionResetError("reset"), 500),                       # raw OSError
    (TimeoutError("timeout"), 500),                             # OSError (connect/command timeout)
    (asyncpg.exceptions.ConnectionDoesNotExistError("x"), 500),
    (asyncpg.exceptions.InterfaceError("pool closed"), 500),
    (asyncpg.exceptions.DataError("x"), 400),
    (asyncpg.exceptions.CheckViolationError("x"), 400),
])
def test_db_error_wrapped_01(chassis, call, err, src):
    """Raw DB/network errors of mutex and slot calls surface as AzosError (400 bad data, else 500) chained to the cause"""
    import asyncio
    mem = _mem_failing(chassis, err)
    with pytest.raises(AzosError) as got:
        asyncio.run(_CALLS[call](mem))
    assert got.value.src == src
    assert got.value.__cause__ is err
    assert call in str(got.value.frm)
    assert ("mutex" if call.startswith("mutex") else "slot") in str(got.value).lower()


def test_mutex_set_violation_still_429_01(chassis):
    """The guard passes the mutex 429 through unchanged"""
    import asyncio
    mem = _mem_failing(chassis, asyncpg.exceptions.UniqueViolationError("dup"))
    with pytest.raises(AzosError) as got:
        asyncio.run(mem.mutex_set(MutexSetArgs(**_MUTEX_ARGS)))
    assert got.value.src == 429
    assert isinstance(got.value.__cause__, asyncpg.exceptions.UniqueViolationError)


@pytest.mark.parametrize("err", [ValueError("x"), RuntimeError("x")])
def test_non_db_error_not_wrapped_01(chassis, err):
    """Non-DB errors (programming bugs) are not disguised as DB errors"""
    import asyncio
    mem = _mem_failing(chassis, err)
    with pytest.raises(type(err)):
        asyncio.run(mem.ram_slot_get(RamSlotGetArgs(ns="ns1", key="k1")))

#endregion
