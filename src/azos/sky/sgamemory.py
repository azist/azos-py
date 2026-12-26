"""
System Global Area (SGA) is distributed cluster-global structure that provides shared logical memory for
distributed processes/tasks/fibers running on a cluster of nodes, such as Kubernetes pods, VM instances
or even dedicated physical machines.

SGA is a distributed memory structure that allows for efficient sharing of OS-like control data across
multiple nodes in a cluster, such as:
    - mutexes/semaphores for inter-process coordination
    - completion ports/mail slots
    - tasks with slices for distributed processing
    - fibers for cooperative multitasking

You may think of SGA as an OS kernel memory space which is shared across participating nodes. By using this library
you can easily implement your own job engines and coordinate complex business processes execution without relying on
expensive Platform-as-a-Service (PaaS) solutions which create a vendor lock-in.

This work is based on extensive research and development of distributed systems since 1998 (TDT/Galaxy Hosted), NFX,
 and Azos Sky .Net.

Copyright (C) 2020 - 2026 Azist, MIT License
"""


from abc import abstractmethod
from asyncio import Event
from dataclasses import dataclass
from datetime import date, datetime
from random import uniform
from typing import Awaitable, Callable, override
from uuid import UUID

from azos.db.filters import Filter
from azos.exceptions import Validol
from azos.utils import as_datetime, unzone
from azos.apm.log import LogStrand, LOG_CHANNEL_ANL
from azos.chassis import AppChassis, AppComponent
from azos.daemons import AsyncDaemon
from azos.descriptor import Descriptor
import azos.sky.constraints as sz


@dataclass(frozen=True, slots=True)
class TaskHandle:
    """Identifies a distributed task in SGA, used by task-level calls such as kill/bad request"""

    g_task: int
    """Unique task id assigned at creation"""

    ctag: str
    """UUID assigned at creation which can be used for log correlation"""


@dataclass(frozen=True, slots=True)
class TaskInfo:
    """Provides read-only information about tasks"""

    gdid: int
    """Unique task id assigned at creation"""

    ctag: str
    """UUID assigned at creation which can be used for log correlation"""

    title: str
    """Task title used for admin/UI"""

    app: str
    """Application id to execute"""

    component: str
    """Application component within application to execute"""

    nice: int
    """Task niceness similar to .NIX"""

    start_utc: datetime
    """Start UTC date: task can not start before this date"""

    end_utc: datetime
    """After this UTC date task would not run. If it has not started it will become stale"""

    mode: int
    """Failure modes"""

    retry_limit: int
    """How many times the failing slices will be tried to re-run before aborting the slice"""

    slice_timeout_sec: int
    """Max run time of any one slice execution, in seconds (1..86400), same for all slices of the task"""

    g_antecedent: int | None
    """Optional task which acts as a guard that prevents execution of this one until it is completed"""

    antecedent_success: bool
    """True then only antecedent success (200) allows this task to run, false then ANY antecedent terminal status (200 or any failure 4xx/5xx/6xx) allows this task to run"""

    principal_id: str | None
    """Optional security principal id on behalf of which the task executes"""

    status: int
    """Task execution status"""

    status_msg: str | None
    """Optional status message for admin/debug purposes"""

    status_utc: datetime
    """UTC date when the task status was last changed"""

    target_id: str
    """Target context ID, such as a FILE to process"""

    args_snippet: str
    """Argument snippet for display purposes"""

    def to_handle(self) -> TaskHandle:
        """Converts info to handle object"""
        return TaskHandle(self.gdid, self.ctag)


