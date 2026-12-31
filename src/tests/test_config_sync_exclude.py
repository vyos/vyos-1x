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
from unittest import TestCase

from vyos.configtree import ConfigTree
from vyos.configtree import DiffTree
from vyos.configtree import delete_dict_from_masks
from vyos.configtree import delete_tree_from_masks
from vyos.configtree import mask_exclusive
from vyos.configtree import mask_inclusive
from vyos.derivedtree import subtree_from_list_of_partial_paths
from vyos.referencetree import ReferenceTree
from vyos.utils.dict import dict_to_paths

EXCLUDE_LIST = 'data/config-sync-exclude.json'
REFTREE_CACHE = 'data/reftree.cache'

DHCP_SECTION = ['service', 'dhcp-server']
HA_PATH = DHCP_SECTION + ['high-availability']
DOMAIN_PATH = DHCP_SECTION + [
    'shared-network-name',
    'LAN',
    'subnet',
    '192.0.2.0/24',
    'option',
    'domain-name',
]

# Each peer names the other peer in 'high-availability name'.
HIGH_AVAILABILITY = """
    high-availability {{
        ca-certificate {node}-ca
        certificate {node}-cert
        mode {mode}
        name {peer}
        remote {remote}
        source-address {local}
        status {status}
    }}"""

DHCP_SERVER = """
service {{
    dhcp-server {{
        {high_availability}
        shared-network-name LAN {{
            subnet 192.0.2.0/24 {{
                option {{
                    default-router 192.0.2.254
                    domain-name {domain}
                }}
                range 0 {{
                    start 192.0.2.100
                    stop 192.0.2.200
                }}
                subnet-id 1
            }}
        }}
    }}
}}
"""

GW1 = {
    'node': 'gw1',
    'peer': 'dhcp-secondary',
    'local': '192.0.2.1',
    'remote': '192.0.2.2',
    'mode': 'active-active',
    'status': 'primary',
    'domain': 'gw1.vyos.net',
}
GW2 = {
    'node': 'gw2',
    'peer': 'dhcp-primary',
    'local': '192.0.2.2',
    'remote': '192.0.2.1',
    'mode': 'active-passive',
    'status': 'secondary',
    'domain': 'old.vyos.net',
}


def router_config(node, ha=True):
    high_availability = HIGH_AVAILABILITY.format(**node) if ha else ''
    return ConfigTree(DHCP_SERVER.format(high_availability=high_availability, **node))


class TestConfigSyncExclude(TestCase):
    @classmethod
    def setUpClass(cls):
        cls.reftree = ReferenceTree(cache_file=REFTREE_CACHE)
        with open(EXCLUDE_LIST, encoding='utf-8') as f:
            cls.exclude_list = json.load(f)

    def _mask_exclusive(self, ctree: ConfigTree) -> ConfigTree:
        return subtree_from_list_of_partial_paths(
            ctree, self.exclude_list, reference_tree=self.reftree
        )

    def test_exclude_list_valid(self):
        mask_ex = self._mask_exclusive(router_config(GW1))

        self.assertTrue(mask_ex.exists(HA_PATH))
        self.assertFalse(mask_ex.exists(DHCP_SECTION + ['shared-network-name']))

        mask_no_ha = self._mask_exclusive(router_config(GW1, ha=False))
        self.assertFalse(mask_no_ha.exists(DHCP_SECTION))

    def test_primary_excludes_high_availability(self):
        mask_in = ConfigTree('')
        mask_in.set(DHCP_SECTION)

        for primary_ha in [True, False]:
            primary = router_config(GW1, ha=primary_ha)
            sent = mask_exclusive(
                mask_inclusive(primary, mask_in), self._mask_exclusive(primary)
            )

            self.assertFalse(sent.exists(HA_PATH))
            self.assertEqual(sent.return_value(DOMAIN_PATH), GW1['domain'])

    def test_secondary_preserves_high_availability_in_load_mode(self):
        secondary = router_config(GW2)
        mask_ex = self._mask_exclusive(secondary)

        mask_in = ConfigTree('')
        mask_in.set(DHCP_SECTION)

        delete_tree = delete_tree_from_masks(secondary, mask_in, mask_ex)
        delete_dict = delete_dict_from_masks(secondary, mask_in, mask_ex)

        self.assertTrue(delete_tree.exists(DHCP_SECTION + ['shared-network-name']))
        self.assertFalse(delete_tree.exists(HA_PATH))
        self.assertTrue(delete_dict)

        # Neither high-availability nor any ancestor node may be deleted.
        for path in dict_to_paths(delete_dict):
            self.assertTrue(path)
            self.assertNotEqual(path[: len(HA_PATH)], HA_PATH)
            self.assertNotEqual(HA_PATH[: len(path)], path)

    def test_diff_ignores_high_availability(self):
        primary = router_config(GW1)
        masked_primary = mask_exclusive(primary, self._mask_exclusive(primary))

        for secondary_ha in [True, False]:
            secondary = router_config(GW2, ha=secondary_ha)
            masked_secondary = mask_exclusive(
                secondary, self._mask_exclusive(secondary)
            )
            diff = DiffTree(masked_secondary, masked_primary)

            self.assertFalse(diff.add.exists(HA_PATH))
            self.assertFalse(diff.sub.exists(HA_PATH))
            self.assertFalse(diff.delete.exists(HA_PATH))
            self.assertEqual(diff.add.return_value(DOMAIN_PATH), GW1['domain'])
            self.assertEqual(diff.sub.return_value(DOMAIN_PATH), GW2['domain'])


if __name__ == '__main__':
    unittest.main()
