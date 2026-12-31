"""
Uniform application chassis pattern.
Based on Azos.net implementation but with a more opinionated design and Pythonic approach. It is a singleton object
which gets initialized at the application entry point (such as `main.py`) and provides global boilerplate for app instance
identification, logical host name mapping and configuration root. It also provides a `DIContainer` for dependency
injection and service location.

Copyright (C) 2018 - 2026 Azist, MIT License
"""

import logging
import os
import atexit
import re
from time import time
import uuid
import platform

from abc import abstractmethod
from enum import Enum
from typing import (Any, Protocol, Sequence, Type, Dict, List, Optional,
                    Callable, Tuple, TypeVar, override, TYPE_CHECKING)
from pathlib import Path
from configparser import ConfigParser

from azos.atom import encode as aencode
from azos.exceptions import AzosError
from azos.oop import DisposableObject
from azos.stock_content import loader

if TYPE_CHECKING:
    from azos.descriptor import Descriptor


ENV_ENVIRONMENT_NAME_VAR = "SKY_ENVIRONMENT"
"""Name of the environment variable which holds Azos/SKY environment name, such as DEV/TEST/PROD"""

DEFAULT_ENV_NAME = "local"
"""Default environment name if not specified in env var or chassis allocation"""

DEFAULT_APP_ID = "azos"
"""Default application id which is used when no chassis is allocated"""

VAR_EXPANSION_PATTERN = re.compile(r'\$\(([^)]+)\)')
"""Matches $(var) pattern used in config values etc."""

INCLUDE_REX_PATTERN = re.compile(r'^#include<([^\s>]+)>$', re.MULTILINE)
"""Matches #include<X> file include pragma used with `process_includes()`"""

PFX_CHASSIS = "chassis::"
"""
Prefix for application chassis variables, such as `chassis::app`, `chassis::env` etc. This is used in various
configurations for example in log formatters to include chassis variables into logs
"""

PFX_CHASSIS_LEN = len(PFX_CHASSIS)
"""Length of the chassis variable prefix, used for optimization when parsing variable names"""

INCLUDE_MAX_DEPTH = 10
"""Maximum depth of nested includes to prevent infinite recursion. This is a safeguard"""

PFX_STOCK = "stock::"
"""Prefix for stock artifact path - paths that start with this prefix are read by stock content loader"""

PFX_STOCK_LEN = len(PFX_STOCK)
"""Length of the stock variable prefix, used for optimization when parsing var names"""

PFX_APP_INI_SECTION = "app::"
"""Prefix for application ini section name where app-chassis level variables such as `version`, `description`, `host` etc. are stored"""

class ConfigError(AzosError):
    """Custom exception type for configuration errors"""
    pass


def expand_var_expressions(val: str | None,
                           resolver: Callable[[str], Tuple[bool, str]] | None = None,
                           chassis: Optional["AppChassis"] = None) -> str | None:
    """
    Expands variables which have a form of `$(expr)` by invoking expression resolver for each.
    If no resolver passed then uses default env var resolver.
    Variable expansion definitions can NOT nest, for example this is invalid: `$(abc$(a))`.
    Works in multiple passes until no more variables are found or maximum depth is reached.
    This allows for chained variable expansions such as `$(var1)` where var1's value is `$(var2)` and so on.

    args:
        val: input string to expand
        resolver: optional custom resolver function which takes variable name and returns a tuple of
          (handled: bool, value: str). If handled is True then value is used as the resolved value, otherwise
          default env var resolver is used.
        chassis: optional AppChassis instance to resolve chassis variables such as `$(chassis::app)`, `$(chassis::env)` etc.

    returns:
        Expanded string with all variables resolved. If a variable cannot be resolved, it remains unchanged
        in the output.
    """

    if val is None:
        return None

    original = val
    i = 0
    while True:
        if i == INCLUDE_MAX_DEPTH:
            raise ConfigError(f"Expression '{original}'->'{val}' exceeded maximum var expansion depth of {INCLUDE_MAX_DEPTH}. "
                              f"Look for circular references or missing env vars.")

        matched, val = expand_var_expressions_once(val, resolver, chassis)

        if not matched:
            break

        i += 1

    return val



