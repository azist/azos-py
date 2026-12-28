# PRD: SGA Memory — TASK / TASKSLICE State Invariant

| | |
|---|---|
| **Status** | v2 — implemented; decisions in §12 |
| **Area** | `azos.sky` — SGA Distributed Memory, Task layer |
| **Source of truth (schema)** | [memory.pg.sql](./memory.pg.sql) — `tbl_task`, `tbl_taskslice` |
| **API surface** | [sgamemory.py](./sgamemory.py) — `task_slice_acquire`, `task_slice_release_success`, `task_slice_release_failed` |
| **Implementation** | [pgsgamemory.py](./pgsgamemory.py) |

---

## 1. Summary

A **task** is a unit of asynchronous work split into a fixed set of **slices** (fixed at task creation, never added later).
Slices are executed by worker daemons ("workers"), which only ever write **slice** rows.
Task rows are **never** written by workers. Instead, a dedicated periodic daemon — the **Task Invariant Daemon** (TID) —
inspects slices and *stamps* (`UPDATE`s) the `status` of `tbl_task` so that it is eventually consistent with the slice state
(SLA: minutes).

This document extracts the rules, derived from `status` / date columns of **both** tables, that the TID must enforce, and the
concurrency contract (lock-free task reads guarded by the observed status, `FOR UPDATE SKIP LOCKED` on slices, one advisory SGA mutex
that keeps the sweep to one process at a time) that makes the TID and workers safe to run in many instances concurrently.

While we could use some storage-specific functionality like `NOTIFY` in PgSQL, we want to keep our logical solution
storage-agnostic so we could implement task memory in a polyglot style in future.

> The default implementation is PgSQL version >= 16 and we concentrate on this tech for the rest of this document

### Goals

- G1. Define a **deterministic, total** function: *(task row, slice rows, antecedent row, now) → target task status*.
- G2. TID is **idempotent**, **restartable**, and safe to run as N parallel instances.
- G3. Correctness never depends on a mutex / lock service: it comes from guarded `UPDATE`s and slice row locks with `SKIP LOCKED`.
  The TID sweep mutex (§6.3) only saves work (one sweeping process at a time); losing it is harmless.
- G4. TID never blocks, and is never blocked by, slice workers.
- G5. Terminal task states are **absorbing**: once stamped, the TID never changes them.

### Non-goals

- Slice execution, scheduling fairness (`nice`) and the worker acquire algorithm beyond the contract in §7.
- Purging/retention of terminal tasks and slices.
- Admin UX for kill / manual stop / slice reset (only the memory calls `task_kill` and `task_slice_reset` (§7.6) and their *interaction* with the TID are specified).
- Returning a task result (a task has none by design).
- New columns or DDL changes beyond `uk_task_ctag` (§5.4) and the partial indexes of §6.2 / §5.3 / §7.1 (`idx_task_active`, `idx_task_runq`, `idx_taskslice_pending`, `idx_taskslice_inflight`). `memory.pg.sql` states DBAs must not alter it.

---

## 2. Vocabulary & status codes

### 2.1 Task `status` (`tbl_task.status`)

| Code | Name | Class | Set by |
|---:|---|---|---|
| 0 | CREATED | non-terminal | creator; TID leaves it |
| 100 | RUNNING | non-terminal | TID |
| 120 | RUNNING (partial failures / retries) | non-terminal | TID |
| 200 | SUCCEEDED | **terminal** | TID |
| 400 | FAILED – bad task/args (e.g. unknown app/cmp, no slices) | **terminal** | `task_set_bad_request()` (§7.5); TID only for "no slices" |
| 500 | FAILED – permanent failure | **terminal** | TID |
| 550 | STOPPED – KILL signal | **terminal** | `task_kill()` (§7.5) **only** (never TID) |
| 600 | STALE / outdated | **terminal** | TID |

*Non-terminal* = `{0, 100, 120}`. *Terminal* = `{200, 400, 500, 550, 600}`.

### 2.2 Slice `status` (`tbl_taskslice.status`)

| Code | Name | Class | Meaning |
|---:|---|---|---|
| 0 | CREATED | waiting | never executed (`run_count = 0`, `start_utc IS NULL`) |
| 100 | RUNNING | in-flight | acquired by a worker |
| 120 | RETRYING | waiting | failed, retries remain, waiting for back-off then re-acquire |
| 200 | SUCCEEDED | **terminal** | |
| 500 | FAILED | **terminal** | permanent: retries exhausted. Sole exit: admin `task_slice_reset` of a MANUAL task (§7.6) |

Slice `200` and `500` are **absorbing** (see §7.4), except the admin reset of a MANUAL task's `500` (§7.6). This property is what makes lock-free evaluation safe.

### 2.3 Derived slice aggregates

For one task, over its slices (`WHERE g_task = :task.gdid`):

| Symbol | Definition |
|---|---|
| `N` | `count(*)` |
| `S` | count with `status = 200` |
| `F` | count with `status = 500` |
| `R` | count with `status = 120` |
| `X` | count with `status = 100` (in-flight) |
| `C` | count with `status = 0` |
| `RC` | `max(run_count)` |

Invariant of aggregates: `N = S + F + R + X + C`.

### 2.4 Time
All timestamps are **UTC `timestamp` (without tz)**. Never `timestamptz`.
`now` = **`Ambient.utc_now()`** of the calling host (naive UTC), passed to SQL as a parameter (`$now`). It is the **sole clock source**:
the DB server clock (`now()`, `current_timestamp`, ...) is **never** used, neither in SQL nor in Python. Every write and every comparison
(TID, acquire, release, task-level calls, mutexes, slots) uses `Ambient` time; one `now` is captured per transaction/batch.
Hosts run NTP; inter-host skew (≤ ~0.5 s) is acceptable as all time windows (`slice_timeout_sec`, `grace`, back-off, `sd/ed`) are far coarser (D16).

---

## 3. Task state machine

