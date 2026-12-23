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

import struct
import unittest

from pathlib import Path
from shutil import rmtree
from tempfile import TemporaryDirectory
from unittest.mock import patch

from vyos.system import efi

SBAT_HDR = 'sbat,1,SBAT Version,sbat,1,https://github.com/rhboot/shim/blob/main/SBAT.md\n'


def shim_sbat(gen: int, vendor: str, version: str) -> str:
    return (SBAT_HDR + f'shim,{gen},UEFI shim,shim,1,https://github.com/rhboot/shim\n'
            f'shim.{vendor},1,{vendor},shim,{version},https://example.org\n')


def grub_sbat(gen: int, version: str) -> str:
    return (SBAT_HDR + f'grub,{gen},Free Software Foundation,grub,2.06,https://www.gnu.org/software/grub/\n'
            f'grub.debian,{gen},Debian,grub2,{version},https://tracker.debian.org/pkg/grub2\n')


def make_pe(sbat: str | None, text: bytes = b'code') -> bytes:
    """Minimal PE image: a .text section and an optional .sbat section"""
    sections = [(b'.text', text)]
    if sbat is not None:
        sections.append((b'.sbat', sbat.encode() + b'\0'))

    pe = 0x40
    dos = bytearray(pe)
    struct.pack_into('<I', dos, 0x3c, pe)
    coff = b'PE\0\0' + struct.pack('<HHIIIHH', 0x8664, len(sections), 0, 0, 0, 0, 0)

    data_off = pe + 24 + 40 * len(sections)
    table, body = b'', b''
    for name, content in sections:
        table += struct.pack('<8sIIIIIIHHI', name, len(content), 0x1000,
                             len(content), data_off + len(body), 0, 0, 0, 0, 0)
        body += content
    return bytes(dos) + coff + table + body


