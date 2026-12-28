"""
Provides `TaskDaemon` - a base class of daemons which execute slices of distributed tasks queued in `SGAMemory`.

Derive a class per kind of work, name it with `COMPONENT_NAME` and implement `execute_slice()`:

```python
class ChristmasEmailerTask(TaskDaemon):
    COMPONENT_NAME = "christmas-emailer"

    @override
    async def execute_slice(self, ctx: SliceContext) -> dict | None:
        for address in ctx.slice.args["addresses"]:
            if ctx.stop_event.is_set(): raise RuntimeError("stopping")  # NOT return: see `execute_slice()`
            await self.send(address)
        return {"sent": len(ctx.slice.args["addresses"])}
```

The daemon runs slices of tasks created with `TaskCreateArgs(app=<this chassis app>, component=ChristmasEmailerTask.COMPONENT_NAME)`.
See memory.tasks.prd.md for the task/slice state machine.

Copyright (C) 2020 - 2027 Azist, MIT License
"""

from abc import abstractmethod
import asyncio
from asyncio import Event
from dataclasses import dataclass
from random import uniform
from time import monotonic
from typing import ClassVar, override

from azos.ambient import Ambient
from azos.apm.log import LogStrand
from azos.chassis import AppChassis, AppComponent
from azos.daemons import AsyncDaemon, IAsyncDaemonControl
from azos.descriptor import Descriptor
from azos.exceptions import AzosError, dump_error_into_dict
from azos.sec.user import Session
import azos.sky.constraints as sz
from azos.sky.sgamemory import SGAMemory, TaskAcquiredSlice, TaskDetailedInfo, TaskSliceDetailedInfo


# Consecutive failures to acquire a slice which are logged as WARNING before the error is escalated: CRITICAL + `daemon_failure`
ACQUIRE_MAX_FAILURES = 5

# Default of `TaskDaemon.sprint_slices`
SPRINT_SLICES_DFLT = 25


class TaskBadRequestError(AzosError):
    """
    Raise it from `TaskDaemon.execute_slice()` when the task can never succeed whatever the number of retries, e.g. its args
    are invalid in principle: the WHOLE task is terminated as BAD REQUEST (400)
    """
    def __init__(self, message: str, topic: str = "task", frm: str = "", src: int = 400, status_code: int = 400):
        super().__init__(message=message, topic=topic, frm=frm, src=src, status_code=status_code)


@dataclass(frozen=True, slots=True)
class SliceContext:
    """
    Everything about one slice execution. Slices may run in parallel (see `TaskDaemon.parallelism`), so keep the state of an
    execution in local variables or here, never in the daemon fields
    """

    task: TaskDetailedInfo
    """The task which the slice belongs to, with its `args`"""

    slice: TaskSliceDetailedInfo
    """The slice to execute, with its `args`. `run_count` is the number of this attempt: 1 = first run"""

    stop_event: Event
    """Set when the daemon is stopping: end the execution as soon as possible by raising an error"""

    log: LogStrand
    """Logger of this execution: every message is correlated by the task `ctag` and has the task and slice ids"""

    session: Session
    """Security session of this execution, the same object as `Ambient.get_session()` which permission checks rely on"""


