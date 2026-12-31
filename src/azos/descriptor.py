"""
Descriptors provide convenient way of working with structured data represented as dictionaries, such as JWT claims,
configuration sections, rulesets, or any other hierarchical data. They provide methods for navigating the data using
path expressions, and for accessing values in the data with type conversion and variable expression evaluation.

Descriptors are essentially a read-only view wrappers around a dictionary of key-value pairs, with optional support for
variable expression evaluation using a chassis instance and a scope descriptor for cross-referencing between descriptors.

The ideology is based on the battle tested approach in 10s of large scale enterprise systems 2007-2025 using NFX/Azos C#
codebases, but the implementation is a clean rewrite for Python idioms and runtime capabilities, as such it avoids
section-per-section allocations which are used in C# codebase, as this would have been inefficient on a Python runtime,
instead it uses a single descriptor instance with a `scope` and `scope_path` to navigate the data tree while allowing for
local and global variable resolution.

A most typical use of descriptors is to wrap a configuration section dictionary and provide convenient access to its values
 with type conversion. This is heavily used for application component/service configuration and specifically for
 dynamic business rule management aka "strategy pattern".

> AI Use Warning: This is a very complex and nuanced software component, do not attempt to modify it without a deep
> understanding of the design and the implications of changes. As of June 2026 even the top of the line AI Models like
> Claude Opus 4.8 and Google Gemini 3.1 Pro are not able to accurately reason and maintain all of the nuances like
> value accessors and path navigation without strict architectural human oversight


Copyright (C) 2019 - 2026 Azist, MIT License
"""

from configparser import ConfigParser
import copy
import re
from decimal import Decimal, InvalidOperation
from enum import Enum
from datetime import datetime, timezone
from types import EllipsisType
from typing import Any, TypeVar, override

from azos.chassis import PFX_APP_INI_SECTION, AppChassis, ChassisDescriptorFactory, ConfigError, expand_var_expressions
from azos.exceptions import AzosError

TEnum = TypeVar("TEnum", bound=Enum)
TDescriptor = TypeVar("TDescriptor", bound="Descriptor")


# Sentinel value used to distinguish "value not found/invalid" from explicit None/empty
class _RequiredSentinel:
    """Sentinel to indicate required value was not found or could not be converted to required type."""
    def __repr__(self) -> str:
        return "<REQUIRED_SENTINEL>"


_REQUIRED_SENTINEL = _RequiredSentinel()
"""Required sentinel singleton value used to indicate that a required value was not found or could not be converted to the required type."""

_BOOL_TRUE = frozenset(("true", "yes", "on", "1", "t", "y"))
"""Frozenset of truthy string values for boolean conversion."""

_BOOL_FALSE = frozenset(("false", "no", "off", "0", "f", "n"))
"""Frozenset of falsy string values for boolean conversion."""


def override_dict(base: dict,
                  override: dict,
                  override_pragma: str = "_override",
                  clear_list_pragma: str = "_clear",
                  list_item_key: str = "name",
                  path: str = "") -> None:
    """
    Mutates the base dictionary by recursively overriding its items key-by-key with the values from the overriding dictionary.
    The system "merges" the overriding keys over the base, key-by-key recursively.
    If the value is a list, then the system merges items from the overriding list into the base list subject to list merging
    pragmas described below. If the overriding value does not match the collection type, such as dict overriding list or vice versa,
    then the base value just gets replaced by the overriding value.

    The base dictionary can contain special pragmas to control the overriding behavior:

    - If a dictionary in the base contains the key specified by `override_pragma`, it will read the pragma value and
      apply it as follows:
      - If the pragma value is "replace", the value from override dictionary will completely replace the base dictionary
      - If the pragma value is "fail" an attempt to override this value will raise a ConfigError
      - If the pragma value is "stop" an attempt to override this value will be ignored and the base dictionary will be kept as is
      - If the pragma value is "merge" (the default) the overriding values will be merged key-by-key over existing values in the base dictionary (i.e. the default behavior)

    - If the overriding list value contains the value specified by `clear_list_pragma` it deletes all items from the list
    - If the list item is an object/dictionary and contains the specified key by `list_item_key`, the overriding item with the same
      value of this key will replace the base item with the same value of this key, otherwise the overriding item will be
      appended to the list

        Arguments:
            - base: The base dictionary to be mutated by overriding values from the override dictionary
            - override: The overriding dictionary whose values will be merged into the base dictionary
            - override_pragma: The key name for the overriding pragma in dictionaries (default "_override")
            - clear_list_pragma: The value in a list that indicates that the list should be cleared before merging (default "_clear")
            - list_item_key: The key name in list items that is used to match items for replacement (default "name")
            - path: The current path in the recursive override process, used for error messages (default "")
    """

    if base is None or override is None:
        raise ConfigError(f"override_dict(): base and override dictionaries must not be None at path '{path or '/'}'")

    pragma = base.get(override_pragma, "merge")

    if pragma == "stop":
        return

    if pragma == "fail":
        raise ConfigError(f"override_dict(): base dictionary at '{path or '/'}' is protected from overriding (pragma='fail')")

    if pragma == "replace":
        base.clear()
        base.update(override)
        return

    # "merge" (default)
    for key, ov_val in override.items():
        key_path = f"{path}/{key}" if path else key

        if key not in base:
            base[key] = ov_val
            continue

        base_val = base[key]
        if isinstance(base_val, dict):
            if isinstance(ov_val, dict):
                override_dict(base_val, ov_val, override_pragma, clear_list_pragma, list_item_key, key_path)
            else:
                base[key] = ov_val

        elif isinstance(base_val, list):
            if isinstance(ov_val, list):
                # Check for clear pragma in the override list
                ov_items = [item for item in ov_val if item != clear_list_pragma]
                if len(ov_items) < len(ov_val):  # _clear was present
                    base_val.clear()

                # Merge overriding items into base list
                for ov_item in ov_items:
                    if isinstance(ov_item, dict) and list_item_key in ov_item:
                        match_val = ov_item[list_item_key]
                        for i, base_item in enumerate(base_val):
                            if isinstance(base_item, dict) and base_item.get(list_item_key) == match_val:
                                base_val[i] = ov_item
                                break
                        else:
                            base_val.append(ov_item)
                    else:
                        base_val.append(ov_item)
            else:
                base[key] = ov_val
        else:
            base[key] = ov_val



