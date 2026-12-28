"""
Tests for the AsyncDaemon loop: it must survive errors, and must never be dead while reporting that it is running.

Copyright (C) 2026 Azist, MIT License
"""

import asyncio
import logging

import pytest

import azos.daemons as daemons
from azos.chassis import AppChassis
from azos.daemons import AsyncDaemon, DaemonStatus


class Worker(AsyncDaemon):
    """Runs `work(self)` on every tick, `interval` is a number or an exception to raise"""
    def __init__(self, chassis, work=None, interval=0.001):
        super().__init__(chassis)
        self.work, self.interval, self.runs = work, interval, 0

    @property
    def interval_s(self):
        if isinstance(self.interval, Exception): raise self.interval
        return self.interval

    async def do_work(self, stop_event):
        self.runs += 1
        if self.work: await self.work(self)

    async def until_runs(self, count):
        async with asyncio.timeout(5):
            while self.runs < count: await asyncio.sleep(0.001)


@pytest.fixture
def app():
    chassis = AppChassis("daemon-test", __file__)
    try:
        yield chassis
    finally:
        chassis.dispose()


@pytest.fixture
def criticals():
    """Captures CRITICAL records of the `Worker` daemons"""
    records: list[logging.LogRecord] = []

    class Capture(logging.Handler):
        def emit(self, record):
            if record.levelno == logging.CRITICAL and record.name.startswith("worker("): records.append(record)

    handler = Capture()
    was = logging.Logger.callHandlers
    def call_handlers(self, record):  # the log setup replaces root handlers on chassis load
        handler.handle(record)
        was(self, record)
    logging.Logger.callHandlers = call_handlers
    try:
        yield records
    finally:
        logging.Logger.callHandlers = was


async def await_canceled(_):
    task = asyncio.create_task(asyncio.sleep(60))
    task.cancel()
    await task


async def raise_error(_): raise ValueError("bad work")


def test_healthy(app, criticals):
    """Works periodically, stops on exit without errors"""
    d = Worker(app)
    async def main():
        async with d:
            await d.until_runs(3)
            assert d.daemon_status == DaemonStatus.RUNNING
        assert d.daemon_status == DaemonStatus.STOPPED
    asyncio.run(main())
    assert d.daemon_failure is None and not criticals


@pytest.mark.parametrize("work, error", [(raise_error, ValueError), (await_canceled, asyncio.CancelledError)])
def test_do_work_error_keeps_loop(app, criticals, work, error):
    """Any error of the work, including a cancellation of something it awaits, is captured and the loop goes on"""
    d = Worker(app, work)
    async def main():
        async with d:
            await d.until_runs(3)
            assert d.daemon_status == DaemonStatus.RUNNING
            assert isinstance(d.daemon_failure, error)
    asyncio.run(main())  # the exit does not raise
    assert len(criticals) >= 2
    assert "do_work() leaked" in criticals[0].getMessage() and isinstance(criticals[0].exc_info[1], error)


@pytest.mark.parametrize("interval", [ValueError("bad config"), TimeoutError("also bad"), None])
def test_interval_error_keeps_loop(app, criticals, monkeypatch, interval):
    """A failing or invalid `interval_s` is captured, the default interval is used instead"""
    monkeypatch.setattr(daemons, "DAEMON_INTERVAL_SEC_DFLT", 0.001)
    d = Worker(app, interval=interval)
    async def main():
        async with d:
            await d.until_runs(3)
            assert d.daemon_status == DaemonStatus.RUNNING
            assert isinstance(d.daemon_failure, type(interval) if interval else TypeError)
    asyncio.run(main())
    assert "interval_s leaked" in criticals[0].getMessage()


@pytest.mark.parametrize("while_working", [True, False])
def test_canceled_daemon_task_is_visible(app, criticals, while_working):
    """Canceling the daemon task from outside ends the loop, the status tells the truth, and it can be started again"""
    async def hang(_): await asyncio.sleep(60)
    d = Worker(app, hang if while_working else None, interval=60)
    async def main():
        async with d:
            await d.until_runs(1)
            await asyncio.sleep(0.01)
            d._loop_task.cancel()
            await asyncio.wait([d._loop_task])
            assert d.daemon_status == DaemonStatus.STOPPED and not d.is_daemon_active
            assert isinstance(d.daemon_failure, asyncio.CancelledError)
            assert "ended without a stop request" in criticals[0].getMessage()

            d.work = None
            await d.__aenter__()
            await d.until_runs(2)
            assert d.is_daemon_active and d.daemon_failure is None
    asyncio.run(main())
    assert len(criticals) == 1


def test_canceled_exit_ends_hanging_work(app, criticals):
    """Canceling the exit cancels the work and is not mistaken for an error of the work"""
    async def hang(_): await asyncio.sleep(60)
    d = Worker(app, hang)
    async def main():
        await d.__aenter__()
        await d.until_runs(1)
        async with asyncio.timeout(0.02):
            await d.__aexit__(None, None, None)
    with pytest.raises(TimeoutError):
        asyncio.run(main())
    assert d.runs == 1 and d.daemon_status == DaemonStatus.STOPPED
    assert not criticals
