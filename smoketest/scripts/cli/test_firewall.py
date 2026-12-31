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

from datetime import datetime
from datetime import timedelta
from datetime import timezone
from glob import glob
from time import monotonic
from time import sleep
from time import time
from zoneinfo import ZoneInfo

from base_vyostest_shim import VyOSUnitTestSHIM

from vyos.configquery import ConfigTreeQuery
from vyos.configsession import ConfigSessionError
from vyos.utils.process import cmdl
from vyos.utils.process import run
from vyos.utils.file import read_file

sysfs_config = {
    'all_ping': {'sysfs': '/proc/sys/net/ipv4/icmp_echo_ignore_all', 'default': '0', 'test_value': 'disable'},
    'broadcast_ping': {'sysfs': '/proc/sys/net/ipv4/icmp_echo_ignore_broadcasts', 'default': '1', 'test_value': 'enable'},
    'directed_broadcast': {'sysfs': '/proc/sys/net/ipv4/conf/all/bc_forwarding', 'default': '1', 'test_value': 'disable'},
    'ip_src_route': {'sysfs': '/proc/sys/net/ipv4/conf/*/accept_source_route', 'default': '0', 'test_value': 'enable'},
    'ipv6_receive_redirects': {'sysfs': '/proc/sys/net/ipv6/conf/*/accept_redirects', 'default': '0', 'test_value': 'enable'},
    'ipv6_src_route': {'sysfs': '/proc/sys/net/ipv6/conf/*/accept_source_route', 'default': '-1', 'test_value': 'enable'},
    'log_martians': {'sysfs': '/proc/sys/net/ipv4/conf/all/log_martians', 'default': '1', 'test_value': 'disable'},
    'receive_redirects': {'sysfs': '/proc/sys/net/ipv4/conf/*/accept_redirects', 'default': '0', 'test_value': 'enable'},
    'send_redirects': {'sysfs': '/proc/sys/net/ipv4/conf/*/send_redirects', 'default': '1', 'test_value': 'disable'},
    'syn_cookies': {'sysfs': '/proc/sys/net/ipv4/tcp_syncookies', 'default': '1', 'test_value': 'disable'},
    'twa_hazards_protection': {'sysfs': '/proc/sys/net/ipv4/tcp_rfc1337', 'default': '0', 'test_value': 'enable'}
}

def get_sysctl(parameter):
    tmp = parameter.replace(r'.', r'/')
    return read_file(f'/proc/sys/{tmp}')