class Descriptor:
    """
    A descriptor is a wrapper around a dictionary of key-value pairs. It provides a convenient way
     to access and navigate various descriptor data structures, such as JWT claims, configuration sections, rulesets,
     or any other structured data that can be represented as a hierarchical dictionary. Descriptors are read-only views
    of the underlying data, and they provide methods for navigating and consuming its underlying dictionary data.

    You can subclass `Descriptor` to create custom data fields and typed accessors and business logic for the underlying data,
    for example provide access to common JWT fields like `exp` and `iat` as `datetime` objects instead of raw timestamps.

    Arguments:
     - data: The underlying dictionary of the descriptor. If not provided, an empty dictionary will be used.
     - chassis: An optional AppChassis instance that can be used for evaluating variable expressions in the descriptor values.
     - scope: An optional Descriptor instance that can be used as the scope for variable resolution.
     - scope_path: An optional string representing the path of this descriptor within the parent scope descriptor.
    """
    def __init__(self, data: dict | None = None, chassis: AppChassis | None = None, scope: Descriptor | None = None, scope_path: str = ""):
        self._data: dict = data or {}
        self._chassis: AppChassis | None = chassis
        self._scope: Descriptor = scope or self
        self._scope_path: str = scope_path or ""


    def clone(self) -> Descriptor:
        """
        Creates a deep copy of this descriptor, including its underlying data dictionary. The cloned descriptor will
        have the same chassis, scope, and scope_path as the original descriptor.
        """
        return self.__class__(copy.deepcopy(self._data), self._chassis, None if self._scope is self else self._scope, self._scope_path)


    def __repr__(self) -> str:
        r = repr(self._data)
        if (len(r) > 80):
            r = r[:40] + "..." + r[-40:]
        return f"{self.__class__.__name__}({r})"


    def __len__(self) -> int:
        """Returns the number of top-level keys in the descriptor"""
        return len(self._data)


    def __getitem__(self, path) -> Any | None:
        """Returns the value associated with the given key in the descriptor or raises KeyError if not present"""
        value = self.navigate(path)
        if value is ...:
            raise KeyError(path)
        return value


    def __contains__(self, path):
        """Checks if the given path exists in the data"""
        ok, _ = self.try_navigate(path)
        return ok


    @property
    def data(self) -> dict:
        """Returns the underlying raw data dictionary"""
        return self._data


    @property
    def chassis(self) -> AppChassis | None:
        """
        Returns the chassis associated with this descriptor, if any or None. The chassis is used for evaluating
        variable expressions in the descriptor values.
        """
        return self._chassis


    @property
    def scope(self) -> Descriptor:
        """
        Returns the scope descriptor for this descriptor. The scope is used as the context for variable resolution
        when evaluating variable expressions in the descriptor values. By default, the scope is the descriptor itself,
        but it can be set to another descriptor to allow cross-referencing between descriptors, which is used in
        large "configuration trees" where we pass a "config section descriptor" as the argument to some method but it
        relies on variables evaluated in a "root config descriptor" that is the parent of the section descriptor in the config tree.
        """
        return self._scope


    @property
    def scope_path(self) -> str:
        """
        Returns the path of this descriptor within the parent scope descriptor, if any. This is used for error messages
        and variable resolution to provide context about where this descriptor is located within the scoping parent descriptor
        """
        return self._scope_path


    def override_by(self,
                  override: Descriptor | dict,
                  override_pragma: str = "_override",
                  clear_list_pragma: str = "_clear",
                  list_item_key: str = "name") -> "Descriptor":
        """
        Creates a new descriptor by recursively overriding this descriptor items key-by-key with the values
         from the overriding dictionary returning a new overridden descriptor instance.

        The system "merges" the overriding keys over the base, key-by-key recursively.
        If the value is a list, then the system merges items from the overriding list into the base list subject to list merging
        pragmas described below. If the overriding value does not match the collection type, such as dict overriding list or vice versa,
        then the base value just gets replaced by the overriding value.

        The base dictionary can contain special pragmas to control the overriding behavior:

        - If a dictionary in the base contains the key specified by `override_pragma`, it will read the pragma value and
        apply it as follows:
        - If the pragma value is "replace", the value from override dictionary will completely replace the base dictionary
        - If the pragma value is "fail" an attempt to override this value will raise a ConfigError
        - If the pragma value is "stop" an attempt to override this value will be ignored and the base dictionary will be kept as is
        - If the pragma value is "merge" (the default) the overriding values will be merged key-by-key over existing values in the base dictionary (i.e. the default behavior)

        - If the overriding list value contains the value specified by `clear_list_pragma` it deletes all items from the list
        - If the list item is an object/dictionary and contains the specified key by `list_item_key`, the overriding item with the same
        value of this key will replace the base item with the same value of this key, otherwise the overriding item will be
        appended to the list

            Arguments:
                - base: The base dictionary to be mutated by overriding values from the override dictionary
                - override: The overriding Descriptor or dictionary whose values will be merged into the base dictionary
                - override_pragma: The key name for the overriding pragma in dictionaries (default "_override")
                - clear_list_pragma: The value in a list that indicates that the list should be cleared before merging (default "_clear")
                - list_item_key: The key name in list items that is used to match items for replacement (default "name")
        """

        overridden = self.clone()

        override_dict(overridden._data,
                      override if isinstance(override, dict) else override._data,
                      override_pragma,
                      clear_list_pragma,
                      list_item_key,
                      self.scope_path)

        return overridden


    def try_navigate(self, path: str) -> tuple[bool, Any | None]:
        """
        Tries to navigate the data using the given path as far as possible. Returns a tuple of (success, value) where
        success is a boolean indicating whether the navigation was successful navigating the whole path and value is the
        navigated value (including None) up to the point that was navigated in partial navigation

        Path segments are separated by "/":
          - Absolute path: starts with "/", navigates from the root of the scope descriptor, e.g. "/root/section/key"
          - Plain name: dictionary key lookup, e.g. "a/b/c", if no leading slash then the navigation starts from the
            current descriptor's data level, e.g. "section/key" will look for "section" in the current descriptor's data
            and then "key" in that section
          - "#N":       index into a list, e.g. "a/#3"
          - "$k=v":     find the first item in a list whose attribute/key "k" equals "v", e.g. "a/$id=123"
        """
        if not path:
            return True, self._data

        node: Any = self._data

        if path.startswith("/"):
            # Absolute path navigation from the root scope of the descriptor
            # Note: use _data directly (not the `data` property) to avoid a deep copy on sealed scopes;
            # navigation is read-only and must alias live data just like relative navigation does
            node = self._scope._data
            path = path[1:]

        segments: list[str] = path.split("/")

        for seg in segments:
            if seg == "":
                continue  # skip empty segments produced by leading/trailing slashes

            if node is None:
                return False, None

            if seg[0] == "#":
                # List index navigation
                if not isinstance(node, list):
                    return False, node
                try:
                    idx = int(seg[1:])
                except ValueError:
                    return False, node
                if idx < 0 or idx >= len(node):
                    return False, node
                node = node[idx]

            elif seg[0] == "$":
                # Attribute search navigation: $key=value
                if not isinstance(node, list):
                    return False, node
                eq = seg.find("=", 1)
                if eq < 0:
                    return False, node
                attr = seg[1:eq]
                val = seg[eq + 1:]
                found = None
                found_flag = False
                for item in node:
                    # Support both dict items and objects with attributes
                    if isinstance(item, dict):
                        if attr in item and str(item[attr]) == val:
                            found = item
                            found_flag = True
                            break
                    else:
                        try:
                            if str(getattr(item, attr)) == val:
                                found = item
                                found_flag = True
                                break
                        except AttributeError:
                            pass
                if not found_flag:
                    return False, node
                node = found

            else:
                # Plain dictionary key navigation
                if not isinstance(node, dict):
                    return False, node
                if seg not in node:
                    return False, node
                node = node[seg]

        return True, node


    def try_navigate_value(self, path: str) -> Any | None | EllipsisType:
        """
        Navigates the data using the given path. Returns the value associated with the path if it exists (including None),
        or ... to indicate that such path did not land at an existing descriptor node.

        Contrast with `navigate()` method, which makes path/value navigation conditional depending on prefix modifiers
        """
        ok, value = self.try_navigate(path)
        return value if ok else ...


    def navigate_required_path(self, path: str) -> Any | None:
        """
        Navigates the data using the given path. Returns the value associated with the path if it exists (including None).
        Raises ConfigError if the path does not exist in the descriptor. Note: the value can still be None if the path
        exists but is set to null/None, this method only checks for the existence of the path in the descriptor, not the value.
        Use navigate_required_value() if you want to also check that the value is not None.

        Contrast with `navigate()` method, which makes path/value navigation conditional depending on prefix modifiers
        """
        ok, value = self.try_navigate(path)
        if not ok:
            raise ConfigError(f"Required path `{path}` is missing in {self.__class__.__name__}[`{self.scope_path}`]")
        return value


    def navigate_required_value(self, path: str) -> Any:
        """
        Navigates the data using the given path. Returns the value associated with the path if it exists and is not None.
        Raises ConfigError if the path does not exist in the descriptor or if the value is None/null.

        Contrast with `navigate()` method, which makes path/value navigation conditional depending on prefix modifiers
        """
        ok, value = self.try_navigate(path)
        if not ok:
            raise ConfigError(f"Required path `{path}` is missing in {self.__class__.__name__}[`{self.scope_path}`]")
        if value is None:
            raise ConfigError(f"Required value at path `{path}` is null in {self.__class__.__name__}[`{self.scope_path}`]")
        return value


    def navigate(self, path: str) -> Any | None | EllipsisType:
        """
        Navigates the value using the given path with requirement prefix specifier:
          - If the path starts with "!" requirements modifier then treats the path and the pointed-to value as the
            required one and raises ConfigError if the path does not exist or if the value is None/null.
          - If the path starts with "!?" requirements modifier then treats the path as required but allows the value
            to be None and raises ConfigError only if the path does not exist (but the value can be None/null).
          - Otherwise, returns the value associated with the path or None if the value is set to null/None or ... if
            the path does not exist in the descriptor.

        Note:
          this is the only method that takes the requirement modifiers in the path into account, the other navigation
          methods like navigate_required_path() and navigate_required_value() are not aware of the modifiers and
          navigate strictly according to their semantics, so you can use them for more explicit navigation when needed.
        """
        if path.startswith("!?"):
            path = path[2:]
            return self.navigate_required_path(path)

        if path.startswith("!"):
            path = path[1:]
            return self.navigate_required_value(path)

        return self.try_navigate_value(path)


    def var_resolver(self, var_name: str) -> tuple[bool, str]:
        """
        Resolves a variable name to its value for the purpose of evaluating variable expressions in descriptor values.
        Returns a tuple of (found, value), return (True,..) to stop expr eval and use the value
        """
        try:
            got = self.navigate(var_name) # this would conditionally throw for required paths/values
            if got is ...:
                return False, ""  # variable not found, return False to continue expression evaluation

            return True, str(got) if got is not None else ""

        except Exception as cause:
            raise ConfigError(f"Error resolving var `{var_name}` in {self.__class__.__name__}[`{self.scope_path}`] "
                              f"because {cause}") from cause



    def as_int(self, path: str, default: int | None = None, verbatim: bool = False) -> int | None:
        """
        Navigates to the given path and returns the value as an integer if possible, otherwise returns the default value.
        If verbatim is False and the value is a string, it will attempt to evaluate variable expressions in the string
        using the chassis before converting to int.
        Accepts: int, bool (subclass of int), float, Decimal, and numeric strings.
        """
        value = self.navigate(path)
        if value is ... or value is None:
            return default
        if isinstance(value, int):
            return value
        if isinstance(value, (float, Decimal)):
            return int(value)
        if isinstance(value, str):
            if not verbatim:
                # value = eval(value)  EVALUATE string
                value = expand_var_expressions(value, resolver=self.var_resolver, chassis=self._chassis)
                if value is None:
                    return default
            try:
                return int(value)
            except ValueError:
                return default
        return default


    def as_float(self, path: str, default: float | None = None, verbatim: bool = False) -> float | None:
        """
        Navigates to the given path and returns the value as a float if possible, otherwise returns the default value.
        If verbatim is False and the value is a string, it will attempt to evaluate variable expressions in the string
        using the chassis before converting to float.
        Accepts: float, int, bool (subclass of int), Decimal, and numeric strings.
        """
        value = self.navigate(path)
        if value is ... or value is None:
            return default
        if isinstance(value, float):
            return value
        if isinstance(value, (int, Decimal)):
            return float(value)
        if isinstance(value, str):
            if not verbatim:
                value = expand_var_expressions(value, resolver=self.var_resolver, chassis=self._chassis)
                if value is None:
                    return default
            try:
                return float(value)
            except ValueError:
                return default
        return default


    def as_decimal(self, path: str, default: Decimal | None = None, verbatim: bool = False) -> Decimal | None:
        """
        Navigates to the given path and returns the value as a Decimal if possible, otherwise returns the default value.
        Decimals are useful for precise numeric calculations (e.g., financial data, scientific precision).
        If verbatim is False and the value is a string, it will attempt to evaluate variable expressions in the string
        using the chassis before converting to Decimal.
        Accepts: Decimal, int, bool (subclass of int), float, and numeric strings.
        """
        value = self.navigate(path)
        if value is ... or value is None:
            return default
        if isinstance(value, Decimal):
            return value
        if isinstance(value, (int, float)):
            return Decimal(str(value))  # Convert via string to avoid float precision issues
        if isinstance(value, str):
            if not verbatim:
                value = expand_var_expressions(value, resolver=self.var_resolver, chassis=self._chassis)
                if value is None:
                    return default
            try:
                return Decimal(value)
            except (ValueError, TypeError, InvalidOperation):
                return default
        return default


    def as_bool(self, path: str, default: bool | None = None, verbatim: bool = False) -> bool | None:
        """
        Navigates to the given path and returns the value as a bool if possible, otherwise returns the default value.
        Strings are matched case-insensitively: truthy words (true/yes/on/1/t/y) and falsy words (false/no/off/0/f/n).
        Non-zero integers are True, zero is False.
        If verbatim is False and the value is a string, variable expressions are expanded before conversion.
        """
        value = self.navigate(path)
        if value is ... or value is None:
            return default
        if isinstance(value, bool):
            return value
        if isinstance(value, (int, float)):
            return value != 0
        if isinstance(value, str):
            if not verbatim:
                value = expand_var_expressions(value, resolver=self.var_resolver, chassis=self._chassis)
                if value is None:
                    return default
            lv = value.strip().lower()
            if lv in _BOOL_TRUE:
                return True
            if lv in _BOOL_FALSE:
                return False
        return default


    def as_str(self, path: str, default: str | None = None, verbatim: bool = False) -> str | None:
        """
        Navigates to the given path and returns the value as a string if possible, otherwise returns the default value.
        If verbatim is False and the value is a string, variable expressions are expanded before returning.
        Non-string values are converted via str().
        """
        value = self.navigate(path)
        if value is ... or value is None:
            return default
        if isinstance(value, str):
            if not verbatim:
                expanded = expand_var_expressions(value, resolver=self.var_resolver, chassis=self._chassis)
                return expanded if expanded is not None else default
            return value
        return str(value)


    # ISO 8601 variants tried via datetime.fromisoformat() (Python 3.11+ handles Z suffix natively).
    # US date/time patterns tried in order from most specific to least specific.
    _US_DT_FORMATS = (
        "%m/%d/%Y %I:%M:%S %p",  # 01/15/2024 01:45:30 PM
        "%m/%d/%Y %I:%M %p",     # 01/15/2024 01:45 PM
        "%m/%d/%Y %H:%M:%S",     # 01/15/2024 13:45:30
        "%m/%d/%Y %H:%M",        # 01/15/2024 13:45
        "%m/%d/%Y",              # 01/15/2024
    )

    def as_datetime(self, path: str, default: datetime | None = None, verbatim: bool = False) -> datetime | None:
        """
        Navigates to the given path and returns the value as a datetime if possible, otherwise returns the default value.

        Accepts:
         - A datetime object directly.
         - An int or float treated as a Unix timestamp (UTC seconds).
         - A string in ISO 8601 format (e.g. "2024-01-15", "2024-01-15T13:45:00", "2024-01-15T13:45:00Z",
           "2024-01-15T13:45:00+05:00").
         - A string in common US formats: "mm/dd/yyyy", "mm/dd/yyyy HH:MM", "mm/dd/yyyy HH:MM:SS",
           "mm/dd/yyyy hh:MM AM/PM", "mm/dd/yyyy hh:MM:SS AM/PM".

        If verbatim is False and the value is a string, variable expressions are expanded before conversion.
        """
        value = self.navigate(path)
        if value is ... or value is None:
            return default
        if isinstance(value, datetime):
            return value
        if isinstance(value, (int, float)):
            try:
                return datetime.fromtimestamp(value, timezone.utc)
            except (OSError, OverflowError, ValueError):
                return default
        if isinstance(value, str):
            if not verbatim:
                value = expand_var_expressions(value, resolver=self.var_resolver, chassis=self._chassis)
                if value is None:
                    return default
            s = value.strip()
            # Try ISO 8601 first (handles dates, datetimes, timezone offsets, and Z)
            try:
                return datetime.fromisoformat(s)
            except ValueError:
                pass
            # Try US formats
            for fmt in Descriptor._US_DT_FORMATS:
                try:
                    return datetime.strptime(s, fmt)
                except ValueError:
                    continue
        return default


    def as_enum(
        self, path: str, enum_type: type[TEnum], default: TEnum | None = None, verbatim: bool = False
    ) -> TEnum | None:
        """
        Navigates to the given path and returns the value as a specified enum type if possible, otherwise returns the default value.

        Accepts:
         - An instance of the enum type itself.
         - The enum value directly.
         - A string representing the enum member name (case-insensitive for convenience) or value.

        If verbatim is False and the value is a string, variable expressions are expanded before conversion.
        """
        value = self.navigate(path)
        if value is ... or value is None:
            return default

        if isinstance(value, enum_type):
            return value

        # Variables expansion
        if isinstance(value, str):
            if not verbatim:
                value = expand_var_expressions(value, resolver=self.var_resolver, chassis=self._chassis)
                if value is None:
                    return default
            s = value.strip()
            # Try to match by name (case-insensitive) or stringified value
            s_lower = s.lower()
            for member in enum_type:
                if member.name.lower() == s_lower or str(member.value) == s:
                    return member

        # Try to match by direct value instantiation
        try:
            return enum_type(value)
        except ValueError:
            pass

        return default


    def as_required_descriptor(
            self,
            path: str,
            descriptor_type: type[TDescriptor] | type['Descriptor'] | None = None,
            verbatim: bool = False
        ) -> TDescriptor | 'Descriptor':
        """
        Navigates to the given path and returns the value as a specified descriptor type. Raises ConfigError if:
        - The path does not exist
        - The value is None/null
        - The value cannot be converted to the specified descriptor type (e.g., bad JSON, wrong type)

        This is the required counterpart to as_descriptor(), with no default value option.
        """
        result = self.as_descriptor(path,
                                    descriptor_type=descriptor_type,
                                    default=_REQUIRED_SENTINEL,
                                    verbatim=verbatim)

        if result is _REQUIRED_SENTINEL:
            raise ConfigError(f"Required descriptor at path `{path}` is missing or invalid in {self.__class__.__name__}[`{self.scope_path}`]")

        return result  # type: ignore


    def as_descriptor(
        self,
        path: str,
        descriptor_type: type[TDescriptor] | type['Descriptor'] | None = None,
        default: TDescriptor | 'Descriptor' | _RequiredSentinel | None = None,
        verbatim: bool = False
    ) -> TDescriptor | 'Descriptor' | None | _RequiredSentinel:
        """
        Navigates to the given path and returns the value as a specified descriptor type if possible, otherwise returns
        the default value. String values are treated as JSON objects and parsed into dictionaries before creating the
        descriptor.

        If verbatim is False and the value is a string, variable expressions are expanded before conversion.

        If default is not provided, it defaults to None. To get ConfigError behavior for required values, pass
        the sentinel value _REQUIRED_SENTINEL as the default, which as_required_descriptor does.
        """
        if descriptor_type is None:
            descriptor_type = Descriptor  # type: ignore

        if default is None:
            default = None  # Explicit to show intent

        value = self.navigate(path)
        if value is ... or value is None:
            return default

        if isinstance(value, descriptor_type):
            return value

        # Variables expansion
        if isinstance(value, str):
            if not verbatim:
                value = expand_var_expressions(value, resolver=self.var_resolver, chassis=self._chassis)
                if value is None:
                    return default
            try:
                # Attempt to parse the string as JSON and create a descriptor from it
                import json
                parsed_value = json.loads(value)
                if isinstance(parsed_value, dict):
                    value = parsed_value
            except:
                return default

        if isinstance(value, dict):
            return descriptor_type(value,
                                   chassis=self._chassis,
                                   scope=self._scope,
                                   scope_path=f"{self.scope_path}/{path}" if self.scope_path else path)

        return default


    def as_required_dict(self, path: str, verbatim: bool = False) -> dict:
        """
        Navigates to the given path and returns the value as a dictionary. Raises ConfigError if:
        - The path does not exist
        - The value is None/null
        - The value cannot be converted to a dictionary (e.g., bad JSON, wrong type)

        This is the required counterpart to as_dict(), with no default value option.
        """
        result = self.as_dict(path,
                              default=_REQUIRED_SENTINEL,
                              verbatim=verbatim)

        if result is _REQUIRED_SENTINEL:
            raise ConfigError(f"Required dict at path `{path}` is missing or invalid in {self.__class__.__name__}[`{self.scope_path}`]")

        return result  # type: ignore


    def as_dict(
            self,
            path: str,
            default: dict | _RequiredSentinel | None = None,
            verbatim: bool = False) -> dict | None | _RequiredSentinel:
        """
        Navigates to the given path and returns the value as a dictionary if possible, otherwise returns the default value.
        String values are treated as JSON objects and parsed into dictionaries before returning.

        If verbatim is False and the value is a string, variable expressions are expanded before conversion.

        If default is not provided, it defaults to None. To get ConfigError behavior for required values, pass
        the sentinel value _REQUIRED_SENTINEL as the default, which as_required_dict does.
        """
        if default is None:
            default = None  # Explicit to show intent

        value = self.navigate(path)
        if value is ... or value is None:
            return default

        if isinstance(value, dict):
            return value

        # Variables expansion
        if isinstance(value, str):
            if not verbatim:
                value = expand_var_expressions(value, resolver=self.var_resolver, chassis=self._chassis)
                if value is None:
                    return default
            try:
                # Attempt to parse the string as JSON and create a dictionary from it
                import json
                parsed_value = json.loads(value)
                if isinstance(parsed_value, dict):
                    return parsed_value
            except:
                return default

        return default


    def as_required_list(self, path: str, verbatim: bool = False) -> list:
        """
        Navigates to the given path and returns the value as a list. Raises ConfigError if:
        - The path does not exist
        - The value is None/null
        - The value cannot be converted to a list (e.g., bad JSON, wrong type)

        This is the required counterpart to as_list(), with no default value option.
        """
        result = self.as_list(path,
                              default=_REQUIRED_SENTINEL,
                              verbatim=verbatim)

        if result is _REQUIRED_SENTINEL:
            raise ConfigError(f"Required list at path `{path}` is missing or invalid in {self.__class__.__name__}[`{self.scope_path}`]")

        return result  # type: ignore


    def as_list(
            self,
            path: str,
            default: list | _RequiredSentinel | None = None,
            verbatim: bool = False) -> list | None | _RequiredSentinel:
        """
        Navigates to the given path and returns the value as a list if possible, otherwise returns the default value.
        String values are treated as JSON arrays and parsed into lists before returning.

        If verbatim is False and the value is a string, variable expressions are expanded before conversion.

        If default is not provided, it defaults to None. To get ConfigError behavior for required values, pass
        the sentinel value _REQUIRED_SENTINEL as the default, which as_required_list does.
        """
        if default is None:
            default = None  # Explicit to show intent

        value = self.navigate(path)
        if value is ... or value is None:
            return default

        if isinstance(value, list):
            return value

        # Variables expansion
        if isinstance(value, str):
            if not verbatim:
                value = expand_var_expressions(value, resolver=self.var_resolver, chassis=self._chassis)
                if value is None:
                    return default
            try:
                # Attempt to parse the string as JSON and create a list from it
                import json
                parsed_value = json.loads(value)
                if isinstance(parsed_value, list):
                    return parsed_value
            except:
                return default

        return default


