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

from vyos.vpp.state_check import Checker
from vyos.vpp.state_check import Mismatch

NIC_SETUP_FAILED = 'NIC setup failed in VPP'

# Set by the DPDK plugin when queue setup or device start fails. The device
# stays down until VPP restarts, even with admin-up and a later good setup
_PMD_INIT_FAIL = 'pmd-init-fail'


def parse_dpdk_setup(hw_info: str) -> tuple[bool, list[str]]:
    """Find a failed DPDK setup in 'show hardware-interfaces' output

    Args:
        hw_info (str): output for one interface, e.g. with
            '    flags: admin-up pmd-init-fail subif int-supported' and
            '  Errors:' followed by
            '    rte_eth_rx_queue_setup[port:0, errno:-22]: Unknown error -22'

    Returns:
        tuple[bool, list[str]]: whether the setup failed, and the lines of
            the 'Errors:' block (empty if there is none)
    """
    flags = re.search(r'^\s+flags:(.*)$', hw_info, re.MULTILINE)
    failed = bool(flags) and _PMD_INIT_FAIL in flags.group(1).split()

    errors = []
    block = re.search(r'^(\s*)Errors:\n((?:\1\s+\S.*\n?)*)', hw_info, re.MULTILINE)
    if block:
        errors = [line.strip() for line in block.group(2).splitlines()]
    return failed, errors


class DpdkChecker(Checker):
    """Check that the DPDK setup of every VPP NIC succeeded

    Only DPDK devices have this state; other interfaces never fail here.
    """

    name = 'dpdk'

    def check(self, config, vpp) -> list[Mismatch]:
        ifaces = config.list_effective_nodes(['vpp', 'settings', 'interface'])
        return self.compare(ifaces, vpp)

    def compare(self, ifaces: list[str], vpp) -> list[Mismatch]:
        """Look for a failed DPDK setup of the given NICs

        Args:
            ifaces (list[str]): VPP names of the NICs, e.g. ['eth1']
            vpp (VPPControl): connected VPP API

        Returns:
            list[Mismatch]: one per failed NIC, e.g. 'eth1: NIC setup failed
                in VPP: rte_eth_rx_queue_setup[port:0, errno:-22]: Unknown
                error -22 (expected: started, actual: pmd-init-fail)'
        """
        result = []
        for iface in ifaces:
            # The CLI fails for a NIC that is not in VPP; the interface check
            # reports that one
            if vpp.get_sw_if_index(iface) is None:
                continue
            hw_info = vpp.cli_cmd(f'show hardware-interfaces {iface}').reply or ''
            failed, errors = parse_dpdk_setup(hw_info)
            if not failed:
                continue
            reason = NIC_SETUP_FAILED
            if errors:
                reason += ': ' + '; '.join(errors)
            result.append(
                Mismatch('interface', iface, 'started', _PMD_INIT_FAIL, reason)
            )
        return result