```mermaid
stateDiagram-v2
    [*] --> CREATED_0
    CREATED_0 --> RUNNING_100 : eligible (sd ≤ now < ed, antecedent OK, N>0)
    CREATED_0 --> STALE_600 : now ≥ ed / antecedent missing / antecedent outcome unusable
    CREATED_0 --> BADTASK_400 : N = 0
    RUNNING_100 --> RUNNING_120 : any retry/failure observed
    RUNNING_100 --> SUCCEEDED_200 : S = N
    RUNNING_100 --> FAILED_500 : F>0 and mode=autofail
    RUNNING_100 --> STALE_600 : expired, nothing in flight
    CREATED_0 --> BADTASK_400 : task_set_bad_request
    RUNNING_100 --> BADTASK_400 : task_set_bad_request
    RUNNING_120 --> BADTASK_400 : task_set_bad_request
    RUNNING_120 --> SUCCEEDED_200 : S = N
    RUNNING_120 --> FAILED_500 : F>0 and mode=autofail
    RUNNING_120 --> STALE_600 : expired, nothing in flight, F=0
    CREATED_0 --> KILLED_550 : task_kill
    RUNNING_100 --> KILLED_550 : task_kill
    RUNNING_120 --> KILLED_550 : task_kill
    SUCCEEDED_200 --> [*]
    FAILED_500 --> [*]
    STALE_600 --> [*]
    BADTASK_400 --> [*]
    KILLED_550 --> [*]
```

Allowed TID transitions (everything else is forbidden and a bug):

| From | To |
|---|---|
| 0 | 100, 400, 600 |
| 100 | 120, 200, 500, 600 |
| 120 | 200, 500, 600 |

`120 → 100` never happens (120 is sticky; see rule R-RUN-5). Terminal → anything never happens.

---

## 4. Invariant rules (the core)

The TID evaluates **one task at a time** against a point-in-time snapshot of its slices, and applies **the first matching rule**
in the order listed. If no rule produces a *different* status than the current one, **no write is performed** (no-op, no `status_utc` bump).

### 4.0 Guard (applies to every rule)

- **R-G1 Absorbing terminals.** Only tasks with `status IN (0, 100, 120)` are candidates. The `UPDATE` carries `AND status = :observed_status`
  (optimistic guard) so a concurrent `task_kill` (550), `task_set_bad_request` (400) or any other writer is never overwritten.
- **R-G2 Stamp fields.** Every write sets `status`, `status_utc = now`, `status_host = <TID host>`, `status_msg` (≤ 64 chars, see §9 catalog).
- **R-G3 No-op suppression.** Don't rewrite identical `status` (avoids bloat and fake `status_utc` churn).

### 4.1 Task in `0 CREATED` (not yet started)

Evaluate in order; first match wins:

| Rule | Condition | Target | `status_msg` |
|---|---|---|---|
| **R-NEW-1** | `N = 0` (task has no slices) | **400** | `no slices` |
| **R-NEW-2** | `now >= ed_utc` | **600** | `expired before start` |
| **R-NEW-3** | `g_antecedent IS NOT NULL` **and** antecedent row **does not exist** | **600** | `antecedent missing` |
| **R-NEW-4** | antecedent exists, is **terminal**, and outcome not acceptable (§4.3) | **600** | `antecedent outcome` |
| **R-NEW-5** | antecedent exists and is **non-terminal**, or is terminal but still has slices **in flight** (status `100`) | *stay 0* | — |
| **R-NEW-6** | `now < sd_utc` | *stay 0* | — |
| **R-NEW-7** | otherwise (`sd_utc <= now < ed_utc`, antecedent absent or acceptable, `N > 0`) | **100** | `started` |

Notes:
- `0 → 100` is the **gate** that makes slices acquirable (§7.1). The first slice may therefore wait up to one TID cycle after `sd_utc`.
- The antecedent is consulted **only** while the task is `0`. Once `100`, later changes to / deletion of the antecedent are ignored.
- **In-flight slices of a terminal antecedent (R-NEW-5).** Autofail (500), kill (550) and bad request (400) make the antecedent terminal while
  workers may still execute its other slices (§7.2). The dependent task waits until none is in `100`, so the two never run side by side.
  Only `100` counts: slices left in `0`/`120` by a terminal task are never acquired again (§7.1), waiting on them would last until `ed_utc`.
  The wait is bounded by the antecedent's `slice_timeout_sec` (the reaper also processes slices of terminal tasks) and by the task's own `ed_utc`
  (R-NEW-2). An unacceptable outcome (R-NEW-4) is stamped at once, without waiting.
- A task cannot jump `0 → 200/500` directly; it passes through `100` first (slices must have *really* run).
- Self-reference or cycles in `g_antecedent` never become eligible; they resolve by R-NEW-2 at `ed_utc`. No cycle detection required.

### 4.2 Task in `100 RUNNING` / `120 RUNNING (partial)`

Evaluate in order; first match wins:

| Rule | Condition | Target | `status_msg` |
|---|---|---|---|
| **R-RUN-1** | `N = 0` (defensive: slices vanished) | **400** | `no slices` |
| **R-RUN-2 Success** | `S = N` | **200** | `all slices ok` |
| **R-RUN-3 Autofail** | `mode = 0` **and** `F > 0` | **500** | `slice failed` (optionally `slice <seq> failed`) |
| **R-RUN-4 Expiry** | `now >= ed_utc + grace` **and** `X = 0` **and** `F = 0` | **600** | `expired while running` |
| **R-RUN-5 Partial** | current = `100` **and** (`R > 0` **or** `F > 0` **or** `RC > 1`) | **120** | `retries/failures` |
| **R-RUN-6** | otherwise | *no change* | — |

