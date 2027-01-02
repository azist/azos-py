"""
Authorization module provides Permissions, SecurityManager and related classes to manage access control and authorization in applications.

Copyright (C) 2018 - 2027 Azist, MIT License
"""


from abc import ABC, abstractmethod
from collections.abc import Callable
import functools
import inspect
from typing import TYPE_CHECKING

from azos.ambient import Ambient
from azos.chassis import AppChassis
from azos.exceptions import AzosError
from azos.sec.user import Session, User, UserStatus

if TYPE_CHECKING:
    from azos.sec.secman import SecurityManager


class AuthorizationError(AzosError):
    """Raised when a session does not satisfy a required permission. Maps to HTTP 403"""

    def __init__(self, permission: "Permission"):
        super().__init__(message=f"Not authorized: {permission.name}",
                         topic="sec",
                         frm=permission.full_path,
                         status_code=403)
        self.permission = permission


class Permission(ABC):
    """
    Permissions are used to authorize access to resources and actions within the application.

    Represents a base authorization assertion - a permission is an instance of this class derivative that encapsulates
    a specific access control assertion.

    Use it imperatively, by allocating an instance:
    ```python
      if MyPermission(level).check(): ...   # returns bool
      MyPermission(level).demand()          # raises AuthorizationError
    ```
    or declaratively, as a decorator on any `def` or `async def` function or method, similar to a C# attribute:
    ```python
      @router.get("/doc")          # the route decorator goes ABOVE permissions, otherwise they are bypassed
      @MyPermission(level)
      @AnotherPermission(level)    # stacked permissions must all be satisfied, checked top to bottom
      async def get_doc(): ...
    ```
    Authorization is always synchronous, including when it is called from async code.
    By default the session is taken from `Ambient` and the `SecurityManager` from the current chassis `deps`,
    both at the time of the call. Instances are immutable, hence are safe to share between concurrent calls.
    """

    def __init__(self, level: int):
        self._name = self.__class__.__name__
        if self._name.endswith("Permission"):
            self._name = self._name[:-len("Permission")]

        self._level = level  # Default access level, can be overridden in subclasses

    def __repr__(self):
        return f"Permission({self.name})"

    def __call__[**P, R](self, func: Callable[P, R]) -> Callable[P, R]:
        """
        Decorates a `def` or `async def` function so that every call demands this permission before the function body runs.
        Raises `TypeError` for classes and non-callable objects.
        """
        if isinstance(func, type) or not callable(func):
            raise TypeError(f"@{self.__class__.__name__} can only decorate a function or method, got: {func!r}")

        # async functions need an async wrapper to still be recognized as such, e.g. by FastAPI
        if inspect.iscoroutinefunction(func):
            @functools.wraps(func)
            async def authorized_async(*args, **kwargs):
                self.demand()
                return await func(*args, **kwargs)

            return authorized_async  # type: ignore[return-value]

        @functools.wraps(func)
        def authorized(*args: P.args, **kwargs: P.kwargs) -> R:
            self.demand()
            return func(*args, **kwargs)

        return authorized

    @property
    def name(self) -> str:
        """
        Returns the name segment of the hierarchical path of the permission in the ACL tree.
        By default this is the class name without the `Permission` suffix
        """
        return self._name

    @property
    @abstractmethod
    def description(self) -> str:
        """Returns a dynamic description of the permission"""
        pass

    @property
    @abstractmethod
    def path(self) -> str:
        """Returns the hierarchical path of the permission in the ACL tree"""
        return self.name  # Default implementation, can be overridden in subclasses

    @property
    def full_path(self) -> str:
        """Returns the full hierarchical path of the permission in the ACL tree including the terminal name segment"""
        return f"{self.path}/{self.name}"


    @property
    def level(self) -> int:
        """Specifies the minimum access level required to perform the action associated with this permission"""
        return self._level


    def demand(self, secman: 'SecurityManager | None' = None, session: Session | None = None) -> None:
        """Same as `check` but raises `AuthorizationError` if the permission is not satisfied"""
        if not self.check(secman, session):
            raise AuthorizationError(self)


    def check(self, secman: 'SecurityManager | None' = None, session: Session | None = None) -> bool:
        """
        Checks if the user session satisfies this permission in the context of the SecurityManager.
        Returns True if the session has the required permission, False otherwise.

        When not provided, `secman` is resolved from the current chassis `deps` (raises if it is not registered),
        and `session` is the ambient one.
        """
        if secman is None:
            from azos.sec.secman import SecurityManager  # deferred: secman imports this module
            secman = AppChassis.get_current_instance().deps.get(SecurityManager)

        if session is None:
            session = Ambient.get_session()  # Use ambient session if none provided

        user = session.user

        if user is None:
            return False  # No user associated with the session, cannot satisfy permission

        if user.status == UserStatus.SYSTEM:
            return True  # System user has all permissions effectively bypassing all security logic altogether

        access = secman.authorize(user, self)

        if access is None:
            return False  # No explicit access granted, deny by default

        return self._check_access_level(secman, session, access)


    def _check_access_level(self, secman: 'SecurityManager', session: 'Session', access: int) -> bool:
        """
        Checks if the provided access level satisfies the required level for this permission.
        Returns True if the access level is sufficient, False otherwise.
        """
        return access >= self.level
