"""
Provides custom exceptions, structured error dumps (`dump_error_into_dict`) and validation boilerplate (Validol)

Copyright (C) 2023 Azist, MIT License
"""

from collections.abc import Callable, Sequence
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
import math
import os
import traceback
from typing import Any

from azos.utils import as_datetime, sanitize_storable_text


class AzosError(Exception):
    """Exception thrown by Azos interop code

    Attributes:
        topic -- exception topic string
        frm -- string specifier of the "from" place in code/system/component
        src -- error/source code (int)
        message -- explanation of the error
    """

    def __init__(self, message: str ="Azos unspecified error", topic: str = "azos", frm: str = "", src: int = 0, status_code: int = 500):
        self.topic = topic
        self.frm = frm
        self.src = src
        self.message = message
        self.status_code = status_code
        super().__init__(self.message)


class ValidolError(AzosError):
    """Exception thrown by Validol validation logic for a single field error.

    Attributes:
        field -- field name that failed validation
        schema -- validation schema name (stored in AzosError.frm)
    """

    def __init__(self, schema: str, field: str, message: str, src: int = 0, status_code: int = -1):
        self.field = field
        super().__init__(message=message, topic="validol", frm=schema, src=src, status_code=status_code if status_code > 0 else 422)

    @property
    def schema(self) -> str:
        """Validation schema name (alias for `frm`)"""
        return self.frm

    def __str__(self) -> str:
        return f"[{self.frm}.{self.field}] {self.message}"

    def __repr__(self) -> str:
        return f"ValidolError(schema={self.frm!r}, field={self.field!r}, message={self.message!r}, src={self.src})"


class ValidolBatchError(ExceptionGroup[ValidolError], AzosError):
    """Aggregate validation exception containing multiple `ValidolError` instances.

    Follows the Python 3.11+ `ExceptionGroup` (PEP 654) convention for
    batch/aggregate exceptions. This enables the `except*` syntax for
    structured matching of individual validation errors.

    Usage with `except*`::

        try:
            validol.throw()
        except* ValidolError as eg:
            for err in eg.exceptions:
                print(err.field, err.message)

    Attributes:
        schema -- validation schema name (stored in AzosError.frm)
        errors -- tuple of contained `ValidolError` instances
    """

    # ExceptionGroup.__new__ requires (message, exceptions) positional args.
    # We override __new__ because ExceptionGroup is immutable after creation.
    def __new__(cls, schema: str, errors: list[ValidolError], src: int = 0):
        msg = f"Validation of `{schema}` failed with {len(errors)} error(s)"
        instance = super().__new__(cls, msg, errors)
        return instance

    def __init__(self, schema: str, errors: list[ValidolError], src: int = 0, status_code: int = -1):
        # ExceptionGroup is already initialized in __new__, we just set Azos fields
        self.topic = "validol"
        self.frm = schema
        self.src = src
        self._message = f"Validation of `{schema}` failed with {len(errors)} error(s)"
        self.field = "*"
        self.status_code = status_code if status_code > 0 else 422

    @property
    def schema(self) -> str:
        """Validation schema name (alias for `frm`)"""
        return self.frm

    @property
    def errors(self) -> tuple[ValidolError | ExceptionGroup[ValidolError], ...]:
        """Tuple of contained validation errors (alias for `exceptions`)"""
        return self.exceptions

    def derive(self, excs: Sequence[BaseException]) -> "ValidolBatchError":
        """Required by ExceptionGroup to create subgroups of the same type"""
        return ValidolBatchError(schema=self.frm, errors=list(excs), src=self.src)  # type: ignore[arg-type]

    def __str__(self) -> str:
        lines = [f"Validation of `{self.frm}` failed with {len(self.exceptions)} error(s):"]
        for i, err in enumerate(self.exceptions, 1):
            lines.append(f"  {i}. {err}")
        return "\n".join(lines)

    def __repr__(self) -> str:
        return (f"ValidolBatchError(schema={self.frm!r}, "
                f"errors={list(self.exceptions)!r}, src={self.src})")



#region *** Error dumps ***

# Progressively tighter dump limits tried in order until the dump fits `max_str_size`:
# (trace chars (None = all, 0 = drop), message chars (None = all), cause depth, group items).
# Stack traces are shrunk first (turned into "start ... end" snippets), then messages, then cause chains and groups
_DUMP_LIMITS = (
    (None, None, 8, 32),
    (4000, None, 8, 32),
    (2000, None, 8, 16),
    (1000, 4000, 4, 16),
    (500, 2000, 4, 8),
    (250, 1000, 2, 8),
    (0, 500, 2, 4),
    (0, 250, 1, 2),
    (0, 100, 0, 0),
)


