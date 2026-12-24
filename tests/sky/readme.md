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
