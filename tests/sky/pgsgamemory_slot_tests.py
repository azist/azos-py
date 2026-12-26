"""
Integration tests of `PgSGAMemory` RAM slots against a local PostgreSQL (see `pgsgamemory_harness.py`)

Copyright (C) 2020 - 2026 Azist, MIT License
"""

import asyncio
import secrets

import asyncpg
import pytest

from azos.daemons import DaemonStatus
from azos.db.filters import Filter
from azos.exceptions import AzosError
from azos.sky.pgsgamemory import PgSGAMemory
from azos.sky.sgamemory import RamSlotData, RamSlotGetArgs, RamSlotSetArgs

from pgsgamemory_harness import PgSGAMemoryTestHarness


def _args(key: str = "k1", value: dict | None = None, timeout: float | None = None, ns: str = "ns1",
          component: str = "cmp1", description: str = "test slot") -> RamSlotSetArgs:
    return RamSlotSetArgs(ns=ns, key=key, value={"v": 1} if value is None else value,
                          component=component, description=description, timeout=timeout)


def _key(key: str = "k1", ns: str = "ns1", gdid: int | None = None) -> RamSlotGetArgs:
    return RamSlotGetArgs(ns=ns, key=key, gdid=gdid)


class TestPgSGAMemorySlot(PgSGAMemoryTestHarness):

    #region set / get

    def test_set_01(self):
        """A slot is set, the returned data echoes the args and the row matches"""
        async def body(mem: PgSGAMemory):
            got = await mem.ram_slot_set(_args(value={"a": 1}, timeout=60))
            row = await self.fetchrow(mem, 'SELECT * FROM tbl_slot WHERE "ns" = $1 AND "key" = $2', "ns1", "k1")
            assert row["gdid"] > 0
            assert got == RamSlotData(gdid=row["gdid"], ns="ns1", key="k1", value={"a": 1}, component="cmp1",
                                      description="test slot", timeout=60)
            assert row["value"] == {"a": 1}
            assert row["set_cmp"] == "cmp1" and row["description"] == "test slot"
            assert row["set_app"] and row["set_host"] and row["set_actor"]
            assert 59 <= (row["end_utc"] - row["set_utc"]).total_seconds() <= 61
        self.run(body)


    def test_get_01(self):
        """Get returns the stored value and the remaining timeout"""
        async def body(mem: PgSGAMemory):
            await mem.ram_slot_set(_args(value={"a": 1}, timeout=60))
            with self.clock_shift(20):
                got = await mem.ram_slot_get(_key())
            assert got is not None
            assert (got.ns, got.key, got.value, got.component, got.description) == \
                   ("ns1", "k1", {"a": 1}, "cmp1", "test slot")
            assert got.timeout is not None and 39 <= got.timeout <= 41
        self.run(body)


    def test_get_missing_01(self):
        """Get of an absent key / namespace returns None"""
        async def body(mem: PgSGAMemory):
            await mem.ram_slot_set(_args())
            assert await mem.ram_slot_get(_key(key="nope")) is None
            assert await mem.ram_slot_get(_key(ns="nope")) is None
        self.run(body)


    def test_get_inactive_01(self):
        """Get on a memory which is stopping or closed raises 503 (the answer is unknown) instead of returning None"""
        async def body(mem: PgSGAMemory):
            args = RamSlotGetArgs(ns="ns1", key="k1")
            mem._daemon_status = DaemonStatus.STOPPING
            with pytest.raises(AzosError) as e:
                await mem.ram_slot_get(args)
            assert e.value.src == 503 and e.value.status_code == 503
            mem._daemon_status = DaemonStatus.RUNNING
            assert await mem.ram_slot_get(args) is None  # active: None = does not exist

            await mem.__aexit__(None, None, None)
            with pytest.raises(AzosError) as e:
                await mem.ram_slot_get(args)
            assert e.value.src == 503
        self.run(body)


    def test_no_timeout_01(self):
        """A slot without timeout has NULL end_utc, reads back with timeout None and never expires"""
        async def body(mem: PgSGAMemory):
            got = await mem.ram_slot_set(_args(timeout=None))
            assert got is not None and got.timeout is None
            assert await self.fetchval(mem, 'SELECT "end_utc" FROM tbl_slot') is None
            with self.clock_shift(10 * 365 * 24 * 3600):
                got = await mem.ram_slot_get(_key())
                assert got is not None and got.timeout is None
                await mem.drop_expired_slots()
            assert await self.count(mem, "tbl_slot") == 1
        self.run(body)


    def test_value_roundtrip_01(self):
        """Nested JSON values (lists, nulls, bools, floats, unicode) survive the jsonb round trip"""
        value = {"s": "привет 世界 ✓", "i": -42, "f": 3.25, "b": True, "n": None,
                 "l": [1, "two", {"three": [3]}], "d": {"x": {"y": {"z": []}}}}
        async def body(mem: PgSGAMemory):
            await mem.ram_slot_set(_args(value=value))
            got = await mem.ram_slot_get(_key())
            assert got is not None and got.value == value
        self.run(body)


    def test_empty_value_01(self):
        """An empty dict is a valid value"""
        async def body(mem: PgSGAMemory):
            await mem.ram_slot_set(_args(value={}))
            got = await mem.ram_slot_get(_key())
            assert got is not None and got.value == {}
        self.run(body)


    def test_keys_isolated_01(self):
        """Different keys / namespaces are separate slots"""
        async def body(mem: PgSGAMemory):
            await mem.ram_slot_set(_args(key="a", value={"v": "a"}))
            await mem.ram_slot_set(_args(key="b", value={"v": "b"}))
            await mem.ram_slot_set(_args(key="a", ns="ns2", value={"v": "ns2a"}))
            assert await self.count(mem, "tbl_slot") == 3
            assert (await mem.ram_slot_get(_key(key="a"))).value == {"v": "a"}
            assert (await mem.ram_slot_get(_key(key="b"))).value == {"v": "b"}
            assert (await mem.ram_slot_get(_key(key="a", ns="ns2"))).value == {"v": "ns2a"}
        self.run(body)

    #endregion

    #region overwrite (last-wins)

    def test_overwrite_01(self):
        """Setting an existing [ns, key] replaces the whole record (value, component, description, timeout, gdid)"""
        async def body(mem: PgSGAMemory):
            await mem.ram_slot_set(_args(value={"v": "old"}, component="c-old", description="old", timeout=60))
            g_old = await self.fetchval(mem, 'SELECT "gdid" FROM tbl_slot')
            await mem.ram_slot_set(_args(value={"v": "new"}, component="c-new", description="new", timeout=None))
            rows = await self.fetch(mem, 'SELECT * FROM tbl_slot')
            assert len(rows) == 1
            r = rows[0]
            assert r["gdid"] != g_old
            assert (r["value"], r["set_cmp"], r["description"], r["end_utc"]) == ({"v": "new"}, "c-new", "new", None)
            got = await mem.ram_slot_get(_key())
            assert got is not None and got.value == {"v": "new"} and got.timeout is None
        self.run(body)


    def test_overwrite_extends_timeout_01(self):
        """Re-setting a slot before it expires moves its end forward"""
        async def body(mem: PgSGAMemory):
            await mem.ram_slot_set(_args(timeout=10))
            with self.clock_shift(8):
                await mem.ram_slot_set(_args(timeout=10))
            with self.clock_shift(15):
                assert await mem.ram_slot_get(_key()) is not None
            with self.clock_shift(19):
                assert await mem.ram_slot_get(_key()) is None
        self.run(body)


    def test_overwrite_expired_01(self):
        """Setting over an expired (not yet dropped) slot replaces it"""
        async def body(mem: PgSGAMemory):
            await mem.ram_slot_set(_args(value={"v": "old"}, timeout=10))
            with self.clock_shift(11):
                assert await mem.ram_slot_get(_key()) is None
                await mem.ram_slot_set(_args(value={"v": "new"}, timeout=10))
                got = await mem.ram_slot_get(_key())
            assert got is not None and got.value == {"v": "new"}
            assert await self.count(mem, "tbl_slot") == 1
        self.run(body)


    def test_concurrent_set_01(self):
        """Concurrent setters of one key: all succeed, one row remains holding one of the written values"""
        async def body(mem: PgSGAMemory):
            values = [{"w": i} for i in range(8)]
            results = await asyncio.gather(*(mem.ram_slot_set(_args(value=v)) for v in values))
            assert all(r is not None for r in results)
            rows = await self.fetch(mem, 'SELECT "value" FROM tbl_slot')
            assert len(rows) == 1 and rows[0]["value"] in values
        self.run(body)

    #endregion

    #region expiry

    def test_expiry_boundary_01(self):
        """A slot is readable up to and including its end_utc, absent right after"""
        async def body(mem: PgSGAMemory):
            await mem.ram_slot_set(_args(timeout=10))
            with self.clock_shift(9.9):
                assert await mem.ram_slot_get(_key()) is not None
            with self.clock_shift(10.1):
                assert await mem.ram_slot_get(_key()) is None
            assert await self.count(mem, "tbl_slot") == 1  # get does not delete
        self.run(body)


    def test_drop_expired_01(self):
        """The drop cycle removes only expired slots, never slots without timeout"""
        async def body(mem: PgSGAMemory):
            await mem.ram_slot_set(_args(key="short", timeout=10))
            await mem.ram_slot_set(_args(key="long", timeout=100))
            await mem.ram_slot_set(_args(key="forever", timeout=None))
            with self.clock_shift(11):
                await mem.drop_expired_slots()
            rows = await self.fetch(mem, 'SELECT "key" FROM tbl_slot ORDER BY "key"')
            assert [r["key"] for r in rows] == ["forever", "long"]
            with self.clock_shift(101):
                await mem.drop_expired_slots()
            rows = await self.fetch(mem, 'SELECT "key" FROM tbl_slot')
            assert [r["key"] for r in rows] == ["forever"]
        self.run(body)


    def test_drop_expired_noop_01(self):
        """The drop cycle on an empty / all-live table is harmless"""
        async def body(mem: PgSGAMemory):
            await mem.drop_expired_slots()
            await mem.ram_slot_set(_args(timeout=60))
            await mem.drop_expired_slots()
            assert await self.count(mem, "tbl_slot") == 1
        self.run(body)

    #endregion

    #region delete

    def test_delete_01(self):
        """Delete returns True once, then False; the slot is gone"""
        async def body(mem: PgSGAMemory):
            await mem.ram_slot_set(_args())
            assert await mem.ram_slot_delete(_key()) is True
            assert await mem.ram_slot_get(_key()) is None
            assert await mem.ram_slot_delete(_key()) is False
            assert await self.count(mem, "tbl_slot") == 0
        self.run(body)


    def test_delete_missing_01(self):
        """Delete of an absent key returns False and does not touch other slots"""
        async def body(mem: PgSGAMemory):
            await mem.ram_slot_set(_args(key="a"))
            assert await mem.ram_slot_delete(_key(key="b")) is False
            assert await mem.ram_slot_delete(_key(key="a", ns="ns2")) is False
            assert await self.count(mem, "tbl_slot") == 1
        self.run(body)


    def test_delete_expired_01(self):
        """An expired (not yet dropped) slot can still be deleted explicitly"""
        async def body(mem: PgSGAMemory):
            await mem.ram_slot_set(_args(timeout=10))
            with self.clock_shift(11):
                assert await mem.ram_slot_delete(_key()) is True
            assert await self.count(mem, "tbl_slot") == 0
        self.run(body)


    def test_set_after_delete_01(self):
        """A deleted key can be set again"""
        async def body(mem: PgSGAMemory):
            await mem.ram_slot_set(_args(value={"v": 1}))
            await mem.ram_slot_delete(_key())
            await mem.ram_slot_set(_args(value={"v": 2}))
            got = await mem.ram_slot_get(_key())
            assert got is not None and got.value == {"v": 2}
        self.run(body)

    #endregion

    #region gdid (version check)

    def test_gdid_returned_01(self):
        """Set returns the new gdid and get returns the same stored gdid"""
        async def body(mem: PgSGAMemory):
            s = await mem.ram_slot_set(_args())
            assert s is not None and s.gdid > 0
            g = await mem.ram_slot_get(_key())
            assert g is not None and g.gdid == s.gdid
            assert await self.fetchval(mem, 'SELECT "gdid" FROM tbl_slot') == s.gdid
        self.run(body)


    def test_gdid_changes_on_every_set_01(self):
        """Every set (even of the same value) writes a new gdid"""
        async def body(mem: PgSGAMemory):
            gdids = [(await mem.ram_slot_set(_args())).gdid for _ in range(3)]
            assert len(set(gdids)) == 3
            assert (await mem.ram_slot_get(_key())).gdid == gdids[-1]
        self.run(body)


    def test_get_by_gdid_01(self):
        """Get with the current gdid finds the slot; with a stale gdid returns None"""
        async def body(mem: PgSGAMemory):
            old = await mem.ram_slot_set(_args(value={"v": "old"}))
            got = await mem.ram_slot_get(_key(gdid=old.gdid))
            assert got is not None and got.value == {"v": "old"}
            new = await mem.ram_slot_set(_args(value={"v": "new"}))
            assert await mem.ram_slot_get(_key(gdid=old.gdid)) is None
            got = await mem.ram_slot_get(_key(gdid=new.gdid))
            assert got is not None and got.value == {"v": "new"}
        self.run(body)


    def test_get_by_gdid_expired_01(self):
        """Get with the matching gdid still treats an expired slot as absent"""
        async def body(mem: PgSGAMemory):
            s = await mem.ram_slot_set(_args(timeout=10))
            with self.clock_shift(11):
                assert await mem.ram_slot_get(_key(gdid=s.gdid)) is None
        self.run(body)


    def test_gdid_zero_is_any_01(self):
        """gdid = 0 behaves exactly like None (any version) for get and delete"""
        async def body(mem: PgSGAMemory):
            await mem.ram_slot_set(_args(value={"v": 1}))
            await mem.ram_slot_set(_args(value={"v": 2}))
            got = await mem.ram_slot_get(_key(gdid=0))
            assert got is not None and got.value == {"v": 2}
            assert await mem.ram_slot_delete(_key(gdid=0)) is True
            assert await self.count(mem, "tbl_slot") == 0
        self.run(body)


    def test_delete_by_stale_gdid_01(self):
        """Delete with a stale gdid keeps the newer slot (False); with the current gdid deletes it (True)"""
        async def body(mem: PgSGAMemory):
            old = await mem.ram_slot_set(_args(value={"v": "old"}))
            new = await mem.ram_slot_set(_args(value={"v": "new"}))
            assert await mem.ram_slot_delete(_key(gdid=old.gdid)) is False
            got = await mem.ram_slot_get(_key())
            assert got is not None and got.value == {"v": "new"}
            assert await mem.ram_slot_delete(_key(gdid=new.gdid)) is True
            assert await self.count(mem, "tbl_slot") == 0
        self.run(body)


    def test_delete_by_gdid_expired_01(self):
        """Delete by the matching gdid removes an expired (not yet dropped) slot"""
        async def body(mem: PgSGAMemory):
            s = await mem.ram_slot_set(_args(timeout=10))
            with self.clock_shift(11):
                assert await mem.ram_slot_delete(_key(gdid=s.gdid)) is True
            assert await self.count(mem, "tbl_slot") == 0
        self.run(body)


    def test_gdid_of_other_key_01(self):
        """A gdid of another key / namespace never matches"""
        async def body(mem: PgSGAMemory):
            a = await mem.ram_slot_set(_args(key="a"))
            await mem.ram_slot_set(_args(key="b"))
            await mem.ram_slot_set(_args(key="a", ns="ns2"))
            assert await mem.ram_slot_get(_key(key="b", gdid=a.gdid)) is None
            assert await mem.ram_slot_get(_key(key="a", ns="ns2", gdid=a.gdid)) is None
            assert await mem.ram_slot_delete(_key(key="b", gdid=a.gdid)) is False
            assert await mem.ram_slot_delete(_key(key="a", ns="ns2", gdid=a.gdid)) is False
            assert await self.count(mem, "tbl_slot") == 3
        self.run(body)


    def test_gdid_validation_01(self):
        """gdid must be None or an int >= 0"""
        assert RamSlotGetArgs(ns="n", key="k").gdid is None
        assert RamSlotGetArgs(ns="n", key="k", gdid=0).gdid == 0
        assert RamSlotGetArgs(ns="n", key="k", gdid=123).gdid == 123
        with pytest.raises(Exception):
            RamSlotGetArgs(ns="n", key="k", gdid=-1)
        with pytest.raises(Exception):
            RamSlotGetArgs(ns="n", key="k", gdid="1")  # type: ignore[arg-type]
        with pytest.raises(Exception):
            RamSlotGetArgs(ns="n", key="k", gdid=True)

    #endregion

    #region list

    def test_list_01(self):
        """List filters by allowed fields, orders and reports value size instead of the value"""
        async def body(mem: PgSGAMemory):
            for k in ("c", "a", "b"):
                await mem.ram_slot_set(_args(key=k, value={"k": k}))
            await mem.ram_slot_set(_args(key="z", ns="other"))
            got = await mem.ram_slot_list(Filter(where='ns == "ns1"', order="key asc"))
            assert [s.key for s in got] == ["a", "b", "c"]
            assert all(s.value_size > 0 for s in got)
            assert not hasattr(got[0], "value")
        self.run(body)


    def test_list_default_order_01(self):
        """Without order the list is ordered by gdid (insertion order)"""
        async def body(mem: PgSGAMemory):
            for k in ("c", "a", "b"):
                await mem.ram_slot_set(_args(key=k))
            got = await mem.ram_slot_list(Filter())
            assert [s.key for s in got] == ["c", "a", "b"]
            assert [s.gdid for s in got] == sorted(s.gdid for s in got)
        self.run(body)


    def test_list_paging_01(self):
        """Paging returns disjoint pages covering all rows"""
        async def body(mem: PgSGAMemory):
            for i in range(7):
                await mem.ram_slot_set(_args(key=f"k{i}"))
            pages = []
            for off in range(0, 9, 3):
                pages.append([s.key for s in await mem.ram_slot_list(Filter(order="key asc", paging_offset=off, paging_limit=3))])
            assert pages == [["k0", "k1", "k2"], ["k3", "k4", "k5"], ["k6"]]
        self.run(body)


    def test_list_filter_cmp_01(self):
        """List filters by component"""
        async def body(mem: PgSGAMemory):
            await mem.ram_slot_set(_args(key="a", component="x"))
            await mem.ram_slot_set(_args(key="b", component="y"))
            got = await mem.ram_slot_list(Filter(where='set_cmp == "y"'))
            assert [s.key for s in got] == ["b"]
        self.run(body)


    def test_list_includes_expired_01(self):
        """List shows expired-but-not-dropped slots (it is a diagnostic view, no expiry filter)"""
        async def body(mem: PgSGAMemory):
            await mem.ram_slot_set(_args(timeout=10))
            with self.clock_shift(11):
                got = await mem.ram_slot_list(Filter())
            assert [s.key for s in got] == ["k1"]
        self.run(body)


    def test_list_bad_field_01(self):
        """Filtering / ordering by a field outside the allowed list is rejected with 422"""
        async def body(mem: PgSGAMemory):
            await mem.ram_slot_set(_args())
            with pytest.raises(AzosError) as e:
                await mem.ram_slot_list(Filter(where='value == "x"'))
            assert e.value.status_code == 422
            with pytest.raises(AzosError) as e:
                await mem.ram_slot_list(Filter(order="description asc"))
            assert e.value.status_code == 422
        self.run(body)

    #endregion

    #region limits / validation

    def test_value_too_big_01(self):
        """A value over the 1 MB DB check is rejected with AzosError 400 (like task args) and nothing is stored / replaced"""
        async def body(mem: PgSGAMemory):
            await mem.ram_slot_set(_args(value={"v": "small"}))
            with pytest.raises(AzosError) as e:
                await mem.ram_slot_set(_args(value={"big": secrets.token_hex(600_000)}))
            assert e.value.src == 400
            assert "Bad slot data" in str(e.value) and "CheckViolationError" in str(e.value)
            assert isinstance(e.value.__cause__, asyncpg.exceptions.CheckViolationError)
            got = await mem.ram_slot_get(_key())
            assert got is not None and got.value == {"v": "small"}

            # a brand new key over the limit is not inserted either
            with pytest.raises(AzosError) as e:
                await mem.ram_slot_set(_args(key="k2", value={"big": secrets.token_hex(600_000)}))
            assert e.value.src == 400
            assert await self.count(mem, "tbl_slot") == 1
        self.run(body)


    def test_value_near_limit_01(self):
        """A value just under 1 MB is accepted and read back intact"""
        async def body(mem: PgSGAMemory):
            big = {"big": secrets.token_hex(500_000)}  # ~1,000,012 bytes of JSON text
            await mem.ram_slot_set(_args(value=big))
            got = await mem.ram_slot_get(_key())
            assert got is not None and got.value == big
        self.run(body)


    def test_client_validation_01(self):
        """Args validation happens before any DB call"""
        with pytest.raises(Exception):
            _args(key="")
        with pytest.raises(Exception):
            _args(ns="")
        with pytest.raises(Exception):
            _args(key="k" * 257)
        with pytest.raises(Exception):
            _args(value={f"k{i}": i for i in range(1024)})  # too many items
        with pytest.raises(Exception):
            RamSlotSetArgs(ns="ns1", key="k1", value=[1, 2], component="c", description="d")  # type: ignore[arg-type]
        with pytest.raises(Exception):
            _args(timeout=0.01)
        with pytest.raises(Exception):
            _args(description="")
        with pytest.raises(Exception):
            RamSlotGetArgs(ns="ns1", key="")
        _args(value={f"k{i}": i for i in range(1023)})  # max items ok

    #endregion
