#!/usr/bin/env python3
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

import os
import re
import socket
import time
import unittest
from collections import defaultdict

from json import loads

from base_vyostest_shim import VyOSUnitTestSHIM
from base_vyostest_shim import wrapped_error_regex

from vyos.configsession import ConfigSessionError
from vyos.defaults import vpp_failure_handler_marker
from vyos.utils.convert import range_str_to_list
from vyos.utils.convert import list_to_range_str
from vyos.utils.process import process_named_running
from vyos.utils.file import read_file
from vyos.utils.misc import wait_for
from vyos.utils.process import rc_cmd
from vyos.utils.system import sysctl_read
from vyos.utils.system import sysctl_read_default
from vyos.utils.network import interface_exists
from vyos.system import image
from vyos.ifconfig import Interface
from vyos.vpp import VPPControl
from vyos.vpp.utils import vpp_ip_addresses_by_index
from vyos.vpp.utils import vpp_iface_name_transform
from vyos.vpp.config_resource_checks.resource_defaults import default_resource_map

PROCESS_NAME = 'vpp_main'
VPP_EXPORTER_PROCESS_NAME = 'vpp_prometheus_export'
VPP_CONF = '/run/vpp/vpp.conf'
base_path = ['vpp']
prometheus_base_path = ['service', 'monitoring', 'prometheus']
resource_path = base_path + ['settings', 'resource-allocation']
interfaces_path = ['interfaces', 'vpp']
interface = 'eth1'
vpp_exporter_service_file = '/etc/systemd/system/vpp_exporter.service'
vpp_exporter_enable_link = '/etc/systemd/system/vpp.service.wants/vpp_exporter.service'
vpp_exporter_vrf = 'vpp-exp-vrf'
vpp_exporter_test_interface = 'dum9482'
vpp_exporter_test_address = '2001:db8::9482'
vpp_system_stat_patterns = (
    '^/sys/heartbeat$',
    '^/sys/last_stats_clear$',
    '^/sys/boottime$',
    '^/sys/vector_rate$',
    '^/sys/vector_rate_per_worker$',
    '^/sys/loops_per_worker$',
    '^/sys/num_worker_threads$',
    '^/sys/last_update$',
    '^/sys/input_rate$',
)
vpp_nat44_stat_patterns = (
    '^/nat44-.*/total-sessions$',
    '^/nat44-ed/max-cfg-sessions$',
    '^/nat44-ed/in2out/fastpath/.*$',
    '^/nat44-ed/out2in/fastpath/.*$',
    '^/nat44-ed/in2out/slowpath/.*$',
    '^/nat44-ed/out2in/slowpath/.*$',
    '^/nat44-ed/hairpinning$',
)
vpp_acl_stat_patterns = ('^/acl/.*/matches$',)


def get_vpp_config():
    config = defaultdict(dict)
    current_section = None

    with open(VPP_CONF, 'r') as f:
        for line in f:
            line = line.strip()

            if not line or line.startswith('#'):  # Ignore empty lines and comments
                continue

            section_match = re.match(r'([a-zA-Z0-9_-]+)\s*{', line)
            if section_match:
                current_section = section_match.group(1)
                config[current_section] = {}
                continue

            if line == '}':  # End of section
                current_section = None
                continue

            key_value_match = re.match(r'([a-zA-Z0-9_-]+)\s+(.+)', line)
            if key_value_match:
                key, value = key_value_match.groups()
                if current_section:
                    config[current_section][key] = value
                else:
                    config[key] = value

    return config


def get_address(interface):
    rc, data = rc_cmd(f'ip --json address show dev {interface}')
    if rc == 0:
        data = loads(data)
        if isinstance(data, list) and len(data) > 0:
            ip_address = data[0]['addr_info'][0]['local']
            return ip_address


def get_isolated_cpus():
    isolated = read_file('/sys/devices/system/cpu/isolated')
    return range_str_to_list(isolated)


def vppctl_ok(command: str) -> str:
    """Output of a vppctl command, a failed command fails the test"""
    rc, out = rc_cmd(f'sudo vppctl {command}')
    assert rc == 0, f'vppctl {command} failed ({rc}): {out}'
    return out


def mpls_enabled_list() -> str:
    return vppctl_ok('show mpls interface')


def mpls_feature_enabled(vpp_ifname: str) -> bool:
    """MPLS is on when the mpls-input arc of the interface is not mpls-not-enabled"""
    out = vppctl_ok(f'show interface feat {vpp_ifname}')
    match = re.search(r'mpls-input:\s*\n\s*(\S+)', out)
    return bool(match) and match.group(1) != 'mpls-not-enabled'


def lcp_tap_name(vpp_ifname: str) -> str:
    """Name of the tap of the LCP pair of a VPP interface"""
    out = vppctl_ok('show lcp')
    match = re.search(rf'itf-pair: \[\d+\] {re.escape(vpp_ifname)} (\S+) ', out)
    return match.group(1) if match else ''


