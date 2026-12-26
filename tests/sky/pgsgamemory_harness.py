"""
Test harness for `PgSGAMemory` integration tests running against a LOCAL PostgreSQL database.

The database must already exist, created from `src/azos/sky/memory.pg.sql` (the harness never creates it).
The connection string is taken from the environment variable `AZ_SGA_PG_TEST_DSN` via regular config
var expansion `$(AZ_SGA_PG_TEST_DSN)`, so credentials never go into git. When the variable is not set,
all harness tests are SKIPPED.

    export AZ_SGA_PG_TEST_DSN=postgresql://<user>:<password>@127.0.0.1:5432/sga_memory

The VS Code Python test runner loads `.env` from the workspace root automatically (`.env` is git-ignored),
so you can put `AZ_SGA_PG_TEST_DSN=...` there. From a shell: `set -a; . ./.env; set +a; uv run pytest tests/sky`

ATTENTION: every test TRUNCATES all SGA tables. As a safeguard the harness refuses to run against a non-local
host unless `AZ_SGA_PG_TEST_ALLOW_REMOTE=1` is set.

Usage:

```python
class TestMutex(PgSGAMemoryTestHarness):
    def test_set_01(self):
        async def body(mem: PgSGAMemory):
            assert await mem.mutex_set(...) is not None
        self.run(body)
```

Copyright (C) 2020 - 2026 Azist, MIT License
"""

import asyncio
import os
from configparser import ConfigParser
from contextlib import contextmanager
from datetime import datetime, timedelta
from typing import Any, Awaitable, Callable, Iterator
from urllib.parse import urlparse
from uuid import uuid4

import pytest

from azos.ambient import Ambient
from azos.chassis import AppChassis
from azos.db.pgconnector import PgConnector  # imports azos.chassis before azos.descriptor
from azos.descriptor import Descriptor
from azos.gdid8 import GDIDGenerator
import azos.sky.constraints as sz
from azos.sky.pgsgamemory import SGA_MEMORY_POOL_NAME, PgSGAMemory
from azos.sky.sgamemory import TaskAcquiredSlice, TaskCreateArgs, TaskHandle


# Environment variable holding the test database DSN (never commit credentials)
ENV_DSN = "AZ_SGA_PG_TEST_DSN"

# Set to `1` to allow tests (which TRUNCATE tables) against a non-local host
ENV_ALLOW_REMOTE = "AZ_SGA_PG_TEST_ALLOW_REMOTE"

# GDID authority used by tests; GDIDGenerator holds a machine-wide lock per authority, so do not run an app with it
TEST_GDID_AUTHORITY = 251

# All SGA memory tables, truncated before every test. Slices go first for readability, CASCADE handles the FK anyway
SGA_TABLES = ("tbl_taskslice", "tbl_task", "tbl_mutex", "tbl_slot")

_LOCAL_HOSTS = ("localhost", "127.0.0.1", "::1", "")

# Default app:component which test tasks are created for and acquired by
TEST_APP = "test-app"
TEST_CMP = "test-cmp"


def _dsn() -> str | None:
    return (os.environ.get(ENV_DSN) or "").strip() or None


def _ensure_local(dsn: str) -> None:
    """Refuses DSNs pointing to non-local hosts (the harness truncates all tables) unless explicitly allowed"""
    if os.environ.get(ENV_ALLOW_REMOTE) == "1": return
    host = (urlparse(dsn).hostname or "").lower()
    if host not in _LOCAL_HOSTS:
        raise RuntimeError(f"Refusing to TRUNCATE SGA tables on non-local host `{host}`; set {ENV_ALLOW_REMOTE}=1 to allow")