Notes:
- **R-RUN-2 beats everything incl. expiry**: finished work is success even if completed after `ed_utc`.
- **R-RUN-3 is immediate**, regardless of other slices still running / waiting. Remaining slices are simply never acquired again (§7.1 gate on task status);
  slices already in flight finish and write their own row, harmlessly.
  `F` counts only *permanent* slice failures (retries exhausted, §2.2); a slice in `120` is **not** a failure yet.
- **mode = 100 (manual)**: R-RUN-3 never applies. With `F > 0` the task can never reach 200, and per R-RUN-4 (`F = 0` clause) it also doesn't go stale:
  it stays in `120` until an admin stops it (`task_kill`, 550) — consistent with the DDL: *"will stay in running state until admin manually stops it or it succeeds"*.
  Such tasks are **stuck by design** (no auto-expiry; the admin UI highlights them). The admin either reruns failed slices (`task_slice_reset`, §7.6) or kills the task.
- **120 is sticky** (R-RUN-5): `RC > 1` stays true forever after the first re-execution, so the indicator is stable & deterministic and never flaps back to 100.
- **`ed_utc` for a running task** gates only *new work* (§7.1). In-flight slices (`X > 0`) are allowed to finish; R-RUN-4 fires only when nothing is in flight.
  `grace` (config, default 60 s) absorbs the race between an acquire that began before `ed_utc` and the TID snapshot.
- Rule order matters: R-RUN-2 → R-RUN-3 → R-RUN-4 → R-RUN-5 (failure outranks staleness; success outranks failure).

### 4.3 Antecedent acceptance (R-NEW-4)

Let `A` = antecedent status:

| `A` | `antecedent_success = true` | `antecedent_success = false` |
|---|---|---|
| `0, 100, 120` (non-terminal) | wait | wait |
| `200` | **accept** | **accept** |
| `400, 500` | reject → 600 | **accept** |
| `550, 600` | reject → 600 | **accept** |
| row missing | reject → 600 | reject → 600 |

**accept** additionally requires that the antecedent has no slices in flight (status `100`), otherwise wait (R-NEW-5).

(`antecedent_success = false` means *"run after the antecedent completes, whatever the outcome"*; hence 200 is accepted too.
Any terminal non-200 status — the whole `4xx/5xx/6xx` family — counts as a failure that is acceptable when `antecedent_success = false`.)

### 4.4 Truth table (acceptance examples)

| # | Task st. | mode | N | S | F | R | X | C | RC | now vs window | other | → Target |
|--:|---:|---:|--:|--:|--:|--:|--:|--:|--:|---|---|---|
| 1 | 0 | – | 3 | 0 | 0 | 0 | 0 | 3 | 0 | `now < sd` | – | stay 0 |
| 2 | 0 | – | 3 | 0 | 0 | 0 | 0 | 3 | 0 | in window | – | 100 |
| 3 | 0 | – | 3 | 0 | 0 | 0 | 0 | 3 | 0 | `now ≥ ed` | – | 600 |
| 4 | 0 | – | 0 | 0 | 0 | 0 | 0 | 0 | 0 | in window | – | 400 |
| 5 | 0 | – | 3 | 0 | 0 | 0 | 0 | 3 | 0 | in window | antecedent running | stay 0 |
| 6 | 0 | – | 3 | 0 | 0 | 0 | 0 | 3 | 0 | in window | antecedent deleted | 600 |
| 7 | 0 | – | 3 | 0 | 0 | 0 | 0 | 3 | 0 | in window | ant. 500, `success=true` | 600 |
| 8 | 0 | – | 3 | 0 | 0 | 0 | 0 | 3 | 0 | in window | ant. 500, `success=false` | 100 |
| 8a | 0 | – | 3 | 0 | 0 | 0 | 0 | 3 | 0 | in window | ant. 500 with a slice in `100`, `success=false` | stay 0 |
| 8b | 0 | – | 3 | 0 | 0 | 0 | 0 | 3 | 0 | in window | ant. 500 with a slice in `120`, none in `100`, `success=false` | 100 |
| 9 | 100 | 0 | 3 | 1 | 0 | 0 | 1 | 1 | 1 | in window | – | stay 100 |
| 10 | 100 | 0 | 3 | 3 | 0 | 0 | 0 | 0 | 1 | in window | – | 200 |
| 11 | 100 | 0 | 3 | 2 | 0 | 1 | 0 | 0 | 2 | in window | – | 120 |
| 12 | 120 | 0 | 3 | 3 | 0 | 0 | 0 | 0 | 2 | any | – | 200 |
| 13 | 120 | 0 | 3 | 1 | 1 | 0 | 1 | 0 | 3 | in window | – | 500 |
| 14 | 100 | 100 | 3 | 1 | 1 | 0 | 1 | 0 | 3 | in window | – | 120 (stays) |
| 15 | 120 | 100 | 3 | 2 | 1 | 0 | 0 | 0 | 3 | `now ≫ ed` | – | stay 120 (admin must stop) |
| 16 | 100 | any | 3 | 1 | 0 | 0 | 0 | 2 | 1 | `now ≥ ed+grace` | – | 600 |
| 17 | 100 | any | 3 | 1 | 0 | 0 | 1 | 1 | 1 | `now ≥ ed+grace` | slice in flight | stay 100 (wait) |
| 18 | 100 | any | 3 | 3 | 0 | 0 | 0 | 0 | 1 | `now ≫ ed` | – | 200 |
| 19 | 550 | any | – | – | – | – | – | – | – | – | – | untouched |

---

## 5. Slice-level responsibilities the TID depends on

The task invariant is only correct if slices behave as follows. Items marked **(TID)** are also performed by the daemon (a separate, earlier phase of each cycle).

### 5.1 Failure classification (worker side, one atomic `UPDATE`)
`task_slice_release_failed` computes the next slice status **in the same statement** (joins `tbl_task.retry_limit`):

```
run_count <= retry_limit  → status 120 (RETRYING)   -- retries remain
otherwise                 → status 500 (FAILED)     -- exhausted, permanent
```

