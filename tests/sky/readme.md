# Sky Tests

## PgSGAMemory DB Tests Setup

`PgSGAMemory` integration tests (`pgsgamemory_*_tests.py`) run against a **local** PostgreSQL database
created beforehand from `src/azos/sky/memory.pg.sql` (the tests never create the database).
See `pgsgamemory_harness.py` for details.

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


## Mutex Tests

Run just the mutex tests with details dumped to the console:

```bash
uv run pytest tests/sky/pgsgamemory_mutex_tests.py -v -s -rA
```

- `-v` lists each test with PASSED, FAILED or SKIPPED
- `-s` prints test output to the console as it happens instead of capturing it
- `-rA` adds a summary at the end that also shows why any test was skipped

Variations:

```bash
# show the app's log lines (INFO and up) as tests run
uv run pytest tests/sky/pgsgamemory_mutex_tests.py -v -s -o log_cli=true --log-cli-level=INFO

# run one test only
uv run pytest "tests/sky/pgsgamemory_mutex_tests.py::TestPgSGAMemoryMutex::test_set_race_over_expired_01" -v -s

# run tests whose name matches a keyword
uv run pytest tests/sky/pgsgamemory_mutex_tests.py -v -s -k expired

# on failure, show full tracebacks with local variables
uv run pytest tests/sky/pgsgamemory_mutex_tests.py -v -s --tb=long -l
```

If everything shows SKIPPED, `AZ_SGA_PG_TEST_DSN` is not set in that shell. Run `echo $AZ_SGA_PG_TEST_DSN` to check.


## Slot Tests

`pgsgamemory_slot_tests.py` (needs DB) covers RAM slots: set/get round trip (nested JSON, unicode), remaining timeout,
slots without timeout, last-wins overwrite (new gdid, one row), gdid version check on get/delete (0/None = any),
expiry boundary, drop cycle, delete, list
(filter/order/paging/`value_size`, 422 on disallowed fields), the 1 MB value limit and client-side args validation.

```bash
uv run pytest tests/sky/pgsgamemory_slot_tests.py -v -s -rA

# run one test only
uv run pytest "tests/sky/pgsgamemory_slot_tests.py::TestPgSGAMemorySlot::test_overwrite_01" -v -s
```


## Task Tests

Task tests are split by area. None of them sleep: the harness `clock_shift(seconds)` moves the SGA clock
past start dates, back-offs and slice timeouts, and tests run the TID cycle directly (`self.tid(mem)`).

| File | DB | Covers |
|---|---|---|
| `pgsgamemory_task_eval_tests.py` | no | TID rule evaluator `evaluate_task`: PRD §4.4 truth table, time boundaries, antecedent matrix, properties |
| `pgsgamemory_task_unit_tests.py` | no | transient error classification, acquire record split, config clamping, spread rotation, release retry loop, mutex/slot DB error wrapping |
| `sgamemory_steps_tests.py` | no | daemon cycle `do_work`/`_run_step`: step isolation, error escalation and recovery, stopping |
| `pgsgamemory_task_crud_tests.py` | yes | create, info, list, slice list/info, kill, bad request |
| `pgsgamemory_task_acquire_tests.py` | yes | acquire gates, seq order, priority, spread, back-off, concurrent workers |
| `pgsgamemory_task_release_tests.py` | yes | release success/failed, 120 vs 500, stale release guard, oversized result |
| `pgsgamemory_task_reset_tests.py` | yes | admin slice rerun `task_slice_reset`: 500 -> 120 for MANUAL tasks, one more try, past end date -> 600, refusals |
| `pgsgamemory_task_plan_tests.py` | yes | generic query plans (PREPARE + `force_generic_plan`): acquire/reaper/TID page use their partial indexes, no backlog sort, point statements indexed; self check |
| `pgsgamemory_task_tid_tests.py` | yes | TID end to end: start, antecedents, success/fail/manual/expiry, reaper, full sweep, sweep mutex, overlapping sweeps |

```bash
# all SGA memory tests (mutex + slots + tasks)
uv run pytest tests/sky -v -rA

# only the tests which need no DB
uv run pytest tests/sky/pgsgamemory_task_eval_tests.py tests/sky/pgsgamemory_task_unit_tests.py -v

# one area, with details dumped to the console
uv run pytest tests/sky/pgsgamemory_task_tid_tests.py -v -s -rA
```
