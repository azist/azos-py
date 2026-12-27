"""
Provides `PgSGAMemory` implementing `SGAMemory` base class using Postgres SQL

Copyright (C) 2020 - 2026 Azist, MIT License
"""

import asyncio
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from itertools import count
from random import uniform
from time import monotonic, perf_counter
from typing import override

import asyncpg

from azos.ambient import Ambient
from azos.chassis import AppChassis, AppComponent
from azos.daemons import IAsyncDaemonControl
from azos.db.filters import Filter
from azos.db.pgconnector import PgConnector, PgASTXlat, bind, json_encode
from azos.descriptor import Descriptor
from azos.exceptions import AzosError, dump_error_into_dict
from azos.gdid8 import GDIDGenerator
from azos.utils import sanitize_storable_text
import azos.sky.constraints as sz
from azos.sky.sgamemory import (
    MutexHandle, MutexInfo, MutexSetArgs, RamSlotData, RamSlotGetArgs, RamSlotInfo, RamSlotSetArgs, SGAMemory,
    TaskAcquiredSlice, TaskCreateArgs, TaskDetailedInfo, TaskHandle, TaskInfo,
    TaskSliceDetailedInfo, TaskSliceHandle, TaskSliceInfo,
)


# Name of the PgConnector pool used for SGA memory operations
SGA_MEMORY_POOL_NAME = "sga-memory"

# Sets a mutex in ONE statement: drops an EXPIRED holder of the same [ns, key] (if any), then inserts the new mutex
# with a new gdid. A mutex is only ever inserted or deleted, never updated. Fails with a unique violation if a live
# (not expired) mutex holds [ns, key]. `$set_utc` (= now) is the expiry cut-off.
# The WHERE on `dropped` makes the INSERT read the DELETE CTE, which forces the DELETE to finish first (an
# unreferenced data-modifying CTE runs AFTER the main query); the unique check ignores the row deleted by this
# same transaction. Racing setters of one expired key: the DELETE row lock serializes them, exactly one INSERT wins.
# A late `mutex_release` of the expired holder deletes by its old gdid and can not remove the new mutex.
# INSERT ... SELECT (not VALUES, which can not have WHERE) with explicit casts, so parameter types do not depend on inference
SQL_MUTEX_SET = '''WITH dropped AS (
  DELETE FROM tbl_mutex
  WHERE ("ns" = $ns) AND ("key" = $key) AND ("end_utc" < $set_utc)
  RETURNING 1
)
INSERT INTO tbl_mutex
("gdid", "owner_app", "owner_cmp", "set_host", "set_utc", "set_actor", "set_origin", "end_utc", "description", "ns", "key", "value")
SELECT
  $gdid::bigint, $owner_app::varchar, $owner_cmp::varchar, $set_host::varchar, $set_utc::timestamp, $set_actor::varchar,
  $set_origin::bigint, $end_utc::timestamp, $description::varchar, $ns::varchar, $key::varchar, $value::varchar
WHERE (SELECT count(*) FROM dropped) >= 0'''

# Selects mutex records as `MutexInfo` fields; the caller appends WHERE/ORDER/LIMIT clauses.
SQL_MUTEX_LIST = '''SELECT "gdid", "owner_app", "owner_cmp", "set_host", "set_utc", "set_actor", "set_origin",
"end_utc", "description", "ns", "key", "value" FROM tbl_mutex'''

# Columns which `SQL_MUTEX_LIST` filter expressions are allowed to reference
MUTEX_LIST_ALLOWED_FIELDS = ["gdid", "owner_app", "owner_cmp", "ns", "key"]

# Default `ORDER BY` clause of mutex list used when `Filter.order` is absent
MUTEX_LIST_DEFAULT_ORDER = '"gdid"'

# Deletes a mutex record by its GDID. Returns the deleted GDID or nothing if not found.
SQL_MUTEX_RELEASE = 'DELETE FROM tbl_mutex WHERE "gdid" = $gdid RETURNING "gdid"'

# Deletes all mutexes that reached past their EOL and returns the count of dropped rows.
SQL_MUTEX_DROP_EXPIRED = '''WITH deleted AS (DELETE FROM tbl_mutex WHERE "end_utc" < $now RETURNING "gdid")
SELECT count(*) FROM deleted'''

# Upserts a slot record. Unlike mutex, an existing [ns, key] is replaced (last-wins).
# `end_utc` is optional: NULL means the slot never auto-expires.
SQL_SLOT_SET = '''INSERT INTO tbl_slot
("gdid", "set_app", "set_cmp", "set_host", "set_utc", "set_actor", "set_origin", "end_utc", "description", "ns", "key", "value")
VALUES
($gdid, $set_app, $set_cmp, $set_host, $set_utc, $set_actor, $set_origin, $end_utc, $description, $ns, $key, $value)
ON CONFLICT ("ns", "key") DO UPDATE SET
  "gdid"        = EXCLUDED."gdid",
  "set_app"     = EXCLUDED."set_app",
  "set_cmp"     = EXCLUDED."set_cmp",
  "set_host"    = EXCLUDED."set_host",
  "set_utc"     = EXCLUDED."set_utc",
  "set_actor"   = EXCLUDED."set_actor",
  "set_origin"  = EXCLUDED."set_origin",
  "end_utc"     = EXCLUDED."end_utc",
  "description" = EXCLUDED."description",
  "value"       = EXCLUDED."value"'''

# Fetches a slot by [ns, key] returning the full record. Expired slots are treated as absent.
# `$gdid` = 0 matches any version, otherwise only the slot with that exact gdid (version check)
SQL_SLOT_GET = '''SELECT "gdid", "ns", "key", "value", "set_cmp", "description", "end_utc"
FROM tbl_slot
WHERE "ns" = $ns AND "key" = $key AND ($gdid::bigint = 0 OR "gdid" = $gdid::bigint)
  AND ("end_utc" IS NULL OR "end_utc" >= $now)'''

# Selects slot records as `RamSlotInfo` fields; the caller appends WHERE/ORDER/LIMIT clauses.
# The value itself is not returned, only its serialized size in bytes (`value_size`).
SQL_SLOT_LIST = '''SELECT "gdid", "set_app", "set_cmp", "set_host", "set_utc", "set_actor", "set_origin",
"end_utc", "description", "ns", "key", octet_length("value"::text) AS "value_size" FROM tbl_slot'''

# Columns which `SQL_SLOT_LIST` filter expressions are allowed to reference
SLOT_LIST_ALLOWED_FIELDS = ["gdid", "set_app", "set_cmp", "ns", "key"]

# Default `ORDER BY` clause of slot list used when `Filter.order` is absent
SLOT_LIST_DEFAULT_ORDER = '"gdid"'

# Deletes a slot by [ns, key] regardless of expiry. Returns the deleted GDID or nothing if not found.
# `$gdid` = 0 matches any version, otherwise only the slot with that exact gdid (version check)
SQL_SLOT_DELETE = '''DELETE FROM tbl_slot
WHERE "ns" = $ns AND "key" = $key AND ($gdid::bigint = 0 OR "gdid" = $gdid::bigint)
RETURNING "gdid"'''

# Deletes all slots that reached past their EOL and returns the count of dropped rows.
SQL_SLOT_DROP_EXPIRED = '''WITH deleted AS (DELETE FROM tbl_slot WHERE "end_utc" IS NOT NULL AND "end_utc" < $now RETURNING "gdid")
SELECT count(*) FROM deleted'''


#region *** TASK SQL ***
# Status values are SQL literals, never parameters, so the planner can prove partial index predicates (memory.tasks.prd.md §7.1)

# Acquire spread window `task_acquire_spread` (config): default and max; 1 = off (strict priority order)
TASK_ACQUIRE_SPREAD_DFLT = 4
TASK_ACQUIRE_SPREAD_MAX = 16

# Slice release retry on transient DB errors: total budget `acquired_task_release_budget` (config, seconds) default and max;
# additive back-off: delays of the first attempts, then the last one repeats, each plus a random jitter of 0..JITTER
RELEASE_BUDGET_DFLT_SEC = 100.0
RELEASE_BUDGET_MAX_SEC = 600.0

# TID sweep mutex: only the process holding [TID_MUTEX_NS, TID_MUTEX_KEY] runs a sweep; the mutex is released right after
# the sweep, its timeout `tid_lease_sec` (config) only frees it when the holder crashes mid-sweep
TID_MUTEX_NS = "sga"
TID_MUTEX_KEY = "tid"
TID_MUTEX_OWNER_CMP = "sgamemory.tid"
TID_LEASE_MIN_SEC = 60.0
TID_LEASE_MAX_SEC = 3600.0
RELEASE_RETRY_DELAYS_SEC = (2.0, 4.0, 7.0)
RELEASE_RETRY_JITTER_SEC = 0.3

# Max length of `TaskInfo.args_snippet` (a prefix of task args JSON text)
TASK_ARGS_SNIPPET_LEN = 128

# Task columns as `TaskInfo` fields (DB names aliased to dataclass names)
_SQL_TASK_COLS = f'''"gdid", "ctag", "title", "app", "cmp" AS "component", "nice", "sd_utc" AS "start_utc", "ed_utc" AS "end_utc",
"mode", "retry_limit", "slice_timeout_sec", "g_antecedent", "antecedent_success", "principal_id",
"status", "status_msg", "status_utc", "target_id", left("args"::text, {TASK_ARGS_SNIPPET_LEN}) AS "args_snippet"'''