`run_count` counts executions started (acquire increments it: first execution ⇒ `1`). Total allowed executions = `1 + retry_limit`.
`retry_limit = 0` ⇒ first failure is permanent. Sets `status_utc = now`, `status_host`, `status_msg`, `result` = error.
Consequence: slice `500` is **always final**; the TID never has to compare `run_count` with `retry_limit`.

**Error results are structured and size limited:** `result = {"error": dump_error_into_dict(error, dump_level=100)}`
(`azos.exceptions`): type, message, the frame that threw, stack trace text, cause chain and exception group items, a JSON-ready
DAG of ~8 KB max; oversized stack traces are cut into `start ... end` snippets first. The reaper stores
`{"error": {"type": "SliceTimeout", "msg": "abandoned: slice timeout"}}`.
Characters PG can not store (NUL, lone surrogates) are escaped in the error dump and in every caller-supplied `status_msg`
(`azos.utils.sanitize_storable_text`), so the text of an error can never make its release fail.

**Oversized success result = permanent failure:** a `task_slice_release_success` whose `result` violates the 256 KB check
(`chk_taskslice_result_maxsize`: `pg_column_size` of the **uncompressed** `jsonb`, as the check runs before the value is compressed for storage) is an implementation bug of the slice code, so retrying can not help:
the slice is set to `500` regardless of retries left (same release guard), `status_msg = 'result too large'`,
`result = {"error": {...}, "snippet": "<first 1 KB> ... <last 1 KB>"}`, and the call raises `AzosError` 500. The slice executor (`TaskDaemon`, §7.7)
logs it as CRITICAL with the task `ctag` as log `rel` and moves on. The task then fails by R-RUN-3 (autofail) or waits (manual).
A `result` which can not be stored for another reason (not JSON serializable, `NaN`/`Infinity`, NUL or lone surrogate characters) is
handled the same way with `status_msg = 'invalid result'`. Results are never sanitized silently: slice code cleans raw text itself.

### 5.2 Back-off (acquire side)
A slice in `120` is acquirable only when `now >= status_utc + backoff(run_count)`.
`backoff(n) = min(cap, base * 2^(n-1))` + jitter. Defaults: `base = 5 s`, `cap = 300 s`, jitter ±20 %. Config-driven (confirmed, D12).
The TID does **not** implement back-off; it only observes the resulting statuses.

### 5.3 Abandoned slice reaper **(TID, phase 1)**
Workers may die while holding a slice (`status = 100`), which would pin a task in running state forever. There is no lease column,
so staleness is derived by joining the owning task: `slice.status = 100 AND now - slice.start_utc > task.slice_timeout_sec`.
Reaper applies **the same atomic transition as §5.1** (120 or 500) with `status_msg = 'abandoned'`, using `FOR UPDATE SKIP LOCKED` on the slice row.
`tbl_task.slice_timeout_sec` is set **at task creation** and is the same for all slices of the task (D10); it must be the maximum legitimate
slice runtime, as slices have no heartbeat/lease. In practice it is a coarse emergency "control rod" (expected 120+ min), so
inter-host clock skew needs no tolerance margin (D16). A late `release_success/failed` from a revived worker must be rejected (see §7.3 guard).

### 5.4 Creation contract
Task row **and all its slices** are inserted in **one transaction**. Slice initial state: `status = 0`, `run_count = 0`, `start_utc = NULL`,
`seq = 0..N-1` contiguous. (`start_host`/`status_host` are `NOT NULL`: use empty string / creator host.)
The task row carries `slice_timeout_sec` (`1..86400`, `NOT NULL`), supplied by the creator.
Hence R-NEW-1 can only legitimately fire on a malformed/foreign-inserted task.

**Idempotent creation:** the caller supplies `TaskCreateArgs.ctag` (non-zero UUID), which is unique (`uk_task_ctag`). Creating a task with an existing
`ctag` creates nothing and raises `AzosError` `409`; the existing task is not returned (it may be looked up with `task_list` by `ctag`).
A create whose outcome is unknown (lost DB connection) is therefore safe to repeat with the **same** `ctag`: it either creates the task, or fails with `409`
as the first call did commit. Rules for callers:
- generate the `ctag` once, before the first attempt, never inside the retry loop;
- a caller which may crash and restart saves it first or derives it (e.g. `uuid5` of file id **and run number**: a rerun of a failed task is a new task);
- the protection lasts as long as the task row (a purged `ctag` may be used again).

`ctag` is a key only here: all other calls identify the task by `g_task`.

---

## 6. TID algorithm & concurrency

### 6.1 Cycle
Every process runs `ensure_task_invariants` on its daemon cycle (jittered). Each run:

1. Takes the SGA mutex `[sga, tid]` (`mutex_set`, timeout `tid_lease_sec`). If another process holds it (429) the run does nothing.
2. **Phase 1 – slice reaper** (§5.3), batch by batch until a short batch.
3. **Phase 2 – task stamping**, a **full sweep** of all live tasks page by page (§6.2) until a short page.
4. Releases the mutex in `finally` (also when the sweep fails or is ended early by shutdown: `mutex_release` works while the daemon is stopping).

Every batch/page is its own short transaction, so an aborted sweep is safe and the next run redoes it from the start. The run checks
for shutdown between batches/pages, so stop is prompt.

Sizing: the system is built for ~1K (designed headroom 50K) live slices, ~10 slices per task, so a full sweep is a few pages and
takes well under a second. Status latency ≈ one daemon cycle (eventual consistency, not real time).

### 6.2 Task batch selection — keyset, not `ORDER BY status_utc`
Rule R-G3 means unchanged waiting tasks keep an old `status_utc`; ordering by it with `LIMIT` would **starve** newer tasks behind permanently
waiting ones. Therefore:

- Page by primary key: `WHERE gdid > :cursor AND status IN (0,100,120) ORDER BY gdid LIMIT :batch`.
- The cursor is local to one sweep: it starts at `0` and the sweep ends at the first page shorter than `batch_size`. No state is kept between runs.
- Served by the partial index `idx_task_active (gdid) WHERE status IN (0,100,120)`: walks only live tasks, never the terminal history.

