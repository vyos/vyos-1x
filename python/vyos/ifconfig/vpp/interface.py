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

from systemd import journal

from vyos import ConfigError
from vyos.vpp import VPPControl


class VPPInterface:
    # Set by the subclass
    ifname: str

    def __init__(self, vpp_ifname):
        self.vpp_ifname = vpp_ifname
        self.vpp = VPPControl()

    def remove(self, *args) -> None:
        """Remove the interface from VPP"""
        raise NotImplementedError

    def check_removed(self) -> None:
        """Raise if the interface is still in VPP: a refused delete is not reported"""
        if self.vpp.get_sw_if_index(self.vpp_ifname) is not None:
            raise ConfigError(f'{self.ifname}: VPP did not delete the interface')

    def remove_after_failure(self, *args) -> None:
        """Remove what a failed apply left in VPP

        A failure here is logged: the error of the apply is the one to report.

        Args:
            *args: passed to remove(), e.g. the members for xconnect
        """
        try:
            # The subclasses with an index store it only at the end of
            # add_*(); read it again, so that an interface created before the
            # failure is removed too
            if hasattr(self, 'index'):
                self.index = self.vpp.get_sw_if_index(self.vpp_ifname)
                if self.index is None:
                    return
            self.remove(*args)
        except Exception as e:  # pylint: disable=broad-exception-caught
            journal.send(
                f'{self.ifname}: cannot remove after a failed apply: {e}',
                PRIORITY=journal.LOG_ERR,
                SYSLOG_IDENTIFIER='vpp-status',
            )
            return
        journal.send(
            f'{self.ifname}: removed from VPP after a failed apply',
            PRIORITY=journal.LOG_WARNING,
            SYSLOG_IDENTIFIER='vpp-status',
        )

    def set_state(self, state: str):
        """Set interface state to UP or DOWN
        Args:
            state (str): The state of the interface. Options are 'up' and 'down'.
        Example:
            from vyos.interface.vpp import VPPInterface
            a = VPPInterface(vpp_ifname='eth0')
            a.set_state(state='up')
        """
        if state not in ['up', 'down']:
            raise ValueError(f"Invalid state: {state}")
        state_flag = 1 if state == 'up' else 0
        if_index = self.vpp.get_sw_if_index(self.vpp_ifname)
        self.vpp.api.sw_interface_set_flags(sw_if_index=if_index, flags=state_flag)

    def get_state(self):
        """Get interface state
        Example:
            from vyos.interface.vpp import VPPInterface
            a = VPPInterface(vpp_ifname='eth0')
            a.get_state()
        """
        if_index = self.vpp.get_sw_if_index(self.vpp_ifname)
        return self.vpp.api.sw_interface_dump(sw_if_index=if_index)[0]['flags']

    def set_rx_mode(self, rx_mode):
        lcp_pair = self.vpp.lcp_pair_find(vpp_name_hw=self.vpp_ifname)
        if lcp_pair:
            lcp_name = lcp_pair.get('vpp_name_kernel')
            if lcp_name:
                self.vpp.iface_rxmode(lcp_name, rx_mode)

    def set_mtu_vpp(self, config):
        """Set the MTU on this interface and its VLAN sub-interfaces.

        The MTU is set on both the dataplane interface and its LCP tap. The
        tap is created with MTU 0, so it always needs setting. A VLAN
        sub-interface uses its own MTU if set, otherwise it inherits the
        parent MTU.
        """
        parent_mtu = config.get('mtu')
        if not parent_mtu:
            return

        # Fetch all LCP pairs
        lcp_tap_map = {
            pair.get('vpp_name_hw'): pair.get('vpp_name_kernel')
            for pair in self.vpp.lcp_pairs_list()
        }

        # Parent: always set the dataplane interface, plus its tap if present.
        self.vpp.set_iface_mtu(self.vpp_ifname, int(parent_mtu))
        parent_tap = lcp_tap_map.get(self.vpp_ifname)
        if parent_tap:
            self.vpp.set_iface_mtu(parent_tap, int(parent_mtu))

        # VLAN sub-interfaces: set the sub-interface and its tap once linux-cp
        # has created the tap.
        for vlan_id, vlan_config in config.get('vif', {}).items():
            vlan_ifname = f'{self.vpp_ifname}.{vlan_id}'
            lcp_name = lcp_tap_map.get(vlan_ifname)
            if not lcp_name:
                continue
            mtu = int(vlan_config.get('mtu') or parent_mtu)
            self.vpp.set_iface_mtu(vlan_ifname, mtu)
            self.vpp.set_iface_mtu(lcp_name, mtu)

    def update(self, config):
        # Set MTU on the interface, its VLAN sub-interfaces, and their LCP taps
        self.set_mtu_vpp(config)

        # Set rx-mode
        rx_mode = config.get('vpp_settings', {}).get('interface_rx_mode')
        if rx_mode:
            self.set_rx_mode(rx_mode)
