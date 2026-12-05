"""
Provides `PgSGAMemory` implementing `SGAMemory` base class using Postgres SQL

Copyright (C) 2020 - 2026 Azist, MIT License
"""

from dataclasses import dataclass
from datetime import datetime, timedelta
from time import perf_counter
from typing import override

import asyncpg

from azos.ambient import Ambient
from azos.chassis import AppChassis, AppComponent
from azos.daemons import IAsyncDaemonControl
from azos.db.filters import Filter
from azos.db.pgconnector import PgConnector, PgASTXlat, bind
from azos.descriptor import Descriptor
from azos.exceptions import AzosError
from azos.gdid8 import GDIDGenerator
import azos.sky.constraints as sz
from azos.sky.sgamemory import MutexHandle, MutexInfo, MutexSetArgs, RamSlotData, RamSlotGetArgs, RamSlotInfo, RamSlotSetArgs, SGAMemory


# Name of the PgConnector pool used for SGA memory operations
SGA_MEMORY_POOL_NAME = "sga-memory"

# Inserts a new mutex record. Fails with a unique violation if [ns, key] already exists.
SQL_MUTEX_SET = '''INSERT INTO tbl_mutex
("gdid", "owner_app", "owner_cmp", "set_host", "set_utc", "set_actor","set_origin", "end_utc", "description", "ns", "key", "value")
VALUES
($gdid, $owner_app, $owner_cmp, $set_host, $set_utc, $set_actor, $set_origin, $end_utc, $description, $ns, $key, $value)'''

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
SQL_SLOT_GET = '''SELECT "ns", "key", "value", "set_cmp", "description", "end_utc"
FROM tbl_slot
WHERE "ns" = $ns AND "key" = $key AND ("end_utc" IS NULL OR "end_utc" >= $now)'''

# Selects slot records as `RamSlotInfo` fields; the caller appends WHERE/ORDER/LIMIT clauses.
# The value itself is not returned, only its serialized size in bytes (`value_size`).
SQL_SLOT_LIST = '''SELECT "gdid", "set_app", "set_cmp", "set_host", "set_utc", "set_actor", "set_origin",
"end_utc", "description", "ns", "key", octet_length("value"::text) AS "value_size" FROM tbl_slot'''

# Columns which `SQL_SLOT_LIST` filter expressions are allowed to reference
SLOT_LIST_ALLOWED_FIELDS = ["gdid", "set_app", "set_cmp", "ns", "key"]

# Default `ORDER BY` clause of slot list used when `Filter.order` is absent
SLOT_LIST_DEFAULT_ORDER = '"gdid"'

# Deletes a slot by [ns, key]. Returns the deleted GDID or nothing if not found.
SQL_SLOT_DELETE = 'DELETE FROM tbl_slot WHERE "ns" = $ns AND "key" = $key RETURNING "gdid"'

# Deletes all slots that reached past their EOL and returns the count of dropped rows.
SQL_SLOT_DROP_EXPIRED = '''WITH deleted AS (DELETE FROM tbl_slot WHERE "end_utc" IS NOT NULL AND "end_utc" < $now RETURNING "gdid")
SELECT count(*) FROM deleted'''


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
    s."status" = {sz.SLICE_STATUS_RUNNING} AND s."start_utc" < $now - t."slice_timeout_sec" * interval '1 second'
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
  "result"      = '{{"error": "abandoned: slice timeout"}}'::jsonb
FROM
  cand c, tbl_task t
WHERE
  (s."gdid" = c."gdid") AND
  (t."gdid" = s."g_task") AND
  (s."status" = {sz.SLICE_STATUS_RUNNING})
'''

# Phase 2: a page of non-terminal tasks (keyset by gdid - no starvation) with slice aggregates (lock-free read of slices)
# and antecedent status (NULL when there is no antecedent or it does not exist - told apart by g_antecedent).
# Row-locks ONLY task rows with SKIP LOCKED. DB clock is the only clock used.
# NO KEY UPDATE (not UPDATE): the stamp changes no key, and it does not conflict with FK `KEY SHARE` locks
# taken on the task row by slice inserts/deletes (memory.tasks.prd.md §6.3 deadlock-freedom argument).
SQL_TID_TASK_PAGE = '''
SELECT
  t."gdid", t."ctag", t."status", t."mode", t."sd_utc", t."ed_utc",
  t."g_antecedent", t."antecedent_success", an."status" AS "ant_status",
  (now() AT TIME ZONE 'UTC') AS "now",
  ag."n", ag."s", ag."f", ag."r", ag."x", ag."c", ag."rc"
