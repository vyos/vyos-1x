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

import json
import unittest

from psutil import process_iter
from ipaddress import IPv4Address
from ipaddress import IPv6Address
from ipaddress import IPv4Network
from ipaddress import IPv6Network
from base_vyostest_shim import VyOSUnitTestSHIM

from vyos.accel_ppp import accel_cmd
from vyos.accel_ppp import accel_out_parse
from vyos.configsession import ConfigSessionError
from vyos.ifconfig import PPPoEIf
from vyos.ifconfig.interface import link_local_prefix
from vyos.utils.dict import dict_search_recursive
from vyos.utils.file import read_file
from vyos.utils.misc import wait_for
from vyos.utils.network import get_interface_address
from vyos.utils.network import mac2eui64
from vyos.utils.process import rc_cmd
from vyos.xml_ref import default_value

config_file: str = '/etc/ppp/peers/{}'
base_path: list = ['interfaces', 'pppoe']
veth_path: list = ['interfaces', 'virtual-ethernet']
pppoe_server_path = ['service', 'pppoe-server']
connect_timeout: int = 20
# A SLAAC address only shows up once the peer answers the Router Solicitation.
# That is best effort and takes its own time after the link itself is up
autoconf_timeout: int = 60
name_servers: list = ['1.1.1.1', '2.2.2.2']
ipv4_pool: str = '100.64.0.0/18'
ipv6_pool: str = '2001:db8:8000::/48'
ipv6_pool_pd: str = '2001:db8:9000::/48'
pppoe_server_gateway: str = '100.64.0.1'
pppoe_server_port: int = 2001

def calculate_ipv6_interface_address(prefix: IPv6Network, sla_id: int, interface_id: int):
    # Ensure SLA-ID is 8 bits
    if not (0 <= sla_id <= 0xFF):
        raise ValueError('SLA-ID must be an 8-bit integer (0-255)')

    # Ensure Interface ID is 64 bits
    if not (0 <= interface_id <= 0xFFFFFFFFFFFFFFFF):
        raise ValueError('Interface ID must be a 64-bit integer')

    # Build the /64 subnet from the PD prefix len + SLA-ID
    subnet_int = int(prefix.network_address) | (sla_id << 64)

    # Calculate full interface address
    return IPv6Address(subnet_int | interface_id)

def get_config_value(interface, key):
    with open(config_file.format(interface), 'r') as f:
        for line in f:
            if line.startswith(key):
                return list(line.split())
    return []

def wait_for_interface(interface: str, timeout=connect_timeout) -> bool:
    """ Wait until PPPoE interface has been connected to the BRAS """
    from time import time
    from time import sleep
    from vyos.utils.network import get_interface_config

    start_time = time()
    while not get_interface_config(interface):
        sleep(0.250)
        if time() - start_time >= timeout:
            return False
    return True

def get_interface_addresses(interface, family) -> list:
    """ Return the list of addresses of a given family assigned to interface """
    tmp = get_interface_address(interface)
    if not tmp or 'addr_info' not in tmp:
        return []
    return [addr['local'] for addr in tmp['addr_info']
            if 'family' in addr and addr['family'] == family]

def has_global_ipv6_address(interface) -> bool:
    """ Check if the interface got a non link-local IPv6 address assigned """
    return any(not IPv6Address(addr).is_link_local
               for addr in get_interface_addresses(interface, 'inet6'))

def has_link_local_address(interface) -> bool:
    """ Check if the interface got a link-local IPv6 address assigned """
    return any(IPv6Address(addr).is_link_local
               for addr in get_interface_addresses(interface, 'inet6'))

def routes_via_interface(destination, interface) -> bool:
    """ Check if the kernel forwards traffic for destination via interface """
    rc, out = rc_cmd(f'ip -j route get {destination}')
    return rc == 0 and json.loads(out)[0].get('dev') == interface

def get_pppoe_server_sessions() -> list:
    """ Sessions known to the local accel-ppp PPPoE server """
    return accel_out_parse(accel_cmd(pppoe_server_port, 'show sessions '
                                     'ifname,username,ip,state,rx-pkts').splitlines())