class TestFirewall(VyOSUnitTestSHIM.TestCase):
    @classmethod
    def setUpClass(cls):
        super(TestFirewall, cls).setUpClass()

        # ensure we can also run this test on a live system - so lets clean
        # out the current configuration :)
        cls.cli_delete(cls, ['firewall'])

    @classmethod
    def tearDownClass(cls):
        super(TestFirewall, cls).tearDownClass()

    def tearDown(self):
        self.cli_delete(['firewall'])
        self.cli_commit()

        # Verify chains/sets are cleaned up from nftables
        nftables_search = [
            ['set M_smoketest_mac'],
            ['set N_smoketest_network'],
            ['set P_smoketest_port'],
            ['set D_smoketest_domain'],
            ['set RECENT_smoketest_4'],
            ['chain NAME_smoketest']
        ]

        self.verify_nftables(nftables_search, 'ip vyos_filter', inverse=True)
        # always forward to base class
        super().tearDown()

    def wait_for_domain_resolver(self, table, set_name, element, max_wait=10):
        # Resolver no longer blocks commit, need to wait for daemon to populate set
        found, _ = self.wait_for_result(
            lambda: run(f'sudo nft get element {table} {set_name} {{ {element} }}'),
            0, pause=0.2, timeout=max_wait)
        return found

    def test_geoip(self):
        self.cli_set(['firewall', 'ipv4', 'name', 'smoketest', 'rule', '1', 'action', 'drop'])
        self.cli_set(['firewall', 'ipv4', 'name', 'smoketest', 'rule', '1', 'source', 'geoip', 'country-code', 'se'])
        self.cli_set(['firewall', 'ipv4', 'name', 'smoketest', 'rule', '1', 'source', 'geoip', 'country-code', 'gb'])
        self.cli_set(['firewall', 'ipv4', 'name', 'smoketest', 'rule', '2', 'action', 'accept'])
        self.cli_set(['firewall', 'ipv4', 'name', 'smoketest', 'rule', '2', 'source', 'geoip', 'country-code', 'de'])
        self.cli_set(['firewall', 'ipv4', 'name', 'smoketest', 'rule', '2', 'source', 'geoip', 'country-code', 'fr'])
        self.cli_set(['firewall', 'ipv4', 'name', 'smoketest', 'rule', '2', 'source', 'geoip', 'inverse-match'])
        self.cli_set(['firewall', 'ipv4', 'name', 'smoketest', 'rule', '3', 'action', 'drop'])
        self.cli_set(['firewall', 'ipv4', 'name', 'smoketest', 'rule', '3', 'source', 'geoip', 'asn', '13335'])
        self.cli_set(['firewall', 'ipv4', 'name', 'smoketest', 'rule', '4', 'action', 'accept'])
        self.cli_set(['firewall', 'ipv4', 'name', 'smoketest', 'rule', '4', 'source', 'geoip', 'asn', '15169'])
        self.cli_set(['firewall', 'ipv4', 'name', 'smoketest', 'rule', '4', 'source', 'geoip', 'inverse-match'])
        # T9332: source and destination geoip on the same rule must resolve to
        # distinct sets rather than colliding on a shared name
        self.cli_set(['firewall', 'ipv4', 'name', 'smoketest', 'rule', '5', 'action', 'drop'])
        self.cli_set(['firewall', 'ipv4', 'name', 'smoketest', 'rule', '5', 'source', 'geoip', 'country-code', 'us'])
        self.cli_set(['firewall', 'ipv4', 'name', 'smoketest', 'rule', '5', 'destination', 'geoip', 'country-code', 'cn'])
        self.cli_set(['firewall', 'ipv4', 'name', 'smoketest', 'rule', '6', 'action', 'drop'])
        self.cli_set(['firewall', 'ipv4', 'name', 'smoketest', 'rule', '6', 'destination', 'geoip', 'asn', '13335'])
        # T9332: same check on the ipv6 side
        self.cli_set(['firewall', 'ipv6', 'name', 'smoketest', 'rule', '1', 'action', 'drop'])
        self.cli_set(['firewall', 'ipv6', 'name', 'smoketest', 'rule', '1', 'source', 'geoip', 'country-code', 'us'])
        self.cli_set(['firewall', 'ipv6', 'name', 'smoketest', 'rule', '1', 'destination', 'geoip', 'country-code', 'cn'])

        self.cli_commit()

        nftables_search = [
            ['ip saddr @GEOIP_CC_name_smoketest_1_s', 'drop'],
            ['ip saddr != @GEOIP_CC_name_smoketest_2_s', 'accept'],
            ['ip saddr @GEOIP_ASN_name_smoketest_3_s', 'drop'],
            ['ip saddr != @GEOIP_ASN_name_smoketest_4_s', 'accept'],
            # T9332: distinct per-side sets, not a shared/collided name
            ['ip daddr @GEOIP_CC_name_smoketest_5_d', 'ip saddr @GEOIP_CC_name_smoketest_5_s', 'drop'],
            ['ip daddr @GEOIP_ASN_name_smoketest_6_d', 'drop'],
        ]

        # -t prevents 1000+ GeoIP elements being returned
        self.verify_nftables(nftables_search, 'ip vyos_filter', args='-t')

        nftables_search_v6 = [
            # T9332: distinct per-side sets on the ipv6 side too
            ['ip6 daddr @GEOIP_CC6_name_smoketest_1_d', 'ip6 saddr @GEOIP_CC6_name_smoketest_1_s', 'drop'],
        ]

        self.verify_nftables(nftables_search_v6, 'ip6 vyos_filter', args='-t')

    def test_fib_type(self):
        self.cli_set(
            ['firewall', 'ipv4', 'name', 'smoketest', 'rule', '1', 'action', 'accept']
        )
        self.cli_set(
            [
                'firewall',
                'ipv4',
                'name',
                'smoketest',
                'rule',
                '1',
                'fib',
                'lookup',
                'destination-address',
            ]
        )
        self.cli_set(
            [
                'firewall',
                'ipv4',
                'name',
                'smoketest',
                'rule',
                '1',
                'fib',
                'match',
                'route-type',
                'local',
            ]
        )
        self.cli_set(
            ['firewall', 'ipv4', 'name', 'smoketest', 'rule', '2', 'action', 'drop']
        )
        self.cli_set(
            [
                'firewall',
                'ipv4',
                'name',
                'smoketest',
                'rule',
                '2',
                'fib',
                'lookup',
                'source-address',
            ]
        )
        self.cli_set(
            [
                'firewall',
                'ipv4',
                'name',
                'smoketest',
                'rule',
                '2',
                'fib',
                'match',
                'route-type',
                '!local',
            ]
        )

        self.cli_set(
            ['firewall', 'ipv6', 'name', 'smoketest', 'rule', '1', 'action', 'accept']
        )
        self.cli_set(
            [
                'firewall',
                'ipv6',
                'name',
                'smoketest',
                'rule',
                '1',
                'fib',
                'lookup',
                'destination-address',
            ]
        )
        self.cli_set(
            [
                'firewall',
                'ipv6',
                'name',
                'smoketest',
                'rule',
                '1',
                'fib',
                'match',
                'route-type',
                'local',
            ]
        )
        self.cli_set(
            ['firewall', 'ipv6', 'name', 'smoketest', 'rule', '2', 'action', 'drop']
        )
        self.cli_set(
            [
                'firewall',
                'ipv6',
                'name',
                'smoketest',
                'rule',
                '2',
                'fib',
                'lookup',
                'source-address',
            ]
        )
        self.cli_set(
            [
                'firewall',
                'ipv6',
                'name',
                'smoketest',
                'rule',
                '2',
                'fib',
                'match',
                'route-type',
                '!local',
            ]
        )
        self.cli_set(
            ['firewall', 'ipv6', 'name', 'smoketest', 'rule', '3', 'action', 'drop']
        )
        self.cli_set(
            [
                'firewall',
                'ipv6',
                'name',
                'smoketest',
                'rule',
                '3',
                'fib',
                'lookup',
                'destination-address',
            ]
        )
        self.cli_set(
            [
                'firewall',
                'ipv6',
                'name',
                'smoketest',
                'rule',
                '3',
                'fib',
                'match',
                'route-type',
                'prohibit',
            ]
        )

        # prerouting raw runs before the kernel's FIB lookup decides
        # local-delivery vs. forward, which is the main use case fib
        # lookup/match was added for - cover it explicitly rather than
        # only the named filter rules above
        self.cli_set(
            ['firewall', 'ipv4', 'prerouting', 'raw', 'rule', '1', 'action', 'notrack']
        )
        self.cli_set(
            [
                'firewall',
                'ipv4',
                'prerouting',
                'raw',
                'rule',
                '1',
                'fib',
                'lookup',
                'destination-address',
            ]
        )
        self.cli_set(
            [
                'firewall',
                'ipv4',
                'prerouting',
                'raw',
                'rule',
                '1',
                'fib',
                'match',
                'route-type',
                'local',
            ]
        )
        self.cli_set(
            ['firewall', 'ipv4', 'prerouting', 'raw', 'rule', '2', 'action', 'drop']
        )
        self.cli_set(
            [
                'firewall',
                'ipv4',
                'prerouting',
                'raw',
                'rule',
                '2',
                'fib',
                'lookup',
                'source-address',
            ]
        )
        self.cli_set(
            [
                'firewall',
                'ipv4',
                'prerouting',
                'raw',
                'rule',
                '2',
                'fib',
                'match',
                'route-type',
                '!local',
            ]
        )

        self.cli_set(
            ['firewall', 'ipv6', 'prerouting', 'raw', 'rule', '1', 'action', 'notrack']
        )
        self.cli_set(
            [
                'firewall',
                'ipv6',
                'prerouting',
                'raw',
                'rule',
                '1',
                'fib',
                'lookup',
                'destination-address',
            ]
        )
        self.cli_set(
            [
                'firewall',
                'ipv6',
                'prerouting',
                'raw',
                'rule',
                '1',
                'fib',
                'match',
                'route-type',
                'local',
            ]
        )
        self.cli_set(
            ['firewall', 'ipv6', 'prerouting', 'raw', 'rule', '2', 'action', 'drop']
        )
        self.cli_set(
            [
                'firewall',
                'ipv6',
                'prerouting',
                'raw',
                'rule',
                '2',
                'fib',
                'lookup',
                'source-address',
            ]
        )
        self.cli_set(
            [
                'firewall',
                'ipv6',
                'prerouting',
                'raw',
                'rule',
                '2',
                'fib',
                'match',
                'route-type',
                '!local',
            ]
        )

        self.cli_commit()

        nftables_search_v4 = [
            ['fib daddr type local', 'accept'],
            ['fib saddr type != local', 'drop'],
        ]
        nftables_search_v6 = [
            ['fib daddr type local', 'accept'],
            ['fib saddr type != local', 'drop'],
            ['fib daddr type prohibit', 'drop'],
        ]

        self.verify_nftables_chain(
            nftables_search_v4, 'ip vyos_filter', 'NAME_smoketest'
        )
        self.verify_nftables_chain(
            nftables_search_v6, 'ip6 vyos_filter', 'NAME6_smoketest'
        )

        nftables_search_v4_raw = [
            ['fib daddr type local', 'notrack'],
            ['fib saddr type != local', 'drop'],
        ]
        nftables_search_v6_raw = [
            ['fib daddr type local', 'notrack'],
            ['fib saddr type != local', 'drop'],
        ]

        self.verify_nftables_chain(
            nftables_search_v4_raw, 'ip vyos_filter', 'VYOS_PREROUTING_raw'
        )
        self.verify_nftables_chain(
            nftables_search_v6_raw, 'ip6 vyos_filter', 'VYOS_IPV6_PREROUTING_raw'
        )

    def test_fib_type_incomplete(self):
        self.cli_set(
            ['firewall', 'ipv4', 'name', 'smoketest', 'rule', '1', 'action', 'accept']
        )
        self.cli_set(
            [
                'firewall',
                'ipv4',
                'name',
                'smoketest',
                'rule',
                '1',
                'fib',
                'lookup',
                'destination-address',
            ]
        )

        with self.assertRaises(ConfigSessionError):
            self.cli_commit()

        self.cli_delete(
            ['firewall', 'ipv4', 'name', 'smoketest', 'rule', '1', 'fib', 'lookup']
        )
        self.cli_set(
            [
                'firewall',
                'ipv4',
                'name',
                'smoketest',
                'rule',
                '1',
                'fib',
                'match',
                'route-type',
                'local',
            ]
        )

        with self.assertRaises(ConfigSessionError):
            self.cli_commit()

        # "fib match" set as a bare node with nothing underneath it: 'match' is
        # present as a key, so it isn't caught by the simple presence check in
        # verify_rule(), only by is_node_empty()
        self.cli_delete(['firewall', 'ipv4', 'name', 'smoketest', 'rule', '1', 'fib'])
        self.cli_set(
            [
                'firewall',
                'ipv4',
                'name',
                'smoketest',
                'rule',
                '1',
                'fib',
                'lookup',
                'destination-address',
            ]
        )
        self.cli_set(
            ['firewall', 'ipv4', 'name', 'smoketest', 'rule', '1', 'fib', 'match']
        )

        with self.assertRaises(ConfigSessionError):
            self.cli_commit()

    def test_fib_lookup_conflict(self):
        self.cli_set(
            ['firewall', 'ipv4', 'name', 'smoketest', 'rule', '1', 'action', 'accept']
        )
        self.cli_set(
            [
                'firewall',
                'ipv4',
                'name',
                'smoketest',
                'rule',
                '1',
                'fib',
                'lookup',
                'source-address',
            ]
        )
        self.cli_set(
            [
                'firewall',
                'ipv4',
                'name',
                'smoketest',
                'rule',
                '1',
                'fib',
                'lookup',
                'destination-address',
            ]
        )
        self.cli_set(
            [
                'firewall',
                'ipv4',
                'name',
                'smoketest',
                'rule',
                '1',
                'fib',
                'match',
                'route-type',
                'local',
            ]
        )

        with self.assertRaises(ConfigSessionError):
            self.cli_commit()

    def test_groups(self):
        hostmap_path = ['system', 'static-host-mapping', 'host-name']
        example_org = ['192.0.2.8', '192.0.2.10', '192.0.2.11']

        self.cli_set(hostmap_path + ['example.com', 'inet', '192.0.2.5'])
        for ips in example_org:
            self.cli_set(hostmap_path + ['example.org', 'inet', ips])

        self.cli_commit()

        self.cli_set(['firewall', 'group', 'mac-group', 'smoketest_mac', 'mac-address', '00:01:02:03:04:05'])
        self.cli_set(['firewall', 'group', 'network-group', 'smoketest_network', 'network', '172.16.99.0/24'])
        self.cli_set(['firewall', 'group', 'port-group', 'smoketest_port', 'port', '53'])
        self.cli_set(['firewall', 'group', 'port-group', 'smoketest_port', 'port', '123'])
        self.cli_set(['firewall', 'group', 'domain-group', 'smoketest_domain', 'address', 'example.com'])
        self.cli_set(['firewall', 'group', 'domain-group', 'smoketest_domain', 'address', 'example.org'])
        self.cli_set(['firewall', 'group', 'interface-group', 'smoketest_interface', 'interface', 'eth0'])
        self.cli_set(['firewall', 'group', 'interface-group', 'smoketest_interface', 'interface', 'pod-smoketest'])
        self.cli_set(['firewall', 'group', 'interface-group', 'smoketest_interface', 'interface', 'vtun0'])

        self.cli_set(['firewall', 'ipv4', 'forward', 'filter', 'rule', '1', 'action', 'accept'])
        self.cli_set(['firewall', 'ipv4', 'forward', 'filter', 'rule', '1', 'source', 'group', 'network-group', 'smoketest_network'])
        self.cli_set(['firewall', 'ipv4', 'forward', 'filter', 'rule', '1', 'destination', 'address', '172.16.10.10'])
        self.cli_set(['firewall', 'ipv4', 'forward', 'filter', 'rule', '1', 'destination', 'group', 'port-group', 'smoketest_port'])
        self.cli_set(['firewall', 'ipv4', 'forward', 'filter', 'rule', '1', 'protocol', 'tcp_udp'])
        self.cli_set(['firewall', 'ipv4', 'forward', 'filter', 'rule', '2', 'action', 'accept'])
        self.cli_set(['firewall', 'ipv4', 'forward', 'filter', 'rule', '2', 'source', 'group', 'mac-group', 'smoketest_mac'])
        self.cli_set(['firewall', 'ipv4', 'forward', 'filter', 'rule', '3', 'action', 'accept'])
        self.cli_set(['firewall', 'ipv4', 'forward', 'filter', 'rule', '3', 'source', 'group', 'domain-group', 'smoketest_domain'])
        self.cli_set(['firewall', 'ipv4', 'forward', 'filter', 'rule', '4', 'action', 'accept'])
        self.cli_set(['firewall', 'ipv4', 'forward', 'filter', 'rule', '4', 'outbound-interface', 'group', '!smoketest_interface'])
        self.cli_set(['firewall', 'ipv4', 'forward', 'filter', 'rule', '5', 'action', 'accept'])
        self.cli_set(['firewall', 'ipv4', 'forward', 'filter', 'rule', '5', 'destination', 'group', 'domain-group', 'smoketest_domain'])

        # Create container network so test won't fail
        self.cli_set(['container', 'network', 'smoketest', 'prefix', '10.0.0.0/24'])

        self.cli_commit()

        self.wait_for_domain_resolver('ip vyos_filter', 'D_smoketest_domain', '192.0.2.5')

        nftables_search = [
            ['ip saddr @N_smoketest_network', 'ip daddr 172.16.10.10', 'th dport @P_smoketest_port', 'accept'],
            ['elements = { 172.16.99.0/24 }'],
            ['elements = { 53, 123 }'],
            ['ether saddr @M_smoketest_mac', 'accept'],
            ['elements = { 00:01:02:03:04:05 }'],
            ['set D_smoketest_domain'],
            ['elements = { 192.0.2.5, 192.0.2.8,'],
            ['192.0.2.10, 192.0.2.11 }'],
            ['ip saddr @D_smoketest_domain', 'accept'],
            ['ip daddr @D_smoketest_domain', 'accept'],
            ['oifname != @I_smoketest_interface', 'accept']
        ]
        self.verify_nftables(nftables_search, 'ip vyos_filter')

        self.cli_delete(['system', 'static-host-mapping'])
        self.cli_commit()

    def test_nested_groups(self):
        self.cli_set(['firewall', 'group', 'network-group', 'smoketest_network', 'network', '172.16.99.0/24'])
        self.cli_set(['firewall', 'group', 'network-group', 'smoketest_network1', 'network', '172.16.101.0/24'])
        self.cli_set(['firewall', 'group', 'network-group', 'smoketest_network1', 'include', 'smoketest_network'])
        self.cli_set(['firewall', 'group', 'port-group', 'smoketest_port', 'port', '53'])
        self.cli_set(['firewall', 'group', 'port-group', 'smoketest_port1', 'port', '123'])
        self.cli_set(['firewall', 'group', 'port-group', 'smoketest_port1', 'include', 'smoketest_port'])
        self.cli_set(['firewall', 'ipv4', 'name', 'smoketest', 'rule', '1', 'action', 'accept'])
        self.cli_set(['firewall', 'ipv4', 'name', 'smoketest', 'rule', '1', 'source', 'group', 'network-group', 'smoketest_network1'])
        self.cli_set(['firewall', 'ipv4', 'name', 'smoketest', 'rule', '1', 'destination', 'group', 'port-group', 'smoketest_port1'])
        self.cli_set(['firewall', 'ipv4', 'name', 'smoketest', 'rule', '1', 'protocol', 'tcp_udp'])

        self.cli_commit()

        # Test circular includes
        self.cli_set(['firewall', 'group', 'network-group', 'smoketest_network', 'include', 'smoketest_network1'])
        with self.assertRaises(ConfigSessionError):
            self.cli_commit()

        self.cli_delete(['firewall', 'group', 'network-group', 'smoketest_network', 'include', 'smoketest_network1'])

        nftables_search = [
            ['ip saddr @N_smoketest_network1', 'th dport @P_smoketest_port1', 'accept'],
            ['elements = { 172.16.99.0/24, 172.16.101.0/24 }'],
            ['elements = { 53, 123 }']
        ]

        self.verify_nftables(nftables_search, 'ip vyos_filter')

    def test_interface_group_vrf(self):
        vrf = 'smoketest-vrf'
        vrf_nested = 'smoketest-vrf1'
        group = 'smoketest_if'
        group_nested = 'smoketest_if1'
        group_path = ['firewall', 'group', 'interface-group']

        self.cli_set(['vrf', 'name', vrf, 'table', '1001'])
        self.cli_set(['vrf', 'name', vrf_nested, 'table', '1002'])
        self.cli_commit()

        # VRF names are not accepted as interface
        with self.assertRaises(ConfigSessionError):
            self.cli_set(group_path + [group, 'interface', vrf])

        self.cli_set(group_path + [group, 'interface', 'eth0'])
        self.cli_set(group_path + [group, 'vrf', vrf])
        self.cli_set(group_path + [group_nested, 'vrf', vrf_nested])
        self.cli_set(group_path + [group_nested, 'include', group])
        self.cli_set(group_path + [group_nested, 'vrf', 'smoketest-nope'])
        self.cli_set(['firewall', 'ipv4', 'forward', 'filter', 'rule', '10', 'action', 'accept'])
        self.cli_set(['firewall', 'ipv4', 'forward', 'filter', 'rule', '10', 'inbound-interface', 'group', group_nested])

        # VRF must exist
        with self.assertRaises(ConfigSessionError):
            self.cli_commit()
        self.cli_delete(group_path + [group_nested, 'vrf', 'smoketest-nope'])
        self.cli_commit()

        nftables_search = [
            ['iifname @I_smoketest_if1', 'accept'],
            ['set I_smoketest_if1'],
            [f'"{vrf_nested}"'],
            ['"eth0"'],
            [f'"{vrf}"'],
        ]
        self.verify_nftables(nftables_search, 'ip vyos_filter')

        # VRF referenced by an interface-group cannot be removed
        self.cli_delete(['vrf', 'name', vrf])
        with self.assertRaises(ConfigSessionError):
            self.cli_commit()
        self.cli_discard()

        self.cli_delete(['firewall'])
        self.cli_delete(['vrf', 'name', vrf])
        self.cli_delete(['vrf', 'name', vrf_nested])
        self.cli_commit()

    def test_ipv4_basic_rules(self):
        name = 'smoketest'
        interface = 'eth0'
        interface_inv = '!eth0'
        interface_wc = 'l2tp*'
        mss_range = '501-1460'
        conn_mark = '555'

        self.cli_set(['firewall', 'ipv4', 'name', name, 'default-action', 'drop'])
        self.cli_set(['firewall', 'ipv4', 'name', name, 'default-log'])
        self.cli_set(['firewall', 'ipv4', 'name', name, 'rule', '1', 'action', 'accept'])
        self.cli_set(['firewall', 'ipv4', 'name', name, 'rule', '1', 'source', 'address', '172.16.20.10'])
        self.cli_set(['firewall', 'ipv4', 'name', name, 'rule', '1', 'destination', 'address', '172.16.10.10'])
        self.cli_set(['firewall', 'ipv4', 'name', name, 'rule', '1', 'log'])
        self.cli_set(['firewall', 'ipv4', 'name', name, 'rule', '1', 'log-options', 'level', 'debug'])
        self.cli_set(['firewall', 'ipv4', 'name', name, 'rule', '1', 'ttl', 'eq', '15'])
        self.cli_set(['firewall', 'ipv4', 'name', name, 'rule', '2', 'action', 'reject'])
        self.cli_set(['firewall', 'ipv4', 'name', name, 'rule', '2', 'protocol', 'tcp'])
        self.cli_set(['firewall', 'ipv4', 'name', name, 'rule', '2', 'destination', 'port', '8888'])
        self.cli_set(['firewall', 'ipv4', 'name', name, 'rule', '2', 'log'])
        self.cli_set(['firewall', 'ipv4', 'name', name, 'rule', '2', 'log-options', 'level', 'err'])
        self.cli_set(['firewall', 'ipv4', 'name', name, 'rule', '2', 'tcp', 'flags', 'syn'])
        self.cli_set(['firewall', 'ipv4', 'name', name, 'rule', '2', 'tcp', 'flags', 'not', 'ack'])
        self.cli_set(['firewall', 'ipv4', 'name', name, 'rule', '2', 'ttl', 'gt', '102'])

        self.cli_set(['firewall', 'group', 'interface-group', 'smoketest_if', 'interface', 'eth0'])
        self.cli_set(['firewall', 'group', 'interface-group', 'smoketest_if1', 'interface', 'eth1'])
        self.cli_set(['firewall', 'group', 'interface-group', 'smoketest_if1', 'include', 'smoketest_if'])
        self.cli_set(['firewall', 'group', 'address-group', 'smoketest_addr', 'address', '198.51.100.1'])
        self.cli_set(['firewall', 'group', 'address-group', 'smoketest_addr1', 'address', '198.51.100.2'])
        self.cli_set(['firewall', 'group', 'address-group', 'smoketest_addr1', 'include', 'smoketest_addr'])
        self.cli_set(['firewall', 'group', 'mac-group', 'smoketest_mac', 'mac-address', '00:00:5e:00:53:01'])
        self.cli_set(['firewall', 'group', 'mac-group', 'smoketest_mac1', 'mac-address', '00:00:5e:00:53:02'])
        self.cli_set(['firewall', 'group', 'mac-group', 'smoketest_mac1', 'include', 'smoketest_mac'])

        self.cli_set(['firewall', 'ipv4', 'name', name, 'rule', '10', 'action', 'accept'])
        self.cli_set(['firewall', 'ipv4', 'name', name, 'rule', '10', 'protocol', 'icmp'])
        self.cli_set(['firewall', 'ipv4', 'name', name, 'rule', '10', 'icmp', 'type-name', 'echo-request'])
        self.cli_set(['firewall', 'ipv4', 'name', name, 'rule', '11', 'action', 'accept'])
        self.cli_set(['firewall', 'ipv4', 'name', name, 'rule', '11', 'protocol', 'icmp'])
        self.cli_set(['firewall', 'ipv4', 'name', name, 'rule', '11', 'icmp', 'type', '3'])
        self.cli_set(['firewall', 'ipv4', 'name', name, 'rule', '11', 'icmp', 'code', '1'])
        self.cli_set(['firewall', 'ipv4', 'name', name, 'rule', '12', 'action', 'drop'])
        self.cli_set(['firewall', 'ipv4', 'name', name, 'rule', '12', 'fragment', 'match-frag'])
        self.cli_set(['firewall', 'ipv4', 'name', name, 'rule', '13', 'action', 'accept'])
        self.cli_set(['firewall', 'ipv4', 'name', name, 'rule', '13', 'source', 'address', '198.51.100.13'])
        self.cli_set(['firewall', 'ipv4', 'name', name, 'rule', '13', 'fragment', 'match-non-frag'])
        self.cli_set(['firewall', 'ipv4', 'name', name, 'rule', '14', 'action', 'accept'])
        self.cli_set(['firewall', 'ipv4', 'name', name, 'rule', '14', 'ttl', 'lt', '5'])
        self.cli_set(['firewall', 'ipv4', 'name', name, 'rule', '15', 'action', 'accept'])
        self.cli_set(['firewall', 'ipv4', 'name', name, 'rule', '15', 'protocol', 'tcp'])
        self.cli_set(['firewall', 'ipv4', 'name', name, 'rule', '15', 'source', 'port', '1024-2048'])
        self.cli_set(['firewall', 'ipv4', 'name', name, 'rule', '16', 'action', 'accept'])
        self.cli_set(['firewall', 'ipv4', 'name', name, 'rule', '16', 'limit', 'rate', '10/second'])
        self.cli_set(['firewall', 'ipv4', 'name', name, 'rule', '16', 'limit', 'burst', '20'])
        self.cli_set(['firewall', 'ipv4', 'name', name, 'rule', '17', 'action', 'accept'])
        self.cli_set(['firewall', 'ipv4', 'name', name, 'rule', '17', 'time', 'startdate', '2026-01-01'])
        self.cli_set(['firewall', 'ipv4', 'name', name, 'rule', '17', 'time', 'starttime', '08:00:00'])
        self.cli_set(['firewall', 'ipv4', 'name', name, 'rule', '17', 'time', 'stopdate', '2026-12-31'])
        self.cli_set(['firewall', 'ipv4', 'name', name, 'rule', '17', 'time', 'stoptime', '18:00:00'])
        self.cli_set(['firewall', 'ipv4', 'name', name, 'rule', '18', 'action', 'accept'])
        self.cli_set(['firewall', 'ipv4', 'name', name, 'rule', '18', 'time', 'starttime', '08:00'])
        self.cli_set(['firewall', 'ipv4', 'name', name, 'rule', '18', 'time', 'stoptime', '17:00'])
        self.cli_set(['firewall', 'ipv4', 'name', name, 'rule', '26', 'action', 'drop'])
        self.cli_set(['firewall', 'ipv4', 'name', name, 'rule', '26', 'protocol', 'tcp'])
        self.cli_set(['firewall', 'ipv4', 'name', name, 'rule', '26', 'destination', 'port', '25'])
        self.cli_set(['firewall', 'ipv4', 'name', name, 'rule', '26', 'time', 'starttime', '22:00'])
        self.cli_set(['firewall', 'ipv4', 'name', name, 'rule', '26', 'time', 'stoptime', '06:00'])
        self.cli_set(['firewall', 'ipv4', 'name', name, 'rule', '19', 'action', 'accept'])
        self.cli_set(['firewall', 'ipv4', 'name', name, 'rule', '19', 'protocol', 'tcp'])
        self.cli_set(['firewall', 'ipv4', 'name', name, 'rule', '19', 'tcp', 'flags', 'syn'])
        self.cli_set(['firewall', 'ipv4', 'name', name, 'rule', '19', 'set', 'tcp-mss', '1400'])
        self.cli_set(['firewall', 'ipv4', 'name', name, 'rule', '20', 'action', 'drop'])
        self.cli_set(['firewall', 'ipv4', 'name', name, 'rule', '20', 'source', 'address', '198.51.100.77'])
        self.cli_set(['firewall', 'ipv4', 'name', name, 'rule', '20', 'disable'])
        self.cli_set(['firewall', 'ipv4', 'name', name, 'rule', '21', 'action', 'accept'])
        self.cli_set(['firewall', 'ipv4', 'name', name, 'rule', '21', 'inbound-interface', 'group', 'smoketest_if1'])
        self.cli_set(['firewall', 'ipv4', 'name', name, 'rule', '22', 'action', 'accept'])
        self.cli_set(['firewall', 'ipv4', 'name', name, 'rule', '22', 'destination', 'group', 'address-group', 'smoketest_addr1'])
        self.cli_set(['firewall', 'ipv4', 'name', name, 'rule', '23', 'action', 'accept'])
        self.cli_set(['firewall', 'ipv4', 'name', name, 'rule', '23', 'protocol', 'tcp'])
        self.cli_set(['firewall', 'ipv4', 'name', name, 'rule', '23', 'tcp', 'flags', 'fin'])
        self.cli_set(['firewall', 'ipv4', 'name', name, 'rule', '23', 'tcp', 'flags', 'urg'])
        self.cli_set(['firewall', 'ipv4', 'name', name, 'rule', '23', 'tcp', 'flags', 'not', 'rst'])
        self.cli_set(['firewall', 'ipv4', 'name', name, 'rule', '23', 'tcp', 'flags', 'not', 'psh'])
        self.cli_set(['firewall', 'ipv4', 'name', name, 'rule', '24', 'action', 'accept'])
        self.cli_set(['firewall', 'ipv4', 'name', name, 'rule', '24', 'protocol', 'udp'])
        self.cli_set(['firewall', 'ipv4', 'name', name, 'rule', '24', 'destination', 'port', '4789'])
        self.cli_set(['firewall', 'ipv4', 'name', name, 'rule', '24', 'set', 'ttl', '64'])
        self.cli_set(['firewall', 'ipv4', 'name', name, 'rule', '25', 'action', 'accept'])
        self.cli_set(['firewall', 'ipv4', 'name', name, 'rule', '25', 'source', 'group', 'mac-group', 'smoketest_mac1'])

        self.cli_set(['firewall', 'ipv4', 'name', 'smoketest_jump', 'default-action', 'jump'])
        self.cli_set(['firewall', 'ipv4', 'name', 'smoketest_jump', 'default-jump-target', 'smoketest_target'])
        self.cli_set(['firewall', 'ipv4', 'name', 'smoketest_target', 'default-action', 'accept'])

        self.cli_set(['firewall', 'ipv4', 'forward', 'filter', 'default-action', 'drop'])
        self.cli_set(['firewall', 'ipv4', 'forward', 'filter', 'default-log'])
        self.cli_set(['firewall', 'ipv4', 'forward', 'filter', 'rule', '3', 'action', 'accept'])
        self.cli_set(['firewall', 'ipv4', 'forward', 'filter', 'rule', '3', 'protocol', 'tcp'])
        self.cli_set(['firewall', 'ipv4', 'forward', 'filter', 'rule', '3', 'destination', 'port', '22'])
        self.cli_set(['firewall', 'ipv4', 'forward', 'filter', 'rule', '3', 'limit', 'rate', '5/minute'])
        self.cli_set(['firewall', 'ipv4', 'forward', 'filter', 'rule', '3', 'log'])
        self.cli_set(['firewall', 'ipv4', 'forward', 'filter', 'rule', '4', 'action', 'drop'])
        self.cli_set(['firewall', 'ipv4', 'forward', 'filter', 'rule', '4', 'protocol', 'tcp'])
        self.cli_set(['firewall', 'ipv4', 'forward', 'filter', 'rule', '4', 'destination', 'port', '22'])
        self.cli_set(['firewall', 'ipv4', 'forward', 'filter', 'rule', '4', 'recent', 'count', '10'])
        self.cli_set(['firewall', 'ipv4', 'forward', 'filter', 'rule', '4', 'recent', 'time', 'minute'])
        self.cli_set(['firewall', 'ipv4', 'forward', 'filter', 'rule', '4', 'packet-type', 'host'])

        self.cli_set(['firewall', 'ipv4', 'input', 'filter', 'rule', '5', 'action', 'accept'])
        self.cli_set(['firewall', 'ipv4', 'input', 'filter', 'rule', '5', 'protocol', 'tcp'])
        self.cli_set(['firewall', 'ipv4', 'input', 'filter', 'rule', '5', 'tcp', 'flags', 'syn'])
        self.cli_set(['firewall', 'ipv4', 'input', 'filter', 'rule', '5', 'tcp', 'mss', mss_range])
        self.cli_set(['firewall', 'ipv4', 'input', 'filter', 'rule', '5', 'packet-type', 'broadcast'])
        self.cli_set(['firewall', 'ipv4', 'input', 'filter', 'rule', '5', 'inbound-interface', 'name', interface_wc])
        self.cli_set(['firewall', 'ipv4', 'input', 'filter', 'rule', '6', 'action', 'return'])
        self.cli_set(['firewall', 'ipv4', 'input', 'filter', 'rule', '6', 'protocol', 'gre'])
        self.cli_set(['firewall', 'ipv4', 'input', 'filter', 'rule', '6', 'connection-mark', conn_mark])

        self.cli_set(['firewall', 'ipv4', 'output', 'filter', 'default-action', 'drop'])
        self.cli_set(['firewall', 'ipv4', 'output', 'filter', 'default-log'])
        self.cli_set(['firewall', 'ipv4', 'output', 'filter', 'rule', '5', 'action', 'drop'])
        self.cli_set(['firewall', 'ipv4', 'output', 'filter', 'rule', '5', 'protocol', 'gre'])
        self.cli_set(['firewall', 'ipv4', 'output', 'filter', 'rule', '5', 'outbound-interface', 'name', interface_inv])
        self.cli_set(['firewall', 'ipv4', 'output', 'filter', 'rule', '6', 'action', 'return'])
        self.cli_set(['firewall', 'ipv4', 'output', 'filter', 'rule', '6', 'protocol', 'icmp'])
        self.cli_set(['firewall', 'ipv4', 'output', 'filter', 'rule', '6', 'connection-mark', conn_mark])

        self.cli_set(['firewall', 'ipv4', 'output', 'raw', 'default-action', 'drop'])
        self.cli_set(['firewall', 'ipv4', 'output', 'raw', 'rule', '1', 'action', 'accept'])
        self.cli_set(['firewall', 'ipv4', 'output', 'raw', 'rule', '1', 'protocol', 'udp'])

        self.cli_set(['firewall', 'ipv4', 'prerouting', 'raw', 'rule', '1', 'action', 'notrack'])
        self.cli_set(['firewall', 'ipv4', 'prerouting', 'raw', 'rule', '1', 'protocol', 'tcp'])
        self.cli_set(['firewall', 'ipv4', 'prerouting', 'raw', 'rule', '1', 'destination', 'port', '23'])
        self.cli_set(['firewall', 'ipv4', 'prerouting', 'raw', 'rule', '1', 'set', 'mark', '55'])

        self.cli_commit()

        mark_hex = "{0:#010x}".format(int(conn_mark))

        nftables_search = [
            ['chain VYOS_FORWARD_filter'],
            ['type filter hook forward priority filter; policy accept;'],
            ['tcp dport 22', 'limit rate 5/minute', 'accept'],
            ['tcp dport 22', 'add @RECENT_FWD_filter_4 { ip saddr limit rate over 10/minute burst 10 packets }', 'meta pkttype host', 'drop'],
            ['log prefix "[ipv4-FWD-filter-default-D]"','FWD-filter default-action drop', 'drop'],
            ['chain VYOS_INPUT_filter'],
            ['type filter hook input priority filter; policy accept;'],
            ['tcp flags & syn == syn', f'tcp option maxseg size {mss_range}', f'iifname "{interface_wc}"', 'meta pkttype broadcast', 'accept'],
            ['meta l4proto gre', f'ct mark {mark_hex}', 'return'],
            ['INP-filter default-action accept', 'accept'],
            ['chain VYOS_OUTPUT_filter'],
            ['type filter hook output priority filter; policy accept;'],
            ['meta l4proto gre', f'oifname != "{interface}"', 'drop'],
            ['meta l4proto icmp', f'ct mark {mark_hex}', 'return'],
            ['log prefix "[ipv4-OUT-filter-default-D]"','OUT-filter default-action drop', 'drop'],
            ['chain VYOS_OUTPUT_raw'],
            ['type filter hook output priority raw; policy accept;'],
            ['udp', 'accept'],
            ['OUT-raw default-action drop', 'drop'],
            ['chain VYOS_PREROUTING_raw'],
            ['type filter hook prerouting priority raw; policy accept;'],
            ['tcp dport 23', 'meta mark set meta mark & 0x80000037 | 0x00000037', 'notrack'],
            ['PRE-raw default-action accept', 'accept'],
            ['chain NAME_smoketest'],
            ['saddr 172.16.20.10', 'daddr 172.16.10.10', 'log prefix "[ipv4-NAM-smoketest-1-A]" log level debug', 'ip ttl 15', 'accept'],
            ['tcp flags syn / syn,ack', 'tcp dport 8888', 'log prefix "[ipv4-NAM-smoketest-2-R]" log level err', 'ip ttl > 102', 'reject'],
            ['log prefix "[ipv4-NAM-smoketest-default-D]"','smoketest default-action', 'drop'],
            ['set I_smoketest_if1'],
            ['elements = { "eth0",'],
            ['set A_smoketest_addr1'],
            ['elements = { 198.51.100.1-198.51.100.2 }'],
            ['set M_smoketest_mac1'],
            ['elements = { 00:00:5e:00:53:01,'],
            ['icmp type echo-request', 'accept', 'ipv4-NAM-smoketest-10'],
            ['icmp type destination-unreachable', 'icmp code host-unreachable', 'accept', 'ipv4-NAM-smoketest-11'],
            ['ip frag-off & 0x3fff != 0x0', 'meta mark set meta mark | 0x80000000', 'return'],
            ['chain VYOS_FRAG_UNMARK_FWD'],
            ['meta mark 0x80000000/1', 'meta mark set meta mark & 0x7fffffff'],
            ['meta mark 0x80000000/1', 'drop', 'ipv4-NAM-smoketest-12'],
            ['ip saddr 198.51.100.13', 'meta mark != 0x80000000/1', 'accept', 'ipv4-NAM-smoketest-13'],
            ['ip ttl < 5', 'accept', 'ipv4-NAM-smoketest-14'],
            ['tcp sport 1024-2048', 'accept', 'ipv4-NAM-smoketest-15'],
            ['limit rate 10/second burst 20 packets', 'accept', 'ipv4-NAM-smoketest-16'],
            ['meta time >= "2026-01-01 08:00:00"', 'meta time < "2026-12-31 18:00:00"', 'accept', 'ipv4-NAM-smoketest-17'],
            ['tcp flags & syn == syn', 'tcp option maxseg size set 1400', 'accept', 'ipv4-NAM-smoketest-19'],
            ['iifname @I_smoketest_if1', 'accept', 'ipv4-NAM-smoketest-21'],
            ['ip daddr @A_smoketest_addr1', 'accept', 'ipv4-NAM-smoketest-22'],
            ['tcp flags fin,urg / fin,rst,psh,urg', 'accept', 'ipv4-NAM-smoketest-23'],
            ['udp dport 4789', 'ip ttl set 64', 'accept', 'ipv4-NAM-smoketest-24'],
            ['ether saddr @M_smoketest_mac1', 'accept', 'ipv4-NAM-smoketest-25'],
            ['chain NAME_smoketest_jump'],
            ['jump NAME_smoketest_target', 'NAM-smoketest_jump default-action jump'],
        ]

        self.verify_nftables(nftables_search, 'ip vyos_filter')
        # disabled rule must not be rendered
        self.verify_nftables([['198.51.100.77'], ['ipv4-NAM-smoketest-20']], 'ip vyos_filter', inverse=True)

        # hour windows must be ranges - nft lists a range which wraps around
        # midnight in UTC as its complement, depending on the system timezone
        rules = cmdl(['nft', 'list', 'chain', 'ip', 'vyos_filter', f'NAME_{name}'], sudo=True).splitlines()
        for start, stop, comment in [('08:00', '17:00', 'ipv4-NAM-smoketest-18'),
                                     ('22:00', '06:00', 'ipv4-NAM-smoketest-26')]:
            forms = [f'meta hour "{start}"-"{stop}"', f'meta hour != "{stop}"-"{start}"']
            self.assertTrue(any(form in line and f'"{comment}"' in line for line in rules for form in forms),
                            msg=f'{comment}: none of {forms}')

    def test_ipv4_time_weekdays(self):
        name = 'v4-time-weekdays-test'
        rule_base = ['firewall', 'ipv4', 'name', name, 'rule', '10']

        self.cli_set(rule_base + ['action', 'accept'])
        self.cli_set(rule_base + ['time', 'weekdays', 'mon,friday'])

        self.cli_commit()

        nftables_search = [
            [f'chain NAME_{name}'],
            ['meta day { "Monday", "Friday" }'],
        ]

        self.verify_nftables(nftables_search, 'ip vyos_filter')

        self.cli_set(rule_base + ['time', 'weekdays', 'Monday, Sat'])

        self.cli_commit()

        nftables_search = [
            [f'chain NAME_{name}'],
            ['meta day { "Monday", "Saturday" }'],
        ]

        self.verify_nftables(nftables_search, 'ip vyos_filter')

        self.cli_set(rule_base + ['time', 'weekdays', '!Sat,Sun'])

        self.cli_commit()

        nftables_search = [
            [f'chain NAME_{name}'],
            ['meta day != { "Sunday", "Saturday" }'],
        ]

        self.verify_nftables(nftables_search, 'ip vyos_filter')

        # '!' is only valid once, at the start of the list
        self.cli_set(rule_base + ['time', 'weekdays', 'Mon,!Tue'])
        with self.assertRaises(ConfigSessionError):
            self.cli_commit()

    def test_ipv4_advanced(self):
        name = 'smoketest-adv'

        self.cli_set(['firewall', 'ipv4', 'name', name, 'default-action', 'drop'])
        self.cli_set(['firewall', 'ipv4', 'name', name, 'default-log'])

        self.cli_set(['firewall', 'ipv4', 'name', name, 'rule', '6', 'action', 'accept'])
        self.cli_set(['firewall', 'ipv4', 'name', name, 'rule', '6', 'packet-length', '64'])
        self.cli_set(['firewall', 'ipv4', 'name', name, 'rule', '6', 'packet-length', '512'])
        self.cli_set(['firewall', 'ipv4', 'name', name, 'rule', '6', 'packet-length', '1024'])
        self.cli_set(['firewall', 'ipv4', 'name', name, 'rule', '6', 'dscp', '17'])
        self.cli_set(['firewall', 'ipv4', 'name', name, 'rule', '6', 'dscp', '52'])
        self.cli_set(['firewall', 'ipv4', 'name', name, 'rule', '6', 'log'])
        self.cli_set(['firewall', 'ipv4', 'name', name, 'rule', '6', 'log-options', 'group', '66'])
        self.cli_set(['firewall', 'ipv4', 'name', name, 'rule', '6', 'log-options', 'snapshot-length', '6666'])
        self.cli_set(['firewall', 'ipv4', 'name', name, 'rule', '6', 'log-options', 'queue-threshold','32000'])

        self.cli_set(['firewall', 'ipv4', 'name', name, 'rule', '7', 'action', 'accept'])
        self.cli_set(['firewall', 'ipv4', 'name', name, 'rule', '7', 'packet-length', '1-30000'])
        self.cli_set(['firewall', 'ipv4', 'name', name, 'rule', '7', 'packet-length-exclude', '60000-65535'])
        self.cli_set(['firewall', 'ipv4', 'name', name, 'rule', '7', 'dscp', '3-11'])
        self.cli_set(['firewall', 'ipv4', 'name', name, 'rule', '7', 'dscp-exclude', '21-25'])

        self.cli_set(['firewall', 'ipv4', 'forward', 'filter', 'default-action', 'drop'])
        self.cli_set(['firewall', 'ipv4', 'forward', 'filter', 'rule', '1', 'source', 'address', '198.51.100.1-198.51.100.50'])
        self.cli_set(['firewall', 'ipv4', 'forward', 'filter', 'rule', '1', 'mark', '1010'])
        self.cli_set(['firewall', 'ipv4', 'forward', 'filter', 'rule', '1', 'action', 'jump'])
        self.cli_set(['firewall', 'ipv4', 'forward', 'filter', 'rule', '1', 'jump-target', name])
        self.cli_set(['firewall', 'ipv4', 'forward', 'filter', 'rule', '1', 'set', 'dscp', '32'])

        self.cli_set(['firewall', 'ipv4', 'input', 'filter', 'rule', '2', 'protocol', 'tcp'])
        self.cli_set(['firewall', 'ipv4', 'input', 'filter', 'rule', '2', 'mark', '!98765'])
        self.cli_set(['firewall', 'ipv4', 'input', 'filter', 'rule', '2', 'action', 'queue'])
        self.cli_set(['firewall', 'ipv4', 'input', 'filter', 'rule', '2', 'queue', '3'])
        self.cli_set(['firewall', 'ipv4', 'input', 'filter', 'rule', '3', 'protocol', 'udp'])
        self.cli_set(['firewall', 'ipv4', 'input', 'filter', 'rule', '3', 'action', 'queue'])
        self.cli_set(['firewall', 'ipv4', 'input', 'filter', 'rule', '3', 'queue-options', 'fanout'])
        self.cli_set(['firewall', 'ipv4', 'input', 'filter', 'rule', '3', 'queue-options', 'bypass'])
        self.cli_set(['firewall', 'ipv4', 'input', 'filter', 'rule', '3', 'queue', '0-15'])

        self.cli_commit()

        nftables_search = [
            ['chain VYOS_FORWARD_filter'],
            ['type filter hook forward priority filter; policy accept;'],
            ['ip saddr 198.51.100.1-198.51.100.50', 'meta mark & 0x7fffffff == 0x000003f2', 'ip dscp set cs4', f'jump NAME_{name}'],
            ['FWD-filter default-action drop', 'drop'],
            ['chain VYOS_INPUT_filter'],
            ['type filter hook input priority filter; policy accept;'],
            ['meta mark & 0x7fffffff != 0x000181cd', 'meta l4proto tcp','queue to 3'],
            ['meta l4proto udp','queue flags bypass,fanout to 0-15'],
            ['INP-filter default-action accept', 'accept'],
            [f'chain NAME_{name}'],
            ['ip length { 64, 512, 1024 }', 'ip dscp { 0x11, 0x34 }', f'log prefix "[ipv4-NAM-{name}-6-A]" log group 66 snaplen 6666 queue-threshold 32000', 'accept'],
            ['ip length 1-30000', 'ip length != 60000-65535', 'ip dscp 0x03-0x0b', 'ip dscp != 0x15-0x19', 'accept'],
            [f'log prefix "[ipv4-NAM-{name}-default-D]"', 'drop']
        ]

        self.verify_nftables(nftables_search, 'ip vyos_filter')

    def test_ipv4_synproxy(self):
        tcp_mss = '1460'
        tcp_wscale = '7'
        dport = '22'

        self.cli_set(['firewall', 'ipv4', 'input', 'filter', 'rule', '10', 'action', 'drop'])
        self.cli_set(['firewall', 'ipv4', 'input', 'filter', 'rule', '10', 'protocol', 'tcp'])
        self.cli_set(['firewall', 'ipv4', 'input', 'filter', 'rule', '10', 'destination', 'port', dport])
        self.cli_set(['firewall', 'ipv4', 'input', 'filter', 'rule', '10', 'synproxy', 'tcp', 'mss', tcp_mss])
        self.cli_set(['firewall', 'ipv4', 'input', 'filter', 'rule', '10', 'synproxy', 'tcp', 'window-scale', tcp_wscale])

        with self.assertRaises(ConfigSessionError):
            self.cli_commit()

        self.cli_set(['firewall', 'ipv4', 'input', 'filter', 'rule', '10', 'action', 'synproxy'])

        self.cli_commit()

        nftables_search = [
            [f'tcp dport {dport} ct state invalid,untracked', f'synproxy mss {tcp_mss} wscale {tcp_wscale} timestamp sack-perm']
        ]

        self.verify_nftables(nftables_search, 'ip vyos_filter')


    def test_ipv4_mask(self):
        name = 'smoketest-mask'

        self.cli_set(['firewall', 'group', 'address-group', 'mask_group', 'address', '1.1.1.1'])

        self.cli_set(['firewall', 'ipv4', 'name', name, 'default-action', 'drop'])
        self.cli_set(['firewall', 'ipv4', 'name', name, 'default-log'])

        self.cli_set(['firewall', 'ipv4', 'name', name, 'rule', '1', 'action', 'drop'])
        self.cli_set(['firewall', 'ipv4', 'name', name, 'rule', '1', 'destination', 'address', '0.0.1.2'])
        self.cli_set(['firewall', 'ipv4', 'name', name, 'rule', '1', 'destination', 'address-mask', '0.0.255.255'])

        self.cli_set(['firewall', 'ipv4', 'name', name, 'rule', '2', 'action', 'accept'])
        self.cli_set(['firewall', 'ipv4', 'name', name, 'rule', '2', 'source', 'address', '!0.0.3.4'])
        self.cli_set(['firewall', 'ipv4', 'name', name, 'rule', '2', 'source', 'address-mask', '0.0.255.255'])

        self.cli_set(['firewall', 'ipv4', 'name', name, 'rule', '3', 'action', 'drop'])
        self.cli_set(['firewall', 'ipv4', 'name', name, 'rule', '3', 'source', 'group', 'address-group', 'mask_group'])
        self.cli_set(['firewall', 'ipv4', 'name', name, 'rule', '3', 'source', 'address-mask', '0.0.255.255'])

        self.cli_commit()

        nftables_search = [
            ['daddr & 0.0.255.255 == 0.0.1.2'],
            ['saddr & 0.0.255.255 != 0.0.3.4'],
            ['saddr & 0.0.255.255 == @A_mask_group']
        ]

        self.verify_nftables(nftables_search, 'ip vyos_filter')

    def test_mac_mask(self):
        name = 'smoketest-mac-mask'
        mac_address = '00:53:00:00:00:01'
        mac_mask = 'ff:ff:ff:00:00:00'

        self.cli_set(['firewall', 'ipv4', 'name', name, 'default-action', 'drop'])

        self.cli_set(['firewall', 'ipv4', 'name', name, 'rule', '1', 'action', 'drop'])
        self.cli_set(['firewall', 'ipv4', 'name', name, 'rule', '1', 'destination', 'mac-address', mac_address])
        self.cli_set(['firewall', 'ipv4', 'name', name, 'rule', '1', 'destination', 'mac-address-mask', mac_mask])

        self.cli_set(['firewall', 'ipv4', 'name', name, 'rule', '2', 'action', 'accept'])
        self.cli_set(['firewall', 'ipv4', 'name', name, 'rule', '2', 'source', 'mac-address', f'!{mac_address}'])
        self.cli_set(['firewall', 'ipv4', 'name', name, 'rule', '2', 'source', 'mac-address-mask', mac_mask])

        # mac-address-mask requires mac-address
        self.cli_set(['firewall', 'ipv4', 'name', name, 'rule', '3', 'action', 'drop'])
        self.cli_set(['firewall', 'ipv4', 'name', name, 'rule', '3', 'source', 'mac-address-mask', mac_mask])
        with self.assertRaises(ConfigSessionError):
            self.cli_commit()
        self.cli_delete(['firewall', 'ipv4', 'name', name, 'rule', '3'])

        self.cli_commit()

        nftables_search = [
            [f'daddr & {mac_mask} == {mac_address}'],
            [f'saddr & {mac_mask} != {mac_address}']
        ]

        self.verify_nftables(nftables_search, 'ip vyos_filter')

    def test_ipv4_dynamic_groups(self):
        group01 = 'knock01'
        group02 = 'allowed'
        group03 = 'restricted'

        self.cli_set(['firewall', 'group', 'dynamic-group', 'address-group', group01])
        self.cli_set(['firewall', 'group', 'dynamic-group', 'address-group', group02])
        self.cli_set(['firewall', 'group', 'dynamic-group', 'address-group', group03])

        self.cli_set(['firewall', 'ipv4', 'input', 'filter', 'rule', '10', 'action', 'drop'])
        self.cli_set(['firewall', 'ipv4', 'input', 'filter', 'rule', '10', 'protocol', 'tcp'])
        self.cli_set(['firewall', 'ipv4', 'input', 'filter', 'rule', '10', 'destination', 'port', '5151'])
        self.cli_set(['firewall', 'ipv4', 'input', 'filter', 'rule', '10', 'add-address-to-group', 'source-address', 'address-group', group01])
        self.cli_set(['firewall', 'ipv4', 'input', 'filter', 'rule', '10', 'add-address-to-group', 'source-address', 'timeout', '30s'])

        self.cli_set(['firewall', 'ipv4', 'input', 'filter', 'rule', '20', 'action', 'drop'])
        self.cli_set(['firewall', 'ipv4', 'input', 'filter', 'rule', '20', 'protocol', 'tcp'])
        self.cli_set(['firewall', 'ipv4', 'input', 'filter', 'rule', '20', 'destination', 'port', '7272'])
        self.cli_set(['firewall', 'ipv4', 'input', 'filter', 'rule', '20', 'source', 'group', 'dynamic-address-group', group01])
        self.cli_set(['firewall', 'ipv4', 'input', 'filter', 'rule', '20', 'add-address-to-group', 'source-address', 'address-group', group02])
        self.cli_set(['firewall', 'ipv4', 'input', 'filter', 'rule', '20', 'add-address-to-group', 'source-address', 'timeout', '5m'])

        self.cli_set(['firewall', 'ipv4', 'input', 'filter', 'rule', '30', 'action', 'accept'])
        self.cli_set(['firewall', 'ipv4', 'input', 'filter', 'rule', '30', 'protocol', 'tcp'])
        self.cli_set(['firewall', 'ipv4', 'input', 'filter', 'rule', '30', 'destination', 'port', '22'])
        self.cli_set(['firewall', 'ipv4', 'input', 'filter', 'rule', '30', 'source', 'group', 'dynamic-address-group', group02])

        self.cli_set(['firewall', 'ipv4', 'forward', 'filter', 'rule', '40', 'action', 'drop'])
        self.cli_set(['firewall', 'ipv4', 'forward', 'filter', 'rule', '40', 'protocol', 'tcp'])
        self.cli_set(['firewall', 'ipv4', 'forward', 'filter', 'rule', '40', 'destination', 'port', '6667'])
        self.cli_set(['firewall', 'ipv4', 'forward', 'filter', 'rule', '40', 'add-address-to-group', 'destination-address', 'address-group', group03])
        self.cli_set(['firewall', 'ipv4', 'forward', 'filter', 'rule', '41', 'action', 'accept'])
        self.cli_set(['firewall', 'ipv4', 'forward', 'filter', 'rule', '41', 'destination', 'group', 'dynamic-address-group', group03])

        self.cli_commit()

        nftables_search = [
            [f'DA_{group01}'],
            [f'DA_{group02}'],
            [f'DA_{group03}'],
            ['type ipv4_addr'],
            ['flags dynamic,timeout'],
            ['chain VYOS_INPUT_filter {'],
            ['type filter hook input priority filter', 'policy accept'],
            ['tcp dport 5151', f'update @DA_{group01}', '{ ip saddr timeout 30s }', 'drop'],
            ['tcp dport 7272', f'ip saddr @DA_{group01}', f'update @DA_{group02}', '{ ip saddr timeout 5m }', 'drop'],
            ['tcp dport 22', f'ip saddr @DA_{group02}', 'accept'],
            ['chain VYOS_FORWARD_filter {'],
            ['tcp dport 6667', f'update @DA_{group03}', '{ ip daddr }', 'drop'],
            [f'ip daddr @DA_{group03}', 'accept'],
        ]

        self.verify_nftables(nftables_search, 'ip vyos_filter')

    def test_ipv6_basic_rules(self):
        name = 'v6-smoketest'
        interface = 'eth0'

        self.cli_set(['firewall', 'global-options', 'state-policy', 'established', 'action', 'accept'])
        self.cli_set(['firewall', 'global-options', 'state-policy', 'related', 'action', 'accept'])
        self.cli_set(['firewall', 'global-options', 'state-policy', 'invalid', 'action', 'drop'])

        self.cli_set(['firewall', 'ipv6', 'name', name, 'default-action', 'drop'])
        self.cli_set(['firewall', 'ipv6', 'name', name, 'default-log'])

        self.cli_set(['firewall', 'ipv6', 'name', name, 'rule', '1', 'action', 'accept'])
        self.cli_set(['firewall', 'ipv6', 'name', name, 'rule', '1', 'source', 'address', '2002::1-2002::10'])
        self.cli_set(['firewall', 'ipv6', 'name', name, 'rule', '1', 'destination', 'address', '2002::1:1'])
        self.cli_set(['firewall', 'ipv6', 'name', name, 'rule', '1', 'log'])
        self.cli_set(['firewall', 'ipv6', 'name', name, 'rule', '1', 'log-options', 'level', 'crit'])

        self.cli_set(['firewall', 'group', 'ipv6-network-group', 'smoketest_net6', 'network', '2001:db8:10::/64'])
        self.cli_set(['firewall', 'group', 'ipv6-network-group', 'smoketest_net6b', 'network', '2001:db8:20::/64'])
        self.cli_set(['firewall', 'group', 'ipv6-network-group', 'smoketest_net6b', 'include', 'smoketest_net6'])
        self.cli_set(['firewall', 'group', 'ipv6-address-group', 'smoketest_addr6', 'address', '2001:db8::1'])
        self.cli_set(['firewall', 'group', 'ipv6-address-group', 'smoketest_addr6b', 'address', '2001:db8::2'])
        self.cli_set(['firewall', 'group', 'ipv6-address-group', 'smoketest_addr6b', 'include', 'smoketest_addr6'])

        self.cli_set(['firewall', 'ipv6', 'name', name, 'rule', '10', 'action', 'accept'])
        self.cli_set(['firewall', 'ipv6', 'name', name, 'rule', '10', 'protocol', 'ipv6-icmp'])
        self.cli_set(['firewall', 'ipv6', 'name', name, 'rule', '10', 'icmpv6', 'type-name', 'echo-request'])
        self.cli_set(['firewall', 'ipv6', 'name', name, 'rule', '11', 'action', 'accept'])
        self.cli_set(['firewall', 'ipv6', 'name', name, 'rule', '11', 'protocol', 'ipv6-icmp'])
        self.cli_set(['firewall', 'ipv6', 'name', name, 'rule', '11', 'icmpv6', 'type', '1'])
        self.cli_set(['firewall', 'ipv6', 'name', name, 'rule', '11', 'icmpv6', 'code', '4'])
        self.cli_set(['firewall', 'ipv6', 'name', name, 'rule', '12', 'action', 'accept'])
        self.cli_set(['firewall', 'ipv6', 'name', name, 'rule', '12', 'hop-limit', 'eq', '255'])
        self.cli_set(['firewall', 'ipv6', 'name', name, 'rule', '13', 'action', 'accept'])
        self.cli_set(['firewall', 'ipv6', 'name', name, 'rule', '13', 'hop-limit', 'gt', '100'])
        self.cli_set(['firewall', 'ipv6', 'name', name, 'rule', '14', 'action', 'accept'])
        self.cli_set(['firewall', 'ipv6', 'name', name, 'rule', '14', 'hop-limit', 'lt', '3'])
        self.cli_set(['firewall', 'ipv6', 'name', name, 'rule', '15', 'action', 'accept'])
        self.cli_set(['firewall', 'ipv6', 'name', name, 'rule', '15', 'source', 'group', 'network-group', 'smoketest_net6b'])
        self.cli_set(['firewall', 'ipv6', 'name', name, 'rule', '16', 'action', 'accept'])
        self.cli_set(['firewall', 'ipv6', 'name', name, 'rule', '16', 'destination', 'group', 'address-group', 'smoketest_addr6b'])
        self.cli_set(['firewall', 'ipv6', 'name', name, 'rule', '17', 'action', 'drop'])
        self.cli_set(['firewall', 'ipv6', 'name', name, 'rule', '17', 'protocol', 'tcp'])
        self.cli_set(['firewall', 'ipv6', 'name', name, 'rule', '17', 'recent', 'count', '10'])
        self.cli_set(['firewall', 'ipv6', 'name', name, 'rule', '17', 'recent', 'time', 'minute'])
        self.cli_set(['firewall', 'ipv6', 'name', name, 'rule', '18', 'action', 'accept'])
        self.cli_set(['firewall', 'ipv6', 'name', name, 'rule', '18', 'protocol', 'udp'])
        self.cli_set(['firewall', 'ipv6', 'name', name, 'rule', '18', 'destination', 'port', '5060'])
        self.cli_set(['firewall', 'ipv6', 'name', name, 'rule', '18', 'set', 'dscp', '46'])
        self.cli_set(['firewall', 'ipv6', 'name', name, 'rule', '19', 'action', 'accept'])
        self.cli_set(['firewall', 'ipv6', 'name', name, 'rule', '19', 'connection-mark', '555'])
        self.cli_set(['firewall', 'ipv6', 'name', name, 'rule', '20', 'action', 'accept'])
        self.cli_set(['firewall', 'ipv6', 'name', name, 'rule', '20', 'connection-status', 'nat', 'destination'])
        self.cli_set(['firewall', 'ipv6', 'name', name, 'rule', '21', 'action', 'accept'])
        self.cli_set(['firewall', 'ipv6', 'name', name, 'rule', '21', 'conntrack-helper', 'ftp'])
        self.cli_set(['firewall', 'ipv6', 'name', name, 'rule', '22', 'action', 'accept'])
        self.cli_set(['firewall', 'ipv6', 'name', name, 'rule', '22', 'protocol', 'tcp'])
        self.cli_set(['firewall', 'ipv6', 'name', name, 'rule', '22', 'tcp', 'flags', 'syn'])
        self.cli_set(['firewall', 'ipv6', 'name', name, 'rule', '22', 'tcp', 'mss', '501-1460'])
        self.cli_set(['firewall', 'ipv6', 'name', name, 'rule', '23', 'action', 'accept'])
        self.cli_set(['firewall', 'ipv6', 'name', name, 'rule', '23', 'packet-type', 'multicast'])
        self.cli_set(['firewall', 'ipv6', 'name', name, 'rule', '24', 'action', 'accept'])
        self.cli_set(['firewall', 'ipv6', 'name', name, 'rule', '24', 'fragment', 'match-frag'])

        self.cli_set(['firewall', 'ipv6', 'input', 'filter', 'rule', '10', 'action', 'synproxy'])
        self.cli_set(['firewall', 'ipv6', 'input', 'filter', 'rule', '10', 'protocol', 'tcp'])
        self.cli_set(['firewall', 'ipv6', 'input', 'filter', 'rule', '10', 'destination', 'port', '8080'])
        self.cli_set(['firewall', 'ipv6', 'input', 'filter', 'rule', '10', 'synproxy', 'tcp', 'mss', '1460'])
        self.cli_set(['firewall', 'ipv6', 'input', 'filter', 'rule', '10', 'synproxy', 'tcp', 'window-scale', '7'])

        self.cli_set(['firewall', 'ipv6', 'forward', 'filter', 'default-action', 'accept'])
        self.cli_set(['firewall', 'ipv6', 'forward', 'filter', 'default-log'])
        self.cli_set(['firewall', 'ipv6', 'forward', 'filter', 'rule', '2', 'action', 'reject'])
        self.cli_set(['firewall', 'ipv6', 'forward', 'filter', 'rule', '2', 'protocol', 'tcp_udp'])
        self.cli_set(['firewall', 'ipv6', 'forward', 'filter', 'rule', '2', 'destination', 'port', '8888'])
        self.cli_set(['firewall', 'ipv6', 'forward', 'filter', 'rule', '2', 'inbound-interface', 'name', interface])

        self.cli_set(['firewall', 'ipv6', 'input', 'filter', 'rule', '3', 'action', 'accept'])
        self.cli_set(['firewall', 'ipv6', 'input', 'filter', 'rule', '3', 'protocol', 'udp'])
        self.cli_set(['firewall', 'ipv6', 'input', 'filter', 'rule', '3', 'source', 'address', '2002::1:2'])
        self.cli_set(['firewall', 'ipv6', 'input', 'filter', 'rule', '3', 'inbound-interface', 'name', interface])

        self.cli_set(['firewall', 'ipv6', 'output', 'filter', 'default-action', 'drop'])
        self.cli_set(['firewall', 'ipv6', 'output', 'filter', 'default-log'])
        self.cli_set(['firewall', 'ipv6', 'output', 'filter', 'rule', '3', 'action', 'return'])
        self.cli_set(['firewall', 'ipv6', 'output', 'filter', 'rule', '3', 'protocol', 'gre'])
        self.cli_set(['firewall', 'ipv6', 'output', 'filter', 'rule', '3', 'outbound-interface', 'name', interface])

        self.cli_set(['firewall', 'ipv6', 'output', 'raw', 'default-action', 'drop'])
        self.cli_set(['firewall', 'ipv6', 'output', 'raw', 'rule', '1', 'action', 'notrack'])
        self.cli_set(['firewall', 'ipv6', 'output', 'raw', 'rule', '1', 'protocol', 'udp'])

        self.cli_set(['firewall', 'ipv6', 'prerouting', 'raw', 'rule', '1', 'action', 'drop'])
        self.cli_set(['firewall', 'ipv6', 'prerouting', 'raw', 'rule', '1', 'protocol', 'tcp'])
        self.cli_set(['firewall', 'ipv6', 'prerouting', 'raw', 'rule', '1', 'destination', 'port', '23'])
        self.cli_set(['firewall', 'ipv6', 'prerouting', 'raw', 'rule', '1', 'set', 'hop-limit', '79'])

        self.cli_commit()

        nftables_search = [
            ['chain VYOS_IPV6_FORWARD_filter'],
            ['type filter hook forward priority filter; policy accept;'],
            ['meta l4proto { tcp, udp }', 'th dport 8888', f'iifname "{interface}"', 'reject'],
            ['log prefix "[ipv6-FWD-filter-default-A]"','FWD-filter default-action accept', 'accept'],
            ['chain VYOS_IPV6_INPUT_filter'],
            ['type filter hook input priority filter; policy accept;'],
            ['meta l4proto udp', 'ip6 saddr 2002::1:2', f'iifname "{interface}"', 'accept'],
            ['INP-filter default-action accept', 'accept'],
            ['chain VYOS_IPV6_OUTPUT_filter'],
            ['type filter hook output priority filter; policy accept;'],
            ['meta l4proto gre', f'oifname "{interface}"', 'return'],
            ['log prefix "[ipv6-OUT-filter-default-D]"','OUT-filter default-action drop', 'drop'],
            ['chain VYOS_IPV6_OUTPUT_raw'],
            ['type filter hook output priority raw; policy accept;'],
            ['udp', 'notrack'],
            ['OUT-raw default-action drop', 'drop'],
            ['chain VYOS_IPV6_PREROUTING_raw'],
            ['type filter hook prerouting priority raw; policy accept;'],
            ['tcp dport 23', 'ip6 hoplimit set 79', 'drop'],
            ['PRE-raw default-action accept', 'accept'],
            ['exthdr frag exists', 'meta mark set meta mark | 0x80000000', 'return'],
            ['chain VYOS_FRAG6_UNMARK_FWD'],
            ['tcp dport 8080', 'ct state invalid,untracked', 'synproxy mss 1460 wscale 7'],
            [f'chain NAME6_{name}'],
            ['saddr 2002::1-2002::10', 'daddr 2002::1:1', 'log prefix "[ipv6-NAM-v6-smoketest-1-A]" log level crit', 'accept'],
            [f'"NAM-{name} default-action drop"', f'log prefix "[ipv6-NAM-{name}-default-D]"', 'drop'],
            ['set N6_smoketest_net6b'],
            ['elements = { 2001:db8:10::/64,'],
            ['set A6_smoketest_addr6b'],
            ['elements = { 2001:db8::1-2001:db8::2 }'],
            ['icmpv6 type echo-request', 'accept', f'ipv6-NAM-{name}-10'],
            ['icmpv6 type destination-unreachable', 'icmpv6 code port-unreachable', 'accept', f'ipv6-NAM-{name}-11'],
            ['ip6 hoplimit 255', 'accept', f'ipv6-NAM-{name}-12'],
            ['ip6 hoplimit > 100', 'accept', f'ipv6-NAM-{name}-13'],
            ['ip6 hoplimit < 3', 'accept', f'ipv6-NAM-{name}-14'],
            ['ip6 saddr @N6_smoketest_net6b', 'accept', f'ipv6-NAM-{name}-15'],
            ['ip6 daddr @A6_smoketest_addr6b', 'accept', f'ipv6-NAM-{name}-16'],
            [f'add @RECENT6_NAM_{name}_17', '{ ip6 saddr limit rate over 10/minute burst 10 packets }', 'drop'],
            ['udp dport 5060', 'ip6 dscp set ef', 'accept', f'ipv6-NAM-{name}-18'],
            ['ct mark 0x0000022b', 'accept', f'ipv6-NAM-{name}-19'],
            ['ct status dnat', 'accept', f'ipv6-NAM-{name}-20'],
            ['ct helper "ftp"', 'accept', f'ipv6-NAM-{name}-21'],
            ['tcp flags & syn == syn', 'tcp option maxseg size 501-1460', 'accept', f'ipv6-NAM-{name}-22'],
            ['meta pkttype multicast', 'accept', f'ipv6-NAM-{name}-23'],
            ['meta mark 0x80000000/1', 'accept', f'ipv6-NAM-{name}-24'],
            ['jump VYOS_STATE_POLICY6'],
            ['chain VYOS_STATE_POLICY6'],
            ['ct state established', 'accept'],
            ['ct state invalid', 'drop'],
            ['ct state related', 'accept']
        ]

        self.verify_nftables(nftables_search, 'ip6 vyos_filter')

    def test_ipv6_time_weekdays(self):
        name = 'v6-time-weekdays-test'
        rule_base = ['firewall', 'ipv6', 'name', name, 'rule', '10']

        self.cli_set(rule_base + ['action', 'accept'])
        self.cli_set(rule_base + ['time', 'weekdays', 'mon,friday'])

        self.cli_commit()

        nftables_search = [
            [f'chain NAME6_{name}'],
            ['meta day { "Monday", "Friday" }'],
        ]

        self.verify_nftables(nftables_search, 'ip6 vyos_filter')

        self.cli_set(rule_base + ['time', 'weekdays', 'Monday, Sat'])

        self.cli_commit()

        nftables_search = [
            [f'chain NAME6_{name}'],
            ['meta day { "Monday", "Saturday" }'],
        ]

        self.verify_nftables(nftables_search, 'ip6 vyos_filter')

        self.cli_set(rule_base + ['time', 'weekdays', '!Sat,Sun'])

        self.cli_commit()

        nftables_search = [
            [f'chain NAME6_{name}'],
            ['meta day != { "Sunday", "Saturday" }'],
        ]

        self.verify_nftables(nftables_search, 'ip6 vyos_filter')

        # '!' is only valid once, at the start of the list
        self.cli_set(rule_base + ['time', 'weekdays', 'Mon,!Tue'])
        with self.assertRaises(ConfigSessionError):
            self.cli_commit()

    def test_ipv6_advanced(self):
        name = 'v6-smoke-adv'

        self.cli_set(['firewall', 'ipv6', 'name', name, 'default-action', 'drop'])
        self.cli_set(['firewall', 'ipv6', 'name', name, 'default-log'])

        self.cli_set(['firewall', 'ipv6', 'name', name, 'rule', '3', 'action', 'accept'])
        self.cli_set(['firewall', 'ipv6', 'name', name, 'rule', '3', 'packet-length', '65'])
        self.cli_set(['firewall', 'ipv6', 'name', name, 'rule', '3', 'packet-length', '513'])
        self.cli_set(['firewall', 'ipv6', 'name', name, 'rule', '3', 'packet-length', '1025'])
        self.cli_set(['firewall', 'ipv6', 'name', name, 'rule', '3', 'dscp', '18'])
        self.cli_set(['firewall', 'ipv6', 'name', name, 'rule', '3', 'dscp', '53'])

        self.cli_set(['firewall', 'ipv6', 'forward', 'filter', 'rule', '4', 'action', 'accept'])
        self.cli_set(['firewall', 'ipv6', 'forward', 'filter', 'rule', '4', 'packet-length', '1-1999'])
        self.cli_set(['firewall', 'ipv6', 'forward', 'filter', 'rule', '4', 'packet-length-exclude', '60000-65535'])
        self.cli_set(['firewall', 'ipv6', 'forward', 'filter', 'rule', '4', 'dscp', '4-14'])
        self.cli_set(['firewall', 'ipv6', 'forward', 'filter', 'rule', '4', 'dscp-exclude', '31-35'])

        self.cli_set(['firewall', 'ipv6', 'input', 'filter', 'default-action', 'accept'])
        self.cli_set(['firewall', 'ipv6', 'input', 'filter', 'rule', '1', 'source', 'address', '2001:db8::/64'])
        self.cli_set(['firewall', 'ipv6', 'input', 'filter', 'rule', '1', 'mark', '!6655-7766'])
        self.cli_set(['firewall', 'ipv6', 'input', 'filter', 'rule', '1', 'action', 'jump'])
        self.cli_set(['firewall', 'ipv6', 'input', 'filter', 'rule', '1', 'jump-target', name])

        self.cli_commit()

        nftables_search = [
            ['chain VYOS_IPV6_FORWARD_filter'],
            ['type filter hook forward priority filter; policy accept;'],
            ['ip6 length 1-1999', 'ip6 length != 60000-65535', 'ip6 dscp 0x04-0x0e', 'ip6 dscp != 0x1f-0x23', 'accept'],
            ['chain VYOS_IPV6_INPUT_filter'],
            ['type filter hook input priority filter; policy accept;'],
            ['ip6 saddr 2001:db8::/64', 'meta mark & 0x7fffffff != 0x000019ff-0x00001e56', f'jump NAME6_{name}'],
            [f'chain NAME6_{name}'],
            ['ip6 length { 65, 513, 1025 }', 'ip6 dscp { af21, 0x35 }', 'accept'],
            [f'log prefix "[ipv6-NAM-{name}-default-D]"', 'drop']
        ]

        self.verify_nftables(nftables_search, 'ip6 vyos_filter')

    def test_ipv6_mask(self):
        name = 'v6-smoketest-mask'

        self.cli_set(['firewall', 'group', 'ipv6-address-group', 'mask_group', 'address', '::beef'])

        self.cli_set(['firewall', 'ipv6', 'name', name, 'default-action', 'drop'])
        self.cli_set(['firewall', 'ipv6', 'name', name, 'default-log'])

        self.cli_set(['firewall', 'ipv6', 'name', name, 'rule', '1', 'action', 'drop'])
        self.cli_set(['firewall', 'ipv6', 'name', name, 'rule', '1', 'destination', 'address', '::1111:2222:3333:4444'])
        self.cli_set(['firewall', 'ipv6', 'name', name, 'rule', '1', 'destination', 'address-mask', '::ffff:ffff:ffff:ffff'])

        self.cli_set(['firewall', 'ipv6', 'name', name, 'rule', '2', 'action', 'accept'])
        self.cli_set(['firewall', 'ipv6', 'name', name, 'rule', '2', 'source', 'address', '!::aaaa:bbbb:cccc:dddd'])
        self.cli_set(['firewall', 'ipv6', 'name', name, 'rule', '2', 'source', 'address-mask', '::ffff:ffff:ffff:ffff'])

        self.cli_set(['firewall', 'ipv6', 'name', name, 'rule', '3', 'action', 'drop'])
        self.cli_set(['firewall', 'ipv6', 'name', name, 'rule', '3', 'source', 'group', 'address-group', 'mask_group'])
        self.cli_set(['firewall', 'ipv6', 'name', name, 'rule', '3', 'source', 'address-mask', '::ffff:ffff:ffff:ffff'])

        self.cli_commit()

        nftables_search = [
            ['daddr & ::ffff:ffff:ffff:ffff == ::1111:2222:3333:4444'],
            ['saddr & ::ffff:ffff:ffff:ffff != ::aaaa:bbbb:cccc:dddd'],
            ['saddr & ::ffff:ffff:ffff:ffff == @A6_mask_group']
        ]

        self.verify_nftables(nftables_search, 'ip6 vyos_filter')

    def test_ipv6_dynamic_groups(self):
        group01 = 'knock01'
        group02 = 'allowed'
        group03 = 'restricted'

        self.cli_set(['firewall', 'group', 'dynamic-group', 'ipv6-address-group', group01])
        self.cli_set(['firewall', 'group', 'dynamic-group', 'ipv6-address-group', group02])
        self.cli_set(['firewall', 'group', 'dynamic-group', 'ipv6-address-group', group03])

        self.cli_set(['firewall', 'ipv6', 'input', 'filter', 'rule', '10', 'action', 'drop'])
        self.cli_set(['firewall', 'ipv6', 'input', 'filter', 'rule', '10', 'protocol', 'tcp'])
        self.cli_set(['firewall', 'ipv6', 'input', 'filter', 'rule', '10', 'destination', 'port', '5151'])
        self.cli_set(['firewall', 'ipv6', 'input', 'filter', 'rule', '10', 'add-address-to-group', 'source-address', 'address-group', group01])
        self.cli_set(['firewall', 'ipv6', 'input', 'filter', 'rule', '10', 'add-address-to-group', 'source-address', 'timeout', '30s'])

        self.cli_set(['firewall', 'ipv6', 'input', 'filter', 'rule', '20', 'action', 'drop'])
        self.cli_set(['firewall', 'ipv6', 'input', 'filter', 'rule', '20', 'protocol', 'tcp'])
        self.cli_set(['firewall', 'ipv6', 'input', 'filter', 'rule', '20', 'destination', 'port', '7272'])
        self.cli_set(['firewall', 'ipv6', 'input', 'filter', 'rule', '20', 'source', 'group', 'dynamic-address-group', group01])
        self.cli_set(['firewall', 'ipv6', 'input', 'filter', 'rule', '20', 'add-address-to-group', 'source-address', 'address-group', group02])
        self.cli_set(['firewall', 'ipv6', 'input', 'filter', 'rule', '20', 'add-address-to-group', 'source-address', 'timeout', '5m'])

        self.cli_set(['firewall', 'ipv6', 'input', 'filter', 'rule', '30', 'action', 'accept'])
        self.cli_set(['firewall', 'ipv6', 'input', 'filter', 'rule', '30', 'protocol', 'tcp'])
        self.cli_set(['firewall', 'ipv6', 'input', 'filter', 'rule', '30', 'destination', 'port', '22'])
        self.cli_set(['firewall', 'ipv6', 'input', 'filter', 'rule', '30', 'source', 'group', 'dynamic-address-group', group02])

        self.cli_set(['firewall', 'ipv6', 'forward', 'filter', 'rule', '40', 'action', 'drop'])
        self.cli_set(['firewall', 'ipv6', 'forward', 'filter', 'rule', '40', 'protocol', 'tcp'])
        self.cli_set(['firewall', 'ipv6', 'forward', 'filter', 'rule', '40', 'destination', 'port', '6667'])
        self.cli_set(['firewall', 'ipv6', 'forward', 'filter', 'rule', '40', 'add-address-to-group', 'destination-address', 'address-group', group03])

        self.cli_commit()

        nftables_search = [
            [f'DA6_{group01}'],
            [f'DA6_{group02}'],
            [f'DA6_{group03}'],
            ['type ipv6_addr'],
            ['flags dynamic,timeout'],
            ['chain VYOS_IPV6_INPUT_filter {'],
            ['type filter hook input priority filter', 'policy accept'],
            ['tcp dport 5151', f'update @DA6_{group01}', '{ ip6 saddr timeout 30s }', 'drop'],
            ['tcp dport 7272', f'ip6 saddr @DA6_{group01}', f'update @DA6_{group02}', '{ ip6 saddr timeout 5m }', 'drop'],
            ['tcp dport 22', f'ip6 saddr @DA6_{group02}', 'accept'],
            ['chain VYOS_IPV6_FORWARD_filter {'],
            ['tcp dport 6667', f'update @DA6_{group03}', '{ ip6 daddr }', 'drop'],
        ]

        self.verify_nftables(nftables_search, 'ip6 vyos_filter')

    def test_ipv4_global_state(self):
        self.cli_set(['firewall', 'flowtable', 'smoketest', 'interface', 'eth0'])
        self.cli_set(['firewall', 'flowtable', 'smoketest', 'offload', 'software'])

        self.cli_set(['firewall', 'global-options', 'state-policy', 'offload', 'offload-target', 'smoketest'])
        self.cli_set(['firewall', 'global-options', 'state-policy', 'established', 'action', 'accept'])
        self.cli_set(['firewall', 'global-options', 'state-policy', 'related', 'action', 'accept'])
        self.cli_set(['firewall', 'global-options', 'state-policy', 'invalid', 'action', 'drop'])

        self.cli_commit()

        nftables_search = [
            ['jump VYOS_STATE_POLICY'],
            ['chain VYOS_STATE_POLICY'],
            ['jump VYOS_STATE_POLICY_FORWARD'],
            ['chain VYOS_STATE_POLICY_FORWARD'],
            ['flow add @VYOS_FLOWTABLE_smoketest'],
            ['ct state established', 'accept'],
            ['ct state invalid', 'drop'],
            ['ct state related', 'accept']
        ]

        self.verify_nftables(nftables_search, 'ip vyos_filter')

        # T7148 - Ensure bridge rule reject -> drop
        self.cli_set(['firewall', 'global-options', 'state-policy', 'invalid', 'action', 'reject'])
        self.cli_commit()

        self.verify_nftables([['ct state invalid', 'reject']], 'ip vyos_filter')
        self.verify_nftables([['ct state invalid', 'drop']], 'bridge vyos_filter')

        # Check conntrack is enabled from state-policy
        self.verify_nftables_chain([['accept']], 'ip vyos_conntrack', 'FW_CONNTRACK')
        self.verify_nftables_chain([['accept']], 'ip6 vyos_conntrack', 'FW_CONNTRACK')

    def test_ipv4_state_and_status_rules(self):
        name = 'smoketest-state'

        self.cli_set(['firewall', 'ipv4', 'name', name, 'default-action', 'drop'])
        self.cli_set(['firewall', 'ipv4', 'name', name, 'rule', '1', 'action', 'accept'])
        self.cli_set(['firewall', 'ipv4', 'name', name, 'rule', '1', 'state', 'established'])
        self.cli_set(['firewall', 'ipv4', 'name', name, 'rule', '1', 'state', 'related'])
        self.cli_set(['firewall', 'ipv4', 'name', name, 'rule', '2', 'action', 'reject'])
        self.cli_set(['firewall', 'ipv4', 'name', name, 'rule', '2', 'state', 'invalid'])
        self.cli_set(['firewall', 'ipv4', 'name', name, 'rule', '3', 'action', 'accept'])
        self.cli_set(['firewall', 'ipv4', 'name', name, 'rule', '3', 'state', 'new'])
        self.cli_set(['firewall', 'ipv4', 'name', name, 'rule', '3', 'connection-status', 'nat', 'destination'])
        self.cli_set(['firewall', 'ipv4', 'name', name, 'rule', '4', 'action', 'accept'])
        self.cli_set(['firewall', 'ipv4', 'name', name, 'rule', '4', 'state', 'new'])
        self.cli_set(['firewall', 'ipv4', 'name', name, 'rule', '4', 'state', 'established'])
        self.cli_set(['firewall', 'ipv4', 'name', name, 'rule', '4', 'connection-status', 'nat', 'source'])
        self.cli_set(['firewall', 'ipv4', 'name', name, 'rule', '5', 'action', 'accept'])
        self.cli_set(['firewall', 'ipv4', 'name', name, 'rule', '5', 'state', 'related'])
        self.cli_set(['firewall', 'ipv4', 'name', name, 'rule', '5', 'conntrack-helper', 'ftp'])
        self.cli_set(['firewall', 'ipv4', 'name', name, 'rule', '5', 'conntrack-helper', 'pptp'])

        self.cli_commit()

        nftables_search = [
            ['ct state { established, related }', 'accept'],
            ['ct state invalid', 'reject'],
            ['ct state new', 'ct status dnat', 'accept'],
            ['ct state { established, new }', 'ct status snat', 'accept'],
            ['ct state related', 'ct helper { "ftp", "pptp" }', 'accept'],
            ['drop', f'comment "NAM-{name} default-action drop"']
        ]

        self.verify_nftables(nftables_search, 'ip vyos_filter')

        # Check conntrack
        self.verify_nftables_chain([['accept']], 'ip vyos_conntrack', 'FW_CONNTRACK')
        self.verify_nftables_chain([['return']], 'ip6 vyos_conntrack', 'FW_CONNTRACK')

    def test_bridge_firewall(self):
        name = 'smoketest'
        interface_in = 'eth0'
        mac_address = '00:53:00:00:00:01'
        vlan_id = '12'
        vlan_prior = '3'

        # Check bridge-nf-call-iptables default value: 0
        self.assertEqual(get_sysctl('net.bridge.bridge-nf-call-iptables'), '0')
        self.assertEqual(get_sysctl('net.bridge.bridge-nf-call-ip6tables'), '0')

        self.cli_set(['firewall', 'group', 'ipv6-address-group', 'AGV6', 'address', '2001:db1::1'])
        self.cli_set(['firewall', 'global-options', 'state-policy', 'established', 'action', 'accept'])
        self.cli_set(['firewall', 'global-options', 'apply-to-bridged-traffic', 'ipv4'])
        self.cli_set(['firewall', 'global-options', 'apply-to-bridged-traffic', 'accept-invalid', 'ethernet-type', 'dhcp'])
        self.cli_set(['firewall', 'global-options', 'apply-to-bridged-traffic', 'accept-invalid', 'ethernet-type', 'arp'])
        self.cli_set(['firewall', 'global-options', 'apply-to-bridged-traffic', 'accept-invalid', 'ethernet-type', 'pppoe'])
        self.cli_set(['firewall', 'global-options', 'apply-to-bridged-traffic', 'accept-invalid', 'ethernet-type', 'pppoe-discovery'])
        self.cli_set(['firewall', 'global-options', 'apply-to-bridged-traffic', 'accept-invalid', 'ethernet-type', '802.1q'])
        self.cli_set(['firewall', 'global-options', 'apply-to-bridged-traffic', 'accept-invalid', 'ethernet-type', '802.1ad'])
        self.cli_set(['firewall', 'global-options', 'apply-to-bridged-traffic', 'accept-invalid', 'ethernet-type', 'wol'])

        self.cli_set(['firewall', 'bridge', 'name', name, 'default-action', 'accept'])
        self.cli_set(['firewall', 'bridge', 'name', name, 'default-log'])
        self.cli_set(['firewall', 'bridge', 'name', name, 'rule', '1', 'action', 'accept'])
        self.cli_set(['firewall', 'bridge', 'name', name, 'rule', '1', 'source', 'mac-address', mac_address])
        self.cli_set(['firewall', 'bridge', 'name', name, 'rule', '1', 'inbound-interface', 'name', interface_in])
        self.cli_set(['firewall', 'bridge', 'name', name, 'rule', '1', 'log'])
        self.cli_set(['firewall', 'bridge', 'name', name, 'rule', '1', 'log-options', 'level', 'crit'])

        self.cli_set(['firewall', 'bridge', 'forward', 'filter', 'default-action', 'drop'])
        self.cli_set(['firewall', 'bridge', 'forward', 'filter', 'default-log'])
        self.cli_set(['firewall', 'bridge', 'forward', 'filter', 'rule', '1', 'action', 'accept'])
        self.cli_set(['firewall', 'bridge', 'forward', 'filter', 'rule', '1', 'vlan', 'id', vlan_id])
        self.cli_set(['firewall', 'bridge', 'forward', 'filter', 'rule', '1', 'vlan', 'ethernet-type', 'ipv4'])
        self.cli_set(['firewall', 'bridge', 'forward', 'filter', 'rule', '1', 'set', 'connection-mark', '123123'])

        self.cli_set(['firewall', 'bridge', 'forward', 'filter', 'rule', '2', 'action', 'jump'])
        self.cli_set(['firewall', 'bridge', 'forward', 'filter', 'rule', '2', 'jump-target', name])
        self.cli_set(['firewall', 'bridge', 'forward', 'filter', 'rule', '2', 'vlan', 'priority', vlan_prior])
        self.cli_set(['firewall', 'bridge', 'forward', 'filter', 'rule', '2', 'set', 'ttl', '128'])

        self.cli_set(['firewall', 'bridge', 'input', 'filter', 'rule', '1', 'action', 'accept'])
        self.cli_set(['firewall', 'bridge', 'input', 'filter', 'rule', '1', 'inbound-interface', 'name', interface_in])
        self.cli_set(['firewall', 'bridge', 'input', 'filter', 'rule', '1', 'source', 'address', '192.0.2.2'])
        self.cli_set(['firewall', 'bridge', 'input', 'filter', 'rule', '1', 'state', 'new'])

        self.cli_set(['firewall', 'bridge', 'prerouting', 'filter', 'rule', '1', 'action', 'notrack'])
        self.cli_set(['firewall', 'bridge', 'prerouting', 'filter', 'rule', '1', 'destination', 'group', 'ipv6-address-group', 'AGV6'])
        self.cli_set(['firewall', 'bridge', 'prerouting', 'filter', 'rule', '2', 'ethernet-type', 'arp'])
        self.cli_set(['firewall', 'bridge', 'prerouting', 'filter', 'rule', '2', 'action', 'accept'])

        self.cli_set(['firewall', 'bridge', 'input', 'filter', 'default-action', 'drop'])
        self.cli_set(['firewall', 'bridge', 'input', 'filter', 'default-log'])

        self.cli_set(['firewall', 'bridge', 'output', 'filter', 'default-action', 'drop'])
        self.cli_set(['firewall', 'bridge', 'output', 'filter', 'default-log'])
        self.cli_set(['firewall', 'bridge', 'output', 'filter', 'rule', '10', 'action', 'accept'])
        self.cli_set(['firewall', 'bridge', 'output', 'filter', 'rule', '10', 'outbound-interface', 'name', 'eth1'])
        with self.assertRaises(ConfigSessionError):
            self.cli_set(['firewall', 'bridge', 'output', 'filter', 'rule', '10', 'inbound-interface', 'name', 'eth0'])
        self.cli_set(['firewall', 'bridge', 'output', 'filter', 'rule', '11', 'action', 'drop'])
        self.cli_set(['firewall', 'bridge', 'output', 'filter', 'rule', '11', 'protocol', 'icmp'])
        self.cli_set(['firewall', 'bridge', 'output', 'filter', 'rule', '11', 'icmp', 'type-name', 'echo-reply'])

        self.cli_set(['firewall', 'bridge', 'forward', 'filter', 'rule', '10', 'action', 'accept'])
        self.cli_set(['firewall', 'bridge', 'forward', 'filter', 'rule', '10', 'protocol', 'ipv6-icmp'])
        self.cli_set(['firewall', 'bridge', 'forward', 'filter', 'rule', '10', 'icmpv6', 'type-name', 'nd-neighbor-solicit'])
        self.cli_set(['firewall', 'bridge', 'forward', 'filter', 'rule', '11', 'action', 'accept'])
        self.cli_set(['firewall', 'bridge', 'forward', 'filter', 'rule', '11', 'hop-limit', 'eq', '255'])
        self.cli_set(['firewall', 'bridge', 'forward', 'filter', 'rule', '12', 'action', 'accept'])
        self.cli_set(['firewall', 'bridge', 'forward', 'filter', 'rule', '12', 'ttl', 'eq', '1'])
        self.cli_set(['firewall', 'bridge', 'forward', 'filter', 'rule', '13', 'action', 'accept'])
        self.cli_set(['firewall', 'bridge', 'forward', 'filter', 'rule', '13', 'mark', '1234'])
        self.cli_set(['firewall', 'bridge', 'forward', 'filter', 'rule', '14', 'action', 'accept'])
        self.cli_set(['firewall', 'bridge', 'forward', 'filter', 'rule', '14', 'dscp', '46'])
        self.cli_set(['firewall', 'bridge', 'forward', 'filter', 'rule', '15', 'action', 'accept'])
        self.cli_set(['firewall', 'bridge', 'forward', 'filter', 'rule', '15', 'connection-mark', '555'])
        self.cli_set(['firewall', 'bridge', 'forward', 'filter', 'rule', '16', 'action', 'accept'])
        self.cli_set(['firewall', 'bridge', 'forward', 'filter', 'rule', '16', 'protocol', 'udp'])
        self.cli_set(['firewall', 'bridge', 'forward', 'filter', 'rule', '16', 'set', 'hop-limit', '64'])
        self.cli_set(['firewall', 'bridge', 'forward', 'filter', 'rule', '17', 'action', 'jump'])
        self.cli_set(['firewall', 'bridge', 'forward', 'filter', 'rule', '17', 'jump-target', 'smoketest_jump'])

        self.cli_set(['firewall', 'bridge', 'name', 'smoketest_jump', 'default-action', 'jump'])
        self.cli_set(['firewall', 'bridge', 'name', 'smoketest_jump', 'default-jump-target', 'smoketest_target'])
        self.cli_set(['firewall', 'bridge', 'name', 'smoketest_target', 'default-action', 'accept'])

        self.cli_commit()

        nftables_search = [
            ['set A6_AGV6'],
            ['type ipv6_addr'],
            ['elements', '2001:db1::1'],
            ['chain VYOS_FORWARD_filter'],
            ['type filter hook forward priority filter; policy accept;'],
            ['jump VYOS_STATE_POLICY'],
            [f'vlan id {vlan_id}', 'vlan type ip', 'ct mark set 0x0001e0f3', 'accept'],
            [f'vlan pcp {vlan_prior}', 'ip ttl set 128', f'jump NAME_{name}'],
            ['log prefix "[bri-FWD-filter-default-D]"', 'drop', 'FWD-filter default-action drop'],
            [f'chain NAME_{name}'],
            [f'ether saddr {mac_address}', f'iifname "{interface_in}"', f'log prefix "[bri-NAM-{name}-1-A]" log level crit', 'accept'],
            ['accept', f'{name} default-action accept'],
            ['chain VYOS_INPUT_filter'],
            ['type filter hook input priority filter; policy accept;'],
            ['ct state new', 'ip saddr 192.0.2.2', f'iifname "{interface_in}"', 'accept'],
            ['chain VYOS_OUTPUT_filter'],
            ['type filter hook output priority filter; policy accept;'],
            ['ct state invalid', 'udp sport 67', 'udp dport 68', 'accept'],
            ['ct state invalid', 'ether type arp', 'accept'],
            ['ct state invalid', 'ether type 8021q', 'accept'],
            ['ct state invalid', 'ether type 8021ad', 'accept'],
            ['ct state invalid', 'ether type 0x8863', 'accept'],
            ['ct state invalid', 'ether type 0x8864', 'accept'],
            ['ct state invalid', 'ether type 0x0842', 'accept'],
            ['chain VYOS_PREROUTING_filter'],
            ['type filter hook prerouting priority filter; policy accept;'],
            ['ip6 daddr @A6_AGV6', 'notrack'],
            ['ether type arp', 'accept'],
            ['log prefix "[bri-INP-filter-default-D]"', 'INP-filter default-action drop', 'drop'],
            ['oifname "eth1"', 'accept', 'bri-OUT-filter-10'],
            ['icmp type echo-reply', 'drop', 'bri-OUT-filter-11'],
            ['log prefix "[bri-OUT-filter-default-D]"', 'OUT-filter default-action drop', 'drop'],
            ['icmpv6 type nd-neighbor-solicit', 'accept', 'bri-FWD-filter-10'],
            ['ip6 hoplimit 255', 'accept', 'bri-FWD-filter-11'],
            ['ip ttl 1', 'accept', 'bri-FWD-filter-12'],
            ['meta mark & 0x7fffffff == 0x000004d2', 'accept', 'bri-FWD-filter-13'],
            ['ip dscp ef', 'accept', 'bri-FWD-filter-14'],
            ['ct mark 0x0000022b', 'accept', 'bri-FWD-filter-15'],
            ['meta l4proto udp', 'ip6 hoplimit set 64', 'accept', 'bri-FWD-filter-16'],
            ['jump NAME_smoketest_jump', 'bri-FWD-filter-17'],
            ['jump NAME_smoketest_target', 'NAM-smoketest_jump default-action jump'],
        ]

        self.verify_nftables(nftables_search, 'bridge vyos_filter')
        ## Check bridge-nf-call-iptables is set to 1, and for ipv6 remains on default 0
        self.assertEqual(get_sysctl('net.bridge.bridge-nf-call-iptables'), '1')
        self.assertEqual(get_sysctl('net.bridge.bridge-nf-call-ip6tables'), '0')

        self.cli_set(['firewall', 'global-options', 'apply-to-bridged-traffic', 'ipv6'])
        self.cli_commit()
        self.assertEqual(get_sysctl('net.bridge.bridge-nf-call-ip6tables'), '1')

    def test_source_validation(self):
        # Strict
        self.cli_set(['firewall', 'global-options', 'source-validation', 'strict'])
        self.cli_set(['firewall', 'global-options', 'ipv6-source-validation', 'strict'])
        self.cli_commit()

        nftables_strict_search = [
            ['fib saddr . iif oif 0', 'drop']
        ]

        self.verify_nftables_chain(nftables_strict_search, 'ip raw', 'vyos_global_rpfilter')
        self.verify_nftables_chain(nftables_strict_search, 'ip6 raw', 'vyos_global_rpfilter')

        # Loose
        self.cli_set(['firewall', 'global-options', 'source-validation', 'loose'])
        self.cli_set(['firewall', 'global-options', 'ipv6-source-validation', 'loose'])
        self.cli_commit()

        nftables_loose_search = [
            ['fib saddr oif 0', 'drop']
        ]

        self.verify_nftables_chain(nftables_loose_search, 'ip raw', 'vyos_global_rpfilter')
        self.verify_nftables_chain(nftables_loose_search, 'ip6 raw', 'vyos_global_rpfilter')

        # Disable
        self.cli_set(['firewall', 'global-options', 'source-validation', 'disable'])
        self.cli_set(['firewall', 'global-options', 'ipv6-source-validation', 'disable'])
        self.cli_commit()

        nftables_disable_search = [
            ['fib saddr', 'drop']
        ]

        self.verify_nftables_chain(nftables_disable_search, 'ip raw', 'vyos_global_rpfilter', inverse=True)
        self.verify_nftables_chain(nftables_disable_search, 'ip6 raw', 'vyos_global_rpfilter', inverse=True)

    def test_sysfs(self):
        for name, conf in sysfs_config.items():
            paths = glob(conf['sysfs'])
            for path in paths:
                with open(path, 'r') as f:
                    self.assertEqual(f.read().strip(), conf['default'], msg=path)

            self.cli_set(['firewall', 'global-options', name.replace("_", "-"), conf['test_value']])

        self.cli_commit()

        for name, conf in sysfs_config.items():
            paths = glob(conf['sysfs'])
            for path in paths:
                with open(path, 'r') as f:
                    self.assertNotEqual(f.read().strip(), conf['default'], msg=path)

    def test_timeout_sysctl(self):
        timeout_config = {
            'net.netfilter.nf_conntrack_icmp_timeout' :{
                'cli'           : ['global-options', 'timeout', 'icmp'],
                'test_value'    : '180',
                'default_value' : '30',
            },
            'net.netfilter.nf_conntrack_generic_timeout' :{
                'cli'           : ['global-options', 'timeout', 'other'],
                'test_value'    : '1200',
                'default_value' : '600',
            },
            'net.netfilter.nf_conntrack_tcp_timeout_close_wait' :{
                'cli'           : ['global-options', 'timeout', 'tcp', 'close-wait'],
                'test_value'    : '30',
                'default_value' : '60',
            },
            'net.netfilter.nf_conntrack_tcp_timeout_close' :{
                'cli'           : ['global-options', 'timeout', 'tcp', 'close'],
                'test_value'    : '20',
                'default_value' : '10',
            },
            'net.netfilter.nf_conntrack_tcp_timeout_established' :{
                'cli'           : ['global-options', 'timeout', 'tcp', 'established'],
                'test_value'    : '1000',
                'default_value' : '432000',
            },
            'net.netfilter.nf_conntrack_tcp_timeout_fin_wait' :{
                'cli'           : ['global-options', 'timeout', 'tcp', 'fin-wait'],
                'test_value'    : '240',
                'default_value' : '120',
            },
            'net.netfilter.nf_conntrack_tcp_timeout_last_ack' :{
                'cli'           : ['global-options', 'timeout', 'tcp', 'last-ack'],
                'test_value'    : '300',
                'default_value' : '30',
            },
            'net.netfilter.nf_conntrack_tcp_timeout_syn_recv' :{
                'cli'           : ['global-options', 'timeout', 'tcp', 'syn-recv'],
                'test_value'    : '100',
                'default_value' : '60',
            },
            'net.netfilter.nf_conntrack_tcp_timeout_syn_sent' :{
                'cli'           : ['global-options', 'timeout', 'tcp', 'syn-sent'],
                'test_value'    : '300',
                'default_value' : '120',
            },
            'net.netfilter.nf_conntrack_tcp_timeout_time_wait' :{
                'cli'           : ['global-options', 'timeout', 'tcp', 'time-wait'],
                'test_value'    : '303',
                'default_value' : '120',
            },
            'net.netfilter.nf_conntrack_udp_timeout' :{
                'cli'           : ['global-options', 'timeout', 'udp', 'other'],
                'test_value'    : '90',
                'default_value' : '30',
            },
            'net.netfilter.nf_conntrack_udp_timeout_stream' :{
                'cli'           : ['global-options', 'timeout', 'udp', 'stream'],
                'test_value'    : '200',
                'default_value' : '180',
            },
        }

        for parameter, parameter_config in timeout_config.items():
            self.cli_set(['firewall'] + parameter_config['cli'] + [parameter_config['test_value']])

        # commit changes
        self.cli_commit()

        # validate configuration
        for parameter, parameter_config in timeout_config.items():
            tmp = parameter_config['test_value']
            self.assertEqual(get_sysctl(f'{parameter}'), tmp)

        # delete all configuration options and revert back to defaults
        self.cli_delete(['firewall', 'global-options', 'timeout'])
        self.cli_commit()

        # validate configuration
        for parameter, parameter_config in timeout_config.items():
            self.assertEqual(get_sysctl(f'{parameter}'), parameter_config['default_value'])

