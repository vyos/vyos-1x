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

import json

from dataclasses import dataclass

from vyos.utils.process import cmdl
from vyos.vpp.state_check import Checker
from vyos.vpp.state_check import Mismatch
from vyos.vpp.utils import cli_ifaces_list
from vyos.vpp.utils import vpp_iface_name_transform
from vyos.vpp.utils import vpp_ifaces_list

# Mismatch reasons
NOT_IN_VPP = 'not found in VPP'
LCP_PAIR_MISSING = 'LCP pair not found'
VPP_STATE_DIFFERS = 'VPP admin state differs from configuration'
KERNEL_STATE_DIFFERS = 'kernel admin state differs from configuration'
KERNEL_MISSING = 'kernel interface not found'

# 'interfaces vpp' types that are not interfaces in VPP
_NOT_INTERFACES = ('bridge', 'xconnect')

# sw_interface_dump flags: IF_STATUS_API_FLAG_ADMIN_UP, IF_STATUS_API_FLAG_LINK_UP
VPP_ADMIN_UP = 0x1
VPP_LINK_UP = 0x2


@dataclass(frozen=True)
class DesiredInterface:
    """A VPP interface as the configuration wants it

    Examples:
        DesiredInterface(kernel_name='eth1.100', vpp_name='eth1.100', admin_up=True)
        DesiredInterface(kernel_name='vppbond0', vpp_name='BondEthernet0',
                         admin_up=True)
        # vif without 'disable' of its own, on a disabled parent
        DesiredInterface(kernel_name='vpplo1.10', vpp_name='loop1.10', admin_up=False)
    """

    kernel_name: str  # name in the kernel and the CLI, e.g. eth1.100
    vpp_name: str  # name in VPP, e.g. eth1.100 or BondEthernet0
    # Configured admin state: False if 'disable' is set on it or its parent
    admin_up: bool


def _cli_path(config, ifname: str) -> list[str]:
    """Find the CLI path of a VPP interface or VLAN

    Args:
        config (Config): Config instance
        ifname (str): interface name, e.g. 'eth1.100' or 'vppbond0.10'

    Returns:
        list[str]: CLI path, e.g. ['interfaces', 'ethernet', 'eth1', 'vif', '100'],
            or [] if it is not configured
    """
    base, _, vlan = ifname.partition('.')
    # The name alone does not say which 'interfaces vpp' type it belongs to,
    # so look it up in the config
    if base.startswith('vpp'):
        for iface_type in config.list_effective_nodes(['interfaces', 'vpp']):
            if base in config.list_effective_nodes(['interfaces', 'vpp', iface_type]):
                path = ['interfaces', 'vpp', iface_type, base]
                break
        else:
            return []
    else:
        path = ['interfaces', 'ethernet', base]
    if not vlan:
        return path
    # vif and vif-s VLANs have the same name format (eth1.100)
    vif = 'vif-s' if config.exists_effective(path + ['vif-s', vlan]) else 'vif'
    return path + [vif, vlan]


def _configured_up(config, ifname: str) -> bool:
    """Get the admin state the configuration asks for

    False if 'disable' is set on the interface or its parent.

    Args:
        config (Config): Config instance
        ifname (str): interface name, e.g. 'eth1.100'

    Returns:
        bool: True if the interface should be up
    """
    path = _cli_path(config, ifname)
    if config.exists_effective(path + ['disable']):
        return False
    parent, _, vlan = ifname.partition('.')
    if not vlan:
        return True
    # A VLAN is down if its parent is disabled, e.g. eth1.100 if eth1 is:
    # VPP and the kernel keep it down even without its own 'disable'
    return _configured_up(config, parent)


def to_vpp_name(kernel_name: str) -> str:
    """Convert a CLI interface name to its name in VPP

    Args:
        kernel_name (str): name in the kernel and the CLI, e.g. 'vppbond0.10'

    Returns:
        str: name in VPP, e.g. 'BondEthernet0.10'
    """
    base, dot, vlan = kernel_name.partition('.')
    # VPP names a sub-interface '<parent>.<vlan>'
    return vpp_iface_name_transform(base) + dot + vlan