CONFIG_FILE_DESCRIPTOR_PATH_ATTR = "fs-chassis-descriptor-path"
INCLUDE_PRAGMA = re.compile(r"^\s*#include<(?P<path>[^<>]+)>\s*$")
"""Matches an include string like `#include<snake.$(env).json>`; the `path` group is the file path, may have `$(env)`"""
MAX_INCLUDES: int = 10
JSONC_COMMENTS = re.compile(r'(?P<str>"(?:\\.|[^"\\])*")|//[^\r\n]*|/\*[\s\S]*?\*/')
"""Matches either a JSON string literal (group `str`, kept as-is) or a `//` line / `/* */` block comment (stripped)"""


def __jsonc_comment_replacer(match: re.Match) -> str:
    # Keep strings as-is
    literal = match.group("str")
    if literal is not None:
        return literal

    text = match.group(0)
    if text.startswith("//"):
        return ""

    # Keep line breaks of block comments so line numbers in JSON parse errors stay accurate
    newlines = "".join(ch for ch in text if ch in "\r\n")
    return newlines if newlines else " "


def strip_jsonc_comments(json_str: str) -> str:
    """
    Strips comments from a JSONC (JSON with comments) string. Supports both single-line (//) and multi-line (/* */) comments.
    Returns the JSON string without comments, preserving the original formatting and whitespace.
    Comment-like sequences inside string literals are not stripped.
    """
    if not json_str:
        return json_str

    return JSONC_COMMENTS.sub(__jsonc_comment_replacer, json_str)


