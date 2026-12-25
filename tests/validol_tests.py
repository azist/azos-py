"""
Tests for Validol validation: is_int, is_float, is_decimal, is_bool, is_date, is_utc_date
Copyright (C) 2023 Azist, MIT License
"""

import pytest
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from decimal import Decimal

from azos.exceptions import Validol, ValidolBatchError, ValidolError


class Stub:
    """Simple attribute bag for testing"""
    def __init__(self, **kwargs):
        for k, v in kwargs.items():
            setattr(self, k, v)


# ───────────────────────── is_int ─────────────────────────

class TestIsInt:

    def test_valid_int(self):
        s = Stub(age=25)
        Validol(s).is_int("age", required=True, min=0, max=200).throw()

    def test_valid_int_no_bounds(self):
        s = Stub(age=-999)
        Validol(s).is_int("age", required=True).throw()

    def test_valid_int_at_min_boundary(self):
        s = Stub(val=0)
        Validol(s).is_int("val", required=True, min=0, max=100).throw()

    def test_valid_int_at_max_boundary(self):
        s = Stub(val=100)
        Validol(s).is_int("val", required=True, min=0, max=100).throw()

    def test_none_optional_passes(self):
        s = Stub(age=None)
        Validol(s).is_int("age", required=False).throw()

    def test_missing_attr_optional_passes(self):
        s = Stub()
        Validol(s).is_int("age", required=False).throw()

    def test_none_required_fails(self):
        s = Stub(age=None)
        with pytest.raises(ValidolBatchError) as exc_info:
            Validol(s).is_int("age", required=True).throw()
        assert exc_info.value.errors[0].field == "age" # type: ignore
        assert "required" in str(exc_info.value.errors[0])

    def test_missing_attr_required_fails(self):
        s = Stub()
        with pytest.raises(ValidolBatchError):
            Validol(s).is_int("age", required=True).throw()

    def test_bool_rejected(self):
        s = Stub(flag=True)
        with pytest.raises(ValidolBatchError) as exc_info:
            Validol(s).is_int("flag", required=True).throw()
        assert "int value" in str(exc_info.value.errors[0])

    def test_float_rejected(self):
        s = Stub(val=3.14)
        with pytest.raises(ValidolBatchError):
            Validol(s).is_int("val", required=True).throw()

    def test_string_rejected(self):
        s = Stub(val="42")
        with pytest.raises(ValidolBatchError):
            Validol(s).is_int("val", required=True).throw()

    def test_below_min(self):
        s = Stub(val=-1)
        with pytest.raises(ValidolBatchError) as exc_info:
            Validol(s).is_int("val", required=True, min=0).throw()
        assert ">= 0" in str(exc_info.value.errors[0])

    def test_above_max(self):
        s = Stub(val=101)
        with pytest.raises(ValidolBatchError) as exc_info:
            Validol(s).is_int("val", required=True, max=100).throw()
        assert "<= 100" in str(exc_info.value.errors[0])

    def test_zero_is_valid(self):
        s = Stub(val=0)
        Validol(s).is_int("val", required=True).throw()

    def test_negative_is_valid(self):
        s = Stub(val=-42)
        Validol(s).is_int("val", required=True, min=-100, max=100).throw()


# ───────────────────────── is_float ─────────────────────────

class TestIsFloat:

    def test_valid_float(self):
        s = Stub(price=19.99)
        Validol(s).is_float("price", required=True, min=0.0, max=1000.0).throw()

    def test_valid_float_no_bounds(self):
        s = Stub(price=-0.001)
        Validol(s).is_float("price", required=True).throw()

    def test_int_accepted_as_float(self):
        s = Stub(price=10)
        Validol(s).is_float("price", required=True, min=0.0, max=100.0).throw()

    def test_none_optional_passes(self):
        s = Stub(price=None)
        Validol(s).is_float("price", required=False).throw()

    def test_missing_attr_optional_passes(self):
        s = Stub()
        Validol(s).is_float("price", required=False).throw()

    def test_none_required_fails(self):
        s = Stub(price=None)
        with pytest.raises(ValidolBatchError) as exc_info:
            Validol(s).is_float("price", required=True).throw()
        assert "required" in str(exc_info.value.errors[0])

    def test_bool_rejected(self):
        s = Stub(val=False)
        with pytest.raises(ValidolBatchError):
            Validol(s).is_float("val", required=True).throw()

    def test_string_rejected(self):
        s = Stub(val="3.14")
        with pytest.raises(ValidolBatchError):
            Validol(s).is_float("val", required=True).throw()

    def test_below_min(self):
        s = Stub(val=-0.01)
        with pytest.raises(ValidolBatchError) as exc_info:
            Validol(s).is_float("val", required=True, min=0.0).throw()
        assert ">= 0.0" in str(exc_info.value.errors[0])

    def test_above_max(self):
        s = Stub(val=100.1)
        with pytest.raises(ValidolBatchError) as exc_info:
            Validol(s).is_float("val", required=True, max=100.0).throw()
        assert "<= 100.0" in str(exc_info.value.errors[0])

    def test_at_min_boundary(self):
        s = Stub(val=0.0)
        Validol(s).is_float("val", required=True, min=0.0, max=100.0).throw()

    def test_at_max_boundary(self):
        s = Stub(val=100.0)
        Validol(s).is_float("val", required=True, min=0.0, max=100.0).throw()