# Extra task columns of `TaskDetailedInfo`
_SQL_TASK_DETAIL_COLS = '''"status_host", "status_data", "args", "crt_app", "crt_cmp", "crt_host", "crt_utc", "crt_actor", "crt_origin"'''

# Selects task records as `TaskInfo` fields; the caller appends WHERE/ORDER/LIMIT clauses.
SQL_TASK_LIST = f'SELECT {_SQL_TASK_COLS} FROM tbl_task'

# Columns which `SQL_TASK_LIST` filter/order expressions are allowed to reference (DB column names, e.g. `cmp` not `component`)
TASK_LIST_ALLOWED_FIELDS = ["gdid", "ctag", "app", "cmp", "nice", "status", "g_antecedent", "principal_id", "target_id",
                            "crt_app", "crt_cmp"]

# Default `ORDER BY` clause of task list used when `Filter.order` is absent
TASK_LIST_DEFAULT_ORDER = '"gdid"'

# Fetches one task by handle `g_task` as `TaskInfo` / `TaskDetailedInfo` fields
SQL_TASK_INFO = f'SELECT {_SQL_TASK_COLS} FROM tbl_task WHERE "gdid" = $gdid'
SQL_TASK_INFO_DETAILED = f'SELECT {_SQL_TASK_COLS}, {_SQL_TASK_DETAIL_COLS} FROM tbl_task WHERE "gdid" = $gdid'

# Checks task existence by handle
SQL_TASK_EXISTS = 'SELECT 1 FROM tbl_task WHERE "gdid" = $gdid'

# Slice columns as `TaskSliceInfo` fields, `s` = tbl_taskslice, `t` = tbl_task (for ctag)
_SQL_SLICE_COLS = '''s."gdid", s."g_task", t."ctag", s."seq", s."title", s."start_host", s."start_utc",
s."status", s."status_host", s."status_msg", s."status_utc", s."run_count"'''

# Extra slice columns of `TaskSliceDetailedInfo`
_SQL_SLICE_DETAIL_COLS = 's."args", s."result"'

# Lists all slices of a task by task handle in `seq` order
SQL_TASK_SLICE_LIST = f'''SELECT {_SQL_SLICE_COLS}
FROM tbl_taskslice s JOIN tbl_task t ON t."gdid" = s."g_task"
WHERE t."gdid" = $g_task
ORDER BY s."seq"'''

# Fetches one slice by slice handle [g_task, g_slice]
_SQL_TASK_SLICE_INFO_WHERE = '''FROM tbl_taskslice s JOIN tbl_task t ON t."gdid" = s."g_task"
WHERE s."gdid" = $g_slice AND s."g_task" = $g_task'''
SQL_TASK_SLICE_INFO = f'SELECT {_SQL_SLICE_COLS} {_SQL_TASK_SLICE_INFO_WHERE}'
SQL_TASK_SLICE_INFO_DETAILED = f'SELECT {_SQL_SLICE_COLS}, {_SQL_SLICE_DETAIL_COLS} {_SQL_TASK_SLICE_INFO_WHERE}'

# Name of the DB unique constraint on the task `ctag`: the idempotency key of task creation (memory.pg.sql)
TASK_CTAG_CONSTRAINT = "uk_task_ctag"

# Inserts a new task in CREATED status (memory.tasks.prd.md §5.4)
SQL_TASK_INSERT = f'''INSERT INTO tbl_task
("gdid", "ctag", "title", "app", "cmp", "nice", "sd_utc", "ed_utc", "mode", "retry_limit", "slice_timeout_sec",
 "g_antecedent", "antecedent_success", "principal_id", "status", "status_host", "status_msg", "status_utc", "status_data",
 "target_id", "args", "crt_app", "crt_cmp", "crt_host", "crt_utc", "crt_actor", "crt_origin")
VALUES
($gdid, $ctag, $title, $app, $cmp, $nice, $sd_utc, $ed_utc, $mode, $retry_limit, $slice_timeout_sec,
 $g_antecedent, $antecedent_success, $principal_id, {sz.TASK_STATUS_CREATED}, $host, $status_msg, $now, NULL,
 $target_id, $args, $crt_app, $crt_cmp, $host, $now, $crt_actor, $crt_origin)'''

# Inserts a new slice in CREATED status: never run, `start_utc` NULL (memory.tasks.prd.md §5.4)
SQL_TASK_SLICE_INSERT = f'''INSERT INTO tbl_taskslice
("gdid", "g_task", "seq", "title", "start_host", "start_utc", "status", "status_host", "status_msg", "status_utc", "args", "result", "run_count")
VALUES
($gdid, $g_task, $seq, $title, '', NULL, {sz.SLICE_STATUS_CREATED}, $host, NULL, $now, $args, NULL, 0)'''

# Slice eligibility predicate of acquire for a slice aliased `{alias}`: status 0, or status 120 after back-off
# `min(cap, base * 2^(run_count-1))` with a deterministic per-slice jitter of ±20% (spreads retries of slices that failed
# together). The exponent is clamped to avoid float overflow. Status literals keep `idx_taskslice_pending` provable
def _sql_slice_eligible(alias: str) -> str:
    return f'''({alias}."status" IN ({sz.SLICE_STATUS_CREATED}, {sz.SLICE_STATUS_RETRYING})) AND
    (
      {alias}."status" = {sz.SLICE_STATUS_CREATED} OR
      {alias}."status_utc"
        + least($bo_cap, $bo_base * power(2, least(greatest({alias}."run_count", 1) - 1, 30)))
        * (0.8 + 0.4 * (abs({alias}."gdid") % 1000) / 1000.0)
        * interval '1 second' <= $now
    )'''

# Task columns of `TaskDetailedInfo` qualified by `t` and prefixed `t_` so they can be returned next to slice columns
# by the acquire UPDATE (both tables share column names such as gdid/status/args); `_split_acquired()` splits them back
_ACQ_TASK_PREFIX = "t_"
_SQL_ACQ_TASK_COLS = ", ".join(f'{expr} AS "{_ACQ_TASK_PREFIX}{name}"' for expr, name in (
    ('t."gdid"', "gdid"), ('t."ctag"', "ctag"), ('t."title"', "title"), ('t."app"', "app"), ('t."cmp"', "component"),
    ('t."nice"', "nice"), ('t."sd_utc"', "start_utc"), ('t."ed_utc"', "end_utc"), ('t."mode"', "mode"),
    ('t."retry_limit"', "retry_limit"), ('t."slice_timeout_sec"', "slice_timeout_sec"), ('t."g_antecedent"', "g_antecedent"),
    ('t."antecedent_success"', "antecedent_success"), ('t."principal_id"', "principal_id"), ('t."status"', "status"),
    ('t."status_msg"', "status_msg"), ('t."status_utc"', "status_utc"), ('t."target_id"', "target_id"),
    (f'left(t."args"::text, {TASK_ARGS_SNIPPET_LEN})', "args_snippet"),
    ('t."status_host"', "status_host"), ('t."status_data"', "status_data"), ('t."args"', "args"),
    ('t."crt_app"', "crt_app"), ('t."crt_cmp"', "crt_cmp"), ('t."crt_host"', "crt_host"), ('t."crt_utc"', "crt_utc"),
    ('t."crt_actor"', "crt_actor"), ('t."crt_origin"', "crt_origin"),
))