def dump_error_into_dict(err: BaseException, max_str_size: int = 8000, dump_level: int = 100) -> dict:
    """
    Dumps an exception into a JSON-ready dict (a DAG of str/int/None values, lists and dicts only, never cyclic),
    e.g. to store it in a `jsonb` column or return it in an API response. Characters which can not be stored (NUL, lone
    surrogates) are escaped by `sanitize_storable_text`; values of other types (e.g. a non-int `AzosError.src`) become text.

    `max_str_size` is the approximate total length of all strings including key names (an estimate of the JSON size,
    not exact). When the dump does not fit, stack traces are progressively shrunk into `start ... end` snippets, then
    messages, then the cause chain and exception group items are cut.

    `dump_level` controls the disclosure:
      - 0: public - `type` (class name), `msg`, `status_code` of `AzosError`, `group` items. NO stack info or causes,
        which may leak private process details to public users;
      - 1: + module-qualified `type`, `azos` details (`topic`, `frm`, `src`, `status_code`) and the `frame` that threw
        (file name, line, function);
      - 2: + the `frame` source line and full file path, and the `cause` chain (`__cause__` / implicit `__context__`);
      - 3 and above (100 = full): + the `trace` text of the whole stack
    """
    for trace_cap, msg_cap, depth, group_cap in _DUMP_LIMITS:
        result = _storable(_dump_error(err, dump_level, trace_cap, msg_cap, depth, group_cap, set()))
        if _est_size(result) <= max_str_size:
            return result
    return _storable({"type": _snip(type(err).__name__, 100), "msg": _snip(_err_msg(err), 100)})  # hard floor


def _dump_error(err: BaseException, level: int, trace_cap: int | None, msg_cap: int | None,
                depth: int, group_cap: int, seen: set[int]) -> dict:
    seen.add(id(err))
    cls = type(err)
    result: dict[str, Any] = {
        "type": cls.__name__ if level <= 0 or cls.__module__ == "builtins" else f"{cls.__module__}.{cls.__qualname__}",
        "msg": _snip(_err_msg(err), msg_cap),
    }

    if isinstance(err, ValidolError): result["field"] = err.field  # public: tells the caller which field is bad

    if isinstance(err, AzosError):
        if level <= 0:
            result["status_code"] = err.status_code
        else:
            result["azos"] = {"topic": err.topic, "frm": err.frm, "src": err.src, "status_code": err.status_code}

    if level >= 1 and err.__traceback__ is not None:
        frames = traceback.extract_tb(err.__traceback__)
        if frames:
            last = frames[-1]  # the frame that threw
            frame: dict[str, Any] = {"file": last.filename if level >= 2 else os.path.basename(last.filename),
                                     "line": last.lineno, "func": last.name}
            if level >= 2 and last.line: frame["code"] = _snip(last.line, 256)
            result["frame"] = frame
            if level >= 3 and trace_cap != 0:
                result["trace"] = _snip("".join(traceback.format_list(frames)), trace_cap)

    if isinstance(err, BaseExceptionGroup) and group_cap > 0:
        items = [e for e in err.exceptions if id(e) not in seen]
        result["group"] = [_dump_error(e, level, trace_cap, msg_cap, depth, group_cap, seen) for e in items[:group_cap]]
        if len(items) > group_cap: result["group_more"] = len(items) - group_cap

    if level >= 2 and depth > 0:
        cause = err.__cause__ if err.__cause__ is not None else (None if err.__suppress_context__ else err.__context__)
        if cause is not None and id(cause) not in seen:
            result["cause"] = _dump_error(cause, level, trace_cap, msg_cap, depth - 1, group_cap, seen)

    return result


def _storable(obj: Any) -> Any:
    """Returns a copy of a dump which is safe to encode as JSON and to store: see `dump_error_into_dict`"""
    if isinstance(obj, str): return sanitize_storable_text(obj)
    if isinstance(obj, dict): return {k: _storable(v) for k, v in obj.items()}
    if isinstance(obj, list): return [_storable(v) for v in obj]
    if obj is None or isinstance(obj, int) or (isinstance(obj, float) and math.isfinite(obj)): return obj
    try:
        return sanitize_storable_text(str(obj))
    except Exception:  # a broken __str__ must not break the dump
        return f"<unprintable {type(obj).__name__}>"


