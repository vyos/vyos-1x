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

from unittest import TestCase

from vyos.ifconfig.interface import vlan_qos_map_args


def listed(*pairs):
    return [{'from': src, 'to': dst} for src, dst in pairs]


class TestVlanQosMapArgs(TestCase):
    def test_unchanged(self):
        self.assertEqual(vlan_qos_map_args({}, {}), [])
        info = {'ingress_qos': listed((0, 1)), 'egress_qos': listed((1, 6))}
        config = {'ingress_qos': '0:1', 'egress_qos': '1:6'}
        self.assertEqual(vlan_qos_map_args(info, config), [])

    def test_listed_differently(self):
        # '01' is 1, '010' is 8, the last pair of a source wins and a pair
        # mapping to 0 is not listed by the kernel
        info = {'ingress_qos': listed((1, 7), (2, 7), (4, 8))}
        config = {'ingress_qos': '01:6 1:7 2:7 3:0 4:010'}
        self.assertEqual(vlan_qos_map_args(info, config), [])

    def test_added(self):
        self.assertEqual(
            vlan_qos_map_args({}, {'ingress_qos': '5:6', 'egress_qos': '2:7'}),
            ['ingress-qos-map', '5:6', 'egress-qos-map', '2:7'],
        )

    def test_removed(self):
        info = {'ingress_qos': listed((0, 1)), 'egress_qos': listed((1, 6), (3, 2))}
        self.assertEqual(
            vlan_qos_map_args(info, {}),
            ['ingress-qos-map', '0:0', 'egress-qos-map', '1:0', '3:0'],
        )

    def test_changed(self):
        # only the direction that differs is touched, a stale source is reset
        info = {'ingress_qos': listed((0, 1)), 'egress_qos': listed((1, 6))}
        config = {'ingress_qos': '0:1', 'egress_qos': '2:7'}
        self.assertEqual(
            vlan_qos_map_args(info, config), ['egress-qos-map', '2:7', '1:0']
        )

    def test_same_source_new_target(self):
        info = {'egress_qos': listed((2, 7))}
        self.assertEqual(
            vlan_qos_map_args(info, {'egress_qos': '2:5'}), ['egress-qos-map', '2:5']
        )

    def test_invalid_is_passed_through(self):
        self.assertEqual(
            vlan_qos_map_args({}, {'ingress_qos': '1: 2:3'}),
            ['ingress-qos-map', '1:', '2:3'],
        )