# Acquires one pending slice for [app, cmp] in ONE statement (memory.tasks.prd.md §7.1) with CTEs, never sorting the backlog:
#   top/grp/tk = a top-priority task (nice, sd_utc, gdid) in 100/120, not past `ed_utc`, which has an eligible slice NOW.
#          Walks `idx_task_runq` in priority order and stops after `$spread` tasks whose EXISTS probe (`idx_taskslice_pending`)
#          hits, so tasks with all remaining slices in flight/back-off/done never block the queue. Reads, never locks, tasks
#   cand = the lowest-seq eligible slice of that task. The task id is a scalar sub-select (a constant for the planner), so
#          `idx_taskslice_pending` (g_task, seq) yields seq order without a Sort; FOR UPDATE SKIP LOCKED makes concurrent
#          workers take different slices of the same task.
# Row-locks ONLY the slice row (§6.3). `s.status IN (0, 120)` is re-checked by the UPDATE to guard against a concurrent
# acquire which committed between the snapshot and the lock. Returns slice columns plus `t_`-prefixed task detail columns
#
# Spread (avoids all workers converging on the same task): `top` takes up to `$spread` (1..16) tasks with eligible work,
# `grp` keeps only those of the best (lowest) nice level so spreading never jumps to a lower priority, and `tk` picks the
# `($skip mod cnt)`-th of them (`$skip` rotates per call, phase-shifted per process instance), so the pick is never empty
# while any task has work and is shared evenly. `$spread = 1` yields strict priority order (nice, sd_utc, gdid)
SQL_TASK_SLICE_ACQUIRE = f'''
WITH top AS (
  SELECT
    t."gdid", t."nice", t."sd_utc"
  FROM
    tbl_task t
  WHERE
    (t."status" IN ({sz.TASK_STATUS_RUNNING}, {sz.TASK_STATUS_RETRYING})) AND
    (t."app" = $app) AND (t."cmp" = $cmp) AND (t."ed_utc" > $now) AND
    EXISTS (
      SELECT 1 FROM tbl_taskslice p
      WHERE (p."g_task" = t."gdid") AND {_sql_slice_eligible("p")}
    )
  ORDER BY
    t."nice", t."sd_utc", t."gdid"
  LIMIT $spread
),
grp AS (
  SELECT
    "gdid",
    row_number() OVER (ORDER BY "sd_utc", "gdid") AS "k",
    count(*)     OVER ()                          AS "cnt"
  FROM
    top
  WHERE
    "nice" = (SELECT min("nice") FROM top)
),
tk AS (
  SELECT "gdid" FROM grp WHERE "k" = ($skip % "cnt") + 1
),
cand AS (
  SELECT
    s."gdid"
  FROM
    tbl_taskslice s
  WHERE
    (s."g_task" = (SELECT "gdid" FROM tk)) AND {_sql_slice_eligible("s")}
  ORDER BY
    s."seq"
  LIMIT 1
  FOR UPDATE SKIP LOCKED
)
UPDATE tbl_taskslice s SET
  "status"      = {sz.SLICE_STATUS_RUNNING},
  "run_count"   = s."run_count" + 1,
  "start_utc"   = $now,
  "start_host"  = $host,
  "status_utc"  = $now,
  "status_host" = $host,
  "status_msg"  = NULL
FROM
  cand c, tbl_task t
WHERE
  (s."gdid" = c."gdid") AND
  (t."gdid" = s."g_task") AND
  (s."status" IN ({sz.SLICE_STATUS_CREATED}, {sz.SLICE_STATUS_RETRYING}))
RETURNING {_SQL_SLICE_COLS}, {_SQL_SLICE_DETAIL_COLS}, {_SQL_ACQ_TASK_COLS}
'''

# Release guard of memory.tasks.prd.md §7.3: only the current attempt (status 100 AND same run_count) may be released
_SQL_SLICE_RELEASE_GUARD = f'''(s."gdid" = $g_slice) AND (s."g_task" = $g_task) AND
  (s."status" = {sz.SLICE_STATUS_RUNNING}) AND (s."run_count" = $run_count)'''

# Releases the slice as failed with atomic 120/500 classification (memory.tasks.prd.md §5.1)
SQL_TASK_SLICE_RELEASE_FAILED = f'''
UPDATE tbl_taskslice s SET
  "status"      = CASE WHEN s."run_count" <= t."retry_limit" THEN {sz.SLICE_STATUS_RETRYING} ELSE {sz.SLICE_STATUS_FAILED} END,
  "status_utc"  = $now,
  "status_host" = $host,
  "status_msg"  = $msg,
  "result"      = $result
FROM
  tbl_task t
WHERE
  (t."gdid" = s."g_task") AND {_SQL_SLICE_RELEASE_GUARD}
RETURNING s."status"
'''

# Releases the slice as FAILED (500) permanently, regardless of retries left: used when retrying can not help,
# e.g. a success release whose result is over the size limit or can not be stored (an implementation bug of the slice code)
SQL_TASK_SLICE_RELEASE_FAILED_PERMANENTLY = f'''
UPDATE tbl_taskslice s SET
  "status"      = {sz.SLICE_STATUS_FAILED},
  "status_utc"  = $now,
  "status_host" = $host,
  "status_msg"  = $msg,
  "result"      = $result
WHERE
  {_SQL_SLICE_RELEASE_GUARD}
RETURNING s."status"
'''

# Name of the DB check constraint limiting the slice result size (memory.pg.sql)
SLICE_RESULT_MAXSIZE_CONSTRAINT = "chk_taskslice_result_maxsize"

# Chars of the head and of the tail of a rejected slice result kept as a debugging snippet
SLICE_RESULT_SNIPPET_CHARS = 1024

# Releases the slice as succeeded (final)
SQL_TASK_SLICE_RELEASE_SUCCESS = f'''
UPDATE tbl_taskslice s SET
  "status"      = {sz.SLICE_STATUS_SUCCEEDED},
  "status_utc"  = $now,
  "status_host" = $host,
  "status_msg"  = $msg,
  "result"      = $result
WHERE
  {_SQL_SLICE_RELEASE_GUARD}
RETURNING s."status"
'''

# Tells whether an earlier try of the same release did commit although its response was lost: the slice is still at this
# attempt (`run_count`), is not in flight, and carries this very release stamp (`status_utc` = $now, `status_host`)
SQL_TASK_SLICE_RELEASE_CONFIRM = f'''
SELECT s."status" FROM tbl_taskslice s
WHERE
  (s."gdid" = $g_slice) AND (s."g_task" = $g_task) AND (s."run_count" = $run_count) AND
  (s."status" <> {sz.SLICE_STATUS_RUNNING}) AND (s."status_utc" = $now) AND (s."status_host" = $host)
'''

# Task-level terminal call (memory.tasks.prd.md §7.5): changes only a non-terminal task, never overwrites a terminal one
def _sql_task_terminate(status: int) -> str:
    return f'''
UPDATE tbl_task SET
  "status"      = {status},
  "status_utc"  = $now,
  "status_host" = $host,
  "status_msg"  = $msg,
  "status_data" = $data
WHERE
  ("gdid" = $gdid) AND
  ("status" IN ({sz.TASK_STATUS_CREATED}, {sz.TASK_STATUS_RUNNING}, {sz.TASK_STATUS_RETRYING}))
RETURNING "gdid"
'''

SQL_TASK_SET_BAD_REQUEST = _sql_task_terminate(sz.TASK_STATUS_BAD_REQUEST)
SQL_TASK_KILL = _sql_task_terminate(sz.TASK_STATUS_KILLED)

# Admin rerun of a FAILED slice (memory.tasks.prd.md §7.6): 500 -> 120 only for a running (100/120) MANUAL task.
# `run_count` is kept (release guard of §7.3), so the slice gets one more execution after the normal back-off
SQL_TASK_SLICE_RESET = f'''
UPDATE tbl_taskslice s SET
  "status"      = {sz.SLICE_STATUS_RETRYING},
  "status_utc"  = $now,
  "status_host" = $host,
  "status_msg"  = $msg
FROM
  tbl_task t
WHERE
  (s."gdid" = $g_slice) AND (s."g_task" = $g_task) AND (s."status" = {sz.SLICE_STATUS_FAILED}) AND
  (t."gdid" = s."g_task") AND (t."mode" = {sz.TASK_MODE_MANUAL}) AND
  (t."status" IN ({sz.TASK_STATUS_RUNNING}, {sz.TASK_STATUS_RETRYING}))
RETURNING s."gdid"
'''


def _status_msg(message: str | None) -> str | None:
    """
    Caller-supplied status message as stored in `status_msg`: characters PG can not store are escaped (they must never fail
    a release), then truncated to the column size (in this order, as escapes make the text longer)
    """
    return sanitize_storable_text(str(message))[:sz.TASK_STATUS_MSG_MAX_LEN] if message else None


def _result_snippet(result: dict) -> str:
    """Storable `<head> ... <tail>` debugging snippet of a rejected slice result; `repr` when it is not JSON serializable"""
    try:
        text = json_encode(result)
    except Exception:
        try:
            text = repr(result)
        except Exception:  # a broken __repr__ must not break the release
            text = "<unprintable>"
    n = SLICE_RESULT_SNIPPET_CHARS
    return sanitize_storable_text(text if len(text) <= 2 * n + 5 else f"{text[:n]} ... {text[-n:]}")


def _row_to(cls, row):
    """Builds a task/slice info dataclass from a DB record converting the `ctag` uuid into str"""
    data = dict(row)
    data["ctag"] = str(data["ctag"])
    return cls(**data)


def _split_acquired(row) -> TaskAcquiredSlice:
    """Splits a `SQL_TASK_SLICE_ACQUIRE` record into its slice columns and its `t_`-prefixed task columns"""
    task, slc = {}, {}
    for k, v in row.items():
        if k.startswith(_ACQ_TASK_PREFIX):
            task[k[len(_ACQ_TASK_PREFIX):]] = v
        else:
            slc[k] = v
    return TaskAcquiredSlice(task=_row_to(TaskDetailedInfo, task), slice=_row_to(TaskSliceDetailedInfo, slc))


def _is_transient_db_error(err: Exception) -> bool:
    """
    True for DB errors which may heal by retrying the same statement: connection loss/failure (08xxx), server
    shutdown/switchover (57P01 admin, 57P02 crash, 57P03 cannot connect now), a node which is read-only after a failover
    (25006), a query canceled by timeout or admin (57014), too many connections (53300) and
    network/connect timeouts (OSError incl. TimeoutError). Bad data, constraint violations, closed pool etc. are not transient
    """
    return isinstance(err, (
        asyncpg.exceptions.PostgresConnectionError,
        asyncpg.exceptions.AdminShutdownError,
        asyncpg.exceptions.CrashShutdownError,
        asyncpg.exceptions.CannotConnectNowError,
        asyncpg.exceptions.ReadOnlySQLTransactionError,
        asyncpg.exceptions.QueryCanceledError,
        asyncpg.exceptions.TooManyConnectionsError,
        OSError,
    ))


