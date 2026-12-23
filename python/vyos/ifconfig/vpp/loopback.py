# VyOS implementation of VPP Loopback interface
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

from vyos.ifconfig import Interface
from vyos.ifconfig.vpp.interface import VPPInterface
from vyos.utils.network import gen_mac
from vyos.utils.network import get_host_identity


class VPPLoopbackInterface(Interface, VPPInterface):
    """Interface Loopback"""

    def __init__(self, ifname, config):
        self.ifname = ifname
        self.instance = int(ifname.removeprefix('vpplo'))
        self.vpp_ifname = f'loop{self.instance}'

        # Initialize Interface (kernel) and VPP part
        super().__init__(ifname)
        VPPInterface.__init__(self, self.vpp_ifname)

        self.index = self.vpp.get_sw_if_index(self.vpp_ifname)
        self.state = 'up' if 'disable' not in config else 'down'
        self.mac = config.get('mac')

    def _create(self):
        pass

    def add(self):
        """Create Loopback interface
        https://github.com/FDio/vpp/blob/stable/2306/src/vnet/interface.api
        Example:
            from vyos.ifconfig.vpp import VPPLoopbackInterface
            a = VPPLoopbackInterface(ifname='vpplo1', config)
            a.add()
        """
        self.vpp.api.create_loopback_instance(
            is_specified=True, user_instance=self.instance
        )
        # VPP's default loopback MAC is based only on the instance
        # number (de:ad:00:00:00:<instance>), so two nodes configuring the
        # same instance always conflict. Otherwise, use a host-unique MAC
        # so bridging a loopback as a BVI across nodes never conflicts.
        if not self.mac:
            self.mac = gen_mac(self.ifname, '', get_host_identity())
        self.vpp.set_iface_mac(self.vpp_ifname, self.mac)
        # Add LCP pair (kernel) interface
        self.kernel_add()
        # Set interface state
        self.set_state(self.state)
        self.set_admin_state(self.state)
        self.index = self.vpp.get_sw_if_index(self.vpp_ifname)

    def delete(self):
        """Delete Loopback interface
        Example:
            from vyos.ifconfig.vpp import VPPLoopbackInterface
            a = VPPLoopbackInterface(ifname='vpplo1', config)
            a.delete()
        """
        return self.vpp.api.delete_loopback(sw_if_index=self.index)

    def kernel_add(self):
        """Add LCP pair
        Example:
            from vyos.ifconfig.vpp import VPPLoopbackInterface
            a = VPPLoopbackInterface(ifname='vpplo1')
            a.kernel_add()
        """
        self.vpp.lcp_pair_add(self.vpp_ifname, self.ifname)

    def kernel_delete(self):
        """Delete LCP pair
        Example:
            from vyos.ifconfig.vpp import VPPLoopbackInterface
            a = VPPLoopbackInterface(ifname='vpplo1')
            a.kernel_delete()
        """
        self.vpp.lcp_pair_del(self.vpp_ifname, self.ifname)

    def remove(self):
        if self.index:
            # Delete lcp pair interface
            if self.vpp.lcp_pair_find(vpp_name_hw=self.vpp_ifname):
                self.kernel_delete()

            # Delete loopback interface
            self.delete()
            self.check_removed()

    def update(self, config):
        # Add loopback interface
        self.add()

        # Apply all settings to the lcp pair (kernel) interface first: creating
        # the kernel VLANs is what makes linux-cp create the matching VPP
        # sub-interfaces and their taps, which the VPP-specific settings below
        # (MTU sync to those taps) then depend on.
        super().update(config)

        # Without a configured MTU the loopback keeps VPP's default; take it
        # from the kernel so it still reaches the LCP taps and VLAN
        # sub-interfaces. An explicit MTU is applied by VPPInterface.
        if 'mtu' not in config:
            config['mtu'] = self.get_mtu()

        VPPInterface.update(self, config)
