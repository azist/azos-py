-- -------------------------------------------------------------------------
-- Azos Sky SGA Creation script
--
-- Original design reference:
--   https://github.com/azist/azos/tree/master/src/Azos.Sky/Fabric
--   https://github.com/azist/azos/tree/master/src/Azos.Sky.Server/Locking
--
-- Copyright (C) 2020 - 2026 Azist, MIT License
-- -------------------------------------------------------------------------
-- call it like so:
--   psql -h localhost -U sysdba -v db_name=sga_memory -f src/azos/sky/memory.pg.sql
-- -------------------------------------------------------------------------

-- -------------------------------------------------------------------------
-- ATTENTION!!!
-- This script represents the carefully designed and well-balanced solution
-- for the specific purpose, such as SGA Distributed Memory which is NEVER accessed directly.
-- The database here acts like a system memory storage engine, not a business application.
-- No one will ever consume this data directly by bypassing special system API methods.
-- Database administrators should not alter this script "to improve it"
-- Do not create or modify any database objects manually; do not create indexes;
-- do not change object casing or alter column sizes manually use the provided
-- script as is otherwise you may easily break the system integrity.
-- -------------------------------------------------------------------------

-- Assuming db_name is passed externally via psql -v db_name=my_db_name
-- If you are using a scripting tool instead, use its specific variable syntax (e.g. $db_name)
CREATE DATABASE :"db_name"
    WITH
    ENCODING = 'UTF8'
    LC_COLLATE = 'C.UTF-8'    -- case sensitive binary collation
    LC_CTYPE = 'C.UTF-8'      -- case sensitive binary collation
    LOCALE_PROVIDER = 'libc'  -- standard str comparison
    TEMPLATE = template0;     -- must be used for no collations

-- WARNING: DO NOT use `timestamptz` type, it converts dates silently and leads to hard-to find bugs
-- In THIS system design we treat all system dates as UTC timestamps only.
-- Do not convert anything automatically
ALTER DATABASE :"db_name" SET "TimeZone" TO 'UTC';

-- Connect to the new database before creating tables (psql syntax)
\c :"db_name"

-- Mutex table holds a limited set of rows (< 1k) each representing a mutually-exclusive value
-- set in [NS:KEY -> Value] tuple. If the [NS:KEY] already exists the system fails the unique constraint
-- and does not allow to set duplicate key in the same namespace, effectively a namespace is a SET which
-- allows either absence or singular presence of a KEY at a time.
-- ATTENTION: This table does not have indexes as it is cheaper to execute certain operations (e.g. purge dead records)
-- using sequential search than maintain index on every insert/delete
-- ATTENTION: The table is UNLOGGED - it does not write to WAL and does not replicate to standby servers
-- this is by design as MUTEXES are ephemeral (unlike memory slots). UNLOGGED still saves data on clean shutdown, it only
-- loses data on unexpected Pg server crash which is ok
create unlogged table tbl_mutex
(
    "gdid"        bigint         not null, -- Unique GDID - PK
    "owner_app"   varchar(32)    not null, -- Process app id that owns the mutex
    "owner_cmp"   varchar(128)   not null, -- Component id that owns the mutex
    "set_host"    varchar(128)   not null, -- Host name that set the mutex
    "set_utc"     timestamp      not null, -- When mutex was set
    "set_actor"   varchar(128)   not null, -- Entity id - who set the mutex (user id etc..)
    "set_origin"  bigint         not null, -- Cloud origin where mutex was set (datacenter id)
    "end_utc"     timestamp      not null, -- Absolute point in time after which mutex gets deleted (this-set_utc) = timeout
    "description" varchar(256)   not null, -- Display description line for debugging

    "ns"          varchar(128)   not null, -- Mutex namespace
    "key"         varchar(256)   not null, -- Unique Key in the namespace
    "value"       varchar(8192)  not null, -- Value for the key in the namespace


    constraint "pk_mutex" primary key ("gdid"),
    constraint "uk_mutex" unique ("ns", "key")
);

