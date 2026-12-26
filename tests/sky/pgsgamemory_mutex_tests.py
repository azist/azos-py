"""
Integration tests of `PgSGAMemory` mutexes against a local PostgreSQL (see `pgsgamemory_harness.py`)

Copyright (C) 2020 - 2026 Azist, MIT License
"""

import asyncio

import pytest

from azos.db.filters import Filter
from azos.exceptions import AzosError
from azos.sky.pgsgamemory import PgSGAMemory
from azos.sky.sgamemory import MutexHandle, MutexSetArgs

from pgsgamemory_harness import PgSGAMemoryTestHarness


def _args(key: str = "k1", value: str = "v1", timeout: float = 60.0, ns: str = "ns1") -> MutexSetArgs:
    return MutexSetArgs(owner_app="app1", owner_cmp="cmp1", ns=ns, key=key, value=value,
                        timeout=timeout, description="test mutex")


class TestPgSGAMemoryMutex(PgSGAMemoryTestHarness):

    def test_harness_01(self):
        """Harness connects, truncates and leaves the tables empty"""
        async def body(mem: PgSGAMemory):
            assert mem.is_daemon_active
            for t in ("tbl_mutex", "tbl_slot", "tbl_task", "tbl_taskslice"):
                assert await self.count(mem, t) == 0
        self.run(body)


    def test_set_01(self):
        """A mutex is set and its row matches the args"""
        async def body(mem: PgSGAMemory):
            h = await mem.mutex_set(_args())
            assert h is not None and h.g_mutex > 0
            row = await self.fetchrow(mem, 'SELECT * FROM tbl_mutex WHERE "gdid" = $1', h.g_mutex)
            assert row["ns"] == "ns1" and row["key"] == "k1" and row["value"] == "v1"
            assert row["owner_app"] == "app1" and row["owner_cmp"] == "cmp1"
            assert 59 <= (row["end_utc"] - row["set_utc"]).total_seconds() <= 61
        self.run(body)


    def test_set_live_conflict_01(self):
        """A live mutex blocks another set of the same [ns, key] with 429; the holder is unchanged"""
        async def body(mem: PgSGAMemory):
            h = await mem.mutex_set(_args(value="first"))
            assert h is not None
            with pytest.raises(AzosError) as e:
                await mem.mutex_set(_args(value="second"))
            assert e.value.src == 429
            rows = await self.fetch(mem, 'SELECT "gdid", "value" FROM tbl_mutex')
            assert [(r["gdid"], r["value"]) for r in rows] == [(h.g_mutex, "first")]
        self.run(body)


    def test_set_other_key_01(self):
        """Different keys / namespaces do not conflict"""
        async def body(mem: PgSGAMemory):
            assert await mem.mutex_set(_args(key="a")) is not None
            assert await mem.mutex_set(_args(key="b")) is not None
            assert await mem.mutex_set(_args(key="a", ns="ns2")) is not None
            assert await self.count(mem, "tbl_mutex") == 3
        self.run(body)


    def test_set_over_expired_01(self):
        """An EXPIRED mutex is dropped and a NEW one (new gdid) is inserted in one call, without the drop cycle"""
        async def body(mem: PgSGAMemory):
            old = await mem.mutex_set(_args(value="old", timeout=10))
            assert old is not None
            with self.clock_shift(11):
                new = await mem.mutex_set(_args(value="new", timeout=10))
            assert new is not None and new.g_mutex != old.g_mutex
            rows = await self.fetch(mem, 'SELECT "gdid", "value" FROM tbl_mutex')
            assert [(r["gdid"], r["value"]) for r in rows] == [(new.g_mutex, "new")]
        self.run(body)


    def test_set_not_yet_expired_01(self):
        """Just before its end the mutex still blocks"""
        async def body(mem: PgSGAMemory):
            assert await mem.mutex_set(_args(timeout=10)) is not None
            with self.clock_shift(9):
                with pytest.raises(AzosError) as e:
                    await mem.mutex_set(_args())
            assert e.value.src == 429
        self.run(body)


    def test_stale_release_after_takeover_01(self):
        """A late release by the expired holder can not remove the new mutex"""
        async def body(mem: PgSGAMemory):
            old = await mem.mutex_set(_args(timeout=10))
            assert old is not None
            with self.clock_shift(11):
                new = await mem.mutex_set(_args(timeout=10))
            assert new is not None
            assert await mem.mutex_release(old) is False
            assert await self.count(mem, "tbl_mutex", '"gdid" = $1', new.g_mutex) == 1
            assert await mem.mutex_release(new) is True
            assert await self.count(mem, "tbl_mutex") == 0
        self.run(body)


    def test_set_race_over_expired_01(self):
        """Concurrent setters of one expired key: exactly one wins, the rest get 429"""
        async def body(mem: PgSGAMemory):
            assert await mem.mutex_set(_args(value="old", timeout=10)) is not None
            with self.clock_shift(11):
                results = await asyncio.gather(*(mem.mutex_set(_args(value=f"w{i}", timeout=10)) for i in range(4)),
                                               return_exceptions=True)
            won = [r for r in results if isinstance(r, MutexHandle)]
            lost = [r for r in results if isinstance(r, AzosError) and r.src == 429]
            assert len(won) == 1 and len(lost) == 3, results
            rows = await self.fetch(mem, 'SELECT "gdid" FROM tbl_mutex')
            assert [r["gdid"] for r in rows] == [won[0].g_mutex]
        self.run(body)


    def test_release_01(self):
        """Release returns True once, then False"""
        async def body(mem: PgSGAMemory):
            h = await mem.mutex_set(_args())
            assert h is not None
            assert await mem.mutex_release(h) is True
            assert await mem.mutex_release(h) is False
            assert await mem.mutex_set(_args()) is not None  # free again
        self.run(body)


    def test_release_after_close_01(self):
        """Once the memory is closed a release is a no-op returning None"""
        async def body(mem: PgSGAMemory):
            h = await mem.mutex_set(_args())
            await mem.__aexit__(None, None, None)
            assert await mem.mutex_release(h) is None
            assert await self.count(mem, "tbl_mutex") == 1
        self.run(body)


    def test_drop_expired_01(self):
        """The drop cycle removes only expired mutexes"""
        async def body(mem: PgSGAMemory):
            await mem.mutex_set(_args(key="short", timeout=10))
            await mem.mutex_set(_args(key="long", timeout=100))
            with self.clock_shift(11):
                await mem.drop_expired_mutexes()
            rows = await self.fetch(mem, 'SELECT "key" FROM tbl_mutex')
            assert [r["key"] for r in rows] == ["long"]
        self.run(body)


    def test_list_01(self):
        """List filters by allowed fields and orders"""
        async def body(mem: PgSGAMemory):
            for k in ("c", "a", "b"):
                await mem.mutex_set(_args(key=k))
            await mem.mutex_set(_args(key="z", ns="other"))
            got = await mem.mutex_list(Filter(where='ns == "ns1"', order="key asc"))
            assert [m.key for m in got] == ["a", "b", "c"]
        self.run(body)
