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

import json
import os
import unittest

from base_vyostest_shim import VyOSUnitTestSHIM

from vyos.utils.misc import wait_for
from vyos.utils.network import interface_exists
from vyos.utils.process import process_named_running
from vyos.utils.process import rc_cmd
from vyos.vpp.config_resource_checks import capacity

PROCESS_NAME = 'vpp_main'
VPP_CONF = '/run/vpp/vpp.conf'
OP_SCRIPT = '/usr/libexec/vyos/op_mode/vpp.py'

base_path = ['vpp']
interfaces_path = ['interfaces', 'vpp']
interface = 'eth1'


def live_values_ready() -> bool:
    """
    VPP fills the memory and buffer counters of its stats segment on the
    first run of its stats collector, up to 10 seconds after it started
    """
    resources = ('heap', 'statseg', 'buffers')
    usage = capacity.Telemetry.read_usage() or {}
    return all(res in usage and usage[res].used > 0 for res in resources)


class TestVPPResources(VyOSUnitTestSHIM.TestCase):
    @classmethod
    def setUpClass(cls):
        super(TestVPPResources, cls).setUpClass()

        # ensure we can also run this test on a live system - so lets clean
        # out the current configuration :)
        cls.cli_delete(cls, base_path)
        cls.cli_delete(cls, interfaces_path)

    def setUp(self):
        # always forward to base class
        super().setUp()

        if not interface_exists(interface):
            self.skipTest(f'{interface} is not available on this test harness')

        self.cli_set(base_path + ['settings', 'interface', interface])
        self.cli_set(base_path + ['settings', 'poll-sleep-usec', '100'])

    def tearDown(self):
        try:
            # Check for running process
            self.assertTrue(process_named_running(PROCESS_NAME))
        finally:
            # Ensure these cleanup operations always run
            self.cli_delete(base_path)
            self.cli_delete(interfaces_path)
            self.cli_commit()

        self.assertFalse(os.path.exists(VPP_CONF))
        self.assertFalse(process_named_running(PROCESS_NAME))
        # always forward to base class
        super().tearDown()

    def _get_resources_raw(self) -> dict | None:
        rc, out = rc_cmd(f'sudo {OP_SCRIPT} show_status_resources --raw')
        if rc == 0:
            return json.loads(out)
        return None

    def assertStatsCollectorIsReady(self):
        # VPP fills the memory and buffer counters in its stats segment only when its stats
        # collector first runs, up to 10 seconds after start. Until then the main heap,
        # stats segment and buffer pool counters all read 0.
        timeout = 30
        is_ready = wait_for(live_values_ready, interval=1, timeout=timeout)
        self.assertTrue(is_ready, f'VPP stats collector is not ready after {timeout}s')

    def test_status_resources(self):
        # 'show vpp status resources': limits and current use
        show_resources = ['show', 'vpp', 'status', 'resources']

        loopback = interfaces_path + ['loopback', 'vpplo32']
        self.cli_set(loopback + ['address', '192.0.2.32/32'])
        self.cli_commit()
        self.assertStatsCollectorIsReady()

        # Formatted output: defaults from the XML definition, every resource,
        # the loopback among the consumers, and live data from the running VPP
        out = self.op_mode(show_resources)
        texts = (
            'Resource checks: enabled (warning at 80%, error at 95%)',
            'Main heap',
            'Stats segment',
            'Packet buffers',
            'Kernel memory for linux-cp taps',
            '1 VPP loopback interfaces',
        )
        for text in texts:
            self.assertIn(text, out)
        self.assertNotIn('No live values from VPP yet', out)

        # Raw output
        data = self._get_resources_raw()
        self.assertIsNotNone(data)

        expected_threshold = {'warning': 80, 'error': 95, 'checks': 'enabled'}
        self.assertEqual(data['thresholds'], expected_threshold)

        self.assertTrue(data['live_data'])
        resources = {entry['resource']: entry for entry in data['resources']}
        self.assertEqual(set(resources), {'heap', 'statseg', 'buffers', 'kernel'})

        for name in ('heap', 'statseg', 'buffers'):
            with self.subTest(resource=name):
                self.assertGreater(resources[name]['used_live'], 0)
                self.assertGreater(
                    resources[name]['limit'], resources[name]['used_live']
                )

        # Changed thresholds are shown
        resource_checks_path = base_path + ['settings', 'resource-check']
        self.cli_set(resource_checks_path + ['threshold', 'warning', '75'])
        self.cli_set(resource_checks_path + ['threshold', 'error', '85'])
        self.cli_set(resource_checks_path + ['disable'])
        self.cli_commit()

        out = self.op_mode(show_resources)
        self.assertIn('Resource checks: disabled (warning at 75%, error at 85%)', out)

    def test_many_interfaces_one_commit(self):
        # One commit is checked once, as a whole: interfaces created earlier
        # in the commit must not be counted again by the checks of later
        # ones. 40 loopbacks need about 10240 buffers more and fit; checking
        # each one against live use plus the whole commit refuses part way.
        count = 40

        # VPP running with live counters, so the checks use live values
        self.cli_commit()
        self.assertStatsCollectorIsReady()

        for i in range(count):
            loopback_path = interfaces_path + ['loopback', f'vpplo{i}']
            self.cli_set(loopback_path + ['address', f'192.0.2.{i + 1}/32'])
        self.cli_commit()

        rc, out = rc_cmd('sudo vppctl show interface')
        self.assertEqual(rc, 0, out)
        for i in range(count):
            interface = f'loop{i}'
            self.assertIn(interface, out)


if __name__ == '__main__':
    unittest.main(verbosity=2, failfast=VyOSUnitTestSHIM.TestCase.debug_on())