@dataclass(frozen=True, slots=True)
class TaskDetailedInfo(TaskInfo):
    """Provides read-only task details information (e.g. args) """

    status_host: str
    """Host name of the node that last changed the task status"""

    status_data: dict | None
    """Status data, such as exception for terminal states"""

    args: dict
    """Task Arguments, you can pass result mailbox here if you want to return a result from the task otherwise the task has no result of its own"""

    crt_app: str
    """Application id that created the task"""

    crt_cmp: str
    """Application component id that created the task"""

    crt_host: str
    """Host name of the node that created the task"""

    crt_utc: datetime
    """UTC date when the task was created"""

    crt_actor: str
    """Optional actor id that created the task, such as a user id"""

    crt_origin: int
    """Cloud origin id that created the task"""





def _utc_after(end: date, start: date) -> bool:
    """
    True if UTC `end` > `start` (date/datetime interchangeable, a plain date = 00:00:00; naive = UTC).
    Also True when either is not a date: `is_utc_date` has already reported that, so this check does not pile on
    """
    if not isinstance(end, date) or not isinstance(start, date): return True
    return unzone(as_datetime(end)) > unzone(as_datetime(start))


@dataclass(frozen=True, slots=True)
class TaskCreateArgs:
    """
    Arguments to create task, upon creation the system assigns a unique g_task to the task, which is returned in `TaskHandle`
    along with the `ctag` supplied here
    """

    @dataclass(frozen=True, slots=True)
    class SliceCreateArgs:
        """
        Arguments to create task slice used within `TaskCreateArgs.slices` list, upon creation the system assigns a
        unique g_slice to the slice
        """

        title: str
        """Task slice title for admin UI"""

        args:  dict
        """Task Slice arguments"""

        def __post_init__(self):
            Validol(self) \
                .is_str('title', True, 1, sz.TASK_TITLE_MAX_LEN) \
                .test('Args must be a dict within entry count limit', lambda v: isinstance(v.target.args, dict) and len(v.target.args) <= sz.TASK_ARGS_MAX_ENTRY_COUNT) \
                .throw()


    ctag: UUID
    """
    Unique id of this task supplied by the caller: the log correlation tag and the idempotency key of `task_create`.
    A second create with the same `ctag` fails with `AzosError(src=409)`, so a create call which failed with an unknown outcome
    (e.g. a lost DB connection) can be safely repeated:
      - generate it ONCE before the first attempt (`uuid4()`) and pass the same value on every retry;
      - if the caller itself may crash and restart, save it first or derive it, e.g. `uuid5(ns, f"{file_id}:{run_no}")`. Include a
        run number: a failed task is rerun as a NEW task which needs a new `ctag`.
    """

    title: str
    """Task title used for admin/UI"""

    app: str
    """Application id to execute"""

    component: str
    """Application component within application to execute"""

    nice: int
    """Task niceness similar to .NIX"""

    start_utc: datetime
    """Start UTC date: task can not start before this date"""

    end_utc: datetime
    """After this UTC date task would not run. If it has not started it will become stale"""

    mode: int
    """
    0 = autofail: any slice failure will auto fail task into 500 status code - which is STOPPED/Permanent Failure
    100 = manual: task will not auto-fail on slice failure, it will stay in running state until admin manually stops it or it succeeds
    """

    retry_limit: int
    """
    How many times the failing slices will be tried to re-run before aborting the slice
    If 0 then no automatic retries are attempted, if 1 then one retry is attempted, etc. Max `TASK_SLICE_MAX_RETRIES`
    """

    slice_timeout_sec: int
    """
    Max run time of any one slice execution, in seconds (1..86400), same for all slices of the task.
    A slice that stays in status 100 longer than this since start_utc is considered abandoned by a dead worker
    and is failed/retried by the system. Slices have no heartbeat so this must be the max legitimate slice runtime
    """

    g_antecedent: int | None
    """
    Optional task which acts as a guard that prevents execution of this one until it is completed (any terminal status)
    and none of its slices are still being executed (a failed/killed task may have slices in flight for a while).
    This task will start execution when SD/ED allows AND the antecedent task is completed in an acceptable way (see antecedent_success).
    If antecedent task is deleted then this task will not execute and becomes stale (600)
    """

    antecedent_success: bool
    """
    True then only antecedent success (200) allows this task to run,
    false then ANY antecedent terminal status (200 or any failure 4xx/5xx/6xx) allows this task to run
    """

    principal_id: str | None
    """Optional security principal id on behalf of which the task executes"""

    status_msg: str | None
    """Optional status message for admin/debug purposes. You can set it even upon creation. Typically status is set on kill/invalid"""

    target_id: str
    """Target context ID, such as a FILE to process"""

    args: dict
    """
    Task Arguments, you can pass result mailbox here if you want to return a result from the task
    otherwise the task has no result of its own
    """

    create_component: str
    """Component id that created the task (crt_cmp)"""


    slices: list[SliceCreateArgs]
    """
    List of task slices, at least one slice is required
    """

    def __post_init__(self):
        Validol(self) \
          .test('ctag must be a non-zero UUID', lambda v: isinstance(v.target.ctag, UUID) and v.target.ctag.int != 0) \
          .is_str('title', True, 1, sz.TASK_TITLE_MAX_LEN) \
          .is_str('app', True, 1, sz.APP_NAME_MAX_LEN) \
          .is_str('component', True, 1, sz.APP_COMPONENT_MAX_LEN) \
          .is_int('nice', True, sz.TASK_NICE_MIN, sz.TASK_NICE_MAX) \
          .is_utc_date('start_utc', True) \
          .is_utc_date('end_utc', True) \
          .test('End date must greater than start date', lambda v: _utc_after(v.target.end_utc, v.target.start_utc)) \
          .test('Mode must be 0 (autofail) or 100 (manual)', lambda v: v.target.mode in (0, 100)) \
          .is_int('retry_limit', True, 0, sz.TASK_SLICE_MAX_RETRIES) \
          .is_int('slice_timeout_sec', True, 1, sz.TASK_SLICE_TIMEOUT_MAX_SEC) \
          .is_int('g_antecedent', False, 1) \
          .is_bool('antecedent_success', True) \
          .is_str('principal_id', False, 1, sz.ENTITY_ID_MAX_LEN) \
          .is_str('status_msg', False, 1, sz.TASK_STATUS_MSG_MAX_LEN) \
          .is_str('target_id', False, 1, sz.ENTITY_ID_MAX_LEN) \
          .test(f'Args must be a dict within entry count limit of {sz.TASK_ARGS_MAX_ENTRY_COUNT}',
                lambda v: isinstance(v.target.args, dict) and
                           len(v.target.args) <= sz.TASK_ARGS_MAX_ENTRY_COUNT) \
          .is_str('create_component', True, 1, sz.APP_COMPONENT_MAX_LEN) \
          .test(f'Slices must be a list of SliceCreateArgs with 1..{sz.TASK_MAX_SLICE_COUNT} entries',
                lambda v: isinstance(v.target.slices, list) and
                           1 <= len(v.target.slices) <= sz.TASK_MAX_SLICE_COUNT and
                           all(isinstance(s, TaskCreateArgs.SliceCreateArgs) for s in v.target.slices)) \
          .throw()