class PgSGAMemoryTestHarness:
    """
    Base class of `PgSGAMemory` integration tests. Not collected by pytest itself (name does not start with `Test`).

    Each `run()` allocates a fresh chassis with `PgConnector` + `GDIDGenerator` + `PgSGAMemory`, truncates all SGA tables,
    runs the async test body and disposes everything, so tests are isolated and run on their own event loop.
    Background daemon steps (drop expired mutexes/slots, TID) are OFF by default: tests call them explicitly,
    nothing changes the DB behind the test's back.
    """

    # Default `PgSGAMemory` config; override per class or pass `**config` to `run()`
    MEMORY_CONFIG: dict[str, Any] = {
        "drop_expired_mutexes": False,
        "drop_expired_slots": False,
        "ensure_task_invariants": False,
    }

    # Default pool config of the `sga-memory` pool (`dsn` is added by the harness)
    POOL_CONFIG: dict[str, Any] = {
        "min-size": 1,
        "max-size": 4,
        "command-timeout": 10,
        "acquire-timeout": 10,
    }

    @pytest.fixture(autouse=True)
    def _require_db(self):
        """Skips the test when no test database is configured"""
        dsn = _dsn()
        if dsn is None:
            pytest.skip(f"PgSGAMemory DB tests need env var {ENV_DSN} (e.g. postgresql://user:pwd@127.0.0.1:5432/sga_memory)")
        _ensure_local(dsn)
        yield


    def run(self, body: Callable[[PgSGAMemory], Awaitable[Any]], *, truncate: bool = True, **config) -> Any:
        """Runs async `body(memory)` on a fresh event loop with an open `PgSGAMemory`; returns what `body` returns"""
        return asyncio.run(self._run(body, truncate, config))


    async def _run(self, body: Callable[[PgSGAMemory], Awaitable[Any]], truncate: bool, config: dict) -> Any:
        cfg = ConfigParser()
        cfg.read_dict({"gdid": {"authority": str(TEST_GDID_AUTHORITY)}})
        chassis = AppChassis(app_id="sga-test", ep_path=__file__, config=cfg)
        try:
            # Creation order = __aenter__ order: the connector opens its pools before memory resolves its dependencies
            pgc = PgConnector(chassis, None, Descriptor({
                "pools": [{"name": SGA_MEMORY_POOL_NAME, "dsn": f"$({ENV_DSN})", **self.POOL_CONFIG}]
            }, chassis))
            gdid = GDIDGenerator(chassis)
            chassis.deps.register(PgConnector, pgc)
            chassis.deps.register(GDIDGenerator, gdid)
            memory = PgSGAMemory(chassis, None, Descriptor({**self.MEMORY_CONFIG, **config}, chassis))

            async with chassis:
                if truncate:
                    await self.truncate_all(memory)
                return await body(memory)
        finally:
            chassis.dispose()


    @staticmethod
    async def truncate_all(memory: PgSGAMemory) -> None:
        """Deletes all rows of all SGA tables"""
        await PgSGAMemoryTestHarness.execute(memory, f"TRUNCATE TABLE {', '.join(SGA_TABLES)} CASCADE")


    #region ### DB helpers for asserts / arranging state directly ###

    @staticmethod
    def _pool(memory: PgSGAMemory):
        return memory.chassis.deps.get(PgConnector).get_connection(SGA_MEMORY_POOL_NAME)

    @staticmethod
    async def execute(memory: PgSGAMemory, sql: str, *args) -> str:
        """Executes raw SQL (positional `$1..$n` args) returning the status string, e.g. `UPDATE 1`"""
        async with PgSGAMemoryTestHarness._pool(memory) as conn:
            return await conn.execute(sql, *args)

    @staticmethod
    async def fetch(memory: PgSGAMemory, sql: str, *args) -> list:
        async with PgSGAMemoryTestHarness._pool(memory) as conn:
            return await conn.fetch(sql, *args)

    @staticmethod
    async def fetchrow(memory: PgSGAMemory, sql: str, *args):
        async with PgSGAMemoryTestHarness._pool(memory) as conn:
            return await conn.fetchrow(sql, *args)

    @staticmethod
    async def fetchval(memory: PgSGAMemory, sql: str, *args) -> Any:
        async with PgSGAMemoryTestHarness._pool(memory) as conn:
            return await conn.fetchval(sql, *args)

    @staticmethod
    async def count(memory: PgSGAMemory, table: str, where: str = "true", *args) -> int:
        """Counts rows of `table` matching optional raw `where` (positional args)"""
        return await PgSGAMemoryTestHarness.fetchval(memory, f"SELECT count(*) FROM {table} WHERE {where}", *args)

    #endregion


    #region ### Task helpers ###

    @staticmethod
    def task_args(*, slices: int | list = 3, start_in: float = -1.0, duration: float = 3600.0, **overrides) -> TaskCreateArgs:
        """
        Builds valid `TaskCreateArgs` for `TEST_APP:TEST_CMP` with `slices` slices (a count, or a ready list of
        `SliceCreateArgs`), starting `start_in` seconds from now (negative = already startable) and ending `duration`
        seconds after the start. Any field can be overridden
        """
        if isinstance(slices, list):
            overrides.setdefault("slices", slices)
            slices = 0
        sd = Ambient.utc_now() + timedelta(seconds=start_in)
        data: dict[str, Any] = dict(
            ctag=uuid4(), title="test task", app=TEST_APP, component=TEST_CMP, nice=0,
            start_utc=sd, end_utc=sd + timedelta(seconds=duration),
            mode=sz.TASK_MODE_AUTOFAIL, retry_limit=2, slice_timeout_sec=60,
            g_antecedent=None, antecedent_success=True, principal_id=None, status_msg=None,
            target_id="target-1", args={"a": 1}, create_component="test-creator",
            slices=[TaskCreateArgs.SliceCreateArgs(title=f"slice {i}", args={"i": i}) for i in range(slices)],
        )
        data.update(overrides)
        return TaskCreateArgs(**data)

    @staticmethod
    async def create_task(memory: PgSGAMemory, **kw) -> TaskHandle:
        """Creates a task (status 0) from `task_args(**kw)`"""
        h = await memory.task_create(PgSGAMemoryTestHarness.task_args(**kw))
        assert h is not None
        return h

    @staticmethod
    async def create_started(memory: PgSGAMemory, **kw) -> TaskHandle:
        """Creates a task and runs one TID cycle so it is RUNNING (100) and its slices are acquirable"""
        h = await PgSGAMemoryTestHarness.create_task(memory, **kw)
        await memory.ensure_task_invariants()
        assert await PgSGAMemoryTestHarness.task_status(memory, h.g_task) == sz.TASK_STATUS_RUNNING
        return h

    @staticmethod
    async def tid(memory: PgSGAMemory, cycles: int = 1) -> None:
        """Runs `cycles` TID runs (each: take the TID mutex, full sweep: reaper + all stamp pages, release)"""
        for _ in range(cycles):
            await memory.ensure_task_invariants()

    @staticmethod
    async def acquire(memory: PgSGAMemory, app: str = TEST_APP, cmp: str = TEST_CMP) -> TaskAcquiredSlice | None:
        return await memory.task_slice_acquire(app, cmp)

    @staticmethod
    async def task_row(memory: PgSGAMemory, g_task: int):
        return await PgSGAMemoryTestHarness.fetchrow(memory, 'SELECT * FROM tbl_task WHERE "gdid" = $1', g_task)

    @staticmethod
    async def task_status(memory: PgSGAMemory, g_task: int) -> int | None:
        return await PgSGAMemoryTestHarness.fetchval(memory, 'SELECT "status" FROM tbl_task WHERE "gdid" = $1', g_task)

    @staticmethod
    async def slice_rows(memory: PgSGAMemory, g_task: int) -> list:
        """All slice rows of the task in `seq` order"""
        return await PgSGAMemoryTestHarness.fetch(memory,
            'SELECT * FROM tbl_taskslice WHERE "g_task" = $1 ORDER BY "seq"', g_task)

    @staticmethod
    async def slice_row(memory: PgSGAMemory, g_slice: int):
        return await PgSGAMemoryTestHarness.fetchrow(memory, 'SELECT * FROM tbl_taskslice WHERE "gdid" = $1', g_slice)

    #endregion


    @staticmethod
    @contextmanager
    def clock_shift(seconds: float) -> Iterator[None]:
        """
        Shifts `Ambient.utc_now()` (the only clock source of SGA memory) by `seconds` within the block, so tests can
        "travel" past expirations/back-offs/timeouts without sleeping. Shifts nest (they add up)
        """
        original = Ambient.__dict__["utc_now"]  # the staticmethod object itself
        prior = original.__func__
        delta = timedelta(seconds=seconds)

        def shifted(tz: bool = False) -> datetime:
            return prior(tz) + delta

        Ambient.utc_now = staticmethod(shifted)  # type: ignore[method-assign]
        try:
            yield
        finally:
            Ambient.utc_now = original  # type: ignore[method-assign]
