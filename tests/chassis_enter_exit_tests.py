"""
Tests for error handling in AppChassis context managers: `with chassis` and `async with chassis`.

Copyright (C) 2026 Azist, MIT License
"""

import asyncio
import logging

import pytest

from azos.chassis import AppChassis, AppComponent


class SyncComp(AppComponent):
    """Records its calls into `journal`, raises the given errors"""
    def __init__(self, chassis, journal, name, enter_error=None, exit_error=None):
        super().__init__(chassis)
        self.journal, self.name, self.enter_error, self.exit_error = journal, name, enter_error, exit_error
        self.exit_args = None

    def _enter(self):
        self.journal.append(f"+{self.name}")
        if self.enter_error: raise self.enter_error
        return self

    def _exit(self, *args):
        self.journal.append(f"-{self.name}")
        self.exit_args = args
        if self.exit_error: raise self.exit_error

    def __enter__(self): return self._enter()
    def __exit__(self, *args): self._exit(*args)


class AsyncComp(SyncComp):
    async def __aenter__(self):
        await asyncio.sleep(0)
        return self._enter()

    async def __aexit__(self, *args):
        await asyncio.sleep(0)
        self._exit(*args)

    # the async mode must prefer the async methods
    def __enter__(self): raise AssertionError("must not be called")
    def __exit__(self, *args): raise AssertionError("must not be called")


@pytest.fixture
def app():
    chassis = AppChassis("enter-exit-test", __file__)
    try:
        yield chassis
    finally:
        chassis.dispose()


@pytest.fixture
def logs():
    """Captures records of the chassis logger regardless of the active log setup"""
    records: list[logging.LogRecord] = []

    class Capture(logging.Handler):
        def emit(self, record): records.append(record)

    logger, handler = logging.getLogger("AppChassis"), Capture()
    logger.addHandler(handler)
    try:
        yield records
    finally:
        logger.removeHandler(handler)


@pytest.fixture(params=["sync", "async-sync-comp", "async-async-comp"])
def mode(request):
    """All three ways of entering a component: (component class, function running `body` inside of the chassis context)"""
    def run_sync(chassis, body=lambda: None):
        with chassis: body()

    def run_async(chassis, body=lambda: None):
        async def main():
            async with chassis: body()
        asyncio.run(main())

    return {"sync": (SyncComp, run_sync),
            "async-sync-comp": (SyncComp, run_async),
            "async-async-comp": (AsyncComp, run_async)}[request.param]


def summaries(logs) -> list[str]:
    return [r.getMessage() for r in logs if r.levelno == logging.CRITICAL]


def test_success(app, logs, mode):
    """No errors: enter in order, exit in reverse order, nothing is logged"""
    cls, run = mode
    j = []
    for n in "abc": cls(app, j, n)
    run(app, lambda: j.append("body"))
    assert j == ["+a", "+b", "+c", "body", "-c", "-b", "-a"]
    assert not logs


def test_enter_error_aborts_and_unwinds(app, logs, mode):
    """The start is aborted, only the entered components are exited, the original error is raised as-is"""
    cls, run = mode
    j, err = [], ValueError("no luck")
    a = cls(app, j, "a"); cls(app, j, "b"); cls(app, j, "c", enter_error=err); cls(app, j, "d")
    with pytest.raises(ValueError) as ei:
        run(app, lambda: j.append("body"))
    assert ei.value is err
    assert j == ["+a", "+b", "+c", "-b", "-a"]
    assert a.exit_args[:2] == (ValueError, err)

    assert len(summaries(logs)) == 1
    assert "Chassis ENTER failed" in summaries(logs)[0] and "ValueError: no luck" in summaries(logs)[0]
    assert [r.exc_info[1] for r in logs if r.exc_info] == [err]


def test_enter_error_with_unwind_error(app, logs, mode):
    """An error during the unwinding neither stops it nor replaces the original error, but is logged"""
    cls, run = mode
    j, err = [], ValueError("no luck")
    cls(app, j, "a"); cls(app, j, "b", exit_error=KeyError("bad exit")); cls(app, j, "c", enter_error=err)
    with pytest.raises(ValueError) as ei:
        run(app)
    assert ei.value is err
    assert j == ["+a", "+b", "+c", "-b", "-a"]
    assert len(summaries(logs)) == 1
    assert "no luck" in summaries(logs)[0] and "1 error(s) exiting" in summaries(logs)[0] and "bad exit" in summaries(logs)[0]