@dataclass(frozen=True, slots=True)
class TaskSliceHandle:
    """Identifies distributed task slice in SGA akin to a distributed memory task pointer"""

    g_task: int
    """Task Gdid"""

    ctag: str
    """Task UUID assigned at creation which can be used for log correlation"""

    g_slice: int
    """Task Slice gdid"""


@dataclass(frozen=True, slots=True)
class TaskSliceInfo:
    """Provides read-only information about task slices"""

    gdid: int
    """Unique task slice id"""

    g_task: int
    """Unique task id"""

    ctag: str
    """Task UUID assigned at creation which can be used for log correlation"""

    seq: int
    """Slice list sequence number within the parent task"""

    title: str
    """Slice title used for admin/UI"""

    start_host: str
    """Host name that started latest execution"""

    start_utc: datetime | None
    """The UTC timestamp when latest exec started, None if the slice has never been started"""

    status: int
    """Task slice status"""

    status_host: str
    """Host name that set the status"""

    status_msg: str | None
    """Optional status message"""

    status_utc: datetime
    """The UTC timestamp as of which status is set"""

    run_count: int
    """How many times the slice execution has been tried to run"""

    def to_handle(self) -> TaskSliceHandle:
        """Converts info to handle object"""
        return TaskSliceHandle(self.g_task, self.ctag, self.gdid)


