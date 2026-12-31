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

import os
import unittest

from filecmp import cmp

from vyos.system import disk
from vyos.system import efi
from vyos.system.image import is_live_boot
from vyos.utils.boot import is_uefi_system
from vyos.utils.process import cmdl


class TestEfiBootloader(unittest.TestCase):
    def setUp(self):
        if not efi.is_supported_arch():
            self.skipTest('signed shim is only handled on x86_64')
        if is_live_boot():
            self.skipTest('not an installed system')
        if not is_uefi_system():
            self.skipTest('ESPs are only mounted on UEFI boots')
        if not disk.find_esp():
            self.skipTest('no EFI system partition')
        # mounted read-only during boot on UEFI systems
        self.esp_mounts = disk.find_esp_mounts()
        self.assertEqual(len(self.esp_mounts), len(disk.find_esp()))

    def test_signed_binaries_in_image(self):
        self.assertEqual(efi.missing_signed_binaries(), [])

    def test_esp_matches_running_image(self):
        # The harness installs the image under test, so the ESP must carry
        # exactly the shim and GRUB shipped with it.
        for esp, mountpoint in self.esp_mounts:
            for dst, src in efi.ESP_FILES:
                with self.subTest(esp=esp, file=dst):
                    self.assertTrue(cmp(src, f'{mountpoint}/{dst}', shallow=False))
            # fallback without a boot entry, MOK manager for key enrolment
            for dst, src in efi.ESP_HELPERS:
                if os.path.isfile(src):
                    with self.subTest(esp=esp, file=dst):
                        self.assertTrue(os.path.isfile(f'{mountpoint}/{dst}'))
            # without it the signed GRUB stops at its prompt
            with self.subTest(esp=esp, file=efi.ESP_GRUB_CFG):
                self.assertTrue(os.path.isfile(f'{mountpoint}/{efi.ESP_GRUB_CFG}'))
            # otherwise the signed GRUB loads an attached install medium
            with self.subTest(esp=esp, file=efi.ESP_GRUB_CFG_DEBIAN):
                self.assertTrue(cmp(f'{mountpoint}/{efi.ESP_GRUB_CFG}',
                                    f'{mountpoint}/{efi.ESP_GRUB_CFG_DEBIAN}',
                                    shallow=False))

    def test_boot_entry_starts_shim(self):
        # firmware refuses the Debian signed GRUB with Secure Boot enabled
        entries = [line for line in cmdl(['efibootmgr', '--verbose'], sudo=True).splitlines()
                   if f' {efi.BOOTLOADER_ID}\t' in line or f' {efi.BOOTLOADER_ID} ' in line]
        self.assertTrue(entries, 'no VyOS boot entry')
        for entry in entries:
            self.assertIn('shimx64.efi', entry.lower())


if __name__ == '__main__':
    unittest.main(verbosity=2)