# add a classmethod to setup a temporaray PPPoE server for "proper" validation
class PPPoEInterfaceTest(VyOSUnitTestSHIM.TestCase):
    @classmethod
    def setUpClass(cls):
        super(PPPoEInterfaceTest, cls).setUpClass()
        # ensure we can also run this test on a live system - so lets clean
        # out the current configuration :)
        cls.cli_delete(cls, base_path)
        cls.cli_delete(cls, veth_path)
        cls.cli_delete(cls, pppoe_server_path)

        cls._interfaces = ['pppoe10', 'pppoe20', 'pppoe30']
        cls._source_interface = 'veth102'
        pppoe_server_interface = 'veth101'

        cls.cli_set(cls, veth_path + [pppoe_server_interface, 'peer-name', cls._source_interface])
        cls.cli_set(cls, veth_path + [cls._source_interface, 'peer-name', pppoe_server_interface])

        cls.cli_set(cls, pppoe_server_path + ['authentication', 'mode', 'local'])
        cls.cli_set(cls, pppoe_server_path + ['client-ip-pool', 'IPv4-POOL', 'range', ipv4_pool])
        cls.cli_set(cls, pppoe_server_path + ['client-ipv6-pool', 'IPv6-POOL', 'prefix', ipv6_pool, 'mask', '64'])
        cls.cli_set(cls, pppoe_server_path + ['client-ipv6-pool', 'IPv6-POOL', 'delegate', ipv6_pool_pd, 'delegation-prefix', '56'])
        cls.cli_set(cls, pppoe_server_path + ['default-ipv6-pool', 'IPv6-POOL'])
        cls.cli_set(cls, pppoe_server_path + ['default-pool', 'IPv4-POOL'])
        cls.cli_set(cls, pppoe_server_path + ['gateway-address', pppoe_server_gateway])
        cls.cli_set(cls, pppoe_server_path + ['interface', pppoe_server_interface])
        for ns in name_servers:
            cls.cli_set(cls, pppoe_server_path + ['name-server', ns])
        cls.cli_set(cls, pppoe_server_path + ['ppp-options', 'disable-ccp'])
        cls.cli_set(cls, pppoe_server_path + ['ppp-options', 'ipv6', 'allow'])
        cls.cli_set(cls, pppoe_server_path + ['session-control', 'disable'])

        cls.u_p_dict = {}
        for interface in cls._interfaces:
            username = f'VyOS-user-{interface}'
            password = f'VyOS-passwd-{interface}'

            cls.cli_set(cls, pppoe_server_path + ['authentication', 'local-users',
                        'username', username, 'password', password])

            cls.u_p_dict[interface] = (username, password)

        # Start PPPoE server
        cls.cli_commit(cls)

    @classmethod
    def tearDownClass(cls):
        cls.cli_delete(cls, base_path)
        cls.cli_delete(cls, veth_path)
        cls.cli_delete(cls, pppoe_server_path)
        # Stop PPPoE server
        cls.cli_commit(cls)

        super(PPPoEInterfaceTest, cls).tearDownClass()

    def tearDown(self):
        self.cli_delete(base_path)
        self.cli_commit()

        # always forward to base class
        super().tearDown()

    def _verify_interface_address(self, interface):
        # Verify that the assigned IPv4/IPv6 addresses from the BRAS (PPPoE
        # server) are from the assigned pools - 'local' is our own address
        tmp = get_interface_address(interface)
        self.assertIn('addr_info', tmp)

        for addr_info in tmp['addr_info']:
            if 'family' not in addr_info:
                continue

            if addr_info['family'] == 'inet':
                # The PPPoE assigned IPv4 address must be from our pool
                self.assertIn(IPv4Address(addr_info['local']), IPv4Network(ipv4_pool))
            elif addr_info['family'] == 'inet6':
                # The PPPoE assigned IPv6 address must be from our pool
                ipv6 = IPv6Address(addr_info['local'])
                if not ipv6.is_link_local:
                    self.assertIn(ipv6, IPv6Network(ipv6_pool))

    def test_pppoe_client(self):
        # Check if PPPoE dialer can be configured and runs
        mtu = '1400'

        for interface in self._interfaces:
            (user, passwd) = self.u_p_dict[interface]

            self.cli_set(base_path + [interface, 'authentication', 'username', user])
            self.cli_set(base_path + [interface, 'authentication', 'password', passwd])
            self.cli_set(base_path + [interface, 'mtu', mtu])
            self.cli_set(base_path + [interface, 'no-peer-dns'])

            # check validate() - a source-interface is required
            with self.assertRaises(ConfigSessionError):
                self.cli_commit()
            self.cli_set(base_path + [interface, 'source-interface', self._source_interface])

        # commit changes
        self.cli_commit()

        # verify configuration file(s)
        for interface in self._interfaces:
            self.assertTrue(wait_for_interface(interface),
                            msg=f'Interface {interface} not found after {connect_timeout} seconds!')

            (user, passwd) = self.u_p_dict[interface]

            tmp = get_config_value(interface, 'mtu')[1]
            self.assertEqual(tmp, mtu)
            # MRU must default to MTU if not specified on CLI
            tmp = get_config_value(interface, 'mru')[1]
            self.assertEqual(tmp, mtu)
            tmp = get_config_value(interface, 'user')[1].replace('"', '')
            self.assertEqual(tmp, user)
            tmp = get_config_value(interface, 'password')[1].replace('"', '')
            self.assertEqual(tmp, passwd)
            tmp = get_config_value(interface, 'ifname')[1]
            self.assertEqual(tmp, interface)

            # Validate and verify assigned IP addresses
            self._verify_interface_address(interface)

            # validate that we have learned a default route
            tmp = self.getFRRopmode('show ip route 0.0.0.0/0', json=True)
            # Test if we have a default route 0.0.0.0/0 pointing to our PPPoE interface
            tmp = dict_search_recursive(tmp, 'interfaceName')
            self.assertTrue(any(iface == interface for (iface, _) in tmp))

    def test_pppoe_client_disabled_interface(self):
        # Check if PPPoE Client can be disabled
        for interface in self._interfaces:
            (user, passwd) = self.u_p_dict[interface]

            self.cli_set(base_path + [interface, 'authentication', 'username', user])
            self.cli_set(base_path + [interface, 'authentication', 'password', passwd])
            self.cli_set(base_path + [interface, 'source-interface', self._source_interface])
            self.cli_set(base_path + [interface, 'disable'])

        self.cli_commit()

        # Validate PPPoE client process - must not run as interfaces are disabled
        for interface in self._interfaces:
            running = False
            for proc in process_iter():
                if interface in proc.cmdline():
                    running = True
                    break
            self.assertFalse(running)

        # enable PPPoE interfaces
        for interface in self._interfaces:
            self.cli_delete(base_path + [interface, 'disable'])

        self.cli_commit()

    def test_pppoe_authentication(self):
        # When username or password is set - so must be the other
        for interface in self._interfaces:
            (user, passwd) = self.u_p_dict[interface]

            self.cli_set(base_path + [interface, 'address', 'dhcpv6'])
            self.cli_set(base_path + [interface, 'source-interface', self._source_interface])
            self.cli_set(base_path + [interface, 'ipv6', 'address', 'autoconf'])
            self.cli_set(base_path + [interface, 'authentication', 'username', user])

            # check validate() - if user is set, so must be the password
            with self.assertRaises(ConfigSessionError):
                self.cli_commit()

            self.cli_set(base_path + [interface, 'authentication', 'password', passwd])

        self.cli_commit()

        for interface in self._interfaces:
            self.assertTrue(wait_for_interface(interface),
                            msg=f'Interface {interface} not found after {connect_timeout} seconds!')

            # Validate and verify assigned IP addresses
            self._verify_interface_address(interface)

    def test_pppoe_dhcpv6pd(self):
        # Check if PPPoE dialer can be configured with DHCPv6-PD
        address = 1
        sla_id = 0xff

        for interface in self._interfaces:
            (user, passwd) = self.u_p_dict[interface]
            interface_id = ''.join(c for c in interface if c.isdigit())

            self.cli_set(base_path + [interface, 'authentication', 'username', user])
            self.cli_set(base_path + [interface, 'authentication', 'password', passwd])
            self.cli_set(base_path + [interface, 'no-default-route'])
            self.cli_set(base_path + [interface, 'no-peer-dns'])
            self.cli_set(base_path + [interface, 'source-interface', self._source_interface])
            self.cli_set(base_path + [interface, 'ipv6', 'address', 'autoconf'])

            # interface we will delegate to
            delegate_if = f'dum{interface_id}'
            self.cli_set(['interfaces', 'dummy', delegate_if])

            # prefix delegation stuff
            dhcpv6_pd_base = base_path + [interface, 'dhcpv6-options', 'pd', '0']
            self.cli_set(dhcpv6_pd_base + ['length', '56'])
            self.cli_set(dhcpv6_pd_base + ['interface', delegate_if, 'address'], value=str(address))
            self.cli_set(dhcpv6_pd_base + ['interface', delegate_if, 'sla-id'], value=str(sla_id))

        # commit changes
        self.cli_commit()

        for interface in self._interfaces:
            self.assertTrue(wait_for_interface(interface),
                            msg=f'Interface {interface} not found after {connect_timeout} seconds!')

            (user, passwd) = self.u_p_dict[interface]
            mtu_default = default_value(base_path + [interface, 'mtu'])

            tmp = get_config_value(interface, 'mtu')[1]
            self.assertEqual(tmp, mtu_default)
            tmp = get_config_value(interface, 'user')[1].replace('"', '')
            self.assertEqual(tmp, user)
            tmp = get_config_value(interface, 'password')[1].replace('"', '')
            self.assertEqual(tmp, passwd)
            tmp = get_config_value(interface, '+ipv6 ipv6cp-use-ipaddr')
            self.assertListEqual(tmp, ['+ipv6', 'ipv6cp-use-ipaddr'])

            # Validate and verify assigned IP addresses
            self._verify_interface_address(interface)

            # interface we delegated to
            delegate_if = f'dum{interface_id}'
            tmp = get_interface_address(delegate_if)
            self.assertIn('addr_info', tmp)

            # Verify IPv6 address received from out DHCPv6-PD
            for addr_info in tmp['addr_info']:
                if 'family' not in addr_info or addr_info['family'] != 'inet6':
                    continue

                # Skip link-local interface address
                ipv6 = IPv6Address(addr_info['local'])
                if ipv6.is_link_local:
                    continue

                # DHCPv6-PD assigned interface addres is of length /64
                self.assertEqual(addr_info['prefixlen'], 64)
                # Interface IP address must be within the PD pool
                self.assertIn(ipv6, IPv6Network(ipv6_pool_pd))
                # Get corresponding PD assigned prefix for this site/connection
                pd_prefix = IPv6Network(f"{ipv6}/56", strict=False)
                # Prefix must be within the PD pool
                self.assertTrue(pd_prefix.subnet_of(IPv6Network(ipv6_pool_pd)))

                gen_addr = calculate_ipv6_interface_address(pd_prefix, sla_id, address)
                self.assertEqual(gen_addr, ipv6)

            self.cli_delete(['interfaces', 'dummy', delegate_if])

    def test_pppoe_ipv6_link_local(self):
        # T9060: the IPv6 interface identifier of a PPP link is negotiated
        # with the peer via IPV6CP (RFC 5072). A second, EUI-64 derived
        # link-local address is unknown to the BRAS, and RFC 6724 source
        # address selection may pick it for e.g. DHCPv6-PD.
        for interface in self._interfaces:
            (user, passwd) = self.u_p_dict[interface]

            self.cli_set(base_path + [interface, 'authentication', 'username', user])
            self.cli_set(base_path + [interface, 'authentication', 'password', passwd])
            self.cli_set(base_path + [interface, 'no-peer-dns'])
            self.cli_set(base_path + [interface, 'source-interface', self._source_interface])
            # Only with the "ipv6" node present pppd is told to negotiate
            # IPV6CP - without it the peer config contains "noipv6"
            self.cli_set(base_path + [interface, 'ipv6', 'address', 'autoconf'])

        # commit changes
        self.cli_commit()

        for interface in self._interfaces:
            self.assertTrue(wait_for_interface(interface),
                            msg=f'Interface {interface} not found after {connect_timeout} seconds!')

            # pppd assigns the address once IPV6CP is done, which is not implied
            # by the interface being there - that already happens for IPCP
            self.assertTrue(wait_for(has_link_local_address, interface,
                                     interval=0.250, timeout=connect_timeout),
                            msg=f'Interface {interface} got no link-local address!')

        # An option which does not require a reconnect is applied to the
        # established session within the commit itself. Any address VyOS adds on
        # its own is thus on the interface by the time the commit returns - we
        # are no longer racing the hooks called when the link came up
        for interface in self._interfaces:
            self.cli_set(base_path + [interface, 'description', 'T9060'])
        self.cli_commit()

        for interface in self._interfaces:
            link_local = [addr for addr in get_interface_addresses(interface, 'inet6')
                          if IPv6Address(addr).is_link_local]

            # There must be exactly one link-local address - the one negotiated
            # via IPV6CP
            self.assertEqual(len(link_local), 1)

            # ... and it must not be the one derived from the synthetic MAC
            # address of the interface
            eui64 = mac2eui64(PPPoEIf(interface).get_mac(), link_local_prefix)
            self.assertNotIn(eui64, link_local)

            # Validate and verify assigned IP addresses
            self._verify_interface_address(interface)

    def test_pppoe_ipv6_autoconf_global_address(self):
        # A link with IPv6 autoconf picks up a global address from the Router
        # Advertisement of the BRAS. This is the only test depending on the
        # peer answering, thus it carries its own, more generous timeout
        for interface in self._interfaces:
            (user, passwd) = self.u_p_dict[interface]

            self.cli_set(base_path + [interface, 'authentication', 'username', user])
            self.cli_set(base_path + [interface, 'authentication', 'password', passwd])
            self.cli_set(base_path + [interface, 'no-peer-dns'])
            self.cli_set(base_path + [interface, 'source-interface', self._source_interface])
            self.cli_set(base_path + [interface, 'ipv6', 'address', 'autoconf'])

        self.cli_commit()

        for interface in self._interfaces:
            self.assertTrue(wait_for_interface(interface),
                            msg=f'Interface {interface} not found after {connect_timeout} seconds!')

            self.assertTrue(wait_for(has_global_ipv6_address, interface,
                                     interval=0.250, timeout=autoconf_timeout),
                            msg=f'Interface {interface} got no global IPv6 address!')

            # The address must come from the pool of the BRAS
            self._verify_interface_address(interface)

    def test_pppoe_ipv6_autoconf_without_router_advertisement(self):
        # T9354: When the link comes up with IPv6 autoconf enabled a Router
        # Solicitation is sent out. This is best effort - if the BRAS never
        # answers, rdisc6(8) blocks for the duration of all its retries and
        # then exits non-zero. Neither may stall or fail a commit.

        # Take the IPv6 pool away from the BRAS, so it neither assigns an
        # address to the link nor ever answers a Router Solicitation
        self.cli_delete(pppoe_server_path + ['default-ipv6-pool'])
        self.cli_commit()

        # Restore the BRAS IPv6 pool for the remaining tests - also when this
        # test fails. Cleanups run after tearDown(), so all clients are gone
        def restore_ipv6_pool():
            self.cli_set(pppoe_server_path + ['default-ipv6-pool', 'IPv6-POOL'])
            self.cli_commit()
        self.addCleanup(restore_ipv6_pool)

        for interface in self._interfaces:
            (user, passwd) = self.u_p_dict[interface]

            self.cli_set(base_path + [interface, 'authentication', 'username', user])
            self.cli_set(base_path + [interface, 'authentication', 'password', passwd])
            self.cli_set(base_path + [interface, 'no-peer-dns'])
            self.cli_set(base_path + [interface, 'source-interface', self._source_interface])
            self.cli_set(base_path + [interface, 'ipv6', 'address', 'autoconf'])

        self.cli_commit()

        for interface in self._interfaces:
            self.assertTrue(wait_for_interface(interface),
                            msg=f'Interface {interface} not found after {connect_timeout} seconds!')

            # The BRAS has no IPv6 to offer, so the link carries no global
            # address. IPV6CP is still negotiated, thus a link-local address
            # may show up at any time
            self.assertFalse(has_global_ipv6_address(interface))

        # Changing an option that does not require a reconnect updates the
        # established session in the very commit that changes it - this is
        # where the Router Solicitation is sent from, and this commit must
        # not fail although no Router Advertisement will be received
        for interface in self._interfaces:
            self.cli_set(base_path + [interface, 'address', 'dhcpv6'])

        self.cli_commit()

        # rdisc6(8) is still soliciting in the background - it must have been
        # detached from the commit into a transient systemd unit, thus it is
        # re-parented to PID 1 and none of our children
        for process in process_iter(['name', 'ppid']):
            if process.info['name'] == 'rdisc6':
                self.assertEqual(process.info['ppid'], 1)

    def test_pppoe_options(self):
        # Verify access-concentrator and service-name CLI options

        ac_name: str = 'ACN123'
        service_name: str = 'VyOS'

        self.cli_set(pppoe_server_path + ['access-concentrator', ac_name])
        self.cli_set(pppoe_server_path + ['service-name', service_name])
        self.cli_commit()

        # as this tests uniqueness - we only use one interface in this test
        interface = self._interfaces[0]
        (user, passwd) = self.u_p_dict[interface]

        host_uniq = 'cafe010203'

        self.cli_set(base_path + [interface, 'authentication', 'username', user])
        self.cli_set(base_path + [interface, 'authentication', 'password', passwd])
        self.cli_set(base_path + [interface, 'source-interface', self._source_interface])

        self.cli_set(base_path + [interface, 'access-concentrator', ac_name])
        self.cli_set(base_path + [interface, 'service-name', service_name])
        self.cli_set(base_path + [interface, 'host-uniq', host_uniq])

        # commit changes
        self.cli_commit()

        self.assertTrue(wait_for_interface(interface),
                        msg=f'Interface {interface} not found after {connect_timeout} seconds!')

        tmp = get_config_value(interface, 'pppoe-ac')[1]
        self.assertEqual(tmp, f'"{ac_name}"')
        tmp = get_config_value(interface, 'pppoe-service')[1]
        self.assertEqual(tmp, f'"{service_name}"')
        tmp = get_config_value(interface, 'pppoe-host-uniq')[1]
        self.assertEqual(tmp, f'"{host_uniq}"')

        # Validate and verify assigned IP addresses
        self._verify_interface_address(interface)

        self.cli_delete(pppoe_server_path + ['access-concentrator'])
        self.cli_delete(pppoe_server_path + ['service-name'])

    def test_pppoe_mtu_mru(self):
        # Check if PPPoE dialer can be configured and runs
        for interface in self._interfaces:
            (user, passwd) = self.u_p_dict[interface]
            mtu = '1400'
            mru = '1300'

            self.cli_set(base_path + [interface, 'authentication', 'username', user])
            self.cli_set(base_path + [interface, 'authentication', 'password', passwd])
            self.cli_set(base_path + [interface, 'mtu', mtu])
            self.cli_set(base_path + [interface, 'mru', '9000'])

            # check validate() - a source-interface is required
            with self.assertRaises(ConfigSessionError):
                self.cli_commit()
            self.cli_set(base_path + [interface, 'source-interface', self._source_interface])

            # check validate() - MRU needs to be less or equal then MTU
            with self.assertRaises(ConfigSessionError):
                self.cli_commit()
            self.cli_set(base_path + [interface, 'mru', mru])

        # commit changes
        self.cli_commit()

        # verify configuration file(s)
        for interface in self._interfaces:
            self.assertTrue(wait_for_interface(interface),
                            msg=f'Interface {interface} not found after {connect_timeout} seconds!')

            (user, passwd) = self.u_p_dict[interface]

            tmp = get_config_value(interface, 'mtu')[1]
            self.assertEqual(tmp, mtu)
            tmp = get_config_value(interface, 'mru')[1]
            self.assertEqual(tmp, mru)
            tmp = get_config_value(interface, 'user')[1].replace('"', '')
            self.assertEqual(tmp, user)
            tmp = get_config_value(interface, 'password')[1].replace('"', '')
            self.assertEqual(tmp, passwd)
            tmp = get_config_value(interface, 'ifname')[1]
            self.assertEqual(tmp, interface)

            # Validate and verify assigned IP addresses
            self._verify_interface_address(interface)

    def test_pppoe_connect_on_demand_default_route(self):
        # T9694: in connect-on-demand mode the default routes come from FRR,
        # pppd must not install its own and bypass default-route-distance
        interface = self._interfaces[0]
        user, passwd = self.u_p_dict[interface]
        distance = '250'

        self.cli_set(base_path + [interface, 'authentication', 'username', user])
        self.cli_set(base_path + [interface, 'authentication', 'password', passwd])
        self.cli_set(
            base_path + [interface, 'source-interface', self._source_interface]
        )
        self.cli_set(base_path + [interface, 'connect-on-demand'])
        self.cli_set(base_path + [interface, 'default-route-distance', distance])

        # T9713: pppd exits in demand mode whenever IPv6 is enabled
        for option in [['ipv6', 'address', 'autoconf'],
                       ['ipv6', 'address', 'interface-identifier', '::1'],
                       ['ipv6', 'adjust-mss', 'clamp-mss-to-pmtu'],
                       ['ipv6', 'disable-forwarding'],
                       ['dhcpv6-options', 'pd', '0', 'length', '56'],
                       ['address', 'dhcpv6']]:
            self.cli_set(base_path + [interface] + option)
            with self.assertRaises(ConfigSessionError):
                self.cli_commit()
            self.cli_delete(base_path + [interface, option[0]])

        # Deleting the last IPv6 option leaves an empty "ipv6 address" node
        self.cli_set(base_path + [interface, 'ipv6', 'address', 'autoconf'])
        self.cli_delete(base_path + [interface, 'ipv6', 'address', 'autoconf'])
        with self.assertRaises(ConfigSessionError):
            self.cli_commit()
        self.cli_delete(base_path + [interface, 'ipv6'])
        self.cli_commit()

        default_route = rf'ip route 0.0.0.0/0 {interface} tag 210 {distance}'
        default_route6 = rf'ipv6 route ::/0 {interface} tag 210 {distance}'

        # Whole-line match, "defaultroute" is a substring of "nodefaultroute"
        peer = read_file(config_file.format(interface)).splitlines()
        self.assertIn('demand', peer)
        self.assertIn('nodefaultroute', peer)
        self.assertIn('noipv6', peer)
        self.assertNotIn('defaultroute', peer)
        self.assertNotIn('defaultroute6', peer)

        frrconfig = self.getFRRconfig('')
        self.assertIn(default_route, frrconfig)
        self.assertNotIn(default_route6, frrconfig)

        self.cli_set(base_path + [interface, 'no-default-route'])
        self.cli_commit()

        peer = read_file(config_file.format(interface)).splitlines()
        self.assertIn('demand', peer)
        self.assertIn('nodefaultroute', peer)
        self.assertIn('noipv6', peer)
        self.assertNotIn('defaultroute', peer)
        self.assertNotIn('defaultroute6', peer)

        frrconfig = self.getFRRconfig('')
        self.assertNotIn(default_route, frrconfig)
        self.assertNotIn(default_route6, frrconfig)

    def test_pppoe_connect_on_demand_dial(self):
        # T9694: an on-demand backup link must only carry traffic while the
        # primary WAN is gone - neither before nor after it has been dialed
        interface = self._interfaces[0]
        user, passwd = self.u_p_dict[interface]
        static_base_path = ['protocols', 'static']
        # Stand-in for the primary WAN, no next-hop needed
        primary_path = static_base_path + ['route', '0.0.0.0/0', 'blackhole']
        destination = '203.0.113.9'

        def remove_static():
            self.cli_delete(static_base_path)
            self.cli_commit()
        self.addCleanup(remove_static)

        self.cli_set(primary_path + ['distance', '1'])
        self.cli_set(base_path + [interface, 'authentication', 'username', user])
        self.cli_set(base_path + [interface, 'authentication', 'password', passwd])
        self.cli_set(
            base_path + [interface, 'source-interface', self._source_interface]
        )
        self.cli_set(base_path + [interface, 'connect-on-demand'])
        self.cli_set(base_path + [interface, 'default-route-distance', '250'])
        self.cli_commit()

        self.assertTrue(wait_for_interface(interface),
                        msg=f'Interface {interface} not found after {connect_timeout} seconds!')
        self.assertFalse(wait_for(routes_via_interface, destination, interface),
                         msg=f'Undialed {interface} took over the default route')
        self.assertFalse(any(s['username'] == user for s in get_pppoe_server_sessions()),
                         msg='PPPoE session established before any traffic')

        # Primary WAN gone - traffic follows the backup default route
        self.cli_delete(primary_path)
        self.cli_commit()
        self.assertTrue(wait_for(routes_via_interface, destination, interface),
                        msg=f'No default route via {interface} without primary WAN')

        # The first packet triggers the dial, -w keeps trying until the peer
        # replies. Client and server share this system, so the reply comes
        # back via loopback - the server's packet counter proves the request
        # crossed the PPPoE link
        rc, out = rc_cmd(f'ping -c 1 -w {connect_timeout} {pppoe_server_gateway}')
        self.assertEqual(rc, 0, msg=f'Ping via on-demand {interface} failed: {out}')

        def session_active() -> bool:
            return any(s['username'] == user and s['state'] == 'active'
                       for s in get_pppoe_server_sessions())
        self.assertTrue(wait_for(session_active, timeout=connect_timeout),
                        msg=f'PPPoE server lists no active session for {user}')

        session = next(s for s in get_pppoe_server_sessions()
                       if s['username'] == user)
        self.assertIn(IPv4Address(session['ip']), IPv4Network(ipv4_pool))
        self.assertIn(session['ip'], get_interface_addresses(interface, 'inet'))
        self.assertGreater(int(session['rx-pkts']), 0,
                           msg='PPPoE server received no packets from the client')

        def primary_installed() -> bool:
            tmp = self.getFRRopmode('show ip route 0.0.0.0/0', json=True)
            return any(r.get('protocol') == 'static' and r.get('distance') == 1
                       and r.get('installed')
                       and any(nh.get('blackhole') for nh in r.get('nexthops', []))
                       for r in tmp.get('0.0.0.0/0', []))

        # Primary WAN back - it must win over the dialed backup link
        self.cli_set(primary_path + ['distance', '1'])
        self.cli_commit()
        self.assertTrue(wait_for(primary_installed),
                        msg='Primary default route not installed')
        self.assertFalse(wait_for(routes_via_interface, destination, interface),
                         msg=f'Dialed {interface} took over the default route')
        self.assertTrue(session_active(), msg='PPPoE session dropped')

    def test_pppoe_connect_on_demand_idle_timeout(self):
        # T9712: idle-timeout, local-address and remote-address were accepted
        # on the CLI but never handed to pppd
        interface = self._interfaces[0]
        user, passwd = self.u_p_dict[interface]
        idle_timeout = 5
        local_address = '100.64.77.15'
        remote_address = '100.64.77.1'

        self.cli_set(base_path + [interface, 'authentication', 'username', user])
        self.cli_set(base_path + [interface, 'authentication', 'password', passwd])
        self.cli_set(
            base_path + [interface, 'source-interface', self._source_interface]
        )
        self.cli_set(base_path + [interface, 'connect-on-demand'])
        self.cli_set(base_path + [interface, 'idle-timeout', str(idle_timeout)])
        self.cli_commit()

        peer = read_file(config_file.format(interface)).splitlines()
        self.assertIn('demand', peer)
        self.assertIn(f'idle {idle_timeout}', peer)

        self.assertTrue(wait_for_interface(interface),
                        msg=f'Interface {interface} not found after {connect_timeout} seconds!')

        def session_active() -> bool:
            return any(s['username'] == user and s['state'] == 'active'
                       for s in get_pppoe_server_sessions())

        # A single packet out of the interface triggers the dial. Its source is
        # the pre-dial placeholder address, so no reply is expected
        rc_cmd(f'ping -I {interface} -c 1 -W 1 {pppoe_server_gateway}')
        self.assertTrue(wait_for(session_active, timeout=connect_timeout),
                        msg=f'PPPoE server lists no active session for {user}')

        # pppd hangs up once the link has been idle for idle-timeout seconds
        self.assertTrue(wait_for(lambda: not session_active(),
                                 timeout=idle_timeout + connect_timeout),
                        msg=f'{interface} still connected after idle-timeout')

        self.cli_set(base_path + [interface, 'local-address', local_address])
        self.cli_set(base_path + [interface, 'remote-address', remote_address])
        self.cli_commit()

        peer = read_file(config_file.format(interface)).splitlines()
        self.assertIn(f'{local_address}:{remote_address}', peer)

        # In demand mode pppd configures the addresses before dialing
        self.assertTrue(wait_for(lambda: local_address in
                                 get_interface_addresses(interface, 'inet')),
                        msg=f'{interface} did not get local-address {local_address}')

    def test_pppoe_default_route_survives_static_deletion(self):
        # T6991/T9054: The PPPoE default route must not be withdrawn from FRR
        # when "protocols static" is deleted - only the statically configured
        # routes must disappear, the PPPoE-sourced default route must stay.
        # Both IPv4 and IPv6 default routes are rendered by vyos.frrender, so
        # they also survive any other FRR re-render.
        interface = self._interfaces[0]
        (user, passwd) = self.u_p_dict[interface]
        static_base_path = ['protocols', 'static']

        self.cli_set(base_path + [interface, 'authentication', 'username', user])
        self.cli_set(base_path + [interface, 'authentication', 'password', passwd])
        self.cli_set(base_path + [interface, 'source-interface', self._source_interface])
        self.cli_set(base_path + [interface, 'ipv6', 'address', 'autoconf'])
        self.cli_commit()

        self.assertTrue(wait_for_interface(interface),
                        msg=f'Interface {interface} not found after {connect_timeout} seconds!')

        default_route = rf'ip route 0.0.0.0/0 {interface} tag 210'
        default_route6 = rf'ipv6 route ::/0 {interface} tag 210'
        frrconfig = self.getFRRconfig('')
        self.assertIn(default_route, frrconfig)
        self.assertIn(default_route6, frrconfig)

        # Add an unrelated static route - this is what triggers "protocols
        # static" to exist on the CLI in the first place
        self.cli_set(static_base_path + ['route', '10.0.0.0/8', 'blackhole'])
        self.cli_commit()

        frrconfig = self.getFRRconfig('')
        self.assertIn(default_route, frrconfig)
        self.assertIn(default_route6, frrconfig)
        self.assertIn(r'ip route 10.0.0.0/8 blackhole', frrconfig)

        # Now delete "protocols static" entirely - the PPPoE default route
        # must remain in the FRR configuration (and thus in the RIB/FIB)
        self.cli_delete(static_base_path)
        self.cli_commit()

        frrconfig = self.getFRRconfig('')
        self.assertNotIn(r'ip route 10.0.0.0/8 blackhole', frrconfig)
        self.assertIn(default_route, frrconfig)
        self.assertIn(default_route6, frrconfig)

        # Deleting the PPPoE interface withdraws both default routes
        self.cli_delete(base_path + [interface])
        self.cli_commit()

        frrconfig = self.getFRRconfig('')
        self.assertNotIn(default_route, frrconfig)
        self.assertNotIn(default_route6, frrconfig)

if __name__ == '__main__':
    unittest.main(verbosity=2, failfast=VyOSUnitTestSHIM.TestCase.debug_on())