def test_exit_errors_do_not_abort(app, logs, mode):
    """All components are exited, then all errors are raised as one group in the order of occurrence"""
    cls, run = mode
    j, e1, e2 = [], ValueError("one"), KeyError("two")
    cls(app, j, "a"); cls(app, j, "b", exit_error=e2); cls(app, j, "c", exit_error=e1); cls(app, j, "d")
    with pytest.raises(ExceptionGroup) as ei:
        run(app)
    assert j[-4:] == ["-d", "-c", "-b", "-a"]
    assert ei.value.exceptions == (e1, e2)

    assert len(summaries(logs)) == 1
    assert "Chassis EXIT failed with 2 error(s)" in summaries(logs)[0]
    assert "ValueError: one" in summaries(logs)[0] and "KeyError: 'two'" in summaries(logs)[0]
    assert [r.exc_info[1] for r in logs if r.exc_info] == [e1, e2]


def test_exit_single_error_is_group(app, logs, mode):
    """A single error is raised as a group too, so callers handle one shape"""
    cls, run = mode
    err = ValueError("one")
    cls(app, [], "a", exit_error=err)
    with pytest.raises(ExceptionGroup) as ei:
        run(app)
    assert ei.value.exceptions == (err,)


@pytest.mark.parametrize("body_error", [RuntimeError("body"), KeyboardInterrupt()])
def test_exit_errors_do_not_replace_body_error(app, logs, mode, body_error):
    """The error of the `with` block wins: exit errors are logged and noted on it"""
    cls, run = mode
    j = []
    def body(): raise body_error
    cls(app, j, "a"); cls(app, j, "b", exit_error=ValueError("bad exit"))
    with pytest.raises(type(body_error)) as ei:
        run(app, body)
    assert ei.value is body_error or isinstance(body_error, KeyboardInterrupt)
    assert j[-2:] == ["-b", "-a"]
    assert "Chassis EXIT failed with 1 error(s)" in summaries(logs)[0]
    if isinstance(body_error, RuntimeError):
        assert "bad exit" in body_error.__notes__[0]


def test_exit_reraise_of_body_error_is_not_exit_error(app, logs, mode):
    """A component which re-raises the error it was given has not failed itself"""
    cls, run = mode
    j, err = [], RuntimeError("body")
    def body(): raise err
    cls(app, j, "a"); cls(app, j, "b", exit_error=err)
    with pytest.raises(RuntimeError) as ei:
        run(app, body)
    assert ei.value is err
    assert j[-2:] == ["-b", "-a"]
    assert not logs


def test_cancel_during_enter_unwinds(app, logs):
    """Canceling a hanging start stops the already entered components"""
    j = []
    class Hanging(AsyncComp):
        async def __aenter__(self): await asyncio.sleep(60)

    AsyncComp(app, j, "a"); Hanging(app, j, "h")

    async def main():
        async with asyncio.timeout(0.05):
            async with app: j.append("body")

    with pytest.raises(TimeoutError):
        asyncio.run(main())
    assert j == ["+a", "-a"]
    assert "CancelledError" in summaries(logs)[0]


def test_cancel_during_exit_stops_the_rest(app, logs):
    """Canceling a hanging stop still stops the rest, and the cancellation is not hidden inside of a group"""
    j = []
    class Hanging(AsyncComp):
        async def __aexit__(self, *args): await asyncio.sleep(60)

    AsyncComp(app, j, "a"); Hanging(app, j, "h"); AsyncComp(app, j, "c", exit_error=ValueError("bad exit"))

    async def main():
        async with asyncio.timeout(0.05):
            async with app: pass

    with pytest.raises(TimeoutError):
        asyncio.run(main())
    assert j[-2:] == ["-c", "-a"]
    assert "Chassis EXIT failed with 2 error(s)" in summaries(logs)[0]


def test_sync_enter_skips_async_only_components(app, logs):
    """`with chassis` leaves components without sync context managers alone"""
    class AsyncOnly(AppComponent):
        async def __aenter__(self): raise AssertionError("must not be called")
        async def __aexit__(self, *args): raise AssertionError("must not be called")

    j = []
    AsyncOnly(app); SyncComp(app, j, "a")
    with app: pass
    assert j == ["+a", "-a"]
