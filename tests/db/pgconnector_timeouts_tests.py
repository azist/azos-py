"""
Tests of PgConnector pool timeout configuration (`PgPoolTimeouts`)

Copyright (C) 2011 - 2026 Azist, MIT License
"""

import asyncio

import pytest

from azos.db.pgconnector import PgConnector, PgPoolTimeouts  # imports azos.chassis before azos.descriptor
from azos.descriptor import Descriptor


def _t(**cfg) -> PgPoolTimeouts:
    return PgPoolTimeouts.from_config(Descriptor({k.replace("_", "-"): v for k, v in cfg.items()}))


def test_defaults_01():
    """Absent keys yield the defaults; no server settings are sent"""
    t = _t()
    assert t.connect == 10.5
    assert t.command == 30.0
    assert t.acquire == 30.0
    assert t.close == 30.0
    assert t.inactive_lifetime == 45.5
    assert t.statement is None and t.lock is None and t.idle_in_transaction is None and t.idle_session is None
    assert t.server_settings() == {}


def test_null_is_absent_01():
    """null (None) is treated as absent -> default"""
    t = _t(command_timeout=None, acquire_timeout=None)
    assert t.command == 30.0
    assert t.acquire == 30.0


@pytest.mark.parametrize("val", [0, 0.0, -5, "0", "-1"])
def test_no_timeout_01(val):
    """Values <= 0 mean no timeout"""
    t = _t(command_timeout=val, acquire_timeout=val, close_timeout=val, connect_timeout=val)
    assert t.command is None
    assert t.acquire is None
    assert t.close is None
    assert t.connect is None


def test_values_and_strings_01():
    """Numbers and numeric strings are accepted"""
    t = _t(command_timeout=12, acquire_timeout="2.5")
    assert t.command == 12.0
    assert t.acquire == 2.5


def test_limits_01():
    """Values > 0 are clamped to per-key limits"""
    t = _t(command_timeout=0.0001, acquire_timeout=1e9, connect_timeout=1e9, close_timeout=1e9, inactive_lifetime=0.1)
    assert t.command == 0.1
    assert t.acquire == 3600
    assert t.connect == 300
    assert t.close == 600
    assert t.inactive_lifetime == 1


def test_server_settings_01():
    """Server-side keys are sent in ms only when configured; <= 0 is sent as 0 (disabled)"""
    t = _t(statement_timeout=10, lock_timeout=0.25, idle_in_transaction_timeout=0, idle_session_timeout=None)
    assert t.server_settings() == {
        "statement_timeout": "10000",
        "lock_timeout": "250",
        "idle_in_transaction_session_timeout": "0",
    }


class _HangingPool:
    def __init__(self):
        self.terminated = False

    async def close(self):
        await asyncio.sleep(3600)

    def terminate(self):
        self.terminated = True


def _bare_connector() -> PgConnector:
    pgc = object.__new__(PgConnector)
    pgc._pools = {}
    pgc._log = type("L", (), {"warning": lambda self, m: None})()
    return pgc


def test_close_timeout_terminates_01():
    """A pool which does not close within `close-timeout` is terminated"""
    pool = _HangingPool()
    pgc = _bare_connector()
    asyncio.run(pgc._close_pool("p", pool, _t(close_timeout=0.1)))
    assert pool.terminated


def test_get_pool_timeouts_case_insensitive_01():
    """Pool lookup normalizes the name like registration does (stripped, lower-cased)"""
    from azos.db.pgconnector import _PoolEntry
    pgc = _bare_connector()
    t = _t(acquire_timeout=7)
    pgc._pools["sga-memory"] = _PoolEntry(pool=None, timeouts=t)
    assert pgc.get_pool_timeouts("SGA-Memory") is t
    assert pgc.get_pool_timeouts("  sga-memory ") is t


def test_get_pool_timeouts_unknown_01():
    """Unknown pool name raises ValueError"""
    pgc = _bare_connector()
    with pytest.raises(ValueError):
        pgc.get_pool_timeouts("nope")
