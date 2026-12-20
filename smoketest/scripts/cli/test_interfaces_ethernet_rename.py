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

from vyos.utils.network import interface_exists
from vyos.utils.process import rc_cmd

rename = '/usr/libexec/vyos/op_mode/interfaces_rename.py'
resolver = '/usr/libexec/vyos/system/vyos-net-name-resolve.py'
store_file = '/config/interface-mapping.json'
boot_config = '/config/config.boot'
backup = '/tmp/vyos-smoketest-rename-config.boot'
status_file = '/run/vyos-net-name-resolve.json'
link_dir = '/etc/systemd/network'


def read_json(path):
    rc, out = rc_cmd(f'sudo cat {path}')
    if rc != 0:
        raise OSError(f'could not read {path}: {out}')
    return json.loads(out)


class EthernetRenameTest(VyOSUnitTestSHIM.TestCase):
    """T9630: 'rename interfaces ethernet' leaves the running system alone -
    the configuration still uses the old name until the next boot renames it
    too. The reboot itself is covered by vyos-build's interface naming test.
    """

    def setUp(self):
        super().setUp()
        store = read_json(store_file)
        names = store.get('interfaces', {})
        if store.get('pending'):
            self.skipTest('an interface rename is pending already')

        # not eth0, which may well be what the harness reaches us on
        present = sorted((n for n in names
                          if n.startswith('eth') and n[3:].isdigit()
                          and n != 'eth0' and interface_exists(n)),
                         key=lambda n: int(n[3:]))
        if not present:
            self.skipTest('no ethernet interface to rename')
        self.ifname = present[-1]
        self.other = present[-2] if len(present) > 1 else None
        self.keys = names
        self.new = next((f'eth{i}' for i in range(90, 1000)
                         if f'eth{i}' not in names
                         and not interface_exists(f'eth{i}')), None)
        if not self.new:
            self.skipTest('no free ethernet name to rename to')

        # down, so only the rename itself can keep a naming pass off it
        self.base = ['interfaces', 'ethernet', self.ifname]
        self.cli_set(self.base + ['disable'])
        self.cli_commit()
        self.addCleanup(self._enable)

    def _enable(self):
        self.cli_delete(self.base + ['disable'])
        self.cli_commit()

    def assert_link_names_running(self):
        # a port probed again before the reboot keeps its running name - the
        # boot renames it
        link = f'{link_dir}/10-vyos-{self.ifname}.link'
        self.assertTrue(os.path.exists(link))
        with open(link) as f:
            self.assertIn(f'Name={self.ifname}\n', f.read())
        self.assertFalse(os.path.exists(
            f'{link_dir}/10-vyos-{self.new}.link'))

    def _undo(self, old, new):
        # only while it is still pending - once cancelled, renaming again
        # would start a new rename, or swap the names once more
        if read_json(store_file).get('pending', {}).get(new) == old:
            rc_cmd(f'sudo {rename} --interface {old} --new-name {new} --yes')

    def link(self, name):
        try:
            with open(f'{link_dir}/10-vyos-{name}.link') as f:
                return f.read()
        except FileNotFoundError:
            return ''

    def _rename(self, old, new):
        rc, out = rc_cmd(f'sudo {rename} --interface {old} --new-name {new} '
                         '--yes')
        self.assertEqual(rc, 0, out)
        return out

    def _set_arp_ignore(self, ifname, value):
        """A per-interface sysctl parameter, saved - the rename reads the
        saved configuration. The saved configuration is put back after."""
        if not getattr(self, 'saved_config_kept', False):
            rc, out = rc_cmd(f'sudo cp -p {boot_config} {backup}')
            self.assertEqual(rc, 0, out)
            self.addCleanup(rc_cmd, f'sudo mv {backup} {boot_config}')
            self.saved_config_kept = True
        key = f'net.ipv4.conf.{ifname}.arp_ignore'
        path = ['system', 'sysctl', 'parameter', key]
        self.cli_set(path + ['value'], value=str(value))
        self.cli_commit()
        self.addCleanup(self._delete_and_commit, path)
        self.cli_save(boot_config)
        return key

    def _delete_and_commit(self, path):
        self.cli_delete(path)
        self.cli_commit()

    def assert_sysctl(self, ifname, value):
        rc, out = rc_cmd(f'sysctl -n net.ipv4.conf.{ifname}.arp_ignore')
        self.assertEqual((rc, out), (0, str(value)))

    def test_sysctl_parameters_follow(self):
        # a key which names the interface inside it: left behind, the next
        # boot rejects it once the old name is gone
        key = self._set_arp_ignore(self.ifname, 1)
        self.addCleanup(self._undo, self.new, self.ifname)
        out = self._rename(self.ifname, self.new)
        new_key = key.replace(f'.{self.ifname}.', f'.{self.new}.')
        self.assertIn(f'system sysctl parameter {key} -> {new_key}', out)

        # the running system and the saved configuration keep the old name
        # until the boot renames both
        self.assert_sysctl(self.ifname, 1)
        rc, out = rc_cmd(f'sudo grep -c "parameter {key} " {boot_config}')
        self.assertEqual(out, '1')

    def test_sysctl_parameters_swap_with_their_ports(self):
        # left as they are, each port would get the other's setting
        if not self.other:
            self.skipTest('a swap takes two ethernet interfaces')
        a, b = self.other, self.ifname
        key_a = self._set_arp_ignore(a, 1)
        key_b = self._set_arp_ignore(b, 2)
        self.addCleanup(self._undo, b, a)
        out = self._rename(a, b)
        self.assertIn(f'system sysctl parameter {key_a} -> {key_b}', out)
        self.assertIn(f'system sysctl parameter {key_b} -> {key_a}', out)
        self.assert_sysctl(a, 1)
        self.assert_sysctl(b, 2)

    def test_a_hotplug_pass_leaves_a_renamed_port_alone(self):
        self.addCleanup(self._undo, self.new, self.ifname)
        out = self._rename(self.ifname, self.new)
        self.assertIn('on the next boot', out)
        self.assertEqual(read_json(store_file).get('pending'),
                         {self.ifname: self.new})
        self.assert_link_names_running()

        # what udev starts for a card plugged in now
        rc, out = rc_cmd(f'sudo {resolver} --hotplug')
        self.assertEqual(rc, 0, out)
        self.assertTrue(interface_exists(self.ifname),
                        f'{self.ifname} was renamed before the reboot')
        self.assertFalse(interface_exists(self.new))
        self.assertEqual(read_json(status_file).get('rename_refused', {})
                         .get(self.ifname), self.new)
        # ... and the pass did not drop the rename from the map
        self.assertEqual(read_json(store_file).get('pending'),
                         {self.ifname: self.new})
        self.assert_link_names_running()

    def test_renaming_back_cancels(self):
        self.addCleanup(self._undo, self.new, self.ifname)
        self._rename(self.ifname, self.new)
        out = self._rename(self.new, self.ifname)
        self.assertIn('is cancelled', out)
        self.assertNotIn('pending', read_json(store_file))
        self.assert_link_names_running()

    def test_a_swap_keeps_the_running_names_until_the_boot(self):
        if not self.other:
            self.skipTest('a swap takes two ethernet interfaces')
        a, b = self.other, self.ifname
        self.addCleanup(self._undo, b, a)
        out = self._rename(a, b)
        self.assertIn('swap names', out)
        self.assertEqual(read_json(store_file).get('pending'),
                         {a: b, b: a})
        # each file still names its own hardware under its running name
        for name in (a, b):
            with self.subTest(name=name):
                self.assertIn(f'Name={name}\n', self.link(name))
                self.assertIn(f'Property={self.keys[name]}\n',
                              self.link(name))

        # swapping back cancels both halves
        self._rename(b, a)
        self.assertNotIn('pending', read_json(store_file))


if __name__ == '__main__':
    unittest.main(verbosity=2, failfast=VyOSUnitTestSHIM.TestCase.debug_on())
