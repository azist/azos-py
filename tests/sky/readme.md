# Sky Tests

## PgSGAMemory DB Tests Setup

`PgSGAMemory` integration tests (`pgsgamemory_*_tests.py`) run against a **local** PostgreSQL database
created beforehand from `src/azos/sky/memory.pg.sql` (the tests never create the database).
When that script changes, drop and recreate the database. See `pgsgamemory_harness.py` for details.

```bash
psql -h localhost -U <user> -v db_name=sga_memory -f src/azos/sky/memory.pg.sql
```

The connection string comes from the environment variable `AZ_SGA_PG_TEST_DSN`. Never commit credentials.
When the variable is not set, the DB tests are **skipped**.

```bash
# ~/.bashrc (or Fedora: ~/.bashrc.d/azos-test.sh with chmod 600)
export AZ_SGA_PG_TEST_DSN='postgresql://<user>:<password>@127.0.0.1:5432/sga_memory'
```

For the VS Code Test Explorer also put the line (without `export`) into the git-ignored `.env` at the repo root:

```
AZ_SGA_PG_TEST_DSN=postgresql://<user>:<password>@127.0.0.1:5432/sga_memory
```

> ATTENTION: every test TRUNCATES all SGA tables. The harness refuses non-local hosts
> unless `AZ_SGA_PG_TEST_ALLOW_REMOTE=1` is set.
>
> All DB tests share these tables: never run two DB test sessions at the same time.


## Run

See [../readme.md](../readme.md) for filtering, console output and logging options.

```bash
uv run pytest tests/sky                                   # all
uv run pytest tests/sky -k mutex                          # one area: mutex, slot, acquire, release, tid ...
uv run pytest tests/sky/pgsgamemory_mutex_tests.py -v -s  # one file with names and logs

# only the tests which need no DB
uv run pytest tests/sky/ctree_tests.py tests/sky/sgamemory_steps_tests.py tests/sky/pgsgamemory_task_{eval,unit}_tests.py
```

If DB tests show as SKIPPED, `AZ_SGA_PG_TEST_DSN` is not set in that shell: check with `echo $AZ_SGA_PG_TEST_DSN`.


## What is covered

DB tests do not wait for time to pass: the harness `clock_shift(seconds)` moves the SGA clock past expirations, start dates, back-offs
and slice timeouts, and tests run the TID cycle directly (`self.tid(mem)`).

| File | DB | Covers |
|---|---|---|
| `ctree_tests.py` | no | config tree navigation |
| `sgamemory_steps_tests.py` | no | daemon cycle `do_work`/`_run_step`: step isolation, error escalation and recovery, stopping |
| `pgsgamemory_task_eval_tests.py` | no | TID rule evaluator `evaluate_task`: PRD §4.4 truth table, time boundaries, antecedent matrix, properties |
| `pgsgamemory_task_unit_tests.py` | no | transient error classification, acquire record split, config clamping, spread rotation, release retry loop, mutex/slot DB error wrapping |
| `tasks_tests.py` | partly | `TaskDaemon`: naming, outcomes, timeout, parallelism, acquire/release errors, logging, stopping (fake memory); end-to-end (DB) |
| `pgsgamemory_mutex_tests.py` | yes | set, conflict (429), takeover of expired, races, release (also after close), drop cycle, list |
| `pgsgamemory_slot_tests.py` | yes | set/get/delete, last-wins, `gdid` version check, expiry, drop cycle, list, 1 MB limit, get on inactive memory (503) |
| `pgsgamemory_task_crud_tests.py` | yes | create, unique `ctag` (duplicate = 409), info, list, slice list/info, kill, bad request |
| `pgsgamemory_task_acquire_tests.py` | yes | acquire gates, seq order, priority, spread, back-off, concurrent workers |
| `pgsgamemory_task_release_tests.py` | yes | returned status, 120 vs 500, stale release, lost response, read-only node after failover, oversized/invalid result, bad characters |
| `pgsgamemory_task_reset_tests.py` | yes | admin slice rerun `task_slice_reset`: 500 -> 120 for MANUAL tasks, one more try, past end date -> 600, refusals |
| `pgsgamemory_task_plan_tests.py` | yes | generic query plans (PREPARE + `force_generic_plan`): acquire/reaper/TID page use their partial indexes, no backlog sort, point statements indexed; self check |
| `pgsgamemory_task_tid_tests.py` | yes | TID end to end: start, antecedents (also with slices still in flight), success/fail/manual/expiry, reaper, full sweep, sweep mutex (also on shutdown), overlapping sweeps |