def expand_var_expressions_once(val: str | None,
                                resolver: Callable[[str], Tuple[bool, str]] | None = None,
                                chassis: Optional["AppChassis"] = None) -> Tuple[bool, str | None]:
    """
    Expands variables which have a form of `$(expr)` by invoking expression resolver for each.
    If no resolver passed then uses default env var resolver.
    Variable expansion definitions can NOT nest, for example this is invalid: `$(abc$(a))`.
    Works in a  single pass, meaning that if the resolved value contains more variables,
    they will NOT be expanded in this call.

    args:
        val: input string to expand
        resolver: optional custom resolver function which takes variable name and returns a tuple of
          (handled: bool, value: str). If handled is True then value is used as the resolved value, otherwise
          default env var resolver is used.
        chassis: optional AppChassis instance to resolve chassis variables such as `$(chassis::app)`, `$(chassis::env)` etc.

    returns:
        Expanded string with all variables resolved in this pass. If a variable cannot be resolved, it remains unchanged
        in the output. Single pass meaning that if the resolved value contains more variables, they will not be
         expanded in this call. See `expand_var_expressions()` for multi-pass expansion.
    """
    if val is None:
        return False, None

    # If the string doesn't even have '$', we can skip regex entirely
    if "$" not in val:
        return False, val

    had_match = False

    def replace_match(match: re.Match) -> str:
        nonlocal had_match
        had_match = True

        var_name = match.group(1)

        # Priority 1: Custom Resolver
        if resolver:
            handled, resolved_value = resolver(var_name)
            if handled:
                return str(resolved_value)

        #Priority 2: Chassis Variables
        if var_name.startswith(PFX_CHASSIS) and len(var_name) > PFX_CHASSIS_LEN:
            ac = chassis if chassis else AppChassis.get_current_instance()
            nm = var_name[PFX_CHASSIS_LEN:]
            return str(getattr(ac, nm, nm)) # some properties are not strings, e.g. `origin` is an int

        #Priority 3: App config $(@sect->key) syntax
        if var_name.startswith("@") and len(var_name) > 4: # @x->y is the minimum length = 5 chars
            ac = chassis if  chassis else AppChassis.get_current_instance()
            sect,_, atr = var_name[1:].partition("->")
            if len(sect) > 0 and len(atr) > 0:
                return ac.config.get(sect, atr, fallback="")

        # Priority 4: OS Environment
        # Using match.group(0) as default keeps the $(VAR) intact if not found
        return os.environ.get(var_name, match.group(0)) or ""

    result =  VAR_EXPANSION_PATTERN.sub(replace_match, val)
    return had_match, result


def process_includes(root_path: Path,
                     content: str,
                     expand_vars: bool = False,
                     resolver: Callable[[str], Tuple[bool, str]] | None = None,
                     chassis: Optional["AppChassis"] = None) -> str:
    """
    Replaces lines starting with '#include<X>' with the content of file X.
    If X starts with "!" then the file is required and the system throws exception if such file
    is not found, otherwise the include clause is replaced with an empty string

    Args:
        root_path: A Path as of which to search for files
        content: Input string to process.
        expand_vars: pass True to expand environment vars in the include
        resolver: optional env var resolver functor
        chassis: application chassis instance, or current will be used if None

    Returns:
        Modified string with includes expanded.

    Raises:
        FileNotFoundError: If an include file is missing and was referenced with "!" in the
        beginning, otherwise an empty string will be returned
    """
    def replace_match(match: re.Match) -> str:
        filename = str(match.group(1))

        if expand_vars:
            filename = expand_var_expressions(filename, resolver, chassis)

        if filename is None:
            return "" # empty string if filename is None after expansion

        filename = filename.strip() # safeguard
        required = len(filename) > 1 and filename.startswith("!")
        if required:
            filename = filename[1:]

        if filename == "":
            if required:
                raise FileNotFoundError(f"Required include file is unknown after var evaluation")
            else:
                return "" # empty string if filename is empty after expansion

        if filename.startswith(PFX_STOCK) and len(filename) > PFX_STOCK_LEN:
            stock_path = filename[PFX_STOCK_LEN:]
            stock_content = loader.load_text_content(stock_path)
            if stock_content is None:
                if required:
                    raise FileNotFoundError(f"Required stock content file is not found: `{stock_path}`")
                else:
                    return "" # empty string if referenced stock content is not found
            return stock_content

        file_path = root_path.joinpath(filename)
        if not file_path.is_file():
            if required:
                raise FileNotFoundError(f"Required include file is not found: `{file_path}`")
            else:
                return "" # empty string if referenced file is not found
        return file_path.read_text()  # Preserves newlines and encoding

    return INCLUDE_REX_PATTERN.sub(replace_match, content)


T = TypeVar("T")
TComponent = TypeVar("TComponent", bound="AppComponent")

