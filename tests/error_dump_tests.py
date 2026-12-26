"""
Tests of `dump_error_into_dict`: disclosure levels, structure (JSON-ready DAG), cause chains, groups and size limiting
Copyright (C) 2023 Azist, MIT License
"""

import json

import pytest

from azos.exceptions import AzosError, Validol, ValidolBatchError, dump_error_into_dict
from azos.exceptions import _est_size  # pyright: ignore[reportPrivateUsage]


def _raise(err: BaseException) -> BaseException:
    """Raises and catches `err` so it carries a traceback"""
    try:
        raise err
    except BaseException as caught:
        return caught


def _inner():
    raise ValueError("bad value")


def _wrapped() -> AzosError:
    """AzosError raised `from` a ValueError thrown two frames deeper"""
    try:
        try:
            _inner()
        except ValueError as e:
            raise AzosError("wrapped", topic="tpc", frm="frm1", src=42, status_code=503) from e
    except AzosError as caught:
        return caught
    raise AssertionError("unreachable")


def _walk(obj, path="$"):
    """Asserts the dump only holds JSON primitives, lists and dicts with str keys"""
    if isinstance(obj, dict):
        for k, v in obj.items():
            assert isinstance(k, str), path
            _walk(v, f"{path}.{k}")
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            _walk(v, f"{path}[{i}]")
    else:
        assert obj is None or isinstance(obj, (str, int)) and not isinstance(obj, bool), (path, obj)


class TestLevels:

    def test_level0_public(self):
        """Level 0: no stack info, no causes, no internal azos fields"""
        d = dump_error_into_dict(_wrapped(), dump_level=0)
        assert d == {"type": "AzosError", "msg": "wrapped", "status_code": 503}

    def test_level0_plain_exception(self):
        d = dump_error_into_dict(_raise(KeyError("k")), dump_level=0)
        assert d == {"type": "KeyError", "msg": "'k'"}

    def test_level1_minimum_internal(self):
        d = dump_error_into_dict(_wrapped(), dump_level=1)
        assert d["type"] == "azos.exceptions.AzosError"
        assert d["azos"] == {"topic": "tpc", "frm": "frm1", "src": 42, "status_code": 503}
        assert d["frame"] == {"file": "error_dump_tests.py", "line": d["frame"]["line"], "func": "_wrapped"}
        assert "cause" not in d and "trace" not in d

    def test_level2_cause_and_code(self):
        d = dump_error_into_dict(_wrapped(), dump_level=2)
        assert d["frame"]["file"].endswith("tests/error_dump_tests.py")
        assert "raise AzosError" in d["frame"]["code"]
        assert d["cause"]["type"] == "ValueError" and d["cause"]["msg"] == "bad value"
        assert d["cause"]["frame"]["func"] == "_inner"  # the frame that threw
        assert "trace" not in d and "trace" not in d["cause"]

    def test_level3_trace(self):
        d = dump_error_into_dict(_wrapped(), dump_level=3)
        assert "_wrapped" in d["trace"] and "_inner" in d["cause"]["trace"]

    def test_level100_full(self):
        assert dump_error_into_dict(_wrapped()) == dump_error_into_dict(_wrapped(), dump_level=100)

    def test_not_raised_has_no_frame(self):
        d = dump_error_into_dict(RuntimeError("never raised"))
        assert d == {"type": "RuntimeError", "msg": "never raised"}


class TestStructure:

    @pytest.mark.parametrize("level", [0, 1, 2, 3, 100])
    def test_json_ready_dag(self, level):
        d = dump_error_into_dict(_wrapped(), dump_level=level)
        _walk(d)
        assert json.loads(json.dumps(d)) == d

    def test_implicit_context(self):
        """An error raised while handling another (no `from`) dumps the handled one as cause"""
        try:
            try:
                raise KeyError("first")
            except KeyError:
                raise RuntimeError("second")
        except RuntimeError as e:
            d = dump_error_into_dict(e)
        assert d["cause"]["type"] == "KeyError"

    def test_suppressed_context(self):
        """`raise ... from None` hides the context"""
        try:
            try:
                raise KeyError("first")
            except KeyError:
                raise RuntimeError("second") from None
        except RuntimeError as e:
            d = dump_error_into_dict(e)
        assert "cause" not in d

    def test_cycle_terminates(self):
        a, b = ValueError("a"), ValueError("b")
        a.__context__, b.__context__ = b, a
        d = dump_error_into_dict(a)
        assert d["cause"]["msg"] == "b" and "cause" not in d["cause"]

    def test_cause_depth_limited(self):
        err = ValueError("e0")
        for i in range(1, 30):
            nxt = ValueError(f"e{i}")
            nxt.__cause__ = err
            err = nxt
        d, depth = dump_error_into_dict(err), 0
        while "cause" in d:
            d, depth = d["cause"], depth + 1
        assert 0 < depth <= 8

    def test_validol_group_public(self):
        """Validation errors are dumped with their fields even at the public level"""
        class Args:
            name = ""
            age = -1
        try:
            Validol(Args()).is_str("name", True, 1, 10).is_int("age", True, 0, 100).throw()
        except ValidolBatchError as e:
            d = dump_error_into_dict(e, dump_level=0)
        assert d["type"] == "ValidolBatchError" and d["status_code"] == 422 # type: ignore
        assert d["msg"] == "Validation of `Args` failed with 2 error(s)" # type: ignore
        assert [g["field"] for g in d["group"]] == ["name", "age"] # type: ignore
        assert all(g["type"] == "ValidolError" and g["status_code"] == 422 for g in d["group"]) # type: ignore

    def test_group_items_limited(self):
        g = ExceptionGroup("many", [ValueError(f"v{i}") for i in range(100)])
        d = dump_error_into_dict(g)
        assert len(d["group"]) == 32 and d["group_more"] == 68

    def test_unprintable_message(self):
        class Bad(Exception):
            def __str__(self):
                raise RuntimeError("no")
        assert dump_error_into_dict(Bad())["msg"] == "<unprintable Bad>"