-- NO Additional indexes ON PURPOSE!!!
comment on table tbl_mutex is 'Mutex table holds ephemeral [NS:KEY -> Value] tuples used for process coordination via mutual exclusion';
comment on column tbl_mutex."gdid"        is 'Unique GDID - PK';
comment on column tbl_mutex."owner_app"   is 'Process app id that owns the mutex';
comment on column tbl_mutex."owner_cmp"   is 'Component id that owns the mutex';
comment on column tbl_mutex."set_host"    is 'Host name that set the mutex';
comment on column tbl_mutex."set_utc"     is 'When mutex was set';
comment on column tbl_mutex."set_actor"   is 'Entity id - who set the mutex (user id etc..)';
comment on column tbl_mutex."set_origin"  is 'Cloud origin where mutex was set (datacenter id)';
comment on column tbl_mutex."end_utc"     is 'Absolute point in time after which mutex gets deleted (this-set_utc) = timeout';
comment on column tbl_mutex."description" is 'Display description line for debugging';
comment on column tbl_mutex."ns"          is 'Mutex namespace';
comment on column tbl_mutex."key"         is 'Unique Key in the namespace';
comment on column tbl_mutex."value"       is 'Value for the key in the namespace';




-- Slot table holds a limited set of rows (< 10k) each representing a [NS:KEY -> Value] tuple.
-- If the [NS:KEY] already exists the system replaces the value (unlike the mutex which throws).
-- You can set optional `end_utc` to auto-expire the slot.
-- Slots are used as cluster-global memory addressable by [NS:KEY]. It is a regular LOGGED table (unlike mutex).
-- Slots do NOT provide any synchronization, so your process needs to use global memory under a MUTEX
-- critical section block, otherwise other process may mutate the same slot which may be a desired
-- behavior for some speculative algorithms built for performance, such as "the last wins".
create table tbl_slot
(
    "gdid"        bigint         not null, -- Unique GDID - PK
    "set_app"     varchar(32)    not null, -- Process app id that set the slot
    "set_cmp"     varchar(128)   not null, -- Component id that set the slot
    "set_host"    varchar(128)   not null, -- Host name that set the slot
    "set_utc"     timestamp      not null, -- When slot was set
    "set_actor"   varchar(128)   not null, -- Entity id - who set the slot (user id etc..)
    "set_origin"  bigint         not null, -- Cloud origin where slot was set (datacenter id)
    "end_utc"     timestamp,               -- Absolute point in time after which slot gets deleted (this-set_utc) = timeout
    "description" varchar(256)   not null, -- Display description line for debugging

    "ns"          varchar(128)   not null, -- Slot namespace
    "key"         varchar(256)   not null, -- Unique Key in the namespace
    "value"       jsonb          not null, -- Value for the key in the namespace


    constraint "pk_slot" primary key ("gdid"),
    constraint "uk_slot" unique ("ns", "key"),
    -- Enforce a 1 MB ceiling on the serialized JSON payload size.
    -- jsonb is a varlena type capped at ~1 GB; this constraint bounds it
    -- to 1 MB (1048576 bytes) to protect the SGA memory engine.
    constraint chk_slot_value_max_1mb check (octet_length("value"::text) <= 1048576)
);

-- NO Additional indexes ON PURPOSE!!!
comment on table tbl_slot is 'Slot table holds cluster global [NS:KEY -> Value] tuples';
comment on column tbl_slot."gdid"        is 'Unique GDID - PK';
comment on column tbl_slot."set_app"     is 'Process app id that set the slot';
comment on column tbl_slot."set_cmp"     is 'Component id that set the slot';
comment on column tbl_slot."set_host"    is 'Host name that set the slot';
comment on column tbl_slot."set_utc"     is 'When slot was set';
comment on column tbl_slot."set_actor"   is 'Entity id - who set the slot (user id etc..)';
comment on column tbl_slot."set_origin"  is 'Cloud origin where slot was set (datacenter id)';
comment on column tbl_slot."end_utc"     is 'Absolute point in time after which slot gets deleted (this-set_utc) = timeout';
comment on column tbl_slot."description" is 'Display description line for debugging';
comment on column tbl_slot."ns"          is 'Slot namespace';
comment on column tbl_slot."key"         is 'Unique Key in the namespace';
comment on column tbl_slot."value"       is 'Value for the key in the namespace';



