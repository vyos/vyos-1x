#
# Copyright (C) VyOS Inc.
#
# This program is free software; you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation; either version 2 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License along
# with this program; if not, write to the Free Software Foundation, Inc.,
# 51 Franklin Street, Fifth Floor, Boston, MA 02110-1301 USA.

"""Find the VPP configuration that a commit did not apply

A failed part of a commit is left out of the running configuration, so
comparing the configuration a commit was given with the running one shows
what was not applied, e.g. 'vpp sflow' or 'interfaces vpp loopback vpplo1'.
"""

from vyos.vpp.state_check import Mismatch

NOT_APPLIED_REASON = 'configuration not applied'


def vpp_roots(tree) -> list[list[str]]:
    """List the parts of a configuration that belong to VPP

    Args:
        tree (ConfigTree): configuration

    Returns:
        list[list[str]]: paths, e.g. [['vpp', 'settings'],
            ['vpp', 'nat', 'nat44'], ['interfaces', 'vpp', 'loopback', 'vpplo1'],
            ['interfaces', 'ethernet', 'eth1', 'vif']]
    """
    # Each NAT and each VPP interface is applied on its own: with all of
    # them missing, 'vpp nat' or 'interfaces vpp' alone would hide the rest
    # once one is added back
    roots = []
    if tree.exists(['vpp']):
        roots += [['vpp', node] for node in tree.list_nodes(['vpp']) if node != 'nat']
    if tree.exists(['vpp', 'nat']):
        roots += [['vpp', 'nat', nat] for nat in tree.list_nodes(['vpp', 'nat'])]
    if tree.exists(['interfaces', 'vpp']):
        for iface_type in tree.list_nodes(['interfaces', 'vpp']):
            for name in tree.list_nodes(['interfaces', 'vpp', iface_type]):
                roots.append(['interfaces', 'vpp', iface_type, name])
    # VLANs on Ethernet interfaces given to VPP are VPP sub-interfaces. The
    # Ethernet interface itself is ordinary configuration, covered by the
    # warning about a config error on boot. No vif-c: VPP does not support it
    if tree.exists(['vpp', 'settings', 'interface']):
        for iface in tree.list_nodes(['vpp', 'settings', 'interface']):
            roots += [
                ['interfaces', 'ethernet', iface, 'vif'],
                ['interfaces', 'ethernet', iface, 'vif-s'],
            ]
    return [root for root in roots if tree.exists(root)]


def find_not_applied(wanted, running) -> list[list[str]]:
    """Find the VPP configuration that is wanted but not running

    Only the topmost missing node of each part is listed: with 'interfaces
    vpp loopback vpplo1' missing, its 'vif 10' is not listed again. Values
    of leaf nodes are not compared.

    Args:
        wanted (ConfigTree): configuration given to the commit, e.g. the
            one loaded at boot
        running (ConfigTree): running configuration

    Returns:
        list[list[str]]: paths, e.g. [['vpp', 'sflow'],
            ['interfaces', 'vpp', 'loopback', 'vpplo1', 'vif', '10']]
    """
    result = []

    def walk(path):
        if not running.exists(path):
            # 'vif 10' and 'vif 20' rather than just 'vif'
            if wanted.is_tag(path):
                result.extend(path + [v] for v in wanted.list_nodes(path))
            else:
                result.append(path)
            return
        if wanted.is_leaf(path):
            return
        for child in wanted.list_nodes(path):
            walk(path + [child])

    for root in vpp_roots(wanted):
        walk(root)
    return result


def not_applied_mismatch(path: list[str]) -> Mismatch:
    """Describe a part of the configuration that was not applied

    Args:
        path (list[str]): e.g. ['vpp', 'sflow']

    Returns:
        Mismatch: e.g. 'vpp sflow: configuration not applied (expected:
            present, actual: missing)'
    """
    return Mismatch(
        'configuration', ' '.join(path), 'present', 'missing', NOT_APPLIED_REASON
    )