@dataclass(frozen=True, slots=True)
class TaskSliceDetailedInfo(TaskSliceInfo):
    """Provides read-only information about task slices with arguments and results"""

    args: dict
    """Task slice arguments"""

    result: dict | None
    """Optional task slice execution result"""


@dataclass(frozen=True, slots=True)
class TaskAcquiredSlice:
    """This read-only object represents an acquired slice for execution"""

    task: TaskDetailedInfo
    """Acquired task data"""

    slice: TaskSliceDetailedInfo
    """Acquired task slice data"""


@dataclass(frozen=True, slots=True)
class MutexInfo:
    """Provides read-only information about mutexes"""

    gdid: int
    """Mutex gdid"""

    owner_app: str
    """App id that owns the mutex"""

    owner_cmp: str
    """Component that owns the mutex"""

    set_host: str
    """Host that set the mutex"""

    set_utc: datetime
    """When was the mutex set"""

    set_actor: str
    """Who set the mutex"""

    set_origin: int
    """Cloud origin of mutex set"""

    end_utc: datetime
    """Expiration point"""

    description: str
    """Description"""

    ns: str
    """Mutex namespace"""

    key: str
    """Mutex key"""

    value: str
    """Mutex value snippet"""




@dataclass(frozen=True, slots=True)
class MutexSetArgs:
    """Represents a set mutex record in SGA akin to a distributed memory mutex pointer"""
    owner_app: str
    owner_cmp: str
    ns: str  #pk
    key:   str  #pk
    value: str
    timeout: float
    description: str

    def __post_init__(self):
        Validol(self) \
          .is_str('owner_app', True, 1, sz.APP_NAME_MAX_LEN) \
          .is_str('owner_cmp', True, 1, sz.APP_COMPONENT_MAX_LEN) \
          .is_str('ns', True, 1, sz.NS_NAME_MAX_LEN) \
          .is_str('key', True, 1, sz.MUTEX_KEY_MAX_LEN) \
          .is_str('value', True, 1, sz.MUTEX_VALUE_MAX_LEN) \
          .is_str('description', True, 1, sz.DESCRIPTION_MAX_LEN) \
          .is_float('timeout', True, 0.1, sz.MUTEX_MAX_TIMEOUT_SEC) \
          .throw()


@dataclass(frozen=True, slots=True)
class MutexHandle:
    """Represents a set mutex record in SGA akin to a distributed memory mutex pointer"""
    g_mutex: int


@dataclass(frozen=True, slots=True)
class RamSlotInfo:
    """Provides read-only information about RAM slots"""

    gdid: int
    """Slot gdid"""

    set_app: str
    """App id that set the slot"""

    set_cmp: str
    """Component that set the slot"""

    set_host: str
    """Host that set the slot"""

    set_utc: datetime
    """When was the slot set"""

    set_actor: str
    """Who set the slot"""

    set_origin: int
    """Cloud origin of slot set"""

    end_utc: datetime | None
    """Optional slot expiration point"""

    description: str
    """Description"""

    ns: str
    """Slot namespace"""

    key: str
    """Slot key"""

    value_size: int
    """Slot value size in bytes"""