class TaskDaemon(AsyncDaemon):
    """
    Base of daemons which acquire slices of tasks addressed to [chassis.app, `COMPONENT_NAME`], execute them and release them
    with the outcome. Create it AFTER the `SGAMemory` it depends on (resolved from `chassis.deps`): components stop in reverse
    order of creation, so the memory is still active while this daemon waits for its running slices to end.

    Config: `parallelism` (default 1), `sprint_slices` (default 25) - see the properties
    """

    COMPONENT_NAME: ClassVar[str] = ""
    """
    Component name which tasks are addressed to (`TaskCreateArgs.component`). Must be set by the derived class. It is a
    contract stored with every queued task, so it is a constant: should it change, tasks queued under the old name never run
    """

    def __init__(self, chassis: AppChassis, director: AppComponent | None, config: Descriptor) -> None:
        name = self.COMPONENT_NAME
        if not isinstance(name, str) or not name or name != name.strip() or len(name) > sz.APP_COMPONENT_MAX_LEN:
            raise AzosError(
                message=f"`{self.__class__.__name__}.COMPONENT_NAME` must be set to a string of 1..{sz.APP_COMPONENT_MAX_LEN} chars "
                        f"without surrounding spaces, got: {name!r}",
                topic="tasks",
                frm=f"{self.__class__.__name__}.__init__()")

        super().__init__(chassis, director)
        self._memory: SGAMemory | None = None
        self._parallelism = max(1, config.as_int("parallelism") or 1)
        self._sprint_slices = max(1, config.as_int("sprint_slices") or SPRINT_SLICES_DFLT)
        self._acquire_failures = 0
        self._acquire_escalated = False  # an acquire error is held in `daemon_failure`

    @property
    def memory(self) -> SGAMemory:
        """The SGA memory which tasks come from, e.g. to use slots and mutexes. Available while the daemon runs"""
        if self._memory is None:
            raise AzosError(message=f"{self.__class__.__name__} is not running: memory is not available", topic="tasks", frm="memory")
        return self._memory

    @property
    def parallelism(self) -> int:
        """
        How many slices this daemon executes at the same time (at least 1). All run on the same event loop:
        more than one helps only when slices mostly wait (HTTP, DB, email), CPU bound work scales by running more processes.
        Comes from config; override to fix the value for a class
        """
        return self._parallelism

    @property
    def sprint_slices(self) -> int:
        """
        How many slices are executed in one sprint = one `do_work` call (at least 1). Then the daemon rests for `interval_s` even if
        there is more work, so that an endless queue does not keep the process busy without a break.
        Comes from config; override to fix the value for a class
        """
        return self._sprint_slices

    @abstractmethod
    async def execute_slice(self, ctx: SliceContext) -> dict | None:
        """
        Executes one slice. The outcome is:
          - return: success; the optional dict is stored as the slice result. It must be JSON serializable and within the size
            limit, otherwise the slice fails permanently. Clean raw text (e.g. read from files) with `sanitize_storable_text`;
          - any exception: failure; the slice is retried later while the task `retry_limit` allows, then fails permanently;
          - `TaskBadRequestError`: terminates the whole task, nothing is retried.

        A slice may be executed more than once (e.g. the process dies in the middle), so make its side effects repeatable.

        On `ctx.stop_event` end soon by RAISING: a return would record unfinished work as success. The daemon waits for this
        method to end when it stops. The attempt counts as a failed one.

        The execution is interrupted after `ctx.task.slice_timeout_sec`, but only at an `await`. Blocking or CPU bound code freezes
        the whole process and can not be interrupted: run it using `asyncio.to_thread()`, and never touch the DB or `self.memory`
        from inside of that thread as they belong to the event loop.
        """

    @override
    async def __aenter__(self) -> IAsyncDaemonControl:
        memory = self.chassis.deps.get(SGAMemory)
        if not memory.is_daemon_active:
            raise AzosError(
                message=f"SGAMemory is not running: it must be created before {self.__class__.__name__}",
                topic="tasks",
                frm=f"{self.__class__.__name__}.__aenter__()")
        self._memory = memory
        return await super().__aenter__()

    @override
    async def __aexit__(self, exc_type, exc_value, traceback) -> None:
        await super().__aexit__(exc_type, exc_value, traceback)
        self._memory = None

    @property
    @override
    def interval_s(self) -> float:
        """Rest between sprints, also when there was no work; random so that processes do not poll in lockstep"""
        return uniform(2.5, 7.5)

    @override
    async def do_work(self, stop_event: Event) -> None:
        """
        One sprint: executes available slices, up to `parallelism` at a time, until there are no more or `sprint_slices` were
        started, then returns: the base daemon loop calls it again after `interval_s`. While some slices run and there is room
        for more, it keeps looking for new work. It always waits for the slices it has started, also on stop
        """
        limit = max(1, self.parallelism)
        budget = max(1, self.sprint_slices)
        running: set[asyncio.Task] = set()

        async with asyncio.TaskGroup() as group:  # on exit waits for all running slices
            while budget > 0 and not stop_event.is_set():  # also ends by `break` when there is no work
                has_room = len(running) < limit
                acquired = await self._acquire() if has_room else None
                if acquired is not None:
                    budget -= 1
                    running.add(group.create_task(self._run_slice(acquired, stop_event)))
                    continue

                if not running: break  # nothing to do

                # Wait until any slice ends. The timeout only wakes us up to look for new work when there is room for more:
                # it does not interrupt the slices
                _, running = await asyncio.wait(running, timeout=self.interval_s if has_room else None,
                                                return_when=asyncio.FIRST_COMPLETED)

    async def _acquire(self) -> TaskAcquiredSlice | None:
        """Acquires a slice; None if there is none or on error, which is logged and escalated if it persists"""
        try:
            acquired = await self.memory.task_slice_acquire(self.chassis.app, self.COMPONENT_NAME)
        except Exception as err:
            self._acquire_failures += 1
            if self._acquire_failures % ACQUIRE_MAX_FAILURES == 0:
                self._daemon_failure = err
                self._acquire_escalated = True
                self._log.critical(f"Can not acquire slices of `{self.COMPONENT_NAME}`: {self._acquire_failures} failures in a row", exc_info=err)
            else:
                self._log.warning(f"Acquire of a `{self.COMPONENT_NAME}` slice failed: {err.__class__.__name__}: {err}")
            return None

        self._acquire_failures = 0
        if self._acquire_escalated:
            self._acquire_escalated = False
            self.clear_daemon_failure()
            self._log.info(f"Acquire of `{self.COMPONENT_NAME}` slices recovered, daemon failure cleared")
        return acquired

    async def _run_slice(self, acquired: TaskAcquiredSlice, stop_event: Event) -> None:
        """Executes and releases one slice logging its outcome. Never raises, except when the daemon work itself is cancelled"""
        task, slc = acquired.task, acquired.slice
        log = LogStrand(self._log.logger.name, rel=task.ctag)
        log.extra = {"g_task": task.gdid, "g_slice": slc.gdid, "run": slc.run_count}
        what = f"Slice {slc.gdid} #{slc.seq} `{slc.title}` run {slc.run_count} of task {task.gdid} `{task.title}`"

        log.info(f"{what} started")
        started = monotonic()
        result, error = await self._execute(acquired, stop_event, log)
        took = f"in {monotonic() - started:.1f} s"

        if isinstance(error, TaskBadRequestError):
            # Terminate the task BEFORE the release, so that the slice can not be acquired again in between
            try:
                if await self.memory.task_set_bad_request(task.to_handle(), _describe(error), dump_error_into_dict(error)):
                    log.error(f"Task {task.gdid} `{task.title}` terminated as bad request")
            except Exception as err:  # the slice gets retried and ends here again
                log.critical(f"Can not terminate task {task.gdid} as bad request", exc_info=err)

        try:
            if error is None:
                status = await self.memory.task_slice_release_success(acquired, "ok", result)
            else:
                status = await self.memory.task_slice_release_failed(acquired, _describe(error), error)
        except Exception as err:
            log.critical(f"{what} {'succeeded' if error is None else 'failed'} {took}, but its release failed: "
                         f"{_describe(err)}", exc_info=err)
            if error is not None: log.error(f"{what} error", exc_info=error)
            return

        if status is None:
            log.warning(f"{what} {'succeeded' if error is None else 'failed'} {took}, but the outcome was dropped: "
                        f"the attempt is no longer current", exc_info=error)
        elif error is None:
            log.info(f"{what} succeeded {took}", extra={"status": status})
        elif status == sz.SLICE_STATUS_RETRYING and not isinstance(error, TaskBadRequestError):
            log.warning(f"{what} failed {took}, will be retried: {_describe(error)}", exc_info=error, extra={"status": status})
        else:
            log.error(f"{what} failed {took} permanently: {_describe(error)}", exc_info=error, extra={"status": status})

    async def _make_session(self, task: TaskDetailedInfo) -> Session:
        """
        Makes the security session which a slice of the task executes under. An error fails the slice, so it is retried as any
        other failure. Called under the NOP session, within the slice timeout
        """
        # TODO: SecurityManager pointcut, it does not exist yet. Only for tasks with an impersonation identity:
        #   if task.principal_id is not None:
        #       user = await <SecurityManager>.authenticate(task.principal_id)
        #       return Session(user=user, origin=...)
        # Until then such tasks run as all others: under the NOP session, its user is invalid
        return Session.nop()

    async def _execute(self, acquired: TaskAcquiredSlice, stop_event: Event, log: LogStrand) -> tuple[dict | None, Exception | None]:
        """Calls `execute_slice()` under its security session and within the slice timeout; returns its result or its error"""
        task = acquired.task
        Ambient.set_session(None)  # do not inherit the session of whoever started the daemon; each slice has its own context
        limit = asyncio.timeout(task.slice_timeout_sec)
        try:
            async with limit:
                session = await self._make_session(task)
                Ambient.set_session(session)
                result = await self.execute_slice(
                    SliceContext(task=task, slice=acquired.slice, stop_event=stop_event, log=log, session=session))
            if result is not None and not isinstance(result, dict):
                raise TypeError(f"{self.__class__.__name__}.execute_slice() must return dict or None, got {type(result).__name__}")
            return result, None
        except asyncio.CancelledError as err:
            current = asyncio.current_task()
            if current is None or current.cancelling(): raise  # the daemon work is being cancelled
            fail = AzosError(message="Slice code was cancelled from inside", topic="tasks", frm="execute_slice()")
            fail.__cause__ = err
            return None, fail
        except Exception as err:
            if not limit.expired(): return None, err
            fail = AzosError(message=f"Slice timeout: exceeded {task.slice_timeout_sec} s", topic="tasks", frm="execute_slice()", src=408)
            fail.__cause__ = err
            return None, fail
        finally:
            Ambient.set_session(None)  # the release which follows is work of the daemon, not of the task principal


def _describe(err: Exception) -> str:
    """`Type: message` of an error; never raises, even when its `__str__` does"""
    return f"{type(err).__name__}: {dump_error_into_dict(err, max_str_size=1000, dump_level=0)['msg']}"
