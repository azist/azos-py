"""
Resolves cluster-unique GDID authority id (0..255) for the current process.

In a K8s cluster the authority is derived from the StatefulSet pod ordinal `N`, which is taken from the
`SKY_GDID_AUTHORITY_NODE` environment variable having the form `*-<app-id>-<N>`, e.g. `workers-melin-5`:

    authority = authority_region_offset + authority_app_offset + N,   where N < authority_block_size

Set the variable from the pod name using K8s Downward API:

    env:
      - name: SKY_GDID_AUTHORITY_NODE
        valueFrom:
          fieldRef:
            fieldPath: metadata.name

Config example:

    [gdid]
    authority_region_offset=64
    authority_app_offset=16
    authority_block_size=8

The example above reserves authorities 80..87 for the app in the region. Blocks of different apps and regions
must not overlap. A process can not detect an overlap as it only sees its own config.

Non-clustered processes (local development, tests, tools) may set a fixed `[gdid] authority=250` instead.
The two ways are mutually exclusive.

Copyright (C) 2026 Azist, MIT License
"""

import os
import re

from azos.chassis import AppChassis, ConfigError, expand_var_expressions


ENV_GDID_AUTHORITY_NODE_VAR = "SKY_GDID_AUTHORITY_NODE"
"""Name of the environment variable which holds cluster node discriminator in the form `*-<app-id>-<N>`"""

CONFIG_GDID_SECTION = "gdid"
CONFIG_AUTHORITY_ATTR = "authority"
CONFIG_AUTHORITY_REGION_OFFSET_ATTR = "authority_region_offset"
CONFIG_AUTHORITY_APP_OFFSET_ATTR = "authority_app_offset"
CONFIG_AUTHORITY_BLOCK_SIZE_ATTR = "authority_block_size"

MAX_AUTHORITY = 255
"""Maximum authority id: GDID8 allots 8 bits for it"""


def parse_authority_node(node: str, app_id: str) -> int:
    """
    Extracts node number `N` from a discriminator of the form `*-<app_id>-<N>` or `<app_id>-<N>`.
    The app id is matched case-insensitively because K8s names are always lowercase.

    Raises:
        ConfigError: if the discriminator is malformed or belongs to a different app
    """
    match = re.fullmatch(rf"(?:.+-)?{re.escape(app_id)}-([0-9]+)", node, re.IGNORECASE)
    if match is None:
        raise ConfigError(f"Environment variable `{ENV_GDID_AUTHORITY_NODE_VAR}` must have the form "
                          f"`*-{app_id}-<N>`, got: `{node}`")
    return int(match.group(1))


def resolve_authority(chassis: AppChassis) -> int:
    """
    Returns GDID authority id for the chassis, see the module description for details.

    Raises:
        ConfigError: if the authority can not be determined unambiguously. There is no default on purpose, as
        processes sharing an authority generate duplicate ids
    """
    config = chassis.config
    node = os.environ.get(ENV_GDID_AUTHORITY_NODE_VAR, "").strip()

    if config.has_option(CONFIG_GDID_SECTION, CONFIG_AUTHORITY_ATTR):
        conflicts = [attr for attr in (CONFIG_AUTHORITY_REGION_OFFSET_ATTR,
                                       CONFIG_AUTHORITY_APP_OFFSET_ATTR,
                                       CONFIG_AUTHORITY_BLOCK_SIZE_ATTR) if config.has_option(CONFIG_GDID_SECTION, attr)]
        if node:
            conflicts.append(ENV_GDID_AUTHORITY_NODE_VAR)
        if conflicts:
            raise ConfigError(f"Fixed `[{CONFIG_GDID_SECTION}:{CONFIG_AUTHORITY_ATTR}]` can not be used together with: "
                              f"{', '.join(conflicts)}")
        return _get_int(chassis, CONFIG_AUTHORITY_ATTR, 0)

    if not node:
        raise ConfigError(f"GDID authority is unknown: environment variable `{ENV_GDID_AUTHORITY_NODE_VAR}` is not set")

    n = parse_authority_node(node, chassis.app)
    region_offset = _get_int(chassis, CONFIG_AUTHORITY_REGION_OFFSET_ATTR, 0)
    app_offset = _get_int(chassis, CONFIG_AUTHORITY_APP_OFFSET_ATTR, 0)
    block_size = _get_int(chassis, CONFIG_AUTHORITY_BLOCK_SIZE_ATTR, 1)

    if n >= block_size:
        raise ConfigError(f"GDID node number {n} of `{node}` is outside of the app block: "
                          f"must be less than `{CONFIG_AUTHORITY_BLOCK_SIZE_ATTR}` = {block_size}")

    result = region_offset + app_offset + n
    if result > MAX_AUTHORITY:
        raise ConfigError(f"GDID authority {result} = {region_offset} (region) + {app_offset} (app) + {n} (node) "
                          f"exceeds {MAX_AUTHORITY}")
    return result


def _get_int(chassis: AppChassis, attr: str, min_value: int) -> int:
    """Reads required `[gdid]` integer of `min_value..255`, expanding variables"""
    val = expand_var_expressions(chassis.config.get(CONFIG_GDID_SECTION, attr, fallback=None), chassis=chassis)
    try:
        result = int(val) if val is not None else -1
    except ValueError:
        result = -1

    if not (min_value <= result <= MAX_AUTHORITY):
        raise ConfigError(f"Config `[{CONFIG_GDID_SECTION}:{attr}]` must be an integer between "
                          f"{min_value} and {MAX_AUTHORITY}, got: {val}")
    return result