### Zone
    def test_zone_basic(self):
        self.cli_set(['firewall', 'ipv4', 'name', 'smoketest', 'default-action', 'drop'])
        self.cli_set(['firewall', 'ipv6', 'name', 'smoketestv6', 'default-action', 'drop'])
        self.cli_set(['firewall', 'zone', 'smoketest-eth0', 'member', 'interface', 'eth0'])
        self.cli_set(['firewall', 'zone', 'smoketest-eth0', 'from', 'smoketest-local', 'firewall', 'name', 'smoketest'])
        self.cli_set(['firewall', 'zone', 'smoketest-eth0', 'intra-zone-filtering', 'firewall', 'ipv6-name', 'smoketestv6'])
        self.cli_set(['firewall', 'zone', 'smoketest-local', 'local-zone'])
        self.cli_set(['firewall', 'zone', 'smoketest-local', 'from', 'smoketest-eth0', 'firewall', 'name', 'smoketest'])
        self.cli_set(['firewall', 'global-options', 'state-policy', 'established', 'action', 'accept'])
        self.cli_set(['firewall', 'global-options', 'state-policy', 'established', 'log'])
        self.cli_set(['firewall', 'global-options', 'state-policy', 'related', 'action', 'accept'])
        self.cli_set(['firewall', 'global-options', 'state-policy', 'related', 'log'])
        self.cli_set(['firewall', 'global-options', 'state-policy', 'related', 'log-level', 'debug'])
        self.cli_set(['firewall', 'global-options', 'state-policy', 'invalid', 'action', 'drop'])
        self.cli_set(['firewall', 'global-options', 'state-policy', 'invalid', 'log'])

        # Test error on offload from local zone
        self.cli_set(['firewall', 'flowtable', 'smoketest', 'interface', 'eth0'])
        self.cli_set(['firewall', 'flowtable', 'smoketest', 'offload', 'software'])
        self.cli_set(['firewall', 'ipv4', 'name', 'smoketest', 'rule', '1', 'action', 'offload'])
        self.cli_set(['firewall', 'ipv4', 'name', 'smoketest', 'rule', '1', 'offload-target', 'smoketest'])
        self.cli_set(['firewall', 'ipv4', 'name', 'smoketest', 'rule', '1', 'state', 'established'])
        self.cli_set(['firewall', 'ipv4', 'name', 'smoketest', 'rule', '1', 'state', 'related'])

        with self.assertRaises(ConfigSessionError):
            self.cli_commit()

        self.cli_delete(['firewall', 'flowtable', 'smoketest'])
        self.cli_delete(['firewall', 'ipv4', 'name', 'smoketest', 'rule', '1'])

        self.cli_commit()

        nftables_search = [
            ['chain VYOS_ZONE_FORWARD'],
            ['type filter hook forward priority filter + 1'],
            ['chain VYOS_ZONE_OUTPUT'],
            ['type filter hook output priority filter + 1'],
            ['chain VYOS_ZONE_LOCAL'],
            ['type filter hook input priority filter + 1'],
            ['chain VZONE_smoketest-eth0'],
            ['chain VZONE_smoketest-local_IN'],
            ['chain VZONE_smoketest-local_OUT'],
            ['oifname "eth0"', 'jump VZONE_smoketest-eth0'],
            ['jump VZONE_smoketest-local_IN'],
            ['jump VZONE_smoketest-local_OUT'],
            ['iifname "eth0"', 'jump NAME_smoketest'],
            ['oifname "eth0"', 'jump NAME_smoketest'],
            ['jump VYOS_STATE_POLICY'],
            ['chain VYOS_STATE_POLICY'],
            ['ct state established', 'log prefix "[STATE-POLICY-EST-A]"', 'accept'],
            ['ct state invalid', 'log prefix "[STATE-POLICY-INV-D]"', 'drop'],
            ['ct state related', 'log prefix "[STATE-POLICY-REL-A]" level debug', 'accept']
        ]

        nftables_search_v6 = [
            ['chain VYOS_ZONE_FORWARD'],
            ['type filter hook forward priority filter + 1'],
            ['chain VYOS_ZONE_OUTPUT'],
            ['type filter hook output priority filter + 1'],
            ['chain VYOS_ZONE_LOCAL'],
            ['type filter hook input priority filter + 1'],
            ['chain VZONE_smoketest-eth0'],
            ['chain VZONE_smoketest-local_IN'],
            ['chain VZONE_smoketest-local_OUT'],
            ['oifname "eth0"', 'jump VZONE_smoketest-eth0'],
            ['jump VZONE_smoketest-local_IN'],
            ['jump VZONE_smoketest-local_OUT'],
            ['iifname "eth0"', 'jump NAME6_smoketestv6'],
            ['jump VYOS_STATE_POLICY6'],
            ['chain VYOS_STATE_POLICY6'],
            ['ct state established', 'log prefix "[STATE-POLICY-EST-A]"', 'accept'],
            ['ct state invalid', 'log prefix "[STATE-POLICY-INV-D]"', 'drop'],
            ['ct state related', 'log prefix "[STATE-POLICY-REL-A]" level debug', 'accept']
        ]

        self.verify_nftables(nftables_search, 'ip vyos_filter')
        self.verify_nftables(nftables_search_v6, 'ip6 vyos_filter')

    def test_zone_with_default_firewall(self):
        self.cli_set(['firewall', 'ipv4', 'name', 'smoketest', 'default-action', 'drop'])
        self.cli_set(['firewall', 'ipv4', 'name', 'smoketest-default', 'default-action', 'drop'])
        self.cli_set(['firewall', 'zone', 'smoketest-eth0', 'member', 'interface', 'eth0'])
        self.cli_set(['firewall', 'zone', 'smoketest-eth0', 'from', 'smoketest-eth1', 'firewall', 'name', 'smoketest'])
        self.cli_set(['firewall', 'zone', 'smoketest-eth0', 'from', 'smoketest-local', 'firewall', 'name', 'smoketest'])
        self.cli_set(['firewall', 'zone', 'smoketest-eth0', 'default-firewall', 'name', 'smoketest-default'])
        self.cli_set(['firewall', 'zone', 'smoketest-eth1', 'member', 'interface', 'eth1'])
        self.cli_set(['firewall', 'zone', 'smoketest-eth1', 'default-firewall', 'name', 'smoketest-default'])
        self.cli_set(['firewall', 'zone', 'smoketest-eth2', 'member', 'interface', 'eth2'])
        self.cli_set(['firewall', 'zone', 'smoketest-local', 'local-zone'])
        self.cli_set(['firewall', 'zone', 'smoketest-local', 'from', 'smoketest-eth0', 'firewall', 'name', 'smoketest'])
        self.cli_set(['firewall', 'zone', 'smoketest-local', 'default-firewall', 'name', 'smoketest-default'])

        self.cli_set(['firewall', 'ipv6', 'name', 'smoketest6-default', 'default-action', 'drop'])
        self.cli_set(['firewall', 'zone', 'smoketest-eth1', 'default-firewall', 'ipv6-name', 'smoketest6-default'])
        self.cli_set(['firewall', 'zone', 'smoketest-eth0', 'intra-zone-filtering', 'firewall', 'name', 'smoketest'])
        self.cli_set(['firewall', 'zone', 'smoketest-eth2', 'intra-zone-filtering', 'action', 'drop'])
        self.cli_set(['firewall', 'zone', 'smoketest-eth2', 'default-log'])
        self.cli_commit()

        smoketest_eth0_search = [
            ['iifname "eth1"', 'jump NAME_smoketest'],
            ['iifname "eth0"', 'jump NAME_smoketest'],
            ['jump NAME_smoketest-default']
        ]
        self.verify_nftables_chain_exists('ip vyos_filter', 'VZONE_smoketest-eth0')
        self.verify_nftables_chain(smoketest_eth0_search, 'ip vyos_filter', 'VZONE_smoketest-eth0')

        smoketest_eth1_search = [
            ['jump NAME_smoketest-default']
        ]
        self.verify_nftables_chain_exists('ip vyos_filter', 'VZONE_smoketest-eth1')
        self.verify_nftables_chain(smoketest_eth1_search, 'ip vyos_filter', 'VZONE_smoketest-eth1')

        self.verify_nftables_chain_exists('ip vyos_filter', 'VZONE_smoketest-eth2')
        smoketest_eth2_search = [
            ['iifname "eth2"', 'drop'],
            # the family is missing from the zone log prefix, match only the stable part
            ['log prefix', '-zone_smoketest-eth2-default-D]', 'drop'],
        ]
        self.verify_nftables_chain(smoketest_eth2_search, 'ip vyos_filter', 'VZONE_smoketest-eth2')

        self.verify_nftables_chain([['jump NAME6_smoketest6-default']], 'ip6 vyos_filter', 'VZONE_smoketest-eth1')

        smoketest_local_in_search = [
            ['iifname "eth0"', 'jump NAME_smoketest'],
            ['jump NAME_smoketest-default'],
        ]
        self.verify_nftables_chain_exists('ip vyos_filter', 'VZONE_smoketest-local_IN')
        self.verify_nftables_chain(smoketest_local_in_search, 'ip vyos_filter', 'VZONE_smoketest-local_IN')

        smoketest_local_out_search = [
            ['oifname "eth0"', 'jump NAME_smoketest'],
            ['oifname "eth1"', 'jump NAME_smoketest-default']
        ]
        self.verify_nftables_chain_exists('ip vyos_filter', 'VZONE_smoketest-local_OUT')
        self.verify_nftables_chain(smoketest_local_out_search, 'ip vyos_filter', 'VZONE_smoketest-local_OUT')

    def test_zone_with_vrf(self):
        self.cli_set(['firewall', 'ipv4', 'name', 'ZONE1-to-LOCAL', 'default-action', 'accept'])
        self.cli_set(['firewall', 'ipv4', 'name', 'ZONE2_to_ZONE1', 'default-action', 'continue'])
        self.cli_set(['firewall', 'ipv6', 'name', 'LOCAL_to_ZONE2_v6', 'default-action', 'drop'])
        self.cli_set(['firewall', 'zone', 'LOCAL', 'from', 'ZONE1', 'firewall', 'name', 'ZONE1-to-LOCAL'])
        self.cli_set(['firewall', 'zone', 'LOCAL', 'local-zone'])
        self.cli_set(['firewall', 'zone', 'ZONE1', 'from', 'ZONE2', 'firewall', 'name', 'ZONE2_to_ZONE1'])
        self.cli_set(['firewall', 'zone', 'ZONE1', 'member', 'interface', 'eth1'])
        self.cli_set(['firewall', 'zone', 'ZONE1', 'member', 'interface', 'eth2'])
        self.cli_set(['firewall', 'zone', 'ZONE1', 'member', 'vrf', 'VRF-1'])
        self.cli_set(['firewall', 'zone', 'ZONE2', 'from', 'LOCAL', 'firewall', 'ipv6-name', 'LOCAL_to_ZONE2_v6'])
        self.cli_set(['firewall', 'zone', 'ZONE2', 'member', 'interface', 'vtun66'])
        self.cli_set(['firewall', 'zone', 'ZONE2', 'member', 'vrf', 'VRF-2'])

        self.cli_set(['vrf', 'name', 'VRF-1', 'table', '101'])
        self.cli_set(['vrf', 'name', 'VRF-2', 'table', '102'])
        self.cli_set(['interfaces', 'ethernet', 'eth0', 'vrf', 'VRF-1'])
        self.cli_set(['interfaces', 'ethernet', 'eth0', 'vif', '10', 'vrf', 'VRF-1'])
        self.cli_set(['interfaces', 'ethernet', 'eth3', 'vif-s', '10', 'vrf', 'VRF-1'])
        self.cli_set(['interfaces', 'ethernet', 'eth3', 'vif-s', '20', 'vif-c', '30', 'vrf', 'VRF-1'])
        self.cli_set(['interfaces', 'vti', 'vti1', 'vrf', 'VRF-1'])
        self.cli_set(['interfaces', 'vti', 'vti2', 'vrf', 'VRF-2'])

        # commit the config
        self.cli_commit()

        nftables_search = [
            ['chain NAME_ZONE1-to-LOCAL'],
            ['counter', 'accept', 'comment "NAM-ZONE1-to-LOCAL default-action accept"'],
            ['chain NAME_ZONE2_to_ZONE1'],
            ['counter', 'continue', 'comment "NAM-ZONE2_to_ZONE1 default-action continue"'],
            ['chain VYOS_ZONE_FORWARD'],
            ['type filter hook forward priority filter + 1'],
            ['oifname { "eth1", "eth2" }', 'counter packets', 'jump VZONE_ZONE1'],
            ['oifname { "eth0", "vti1", "eth0.10", "eth3.10", "eth3.20.30" }', 'counter packets', 'jump VZONE_ZONE1'],
            ['oifname "VRF-1"', 'counter packets', 'jump VZONE_ZONE1'],
            ['oifname "vtun66"', 'counter packets', 'jump VZONE_ZONE2'],
            ['oifname "vti2"', 'counter packets', 'jump VZONE_ZONE2'],
            ['oifname "VRF-2"', 'counter packets', 'jump VZONE_ZONE2'],
            ['chain VYOS_ZONE_LOCAL'],
            ['type filter hook input priority filter + 1'],
            ['counter packets', 'jump VZONE_LOCAL_IN'],
            ['chain VYOS_ZONE_OUTPUT'],
            ['type filter hook output priority filter + 1'],
            ['counter packets', 'jump VZONE_LOCAL_OUT'],
            ['chain VZONE_LOCAL_IN'],
            ['iifname { "eth1", "eth2" }', 'counter packets', 'jump NAME_ZONE1-to-LOCAL'],
            ['iifname "VRF-1"', 'counter packets', 'jump NAME_ZONE1-to-LOCAL'],
            ['counter packets', 'drop', 'comment "zone_LOCAL default-action drop"'],
            ['chain VZONE_LOCAL_OUT'],
            ['counter packets', 'drop', 'comment "zone_LOCAL default-action drop"'],
            ['chain VZONE_ZONE1'],
            ['iifname { "eth1", "eth2" }', 'counter packets', 'return'],
            ['iifname "VRF-1"', 'counter packets', 'return'],
            ['iifname "vtun66"', 'counter packets', 'jump NAME_ZONE2_to_ZONE1'],
            ['iifname "vtun66"', 'counter packets', 'return'],
            ['iifname "VRF-2"', 'counter packets', 'jump NAME_ZONE2_to_ZONE1'],
            ['iifname "VRF-2"', 'counter packets', 'return'],
            ['counter packets', 'drop', 'comment "zone_ZONE1 default-action drop"'],
            ['chain VZONE_ZONE2'],
            ['iifname "vtun66"', 'counter packets', 'return'],
            ['iifname "VRF-2"', 'counter packets', 'return'],
            ['counter packets', 'drop', 'comment "zone_ZONE2 default-action drop"']
        ]

        nftables_search_v6 = [
            ['chain NAME6_LOCAL_to_ZONE2_v6'],
            ['counter', 'drop', 'comment "NAM-LOCAL_to_ZONE2_v6 default-action drop"'],
            ['chain VYOS_ZONE_FORWARD'],
            ['type filter hook forward priority filter + 1'],
            ['oifname { "eth1", "eth2" }', 'counter packets', 'jump VZONE_ZONE1'],
            ['oifname { "eth0", "vti1", "eth0.10", "eth3.10", "eth3.20.30" }', 'counter packets', 'jump VZONE_ZONE1'],
            ['oifname "VRF-1"', 'counter packets', 'jump VZONE_ZONE1'],
            ['oifname "vtun66"', 'counter packets', 'jump VZONE_ZONE2'],
            ['oifname "vti2"', 'counter packets', 'jump VZONE_ZONE2'],
            ['oifname "VRF-2"', 'counter packets', 'jump VZONE_ZONE2'],
            ['chain VYOS_ZONE_LOCAL'],
            ['type filter hook input priority filter + 1'],
            ['counter packets', 'jump VZONE_LOCAL_IN'],
            ['chain VYOS_ZONE_OUTPUT'],
            ['type filter hook output priority filter + 1'],
            ['counter packets', 'jump VZONE_LOCAL_OUT'],
            ['chain VZONE_LOCAL_IN'],
            ['counter packets', 'drop', 'comment "zone_LOCAL default-action drop"'],
            ['chain VZONE_LOCAL_OUT'],
            ['oifname "vtun66"', 'counter packets', 'jump NAME6_LOCAL_to_ZONE2_v6'],
            ['oifname "vti2"', 'counter packets', 'jump NAME6_LOCAL_to_ZONE2_v6'],
            ['oifname "VRF-2"', 'counter packets', 'jump NAME6_LOCAL_to_ZONE2_v6'],
            ['counter packets', 'drop', 'comment "zone_LOCAL default-action drop"'],
            ['chain VZONE_ZONE1'],
            ['iifname { "eth1", "eth2" }', 'counter packets', 'return'],
            ['iifname "VRF-1"', 'counter packets', 'return'],
            ['counter packets', 'drop', 'comment "zone_ZONE1 default-action drop"'],
            ['chain VZONE_ZONE2'],
            ['iifname "vtun66"', 'counter packets', 'return'],
            ['iifname "VRF-2"', 'counter packets', 'return'],
            ['counter packets', 'drop', 'comment "zone_ZONE2 default-action drop"']
        ]

        self.verify_nftables(nftables_search, 'ip vyos_filter')
        self.verify_nftables(nftables_search_v6, 'ip6 vyos_filter')

        # change memberships in vrf plus delete and add subifs
        self.cli_set(['interfaces', 'vti', 'vti1', 'vrf', 'VRF-2'])
        self.cli_delete(['interfaces', 'ethernet', 'eth0', 'vif', '10'])
        self.cli_delete(['interfaces', 'ethernet', 'eth3', 'vif-s', '10'])
        self.cli_delete(['interfaces', 'ethernet', 'eth3', 'vif-s', '20', 'vif-c', '30'])
        self.cli_set(['interfaces', 'ethernet', 'eth0', 'vif', '20', 'vrf', 'VRF-1'])
        self.cli_set(['interfaces', 'ethernet', 'eth3', 'vif-s', '20', 'vrf', 'VRF-1'])
        self.cli_set(['interfaces', 'ethernet', 'eth3', 'vif-s', '20', 'vif-c', '40', 'vrf', 'VRF-1'])
        self.cli_commit()

        # make som verifications to ensure the interface swapped vrf
        nftables_search = [
            ['oifname { "eth0", "eth0.20", "eth3.20", "eth3.20.40" }', 'counter packets', 'jump VZONE_ZONE1'],
            ['oifname { "vti1", "vti2" }', 'counter packets', 'jump VZONE_ZONE2'],
        ]

        nftables_search_v6 = [
            ['oifname { "eth0", "eth0.20", "eth3.20", "eth3.20.40" }', 'counter packets', 'jump VZONE_ZONE1'],
            ['oifname { "vti1", "vti2" }', 'counter packets', 'jump VZONE_ZONE2'],
        ]
        self.verify_nftables(nftables_search, 'ip vyos_filter')
        self.verify_nftables(nftables_search_v6, 'ip6 vyos_filter')

        # Cleanup
        self.cli_delete(['interfaces', 'ethernet', 'eth0', 'vrf'])
        self.cli_delete(['interfaces', 'ethernet', 'eth0', 'vif'])
        self.cli_delete(['interfaces', 'ethernet', 'eth3', 'vif-s'])
        self.cli_delete(['interfaces', 'vti'])
        self.cli_delete(['vrf'])

    def test_zone_with_vrf_default_firewall(self):
        # Local zone + VRF zone with default-firewall
        self.cli_set(['firewall', 'ipv4', 'name', 'VRF-default', 'default-action', 'accept'])
        self.cli_set(['firewall', 'zone', 'LOCAL', 'local-zone'])
        self.cli_set(['firewall', 'zone', 'ZONE1', 'member', 'vrf', 'VRF-1'])
        self.cli_set(['firewall', 'zone', 'ZONE1', 'default-firewall', 'name', 'VRF-default'])

        self.cli_set(['vrf', 'name', 'VRF-1', 'table', '101'])
        self.cli_set(['interfaces', 'ethernet', 'eth0', 'vrf', 'VRF-1'])

        self.cli_commit()

        nftables_search = [
            ['chain VZONE_LOCAL_OUT'],
            ['oifname "eth0"', 'counter packets', 'jump NAME_VRF-default'],
            ['oifname "eth0"', 'counter packets', 'return'],
            # previously rendered as "jump NAME_" and failed the commit
            ['oifname "VRF-1"', 'counter packets', 'jump NAME_VRF-default'],
            ['oifname "VRF-1"', 'counter packets', 'return'],
            ['counter packets', 'drop', 'comment "zone_LOCAL default-action drop"'],
        ]
        self.verify_nftables_chain(nftables_search, 'ip vyos_filter', 'VZONE_LOCAL_OUT')

        # Cleanup
        self.cli_delete(['interfaces', 'ethernet', 'eth0', 'vrf'])
        self.cli_delete(['vrf', 'name', 'VRF-1'])

    def test_zone_without_member(self):
        self.cli_set(['firewall', 'zone', 'wan', 'default-action', 'drop'])
        error_message = 'Zone "wan" has no interfaces and is not the local zone'
        with self.assertRaisesRegex(ConfigSessionError, error_message):
            self.cli_commit()

        self.cli_set(['firewall', 'zone', 'wan', 'member', 'interface', 'eth1'])
        self.cli_commit()

    def test_wildcard_interfaces(self):
        wc_interfaces = [
            'eth0',
            'eth0.*',
            'eth1',
            'eth1.23.*',
            'eth2.5.25',
            'eth2.5.25.54',
            'eth3*',
            'eth4.*',
            'ipoe*',
            'peth3',
            'peth3.',
            'pod-one',
            'pppoe*',
            'pptp*',
            'l2tp*',
            'sslvpn*',
            'sstp*',
            'vpptun*',
        ]
        for iface in wc_interfaces:
            self.cli_set(
                ['firewall', 'zone', 'smoketest-wildcard', 'member', 'interface', iface]
            )
        self.cli_commit()

        self.verify_nftables(wc_interfaces, 'ip vyos_filter')

    def test_flow_offload(self):
        self.cli_set(['interfaces', 'ethernet', 'eth0', 'vif', '10'])
        self.cli_set(['firewall', 'flowtable', 'smoketest', 'interface', 'eth0.10'])
        self.cli_set(['firewall', 'flowtable', 'smoketest', 'offload', 'hardware'])

        # QEMU virtual NIC does not support hw-tc-offload
        with self.assertRaises(ConfigSessionError):
            self.cli_commit()

        self.cli_set(['firewall', 'flowtable', 'smoketest', 'offload', 'software'])

        self.cli_set(['firewall', 'ipv4', 'forward', 'filter', 'rule', '1', 'action', 'offload'])
        self.cli_set(['firewall', 'ipv4', 'forward', 'filter', 'rule', '1', 'offload-target', 'smoketest'])
        self.cli_set(['firewall', 'ipv4', 'forward', 'filter', 'rule', '1', 'protocol', 'tcp_udp'])
        self.cli_set(['firewall', 'ipv4', 'forward', 'filter', 'rule', '1', 'state', 'established'])
        self.cli_set(['firewall', 'ipv4', 'forward', 'filter', 'rule', '1', 'state', 'related'])

        self.cli_set(['firewall', 'ipv6', 'forward', 'filter', 'rule', '1', 'action', 'offload'])
        self.cli_set(['firewall', 'ipv6', 'forward', 'filter', 'rule', '1', 'offload-target', 'smoketest'])
        self.cli_set(['firewall', 'ipv6', 'forward', 'filter', 'rule', '1', 'protocol', 'tcp_udp'])
        self.cli_set(['firewall', 'ipv6', 'forward', 'filter', 'rule', '1', 'state', 'established'])
        self.cli_set(['firewall', 'ipv6', 'forward', 'filter', 'rule', '1', 'state', 'related'])

        self.cli_commit()

        nftables_search = [
            ['flowtable VYOS_FLOWTABLE_smoketest'],
            ['hook ingress priority filter'],
            ['devices = { eth0.10 }'],
            ['ct state { established, related }', 'meta l4proto { tcp, udp }', 'flow add @VYOS_FLOWTABLE_smoketest'],
        ]

        self.verify_nftables(nftables_search, 'ip vyos_filter')
        self.verify_nftables(nftables_search, 'ip6 vyos_filter')

        # Check conntrack
        self.verify_nftables_chain([['accept']], 'ip vyos_conntrack', 'FW_CONNTRACK')
        self.verify_nftables_chain([['accept']], 'ip6 vyos_conntrack', 'FW_CONNTRACK')

        # Test interface deletion
        self.cli_delete(['interfaces', 'ethernet', 'eth0', 'vif', '10'])

        with self.assertRaises(ConfigSessionError):
            self.cli_commit()

    def test_zone_flow_offload(self):
        self.cli_set(['firewall', 'flowtable', 'smoketest', 'interface', 'eth0'])
        self.cli_set(['firewall', 'flowtable', 'smoketest', 'offload', 'hardware'])

        # QEMU virtual NIC does not support hw-tc-offload
        with self.assertRaises(ConfigSessionError):
            self.cli_commit()

        self.cli_set(['firewall', 'flowtable', 'smoketest', 'offload', 'software'])

        self.cli_set(['firewall', 'ipv4', 'name', 'smoketest', 'rule', '1', 'action', 'offload'])
        self.cli_set(['firewall', 'ipv4', 'name', 'smoketest', 'rule', '1', 'offload-target', 'smoketest'])

        self.cli_set(['firewall', 'ipv6', 'name', 'smoketest', 'rule', '1', 'action', 'offload'])
        self.cli_set(['firewall', 'ipv6', 'name', 'smoketest', 'rule', '1', 'offload-target', 'smoketest'])

        self.cli_commit()

        nftables_search = [
            ['chain NAME_smoketest'],
            ['flow add @VYOS_FLOWTABLE_smoketest']
        ]

        self.verify_nftables(nftables_search, 'ip vyos_filter')

        nftables_search = [
            ['chain NAME6_smoketest'],
            ['flow add @VYOS_FLOWTABLE_smoketest']
        ]

        self.verify_nftables(nftables_search, 'ip6 vyos_filter')

        # Check conntrack
        self.verify_nftables_chain([['accept']], 'ip vyos_conntrack', 'FW_CONNTRACK')
        self.verify_nftables_chain([['accept']], 'ip6 vyos_conntrack', 'FW_CONNTRACK')

    def test_ipsec_metadata_match(self):
        self.cli_set(['firewall', 'ipv4', 'name', 'smoketest-ipsec-in4', 'rule', '1', 'action', 'accept'])
        self.cli_set(['firewall', 'ipv4', 'name', 'smoketest-ipsec-in4', 'rule', '1', 'ipsec', 'match-ipsec-in'])
        self.cli_set(['firewall', 'ipv4', 'name', 'smoketest-ipsec-in4', 'rule', '2', 'action', 'drop'])
        self.cli_set(['firewall', 'ipv4', 'name', 'smoketest-ipsec-in4', 'rule', '2', 'ipsec', 'match-none-in'])
        self.cli_set(['firewall', 'ipv4', 'name', 'smoketest-ipsec-out4', 'rule', '1', 'action', 'continue'])
        self.cli_set(['firewall', 'ipv4', 'name', 'smoketest-ipsec-out4', 'rule', '1', 'ipsec', 'match-ipsec-out'])
        self.cli_set(['firewall', 'ipv4', 'name', 'smoketest-ipsec-out4', 'rule', '2', 'action', 'reject'])
        self.cli_set(['firewall', 'ipv4', 'name', 'smoketest-ipsec-out4', 'rule', '2', 'ipsec', 'match-none-out'])
        self.cli_set(['firewall', 'ipv6', 'name', 'smoketest-ipsec-in6', 'rule', '1', 'action', 'accept'])
        self.cli_set(['firewall', 'ipv6', 'name', 'smoketest-ipsec-in6', 'rule', '1', 'ipsec', 'match-ipsec-in'])
        self.cli_set(['firewall', 'ipv6', 'name', 'smoketest-ipsec-in6', 'rule', '2', 'action', 'drop'])
        self.cli_set(['firewall', 'ipv6', 'name', 'smoketest-ipsec-in6', 'rule', '2', 'ipsec', 'match-none-in'])
        self.cli_set(['firewall', 'ipv6', 'name', 'smoketest-ipsec-out6', 'rule', '1', 'action', 'continue'])
        self.cli_set(['firewall', 'ipv6', 'name', 'smoketest-ipsec-out6', 'rule', '1', 'ipsec', 'match-ipsec-out'])
        self.cli_set(['firewall', 'ipv6', 'name', 'smoketest-ipsec-out6', 'rule', '2', 'action', 'reject'])
        self.cli_set(['firewall', 'ipv6', 'name', 'smoketest-ipsec-out6', 'rule', '2', 'ipsec', 'match-none-out'])

        self.cli_commit()

        nftables_search = [
            ['meta ipsec exists', 'accept comment'],
            ['meta ipsec missing', 'drop comment'],
            ['rt ipsec exists', 'continue comment'],
            ['rt ipsec missing', 'reject comment'],
        ]

        self.verify_nftables(nftables_search, 'ip vyos_filter')
        self.verify_nftables(nftables_search, 'ip6 vyos_filter')

        self.cli_set(['firewall', 'ipv4', 'input', 'filter', 'rule', '1', 'action', 'jump'])
        self.cli_set(['firewall', 'ipv4', 'input', 'filter', 'rule', '1', 'jump-target', 'smoketest-ipsec-in4'])
        self.cli_set(['firewall', 'ipv4', 'forward', 'filter', 'rule', '1', 'action', 'jump'])
        self.cli_set(['firewall', 'ipv4', 'forward', 'filter', 'rule', '1', 'jump-target', 'smoketest-ipsec-in4'])
        self.cli_set(['firewall', 'ipv4', 'prerouting', 'raw', 'rule', '1', 'action', 'jump'])
        self.cli_set(['firewall', 'ipv4', 'prerouting', 'raw', 'rule', '1', 'jump-target', 'smoketest-ipsec-in4'])

        self.cli_set(['firewall', 'ipv4', 'output', 'filter', 'rule', '1', 'action', 'jump'])
        self.cli_set(['firewall', 'ipv4', 'output', 'filter', 'rule', '1', 'jump-target', 'smoketest-ipsec-out4'])
        self.cli_set(['firewall', 'ipv4', 'forward', 'filter', 'rule', '1', 'action', 'jump'])
        self.cli_set(['firewall', 'ipv4', 'forward', 'filter', 'rule', '1', 'jump-target', 'smoketest-ipsec-out4'])

        # All valid directional usage of ipsec matches
        self.cli_commit()

        self.cli_set(['firewall', 'ipv4', 'name', 'smoketest-ipsec-in-indirect', 'rule', '1', 'action', 'jump'])
        self.cli_set(['firewall', 'ipv4', 'name', 'smoketest-ipsec-in-indirect', 'rule', '1', 'jump-target', 'smoketest-ipsec-in4'])

        self.cli_set(['firewall', 'ipv4', 'output', 'filter', 'rule', '1', 'action', 'jump'])
        self.cli_set(['firewall', 'ipv4', 'output', 'filter', 'rule', '1', 'jump-target', 'smoketest-ipsec-in-indirect'])

        # nft does not support ANY usage of 'meta ipsec' under an output hook, it will fail to load cfg
        with self.assertRaises(ConfigSessionError):
            self.cli_commit()

    def test_cyclic_jump_validation(self):
        self.cli_set(['firewall', 'ipv4', 'name', 'smoketest-cycle-1', 'rule', '1', 'action', 'jump'])
        self.cli_set(['firewall', 'ipv4', 'name', 'smoketest-cycle-1', 'rule', '1', 'jump-target', 'smoketest-cycle-2'])
        self.cli_set(['firewall', 'ipv4', 'name', 'smoketest-cycle-2', 'rule', '1', 'action', 'jump'])
        self.cli_set(['firewall', 'ipv4', 'name', 'smoketest-cycle-2', 'rule', '1', 'jump-target', 'smoketest-cycle-3'])
        self.cli_set(['firewall', 'ipv4', 'name', 'smoketest-cycle-3', 'rule', '1', 'action', 'accept'])
        self.cli_set(['firewall', 'ipv4', 'name', 'smoketest-cycle-3', 'rule', '1', 'log'])
        self.cli_set(['firewall', 'ipv4', 'input', 'filter', 'rule', '1', 'action', 'jump'])
        self.cli_set(['firewall', 'ipv4', 'input', 'filter', 'rule', '1', 'jump-target', 'smoketest-cycle-1'])

        # Multi-level jumps are unwise but allowed
        self.cli_commit()

        self.cli_set(['firewall', 'ipv4', 'name', 'smoketest-cycle-3', 'rule', '1', 'action', 'jump'])
        self.cli_set(['firewall', 'ipv4', 'name', 'smoketest-cycle-3', 'rule', '1', 'jump-target', 'smoketest-cycle-1'])

        # nft will fail to load cyclic jumps in any form, whether the rule is reachable or not.
        # It should be caught by conf validation.
        with self.assertRaises(ConfigSessionError):
            self.cli_commit()

    def test_gre_match(self):
        name = 'smoketest-gre'

        self.cli_set(['firewall', 'ipv4', 'name', name, 'default-action', 'return'])
        self.cli_set(['firewall', 'ipv4', 'name', name, 'rule', '1', 'action', 'accept'])
        self.cli_set(['firewall', 'ipv4', 'name', name, 'rule', '1', 'protocol', 'gre'])
        self.cli_set(['firewall', 'ipv4', 'name', name, 'rule', '1', 'gre', 'flags', 'key'])
        self.cli_set(['firewall', 'ipv4', 'name', name, 'rule', '1', 'gre', 'flags', 'checksum', 'unset'])
        self.cli_set(['firewall', 'ipv4', 'name', name, 'rule', '1', 'gre', 'key', '1234'])
        self.cli_set(['firewall', 'ipv4', 'name', name, 'rule', '1', 'log'])

        self.cli_set(['firewall', 'ipv4', 'forward', 'filter', 'rule', '2', 'action', 'continue'])
        self.cli_set(['firewall', 'ipv4', 'forward', 'filter', 'rule', '2', 'protocol', 'gre'])
        self.cli_set(['firewall', 'ipv4', 'forward', 'filter', 'rule', '2', 'gre', 'inner-proto', '0x6558'])
        self.cli_set(['firewall', 'ipv4', 'forward', 'filter', 'rule', '2', 'log'])

        self.cli_set(['firewall', 'ipv6', 'input', 'filter', 'rule', '3', 'action', 'drop'])
        self.cli_set(['firewall', 'ipv6', 'input', 'filter', 'rule', '3', 'protocol', 'gre'])
        self.cli_set(['firewall', 'ipv6', 'input', 'filter', 'rule', '3', 'gre', 'flags', 'checksum'])
        self.cli_set(['firewall', 'ipv6', 'input', 'filter', 'rule', '3', 'gre', 'key', '4321'])

        self.cli_set(['firewall', 'ipv6', 'output', 'filter', 'rule', '4', 'action', 'reject'])
        self.cli_set(['firewall', 'ipv6', 'output', 'filter', 'rule', '4', 'protocol', 'gre'])
        self.cli_set(['firewall', 'ipv6', 'output', 'filter', 'rule', '4', 'gre', 'version', 'pptp'])

        self.cli_commit()

        nftables_search_v4 = [
            ['gre protocol 0x6558', 'continue comment'],
            ['gre flags & 5 == 4 @th,32,32 0x4d2', 'accept comment'],
        ]

        nftables_search_v6 = [
            ['gre flags & 5 == 5 @th,64,32 0x10e1', 'drop comment'],
            ['gre version 1', 'reject comment'],
        ]

        self.verify_nftables(nftables_search_v4, 'ip vyos_filter')
        self.verify_nftables(nftables_search_v6, 'ip6 vyos_filter')

        # GRE match will only work with protocol GRE
        self.cli_delete(['firewall', 'ipv4', 'name', name, 'rule', '1', 'protocol', 'gre'])

        with self.assertRaises(ConfigSessionError):
            self.cli_commit()

        self.cli_discard()

        # GREv1 (PPTP) does not include a key field, match not available
        self.cli_set(['firewall', 'ipv6', 'output', 'filter', 'rule', '4', 'gre', 'flags', 'checksum', 'unset'])
        self.cli_set(['firewall', 'ipv6', 'output', 'filter', 'rule', '4', 'gre', 'key', '1234'])

        with self.assertRaises(ConfigSessionError):
            self.cli_commit()

    def test_ipv4_remote_group(self):
        # Setup base config for test
        self.cli_set(['firewall', 'group', 'remote-group', 'group01', 'url', 'http://127.0.0.1:80/list.txt'])
        self.cli_set(['firewall', 'group', 'remote-group', 'group01', 'description', 'Example Group 01'])
        self.cli_set(['firewall', 'group', 'remote-group', 'group01', 'interval', '4h'])
        self.cli_set(['firewall', 'ipv4', 'input', 'filter', 'rule', '10', 'action', 'drop'])
        self.cli_set(['firewall', 'ipv4', 'input', 'filter', 'rule', '10', 'protocol', 'tcp'])
        self.cli_set(['firewall', 'ipv4', 'input', 'filter', 'rule', '10', 'destination', 'group', 'remote-group', 'group01'])

        self.cli_commit()

        # Test remote-group had been loaded correctly in nft
        nftables_search = [
            ['R_group01'],
            ['type ipv4_addr'],
            ['flags interval'],
            ['meta l4proto', 'daddr @R_group01', 'ipv4-INP-filter-10']
        ]
        self.verify_nftables(nftables_search, 'ip vyos_filter')

        # Test remote-group cannot be configured without a URL
        self.cli_delete(['firewall', 'group', 'remote-group', 'group01', 'url'])

        with self.assertRaises(ConfigSessionError):
            self.cli_commit()
        self.cli_discard()

        # Test remote-group interval must be between 60 seconds and 4 weeks
        self.cli_set(
            ['firewall', 'group', 'remote-group', 'group01', 'interval', '30s']
        )

        with self.assertRaises(ConfigSessionError):
            self.cli_commit()
        self.cli_discard()

        # Test remote-group cannot be set alongside address in rules
        self.cli_set(['firewall', 'ipv4', 'input', 'filter', 'rule', '10', 'destination', 'address', '127.0.0.1'])

        with self.assertRaises(ConfigSessionError):
            self.cli_commit()
        self.cli_discard()


    def test_ipv6_remote_group(self):
        # Setup base config for test
        self.cli_set(['firewall', 'group', 'remote-group', 'group01', 'url', 'http://127.0.0.1:80/list.txt'])
        self.cli_set(['firewall', 'group', 'remote-group', 'group01', 'description', 'Example Group 01'])
        self.cli_set(
            ['firewall', 'group', 'remote-group', 'group01', 'interval', '120']
        )
        self.cli_set(['firewall', 'ipv6', 'input', 'filter', 'rule', '10', 'action', 'drop'])
        self.cli_set(['firewall', 'ipv6', 'input', 'filter', 'rule', '10', 'protocol', 'tcp'])
        self.cli_set(['firewall', 'ipv6', 'input', 'filter', 'rule', '10', 'destination', 'group', 'remote-group', 'group01'])

        self.cli_commit()

        # Test remote-group had been loaded correctly in nft
        nftables_search = [
            ['R6_group01'],
            ['type ipv6_addr'],
            ['flags interval'],
            ['meta l4proto', 'daddr @R6_group01', 'ipv6-INP-filter-10']
        ]
        self.verify_nftables(nftables_search, 'ip6 vyos_filter')

        # Test remote-group cannot be configured without a URL
        self.cli_delete(['firewall', 'group', 'remote-group', 'group01', 'url'])

        with self.assertRaises(ConfigSessionError):
            self.cli_commit()
        self.cli_discard()

        # Test remote-group cannot be set alongside address in rules
        self.cli_set(['firewall', 'ipv6', 'input', 'filter', 'rule', '10', 'destination', 'address', '2001:db8::1'])

        with self.assertRaises(ConfigSessionError):
            self.cli_commit()
        self.cli_discard()


    def test_remote_group(self):
        # Setup base config for test adding remote group to both ipv4 and ipv6 rules
        self.cli_set(['firewall', 'group', 'remote-group', 'group01', 'url', 'http://127.0.0.1:80/list.txt'])
        self.cli_set(['firewall', 'group', 'remote-group', 'group01', 'description', 'Example Group 01'])
        self.cli_set(['firewall', 'ipv4', 'output', 'filter', 'rule', '10', 'action', 'drop'])
        self.cli_set(['firewall', 'ipv4', 'output', 'filter', 'rule', '10', 'protocol', 'tcp'])
        self.cli_set(['firewall', 'ipv4', 'output', 'filter', 'rule', '10', 'destination', 'group', 'remote-group', 'group01'])
        self.cli_set(['firewall', 'ipv4', 'input', 'filter', 'rule', '10', 'action', 'drop'])
        self.cli_set(['firewall', 'ipv4', 'input', 'filter', 'rule', '10', 'protocol', 'tcp'])
        self.cli_set(['firewall', 'ipv4', 'input', 'filter', 'rule', '10', 'source', 'group', 'remote-group', 'group01'])
        self.cli_set(['firewall', 'ipv6', 'output', 'filter', 'rule', '10', 'action', 'drop'])
        self.cli_set(['firewall', 'ipv6', 'output', 'filter', 'rule', '10', 'protocol', 'tcp'])
        self.cli_set(['firewall', 'ipv6', 'output', 'filter', 'rule', '10', 'destination', 'group', 'remote-group', 'group01'])
        self.cli_set(['firewall', 'ipv6', 'input', 'filter', 'rule', '10', 'action', 'drop'])
        self.cli_set(['firewall', 'ipv6', 'input', 'filter', 'rule', '10', 'protocol', 'tcp'])
        self.cli_set(['firewall', 'ipv6', 'input', 'filter', 'rule', '10', 'source', 'group', 'remote-group', 'group01'])

        self.cli_commit()

        # Test remote-group had been loaded correctly in nft ip table
        nftables_v4_search = [
            ['R_group01'],
            ['type ipv4_addr'],
            ['flags interval'],
            ['meta l4proto', 'daddr @R_group01', 'ipv4-OUT-filter-10'],
            ['meta l4proto', 'saddr @R_group01', 'ipv4-INP-filter-10'],
        ]
        self.verify_nftables(nftables_v4_search, 'ip vyos_filter')

        # Test remote-group had been loaded correctly in nft ip6 table
        nftables_v6_search = [
            ['R6_group01'],
            ['type ipv6_addr'],
            ['flags interval'],
            ['meta l4proto', 'daddr @R6_group01', 'ipv6-OUT-filter-10'],
            ['meta l4proto', 'saddr @R6_group01', 'ipv6-INP-filter-10'],
        ]
        self.verify_nftables(nftables_v6_search, 'ip6 vyos_filter')


    def test_disable_conntrack_per_chain(self):
        # If conntrack is disabled in either the input or output chain,
        # state cannot be matched in either the input or outchain
        self.cli_set(['firewall', 'ipv4', 'input', 'filter', 'disable-conntrack'])
        self.cli_set(['firewall', 'ipv4', 'output', 'filter', 'rule', '1', 'action', 'accept'])
        self.cli_set(['firewall', 'ipv4', 'output', 'filter', 'rule', '1', 'state', 'established'])
        with self.assertRaises(ConfigSessionError):
            self.cli_commit()

        self.cli_discard()

        # If conntrack is disabled in the forward chain,
        # state cannot be matched in the forward chain
        self.cli_set(['firewall', 'ipv4', 'forward', 'filter', 'disable-conntrack'])
        self.cli_set(['firewall', 'ipv4', 'forward', 'filter', 'rule', '1', 'action', 'accept'])
        self.cli_set(['firewall', 'ipv4', 'forward', 'filter', 'rule', '1', 'state', 'established'])
        with self.assertRaises(ConfigSessionError):
            self.cli_commit()

        self.cli_discard()

        # Disable conntrack in all chains for both ipv4 and ipv6
        self.cli_set(['firewall', 'ipv4', 'output', 'filter', 'disable-conntrack'])
        self.cli_set(['firewall', 'ipv4', 'input', 'filter', 'disable-conntrack'])
        self.cli_set(['firewall', 'ipv4', 'forward', 'filter', 'disable-conntrack'])
        self.cli_set(['firewall', 'ipv6', 'output', 'filter', 'disable-conntrack'])
        self.cli_set(['firewall', 'ipv6', 'input', 'filter', 'disable-conntrack'])
        self.cli_set(['firewall', 'ipv6', 'forward', 'filter', 'disable-conntrack'])

        self.cli_commit()

        nftables_search = [
            ['VYOS_DISABLE_CONNTRACK_INP_FWD'],
            ['VYOS_DISABLE_CONNTRACK_OUT'],
            ['fib daddr . iif type unicast notrack counter'],
            ['fib daddr . iif type local notrack counter ']
        ]

        self.verify_nftables(nftables_search, 'ip vyos_filter')

        nftables_search = [
            ['VYOS_DISABLE_CONNTRACK_INP_FWD_V6'],
            ['VYOS_DISABLE_CONNTRACK_OUT_V6'],
            ['fib daddr . iif type unicast notrack counter'],
            ['fib daddr . iif type local notrack counter ']
        ]

        self.verify_nftables(nftables_search, 'ip6 vyos_filter')

    def test_last_used(self):
        self.cli_set(['firewall', 'ipv4', 'forward', 'filter', 'rule', '1', 'action', 'accept'])
        self.cli_set(['firewall', 'ipv4', 'forward', 'filter', 'rule', '1', 'last-used'])
        self.cli_commit()

        nftables_search = [
            ['last used'],
        ]
        self.verify_nftables(nftables_search, 'ip vyos_filter')

    def test_protocol_normalization(self):
        # Protocol cannot be ipv6-icmp on IPv4
        self.cli_set(['firewall', 'ipv4', 'input', 'filter', 'rule', '1', 'action', 'accept'])
        self.cli_set(['firewall', 'ipv4', 'input', 'filter', 'rule', '1', 'protocol', '58'])

        with self.assertRaises(ConfigSessionError):
            self.cli_commit()

        self.cli_discard()

        # Protocol must be TCP if flags are set
        self.cli_set(['firewall', 'ipv4', 'input', 'filter', 'rule', '1', 'action', 'accept'])
        self.cli_set(['firewall', 'ipv4', 'input', 'filter', 'rule', '1', 'protocol', '6'])
        self.cli_set(['firewall', 'ipv4', 'input', 'filter', 'rule', '1', 'tcp', 'flags', 'syn'])

        # Protocol must be GRE if GRE specific fields are set
        self.cli_set(['firewall', 'ipv4', 'input', 'filter', 'rule', '2', 'action', 'accept'])
        self.cli_set(['firewall', 'ipv4', 'input', 'filter', 'rule', '2', 'protocol', '47'])
        self.cli_set(['firewall', 'ipv4', 'input', 'filter', 'rule', '2', 'gre', 'flags', 'key', 'unset'])

        self.cli_commit()

        nftables_search = [
            ['tcp flags & syn == syn'],
            ['gre flags & 4 == 0'],
        ]
        self.verify_nftables(nftables_search, 'ip vyos_filter')


    def test_table_recreated(self):
        # the rule file in /run and the nftables table can drift apart, the
        # next commit must rebuild the table instead of failing on it
        self.cli_set(['firewall', 'ipv6', 'name', 'smoketest', 'rule', '1', 'action', 'accept'])
        self.cli_set(['firewall', 'ipv6', 'name', 'smoketest', 'rule', '1', 'source', 'address', '2001:db8::1'])
        self.cli_commit()

        cmdl(['nft', 'delete', 'table', 'ip6', 'vyos_filter'], sudo=True)

        self.cli_set(['firewall', 'ipv6', 'name', 'smoketest', 'rule', '2', 'action', 'drop'])
        self.cli_set(['firewall', 'ipv6', 'name', 'smoketest', 'rule', '2', 'source', 'address', '2001:db8::2'])
        self.cli_commit()

        nftables_search = [
            ['ip6 saddr 2001:db8::1', 'accept', 'comment "ipv6-NAM-smoketest-1"'],
            ['ip6 saddr 2001:db8::2', 'drop', 'comment "ipv6-NAM-smoketest-2"'],
        ]
        self.verify_nftables(nftables_search, 'ip6 vyos_filter')
    def test_hour_window_follows_utc_offset_change(self):
        # nft converts hour matches to UTC when the ruleset is loaded. Once the
        # UTC offset changes the rules must be loaded again, without touching
        # anything else in the table.
        if not self.running_in_smoketest_harness():
            # jumping the clock days ahead fires every timer due until then
            self.skipTest('moves the system clock, only run in the smoketest harness')
        tz_name = 'Europe/Berlin'
        name = 'smoketest-dst'
        group = 'smoketest_dst'
        element = '192.0.2.99'
        rule = ['firewall', 'ipv4', 'name', name, 'rule', '10']

        self.cli_set(['system', 'time-zone', tz_name])
        self.cli_set(['firewall', 'group', 'dynamic-group', 'address-group', group])
        self.cli_set(rule + ['action', 'drop'])
        self.cli_set(rule + ['protocol', 'tcp'])
        self.cli_set(rule + ['destination', 'port', '25'])
        self.cli_set(rule + ['time', 'starttime', '08:00'])
        self.cli_set(rule + ['time', 'stoptime', '17:00'])
        self.cli_set(['firewall', 'ipv4', 'name', name, 'rule', '20', 'action', 'drop'])
        self.cli_set(['firewall', 'ipv4', 'name', name, 'rule', '20', 'source', 'group', 'dynamic-address-group', group])
        self.cli_commit()

        def hour_window():
            rules = cmdl(['nft', 'list', 'chain', 'ip', 'vyos_filter', f'NAME_{name}'], sudo=True)
            for line in rules.splitlines():
                if f'"ipv4-NAM-{name}-10"' in line:
                    return re.search(r'meta hour (\S+)', line).group(1)
            return None

        self.assertEqual(hour_window(), '"08:00"-"17:00"')
        timers = cmdl(['systemctl', 'list-timers', '--all', '--no-legend', 'vyos-nft-time-refresh-*'])
        self.assertIn('vyos-nft-time-refresh-', timers)

        # learned at runtime - must survive the refresh
        cmdl(['nft', 'add', 'element', 'ip', 'vyos_filter', f'DA_{group}', f'{{ {element} timeout 1h }}'], sudo=True)

        # Europe/Berlin changes its offset on a full UTC hour
        tz = ZoneInfo(tz_name)
        now = datetime.now(timezone.utc)
        old_offset = now.astimezone(tz).utcoffset()
        change = now.replace(minute=0, second=0, microsecond=0)
        while change.astimezone(tz).utcoffset() == old_offset:
            change += timedelta(hours=1)
        shift = change.astimezone(tz).utcoffset() - old_offset
        stale = '"{}"-"{}"'.format(*[(datetime(2000, 1, 1, h) + shift).strftime('%H:%M') for h in (8, 17)])

        # time synchronisation would undo the clock change - tearDownClass
        # loads the saved configuration, which brings NTP back
        if ConfigTreeQuery().exists(['service', 'ntp']):
            self.cli_delete(['service', 'ntp'])
            self.cli_commit()

        wall, mono = time(), monotonic()
        try:
            cmdl(['date', '-s', f'@{int(change.timestamp()) - 10}'], sudo=True)
            self.assertEqual(hour_window(), '"08:00"-"17:00"')

            # past the change, the refresh fires 5 seconds after it
            sleep(max(0, change.timestamp() + 1 - time()))
            self.assertEqual(hour_window(), stale)

            refreshed, last = self.wait_for_result(hour_window, '"08:00"-"17:00"', pause=0.5, timeout=20)
            self.assertTrue(refreshed, msg=f'hour window not refreshed: {last}')
            self.assertEqual(0, run(f'sudo nft get element ip vyos_filter DA_{group} {{ {element} }}'))
        finally:
            cmdl(['date', '-s', f'@{int(wall + monotonic() - mono)}'], sudo=True)
            self.cli_delete(['system', 'time-zone'])

    def test_prerouting_raw_fqdn(self):
        domain = 'vyos.io'
        address = '192.0.2.20'
        address6 = '2001:db8::20'
        hostmap_path = ['system', 'static-host-mapping', 'host-name']
        prerouting_path = ['firewall', 'ipv4', 'prerouting', 'raw']
        prerouting6_path = ['firewall', 'ipv6', 'prerouting', 'raw']

        # Static mapping, so the test does not depend on external DNS
        self.cli_set(hostmap_path + [domain, 'inet', address])
        self.cli_set(hostmap_path + [domain, 'inet', address6])

        self.cli_set(prerouting_path + ['rule', '1', 'action', 'notrack'])
        self.cli_set(prerouting_path + ['rule', '1', 'destination', 'fqdn', domain])
        self.cli_set(prerouting6_path + ['rule', '1', 'action', 'notrack'])
        self.cli_set(prerouting6_path + ['rule', '1', 'destination', 'fqdn', domain])

        self.cli_commit()

        # Check FQDN set exists and the rule uses it
        self.verify_nftables(
            [
                ['set FQDN_prerouting_raw_1_d'],
                ['ip daddr @FQDN_prerouting_raw_1_d', 'notrack'],
            ],
            'ip vyos_filter',
        )
        self.verify_nftables(
            [
                ['set FQDN_prerouting_raw_1_d'],
                ['ip6 daddr @FQDN_prerouting_raw_1_d', 'notrack'],
            ],
            'ip6 vyos_filter',
        )

        # Check domain resolver fills the sets after commit
        self.assertTrue(
            self.wait_for_domain_resolver(
                'ip vyos_filter', 'FQDN_prerouting_raw_1_d', address
            )
        )
        self.assertTrue(
            self.wait_for_domain_resolver(
                'ip6 vyos_filter', 'FQDN_prerouting_raw_1_d', address6
            )
        )

        self.cli_delete(['system', 'static-host-mapping'])


if __name__ == '__main__':
    unittest.main(verbosity=2, failfast=VyOSUnitTestSHIM.TestCase.debug_on())