class TestSize:

    def _deep(self, n: int) -> BaseException:
        """A deep stack of alternating frames (Python collapses identical consecutive frames of plain recursion)"""
        def rec(k):
            if k == 0: raise RuntimeError("deep")
            rec2(k - 1)
        def rec2(k):
            rec(k)
        try:
            rec(n)
        except RuntimeError as e:
            return e
        raise AssertionError("unreachable")

    def test_estimate_close_to_json(self):
        d = dump_error_into_dict(_wrapped())
        est, real = _est_size(d), len(json.dumps(d))
        assert 0.7 * real <= est <= 1.3 * real

    def test_huge_message_fits(self):
        d = dump_error_into_dict(_raise(RuntimeError("x" * 1_000_000)), max_str_size=8000)
        assert _est_size(d) <= 8000 and " ... " in d["msg"]
        assert d["msg"].startswith("xxx") and d["msg"].endswith("xxx")

    def test_trace_shrinks_first(self):
        """A deep stack is snipped into start ... end first, the message stays intact"""
        err = self._deep(200)
        full = dump_error_into_dict(err, max_str_size=10_000_000)
        assert " ... " not in full["trace"]
        d = dump_error_into_dict(err, max_str_size=3000)
        assert _est_size(d) <= 3000
        assert d["msg"] == "deep" and " ... " in d["trace"] and len(d["trace"]) < len(full["trace"])
        assert d["trace"].startswith(full["trace"][:50]) and d["trace"].endswith(full["trace"][-50:])

    def test_trace_shrink_progression(self):
        """
        Shrinking the budget step by step: the trace only gets shorter, it is snipped before it is dropped,
        every dump fits its budget, and the throwing frame survives longer than the trace
        """
        err = self._deep(200)
        states = []
        for budget in (6000, 4000, 3000, 2000, 1500, 1000, 800, 600, 500, 400, 300, 200, 100):
            d = dump_error_into_dict(err, max_str_size=budget)
            assert _est_size(d) <= budget or set(d) == {"type", "msg"}  # hard floor may exceed tiny budgets
            states.append((len(d.get("trace", "")), "frame" in d))
        lengths = [n for n, _ in states]
        assert lengths == sorted(lengths, reverse=True)                # never grows back
        assert lengths[0] > 0 and lengths[-1] == 0                     # starts with a trace, ends without
        snipped = [n for n in lengths if 0 < n < lengths[0]]
        assert snipped                                                  # there were snippet states in between
        assert any(n == 0 and has_frame for n, has_frame in states)    # trace dropped, frame kept

    def test_hard_floor(self):
        d = dump_error_into_dict(_wrapped(), max_str_size=10)
        assert d == {"type": "AzosError", "msg": "wrapped"}


class TestStorable:

    def test_bad_chars_escaped(self):
        """NUL and lone surrogates are escaped at any depth: message, azos details, cause, group items"""
        try:
            raise AzosError("m\x00", frm="f\udcff") from ExceptionGroup("g\x00", [ValueError("v\udcff")])
        except AzosError as err:
            d = dump_error_into_dict(err)
        assert d["msg"] == "m\\x00" and d["azos"]["frm"] == "f\\udcff"
        assert d["cause"]["msg"] == "g\\x00" and d["cause"]["group"][0]["msg"] == "v\\udcff"
        text = json.dumps(d, ensure_ascii=False)
        assert "\x00" not in text
        text.encode("utf-8")

    def test_hard_floor_escaped(self):
        assert dump_error_into_dict(ValueError("\x00"), max_str_size=1)["msg"] == "\\x00"

    def test_odd_values_become_text(self):
        """Non-JSON values in AzosError fields do not break the dump"""
        d = dump_error_into_dict(AzosError("m", topic={1}, src=float("nan")))  # type: ignore[arg-type]
        assert d["azos"]["topic"] == "{1}" and d["azos"]["src"] == "nan" and d["azos"]["status_code"] == 500
        json.dumps(d, allow_nan=False)
