#!/usr/bin/env python3
#
# Copyright VyOS maintainers and contributors <maintainers@vyos.io>
#
# This program is free software; you can redistribute it and/or modify
# it under the terms of the GNU General Public License version 2 or later as
# published by the Free Software Foundation.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <http://www.gnu.org/licenses/>.

import os
import unittest

from base_interfaces_test import BasicInterfaceTest
from base_vyostest_shim import VyOSUnitTestSHIM

from vyos.ifconfig import Section
from vyos.ifconfig.interface import Interface
from vyos.configsession import ConfigSessionError
from vyos.utils.network import get_interface_config
from vyos.utils.network import interface_exists
from vyos.utils.file import read_file

class BondingInterfaceTest(BasicInterfaceTest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._base_path = ['interfaces', 'bonding']
        cls._test_dhcp_vlan_qinq_link_down_up = True
        cls._test_ipv6_link_local_link_down_up = True
        cls._members = []

        # we need to filter out VLAN interfaces identified by a dot (.)
        # in their name - just in case!
        if 'TEST_ETH' in os.environ:
            cls._members = os.environ['TEST_ETH'].split()
        else:
            for tmp in Section.interfaces('ethernet', vlan=False):
                cls._members.append(tmp)

        cls._options = {'bond0' : []}
        for member in cls._members:
            cls._options['bond0'].append(f'member interface {member}')
        cls._interfaces = list(cls._options)

        # call base-classes classmethod
        super(BondingInterfaceTest, cls).setUpClass()

    def test_add_single_ip_address(self):
        super().test_add_single_ip_address()

        for interface in self._interfaces:
            slaves = read_file(f'/sys/class/net/{interface}/bonding/slaves').split()
            self.assertListEqual(slaves, self._members)

    def test_vif_8021q_interfaces(self):
        super().test_vif_8021q_interfaces()

        for interface in self._interfaces:
            slaves = read_file(f'/sys/class/net/{interface}/bonding/slaves').split()
            self.assertListEqual(slaves, self._members)

    def test_bonding_keep_mac(self):
        # T7571: A bond interface should always run from the physical interfaces
        # MAC address and not a synthetic one.
        base_mac = Interface(self._members[0]).get_mac()

        # configure member interfaces
        for interface in self._interfaces:
            for option in self._options.get(interface, []):
                self.cli_set(self._base_path + [interface] + option.split())

        self.cli_commit()

        # Verify bond interface MAC address matches the address of it's first member
        for interface in self._interfaces:
            mac = Interface(interface).get_mac()
            self.assertEqual(mac, base_mac)

    def test_bonding_physical_macs(self):
        macs = {}
        # configure member interfaces
        for interface in self._interfaces:
            for member in self._members:
                macs[member] =  get_interface_config(member)['address']

            for option in self._options.get(interface, []):
                self.cli_set(self._base_path + [interface] + option.split())

        self.cli_commit()

        # mac must match the MAC of the first interface
        for interface in self._interfaces:
            bond_mac = get_interface_config(interface)['address']
            self.assertEqual(bond_mac, macs[self._members[0]])

        # remove all member interfaces from the bond
        for interface in self._interfaces:
            self.cli_delete(self._base_path + [interface, 'member'])

        self.cli_commit()

        # members must re-gain their old MAC address
        for interface in self._interfaces:
            for member in self._members:
                tmp = Interface(member)
                self.assertEqual(tmp.get_mac(), macs[member])
                self.assertEqual(tmp.get_admin_state(), 'up')

    def test_bonding_remove_member(self):
        # T2515: when removing a bond member the previously enslaved/member
        # interface must be in its former admin-up/down state. Here we ensure
        # that it is admin-up as it was admin-up before.

        # configure member interfaces
        for interface in self._interfaces:
            for option in self._options.get(interface, []):
                self.cli_set(self._base_path + [interface] + option.split())

        self.cli_commit()

        # remove single bond member port
        for interface in self._interfaces:
            remove_member = self._members[0]
            self.cli_delete(self._base_path + [interface, 'member', 'interface', remove_member])

        self.cli_commit()

        # removed member port must be admin-up
        for interface in self._interfaces:
            remove_member = self._members[0]
            state = Interface(remove_member).get_admin_state()
            self.assertEqual('up', state)

    def test_bonding_bare_member_node_released(self):
        # T3871: a member whose ethernet node exists but carries nothing at
        # all - a plain "set interfaces ethernet eth1" and no more - is still
        # a configured interface, not an empty one. When it is released from
        # the bond it must be brought back up, not torn down as though the
        # operator had deleted it.
        member = self._members[0]
        self.cli_set(['interfaces', 'ethernet', member])

        for interface in self._interfaces:
            for option in self._options.get(interface, []):
                self.cli_set(self._base_path + [interface] + option.split())
        self.cli_commit()

        for interface in self._interfaces:
            self.cli_delete(
                self._base_path + [interface, 'member', 'interface', member])
        self.cli_commit()

        self.assertEqual(Interface(member).get_admin_state(), 'up')

    def test_bonding_delete_and_readd_member(self):
        # T3871: deleting a member's whole ethernet node while it is enslaved,
        # then re-adding it, must leave the port present and usable - the
        # hardware never went anywhere.
        #
        # A bond also owns its members' address and MTU
        # (BondIf.get_inherit_bond_options()), and it goes on using this one
        # after the node is gone. Putting the Kernel defaults back here left
        # the member out of step with the bond it was still an active slave
        # of: on a jumbo bond every frame the bond was sized for was silently
        # discarded, and with the address reset the replies addressed to the
        # bond were dropped by the port. Both have to wait until the bond has
        # released it - which is asserted at the end.
        if len(self._members) < 2:
            self.skipTest('need a second member - the bond adopts the first '
                          "member's address, so that one cannot show an "
                          'address reset at all')

        bond = self._interfaces[0]
        # deliberately not _members[0]: the bond takes its address from that
        # one, so it could not tell a reset apart from a no-op
        member = self._members[-1]
        own_mac = Interface(member).get_mac()
        # any MTU the bond does not share with the Kernel default will do.
        # Staying below it keeps this runnable on ports which cannot carry
        # jumbo frames, which is every port the smoketests run on.
        bond_mtu = '1400'

        for interface in self._interfaces:
            for option in self._options.get(interface, []):
                self.cli_set(self._base_path + [interface] + option.split())
            self.cli_set(self._base_path + [interface, 'mtu', bond_mtu])
        self.cli_commit()

        bond_mac = Interface(bond).get_mac()
        self.assertNotEqual(own_mac, bond_mac,
                            f'{member} was picked as the address donor - it '
                            'cannot show an address reset')
        self.assertEqual(Interface(member).get_mac(), bond_mac)

        self.cli_delete(['interfaces', 'ethernet', member])
        self.cli_commit()

        self.assertTrue(interface_exists(member),
                        f'{member} disappeared after its configuration was deleted')
        self.assertEqual(read_file(f'/sys/class/net/{member}/mtu'), bond_mtu,
                         f'{member} left out of step with the bond it is still in')
        self.assertEqual(Interface(member).get_mac(), bond_mac,
                         f'{member} no longer carries the address of the bond '
                         'it is still a member of')

        # released: now, and only now, the port goes back to what the Kernel
        # gave it - which is what makes the skip above a deferral and not a
        # permanent exemption
        self.cli_delete(self._base_path + [bond, 'member', 'interface', member])
        self.cli_commit()

        self.assertEqual(Interface(member).get_mac(), own_mac,
                         f'{member} did not get its own address back once the '
                         'bond released it')
        self.assertEqual(read_file(f'/sys/class/net/{member}/mtu'), '1500',
                         f'{member} did not get the default MTU back once the '
                         'bond released it')

        self.cli_set(['interfaces', 'ethernet', member, 'description', 'readded'])
        self.cli_commit()
        self.assertEqual(read_file(f'/sys/class/net/{member}/ifalias'), 'readded')

    def test_bonding_append_member(self):
        # T9269: appending a member to a bond that already has one must not
        # disturb the existing member. leaf_node_changed() used to report the
        # already configured member as removed, because a multi node holding a
        # single value renders as a plain string and only becomes a list once
        # it holds several values - so the bond released it again right after
        # adding the new one. The bond MAC must not move to the new member
        # either, that only happens while the bond has no member at all.
        if len(self._members) < 2:
            self.skipTest('not enough member interfaces available')

        first, second = self._members[0], self._members[1]

        for interface in self._interfaces:
            self.cli_set(self._base_path + [interface, 'member', 'interface', first])
        self.cli_commit()

        bond_macs = {}
        for interface in self._interfaces:
            slaves = read_file(f'/sys/class/net/{interface}/bonding/slaves').split()
            self.assertEqual(slaves, [first])
            bond_macs[interface] = Interface(interface).get_mac()

        for interface in self._interfaces:
            self.cli_set(self._base_path + [interface, 'member', 'interface', second])
        self.cli_commit()

        for interface in self._interfaces:
            slaves = read_file(f'/sys/class/net/{interface}/bonding/slaves').split()
            # the pre-existing member must still be enslaved and up
            self.assertIn(first, slaves)
            self.assertIn(second, slaves)
            self.assertEqual(Interface(first).get_admin_state(), 'up')
            # appending a member must not change the bond's own MAC address
            self.assertEqual(Interface(interface).get_mac(), bond_macs[interface])

    def test_bonding_min_links(self):
        # configure member interfaces
        min_links = len(self._interfaces)
        for interface in self._interfaces:
            for option in self._options.get(interface, []):
                self.cli_set(self._base_path + [interface] + option.split())

            self.cli_set(self._base_path + [interface, 'min-links', str(min_links)])

        self.cli_commit()

        # verify config
        for interface in self._interfaces:
            tmp = get_interface_config(interface)

            self.assertEqual(min_links, tmp['linkinfo']['info_data']['min_links'])
            # check LACP default rate
            self.assertEqual('slow',    tmp['linkinfo']['info_data']['ad_lacp_rate'])

    def test_bonding_lacp_rate(self):
        # configure member interfaces
        lacp_rate = 'fast'
        for interface in self._interfaces:
            for option in self._options.get(interface, []):
                self.cli_set(self._base_path + [interface] + option.split())

            self.cli_set(self._base_path + [interface, 'lacp-rate', lacp_rate])

        self.cli_commit()

        # verify config
        for interface in self._interfaces:
            tmp = get_interface_config(interface)

            # check LACP minimum links (default value)
            self.assertEqual(0,         tmp['linkinfo']['info_data']['min_links'])
            self.assertEqual(lacp_rate, tmp['linkinfo']['info_data']['ad_lacp_rate'])

    def test_bonding_hash_policy(self):
        # Define available bonding hash policies
        hash_policies = ['layer2', 'layer2+3', 'encap2+3', 'encap3+4']
        for hash_policy in hash_policies:
            for interface in self._interfaces:
                for option in self._options.get(interface, []):
                    self.cli_set(self._base_path + [interface] + option.split())

                self.cli_set(self._base_path + [interface, 'hash-policy', hash_policy])

            self.cli_commit()

            # verify config
            for interface in self._interfaces:
                defined_policy = read_file(f'/sys/class/net/{interface}/bonding/xmit_hash_policy').split()
                self.assertEqual(defined_policy[0], hash_policy)

    def test_bonding_mii_monitoring_interval(self):
        for interface in self._interfaces:
            for option in self._options.get(interface, []):
                self.cli_set(self._base_path + [interface] + option.split())

        self.cli_commit()

        # verify default
        for interface in self._interfaces:
            tmp = read_file(f'/sys/class/net/{interface}/bonding/miimon').split()
            self.assertIn('100', tmp)

        mii_mon = '250'
        for interface in self._interfaces:
            self.cli_set(self._base_path + [interface, 'mii-mon-interval', mii_mon])

        self.cli_commit()

        # verify new CLI value
        for interface in self._interfaces:
            tmp = read_file(f'/sys/class/net/{interface}/bonding/miimon').split()
            self.assertIn(mii_mon, tmp)

    def test_bonding_multi_use_member(self):
        # Define available bonding hash policies
        bonds = ['bond10', 'bond20', 'bond30']
        for interface in bonds:
            for member in self._members:
                self.cli_set(self._base_path + [interface, 'member', 'interface', member])

        # check validate() - cannot use the same member interfaces multiple times
        with self.assertRaises(ConfigSessionError):
            self.cli_commit()
        # only keep the first bond interface configuration
        for interface in bonds[1:]:
            self.cli_delete(self._base_path + [interface])

        self.cli_commit()

        bond = bonds[0]
        member_ifaces = read_file(f'/sys/class/net/{bond}/bonding/slaves').split()
        for member in self._members:
            self.assertIn(member, member_ifaces)

    def test_bonding_source_interface(self):
        # Re-use member interface that is already a source-interface
        bond = 'bond99'
        pppoe = 'pppoe98756'
        member = next(iter(self._members))

        self.cli_set(self._base_path + [bond, 'member', 'interface', member])
        self.cli_set(['interfaces', 'pppoe', pppoe, 'source-interface', member])

        # check validate() - cannot add interface to bond, it is the source-interface of ...
        with self.assertRaises(ConfigSessionError):
            self.cli_commit()

        self.cli_delete(['interfaces', 'pppoe', pppoe])
        self.cli_commit()

        # verify config
        slaves = read_file(f'/sys/class/net/{bond}/bonding/slaves').split()
        self.assertIn(member, slaves)

    def test_bonding_source_bridge_interface(self):
        # Re-use member interface that is already a source-interface
        bond = 'bond1097'
        bridge = 'br6327'
        member = next(iter(self._members))

        self.cli_set(self._base_path + [bond, 'member', 'interface', member])
        self.cli_set(['interfaces', 'bridge', bridge, 'member', 'interface', member])

        # check validate() - cannot add interface to bond, it is a member of bridge ...
        with self.assertRaises(ConfigSessionError):
            self.cli_commit()

        self.cli_delete(['interfaces', 'bridge', bridge])
        self.cli_commit()

        # verify config
        slaves = read_file(f'/sys/class/net/{bond}/bonding/slaves').split()
        self.assertIn(member, slaves)

    def test_bonding_uniq_member_description(self):
        ethernet_path = ['interfaces', 'ethernet']
        for interface in self._interfaces:
            for option in self._options.get(interface, []):
                self.cli_set(self._base_path + [interface] + option.split())

            self.cli_commit()

        # Add any changes on bonding members
        # For example add description on separate ethX interfaces
        for interface in self._interfaces:
            for member in self._members:
                self.cli_set(ethernet_path + [member, 'description', member + '_interface'])

            self.cli_commit()

        # verify config
        for interface in self._interfaces:
            slaves = read_file(f'/sys/class/net/{interface}/bonding/slaves').split()
            for member in self._members:
                self.assertIn(member, slaves)

    def test_bonding_system_mac(self):
        # configure member interfaces and system-mac
        default_system_mac = '00:00:00:00:00:00' # default MAC is all zeroes
        system_mac = '00:50:ab:cd:ef:11'

        for interface in self._interfaces:
            for option in self._options.get(interface, []):
                self.cli_set(self._base_path + [interface] + option.split())

            self.cli_set(self._base_path + [interface, 'system-mac', system_mac])

        self.cli_commit()

        # verify config
        for interface in self._interfaces:
            tmp = read_file(f'/sys/class/net/{interface}/bonding/ad_actor_system')
            self.assertIn(tmp, system_mac)

        for interface in self._interfaces:
            self.cli_delete(self._base_path + [interface, 'system-mac'])

        self.cli_commit()

        # verify default value
        for interface in self._interfaces:
            tmp = read_file(f'/sys/class/net/{interface}/bonding/ad_actor_system')
            self.assertIn(tmp, default_system_mac)

    def test_bonding_evpn_multihoming(self):
        id = '5'
        for interface in self._interfaces:
            for option in self._options.get(interface, []):
                self.cli_set(self._base_path + [interface] + option.split())

            self.cli_set(self._base_path + [interface, 'evpn', 'es-id', id])
            self.cli_set(self._base_path + [interface, 'evpn', 'es-df-pref', id])
            self.cli_set(self._base_path + [interface, 'evpn', 'es-sys-mac', f'00:12:34:56:78:0{id}'])
            self.cli_set(self._base_path + [interface, 'evpn', 'uplink'])

            id = int(id) + 1

        self.cli_commit()

        id = '5'
        for interface in self._interfaces:
            frrconfig = self.getFRRconfig(f'interface {interface}', stop_section='^exit')

            self.assertIn(f' evpn mh es-id {id}', frrconfig)
            self.assertIn(f' evpn mh es-df-pref {id}', frrconfig)
            self.assertIn(f' evpn mh es-sys-mac 00:12:34:56:78:0{id}', frrconfig)
            self.assertIn(f' evpn mh uplink', frrconfig)

            id = int(id) + 1

        for interface in self._interfaces:
            self.cli_delete(self._base_path + [interface, 'evpn', 'es-id'])
            self.cli_delete(self._base_path + [interface, 'evpn', 'es-df-pref'])

        self.cli_commit()

        id = '5'
        for interface in self._interfaces:
            frrconfig = self.getFRRconfig(f'interface {interface}', stop_section='^exit')
            self.assertIn(f' evpn mh es-sys-mac 00:12:34:56:78:0{id}', frrconfig)
            self.assertIn(f' evpn mh uplink', frrconfig)

            id = int(id) + 1

    def test_bonding_member_mtu(self):
        # This Smoketest only works on our CI platform where we force the NIC
        # to virtio and an MTU of only 1500 bytes max
        if not self.running_in_smoketest_harness():
            self.skipTest('Not running under VyOS CI/CD QEMU environment!')

        for interface in self._interfaces:
            for option in self._options.get(interface, []):
                self.cli_set(self._base_path + [interface] + option.split())

            self.cli_set(self._base_path + [interface, 'mtu', '10000'])

        # check validate() - MTU of bond higher then virtio max MTU
        with self.assertRaises(ConfigSessionError):
            self.cli_commit()

        for interface in self._interfaces:
            for option in self._options.get(interface, []):
                self.cli_set(self._base_path + [interface] + option.split())

            self.cli_delete(self._base_path + [interface, 'mtu'])

        self.cli_commit()

if __name__ == '__main__':
    unittest.main(verbosity=2, failfast=VyOSUnitTestSHIM.TestCase.debug_on())