@dataclass(frozen=True, slots=True)
class RamSlotSetArgs:
    ns: str  #pk
    key:   str  #pk
    value: dict
    component: str
    description: str
    timeout: float | None = None  # Optional auto-expire duration in seconds; None = never expires

    def __post_init__(self):
        Validol(self) \
          .is_str('ns', True, 1, sz.NS_NAME_MAX_LEN) \
          .is_str('key', True, 1, sz.SLOT_KEY_MAX_LEN) \
          .test('Value', lambda v: isinstance(v.target.value, dict) and len(v.target.value) < sz.SLOT_VALUE_MAX_ITEMS) \
          .is_str('component', True, 1, sz.APP_COMPONENT_MAX_LEN) \
          .is_str('description', True, 1, sz.DESCRIPTION_MAX_LEN) \
          .is_float('timeout', False, 0.1) \
          .throw()


@dataclass(frozen=True, slots=True)
class RamSlotGetArgs:
    ns:  str  #pk
    key: str  #pk
    gdid: int | None = None
    """
    Optional slot version check. None or 0 = any version (match by [ns, key] only); otherwise get/delete
    only match the slot if its current gdid equals this value (every `ram_slot_set` writes a new gdid)
    """

    def __post_init__(self):
        Validol(self) \
          .is_str('ns', True, 1, sz.NS_NAME_MAX_LEN) \
          .is_str('key', True, 1, sz.SLOT_KEY_MAX_LEN) \
          .is_int('gdid', False, 0) \
          .throw()


@dataclass(frozen=True, slots=True)
class RamSlotData:
    gdid: int   # Slot version: a new gdid is written by every `ram_slot_set`
    ns: str  #pk
    key:   str  #pk
    value: dict
    component: str
    description: str
    timeout: float | None = None  # Remaining seconds until auto-expire; None = never expires