-- Task represent a unit of work that is executed by the system asynchronously. A task consists of multiple "slices" which
-- represent smaller units of work that gets executed in parallel by system daemons. Slices are units of execution status tracking
-- and a task status is tracked by a state of its slices. Slices are HARD-coded at task creation and CAN NOT be added dynamically later.
-- A task execution "command" is an app + component ids along with JSON args and slices.
-- The system maintains task+slice state machine via these tables and updates the status of tasks/slices based on the execution results.
-- The task is considered completed when all slices are completed.
-- If slices fail, depending on task mode and slice retry limits the system either tries to retry slices with back-off strategy
-- or fails the task permanently.
-- The daemons execute slices in asynchronous manner and update slice status and then the task runtime INVARIANT code updates
-- the whole task status depending on the slice states.
-- The TASK state MACHINE is updated asynchronously by the system code INVARIANT guard, it is not instantaneous but eventually
-- consistent with the slice states within a set SLA (a few minutes). The task status is not updated by the slice execution code directly,
-- it is updated by a separate dedicated INVARIANT code path that runs periodically and updates the task status based on the slice states.
-- Such INVARIANT is a part of MEMORY Layer, not slice execution code, so the slice execution code does not have to worry about task state
-- machine and can focus on executing slices only.
-- The task itself is a state machine that does not return a result.
-- A task has NO RESULT of its own. If you need to return a result from a task, you either need to harvest it from
-- antecedent slices OR pre-create a completion mailbox slot for the task to write its result into.
create table tbl_task
(
    "gdid"        bigint         not null, -- Task unique ID
    "ctag"        uuid           not null, -- Task correlation tag used for logging and tracing. Supplied by the task creator and UNIQUE, so it is also
                                           -- the idempotency key of task creation: repeating a create call with the same ctag fails instead of
                                           -- creating a duplicate task. The task is still identified by gdid everywhere else
    "title"       varchar(64)    not null, -- Task title used for admin/UI
    "app"         varchar(32)    not null, -- Application id to execute
    "cmp"         varchar(128)   not null, -- Application component within application to execute
    "nice"        smallint       not null, -- Task niceness similar to .NIX
    "sd_utc"      timestamp      not null, -- Start date: task can not start before this date
    "ed_utc"      timestamp      not null, -- After this date task would not run. If it has not started it will become stale

    "mode"        smallint       not null, -- 0 = autofail: any slice failure will auto fail task into 500 status code - which is STOPPED/Permanent Failure
                                           -- 100 = manual: task will not auto-fail on slice failure, it will stay in running state until admin manually stops it or it succeeds

    "retry_limit" smallint       not null, -- How many times the failing slices will be tried to re-run before aborting the slice
                                           -- If 0 then no automatic retries are attempted, if 1 then one retry is attempted, etc.


    "slice_timeout_sec" int      not null, -- Max run time of any one slice execution, in seconds (1..86400), same for all slices of the task.
                                           -- A slice that stays in status 100 longer than this since start_utc is considered abandoned by a dead worker
                                           -- and is failed/retried by the system. Slices have no heartbeat so this must be the max legitimate slice runtime

    "g_antecedent"   bigint,               -- Optional task which acts as a guard that prevents execution of this one until it is completed (any terminal status)
                                           -- and none of its slices are still being executed (status 100).
                                           -- This task will start execution when SD/ED allows AND the antecedent task is completed in an acceptable way (see below).
                                           -- If antecedent task is deleted then this task will not execute and becomes stale (600)
    "antecedent_success" boolean not null, -- True then only antecedent success (200) allows this task to run,
                                           -- false then ANY antecedent terminal status (200 or any failure 4xx/5xx/6xx) allows this task to run

    "principal_id"  varchar(128),          -- Optional security principal id on behalf of which the task executes

    -- Who sets the task status:
    -- The task status is set by TASK MEMORY INVARIANT runtime code which sets status based on the state of slices.
    -- An update statement periodically runs to update executing tasks based on pgSQL SKIP LOCKED
    -- The only other writers are the task-level SGA calls which set 400 (bad request) and 550 (kill) directly.
    -- See memory.tasks.prd.md for the complete rules
    "status"      smallint       not null, -- 0=created: task created but has not started yet
                                           -- 100=running: the slices are being executed now
                                           -- 120=running: with partial failures/retries
                                           -- 200=STOPPED:Succeeded - all slices completed as expected: Success
                                           -- 400=STOPPED:Failure - bad task/aborted because the arguments to task/slice are not valid in principle,
                                           --             for example unknown app/component to execute. Set by the task-level SGA call, or by the invariant for a task with no slices
                                           -- 500=STOPPED:Failure - permanent failure/server error which surfaced during slice execution
                                           -- 550=STOPPED:By KILL signal - set only by the task-level SGA call
                                           -- 600=STOPPED: Stale/outdated

    "status_host" varchar(128)   not null, -- Host name that set the status
    "status_msg"  varchar(64),             -- Optional status message for admin/debug purposes
    "status_utc"  timestamp      not null, -- the UTC stamp as of which the status is set
    "status_data" jsonb,                   -- Status data, such as exception for terminal states, do not confuse with
                                           -- task result which is stored in slices, this is just a status data for the task itself,
                                           -- such as exception for terminal states


    "target_id"   varchar(128)   not null, -- target context ID, such as a FILE to process
    "args"        jsonb          not null, -- Task Arguments, you can pass result mailbox here if you want to return a result from the task
                                           -- otherwise the task has no result of its own

    -- The task itself is a state machine that does not return a result.
    -- Task has NO RESULT of its own. If you need to return a result from a task, you either need to harvest it from
    -- antecedent slices OR pre-create a completion mailbox slot for the task to write its result into.

    "crt_app"     varchar(32)    not null, -- Process app id that created the task
    "crt_cmp"     varchar(128)   not null, -- Component id that created the task
    "crt_host"    varchar(128)   not null, -- Host name that created the task
    "crt_utc"     timestamp      not null, -- When task was created
    "crt_actor"   varchar(128)   not null, -- Entity id - who created the task (user id etc..)
    "crt_origin"  bigint         not null, -- Cloud origin where task was created (datacenter id)

    constraint "pk_task" primary key ("gdid"),
    constraint "uk_task_ctag" unique ("ctag"), -- Creation idempotency; its index also serves finding by correlation tag/logging
    constraint "chk_task_slice_timeout" check ("slice_timeout_sec" between 1 and 86400),
    -- On purpose no g_antecedent FK constraint, for simplicity and because the antecedent task may be deleted
    -- and we still want to keep this task
    constraint "chk_task_args_maxsize" check (pg_column_size("args") <= 262144), -- 256 KB
    constraint "chk_task_sdata_maxsize" check (pg_column_size("status_data") <= 262144) -- 256 KB
)
-- Autovacuum by ABSOLUTE thresholds (scale factor 0): the terminal task history grows unbounded, so a % based trigger
-- would almost never fire while the small hot set churns. Status stamps are non-HOT updates ("status" is indexed and in
-- partial index predicates) leaving stale entries in "idx_task_active"/"idx_task_runq" walked by TID and acquire.
-- Frequent ANALYZE keeps planner stats of the fast-moving status distribution fresh for the partial indexes
with (
    autovacuum_vacuum_scale_factor  = 0, autovacuum_vacuum_threshold  = 1000,
    autovacuum_analyze_scale_factor = 0, autovacuum_analyze_threshold = 1000
);