class TestVPP(VyOSUnitTestSHIM.TestCase):
    @classmethod
    def setUpClass(cls):
        super(TestVPP, cls).setUpClass()

        # ensure we can also run this test on a live system - so lets clean
        # out the current configuration :)
        cls.cli_delete(cls, base_path)
        cls.cli_delete(cls, interfaces_path)
        # drop any pre-existing custom MAC so the MAC test baseline is the
        # interface's own hardware address
        cls.cli_delete(cls, ['interfaces', 'ethernet', interface, 'mac'])
        # drop any pre-existing MTU so tests start from the default MTU
        cls.cli_delete(cls, ['interfaces', 'ethernet', interface, 'mtu'])

    def setUp(self):
        # always forward to base class
        super().setUp()

        self.cli_set(base_path + ['settings', 'interface', interface])
        self.cli_set(base_path + ['settings', 'poll-sleep-usec', '10'])

    def tearDown(self):
        try:
            # Check for running process
            self.assertTrue(process_named_running(PROCESS_NAME))
        finally:
            # Ensure these cleanup operations always run
            self.cli_delete(['service', 'pppoe-server'])
            self.cli_delete(['protocols', 'mpls'])
            self.cli_delete(['interfaces', 'ethernet', interface, 'vif'])
            self.cli_delete(['interfaces', 'ethernet', interface, 'vif-s'])
            self.cli_delete(base_path)
            self.cli_delete(interfaces_path)
            self.cli_delete(prometheus_base_path + ['vpp-exporter'])
            self.cli_delete(['interfaces', 'dummy', vpp_exporter_test_interface])
            self.cli_delete(['vrf', 'name', vpp_exporter_vrf])
            self.cli_commit()

            # delete address, custom MAC and MTU, description and VLANs of the
            # Ethernet interface
            self.cli_delete(['interfaces', 'ethernet', interface, 'address'])
            self.cli_delete(['interfaces', 'ethernet', interface, 'mac'])
            self.cli_delete(['interfaces', 'ethernet', interface, 'mtu'])
            self.cli_delete(['interfaces', 'ethernet', interface, 'description'])
            self.cli_delete(['interfaces', 'ethernet', interface, 'vif'])
            self.cli_delete(['interfaces', 'ethernet', interface, 'vif-s'])
            self.cli_commit()

        self.assertFalse(os.path.exists(VPP_CONF))
        self.assertFalse(process_named_running(PROCESS_NAME))
        # always forward to base class
        super().tearDown()

    def test_01_vpp_basic(self):
        poll_sleep = '0'
        # below 1500 so it fits any NIC limit (CI NICs are capped at 1500)
        mtu = '1450'
        isolated_cores = get_isolated_cpus()

        self.cli_set(base_path + ['settings', 'poll-sleep-usec', poll_sleep])

        # commit changes
        self.cli_commit()

        config_entries = (
            f'poll-sleep-usec {poll_sleep}',
            f'main-core {str(isolated_cores[0])}',  # first isolated core is set as main-core
            'plugin default { disable }',
            'plugin dpdk_plugin.so { enable }',
            'plugin linux_cp_plugin.so { enable }',
            'plugin dhcp_plugin.so { enable }',
            'dev 0000:00:00.0',
            'uio-bind-force',
        )

        # Check configured options
        config = read_file(VPP_CONF)
        for config_entry in config_entries:
            self.assertIn(config_entry, config)

        # net.core.rmem_max must not cap the netlink receive buffer VPP requests
        self.assertGreaterEqual(
            int(sysctl_read(['net', 'core', 'rmem_max'])),
            default_resource_map['netlink_rx_buffer_size'],
        )

        # route-no-paths is not present in the output
        # looks like vpp bug
        _, out = rc_cmd('sudo vppctl show lcp')
        required_str = 'lcp route-no-paths on'
        self.assertIn(required_str, out)

        self.cli_set(base_path + ['settings', 'ignore-kernel-routes'])
        self.cli_commit()

        # check disabled 'route no path'
        _, out = rc_cmd('sudo vppctl show lcp')
        required_str = 'lcp route-no-paths off'
        self.assertIn(required_str, out)

        # set interface MTU
        self.cli_set(['interfaces', 'ethernet', interface, 'mtu', mtu])
        self.cli_commit()

        # check MTU for the LCP interface pair
        _, out = rc_cmd('sudo vppctl show interface')
        normalized_out = re.sub(r'\s+', ' ', out)
        self.assertIn(f'tap4096 2 up {mtu}/0/0/0', normalized_out)

        # VLAN sub-interface's MTU must reach both the VPP dataplane
        # sub-interface and its LCP tap
        vlan = '10'
        vlan_mtu = '1400'

        self.cli_set(['interfaces', 'ethernet', interface, 'vif', vlan])
        self.cli_commit()

        _, out = rc_cmd('sudo vppctl show interface')
        normalized_out = re.sub(r'\s+', ' ', out)
        self.assertRegex(normalized_out, rf'{interface}.{vlan} \d+ \S+ {mtu}/0/0/0')
        self.assertRegex(normalized_out, rf'tap4096.{vlan} \d+ \S+ {mtu}/0/0/0')

        self.cli_set(
            ['interfaces', 'ethernet', interface, 'vif', vlan, 'mtu', vlan_mtu]
        )
        self.cli_commit()

        _, out = rc_cmd('sudo vppctl show interface')
        normalized_out = re.sub(r'\s+', ' ', out)
        self.assertRegex(
            normalized_out, rf'{interface}.{vlan} \d+ \S+ {vlan_mtu}/0/0/0'
        )
        self.assertRegex(normalized_out, rf'tap4096.{vlan} \d+ \S+ {vlan_mtu}/0/0/0')

        # delete mtu settings
        self.cli_delete(['interfaces', 'ethernet', interface, 'vif', vlan])
        self.cli_delete(['interfaces', 'ethernet', interface, 'mtu'])
        self.cli_commit()

        # An MTU larger than the NIC's maximum must be rejected at verify.
        # The NIC maximum is driver-specific, so read it from VPP and set
        # one above it. Skip when VPP does not report a maximum (a build without
        # the 'max mtu' hardware-interface field cannot enforce the limit) or
        # when it exceeds the CLI range, which has its own validation.
        nic_max_mtu = VPPControl().get_iface_max_mtu(interface)
        if nic_max_mtu is not None and nic_max_mtu < 16000:
            over_mtu = nic_max_mtu + 1
            self.cli_set(['interfaces', 'ethernet', interface, 'mtu', str(over_mtu)])
            with self.assertRaisesRegex(
                ConfigSessionError,
                f'MTU {over_mtu} exceeds the maximum {nic_max_mtu}',
            ):
                self.cli_commit()
            self.cli_discard()

        # A custom MAC address must reach the VPP dataplane, and removing it must
        # restore the hardware address. Rejection of drivers that cannot
        # change the MAC (e.g. vmxnet3) is not covered here, as the CI dataplane
        # NIC uses a supported driver.
        hw_mac = VPPControl().get_mac(interface)
        mac = '02:00:de:ad:be:01'
        self.cli_set(['interfaces', 'ethernet', interface, 'mac', mac])
        self.cli_commit()
        self.assertEqual(VPPControl().get_mac(interface), mac)

        # removing the custom MAC reverts to the hardware address
        self.cli_delete(['interfaces', 'ethernet', interface, 'mac'])
        self.cli_commit()
        self.assertEqual(VPPControl().get_mac(interface), hw_mac)

        # set interface address as dhcp
        self.cli_set(['interfaces', 'ethernet', interface, 'address', 'dhcp'])
        self.cli_commit()

        vpp = VPPControl()

        # check 'ip4-dhcp-client-detect' feature is enabled on interface
        client_detect_feature = vpp.api.feature_is_enabled(
            sw_if_index=vpp.get_sw_if_index(interface),
            feature_name='ip4-dhcp-client-detect',
            arc_name='ip4-unicast',
        )
        self.assertTrue(client_detect_feature.is_enabled)

        # set interface address as dhcpv6
        self.cli_set(['interfaces', 'ethernet', interface, 'address', 'dhcpv6'])
        self.cli_commit()

        # check 'ip6-icmp-ra-punt' feature is enabled on interface
        # for ip6-unicast and ip6-multicast arcs
        for arc_name in ['ip6-unicast', 'ip6-multicast']:
            icmpv6_ra_punt_feature = vpp.api.feature_is_enabled(
                sw_if_index=vpp.get_sw_if_index(interface),
                feature_name='ip6-icmp-ra-punt',
                arc_name=arc_name,
            )
            self.assertTrue(icmpv6_ra_punt_feature.is_enabled)

        # DHCP/DHCPv6 must also work on VLAN sub-interfaces
        vlan = '10'
        vif_interface = f'{interface}.{vlan}'
        self.cli_set(
            ['interfaces', 'ethernet', interface, 'vif', vlan, 'address', 'dhcp']
        )
        self.cli_set(
            ['interfaces', 'ethernet', interface, 'vif', vlan, 'address', 'dhcpv6']
        )
        self.cli_commit()

        # check 'ip4-dhcp-client-detect' feature is enabled
        vif_client_detect_feature = vpp.api.feature_is_enabled(
            sw_if_index=vpp.get_sw_if_index(vif_interface),
            feature_name='ip4-dhcp-client-detect',
            arc_name='ip4-unicast',
        )
        self.assertTrue(vif_client_detect_feature.is_enabled)

        # check 'ip6-icmp-ra-punt' feature is enabled
        # for ip6-unicast and ip6-multicast arcs
        for arc_name in ['ip6-unicast', 'ip6-multicast']:
            vif_icmpv6_ra_punt_feature = vpp.api.feature_is_enabled(
                sw_if_index=vpp.get_sw_if_index(vif_interface),
                feature_name='ip6-icmp-ra-punt',
                arc_name=arc_name,
            )
            self.assertTrue(vif_icmpv6_ra_punt_feature.is_enabled)

        # remove DHCP/DHCPv6 from the VLAN sub-interface
        self.cli_delete(['interfaces', 'ethernet', interface, 'vif', vlan, 'address'])
        self.cli_commit()

        # check 'ip4-dhcp-client-detect' feature is disabled
        vif_client_detect_feature = vpp.api.feature_is_enabled(
            sw_if_index=vpp.get_sw_if_index(vif_interface),
            feature_name='ip4-dhcp-client-detect',
            arc_name='ip4-unicast',
        )
        self.assertFalse(vif_client_detect_feature.is_enabled)

        # check 'ip6-icmp-ra-punt' feature is disabled
        for arc_name in ['ip6-unicast', 'ip6-multicast']:
            vif_icmpv6_ra_punt_feature = vpp.api.feature_is_enabled(
                sw_if_index=vpp.get_sw_if_index(vif_interface),
                feature_name='ip6-icmp-ra-punt',
                arc_name=arc_name,
            )
            self.assertFalse(vif_icmpv6_ra_punt_feature.is_enabled)

    def test_02_vpp_vxlan(self):
        vxlan_path = interfaces_path + ['vxlan']
        vni = '23'
        interface_vxlan = f'vppvxlan{vni}'
        source_address = '192.0.2.1'
        new_source_address = '192.0.2.3'
        remote_address = '192.0.2.254'
        address = '203.0.113.1'

        self.cli_set(['interfaces', 'ethernet', interface, 'address', '192.0.2.1/24'])
        self.cli_set(vxlan_path + [interface_vxlan, 'source-address', source_address])
        self.cli_set(vxlan_path + [interface_vxlan, 'vni', vni])

        # remote and source address must not be the same
        # expect raise ConfigError
        self.cli_set(vxlan_path + [interface_vxlan, 'remote', source_address])
        with self.assertRaises(ConfigSessionError):
            self.cli_commit()

        self.cli_set(vxlan_path + [interface_vxlan, 'remote', remote_address])
        self.cli_set(vxlan_path + [interface_vxlan, 'address', f'{address}/24'])

        # commit changes
        self.cli_commit()

        self.assertTrue(os.path.isdir(f'/sys/class/net/{interface_vxlan}'))

        current_address = get_address(interface_vxlan)
        self.assertEqual(address, current_address)

        # check vxlan interface
        _, out = rc_cmd('sudo vppctl show vxlan tunnel')
        required_str = f'[0] instance 23 src {source_address} dst {remote_address} src_port 4789 dst_port 4789 vni {vni}'
        self.assertIn(required_str, out)

        # update vxlan interface
        self.cli_set(
            vxlan_path + [interface_vxlan, 'source-address', new_source_address]
        )

        # source address of the tunnel interface should be configured
        # expect raise ConfigError
        with self.assertRaises(ConfigSessionError):
            self.cli_commit()

        self.cli_set(
            [
                'interfaces',
                'ethernet',
                interface,
                'vif',
                vni,
                'address',
                f'{new_source_address}/24',
            ]
        )
        self.cli_commit()

        # check gre interface after update
        _, out = rc_cmd('sudo vppctl show vxlan tunnel')
        required_str = (
            f'[0] instance {vni} src {new_source_address} dst {remote_address}'
        )
        self.assertIn(required_str, out)
        self.assertTrue(os.path.isdir(f'/sys/class/net/{interface_vxlan}'))
        self.assertEqual(address, current_address)

        # Move the source interface into a VRF, change the tunnel so it is verified
        # Commit should pass, the source address is found in the VRF
        vxlan_vrf = 'vxsmoke'
        self.cli_set(['vrf', 'name', vxlan_vrf, 'table', '2023'])
        self.cli_set(
            ['interfaces', 'ethernet', interface, 'vif', vni, 'vrf', vxlan_vrf]
        )
        self.cli_set(vxlan_path + [interface_vxlan, 'description', 'source in VRF'])
        self.cli_commit()

        # Check that the tunnel is still there
        _, out = rc_cmd('sudo vppctl show vxlan tunnel')
        self.assertIn(required_str, out)

        # Move the source interface back to the default VRF
        self.cli_delete(['interfaces', 'ethernet', interface, 'vif', vni, 'vrf'])
        self.cli_delete(['vrf', 'name', vxlan_vrf])
        self.cli_delete(vxlan_path + [interface_vxlan, 'description'])
        self.cli_commit()

        # change vpp settings
        self.cli_set(base_path + ['settings', 'poll-sleep-usec', '5'])
        self.cli_commit()

        config = read_file(VPP_CONF)
        self.assertIn('poll-sleep-usec 5', config)

        # delete vxlan interface
        self.cli_delete(vxlan_path + [interface_vxlan])
        self.cli_commit()

    def test_03_vpp_gre(self):
        gre_path = interfaces_path + ['gre']
        interface_gre = 'vppgre12'
        source_address = '192.0.2.1'
        new_source_address = '192.0.2.2'
        remote_address = '192.0.2.254'
        address = '10.0.0.0'

        self.cli_set(gre_path + [interface_gre, 'source-address', source_address])
        self.cli_set(gre_path + [interface_gre, 'remote', remote_address])
        self.cli_set(gre_path + [interface_gre, 'address', f'{address}/31'])

        # source address of the tunnel interface should be configured
        # expect raise ConfigError
        with self.assertRaises(ConfigSessionError):
            self.cli_commit()

        self.cli_set(
            ['interfaces', 'ethernet', interface, 'address', f'{source_address}/24']
        )

        # commit changes
        self.cli_commit()

        self.assertTrue(os.path.isdir(f'/sys/class/net/{interface_gre}'))
        current_address = get_address(interface_gre)
        self.assertEqual(address, current_address)

        # check gre interface
        _, out = rc_cmd('sudo vppctl show gre tunnel')
        required_str = f'[0] instance 12 src {source_address} dst {remote_address}'
        self.assertIn(required_str, out)

        # update gre interface
        self.cli_set(gre_path + [interface_gre, 'source-address', new_source_address])

        self.cli_set(
            ['interfaces', 'ethernet', interface, 'address', f'{new_source_address}/24']
        )
        self.cli_commit()

        # check gre interface after update
        _, out = rc_cmd('sudo vppctl show gre tunnel')
        required_str = f'[0] instance 12 src {new_source_address} dst {remote_address}'
        self.assertIn(required_str, out)
        self.assertTrue(os.path.isdir(f'/sys/class/net/{interface_gre}'))
        self.assertEqual(address, current_address)

        # change the tunnel type
        self.cli_set(gre_path + [interface_gre, 'tunnel-type', 'teb'])
        self.cli_commit()

        # change the tunnel type again: the "teb" tunnel must be replaced
        self.cli_set(gre_path + [interface_gre, 'tunnel-type', 'erspan'])
        self.cli_commit()

        _, out = rc_cmd('sudo vppctl show gre tunnel')
        self.assertIn('payload ERSPAN', out)
        self.assertNotIn('payload TEB', out)
        self.assertEqual(address, get_address(interface_gre))

        # delete gre interface
        self.cli_delete(gre_path + [interface_gre])
        self.cli_commit()

    def test_04_vpp_loopback(self):
        loopback_path = interfaces_path + ['loopback']
        interface_loopback = 'vpplo11'
        address = '192.0.2.54'
        mac = '00:50:00:00:00:11'

        self.cli_set(loopback_path + [interface_loopback])
        self.cli_set(loopback_path + [interface_loopback, 'address', f'{address}/25'])

        # commit changes
        self.cli_commit()

        self.assertTrue(os.path.isdir(f'/sys/class/net/{interface_loopback}'))

        current_address = get_address(interface_loopback)
        self.assertEqual(address, current_address)

        # check loopback interface
        _, out = rc_cmd('sudo vppctl show interface loop11')
        required_str = 'loop11'
        self.assertIn(required_str, out)

        # check explicit MAC
        self.cli_set(loopback_path + [interface_loopback, 'mac', mac])
        self.cli_commit()

        _, out = rc_cmd('sudo vppctl show hardware-interfaces loop11')
        self.assertIn(f'Ethernet address {mac}', out)
        self.assertEqual(mac, Interface(interface_loopback).get_mac())

        # Without a configured MTU the loopback keeps VPP's default, and its
        # vif inherits it (sub-interface and tap, which linux-cp creates with
        # MTU 0)
        self.cli_set(loopback_path + [interface_loopback, 'vif', '10'])
        self.cli_commit()

        # Read VPP's default from the kernel interface instead of hardcoding it
        default_mtu = Interface(interface_loopback).get_mtu()

        _, out = rc_cmd('sudo vppctl show interface')
        normalized_out = re.sub(r'\s+', ' ', out)
        # parent loopback and its lcp tap carry the default MTU
        self.assertRegex(normalized_out, rf'loop11 \d+ \S+ {default_mtu}/')
        self.assertRegex(normalized_out, rf'tap4097 \d+ \S+ {default_mtu}/')
        # vif without its own MTU inherits it (sub-interface and tap, so the
        # tap is no longer left at MTU 0)
        self.assertRegex(normalized_out, rf'loop11.10 \d+ \S+ {default_mtu}/')
        self.assertRegex(normalized_out, rf'tap4097.10 \d+ \S+ {default_mtu}/')

        # A vif MTU bigger than the parent's must raise a ConfigError
        self.cli_set(
            loopback_path
            + [interface_loopback, 'vif', '10', 'mtu', str(int(default_mtu) + 100)]
        )
        with self.assertRaises(ConfigSessionError):
            self.cli_commit()
        self.cli_discard()

        # A configured MTU replaces VPP's default on the loopback and is
        # inherited by its vif; a vif with its own MTU uses that instead
        mtu = '2500'
        vif_mtu = '1400'

        self.cli_set(loopback_path + [interface_loopback, 'mtu', mtu])
        self.cli_set(loopback_path + [interface_loopback, 'vif', '10'])
        self.cli_commit()

        _, out = rc_cmd('sudo vppctl show interface')
        normalized_out = re.sub(r'\s+', ' ', out)
        # parent loopback and its lcp carries its configured MTU
        self.assertRegex(normalized_out, rf'loop11 \d+ \S+ {mtu}/')
        self.assertRegex(normalized_out, rf'tap4097 \d+ \S+ {mtu}/')
        # vif without its own MTU inherits the parent's (sub-interface and tap)
        self.assertRegex(normalized_out, rf'loop11.10 \d+ \S+ {mtu}/')
        self.assertRegex(normalized_out, rf'tap4097.10 \d+ \S+ {mtu}/')

        # Set the vif MTU bigger than the parent's MTU.
        # This must raise a ConfigError.
        self.cli_set(
            loopback_path
            + [interface_loopback, 'vif', '10', 'mtu', str(int(mtu) + 100)]
        )
        with self.assertRaises(ConfigSessionError):
            self.cli_commit()

        self.cli_set(loopback_path + [interface_loopback, 'vif', '10', 'mtu', vif_mtu])
        self.cli_commit()

        _, out = rc_cmd('sudo vppctl show interface')
        normalized_out = re.sub(r'\s+', ' ', out)
        # vif with an explicit MTU uses it (sub-interface and tap)
        self.assertRegex(normalized_out, rf'loop11.10 \d+ \S+ {vif_mtu}/')
        self.assertRegex(normalized_out, rf'tap4097.10 \d+ \S+ {vif_mtu}/')

        # delete loopback interface
        self.cli_delete(loopback_path + [interface_loopback])
        self.cli_commit()

    def test_05_vpp_bonding(self):
        bond_path = interfaces_path + ['bonding']
        interface_bond = 'vppbond23'
        hash = 'layer3+4'
        mode = '802.3ad'
        description = 'Interface-Bonding'
        vlans = ['123', '456']
        vlan_description = 'My-vlan-123'

        self.cli_set(bond_path + [interface_bond, 'member', 'interface', interface])
        self.cli_set(bond_path + [interface_bond, 'hash-policy', hash])
        self.cli_set(bond_path + [interface_bond, 'mode', mode])

        # commit changes
        self.cli_commit()

        # Check for interface state "BondEthernet23 up"
        _, out = rc_cmd('sudo vppctl show interface')
        # Normalize the output for consistent whitespace
        normalized_out = re.sub(r'\s+', ' ', out)
        self.assertRegex(
            normalized_out,
            r'BondEthernet23\s+\d+\s+up',
            "Interface BondEthernet23 is not in the expected state 'up'.",
        )

        # promiscuous mode must be enabled on a member interface
        _, out = rc_cmd(f'sudo vppctl show hardware-interfaces {interface}')
        self.assertRegex(out, r'flags:.*\bpromisc\b')

        self.cli_set(bond_path + [interface_bond, 'description', description])
        for vlan in vlans:
            self.cli_set(
                bond_path
                + [interface_bond, 'vif', vlan, 'description', vlan_description]
            )

        # commit changes
        self.cli_commit()

        self.assertTrue(os.path.isdir(f'/sys/class/net/{interface_bond}'))
        self.assertTrue(os.path.isdir(f'/sys/class/net/{interface_bond}.{vlan}'))

        current_alias = read_file(f'/sys/class/net/{interface_bond}/ifalias')
        vlan_alias = read_file(f'/sys/class/net/{interface_bond}.{vlan}/ifalias')
        self.assertEqual(current_alias, description)
        self.assertEqual(vlan_alias, vlan_description)

        # check bonding interface
        _, out = rc_cmd('sudo vppctl show bond details')
        required_enries = (
            'BondEthernet23',
            'mode: lacp',
            'load balance: l34',
            'number of active members: 0',
            'number of members: 1',
            f'{interface}',
            'device instance: 0',
            'interface id: 23',
        )
        for entry in required_enries:
            self.assertIn(entry, out)

        # check interface state
        _, out = rc_cmd('sudo vppctl show interface')
        # Normalize the output for consistent whitespace
        normalized_out = re.sub(r'\s+', ' ', out)
        # Check for interface state "BondEthernet23 up"
        self.assertRegex(
            normalized_out,
            r'BondEthernet23\s+\d+\s+up',
            "Interface BondEthernet23 is not in the expected state 'up'.",
        )

        # MTU must be set on VLAN sub-interfaces and taps (vif inherits parent
        # unless set).
        mtu = '1450'
        vif_mtu = '1400'
        self.cli_set(bond_path + [interface_bond, 'mtu', mtu])
        self.cli_set(bond_path + [interface_bond, 'vif', vlans[1], 'mtu', vif_mtu])
        self.cli_commit()

        _, out = rc_cmd('sudo vppctl show interface')
        normalized_out = re.sub(r'\s+', ' ', out)
        # parent bond carries its configured MTU
        self.assertRegex(normalized_out, rf'BondEthernet23 \d+ \S+ {mtu}/')
        # vif without its own MTU inherits the parent's (sub-interface and tap)
        self.assertRegex(normalized_out, rf'BondEthernet23.{vlans[0]} \d+ \S+ {mtu}/')
        self.assertRegex(normalized_out, rf'tap4097.123 \d+ \S+ {mtu}/')
        # vif with an explicit MTU uses it (sub-interface and tap)
        self.assertRegex(
            normalized_out, rf'BondEthernet23.{vlans[1]} \d+ \S+ {vif_mtu}/'
        )
        self.assertRegex(normalized_out, rf'tap4097.456 \d+ \S+ {vif_mtu}/')

        # delete vpp interface vlan
        self.cli_delete(bond_path + [interface_bond, 'vif'])
        self.cli_commit()
        self.assertFalse(os.path.isdir(f'/sys/class/net/{interface_bond}.{vlan}'))

        # a member with its own VLAN (vif) must keep promiscuous mode
        # enabled after being detached from the bond
        member_vlan = '789'
        self.cli_set(['interfaces', 'ethernet', interface, 'vif', member_vlan])
        self.cli_commit()

        self.cli_delete(bond_path + [interface_bond, 'member', 'interface', interface])
        self.cli_commit()

        _, out = rc_cmd(f'sudo vppctl show hardware-interfaces {interface}')
        self.assertRegex(out, r'flags:.*\bpromisc\b')

        # remove the member's VLAN too: promiscuous mode must now be disabled
        self.cli_delete(['interfaces', 'ethernet', interface, 'vif', member_vlan])
        self.cli_commit()

        _, out = rc_cmd(f'sudo vppctl show hardware-interfaces {interface}')
        self.assertNotRegex(out, r'flags:.*\bpromisc\b')

        # re-add the member for the remaining bond-deletion checks below
        self.cli_set(bond_path + [interface_bond, 'member', 'interface', interface])
        self.cli_commit()

        # delete bonding interface
        self.cli_delete(bond_path)
        self.cli_commit()

        # check deleting bonding interface
        _, out = rc_cmd('sudo vppctl show interface')
        self.assertNotIn('BondEthernet23', out)

        # promiscuous mode must be disabled once the member is
        # detached from the bond (bond deletion detaches all members)
        _, out = rc_cmd(f'sudo vppctl show hardware-interfaces {interface}')
        self.assertNotRegex(out, r'flags:.*\bpromisc\b')

    def test_06_1_vpp_bridge(self):
        bridge_path = interfaces_path + ['bridge']
        fake_member = 'eth2'
        members = [interface]
        interface_bridge = 'vppbr10'
        vni = '23'
        interface_vxlan = f'vppvxlan{vni}'
        source_address = '192.0.2.1'
        remote_address = '192.0.2.254'

        self.cli_set(['interfaces', 'ethernet', interface, 'address', '192.0.2.1/24'])
        for member in members:
            self.cli_set(
                bridge_path + [interface_bridge, 'member', 'interface', member]
            )

        # commit changes
        self.cli_commit()

        # check bridge interface
        _, out = rc_cmd('sudo vppctl show bridge-domain 10 detail')

        # Normalize the output for consistent whitespace
        normalized_out = re.sub(r'\s+', ' ', out)

        # Perform assertions based on the normalized output
        self.assertIn('BD-ID Index BSN Age(min)', normalized_out)
        self.assertIn('10 1 0 off', normalized_out)
        self.assertIn('Learning U-Forwrd UU-Flood Flooding', normalized_out)
        self.assertIn('on on flood on', normalized_out)
        self.assertIn('Interface If-idx ISN', normalized_out)
        # Check Interface, If-idx, ISN
        self.assertRegex(out, r'\s*eth1\s+\d+\s+\d+')

        # T9702: a bridge member without VLANs must keep promiscuous mode
        # after a commit under its ethernet node
        _, out = rc_cmd(f'sudo vppctl show hardware-interfaces {interface}')
        self.assertRegex(out, r'flags:.*\bpromisc\b')
        self.cli_set(['interfaces', 'ethernet', interface, 'description', 'T9702'])
        self.cli_commit()
        _, out = rc_cmd(f'sudo vppctl show hardware-interfaces {interface}')
        self.assertRegex(out, r'flags:.*\bpromisc\b')

        # Set non exist member
        # expect raise ConfigError
        self.cli_set(
            bridge_path + [interface_bridge, 'member', 'interface', fake_member]
        )
        with self.assertRaises(ConfigSessionError):
            self.cli_commit()

        self.cli_delete(
            bridge_path + [interface_bridge, 'member', 'interface', fake_member]
        )

        # Add VXLAN to the bridge
        self.cli_set(
            interfaces_path
            + ['vxlan', interface_vxlan, 'source-address', source_address]
        )
        self.cli_set(
            interfaces_path + ['vxlan', interface_vxlan, 'remote', remote_address]
        )
        self.cli_set(interfaces_path + ['vxlan', interface_vxlan, 'vni', vni])
        self.cli_set(
            bridge_path + [interface_bridge, 'member', 'interface', interface_vxlan]
        )

        # commit changes
        self.cli_commit()

        # check bridge interface
        _, out = rc_cmd('sudo vppctl show bridge-domain 10 detail')
        # Normalize the output for consistent whitespace
        normalized_out = re.sub(r'\s+', ' ', out)

        # Perform assertions based on the normalized output
        self.assertIn('BD-ID Index BSN Age(min)', normalized_out)
        self.assertRegex(normalized_out, r'10 1 \d+ off')
        self.assertIn('Learning U-Forwrd UU-Flood Flooding', normalized_out)
        self.assertIn('on on flood on', normalized_out)
        self.assertIn('Interface If-idx ISN', normalized_out)
        # Check Interface, If-idx, ISN
        self.assertRegex(out, r'\s*eth1\s+\d+\s+\d+')
        self.assertRegex(out, r'\s*vxlan_tunnel23\s+\d+\s+\d+')

        # Add check dependency ethernet => bridge
        self.cli_set(
            base_path + ['settings', 'interface', interface, 'num-rx-desc', '512']
        )
        self.cli_commit()
        # check bridge interface
        _, out = rc_cmd('sudo vppctl show bridge-domain 10 detail')
        # Normalize the output for consistent whitespace
        normalized_out = re.sub(r'\s+', ' ', out)
        self.assertRegex(out, r'\s*eth1\s+\d+\s+\d+')
        self.assertRegex(out, r'\s*vxlan_tunnel23\s+\d+\s+\d+')

        # Cannot add members of bridge interface to cross-connect
        # expect raise ConfigError
        self.cli_set(
            interfaces_path + ['xconnect', 'vppxcon1', 'member', 'interface', interface]
        )
        self.cli_set(
            interfaces_path
            + ['xconnect', 'vppxcon1', 'member', 'interface', interface_vxlan]
        )
        with self.assertRaises(ConfigSessionError):
            self.cli_commit()
        self.cli_delete(interfaces_path + ['xconnect'])

        # Add Loopback BVI to the bridge
        self.cli_set(interfaces_path + ['loopback', f'vpplo{vni}'])
        self.cli_set(
            bridge_path
            + [interface_bridge, 'member', 'interface', f'vpplo{vni}', 'bvi']
        )
        # commit changes
        self.cli_commit()

        # check bridge interface
        _, out = rc_cmd('sudo vppctl show bridge-domain 10 detail')
        # Normalize the output for consistent whitespace
        normalized_out = re.sub(r'\s+', ' ', out)

        self.assertRegex(normalized_out, r'10 1 \d+ off')
        self.assertRegex(out, r'\bloop23\s+\d+\s+\d+\s+\d+\s+\*\s+')

        # A loopback is fully deleted and recreated in VPP on every apply,
        # getting a new sw_if_index - reconfiguring it must reattach it to
        # the bridge as BVI rather than leaving the bridge pointing at the
        # stale, now-deleted interface
        self.cli_set(
            interfaces_path + ['loopback', f'vpplo{vni}', 'mac', '00:50:00:00:00:23']
        )
        self.cli_commit()

        _, out = rc_cmd('sudo vppctl show bridge-domain 10 detail')
        normalized_out = re.sub(r'\s+', ' ', out)
        self.assertRegex(normalized_out, r'10 1 \d+ off')
        self.assertRegex(out, r'\bloop23\s+\d+\s+\d+\s+\d+\s+\*\s+')

        # A member without VLANs loses promiscuous mode when it leaves the
        # bridge
        self.cli_delete(
            bridge_path + [interface_bridge, 'member', 'interface', interface]
        )
        self.cli_commit()

        _, out = rc_cmd('sudo vppctl show mode')
        self.assertIn(f'l3 {interface} ', out)
        _, out = rc_cmd(f'sudo vppctl show hardware-interfaces {interface}')
        self.assertNotRegex(out, r'flags:.*\bpromisc\b')

        # A member with its own VLAN (vif) must keep promiscuous mode after
        # it leaves the bridge
        self.cli_set(bridge_path + [interface_bridge, 'member', 'interface', interface])
        self.cli_set(['interfaces', 'ethernet', interface, 'vif', '10'])
        self.cli_commit()
        self.cli_delete(
            bridge_path + [interface_bridge, 'member', 'interface', interface]
        )
        self.cli_commit()
        _, out = rc_cmd('sudo vppctl show mode')
        self.assertIn(f'l3 {interface} ', out)
        _, out = rc_cmd(f'sudo vppctl show hardware-interfaces {interface}')
        self.assertRegex(out, r'flags:.*\bpromisc\b')

        # cannot remove loopback interface while it is used as BVI
        self.cli_delete(interfaces_path + ['loopback', f'vpplo{vni}'])
        with self.assertRaises(ConfigSessionError):
            self.cli_commit()

    def test_06_2_vpp_bridge_gre_teb_all_members(self):
        gre_path = interfaces_path + ['gre']
        bridge_path = interfaces_path + ['bridge']
        bridge = 'vppbr1'
        gre_l3 = 'vppgre1'
        gre_teb = 'vppgre2'
        source_address = '192.0.2.1'

        # GRE source address must be configured on the system
        self.cli_set(
            ['interfaces', 'ethernet', interface, 'address', f'{source_address}/24']
        )

        # Add member with allowed prefix but not yet configured in VPP
        self.cli_set(bridge_path + [bridge, 'member', 'interface', gre_l3])
        err_msg = wrapped_error_regex(
            f'Interface "{gre_l3}" does not exist in VPP and cannot be a '
            'bridge member'
        )
        with self.assertRaisesRegex(ConfigSessionError, err_msg):
            self.cli_commit()

        # GRE with tunnel-type l3, already a bridge member
        self.cli_set(gre_path + [gre_l3, 'source-address', source_address])
        self.cli_set(gre_path + [gre_l3, 'remote', '192.0.2.253'])
        self.cli_set(gre_path + [gre_l3, 'tunnel-type', 'l3'])

        # GRE with tunnel-type teb
        self.cli_set(gre_path + [gre_teb, 'source-address', source_address])
        self.cli_set(gre_path + [gre_teb, 'remote', '192.0.2.254'])
        self.cli_set(gre_path + [gre_teb, 'tunnel-type', 'teb'])

        # Add teb GRE as the last bridge member
        self.cli_set(bridge_path + [bridge, 'member', 'interface', gre_teb])

        # l3 GRE must be rejected even though the last member is teb
        err_msg = wrapped_error_regex(
            f'GRE interface "{gre_l3}" in bridge must have tunnel-type "teb".'
        )
        with self.assertRaisesRegex(ConfigSessionError, err_msg):
            self.cli_commit()

        # All GRE members are teb, commit must succeed
        self.cli_set(gre_path + [gre_l3, 'tunnel-type', 'teb'])
        self.cli_commit()

        # Add member with allowed prefix but not configured in VPP
        self.cli_set(bridge_path + [bridge, 'member', 'interface', 'vppgre99'])
        err_msg = wrapped_error_regex(
            'Interface "vppgre99" does not exist in VPP and cannot be a '
            'bridge member'
        )
        with self.assertRaisesRegex(ConfigSessionError, err_msg):
            self.cli_commit()

    def test_07_vpp_ipip(self):
        ipip_path = interfaces_path + ['ipip']
        interface_ipip = 'vppipip12'
        source_address = '192.0.2.1'
        new_source_address = '192.0.2.2'
        remote_address = '192.0.2.5'
        address = '10.0.0.0'

        self.cli_set(['interfaces', 'ethernet', interface, 'address', '192.0.2.1/24'])
        self.cli_set(ipip_path + [interface_ipip, 'source-address', source_address])
        self.cli_set(ipip_path + [interface_ipip, 'remote', remote_address])
        self.cli_set(ipip_path + [interface_ipip, 'address', f'{address}/31'])

        # commit changes
        self.cli_commit()

        self.assertTrue(os.path.isdir(f'/sys/class/net/{interface_ipip}'))
        current_address = get_address(interface_ipip)
        self.assertEqual(address, current_address)

        # check ipip interface
        _, out = rc_cmd('sudo vppctl show ipip tunnel')
        required_str = f'[0] instance 12 src {source_address} dst {remote_address}'
        self.assertIn(required_str, out)

        # update ipip interface
        self.cli_set(ipip_path + [interface_ipip, 'source-address', new_source_address])

        # source address of the tunnel interface should be configured
        # expect raise ConfigError
        with self.assertRaises(ConfigSessionError):
            self.cli_commit()

        self.cli_set(
            ['interfaces', 'ethernet', interface, 'address', f'{new_source_address}/24']
        )
        self.cli_commit()

        # check ipip interface after update
        _, out = rc_cmd('sudo vppctl show ipip tunnel')
        required_str = f'[0] instance 12 src {new_source_address} dst {remote_address}'
        self.assertIn(required_str, out)
        self.assertTrue(os.path.isdir(f'/sys/class/net/{interface_ipip}'))
        self.assertEqual(address, current_address)

        # delete ipip interface
        self.cli_delete(ipip_path + [interface_ipip])
        self.cli_commit()

    def test_08_vpp_xconnect(self):
        xconn_path = interfaces_path + ['xconnect']
        vni = '23'
        interface_vxlan = f'vppvxlan{vni}'
        interface_xconnect = f'vppxcon{vni}'
        source_address = '192.0.2.1'
        remote_address = '192.0.2.254'

        self.cli_set(['interfaces', 'ethernet', interface, 'address', '192.0.2.1/24'])
        self.cli_set(
            interfaces_path
            + ['vxlan', interface_vxlan, 'source-address', source_address]
        )
        self.cli_set(
            interfaces_path + ['vxlan', interface_vxlan, 'remote', remote_address]
        )
        self.cli_set(interfaces_path + ['vxlan', interface_vxlan, 'vni', vni])

        # Add xconneect
        self.cli_set(
            xconn_path + [interface_xconnect, 'member', 'interface', interface]
        )

        # Cross connect interfaces require 2 interfaces
        # expect raise ConfigError
        with self.assertRaises(ConfigSessionError):
            self.cli_commit()

        self.cli_set(
            xconn_path + [interface_xconnect, 'member', 'interface', interface_vxlan]
        )

        # commit changes
        self.cli_commit()

        # check interface mode
        _, out = rc_cmd('sudo vppctl show mode')
        required_str_list = [
            f'l2 xconnect {interface} vxlan_tunnel{vni}',
            f'l2 xconnect vxlan_tunnel{vni} {interface}',
        ]
        for required_string in required_str_list:
            self.assertIn(required_string, out)

        # T9702: an xconnect member without VLANs must keep promiscuous mode
        # after a commit under its ethernet node
        _, out = rc_cmd(f'sudo vppctl show hardware-interfaces {interface}')
        self.assertRegex(out, r'flags:.*\bpromisc\b')
        self.cli_set(['interfaces', 'ethernet', interface, 'description', 'T9702'])
        self.cli_commit()
        _, out = rc_cmd(f'sudo vppctl show hardware-interfaces {interface}')
        self.assertRegex(out, r'flags:.*\bpromisc\b')

        # Cannot add members of cross-connect interface to bond/bridge
        # expect raise ConfigError
        self.cli_set(
            interfaces_path
            + ['bonding', 'vppbond1', 'member', 'interface', interface_vxlan]
        )
        with self.assertRaises(ConfigSessionError):
            self.cli_commit()
        self.cli_delete(interfaces_path + ['bonding'])

        # delete xconnect interface
        self.cli_delete(xconn_path + [interface_xconnect])
        self.cli_commit()

        # check delete xconnect interface
        _, out = rc_cmd('sudo vppctl show mode')
        for required_string in required_str_list:
            self.assertNotIn(required_string, out)

        # A member without VLANs loses promiscuous mode when it leaves the
        # xconnect
        _, out = rc_cmd(f'sudo vppctl show hardware-interfaces {interface}')
        self.assertNotRegex(out, r'flags:.*\bpromisc\b')

        # re-create the xconnect with a member that has its own VLAN (vif)
        self.cli_set(
            xconn_path + [interface_xconnect, 'member', 'interface', interface]
        )
        self.cli_set(
            xconn_path + [interface_xconnect, 'member', 'interface', interface_vxlan]
        )
        self.cli_set(['interfaces', 'ethernet', interface, 'vif', '10'])
        self.cli_commit()

        self.cli_delete(xconn_path + [interface_xconnect])
        self.cli_commit()

        # A member with its own VLAN (vif) must keep promiscuous mode after
        # it leaves the xconnect
        _, out = rc_cmd(f'sudo vppctl show hardware-interfaces {interface}')
        self.assertRegex(out, r'flags:.*\bpromisc\b')

    def test_09_vpp_driver_options(self):
        driver_options = {
            'num-rx-desc': '512',
            'num-tx-desc': '512',
            'num-rx-queues': '2',
            'num-tx-queues': '2',
        }
        cpu_cores = '2'

        base_interface_path = base_path + ['settings', 'interface', interface]

        for option, value in driver_options.items():
            self.cli_set(base_interface_path + [option, value])

        # rx/tx queue configuration expect VPP workers to be set
        # expect raise ConfigError
        with self.assertRaises(ConfigSessionError):
            self.cli_commit()

        self.cli_set(resource_path + ['cpu-cores', cpu_cores])

        # # DPDK driver expect only dpdk-options and not xdp-options to be set
        # # expect raise ConfigError
        # self.cli_set(base_interface_path + ['xdp-options', 'zero-copy'])
        #
        # with self.assertRaises(ConfigSessionError):
        #     self.cli_commit()
        #
        # # delete xdp-options and apply commit
        # self.cli_delete(base_interface_path + ['xdp-options'])

        self.cli_commit()

        # check dpdk options in config file
        config = read_file(VPP_CONF)

        for option, value in driver_options.items():
            self.assertIn(f'{option} {value}', config)

    def test_10_vpp_cpu_cores(self):
        cpu_cores = '2'
        isolated_cpus = get_isolated_cpus()
        main_core = str(isolated_cpus[0])  # first isolated core is set as main-core
        corelist_workers = list_to_range_str(isolated_cpus[1 : int(cpu_cores)])

        # verify 'cpu-cores' are set not correctly
        # expect raise ConfigError
        self.cli_set(resource_path + ['cpu-cores', '99'])
        with self.assertRaises(ConfigSessionError):
            self.cli_commit()

        self.cli_set(resource_path + ['cpu-cores', cpu_cores])
        self.cli_commit()

        config_entries = (
            f'main-core {main_core}',
            f'corelist-workers {corelist_workers}',
            'dev 0000:00:00.0',
        )

        # Check configured options
        config = read_file(VPP_CONF)
        for config_entry in config_entries:
            self.assertIn(config_entry, config)

    def test_11_1_buffer_page_size(self):
        sizes = ['4K', '2M']
        for size in sizes:
            self.cli_set(resource_path + ['buffers', 'page-size', size])
            self.cli_commit()

            conf = get_vpp_config()
            self.assertEqual(conf['buffers']['page-size'], size)

    def test_11_2_statseg_page_size(self):
        sizes = ['4K', '2M']
        for size in sizes:
            self.cli_set(resource_path + ['memory', 'stats', 'page-size', size])
            self.cli_commit()

            conf = get_vpp_config()
            self.assertEqual(conf['statseg']['page-size'], size)

    def test_11_3_mem_page_size(self):
        sizes = ['4K', '2M']
        for size in sizes:
            self.cli_set(resource_path + ['memory', 'main-heap-page-size', size])
            self.cli_commit()

            conf = get_vpp_config()
            self.assertEqual(conf['memory']['main-heap-page-size'], size)

    def test_11_4_statseg_per_node_counters(self):
        self.cli_set(resource_path + ['memory', 'stats', 'per-node-counters'])
        self.cli_commit()

        conf = get_vpp_config()
        self.assertEqual(conf['statseg']['per-node-counters'], 'on')

    def test_12_vpp_ipsec_xfrm_nl(self):
        rx_buffer_zise = default_resource_map.get('netlink_rx_buffer_size')

        self.cli_set(base_path + ['settings', 'ipsec-acceleration'])
        self.cli_commit()

        config_entries = (
            'linux-xfrm-nl',
            'enable-route-mode-ipsec',
            'interface ipsec',
            f'nl-rx-buffer-size {rx_buffer_zise}',
        )

        # Check configured options
        config = read_file(VPP_CONF)
        for config_entry in config_entries:
            self.assertIn(config_entry, config)

    def test_13_1_vpp_cgnat(self):
        base_cgnat = base_path + ['nat', 'cgnat']
        iface_out = 'eth0'
        iface_inside = 'eth1'
        timeout_udp = '150'
        timeout_icmp = '30'
        timeout_tcp_est = '600'
        timeout_tcp_trans = '120'
        inside_prefix = '100.64.0.0/24'
        outside_prefix = '192.0.2.1/32'

        self.cli_set(base_path + ['settings', 'interface', iface_out])
        self.cli_set(base_cgnat + ['interface', 'inside', iface_inside])
        self.cli_set(base_cgnat + ['interface', 'outside', iface_out])
        self.cli_set(base_cgnat + ['rule', '100', 'inside-prefix', inside_prefix])
        self.cli_set(base_cgnat + ['rule', '100', 'outside-prefix', outside_prefix])
        self.cli_set(base_cgnat + ['timeout', 'icmp', timeout_icmp])
        self.cli_set(base_cgnat + ['timeout', 'tcp-established', timeout_tcp_est])
        self.cli_set(base_cgnat + ['timeout', 'tcp-transitory', timeout_tcp_trans])
        self.cli_set(base_cgnat + ['timeout', 'udp', timeout_udp])
        self.cli_commit()

        # Check interfaces
        _, out = rc_cmd('sudo vppctl show det44 interfaces')
        self.assertIn(f'{iface_inside} in', out)
        self.assertIn(f'{iface_out} out', out)

        # Check mappings
        _, out = rc_cmd('sudo vppctl show det44 mappings')
        self.assertIn(inside_prefix, out)
        self.assertIn(outside_prefix, out)

        # Check timeouts
        _, out = rc_cmd('sudo vppctl show det44 timeouts')
        self.assertIn(f'udp timeout: {timeout_udp}sec', out)
        self.assertIn(f'tcp established timeout: {timeout_tcp_est}sec', out)
        self.assertIn(f'tcp transitory timeout: {timeout_tcp_trans}sec', out)
        self.assertIn(f'icmp timeout: {timeout_icmp}sec', out)

        # Add a second inside and a second outside interface
        self.cli_set(interfaces_path + ['loopback', 'vpplo11'])
        self.cli_set(interfaces_path + ['loopback', 'vpplo12'])
        self.cli_set(interfaces_path + ['loopback', 'vpplo13'])
        self.cli_set(base_cgnat + ['interface', 'inside', 'vpplo11'])
        self.cli_set(base_cgnat + ['interface', 'outside', 'vpplo13'])
        self.cli_commit()

        _, out = rc_cmd('sudo vppctl show det44 interfaces')
        self.assertIn('loop11 in', out)
        self.assertIn('loop13 out', out)
        self.assertIn(f'{iface_inside} in', out)
        self.assertIn(f'{iface_out} out', out)
        # header + 2 inside + 2 outside
        self.assertEqual(len(out.split('\n')), 5)

        # Mark an interface directly in VPP, it must survive CGNAT commits
        rc_cmd('sudo vppctl set interface det44 inside loop12')

        # Remove the second inside and outside interfaces from CGNAT
        self.cli_delete(base_cgnat + ['interface', 'inside', 'vpplo11'])
        self.cli_delete(base_cgnat + ['interface', 'outside', 'vpplo13'])
        self.cli_commit()

        _, out = rc_cmd('sudo vppctl show det44 interfaces')
        self.assertNotIn('loop11', out)
        self.assertNotIn('loop13', out)
        self.assertIn('loop12 in', out)
        self.assertIn(f'{iface_inside} in', out)
        self.assertIn(f'{iface_out} out', out)
        # header + 2 inside + outside
        self.assertEqual(len(out.split('\n')), 4)

        # The remaining outside interface keeps the pool route
        _, out = rc_cmd(f'sudo vppctl show ip fib {outside_prefix}')
        pool_address = outside_prefix.split('/')[0]
        self.assertIn(f'dpo-receive: {pool_address} on {iface_out}', out)

        # Add and delete a second rule with the same pool,
        # the remaining rule keeps the pool route
        self.cli_set(base_cgnat + ['rule', '200', 'inside-prefix', '100.65.0.0/24'])
        self.cli_set(base_cgnat + ['rule', '200', 'outside-prefix', outside_prefix])
        self.cli_commit()

        self.cli_delete(base_cgnat + ['rule', '200'])
        self.cli_commit()

        _, out = rc_cmd(f'sudo vppctl show ip fib {outside_prefix}')
        self.assertIn(f'dpo-receive: {pool_address} on {iface_out}', out)

    def test_13_2_vpp_cgnat_bond_with_vifs(self):
        base_cgnat = base_path + ['nat', 'cgnat']
        base_bond = interfaces_path + ['bonding']
        iface_bond = 'vppbond0'
        vif_1 = '23'
        vif_2 = '24'
        iface_out = f'{iface_bond}.{vif_1}'
        iface_inside = f'{iface_bond}.{vif_2}'
        address_1 = '100.64.0.23/32'
        address_2 = '192.0.2.1/32'

        self.cli_set(base_bond + [iface_bond, 'member', 'interface', interface])
        self.cli_set(base_bond + [iface_bond, 'vif', vif_1, 'address', address_1])
        self.cli_set(base_bond + [iface_bond, 'vif', vif_2, 'address', address_2])

        self.cli_set(base_cgnat + ['interface', 'inside', iface_inside])
        self.cli_set(base_cgnat + ['interface', 'outside', iface_out])
        self.cli_set(base_cgnat + ['rule', '100', 'inside-prefix', address_1])
        self.cli_set(base_cgnat + ['rule', '100', 'outside-prefix', address_2])
        self.cli_commit()

        # Check interfaces
        _, out = rc_cmd('sudo vppctl show det44 interfaces')
        self.assertIn(f'BondEthernet0.{vif_2} in', out)
        self.assertIn(f'BondEthernet0.{vif_1} out', out)

        # Change bonding interface configuration
        self.cli_set(base_bond + [iface_bond, 'mode', '802.3ad'])
        self.cli_commit()

        # Check interfaces
        _, out = rc_cmd('sudo vppctl show det44 interfaces')
        self.assertIn(f'BondEthernet0.{vif_2} in', out)
        self.assertIn(f'BondEthernet0.{vif_1} out', out)

        # Verify only expected interfaces are shown:
        # header + inside + outside = 3 lines total
        lines = out.split('\n')
        self.assertTrue(len(lines) == 3)

        # Cannot remove inside/outside interface from vpp while it is used in the feature
        # expect raise ConfigError
        self.cli_delete(base_bond + [iface_bond, 'vif', vif_1])
        with self.assertRaises(ConfigSessionError):
            self.cli_commit()
        self.cli_discard()

    def test_14_vpp_nat44(self):
        base_nat = base_path + ['nat', 'nat44']
        exclude_local_addr = '100.64.0.52'
        exclude_local_port = '22'
        iface_out = 'eth0'
        iface_inside = 'eth1'
        timeout_udp = '150'
        timeout_icmp = '30'
        timeout_tcp_est = '600'
        timeout_tcp_trans = '120'
        translation_pool = '192.0.2.1-192.0.2.2'
        static_ext_addr = '192.0.2.55'
        static_local_addr = '100.64.0.55'
        sess_limit = '64000'

        self.cli_set(base_path + ['settings', 'interface', iface_out])
        self.cli_set(base_nat + ['interface', 'inside', iface_inside])
        self.cli_set(base_nat + ['interface', 'outside', iface_out])
        self.cli_set(
            base_nat + ['address-pool', 'translation', 'address', translation_pool]
        )
        self.cli_commit()

        # Forwarding is disabled when only dynamic NAT is configured
        vpp = VPPControl()
        out = vpp.api.nat44_show_running_config().forwarding_enabled
        self.assertFalse(out)

        self.cli_set(
            base_nat + ['exclude', 'rule', '100', 'local-address', exclude_local_addr]
        )
        self.cli_set(
            base_nat + ['exclude', 'rule', '100', 'local-port', exclude_local_port]
        )

        # cannot set local-port without specifying protocol
        # expect raise ConfigError
        with self.assertRaises(ConfigSessionError):
            self.cli_commit()

        self.cli_set(base_nat + ['exclude', 'rule', '100', 'protocol', 'tcp'])
        self.cli_set(
            base_nat + ['static', 'rule', '100', 'external', 'address', static_ext_addr]
        )
        self.cli_set(
            base_nat + ['static', 'rule', '100', 'local', 'address', static_local_addr]
        )

        self.cli_set(base_nat + ['session-limit', sess_limit])
        self.cli_set(base_nat + ['timeout', 'icmp', timeout_icmp])
        self.cli_set(base_nat + ['timeout', 'tcp-established', timeout_tcp_est])
        self.cli_set(base_nat + ['timeout', 'tcp-transitory', timeout_tcp_trans])
        self.cli_set(base_nat + ['timeout', 'udp', timeout_udp])
        self.cli_commit()

        # Check addresses
        _, out = rc_cmd('sudo vppctl show nat44 addresses')
        self.assertIn(translation_pool.split('-')[0], out)
        self.assertIn(translation_pool.split('-')[1], out)

        # Check interfaces
        _, out = rc_cmd('sudo vppctl show nat44 interfaces')
        self.assertIn(f'{iface_inside} in', out)
        self.assertIn(f'{iface_out} out', out)

        # Check mappings
        _, out = rc_cmd('sudo vppctl show nat44 static mappings')
        self.assertIn(
            f'local {static_local_addr} external {static_ext_addr} vrf 0', out
        )
        self.assertIn(f'{exclude_local_addr}:{exclude_local_port} vrf 0', out)

        # Check timeouts
        _, out = rc_cmd('sudo vppctl show nat timeouts')
        self.assertIn(f'udp timeout: {timeout_udp}sec', out)
        self.assertIn(f'tcp-established timeout: {timeout_tcp_est}sec', out)
        self.assertIn(f'tcp-transitory timeout: {timeout_tcp_trans}sec', out)
        self.assertIn(f'icmp timeout: {timeout_icmp}sec', out)

        # Summary
        _, out = rc_cmd('sudo vppctl show nat44 summary')
        self.assertIn(f'max translations per thread: {sess_limit} fib 0', out)

        # Forwarding should be disabled with statyc+dynamic NAT
        vpp = VPPControl()
        out = vpp.api.nat44_show_running_config().forwarding_enabled
        self.assertFalse(out)

        # Delete dynamic NAT and check forwarding
        self.cli_delete(base_nat + ['address-pool'])
        self.cli_commit()

        # Forwarding should be enabled if only statyc NAT is configured
        vpp = VPPControl()
        out = vpp.api.nat44_show_running_config().forwarding_enabled
        self.assertTrue(out)

        # Restart VPP and change an interface used by the unchanged NAT44 in the
        # same commit: NAT44 must find the interface in VPP
        loopback = 'vpplo1'
        self.cli_set(interfaces_path + ['loopback', loopback])
        self.cli_set(base_nat + ['interface', 'inside', loopback])
        self.cli_commit()

        self.cli_set(base_path + ['settings', 'ignore-kernel-routes'])
        self.cli_set(interfaces_path + ['loopback', loopback, 'description', 'nat'])
        self.cli_commit()

        _, out = rc_cmd('sudo vppctl show nat44 interfaces')
        self.assertIn(f'{vpp_iface_name_transform(loopback)} in', out)

    def test_15_1_vpp_sflow(self):
        base_sflow = ['system', 'sflow']
        sampling_rate = '1500'
        polling_interval = '55'
        header_bytes = '256'
        iface_2 = 'eth0'

        self.cli_set(base_path + ['sflow', 'interface', interface])
        self.cli_set(base_path + ['sflow', 'header-bytes', header_bytes])
        self.cli_set(base_sflow + ['interface', interface])
        self.cli_set(base_sflow + ['server', '127.0.0.1'])
        self.cli_set(base_sflow + ['sampling-rate', sampling_rate])
        self.cli_set(base_sflow + ['polling', polling_interval])
        self.cli_set(base_sflow + ['vpp'])
        self.cli_commit()

        # Check sFlow
        _, out = rc_cmd('sudo vppctl show sflow')

        expected_entries = (
            f'sflow sampling-rate {sampling_rate}',
            'sflow direction rx',
            f'sflow polling-interval {polling_interval}',
            f'sflow header-bytes {header_bytes}',
            f'sflow enable {interface}',
            'interfaces enabled: 1',
        )

        for expected_entry in expected_entries:
            self.assertIn(expected_entry, out)

        self.cli_set(base_path + ['settings', 'interface', iface_2])
        self.cli_set(base_path + ['sflow', 'interface', iface_2])

        self.cli_commit()

        # Check sFlow
        _, out = rc_cmd('sudo vppctl show sflow')

        expected_entries = (
            f'sflow enable {interface}',
            f'sflow enable {iface_2}',
            'interfaces enabled: 2',
        )

        for expected_entry in expected_entries:
            self.assertIn(expected_entry, out)

        # Cannot remove interface from vpp while it is used in the feature
        # expect raise ConfigError
        self.cli_delete(base_path + ['settings', 'interface', iface_2])
        with self.assertRaises(ConfigSessionError):
            self.cli_commit()
        self.cli_discard()

        # cannot delete system sFlow configuration if VPP sFlow is configured
        # expect raise ConfigError
        self.cli_delete(base_sflow)
        with self.assertRaises(ConfigSessionError):
            self.cli_commit()

        self.cli_delete(base_path + ['sflow'])
        self.cli_commit()

        # Check interfaces are deleted from VPP sFlow
        _, out = rc_cmd('sudo vppctl show sflow')
        self.assertIn('interfaces enabled: 0', out)

    def test_15_2_vpp_sflow_bonding_member(self):
        # T9312: enabling sFlow on a bonding member (a physical port) is
        # allowed, but on the bond interface itself it is rejected.
        bond_path = interfaces_path + ['bonding']
        interface_bond = 'vppbond23'
        base_sflow = ['system', 'sflow']

        self.cli_set(base_sflow + ['server', '127.0.0.1'])
        self.cli_set(base_sflow + ['vpp'])

        # enable sFlow on a bonding member - it must be accepted
        self.cli_set(bond_path + [interface_bond, 'member', 'interface', interface])
        self.cli_set(bond_path + [interface_bond, 'mode', '802.3ad'])
        self.cli_set(base_path + ['sflow', 'interface', interface])
        self.cli_commit()

        _, out = rc_cmd('sudo vppctl show sflow')
        self.assertIn(f'sflow enable {interface}', out)
        self.assertIn('interfaces enabled: 1', out)

        # enabling sFlow on the bond interface itself must be rejected
        self.cli_set(base_path + ['sflow', 'interface', interface_bond])
        with self.assertRaises(ConfigSessionError):
            self.cli_commit()
        self.cli_discard()

        # cleanup system sFlow
        self.cli_delete(base_sflow)

    def test_16_resource_limits(self):
        max_map_count = '100000'
        shmmax = '55555555555555'
        hr_path = ['system', 'option', 'resource-limits']

        # Check if max-map-count has default auto calculated value
        # but not less than '65530'
        self.assertEqual(sysctl_read(['vm', 'max_map_count']), '65530')
        # The same is with: kernel.shmmax = '8589934592'
        self.assertEqual(sysctl_read(['kernel', 'shmmax']), '8589934592')

        # Change max-map-count, shmmax and check
        self.cli_set(hr_path + ['max-map-count', max_map_count])
        self.cli_set(hr_path + ['shmmax', shmmax])
        self.cli_commit()

        self.assertEqual(sysctl_read(['vm', 'max_map_count']), max_map_count)
        self.assertEqual(sysctl_read(['kernel', 'shmmax']), shmmax)

        # We expect max-map-count and shmmax will return auto calculated values
        self.cli_delete(hr_path + ['max-map-count'])
        self.cli_delete(hr_path + ['shmmax'])
        self.cli_commit()

        self.assertEqual(sysctl_read(['vm', 'max_map_count']), '65530')
        self.assertEqual(sysctl_read(['kernel', 'shmmax']), '8589934592')

    def test_17_1_vpp_pppoe_mapping(self):
        config_file = '/run/accel-pppd/pppoe.conf'
        pool = "TEST-POOL"
        vni = '23'
        pppoe_base = ['service', 'pppoe-server']

        self.cli_set(['interfaces', 'ethernet', interface, 'vif', vni])

        # Basic pppoe-server config
        self.cli_set(pppoe_base + ['authentication', 'mode', 'noauth'])
        self.cli_set(pppoe_base + ['gateway-address', '192.0.2.1'])
        self.cli_set(pppoe_base + ['client-ip-pool', pool, 'range', '192.0.2.0/24'])
        self.cli_set(pppoe_base + ['default-pool', pool])

        self.cli_set(pppoe_base + ['interface', interface])
        self.cli_set(pppoe_base + ['interface', f'{interface}.{vni}'])

        self.cli_commit()

        # Validate configuration values
        config = read_file(config_file)

        # Validate configuration
        # PPPoE on VPP-managed interfaces automatically get control-plane integration
        self.assertIn(f'interface={interface},vpp-cp=true', config)
        self.assertIn(f'interface={interface}.{vni},vpp-cp=true', config)

        # Check pppoe mapping
        _, out = rc_cmd('sudo vppctl show pppoe control-plane binding')
        self.assertRegex(out, rf'{interface}\s+tap4096')
        self.assertRegex(out, rf'{interface}.{vni}\s+tap4096.23')

        # check if dependency is called and mapping is correct after changes in vpp script
        self.cli_set(
            base_path + ['settings', 'interface', interface, 'num-tx-desc', '512']
        )
        self.cli_commit()

        # Check pppoe mapping
        _, out = rc_cmd('sudo vppctl show pppoe control-plane binding')
        self.assertRegex(out, rf'{interface}\s+tap4096')
        self.assertRegex(out, rf'{interface}.{vni}\s+tap4096.23')

        # A new VLAN in the range is mapped and restarts the PPPoE server.
        # Only the ethernet config changes: the ethernet script runs the
        # PPPoE script
        self.cli_set(pppoe_base + ['interface', interface, 'vlan', '30-31'])
        self.cli_commit()
        pid = process_named_running('accel-pppd')
        self.assertIsNotNone(pid)
        self.cli_set(['interfaces', 'ethernet', interface, 'vif', '30'])
        self.cli_commit()
        new_pid = process_named_running('accel-pppd')
        self.assertIsNotNone(new_pid)
        self.assertNotEqual(pid, new_pid)

        _, out = rc_cmd('sudo vppctl show pppoe control-plane binding')
        self.assertRegex(out, rf'{interface}\.30\s+tap4096\.30')

        # The same for a new vif-s in the range
        pid = new_pid
        self.cli_set(['interfaces', 'ethernet', interface, 'vif-s', '31'])
        self.cli_commit()
        new_pid = process_named_running('accel-pppd')
        self.assertIsNotNone(new_pid)
        self.assertNotEqual(pid, new_pid)

        _, out = rc_cmd('sudo vppctl show pppoe control-plane binding')
        self.assertRegex(out, rf'{interface}\.31\s+tap4096\.31')

        # A protocol change creates the vif-s again: it stays mapped and
        # does not restart the PPPoE server
        pid = process_named_running('accel-pppd')
        self.assertIsNotNone(pid)
        self.cli_set(
            ['interfaces', 'ethernet', interface, 'vif-s', '31', 'protocol', '802.1q']
        )
        self.cli_commit()
        self.assertEqual(pid, process_named_running('accel-pppd'))

        _, out = rc_cmd('sudo vppctl show pppoe control-plane binding')
        self.assertRegex(out, rf'{interface}\.31\s+tap4096\.31')

        # A VLAN added outside the VLAN range is not in the config file,
        # is not mapped and does not restart the PPPoE server
        pid = process_named_running('accel-pppd')
        self.assertIsNotNone(pid)
        self.cli_set(['interfaces', 'ethernet', interface, 'vif', '40'])
        self.cli_commit()
        self.assertEqual(pid, process_named_running('accel-pppd'))

        config = read_file(config_file)
        self.assertIn(f'interface=re:^{interface}\\.(3[0-1])$,vpp-cp=true', config)
        self.assertNotIn(f'{interface}.40', config)

        _, out = rc_cmd('sudo vppctl show pppoe control-plane binding')
        self.assertRegex(out, rf'{interface}\.30\s+tap4096\.30')
        self.assertNotIn(f'{interface}.40', out)

        # A QoS change creates the VLAN again: it stays mapped and does not
        # restart the PPPoE server
        self.cli_set(
            ['interfaces', 'ethernet', interface, 'vif', '30', 'egress-qos', '0:1']
        )
        self.cli_commit()
        self.assertEqual(pid, process_named_running('accel-pppd'))

        _, out = rc_cmd('sudo vppctl show pppoe control-plane binding')
        self.assertRegex(out, rf'{interface}\.30\s+tap4096\.30')

    def test_17_2_vpp_pppoe_invalid_vif(self):
        # Test verify step behavior when referenced PPPoE interface does not actually exist
        pool = "TEST-POOL-2"
        vni = '24'
        pppoe_base = ['service', 'pppoe-server']

        # Basic pppoe-server config
        self.cli_set(pppoe_base + ['authentication', 'mode', 'noauth'])
        self.cli_set(pppoe_base + ['gateway-address', '192.0.3.1'])
        self.cli_set(pppoe_base + ['client-ip-pool', pool, 'range', '192.0.3.0/24'])
        self.cli_set(pppoe_base + ['default-pool', pool])

        self.cli_set(pppoe_base + ['interface', interface, 'combined'])
        self.cli_set(pppoe_base + ['interface', f'{interface}.{vni}'])

        err_msg = f'Virtual Interface "{interface}.{vni}" does not exist'
        with self.assertRaisesRegex(ConfigSessionError, err_msg):
            self.cli_commit()

        # The second commit can throw exception instead of verify error:
        #   - `FileNotFoundError: PCI device tap does not exist`
        # More details here: https://vyos.dev/T8276
        with self.assertRaisesRegex(ConfigSessionError, err_msg):
            self.cli_commit()
        self.assertTrue(interface_exists(interface))

        self.cli_set(['interfaces', 'ethernet', interface, 'vif', vni])
        self.cli_commit()

    def test_17_3_vpp_pppoe_delete_invalid_vif(self):
        # Test verify step behavior when referenced PPPoE virtual interface was deleted
        pool = "TEST-POOL-3"
        vni = '25'
        pppoe_base = ['service', 'pppoe-server']

        # Basic pppoe-server config
        self.cli_set(pppoe_base + ['authentication', 'mode', 'noauth'])
        self.cli_set(pppoe_base + ['gateway-address', '192.0.4.1'])
        self.cli_set(pppoe_base + ['client-ip-pool', pool, 'range', '192.0.4.0/24'])
        self.cli_set(pppoe_base + ['default-pool', pool])
        self.cli_set(pppoe_base + ['interface', interface, 'combined'])
        self.cli_set(pppoe_base + ['interface', f'{interface}.{vni}'])

        err_msg = f'Virtual Interface "{interface}.{vni}" does not exist'
        with self.assertRaisesRegex(ConfigSessionError, err_msg):
            self.cli_commit()

        self.cli_delete(pppoe_base + ['interface', f'{interface}.{vni}'])
        self.cli_commit()

    def test_17_4_vpp_pppoe_invalid_sub_vif(self):
        # Test verify step behavior when referenced PPPoE
        # sub-interface which have several tags does not exist
        pool = "TEST-POOL-4"
        vif_s, vif_c = '26', '10'
        pppoe_base = ['service', 'pppoe-server']

        # Basic pppoe-server config
        self.cli_set(pppoe_base + ['authentication', 'mode', 'noauth'])
        self.cli_set(pppoe_base + ['gateway-address', '192.0.5.1'])
        self.cli_set(pppoe_base + ['client-ip-pool', pool, 'range', '192.0.5.0/24'])
        self.cli_set(pppoe_base + ['default-pool', pool])

        self.cli_set(pppoe_base + ['interface', interface, 'combined'])
        self.cli_set(pppoe_base + ['interface', f'{interface}.{vif_s}.{vif_c}'])

        err_msg = f'Virtual Interface "{interface}.{vif_s}.{vif_c}" does not exist'
        with self.assertRaisesRegex(ConfigSessionError, err_msg):
            self.cli_commit()

        # The second commit can throw exception instead of verify error:
        #   - `FileNotFoundError: PCI device tap does not exist`
        # More details here: https://vyos.dev/T8276
        with self.assertRaisesRegex(ConfigSessionError, err_msg):
            self.cli_commit()
        self.assertTrue(interface_exists(interface))

        self.cli_set(
            ['interfaces', 'ethernet', interface, 'vif-s', vif_s, 'vif-c', vif_c]
        )
        self.cli_commit()

    def test_17_5_vpp_pppoe_bond_vlan_range(self):
        # Subscriber VLANs (a range) and other VLANs on the same bond
        config_file = '/run/accel-pppd/pppoe.conf'
        pool = 'TEST-POOL-5'
        pppoe_base = ['service', 'pppoe-server']
        base_bond = interfaces_path + ['bonding']
        iface_bond = 'vppbond0'
        vpp_bond = 'BondEthernet0'
        vlan_range = '1000-1001'
        vlan_in_1 = '1000'
        vlan_in_2 = '1001'
        vlan_out = '150'
        vlan_out_2 = '1500'

        self.cli_set(base_bond + [iface_bond, 'member', 'interface', interface])
        self.cli_set(base_bond + [iface_bond, 'vif', vlan_in_1])
        self.cli_set(base_bond + [iface_bond, 'vif', vlan_in_2])
        self.cli_set(
            base_bond + [iface_bond, 'vif', vlan_out, 'address', '192.0.2.1/24']
        )

        self.cli_set(pppoe_base + ['authentication', 'mode', 'noauth'])
        self.cli_set(pppoe_base + ['gateway-address', '192.0.6.1'])
        self.cli_set(pppoe_base + ['client-ip-pool', pool, 'range', '192.0.6.0/24'])
        self.cli_set(pppoe_base + ['default-pool', pool])
        self.cli_set(pppoe_base + ['interface', iface_bond, 'vlan', vlan_range])
        self.cli_commit()

        config = read_file(config_file)
        self.assertIn(f'interface=re:^{iface_bond}\\.(100[0-1])$,vpp-cp=true', config)
        self.assertNotIn(f'interface={iface_bond},vpp-cp=true', config)

        # Only VLANs in the range are mapped, not the bond and not VLAN 150
        _, out = rc_cmd('sudo vppctl show pppoe control-plane binding')
        self.assertRegex(out, rf'{vpp_bond}\.{vlan_in_1}\s+\S+\.{vlan_in_1}')
        self.assertRegex(out, rf'{vpp_bond}\.{vlan_in_2}\s+\S+\.{vlan_in_2}')
        self.assertNotIn(f'{vpp_bond}.{vlan_out}', out)
        self.assertNotRegex(out, rf'{vpp_bond}\s')

        # With "combined" the bond itself is mapped too
        self.cli_set(pppoe_base + ['interface', iface_bond, 'combined'])
        self.cli_commit()

        config = read_file(config_file)
        self.assertIn(f'interface={iface_bond},vpp-cp=true', config)

        _, out = rc_cmd('sudo vppctl show pppoe control-plane binding')
        self.assertRegex(out, rf'{vpp_bond}\s')
        self.assertRegex(out, rf'{vpp_bond}\.{vlan_in_1}\s+\S+\.{vlan_in_1}')
        self.assertRegex(out, rf'{vpp_bond}\.{vlan_in_2}\s+\S+\.{vlan_in_2}')
        self.assertNotIn(f'{vpp_bond}.{vlan_out}', out)

        # Changing a non-subscriber VLAN does not restart the PPPoE server
        pid = process_named_running('accel-pppd')
        self.assertIsNotNone(pid)
        self.cli_set(
            base_bond + [iface_bond, 'vif', vlan_out, 'description', 'peering']
        )
        self.cli_commit()
        self.assertEqual(pid, process_named_running('accel-pppd'))

        # Changing a bond option that does not recreate the bond
        # does not restart the PPPoE server
        self.cli_set(base_bond + [iface_bond, 'description', 'subscribers'])
        self.cli_commit()
        self.assertEqual(pid, process_named_running('accel-pppd'))

        # Subscriber VLAN mappings are kept
        _, out = rc_cmd('sudo vppctl show pppoe control-plane binding')
        self.assertRegex(out, rf'{vpp_bond}\.{vlan_in_1}\s+\S+\.{vlan_in_1}')
        self.assertRegex(out, rf'{vpp_bond}\.{vlan_in_2}\s+\S+\.{vlan_in_2}')

        # Changing a subscriber VLAN that stays in the range
        # does not restart the PPPoE server
        self.cli_set(base_bond + [iface_bond, 'vif', vlan_in_1, 'description', 'sub'])
        self.cli_commit()
        self.assertEqual(pid, process_named_running('accel-pppd'))

        # Deleting a subscriber VLAN restarts the PPPoE server
        # and removes its mapping
        self.cli_delete(base_bond + [iface_bond, 'vif', vlan_in_2])
        self.cli_commit()
        new_pid = process_named_running('accel-pppd')
        self.assertIsNotNone(new_pid)
        self.assertNotEqual(pid, new_pid)

        _, out = rc_cmd('sudo vppctl show pppoe control-plane binding')
        self.assertRegex(out, rf'{vpp_bond}\.{vlan_in_1}\s+\S+\.{vlan_in_1}')
        self.assertNotIn(f'{vpp_bond}.{vlan_in_2}', out)

        # Adding a VLAN outside the range does not restart the PPPoE server
        # and the VLAN is not mapped
        pid = process_named_running('accel-pppd')
        self.cli_set(base_bond + [iface_bond, 'vif', vlan_out_2])
        self.cli_commit()
        self.assertEqual(pid, process_named_running('accel-pppd'))

        _, out = rc_cmd('sudo vppctl show pppoe control-plane binding')
        self.assertNotIn(f'{vpp_bond}.{vlan_out_2}', out)

        # A new VLAN in the range is mapped and restarts the PPPoE server.
        # Only the bond config changes: the bond script runs the PPPoE script
        pid = process_named_running('accel-pppd')
        self.assertIsNotNone(pid)
        self.cli_set(base_bond + [iface_bond, 'vif', vlan_in_2])
        self.cli_commit()
        new_pid = process_named_running('accel-pppd')
        self.assertIsNotNone(new_pid)
        self.assertNotEqual(pid, new_pid)

        _, out = rc_cmd('sudo vppctl show pppoe control-plane binding')
        self.assertRegex(out, rf'{vpp_bond}\.{vlan_in_2}\s+\S+\.{vlan_in_2}')

        # Creating the bond again restarts the PPPoE server. The new
        # interfaces are mapped, and no mapping of the old ones is left
        # (it would show a tap in the "Dataplane Interface" column)
        pid = process_named_running('accel-pppd')
        self.assertIsNotNone(pid)
        self.cli_set(base_bond + [iface_bond, 'mac', '00:50:56:00:00:01'])
        self.cli_commit()
        new_pid = process_named_running('accel-pppd')
        self.assertIsNotNone(new_pid)
        self.assertNotEqual(pid, new_pid)

        _, out = rc_cmd('sudo vppctl show pppoe control-plane binding')
        self.assertRegex(out, rf'{vpp_bond}\.{vlan_in_1}\s+\S+\.{vlan_in_1}')
        self.assertRegex(out, rf'{vpp_bond}\.{vlan_in_2}\s+\S+\.{vlan_in_2}')
        self.assertNotRegex(out, r'(?m)^tap')

    def test_18_1_kernel_options_hugepages(self):
        default_hp_size = '2M'
        hp_size_1g = '1G'
        hp_size_2m = '2M'
        hp_count_1g = '2'
        hp_count_2m = '512'
        memory_path = ['system', 'option', 'kernel', 'memory']

        self.cli_set(memory_path + ['default-hugepage-size', default_hp_size])
        self.cli_set(
            memory_path + ['hugepage-size', hp_size_2m, 'hugepage-count', hp_count_2m]
        )
        self.cli_set(
            memory_path + ['hugepage-size', hp_size_1g, 'hugepage-count', '2000']
        )
        # very big number of 1G hugepages, not enough memory for configuring them
        # expect raise ConfigError
        with self.assertRaises(ConfigSessionError):
            self.cli_commit()

        self.cli_set(
            memory_path + ['hugepage-size', hp_size_1g, 'hugepage-count', hp_count_1g]
        )
        self.cli_commit()

        # Read GRUB config file for current running image
        tmp = read_file(
            f'{image.grub.GRUB_DIR_VYOS_VERS}/{image.get_running_image()}.cfg'
        )
        self.assertIn(f' default_hugepagesz={default_hp_size}', tmp)
        self.assertIn(f' hugepagesz={hp_size_1g} hugepages={hp_count_1g}', tmp)
        self.assertIn(f' hugepagesz={hp_size_2m} hugepages={hp_count_2m}', tmp)

    def test_18_2_kernel_options_cpu(self):
        isolate_cpus = '1,2'

        self.cli_set(
            ['system', 'option', 'kernel', 'cpu', 'isolate-cpus', isolate_cpus]
        )
        self.cli_commit()

        # Read GRUB config file for current running image
        tmp = read_file(
            f'{image.grub.GRUB_DIR_VYOS_VERS}/{image.get_running_image()}.cfg'
        )
        self.assertIn(f' isolcpus={isolate_cpus}', tmp)

        # verify 'isolate-cpus' are set not correctly
        # expect raise ConfigError
        self.cli_set(['system', 'option', 'kernel', 'cpu', 'isolate-cpus', '1-99'])
        with self.assertRaises(ConfigSessionError):
            self.cli_commit()
        self.cli_discard()

    def test_19_static_arp(self):
        host = '192.0.2.10'
        mac = '00:01:02:03:04:0a'
        path_static_arp = ['protocols', 'static', 'arp']

        self.cli_set(['interfaces', 'ethernet', interface, 'address', '192.0.2.1/24'])
        self.cli_set(
            path_static_arp + ['interface', interface, 'address', host, 'mac', mac]
        )
        self.cli_commit()

        # Change VPP configuration
        self.cli_set(base_path + ['settings', 'poll-sleep-usec', '50'])

        # Ensure arp entry is not disappeared
        _, neighbors = rc_cmd('sudo ip neighbor')
        self.assertIn(f'{host} dev {interface} lladdr {mac}', neighbors)

        # Check VPP IP neighbors
        _, vpp_neighbors = rc_cmd('sudo vppctl show ip neighbors')
        self.assertRegex(vpp_neighbors, rf'{host}\s+S\s+{mac}\s+{interface}')

        self.cli_delete(path_static_arp)

    def test_20_1_vpp_ipfix(self):
        base_ipfix = base_path + ['ipfix']
        base_collector = base_ipfix + ['collector']
        collector_ip = '127.0.0.2'
        collector_src = '127.0.0.1'
        collector_port = '9374'
        timer_active = '8'
        timer_passive = '32'
        tmplt_interval = '4'
        flow_probe_rec = 'l3'
        not_vpp_interface = 'eth0'

        self.cli_set(base_ipfix + ['active-timeout', timer_active])
        self.cli_set(base_ipfix + ['inactive-timeout', timer_passive])
        self.cli_set(base_ipfix + ['flowprobe-record', flow_probe_rec])
        self.cli_set(base_ipfix + ['interface', interface])
        self.cli_set(base_collector + [collector_ip, 'source-address', collector_src])
        self.cli_set(base_collector + [collector_ip, 'port', collector_port])
        self.cli_set(
            base_collector + [collector_ip, 'template-interval', tmplt_interval]
        )
        self.cli_commit()

        # Test 1: Verify flowprobe parameters
        _, out = rc_cmd('sudo vppctl show flowprobe params')
        required_str = (
            f'{flow_probe_rec} active: {timer_active} passive: {timer_passive}'
        )
        self.assertIn(required_str, out)

        # Test 2: Add non-VPP interface
        self.cli_set(base_ipfix + ['interface', not_vpp_interface])
        with self.assertRaises(ConfigSessionError):
            self.cli_commit()

        self.cli_delete(base_ipfix + ['interface', not_vpp_interface])
        self.cli_set(base_ipfix + ['interface', interface])
        self.cli_commit()

        _, out = rc_cmd('sudo vppctl show flowprobe feature')
        required_str = f'{interface} ip4 rx tx'
        self.assertIn(required_str, out)

        # Test 3: Verify IPFIX exporter via API
        # Set socket permissions to allow test access (owner/group read/write only)
        if os.path.exists('/run/vpp/api.sock'):
            os.system('sudo chmod 666 /run/vpp/api.sock')

        vpp = VPPControl()

        # Get all exporters
        result = vpp.api.ipfix_all_exporter_get()
        # Second element contains the exporter list
        exporters = result[1]

        # Find our configured exporter
        found_exporter = None
        for exporter in exporters:
            if str(exporter.collector_address) == collector_ip:
                found_exporter = exporter
                break

        # Verify exporter parameters
        self.assertIsNotNone(found_exporter, 'IPFIX exporter not found')
        self.assertEqual(str(found_exporter.collector_address), collector_ip)
        self.assertEqual(str(found_exporter.src_address), collector_src)
        self.assertEqual(found_exporter.collector_port, int(collector_port))
        self.assertEqual(found_exporter.template_interval, int(tmplt_interval))
        self.assertEqual(found_exporter.path_mtu, 512)  # Default path MTU
        self.assertEqual(found_exporter.vrf_id, 0)  # Default VRF
        self.assertFalse(found_exporter.udp_checksum)  # Default UDP checksum

        # Test 4: Cleanup - remove configuration
        self.cli_delete(base_ipfix)
        self.cli_commit()

        # Verify cleanup
        result = vpp.api.ipfix_all_exporter_get()
        exporters = result[1]
        # Should only have default exporter (0.0.0.0) left
        non_default_exporters = [
            e for e in exporters if str(e.collector_address) != '0.0.0.0'
        ]
        self.assertEqual(
            len(non_default_exporters), 0, 'Exporters not cleaned up properly'
        )

    def test_20_2_vpp_ipfix_bond(self):
        base_ipfix = base_path + ['ipfix']
        base_bond = interfaces_path + ['bonding']
        iface_bond = 'vppbond0'
        collector_ip = '127.0.0.2'
        collector_src = '127.0.0.1'

        self.cli_set(base_bond + [iface_bond, 'member', 'interface', interface])

        self.cli_set(
            base_ipfix + ['collector', collector_ip, 'source-address', collector_src]
        )
        self.cli_set(base_ipfix + ['interface', iface_bond])
        self.cli_commit()

        vpp_bond_name = vpp_iface_name_transform(iface_bond)
        required_str = f'{vpp_bond_name} ip4 rx tx'

        # Check bonding interface is added to IPFIX
        _, out = rc_cmd('sudo vppctl show flowprobe feature')
        self.assertIn(required_str, out)

        # Change bonding interface configuration
        self.cli_set(base_bond + [iface_bond, 'mode', '802.3ad'])
        self.cli_commit()

        # Check interface
        _, out = rc_cmd('sudo vppctl show flowprobe feature')
        self.assertIn(required_str, out)

    def test_20_3_vpp_ipfix_ipv6_collector(self):
        base_ipfix = base_path + ['ipfix']
        base_collector = base_ipfix + ['collector']
        collector_ip6 = '2001:db8::2'
        collector_src6 = '2001:db8::1'
        collector_ip4 = '192.0.2.2'
        collector_src4 = '192.0.2.1'
        link_local = 'fe80::2'
        tmplt_interval = '4'

        self.cli_commit()

        vpp = VPPControl()

        def exporter(address):
            _, exporters = vpp.api.ipfix_all_exporter_get()
            for e in exporters:
                if str(e.collector_address) == address:
                    return e
            return None

        self.cli_set(base_ipfix + ['interface', interface, 'flow-variant', 'ipv6'])

        # Collector and source address must be of the same address family
        self.cli_set(base_collector + [collector_ip6, 'source-address', collector_src4])
        with self.assertRaises(ConfigSessionError):
            self.cli_commit()

        # Link-local addresses are rejected for the source and the collector
        self.cli_set(base_collector + [collector_ip6, 'source-address', link_local])
        with self.assertRaises(ConfigSessionError):
            self.cli_commit()
        self.cli_delete(base_collector + [collector_ip6])

        self.cli_set(base_collector + [link_local, 'source-address', collector_src6])
        with self.assertRaises(ConfigSessionError):
            self.cli_commit()
        self.cli_delete(base_collector + [link_local])

        self.cli_set(base_collector + [collector_ip6, 'source-address', collector_src6])
        self.cli_set(
            base_collector + [collector_ip6, 'template-interval', tmplt_interval]
        )
        self.cli_commit()

        e = exporter(collector_ip6)
        self.assertIsNotNone(e, 'IPv6 IPFIX exporter not found')
        self.assertEqual(str(e.src_address), collector_src6)
        self.assertEqual(e.collector_port, 4739)  # Default port
        self.assertEqual(e.template_interval, int(tmplt_interval))
        self.assertEqual(e.path_mtu, 512)  # Default path MTU
        self.assertEqual(e.vrf_id, 0)  # Default VRF, IPv6 table

        _, out = rc_cmd('sudo vppctl show flowprobe feature')
        self.assertIn(f'{interface} ip6 rx tx', out)

        _, out = rc_cmd('sudo /usr/libexec/vyos/op_mode/vpp.py show_ipfix_collectors')
        row = [l for l in out.splitlines() if f'[{collector_ip6}]:4739' in l]
        self.assertEqual(len(row), 1, out)
        # VPP always sets the checksum over IPv6, without the udp-checksum option
        self.assertEqual(row[0].split()[-1], 'on')

        # Moving the collector from IPv6 to IPv4 and back in one commit each
        self.cli_delete(base_collector + [collector_ip6])
        self.cli_set(base_collector + [collector_ip4, 'source-address', collector_src4])
        self.cli_commit()
        e = exporter(collector_ip4)
        self.assertIsNotNone(e, 'IPv4 IPFIX exporter not found')
        self.assertFalse(e.udp_checksum)  # IPv4 keeps the configured default
        self.assertIsNone(exporter(collector_ip6))

        self.cli_delete(base_collector + [collector_ip4])
        self.cli_set(base_collector + [collector_ip6, 'source-address', collector_src6])
        self.cli_commit()
        self.assertIsNotNone(exporter(collector_ip6), 'IPv6 IPFIX exporter not found')
        self.assertIsNone(exporter(collector_ip4))

        # Removal disables the exporter
        self.cli_delete(base_ipfix)
        self.cli_commit()
        self.assertIsNone(exporter(collector_ip6))

    def test_21_double_enabling_vpp(self):
        # Verify double enabling of VPP

        # Delete already defined settings from 'setUp' method
        self.cli_delete(base_path)

        # First commit changes
        self.cli_set(base_path + ['settings', 'interface', interface])
        self.cli_set(base_path + ['settings', 'poll-sleep-usec', '20'])
        self.cli_commit()

        # Delete all VPP changes
        self.cli_delete(base_path)
        self.cli_commit()

        # Second commit changes
        self.cli_set(base_path + ['settings', 'interface', interface])
        self.cli_set(base_path + ['settings', 'poll-sleep-usec', '30'])
        self.cli_commit()

        # Ensure that VPP process is active
        self.assertTrue(process_named_running(PROCESS_NAME))

    def test_22_no_vpp_kernel_bridge_cross_membership(self):
        vlan = '123'
        member = f'{interface}.{vlan}'
        bridge_iface = 'br1'

        self.cli_commit()

        # Ensure that VPP process is active
        self.assertTrue(process_named_running(PROCESS_NAME))

        # Attempt to add a VPP interface VLAN as a bridge member
        self.cli_set(['interfaces', 'ethernet', interface, 'vif', vlan])
        self.cli_set(
            ['interfaces', 'bridge', bridge_iface, 'member', 'interface', member]
        )

        # Adding a VPP interface (or its VLAN) as a bridge member is not allowed
        # expect raise ConfigError
        with self.assertRaises(ConfigSessionError):
            self.cli_commit()

        self.cli_delete(base_path)
        self.cli_commit()

        # Ensure interface is a member of bridge
        self.assertTrue(os.path.isdir(f'/sys/class/net/{bridge_iface}/lower_{member}'))

        # Adding a bridge member as a VPP interface is not allowed
        # expect raise ConfigError
        self.cli_set(base_path + ['settings', 'interface', interface])
        with self.assertRaises(ConfigSessionError):
            self.cli_commit()

        self.cli_delete(['interfaces', 'bridge'])
        self.cli_commit()

        # Ensure that VPP process is active
        self.assertTrue(process_named_running(PROCESS_NAME))

    def test_23_1_vpp_acl_subinterface(self):
        base_acl = base_path + ['acl', 'ip']
        vlan = '200'
        subif = f'{interface}.{vlan}'
        acl_name = 'STATEFUL'
        acl_tag = '10'
        rule = '10'

        self.cli_set(['interfaces', 'ethernet', interface, 'vif', vlan])
        self.cli_set(
            base_acl + ['tag-name', acl_name, 'rule', rule, 'action', 'permit']
        )
        self.cli_set(
            base_acl
            + ['interface', subif, 'input', 'acl-tag', acl_tag, 'tag-name', acl_name]
        )
        self.cli_commit()

        vpp = VPPControl()
        subif_index = vpp.get_sw_if_index(subif)
        self.assertIsNotNone(subif_index)

        acl_index = None
        for acl in vpp.api.acl_dump(acl_index=0xFFFFFFFF):
            if acl.tag == acl_name:
                acl_index = acl.acl_index
                break
        self.assertIsNotNone(acl_index)

        acl_interfaces = [
            entry
            for entry in vpp.api.acl_interface_list_dump()
            if entry.sw_if_index == subif_index and entry.count != 0
        ]
        self.assertEqual(len(acl_interfaces), 1)
        self.assertEqual(acl_interfaces[0].n_input, 1)
        self.assertEqual(
            list(acl_interfaces[0].acls)[: acl_interfaces[0].count], [acl_index]
        )

    def test_23_2_vpp_acl_bond_with_vif(self):
        base_acl = base_path + ['acl', 'ip']
        base_bond = interfaces_path + ['bonding']
        bond = 'vppbond0'
        acl_name = 'TEST_ACL'
        vif = '111'
        bond_vif = f'{bond}.{vif}'
        bond_vif_vpp = vpp_iface_name_transform(bond_vif)

        self.cli_set(base_bond + [bond, 'member', 'interface', interface])
        self.cli_set(base_bond + [bond, 'vif', vif])

        self.cli_set(
            base_acl + ['tag-name', acl_name, 'rule', '10', 'action', 'permit']
        )
        self.cli_set(
            base_acl
            + ['interface', bond_vif, 'input', 'acl-tag', '10', 'tag-name', acl_name]
        )
        self.cli_commit()

        # Verify the VIF interface exists in VPP and the ACL was created
        vpp = VPPControl()
        iface_index = vpp.get_sw_if_index(bond_vif_vpp)
        self.assertIsNotNone(iface_index)

        acl_index = None
        for acl in vpp.api.acl_dump(acl_index=0xFFFFFFFF):
            if acl.tag == acl_name:
                acl_index = acl.acl_index
                break
        self.assertIsNotNone(acl_index)

        # Verify the ACL is assigned to the VIF interface
        acl_interfaces = [
            entry
            for entry in vpp.api.acl_interface_list_dump()
            if entry.sw_if_index == iface_index and entry.count != 0
        ]
        self.assertEqual(len(acl_interfaces), 1)
        self.assertEqual(
            list(acl_interfaces[0].acls)[: acl_interfaces[0].count], [acl_index]
        )

        # Change bond mode — this recreates the bond interface and must re-trigger
        # the ACL dependency so the ACL is reapplied to the VIF
        self.cli_set(base_bond + [bond, 'mode', '802.3ad'])
        self.cli_commit()

        # Verify the ACL is still correctly assigned after bond reconfiguration
        vpp = VPPControl()
        iface_index = vpp.get_sw_if_index(bond_vif_vpp)
        self.assertIsNotNone(iface_index)

        acl_interfaces = [
            entry
            for entry in vpp.api.acl_interface_list_dump()
            if entry.sw_if_index == iface_index and entry.count != 0
        ]
        self.assertEqual(len(acl_interfaces), 1)
        self.assertEqual(
            list(acl_interfaces[0].acls)[: acl_interfaces[0].count], [acl_index]
        )

        # Change the bond mode again, with a refused change of the ACL in the
        # same commit: the running ACL must be assigned to the recreated VIF
        self.cli_set(base_bond + [bond, 'mode', 'active-backup'])
        self.cli_set(base_acl + ['tag-name', acl_name, 'rule', '20', 'protocol', 'tcp'])
        with self.assertRaisesRegex(
            ConfigSessionError, wrapped_error_regex('action must be defined')
        ):
            self.cli_commit()
        self.cli_discard()

        vpp = VPPControl()
        iface_index = vpp.get_sw_if_index(bond_vif_vpp)
        self.assertIsNotNone(iface_index)

        acl_interfaces = [
            entry
            for entry in vpp.api.acl_interface_list_dump()
            if entry.sw_if_index == iface_index and entry.count != 0
        ]
        self.assertEqual(len(acl_interfaces), 1)
        self.assertEqual(acl_interfaces[0].n_input, 1)
        self.assertEqual(
            list(acl_interfaces[0].acls)[: acl_interfaces[0].count],
            [
                acl.acl_index
                for acl in vpp.api.acl_dump(acl_index=0xFFFFFFFF)
                if acl.tag == acl_name
            ],
        )

        # Add the VIF to a bridge, which the ACL refuses: the bond is returned
        # to its previous configuration and must get the ACL back
        self.cli_set(base_bond + [bond, 'description', 'refused'])
        self.cli_set(
            interfaces_path + ['bridge', 'vppbr1', 'member', 'interface', bond_vif]
        )
        with self.assertRaisesRegex(
            ConfigSessionError,
            wrapped_error_regex('was returned to its previous configuration'),
        ):
            self.cli_commit()
        self.cli_discard()

        vpp = VPPControl()
        iface_index = vpp.get_sw_if_index(bond_vif_vpp)
        self.assertIsNotNone(iface_index)

        acl_interfaces = [
            entry
            for entry in vpp.api.acl_interface_list_dump()
            if entry.sw_if_index == iface_index and entry.count != 0
        ]
        self.assertEqual(len(acl_interfaces), 1)
        self.assertEqual(acl_interfaces[0].n_input, 1)
        self.assertEqual(
            list(acl_interfaces[0].acls)[: acl_interfaces[0].count],
            [
                acl.acl_index
                for acl in vpp.api.acl_dump(acl_index=0xFFFFFFFF)
                if acl.tag == acl_name
            ],
        )

        # Restart VPP, with a refused change of the ACL in the same commit:
        # the running ACL must be in VPP again
        self.cli_set(base_path + ['settings', 'ignore-kernel-routes'])
        self.cli_set(base_acl + ['tag-name', acl_name, 'rule', '20', 'protocol', 'tcp'])
        with self.assertRaisesRegex(
            ConfigSessionError, wrapped_error_regex('action must be defined')
        ):
            self.cli_commit()
        self.cli_discard()

        vpp = VPPControl()
        iface_index = vpp.get_sw_if_index(bond_vif_vpp)
        self.assertIsNotNone(iface_index)

        acl_interfaces = [
            entry
            for entry in vpp.api.acl_interface_list_dump()
            if entry.sw_if_index == iface_index and entry.count != 0
        ]
        self.assertEqual(len(acl_interfaces), 1)
        self.assertEqual(acl_interfaces[0].n_input, 1)
        self.assertEqual(
            list(acl_interfaces[0].acls)[: acl_interfaces[0].count],
            [
                acl.acl_index
                for acl in vpp.api.acl_dump(acl_index=0xFFFFFFFF)
                if acl.tag == acl_name
            ],
        )

        # Restart VPP, change the bond and delete the ACL in the same commit:
        # the deleted ACL must not return to VPP
        self.cli_delete(base_path + ['settings', 'ignore-kernel-routes'])
        self.cli_set(base_bond + [bond, 'description', 'without-acl'])
        self.cli_delete(base_path + ['acl'])
        self.cli_commit()

        vpp = VPPControl()
        self.assertIsNotNone(vpp.get_sw_if_index(bond_vif_vpp))
        self.assertNotIn(
            acl_name,
            [acl.tag for acl in vpp.api.acl_dump(acl_index=0xFFFFFFFF)],
        )

    def test_24_vpp_lcp_vrf_table_sync(self):
        vlan = '20'
        subif = f'{interface}.{vlan}'
        address = '100.100.100.1/24'
        fib_route = '100.100.100.1/32'
        mgmt_vrf = 'mgmt'
        test_vrf = 'test1'

        def assert_vpp_lcp_table(table_id):
            vpp = VPPControl()
            subif_index = vpp.get_sw_if_index(subif)
            self.assertIsNotNone(subif_index)
            self.assertEqual(vpp.get_interface_ip_table(subif), table_id)
            self.assertIn(address, vpp_ip_addresses_by_index(vpp.api, subif_index))

        def assert_fib_route(table_id, expected=True):
            _, out = rc_cmd(f'sudo vppctl show ip fib table {table_id}')
            if expected:
                self.assertIn(fib_route, out)
            else:
                self.assertNotIn(fib_route, out)

        self.cli_set(['vrf', 'name', mgmt_vrf, 'table', '1000'])
        self.cli_set(
            ['interfaces', 'ethernet', interface, 'vif', vlan, 'address', address]
        )
        self.cli_set(
            ['interfaces', 'ethernet', interface, 'vif', vlan, 'vrf', mgmt_vrf]
        )
        self.cli_commit()

        assert_vpp_lcp_table(1000)
        assert_fib_route(0, expected=False)
        assert_fib_route(1000)

        self.cli_delete(['interfaces', 'ethernet', interface, 'vif', vlan, 'address'])
        self.cli_commit()

        vpp = VPPControl()
        subif_index = vpp.get_sw_if_index(subif)
        self.assertIsNotNone(subif_index)
        self.assertEqual(vpp.get_interface_ip_table(subif), 1000)
        self.assertNotIn(address, vpp_ip_addresses_by_index(vpp.api, subif_index))
        assert_fib_route(0, expected=False)
        assert_fib_route(1000, expected=False)

        self.cli_set(
            ['interfaces', 'ethernet', interface, 'vif', vlan, 'address', address]
        )
        self.cli_commit()

        assert_vpp_lcp_table(1000)
        assert_fib_route(0, expected=False)
        assert_fib_route(1000)

        self.cli_delete(['interfaces', 'ethernet', interface, 'vif', vlan, 'vrf'])
        self.cli_commit()

        assert_vpp_lcp_table(0)
        assert_fib_route(0)
        assert_fib_route(1000, expected=False)

        self.cli_set(
            ['interfaces', 'ethernet', interface, 'vif', vlan, 'vrf', mgmt_vrf]
        )
        self.cli_commit()

        assert_vpp_lcp_table(1000)
        assert_fib_route(0, expected=False)
        assert_fib_route(1000)

        self.cli_set(['vrf', 'name', test_vrf, 'table', '2000'])
        self.cli_set(
            ['interfaces', 'ethernet', interface, 'vif', vlan, 'vrf', test_vrf]
        )
        self.cli_commit()

        assert_vpp_lcp_table(2000)
        assert_fib_route(0, expected=False)
        assert_fib_route(1000, expected=False)
        assert_fib_route(2000)

        self.cli_delete(['interfaces', 'ethernet', interface, 'vif', vlan])
        self.cli_delete(['vrf', 'name', test_vrf])
        self.cli_delete(['vrf', 'name', mgmt_vrf])
        self.cli_commit()

    def test_25_vpp_promisc_vlan(self):
        # T9018: promiscuous mode must be enabled automatically when VLANs
        # are configured on a VPP interface and disabled when removed.
        vlan = '100'
        address = '192.168.10.1/24'

        self.cli_commit()

        # Verify promisc is off initially
        _, out = rc_cmd(f'sudo vppctl show hardware-interfaces {interface}')
        self.assertNotRegex(out, r'flags:.*\bpromisc\b')

        # Add VLAN sub-interface
        self.cli_set(
            ['interfaces', 'ethernet', interface, 'vif', vlan, 'address', address]
        )
        self.cli_commit()

        # Verify promisc is enabled
        _, out = rc_cmd(f'sudo vppctl show hardware-interfaces {interface}')
        self.assertRegex(out, r'flags:.*\bpromisc\b')

        # Remove VLAN sub-interface
        self.cli_delete(['interfaces', 'ethernet', interface, 'vif'])
        self.cli_commit()

        # Verify promisc is disabled
        _, out = rc_cmd(f'sudo vppctl show hardware-interfaces {interface}')
        self.assertNotRegex(out, r'flags:.*\bpromisc\b')

    def test_26_vpp_no_multi_seg(self):
        # 'no-multi-seg' is auto-computed (T9146): enabled while the largest
        # VPP-interface MTU fits the buffer data-size, dropped otherwise (VPP
        # falls back to multi-seg so Jumbo frames still work)
        # MTUs stay at or below 1500 so they fit any NIC limit (CI NICs are
        # capped at 1500); the buffer data-size is reduced instead
        mtu = '1400'
        data_size = '1500'

        self.cli_commit()

        # Check no-multi-seg option
        # Default 1500 MTU fits the default 2048 buffer -> enabled
        config = read_file(VPP_CONF)
        self.assertIn('no-multi-seg', config)

        # Reducing the buffer below the default MTU frame drops it
        self.cli_set(
            base_path
            + ['settings', 'resource-allocation', 'buffers', 'data-size', data_size]
        )
        self.cli_commit()

        config = read_file(VPP_CONF)
        self.assertNotIn('no-multi-seg', config)

        # Lowering the MTU so the frame fits the buffer brings it back; the
        # interface change triggers a VPP reconfigure on its own
        self.cli_set(['interfaces', 'ethernet', interface, 'mtu', mtu])
        self.cli_commit()

        config = read_file(VPP_CONF)
        self.assertIn('no-multi-seg', config)

        # Cleanup
        self.cli_delete(['interfaces', 'ethernet', interface, 'mtu'])

    def test_27_vpp_ipsec_incompatible_algorithms(self):
        # T9303: VPP IPsec acceleration must reject unsupported IKE/ESP
        # algorithms, as the crypto plugin for VPP does not support every
        # algorithm strongSwan offers. This lives here and not in
        # test_vpn_ipsec.py as the validation requires VPP to be enabled.
        ipsec_path = ['vpn', 'ipsec']
        peer = 'main-branch'
        peer_path = ipsec_path + ['site-to-site', 'peer', peer]
        ike_group = 'MyIKEGroup'
        esp_group = 'MyESPGroup'
        local_address = '192.0.2.10'
        peer_ip = '203.0.113.45'
        secret = 'MYSECRETKEY'

        self.cli_set(base_path + ['settings', 'ipsec-acceleration'])

        self.cli_set(ipsec_path + ['ike-group', ike_group, 'key-exchange', 'ikev2'])
        self.cli_set(ipsec_path + ['ike-group', ike_group, 'proposal', '1', 'encryption', 'aes256'])
        self.cli_set(ipsec_path + ['esp-group', esp_group, 'proposal', '1', 'encryption', '3des'])

        self.cli_set(ipsec_path + ['authentication', 'psk', peer, 'id', local_address])
        self.cli_set(ipsec_path + ['authentication', 'psk', peer, 'id', peer_ip])
        self.cli_set(ipsec_path + ['authentication', 'psk', peer, 'secret', secret])

        self.cli_set(peer_path + ['authentication', 'mode', 'pre-shared-secret'])
        self.cli_set(peer_path + ['ike-group', ike_group])
        self.cli_set(peer_path + ['default-esp-group', esp_group])
        self.cli_set(peer_path + ['local-address', local_address])
        self.cli_set(peer_path + ['remote-address', peer_ip])
        self.cli_set(peer_path + ['tunnel', '1', 'local', 'prefix', '172.16.10.0/24'])
        self.cli_set(peer_path + ['tunnel', '1', 'remote', 'prefix', '172.17.10.0/24'])

        # 3des is not supported for ESP when VPP is used
        err_msg = wrapped_error_regex(
            f'Encryption algorithm 3des cannot be used for ESP proposal 1 '
            f'on tunnel 1 for site-to-site peer {peer} with VPP'
        )
        with self.assertRaisesRegex(ConfigSessionError, err_msg):
            self.cli_commit()

        self.cli_set(ipsec_path + ['esp-group', esp_group, 'proposal', '1', 'encryption', 'aes256'])

        # serpent128 is not supported for IKE when VPP is used
        self.cli_set(ipsec_path + ['ike-group', ike_group, 'proposal', '1', 'encryption', 'serpent128'])
        err_msg = wrapped_error_regex(
            f'Encryption algorithm serpent128 cannot be used for IKE proposal 1 '
            f'for site-to-site peer {peer} with VPP'
        )
        with self.assertRaisesRegex(ConfigSessionError, err_msg):
            self.cli_commit()

        # supported algorithms on both IKE and ESP commit just fine
        self.cli_set(ipsec_path + ['ike-group', ike_group, 'proposal', '1', 'encryption', 'aes256'])
        self.cli_commit()

        # cleanup - the IPsec configuration is not covered by tearDown()
        self.cli_delete(ipsec_path)
        self.cli_commit()

    def test_28_vpp_netlink_rmem_max(self):
        rmem_max_path = ['system', 'sysctl', 'parameter', 'net.core.rmem_max']
        required = default_resource_map['netlink_rx_buffer_size']

        self.cli_commit()
        self.assertGreaterEqual(int(sysctl_read(['net', 'core', 'rmem_max'])), required)

        default = sysctl_read_default(['net', 'core', 'rmem_max'])
        self.assertIsNotNone(default)

        try:
            # a lower value from system sysctl must not cap VPP's netlink buffer
            self.cli_set(rmem_max_path + ['value', '4194304'])
            self.cli_commit()
            self.assertGreaterEqual(
                int(sysctl_read(['net', 'core', 'rmem_max'])), required
            )

            # removing VPP restores the value from system sysctl
            self.cli_delete(base_path)
            self.cli_commit()
            self.assertEqual(sysctl_read(['net', 'core', 'rmem_max']), '4194304')

            # without system sysctl, removing VPP restores the VyOS default
            self.cli_delete(rmem_max_path)
            self.cli_set(base_path + ['settings', 'interface', interface])
            self.cli_set(base_path + ['settings', 'poll-sleep-usec', '10'])
            self.cli_commit()
            self.assertGreaterEqual(
                int(sysctl_read(['net', 'core', 'rmem_max'])), required
            )
            self.cli_delete(base_path)
            self.cli_commit()
            self.assertEqual(sysctl_read(['net', 'core', 'rmem_max']), default)
        finally:
            # tearDown() expects VPP running
            self.cli_delete(rmem_max_path)
            self.cli_set(base_path + ['settings', 'interface', interface])
            self.cli_set(base_path + ['settings', 'poll-sleep-usec', '10'])
            self.cli_commit()

    def test_29_1_vpp_exporter_default_groups(self):
        self.cli_set(prometheus_base_path + ['vpp-exporter'])
        self.cli_commit()

        file_content = read_file(vpp_exporter_service_file)
        self.assertIn('port 9482', file_content)
        self.assertIn('socket-name /run/vpp/stats.sock', file_content)
        self.assertIn('^/interfaces', file_content)
        self.assertIn('^/err', file_content)
        self.assertIn('^/buffer-pools', file_content)
        for pattern in vpp_system_stat_patterns:
            self.assertIn(pattern, file_content)
        self.assertIn('^/workers', file_content)
        self.assertIn('^/mem', file_content)
        self.assertNotIn('^/nodes', file_content)
        for pattern in vpp_nat44_stat_patterns:
            self.assertNotIn(pattern, file_content)
        for pattern in vpp_acl_stat_patterns:
            self.assertNotIn(pattern, file_content)
        self.assertIn('PartOf=vpp.service', file_content)
        self.assertIn('BindsTo=vpp.service', file_content)
        self.assertIn('WantedBy=vpp.service', file_content)
        self.assertTrue(os.path.islink(vpp_exporter_enable_link))
        self.assertTrue(process_named_running(VPP_EXPORTER_PROCESS_NAME))

        self.cli_delete(prometheus_base_path + ['vpp-exporter'])
        self.cli_commit()

        self.assertFalse(process_named_running(VPP_EXPORTER_PROCESS_NAME))
        self.assertFalse(os.path.exists(vpp_exporter_service_file))
        self.assertFalse(os.path.lexists(vpp_exporter_enable_link))

    def test_29_2_vpp_exporter_selected_groups(self):
        exporter_path = prometheus_base_path + ['vpp-exporter']
        self.cli_set(resource_path + ['memory', 'stats', 'per-node-counters'])
        self.cli_set(exporter_path)
        self.cli_set(exporter_path + ['stat-group', 'interfaces'])
        self.cli_set(exporter_path + ['stat-group', 'buffer-pools'])
        self.cli_set(exporter_path + ['stat-group', 'system'])
        self.cli_set(exporter_path + ['stat-group', 'nodes'])
        self.cli_set(exporter_path + ['stat-group', 'memory'])
        self.cli_set(exporter_path + ['stat-group', 'nat44'])
        self.cli_set(exporter_path + ['stat-group', 'acl'])
        self.cli_commit()

        file_content = read_file(vpp_exporter_service_file)
        self.assertIn('^/interfaces', file_content)
        self.assertIn('^/buffer-pools', file_content)
        for pattern in vpp_system_stat_patterns:
            self.assertIn(pattern, file_content)
        self.assertIn('^/nodes', file_content)
        self.assertIn('^/mem', file_content)
        for pattern in vpp_nat44_stat_patterns:
            self.assertIn(pattern, file_content)
        for pattern in vpp_acl_stat_patterns:
            self.assertIn(pattern, file_content)
        self.assertNotIn('^/err', file_content)
        self.assertTrue(process_named_running(VPP_EXPORTER_PROCESS_NAME))

        deadline = time.monotonic() + 15
        rc = 1
        output = ''
        while time.monotonic() < deadline:
            rc, output = rc_cmd(
                'curl --silent --show-error --fail --connect-timeout 1 --max-time 2 '
                'http://127.0.0.1:9482/metrics'
            )
            if (
                rc == 0
                and 'nodes_calls{' in output
                and 'sys_num_worker_threads' in output
            ):
                break
            time.sleep(0.5)

        self.assertEqual(rc, 0)
        self.assertIn('nodes_calls{', output)
        self.assertIn('sys_num_worker_threads', output)

    def test_29_3_vpp_exporter_vrf(self):
        self.cli_set(['vrf', 'name', vpp_exporter_vrf, 'table', '1001'])
        self.cli_set(prometheus_base_path + ['vpp-exporter', 'vrf', vpp_exporter_vrf])
        self.cli_commit()

        file_content = read_file(vpp_exporter_service_file)
        self.assertIn(
            f'ExecStart=ip vrf exec {vpp_exporter_vrf} '
            '/usr/bin/vpp_prometheus_export',
            file_content,
        )
        self.assertTrue(process_named_running(VPP_EXPORTER_PROCESS_NAME))

        self.cli_delete(prometheus_base_path + ['vpp-exporter'])
        self.cli_commit()
        self.cli_delete(['vrf', 'name', vpp_exporter_vrf])
        self.cli_commit()

    def test_29_4_vpp_exporter_requires_vpp(self):
        self.cli_set(prometheus_base_path + ['vpp-exporter'])
        self.cli_commit()

        self.cli_delete(base_path)
        self.cli_delete(interfaces_path)
        with self.assertRaisesRegex(
            ConfigSessionError,
            wrapped_error_regex(
                'VPP cannot be removed while the VPP Prometheus exporter is configured.'
            ),
        ):
            self.cli_commit()

    def test_29_5_vpp_exporter_node_counter_warnings(self):
        exporter_path = prometheus_base_path + ['vpp-exporter']
        self.cli_set(exporter_path)
        self.cli_set(exporter_path + ['stat-group', 'nodes'])

        output = self.cli_commit().strip()
        warning = 'WARNING: VPP node metrics requested but per-node-counters setting is not enabled.'
        self.assertRegex(output, wrapped_error_regex(warning))

        per_node_counters_path = resource_path + [
            'memory',
            'stats',
            'per-node-counters',
        ]
        self.cli_set(per_node_counters_path)
        output = self.cli_commit().strip()
        self.assertNotRegex(output, wrapped_error_regex(warning))

        self.cli_delete(per_node_counters_path)
        output = self.cli_commit().strip()
        self.assertRegex(output, wrapped_error_regex(warning))

    def test_29_6_vpp_exporter_removal_preserves_node_counters(self):
        per_node_counters_path = resource_path + [
            'memory',
            'stats',
            'per-node-counters',
        ]
        self.cli_set(per_node_counters_path)
        self.cli_set(prometheus_base_path + ['vpp-exporter'])
        self.cli_commit()

        self.cli_delete(prometheus_base_path + ['vpp-exporter'])
        self.cli_commit()

        config = get_vpp_config()
        self.assertEqual(config['statseg']['per-node-counters'], 'on')
        self.assertFalse(process_named_running(VPP_EXPORTER_PROCESS_NAME))

    def test_29_7_vpp_exporter_rejects_port_conflict_in_new_vrf(self):
        exporter_path = prometheus_base_path + ['vpp-exporter']
        self.cli_set(['vrf', 'name', vpp_exporter_vrf, 'table', '1001'])
        self.cli_set(
            [
                'interfaces',
                'dummy',
                vpp_exporter_test_interface,
                'address',
                f'{vpp_exporter_test_address}/128',
            ]
        )
        self.cli_set(
            [
                'interfaces',
                'dummy',
                vpp_exporter_test_interface,
                'vrf',
                vpp_exporter_vrf,
            ]
        )
        self.cli_commit()

        self.cli_set(exporter_path)
        self.cli_commit()

        with socket.socket(socket.AF_INET6, socket.SOCK_STREAM) as listener:
            listener.setsockopt(
                socket.SOL_SOCKET,
                socket.SO_BINDTODEVICE,
                f'{vpp_exporter_vrf}\0'.encode(),
            )
            listener.bind((vpp_exporter_test_address, 9482))
            listener.listen()

            self.cli_set(exporter_path + ['vrf', vpp_exporter_vrf])
            with self.assertRaisesRegex(
                ConfigSessionError,
                wrapped_error_regex(
                    f'TCP port "9482" in vrf "{vpp_exporter_vrf}" is used by another service!'
                ),
            ):
                self.cli_commit()

            self.assertTrue(process_named_running(VPP_EXPORTER_PROCESS_NAME))
            file_content = read_file(vpp_exporter_service_file)
            self.assertNotIn(f'ip vrf exec {vpp_exporter_vrf}', file_content)

        self.cli_commit()
        file_content = read_file(vpp_exporter_service_file)
        self.assertIn(f'ip vrf exec {vpp_exporter_vrf}', file_content)
        self.assertTrue(process_named_running(VPP_EXPORTER_PROCESS_NAME))

    def test_30_vpp_restart_after_crash(self):
        # The failure handler deletes 'vpp' and adds it back. One case of each
        # kind that takes part in it:
        # - 'interfaces vpp' (a bond), the exporter and PPPoE on a VPP
        #   interface: guarded by the removal checks in vpp.py. VPP loses the
        #   bond in the crash, so the bonding script has to create it again
        # - per-node counters: re-run the Prometheus config as a dependent
        # - IPFIX: a 'vpp' subsection whose cleanup needs the VPP API, which is
        #   gone after the crash
        # - a VLAN, and an ACL on it: the sub-interface has to come back in
        #   VPP, and features bound to it with it
        interface_bond = 'vppbond30'
        bond_address = '192.0.2.30'
        vlan = '200'
        vlan_address = '198.51.100.30'
        acl_name = 'ACL30'
        pppoe_base = ['service', 'pppoe-server']
        pool = 'POOL30'

        # Configure one case of each kind; VPP runs with all of it
        # 'interfaces vpp', the exporter and its per-node counters. A bond
        # without members, so no second NIC is needed; a non-default mode
        # shows its settings come back with it
        self.cli_set(
            interfaces_path
            + ['bonding', interface_bond, 'address', f'{bond_address}/32']
        )
        self.cli_set(
            interfaces_path + ['bonding', interface_bond, 'mode', 'active-backup']
        )
        self.cli_set(prometheus_base_path + ['vpp-exporter'])
        self.cli_set(resource_path + ['memory', 'stats', 'per-node-counters'])

        # PPPoE server on a VPP interface
        self.cli_set(pppoe_base + ['authentication', 'mode', 'noauth'])
        self.cli_set(pppoe_base + ['gateway-address', '10.30.0.1'])
        self.cli_set(pppoe_base + ['client-ip-pool', pool, 'range', '10.30.0.0/24'])
        self.cli_set(pppoe_base + ['default-pool', pool])
        self.cli_set(pppoe_base + ['interface', interface])

        # IPFIX on the VPP interface
        self.cli_set(base_path + ['ipfix', 'interface', interface])
        self.cli_set(
            base_path
            + ['ipfix', 'collector', '127.0.0.2', 'source-address', '127.0.0.1']
        )

        # A VLAN on the VPP interface, with an ACL bound to it
        self.cli_set(
            ['interfaces', 'ethernet', interface, 'vif', vlan, 'address']
            + [f'{vlan_address}/24']
        )
        self.cli_set(
            base_path
            + ['acl', 'ip', 'tag-name', acl_name, 'rule', '10', 'action', 'permit']
        )
        self.cli_set(
            base_path
            + ['acl', 'ip', 'interface', f'{interface}.{vlan}', 'input']
            + ['acl-tag', '10', 'tag-name', acl_name]
        )
        self.cli_commit()

        # Crash VPP: systemd starts vpp-failure-handler, which deletes 'vpp'
        # and adds it back, starting VPP again
        _, old_pid = rc_cmd('systemctl show --property MainPID --value vpp.service')
        # A signal VPP does not exit cleanly on, so systemd starts the
        # OnFailure= handler; 'systemctl stop' would not
        rc, _ = rc_cmd('sudo systemctl kill --signal SIGSEGV vpp.service')
        self.assertEqual(rc, 0)

        # Reported as restarting while the handler runs
        def handler_running():
            _, state = rc_cmd(
                'systemctl show --property ActiveState --value '
                'vpp-failure-handler.service'
            )
            return state == 'activating'

        self.assertTrue(wait_for(handler_running, interval=0.2, timeout=10))
        out = self.op_mode(['show', 'vpp', 'status'])
        # Still running after the command, so it ran during the command too
        if handler_running():
            self.assertIn('Process:       restarting', out)
            self.assertIn('Configuration: restoring', out)

        # Wait up to 2 minutes for the handler. Restored once VPP runs under a
        # new PID and the oneshot handler has finished; MainPID is 0 while VPP
        # is down
        deadline = time.monotonic() + 120
        restored = False
        while time.monotonic() < deadline:
            _, pid = rc_cmd('systemctl show --property MainPID --value vpp.service')
            _, handler = rc_cmd(
                'systemctl show --property ActiveState --value '
                'vpp-failure-handler.service'
            )
            if pid not in ('0', old_pid) and handler == 'inactive':
                restored = True
                break
            time.sleep(1)

        # VPP is back, and the handler succeeded and cleaned up its marker
        self.assertTrue(restored)
        _, result = rc_cmd(
            'systemctl show --property Result --value vpp-failure-handler.service'
        )
        self.assertEqual(result, 'success')
        # A leftover marker would let a later user 'delete vpp' skip its checks
        self.assertFalse(os.path.exists(vpp_failure_handler_marker))

        # Configuration outside the 'vpp' section is back in the dataplane
        _, out = rc_cmd('sudo vppctl show pppoe control-plane binding')
        self.assertRegex(out, rf'{interface}\s+tap4096')
        _, out = rc_cmd('sudo vppctl show bond details')
        self.assertIn('BondEthernet30', out)
        self.assertIn('mode: active-backup', out)
        _, out = rc_cmd('sudo vppctl show interface BondEthernet30')
        self.assertRegex(out, r'BondEthernet30\s+\d+\s+up')
        self.assertEqual(bond_address, get_address(interface_bond))
        # systemd restarts the exporter along with VPP
        self.assertTrue(process_named_running(VPP_EXPORTER_PROCESS_NAME))

        _, out = rc_cmd(f'sudo vppctl show interface {interface}.{vlan}')
        self.assertRegex(out, rf'{interface}\.{vlan}\s+\d+\s+up')
        self.assertEqual(vlan_address, get_address(f'{interface}.{vlan}'))

        # Features in the 'vpp' section are back too
        _, out = rc_cmd('sudo vppctl show flowprobe feature')
        self.assertIn(f'{interface} ip4 rx tx', out)
        _, out = rc_cmd('sudo vppctl show acl-plugin acl')
        self.assertIn(f'tag {{{acl_name}}}', out)
        self.assertIn('applied inbound', out)

        # Fully restored: reported as running and applied, nothing failed
        out = self.op_mode(['show', 'vpp', 'status'])
        self.assertIn('Process:       running', out)
        self.assertIn('Configuration: applied', out)

        # Clean up what tearDown does not remove; the ACL goes too, as it
        # still references the VLAN
        self.cli_delete(pppoe_base)
        self.cli_delete(base_path + ['acl'])
        self.cli_delete(['interfaces', 'ethernet', interface, 'vif'])
        self.cli_commit()

    def test_31_vpp_status_report(self):
        # Each commit checks the state of the interfaces it applies.
        # 'show vpp status' shows what is true now
        show_status = ['show', 'vpp', 'status']
        vif_up = f'{interface}.100'
        vif_down = f'{interface}.200'
        loopback_path = interfaces_path + ['loopback', 'vpplo12']

        self.cli_set(['interfaces', 'ethernet', interface, 'vif', '100'])
        self.cli_set(['interfaces', 'ethernet', interface, 'vif', '200', 'disable'])
        self.cli_set(loopback_path + ['vif', '10'])
        self.cli_commit()

        # No false reports, a disabled vif included. The process and the
        # configuration are reported apart
        out = self.op_mode(show_status)
        self.assertIn('Process:       running', out)
        self.assertIn('Configuration: applied', out)

        # VPP admin state changed by hand: a mismatch
        rc_cmd(f'sudo vppctl set interface state {vif_up} down')
        out = self.op_mode(show_status)
        self.assertIn('Configuration: partially applied', out)
        self.assertRegex(
            out,
            rf'interface\s+{re.escape(vif_up)}\s+VPP admin state differs '
            r'from configuration\s+up\s+down',
        )
        # Fixed by hand: shown as fixed at once
        rc_cmd(f'sudo vppctl set interface state {vif_up} up')
        self.assertIn('Configuration: applied', self.op_mode(show_status))

        # A disabled interface brought up
        rc_cmd(f'sudo vppctl set interface state {vif_down} up')
        out = self.op_mode(show_status)
        self.assertIn('Configuration: partially applied', out)
        self.assertRegex(
            out,
            rf'interface\s+{re.escape(vif_down)}\s+VPP admin state differs '
            r'from configuration\s+down\s+up',
        )
        rc_cmd(f'sudo vppctl set interface state {vif_down} down')

        # Kernel admin state differs. With lcp-sync off, bringing the VPP
        # side up does not bring the kernel side up too
        rc, out = rc_cmd('sudo vppctl lcp lcp-sync off')
        self.assertEqual(rc, 0, out)
        rc, out = rc_cmd(f'sudo ip link set {vif_up} down')
        self.assertEqual(rc, 0, out)

        # linux-nl still brings the VPP side down, a moment later
        def vpp_side_down():
            _, out = rc_cmd(f'sudo vppctl show interface {vif_up}')
            return re.search(rf'^{re.escape(vif_up)}\s+\d+\s+down', out, re.M)

        self.assertTrue(wait_for(vpp_side_down, interval=0.2, timeout=5))
        rc, out = rc_cmd(f'sudo vppctl set interface state {vif_up} up')
        self.assertEqual(rc, 0, out)
        out = self.op_mode(show_status)
        self.assertRegex(
            out,
            rf'interface\s+{re.escape(vif_up)}\s+kernel admin state differs '
            r'from configuration\s+up\s+down',
        )
        rc_cmd(f'sudo ip link set {vif_up} up')
        self.assertIn('Configuration: applied', self.op_mode(show_status))

        rc_cmd('sudo vppctl lcp lcp-sync on')

        # A commit that touches the interface brings the configured state back
        rc_cmd(f'sudo vppctl set interface state {vif_up} down')
        self.cli_set(
            ['interfaces', 'ethernet', interface, 'vif', '100', 'description', 'up']
        )
        self.cli_commit()
        self.assertIn('Configuration: applied', self.op_mode(show_status))

        # A vif on a disabled parent is expected down, not reported
        self.cli_set(loopback_path + ['disable'])
        self.cli_commit()
        self.assertIn('Configuration: applied', self.op_mode(show_status))
        self.cli_delete(loopback_path + ['disable'])
        self.cli_commit()

    def test_32_mpls_interface(self):
        # MPLS is enabled on the VPP interface and on the tap of its LCP pair,
        # labeled packets are dropped otherwise
        mpls_interface_path = ['protocols', 'mpls', 'interface']
        self.cli_set(mpls_interface_path + [interface])
        self.cli_commit()

        out = mpls_enabled_list()
        self.assertEqual(out.count('MPLS enabled'), 2)
        self.assertTrue(mpls_feature_enabled(interface))

        # a restart of VPP drops the state, it has to come back
        self.cli_set(base_path + ['settings', 'poll-sleep-usec', '20'])
        self.cli_commit()
        self.assertEqual(mpls_enabled_list().count('MPLS enabled'), 2)
        self.assertTrue(mpls_feature_enabled(interface))

        self.cli_delete(mpls_interface_path + [interface])
        self.cli_commit()
        self.assertEqual(mpls_enabled_list().count('MPLS enabled'), 0)
        self.assertFalse(mpls_feature_enabled(interface))

    def test_32_1_mpls_other_vpp_interface_is_refused(self):
        # the entry of a VPP interface does not survive a boot, see verify()
        loopback = 'vpplo11'
        self.cli_set(
            interfaces_path + ['loopback', loopback, 'address', '192.0.2.11/32']
        )
        self.cli_commit()
        self.cli_set(['protocols', 'mpls', 'interface', loopback])
        with self.assertRaisesRegex(
            ConfigSessionError, 'not supported on the VPP interface'
        ):
            self.cli_commit()
        self.cli_delete(['protocols', 'mpls'])

    def test_32_2_mpls_nic_vlan_removed_alone(self):
        # a VLAN of a physical VPP interface is deleted alone as well
        vlan = f'{interface}.10'
        vpp_vlan = vpp_iface_name_transform(vlan)
        vlan_path = ['interfaces', 'ethernet', interface, 'vif', '10']
        self.cli_set(vlan_path + ['address', '192.0.2.129/25'])
        self.cli_commit()
        self.cli_set(['protocols', 'mpls', 'interface', vlan])
        self.cli_commit()
        self.assertTrue(mpls_feature_enabled(vpp_vlan))

        self.cli_delete(vlan_path)
        self.cli_delete(['protocols', 'mpls', 'interface', vlan])
        self.cli_commit()

        self.cli_set(vlan_path + ['address', '192.0.2.129/25'])
        self.cli_commit()
        self.cli_set(['protocols', 'mpls', 'interface', vlan])
        self.cli_commit()
        self.assertTrue(mpls_feature_enabled(vpp_vlan))
        self.assertTrue(mpls_feature_enabled(lcp_tap_name(vpp_vlan)))

    def test_32_3_mpls_nic_vlan_recreated_by_update(self):
        # a change of the QoS mapping makes the update delete the VLAN and
        # create it again, MPLS has to be on for the new VLAN
        vlan = f'{interface}.10'
        vpp_vlan = vpp_iface_name_transform(vlan)
        vlan_path = ['interfaces', 'ethernet', interface, 'vif', '10']
        self.cli_set(vlan_path + ['address', '192.0.2.129/25'])
        self.cli_set(vlan_path + ['ingress-qos', '1:1'])
        self.cli_commit()
        self.cli_set(['protocols', 'mpls', 'interface', vlan])
        self.cli_commit()
        self.assertTrue(mpls_feature_enabled(vpp_vlan))

        for qos in ['1:2', '1:3']:
            self.cli_set(vlan_path + ['ingress-qos', qos])
            self.cli_commit()
            self.assertTrue(mpls_feature_enabled(vpp_vlan))
            self.assertTrue(mpls_feature_enabled(lcp_tap_name(vpp_vlan)))

        # a mapping that the kernel lists differently is not a change, the VLAN
        # stays and MPLS stays on ('01' is 1 and '010' is 8, the last pair of a
        # source wins and a pair that maps to 0 is not listed)
        self.cli_set(vlan_path + ['ingress-qos', '01:6 1:7 2:7 3:0 4:010'])
        self.cli_commit()
        self.cli_set(['interfaces', 'ethernet', interface, 'description', 'qos'])
        self.cli_commit()
        self.assertTrue(mpls_feature_enabled(vpp_vlan))

        # the kernel mapping was changed behind the configuration, the update
        # creates the VLAN again and MPLS has to come back
        rc, out = rc_cmd(f'sudo ip link set dev {vlan} type vlan ingress-qos-map 5:5')
        self.assertEqual(rc, 0, out)
        self.cli_set(['interfaces', 'ethernet', interface, 'description', 'drift'])
        self.cli_commit()
        self.assertTrue(mpls_feature_enabled(vpp_vlan))

        # a mapping that is removed or added needs a new VLAN as well
        self.cli_delete(vlan_path + ['ingress-qos'])
        self.cli_commit()
        self.assertTrue(mpls_feature_enabled(vpp_vlan))
        self.cli_set(vlan_path + ['egress-qos', '2:5'])
        self.cli_commit()
        self.assertTrue(mpls_feature_enabled(vpp_vlan))
        self.cli_delete(['interfaces', 'ethernet', interface, 'description'])

    def test_32_3_1_mpls_nic_vif_s_protocol_set(self):
        # the protocol of a vif-s goes from the default to a value, the update
        # deletes the VLAN and creates it again, MPLS has to be on for the new one
        vlan = f'{interface}.10'
        vpp_vlan = vpp_iface_name_transform(vlan)
        vlan_path = ['interfaces', 'ethernet', interface, 'vif-s', '10']
        self.cli_set(vlan_path + ['address', '192.0.2.129/25'])
        self.cli_commit()
        self.cli_set(['protocols', 'mpls', 'interface', vlan])
        self.cli_commit()
        self.assertTrue(mpls_feature_enabled(vpp_vlan))

        self.cli_set(vlan_path + ['protocol', '802.1q'])
        self.cli_commit()
        self.assertTrue(mpls_feature_enabled(vpp_vlan))
        self.assertTrue(mpls_feature_enabled(lcp_tap_name(vpp_vlan)))

    def test_32_4_mpls_vpp_removed(self):
        # the NIC goes back to the kernel, MPLS is set up there again
        self.cli_set(['protocols', 'mpls', 'interface', interface])
        self.cli_commit()
        self.assertTrue(mpls_feature_enabled(interface))

        self.cli_delete(base_path)
        self.cli_delete(interfaces_path)
        self.cli_commit()
        self.assertEqual(sysctl_read(['net', 'mpls', 'conf', interface, 'input']), '1')

        # and into VPP again
        self.cli_set(base_path + ['settings', 'interface', interface])
        self.cli_set(base_path + ['settings', 'poll-sleep-usec', '10'])
        self.cli_commit()
        self.assertTrue(mpls_feature_enabled(interface))

    def test_32_5_mpls_vpp_and_ethernet_in_one_commit(self):
        # the Ethernet script of the NIC runs after VPP in the same commit, MPLS
        # is applied after it rebuilt the VLAN
        vlan = f'{interface}.10'
        vpp_vlan = vpp_iface_name_transform(vlan)
        self.cli_set(
            [
                'interfaces',
                'ethernet',
                interface,
                'vif',
                '10',
                'address',
                '192.0.2.129/25',
            ]
        )
        self.cli_commit()
        self.cli_set(['protocols', 'mpls', 'interface', interface])
        self.cli_set(['protocols', 'mpls', 'interface', vlan])
        self.cli_commit()

        self.cli_set(base_path + ['settings', 'poll-sleep-usec', '20'])
        self.cli_set(['interfaces', 'ethernet', interface, 'description', 'combined'])
        self.cli_commit()
        self.assertTrue(mpls_feature_enabled(interface))
        self.assertTrue(mpls_feature_enabled(vpp_vlan))

        # VPP is removed while the Ethernet script runs in the same commit
        self.cli_delete(base_path)
        self.cli_delete(interfaces_path)
        self.cli_set(['interfaces', 'ethernet', interface, 'description', 'removed'])
        self.cli_commit()
        self.assertEqual(sysctl_read(['net', 'mpls', 'conf', interface, 'input']), '1')
        self.assertEqual(sysctl_read(['net', 'mpls', 'conf', vlan, 'input']), '1')

        # and into VPP again, the teardown expects it to run
        self.cli_delete(['interfaces', 'ethernet', interface, 'description'])
        self.cli_set(base_path + ['settings', 'interface', interface])
        self.cli_set(base_path + ['settings', 'poll-sleep-usec', '10'])
        self.cli_commit()
        self.assertTrue(mpls_feature_enabled(vpp_vlan))

    def test_32_6_mpls_vlan_removed_after_rejected_commit(self):
        # a commit that is rejected must not leave anything behind that makes
        # the next commit fail
        vlan = f'{interface}.10'
        vlan_path = ['interfaces', 'ethernet', interface, 'vif', '10']
        self.cli_set(vlan_path + ['address', '192.0.2.129/25'])
        self.cli_set(['protocols', 'mpls', 'interface', vlan])
        self.cli_commit()

        self.cli_delete(vlan_path)
        with self.assertRaises(ConfigSessionError):
            self.cli_commit()
        self._session.discard()

        self.cli_delete(['protocols', 'mpls', 'interface', vlan])
        self.cli_commit()
        self.cli_delete(vlan_path)
        self.cli_commit()


if __name__ == '__main__':
    unittest.main(verbosity=2, failfast=VyOSUnitTestSHIM.TestCase.debug_on())