class FileChassisDescriptorFactory(ChassisDescriptorFactory):
    """
    A chassis descriptor factory that creates Descriptors from local config file/s.
    The files are expected to be in JSON format and the root file must be a JSON object.

    The root file name is read from the config section named [app::{app_id}] attr `fs-chassis-descriptor-path`.
    If the attribute is not specified, then the root file is co-located with the app chassis entry point and is
    named after it, e.g. `main.py` -> `main.$(env).json`. The path is either absolute or relative to the
    entry point directory. The root file must exist if the factory is `required` (the default), otherwise
    an empty descriptor is returned when the root file is not found. Missing included files are always an error.

    The path may have an `$(env)` macro, which resolves to the environment name passed to the factory,
    e.g. `main.$(env).json` -> `main.prod.json` or `main.dev.json`. No other macros are supported at bootload.

    Any string value in the file may be an include pragma `#include<path>` which is replaced with the content
    of the referenced file. The path follows the same rules as the root file path: it may have the `$(env)` macro and
    is either absolute or relative to the entry point directory (NOT to the including file's directory).
    Included files may include other files; the whole tree is rescanned up to `MAX_INCLUDES` times, which limits the
    nesting depth and stops circular includes. If the limit is exceeded, a ConfigError is raised.
    """

    def __init__(self, required: bool = True):
        super().__init__()
        self._required = required

    @override
    def __call__(self,
                instance_id: str,
                entry_point_path: str,
                app_id: str,
                environment: str,
                host: str,
                config: ConfigParser) -> "Descriptor":

        try:
            import os

            # Read from config section named [app::{app_id}] attr `{CONFIG_FILE_DESCRIPTOR_PATH_ATTR}`; the path is relative
            # to the entry point directory, e.g. "config/chassis.json", or absolute (platform dependent).
            # When not specified defaults to a file co-located with the entry point: main.py -> main.$(env).json
            ep_path = os.path.abspath(entry_point_path)
            cfg_file = config.get(f"{PFX_APP_INI_SECTION}{app_id}", CONFIG_FILE_DESCRIPTOR_PATH_ATTR, fallback="").strip()
            if not cfg_file:
                cfg_file = f"{os.path.splitext(os.path.basename(ep_path))[0]}.$(env).json"


            ep_dir = os.path.dirname(ep_path)
            cfg_path = FileChassisDescriptorFactory.resolve_path(cfg_file, ep_dir, environment)

            if not self._required and not os.path.isfile(cfg_path):
                return Descriptor(data={})


            result = FileChassisDescriptorFactory.load_data_from_file(cfg_path)
            result = FileChassisDescriptorFactory.process_includes(result, ep_dir, environment)

            if not isinstance(result, dict):
                raise ConfigError(f"Root of descriptor file `{cfg_path}` must be a JSON map object")

            return Descriptor(data=result)
        except Exception as e:
            raise AzosError(
                message=f"!!!Catastrophic failure!!!: \n"
                        f"FileChassisDescriptorFactory was not able to obtain descriptor to bootload chassis \n"
                        f"Inspect the inner error for details \n"
                        f"Inner error: \n     {str(e)}",
                topic="chassis-bootload",
                frm=f"__call__(app_id=`{app_id}`, env=`{environment}`, host=`{host}`)",
                src=0
            ) from e

    @staticmethod
    def resolve_path(path: str, base_dir: str, environment: str) -> str:
        """
        Expands `$(env)` macro in the path using the passed environment name, then returns an absolute path as-is,
        or a relative path joined to the base directory. The chassis is not fully built yet at bootload,
        so `$(env)` is resolved from the passed environment rather than from the chassis
        """
        import os

        def resolve_env(name: str) -> tuple[bool, str]:
            return (True, environment) if name.lower() == "env" else (False, "")

        path = expand_var_expressions(path, resolver=resolve_env) or path
        return path if os.path.isabs(path) else os.path.join(base_dir, path)

    @staticmethod
    def process_includes(data: Any, base_dir: str, environment: str) -> Any:
        """
        Deep-scans the loaded data (dicts and lists) and replaces every string value matching the
        `INCLUDE_PRAGMA` regexp with the content of the referenced file. The file path may contain `$(env)` macro and is
        either absolute or relative to the base dir (the same base for all includes, regardless of nesting). Included content may have includes of its own, so the scan
        is repeated up to `MAX_INCLUDES` times, after which the includes are considered circular/too deep.
        Returns the data with includes processed (the root itself is replaced if it is an include string)
        """
        def match(v: Any) -> str | None:
            if isinstance(v, str):
                m = INCLUDE_PRAGMA.match(v)
                if m:
                    return m.group("path").strip()
            return None

        def load(path: str) -> Any:
            return FileChassisDescriptorFactory.load_data_from_file(
                FileChassisDescriptorFactory.resolve_path(path, base_dir, environment))

        def scan(node: Any) -> tuple[Any, bool]:
            path = match(node)
            if path is not None:
                return load(path), True

            found = False
            if isinstance(node, dict):
                for k, v in node.items():
                    node[k], f = scan(v)
                    found |= f
            elif isinstance(node, list):
                for i, v in enumerate(node):
                    node[i], f = scan(v)
                    found |= f
            return node, found

        for _ in range(MAX_INCLUDES):
            data, found = scan(data)
            if not found:
                return data

        # Included content may still contain pragmas after the last pass
        data, found = scan(data)
        if found:
            raise ConfigError(f"File includes exceeded maximum depth of {MAX_INCLUDES}. Look for circular includes")
        return data

    @staticmethod
    def load_data_from_file(file_path: str) -> Any:
        """
        Loads and parses data from a local file. Only JSON is supported at this time; the result is whatever
        the JSON root is (usually a dict, but included files may contain any JSON value).
        """
        import os
        import json

        if not os.path.isfile(file_path):
            raise FileNotFoundError(f"Config file not found: {file_path}")

        with open(file_path, 'r', encoding='utf-8') as f:
            content = f.read()

        # Determine the file format based on the extension
        _, ext = os.path.splitext(file_path)
        ext = ext.lower()

        if ext in ['.json']:
            #strip JSONC comments
            content = strip_jsonc_comments(content)
            data = json.loads(content)
        # Will support Laconic parser here
        #elif ext in ['.yaml', '.yml']:
        #    data = yaml.safe_load(content)
        else:
            raise ValueError(f"Unsupported config file format: {ext}")

        return data