@contextmanager
def _db_guard(frm: str, entity: str = "task"):
    """
    Wraps raw asyncpg and network errors of mutex/slot/task calls into `AzosError`: bad data -> 400, e.g. constraint/check
    violations such as task args over 256 KB or slot value over 1 MB (23xxx), data exceptions (22xxx), client-side argument
    encoding errors (e.g. int out of smallint range); any other DB error and network errors (`OSError` incl. connect
    timeouts, e.g. leaked after release retries are exhausted) -> 500. `AzosError` raised inside passes through as-is.
    `entity` names the object in the error message. Not used by the TID sweep internals which leak raw errors to `_run_step`
    """
    try:
        yield
    except (asyncpg.exceptions.PostgresError, asyncpg.exceptions.InterfaceError, OSError) as cause:
        bad = isinstance(cause, (asyncpg.exceptions.DataError,
                                 asyncpg.exceptions.IntegrityConstraintViolationError,
                                 ValueError))  # client-side argument encoding error is an InterfaceError + ValueError
        raise AzosError(
            message=f"{f'Bad {entity} data' if bad else f'{entity.capitalize()} DB error'}: {cause.__class__.__name__}: {cause}",
            topic="sgamemory",
            frm=frm,
            src=400 if bad else 500,
        ) from cause

#endregion


#region *** TASK INVARIANT (TID) ***

# Phase 1: reaps abandoned slices (worker died while holding the slice) using the same atomic 120/500 classification
# as `task_slice_release_failed`. Row-locks ONLY slice rows with SKIP LOCKED. The guard `status = 100` protects from late releases.
# cand = Candidates CTE
SQL_TID_REAP_SLICES = f'''
WITH cand AS (
  SELECT
    s."gdid"
  FROM
    tbl_taskslice s JOIN tbl_task t ON t."gdid" = s."g_task"
  WHERE
    s."status" = {sz.SLICE_STATUS_RUNNING} AND s."start_utc" < $now::timestamp - t."slice_timeout_sec" * interval '1 second'
  ORDER BY
    s."gdid"
  LIMIT $batch
  FOR UPDATE OF s SKIP LOCKED
)
UPDATE tbl_taskslice s SET
  "status"      = CASE WHEN s."run_count" <= t."retry_limit" THEN {sz.SLICE_STATUS_RETRYING} ELSE {sz.SLICE_STATUS_FAILED} END,
  "status_utc"  = $now,
  "status_host" = $host,
  "status_msg"  = 'abandoned',
  "result"      = '{{"error": {{"type": "SliceTimeout", "msg": "abandoned: slice timeout"}}}}'::jsonb
FROM
  cand c, tbl_task t
WHERE
  (s."gdid" = c."gdid") AND
  (t."gdid" = s."g_task") AND
  (s."status" = {sz.SLICE_STATUS_RUNNING})
'''

# Phase 2: a page of non-terminal tasks (keyset by gdid, served by `idx_task_active`) with slice aggregates
# and antecedent status (NULL when there is no antecedent or it does not exist - told apart by g_antecedent).
# `ant_inflight` = the antecedent still has slices held by workers (100), which may be so even when it is already terminal
# (autofail/kill/bad request do not stop them). Only 100 counts: 0/120 slices of a terminal task are never acquired again.
# Lock-free read (no FOR UPDATE): tasks that do not change write nothing (no WAL); concurrent stamps are made safe
# by the `status = $observed` guard of `SQL_TID_STAMP_TASK` (memory.tasks.prd.md §6.3).
# No DB clock: `now` is evaluated in Python from `Ambient.utc_now()`.
SQL_TID_TASK_PAGE = f'''
SELECT
  t."gdid", t."ctag", t."status", t."mode", t."sd_utc", t."ed_utc",
  t."g_antecedent", t."antecedent_success", an."status" AS "ant_status",
  EXISTS (
    SELECT 1 FROM tbl_taskslice ans WHERE (ans."g_task" = t."g_antecedent") AND (ans."status" = {sz.SLICE_STATUS_RUNNING})
  ) AS "ant_inflight",
  ag."n", ag."s", ag."f", ag."r", ag."x", ag."c", ag."rc"
FROM
  tbl_task t
    LEFT JOIN
      tbl_task an ON an."gdid" = t."g_antecedent"
CROSS JOIN LATERAL (
  SELECT count(*) AS "n",
         count(*) FILTER (WHERE "status" = {sz.SLICE_STATUS_SUCCEEDED}) AS "s",
         count(*) FILTER (WHERE "status" = {sz.SLICE_STATUS_FAILED}) AS "f",
         count(*) FILTER (WHERE "status" = {sz.SLICE_STATUS_RETRYING}) AS "r",
         count(*) FILTER (WHERE "status" = {sz.SLICE_STATUS_RUNNING}) AS "x",
         count(*) FILTER (WHERE "status" = {sz.SLICE_STATUS_CREATED}) AS "c",
         coalesce(max("run_count"), 0) AS "rc"
  FROM tbl_taskslice WHERE "g_task" = t."gdid"
) ag
WHERE
  (t."gdid" > $cursor) AND (t."status" IN ({sz.TASK_STATUS_CREATED}, {sz.TASK_STATUS_RUNNING}, {sz.TASK_STATUS_RETRYING}))
ORDER BY
  t."gdid"
LIMIT $batch
'''

# Stamps the task status. The `status = $observed` guard never overwrites concurrent kill/bad-request/other writers,
# and of two sweeps stamping the same task only the first wins (task statuses only move forward, so no ABA).
SQL_TID_STAMP_TASK = '''
UPDATE tbl_task
SET
 "status" = $status, "status_utc" = $now, "status_host" = $host, "status_msg" = $msg
WHERE
 ("gdid" = $gdid) AND ("status" = $observed)
'''


@dataclass(frozen=True, slots=True)
class TaskStamp:
    """Result of task invariant evaluation: a target status, short message and the id of the PRD rule that fired"""
    status: int
    msg: str
    rule: str


def evaluate_task(*, status: int, mode: int, now: datetime, sd_utc: datetime, ed_utc: datetime,
                  has_antecedent: bool, ant_status: int | None, ant_inflight: bool, antecedent_success: bool,
                  n: int, s: int, f: int, r: int, x: int, rc: int, grace: timedelta) -> TaskStamp | None:
    """
    Pure, total function of (task, slice aggregates, antecedent, now) -> new task status or None for "no change".
    Implements rules R-NEW-* and R-RUN-* of memory.tasks.prd.md §4. Applies first matching rule; never returns the
    current status (no-op suppression R-G3) and never touches terminal tasks (R-G1).
    """
    if status == sz.TASK_STATUS_CREATED:
        if n == 0: return TaskStamp(sz.TASK_STATUS_BAD_REQUEST, "no slices", "R-NEW-1")
        if now >= ed_utc: return TaskStamp(sz.TASK_STATUS_STALE, "expired before start", "R-NEW-2")
        if has_antecedent:
            if ant_status is None: return TaskStamp(sz.TASK_STATUS_STALE, "antecedent missing", "R-NEW-3")
            if ant_status in (sz.TASK_STATUS_CREATED, sz.TASK_STATUS_RUNNING, sz.TASK_STATUS_RETRYING): return None  # R-NEW-5 wait
            if antecedent_success and ant_status != sz.TASK_STATUS_SUCCEEDED:
                return TaskStamp(sz.TASK_STATUS_STALE, "antecedent outcome", "R-NEW-4")
            if ant_inflight: return None  # R-NEW-5 wait: antecedent is terminal but workers still execute its slices
        if now < sd_utc: return None  # R-NEW-6
        return TaskStamp(sz.TASK_STATUS_RUNNING, "started", "R-NEW-7")

    if status in (sz.TASK_STATUS_RUNNING, sz.TASK_STATUS_RETRYING):
        if n == 0: return TaskStamp(sz.TASK_STATUS_BAD_REQUEST, "no slices", "R-RUN-1")
        if s == n: return TaskStamp(sz.TASK_STATUS_SUCCEEDED, "all slices ok", "R-RUN-2")
        if mode == sz.TASK_MODE_AUTOFAIL and f > 0: return TaskStamp(sz.TASK_STATUS_FAILED, "slice failed", "R-RUN-3")
        if now >= ed_utc + grace and x == 0 and f == 0: return TaskStamp(sz.TASK_STATUS_STALE, "expired while running", "R-RUN-4")
        if status == sz.TASK_STATUS_RUNNING and (r > 0 or f > 0 or rc > 1):
            return TaskStamp(sz.TASK_STATUS_RETRYING, "retries/failures", "R-RUN-5")

    return None  # R-RUN-6 / terminal

#endregion


