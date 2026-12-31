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

import vyos.utils.network
from unittest import TestCase
from unittest.mock import patch

class TestVyOSUtilsNetwork(TestCase):
    def setUp(self):
        pass

    def test_is_addr_assigned(self):
        self.assertTrue(vyos.utils.network.is_addr_assigned('127.0.0.1'))
        self.assertTrue(vyos.utils.network.is_addr_assigned('::1'))
        self.assertFalse(vyos.utils.network.is_addr_assigned('127.251.255.123'))
        # a prefix is not a single address, also not with nonlocal bind
        with self.assertRaises(ValueError):
            vyos.utils.network.is_addr_assigned('127.0.0.1/8')
        with patch('vyos.utils.system.sysctl_read', return_value='1'):
            with self.assertRaises(ValueError):
                vyos.utils.network.is_addr_assigned(
                    '192.0.2.99/24', allow_nonlocal=True
                )

    def test_is_addr_assigned_zone_index(self):
        # a zone index restricts the lookup to the named interface
        self.assertTrue(vyos.utils.network.is_addr_assigned('::1%lo'))
        self.assertFalse(vyos.utils.network.is_addr_assigned('::1%eth99'))
        self.assertFalse(vyos.utils.network.is_addr_assigned('fe80::1%lo'))

    def test_is_addr_assigned_zone_index_with_nonlocal_bind(self):
        # nonlocal bind lets any plain address pass, an address with a zone
        # index still has to be assigned to the interface it names
        with patch('vyos.utils.system.sysctl_read', return_value='1'):
            self.assertTrue(
                vyos.utils.network.is_addr_assigned('2001:db8::99', allow_nonlocal=True)
            )
            self.assertTrue(
                vyos.utils.network.is_addr_assigned('192.0.2.99', allow_nonlocal=True)
            )
            self.assertTrue(
                vyos.utils.network.is_addr_assigned('::1%lo', allow_nonlocal=True)
            )
            self.assertFalse(
                vyos.utils.network.is_addr_assigned(
                    'fe80::1%eth99', allow_nonlocal=True
                )
            )
            self.assertFalse(
                vyos.utils.network.is_addr_assigned('fe80::1%lo', allow_nonlocal=True)
            )

    def test_is_addr_assigned_zone_index_honours_vrf(self):
        # the interface named by the zone index has to be part of the VRF
        # asked for, just like any other candidate
        tmp = {'master': 'red', 'linkinfo': {'info_kind': 'dummy'}}
        with patch('netifaces.interfaces', return_value=['lo', 'dum0']), patch(
            'vyos.utils.network.get_interface_config', return_value=tmp
        ), patch('vyos.utils.network.is_intf_addr_assigned', return_value=True):
            self.assertTrue(
                vyos.utils.network.is_addr_assigned('fe80::1%dum0', vrf='red')
            )
            self.assertFalse(vyos.utils.network.is_addr_assigned('fe80::1%dum0'))
            self.assertTrue(
                vyos.utils.network.is_addr_assigned('fe80::1%dum0', include_vrf=True)
            )
            self.assertEqual(
                vyos.utils.network.get_interfaces_by_ip('fe80::1%dum0'), []
            )
            self.assertEqual(
                vyos.utils.network.get_interfaces_by_ip('fe80::1%dum0', vrf='red'),
                ['dum0'],
            )

    def test_get_interfaces_by_ip_zone_index(self):
        self.assertEqual(vyos.utils.network.get_interfaces_by_ip('::1%lo'), ['lo'])
        self.assertEqual(vyos.utils.network.get_interfaces_by_ip('::1%eth99'), [])

    def test_get_interfaces_by_ip_rejects_invalid(self):
        # an invalid address is reported the same way whether the zone index
        # names an interface, names none or is missing
        for addr in ['VyOS', 'VyOS%lo', 'VyOS%eth99', '::1%lo-::2%lo', '%lo']:
            for func in [
                vyos.utils.network.get_interfaces_by_ip,
                vyos.utils.network.is_addr_assigned,
            ]:
                with self.assertRaises(ValueError) as e:
                    func(addr)
                self.assertIn('not a valid IPv4 or IPv6 address', str(e.exception))

    def test_is_intf_addr_assigned(self):
        self.assertTrue(vyos.utils.network.is_intf_addr_assigned('lo', '127.0.0.1'))
        self.assertTrue(vyos.utils.network.is_intf_addr_assigned('lo', '127.0.0.1/8'))
        self.assertTrue(vyos.utils.network.is_intf_addr_assigned('lo', '::1'))
        self.assertFalse(vyos.utils.network.is_intf_addr_assigned('lo', '192.0.2.1'))
        # a non-existent interface simply has no addresses assigned
        self.assertFalse(vyos.utils.network.is_intf_addr_assigned('eth99', '192.0.2.1'))

    def test_is_intf_addr_assigned_address_spelling(self):
        # an address without a prefix length is the same address however it is
        # written, a CIDR address has to match the prefix length as well
        from json import dumps

        assigned = dumps(
            [
                {
                    'addr_info': [
                        {'local': '2001:db8::1', 'prefixlen': 64},
                        {'local': '192.0.2.1', 'prefixlen': 24},
                    ]
                }
            ]
        )
        with patch('vyos.utils.process.rc_cmd', return_value=(0, assigned)):
            for addr in [
                '2001:db8::1',
                '2001:0DB8::1',
                '2001:db8:0:0:0:0:0:1',
                '2001:0DB8::1/64',
                '192.0.2.1',
                '192.0.2.1/24',
            ]:
                self.assertTrue(
                    vyos.utils.network.is_intf_addr_assigned('eth0', addr), addr
                )
            for addr in ['2001:db8::2', '2001:db8::1/128', '192.0.2.1/32', '192.0.2.2']:
                self.assertFalse(
                    vyos.utils.network.is_intf_addr_assigned('eth0', addr), addr
                )

    def test_is_intf_addr_assigned_rejects_invalid(self):
        # anything but a single address is rejected
        for addr in ['192.0.2.1-192.0.2.2', 'VyOS', '']:
            with self.assertRaises(ValueError) as e:
                vyos.utils.network.is_intf_addr_assigned('lo', addr)
            self.assertIn('not a valid IPv4 or IPv6 address', str(e.exception))

        # a zone index is rejected rather than stripped: it was never compared
        # against ifname, so '::1%eth0' used to match ::1 sitting on lo. It is
        # a caller-side mistake and reported as such, separately from an
        # invalid address
        for addr in ['::1%lo', 'fe80::1%eth0', '::1%lo-::2%lo']:
            with self.assertRaises(ValueError) as e:
                vyos.utils.network.is_intf_addr_assigned('lo', addr)
            self.assertIn('carries a zone index', str(e.exception))

    def test_is_ipv6_link_local(self):
        self.assertFalse(vyos.utils.network.is_ipv6_link_local('169.254.0.1'))
        self.assertTrue(vyos.utils.network.is_ipv6_link_local('fe80::'))
        self.assertTrue(vyos.utils.network.is_ipv6_link_local('fe80::affe:1'))
        self.assertTrue(vyos.utils.network.is_ipv6_link_local('fe80::affe:1%eth0'))
        self.assertTrue(vyos.utils.network.is_ipv6_link_local('fe80::1%eth0'))
        self.assertFalse(vyos.utils.network.is_ipv6_link_local('2001:db8::'))
        self.assertFalse(vyos.utils.network.is_ipv6_link_local('2001:db8::%eth0'))
        self.assertFalse(vyos.utils.network.is_ipv6_link_local('VyOS'))
        self.assertFalse(vyos.utils.network.is_ipv6_link_local('::1'))
        self.assertFalse(vyos.utils.network.is_ipv6_link_local('::1%lo'))

    def test_is_loopback_addr(self):
        self.assertTrue(vyos.utils.network.is_loopback_addr('127.0.0.1'))
        self.assertTrue(vyos.utils.network.is_loopback_addr('127.0.1.1'))
        self.assertTrue(vyos.utils.network.is_loopback_addr('127.1.1.1'))
        self.assertTrue(vyos.utils.network.is_loopback_addr('::1'))

        self.assertFalse(vyos.utils.network.is_loopback_addr('::2'))
        self.assertFalse(vyos.utils.network.is_loopback_addr('192.0.2.1'))

    def test_are_same_ip(self):
        self.assertTrue(vyos.utils.network._are_same_ip('192.0.2.1', '192.0.2.1'))
        self.assertFalse(vyos.utils.network._are_same_ip('192.0.2.1', '192.0.2.2'))
        self.assertTrue(vyos.utils.network._are_same_ip('::1', '::1'))
        self.assertFalse(vyos.utils.network._are_same_ip('::1', '::2'))
        # mixed address families must never compare equal, and must not raise
        self.assertFalse(vyos.utils.network._are_same_ip('192.0.2.1', '::1'))
        self.assertFalse(vyos.utils.network._are_same_ip('::1', '192.0.2.1'))

    def test_check_port_availability(self):
        self.assertTrue(vyos.utils.network.check_port_availability('::1', 8080))
        self.assertTrue(vyos.utils.network.check_port_availability('127.0.0.1', 8080))
        self.assertTrue(vyos.utils.network.check_port_availability(None, 8080, protocol='udp'))
        # We do not have 192.0.2.1 configured on this system
        self.assertFalse(vyos.utils.network.check_port_availability('192.0.2.1', 443))
        # We do not have 2001:db8::1 configured on this system
        self.assertFalse(vyos.utils.network.check_port_availability('2001:db8::1', 80, protocol='udp'))
        # the default VRF is not a device and must behave like no VRF at all
        self.assertTrue(vyos.utils.network.check_port_availability('127.0.0.1', 8080, vrf='default'))

    def test_normalize_prefix(self):
        normalize_prefix = vyos.utils.network.normalize_prefix
        # canonical notation, host bits cleared - as FRR stores a route
        self.assertEqual(normalize_prefix('0.0.0.0/0'), '0.0.0.0/0')
        self.assertEqual(normalize_prefix('10.1.2.3/8'), '10.0.0.0/8')
        self.assertEqual(normalize_prefix('::/0'), '::/0')
        self.assertEqual(normalize_prefix('0::/0'), '::/0')
        self.assertEqual(normalize_prefix('::0/0'), '::/0')
        self.assertEqual(normalize_prefix('2001:0DB8::/32'), '2001:db8::/32')
        self.assertEqual(normalize_prefix('2001:db8::1/32'), '2001:db8::/32')
        self.assertEqual(normalize_prefix('2001:db8::1/128'), '2001:db8::1/128')
        # anything that cannot be parsed is returned as is
        for prefix in ['foo', '192.0.2.0', '192.0.2.0/33', '010.0.0.0/8', '::/x']:
            self.assertEqual(normalize_prefix(prefix), prefix)
