# Copyright (C) VyOS Inc.
#
# This library is free software; you can redistribute it and/or
# modify it under the terms of the GNU Lesser General Public
# License as published by the Free Software Foundation; either
# version 2.1 of the License, or (at your option) any later version.
#
# This library is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the GNU
# Lesser General Public License for more details.
#
# You should have received a copy of the GNU Lesser General Public
# License along with this library.  If not, see <http://www.gnu.org/licenses/>.
#
# Carry an interface rename (T9630) into a configuration: the interface's own
# node, and every other node which refers to it by name.

import re

# a reference may carry a VLAN suffix, and a firewall match a negation
_REFERENCE = re.compile(r'^(!?)([^.!]+)((?:\.\d+){0,2})$')

# what marks a node as taking an interface name: its completion, the
# ethernet validator, or the interface name pattern
_TAKES_INTERFACE = re.compile(r'list_interfaces|/ethernet-interface|\|eth\|')

TEMPLATES = '/opt/vyatta/share/vyatta-cfg/templates'

# a tag key naming an interface inside a longer value, which no CLI template
# marks: system sysctl parameter net.ipv4.conf.eth3.forwarding. A VLAN
# interface is written eth3/10 there.
_EMBEDDED = {
    ('system', 'sysctl', 'parameter'): re.compile(
        r'^(net\.(?:ipv4|ipv6|mpls)\.(?:conf|neigh)\.)([^.]+)(\..+)$'),
}

_SCRATCH = 'vyos-rename-'
_BASE = ['interfaces', 'ethernet']


def _mapped(value: str, renames: dict) -> str:
    m = _REFERENCE.match(value)
    if not m or m.group(2) not in renames:
        return value
    return f'{m.group(1)}{renames[m.group(2)]}{m.group(3)}'


def _embedded(parent: list, name: str, renames: dict) -> str:
    pattern = _EMBEDDED.get(tuple(parent))
    m = pattern.match(name) if pattern else None
    if not m:
        return name
    ifname = _mapped(m.group(2).replace('/', '.'), renames).replace('.', '/')
    return f'{m.group(1)}{ifname}{m.group(3)}'


def _walk(tree: dict, path: list, keys: list, leaves: list):
    for name, value in tree.items():
        if isinstance(value, dict):
            keys.append((path, name))
            _walk(value, path + [name], keys, leaves)
        else:
            values = value if isinstance(value, list) else [value]
            leaves.append((path + [name], values))


class _Schema:
    """Which nodes take an interface name, from their CLI templates - a
    container, a login user or a route-map may well be called 'eth1' too.
    """

    def __init__(self, config, templates: str):
        from pathlib import Path

        self.config = config
        self.templates = Path(templates)
        self.cache = {}

    def takes_interface(self, path: list) -> bool:
        if path == _BASE:
            return True
        parts = [part if not (i and self.config.is_tag(path[:i]))
                 else 'node.tag' for i, part in enumerate(path)]
        node_def = self.templates.joinpath(*parts, 'node.def')
        if node_def not in self.cache:
            try:
                text = node_def.read_text()
            except OSError:
                text = ''
            self.cache[node_def] = bool(_TAKES_INTERFACE.search(text))
        return self.cache[node_def]


def blocked_renames(config, renames: dict) -> dict:
    """The renames whose new name is still configured for an interface which
    keeps it. Such an interface is not renamed at all - moving only its
    references would hand them to the other one.
    """
    renames = dict(renames)
    blocked = {}
    configured = set(config.list_nodes(_BASE, path_must_exist=False))
    while True:
        staying = configured - set(renames)
        newly = {o: n for o, n in renames.items() if n in staying}
        if not newly:
            return blocked
        blocked.update(newly)
        renames = {o: n for o, n in renames.items() if o not in newly}


def rename_in_config(config, renames: dict, templates: str = None) -> tuple:
    """Apply {old: new} to a ConfigTree, all at once so names may swap.

    Returns (changes, conflicts) as lists of human-readable lines. A rename
    blocked_renames() refuses is not applied anywhere and not reported here.
    A reference whose new name is taken by a node which stays is a conflict,
    and is left under its old name.
    """
    import json

    changes, conflicts = [], []

    blocked = blocked_renames(config, renames)
    renames = {o: n for o, n in renames.items() if o not in blocked}
    if not renames:
        return changes, conflicts

    schema = _Schema(config, templates or TEMPLATES)
    keys, leaves = [], []
    _walk(json.loads(config.to_json()), [], keys, leaves)

    # leaf values first, while every path is still the one the walk saw:
    # bonding member interface eth1, pseudo-ethernet source-interface eth1
    for path, values in leaves:
        mapped = [_mapped(v, renames) for v in values]
        if mapped == values or not schema.takes_interface(path):
            continue
        where = ' '.join(path)
        if len(set(mapped)) != len(mapped):
            conflicts += [f"{where} {old}: '{new}' exists already"
                          for old, new in zip(values, mapped)
                          if old != new and new in values]
            continue
        # replacing the value would drop the node's comment, so the node is
        # never left empty: scratch values stand in while the old ones go
        for value in mapped:
            config.set(path, value=f'{_SCRATCH}{value}', replace=False)
        for value in values:
            config.delete_value(path, value)
        for value in mapped:
            config.set(path, value=value, replace=False)
            config.delete_value(path, f'{_SCRATCH}{value}')
        changes += [f'{where} {old} -> {new}'
                    for old, new in zip(values, mapped) if old != new]

    # tag node names: interfaces ethernet eth1, protocols ospf interface eth1
    moves = {}
    for parent, name in keys:
        target = _mapped(name, renames)
        if not (target != name and parent and config.is_tag(parent)
                and schema.takes_interface(parent)):
            target = _embedded(parent, name, renames)
        if target != name:
            moves.setdefault(tuple(parent), {})[name] = target

    # deepest first, so a parent which moves does not take a path from under
    # a child still to come
    for parent in sorted(moves, key=len, reverse=True):
        names = dict(moves[parent])
        parent = list(parent)
        where = ' '.join(parent)
        siblings = set(config.list_nodes(parent))

        # a node which stays blocks its name - and one left in place for
        # that reason blocks its own name in turn
        while True:
            staying = siblings - set(names)
            blocked = {n for n, t in names.items() if t in staying}
            if not blocked:
                break
            for name in sorted(blocked):
                conflicts.append(
                    f"{where} {name}: '{names.pop(name)}' exists already")

        # through a scratch name, or a swap would collide halfway
        for name in names:
            config.rename(parent + [name], f'{_SCRATCH}{name}')
        for name, target in sorted(names.items()):
            config.rename(parent + [f'{_SCRATCH}{name}'], target)
            changes.append(f'{where} {name} -> {target}')

    return changes, conflicts
