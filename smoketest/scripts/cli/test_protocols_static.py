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

from time import sleep
from time import time
from base_vyostest_shim import VyOSUnitTestSHIM

from vyos.configsession import ConfigSessionError
from vyos.template import is_ipv6
from vyos.template import get_dhcp_router
from vyos.utils.network import get_interface_config
from vyos.utils.network import get_vrf_tableid
from vyos.utils.process import cmdl
from vyos.utils.process import process_named_running
from vyos.xml_ref import default_value

base_path = ['protocols', 'static']
vrf_path =  ['protocols', 'vrf']

routes = {
    '10.0.0.0/8' : {
        'next_hop' : {
            '192.0.2.100' : { 'distance' : '100' },
            '192.0.2.110' : { 'distance' : '110', 'interface' : 'eth0' },
            '192.0.2.120' : { 'distance' : '120', 'disable' : '' },
            '192.0.2.130' : { 'bfd' : '' },
            '192.0.2.131' : { 'bfd' : '',
                              'bfd_profile' : 'vyos1' },
            '192.0.2.140' : { 'bfd' : '',
                              'bfd_source' : '192.0.2.10',
                              'bfd_profile' : 'vyos2' },
        },
        'interface' : {
            'eth0'  : { 'distance' : '130' },
            'eth1'  : { 'distance' : '140' },
        },
        'blackhole' : { 'distance' : '250', 'tag' : '500' },
    },
    '172.16.0.0/12' : {
        'interface' : {
            'eth0'  : { 'distance' : '50', 'vrf' : 'black' },
            'eth1'  : { 'distance' : '60', 'vrf' : 'black' },
        },
        'blackhole' : { 'distance' : '90' },
    },
    '192.0.2.0/24' : {
        'interface' : {
            'eth0'  : { 'distance' : '50', 'vrf' : 'black' },
            'eth1'  : { 'disable' : '' },
        },
        'blackhole' : { 'distance' : '90' },
    },
    '100.64.0.0/16' : {
        'blackhole' : {},
    },
    '100.65.0.0/16' : {
        'reject'    : { 'distance' : '10', 'tag' : '200' },
    },
    '100.66.0.0/16' : {
        'blackhole' : {},
        'reject'    : { 'distance' : '10', 'tag' : '200' },
    },
    '100.67.0.0/16': {
        'interface': {
            'eth1': {'segments': '2001:db8:aaaa::700'},
        },
    },
    '100.68.0.0/16': {
        'next_hop': {
            '192.0.2.100': {
                'segments': '2001:db8:aaaa::400/2002::400/2003::400/2004::400'
            },
        },
    },
    '2001:db8:100::/40' : {
        'next_hop' : {
            '2001:db8::1' : { 'distance' : '10' },
            '2001:db8::2' : { 'distance' : '20', 'interface' : 'eth0' },
            '2001:db8::3' : { 'distance' : '30', 'disable' : '' },
            '2001:db8::4' : { 'bfd' : '' },
            '2001:db8::5' : { 'bfd_source' : '2001:db8::ffff' },
        },
        'interface' : {
            'eth0'  : { 'distance' : '40', 'vrf' : 'black' },
            'eth1'  : { 'distance' : '50', 'disable' : '' },
        },
        'blackhole' : { 'distance' : '250', 'tag' : '500' },
    },
    '2001:db8:200::/40' : {
        'interface' : {
            'eth0'  : { 'distance' : '40' },
            'eth1'  : { 'distance' : '50', 'disable' : '' },
        },
        'blackhole' : { 'distance' : '250', 'tag' : '500' },
    },
    '2001:db8:300::/40' : {
        'reject'    : { 'distance' : '250', 'tag' : '500' },
    },
    '2001:db8:400::/40' : {
        'next_hop' : {
            '2001:db8::400' : { 'segments' : '2001:db8:aaaa::400/2002::400/2003::400/2004::400' },
        },
    },
    '2001:db8:500::/40' : {
        'next_hop' : {
            '2001:db8::500' : { 'segments' : '2001:db8:aaaa::500/2002::500/2003::500/2004::500' },
        },
    },
    '2001:db8:600::/40' : {
        'interface' : {
            'eth0'  : { 'segments' : '2001:db8:aaaa::600/2002::600' },
        },
    },
    '2001:db8:700::/40' : {
        'interface' : {
            'eth1'  : { 'segments' : '2001:db8:aaaa::700' },
        },
    },
    '2001:db8::/32' : {
        'blackhole' : { 'distance' : '200', 'tag' : '600' }
    },
}

multicast_routes = {
    '224.0.0.0/24' : {
        'next_hop' : {
            '224.203.0.1' : { },
            '224.203.0.2' : { 'distance' : '110'},
        },
    },
    '224.1.0.0/24' : {
        'next_hop' : {
            '224.205.0.1' : { 'disable' : {} },
            '224.205.0.2' : { 'distance' : '110'},
        },
    },
    '224.2.0.0/24' : {
        'next_hop' : {
            '1.2.3.0' : { },
            '1.2.3.1' : { 'distance' : '110'},
        },
    },
    '224.10.0.0/24' : {
        'interface' : {
            'eth1' : { 'disable' : {} },
            'eth2' : { 'distance' : '110'},
        },
    },
    '224.11.0.0/24' : {
        'interface' : {
            'eth0' : { },
            'eth1' : { 'distance' : '10'},
        },
    },
    '224.12.0.0/24' : {
        'interface' : {
            'eth0' : { },
            'eth1' : { 'distance' : '200'},
        },
    },
}

tables = ['80', '81', '82']

