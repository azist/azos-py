# Tests

Run from the project root using `uv` and [pytest](https://docs.pytest.org). Test files are named `*_tests.py` or `test_*.py`.

```bash
uv run pytest           # everything
uv run pytest -q        # less output
```

## Filter

```bash
uv run pytest tests/sky                             # one directory
uv run pytest tests/atom_tests.py                   # one file
uv run pytest tests/atom_tests.py::test_decode_01   # one test
uv run pytest -k expired                            # by name, anywhere
uv run pytest tests/db -k "timeout and not pool"    # by name in a directory
uv run pytest --ignore=tests/sky                    # all but a directory
```

Tests in a class need its name too: `file.py::TestClass::test_name`. Add `--co -q` to only list what would run.

## Console output and logging

Azos writes its logs to stdout as JSON lines, so logs and `print()` output are shown or hidden together.
By default they are hidden and only printed for failed tests.

```bash
uv run pytest tests/sky -v                    # name and result of each test
uv run pytest tests/sky -s                    # logging ON: print() and logs as tests run
uv run pytest tests/sky -rP                   # same, but grouped by test at the end
uv run pytest tests/sky --show-capture=no     # logging OFF, even for failed tests

# print() output without the logs
uv run pytest tests/sky -v -s | sed '/^{"id"/d; s/{"id".*//'
```

The pytest `log_cli` options have no effect on tests which use the Azos logger; use `-s`.

## Troubleshoot

```bash
uv run pytest -x            # stop at the first failure
uv run pytest --lf          # rerun only the tests which failed last time
uv run pytest --tb=long -l  # full tracebacks with local variables
uv run pytest -rs           # why tests were skipped
```

Database tests in `tests/sky` are skipped unless configured, see [sky/readme.md](sky/readme.md).