### 6.3 Locking contract

```sql
-- non-normative shape
SELECT ... FROM tbl_task                    -- plain read, NO row locks
 WHERE gdid > :cursor AND status IN (0,100,120)
 ORDER BY gdid LIMIT :batch;
-- evaluate rules in Python (lateral aggregate over slices read in the same SELECT)
UPDATE tbl_task SET ... WHERE gdid = :id AND status = :observed;   -- same transaction, only for tasks that change
```

- **Sweep mutex:** at most one process sweeps at a time (SGA mutex `[sga, tid]`, released right after the sweep; its timeout
  `tid_lease_sec` ≥ 60 s only frees it when the holder crashes). `tbl_mutex` is UNLOGGED: taking/releasing it writes no WAL.
  The mutex is **advisory**: correctness never depends on it (see "Overlapping sweeps").
- **Locks taken by TID:** none on task reads. The guarded `UPDATE` locks only the rows it changes. Phase 1 locks slice rows it reaps with
  `FOR UPDATE SKIP LOCKED`. Never advisory locks.
- **No WAL for unchanged tasks:** with no `SELECT ... FOR UPDATE`, a task that needs no change is only read.
- **Slice read:** plain `SELECT` aggregate under `READ COMMITTED` (statement-level snapshot). No `FOR SHARE`/`FOR UPDATE` on slices.
- **Locks taken by workers:** row lock on **slice** rows only (`FOR UPDATE SKIP LOCKED` in acquire). Workers read `tbl_task` without locking.
- **Deadlock freedom:** a stamp `UPDATE` locks one task row and changes no key, so it does not conflict with FK `KEY SHARE` locks of slice
  writes; TID and workers never lock rows of the same table in opposite orders.
- **Overlapping sweeps** (lost mutex on failover, or tests): safe. Each stamp is guarded by `status = :observed`; of two sweeps deciding the
  same task the first commit wins and the other `UPDATE` matches 0 rows. Task statuses only move forward (0 → 100 → 120 → terminal,
  120 never back to 100), so an old observation can never match again (no ABA).
- **Concurrent kill / bad request:** the stamp waits at most `statement_timeout` for their row lock, then its guard fails (no overwrite).
- **Short transactions:** commit per batch/page; batch ≤ `tid_batch_size` tasks.
- **Crash safety:** the TID keeps no state between runs; killed mid-batch ⇒ transaction rolls back, the mutex expires, the next run redoes it.
- `statement_timeout` is set on TID transactions (default 10 s); it also bounds lock waits.

### 6.4 Why lock-free slice reading is sound (monotonic-fact argument)
Every transition the TID *acts on* is based on a fact that can never be undone by workers after the snapshot:

| Decision | Fact used | Why it cannot be invalidated later |
|---|---|---|
| 200 | `S = N` | slice 200 is absorbing |
| 500 | `F > 0` | slice 500 is absorbing |
| 120 | `R > 0` / `F > 0` / `RC > 1` | `RC` only grows; 120/500 are sticky facts at the task level |
| 100 → … | task status | guarded by `AND status = :observed` |
| 0 → 100 after a terminal antecedent | antecedent terminal and none of its slices in `100` | acquire is gated by task status (§7.1). An acquire committing within milliseconds of the terminal stamp may be missed: accepted |
| 600 expiry | `X = 0` past `ed+grace` | acquire is gated by `now < ed` (§7.1); `grace` covers in-flight acquire commit |

Decisions on *transient* facts (`C`, `X`, `R` counts alone) only produce **no-ops or waits**, never terminal stamps (except R-RUN-4, protected by grace).

---

## 7. Contracts with other components

### 7.1 `task_slice_acquire(app, cmp)` must
- Only pick slices whose task has `status IN (100, 120)` **and** `now < ed_utc` (i.e. **0 is not acquirable**; the TID gates start).
- Pick slices with `status = 0`, or `status = 120 AND now >= status_utc + backoff(run_count)`.
- Match `task.app = :app AND task.cmp = :cmp`; order by `task.nice` (then `task.sd_utc`, `slice.seq`).
  Spread: so that workers do not all converge on the same task, each call takes the first `task_acquire_spread` tasks having eligible work,
  keeps those of the best (lowest) `nice` only (never jumps a priority level), and picks the `(skip mod count)`-th of them, where `skip`
  rotates `0..spread-1` per call, phase-shifted by the process instance id. `task_acquire_spread = 1` is strict order.
- Lock with `FOR UPDATE OF slice SKIP LOCKED`; set `status = 100, run_count = run_count + 1, start_utc = now, start_host, status_utc = now, status_host`.

**Status values are SQL literals, never parameters.** Slice candidates are found via the partial index
`idx_taskslice_pending ("g_task", "seq") WHERE "status" IN (0, 120)` and running tasks via `idx_task_runq` (see `memory.pg.sql`). Postgres uses a partial index
only when the planner can *prove* the query predicate implies the index predicate. A literal such as `s."status" IN (0, 120)`
(or an f-string constant like `{sz.SLICE_STATUS_RETRYING}`) is provable; a bound parameter (`s."status" = ANY($statuses)`) is not,
because asyncpg prepared statements may run with a generic plan built before parameter values are known, which silently degrades
to a full scan of `tbl_taskslice`. Bind only true variables (`$now`, `$app`, `$cmp`, `$batch`, ids). The same rule applies to task status
predicates against `idx_task_active` (`WHERE "status" IN (0, 100, 120)`), and for consistency to release (§7.3) and all other task/slice SQL.
*Exception:* the TID stamp (`SQL_TID_STAMP_TASK`) binds the new status and the observed-status guard (`"status" = $observed`) because
both are computed per task at run time; the row is found by primary key (`gdid`), so no partial index is involved.