# ───────────────────────── is_decimal ─────────────────────────

class TestIsDecimal:

    def test_valid_decimal(self):
        s = Stub(amount=Decimal("19.99"))
        Validol(s).is_decimal("amount", required=True, min=0, max=1000).throw()

    def test_valid_decimal_no_bounds(self):
        s = Stub(amount=Decimal("-999.123"))
        Validol(s).is_decimal("amount", required=True).throw()

    def test_int_coerced_to_decimal(self):
        s = Stub(amount=42)
        Validol(s).is_decimal("amount", required=True, min=0, max=100).throw()

    def test_float_coerced_to_decimal(self):
        s = Stub(amount=3.14)
        Validol(s).is_decimal("amount", required=True, min=0.0, max=100.0).throw()

    def test_numeric_string_coerced_to_decimal(self):
        s = Stub(amount="99.95")
        Validol(s).is_decimal("amount", required=True, min=0, max=100).throw()

    def test_none_optional_passes(self):
        s = Stub(amount=None)
        Validol(s).is_decimal("amount", required=False).throw()

    def test_missing_attr_optional_passes(self):
        s = Stub()
        Validol(s).is_decimal("amount", required=False).throw()

    def test_none_required_fails(self):
        s = Stub(amount=None)
        with pytest.raises(ValidolBatchError) as exc_info:
            Validol(s).is_decimal("amount", required=True).throw()
        assert "required" in str(exc_info.value.errors[0])

    def test_bool_rejected(self):
        s = Stub(val=True)
        with pytest.raises(ValidolBatchError):
            Validol(s).is_decimal("val", required=True).throw()

    def test_non_numeric_string_rejected(self):
        s = Stub(val="abc")
        with pytest.raises(ValidolBatchError):
            Validol(s).is_decimal("val", required=True).throw()

    def test_list_rejected(self):
        s = Stub(val=[1, 2])
        with pytest.raises(ValidolBatchError):
            Validol(s).is_decimal("val", required=True).throw()

    def test_below_min(self):
        s = Stub(val=Decimal("-0.01"))
        with pytest.raises(ValidolBatchError) as exc_info:
            Validol(s).is_decimal("val", required=True, min=0).throw()
        assert ">= 0" in str(exc_info.value.errors[0])

    def test_above_max(self):
        s = Stub(val=Decimal("100.01"))
        with pytest.raises(ValidolBatchError) as exc_info:
            Validol(s).is_decimal("val", required=True, max=100).throw()
        assert "<= 100" in str(exc_info.value.errors[0])

    def test_at_min_boundary(self):
        s = Stub(val=Decimal("0"))
        Validol(s).is_decimal("val", required=True, min=0, max=100).throw()

    def test_at_max_boundary(self):
        s = Stub(val=Decimal("100"))
        Validol(s).is_decimal("val", required=True, min=0, max=100).throw()


# ───────────────────────── is_bool ─────────────────────────

