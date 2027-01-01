"""
Tests for GDID authority resolution from the cluster node discriminator and config

Copyright (C) 2026 Azist, MIT License
"""

from configparser import ConfigParser

import pytest

from azos.chassis import AppChassis, ConfigError
from azos.gdid8 import GDID8, GDIDGenerator
from azos.gdid_authority import ENV_GDID_AUTHORITY_NODE_VAR, parse_authority_node, resolve_authority

CLUSTER = {"authority_region_offset": "64", "authority_app_offset": "16", "authority_block_size": "8"}


@pytest.fixture
def resolve(monkeypatch):
    """Returns a function which resolves authority for app `melin` having the specified node and `[gdid]` config"""
    def do(node: str | None, gdid: dict[str, str], func=resolve_authority):
        if node is None:
            monkeypatch.delenv(ENV_GDID_AUTHORITY_NODE_VAR, raising=False)
        else:
            monkeypatch.setenv(ENV_GDID_AUTHORITY_NODE_VAR, node)
        config = ConfigParser()
        config.read_dict({"gdid": gdid})
        app = AppChassis("melin", __file__, config=config)
        try:
            return func(app)
        finally:
            app.dispose()
    return do


@pytest.mark.parametrize("node, app, expected", [
    ("workers-melin-5", "melin", 5),
    ("a-b-c-melin-12", "melin", 12),
    ("melin-0", "melin", 0),
    ("workers-melin-5", "MeLin", 5),
    ("workers-my-app-3", "my-app", 3),
])
def test_parse_node(node, app, expected):
    """Node number is extracted for the matching app"""
    assert parse_authority_node(node, app) == expected


@pytest.mark.parametrize("node", [
    "workers-other-5", "workers-xmelin-5", "workers-melin", "workers-melin-", "workers-melin-x", "workers-melin-5-1",
    "melin-7d9f8b6c5-x2k4p", "-melin-5", "5", "workers-melin-\u0665"])
def test_parse_node_bad(node):
    """Malformed names, other apps and Deployment pod names are rejected"""
    with pytest.raises(ConfigError, match=ENV_GDID_AUTHORITY_NODE_VAR):
        parse_authority_node(node, "melin")


@pytest.mark.parametrize("n", [0, 5, 7])
def test_cluster(resolve, n):
    """Authority is a sum of region offset, app offset and node number"""
    assert resolve(f"workers-melin-{n}", CLUSTER) == 80 + n


def test_cluster_var_expansion(resolve, monkeypatch):
    """Offsets may come from environment variables"""
    monkeypatch.setenv("TEST_REGION_OFFSET", "128")
    assert resolve("workers-melin-1", CLUSTER | {"authority_region_offset": "$(TEST_REGION_OFFSET)"}) == 145


@pytest.mark.parametrize("n", [8, 9, 1000])
def test_node_past_block(resolve, n):
    """Node number may never go past the block size"""
    with pytest.raises(ConfigError, match="authority_block_size"):
        resolve(f"workers-melin-{n}", CLUSTER)


def test_authority_limit(resolve):
    """The sum may reach 255 but not exceed it"""
    cfg = {"authority_region_offset": "192", "authority_app_offset": "60", "authority_block_size": "8"}
    assert resolve("workers-melin-3", cfg) == 255
    with pytest.raises(ConfigError, match="exceeds 255"):
        resolve("workers-melin-4", cfg)


@pytest.mark.parametrize("node", [None, "", "  "])
def test_node_not_set(resolve, node):
    """Missing node discriminator is an error, there is no default"""
    with pytest.raises(ConfigError, match="is not set"):
        resolve(node, CLUSTER)


@pytest.mark.parametrize("attr", list(CLUSTER))
@pytest.mark.parametrize("value", [None, "", "-1", "256", "abc", "1.5"])
def test_bad_config(resolve, attr, value):
    """Each of the attributes is required and must be a valid integer"""
    cfg = {k: v for k, v in CLUSTER.items() if k != attr} | ({} if value is None else {attr: value})
    with pytest.raises(ConfigError, match=attr):
        resolve("workers-melin-0", cfg)


def test_zero_block_size(resolve):
    """Empty block can not hold any nodes"""
    with pytest.raises(ConfigError, match="authority_block_size"):
        resolve("workers-melin-0", CLUSTER | {"authority_block_size": "0"})


def test_fixed(resolve):
    """Fixed authority is used when not in cluster"""
    assert resolve(None, {"authority": "250"}) == 250
    with pytest.raises(ConfigError, match="authority"):
        resolve(None, {"authority": "256"})


def test_fixed_conflicts(resolve):
    """Fixed authority can not be mixed with the cluster settings"""
    with pytest.raises(ConfigError, match=ENV_GDID_AUTHORITY_NODE_VAR):
        resolve("workers-melin-0", {"authority": "250"})
    with pytest.raises(ConfigError, match="authority_app_offset"):
        resolve(None, {"authority": "250", "authority_app_offset": "1"})


def test_generator(resolve):
    """Generator embeds the resolved authority into ids, and does not start without one"""
    gdid = resolve("workers-melin-5", CLUSTER, lambda app: GDIDGenerator(app).generate("test"))
    assert GDID8.decode(gdid)[0] == 85
    with pytest.raises(ConfigError, match="is not set"):
        resolve(None, {}, GDIDGenerator)
