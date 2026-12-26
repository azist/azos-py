"""
Tests of the `SGAMemory` system step loop (`do_work`, `_run_step`), no DB needed: step isolation, escalation of temporary
and permanent errors, recovery of `daemon_failure` and stopping between steps

Copyright (C) 2020 - 2026 Azist, MIT License
"""

import asyncio
from configparser import ConfigParser

import asyncpg
import pytest

from azos.chassis import AppChassis
from azos.descriptor import Descriptor
from azos.sky.pgsgamemory import PgSGAMemory


MUTEXES, SLOTS, TID = STEPS = ("drop_expired_mutexes", "drop_expired_slots", "ensure_task_invariants")


def _temp() -> Exception: return TimeoutError("temporary")
def _perm() -> Exception: return asyncpg.exceptions.InsufficientPrivilegeError("permanent")


class _Memory(PgSGAMemory):
    """System steps only record their call and raise the error set in `errors` (if any); no delays between steps"""

    def __init__(self, chassis, **config):
        super().__init__(chassis, None, Descriptor(config, chassis))
        self.calls: list[str] = []
        self.errors: dict[str, Exception] = {}
        self.stop_after: str | None = None
        self.event = asyncio.Event()

    async def _step(self, name: str):
        self.calls.append(name)
        if name == self.stop_after: self.event.set()
        if name in self.errors: raise self.errors[name]

    async def drop_expired_mutexes(self): await self._step(MUTEXES)
    async def drop_expired_slots(self): await self._step(SLOTS)
    async def ensure_task_invariants(self): await self._step(TID)

    @staticmethod
    async def _random_delay(stop_event, min_s=0.0, max_s=0.0) -> bool:
        return stop_event.is_set()

    def cycle(self) -> Exception | None:
        """Runs one cycle handling a leaked error the way the base daemon loop does; returns that error"""
        try:
            asyncio.run(self.do_work(self.event))
            return None
        except Exception as err:
            self._daemon_failure = err
            return err


@pytest.fixture
def chassis():
    result = AppChassis(app_id="sga-steps", ep_path=__file__, config=ConfigParser())
    yield result
    result.dispose()


def test_all_steps_in_order_01(chassis):
    mem = _Memory(chassis)
    assert mem.cycle() is None and tuple(mem.calls) == STEPS


@pytest.mark.parametrize("off", STEPS)
def test_step_disabled_01(chassis, off):
    mem = _Memory(chassis, **{off: False})
    assert mem.cycle() is None and mem.calls == [s for s in STEPS if s != off]


@pytest.mark.parametrize("bad", STEPS)
@pytest.mark.parametrize("make", [_temp, _perm])
def test_failing_step_does_not_stop_others_01(chassis, bad, make):
    """Every step runs in every cycle whatever another one raises, escalated or not"""
    mem = _Memory(chassis)
    mem.errors[bad] = make()
    for _ in range(10): mem.cycle()
    assert mem.calls == list(STEPS) * 10


def test_permanent_error_escalates_at_once_01(chassis):
    """The error leaks as-is (not in a group) in every cycle"""
    mem = _Memory(chassis)
    mem.errors[SLOTS] = err = _perm()
    assert mem.cycle() is err and mem.cycle() is err


def test_temporary_error_escalates_every_max_failures_01(chassis):
    mem = _Memory(chassis, max_step_failures=3)
    mem.errors[SLOTS] = err = _temp()
    assert [mem.cycle() for _ in range(6)] == [None, None, err, None, None, err]


def test_success_resets_failure_count_01(chassis):
    mem = _Memory(chassis, max_step_failures=2)
    for _ in range(3):
        mem.errors[TID] = _temp()
        assert mem.cycle() is None
        mem.errors.clear()
        assert mem.cycle() is None


def test_multiple_errors_grouped_01(chassis):
    mem = _Memory(chassis)
    a, b = mem.errors[MUTEXES], mem.errors[TID] = _perm(), _perm()
    err = mem.cycle()
    assert isinstance(err, ExceptionGroup) and err.exceptions == (a, b)


def test_failure_cleared_when_all_recovered_01(chassis):
    """`daemon_failure` survives until the last failed step recovers, in either order"""
    for first, last in ((MUTEXES, TID), (TID, MUTEXES)):
        mem = _Memory(chassis)
        mem.errors = {MUTEXES: _temp(), TID: _temp()}
        mem._max_step_failures = 1
        assert mem.cycle() is not None
        mem._max_step_failures = 100  # further failures are tolerated: nothing new leaks
        del mem.errors[first]
        assert mem.cycle() is None and mem.daemon_failure is not None
        del mem.errors[last]
        assert mem.cycle() is None and mem.daemon_failure is None


def test_foreign_failure_not_cleared_01(chassis):
    """Successful steps do not clear a failure which no step has caused"""
    mem = _Memory(chassis)
    mem._daemon_failure = other = RuntimeError("other")
    assert mem.cycle() is None and mem.daemon_failure is other


def test_stop_before_cycle_01(chassis):
    mem = _Memory(chassis)
    mem.event.set()
    assert mem.cycle() is None and mem.calls == []


def test_stop_between_steps_01(chassis):
    """A stop request ends the cycle before the next step; an error leaked by then is still raised"""
    mem = _Memory(chassis)
    mem.stop_after = MUTEXES
    mem.errors[MUTEXES] = err = _perm()
    assert mem.cycle() is err and mem.calls == [MUTEXES]


def test_cancellation_not_held_01(chassis):
    """Cancellation is not a step failure: it ends the cycle at once"""
    mem = _Memory(chassis)
    mem.errors[MUTEXES] = asyncio.CancelledError()  # type: ignore[assignment]
    with pytest.raises(asyncio.CancelledError):
        mem.cycle()
    assert mem.calls == [MUTEXES]