class DIContainer:
    """
    Implements service location/dependency injection pattern by providing a double registry of
    dict[Type, Dict[str, instance]] dependency instances.

    Important: `DIContainer` does not assume any component ownership. Treat it as a specialized data structure
    for storing and retrieving dependencies. It is the responsibility of the owners/directors to manage dependency
    life cycles.
    """

    def __init__(self) -> None:
        self._deps: dict[Type, Dict[str, Any]] = {}

    def purge(self, t_dep: Type | None = None):
        """Drops all dependencies and starts anew, if you supply a type then drops only dependencies of that type"""
        if t_dep is None:
          self._deps = { }  # Clear all
        else:
          self._deps.pop(t_dep, None)

    def register(self, t_dep: Type, instance: Any, name: str | None = None) -> bool:
        """
        Registers a dependency instance of type and optional name.
        The instance MUST be of tDep class assignment-compatible.

        :param self: Self reference
        :param t_dep: Dependency type such as abstract base type of service (and interface)
        :type t_dep: Type of service to register
        :param instance: An instance of the said type
        :type instance: type or subtype of tDep
        :param name: Optional name, to resolve instance by name, if not used then `*` is assumed
        :return: True if was added, false if already existed and was replaced
        """
        if t_dep is None:
            raise TypeError("Missing dependency type")

        if instance is None:
            raise ValueError("Missing dependency instance")

        if not isinstance(instance, t_dep):
            raise TypeError(f"Mismatch in dep registration of type `{t_dep}`, but instance is not of that type")

        if not name:
            name = "*"

        named = self._deps.get(t_dep, None) # Get type bucket
        if named is None:
            named = { }
            self._deps[t_dep] = named

        was = name in named
        named[name] = instance
        return not was


    def try_get(self, t_dep: Type[T], name: str | None = None) -> T | None:
        """
        Tries to resolve a dependency of the specifies type and optional name.
        If resolution fails, returns None, unlike the `get` method which throws

        :param self: Self ref
        :param t_dep: Dependency type such as abstract base type of service (and interface)
        :type t_dep: Type[T] of service to get
        :param name: Optional name, in NOne then `*` is used for any
        :return: Dependency instance of the requested type or None
        """
        if t_dep is None:
            return None

        named = self._deps.get(t_dep, None)
        if named is None:
            return None;

        if not name:
            name = "*"

        return named.get(name, None)


    def get(self, t_dep: Type[T], name: str | None = None) -> T:
        """
        Resolve a dependency of the specifies type and optional name.
        If resolution fails, then throws, unlike the `try_get` method which return None

        :param self: Self ref
        :param t_dep: Dependency type such as abstract base type of service (and interface)
        :type t_dep: Type[T] of service to get
        :param name: Optional name, in NOne then `*` is used for any
        :return: Dependency instance of the requested type or None
        """
        result = self.try_get(t_dep, name)
        if result is None:
            raise ValueError(f"Could not resolve dependency requirement {t_dep}('{name}')"
                             f"Revise chassis dependency registration like `chassis.deps.register({t_dep}, instance, '{name}')`")
        return result


class Injector:
    """
    Facilitates Dependency resolution and injection from `DIContainer` instance mounted on the
    current application chassis.

    Examples:
       For example, in a FastAPI application you can succinctly declare injectable dependencies
       using `typing.Annotated` and `fastapi.Depends`:

       ```python

        WeatherDep = Annotated[IWeatherService, Depends(Injector(IWeatherService, "national"))]

        @app.get("/weather/")
        async def get_weather(weather: WeatherDep):
            return weather.get_hourly('Elm Shores, TX')

        @app.get("/weather2/")  # or use `inject(T)` FastAPI helper
        async def get_weather2(weather: inject(IWeather)):
            return weather.get_hourly('Another Town, OH')
       ```
    """
    def __init__(self, target_type: Type[Any], target_name: str| None = None):
       self.target_type = target_type
       self.target_name = target_name

    def __call__(self) -> Any:
        chassis = AppChassis.get_current_instance()
        return chassis.deps.get(self.target_type, self.target_name)


class ChassisDescriptorFactory(Protocol):
    """
    Protocol for a factory that creates application chassis descriptors.
    Implementers should provide a callable that takes the necessary parameters
    and returns a `Descriptor` instance.
    """
    def __call__(self,
                 instance_id: str,
                 entry_point_path: str,
                 app_id: str,
                 environment: str,
                 host: str,
                 config: ConfigParser) -> "Descriptor":
        ...