create index "idx_task_status" on "tbl_task" ("status", "app", "cmp");

-- Index on date for point in time queries: find all tasks that are active at a given point in time for app/cmp
create index "idx_task_dtappcmp_utc" on "tbl_task" ("ed_utc", "sd_utc", "app", "cmp");

-- Index on Target_id
create index "idx_task_target_id" on "tbl_task" ("target_id");

-- Index on Antecedent - find all tasks that depend on a given antecedent task - on purpose no FK
create index "idx_task_antecedent" on "tbl_task" ("g_antecedent");

-- TID phase 2 keyset page (memory.tasks.prd.md §6.2): `WHERE gdid > $cursor AND status IN (0,100,120) ORDER BY gdid LIMIT $batch`.
-- PARTIAL on non-terminal statuses so the scan walks only live tasks in gdid order and never the (much larger) terminal
-- history. The keyed column is gdid (not status) on purpose: the predicate pins status and the page needs gdid order
-- for LIMIT to stop early; a (status, gdid) index would have to sort the 3 status ranges on every page
create index "idx_task_active" on "tbl_task" ("gdid") where "status" in (0, 100, 120);

-- Slice acquire run queue (memory.tasks.prd.md §7.1), CTE `tk`: running tasks of app:cmp already in priority order
-- `(nice, sd_utc, gdid)`, so the acquire walks tasks lazily and stops at the first one having an eligible slice
-- instead of sorting all running tasks. PARTIAL on running statuses (100, 120): only those are acquirable
create index "idx_task_runq" on "tbl_task" ("app", "cmp", "nice", "sd_utc", "gdid") where "status" in (100, 120);