def _err_msg(err: BaseException) -> str:
    """Error message text: `str(err)`, except `ExceptionGroup` whose str() appends the sub-exception count"""
    if isinstance(err, BaseExceptionGroup): return str(err.message)
    try:
        return str(err)
    except Exception:  # a broken __str__ must not break the dump
        return f"<unprintable {type(err).__name__}>"


def _snip(text: str, cap: int | None) -> str:
    """Returns `text` or, when longer than `cap`, its `start ... end` snippet of about `cap` chars"""
    if cap is None or len(text) <= cap: return text
    half = max(1, (cap - 5) // 2)
    return f"{text[:half]} ... {text[-half:]}"


def _est_size(obj: Any) -> int:
    """Approximate JSON size of a dump: string lengths (incl. key names) plus a little syntax overhead"""
    if isinstance(obj, str): return len(obj) + 2
    if isinstance(obj, dict): return 2 + sum(len(k) + 4 + _est_size(v) for k, v in obj.items())
    if isinstance(obj, list): return 2 + sum(1 + _est_size(v) for v in obj)
    return 6  # int / None / bool

#endregion


class Validol:
    """Reusable validation logic that inspects target object fields via getattr"""

    def __init__(self, target: Any):
        self._target = target
        self._errors: list[ValidolError] | None = None


    @property
    def target(self) -> Any:
        """Validation target object"""
        return self._target


    def emit(self, error: ValidolError) -> "Validol":
        """Appends a validation error to the batch"""
        if not self._errors:
            self._errors = []

        self._errors.append(error)
        return self


    def throw(self) -> None:
        """Raises `ValidolBatchError` (ExceptionGroup) if any validation errors were emitted.

        The raised exception is an `ExceptionGroup` and can be caught with `except*`.
        """
        if self._errors:
            raise ValidolBatchError(
                schema=self._target.__class__.__name__,
                errors=self._errors,
                src=0)


    def that(self, predicate: Callable[["Validol"], None]) -> "Validol":
        """Invokes a custom validation lambda/function passing this Validol instance.

        The predicate receives the Validol instance and can emit errors via `self.emit()`.
        Returns self for fluent chaining.

        Example::

            Validol(obj) \\
                .is_str("name", required=True, min=1, max=100) \\
                .that(lambda v: v.emit(ValidolError("MySchema", "x", "X must be odd")) if v.target.x % 2 == 0 else None) \\
                .throw()
        """
        predicate(self)
        return self


    def test(self, message: str, predicate: Callable[["Validol"], bool]) -> "Validol":
        """Validates that a custom predicate returns True, emitting an error if it returns False.

        Similar to `that()` but auto-emits a `ValidolError` when the predicate returns False,
        so callers don't need to call `emit()` themselves.
        The field is always set to ``"*"`` because the predicate may analyze multiple fields.

        Example::

            Validol(obj) \\
                .test("Must be adult", lambda v: v.target.age >= 18) \\
                .throw()
        """
        if not predicate(self):
            self.emit(ValidolError(
                schema=self._target.__class__.__name__,
                field="*",
                message=message))
        return self


    def is_str(self, attr: str, required: bool, min: int, max: int) -> "Validol":
        val = getattr(self._target, attr, None)

        if val is not None and not isinstance(val, str):
            self.emit(ValidolError(
                schema=self._target.__class__.__name__,
                field=attr,
                message=f"Field '{attr}' must contain a string value"))
            return self

        if val is None or not val.strip():
            if required:
                self.emit(ValidolError(
                    schema=self._target.__class__.__name__,
                    field=attr,
                    message=f"String field '{attr}' must be a non-blank"))
            return self

        vl = len(val)

        if vl < min:
            self.emit(ValidolError(
                schema=self._target.__class__.__name__,
                field=attr,
                message=f"String field '{attr}' must be at least {min} chars long"))
            return self

        if vl > max:
            self.emit(ValidolError(
                schema=self._target.__class__.__name__,
                field=attr,
                message=f"String field '{attr}' must be at most {max} chars long"))
            return self

        return self


    def is_int(self, attr: str, required: bool, min: int | None = None, max: int | None = None) -> "Validol":
        """Validates that a field contains an integer value.

        When `required` is False and the value is None, validation passes.
        When present, the value must be an int (bool excluded) and within [min..max] bounds.
        """
        val = getattr(self._target, attr, None)
        schema = self._target.__class__.__name__

        if val is None:
            if required:
                self.emit(ValidolError(schema=schema, field=attr,
                    message=f"Int field '{attr}' is required"))
            return self

        # bool is subclass of int, but we do not accept it as integer
        if not isinstance(val, int) or isinstance(val, bool):
            self.emit(ValidolError(schema=schema, field=attr,
                message=f"Field '{attr}' must contain an int value"))
            return self

        if min is not None and val < min:
            self.emit(ValidolError(schema=schema, field=attr,
                message=f"Int field '{attr}' must be >= {min}"))
            return self

        if max is not None and val > max:
            self.emit(ValidolError(schema=schema, field=attr,
                message=f"Int field '{attr}' must be <= {max}"))
            return self

        return self


    def is_float(self, attr: str, required: bool, min: float | None = None, max: float | None = None) -> "Validol":
        """Validates that a field contains a float (or int-coercible-to-float) value.

        When `required` is False and the value is None, validation passes.
        When present, the value must be int or float (bool excluded) and within [min..max] bounds.
        """
        val = getattr(self._target, attr, None)
        schema = self._target.__class__.__name__

        if val is None:
            if required:
                self.emit(ValidolError(schema=schema, field=attr,
                    message=f"Float field '{attr}' is required"))
            return self

        # Accept int or float, but not bool
        if isinstance(val, bool) or not isinstance(val, (int, float)):
            self.emit(ValidolError(schema=schema, field=attr,
                message=f"Field '{attr}' must contain a float value"))
            return self

        fval = float(val)

        if min is not None and fval < min:
            self.emit(ValidolError(schema=schema, field=attr,
                message=f"Float field '{attr}' must be >= {min}"))
            return self

        if max is not None and fval > max:
            self.emit(ValidolError(schema=schema, field=attr,
                message=f"Float field '{attr}' must be <= {max}"))
            return self

        return self


    def is_decimal(self, attr: str, required: bool, min: Decimal | float | None = None, max: Decimal | float | None = None) -> "Validol":
        """Validates that a field contains a Decimal value.

        When `required` is False and the value is None, validation passes.
        When present, the value must be a Decimal (or int/float/str coercible to Decimal)
        and within [min..max] bounds.
        """
        val = getattr(self._target, attr, None)
        schema = self._target.__class__.__name__

        if val is None:
            if required:
                self.emit(ValidolError(schema=schema, field=attr,
                    message=f"Decimal field '{attr}' is required"))
            return self

        # Try to coerce to Decimal: accept Decimal, int, float, numeric str
        if isinstance(val, bool):
            self.emit(ValidolError(schema=schema, field=attr,
                message=f"Field '{attr}' must contain a Decimal value"))
            return self

        try:
            dval = Decimal(val) if not isinstance(val, Decimal) else val
        except (InvalidOperation, TypeError, ValueError):
            self.emit(ValidolError(schema=schema, field=attr,
                message=f"Field '{attr}' must contain a Decimal value"))
            return self

        if min is not None and dval < Decimal(str(min)):
            self.emit(ValidolError(schema=schema, field=attr,
                message=f"Decimal field '{attr}' must be >= {min}"))
            return self

        if max is not None and dval > Decimal(str(max)):
            self.emit(ValidolError(schema=schema, field=attr,
                message=f"Decimal field '{attr}' must be <= {max}"))
            return self

        return self


    def is_bool(self, attr: str, required: bool) -> "Validol":
        """Validates that a field contains a boolean value.

        When `required` is False and the value is None, validation passes.
        When present, the value must be strictly a bool (not int or other truthy/falsy types).
        """
        val = getattr(self._target, attr, None)
        schema = self._target.__class__.__name__

        if val is None:
            if required:
                self.emit(ValidolError(schema=schema, field=attr,
                    message=f"Bool field '{attr}' is required"))
            return self

        if not isinstance(val, bool):
            self.emit(ValidolError(schema=schema, field=attr,
                message=f"Field '{attr}' must contain a bool value"))
            return self

        return self


    def is_date(self, attr: str, required: bool,
                min: date | datetime | None = None, max: date | datetime | None = None) -> "Validol":
        """Validates that a field contains a date or datetime value within optional [min..max] bounds.

        When `required` is False and the value is None, validation passes.
        `date` and `datetime` are interchangeable for both the value and the bounds: a plain `date` is a
        datetime at 00:00:00, and comparison is always by full date and time.
        No time zone conversion is ever done: the value and each bound must be in the same time zone
        (both naive, or both aware with the same UTC offset), otherwise a `ValidolError` is emitted.
        A plain `date` has no zone, so it is taken in the time zone of the datetime it is compared with.
        """
        schema = self._target.__class__.__name__
        val = self._get_date(schema, attr, required)
        if val is None: return self
        return self._check_date_range(schema, attr, val, min, max)


    def is_utc_date(self, attr: str, required: bool,
                    min: date | datetime | None = None, max: date | datetime | None = None) -> "Validol":
        """Validates that a field contains a UTC date or datetime value within optional [min..max] bounds.

        Same as `is_date` (date/datetime interchangeable, a plain `date` = 00:00:00) but the value must be UTC:
        a naive value is assumed to be UTC; an aware value must have a zero UTC offset, otherwise a `ValidolError`
        is emitted (no conversion is done). Bounds are UTC too (naive = UTC); a bound with a non-zero offset is a bug
        in the calling code and raises `ValueError`. Naive and UTC-aware values/bounds compare with each other.
        """
        for name, bound in (("min", min), ("max", max)):
            if bound is not None and not Validol._is_utc(bound):
                raise ValueError(f"Validol.is_utc_date('{attr}') {name} constraint must be UTC, got {bound!r}")

        schema = self._target.__class__.__name__
        val = self._get_date(schema, attr, required)
        if val is None: return self

        if not Validol._is_utc(val):
            self.emit(ValidolError(schema=schema, field=attr,
                message=f"Date field '{attr}' must be UTC (naive or UTC time zone), "
                        f"got UTC offset {as_datetime(val).utcoffset()}"))
            return self

        # all sides are UTC: dropping the (zero offset) zone converts nothing and makes naive/aware comparable
        return self._check_date_range(schema, attr, Validol._naive(val), Validol._naive_null(min), Validol._naive_null(max),
                                      min_label=min, max_label=max)


    @staticmethod
    def _is_utc(d: date) -> bool:
        """True for a plain date, a naive datetime (assumed UTC) or an aware datetime with zero UTC offset"""
        if not isinstance(d, datetime) or d.tzinfo is None: return True
        offset = d.utcoffset()
        return offset is None or offset.total_seconds() == 0


    @staticmethod
    def _naive(d: date) -> datetime:
        """A UTC date/datetime as a naive datetime (only for values already known to be UTC: drops a zero offset)"""
        return as_datetime(d).replace(tzinfo=None)


    @staticmethod
    def _naive_null(d: date | None) -> datetime | None:
        return None if d is None else Validol._naive(d)


    def _get_date(self, schema: str, attr: str, required: bool) -> date | None:
        """
        Returns the date/datetime value of `attr` to check further, or None to stop: the value is absent (an error
        is emitted when `required`) or it is not a date/datetime (an error is emitted)
        """
        val = getattr(self._target, attr, None)
        if val is None:
            if required:
                self.emit(ValidolError(schema=schema, field=attr,
                    message=f"Date field '{attr}' is required"))
            return None

        if not isinstance(val, date):  # datetime is a subclass of date
            self.emit(ValidolError(schema=schema, field=attr,
                message=f"Field '{attr}' must contain a date or datetime value"))
            return None

        return val


    def _check_date_range(self, schema: str, attr: str, val: date,
                          min: date | None, max: date | None, *,
                          min_label: Any = None, max_label: Any = None) -> "Validol":
        """Checks `val` against the bounds by full date and time in the same time zone (see `is_date`)"""
        for name, bound, label, sign in (("min", min, min_label, ">="), ("max", max, max_label, "<=")):
            if bound is None: continue

            v, b = as_datetime(val), as_datetime(bound)
            # a plain date has no zone: take it in the zone of the other side (attaching a zone is not a conversion)
            if not isinstance(bound, datetime): b = b.replace(tzinfo=v.tzinfo)
            elif not isinstance(val, datetime): v = v.replace(tzinfo=b.tzinfo)

            # same zone = both naive, or the same tzinfo (offsets may differ across DST), or the same UTC offset
            same_zone = (v.tzinfo is None) == (b.tzinfo is None) and \
                        (v.tzinfo is None or v.tzinfo == b.tzinfo or v.utcoffset() == b.utcoffset())
            if not same_zone:
                self.emit(ValidolError(schema=schema, field=attr,
                    message=f"Date field '{attr}' and its {name} constraint must be in the same time zone"))
                return self

            if not (v >= b if sign == ">=" else v <= b):
                self.emit(ValidolError(schema=schema, field=attr,
                    message=f"Date field '{attr}' must be {sign} {bound if label is None else label}"))
                return self

        return self
