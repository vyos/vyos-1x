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

# These run on images without QAT hardware.

import os
import re
import unittest

from subprocess import run
from subprocess import PIPE

from vyos import qat
from vyos.defaults import directories

op_mode_script = os.path.join(directories['op_mode'], 'show_acceleration.py')


class TestQATKernel(unittest.TestCase):
    def test_proc_crypto_is_parsable(self):
        # Live check of the kernel's /proc/crypto layout
        from vyos.utils.file import read_file

        entries = list(qat._parse_proc_crypto(read_file(qat.PROC_CRYPTO)))
        self.assertTrue(entries)
        for entry in entries:
            self.assertIn('name', entry)
            self.assertIn('driver', entry)


class TestQATOpMode(unittest.TestCase):
    def test_options_use_hyphens(self):
        # The op-mode XML calls this script with hyphenated options
        with open(op_mode_script) as f:
            source = f.read()

        options = re.findall(r'add_argument\(\s*["\'](--[^"\']+)', source)
        self.assertTrue(options)
        for option in options:
            self.assertNotIn('_', option, f'{option} must use hyphens')

    def test_dev_list_option_accepted(self):
        # Completion helper for "show system acceleration qat device <tab>"
        result = run([op_mode_script, '--dev-list'], stdout=PIPE, stderr=PIPE)
        self.assertNotIn(b'unrecognized arguments', result.stderr)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_no_option_prints_help(self):
        result = run([op_mode_script], stdout=PIPE, stderr=PIPE)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b'usage:', result.stdout + result.stderr)

    def test_no_device(self):
        if qat.find_devices():
            self.skipTest('QAT hardware present')
        for option in ['--status', '--hw', '--interrupts']:
            with self.subTest(option=option):
                result = run([op_mode_script, option], stdout=PIPE, stderr=PIPE)
                self.assertEqual(result.returncode, 1)
                self.assertIn(b'No QAT device found', result.stdout)
                self.assertNotIn(b'Traceback', result.stderr)


if __name__ == '__main__':
    unittest.main(verbosity=2)