class PgSGAMemory(SGAMemory):
    """
    Provides SGA memory implementation based on PG SQL backing store which keeps memory structures
    such as: tasks, slices, mutexes and completion slots in RDBMS tables in PG SQL database
    """

    def __init__(self, chassis: AppChassis, director: AppComponent | None , config: Descriptor) -> None:
        super().__init__(chassis, director, config)
        self._pgc: PgConnector | None = None
        self._gdid: GDIDGenerator | None = None
        self._mutex_list_xlat = PgASTXlat(MUTEX_LIST_ALLOWED_FIELDS)
        self._slot_list_xlat = PgASTXlat(SLOT_LIST_ALLOWED_FIELDS)
        self._task_list_xlat = PgASTXlat(TASK_LIST_ALLOWED_FIELDS)
        # Slice retry back-off (memory.tasks.prd.md §5.2, §8)
        self._slice_backoff_base_sec = max(0.0, config.as_float('slice_backoff_base_sec') or 5.0)
        self._slice_backoff_cap_sec  = max(self._slice_backoff_base_sec, config.as_float('slice_backoff_cap_sec') or 300.0)
        # TID config (memory.tasks.prd.md §8)
        self._tid_batch_size       = min(1000, max(1, config.as_int('tid_batch_size') or 200))
        self._tid_grace            = timedelta(seconds=max(0.0, config.as_float('tid_expiry_grace_sec') or 60.0))
        self._tid_statement_ms     = max(100, config.as_int('tid_statement_timeout_ms') or 10000)
        self._tid_lease_sec        = min(TID_LEASE_MAX_SEC, max(TID_LEASE_MIN_SEC, config.as_float('tid_lease_sec') or TID_LEASE_MIN_SEC))
        # Acquire spread (see SQL_TASK_SLICE_ACQUIRE): window of best-priority tasks workers rotate over, 1 = off.
        # The rotation counter is phase-shifted by the process instance id so that processes do not move in lockstep
        self._task_acquire_spread  = min(TASK_ACQUIRE_SPREAD_MAX, max(1, config.as_int('task_acquire_spread') or TASK_ACQUIRE_SPREAD_DFLT))
        self._task_acquire_skip    = int(chassis.instance_id, 16) % self._task_acquire_spread
        # Total time budget of retrying a slice release on transient DB errors (failover etc.), 0 = no retries
        budget = config.as_float('acquired_task_release_budget')
        self._release_budget_sec   = min(RELEASE_BUDGET_MAX_SEC, max(0.0, RELEASE_BUDGET_DFLT_SEC if budget is None else budget))

    @override
    async def __aenter__(self) -> IAsyncDaemonControl:
        # Lazy link module dependencies using service location
        self._pgc = self.chassis.deps.get(PgConnector)
        self._gdid = self.chassis.deps.get(GDIDGenerator)
        return await super().__aenter__()

    @override
    async def __aexit__(self, exc_type, exc_val, exc_tb) -> None:
        await super().__aexit__(exc_type, exc_val, exc_tb)
        self._pgc = None
        self._gdid = None

    @override
    def _is_permanent_error(self, err: Exception) -> bool:
        # 42xxx: malformed SQL, undefined table/column, insufficient privilege; 28xxx: bad credentials
        return super()._is_permanent_error(err) or isinstance(err, (
            asyncpg.exceptions.SyntaxOrAccessError,
            asyncpg.exceptions.InvalidAuthorizationSpecificationError,
        ))

    #region *** MUTEX ***
    @override
    async def mutex_list(self, filter: Filter) -> list[MutexInfo]:
        """
        Returns a page of mutexes optionally filtered by `filter.where` (AST expression limited to
        `gdid`, `owner_app`, `owner_cmp`, `ns`, `key` columns). Results are ordered by `filter.order`
        (`field1 asc, field2 desc`) or by `gdid` if not specified. Raises `AzosError` with 422 status
        if `filter.order` references fields not in the allowed list.
        Returns an empty list if the system can not read mutexes now.
        """
        if not self.is_daemon_active or self._pgc is None:
            return []

        where_sql, params = "", []
        # Only build a WHERE clause when the caller supplied a filter expression; the translator turns the
        # AST string into parameterized SQL (restricted to allowed fields) and returns the bind params
        if filter.where:
            where_clause, params = self._mutex_list_xlat.from_string(filter.where)
            where_sql = f" WHERE {where_clause}"

        order_sql = self._mutex_list_xlat.from_order_string(filter.order) or MUTEX_LIST_DEFAULT_ORDER

        sql = (f"{SQL_MUTEX_LIST}{where_sql} ORDER BY {order_sql}"
               f" LIMIT ${len(params) + 1} OFFSET ${len(params) + 2}")

        with _db_guard("mutex_list", "mutex"):
            async with self._pgc.get_connection(SGA_MEMORY_POOL_NAME) as conn:
                rows = await conn.fetch(sql, *params, filter.paging_limit, filter.paging_offset)

        return [MutexInfo(**row) for row in rows]


    @override
    async def mutex_set(self, args: MutexSetArgs) -> MutexHandle | None:
        """
        Sets the mutex or throws if the mutex is already set by another process.
        The mutex is auto-released after the timeout expires, so you must call `mutex_release` to release it
        early if you are done with it.
        None is returned if the system can not set mutexes now, e.g. shutting down
        """
        if not self.is_daemon_active or self._pgc is None or self._gdid is None:
            return None

        set_utc = Ambient.utc_now()
        end_utc = set_utc + timedelta(seconds=args.timeout)

        gdid = self._gdid.generate("sga::tbl_mutex")

        with _db_guard("mutex_set", "mutex"):
            try:
                # pg connection stores prepared statements automatically
                async with self._pgc.get_connection(SGA_MEMORY_POOL_NAME) as conn:
                    await conn.execute(
                        *bind(
                            SQL_MUTEX_SET,
                            gdid=gdid,
                            owner_app=args.owner_app,
                            owner_cmp=args.owner_cmp,
                            set_host=self.chassis.host[:sz.HOST_MAX_LEN],
                            set_utc=set_utc,
                            set_actor=Ambient.get_user().name[:sz.ENTITY_ID_MAX_LEN],
                            set_origin=self.chassis.origin,
                            end_utc=end_utc,
                            description=args.description,
                            ns=args.ns,
                            key=args.key,
                            value=args.value,
                        ),
                    )
            except asyncpg.exceptions.UniqueViolationError as cause:
                raise AzosError(
                    message=f"Mutex violation: ns=`{args.ns}` key=`{args.key}`",
                    topic="sgamemory",
                    frm=f"mutex_set(ns=`{args.ns}`, key=`{args.key}`)",
                    src=429,
                ) from cause

        return MutexHandle(g_mutex=gdid)

    @override
    async def mutex_release(self, handle: MutexHandle) -> bool | None:
        """
        Releases the mutex. True if it was released, False if not found/already released, None if the memory is closed.
        Like slice release, this does not require an active daemon (only a live connector), so that mutexes held during
        shutdown (e.g. by a TID sweep in progress) are given back at once instead of lingering until they expire
        """
        if self._pgc is None:
            return None

        with _db_guard("mutex_release", "mutex"):
            async with self._pgc.get_connection(SGA_MEMORY_POOL_NAME) as conn:
                was = await conn.fetchval(*bind(SQL_MUTEX_RELEASE, gdid=handle.g_mutex))

        return was is not None

    @override
    async def drop_expired_mutexes(self):
        """Drops all mutexes that reached past EOL and never released"""
        if not self.is_daemon_active or self._pgc is None:
            return

        started = perf_counter()
        async with self._pgc.get_connection(SGA_MEMORY_POOL_NAME) as conn:
            count = await conn.fetchval(*bind(SQL_MUTEX_DROP_EXPIRED, now=Ambient.utc_now()))
        elapsed_ms = (perf_counter() - started) * 1000

        if count:
            self._log.info(f"Dropped {count} expired mutexes in {elapsed_ms:.2f} ms")

    #endregion

    #region *** SLOTS ***

    @override
    async def ram_slot_list(self, filter: Filter) -> list[RamSlotInfo]:
        """
        Returns a page of RAM slots optionally filtered by `filter.where` (AST expression limited to
        `gdid`, `set_app`, `set_cmp`, `ns`, `key` columns). Results are ordered by `filter.order`
        (`field1 asc, field2 desc`) or by `gdid` if not specified. Raises `AzosError` with 422 status
        if `filter.order` references fields not in the allowed list.
        Slot values are not returned, only their size in bytes (`value_size`).
        Returns an empty list if the system can not read slots now.
        """
        if not self.is_daemon_active or self._pgc is None:
            return []

        where_sql, params = "", []
        # Only build a WHERE clause when the caller supplied a filter expression; the translator turns the
        # AST string into parameterized SQL (restricted to allowed fields) and returns the bind params
        if filter.where:
            where_clause, params = self._slot_list_xlat.from_string(filter.where)
            where_sql = f" WHERE {where_clause}"

        order_sql = self._slot_list_xlat.from_order_string(filter.order) or SLOT_LIST_DEFAULT_ORDER

        sql = (f"{SQL_SLOT_LIST}{where_sql} ORDER BY {order_sql}"
               f" LIMIT ${len(params) + 1} OFFSET ${len(params) + 2}")

        with _db_guard("ram_slot_list", "slot"):
            async with self._pgc.get_connection(SGA_MEMORY_POOL_NAME) as conn:
                rows = await conn.fetch(sql, *params, filter.paging_limit, filter.paging_offset)

        return [RamSlotInfo(**row) for row in rows]


    @override
    async def ram_slot_set(self, args: RamSlotSetArgs) -> RamSlotData | None:
        """
        Sets the RAM slot record, replacing any existing [ns, key] value (last-wins).
        Unlike mutex, the slot does not have to auto-expire: when `timeout` is None the slot
        persists until explicitly deleted via `ram_slot_delete`.
        None is returned if the system can not set slots now, e.g. shutting down.
        """
        if not self.is_daemon_active or self._pgc is None or self._gdid is None:
            return None

        set_utc = Ambient.utc_now()
        end_utc = set_utc + timedelta(seconds=args.timeout) if args.timeout is not None else None

        gdid = self._gdid.generate("sga::tbl_slot")

        # The value size is bounded by the DB check `chk_slot_value_max_1mb`; `_db_guard` maps its violation to 400
        with _db_guard("ram_slot_set", "slot"):
            async with self._pgc.get_connection(SGA_MEMORY_POOL_NAME) as conn:
                await conn.execute(
                    *bind(
                        SQL_SLOT_SET,
                        gdid=gdid,
                        set_app=self.chassis.app[:sz.APP_NAME_MAX_LEN],
                        set_cmp=args.component,
                        set_host=self.chassis.host[:sz.HOST_MAX_LEN],
                        set_utc=set_utc,
                        set_actor=Ambient.get_user().name[:sz.ENTITY_ID_MAX_LEN],
                        set_origin=self.chassis.origin,
                        end_utc=end_utc,
                        description=args.description,
                        ns=args.ns,
                        key=args.key,
                        value=args.value,
                    ),
                )

        return RamSlotData(
            gdid=gdid,
            ns=args.ns,
            key=args.key,
            value=args.value,
            component=args.component,
            description=args.description,
            timeout=args.timeout,
        )

    @override
    async def ram_slot_get(self, args: RamSlotGetArgs) -> RamSlotData | None:
        """
        Gets the RAM slot record by [ns, key]. Returns None if the slot does not exist
        or has already expired. When `args.gdid` is set (non-zero), also returns None if the slot
        was replaced since (its current gdid differs).
        Raises `AzosError(src=503)` when the memory is not active (not started or shutting down): whether the slot exists is
        then unknown, and None would wrongly mean that it does not.
        """
        if not self.is_daemon_active or self._pgc is None:
            raise AzosError(
                message="SGA memory is not active: can not read slots",
                topic="sgamemory",
                frm=f"ram_slot_get(ns=`{args.ns}`, key=`{args.key}`)",
                src=503,
                status_code=503,
            )

        now = Ambient.utc_now()
        with _db_guard("ram_slot_get", "slot"):
            async with self._pgc.get_connection(SGA_MEMORY_POOL_NAME) as conn:
                row = await conn.fetchrow(*bind(SQL_SLOT_GET, ns=args.ns, key=args.key, gdid=args.gdid or 0, now=now))

        if row is None:
            return None

        end_utc = row["end_utc"]
        timeout = (end_utc - now).total_seconds() if end_utc is not None else None

        return RamSlotData(
            gdid=row["gdid"],
            ns=row["ns"],
            key=row["key"],
            value=row["value"],
            component=row["set_cmp"],
            description=row["description"],
            timeout=timeout,
        )

    @override
    async def ram_slot_delete(self, args: RamSlotGetArgs) -> bool:
        """
        Deletes the RAM slot record by [ns, key] regardless of expiry. Returns True if deleted, False if not found.
        When `args.gdid` is set (non-zero), deletes only that exact version: a slot replaced since is kept (False).
        """
        if not self.is_daemon_active or self._pgc is None:
            return False

        with _db_guard("ram_slot_delete", "slot"):
            async with self._pgc.get_connection(SGA_MEMORY_POOL_NAME) as conn:
                was = await conn.fetchval(*bind(SQL_SLOT_DELETE, ns=args.ns, key=args.key, gdid=args.gdid or 0))

        return was is not None

    @override
    async def drop_expired_slots(self):
        """Drops all slots that reached past EOL and never deleted"""
        if not self.is_daemon_active or self._pgc is None:
            return

        started = perf_counter()
        async with self._pgc.get_connection(SGA_MEMORY_POOL_NAME) as conn:
            count = await conn.fetchval(*bind(SQL_SLOT_DROP_EXPIRED, now=Ambient.utc_now()))
        elapsed_ms = (perf_counter() - started) * 1000

        if count:
            self._log.info(f"Dropped {count} expired slots in {elapsed_ms:.2f} ms")

    #endregion

    #region *** TASKS ***
    @override
    async def ensure_task_invariants(self):
        """
        TID: one full sweep (phase 1 reaps abandoned slices, phase 2 stamps task statuses from slice state) run by
        at most one process at a time: the sweep runs under the SGA mutex [TID_MUTEX_NS, TID_MUTEX_KEY] which is released
        right after. A process that finds the mutex taken (429) skips this cycle. The mutex timeout `tid_lease_sec` only
        frees it when the holder crashes mid-sweep. Mutexes are advisory: should two sweeps ever overlap (e.g. a lost
        mutex on failover) both stay correct as every stamp is guarded by the observed status. See memory.tasks.prd.md §6.
        Errors leak to `_run_step`: an aborted sweep is safe as every batch is its own transaction.
        """
        if not self.is_daemon_active or self._pgc is None: return

        try:
            mutex = await self.mutex_set(MutexSetArgs(
                owner_app=self.chassis.app[:sz.APP_NAME_MAX_LEN],
                owner_cmp=TID_MUTEX_OWNER_CMP,
                ns=TID_MUTEX_NS,
                key=TID_MUTEX_KEY,
                value=f"{self.chassis.host}/{self.chassis.instance_id}"[:sz.MUTEX_VALUE_MAX_LEN],
                timeout=self._tid_lease_sec,
                description="TID sweep"))
        except AzosError as err:
            if err.src == 429: return  # another process is sweeping now
            raise

        if mutex is None: return  # can not set mutexes now, e.g. shutting down

        try:
            await self._tid_sweep()
        finally:
            await self.mutex_release(mutex)

    async def _tid_sweep(self) -> None:
        """
        One full TID sweep: phase 1 reaps abandoned slices batch by batch, then phase 2 stamps all live tasks
        page by page (keyset by gdid from 0), each batch/page in its own short transaction. Stops early on shutdown
        """
        started = perf_counter()

        reaped = 0
        while self.is_daemon_active:
            got = await self._tid_reap_slices()
            reaped += got
            if got < self._tid_batch_size: break

        examined, cursor = 0, 0
        stamped: dict[int, int] = {}
        while self.is_daemon_active:
            got, cursor = await self._tid_stamp_page(cursor, stamped)
            examined += got
            if got < self._tid_batch_size: break

        elapsed_ms = (perf_counter() - started) * 1000
        if examined or reaped or stamped:
            self._log.info(f"TID sweep: examined={examined} stamped={stamped} reaped={reaped} in {elapsed_ms:.2f} ms")

    async def _tid_reap_slices(self) -> int:
        """Phase 1: fails/retries one bounded batch of abandoned in-flight slices; returns the count reaped"""
        assert self._pgc is not None
        host = self.chassis.host[:sz.HOST_MAX_LEN]
        now = Ambient.utc_now()
        async with self._pgc.get_connection(SGA_MEMORY_POOL_NAME) as conn:
            async with conn.transaction():
                await conn.execute(f"SET LOCAL statement_timeout = {int(self._tid_statement_ms)}")
                rows = await conn.fetch(*bind(SQL_TID_REAP_SLICES + ' RETURNING s."gdid", s."g_task", s."status"',
                                              now=now, host=host, batch=self._tid_batch_size))
        for row in rows:
            self._log.info(f"TID reaped abandoned slice {row['gdid']} of task {row['g_task']} -> {row['status']}")
        return len(rows)

    async def _tid_stamp_page(self, cursor: int, stamped: dict[int, int]) -> tuple[int, int]:
        """
        Phase 2: evaluates and stamps one page of tasks after `cursor` (gdid) in one short transaction.
        Returns the page size and the next cursor (a size below the batch size means the end of the key space).
        """
        assert self._pgc is not None
        host = self.chassis.host[:sz.HOST_MAX_LEN]
        now = Ambient.utc_now()  # one `now` per batch: used both to evaluate and to stamp
        async with self._pgc.get_connection(SGA_MEMORY_POOL_NAME) as conn:
            async with conn.transaction():
                await conn.execute(f"SET LOCAL statement_timeout = {int(self._tid_statement_ms)}")
                rows = await conn.fetch(*bind(SQL_TID_TASK_PAGE, cursor=cursor, batch=self._tid_batch_size))
                for row in rows:
                    verdict = evaluate_task(
                        status=row["status"], mode=row["mode"], now=now,
                        sd_utc=row["sd_utc"], ed_utc=row["ed_utc"],
                        has_antecedent=row["g_antecedent"] is not None, ant_status=row["ant_status"],
                        ant_inflight=row["ant_inflight"],
                        antecedent_success=row["antecedent_success"],
                        n=row["n"], s=row["s"], f=row["f"], r=row["r"], x=row["x"], rc=row["rc"],
                        grace=self._tid_grace)
                    if verdict is None: continue

                    res = await conn.execute(*bind(
                        SQL_TID_STAMP_TASK, gdid=row["gdid"], observed=row["status"], status=verdict.status,
                        now=now, host=host, msg=verdict.msg[:sz.TASK_STATUS_MSG_MAX_LEN]))
                    if res != "UPDATE 1": continue  # lost the race to kill/bad-request: whoever commits first wins

                    stamped[verdict.status] = stamped.get(verdict.status, 0) + 1
                    self._log.info(
                        f"TID task {row['gdid']} ctag={row['ctag']} {row['status']}->{verdict.status} "
                        f"[{verdict.rule}] `{verdict.msg}` N={row['n']} S={row['s']} F={row['f']} "
                        f"R={row['r']} X={row['x']} C={row['c']}")

        return len(rows), (rows[-1]["gdid"] if rows else cursor)

    @override
    async def task_list(self, filter: Filter) -> list[TaskInfo]:
        """
        Returns a page of tasks optionally filtered by `filter.where` (AST expression limited to DB columns
        `gdid`, `ctag`, `app`, `cmp`, `nice`, `status`, `g_antecedent`, `principal_id`, `target_id`, `crt_app`, `crt_cmp`).
        Results are ordered by `filter.order` (`field1 asc, field2 desc`) or by `gdid` if not specified.
        Raises `AzosError` with 422 status if `filter.order` references fields not in the allowed list.
        Task args are not returned, only `args_snippet`. Returns an empty list if the system can not read tasks now.
        """
        if not self.is_daemon_active or self._pgc is None:
            return []

        where_sql, params = "", []
        if filter.where:
            where_clause, params = self._task_list_xlat.from_string(filter.where)
            where_sql = f" WHERE {where_clause}"

        order_sql = self._task_list_xlat.from_order_string(filter.order) or TASK_LIST_DEFAULT_ORDER

        sql = (f"{SQL_TASK_LIST}{where_sql} ORDER BY {order_sql}"
               f" LIMIT ${len(params) + 1} OFFSET ${len(params) + 2}")

        with _db_guard("task_list"):
            async with self._pgc.get_connection(SGA_MEMORY_POOL_NAME) as conn:
                rows = await conn.fetch(sql, *params, filter.paging_limit, filter.paging_offset)

        return [_row_to(TaskInfo, row) for row in rows]

    @override
    async def task_info(self, handle: TaskHandle, details: bool = False) -> TaskInfo | TaskDetailedInfo | None:
        """
        Returns task information by handle `g_task`, or None if not found.
        With `details` returns `TaskDetailedInfo` including args, status data and creator info.
        """
        if not self.is_daemon_active or self._pgc is None:
            return None

        sql = SQL_TASK_INFO_DETAILED if details else SQL_TASK_INFO
        with _db_guard("task_info"):
            async with self._pgc.get_connection(SGA_MEMORY_POOL_NAME) as conn:
                row = await conn.fetchrow(*bind(sql, gdid=handle.g_task))

        if row is None:
            return None

        return _row_to(TaskDetailedInfo if details else TaskInfo, row)

    @override
    async def task_slice_list(self, handle: TaskHandle) -> list[TaskSliceInfo] | None:
        """
        Returns all slices of the task in `seq` order, or None if the task is not found (or the system can not read tasks now)
        """
        if not self.is_daemon_active or self._pgc is None:
            return None

        with _db_guard("task_slice_list"):
            async with self._pgc.get_connection(SGA_MEMORY_POOL_NAME) as conn:
                rows = await conn.fetch(*bind(SQL_TASK_SLICE_LIST, g_task=handle.g_task))
                # A task always has slices (§5.4), so an empty result normally means "no such task", but check to be exact
                if not rows:
                    exists = await conn.fetchval(*bind(SQL_TASK_EXISTS, gdid=handle.g_task))
                    return [] if exists else None

        return [_row_to(TaskSliceInfo, row) for row in rows]

    @override
    async def task_slice_info(self, handle: TaskSliceHandle, details: bool = False) -> TaskSliceInfo | TaskSliceDetailedInfo | None:
        """
        Returns task slice information by handle (`g_slice` of task `g_task`), or None if not found.
        With `details` returns `TaskSliceDetailedInfo` including slice args and result.
        """
        if not self.is_daemon_active or self._pgc is None:
            return None

        sql = SQL_TASK_SLICE_INFO_DETAILED if details else SQL_TASK_SLICE_INFO
        with _db_guard("task_slice_info"):
            async with self._pgc.get_connection(SGA_MEMORY_POOL_NAME) as conn:
                row = await conn.fetchrow(*bind(sql, g_slice=handle.g_slice, g_task=handle.g_task))

        if row is None:
            return None

        return _row_to(TaskSliceDetailedInfo if details else TaskSliceInfo, row)

    @override
    async def task_create(self, args: TaskCreateArgs) -> TaskHandle | None:
        """
        Inserts the task in CREATED status (0) and all its slices (status 0, `seq` = 0..N-1) in one transaction
        (memory.tasks.prd.md §5.4). The TID moves the task into RUNNING once its start date/antecedent allow.
        Raises `AzosError(src=409)` if a task with this `ctag` already exists; a racing create of the same `ctag` waits for the
        other transaction and then fails or succeeds depending on its outcome.
        Returns None if the system can not create tasks now, e.g. shutting down.
        """
        if not self.is_daemon_active or self._pgc is None or self._gdid is None:
            return None

        now = Ambient.utc_now()
        host = self.chassis.host[:sz.HOST_MAX_LEN]
        g_task = self._gdid.generate("sga::tbl_task")

        task_stmt = bind(
            SQL_TASK_INSERT,
            gdid=g_task,
            ctag=args.ctag,
            title=args.title,
            app=args.app,
            cmp=args.component,
            nice=args.nice,
            sd_utc=args.start_utc,
            ed_utc=args.end_utc,
            mode=args.mode,
            retry_limit=args.retry_limit,
            slice_timeout_sec=args.slice_timeout_sec,
            g_antecedent=args.g_antecedent,
            antecedent_success=args.antecedent_success,
            principal_id=args.principal_id,
            host=host,
            status_msg=args.status_msg,
            now=now,
            target_id=args.target_id or "",
            args=args.args,
            crt_app=self.chassis.app[:sz.APP_NAME_MAX_LEN],
            crt_cmp=args.create_component,
            crt_actor=Ambient.get_user().name[:sz.ENTITY_ID_MAX_LEN],
            crt_origin=self.chassis.origin,
        )

        slice_stmts = [
            bind(
                SQL_TASK_SLICE_INSERT,
                gdid=self._gdid.generate("sga::tbl_taskslice"),
                g_task=g_task,
                seq=seq,
                title=slc.title,
                host=host,
                now=now,
                args=slc.args,
            )
            for seq, slc in enumerate(args.slices)
        ]

        with _db_guard("task_create"):
            try:
                async with self._pgc.get_connection(SGA_MEMORY_POOL_NAME) as conn:
                    async with conn.transaction():
                        await conn.execute(*task_stmt)
                        # all slice statements share the same compiled SQL text, only args differ
                        await conn.executemany(slice_stmts[0][0], [stmt[1:] for stmt in slice_stmts])
            except asyncpg.exceptions.UniqueViolationError as cause:
                if cause.constraint_name != TASK_CTAG_CONSTRAINT: raise  # type: ignore
                raise AzosError(
                    message=f"Task with ctag=`{args.ctag}` already exists",
                    topic="sgamemory",
                    frm=f"task_create(ctag=`{args.ctag}`)",
                    src=409,
                    status_code=409,
                ) from cause

        self._log.info(f"Created task {g_task} ctag={args.ctag} `{args.title}` for {args.app}:{args.component} "
                       f"with {len(slice_stmts)} slice(s)")
        return TaskHandle(g_task=g_task, ctag=str(args.ctag))

    def _next_acquire_skip(self) -> int:
        """Returns the acquire spread skip for this call and advances the per-process rotation 0..spread-1"""
        skip = self._task_acquire_skip
        self._task_acquire_skip = (skip + 1) % self._task_acquire_spread
        return skip

    @override
    async def task_slice_acquire(self, app: str, component: str) -> TaskAcquiredSlice | None:
        """
        Acquires one pending slice for app:component per memory.tasks.prd.md §7.1 (non-blocking, `FOR UPDATE SKIP LOCKED`),
        setting it into status 100 and incrementing its `run_count`. Returns None if there is nothing to do
        or the system can not acquire now. One statement (one round trip) both acquires the slice and returns its task
        details, so a failure rolls the acquire back instead of leaving an orphaned in-flight slice
        """
        if not self.is_daemon_active or self._pgc is None:
            return None

        now = Ambient.utc_now()
        host = self.chassis.host[:sz.HOST_MAX_LEN]
        with _db_guard("task_slice_acquire"):
            async with self._pgc.get_connection(SGA_MEMORY_POOL_NAME) as conn:
                row = await conn.fetchrow(*bind(
                    SQL_TASK_SLICE_ACQUIRE, app=app, cmp=component, now=now, host=host,
                    bo_base=self._slice_backoff_base_sec, bo_cap=self._slice_backoff_cap_sec,
                    spread=self._task_acquire_spread, skip=self._next_acquire_skip()))

        return _split_acquired(row) if row is not None else None

    @override
    async def task_slice_release_failed(self, acquired: TaskAcquiredSlice, message: str, error: Exception) -> int | None:
        """
        Releases the acquired slice as failed: RETRYING (120) if retries remain, otherwise FAILED (500), decided atomically
        (memory.tasks.prd.md §5.1). The error is stored in the slice `result` as `{"error": dump_error_into_dict(error)}`
        (structured, full disclosure, size limited).
        Returns that status; a release of an attempt which is no longer current is logged and dropped returning None (§7.3).
        Unlike other calls this one does not require an active daemon (only a live connector), so that slices
        finishing during shutdown are not left to the abandoned slice reaper
        """
        if self._pgc is None:
            return None

        result = {"error": dump_error_into_dict(error, dump_level=100) if error is not None else None}
        return await self._task_slice_release(SQL_TASK_SLICE_RELEASE_FAILED, acquired, message, result)

    @override
    async def task_slice_release_success(self, acquired: TaskAcquiredSlice, message: str, result: dict | None) -> int | None:
        """
        Releases the acquired slice as SUCCEEDED (200, final) storing optional `result`, returns that status.
        A release of an attempt which is no longer current is logged and dropped returning None (memory.tasks.prd.md §7.3).
        Unlike other calls this one does not require an active daemon (only a live connector), so that slices
        finishing during shutdown are not left to the abandoned slice reaper.

        A `result` which the DB can not store is an implementation bug of the slice code, nothing to retry: it is over the
        size limit, not JSON serializable, or has NaN/Infinity, NUL or lone surrogate characters. The result is never altered
        silently: clean such text up front with `azos.utils.sanitize_storable_text`. The slice is
        FAILED (500) permanently storing `{"error": {...}, "snippet": "<head> ... <tail>"}` and `AzosError` 500 is raised.
        The slice executor should log it as CRITICAL correlated by the task ctag and move on (see `TaskDaemon`), e.g.::

            log = LogStrand("slice-executor", rel=str(acquired.task.ctag))
            except AzosError as err:
                log.critical(f"Slice {acquired.slice.gdid} failed permanently", exc_info=err,
                             extra={"g_task": acquired.task.gdid, "g_slice": acquired.slice.gdid,
                                    "error": dump_error_into_dict(err)})
        """
        if self._pgc is None:
            return None

        try:
            return await self._task_slice_release(SQL_TASK_SLICE_RELEASE_SUCCESS, acquired, message, result)
        except AzosError as err:
            if err.src != 400 or result is None: raise  # not a data error, or the result is not to blame

            cause = err.__cause__
            too_large = (isinstance(cause, asyncpg.exceptions.CheckViolationError) and
                         cause.constraint_name == SLICE_RESULT_MAXSIZE_CONSTRAINT)  # type: ignore
            slc = acquired.slice
            fail = AzosError(
                message=f"Slice {slc.gdid} run #{slc.run_count} of task {slc.g_task} result "
                        f"{'is over the size limit' if too_large else 'can not be stored'}: slice FAILED permanently",
                topic="sgamemory", frm="task_slice_release_success", src=500)
            fail.__cause__ = cause
            status = await self._task_slice_release(
                SQL_TASK_SLICE_RELEASE_FAILED_PERMANENTLY, acquired, "result too large" if too_large else "invalid result",
                {"error": dump_error_into_dict(fail, dump_level=100), "snippet": _result_snippet(result)})
            if status is None: return None  # stale: the slice was not failed by this call
            raise fail from cause

    async def _task_slice_release(self, sql: str, acquired: TaskAcquiredSlice, message: str, result: dict | None) -> int | None:
        """
        Executes a guarded slice release statement returning the resulting slice status, None = stale.
        Logs only retries and a dropped stale release (see below).
        Transient DB errors (see `_is_transient_db_error`: connection loss, failover/switchover, server shutdown etc.) are retried with
        additive back-off (`RELEASE_RETRY_DELAYS_SEC` + jitter) within `acquired_task_release_budget` seconds, then the last
        error leaks. Retrying is idempotent: the release guard (status 100 AND run_count) turns a retry of an attempt which
        did commit (response lost) or which is no longer current into a no-op. The two are told apart by
        `SQL_TASK_SLICE_RELEASE_CONFIRM`: the former returns its committed status, the latter is logged as stale release.
        (A committed 120 which was already re-acquired by then is reported as stale)
        """
        pgc = self._pgc
        assert pgc is not None
        slc = acquired.slice
        key = dict(g_slice=slc.gdid, g_task=slc.g_task, run_count=slc.run_count,
                   now=Ambient.utc_now(), host=self.chassis.host[:sz.HOST_MAX_LEN])  # `now` = completion time, kept across retries
        stmt = bind(sql, **key, msg=_status_msg(message), result=result)

        status = None
        started = monotonic()
        with _db_guard("_task_slice_release"):
            for attempt in count():
                try:
                    async with pgc.get_connection(SGA_MEMORY_POOL_NAME) as conn:
                        try:
                            status = await conn.fetchval(*stmt)
                        except asyncpg.exceptions.ReadOnlySQLTransactionError:
                            conn.terminate()  # connected to a demoted node: do not pool it, the retry must open a new connection
                            raise
                        if status is None and attempt > 0:  # did an earlier try commit, with its response lost?
                            status = await conn.fetchval(*bind(SQL_TASK_SLICE_RELEASE_CONFIRM, **key))
                    break
                except Exception as err:
                    if not _is_transient_db_error(err): raise
                    delay = RELEASE_RETRY_DELAYS_SEC[min(attempt, len(RELEASE_RETRY_DELAYS_SEC) - 1)] + uniform(0, RELEASE_RETRY_JITTER_SEC)
                    if monotonic() - started + delay > self._release_budget_sec: raise
                    self._log.warning(f"Release of slice {slc.gdid} run #{slc.run_count} of task {slc.g_task} ctag={slc.ctag} "
                                      f"failed (attempt {attempt + 1}), retrying in {delay:.1f} s: {err.__class__.__name__}: {err}")
                    await asyncio.sleep(delay)

        # A normal release is not logged here (symmetric with acquire): the slice executor logs slice outcomes.
        # Only storage events invisible to the caller are logged: retries above and a dropped stale release
        if status is None:
            self._log.warning(f"Dropped stale release of slice {slc.gdid} run #{slc.run_count} of task {slc.g_task} "
                              f"ctag={slc.ctag}: the attempt is no longer current")
        return status

    @override
    async def task_set_bad_request(self, handle: TaskHandle, message: str, data: dict | None = None) -> bool:
        """
        Terminates the non-terminal task as BAD REQUEST (400) storing `data` (error details) in `status_data`
        (memory.tasks.prd.md §7.5). Returns True if changed, False if not found, already terminal, or the system can not write now
        """
        return await self._task_terminate(SQL_TASK_SET_BAD_REQUEST, "bad request", handle, message, data)

    @override
    async def task_kill(self, handle: TaskHandle, message: str, data: dict | None = None) -> bool:
        """
        Terminates the non-terminal task by KILL signal (550) storing optional `data` in `status_data`
        (memory.tasks.prd.md §7.5). Returns True if changed, False if not found, already terminal, or the system can not write now
        """
        return await self._task_terminate(SQL_TASK_KILL, "kill", handle, message, data)

    @override
    async def task_slice_reset(self, handle: TaskSliceHandle, message: str) -> bool:
        """
        Moves a FAILED (500) slice of a running MANUAL task back to RETRYING (120): one more execution (see `SGAMemory`).
        Not refused past the task `end_utc` (then the TID stamps the task 600 instead, as no new work is handed out)
        """
        if not self.is_daemon_active or self._pgc is None:
            return False

        with _db_guard("task_slice_reset"):
            async with self._pgc.get_connection(SGA_MEMORY_POOL_NAME) as conn:
                was = await conn.fetchval(*bind(
                    SQL_TASK_SLICE_RESET, g_slice=handle.g_slice, g_task=handle.g_task,
                    now=Ambient.utc_now(), host=self.chassis.host[:sz.HOST_MAX_LEN],
                    msg=_status_msg(message)))

        if was is None:
            return False

        self._log.info(f"Slice {handle.g_slice} of task {handle.g_task} ctag={handle.ctag} reset for rerun: `{message}`")
        return True

    async def _task_terminate(self, sql: str, what: str, handle: TaskHandle, message: str, data: dict | None) -> bool:
        """Executes a guarded task-level terminal statement; slices are not touched"""
        if not self.is_daemon_active or self._pgc is None:
            return False

        with _db_guard("_task_terminate"):
            async with self._pgc.get_connection(SGA_MEMORY_POOL_NAME) as conn:
                was = await conn.fetchval(*bind(
                    sql, gdid=handle.g_task,
                    now=Ambient.utc_now(), host=self.chassis.host[:sz.HOST_MAX_LEN],
                    msg=_status_msg(message), data=data))

        if was is None:
            return False

        self._log.info(f"Task {handle.g_task} ctag={handle.ctag} terminated by {what}: `{message}`")
        return True

    # KEEP THIS at the end of the file ###################################################################

    #endregion