class AppChassis(DisposableObject):
    """
    Application chassis pattern provides global boilerplate for app instance identification,
    logical host name mapping and configuration root. It is a singleton object which get initialized
    only at the application entry point (such as `main.py`)

    Notes:
        This is a purposely opinionated design pattern applied to Azos applications to set the unified
        approach to application architecture
    """

    __s_default: Optional["AppChassis"] = None
    __s_current: Optional["AppChassis"] = None
    __s_global_dependency_callbacks: List[Callable] = []


    @staticmethod
    def register_global_dependency_callback(callback: Callable):
        """Registers global dependency callback function if it is not yet registered"""
        if callback not in AppChassis.__s_global_dependency_callbacks:
          AppChassis.__s_global_dependency_callbacks.append(callback)


    @staticmethod
    def get_default_instance() -> "AppChassis":
      """
      Returns the ever-present default Application class instance.
      This is a framework internal method which should not be utilized in business apps
      """
      return AppChassis.__s_default # pyright: ignore[reportReturnType]


    @staticmethod
    def get_current_instance() -> "AppChassis":
      """
      Returns the current Application singleton which was allocated the last.
      If not explicit allocation was ever made then the default instance is returned.
      This is a framework internal method which should not be utilized much is ever in business apps
      which should use DI instead
      """
      current = AppChassis.__s_current
      return current if current is not None else AppChassis.__s_default # pyright: ignore[reportReturnType]


    def __init__(self,
                 app_id: str,
                 ep_path: str,
                 environment_name: str | None = None,
                 config: ConfigParser | None = None,
                 descriptor_factory: ChassisDescriptorFactory | None = None):
        existing = AppChassis.__s_current
        if existing is not None:
            raise RuntimeError(f"AppChassis({existing.app}) instance is already allocated. Dispose it first")

        super().__init__()

        self._deps = DIContainer()
        self._utc_start = time() # epoch
        self._is_default = False
        self._instance_id = uuid.uuid4().hex
        self._components: List[AppComponent] = []
        self._entry_point_path = os.path.abspath(ep_path)
        self._app = app_id if app_id else DEFAULT_APP_ID
        self._instance_tag = self._instance_id[:8] # Tag is a shortened app id
        self._host = platform.node() # by default OS host name, may be overridden by config value `host` in the app section

        # 1. Environment name is determined first
        self._environment = self._get_environment(environment_name)

        # 2. Must be after _env so we know which config file to load,
        # but before _descriptor so that descriptor can use config
        self._config = self._load_config(config) # use the supplied one or load co-located file

        # 3. Must be after _config is loaded
        self._descriptor = self._load_descriptor(descriptor_factory)

        # reassign host from config, because host is used in logging and other places
        # we need to store it pre-computed
        configured_host_name = self._config.get(self.app_ini_section, "host", fallback=None)
        if configured_host_name is not None and configured_host_name.strip() != "":
            self._host = configured_host_name.strip()

        self._origin: int = 0
        configured_origin = self._config.get(self.app_ini_section, "origin", fallback=None)
        if configured_origin is not None:
            # let exception float
            self._origin = aencode(configured_origin)

        if AppChassis.__s_default is None:
            AppChassis.__s_default = self
            self._is_default = True
        else:
            AppChassis.__s_current = self
            self._is_default = False

        # Notify all dependencies. They look up the current instance, hence it is already switched above
        try:
            for callback in AppChassis.__s_global_dependency_callbacks:
                if callable(callback):
                    callback()
        except BaseException:
            # The caller never gets this instance, so nobody else could dispose it: switch back to the default one
            try:
                self.dispose()
            except Exception as ex: # must not replace the original error
                logging.getLogger("AppChassis").critical(f"Error disposing chassis which failed to load: {ex}", exc_info=ex)
            raise


    def __del__(self):
         if not getattr(self, "_is_default", True): # not set when the constructor failed early
             super().__del__() # call base class finalizer for leak detection


    @override
    def dispose(self) -> None:
        if self._is_default:
            # Never dispose default instance, it is always present and should not be disposed
            return

        super().dispose()


    @override
    def _dispose(self) -> None:
        # Not called for default instance

        logger = logging.getLogger("AppChassis")

        all = self._components.copy() # copy to avoid concurrent modification during dispose
        all.reverse()
        for c in all:
            try:
                c.dispose()
            except Exception as ex:
                error = f"Error disposing component {c.__class__.__name__}: {ex}"
                logger.critical(error)


        AppChassis.__s_current = None

        # Notify all dependencies AFTER context switch
        for callback in AppChassis.__s_global_dependency_callbacks:
            if callable(callback):
                callback()


    def __repr__(self) -> str:
        return (f"{self.__class__.__name__}(`{self._app}` {"(DEFAULT)" if self._is_default else ""} `{self._environment}` "
                f"`{self._host}`  `{self._instance_tag}` `{self._entry_point_path}`)")


    def _get_environment(self, environment_name: str | None) -> str:
       """
       Returns environment name supplied or default to environment variable `SKY_ENVIRONMENT`

       Note:
            The returned value is always lowercase
       """
       if environment_name is not None and environment_name != "" and not environment_name.isspace():
          return environment_name.lower()

       environment_name = os.getenv(ENV_ENVIRONMENT_NAME_VAR,
                                    os.getenv(ENV_ENVIRONMENT_NAME_VAR.lower(), DEFAULT_ENV_NAME))

       return environment_name.lower() if environment_name else DEFAULT_ENV_NAME


    def _load_config(self, config: ConfigParser | None) -> ConfigParser:
        """
        Loads config INI file co-located with the entry point.
        The file takes format: `main-ENV.ini` where `ENV` is the name of your environment,
        for example:  `./main-dev.ini`, `./main-prod.ini` etc.
        If environment specific file is not found, then system tries to load from
        non-environment file such as `./main.ini`
        """
        if config is not None:
            return config # pass-through

        config = ConfigParser() # config always exists, even an empty one

        path = Path(self._entry_point_path)
        # Try Environment-specific file first
        full = path.parent.joinpath(f"{path.stem}-{self._environment}.ini")
        fn = None
        if os.path.isfile(full):
            fn = full
        else:
            # No environment name at all
            full = path.parent.joinpath(f"{path.stem}.ini")
            if os.path.isfile(full):
                fn = full

        if fn:
            # config.read(fn)
            source = fn.read_text()
            # Pre process source
            for x in range(INCLUDE_MAX_DEPTH):
                was = source
                source = process_includes(path.parent,
                                          source,
                                          expand_vars=True,
                                          chassis=self) #  #include<!../cfg/log-$(ENV_NAME).ini>
                if was == source: break
            # ------------------
            config.read_string(source, f"Interpolated config `{str(fn)}`")

        return config


    def _load_descriptor(self, descriptor_factory: ChassisDescriptorFactory | None) -> "Descriptor":
        """
        Load the application descriptor using the provided descriptor factory.
        If no descriptor factory is provided, a default empty descriptor is created and sealed.
        """
        from azos.descriptor import Descriptor

        if descriptor_factory is None:
            result = Descriptor({}, chassis = self) # type: ignore
            return result

        result = descriptor_factory(
            instance_id=self._instance_id,
            entry_point_path=self._entry_point_path,
            app_id=self._app,
            environment=self._environment,
            config=self._config,
            host=self._host
        )
        result._chassis = self # type: ignore

        return result


    @property
    def is_default(self) -> bool:
        """Return True if this is a default Application instance"""
        return self._is_default


    @property
    def config(self) -> ConfigParser:
        """Returns ConfigParser object for this app. It is always present even if app does not have a config file"""
        return self._config


    @property
    def descriptor(self) -> "Descriptor":
        """Returns the root application configuration descriptor for this chassis"""
        return self._descriptor


    @property
    def entry_point_path(self) -> str:
        """Returns full absolute path to the entrypoint"""
        return self._entry_point_path


    @property
    def environment(self) -> str:
        """Return environment name - always lowercase"""
        return self._environment


    @property
    def env(self) -> str:
        """Alias for `environment`, a shortcut for config variables: `$(chassis::env)`"""
        return self.environment


    @property
    def instance_id(self) -> str:
        """Return a string identifier of the running instance"""
        return self._instance_id


    @property
    def instance_tag(self) -> str:
        """Return a short tag id of the running instance - used for logging"""
        return self._instance_tag


    @property
    def host(self) -> str:
        """Returns logical host name of this machine. Read from [app::<app-id>]host=... or defaults to physical host name"""
        return self._host

    @property
    def origin(self) -> int:
        """Returns logical origin atom int value of this machine. Reads from [app::<app-id>]origin=atom or defaults to 0"""
        return self._origin

    @property
    def app(self) -> str:
        """Short application id. Atom recommended"""
        return self._app

    @property
    def app_ini_section(self) -> str:
        """
        Returns the name of the application ini section where app-chassis level variables such as `version`, `description`,
        `host` etc. are stored. For example: `app::myapp` for app id `myapp`.
        """
        return f"{PFX_APP_INI_SECTION}{self._app}"

    @property
    def description(self) -> str:
        """
        Returns the application description which is taken from root config descriptor or
        from app config section `[app::<app-id>]/description` attribute. If none is found, returns a
        default description: `Application <app_id> ver. <version>`.
        """

        result = self.descriptor.as_str("description")

        if not result:
            result = expand_var_expressions(
                self._config.get(self.app_ini_section, "description", fallback=None), # the section or attribute may be absent
                chassis=self)

        if not result:
            result = f"Application `{self._app}` ver. `{self.version}`"

        return result


    @property
    def version(self) -> str:
        """
        Returns the application version from [app::<app-id>]/version configuration.
        You can use ENV_VAR expansion like so:
          `version = $(chassis::env)-1.0.0` which will expand to `dev-1.0.0` if the environment is `dev`
        or
          `version = $(chassis::app)-$(chassis::env)-$(VERSION)` which will expand to `myapp-dev-1.0.0`
          if the app id is `myapp` and environment is `dev`  and env var `VERSION` is set to `1.0.0`.
        If no version is found, returns `unknown`
        """

        result = expand_var_expressions(
            self._config.get(self.app_ini_section, "version", fallback=None), # the section or attribute may be absent
            chassis=self)

        if not result:
            result = "unknown"

        return result


    @property
    def utc_start(self) -> float:
        """Returns the UTC epoch time when this chassis was allocated"""
        return self._utc_start


    @property
    def components(self) -> Sequence["AppComponent"]:
        """
        Returns a sequence of components which are registered with this chassis.
        You can use this for runtime introspection of what components are present in the system, for diagnostics.
        Returns a readonly copy of the internal component registry
        """
        return tuple(self._components)


    @property
    def deps(self) -> DIContainer:
        """
        Returns `DIContainer` which you use to register at entry point and then resolve application dependencies
        at runtime.

        This is the cornerstone of dependency injection solution, acting as a chassis-central service locator,
        you outline application logic as service contracts and then provide various implementations for them.
        At the application entry, we register dependencies by associating an optionally-named instance of the
        said service of interest with the resolver (this property).

        At runtime various other components can now
        polymorphically resolve or inject dependencies into themselves
        """
        return self._deps


    def configured(self, path: str) -> "Descriptor":
        """Returns a configured descriptor by its path from the root application descriptor"""
        return self._descriptor.as_descriptor(f"!{path}") # type: ignore


    def make_specific(self, type_cls: Type[TComponent],
                    descriptor: Descriptor | str,
                    director: AppComponent | None = None) -> TComponent:
        """
        Instantiates the specified `type_cls` component using the provided descriptor.

        Returns an instance of the type_cls, configured according to the provided descriptor.
        """
        if isinstance(descriptor, str):
            descriptor = self.configured(descriptor)

        return type_cls(self, director, descriptor) # type: ignore


    def make_configured(self, expected_type: Type[TComponent],
                            descriptor: Descriptor | str,
                            director: AppComponent | None = None,
                            default_type_name: str = "") -> TComponent:
        """
        A shortcut to factory utils. Instantiates a `expected_type`-subtype component using the provided descriptor.

        Returns an instance of the expected type, configured according to the provided descriptor.
        """
        from azos.factoryutils import make

        if isinstance(descriptor, str):
            descriptor = self.configured(descriptor)

        type_name = descriptor.as_str("type", default_type_name)
        if not type_name:
            raise ValueError("Descriptor must have a 'type' attribute specifying the type name.")

        return make(expected_type, type_name, self, director, descriptor)


    def __enter__(self):
        """
        Context manager entry point. Loops through all owned components and enters their context managers if they
        implement `__enter__` methods. This allows for deterministic context management of components
        that require it, such as setting up cross-component references.

        Notice: Unlike async counterpart this method does NOT call async context managers because it is not possible to call
        async methods from sync context. If a component implements only async context manager, it will be skipped by this method.

        An error aborts the start: the already entered components are exited in reverse order, then the error is re-raised.
        The component which raised is not exited (same as in the Python `with` statement), it must clean up after itself.
        """
        all = self._components.copy() # copy to avoid concurrent modifications
        entered: List[AppComponent] = []
        for component in all:
            try:
                if hasattr(component, "__enter__"):
                    component.__enter__() # type: ignore
            except BaseException as ex: # including KeyboardInterrupt
                self._log_component_error("ENTER", component, ex)
                self._log_enter_failure(component, ex, self._exit_components(entered, type(ex), ex, ex.__traceback__))
                raise
            entered.append(component)

        return self


    def __exit__(self, exc_type, exc_value, traceback):
        """
        Context manager exit point. Loops through all owned components in reverse order and exits their context managers
        if they implement `__exit__` methods. This allows for deterministic context management of components
        that require it, such as tearing down cross-component references.

        Notice: Unlike async counterpart this method does NOT call async context managers because it is not possible to call
        async methods from sync context. If a component implements only async context manager, it will be skipped by this method.

        An error does not abort the stop: all components get exited, see `_complete_exit` for what is raised afterwards.
        """
        errors = self._exit_components(self._components, exc_type, exc_value, traceback)
        self._complete_exit(errors, exc_value)


    def _exit_components(self, components: List[AppComponent], exc_type, exc_value, traceback) -> List[Tuple[AppComponent, BaseException]]:
        """Exits ALL components in reverse order, returns errors instead of raising them"""
        errors: List[Tuple[AppComponent, BaseException]] = []
        for component in reversed(components.copy()): # copy to avoid concurrent modification during possible dispose
            try:
                if hasattr(component, "__exit__"):
                    component.__exit__(exc_type, exc_value, traceback) # type: ignore
            except BaseException as ex:
                if ex is exc_value: continue # the component just re-raised what it was given, this is not its own error
                self._log_component_error("EXIT", component, ex)
                errors.append((component, ex))
        return errors


    async def __aenter__(self):
        """
        Async context manager entry point. Loops through all owned components and enters their ASYNC and SYNC context
        managers if they implement `__aenter__` or `__enter__` methods. This allows for deterministic context management
        of components that require it, such as setting up cross-component references.

        ASYNC context managers are preferred, but if a component only implements a synchronous `__enter__` method,
        it will be called as well in a blocking way.

        An error aborts the start: the already entered components are exited in reverse order, then the error is re-raised.
        The component which raised is not exited (same as in the Python `with` statement), it must clean up after itself.
        """
        all = self._components.copy()  # copy to avoid concurrent modifications
        entered: List[AppComponent] = []
        for component in all:
            try:
                if hasattr(component, "__aenter__"): # 1
                    await component.__aenter__()  # type: ignore
                elif hasattr(component, "__enter__"): # 2
                    component.__enter__()  # type: ignore
            except BaseException as ex: # including asyncio.CancelledError
                self._log_component_error("ENTER", component, ex)
                self._log_enter_failure(component, ex, await self._exit_components_async(entered, type(ex), ex, ex.__traceback__))
                raise
            entered.append(component)
        return self


    async def __aexit__(self, exc_type, exc_value, traceback):
        """
        Async context manager exit point. Loops through all owned components in reverse order and exits their ASYNC AND SYNC
        context managers if they implement `__aexit__` or `__exit__` methods. This allows for deterministic context management
        of components that require it, such as tearing down cross-component references.

        ASYNC context managers are preferred, but if a component only implements a synchronous `__exit__` method,
        it will be called as well in a blocking way.

        An error does not abort the stop: all components get exited, see `_complete_exit` for what is raised afterwards.
        """
        errors = await self._exit_components_async(self._components, exc_type, exc_value, traceback)
        self._complete_exit(errors, exc_value)


    async def _exit_components_async(self, components: List[AppComponent], exc_type, exc_value, traceback) -> List[Tuple[AppComponent, BaseException]]:
        """Async counterpart of `_exit_components`"""
        errors: List[Tuple[AppComponent, BaseException]] = []
        for component in reversed(components.copy()): # copy to avoid concurrent modification during possible dispose
            try:
                if hasattr(component, "__aexit__"): # 1
                    await component.__aexit__(exc_type, exc_value, traceback)  # type: ignore
                elif hasattr(component, "__exit__"): # 2
                    component.__exit__(exc_type, exc_value, traceback)  # type: ignore
            except BaseException as ex:
                if ex is exc_value: continue # the component just re-raised what it was given, this is not its own error
                self._log_component_error("EXIT", component, ex)
                errors.append((component, ex))
        return errors


    def _complete_exit(self, errors: List[Tuple[AppComponent, BaseException]], exc_value: BaseException | None) -> None:
        """
        Logs and raises the errors collected by the chassis exit, does nothing if there are none:
          - a cancellation/interrupt (`asyncio.CancelledError`, `KeyboardInterrupt` etc.) is raised as-is, so it keeps working;
          - if the `with` block itself has failed, then nothing is raised so its original error is not replaced, it only gets a note;
          - otherwise an `ExceptionGroup` is raised, even for a single error.
        """
        if not errors: return

        summary = f"Chassis EXIT failed with {len(errors)} error(s): {self._describe_errors(errors)}"
        logging.getLogger("AppChassis").critical(summary)

        for _, error in errors:
            if not isinstance(error, Exception): raise error

        if exc_value is not None:
            exc_value.add_note(summary)
            return

        raise ExceptionGroup(summary, [error for _, error in errors]) # type: ignore


    def _log_enter_failure(self, component: AppComponent, error: BaseException, exit_errors: List[Tuple[AppComponent, BaseException]]) -> None:
        """Logs the final outcome of a failed chassis start, after the already entered components were exited"""
        summary = f"Chassis ENTER failed, the start is aborted: {self._describe_errors([(component, error)])}"
        if exit_errors:
            summary += f"; then {len(exit_errors)} error(s) exiting the already entered components: {self._describe_errors(exit_errors)}"
        logging.getLogger("AppChassis").critical(summary)


    @staticmethod
    def _log_component_error(phase: str, component: AppComponent, error: BaseException) -> None:
        """Logs an error of one component with its stack trace, at once: the steps which follow may take long"""
        logging.getLogger("AppChassis").error(
            f"Chassis {phase} error in {component.__class__.__name__}({component.sid}): {error.__class__.__name__}", exc_info=error)


    @staticmethod
    def _describe_errors(errors: List[Tuple[AppComponent, BaseException]]) -> str:
        return "; ".join(f"{i}. {c.__class__.__name__}({c.sid}): {e.__class__.__name__}: {e}" for i, (c, e) in enumerate(errors, 1))



