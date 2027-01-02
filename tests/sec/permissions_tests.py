"""
Tests for imperative and decorator use of permissions, including FastAPI endpoints

Copyright (C) 2018 - 2027 Azist, MIT License
"""

import asyncio
from enum import IntEnum

from fastapi import APIRouter, Depends
from fastapi.testclient import TestClient
from pydantic import BaseModel
import pytest

from azos.ambient import Ambient
from azos.chassis import AppChassis
from azos.fastapiutils import fastapi_builder
from azos.sec.credentials import NopCredentials
from azos.sec.permissions import AuthorizationError, Permission
from azos.sec.rights import Rights
from azos.sec.secman import SecurityManager
from azos.sec.user import Session, User, UserDescriptor, UserStatus


class Access(IntEnum):
    READ = 1
    WRITE = 2


class DocPermission(Permission):
    @property
    def description(self) -> str: return "Access to documents"

    @property
    def path(self) -> str: return "/app"


class AuditPermission(DocPermission):
    pass


class FakeSecMan(SecurityManager):
    """Grants access levels by permission name"""
    def __init__(self, chassis, **grants):
        super().__init__(chassis)
        self.grants = grants
        self.calls = []

    def authorize(self, user, permission):
        self.calls.append(permission.name)
        return self.grants.get(permission.name)


@pytest.fixture
def chassis():
    result = AppChassis("sectest", __file__)
    yield result
    result.dispose()


def _secman(chassis, **grants) -> FakeSecMan:
    result = FakeSecMan(chassis, **grants)
    chassis.deps.register(SecurityManager, result)
    return result


def _session(status: UserStatus) -> Session:
    return Session(user=User(NopCredentials(), None, status, "u", "u", [], Rights({}), 0,
                             UserDescriptor({}, AppChassis.get_current_instance())))


def test_abstract():
    with pytest.raises(TypeError):
        Permission(1) # type: ignore
    assert DocPermission(1).name == "Doc"
    assert DocPermission(1).full_path == "/app/Doc"


def test_imperative(chassis):
    secman = _secman(chassis, Doc=Access.READ)
    assert DocPermission(Access.READ).check()
    assert not DocPermission(Access.WRITE).check()
    assert not AuditPermission(Access.READ).check()  # nothing granted
    assert DocPermission(Access.READ).check(secman, Session.nop())

    DocPermission(Access.READ).demand()
    with pytest.raises(AuthorizationError) as exc_info:
        DocPermission(Access.WRITE).demand()
    assert exc_info.value.status_code == 403
    assert exc_info.value.frm == "/app/Doc"


def test_missing_secman_fails_closed(chassis):
    with pytest.raises(ValueError):
        DocPermission(Access.READ).check()


def test_decorated_method(chassis):
    secman = _secman(chassis, Doc=Access.READ)
    ran = []

    class Service:
        @DocPermission(Access.READ)
        async def read(self, x, *, y):
            """Reads"""
            return x + y

        @DocPermission(Access.WRITE)
        async def write(self):
            ran.append(1)

    assert Service.read.__name__ == "read" and Service.read.__doc__ == "Reads"
    assert asyncio.run(Service().read(1, y=2)) == 3
    with pytest.raises(AuthorizationError):
        asyncio.run(Service().write())
    assert not ran

    secman.grants["Doc"] = Access.WRITE  # resolved per call, not at decoration
    asyncio.run(Service().write())
    assert ran


def test_decorator_uses_ambient_session(chassis):
    _secman(chassis)

    @DocPermission(Access.WRITE)
    async def act(): return "ok"

    async def as_system():
        Ambient.set_session(_session(UserStatus.SYSTEM))
        return await act()

    assert asyncio.run(as_system()) == "ok"
    with pytest.raises(AuthorizationError):
        asyncio.run(act())


def test_stacked(chassis):
    secman = _secman(chassis, Doc=Access.WRITE)

    @DocPermission(Access.READ)
    @AuditPermission(Access.READ)
    async def act(): return "ok"

    with pytest.raises(AuthorizationError) as exc_info:
        asyncio.run(act())
    assert exc_info.value.permission.name == "Audit"
    assert secman.calls == ["Doc", "Audit"]

    secman.grants["Audit"] = Access.READ
    assert asyncio.run(act()) == "ok"


def test_sync_function(chassis):
    _secman(chassis, Doc=Access.READ)
    ran = []

    @DocPermission(Access.READ)
    def read(x, *, y): return x + y

    @DocPermission(Access.WRITE)
    def write(): ran.append(1)

    assert read(1, y=2) == 3
    with pytest.raises(AuthorizationError):
        write()
    assert not ran

    async def main(): return read(3, y=4)  # sync function called on the event loop thread
    assert asyncio.run(main()) == 7


def test_generators_are_checked_on_call(chassis):
    _secman(chassis)

    @DocPermission(Access.READ)
    def gen(): yield 1

    @DocPermission(Access.READ)
    async def agen(): yield 1

    with pytest.raises(AuthorizationError): gen()
    with pytest.raises(AuthorizationError): agen()


def test_rejects_non_functions():
    with pytest.raises(TypeError):
        @DocPermission(Access.READ)
        class Some: pass

    with pytest.raises(TypeError):
        DocPermission(Access.READ)(123) # type: ignore


class Body(BaseModel):
    text: str


def test_fastapi(chassis):
    _secman(chassis, Doc=Access.READ)
    router = APIRouter()

    @router.post("/read/{id}")
    @DocPermission(Access.READ)
    async def read(id: int, body: Body, q: str = "z"):
        return {"id": id, "text": body.text, "q": q}

    @router.post("/write")
    @DocPermission(Access.WRITE)
    async def write():
        return "ok"

    @router.get("/sync-read/{id}")
    @DocPermission(Access.READ)
    def sync_read(id: int):
        return {"id": id, "user": Ambient.get_user().name}

    @router.get("/sync-write")
    @DocPermission(Access.WRITE)
    def sync_write():
        return "ok"

    _, app = fastapi_builder(chassis, [router])
    with TestClient(app) as client:
        # wrapped signature still drives path, query and body binding
        got = client.post("/read/5?q=a", json={"text": "b"})
        assert got.status_code == 200
        assert got.json() == {"id": 5, "text": "b", "q": "a"}

        got = client.post("/write")
        assert got.status_code == 403
        assert got.json() == {"detail": "Not authorized: Doc"}

        # plain `def` endpoints run in a worker thread
        assert client.get("/sync-read/7").json()["id"] == 7
        assert client.get("/sync-write").status_code == 403


def test_fastapi_sync_endpoint_sees_ambient_session(chassis):
    _secman(chassis)  # grants nothing, so only the SYSTEM user passes
    router = APIRouter()

    async def authenticate():
        Ambient.set_session(_session(UserStatus.SYSTEM))

    @router.get("/open", dependencies=[Depends(authenticate)])
    @DocPermission(Access.WRITE)
    def act(): return "ok"

    @router.get("/closed")
    @DocPermission(Access.WRITE)
    def act2(): return "ok"

    _, app = fastapi_builder(chassis, [router])
    with TestClient(app) as client:
        assert client.get("/open").status_code == 200
        assert client.get("/closed").status_code == 403
