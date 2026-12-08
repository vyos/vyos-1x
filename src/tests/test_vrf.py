# Copyright (C) VyOS Inc.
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

from pathlib import Path
from unittest import TestCase

from helper import prepare_module
from vyos.utils.dict import dict_set_nested

vrf = prepare_module(Path(__file__).resolve().parents[1] / 'conf_mode' / 'vrf.py',
                     'vyos_conf_mode_vrf')


class TestFindVrfReferences(TestCase):
    def test_no_config(self):
        self.assertEqual(vrf.find_vrf_references({}, 'red'), [])

    def test_unrelated_value(self):
        config = {'service': {'ntp': {'vrf': 'blue'}}}
        self.assertEqual(vrf.find_vrf_references(config, 'red'), [])

    def test_single_value_leaf(self):
        config = {'interfaces': {'ethernet': {'eth0': {'vrf': 'red'}}}}
        self.assertEqual(vrf.find_vrf_references(config, 'red'),
                         [['interfaces', 'ethernet', 'eth0', 'vrf']])

    def test_multi_value_leaf(self):
        config = {'service': {'ssh': {'vrf': ['default', 'red']},
                              'ntp': {'vrf': 'blue'}}}
        self.assertEqual(vrf.find_vrf_references(config, 'red'),
                         [['service', 'ssh', 'vrf']])

    def test_sub_interface_member(self):
        # a vlan can sit in a different VRF than its parent interface
        config = {'interfaces': {'ethernet': {
            'eth0': {'vrf': 'blue', 'vif': {'100': {'vrf': 'red'}}}}}}
        self.assertEqual(vrf.find_vrf_references(config, 'red'),
                         [['interfaces', 'ethernet', 'eth0', 'vif', '100', 'vrf']])

    def test_route_leak_into_the_vrf(self):
        config = {'protocols': {'static': {'route': {'10.0.0.0/8': {
            'next-hop': {'192.0.2.1': {'vrf': 'red'}}}}}}}
        self.assertEqual(vrf.find_vrf_references(config, 'red'),
                         [['protocols', 'static', 'route', '10.0.0.0/8',
                           'next-hop', '192.0.2.1', 'vrf']])

    def test_reference_from_another_vrf(self):
        config = {'vrf': {'name': {'blue': {'protocols': {'static': {'route': {
            '0.0.0.0/0': {'interface': {'eth0': {'vrf': 'red'}}}}}}}}}}
        self.assertEqual(vrf.find_vrf_references(config, 'red'),
                         [['vrf', 'name', 'blue', 'protocols', 'static', 'route',
                           '0.0.0.0/0', 'interface', 'eth0', 'vrf']])

    def test_route_map_source_vrf(self):
        config = {'policy': {'route-map': {'filter': {'rule': {'10': {
            'match': {'source-vrf': 'red'}}}}}}}
        self.assertEqual(vrf.find_vrf_references(config, 'red'),
                         [['policy', 'route-map', 'filter', 'rule', '10',
                           'match', 'source-vrf']])

    def test_vrf_matched_as_an_interface_name(self):
        paths = [
            'firewall.ipv4.name.filter.rule.10.inbound-interface.name',
            'firewall.ipv4.name.filter.rule.10.outbound-interface.name',
            'nat.destination.rule.10.inbound-interface.name',
            'nat.source.rule.10.outbound-interface.name',
            'nat66.destination.rule.10.inbound-interface.name',
            'nat66.source.rule.10.outbound-interface.name',
        ]
        config = {}
        for path in paths:
            dict_set_nested(path, 'red', config)
        self.assertEqual(vrf.find_vrf_references(config, 'red'),
                         [path.split('.') for path in paths])

    def test_unrelated_firewall_values(self):
        config = {}
        dict_set_nested('firewall.zone.test.default-firewall.name', 'red',
                        config)
        rule = 'firewall.ipv4.name.filter.rule.10'
        dict_set_nested(f'{rule}.inbound-interface.group', 'red', config)
        dict_set_nested(f'{rule}.outbound-interface.name', 'red*', config)
        self.assertEqual(vrf.find_vrf_references(config, 'red'), [])

    def test_container_node_is_not_a_reference(self):
        # "route-map vrf" is a node holding import/export route-maps, its name
        # must not be mistaken for a VRF even when the child value matches
        config = {'protocols': {'bgp': {'address-family': {'ipv4-unicast': {
            'route-map': {'vrf': {'import': 'red'}}}}}}}
        self.assertEqual(vrf.find_vrf_references(config, 'red'), [])

    def test_definition_is_not_a_reference(self):
        config = {'vrf': {'name': {'red': {'table': '100'}}}}
        self.assertEqual(vrf.find_vrf_references(config, 'red'), [])

    def test_valueless_leaf_is_not_a_reference(self):
        config = {'service': {'config-sync': {'section': {'vrf': {}}}}}
        self.assertEqual(vrf.find_vrf_references(config, 'red'), [])

    def test_paths_are_sorted(self):
        config = {'system': {'syslog': {'remote': {'192.0.2.1': {'vrf': 'red'}}}},
                  'interfaces': {'dummy': {'dum0': {'vrf': 'red'}}},
                  'policy': {'route': {'smoke': {'rule': {'10': {
                      'set': {'vrf': 'red'}}}}}}}
        self.assertEqual(vrf.find_vrf_references(config, 'red'), [
            ['interfaces', 'dummy', 'dum0', 'vrf'],
            ['policy', 'route', 'smoke', 'rule', '10', 'set', 'vrf'],
            ['system', 'syslog', 'remote', '192.0.2.1', 'vrf'],
        ])