### 7.2 Task terminal ⇒ slices frozen
Once a task is terminal (incl. 400/550) acquire never picks its slices (7.1). The TID does **not** cascade statuses to leftover slices (they remain `0/120/100`
as historical evidence). Slice reaper (§5.3) **does** still process abandoned in-flight slices of terminal tasks (cheap, keeps data coherent).

### 7.3 Release guard
`release_success/failed` must `UPDATE ... WHERE gdid = :g_slice AND status = 100 AND run_count = :acquired.slice.run_count`
(the release takes the `TaskAcquiredSlice` returned by acquire, whose `slice.run_count` is the attempt it acquired, see §10) so that a worker whose slice was reaped & re-acquired
cannot overwrite the newer attempt. 0 rows updated ⇒ log and drop.

Both calls return the resulting slice status (`200`, `120` or `500`), or `None` when the release was not applied (stale attempt, or memory closed),
so the executor logs the actual outcome (§9). Transient DB errors (connection loss, server shutdown, a node read-only after failover, canceled query, too many connections) are retried within
`acquired_task_release_budget` (§8). When a retry updates 0 rows, the slice is checked for this very release
stamp (`run_count`, `status_utc`, `status_host`): if an earlier try did commit and only its response was lost, its status is returned, not `None`.

### 7.4 Absorbing slice states
Nothing in the memory layer moves a slice out of `200`, nor out of `500` except `task_slice_reset` (§7.6), which is limited to MANUAL
tasks that are still running. Resetting a slice of a terminal task would need its task reset too, and terminal task states stay absorbing for
the TID (R-G1); such a rerun must create a **new** task.

### 7.5 Task-level terminal calls: `task_set_bad_request` (400) and `task_kill` (550)
Both are SGA API methods taking a `TaskHandle` (`g_task`); neither is ever issued by the TID.

- Each does `UPDATE tbl_task SET status = <400|550>, status_utc = now, status_host, status_msg, status_data ... WHERE gdid = :g_task AND status IN (0,100,120)`.
  0 rows updated (task unknown or already terminal) ⇒ the call is a no-op and returns `False`; it never overwrites a terminal state.
- The TID's `AND status = :observed` guard resolves races with these calls (whoever commits first wins; the other updates 0 rows).
- The "terminal exception" of `task_set_bad_request` (error details) is stored in `tbl_task.status_data` (`jsonb`, ≤ 256 KB by `chk_task_sdata_maxsize`).
  `status_msg` (≤ 64 chars, truncated) only carries a short human-readable summary and is **not** used for error details.
  `status_data` describes the task itself; it is not a task result (a task has none) — slice results stay in `tbl_taskslice.result`.
- The TID does not write `status_data` (it stamps only `status`, `status_utc`, `status_host`, `status_msg`); the cause of a TID-stamped failure is in the slices' `result`.
- Slices are **not** touched (§7.2): unstarted slices remain `0`; in-flight slices finish and write their own rows, which no longer affect the task.
- Typical callers: a worker that finds that slice args / `app` / `cmp` can never work calls `task_set_bad_request` (400); an admin or system calls `task_kill` (550).

### 7.6 Admin slice rerun: `task_slice_reset` (500 → 120, MANUAL tasks only)
SGA API method taking a `TaskSliceHandle`; never issued by the TID. Lets an admin rerun a permanently failed slice of a stuck MANUAL task (§4.2).

- One `UPDATE tbl_taskslice SET status = 120, status_utc = now, status_host, status_msg ... WHERE gdid = :g_slice AND g_task = :g_task AND status = 500`
  joined to its task `AND mode = 100 AND status IN (100,120)`. 0 rows ⇒ returns `False`, nothing changes (unknown slice, not `500`, AUTOFAIL or terminal task).
- `run_count` is **kept**: it is the release guard of an attempt (§7.3); lowering it would let a reaped-but-alive worker release a newer attempt with the
  same `run_count`. As `run_count > retry_limit` already, the reset grants **exactly one** more execution: its failure is `500` at once (§5.1).
  The admin may reset again, or kill the task (`task_kill`).
- The slice is picked up after the normal retry back-off (§5.2, ≤ `slice_backoff_cap_sec`). `result` (the previous error) is kept until the next release.
- **AUTOFAIL is refused**: its first `500` slice fails the task (R-RUN-3), even if the TID has not stamped it yet.
- **Not refused past `ed_utc`**, but then too late: acquire hands out no new work (§7.1), so with `F = 0` and nothing in flight the TID stamps `600` (R-RUN-4).
- **TID safety**: in MANUAL mode `F > 0` only blocks R-RUN-4; a sweep that read the slice before the reset just skips that stamp. No stamp can be
  invalidated, because AUTOFAIL (where `F > 0` stamps `500`) is refused.

### 7.7 Slice executor: `TaskDaemon` ([tasks.py](./tasks.py))
Base class of the workers. A derived class sets the constant `COMPONENT_NAME` (= `tbl_task.cmp`, checked in `__init__`) and implements
`execute_slice(ctx) -> dict | None`. It acquires for `[chassis.app, COMPONENT_NAME]`.

- Each `do_work` is a sprint: it executes available slices, up to `parallelism` at a time (config, default `1`, overridable property) on the one event
  loop, until there are no more or `sprint_slices` (config, default `25`, overridable property) were started, waits for them and returns. The base daemon
  loop calls it again after a rest of `interval_s` (random 2.5..7.5 s), so an endless queue does not keep the process busy without breaks. A finished slice is replaced at once. While slices run and there is room for more,
  new work is looked for every `interval_s`, so a long slice does not hold up others.
- Return ⇒ `200`. Exception ⇒ failed release (`120`/`500`). `TaskBadRequestError` ⇒ `task_set_bad_request` **first**, then failed release, so the slice is
  neither acquired again nor left in `100`.