class TestSbat(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def write(self, name: str, data: bytes) -> str:
        path = Path(self.tmp.name, name)
        path.write_bytes(data)
        return str(path)

    def test_sbat_read(self):
        path = self.write('shim.efi', make_pe(shim_sbat(4, 'vyos', '16.0')))
        self.assertEqual(efi.sbat_read(path),
                         {'shim': (4, '1'), 'shim.vyos': (1, '16.0')})

    def test_sbat_read_without_section(self):
        self.assertIsNone(efi.sbat_read(self.write('a.efi', make_pe(None))))
        self.assertIsNone(efi.sbat_read(self.write('b.efi', b'not a PE file')))
        self.assertIsNone(efi.sbat_read(f'{self.tmp.name}/missing.efi'))

    def test_sbat_read_error_propagates(self):
        # an unreadable installed binary must not pass as "no SBAT"
        with self.assertRaises(OSError):
            efi.sbat_read(self.tmp.name)

    def test_downgrade_by_generation(self):
        old = {'shim': (4, '1'), 'shim.debian': (1, '15.8')}
        self.assertTrue(efi.sbat_is_downgrade(old, {'shim': (3, '1'), 'shim.debian': (1, '15.9')}))
        self.assertFalse(efi.sbat_is_downgrade(old, {'shim': (5, '1'), 'shim.debian': (1, '15.7')}))

    def test_downgrade_by_version_across_vendors(self):
        debian = {'shim': (4, '1'), 'shim.debian': (1, '15.8')}
        vyos = {'shim': (4, '1'), 'shim.vyos': (1, '16.0')}
        self.assertFalse(efi.sbat_is_downgrade(debian, vyos))
        self.assertTrue(efi.sbat_is_downgrade(vyos, debian))
        self.assertFalse(efi.sbat_is_downgrade(vyos, vyos))

    def test_downgrade_without_sbat(self):
        new = {'shim': (4, '1'), 'shim.vyos': (1, '16.0')}
        self.assertFalse(efi.sbat_is_downgrade(None, new))
        self.assertTrue(efi.sbat_is_downgrade(new, None))


class TestUpdateEsp(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.rootfs = f'{tmp.name}/rootfs'
        self.esp = Path(tmp.name, 'esp')
        self.loader = f'EFI/{efi.BOOTLOADER_ID}'

    def image(self, shim: bytes, grub: bytes, helpers: bool = True) -> None:
        files = {efi.SIGNED_SHIM: shim, efi.SIGNED_GRUB: grub}
        if helpers:
            files |= {efi.SIGNED_MM: make_pe(shim_sbat(4, 'debian', '15.8'), b'mm'),
                      efi.SIGNED_FB: make_pe(shim_sbat(4, 'debian', '15.8'), b'fb'),
                      efi.SHIM_CSV: b'csv'}
        for path, data in files.items():
            Path(f'{self.rootfs}{path}').parent.mkdir(parents=True, exist_ok=True)
            Path(f'{self.rootfs}{path}').write_bytes(data)

    def esp_install(self, shim: bytes, grub: bytes) -> None:
        for name, data in {f'{self.loader}/shimx64.efi': shim,
                           f'{self.loader}/grubx64.efi': grub,
                           'EFI/BOOT/BOOTX64.EFI': shim,
                           'EFI/BOOT/grubx64.efi': grub,
                           'EFI/BOOT/fbx64.efi': b'old fb'}.items():
            (self.esp / name).parent.mkdir(parents=True, exist_ok=True)
            (self.esp / name).write_bytes(data)

    def test_no_loader(self):
        self.esp.mkdir()
        self.image(make_pe(shim_sbat(4, 'vyos', '16.0')), make_pe(grub_sbat(5, '2.06-13')))
        self.assertEqual(efi.update_esp(str(self.esp), self.rootfs), efi.EspResult.NO_LOADER)

    def test_fallback_only_is_not_vyos(self):
        foreign = b'foreign boot loader'
        (self.esp / 'EFI/BOOT').mkdir(parents=True)
        (self.esp / 'EFI/BOOT/BOOTX64.EFI').write_bytes(foreign)
        self.image(make_pe(shim_sbat(4, 'vyos', '16.0')), make_pe(grub_sbat(5, '2.06-13')))

        self.assertEqual(efi.update_esp(str(self.esp), self.rootfs), efi.EspResult.NO_LOADER)
        self.assertEqual((self.esp / 'EFI/BOOT/BOOTX64.EFI').read_bytes(), foreign)

    def test_upgrade(self):
        old_shim = make_pe(shim_sbat(4, 'debian', '15.8'))
        new_shim = make_pe(shim_sbat(4, 'vyos', '16.0'))
        new_grub = make_pe(grub_sbat(5, '2.06-13+deb12u2'))
        self.esp_install(old_shim, make_pe(grub_sbat(4, '2.06-13+deb12u1')))
        self.image(new_shim, new_grub)

        self.assertEqual(efi.update_esp(str(self.esp), self.rootfs), efi.EspResult.UPDATED)
        self.assertEqual((self.esp / self.loader / 'shimx64.efi').read_bytes(), new_shim)
        self.assertEqual((self.esp / 'EFI/BOOT/BOOTX64.EFI').read_bytes(), new_shim)
        self.assertEqual((self.esp / self.loader / 'grubx64.efi').read_bytes(), new_grub)
        self.assertEqual((self.esp / 'EFI/BOOT/grubx64.efi').read_bytes(), new_grub)
        # optional files: refreshed when present, never added
        self.assertNotEqual((self.esp / 'EFI/BOOT/fbx64.efi').read_bytes(), b'old fb')
        self.assertFalse((self.esp / 'EFI/BOOT/mmx64.efi').exists())
        self.assertFalse(list(self.esp.rglob('*.new')))

        self.assertEqual(efi.update_esp(str(self.esp), self.rootfs), efi.EspResult.CURRENT)

    def test_shim_written_last(self):
        self.esp_install(make_pe(shim_sbat(4, 'debian', '15.8')),
                         make_pe(grub_sbat(4, '2.06-13+deb12u1')))
        self.image(make_pe(shim_sbat(4, 'vyos', '16.0')), make_pe(grub_sbat(5, '2.06-13+deb12u2')))

        written = []
        with patch.object(efi, '_install_file', side_effect=lambda src, dst: written.append(dst.name)):
            efi.update_esp(str(self.esp), self.rootfs)
        self.assertEqual(written[-2:], ['shimx64.efi', 'BOOTX64.EFI'])

    def test_missing_shim_is_installed(self):
        grub = make_pe(grub_sbat(5, '2.06-13+deb12u2'))
        (self.esp / self.loader).mkdir(parents=True)
        (self.esp / self.loader / 'grubx64.efi').write_bytes(grub)
        shim = make_pe(shim_sbat(4, 'vyos', '16.0'))
        self.image(shim, grub, helpers=False)

        self.assertEqual(efi.update_esp(str(self.esp), self.rootfs), efi.EspResult.UPDATED)
        self.assertEqual((self.esp / self.loader / 'shimx64.efi').read_bytes(), shim)
        self.assertFalse((self.esp / 'EFI/BOOT').exists())

    def test_downgrade_refused(self):
        installed_shim = make_pe(shim_sbat(4, 'vyos', '16.0'))
        installed_grub = make_pe(grub_sbat(5, '2.06-13+deb12u2'))
        self.esp_install(installed_shim, installed_grub)
        # newer shim, but older GRUB: the set must stay untouched
        self.image(make_pe(shim_sbat(4, 'vyos', '16.1')), make_pe(grub_sbat(4, '2.06-13+deb12u1')))

        self.assertEqual(efi.update_esp(str(self.esp), self.rootfs),
                         efi.EspResult.NEWER_INSTALLED)
        self.assertEqual((self.esp / self.loader / 'shimx64.efi').read_bytes(), installed_shim)
        self.assertEqual((self.esp / 'EFI/BOOT/grubx64.efi').read_bytes(), installed_grub)



class TestEspMounted(unittest.TestCase):
    """Fallback path: the ESP is not mounted yet"""

    def setUp(self):
        patcher = patch.object(efi, 'disk_partitions', return_value=[])
        patcher.start()
        self.addCleanup(patcher.stop)

    @staticmethod
    def fake_cmdl(fail: str = ''):
        def cmdl(command):
            if command[0] == fail:
                raise OSError(1, f'{fail} failed')
            return ''
        return cmdl

    def test_unmounted_and_removed(self):
        with patch.object(efi, 'cmdl', side_effect=self.fake_cmdl()) as cmdl:
            with efi.esp_mounted('/dev/sda2') as mountpoint:
                self.assertTrue(Path(mountpoint).is_dir())
        cmdl.assert_any_call(['umount', mountpoint])
        self.assertFalse(Path(mountpoint).exists())

    def test_umount_failure_keeps_esp_content(self):
        with patch.object(efi, 'cmdl', side_effect=self.fake_cmdl('umount')):
            with self.assertRaises(OSError):
                with efi.esp_mounted('/dev/sda2') as mountpoint:
                    shim = Path(mountpoint, 'EFI/VyOS/shimx64.efi')
                    shim.parent.mkdir(parents=True)
                    shim.write_bytes(b'shim')
        # still "mounted": nothing below the mountpoint may be deleted
        self.addCleanup(rmtree, mountpoint)
        self.assertEqual(shim.read_bytes(), b'shim')

    def test_mount_failure_removes_directory(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        mountpoint = Path(tmp.name, 'esp')
        mountpoint.mkdir()
        with patch.object(efi, 'mkdtemp', return_value=str(mountpoint)), \
                patch.object(efi, 'cmdl', side_effect=self.fake_cmdl('mount')):
            with self.assertRaises(OSError):
                with efi.esp_mounted('/dev/sda2'):
                    self.fail('must not be entered')
        self.assertFalse(mountpoint.exists())

if __name__ == '__main__':
    unittest.main()