def desired_interfaces(config) -> list[DesiredInterface]:
    """List the VPP interfaces in the configuration with their admin state

    Ethernet interfaces under 'vpp settings interface', 'interfaces vpp' and
    their VLANs; bridge and xconnect are skipped.

    Args:
        config (Config): Config instance

    Returns:
        list[DesiredInterface]: interfaces as the configuration wants them
    """
    result = []
    # 'running': called outside a config session (at boot and from op-mode).
    # Q-in-Q (vif-c) is left out on purpose: VPP does not support it yet
    for ifname in cli_ifaces_list(config, mode='running', include_vifs=True):
        path = _cli_path(config, ifname)
        if path[:2] == ['interfaces', 'vpp'] and path[2] in _NOT_INTERFACES:
            continue
        admin_up = _configured_up(config, ifname)
        result.append(DesiredInterface(ifname, to_vpp_name(ifname), admin_up))
    return result


def _kernel_admin_up() -> dict[str, bool]:
    """Get the admin state of all kernel interfaces

    Returns:
        dict[str, bool]: interface name -> admin up, e.g. {'eth1': True}
    """
    links = json.loads(cmdl(['ip', '-json', 'link', 'show']))
    return {link['ifname']: 'UP' in link['flags'] for link in links}


def _state(up: bool) -> str:
    return 'up' if up else 'down'


class InterfaceChecker(Checker):
    """Check that every VPP interface exists, is paired with the kernel
    and has the configured admin state
    """

    name = 'interfaces'

    def check(self, config, vpp) -> list[Mismatch]:
        # VPP name -> admin up, e.g. {'eth1': True, 'eth1.200': False}
        vpp_admin_up = {
            i['interface_name']: bool(i['flags'] & VPP_ADMIN_UP)
            for i in vpp_ifaces_list(vpp.api)
        }
        # Both ends of each LCP pair, e.g. ('vpplo1', 'loop1'): pairs are
        # created with the CLI name as the kernel name
        lcp_pairs = {
            (p['kernel_name'], p.get('vpp_name_hw')) for p in vpp.lcp_pairs_list()
        }
        kernel_admin_up = _kernel_admin_up()

        result = []
        # Report only the first problem of each interface: every check
        # depends on the one before (no admin state without the interface,
        # no kernel side without the LCP pair)
        for iface in desired_interfaces(config):
            expected = _state(iface.admin_up)

            if iface.vpp_name not in vpp_admin_up:
                result.append(
                    Mismatch(
                        'interface', iface.kernel_name, 'present', 'missing', NOT_IN_VPP
                    )
                )
                continue

            if (iface.kernel_name, iface.vpp_name) not in lcp_pairs:
                result.append(
                    Mismatch(
                        'interface',
                        iface.kernel_name,
                        'lcp pair',
                        'missing',
                        LCP_PAIR_MISSING,
                    )
                )
                continue

            if vpp_admin_up[iface.vpp_name] != iface.admin_up:
                result.append(
                    Mismatch(
                        'interface',
                        iface.kernel_name,
                        expected,
                        _state(vpp_admin_up[iface.vpp_name]),
                        VPP_STATE_DIFFERS,
                    )
                )
                continue

            kernel_up = kernel_admin_up.get(iface.kernel_name)
            # The pair can remain after its kernel interface is gone, e.g.
            # deleted or renamed by hand
            if kernel_up is None:
                result.append(
                    Mismatch(
                        'interface',
                        iface.kernel_name,
                        'present',
                        'missing',
                        KERNEL_MISSING,
                    )
                )
                continue

            if kernel_up != iface.admin_up:
                result.append(
                    Mismatch(
                        'interface',
                        iface.kernel_name,
                        expected,
                        _state(kernel_up),
                        KERNEL_STATE_DIFFERS,
                    )
                )

        return result