- `slice_timeout_sec` is enforced locally (at an `await`), so that a slow worker does not run next to its own retry. Blocking code can not be interrupted.
- Security: slice code runs under the session made by `_make_session(task)`, set as the ambient one and passed as `ctx.session`; acquire and release
  do not run under it. **Pending `SecurityManager`:** a task with `principal_id` will get a session with the authenticated principal. Until then all
  slices run under the NOP session (invalid user), whatever the `principal_id`.
- Stop: nothing new is acquired, running slices are signaled (`ctx.stop_event`) and awaited; they end by raising, which costs one try.
- Must be created after `SGAMemory` (stops before it); starting without a running memory is an error.
- Outcomes are logged with `rel = ctag`: success INFO, retry WARN, permanent failure / bad request ERROR, failed release CRITICAL, dropped release WARN.
  5 failed acquires in a row ⇒ CRITICAL and `daemon_failure` until recovered.

---

## 8. Configuration

| Key | Default | Meaning |
|---|---|---|
| `tid_lease_sec` | 60 | timeout of the TID sweep mutex `[sga, tid]` (§6.3), `60..3600`; only matters when the holder crashes |
| `tid_batch_size` | 200 | tasks / reaped slices per transaction (`1..1000`) |
| `tid_expiry_grace_sec` | 60 | `grace` of R-RUN-4 |
| `slice_backoff_base_sec` / `slice_backoff_cap_sec` | 5 / 300 | back-off (§5.2); the cap is never below the base |
| `tid_statement_timeout_ms` | 10000 | `statement_timeout` of TID transactions, min `100` |
| `task_acquire_spread` | 4 | acquire spread window over best-priority tasks (§7.1), `1..16`, `1` = off |
| `acquired_task_release_budget` | 100 | seconds a slice release retries transient DB errors (additive back-off 2, 4, 7, 7… s + jitter), `0` = no retries |

| `ensure_task_invariants` | true | run the TID step in this process |
| `drop_expired_mutexes` / `drop_expired_slots` | true | run the expired mutex / slot cleanup steps in this process |
| `jitter_s` | 30 | the pause between daemon cycles is random in `5 .. 5 + jitter_s` seconds, `5..600` |
| `max_step_failures` | 5 | consecutive temporary failures of a daemon step before its error is escalated, `1..100` |

Out-of-range values are clamped. For numeric keys `0` means "not set" and yields the default, except `acquired_task_release_budget`
where `0` is a valid value: e.g. to effectively turn the grace or the back-off off use a small value such as `0.001`.

The cycle period is the SGA daemon cycle (`jitter_s`), shared by all daemon steps.

---

## 9. Observability

- `status_msg` catalog (≤ 64 chars, `TASK_STATUS_MSG_MAX_LEN`): `started`, `retries/failures`, `all slices ok`, `slice failed`,
  `expired before start`, `expired while running`, `antecedent missing`, `antecedent outcome`, `no slices`, `abandoned` (slice), `result too large` (slice), `invalid result` (slice). `400`/`550` messages are supplied by the caller of `task_set_bad_request` / `task_kill`.
- Log every stamp (structured, see APM logging) at INFO with `ctag` as correlation, old→new status, rule id (`R-RUN-3`…), `N/S/F/R/X/C`.
- One INFO line per TID sweep: tasks examined / stamped per target status / slices reaped / sweep duration. (No skipped-locked
  counter: the sweep takes no task row locks, §6.)
- Acquire and a normal release are NOT logged by SGA memory: the slice executor (`TaskDaemon`, §7.7) logs slice outcomes
  with `ctag` as rel. SGA memory logs only what the caller can not see: release retries (WARN) and a dropped stale release (WARN).

---

## 10. Required follow-ups on existing code (found during analysis)

1. ✅ (done in API) Releases take the `TaskAcquiredSlice` returned by acquire ([sgamemory.py](./sgamemory.py)); the release guard (§7.3) uses its `slice.run_count`, so `TaskSliceHandle` needs no `run_count`. The slice timeout is the task's `slice_timeout_sec` (`acquired.task.slice_timeout_sec`).
2. ✅ (done in API stubs) New `TaskHandle`, `task_set_bad_request`, `task_kill` (§7.5); acquire/release docstrings updated to the contracts of §5.1, §7.1, §7.3.
3. ✅ (done in DDL) `tbl_task.slice_timeout_sec` with check constraint; antecedent comment contradiction fixed; slice `120`/`500`/`run_count` semantics documented.
4. ✅ (done) Implementation in [pgsgamemory.py](./pgsgamemory.py): acquire gating (§7.1), atomic release classification (§5.1), reaper (§5.3), task batch (§6), the two terminal calls (§7.5).

---

## 11. Test plan

1. **Pure-function tests** of the rule evaluator: every row of §4.4 + each rule's boundary (`now == sd`, `now == ed`, `now == ed+grace`).
2. **Property tests**: (a) idempotence — applying evaluator twice yields no second change; (b) transitions only from the §3 allowed table;
   (c) terminal states never change; (d) status 120 never returns to 100.
3. **PG integration** (real Postgres, see [memory.pg.sql](./memory.pg.sql)): scenarios with slices driven by simulated workers.
4. **Concurrency**: 2–4 overlapping sweeps (mutex bypassed) + N workers on the same data set; assert (a) no task stamped twice per change,
   (b) final statuses equal the single-TID result, (c) concurrent admin KILL never overwritten. Sweep mutex: held during the sweep, released
   after (also on error), a live foreign mutex skips the run, a crashed holder's mutex expires after `tid_lease_sec`.
5. **Full sweep / starvation**: > `batch_size` permanently-waiting tasks do not delay later tasks: one run sweeps all pages (§6.1, §6.2).
6. **Reaper**: killed worker ⇒ slice reaped → retried → task reaches expected terminal status; stale release rejected (§7.3).
7. **Antecedent**: matrix of §4.3 incl. deleted antecedent, cycle, self-reference; terminal antecedent with slices in flight (autofail, kill): waits, then starts,
   also when the last in-flight slice ends in `120` or is reaped.