class TestIsBool:

    def test_valid_true(self):
        s = Stub(active=True)
        Validol(s).is_bool("active", required=True).throw()

    def test_valid_false(self):
        s = Stub(active=False)
        Validol(s).is_bool("active", required=True).throw()

    def test_none_optional_passes(self):
        s = Stub(active=None)
        Validol(s).is_bool("active", required=False).throw()

    def test_missing_attr_optional_passes(self):
        s = Stub()
        Validol(s).is_bool("active", required=False).throw()

    def test_none_required_fails(self):
        s = Stub(active=None)
        with pytest.raises(ValidolBatchError) as exc_info:
            Validol(s).is_bool("active", required=True).throw()
        assert "required" in str(exc_info.value.errors[0])

    def test_missing_attr_required_fails(self):
        s = Stub()
        with pytest.raises(ValidolBatchError):
            Validol(s).is_bool("active", required=True).throw()

    def test_int_rejected(self):
        s = Stub(active=1)
        with pytest.raises(ValidolBatchError) as exc_info:
            Validol(s).is_bool("active", required=True).throw()
        assert "bool value" in str(exc_info.value.errors[0])

    def test_zero_rejected(self):
        s = Stub(active=0)
        with pytest.raises(ValidolBatchError):
            Validol(s).is_bool("active", required=True).throw()

    def test_string_rejected(self):
        s = Stub(active="true")
        with pytest.raises(ValidolBatchError):
            Validol(s).is_bool("active", required=True).throw()

    def test_none_string_rejected(self):
        s = Stub(active="")
        with pytest.raises(ValidolBatchError):
            Validol(s).is_bool("active", required=True).throw()


# ───────────────────────── is_date ─────────────────────────

class TestIsDate:

    def test_valid_date(self):
        s = Stub(dob=date(1990, 5, 15))
        Validol(s).is_date("dob", required=True).throw()

    def test_valid_datetime(self):
        s = Stub(created=datetime(2024, 1, 1, 12, 30))
        Validol(s).is_date("created", required=True).throw()

    def test_valid_date_with_bounds(self):
        s = Stub(dob=date(2000, 6, 15))
        Validol(s).is_date("dob", required=True,
                           min=date(1900, 1, 1),
                           max=date(2025, 12, 31)).throw()

    def test_valid_datetime_with_date_bounds(self):
        s = Stub(ts=datetime(2024, 6, 15, 10, 0))
        Validol(s).is_date("ts", required=True,
                           min=date(2024, 1, 1),
                           max=date(2024, 12, 31)).throw()

    def test_at_min_boundary(self):
        s = Stub(d=date(2024, 1, 1))
        Validol(s).is_date("d", required=True,
                           min=date(2024, 1, 1),
                           max=date(2024, 12, 31)).throw()

    def test_at_max_boundary(self):
        s = Stub(d=date(2024, 12, 31))
        Validol(s).is_date("d", required=True,
                           min=date(2024, 1, 1),
                           max=date(2024, 12, 31)).throw()

    def test_none_optional_passes(self):
        s = Stub(dob=None)
        Validol(s).is_date("dob", required=False).throw()

    def test_missing_attr_optional_passes(self):
        s = Stub()
        Validol(s).is_date("dob", required=False).throw()

    def test_none_required_fails(self):
        s = Stub(dob=None)
        with pytest.raises(ValidolBatchError) as exc_info:
            Validol(s).is_date("dob", required=True).throw()
        assert "required" in str(exc_info.value.errors[0])

    def test_missing_attr_required_fails(self):
        s = Stub()
        with pytest.raises(ValidolBatchError):
            Validol(s).is_date("dob", required=True).throw()

    def test_string_rejected(self):
        s = Stub(dob="2024-01-01")
        with pytest.raises(ValidolBatchError) as exc_info:
            Validol(s).is_date("dob", required=True).throw()
        assert "date or datetime" in str(exc_info.value.errors[0])

    def test_int_rejected(self):
        s = Stub(dob=20240101)
        with pytest.raises(ValidolBatchError):
            Validol(s).is_date("dob", required=True).throw()

    def test_float_rejected(self):
        s = Stub(dob=1719792000.0)
        with pytest.raises(ValidolBatchError):
            Validol(s).is_date("dob", required=True).throw()

    def test_below_min(self):
        s = Stub(d=date(1899, 12, 31))
        with pytest.raises(ValidolBatchError) as exc_info:
            Validol(s).is_date("d", required=True, min=date(1900, 1, 1)).throw()
        assert ">= 1900-01-01" in str(exc_info.value.errors[0])

    def test_above_max(self):
        s = Stub(d=date(2026, 1, 1))
        with pytest.raises(ValidolBatchError) as exc_info:
            Validol(s).is_date("d", required=True, max=date(2025, 12, 31)).throw()
        assert "<= 2025-12-31" in str(exc_info.value.errors[0])

    def test_datetime_below_min_date(self):
        s = Stub(ts=datetime(2023, 12, 31, 23, 59))
        with pytest.raises(ValidolBatchError):
            Validol(s).is_date("ts", required=True, min=date(2024, 1, 1)).throw()

    def test_datetime_above_max_date(self):
        s = Stub(ts=datetime(2025, 1, 1, 0, 0))
        with pytest.raises(ValidolBatchError):
            Validol(s).is_date("ts", required=True, max=date(2024, 12, 31)).throw()

    def test_min_only(self):
        s = Stub(d=date(2024, 6, 1))
        Validol(s).is_date("d", required=True, min=date(2024, 1, 1)).throw()

    def test_max_only(self):
        s = Stub(d=date(2024, 6, 1))
        Validol(s).is_date("d", required=True, max=date(2025, 1, 1)).throw()