class TestProtocolsStatic(VyOSUnitTestSHIM.TestCase):
    @classmethod
    def setUpClass(cls):
        super(TestProtocolsStatic, cls).setUpClass()
        cls.cli_delete(cls, base_path)
        cls.cli_delete(cls, ['vrf'])

    @classmethod
    def tearDownClass(cls):
        cls.cli_delete(cls, base_path)
        cls.cli_delete(cls, ['vrf'])
        super(TestProtocolsStatic, cls).tearDownClass()

    def tearDown(self):
        self.cli_delete(base_path)
        self.cli_delete(['vrf'])
        # left over when test_10 or test_11 fail halfway
        self.cli_delete(['interfaces', 'pppoe', 'pppoe10'])
        # left over when test_12 fails halfway
        self.cli_delete(['interfaces', 'ethernet', self.missing_ethernet])
        self.cli_commit()

        v4route = self.getFRRconfig('ip route')
        self.assertFalse(v4route)
        v6route = self.getFRRconfig('ipv6 route')
        self.assertFalse(v6route)

        # always forward to base class
        super().tearDown()

    def wait_for_dhcp_router(self, interface, timeout=30):
        """The DHCP client is started in the background (dhclient -nw), thus a
        commit returns before a lease was acquired. In addition, moving an
        interface into a VRF releases and re-acquires the lease. Wait until the
        DHCP hook reported a router for the given interface."""
        result, router = self.wait_for_result(
            lambda: get_dhcp_router(interface),
            lambda tmp: tmp is not None,
            pause=1,
            timeout=timeout,
        )
        self.assertTrue(
            result, f'No DHCP router received on interface "{interface}"'
        )
        return router

    def assert_in_frrconfig(self, needle, timeout=30, **kwargs):
        """Assert that needle shows up in the FRR configuration. A DHCP lease
        event reconciles the FRR configuration asynchronously via the dhclient
        hook, thus we can not check the configuration only once."""
        def check():
            frrconfig = self.getFRRconfig(**kwargs)
            if needle in frrconfig:
                return True
            return frrconfig

        result, frrconfig = self.wait_for_result(
            check, True, pause=1, timeout=timeout
        )
        self.assertTrue(
            result, f"Expected '{needle}' in FRR config:\n{frrconfig}"
        )

    def release_test_dhcp(self, interface):
        # tearDown asserts that no FRR static route remains. Drop the DHCP
        # default first. addCleanup runs after tearDown, so it is too late.
        self.cli_delete(['interfaces', 'ethernet', interface, 'address'])
        self.cli_commit()
        # timeout= waits for the process to appear. It does not bound how
        # long a still-running dhclient keeps this loop alive.
        deadline = time() + 10
        while process_named_running('dhclient', cmdline=interface):
            self.assertLess(time(), deadline, f'dhclient on {interface} did not stop')
            sleep(0.250)

    def run_same_address_renew(self, interface, router, metric):
        """Source the T9085 exit hook as dhclient-script would on RENEW.

        QEMU user-net DHCP (slirp) grants 86400 seconds and ignores a
        requested lease time, so T1 is twelve hours. dhclient handles
        only SIGINT and SIGTERM. SIGUSR1 kills the client, and
        Restart=always comes back through BOUND, which does not run
        this hook.
        """
        hook_env = os.environ.copy()
        hook_env.update(
            {
                'reason': 'RENEW',
                'interface': interface,
                'new_routers': router,
                'old_routers': router,
                'IF_METRIC': str(metric),
            }
        )
        hook_env.pop('new_rfc3442_classless_static_routes', None)
        hook_env.pop('VYOS_NO_DEFAULT_ROUTE', None)
        script = (
            'logmsg() { logger -t dhclient-script -- "$@"; }\n'
            '. /etc/dhcp/dhclient-enter-hooks.d/03-vyos-ipwrapper\n'
            '. /etc/dhcp/dhclient-exit-hooks.d/'
            '04-vyos-dhcp-renew-default-route\n'
        )
        cmdl(['bash', '-c', script], env=hook_env)

    def test_01_static(self):
        self.cli_set(['vrf', 'name', 'black', 'table', '43210'])
        for route, route_config in routes.items():
            route_type = 'route'
            if is_ipv6(route):
                route_type = 'route6'
            base = base_path + [route_type, route]
            if 'next_hop' in route_config:
                for next_hop, next_hop_config in route_config['next_hop'].items():
                    self.cli_set(base + ['next-hop', next_hop])
                    if 'disable' in next_hop_config:
                        self.cli_set(base + ['next-hop', next_hop, 'disable'])
                    if 'distance' in next_hop_config:
                        self.cli_set(base + ['next-hop', next_hop, 'distance', next_hop_config['distance']])
                    if 'interface' in next_hop_config:
                        self.cli_set(base + ['next-hop', next_hop, 'interface', next_hop_config['interface']])
                    if 'vrf' in next_hop_config:
                        self.cli_set(base + ['next-hop', next_hop, 'vrf', next_hop_config['vrf']])
                    if 'bfd' in next_hop_config:
                        self.cli_set(base + ['next-hop', next_hop, 'bfd'])
                        if 'bfd_profile' in next_hop_config:
                            self.cli_set(base + ['next-hop', next_hop, 'bfd', 'profile', next_hop_config['bfd_profile']])
                        if 'bfd_source' in next_hop_config:
                            self.cli_set(base + ['next-hop', next_hop, 'bfd', 'multi-hop', 'source-address', next_hop_config['bfd_source']])
                    if 'segments' in next_hop_config:
                        self.cli_set(base + ['next-hop', next_hop, 'segments', next_hop_config['segments']])

            if 'interface' in route_config:
                for interface, interface_config in route_config['interface'].items():
                    self.cli_set(base + ['interface', interface])
                    if 'disable' in interface_config:
                        self.cli_set(base + ['interface', interface, 'disable'])
                    if 'distance' in interface_config:
                        self.cli_set(base + ['interface', interface, 'distance', interface_config['distance']])
                    if 'vrf' in interface_config:
                        self.cli_set(base + ['interface', interface, 'vrf', interface_config['vrf']])
                    if 'segments' in interface_config:
                        self.cli_set(base + ['interface', interface, 'segments', interface_config['segments']])

            if 'blackhole' in route_config:
                self.cli_set(base + ['blackhole'])
                if 'distance' in route_config['blackhole']:
                    self.cli_set(base + ['blackhole', 'distance', route_config['blackhole']['distance']])
                if 'tag' in route_config['blackhole']:
                    self.cli_set(base + ['blackhole', 'tag', route_config['blackhole']['tag']])

            if 'reject' in route_config:
                self.cli_set(base + ['reject'])
                if 'distance' in route_config['reject']:
                    self.cli_set(base + ['reject', 'distance', route_config['reject']['distance']])
                if 'tag' in route_config['reject']:
                    self.cli_set(base + ['reject', 'tag', route_config['reject']['tag']])

            if {'blackhole', 'reject'} <= set(route_config):
                # Cannot use blackhole and reject at the same time
                with self.assertRaises(ConfigSessionError):
                    self.cli_commit()
                self.cli_delete(base + ['blackhole'])
                self.cli_delete(base + ['reject'])

        # commit changes
        self.cli_commit()

        # Verify FRR bgpd configuration
        frrconfig = self.getFRRconfig('ip route', end_marker='')

        # Verify routes
        for route, route_config in routes.items():
            ip_ipv6 = 'ip'
            if is_ipv6(route):
                ip_ipv6 = 'ipv6'

            if 'next_hop' in route_config:
                for next_hop, next_hop_config in route_config['next_hop'].items():
                    tmp = f'{ip_ipv6} route {route} {next_hop}'
                    if 'interface' in next_hop_config:
                        tmp += ' ' + next_hop_config['interface']
                    if 'distance' in next_hop_config:
                        tmp += ' ' + next_hop_config['distance']
                    if 'vrf' in next_hop_config:
                        tmp += ' nexthop-vrf ' + next_hop_config['vrf']
                    if 'bfd' in next_hop_config:
                        tmp += ' bfd'
                        if 'bfd_source' in next_hop_config:
                            tmp += ' multi-hop source ' + next_hop_config['bfd_source']
                        if 'bfd_profile' in next_hop_config:
                            tmp += ' profile ' + next_hop_config['bfd_profile']
                    if 'segments' in next_hop_config:
                        tmp += ' segments ' + next_hop_config['segments']

                    if 'disable' in next_hop_config:
                        self.assertNotIn(tmp, frrconfig)
                    else:
                        self.assertIn(tmp, frrconfig)

            if 'interface' in route_config:
                for interface, interface_config in route_config['interface'].items():
                    tmp = f'{ip_ipv6} route {route} {interface}'
                    if 'interface' in interface_config:
                        tmp += ' ' + interface_config['interface']
                    if 'distance' in interface_config:
                        tmp += ' ' + interface_config['distance']
                    if 'vrf' in interface_config:
                        tmp += ' nexthop-vrf ' + interface_config['vrf']
                    if 'segments' in interface_config:
                        tmp += ' segments ' + interface_config['segments']

                    if 'disable' in interface_config:
                        self.assertNotIn(tmp, frrconfig)
                    else:
                        self.assertIn(tmp, frrconfig)

            if {'blackhole', 'reject'} <= set(route_config):
                # Cannot use blackhole and reject at the same time
                # Config error validated above - skip this route
                continue

            if 'blackhole' in route_config:
                tmp = f'{ip_ipv6} route {route} blackhole'
                if 'tag' in route_config['blackhole']:
                    tmp += ' tag ' + route_config['blackhole']['tag']
                if 'distance' in route_config['blackhole']:
                    tmp += ' ' + route_config['blackhole']['distance']

                self.assertIn(tmp, frrconfig)

            if 'reject' in route_config:
                tmp = f'{ip_ipv6} route {route} reject'
                if 'tag' in route_config['reject']:
                    tmp += ' tag ' + route_config['reject']['tag']
                if 'distance' in route_config['reject']:
                    tmp += ' ' + route_config['reject']['distance']

                self.assertIn(tmp, frrconfig)

    def test_02_static_table(self):
        self.cli_set(['vrf', 'name', 'black', 'table', '43210'])
        for table in tables:
            for route, route_config in routes.items():
                route_type = 'route'
                if is_ipv6(route):
                    route_type = 'route6'
                base = base_path + ['table', table, route_type, route]

                if 'next_hop' in route_config:
                    for next_hop, next_hop_config in route_config['next_hop'].items():
                        self.cli_set(base + ['next-hop', next_hop])
                        if 'disable' in next_hop_config:
                            self.cli_set(base + ['next-hop', next_hop, 'disable'])
                        if 'distance' in next_hop_config:
                            self.cli_set(base + ['next-hop', next_hop, 'distance', next_hop_config['distance']])
                        if 'interface' in next_hop_config:
                            self.cli_set(base + ['next-hop', next_hop, 'interface', next_hop_config['interface']])
                        if 'vrf' in next_hop_config:
                            self.cli_set(base + ['next-hop', next_hop, 'vrf', next_hop_config['vrf']])


                if 'interface' in route_config:
                    for interface, interface_config in route_config['interface'].items():
                        self.cli_set(base + ['interface', interface])
                        if 'disable' in interface_config:
                            self.cli_set(base + ['interface', interface, 'disable'])
                        if 'distance' in interface_config:
                            self.cli_set(base + ['interface', interface, 'distance', interface_config['distance']])
                        if 'vrf' in interface_config:
                            self.cli_set(base + ['interface', interface, 'vrf', interface_config['vrf']])

                if 'blackhole' in route_config:
                    self.cli_set(base + ['blackhole'])
                    if 'distance' in route_config['blackhole']:
                        self.cli_set(base + ['blackhole', 'distance', route_config['blackhole']['distance']])
                    if 'tag' in route_config['blackhole']:
                        self.cli_set(base + ['blackhole', 'tag', route_config['blackhole']['tag']])

        # commit changes
        self.cli_commit()

        # Verify FRR bgpd configuration
        frrconfig = self.getFRRconfig('ip route', end_marker='')

        for table in tables:
            # Verify routes
            for route, route_config in routes.items():
                ip_ipv6 = 'ip'
                if is_ipv6(route):
                    ip_ipv6 = 'ipv6'

                if 'next_hop' in route_config:
                    for next_hop, next_hop_config in route_config['next_hop'].items():
                        tmp = f'{ip_ipv6} route {route} {next_hop}'
                        if 'interface' in next_hop_config:
                            tmp += ' ' + next_hop_config['interface']
                        if 'distance' in next_hop_config:
                            tmp += ' ' + next_hop_config['distance']
                        if 'vrf' in next_hop_config:
                            tmp += ' nexthop-vrf ' + next_hop_config['vrf']

                        tmp += ' table ' + table
                        if 'disable' in next_hop_config:
                            self.assertNotIn(tmp, frrconfig)
                        else:
                            self.assertIn(tmp, frrconfig)

                if 'interface' in route_config:
                    for interface, interface_config in route_config['interface'].items():
                        tmp = f'{ip_ipv6} route {route} {interface}'
                        if 'interface' in interface_config:
                            tmp += ' ' + interface_config['interface']
                        if 'distance' in interface_config:
                            tmp += ' ' + interface_config['distance']
                        if 'vrf' in interface_config:
                            tmp += ' nexthop-vrf ' + interface_config['vrf']

                        tmp += ' table ' + table
                        if 'disable' in interface_config:
                            self.assertNotIn(tmp, frrconfig)
                        else:
                            self.assertIn(tmp, frrconfig)

                if 'blackhole' in route_config:
                    tmp = f'{ip_ipv6} route {route} blackhole'
                    if 'tag' in route_config['blackhole']:
                        tmp += ' tag ' + route_config['blackhole']['tag']
                    if 'distance' in route_config['blackhole']:
                        tmp += ' ' + route_config['blackhole']['distance']

                    tmp += ' table ' + table
                    self.assertIn(tmp, frrconfig)


    def test_03_static_vrf(self):
        self.cli_set(['vrf', 'name', 'black', 'table', '43210'])
        # Create VRF instances and apply the static routes from above to FRR.
        # Re-read the configured routes and match them if they are programmed
        # properly. This also includes VRF leaking
        vrfs = {
            'red'   : { 'table' : '1000' },
            'green' : { 'table' : '2000' },
            'blue'  : { 'table' : '3000' },
        }

        for vrf, vrf_config in vrfs.items():
            vrf_base_path = ['vrf', 'name', vrf]
            self.cli_set(vrf_base_path + ['table', vrf_config['table']])

            for route, route_config in routes.items():
                route_type = 'route'
                if is_ipv6(route):
                    route_type = 'route6'
                route_base_path = vrf_base_path + ['protocols', 'static', route_type, route]

                if 'next_hop' in route_config:
                    for next_hop, next_hop_config in route_config['next_hop'].items():
                        self.cli_set(route_base_path + ['next-hop', next_hop])
                        if 'disable' in next_hop_config:
                            self.cli_set(route_base_path + ['next-hop', next_hop, 'disable'])
                        if 'distance' in next_hop_config:
                            self.cli_set(route_base_path + ['next-hop', next_hop, 'distance', next_hop_config['distance']])
                        if 'interface' in next_hop_config:
                            self.cli_set(route_base_path + ['next-hop', next_hop, 'interface', next_hop_config['interface']])
                        if 'vrf' in next_hop_config:
                            self.cli_set(route_base_path + ['next-hop', next_hop, 'vrf', next_hop_config['vrf']])
                        if 'segments' in next_hop_config:
                            self.cli_set(route_base_path + ['next-hop', next_hop, 'segments', next_hop_config['segments']])

                if 'interface' in route_config:
                    for interface, interface_config in route_config['interface'].items():
                        self.cli_set(route_base_path + ['interface', interface])
                        if 'disable' in interface_config:
                            self.cli_set(route_base_path + ['interface', interface, 'disable'])
                        if 'distance' in interface_config:
                            self.cli_set(route_base_path + ['interface', interface, 'distance', interface_config['distance']])
                        if 'vrf' in interface_config:
                            self.cli_set(route_base_path + ['interface', interface, 'vrf', interface_config['vrf']])
                        if 'segments' in interface_config:
                            self.cli_set(route_base_path + ['interface', interface, 'segments', interface_config['segments']])

                if 'blackhole' in route_config:
                    self.cli_set(route_base_path + ['blackhole'])
                    if 'distance' in route_config['blackhole']:
                        self.cli_set(route_base_path + ['blackhole', 'distance', route_config['blackhole']['distance']])
                    if 'tag' in route_config['blackhole']:
                        self.cli_set(route_base_path + ['blackhole', 'tag', route_config['blackhole']['tag']])

        # commit changes
        self.cli_commit()

        for vrf, vrf_config in vrfs.items():
            tmp = get_interface_config(vrf)

            # Compare VRF table ID
            self.assertEqual(get_vrf_tableid(vrf), int(vrf_config['table']))
            self.assertEqual(tmp['linkinfo']['info_kind'],          'vrf')

            # Verify FRR bgpd configuration
            frrconfig = self.getFRRconfig(f'vrf {vrf}', stop_section='^exit-vrf')
            self.assertIn(f'vrf {vrf}', frrconfig)

            # Verify routes
            for route, route_config in routes.items():
                ip_ipv6 = 'ip'
                if is_ipv6(route):
                    ip_ipv6 = 'ipv6'

                if 'next_hop' in route_config:
                    for next_hop, next_hop_config in route_config['next_hop'].items():
                        tmp = f'{ip_ipv6} route {route} {next_hop}'
                        if 'interface' in next_hop_config:
                            tmp += ' ' + next_hop_config['interface']
                        if 'distance' in next_hop_config:
                            tmp += ' ' + next_hop_config['distance']
                        if 'vrf' in next_hop_config:
                            tmp += ' nexthop-vrf ' + next_hop_config['vrf']
                        if 'segments' in next_hop_config:
                            tmp += ' segments ' + next_hop_config['segments']

                        if 'disable' in next_hop_config:
                            self.assertNotIn(tmp, frrconfig)
                        else:
                            self.assertIn(tmp, frrconfig)

                if 'interface' in route_config:
                    for interface, interface_config in route_config['interface'].items():
                        tmp = f'{ip_ipv6} route {route} {interface}'
                        if 'interface' in interface_config:
                            tmp += ' ' + interface_config['interface']
                        if 'distance' in interface_config:
                            tmp += ' ' + interface_config['distance']
                        if 'vrf' in interface_config:
                            tmp += ' nexthop-vrf ' + interface_config['vrf']
                        if 'segments' in interface_config:
                            tmp += ' segments ' + interface_config['segments']

                        if 'disable' in interface_config:
                            self.assertNotIn(tmp, frrconfig)
                        else:
                            self.assertIn(tmp, frrconfig)

                if 'blackhole' in route_config:
                    tmp = f'{ip_ipv6} route {route} blackhole'
                    if 'tag' in route_config['blackhole']:
                        tmp += ' tag ' + route_config['blackhole']['tag']
                    if 'distance' in route_config['blackhole']:
                        tmp += ' ' + route_config['blackhole']['distance']

                    self.assertIn(tmp, frrconfig)

    def test_04_static_multicast(self):
        for route, route_config in multicast_routes.items():
            if 'next_hop' in route_config:
                base = base_path + ['mroute', route]
                for next_hop, next_hop_config in route_config['next_hop'].items():
                    self.cli_set(base + ['next-hop', next_hop])
                    if 'distance' in next_hop_config:
                        self.cli_set(base + ['next-hop', next_hop, 'distance', next_hop_config['distance']])
                    if 'disable' in next_hop_config:
                        self.cli_set(base + ['next-hop', next_hop, 'disable'])

            if 'interface' in route_config:
                base = base_path + ['mroute', route]
                for next_hop, next_hop_config in route_config['interface'].items():
                    self.cli_set(base + ['interface', next_hop])
                    if 'distance' in next_hop_config:
                        self.cli_set(base + ['interface', next_hop, 'distance', next_hop_config['distance']])

        self.cli_commit()

        # Verify FRR configuration
        frrconfig = self.getFRRconfig('ip mroute', end_marker='')
        for route, route_config in multicast_routes.items():
            if 'next_hop' in route_config:
                for next_hop, next_hop_config in route_config['next_hop'].items():
                    tmp = f'ip mroute {route} {next_hop}'
                    if 'distance' in next_hop_config:
                        tmp += ' ' + next_hop_config['distance']
                    if 'disable' in next_hop_config:
                        self.assertNotIn(tmp, frrconfig)
                    else:
                        self.assertIn(tmp, frrconfig)

            if 'next_hop_interface' in route_config:
                for next_hop, next_hop_config in route_config['next_hop_interface'].items():
                    tmp = f'ip mroute {route} {next_hop}'
                    if 'distance' in next_hop_config:
                        tmp += ' ' + next_hop_config['distance']
                    if 'disable' in next_hop_config:
                        self.assertNotIn(tmp, frrconfig)
                    else:
                        self.assertIn(tmp, frrconfig)

    def test_05_dhcp_default_route(self):
        # When running via vyos-build under the QEMU environment a local DHCP
        # server is available. This test verifies that the default route is set.
        # When not running under the VyOS QEMU environment, this test is skipped.
        if not self.running_in_smoketest_harness():
            self.skipTest('Not running under VyOS CI/CD QEMU environment!')

        interface = 'eth0'
        interface_path = ['interfaces', 'ethernet', interface]
        default_distance = default_value(interface_path + ['dhcp-options', 'default-route-distance'])
        self.cli_set(interface_path + ['address', 'dhcp'])
        self.cli_commit()

        router = self.wait_for_dhcp_router(interface)
        route_str = f'ip route 0.0.0.0/0 {router} {interface} tag 210 {default_distance}'
        self.assert_in_frrconfig(route_str)

        # T6991: Default route is missing when there is no "protocols static"
        # CLI node entry
        self.cli_delete(base_path)
        # We can trigger a FRR reconfiguration and config re-rendering when
        # we simply disable IPv6 forwarding
        self.cli_set(['system', 'ipv6', 'disable-forwarding'])
        self.cli_commit()

        # Re-check FRR configuration that default route is still present
        self.assert_in_frrconfig(route_str)

        self.cli_delete(interface_path + ['address'])
        self.cli_commit()

        # Wait for dhclient to stop
        while process_named_running('dhclient', cmdline=interface, timeout=10):
            sleep(0.250)

    def test_06_dhcp_default_route_for_vrf(self):
        # When running via vyos-build under the QEMU environment a local DHCP
        # server is available. This test verifies that the default route is set.
        # When not running under the VyOS QEMU environment, this test is skipped.
        if not self.running_in_smoketest_harness():
            self.skipTest('Not running under VyOS CI/CD QEMU environment!')

        interface = 'eth0'
        vrf = 'red'
        vrf_path = ['vrf', 'name', vrf]
        interface_path = ['interfaces', 'ethernet', interface]
        self.cli_set(vrf_path + ['table', '1000'])
        default_distance = default_value(interface_path + ['dhcp-options', 'default-route-distance'])
        self.cli_set(interface_path + ['address', 'dhcp'])
        self.cli_set(interface_path + ['vrf', vrf])
        self.cli_commit()

        # Moving the interface into a VRF stops and restarts the DHCP client,
        # thus the lease is released and re-acquired - we must not read the
        # released (empty) lease information here
        router = self.wait_for_dhcp_router(interface)
        route_str = (
            rf'ip route 0.0.0.0/0 {router} {interface} tag 210 {default_distance}'
        )

        def check_default_route():
            frrconfig = self.getFRRconfig(f'vrf {vrf}', stop_section='^exit-vrf')
            if route_str in frrconfig:
                return True
            return frrconfig

        result, config = self.wait_for_result(
            check_default_route, True, pause=1, timeout=30
        )

        # First clean interfaces from VRF so that VRF can be deleted
        self.cli_delete(interface_path + ['address'])
        self.cli_delete(interface_path + ['vrf'])
        self.cli_commit()

        # now we can assert
        self.assertTrue(
            result,
            f"Expected '{route_str}' in FRR config, vrf section of FRR config:\n {config}",
        )

        # Wait for dhclient to stop
        while process_named_running('dhclient', cmdline=interface, timeout=10):
            sleep(0.250)

    def test_07_dhcp_interface_static_routes(self):
        # Test static routes using dhcp-interface option
        # When running via vyos-build under the QEMU environment a local DHCP
        # server is available. This test verifies that static routes with
        # dhcp-interface are configured correctly.
        if not self.running_in_smoketest_harness():
            self.skipTest('Not running under VyOS CI/CD QEMU environment!')

        dhcp_interface = 'eth0'
        interface_path = ['interfaces', 'ethernet', dhcp_interface]

        # Configure DHCP on the interface
        self.cli_set(interface_path + ['address', 'dhcp'])

        # Commit configuration
        self.cli_commit()

        # Wait for dhclient to receive an IP address and default gateway - the
        # dhcp-interface routes are rendered from the lease
        router = self.wait_for_dhcp_router(dhcp_interface)

        # Configure static routes with dhcp-interface
        dhcp_routes = {
            '10.10.0.0/16': {
                'dhcp_interface': [dhcp_interface],
            },
            '192.168.100.0/24': {
                'dhcp_interface': [dhcp_interface],
            },
        }

        # Configure the static routes
        for route, route_config in dhcp_routes.items():
            base = base_path + ['route', route]
            if 'dhcp_interface' in route_config:
                for dhcp_if in route_config['dhcp_interface']:
                    self.cli_set(base + ['dhcp-interface', dhcp_if])

        # Commit configuration
        self.cli_commit()

        # Verify that the DHCP hook interface list file is created
        dhcp_hook_iflist = '/tmp/static_dhcp_interfaces'
        self.assertTrue(
            os.path.exists(dhcp_hook_iflist),
            'DHCP hook interface list file should be created',
        )

        # Read the interface list file and verify it contains our interface
        with open(dhcp_hook_iflist, 'r') as f:
            interface_list = f.read().strip()
        self.assertIn(
            dhcp_interface,
            interface_list,
            f'Interface {dhcp_interface} should be in hook interface list',
        )

        # Verify FRR configuration contains the static routes with DHCP router
        for route in dhcp_routes.keys():
            expected_route = f'ip route {route} {router} {dhcp_interface}'
            self.assert_in_frrconfig(expected_route, start_section='ip route',
                                     end_marker='')

        # Test table-based routes with dhcp-interface
        table_id = '100'
        table_route = '10.20.0.0/16'
        table_base = base_path + ['table', table_id, 'route', table_route]
        self.cli_set(table_base + ['dhcp-interface', dhcp_interface])
        self.cli_commit()

        # Verify table route in FRR config
        expected_table_route = (
            f'ip route {table_route} {router} {dhcp_interface} table {table_id}'
        )
        self.assert_in_frrconfig(expected_table_route,
                                 start_section='ip route', end_marker='')

        # Clean up - remove DHCP configuration
        self.cli_delete(interface_path + ['address'])
        self.cli_commit()

        # Wait for dhclient to stop
        while process_named_running('dhclient', cmdline=dhcp_interface, timeout=10):
            sleep(0.250)

        # Verify that the hook interface list file is cleaned up when no dhcp-interface routes exist
        self.cli_delete(base_path)
        self.cli_commit()

        # The interface list file should be removed when no dhcp-interface routes are configured
        self.assertFalse(
            os.path.exists(dhcp_hook_iflist),
            'DHCP hook interface list file should be removed when no dhcp-interface routes exist',
        )

    def test_08_blackhole_same_distance_as_next_hop(self):
        if not get_interface_config('eth0'):
            self.skipTest('eth0 is not available on this test harness')

        # FRR staticd refuses a blackhole/reject route together with a
        # next-hop or interface route of the same distance for one prefix. This
        # must fail in verify() and not later in frr-reload.
        self.cli_set(['vrf', 'name', 'black', 'table', '43210'])

        vrf_path = ['vrf', 'name', 'black'] + base_path
        bases = [
            ('route', '203.0.113.0/24', '192.0.2.1', base_path),
            ('route6', '2001:db8:100::/48', '2001:db8::1', base_path),
            ('route', '203.0.113.0/24', '192.0.2.1', base_path + ['table', '80']),
            ('route6', '2001:db8:100::/48', '2001:db8::1', base_path + ['table', '80']),
            ('route', '203.0.113.0/24', '192.0.2.1', vrf_path),
        ]

        for route_type, prefix, next_hop, base in bases:
            path = base + [route_type, prefix]
            for discard in ['blackhole', 'reject']:
                # Both default to distance 1
                self.cli_set(path + [discard])
                self.cli_set(path + ['next-hop', next_hop])
                with self.assertRaisesRegex(ConfigSessionError, 'same distance'):
                    self.cli_commit()

                # The same applies to an interface route
                self.cli_delete(path + ['next-hop'])
                self.cli_set(path + ['interface', 'eth0'])
                with self.assertRaisesRegex(ConfigSessionError, 'same distance'):
                    self.cli_commit()

                # An explicit, equal distance is rejected as well
                self.cli_set(path + [discard, 'distance', '20'])
                self.cli_set(path + ['interface', 'eth0', 'distance', '20'])
                with self.assertRaisesRegex(ConfigSessionError, 'same distance'):
                    self.cli_commit()

                # A different distance is fine
                self.cli_set(path + ['interface', 'eth0', 'distance', '30'])
                self.cli_commit()

                # So is a disabled next-hop with the same distance
                self.cli_set(path + ['interface', 'eth0', 'distance', '20'])
                self.cli_set(path + ['interface', 'eth0', 'disable'])
                self.cli_commit()

                self.cli_delete(path)
                self.cli_commit()

        # The validator accepts leading zeros, 01 is the default distance 1
        path = base_path + ['route', '203.0.113.0/24']
        self.cli_set(path + ['blackhole'])
        self.cli_set(path + ['next-hop', '192.0.2.1', 'distance', '01'])
        with self.assertRaisesRegex(ConfigSessionError, 'same distance'):
            self.cli_commit()
        self.cli_delete(path)

        # A dhcp-interface route gets the default distance once the interface
        # has a gateway, so reject it already when it is configured
        self.cli_set(path + ['blackhole'])
        self.cli_set(path + ['dhcp-interface', 'eth0'])
        with self.assertRaisesRegex(ConfigSessionError, 'same distance'):
            self.cli_commit()
        self.cli_delete(path)
        self.cli_commit()

    def test_09_disabled_blackhole_next_to_next_hop(self):
        # A disabled blackhole/reject route is not rendered and does not
        # conflict with a next-hop of the same distance
        for discard in ['blackhole', 'reject']:
            path = base_path + ['route', '203.0.113.0/24']
            self.cli_set(path + [discard, 'disable'])
            self.cli_set(path + ['next-hop', '192.0.2.1'])
            self.cli_commit()

            frrconfig = self.getFRRconfig('ip route 203.0.113.0/24', end_marker='')
            self.assertIn('ip route 203.0.113.0/24 192.0.2.1', frrconfig)
            self.assertNotIn(discard, frrconfig)

            # Enabling it again is refused
            self.cli_delete(path + [discard, 'disable'])
            with self.assertRaisesRegex(ConfigSessionError, 'same distance'):
                self.cli_commit()

            self.cli_delete(path)
            self.cli_commit()

        # blackhole and reject at once are refused, a disabled one is not
        # rendered and does not count
        path = base_path + ['route', '203.0.113.0/24']
        self.cli_set(path + ['blackhole', 'disable'])
        self.cli_set(path + ['reject'])
        self.cli_commit()

        frrconfig = self.getFRRconfig('ip route 203.0.113.0/24', end_marker='')
        self.assertIn('ip route 203.0.113.0/24 reject', frrconfig)
        self.assertNotIn('blackhole', frrconfig)

        self.cli_delete(path + ['blackhole', 'disable'])
        with self.assertRaisesRegex(ConfigSessionError, 'both blackhole and reject'):
            self.cli_commit()
        self.cli_delete(path)

        # the same applies to a route in a table
        path = base_path + ['table', '80', 'route', '203.0.113.0/24']
        self.cli_set(path + ['blackhole', 'distance', '250'])
        self.cli_set(path + ['reject'])
        with self.assertRaisesRegex(ConfigSessionError, 'both blackhole and reject'):
            self.cli_commit()


    def assert_frrender_error(self, since, needle):
        # journald stores an entry asynchronously
        def errors():
            return cmdl(['sudo', 'journalctl', '--no-pager', '--quiet', '--output', 'cat',
                         '--priority', 'err', '--identifier', 'vyos-frrender',
                         '--since', f'@{since}'])
        found, output = self.wait_for_result(errors, lambda tmp: needle in tmp)
        self.assertTrue(found, f'{needle} not logged as an error, journal: {output!r}')

    def test_10_pppoe_default_route_drops_blackhole(self):
        if not get_interface_config('eth0'):
            self.skipTest('eth0 is not available on this test harness')

        # The default route of a PPPoE interface changes without a commit of
        # the static routes, FRR would refuse a blackhole route of the same
        # distance. The blackhole route is not rendered and an error is logged.
        start = int(time())
        interface_path = ['interfaces', 'pppoe', 'pppoe10']
        self.cli_set(interface_path + ['source-interface', 'eth0'])
        self.cli_set(interface_path + ['authentication', 'username', 'vyos'])
        self.cli_set(interface_path + ['authentication', 'password', 'vyos'])
        self.cli_set(interface_path + ['default-route-distance', '20'])
        self.cli_set(base_path + ['route', '0.0.0.0/0', 'blackhole'])
        self.cli_commit()

        frrconfig = self.getFRRconfig('ip route 0.0.0.0/0', end_marker='')
        self.assertIn('ip route 0.0.0.0/0 pppoe10 tag 210 20', frrconfig)
        self.assertIn('ip route 0.0.0.0/0 blackhole', frrconfig)

        # an interface-only commit to the distance of the blackhole route
        self.cli_set(interface_path + ['default-route-distance', '1'])
        self.cli_commit()

        frrconfig = self.getFRRconfig('ip route 0.0.0.0/0', end_marker='')
        self.assertIn('ip route 0.0.0.0/0 pppoe10 tag 210', frrconfig)
        self.assertNotIn('blackhole', frrconfig)
        self.assert_frrender_error(start, '"ip route 0.0.0.0/0 blackhole"')

        # another distance renders the blackhole route again
        self.cli_set(interface_path + ['default-route-distance', '20'])
        self.cli_commit()
        frrconfig = self.getFRRconfig('ip route 0.0.0.0/0', end_marker='')
        self.assertIn('ip route 0.0.0.0/0 blackhole', frrconfig)

        self.cli_delete(base_path)
        self.cli_delete(interface_path)
        self.cli_commit()

    def test_11_dhcp_default_route_drops_blackhole(self):
        # needs the DHCP server of the QEMU environment, see test_05
        if not self.running_in_smoketest_harness():
            self.skipTest('Not running under VyOS CI/CD QEMU environment!')

        start = int(time())
        interface = 'eth0'
        interface_path = ['interfaces', 'ethernet', interface]
        distance = default_value(interface_path + ['dhcp-options', 'default-route-distance'])
        self.cli_set(base_path + ['route', '0.0.0.0/0', 'blackhole', 'distance', distance])
        self.cli_set(interface_path + ['address', 'dhcp'])
        self.cli_commit()

        # the lease event renders the DHCP default route, the blackhole route
        # of the same distance is dropped
        router = self.wait_for_dhcp_router(interface)
        self.assert_in_frrconfig(f'ip route 0.0.0.0/0 {router} {interface} tag 210 {distance}')
        frrconfig = self.getFRRconfig('ip route 0.0.0.0/0', end_marker='')
        self.assertNotIn('blackhole', frrconfig)
        self.assert_frrender_error(start, f'"ip route 0.0.0.0/0 blackhole {distance}"')

        self.cli_delete(base_path)
        self.cli_delete(interface_path + ['address'])
        self.cli_commit()

        while process_named_running('dhclient', cmdline=interface, timeout=10):
            sleep(0.250)

    def test_12_route_committed_next_to_missing_interface(self):
        # T9515: an ethernet interface on the CLI whose NIC is missing fails
        # its own node. This must not keep the static route of the same
        # commit out of FRR.
        interface = self.missing_ethernet
        interface_path = ['interfaces', 'ethernet', interface]
        self.cli_set(interface_path + ['description', 'T9515'])
        self.cli_set(base_path + ['route', '198.51.100.0/24', 'blackhole'])
        with self.assertRaisesRegex(ConfigSessionError, f'Interface "{interface}" does not exist'):
            self.cli_commit()

        frrconfig = self.getFRRconfig('ip route 198.51.100.0/24', end_marker='')
        self.assertIn('ip route 198.51.100.0/24 blackhole', frrconfig)

        self.cli_delete(interface_path)

    def test_13_dhcp_renew_reinstalls_missing_default(self):
        # T9085: same-IP RENEW must reinstall a flushed IPv4 default.
        # eth0 has a DHCP server in the QEMU smoketest harness.
        if not self.running_in_smoketest_harness():
            self.skipTest('Not running under VyOS CI/CD QEMU environment!')

        interface = 'eth0'
        interface_path = ['interfaces', 'ethernet', interface]
        default_distance = default_value(
            interface_path + ['dhcp-options', 'default-route-distance']
        )
        started = False
        try:
            self.cli_set(interface_path + ['address', 'dhcp'])
            # A failed commit leaves the set in the session. tearDown does
            # not delete this node, so its commit would apply address dhcp.
            started = True
            self.cli_commit()

            router = self.wait_for_dhcp_router(interface)
            route_str = (
                f'ip route 0.0.0.0/0 {router} {interface} '
                f'tag 210 {default_distance}'
            )
            self.assert_in_frrconfig(route_str)

            cmdl(
                [
                    'vtysh',
                    '-c',
                    'configure terminal',
                    '-c',
                    (
                        'no ip route 0.0.0.0/0 '
                        f'{router} {interface} tag 210 {default_distance}'
                    ),
                ]
            )

            def default_gone():
                frrconfig = self.getFRRconfig()
                if route_str in frrconfig:
                    return False
                out = cmdl(['/usr/sbin/ip', '-4', 'route', 'show', 'default'])
                return not (router in out and interface in out)

            gone, _ = self.wait_for_result(default_gone, True, pause=1, timeout=30)
            self.assertTrue(gone, 'IPv4 default still present after vtysh delete')

            self.run_same_address_renew(interface, router, default_distance)
            self.assert_in_frrconfig(route_str)

            def kernel_has_default():
                out = cmdl(['/usr/sbin/ip', '-4', 'route', 'show', 'default'])
                return router in out and interface in out

            result, _ = self.wait_for_result(
                kernel_has_default, True, pause=1, timeout=30
            )
            self.assertTrue(result, 'IPv4 default not reinstalled after RENEW (T9085)')
        finally:
            if started:
                self.release_test_dhcp(interface)

    def test_14_dhcp_renew_reinstalls_kernel_only_loss(self):
        # T9085: FRR still has the default line and the kernel route is
        # gone. An identical vtysh add does not call static_install_path.
        # `ip route del` of zebra's own proto is put back (no
        # --allow_delete). Replace with proto boot, which is not a
        # selfroute, then delete that. The FRR line stays.
        if not self.running_in_smoketest_harness():
            self.skipTest('Not running under VyOS CI/CD QEMU environment!')

        interface = 'eth0'
        interface_path = ['interfaces', 'ethernet', interface]
        default_distance = default_value(
            interface_path + ['dhcp-options', 'default-route-distance']
        )
        started = False
        try:
            self.cli_set(interface_path + ['address', 'dhcp'])
            # A failed commit leaves the set in the session. tearDown does
            # not delete this node, so its commit would apply address dhcp.
            started = True
            self.cli_commit()

            router = self.wait_for_dhcp_router(interface)
            route_str = (
                f'ip route 0.0.0.0/0 {router} {interface} '
                f'tag 210 {default_distance}'
            )
            self.assert_in_frrconfig(route_str)

            cmdl(
                [
                    '/usr/sbin/ip',
                    '-4',
                    'route',
                    'replace',
                    'default',
                    'via',
                    router,
                    'dev',
                    interface,
                    'proto',
                    'boot',
                    'metric',
                    '20',
                ]
            )

            def boot_route_installed():
                # iproute2 omits the proto label for RTPROT_BOOT unless
                # details are requested. The route is still installed.
                out = cmdl(['/usr/sbin/ip', '-4', '-d', 'route', 'show', 'default'])
                return 'proto boot' in out and router in out and interface in out

            installed, _ = self.wait_for_result(
                boot_route_installed, True, pause=1, timeout=10
            )
            self.assertTrue(
                installed,
                'zebra put the DHCP default back after proto boot replace',
            )
            self.assertIn(route_str, self.getFRRconfig())

            cmdl(
                [
                    '/usr/sbin/ip',
                    '-4',
                    'route',
                    'del',
                    'default',
                    'via',
                    router,
                    'dev',
                    interface,
                    'proto',
                    'boot',
                ]
            )

            def kernel_gone_frr_kept():
                if route_str not in self.getFRRconfig():
                    return False
                out = cmdl(['/usr/sbin/ip', '-4', 'route', 'show', 'default'])
                return not (router in out and interface in out)

            gone, _ = self.wait_for_result(
                kernel_gone_frr_kept, True, pause=1, timeout=10
            )
            self.assertTrue(
                gone, 'kernel default still present or FRR line was removed'
            )

            self.run_same_address_renew(interface, router, default_distance)
            self.assert_in_frrconfig(route_str)

            def kernel_has_default():
                out = cmdl(['/usr/sbin/ip', '-4', 'route', 'show', 'default'])
                return router in out and interface in out

            result, _ = self.wait_for_result(
                kernel_has_default, True, pause=1, timeout=30
            )
            self.assertTrue(
                result,
                'kernel default missing after RENEW while FRR kept the line',
            )
        finally:
            if started:
                self.release_test_dhcp(interface)

if __name__ == '__main__':
    unittest.main(verbosity=2, failfast=VyOSUnitTestSHIM.TestCase.debug_on())