# ##########################################################
# ############       COMPONENTS     ########################
# ##########################################################


class IAppComponent(Protocol):
    """
    Protocol defining the contract for application components which are aware of the chassis and can access its
    properties and dependencies. Application components get auto registered with app chassis, this way we can get a
    list of all application components at runtime by accessing `chassis.components` property. This can be used for
    diagnostics, monitoring, etc.

    Note:
     It is app components that own other components (directors). Directors (owners) should know how to deterministically
     dispose their owned components, but the chassis disposes all left components on its own disposal, typically
     the directors should dispose their owned components.
    """

    @property
    def sid(self) -> int:
        """Returns a numeric sys id of this component, which is unique within the application instance. It is assigned
        sequentially in order of component creation. Among other things it is used for component listing in tools
        """
        ...


    @property
    def chassis(self) -> AppChassis:
        """Returns the application chassis instance associated with this component"""
        ...


    @property
    def director(self) -> Optional["IAppComponent"]:
        """
        Returns the director component which owns/directs this component, or None if this component is not owned by
        any other component. Directors typically own the lifetime of their components, meaning that when a director
        gets disposed, it disposes all of its components as well. This is a common pattern in component-based
        architectures.
        """
        ...



class AppComponent(DisposableObject):
    """
    Base class for application components which are aware of the chassis and can access its properties and dependencies.
    Application components get auto registered with app chassis, this way we can get a list of all application
    components at runtime by accessing `chassis.components` property. This can be used for diagnostics, monitoring, etc.

    Note:
     It is app components that own other components (directors). Directors (owners) should know how to deterministically
     dispose their owned components, but the chassis disposes all left components on its own disposal, typically
     the directors should dispose their owned components.
    """

    _s_sid_counter = 0

    def __init__(self, chassis: AppChassis, director: Optional["AppComponent"] = None) -> None:
        if chassis is None:
            raise ValueError(f"AppComponent->{self.__class__.__name__} requires a non-null AppChassis reference")

        if director is not None:
            if not isinstance(director, AppComponent):
                raise TypeError(f"AppComponent->{self.__class__.__name__} director must be of type AppComponent or None")

            if director._chassis != chassis:
                raise ValueError(f"AppComponent->{self.__class__.__name__} director component chassis mismatch")

        super().__init__()

        AppComponent._s_sid_counter += 1

        self._sid = AppComponent._s_sid_counter
        self._chassis = chassis
        self._director = director
        self._chassis._components.append(self) # Register component with the chassis, so we can get a list of all components


    @override
    def _dispose(self) -> None:
        try:
            self._chassis._components.remove(self) # Remove self from chassis registry
        except ValueError: pass # if not found, ignore. This is the most efficient way


    @property
    def sid(self) -> int:
        """
        Returns a numeric sys id of this component, which is unique within the application instance. It is assigned
        sequentially in order of component creation. Among other things it is used for component listing in tools
        """
        return self._sid


    @property
    def chassis(self) -> AppChassis:
        """Returns the application chassis instance associated with this component"""
        return self._chassis


    @property
    def director(self) -> Optional["AppComponent"]:
        """
        Returns the director component which owns/directs this component, or None if this component is not owned by
        any other component. Directors typically own the lifetime of their components, meaning that when a director gets disposed,
        it disposes all of its components as well. This is a common pattern in component-based architectures.
        """
        return self._director




# ##########################################################
# ########        APP GLOBAL BOOTSTRAP          ############
# ##########################################################

def _atexit_cleanup():
    AppChassis.get_current_instance().dispose()

atexit.register(_atexit_cleanup)

# Allocate default instance of chassis
AppChassis(DEFAULT_APP_ID, __file__)