# ───────────────────── is_date: date == datetime at 00:00 ─────────────────────

EST = timezone(timedelta(hours=-5))
EST2 = timezone(timedelta(hours=-5), "EST-other-object")
CET = timezone(timedelta(hours=1))
NY = ZoneInfo("America/New_York")


def _ok(validol: Validol) -> None:
    validol.throw()


def _fails(validol: Validol, text: str | None = None) -> None:
    with pytest.raises(ValidolBatchError) as e:
        validol.throw()
    if text is not None:
        assert text in str(e.value.errors[0]), str(e.value.errors[0])


class TestIsDateInterchangeable:

    def test_datetime_bound_time_counts_max(self):
        """A datetime bound is compared with its time (was truncated to the date before)"""
        _fails(Validol(Stub(t=datetime(2026, 12, 25, 23, 59))).is_date("t", True, max=datetime(2026, 12, 25, 9, 0)), "<=")
        _ok(Validol(Stub(t=datetime(2026, 12, 25, 9, 0))).is_date("t", True, max=datetime(2026, 12, 25, 9, 0)))

    def test_datetime_bound_time_counts_min(self):
        _fails(Validol(Stub(t=datetime(2026, 12, 25, 8, 0))).is_date("t", True, min=datetime(2026, 12, 25, 9, 0)), ">=")
        _ok(Validol(Stub(t=datetime(2026, 12, 25, 9, 0, 1))).is_date("t", True, min=datetime(2026, 12, 25, 9, 0)))

    def test_date_bound_is_midnight(self):
        """max=date(D) means up to D 00:00:00, so any later time on day D fails"""
        _ok(Validol(Stub(t=datetime(2024, 12, 31, 0, 0))).is_date("t", True, max=date(2024, 12, 31)))
        _fails(Validol(Stub(t=datetime(2024, 12, 31, 10, 0))).is_date("t", True, max=date(2024, 12, 31)), "<= 2024-12-31")
        _fails(Validol(Stub(t=datetime(2023, 12, 31, 23, 59))).is_date("t", True, min=date(2024, 1, 1)))

    def test_date_value_is_midnight(self):
        """A plain date value is 00:00:00 against datetime bounds"""
        _ok(Validol(Stub(d=date(2026, 12, 25))).is_date("d", True, max=datetime(2026, 12, 25, 0, 0)))
        _fails(Validol(Stub(d=date(2026, 12, 25))).is_date("d", True, min=datetime(2026, 12, 25, 0, 0, 1)))
        _ok(Validol(Stub(d=date(2026, 12, 25))).is_date("d", True, min=datetime(2026, 12, 24, 23, 59)))

    def test_date_vs_date(self):
        _ok(Validol(Stub(d=date(2026, 12, 25))).is_date("d", True, min=date(2026, 12, 25), max=date(2026, 12, 25)))
        _fails(Validol(Stub(d=date(2026, 12, 26))).is_date("d", True, max=date(2026, 12, 25)))

    def test_error_shows_bound_as_given(self):
        _fails(Validol(Stub(t=datetime(2026, 12, 25, 10, 0))).is_date("t", True, max=datetime(2026, 12, 25, 9, 30)),
               "<= 2026-12-25 09:30:00")


