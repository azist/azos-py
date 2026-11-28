"""
Provides `PgSGAMemory` implementing `SGAMemory` base class using Postgres SQL

Copyright (C) 2020 - 2026 Azist, MIT License
"""

from datetime import timedelta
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
        if not self.is_daemon_active: return
        #todo Implement Invariants logic here
        ...


    # KEEP THIS at the end of the file ###################################################################

    # List of task operations:
    # ------------------------
    # task_list(filter: str) -> list[TaskInfo]
    # task_get(handle: TaskHandle) -> TaskInfo | None
    # task_get_details(handle: TaskHandle) -> TaskDetails | None
    # task_create(slices[]) -> TaskHandle
    # task_slice_acquire() -> TaskSliceHandle
    # task_slice_release_failed(handle: TaskSliceHandle, error: Exception)
    # task_slice_release_success(handle: TaskSliceHandle, result: dict | None)
    # task_set_bad_request(handle: TaskHandle, message: str, data: dict | None) -> bool
    # task_kill(handle: TaskHandle, message: str, data: dict | None) -> bool

    #endregion

    # Dima todo:
    # 1. Check all SGAMemoryStructure for alignment of fields with DB, e.g. is "ctag" returned with handle
    # 2. Check all methods Availability in SGAMemory first
    # 3. Analyze state machine yet again, e.g. what happens if task is killed while slice is being processed, etc.
    # 4. Do we need slice invariants (e.g. when max retry count is reached?)
    # 5. Revise Task and task slice indexing - remove duplicate indexes
    # 6. Implement methods above including invariants insurance
