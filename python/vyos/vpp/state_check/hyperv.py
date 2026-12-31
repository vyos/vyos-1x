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

import re

from pathlib import Path

from vyos.utils.file import read_json
from vyos.vpp.configdb import STORAGE_LOCATION
from vyos.vpp.control_host import get_hv_vf
from vyos.vpp.state_check import Checker
from vyos.vpp.state_check import Mismatch

VF_USED_BY_KERNEL = (
    'accelerated networking VF is up in the kernel, traffic can bypass VPP'
)

_IFF_UP = 0x1


def vpp_uses_vf(iface: str, vpp) -> bool:
    """Check if VPP itself receives traffic on the VF of a NIC"""
    # The CLI fails for a NIC that is not in VPP
    if vpp.get_sw_if_index(iface) is None:
        return False
    # Only a NIC with an attached VF has counters like 'vf_rx_good_packets  500'
    hw_info = vpp.cli_cmd(f'show hardware-interfaces {iface} detail').reply or ''
    return bool(re.search(r'^\s+vf_\S+\s+\d+\s*$', hw_info, re.MULTILINE))


class HypervVfChecker(Checker):
    """Check that the kernel does not receive the traffic of a Hyper-V NIC
    that VPP uses
    """

    name = 'hyperv-vf'

    def check(self, config, vpp) -> list[Mismatch]:
        storage = read_json(f'{STORAGE_LOCATION}/vpp_conf.json', {})
        nics = storage.get('eth_ifaces', {})
        result = []
        for iface in config.list_effective_nodes(['vpp', 'settings', 'interface']):
            nic = nics.get(iface, {})
            if nic.get('original_driver') != 'hv_netvsc':
                continue
            vf = get_hv_vf(nic['mac'])
            if not vf:
                continue
            try:
                flags = Path(f'/sys/class/net/{vf["ifname"]}/flags').read_text()
            except FileNotFoundError:
                # The VF has just disappeared
                continue
            # VPP takes a VF that was removed and came back, and sets it up
            # itself: that is not a problem
            if int(flags, 16) & _IFF_UP and not vpp_uses_vf(iface, vpp):
                result.append(
                    Mismatch('interface', iface, 'down', 'up', VF_USED_BY_KERNEL)
                )
        return result