class TestIsDateSameZone:

    def test_both_naive_ok(self):
        _ok(Validol(Stub(t=datetime(2026, 1, 1, 12))).is_date("t", True, min=datetime(2026, 1, 1)))

    def test_same_offset_ok(self):
        _ok(Validol(Stub(t=datetime(2026, 1, 1, 12, tzinfo=EST))).is_date("t", True, min=datetime(2026, 1, 1, tzinfo=EST)))

    def test_same_offset_other_tz_object_ok(self):
        """Same UTC offset from different tzinfo objects is the same zone"""
        _ok(Validol(Stub(t=datetime(2026, 1, 1, 12, tzinfo=EST))).is_date("t", True, min=datetime(2026, 1, 1, tzinfo=EST2)))
        _ok(Validol(Stub(t=datetime(2026, 1, 1, 12, tzinfo=NY))).is_date("t", True, min=datetime(2026, 1, 1, tzinfo=EST)))

    def test_same_zone_across_dst_ok(self):
        """One IANA zone is the same zone even when DST makes the offsets differ (-4 in July vs -5 in January)"""
        _ok(Validol(Stub(t=datetime(2026, 7, 1, 12, tzinfo=NY))).is_date("t", True, min=datetime(2026, 1, 1, tzinfo=NY)))
        _fails(Validol(Stub(t=datetime(2025, 7, 1, 12, tzinfo=NY))).is_date("t", True, min=datetime(2026, 1, 1, tzinfo=NY)), ">=")

    def test_different_offset_fails(self):
        """No conversion: different zones are an error even if the instants would compare fine"""
        _fails(Validol(Stub(t=datetime(2026, 1, 1, 12, tzinfo=EST))).is_date("t", True, min=datetime(2026, 1, 1, tzinfo=CET)),
               "same time zone")
        _fails(Validol(Stub(t=datetime(2026, 1, 1, 12, tzinfo=EST))).is_date("t", True, min=datetime(2026, 1, 1, tzinfo=timezone.utc)),
               "same time zone")

    def test_naive_vs_aware_fails(self):
        _fails(Validol(Stub(t=datetime(2026, 1, 1, 12))).is_date("t", True, max=datetime(2027, 1, 1, tzinfo=EST)), "same time zone")
        _fails(Validol(Stub(t=datetime(2026, 1, 1, 12, tzinfo=EST))).is_date("t", True, max=datetime(2027, 1, 1)), "same time zone")

    def test_date_bound_takes_value_zone(self):
        """A plain date bound has no zone: it is taken as 00:00 in the zone of the aware value"""
        _ok(Validol(Stub(t=datetime(2026, 1, 1, 0, 0, tzinfo=EST))).is_date("t", True, min=date(2026, 1, 1)))
        _fails(Validol(Stub(t=datetime(2025, 12, 31, 23, 59, tzinfo=EST))).is_date("t", True, min=date(2026, 1, 1)), ">=")

    def test_date_bound_takes_value_zone_on_dst_day(self):
        """Taking the value's IANA zone for a date bound works on a DST switch day (offset at 00:00 differs from noon)"""
        _ok(Validol(Stub(t=datetime(2026, 3, 8, 12, tzinfo=NY))).is_date("t", True, min=date(2026, 3, 8), max=date(2026, 3, 9)))

    def test_date_value_takes_bound_zone(self):
        _ok(Validol(Stub(d=date(2026, 1, 1))).is_date("d", True, min=datetime(2026, 1, 1, tzinfo=EST)))
        _fails(Validol(Stub(d=date(2026, 1, 1))).is_date("d", True, min=datetime(2026, 1, 1, 0, 1, tzinfo=EST)), ">=")


# ───────────────────────── is_utc_date ─────────────────────────

