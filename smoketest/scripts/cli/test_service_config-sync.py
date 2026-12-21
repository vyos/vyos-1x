#!/usr/bin/env python3
#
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

import time
import unittest

from base_vyostest_shim import VyOSUnitTestSHIM

HTTPS_PATH = ['service', 'https']
SYNC_PATH = ['service', 'config-sync']
DHCP_PATH = ['service', 'dhcp-server']

ADDRESS = '127.0.0.1'
KEY = 'id_key'


class TestConfigSyncWithHTTPS(VyOSUnitTestSHIM.TestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.cli_delete(cls, HTTPS_PATH)
        cls.cli_delete(cls, SYNC_PATH)
        cls.cli_delete(cls, DHCP_PATH)

    def tearDown(self):
        self.cli_delete(HTTPS_PATH)
        self.cli_delete(SYNC_PATH)

        self.cli_delete(DHCP_PATH)
        self.cli_delete(['interfaces', 'dummy'])
        self.cli_delete(['system', 'time-zone'])

        self.cli_commit()
        super().tearDown()

    def _configure_r1_config_sync(self, sections=None):
        """
        Simulates R1: config-sync client
        """
        if sections is None:
            sections = [['interfaces', 'dummy'], ['system', 'time-zone']]

        self.cli_set(SYNC_PATH + ['mode', 'load'])
        self.cli_set(SYNC_PATH + ['secondary', 'address', ADDRESS])
        self.cli_set(SYNC_PATH + ['secondary', 'key', KEY])
        self.cli_set(SYNC_PATH + ['secondary', 'port', '443'])

        for section in sections:
            self.cli_set(SYNC_PATH + ['section'] + section)

        self.cli_commit()

        # wait to init config-sync service
        time.sleep(1)

    def _configure_r2_https_api(self):
        """
        Simulates R2: HTTPS API endpoint
        """
        self.cli_set(HTTPS_PATH + ['api', 'rest'])
        self.cli_set(HTTPS_PATH + ['api', 'keys', 'id', 'KEY', 'key', KEY])
        self.cli_set(HTTPS_PATH + ['listen-address', '0.0.0.0'])
        self.cli_commit()

    def test_basic(self):
        """
        Validate: basic config-sync configuration (R1 side)
        """

        self._configure_r2_https_api()
        self._configure_r1_config_sync()

        config = self.op_mode(['show', 'configuration', 'commands'])

        self.assertIn("set service config-sync mode 'load'", config)
        self.assertIn(f"set service config-sync secondary address '{ADDRESS}'", config)

    def test_show_diff_candidate_interfaces(self):
        """
        Validate: show configuration secondary sync commands candidate interfaces dummy
        """

        self._configure_r2_https_api()
        self._configure_r1_config_sync()

        # committed config
        self.cli_set(['interfaces', 'dummy', 'dum0', 'address', '192.0.2.1/32'])
        self.cli_commit()

        time.sleep(2)

        # candidate change
        self.cli_set(['interfaces', 'dummy', 'dum0', 'address', '192.0.2.2/32'])

        output = self.op_mode(
            [
                'show',
                'configuration',
                'secondary',
                'sync',
                'commands',
                'candidate',
                'interfaces',
                'dummy',
            ]
        )

        self.assertIsInstance(output, str)
        self.assertIn("set interfaces dummy dum0 address '192.0.2.2/32'", output)

    def test_show_diff_saved_system(self):
        """
        Validate: show configuration secondary sync saved system time-zone
        """

        self._configure_r2_https_api()
        self._configure_r1_config_sync()

        # committed config
        self.cli_set(['system', 'time-zone', 'UTC'])
        self.cli_commit()

        time.sleep(2)

        output = self.op_mode(
            [
                'show',
                'configuration',
                'secondary',
                'sync',
                'saved',
                'system',
                'time-zone',
            ]
        )

        self.assertIsInstance(output, str)
        self.assertIn('[system]\n- time-zone', output)

        output = self.op_mode(['show', 'configuration', 'secondary', 'sync', 'saved'])

        self.assertIsInstance(output, str)
        self.assertIn('[system]\n- time-zone', output)

    def test_show_diff_empty(self):
        """
        No candidate changes -> empty diff
        """

        self._configure_r2_https_api()
        self._configure_r1_config_sync()

        output = self.op_mode(['show', 'configuration', 'secondary', 'sync'])
        self.assertTrue(output.strip() == '' or 'No changes' in output, repr(output))

        output = self.op_mode(
            [
                'show',
                'configuration',
                'secondary',
                'sync',
                'running',
                'interfaces',
                'dummy',
            ]
        )
        self.assertTrue(output.strip() == '' or 'No changes' in output)

    def test_show_diff_dhcp_server_high_availability_excluded(self):
        """
        Validate: service dhcp-server high-availability is excluded from
        config-sync diff, while shared-network changes are reported.
        """
        shared_net = DHCP_PATH + ['shared-network-name', 'SYNC']
        pool = shared_net + ['subnet', '192.0.2.0/24']
        ha_path = DHCP_PATH + ['high-availability']

        self._configure_r2_https_api()

        self.cli_set(['interfaces', 'dummy', 'dum0', 'address', '192.0.2.1/24'])
        self.cli_set(pool + ['subnet-id', '1'])
        self.cli_set(pool + ['option', 'default-router', '192.0.2.1'])
        self.cli_set(pool + ['range', '0', 'start', '192.0.2.100'])
        self.cli_set(pool + ['range', '0', 'stop', '192.0.2.200'])
        # high-availability name is the name of the peer
        self.cli_set(ha_path + ['name', 'dhcp-secondary'])
        self.cli_set(ha_path + ['source-address', '192.0.2.1'])
        self.cli_set(ha_path + ['remote', '192.0.2.2'])
        self.cli_set(ha_path + ['status', 'primary'])
        self.cli_commit()

        self._configure_r1_config_sync(sections=[['service', 'dhcp-server']])

        # candidate changes: one node-local, one to be synchronized
        self.cli_set(ha_path + ['status', 'secondary'])
        self.cli_set(pool + ['option', 'domain-name', 'vyos.net'])

        output = self.op_mode(
            [
                'show',
                'configuration',
                'secondary',
                'sync',
                'commands',
                'candidate',
                'service',
                'dhcp-server',
            ]
        )

        self.assertIn(
            'set service dhcp-server shared-network-name SYNC subnet 192.0.2.0/24 '
            "option domain-name 'vyos.net'",
            output,
        )
        self.assertNotIn('high-availability', output)


if __name__ == '__main__':
    unittest.main(verbosity=5)
