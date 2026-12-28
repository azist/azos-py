"""
Tests for AppChassis lifecycle and static properties

Copyright (C) 2026 Azist, MIT License
"""

from configparser import ConfigParser
from typing import override

import pytest

from azos.oop import free
from azos.atom import encode
from azos.chassis import AppChassis, AppComponent, expand_var_expressions


def test_10():

    assert AppChassis.get_default_instance() is not None
    assert AppChassis.get_default_instance().is_default

    assert AppChassis.get_current_instance() is not None
    assert AppChassis.get_current_instance().is_default

    assert AppChassis.get_current_instance() is AppChassis.get_default_instance()

def test_20():

    assert AppChassis.get_default_instance() is not None
    assert AppChassis.get_default_instance().is_default

    app = AppChassis("test_app_01", __file__, "test")
    assert AppChassis.get_current_instance() is app
    assert not AppChassis.get_current_instance().is_default
    assert AppChassis.get_default_instance() is not app

    app.dispose()
    assert AppChassis.get_current_instance() is AppChassis.get_default_instance()
    assert AppChassis.get_current_instance().is_default


class MockComponentA(AppComponent):
    pass

class MockComponentB(AppComponent):
    pass

class MockDirectorA(AppComponent):
    def __init__(self, chassis: AppChassis):
        super().__init__(chassis)
        self.component_a = MockComponentA(chassis, director=self)
        self.component_b = MockComponentB(chassis, director=self)

    @override
    def _dispose(self) -> None:
        free(self.component_b)
        free(self.component_a)
        super()._dispose() # Always call your own base dispose!!!


def test_30():
    assert AppChassis.get_default_instance() is not None
    assert AppChassis.get_default_instance().is_default

    app = AppChassis("test_app_01", __file__, "test")
    assert AppChassis.get_current_instance() is app
    assert not AppChassis.get_current_instance().is_default
    assert AppChassis.get_default_instance() is not app

    dir = MockDirectorA(app)
    assert len(app.components) == 3
    free(dir) # Director kills its children, so we don't need to free them separately
    assert len(app.components) == 0

    assert not app.is_disposed
    app.dispose()
    assert app.is_disposed
    assert len(app.components) == 0
    assert AppChassis.get_current_instance() is AppChassis.get_default_instance()
    assert AppChassis.get_current_instance().is_default

def test_31():
    assert AppChassis.get_default_instance() is not None
    assert AppChassis.get_default_instance().is_default

    app = AppChassis("test_app_01", __file__, "test")
    assert AppChassis.get_current_instance() is app
    assert not AppChassis.get_current_instance().is_default
    assert AppChassis.get_default_instance() is not app

    dir = MockDirectorA(app)
    assert len(app.components) == 3

    assert not app.is_disposed
    app.dispose() # we forgot to kill director, but we are killing the app, and it will kill them anyway
                  # as the component will be left dangling in the app component list
    assert app.is_disposed
    assert len(app.components) == 0 # Got killed via app kill

    assert AppChassis.get_current_instance() is not app
    assert AppChassis.get_default_instance().is_default


@pytest.mark.parametrize("config, version, description", [
    ({}, "unknown", "Application `tapp` ver. `unknown`"),                                 # no section
    ({"tapp": {"host": "h1"}}, "unknown", "Application `tapp` ver. `unknown`"),           # section without the attributes
    ({"tapp": {"version": "", "description": ""}}, "unknown", "Application `tapp` ver. `unknown`"),
    ({"tapp": {"version": "$(chassis::environment)-1.2"}}, "test-1.2", "Application `tapp` ver. `test-1.2`"),
    ({"tapp": {"version": "$(chassis::env)-1.2"}}, "test-1.2", "Application `tapp` ver. `test-1.2`"),     # alias
    ({"tapp": {"version": "1.2", "description": "About $(chassis::app)"}}, "1.2", "About tapp"),
])
def test_version_and_description(config, version, description):
    """Configured values get expanded, defaults are used when the config section or its attributes are absent"""
    parser = ConfigParser()
    parser.read_dict(config)
    app = AppChassis("tapp", __file__, "test", config=parser)
    try:
        assert app.version == version
        assert app.description == description
    finally:
        app.dispose()


def test_env_alias():
    """`env` is the same as `environment`"""
    app = AppChassis("tapp", __file__, "TEST", config=ConfigParser())
    try:
        assert app.env == app.environment == "test"
    finally:
        app.dispose()


def test_expand_non_string_chassis_var():
    """Chassis variables which are not strings expand to their text, the property itself keeps its type"""
    parser = ConfigParser()
    parser.read_dict({"tapp": {"origin": "east"}})
    app = AppChassis("tapp", __file__, "test", config=parser)
    try:
        assert app.origin == encode("east")
        assert expand_var_expressions("a-$(chassis::origin)-$(chassis::app)", chassis=app) == f"a-{encode('east')}-tapp"
        assert expand_var_expressions("$(chassis::no_such)", chassis=app) == "no_such"  # unknown name is left as text
    finally:
        app.dispose()