class TestIsUtcDate:

    def test_naive_is_utc(self):
        _ok(Validol(Stub(t=datetime(2026, 1, 1, 12))).is_utc_date("t", True))

    def test_utc_aware_ok(self):
        _ok(Validol(Stub(t=datetime(2026, 1, 1, 12, tzinfo=timezone.utc))).is_utc_date("t", True))
        _ok(Validol(Stub(t=datetime(2026, 1, 1, 12, tzinfo=ZoneInfo("UTC")))).is_utc_date("t", True))

    def test_plain_date_ok(self):
        _ok(Validol(Stub(d=date(2026, 1, 1))).is_utc_date("d", True))

    def test_non_utc_value_fails(self):
        _fails(Validol(Stub(t=datetime(2026, 1, 1, 12, tzinfo=EST))).is_utc_date("t", True), "must be UTC")
        # Europe/London is UTC+0 in winter, so it IS UTC at that instant, but +1 in summer
        _ok(Validol(Stub(t=datetime(2026, 1, 1, 12, tzinfo=ZoneInfo("Europe/London")))).is_utc_date("t", True))
        _fails(Validol(Stub(t=datetime(2026, 7, 1, 12, tzinfo=ZoneInfo("Europe/London")))).is_utc_date("t", True), "must be UTC")

    def test_required_and_type(self):
        _fails(Validol(Stub(t=None)).is_utc_date("t", True), "required")
        _ok(Validol(Stub(t=None)).is_utc_date("t", False))
        _fails(Validol(Stub(t="2026-01-01")).is_utc_date("t", True), "date or datetime")

    def test_naive_value_vs_utc_aware_bound(self):
        """Naive (= UTC) and UTC-aware sides compare with each other, no 'same zone' error"""
        _ok(Validol(Stub(t=datetime(2026, 1, 1, 12))).is_utc_date("t", True, min=datetime(2026, 1, 1, tzinfo=timezone.utc)))
        _fails(Validol(Stub(t=datetime(2026, 1, 1, 12))).is_utc_date("t", True, max=datetime(2026, 1, 1, 11, tzinfo=timezone.utc)),
               "<= 2026-01-01 11:00:00+00:00")

    def test_utc_aware_value_vs_naive_bound(self):
        _ok(Validol(Stub(t=datetime(2026, 1, 1, 12, tzinfo=timezone.utc))).is_utc_date("t", True, max=datetime(2026, 1, 1, 12)))
        _fails(Validol(Stub(t=datetime(2026, 1, 1, 12, tzinfo=timezone.utc))).is_utc_date("t", True, max=datetime(2026, 1, 1, 11)))

    def test_date_bounds_midnight_utc(self):
        _ok(Validol(Stub(t=datetime(2026, 1, 1, 0, 0, tzinfo=timezone.utc))).is_utc_date("t", True, min=date(2026, 1, 1)))
        _fails(Validol(Stub(t=datetime(2026, 1, 1, 0, 1))).is_utc_date("t", True, max=date(2026, 1, 1)), "<= 2026-01-01")

    def test_non_utc_bound_is_value_error(self):
        """A non-UTC bound is a bug in the calling code: ValueError (not a ValidolError), even when the value is absent"""
        with pytest.raises(ValueError, match="min constraint must be UTC"):
            Validol(Stub(t=datetime(2026, 1, 1))).is_utc_date("t", True, min=datetime(2026, 1, 1, tzinfo=EST))
        with pytest.raises(ValueError, match="max constraint must be UTC"):
            Validol(Stub(t=None)).is_utc_date("t", False, max=datetime(2026, 1, 1, tzinfo=CET))


# ───────────────────────── Chaining ─────────────────────────

class TestNumericChaining:

    def test_chain_all_numeric_types(self):
        s = Stub(count=5, ratio=0.75, price=Decimal("9.99"))
        Validol(s) \
            .is_int("count", required=True, min=1, max=100) \
            .is_float("ratio", required=True, min=0.0, max=1.0) \
            .is_decimal("price", required=True, min=0, max=1000) \
            .throw()

    def test_chain_mixed_with_string(self):
        s = Stub(name="Widget", count=5, price=Decimal("9.99"), active=True)
        Validol(s) \
            .is_str("name", required=True, min=1, max=50) \
            .is_int("count", required=True, min=1, max=100) \
            .is_decimal("price", required=True, min=0, max=1000) \
            .is_bool("active", required=True) \
            .throw()

    def test_multiple_errors_collected(self):
        s = Stub(count=-1, ratio=2.0, price=Decimal("9999"))
        with pytest.raises(ValidolBatchError) as exc_info:
            Validol(s) \
                .is_int("count", required=True, min=0) \
                .is_float("ratio", required=True, max=1.0) \
                .is_decimal("price", required=True, max=100) \
                .throw()
        assert len(exc_info.value.errors) == 3


# ───────────────────────── that (custom predicate) ─────────────────────────

