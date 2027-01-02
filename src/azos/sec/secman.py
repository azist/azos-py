"""
Security manager module provides the SecurityManager application component which authorizes users against permissions.

Copyright (C) 2018 - 2027 Azist, MIT License
"""


from azos.chassis import AppChassis, AppComponent
from azos.sec.permissions import Permission
from azos.sec.user import User


class SecurityManager(AppComponent):
    """
    Application component responsible for authorization of users.
    """

    def __init__(self, chassis: AppChassis, director: AppComponent | None = None):
        super().__init__(chassis, director)


    def authorize(self, user: User, permission: Permission) -> int | None:
        """
        Returns the access level granted to the user for the specified permission, or None if no access is granted.

        This is called synchronously from async code as well, so implementations must not block on I/O:
        decide on in-memory data such as `user.rights`.
        """
        raise NotImplementedError()