FROM
  tbl_task t
    LEFT JOIN
      tbl_task an ON an."gdid" = t."g_antecedent"
CROSS JOIN LATERAL (
  SELECT count(*) AS "n",
         count(*) FILTER (WHERE "status" = 200) AS "s",
         count(*) FILTER (WHERE "status" = 500) AS "f",
         count(*) FILTER (WHERE "status" = 120) AS "r",
         count(*) FILTER (WHERE "status" = 100) AS "x",
         count(*) FILTER (WHERE "status" = 0)   AS "c",
         coalesce(max("run_count"), 0)          AS "rc"
  FROM tbl_taskslice WHERE "g_task" = t."gdid"
) ag
WHERE
  (t."gdid" > $cursor) AND (t."status" IN (0, 100, 120))
ORDER BY
  t."gdid"
LIMIT $batch
FOR NO KEY UPDATE OF t SKIP LOCKED
'''

# Stamps the task status. The `status = $observed` guard never overwrites concurrent kill/bad-request/other writers.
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
                  has_antecedent: bool, ant_status: int | None, antecedent_success: bool,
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
        # TID config (memory.tasks.prd.md §8)
        self._tid_batch_size       = min(1000, max(1, config.as_int('tid_batch_size') or 200))
        self._tid_cycle_budget_s   = max(1.0, config.as_float('tid_cycle_budget_sec') or 30.0)
        self._tid_grace            = timedelta(seconds=max(0.0, config.as_float('tid_expiry_grace_sec') or 60.0))
        self._tid_statement_ms     = max(100, config.as_int('tid_statement_timeout_ms') or 10000)
        self._tid_cursor           = 0  # keyset cursor, instance-local state only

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

        try:
            # pg connection stores prepared statements automatically
            async with self._pgc.get_connection(SGA_MEMORY_POOL_NAME) as conn:
                await conn.execute(
                    *bind(
                        SQL_MUTEX_SET,
                        gdid=gdid,
                        owner_app=args.owner_app,
                        owner_cmp=args.owner_cmp,
                        set_host=self.chassis.host[:sz.ENTITY_ID_MAX_LEN],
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
        Releases the mutex. True if it was released, False if not found/already released.
        """
        if not self.is_daemon_active or self._pgc is None:
            return None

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

        async with self._pgc.get_connection(SGA_MEMORY_POOL_NAME) as conn:
            await conn.execute(
                *bind(
                    SQL_SLOT_SET,
                    gdid=gdid,
                    set_app=self.chassis.app[:sz.APP_NAME_MAX_LEN],
                    set_cmp=args.component,
                    set_host=self.chassis.host[:sz.ENTITY_ID_MAX_LEN],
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
        or has already expired.
        """
        if not self.is_daemon_active or self._pgc is None:
            return None

        now = Ambient.utc_now()
        async with self._pgc.get_connection(SGA_MEMORY_POOL_NAME) as conn:
            row = await conn.fetchrow(*bind(SQL_SLOT_GET, ns=args.ns, key=args.key, now=now))

        if row is None:
            return None

        end_utc = row["end_utc"]
        timeout = (end_utc - now).total_seconds() if end_utc is not None else None

        return RamSlotData(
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
        Deletes the RAM slot record by [ns, key]. Returns True if deleted, False if not found.
        """
        if not self.is_daemon_active or self._pgc is None:
            return False

        async with self._pgc.get_connection(SGA_MEMORY_POOL_NAME) as conn:
            was = await conn.fetchval(*bind(SQL_SLOT_DELETE, ns=args.ns, key=args.key))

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
        TID: phase 1 reaps abandoned slices, phase 2 stamps task statuses from slice state in keyset-paged batches.
        Uses only row locks with SKIP LOCKED (no mutexes) so any number of instances can run concurrently.
        Errors leak to `_run_step`: an aborted cycle is safe as the TID keeps no state beyond the cursor and
        every batch is its own transaction. See memory.tasks.prd.md §6.
        """
        if not self.is_daemon_active or self._pgc is None: return

        started = perf_counter()
        examined = 0
        stamped: dict[int, int] = {}
        reaped = await self._tid_reap_slices(started)
        while self.is_daemon_active and perf_counter() - started < self._tid_cycle_budget_s:
            cnt = await self._tid_stamp_batch(stamped)
            examined += cnt
            if cnt < self._tid_batch_size: break
        else:
            if self.is_daemon_active:
                self._log.warning(f"TID cycle exceeded budget of {self._tid_cycle_budget_s} s")

        elapsed_ms = (perf_counter() - started) * 1000
        if examined or reaped or stamped:
            self._log.info(f"TID cycle: examined={examined} stamped={stamped} reaped={reaped} in {elapsed_ms:.2f} ms")

    async def _tid_reap_slices(self, started: float) -> int:
        """Phase 1: fails/retries abandoned in-flight slices in bounded batches; returns the count reaped"""
        assert self._pgc is not None
        total = 0
        host = self.chassis.host[:sz.ENTITY_ID_MAX_LEN]
        while perf_counter() - started < self._tid_cycle_budget_s:
            async with self._pgc.get_connection(SGA_MEMORY_POOL_NAME) as conn:
                async with conn.transaction():
                    await conn.execute(f"SET LOCAL statement_timeout = {int(self._tid_statement_ms)}")
                    now = await conn.fetchval("SELECT (now() AT TIME ZONE 'UTC')")
                    rows = await conn.fetch(*bind(SQL_TID_REAP_SLICES + ' RETURNING s."gdid", s."g_task", s."status"',
                                                  now=now, host=host, batch=self._tid_batch_size))
            for row in rows:
                self._log.info(f"TID reaped abandoned slice {row['gdid']} of task {row['g_task']} -> {row['status']}")
            total += len(rows)
            if len(rows) < self._tid_batch_size: break
        return total

    async def _tid_stamp_batch(self, stamped: dict[int, int]) -> int:
        """
        Phase 2: evaluates and stamps one page of tasks in one short transaction.
        Returns the page size (a size below the batch size means the end of the key space, so the cursor wraps).
        """
        assert self._pgc is not None
        host = self.chassis.host[:sz.ENTITY_ID_MAX_LEN]
        async with self._pgc.get_connection(SGA_MEMORY_POOL_NAME) as conn:
            async with conn.transaction():
                await conn.execute(f"SET LOCAL statement_timeout = {int(self._tid_statement_ms)}")
                rows = await conn.fetch(*bind(SQL_TID_TASK_PAGE, cursor=self._tid_cursor, batch=self._tid_batch_size))
                for row in rows:
                    verdict = evaluate_task(
                        status=row["status"], mode=row["mode"], now=row["now"],
                        sd_utc=row["sd_utc"], ed_utc=row["ed_utc"],
                        has_antecedent=row["g_antecedent"] is not None, ant_status=row["ant_status"],
                        antecedent_success=row["antecedent_success"],
                        n=row["n"], s=row["s"], f=row["f"], r=row["r"], x=row["x"], rc=row["rc"],
                        grace=self._tid_grace)
                    if verdict is None: continue

                    res = await conn.execute(*bind(
                        SQL_TID_STAMP_TASK, gdid=row["gdid"], observed=row["status"], status=verdict.status,
                        now=row["now"], host=host, msg=verdict.msg[:sz.TASK_STATUS_MSG_MAX_LEN]))
                    if res != "UPDATE 1": continue  # lost the race to kill/bad-request: whoever commits first wins

                    stamped[verdict.status] = stamped.get(verdict.status, 0) + 1
                    self._log.info(
                        f"TID task {row['gdid']} ctag={row['ctag']} {row['status']}->{verdict.status} "
                        f"[{verdict.rule}] `{verdict.msg}` N={row['n']} S={row['s']} F={row['f']} "
                        f"R={row['r']} X={row['x']} C={row['c']}")

        if len(rows) < self._tid_batch_size:
            self._tid_cursor = 0
        else:
            self._tid_cursor = rows[-1]["gdid"]
        return len(rows)

    # KEEP THIS at the end of the file ###################################################################

    #endregion

    # Dima todo:
    # 1. Check all SGAMemoryStructure for alignment of fields with DB, e.g. is "ctag" returned with handle
    # 2. Check all methods Availability in SGAMemory first
    # 3. Analyze state machine yet again, e.g. what happens if task is killed while slice is being processed, etc.
    # 4. Do we need slice invariants (e.g. when max retry count is reached?)
    # 5. Revise Task and task slice indexing - remove duplicate indexes
    # 6. Implement methods above including invariants insurance