class TestThat:

    def test_that_no_error_passes(self):
        """Predicate that emits nothing — validation passes"""
        s = Stub(x=5)
        Validol(s).that(lambda v: None).throw()

    def test_that_emits_error(self):
        """Predicate emits a custom error — throw raises"""
        s = Stub(x=4)
        with pytest.raises(ValidolBatchError) as exc_info:
            (Validol(s)
                .that(lambda v: v.emit(ValidolError("S", "x", "X must be odd")) if v.target.x % 2 == 0 else None)  # type: ignore
                .throw())
        assert len(exc_info.value.errors) == 1
        assert exc_info.value.errors[0].field == "x" # type: ignore
        assert "odd" in str(exc_info.value.errors[0])

    def test_that_chains_with_builtins(self):
        """that() chains seamlessly with is_str / is_int etc."""
        s = Stub(name="ok", x=10)
        Validol(s) \
            .is_str("name", required=True, min=1, max=50) \
            .that(lambda v: None) \
            .is_int("x", required=True, min=0) \
            .throw()

    def test_that_collects_errors_alongside_builtins(self):
        """Errors from that() accumulate with built-in validator errors"""
        s = Stub(name="", x=10)
        with pytest.raises(ValidolBatchError) as exc_info:
            Validol(s) \
                .is_str("name", required=True, min=1, max=50) \
                .that(lambda v: v.emit(ValidolError("S", "x", "custom fail"))).throw() # type: ignore
        assert len(exc_info.value.errors) == 2

    def test_that_receives_validol_instance(self):
        """Predicate receives the Validol instance with access to target"""
        s = Stub(a=1, b=2)
        received = []
        def check(v):
            received.append(v)
            if v.target.a + v.target.b != 3:
                v.emit(ValidolError("S", "sum", "a+b must be 3"))
        Validol(s).that(check).throw()
        assert len(received) == 1
        assert received[0].target is s

    def test_that_multiple_calls(self):
        """Multiple that() calls each invoke their predicate"""
        s = Stub(x=0)
        with pytest.raises(ValidolBatchError) as exc_info:
            Validol(s) \
                .that(lambda v: v.emit(ValidolError("S", "x", "err1"))).that(lambda v: v.emit(ValidolError("S", "x", "err2"))).throw() # type: ignore
        assert len(exc_info.value.errors) == 2


# ───────────────────────── is_true (predicate-based) ─────────────────────────

class TestIsTrue:

    def test_true_passes(self):
        """Predicate returns True — no error emitted"""
        s = Stub(age=21)
        Validol(s).test("Must be adult", lambda v: v.target.age >= 18).throw()

    def test_false_emits_error(self):
        """Predicate returns False — auto-emits error with field='*'"""
        s = Stub(age=10)
        with pytest.raises(ValidolBatchError) as exc_info:
            Validol(s).test("Must be adult", lambda v: v.target.age >= 18).throw()
        assert len(exc_info.value.errors) == 1
        assert exc_info.value.errors[0].field == "*" # type: ignore
        assert "Must be adult" in str(exc_info.value.errors[0])

    def test_chains_with_builtins(self):
        """is_true() chains with is_str / is_int etc."""
        s = Stub(name="Alice", age=25, score=10)
        Validol(s) \
            .is_str("name", required=True, min=1, max=50) \
            .is_int("age", required=True, min=0) \
            .test("Score must be positive", lambda v: v.target.score > 0) \
            .throw()

    def test_collects_errors_alongside_builtins(self):
        """is_true error accumulates with built-in validator errors"""
        s = Stub(name="", score=-1)
        with pytest.raises(ValidolBatchError) as exc_info:
            Validol(s) \
                .is_str("name", required=True, min=1, max=50) \
                .test("Score must be positive", lambda v: v.target.score > 0) \
                .throw()
        assert len(exc_info.value.errors) == 2

    def test_multiple_is_true_calls(self):
        """Multiple is_true() calls each evaluate independently"""
        s = Stub(a=0, b=-1)
        with pytest.raises(ValidolBatchError) as exc_info:
            Validol(s) \
                .test("a must be positive", lambda v: v.target.a > 0) \
                .test("b must be positive", lambda v: v.target.b > 0) \
                .throw()
        assert len(exc_info.value.errors) == 2
        assert all(e.field == "*" for e in exc_info.value.errors) # type: ignore

    def test_schema_auto_populated(self):
        """Schema in the emitted error comes from target class name"""
        s = Stub(x=0)
        with pytest.raises(ValidolBatchError) as exc_info:
            Validol(s).test("bad", lambda v: False).throw()
        assert exc_info.value.errors[0].schema == "Stub" # type: ignore
        assert exc_info.value.errors[0].field == "*" # type: ignore

    def test_chains_with_that(self):
        """is_true() and that() can be mixed in the same chain"""
        s = Stub(x=5, y=10)
        Validol(s) \
            .test("x must be odd", lambda v: v.target.x % 2 != 0) \
            .that(lambda v: None) \
            .throw()