-- Slices represent aq unit of actual work performed by APP:CMP on behalf of a task. A slice is a unit of execution and
-- status tracking. A task consists of multiple slices which are executed in parallel by system daemons.
-- The slice can either be executed successfully or fail. The slice execution result is stored in the slice record and
-- the task status is updated by system INVARIANT code based on the slice states.

-- The retry logic looks at status: if task failed then the system checks if the slice has retry attempts left and if
-- so it re-queues the slice for execution with a back-off strategy based on "status_utc" and "run_count".
-- If the slice has exhausted its retry attempts, it is marked as permanently failed and the task status is updated accordingly.
create table tbl_taskslice
(
    "gdid"        bigint         not null, -- Task Slice unique ID
    "g_task"      bigint         not null, -- FK Task
    "seq"         int            not null, -- Slice list sequence number within task
    "title"       varchar(64)    not null, -- Slice title used for admin/UI

    "start_host"  varchar(128)   not null, -- Host name that started the latest/current execution (including retry)
    "start_utc"   timestamp,               -- When slice was started the latest/current execution (including retry), NULL until first started
                                           -- Derive latest status running time like:  status_utc - start_utc

    "status"      smallint       not null, -- 0=created: never executed (run_count=0)
                                           -- 100=running: acquired by a worker; abandoned if older than task.slice_timeout_sec since start_utc
                                           -- 120=retrying: failed but retries remain (run_count <= task.retry_limit); re-acquirable after back-off since status_utc
                                           -- 200=succeeded: FINAL (never changes)
                                           -- 500=failed: FINAL permanent failure, retries exhausted (never changes)
                                           -- The failing worker/reaper decides 120 vs 500 atomically in one UPDATE

    "status_host" varchar(128)   not null, -- Host name that set the status
    "status_msg"  varchar(64),             -- Optional status message for admin/debug purposes
    "status_utc"  timestamp      not null, -- the UTC stamp as of which the status is set
    "args"        jsonb          not null,
    "result"      jsonb,                   -- Task execution result, error if [Failed] or non error is [Succeeded]


    "run_count"   smallint       not null, -- How many times the slice execution has been started: 0 = never, 1 = just once, >1 retries...
                                           -- Incremented at acquire (status -> 100). Total allowed executions = 1 + task.retry_limit

    constraint "pk_taskslice" primary key ("gdid"),
    constraint "uk_taskslice" unique ("g_task", "seq"),
    constraint "fk_taskslice_task" foreign key ("g_task") references "tbl_task"("gdid"),
    constraint "chk_taskslice_args_maxsize" check (pg_column_size("args") <= 262144), -- 256 KB
    constraint "chk_taskslice_result_maxsize" check (pg_column_size("result") <= 262144) -- 256 KB
)
-- Autovacuum by ABSOLUTE thresholds (scale factor 0), the highest-churn table: every slice execution makes 2-3 non-HOT
-- updates whose stale "idx_taskslice_pending" entries pile up at the low-seq start of each task range walked by acquire.
-- Frequent vacuum/ANALYZE keeps that walk short and the planner stats of the status distribution fresh
with (
    autovacuum_vacuum_scale_factor  = 0, autovacuum_vacuum_threshold  = 10000,
    autovacuum_analyze_scale_factor = 0, autovacuum_analyze_threshold = 10000
);

-- Slice acquire pending queue (memory.tasks.prd.md §7.1): pending slices (0 = never run, 120 = retrying) of ONE task in seq order.
-- Serves both the EXISTS probe of CTE `tk` (first eligible slice of a task) and CTE `cand` (lowest-seq eligible slice of the
-- chosen task, task id is a constant there) without sorting. Keyed by g_task: it is only probed for RUNNING tasks, so pending
-- leftovers of terminal tasks (§7.2) are never scanned, they only take space. Final slices (200/500, the bulk) and
-- in-flight (100) are excluded. Not INCLUDE-covering on purpose: acquire row-locks the slice so it visits the heap anyway
create index "idx_taskslice_pending" on "tbl_taskslice" ("g_task", "seq") where "status" in (0, 120);

-- TID reaper (memory.tasks.prd.md §5.3): in-flight slices only `status = 100 AND start_utc < now - task.slice_timeout_sec`.
-- Holds ~ the number of busy workers, so it is tiny. The per-task aggregate of TID phase 2 is served by "uk_taskslice" ("g_task", "seq")
create index "idx_taskslice_inflight" on "tbl_taskslice" ("start_utc") where "status" = 100;