8. **Task-level calls** (§7.5): `task_set_bad_request` / `task_kill` on each non-terminal status → 400/550; on terminal or unknown task → `False`, no change;
   race with the TID stamp (exactly one wins); `status_msg` truncation to 64 chars; error details land in `status_data` (and are subject to the 256 KB check); slices untouched.
9. **Slice timeout** (§5.3): per-task `slice_timeout_sec` honored by the reaper (two tasks with different values); check constraint rejects `0` and `86400+1`.
10. **Slice reset** (§7.6): 500 → 120 keeps `run_count`/`result`; the rerun succeeds the task, or fails to `500` at once; repeatable; past `ed_utc` ⇒ `600`;
    refused (False, no change) for AUTOFAIL, terminal task, slice not `500`, unknown/mismatched handle.
11. **Generic plans** (§7.1): the hot SQL `PREPARE`d with `plan_cache_mode = force_generic_plan` and `enable_seqscan = off` uses its
    partial index (acquire: `idx_task_runq` + `idx_taskslice_pending`, reaper: `idx_taskslice_inflight`, TID page: `idx_task_active`);
    acquire never sorts the task backlog; a status bound as a parameter loses the partial index (self check).
12. **Idempotent create** (§5.4): same `ctag` ⇒ `409` and nothing inserted, also when racing or when the task is already terminal; `ctag` validation.

---

## 12. Decisions

| ID | Decision | Rationale / alternative |
|---|---|---|
| D1 | Slice `500` is **final**; 120-vs-500 decided atomically at release/reap. | Simplest, TID needs no `retry_limit` join. Alt: worker writes 500 and TID requeues → needs a 500-with-retries "transient" state and 2 writers per slice. |
| D2 | Autofail counts only **permanent** slice failures. | `retry_limit` would otherwise be meaningless in mode 0. |
| D3 | TID gates `0 → 100`; acquire requires task `100/120`. | Gives `sd_utc`/antecedent/stale logic one owner. Cost: start latency ≤ one cycle. |
| D4 | Unusable antecedent ⇒ **600 STALE** (not 500). | The task itself never ran; matches "deleted antecedent ⇒ stale". |
| D5 | Running task past `ed_utc` ⇒ 600 only if nothing in flight and no permanent failures; else wait / manual. | Keeps manual-mode contract; avoids killing live work. |
| D6 | Keyset paging by `gdid` over partial index `idx_task_active`, full sweep per run; acquire via partial `idx_task_runq` + `idx_taskslice_pending (g_task, seq)` (single statement: top task with eligible work, then its lowest-seq slice, no backlog sort); reaper via partial `idx_taskslice_inflight (start_utc)`. | Avoids starvation and full scans of terminal history. |
| D7 | Zero slices ⇒ **400** by TID. | An empty task would otherwise vacuously "succeed". |
| D8 | `ed_utc` = "do not start after"; never a deadline for in-flight work (was Q1). | Task not started by `ed_utc` becomes `600`. |
| D9 | No cascade of task terminal status to slices; unstarted slices stay `0` (was Q3). | They never ran; the history stays truthful. |
| D10 | `slice_timeout_sec` is a column of `tbl_task`, set at creation, identical for all slices (was Q4). | Reaper joins task; no global config. |
| D11 | Any terminal non-200 antecedent (`4xx/5xx/6xx`) satisfies `antecedent_success = false` (was Q2). | §4.3. |
| D12 | Back-off defaults confirmed: `min(cap, base*2^(n-1))` + jitter (was Q5). | §5.2. |
| D13 | `400` and `550` are set only by the task-level SGA calls `task_set_bad_request` / `task_kill`; the TID never writes `550` and writes `400` only for "no slices" (was Q6). | §7.5. |
| D14 | Terminal exception details of a task (`task_set_bad_request`/`task_kill`) are stored in `tbl_task.status_data` (`jsonb`); `status_msg` is only a short summary (≤ 64 chars). | Error details do not fit 64 chars; `status_data` exists in the DDL for exactly this. |
| D15 | Authorization of `task_kill` / `task_set_bad_request` callers (not modelled in the memory layer) will be protected by Azos permissions when we add them |
| D16 | `Ambient.utc_now()` is the sole clock; the DB server clock is never used. No skew tolerance on the reaper. | `sd_utc`/`ed_utc` come from the creating host anyway; `Ambient` is controllable (own NTP) and mockable in tests; NTP skew (≤ 0.5 s) is negligible against `slice_timeout_sec` (120+ min expected) and `grace`. |
| D17 | TID sweeps run under the advisory SGA mutex `[sga, tid]` (set → sweep → release in `finally`); task rows are read without locks. | Cuts cluster load to one sweeping process at a time and removes WAL for unchanged tasks; correctness rests on the observed-status guard, so a lost mutex (UNLOGGED table, failover) only costs a duplicate sweep. Alt: row locks with `SKIP LOCKED` in every process (old design) - N× reads and lock WAL on every live task each cycle. |
| D18 | MANUAL tasks with a failed slice stay stuck (no auto-expiry); the admin reruns a slice via `task_slice_reset` (500 → 120, `run_count` kept = one more try, allowed past `ed_utc`) or kills the task. | User decision: stuck manual tasks are surfaced on the admin UI. Keeping `run_count` preserves the release guard (§7.3); a fresh retry budget would need DDL. |
| D19 | A dependent task also waits for slices in flight (`100`, not `120`) of its terminal antecedent (R-NEW-5). | "Completed" must mean that no antecedent work is running, else e.g. a cleanup task would run alongside it. |
| D20 | `ctag` is supplied by the task creator and unique: the idempotency key of `task_create`; a duplicate fails with `409`, the existing task is not returned (§5.4). | A lost commit response made a retried create produce a duplicate task. Returning the existing task could hide a `ctag` reused for different work. |


