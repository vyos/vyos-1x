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

from subprocess import Popen
from tempfile import NamedTemporaryFile

from base_interfaces_test import BasicInterfaceTest
from base_vyostest_shim import VyOSUnitTestSHIM

from vyos.configsession import ConfigSessionError
from vyos.utils.file import read_file
from vyos.utils.network import get_interface_config
from vyos.utils.process import rc_cmd
from vyos.template import inc_ip

remote_ip4 = '192.0.2.100'
remote_ip6 = '2001:db8::ffff'
source_if = 'dum2222'
source_if2 = 'dum2223'
mtu = 1476

class TunnelInterfaceTest(BasicInterfaceTest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._base_path = ['interfaces', 'tunnel']
        cls.local_v4 = '192.0.2.1'
        cls.local_v6 = '2001:db8::1'
        cls._options = {
            'tun10': ['encapsulation ipip', 'remote 192.0.2.10', 'source-address ' + cls.local_v4],
            'tun20': ['encapsulation gre',  'remote 192.0.2.20', 'source-address ' + cls.local_v4],
        }
        cls._interfaces = list(cls._options)
        # call base-classes classmethod
        super(TunnelInterfaceTest, cls).setUpClass()

        # create some test interfaces
        cls.cli_set(cls, ['interfaces', 'dummy', source_if, 'address', cls.local_v4 + '/32'])
        cls.cli_set(cls, ['interfaces', 'dummy', source_if, 'address', cls.local_v6 + '/128'])
        cls.cli_set(cls, ['interfaces', 'dummy', source_if2])

    @classmethod
    def tearDownClass(cls):
        cls.cli_delete(cls, ['interfaces', 'dummy', source_if])
        cls.cli_delete(cls, ['interfaces', 'dummy', source_if2])
        super().tearDownClass()

    def test_ipv4_encapsulations(self):
        # When running tests ensure that for certain encapsulation types the
        # local and remote IP address is actually an IPv4 address

        interface = f'tun1000'
        local_if_addr = f'10.10.200.1/24'
        for encapsulation in ['ipip', 'sit', 'gre', 'gretap']:
            self.cli_set(self._base_path + [interface, 'address', local_if_addr])
            self.cli_set(self._base_path + [interface, 'encapsulation', encapsulation])
            self.cli_set(self._base_path + [interface, 'source-address', self.local_v6])
            self.cli_set(self._base_path + [interface, 'remote', remote_ip6])

            # Encapsulation mode requires IPv4 source-address
            with self.assertRaises(ConfigSessionError):
                self.cli_commit()
            self.cli_set(self._base_path + [interface, 'source-address', self.local_v4])

            # Encapsulation mode requires IPv4 remote
            with self.assertRaises(ConfigSessionError):
                self.cli_commit()
            self.cli_set(self._base_path + [interface, 'remote', remote_ip4])
            self.cli_set(self._base_path + [interface, 'source-interface', source_if])

            # Source interface cannot be used with sit and gretap
            if encapsulation in ['sit', 'gretap']:
                with self.assertRaises(ConfigSessionError):
                    self.cli_commit()
                self.cli_delete(self._base_path + [interface, 'source-interface'])

            # Check if commit is ok
            self.cli_commit()

            conf = get_interface_config(interface)
            if encapsulation not in ['sit', 'gretap']:
                self.assertEqual(source_if, conf['link'])

            self.assertEqual(interface, conf['ifname'])
            self.assertEqual(mtu, conf['mtu'])
            self.assertEqual(encapsulation, conf['linkinfo']['info_kind'])
            self.assertEqual(self.local_v4, conf['linkinfo']['info_data']['local'])
            self.assertEqual(remote_ip4,    conf['linkinfo']['info_data']['remote'])
            self.assertTrue(conf['linkinfo']['info_data']['pmtudisc'])

            # cleanup this instance
            self.cli_delete(self._base_path + [interface])
            self.cli_commit()

    def test_ipv6_encapsulations(self):
        # When running tests ensure that for certain encapsulation types the
        # local and remote IP address is actually an IPv6 address

        interface = f'tun1010'
        local_if_addr = f'10.10.200.1/24'
        for encapsulation in ['ipip6', 'ip6ip6', 'ip6gre', 'ip6gretap']:
            self.cli_set(self._base_path + [interface, 'address', local_if_addr])
            self.cli_set(self._base_path + [interface, 'encapsulation', encapsulation])
            self.cli_set(self._base_path + [interface, 'source-address', self.local_v4])
            self.cli_set(self._base_path + [interface, 'remote', remote_ip4])

            # Encapsulation mode requires IPv6 source-address
            with self.assertRaises(ConfigSessionError):
                self.cli_commit()
            self.cli_set(self._base_path + [interface, 'source-address', self.local_v6])

            # Encapsulation mode requires IPv6 remote
            with self.assertRaises(ConfigSessionError):
                self.cli_commit()
            self.cli_set(self._base_path + [interface, 'remote', remote_ip6])

            # Configure Tunnel Source interface
            self.cli_set(self._base_path + [interface, 'source-interface', source_if])
            # Source interface cannot be used with ip6gretap
            if encapsulation in ['ip6gretap']:
                with self.assertRaises(ConfigSessionError):
                    self.cli_commit()
                self.cli_delete(self._base_path + [interface, 'source-interface'])

            # Check if commit is ok
            self.cli_commit()

            conf = get_interface_config(interface)
            if encapsulation not in ['ip6gretap']:
                self.assertEqual(source_if, conf['link'])

            self.assertEqual(interface, conf['ifname'])
            self.assertEqual(mtu, conf['mtu'])

            # Not applicable for ip6gre
            if 'proto' in conf['linkinfo']['info_data']:
                self.assertEqual(encapsulation, conf['linkinfo']['info_data']['proto'])

            # remap encapsulation protocol(s) only for ipip6, ip6ip6
            if encapsulation in ['ipip6', 'ip6ip6']:
                encapsulation = 'ip6tnl'

            self.assertEqual(encapsulation, conf['linkinfo']['info_kind'])
            self.assertEqual(self.local_v6, conf['linkinfo']['info_data']['local'])
            self.assertEqual(remote_ip6,    conf['linkinfo']['info_data']['remote'])

            # cleanup this instance
            self.cli_delete(self._base_path + [interface])
            self.cli_commit()

    def test_tunnel_parameters_gre(self):
        interface = f'tun1030'
        gre_key = '10'
        encapsulation = 'gre'
        tos = '20'

        self.cli_set(self._base_path + [interface, 'encapsulation', encapsulation])
        self.cli_set(self._base_path + [interface, 'source-address', self.local_v4])
        self.cli_set(self._base_path + [interface, 'remote', remote_ip4])

        self.cli_set(self._base_path + [interface, 'parameters', 'ip', 'no-pmtu-discovery'])
        self.cli_set(self._base_path + [interface, 'parameters', 'ip', 'key', gre_key])
        self.cli_set(self._base_path + [interface, 'parameters', 'ip', 'tos', tos])
        self.cli_set(self._base_path + [interface, 'parameters', 'ip', 'ttl', '0'])

        # Check if commit is ok
        self.cli_commit()

        conf = get_interface_config(interface)
        self.assertEqual(mtu,           conf['mtu'])
        self.assertEqual(interface,     conf['ifname'])
        self.assertEqual(encapsulation, conf['linkinfo']['info_kind'])
        self.assertEqual(self.local_v4, conf['linkinfo']['info_data']['local'])
        self.assertEqual(remote_ip4,    conf['linkinfo']['info_data']['remote'])
        self.assertEqual(0,             conf['linkinfo']['info_data']['ttl'])
        self.assertFalse(               conf['linkinfo']['info_data']['pmtudisc'])

    def test_gretap_parameters_change(self):
        interface = f'tun1040'
        gre_key = '10'
        encapsulation = 'gretap'
        tos = '20'

        self.cli_set(self._base_path + [interface, 'encapsulation', encapsulation])
        self.cli_set(self._base_path + [interface, 'source-address', self.local_v4])
        self.cli_set(self._base_path + [interface, 'remote', remote_ip4])

        # Check if commit is ok
        self.cli_commit()

        conf = get_interface_config(interface)
        self.assertEqual(mtu,           conf['mtu'])
        self.assertEqual(interface,     conf['ifname'])
        self.assertEqual(encapsulation, conf['linkinfo']['info_kind'])
        self.assertEqual(self.local_v4, conf['linkinfo']['info_data']['local'])
        self.assertEqual(remote_ip4,    conf['linkinfo']['info_data']['remote'])
        self.assertEqual(64,            conf['linkinfo']['info_data']['ttl'])

        # Change remote ip address (inc host by 2
        new_remote = inc_ip(remote_ip4, 2)
        self.cli_set(self._base_path + [interface, 'remote', new_remote])
        # Check if commit is ok
        self.cli_commit()

        conf = get_interface_config(interface)
        self.assertEqual(new_remote,    conf['linkinfo']['info_data']['remote'])

    def test_ipv6_parameters_change(self):
        # A change of "parameters ipv6" must reach an existing tunnel
        interface = 'tun1050'
        for encapsulation in ['ipip6', 'ip6ip6', 'ip6gre']:
            self.cli_set(self._base_path + [interface, 'encapsulation', encapsulation])
            self.cli_set(self._base_path + [interface, 'source-address', self.local_v6])
            self.cli_set(self._base_path + [interface, 'remote', remote_ip6])
            self.cli_commit()

            ipv6_path = self._base_path + [interface, 'parameters', 'ipv6']
            self.cli_set(ipv6_path + ['hoplimit', '32'])
            self.cli_set(ipv6_path + ['encaplimit', 'none'])
            self.cli_commit()

            info_data = get_interface_config(interface)['linkinfo']['info_data']
            self.assertEqual(32, info_data['ttl'])
            self.assertIn('ip6_tnl_f_ign_encap_limit', info_data)
            self.assertTrue(info_data['ip6_tnl_f_ign_encap_limit'])

            # back to the default values
            self.cli_delete(ipv6_path)
            self.cli_commit()

            info_data = get_interface_config(interface)['linkinfo']['info_data']
            self.assertEqual(64, info_data['ttl'])
            self.assertEqual(4, info_data['encap_limit'])

            self.cli_delete(self._base_path + [interface])
            self.cli_commit()

    def test_tunnel_option_deleted(self):
        # iproute2 keeps an option it is not handed when it changes a tunnel,
        # a deleted option without a default value must be gone nevertheless
        interface = 'tun1060'
        base = self._base_path + [interface]
        for encapsulation, parameter, delete in [
            # disabled PMTU discovery requires a TTL of 0, delete both or keep it
            ('gre', ['ip', 'no-pmtu-discovery'], ['parameters']),
            ('gre', ['ip', 'no-pmtu-discovery'], ['parameters', 'ip', 'no-pmtu-discovery']),
            ('ipip6', ['ipv6', 'flowlabel', '0x1234'], ['parameters']),
            ('ipip6', ['ipv6', 'flowlabel', 'inherit'], ['parameters']),
            ('ip6gre', ['ipv6', 'flowlabel', '0x1234'], ['parameters']),
            ('ip6gre', ['ipv6', 'flowlabel', 'inherit'], ['parameters']),
        ]:
            local, remote = self.local_v6, remote_ip6
            if encapsulation == 'gre':
                local, remote = self.local_v4, remote_ip4
            self.cli_set(base + ['encapsulation', encapsulation])
            self.cli_set(base + ['source-address', local])
            self.cli_set(base + ['source-interface', source_if])
            self.cli_set(base + ['remote', remote])
            self.cli_set(base + ['parameters'] + parameter)
            if encapsulation == 'gre':
                self.cli_set(base + ['parameters', 'ip', 'ttl', '0'])
            self.cli_commit()

            tmp = get_interface_config(interface)
            ifindex = tmp['ifindex']
            info_data = tmp['linkinfo']['info_data']
            self.assertEqual(source_if, info_data['link'])
            if encapsulation == 'gre':
                self.assertFalse(info_data['pmtudisc'])
            elif 'inherit' in parameter:
                self.assertIn('ip6_tnl_f_use_orig_flowlabel', info_data)
                self.assertTrue(info_data['ip6_tnl_f_use_orig_flowlabel'])
            else:
                self.assertEqual('0x01234', info_data['flowlabel'])

            self.cli_delete(base + delete)
            self.cli_commit()

            # changed in place, re-creating the tunnel would drop its QoS policy
            tmp = get_interface_config(interface)
            self.assertEqual(ifindex, tmp['ifindex'])
            info_data = tmp['linkinfo']['info_data']
            self.assertEqual(source_if, info_data['link'])
            if encapsulation == 'gre':
                self.assertTrue(info_data['pmtudisc'])
                ttl = 64 if delete == ['parameters'] else 0
                self.assertEqual(ttl, info_data['ttl'])
            else:
                self.assertEqual('0x00000', info_data['flowlabel'])
                self.assertNotIn('ip6_tnl_f_use_orig_flowlabel', info_data)

            self.cli_delete(base + ['source-address'])
            if encapsulation == 'gre':
                # only GRE tunnels work without a remote
                self.cli_delete(base + ['remote'])
            self.cli_commit()

            info_data = get_interface_config(interface)['linkinfo']['info_data']
            self.assertEqual(source_if, info_data['link'])
            self.assertEqual('any', info_data['local'])
            if encapsulation == 'gre':
                self.assertEqual('any', info_data['remote'])

            self.cli_delete(base)
            self.cli_commit()

    def test_erspan_v1(self):
        interface = f'tun1070'
        encapsulation = 'erspan'
        ip_key = '77'
        idx = '20'

        self.cli_set(self._base_path + [interface, 'encapsulation', encapsulation])
        self.cli_set(self._base_path + [interface, 'source-address', self.local_v4])
        self.cli_set(self._base_path + [interface, 'remote', remote_ip4])

        self.cli_set(self._base_path + [interface, 'parameters', 'erspan', 'index', idx])

        # ERSPAN requires ip key parameter
        with self.assertRaises(ConfigSessionError):
            self.cli_commit()
        self.cli_set(self._base_path + [interface, 'parameters', 'ip', 'key', ip_key])

        # Check if commit is ok
        self.cli_commit()

        conf = get_interface_config(interface)
        self.assertEqual(mtu,               conf['mtu'])
        self.assertEqual(interface,         conf['ifname'])
        self.assertEqual(encapsulation,     conf['linkinfo']['info_kind'])
        self.assertEqual(self.local_v4,     conf['linkinfo']['info_data']['local'])
        self.assertEqual(remote_ip4,        conf['linkinfo']['info_data']['remote'])
        self.assertEqual(64,                conf['linkinfo']['info_data']['ttl'])
        self.assertEqual(f'0.0.0.{ip_key}', conf['linkinfo']['info_data']['ikey'])
        self.assertEqual(f'0.0.0.{ip_key}', conf['linkinfo']['info_data']['okey'])
        self.assertEqual(int(idx),          conf['linkinfo']['info_data']['erspan_index'])
        # version defaults to 1
        self.assertEqual(1,                 conf['linkinfo']['info_data']['erspan_ver'])
        self.assertTrue(                    conf['linkinfo']['info_data']['iseq'])
        self.assertTrue(                    conf['linkinfo']['info_data']['oseq'])

        # Change remote ip address (inc host by 2
        new_remote = inc_ip(remote_ip4, 2)
        self.cli_set(self._base_path + [interface, 'remote', new_remote])
        # Check if commit is ok
        self.cli_commit()

        conf = get_interface_config(interface)
        self.assertEqual(new_remote,    conf['linkinfo']['info_data']['remote'])

    def test_ip6erspan_v2(self):
        interface = f'tun1070'
        encapsulation = 'ip6erspan'
        ip_key = '77'
        erspan_ver = 2
        direction = 'ingress'

        self.cli_set(self._base_path + [interface, 'encapsulation', encapsulation])
        self.cli_set(self._base_path + [interface, 'source-address', self.local_v6])
        self.cli_set(self._base_path + [interface, 'remote', remote_ip6])

        # ERSPAN requires ip key parameter
        with self.assertRaises(ConfigSessionError):
            self.cli_commit()
        self.cli_set(self._base_path + [interface, 'parameters', 'ip', 'key', ip_key])

        self.cli_set(self._base_path + [interface, 'parameters', 'erspan', 'version', str(erspan_ver)])

        # ERSPAN index is not valid on version 2
        self.cli_set(self._base_path + [interface, 'parameters', 'erspan', 'index', '10'])
        with self.assertRaises(ConfigSessionError):
            self.cli_commit()
        self.cli_delete(self._base_path + [interface, 'parameters', 'erspan', 'index'])

        # ERSPAN requires direction to be set
        with self.assertRaises(ConfigSessionError):
            self.cli_commit()
        self.cli_set(self._base_path + [interface, 'parameters', 'erspan', 'direction', direction])

        # Check if commit is ok
        self.cli_commit()

        conf = get_interface_config(interface)
        self.assertEqual(mtu,               conf['mtu'])
        self.assertEqual(interface,         conf['ifname'])
        self.assertEqual(encapsulation,     conf['linkinfo']['info_kind'])
        self.assertEqual(self.local_v6,     conf['linkinfo']['info_data']['local'])
        self.assertEqual(remote_ip6,        conf['linkinfo']['info_data']['remote'])
        self.assertEqual(64,                conf['linkinfo']['info_data']['ttl'])
        self.assertEqual(f'0.0.0.{ip_key}', conf['linkinfo']['info_data']['ikey'])
        self.assertEqual(f'0.0.0.{ip_key}', conf['linkinfo']['info_data']['okey'])
        self.assertEqual(erspan_ver,        conf['linkinfo']['info_data']['erspan_ver'])
        self.assertEqual(direction,         conf['linkinfo']['info_data']['erspan_dir'])
        self.assertTrue(                    conf['linkinfo']['info_data']['iseq'])
        self.assertTrue(                    conf['linkinfo']['info_data']['oseq'])

        # Change remote ip address (inc host by 2
        new_remote = inc_ip(remote_ip6, 2)
        self.cli_set(self._base_path + [interface, 'remote', new_remote])
        # Check if commit is ok
        self.cli_commit()

        conf = get_interface_config(interface)
        self.assertEqual(new_remote,    conf['linkinfo']['info_data']['remote'])

    def test_tunnel_src_any_gre_key(self):
        interface = f'tun1280'
        encapsulation = 'gre'
        src_addr = '0.0.0.0'
        key = '127'

        self.cli_set(self._base_path + [interface, 'encapsulation', encapsulation])
        self.cli_set(self._base_path + [interface, 'source-address', src_addr])
        # GRE key must be supplied with a 0.0.0.0 source address
        with self.assertRaises(ConfigSessionError):
            self.cli_commit()

        # A zero key on a single tunnel stays accepted for backwards
        # compatibility
        self.cli_set(self._base_path + [interface, 'parameters', 'ip', 'key', '0'])
        self.cli_commit()

        # It does not tell a second such tunnel apart, though
        self.cli_set(self._base_path + ['tun1281', 'encapsulation', encapsulation])
        self.cli_set(self._base_path + ['tun1281', 'source-address', src_addr])
        self.cli_set(self._base_path + ['tun1281', 'parameters', 'ip', 'key', '0'])
        with self.assertRaises(ConfigSessionError):
            self.cli_commit()

        self.cli_delete(self._base_path + ['tun1281'])
        self.cli_set(self._base_path + [interface, 'parameters', 'ip', 'key', key])

        self.cli_commit()

        # A remote address identifies the tunnel on its own, so a zero key is
        # no longer a problem
        self.cli_set(self._base_path + [interface, 'parameters', 'ip', 'key', '0'])
        self.cli_set(self._base_path + [interface, 'remote', remote_ip4])

        self.cli_commit()

    def test_multiple_gre_tunnel_same_remote(self):
        tunnels = {
            'tun10' : {
                'encapsulation' : 'gre',
                'source_interface' : source_if,
                'remote' : '1.2.3.4',
            },
            'tun20' : {
                'encapsulation' : 'gre',
                'source_interface' : source_if,
                'remote' : '1.2.3.4',
            },
        }

        for tunnel, tunnel_config in tunnels.items():
            self.cli_set(self._base_path + [tunnel, 'encapsulation', tunnel_config['encapsulation']])
            if 'source_interface' in tunnel_config:
                self.cli_set(self._base_path + [tunnel, 'source-interface', tunnel_config['source_interface']])
            if 'remote' in tunnel_config:
                self.cli_set(self._base_path + [tunnel, 'remote', tunnel_config['remote']])

        # GRE key must be supplied when two or more tunnels are formed to the same destination
        with self.assertRaises(ConfigSessionError):
            self.cli_commit()
        for tunnel, tunnel_config in tunnels.items():
            self.cli_set(self._base_path + [tunnel, 'parameters', 'ip', 'key', tunnel.lstrip('tun')])

        self.cli_commit()

        for tunnel, tunnel_config in tunnels.items():
            conf = get_interface_config(tunnel)
            ip_key = tunnel.lstrip('tun')

            self.assertEqual(tunnel_config['source_interface'], conf['link'])
            self.assertEqual(tunnel_config['encapsulation'],    conf['linkinfo']['info_kind'])
            self.assertEqual(tunnel_config['remote'],           conf['linkinfo']['info_data']['remote'])
            self.assertEqual(f'0.0.0.{ip_key}',                 conf['linkinfo']['info_data']['ikey'])
            self.assertEqual(f'0.0.0.{ip_key}',                 conf['linkinfo']['info_data']['okey'])

    def test_multiple_gre_tunnel_different_remote(self):
        tunnels = {
            'tun10' : {
                'encapsulation' : 'gre',
                'source_interface' : source_if,
                'remote' : '1.2.3.4',
            },
            'tun20' : {
                'encapsulation' : 'gre',
                'source_interface' : source_if,
                'remote' : '1.2.3.5',
            },
        }

        for tunnel, tunnel_config in tunnels.items():
            self.cli_set(self._base_path + [tunnel, 'encapsulation', tunnel_config['encapsulation']])
            if 'source_interface' in tunnel_config:
                self.cli_set(self._base_path + [tunnel, 'source-interface', tunnel_config['source_interface']])
            if 'remote' in tunnel_config:
                self.cli_set(self._base_path + [tunnel, 'remote', tunnel_config['remote']])

        self.cli_commit()

        for tunnel, tunnel_config in tunnels.items():
            conf = get_interface_config(tunnel)

            self.assertEqual(tunnel_config['source_interface'], conf['link'])
            self.assertEqual(tunnel_config['encapsulation'],    conf['linkinfo']['info_kind'])
            self.assertEqual(tunnel_config['remote'],           conf['linkinfo']['info_data']['remote'])

    def test_multiple_gre_tunnel_same_key_different_remote(self):
        # The Kernel identifies a tunnel by local address, remote address,
        # source-interface and key - a differing remote address is enough to
        # make both tunnels unique, even if they share one GRE key
        ip_key = '10'
        tunnels = {
            'tun10': '1.2.3.4',
            'tun20': '1.2.3.5',
        }

        for tunnel, remote in tunnels.items():
            self.cli_set(self._base_path + [tunnel, 'encapsulation', 'gre'])
            self.cli_set(self._base_path + [tunnel, 'source-address', self.local_v4])
            self.cli_set(self._base_path + [tunnel, 'remote', remote])
            self.cli_set(self._base_path + [tunnel, 'parameters', 'ip', 'key', ip_key])

        self.cli_commit()

        for tunnel, remote in tunnels.items():
            conf = get_interface_config(tunnel)

            self.assertEqual('gre', conf['linkinfo']['info_kind'])
            self.assertEqual(self.local_v4, conf['linkinfo']['info_data']['local'])
            self.assertEqual(remote, conf['linkinfo']['info_data']['remote'])
            self.assertEqual(f'0.0.0.{ip_key}', conf['linkinfo']['info_data']['ikey'])
            self.assertEqual(f'0.0.0.{ip_key}', conf['linkinfo']['info_data']['okey'])

    def test_multiple_gre_tunnel_same_key_different_source_interface(self):
        # Tunnels bound to different source-interfaces are distinct for the
        # Kernel, thus they are free to share one GRE key
        ip_key = '20'
        tunnels = {
            'tun10': source_if,
            'tun20': source_if2,
        }

        for tunnel, interface in tunnels.items():
            self.cli_set(self._base_path + [tunnel, 'encapsulation', 'gre'])
            self.cli_set(self._base_path + [tunnel, 'source-interface', interface])
            self.cli_set(self._base_path + [tunnel, 'parameters', 'ip', 'key', ip_key])

        self.cli_commit()

        for tunnel, interface in tunnels.items():
            conf = get_interface_config(tunnel)

            self.assertEqual(interface, conf['link'])
            self.assertEqual('gre', conf['linkinfo']['info_kind'])
            self.assertEqual(f'0.0.0.{ip_key}', conf['linkinfo']['info_data']['ikey'])
            self.assertEqual(f'0.0.0.{ip_key}', conf['linkinfo']['info_data']['okey'])

    def test_multiple_gre_tunnel_any_remote(self):
        # The Kernel stores an unset remote address as the any address, thus
        # "remote 0.0.0.0" and an unset remote must be treated alike - creating
        # both would fail with "add tunnel "gre0" failed: File exists"
        ip_key = '30'

        for tunnel in ['tun10', 'tun20']:
            self.cli_set(self._base_path + [tunnel, 'encapsulation', 'gre'])
            self.cli_set(self._base_path + [tunnel, 'source-address', self.local_v4])
            self.cli_set(self._base_path + [tunnel, 'parameters', 'ip', 'key', ip_key])
        self.cli_set(self._base_path + ['tun10', 'remote', '0.0.0.0'])

        # Both tunnels resolve to the same Kernel tunnel - this must be rejected
        with self.assertRaises(ConfigSessionError):
            self.cli_commit()

        # A differing key makes them unique again
        self.cli_set(self._base_path + ['tun20', 'parameters', 'ip', 'key', '31'])
        self.cli_commit()

    def test_multiple_gre_tunnel_keyless_and_keyed(self):
        # A keyless tunnel is distinct from a keyed one even when both share
        # the same local and remote address - the Kernel only matches a tunnel
        # carrying no key against another tunnel carrying no key
        ip_key = '40'

        for tunnel in ['tun10', 'tun20']:
            self.cli_set(self._base_path + [tunnel, 'encapsulation', 'gre'])
            self.cli_set(self._base_path + [tunnel, 'source-address', self.local_v4])
        self.cli_set(self._base_path + ['tun20', 'remote', '0.0.0.0'])
        self.cli_set(self._base_path + ['tun20', 'parameters', 'ip', 'key', ip_key])

        self.cli_commit()

        # Re-verifying the keyless tunnel must keep succeeding - if it does not,
        # the next commit touching it fails and it is lost on the next boot
        self.cli_set(self._base_path + ['tun10', 'description', 'foo'])
        self.cli_commit()

        conf = get_interface_config('tun10')
        self.assertEqual('gre', conf['linkinfo']['info_kind'])
        self.assertEqual(self.local_v4, conf['linkinfo']['info_data']['local'])
        self.assertNotIn('ikey', conf['linkinfo']['info_data'])

        conf = get_interface_config('tun20')
        self.assertEqual('gre', conf['linkinfo']['info_kind'])
        self.assertEqual(self.local_v4, conf['linkinfo']['info_data']['local'])
        self.assertEqual(f'0.0.0.{ip_key}', conf['linkinfo']['info_data']['ikey'])
        self.assertEqual(f'0.0.0.{ip_key}', conf['linkinfo']['info_data']['okey'])

    def test_multiple_gre_tunnel_keyless_different_source_interface(self):
        # Tunnels bound to different source-interfaces stay distinct for the
        # Kernel even when they share one local and remote address - "dev" is
        # compared as the tunnel link index - so no GRE key is needed to tell
        # them apart
        remote = '1.2.3.4'
        tunnels = {
            'tun10': source_if,
            'tun20': source_if2,
        }

        for tunnel, interface in tunnels.items():
            self.cli_set(self._base_path + [tunnel, 'encapsulation', 'gre'])
            self.cli_set(self._base_path + [tunnel, 'source-address', self.local_v4])
            self.cli_set(self._base_path + [tunnel, 'source-interface', interface])
            self.cli_set(self._base_path + [tunnel, 'remote', remote])

        self.cli_commit()

        for tunnel, interface in tunnels.items():
            conf = get_interface_config(tunnel)

            self.assertEqual(interface, conf['link'])
            self.assertEqual('gre', conf['linkinfo']['info_kind'])
            self.assertEqual(self.local_v4, conf['linkinfo']['info_data']['local'])
            self.assertEqual(remote, conf['linkinfo']['info_data']['remote'])
            self.assertNotIn('ikey', conf['linkinfo']['info_data'])

    def test_multiple_gre_tunnel_zero_key(self):
        # Carrying neither a source-address nor a remote, these tunnels are only
        # told apart by their key - and a zero key does not do that, it cannot be
        # told from an unset one on receive. A non-zero key can
        for tunnel in ['tun10', 'tun20']:
            self.cli_set(self._base_path + [tunnel, 'encapsulation', 'gre'])
            self.cli_set(self._base_path + [tunnel, 'source-interface', source_if])
        self.cli_set(self._base_path + ['tun20', 'parameters', 'ip', 'key', '0'])

        with self.assertRaises(ConfigSessionError):
            self.cli_commit()

        self.cli_set(self._base_path + ['tun20', 'parameters', 'ip', 'key', '50'])
        self.cli_commit()

        conf = get_interface_config('tun20')
        self.assertEqual('0.0.0.50', conf['linkinfo']['info_data']['ikey'])
        self.assertEqual('0.0.0.50', conf['linkinfo']['info_data']['okey'])

        # Dropping back to a zero key must be rejected just the same. Only the
        # tunnel which changed is verified again here, so this is the case a
        # check trusting its own zero key - but not the neighbours - lets
        # through: both tunnels commit, and every later commit touching the
        # keyless one is refused from then on
        self.cli_set(self._base_path + ['tun20', 'parameters', 'ip', 'key', '0'])

        with self.assertRaises(ConfigSessionError):
            self.cli_commit()

    def test_multiple_gre_tunnel_zero_key_with_endpoints(self):
        # A zero key does tell a tunnel apart from a keyless one as soon as a
        # local or a remote address is set - the Kernel then matches through
        # ip_tunnel_key_match(), which tests the flag saying that a key is set
        # before it compares the value
        for tunnel in ['tun10', 'tun20']:
            self.cli_set(self._base_path + [tunnel, 'encapsulation', 'gre'])
            self.cli_set(self._base_path + [tunnel, 'source-address', self.local_v4])
        self.cli_set(self._base_path + ['tun20', 'parameters', 'ip', 'key', '0'])

        # The same holds when it is the remote address which identifies them
        for tunnel in ['tun30', 'tun40']:
            self.cli_set(self._base_path + [tunnel, 'encapsulation', 'gre'])
            self.cli_set(self._base_path + [tunnel, 'source-interface', source_if])
            self.cli_set(self._base_path + [tunnel, 'remote', remote_ip4])
        self.cli_set(self._base_path + ['tun40', 'parameters', 'ip', 'key', '0'])

        self.cli_commit()

        # Re-verifying the keyless tunnels must keep succeeding - if it does
        # not, the next commit touching them fails and they are lost on the
        # next boot
        for tunnel in ['tun10', 'tun30']:
            self.cli_set(self._base_path + [tunnel, 'description', 'foo'])

        self.cli_commit()

        for tunnel in ['tun10', 'tun20']:
            conf = get_interface_config(tunnel)

            self.assertEqual('gre', conf['linkinfo']['info_kind'])
            self.assertEqual(self.local_v4, conf['linkinfo']['info_data']['local'])

        for tunnel in ['tun30', 'tun40']:
            conf = get_interface_config(tunnel)

            self.assertEqual(source_if, conf['link'])
            self.assertEqual('gre', conf['linkinfo']['info_kind'])
            self.assertEqual(remote_ip4, conf['linkinfo']['info_data']['remote'])

        # The keyless tunnels must have stayed keyless. That the commit went
        # through at all is what proves the zero key reached the Kernel with its
        # flag set - dropped, it would have left two keyless tunnels sharing one
        # endpoint and the second of them could not have been created
        for tunnel in ['tun10', 'tun30']:
            conf = get_interface_config(tunnel)

            self.assertNotIn('ikey', conf['linkinfo']['info_data'])

    def test_gre_and_gretap_tunnel_same_key(self):
        # The Kernel keeps gre and gretap tunnels in tables of their own, so
        # both may share local address, remote address and GRE key
        ip_key = '60'
        tunnels = {
            'tun10': 'gre',
            'tun20': 'gretap',
        }

        for tunnel, encapsulation in tunnels.items():
            self.cli_set(self._base_path + [tunnel, 'encapsulation', encapsulation])
            self.cli_set(self._base_path + [tunnel, 'source-address', self.local_v4])
            self.cli_set(self._base_path + [tunnel, 'remote', remote_ip4])
            self.cli_set(self._base_path + [tunnel, 'parameters', 'ip', 'key', ip_key])

        self.cli_commit()

        for tunnel, encapsulation in tunnels.items():
            conf = get_interface_config(tunnel)

            self.assertEqual(encapsulation, conf['linkinfo']['info_kind'])
            self.assertEqual(self.local_v4, conf['linkinfo']['info_data']['local'])
            self.assertEqual(remote_ip4, conf['linkinfo']['info_data']['remote'])
            self.assertEqual(f'0.0.0.{ip_key}', conf['linkinfo']['info_data']['ikey'])

    def test_tunnel_gre_key_leading_zero(self):
        # iproute2 parses the key with strtoul(3) and base 0, so a leading zero
        # makes it octal - "00" is the very same zero key as "0" and must
        # collide with it on a tunnel which carries no endpoint at all
        interface = 'tun1281'

        for tunnel in ['tun1280', interface]:
            self.cli_set(self._base_path + [tunnel, 'encapsulation', 'gre'])
            self.cli_set(self._base_path + [tunnel, 'source-address', '0.0.0.0'])
        self.cli_set(self._base_path + ['tun1280', 'parameters', 'ip', 'key', '0'])
        self.cli_set(self._base_path + [interface, 'parameters', 'ip', 'key', '00'])

        with self.assertRaises(ConfigSessionError):
            self.cli_commit()

        self.cli_delete(self._base_path + ['tun1280'])

        # "010" is octal 8 and does identify the tunnel
        self.cli_set(self._base_path + [interface, 'parameters', 'ip', 'key', '010'])

        self.cli_commit()

        conf = get_interface_config(interface)
        self.assertEqual('0.0.0.8', conf['linkinfo']['info_data']['ikey'])

    def test_tunnel_gre_key_octal_collision(self):
        # "010" reaches the Kernel as 8, thus it collides with a plain "8" on an
        # otherwise identical tunnel although the two strings differ
        for tunnel in ['tun10', 'tun20']:
            self.cli_set(self._base_path + [tunnel, 'encapsulation', 'gre'])
            self.cli_set(self._base_path + [tunnel, 'source-address', self.local_v4])
        self.cli_set(self._base_path + ['tun10', 'parameters', 'ip', 'key', '010'])
        self.cli_set(self._base_path + ['tun20', 'parameters', 'ip', 'key', '8'])

        with self.assertRaises(ConfigSessionError):
            self.cli_commit()

        # "010" and "10" are 8 and 10 - different keys, so both tunnels fit
        self.cli_set(self._base_path + ['tun20', 'parameters', 'ip', 'key', '10'])

        self.cli_commit()

        self.assertEqual(
            '0.0.0.8', get_interface_config('tun10')['linkinfo']['info_data']['ikey']
        )
        self.assertEqual(
            '0.0.0.10', get_interface_config('tun20')['linkinfo']['info_data']['ikey']
        )

    def test_tunnel_gre_key_invalid_octal(self):
        # The numeric validator takes "08", but a leading zero makes the key
        # octal where "8" is no digit - iproute2 refuses the value outright, so
        # the tunnel could never be created and this must fail on commit
        interface = 'tun1282'

        self.cli_set(self._base_path + [interface, 'encapsulation', 'gre'])
        self.cli_set(self._base_path + [interface, 'source-address', self.local_v4])
        self.cli_set(self._base_path + [interface, 'remote', remote_ip4])
        self.cli_set(self._base_path + [interface, 'parameters', 'ip', 'key', '08'])

        with self.assertRaises(ConfigSessionError):
            self.cli_commit()

        self.cli_set(self._base_path + [interface, 'parameters', 'ip', 'key', '8'])

        self.cli_commit()

        conf = get_interface_config(interface)
        self.assertEqual('0.0.0.8', conf['linkinfo']['info_data']['ikey'])

    def test_tunnel_invalid_source_interface(self):
        encapsulation = 'gre'
        remote = '192.0.2.1'
        interface = 'tun7543'

        self.cli_set(self._base_path + [interface, 'encapsulation', encapsulation])
        self.cli_set(self._base_path + [interface, 'remote', remote])

        for dynamic_interface in ['l2tp0', 'ppp4220', 'sstpc0', 'ipoe654']:
            self.cli_set(self._base_path + [interface, 'source-interface', dynamic_interface])
            # verify() - we cannot source from dynamic interfaces
            with self.assertRaises(ConfigSessionError):
                self.cli_commit()
        self.cli_set(self._base_path + [interface, 'source-interface', 'eth0'])
        self.cli_commit()

    def test_ipv6_tunnel_mtu_kept(self):
        # Changing an ipip6 or ip6ip6 tunnel makes the Kernel recalculate its
        # MTU from the route to the remote, a commit which does not change
        # any tunnel option must leave the MTU alone
        interface = 'tun1080'
        # the Kernel only recalculates the MTU if there is a route to remote
        self.cli_set(
            ['interfaces', 'dummy', source_if2, 'address', '2001:db8::fffe/64']
        )

        # the source-interface the Kernel holds is compared on every commit
        for source_interface in [None, source_if2]:
            for encapsulation in ['ipip6', 'ip6ip6']:
                base = self._base_path + [interface]
                self.cli_set(base + ['encapsulation', encapsulation])
                self.cli_set(base + ['source-address', self.local_v6])
                self.cli_set(base + ['remote', remote_ip6])
                if source_interface:
                    self.cli_set(base + ['source-interface', source_interface])
                self.cli_commit()

                description = f'{encapsulation} {source_interface}'
                with NamedTemporaryFile() as output:
                    monitor = Popen(
                        ['ip', '-d', '-o', 'monitor', 'link', 'dev', interface],
                        stdout=output,
                    )
                    try:
                        # the monitor listens once it reports a link message
                        def poke():
                            rc_cmd(f'sudo ip link set dev {interface} group 0')
                            return read_file(output.name)

                        listening, _ = self.wait_for_result(
                            poke, lambda tmp: tmp != '', pause=0.1
                        )
                        self.assertTrue(listening)

                        self.cli_set(base + ['description', description])
                        self.cli_commit()

                        # the description is applied after the tunnel options
                        done, messages = self.wait_for_result(
                            lambda: read_file(output.name),
                            lambda tmp: f'alias {description}' in tmp,
                        )
                        self.assertTrue(done, messages)
                    finally:
                        monitor.terminate()
                        monitor.wait()

                # all link messages sent during the commit carry the configured MTU
                self.assertEqual({str(mtu)}, set(re.findall(r' mtu (\d+) ', messages)))

        self.cli_delete(['interfaces', 'dummy', source_if2, 'address'])

    def test_tunnel_endpoints_restored(self):
        # A commit which leaves the tunnel options alone still restores the
        # source-interface, source-address and remote held by the Kernel, e.g.
        # after the source-interface was re-created with another ifindex
        interface = 'tun1090'
        base = self._base_path + [interface]
        for encapsulation, local, remote, other_local, other_remote in [
            ('gre', self.local_v4, remote_ip4, '192.0.2.98', '192.0.2.99'),
            ('ip6ip6', self.local_v6, remote_ip6, '2001:db8::98', '2001:db8::99'),
        ]:
            self.cli_set(base + ['encapsulation', encapsulation])
            self.cli_set(base + ['source-address', local])
            self.cli_set(base + ['source-interface', source_if])
            self.cli_set(base + ['remote', remote])
            self.cli_commit()

            rc, out = rc_cmd(
                f'sudo ip tunnel change {interface} mode {encapsulation} '
                f'local {other_local} remote {other_remote} dev {source_if2}'
            )
            self.assertEqual(0, rc, out)

            self.cli_set(base + ['description', encapsulation])
            self.cli_commit()

            tmp = get_interface_config(interface)['linkinfo']['info_data']
            self.assertEqual(local, tmp['local'])
            self.assertEqual(remote, tmp['remote'])
            self.assertEqual(source_if, tmp['link'])

    def test_tunnel_endpoints_removed(self):
        # "ip tunnel change" keeps any endpoint it is not handed, an endpoint
        # deleted from the CLI must still be gone from the Kernel
        interface = 'tun1100'
        base = self._base_path + [interface]
        for encapsulation, local, remote in [
            ('gre', self.local_v4, remote_ip4),
            ('ip6ip6', self.local_v6, remote_ip6),
        ]:
            self.cli_set(base + ['encapsulation', encapsulation])
            self.cli_set(base + ['source-address', local])
            self.cli_set(base + ['source-interface', source_if])
            self.cli_set(base + ['remote', remote])
            self.cli_commit()

            self.cli_delete(base + ['source-interface'])
            self.cli_commit()
            tmp = get_interface_config(interface)['linkinfo']['info_data']
            self.assertNotIn('link', tmp)
            self.assertEqual(local, tmp['local'])

            self.cli_set(base + ['source-interface', source_if])
            self.cli_delete(base + ['source-address'])
            self.cli_commit()
            tmp = get_interface_config(interface)['linkinfo']['info_data']
            self.assertEqual(source_if, tmp['link'])
            self.assertEqual('any', tmp['local'])

            # only GRE accepts a tunnel without remote
            if encapsulation == 'gre':
                self.cli_delete(base + ['remote'])
                self.cli_commit()
                tmp = get_interface_config(interface)['linkinfo']['info_data']
                self.assertEqual('any', tmp['remote'])

            self.cli_delete(base)
            self.cli_commit()

    def test_mgre_changed_in_place(self):
        # Re-creating the mGRE tunnel of a DMVPN hub flushes its NHRP cache,
        # a change which keeps the tunnel multipoint is applied in place
        interface = 'tun1110'
        base = self._base_path + [interface]
        self.cli_set(base + ['encapsulation', 'gre'])
        self.cli_set(base + ['source-address', self.local_v4])
        self.cli_commit()
        ifindex = get_interface_config(interface)['ifindex']

        for path in [
            ['description', 'mGRE'],
            ['mtu', '1400'],
            ['source-interface', source_if],
            ['parameters', 'ip', 'ttl', '32'],
        ]:
            self.cli_set(base + path)
            self.cli_commit()
            tmp = get_interface_config(interface)
            self.assertEqual(ifindex, tmp['ifindex'])
            self.assertEqual('any', tmp['linkinfo']['info_data']['remote'])

        self.assertEqual(1400, tmp['mtu'])
        self.assertEqual(source_if, tmp['linkinfo']['info_data']['link'])
        self.assertEqual(32, tmp['linkinfo']['info_data']['ttl'])

        self.cli_set(base + ['remote', remote_ip4])
        self.cli_commit()
        tmp = get_interface_config(interface)['linkinfo']['info_data']
        self.assertEqual(remote_ip4, tmp['remote'])

        self.cli_delete(base)
        self.cli_commit()

if __name__ == '__main__':
    unittest.main(verbosity=2, failfast=VyOSUnitTestSHIM.TestCase.debug_on())
