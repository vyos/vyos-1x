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

import re
import unittest

from base_vyostest_shim import VyOSUnitTestSHIM

from vyos.configsession import ConfigSessionError
from vyos.utils.process import cmdl

base_path = ['nat66']
src_path = base_path + ['source']
dst_path = base_path + ['destination']

class TestNAT66(VyOSUnitTestSHIM.TestCase):
    @classmethod
    def setUpClass(cls):
        super(TestNAT66, cls).setUpClass()

        # ensure we can also run this test on a live system - so lets clean
        # out the current configuration :)
        cls.cli_delete(cls, base_path)

    def tearDown(self):
        self.cli_delete(base_path)
        self.cli_commit()
        # always forward to base class
        super().tearDown()

    def assert_commit_fails(self, message):
        # commit output wraps long lines, match the words across any whitespace
        pattern = r'\s+'.join(re.escape(word) for word in message.split())
        with self.assertRaisesRegex(ConfigSessionError, pattern):
            self.cli_commit()

    def test_firewall_group_dependence(self):
        address_group = 'smoketest_addr_dependence'
        address_group_member_1 = 'fc00::1'
        address_group_member_2 = 'fc00::2'
        translation_prefix = 'fc01::/64'

        # add an address group and set a nat66 rule with it
        self.cli_set(['firewall', 'group', 'ipv6-address-group', address_group, 'address', address_group_member_1])
        self.cli_set(dst_path + ['rule', '1', 'destination', 'group', 'address-group', address_group])
        self.cli_set(src_path + ['rule', '1', 'translation', 'address', translation_prefix])
        # commit changes to build configuration file
        self.cli_commit()

        # replace the member of the address group
        self.cli_delete(['firewall', 'group', 'ipv6-address-group', address_group, 'address', address_group_member_1])
        self.cli_set(['firewall', 'group', 'ipv6-address-group', address_group, 'address', address_group_member_2])
        self.cli_commit()

        # verify that the new member is in the address group
        nftables_search = [
            [f'set A6_{address_group}'],
            [f'elements = {{ {address_group_member_2} }}']
        ]

        self.verify_nftables(nftables_search, 'ip6 vyos_nat')

    def test_source_nat66(self):
        source_prefix = 'fc00::/64'
        translation_prefix = 'fc01::/64'
        self.cli_set(src_path + ['rule', '1', 'outbound-interface', 'name', 'eth1'])
        self.cli_set(src_path + ['rule', '1', 'source', 'prefix', source_prefix])
        self.cli_set(src_path + ['rule', '1', 'translation', 'address', translation_prefix])

        self.cli_set(src_path + ['rule', '2', 'outbound-interface', 'name', 'eth1'])
        self.cli_set(src_path + ['rule', '2', 'source', 'prefix', source_prefix])
        self.cli_set(src_path + ['rule', '2', 'translation', 'address', 'masquerade'])

        self.cli_set(src_path + ['rule', '3', 'outbound-interface', 'name', 'eth1'])
        self.cli_set(src_path + ['rule', '3', 'source', 'prefix', source_prefix])
        self.cli_set(src_path + ['rule', '3', 'exclude'])

        self.cli_commit()

        nftables_search = [
            ['oifname "eth1"', f'ip6 saddr {source_prefix}', f'snat prefix to {translation_prefix}'],
            ['oifname "eth1"', f'ip6 saddr {source_prefix}', 'masquerade'],
            ['oifname "eth1"', f'ip6 saddr {source_prefix}', 'return']
        ]

        self.verify_nftables(nftables_search, 'ip6 vyos_nat')

    def test_source_nat66_address(self):
        source_prefix = 'fc00::/64'
        translation_address = 'fc00::1'
        self.cli_set(src_path + ['rule', '1', 'outbound-interface', 'name', 'eth1'])
        self.cli_set(src_path + ['rule', '1', 'source', 'prefix', source_prefix])
        self.cli_set(src_path + ['rule', '1', 'translation', 'address', translation_address])

        # check validate() - outbound-interface must be defined
        self.cli_commit()

        nftables_search = [
            ['oifname "eth1"', f'ip6 saddr {source_prefix}', f'snat to {translation_address}']
        ]

        self.verify_nftables(nftables_search, 'ip6 vyos_nat')

    def test_source_nat66_interface_group(self):
        interface_group = 'smoketest_ifaces'
        interface_group_member = 'eth1'
        interface_group_member_new = 'eth0'
        source_prefix = 'fc00::/64'
        translation_prefix = 'fc01::/64'

        self.cli_set(['firewall', 'group', 'interface-group', interface_group, 'interface', interface_group_member])
        self.cli_set(src_path + ['rule', '1', 'outbound-interface', 'group', interface_group])
        self.cli_set(src_path + ['rule', '1', 'source', 'prefix', source_prefix])
        self.cli_set(src_path + ['rule', '1', 'translation', 'address', translation_prefix])

        self.cli_commit()

        nftables_search = [
            [f'set I_{interface_group}'],
            [f'elements = {{ "{interface_group_member}" }}'],
            [f'oifname @I_{interface_group}', f'ip6 saddr {source_prefix}', f'snat prefix to {translation_prefix}'],
        ]

        self.verify_nftables(nftables_search, 'ip6 vyos_nat')

        # a negated group must render with the != operator
        self.cli_set(src_path + ['rule', '1', 'outbound-interface', 'group', f'!{interface_group}'])
        self.cli_commit()

        self.verify_nftables([[f'oifname != @I_{interface_group}']], 'ip6 vyos_nat')

        # replacing a group member must regenerate the set elements
        self.cli_delete(['firewall', 'group', 'interface-group', interface_group, 'interface', interface_group_member])
        self.cli_set(['firewall', 'group', 'interface-group', interface_group, 'interface', interface_group_member_new])
        self.cli_commit()

        self.verify_nftables([[f'elements = {{ "{interface_group_member_new}" }}']], 'ip6 vyos_nat')

        # interface name and interface group are mutually exclusive
        self.cli_set(src_path + ['rule', '1', 'outbound-interface', 'name', interface_group_member])
        self.assert_commit_fails('cannot specify both interface group and interface name')
        self.cli_delete(src_path + ['rule', '1', 'outbound-interface', 'name'])

        # an unknown interface group must be rejected
        self.cli_set(src_path + ['rule', '2', 'outbound-interface', 'group', 'smoketest_missing'])
        self.assert_commit_fails('Invalid interface group "smoketest_missing" on source nat66 rule')
        self.cli_delete(src_path + ['rule', '2'])

        self.cli_delete(['firewall'])

    def test_destination_nat66(self):
        destination_address = 'fc00::1'
        translation_address = 'fc01::1'
        source_address = 'fc02::1'
        in_interface = 'eth1'

        self.cli_set(dst_path + ['rule', '1', 'inbound-interface', 'name', in_interface])
        self.cli_set(dst_path + ['rule', '1', 'destination', 'address', destination_address])
        self.cli_set(dst_path + ['rule', '1', 'translation', 'address', translation_address])

        self.cli_set(dst_path + ['rule', '2', 'inbound-interface', 'name', in_interface])
        self.cli_set(dst_path + ['rule', '2', 'destination', 'address', destination_address])
        self.cli_set(dst_path + ['rule', '2', 'source', 'address', source_address])
        self.cli_set(dst_path + ['rule', '2', 'exclude'])

        # check validate() - outbound-interface must be defined
        self.cli_commit()

        nftables_search = [
            [f'iifname "{in_interface}"', 'ip6 daddr fc00::1', 'dnat to fc01::1'],
            [f'iifname "{in_interface}"', 'ip6 saddr fc02::1', 'ip6 daddr fc00::1', 'return']
        ]
        self.verify_nftables(nftables_search, 'ip6 vyos_nat')

        # T8939 - remove inbound-interface name
        self.cli_delete(dst_path + ['rule', '2', 'inbound-interface', 'name'])
        self.cli_commit()

        nftables_search = [
            [f'iifname "{in_interface}"', 'ip6 daddr fc00::1', 'dnat to fc01::1'],
            ['ip6 saddr fc02::1', 'ip6 daddr fc00::1', 'return']
        ]
        self.verify_nftables(nftables_search, 'ip6 vyos_nat')

    def test_destination_nat66_protocol(self):
        translation_address = '2001:db8:1111::1'
        source_prefix = '2001:db8:2222::/64'
        dport = '4545'
        sport = '8080'
        tport = '5555'
        proto = 'tcp'
        self.cli_set(dst_path + ['rule', '1', 'inbound-interface', 'name', 'eth1'])
        self.cli_set(dst_path + ['rule', '1', 'destination', 'port', dport])
        self.cli_set(dst_path + ['rule', '1', 'source', 'address', source_prefix])
        self.cli_set(dst_path + ['rule', '1', 'source', 'port', sport])
        self.cli_set(dst_path + ['rule', '1', 'protocol', proto])
        self.cli_set(dst_path + ['rule', '1', 'translation', 'address', translation_address])
        self.cli_set(dst_path + ['rule', '1', 'translation', 'port', tport])

        # check validate() - outbound-interface must be defined
        self.cli_commit()

        nftables_search = [
            ['iifname "eth1"', 'tcp dport 4545', 'ip6 saddr 2001:db8:2222::/64', 'tcp sport 8080', 'dnat to [2001:db8:1111::1]:5555']
        ]

        self.verify_nftables(nftables_search, 'ip6 vyos_nat')

    def test_destination_nat66_prefix(self):
        destination_prefix = 'fc00::/64'
        translation_prefix = 'fc01::/64'
        self.cli_set(dst_path + ['rule', '1', 'inbound-interface', 'name', 'eth1'])
        self.cli_set(dst_path + ['rule', '1', 'destination', 'address', destination_prefix])
        self.cli_set(dst_path + ['rule', '1', 'translation', 'address', translation_prefix])

        # check validate() - outbound-interface must be defined
        self.cli_commit()

        nftables_search = [
            ['iifname "eth1"', f'ip6 daddr {destination_prefix}', f'dnat prefix to {translation_prefix}']
        ]

        self.verify_nftables(nftables_search, 'ip6 vyos_nat')

    def test_destination_nat66_interface_group(self):
        interface_group = 'smoketest_ifaces'
        interface_group_member = 'eth1'
        interface_group_member_new = 'eth0'
        destination_address = 'fc00::1'
        translation_address = 'fc01::1'

        self.cli_set(['firewall', 'group', 'interface-group', interface_group, 'interface', interface_group_member])
        self.cli_set(dst_path + ['rule', '1', 'inbound-interface', 'group', interface_group])
        self.cli_set(dst_path + ['rule', '1', 'destination', 'address', destination_address])
        self.cli_set(dst_path + ['rule', '1', 'translation', 'address', translation_address])

        self.cli_commit()

        nftables_search = [
            [f'set I_{interface_group}'],
            [f'elements = {{ "{interface_group_member}" }}'],
            [f'iifname @I_{interface_group}', f'ip6 daddr {destination_address}', f'dnat to {translation_address}'],
        ]

        self.verify_nftables(nftables_search, 'ip6 vyos_nat')

        # a negated group must render with the != operator
        self.cli_set(dst_path + ['rule', '1', 'inbound-interface', 'group', f'!{interface_group}'])
        self.cli_commit()

        self.verify_nftables([[f'iifname != @I_{interface_group}']], 'ip6 vyos_nat')

        # replacing a group member must regenerate the set elements
        self.cli_delete(['firewall', 'group', 'interface-group', interface_group, 'interface', interface_group_member])
        self.cli_set(['firewall', 'group', 'interface-group', interface_group, 'interface', interface_group_member_new])
        self.cli_commit()

        self.verify_nftables([[f'elements = {{ "{interface_group_member_new}" }}']], 'ip6 vyos_nat')

        # interface name and interface group are mutually exclusive
        self.cli_set(dst_path + ['rule', '1', 'inbound-interface', 'name', interface_group_member])
        self.assert_commit_fails('cannot specify both interface group and interface name')
        self.cli_delete(dst_path + ['rule', '1', 'inbound-interface', 'name'])

        # an unknown interface group must be rejected
        self.cli_set(dst_path + ['rule', '2', 'inbound-interface', 'group', 'smoketest_missing'])
        self.assert_commit_fails('Invalid interface group "smoketest_missing" on destination nat66 rule')
        self.cli_delete(dst_path + ['rule', '2'])

        self.cli_delete(['firewall'])

    def test_destination_nat66_network_group(self):
        address_group = 'smoketest_addr'
        address_group_member = 'fc00::1'
        network_group = 'smoketest_net'
        network_group_member = 'fc00::/64'
        mac_group = 'smoketest_mac'
        mac_group_member = '00:01:02:03:04:05'
        translation_prefix = 'fc01::/64'

        self.cli_set(['firewall', 'group', 'ipv6-address-group', address_group, 'address', address_group_member])
        self.cli_set(['firewall', 'group', 'ipv6-network-group', network_group, 'network', network_group_member])
        self.cli_set(['firewall', 'group', 'mac-group', mac_group, 'mac-address', mac_group_member])

        self.cli_set(dst_path + ['rule', '1', 'destination', 'group', 'address-group', address_group])
        self.cli_set(dst_path + ['rule', '1', 'translation', 'address', translation_prefix])

        self.cli_set(dst_path + ['rule', '2', 'destination', 'group', 'network-group', network_group])
        self.cli_set(dst_path + ['rule', '2', 'translation', 'address', translation_prefix])

        self.cli_set(dst_path + ['rule', '3', 'source', 'group', 'mac-group', mac_group])
        self.cli_set(dst_path + ['rule', '3', 'translation', 'address', translation_prefix])

        self.cli_commit()

        nftables_search = [
            [f'set A6_{address_group}'],
            [f'elements = {{ {address_group_member} }}'],
            [f'set N6_{network_group}'],
            [f'elements = {{ {network_group_member} }}'],
            ['ip6 daddr', f'@A6_{address_group}', 'dnat prefix to fc01::/64'],
            ['ip6 daddr', f'@N6_{network_group}', 'dnat prefix to fc01::/64'],
            ['ether saddr', f'@M_{mac_group}', 'dnat prefix to fc01::/64'],
        ]

        self.verify_nftables(nftables_search, 'ip6 vyos_nat')


    def test_destination_nat66_without_translation_address(self):
        self.cli_set(dst_path + ['rule', '1', 'inbound-interface', 'name', 'eth1'])
        self.cli_set(dst_path + ['rule', '1', 'destination', 'port', '443'])
        self.cli_set(dst_path + ['rule', '1', 'protocol', 'tcp'])
        self.cli_set(dst_path + ['rule', '1', 'translation', 'port', '443'])

        self.cli_commit()

        nftables_search = [
            ['iifname "eth1"', 'tcp dport 443', 'dnat to :443']
        ]

        self.verify_nftables(nftables_search, 'ip6 vyos_nat')

    def test_source_nat66_required_translation_prefix(self):
        # T2813: Ensure translation address is specified
        rule = '5'
        source_prefix = 'fc00::/64'
        self.cli_set(src_path + ['rule', rule, 'source', 'prefix', source_prefix])

        # check validate() - outbound-interface must be defined
        with self.assertRaises(ConfigSessionError):
            self.cli_commit()
        self.cli_set(src_path + ['rule', rule, 'outbound-interface', 'name', 'eth0'])

        # check validate() - translation address not specified
        with self.assertRaises(ConfigSessionError):
            self.cli_commit()

        self.cli_set(src_path + ['rule', rule, 'translation', 'address', 'masquerade'])
        self.cli_commit()

    def test_source_nat66_protocol(self):
        translation_address = '2001:db8:1111::1'
        source_prefix = '2001:db8:2222::/64'
        dport = '9999'
        sport = '8080'
        tport = '80'
        proto = 'tcp'
        self.cli_set(src_path + ['rule', '1', 'outbound-interface', 'name', 'eth1'])
        self.cli_set(src_path + ['rule', '1', 'destination', 'port', dport])
        self.cli_set(src_path + ['rule', '1', 'source', 'prefix', source_prefix])
        self.cli_set(src_path + ['rule', '1', 'source', 'port', sport])
        self.cli_set(src_path + ['rule', '1', 'protocol', proto])
        self.cli_set(src_path + ['rule', '1', 'translation', 'address', translation_address])
        self.cli_set(src_path + ['rule', '1', 'translation', 'port', tport])

        # check validate() - outbound-interface must be defined
        self.cli_commit()

        nftables_search = [
            ['oifname "eth1"', 'ip6 saddr 2001:db8:2222::/64', 'tcp dport 9999', 'tcp sport 8080', 'snat to [2001:db8:1111::1]:80']
        ]

        self.verify_nftables(nftables_search, 'ip6 vyos_nat')

    def test_source_nat66_network_group(self):
        address_group = 'smoketest_addr'
        address_group_member = 'fc00::1'
        network_group = 'smoketest_net'
        network_group_member = 'fc00::/64'
        mac_group = 'smoketest_mac'
        mac_group_member = '00:01:02:03:04:05'
        translation_prefix = 'fc01::/64'

        self.cli_set(['firewall', 'group', 'ipv6-address-group', address_group, 'address', address_group_member])
        self.cli_set(['firewall', 'group', 'ipv6-network-group', network_group, 'network', network_group_member])
        self.cli_set(['firewall', 'group', 'mac-group', mac_group, 'mac-address', mac_group_member])

        self.cli_set(src_path + ['rule', '1', 'destination', 'group', 'address-group', address_group])
        self.cli_set(src_path + ['rule', '1', 'translation', 'address', translation_prefix])

        self.cli_set(src_path + ['rule', '2', 'destination', 'group', 'network-group', network_group])
        self.cli_set(src_path + ['rule', '2', 'translation', 'address', translation_prefix])

        self.cli_set(src_path + ['rule', '3', 'source', 'group', 'mac-group', mac_group])
        self.cli_set(src_path + ['rule', '3', 'translation', 'address', translation_prefix])

        self.cli_commit()

        nftables_search = [
            [f'set A6_{address_group}'],
            [f'elements = {{ {address_group_member} }}'],
            [f'set N6_{network_group}'],
            [f'elements = {{ {network_group_member} }}'],
            ['ip6 daddr', f'@A6_{address_group}', 'snat prefix to fc01::/64'],
            ['ip6 daddr', f'@N6_{network_group}', 'snat prefix to fc01::/64'],
            ['ether saddr', f'@M_{mac_group}', 'snat prefix to fc01::/64'],
        ]

        self.verify_nftables(nftables_search, 'ip6 vyos_nat')

    def test_nat66_no_rules(self):
        # T3206: deleting all rules but keep the direction 'destination' or
        # 'source' resulteds in KeyError: 'rule'.
        #
        # Test that both 'nat destination' and 'nat source' nodes can exist
        # without any rule
        self.cli_set(src_path)
        self.cli_set(dst_path)
        self.cli_commit()

    def test_nat66_table_recreated(self):
        # the rule file in /run and the nftables table can drift apart, the
        # next commit must rebuild the table instead of failing on it
        self.cli_set(src_path + ['rule', '1', 'outbound-interface', 'name', 'eth1'])
        self.cli_set(src_path + ['rule', '1', 'source', 'prefix', 'fc00::/64'])
        self.cli_set(src_path + ['rule', '1', 'translation', 'address', 'masquerade'])
        self.cli_commit()

        cmdl(['nft', 'delete', 'table', 'ip6', 'vyos_nat'], sudo=True)

        self.cli_set(src_path + ['rule', '2', 'outbound-interface', 'name', 'eth1'])
        self.cli_set(src_path + ['rule', '2', 'source', 'prefix', 'fc02::/64'])
        self.cli_set(src_path + ['rule', '2', 'exclude'])
        self.cli_commit()

        nftables_search = [
            ['ip6 saddr fc00::/64', 'masquerade', 'comment "SRC-NAT66-1"'],
            ['ip6 saddr fc02::/64', 'return', 'comment "SRC-NAT66-2"'],
        ]
        self.verify_nftables(nftables_search, 'ip6 vyos_nat')

if __name__ == '__main__':
    unittest.main(verbosity=2, failfast=VyOSUnitTestSHIM.TestCase.debug_on())