class SGAMemory(AsyncDaemon):
    """
    Implements an abstraction for a distributed memory structure that provides OS kernel-like  control data across
    multiple nodes in a cluster, such as:

        - mutexes/semaphores for inter-process coordination
        - completion data slots
        - tasks with slices for distributed processing
        - fibers for cooperative multitasking

    Concrete implementations derive from this class and provide physical mechanisms of storage, such as
    storing data in RDBMS or NoSQL/memory data stores
    """

    def __init__(self, chassis: AppChassis, director: AppComponent | None, config: Descriptor) -> None:
        super().__init__(chassis, director)
        self._anl = LogStrand("SGAMemory", channel=LOG_CHANNEL_ANL)
        self._jitter_s = min(600, max(5, config.as_float('jitter_s') or 30))
        self._drop_expired_mutexes   = True == config.as_bool('drop_expired_mutexes', True)
        self._drop_expired_slots     = True == config.as_bool('drop_expired_slots', True)
        self._ensure_task_invariants = True == config.as_bool('ensure_task_invariants', True)
        # Consecutive failures of one system step tolerated (logged as WARNING) before the error is leaked
        self._max_step_failures = min(100, max(1, config.as_int('max_step_failures') or 5))
        self._step_failures: dict[str, int] = {}
        self._failed_steps: set[str] = set()  # steps which leaked an error into `daemon_failure` and have not recovered yet

    @property
    @override
    def interval_s(self) -> float:
        return uniform(5, 5 + self._jitter_s)

    # Each system step runs guarded by `_run_step`: temporary errors are logged and retried on the next cycle,
    # permanent errors (see `_is_permanent_error`) or `max_step_failures` consecutive failures are leaked to the base
    # daemon loop which logs them as CRITICAL and records `daemon_failure` (the loop keeps running).
    # Steps are isolated: a leaked error is held until all other steps have run, e.g. a broken slot cleanup must not stop
    # task processing. One error is re-raised as-is, several as an `ExceptionGroup`
    @override
    async def do_work(self, stop_event: Event) -> None:
        if stop_event.is_set(): return

        steps: list[tuple[str, Callable[[], Awaitable[None]]]] = []
        if self._drop_expired_mutexes: steps.append(("drop_expired_mutexes", self.drop_expired_mutexes))
        if self._drop_expired_slots: steps.append(("drop_expired_slots", self.drop_expired_slots))
        # this is a TaskInvariantDaemon-like work, but we do it here for simplicity and to avoid another daemon
        if self._ensure_task_invariants: steps.append(("ensure_task_invariants", self.ensure_task_invariants))

        errors: list[Exception] = []
        for i, (name, step) in enumerate(steps):
            if i > 0 and await self._random_delay(stop_event, 1.0, 3.5): break  # stopping
            try:
                await self._run_step(name, step)
            except Exception as err:
                errors.append(err)

        if len(errors) == 1: raise errors[0]
        if errors: raise ExceptionGroup("Multiple SGA memory system steps failed", errors)

    async def _run_step(self, name: str, step: Callable[[], Awaitable[None]]) -> None:
        """
        Runs one system step tolerating temporary failures: an error is logged as WARNING and swallowed unless
        it is permanent or the step has failed `max_step_failures` times in a row, then it is re-raised
        (and the counter restarts so a sustained outage escalates once per `max_step_failures` cycles).
        A successful run resets the counter. `daemon_failure` is cleared once every step which leaked an error has
        succeeded again (a success of another step does not clear a failure it did not cause).
        """
        try:
            await step()
        except Exception as err:
            if self._is_permanent_error(err):
                self._failed_steps.add(name)
                raise
            cnt = self._step_failures.get(name, 0) + 1
            if cnt >= self._max_step_failures:
                self._step_failures[name] = 0
                self._failed_steps.add(name)
                raise
            self._step_failures[name] = cnt
            self._log.warning(f"{name} failed ({cnt}/{self._max_step_failures}): {err.__class__.__name__}: {err}")
            return

        was = self._step_failures.pop(name, 0)
        if name in self._failed_steps:
            self._failed_steps.remove(name)
            if self._failed_steps:
                self._log.info(f"{name} recovered, still failing: {', '.join(sorted(self._failed_steps))}")
            else:
                self.clear_daemon_failure()
                self._log.info(f"{name} recovered, daemon failure cleared")
        elif was:
            self._log.info(f"{name} recovered after {was} consecutive failure(s)")

    def _is_permanent_error(self, err: Exception) -> bool:
        """
        True for errors which can not heal by retrying, so they are leaked immediately instead of after
        `max_step_failures` cycles. Base recognizes programming errors; override to add storage-specific ones
        """
        return isinstance(err, (AssertionError, TypeError, AttributeError, KeyError, NameError, NotImplementedError))


    #region ### System Behaviors ###
    @abstractmethod
    async def drop_expired_mutexes(self):
        """
        Drops all mutexes that reached past EOL and never released.
        Just let errors leak: the caller (`_run_step`) handles temporary vs permanent failures
        """

    @abstractmethod
    async def drop_expired_slots(self):
        """
        Drops all slots that reached past EOL and never deleted.
        Just let errors leak: the caller (`_run_step`) handles temporary vs permanent failures
        """

    @abstractmethod
    async def ensure_task_invariants(self):
        """
        TID - TaskInvariantDaemon: Ensures that all tasks in SGA are in a valid state, e.g. slices that are abandoned are failed, etc.
        Just let errors leak: the caller (`_run_step`) handles temporary vs permanent failures
        """
    #endregion


    #region #### TASKS ####
    @abstractmethod
    async def task_list(self, filter: Filter) -> list[TaskInfo]:
        """
        Returns a list of tasks in SGA, optionally filtered by filter expression which is processed using ast.
        This is a lightweight call that does not return task arguments or status data.
        """

    @abstractmethod
    async def task_info(self, handle: TaskHandle, details: bool = False) -> TaskInfo | TaskDetailedInfo | None:
        """
        Returns read-only information about a task, or None if the task does not exist.
        This is a lightweight call that may or may not return task arguments or status data.
        """

    @abstractmethod
    async def task_slice_list(self, handle: TaskHandle) -> list[TaskSliceInfo] | None:
        """
        Returns a list of task slices for task. None if such task is not found
        """

    @abstractmethod
    async def task_slice_info(self, handle: TaskSliceHandle, details: bool = False) -> TaskSliceInfo | TaskSliceDetailedInfo | None:
        """
        Returns read-only information about a task slice, or None if the task slice does not exist.
        This is a lightweight call that may or may not return task slice arguments or status data.
        """

    @abstractmethod
    async def task_create(self, args: TaskCreateArgs) -> TaskHandle | None:
        """
        Creates a new task in SGA. Returns a handle to the task or None if the system is shutting down.
        The task is created in CREATED state (0) and is not eligible for execution until the task invariant daemon moves it
        into RUNNING (100) once its start date arrives and its antecedent (if any) allows (memory.tasks.prd.md §4.1).
        Throws `AzosError(src=409)` creating nothing if a task with the same `args.ctag` already exists: when retrying a create with
        an unknown outcome this means that the earlier call did succeed. Get that task using `task_list` filtered by `ctag`.
        """

    @abstractmethod
    async def task_slice_acquire(self, app: str, component: str) -> TaskAcquiredSlice | None:
        """
        Retrieves a slice of pending work for tasks scheduled to run by specific app and component.
        If None is returned - there is nothing pending to work on, otherwise the slice is acquired for execution
        and you must pair the call with `task_slice_release_success` or `task_slice_release_failed` to release the slice back
        to SGA ASAP, within the task `slice_timeout_sec`, otherwise the slice is
        considered abandoned and is failed/retried by the system.

        Only slices of tasks in RUNNING state (100/120) whose end date has not passed are eligible:
        slices in status 0, or in status 120 after the retry back-off elapsed, ordered by task niceness.
        Acquire is non-blocking (`FOR UPDATE SKIP LOCKED`). It sets slice status 100 and increments `run_count`.
        See memory.tasks.prd.md section 7.1.
        """

    @abstractmethod
    async def task_slice_release_failed(self, acquired: TaskAcquiredSlice, message: str, error: Exception) -> int | None:
        """
        Releases the slice back to SGA and marks it as failed. The outcome is decided atomically: if retries remain
        (`run_count <= task.retry_limit`) the slice goes to RETRYING (120) and is re-acquirable after back-off,
        otherwise it goes to permanently FAILED (500). The task status is NOT set here - it is stamped
        asynchronously by the task invariant daemon.
        A release for an attempt that is no longer current (the slice was reaped as abandoned and re-acquired) is ignored.
        Returns the resulting slice status: RETRYING (120) or FAILED (500), or None if the release was not applied (ignored as
        above, or the memory is closed), so the slice executor can log the actual outcome.
        See memory.tasks.prd.md sections 5.1 and 7.3.
        """

    @abstractmethod
    async def task_slice_release_success(self, acquired: TaskAcquiredSlice, message: str, result: dict | None) -> int | None:
        """
        Releases the slice back to SGA and marks it as completed successfully, so that it can stop being considered
        for future work. The result is set on a slice level if any.
        A result which can not be stored (over the size limit, not JSON serializable, NaN, NUL or lone surrogate characters) is an
        implementation bug of the slice code: the slice is permanently FAILED (500) and `AzosError` 500 is raised.
        A release for an attempt that is no longer current is ignored (memory.tasks.prd.md section 7.3).
        Returns the resulting slice status SUCCEEDED (200), or None if the release was not applied (ignored as above, or the
        memory is closed): the result was then NOT stored.
        """

    @abstractmethod
    async def task_set_bad_request(self, handle: TaskHandle, message: str, data: dict | None = None) -> bool:
        """
        Terminates the whole task as invalid (status 400): its arguments are not valid in principle, e.g. unknown
        app/component to execute, so retrying can never help. This is the "terminal exception" of the task:
        `message` is a short summary stored (truncated to `TASK_STATUS_MSG_MAX_LEN`) as the status message;
        `data` holds the error details (e.g. the exception) and is stored in the task `status_data`.
        Only a task in a non-terminal status (0/100/120) is changed; slices are not touched.
        Returns True if the task was changed, False if it does not exist or is already terminal.
        """

    @abstractmethod
    async def task_kill(self, handle: TaskHandle, message: str, data: dict | None = None) -> bool:
        """
        Terminates the whole task by KILL signal (status 550). Only a task in a non-terminal status (0/100/120) is changed;
        slices are not touched: slices not started stay as-is, in-flight ones finish without affecting the task.
        `message` is a short summary stored (truncated to `TASK_STATUS_MSG_MAX_LEN`) as the status message;
        optional `data` is stored in the task `status_data`.
        Returns True if the task was changed, False if it does not exist, is already terminal, or the memory is not active.
        """

    @abstractmethod
    async def task_slice_reset(self, handle: TaskSliceHandle, message: str) -> bool:
        """
        Admin rerun of a permanently FAILED (500) slice of a MANUAL mode task which is still running (100/120): moves the
        slice back to RETRYING (120) so it is acquired again after the normal retry back-off. `run_count` is kept (it is the
        release guard of an attempt), so the reset grants exactly ONE more execution: if it fails again the slice is 500 at
        once and the admin either resets it again or kills the task (`task_kill`). `message` is stored (truncated to
        `TASK_STATUS_MSG_MAX_LEN`) as the slice status message; the previous slice `result` (error) is kept until the next release.
        The reset is NOT refused past the task `end_utc`, but it is then too late: acquire hands out no new work past `end_utc`,
        so with no failed slices left the TID stamps the task STALE (600).
        Returns True if the slice was reset, False if it does not exist, is not 500, or its task is not a running manual task.
        """
    #endregion


    #region ### Mutexes ###

    @abstractmethod
    async def mutex_list(self, filter: Filter) -> list[MutexInfo]:
       """
        Returns a list of mutexes in SGA, optionally filtered by filter expression which is processed using ast.
       """


    @abstractmethod
    async def mutex_set(self, args: MutexSetArgs) -> MutexHandle | None:
        """
        Sets the mutex or throws if the mutex is already set by another process.
        The mutex is auto-released after the timeout expires, so you must call `mutex_release` to release it
        early if you are done with it.
        None is returned if the system can not set mutexes now, e.g. shutting down
        """

    @abstractmethod
    async def mutex_release(self, handle: MutexHandle) -> bool | None:
        """
        Releases the mutex. True if it was released, False if not found/already released, None if the memory is closed.
        Works during shutdown too (unlike `mutex_set`), so that held mutexes are given back instead of lingering until they expire.
        """
    #endregion


    #region ### RAM Slots ###

    @abstractmethod
    async def ram_slot_list(self, filter: Filter) -> list[RamSlotInfo]:
       """
        Returns a list of ram slots in SGA, optionally filtered by filter expression which is processed using ast.
       """

    @abstractmethod
    async def ram_slot_set(self, args: RamSlotSetArgs) -> RamSlotData | None:
        """Sets the RAM slot record or throws if bad data. None if system is shutting down"""

    @abstractmethod
    async def ram_slot_get(self, args: RamSlotGetArgs) -> RamSlotData | None:
        """
        Returns the RAM slot record or None if not found (or `args.gdid` is non-zero and does not match).
        Throws `AzosError(src=503)` if the memory is not active (not started or shutting down), as the answer is then unknown
        """

    @abstractmethod
    async def ram_slot_delete(self, args: RamSlotGetArgs) -> bool:
        """Deletes the RAM slot record. Returns True if deleted, False if not found (or `args.gdid` is non-zero and does not match)"""
    #endregion

