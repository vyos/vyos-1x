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

from collections import namedtuple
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

    def test_no_common_component(self):
        grub = {'grub': (4, '2.06'), 'grub.debian': (4, '2.06-13')}
        shim = {'shim': (4, '1'), 'shim.vyos': (1, '1.0')}
        self.assertFalse(efi.sbat_is_downgrade(grub, shim))

    def test_downgrade_without_sbat(self):
        new = {'shim': (4, '1'), 'shim.vyos': (1, '16.0')}
        self.assertFalse(efi.sbat_is_downgrade(None, new))
        self.assertTrue(efi.sbat_is_downgrade(new, None))


class TestCheckEsp(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.rootfs = f'{tmp.name}/rootfs'
        self.esp = Path(tmp.name, 'esp')
        self.loader = f'EFI/{efi.BOOTLOADER_ID}'
        self.shim = make_pe(shim_sbat(4, 'vyos', '16.0'), b'shim')
        self.grub = make_pe(grub_sbat(5, '2.06-13+deb12u2'), b'grub')
        for path, data in {efi.SIGNED_SHIM: self.shim, efi.SIGNED_GRUB: self.grub}.items():
            Path(f'{self.rootfs}{path}').parent.mkdir(parents=True, exist_ok=True)
            Path(f'{self.rootfs}{path}').write_bytes(data)

    def esp_write(self, files: dict[str, bytes]) -> None:
        for name, data in files.items():
            (self.esp / name).parent.mkdir(parents=True, exist_ok=True)
            (self.esp / name).write_bytes(data)

    def secure_boot_layout(self, shim: bytes, grub: bytes) -> None:
        """What grub-install --uefi-secure-boot --force-extra-removable writes"""
        self.esp_write({f'{self.loader}/shimx64.efi': shim,
                        f'{self.loader}/grubx64.efi': grub,
                        efi.ESP_GRUB_CFG: b'configfile $prefix/grub.cfg',
                        efi.ESP_GRUB_CFG_DEBIAN: b'configfile $prefix/grub.cfg',
                        'EFI/BOOT/BOOTX64.EFI': shim,
                        'EFI/BOOT/grubx64.efi': grub})

    def check(self) -> efi.EspResult:
        return efi.check_esp(str(self.esp), self.rootfs)

    def test_no_loader(self):
        self.esp.mkdir()
        self.assertEqual(self.check(), efi.EspResult.NO_LOADER)

    def test_fallback_only_is_not_vyos(self):
        self.esp_write({'EFI/BOOT/BOOTX64.EFI': b'foreign boot loader'})
        self.assertEqual(self.check(), efi.EspResult.NO_LOADER)

    def test_current(self):
        self.secure_boot_layout(self.shim, self.grub)
        self.assertEqual(self.check(), efi.EspResult.CURRENT)

    def test_legacy_layout_is_outdated(self):
        # unsigned GRUB core image with built-in prefix, no shim, no grub.cfg
        core = make_pe(None, b'grub core image')
        self.esp_write({f'{self.loader}/grubx64.efi': core,
                        'EFI/BOOT/BOOTX64.EFI': core})
        self.assertEqual(self.check(), efi.EspResult.OUTDATED)

    def test_missing_grub_cfg_is_outdated(self):
        self.secure_boot_layout(self.shim, self.grub)
        (self.esp / efi.ESP_GRUB_CFG).unlink()
        self.assertEqual(self.check(), efi.EspResult.OUTDATED)

    def test_missing_debian_stub_is_outdated(self):
        # written before the copy to EFI/debian existed
        self.secure_boot_layout(self.shim, self.grub)
        (self.esp / efi.ESP_GRUB_CFG_DEBIAN).unlink()
        self.assertEqual(self.check(), efi.EspResult.OUTDATED)

    def test_stale_debian_stub_is_outdated(self):
        self.secure_boot_layout(self.shim, self.grub)
        (self.esp / efi.ESP_GRUB_CFG_DEBIAN).write_bytes(b'search.fs_uuid other')
        self.assertEqual(self.check(), efi.EspResult.OUTDATED)

    def test_older_loader_is_outdated(self):
        self.secure_boot_layout(make_pe(shim_sbat(4, 'debian', '15.8')),
                                make_pe(grub_sbat(4, '2.06-13+deb12u1')))
        self.assertEqual(self.check(), efi.EspResult.OUTDATED)

    def test_newer_loader_is_kept(self):
        # newer GRUB installed: the set must stay, even with an older shim
        self.secure_boot_layout(make_pe(shim_sbat(4, 'debian', '15.8')),
                                make_pe(grub_sbat(6, '2.12-1')))
        self.assertEqual(self.check(), efi.EspResult.NEWER_INSTALLED)

    def test_different_products_are_not_compared(self):
        # GRUB where shim goes (BOOTX64.EFI of a legacy install): its version
        # must not be compared with the one of shim
        self.esp_write({f'{self.loader}/grubx64.efi': make_pe(None),
                        'EFI/BOOT/BOOTX64.EFI': make_pe(grub_sbat(4, '99'))})
        self.assertEqual(self.check(), efi.EspResult.OUTDATED)

class TestBootEntry(unittest.TestCase):
    HEADER = 'BootCurrent: 0001\nBootOrder: 0003,0001\n'
    SHIM = 'Boot0003* VyOS\tHD(2,GPT,1234,0x800,0x80000)/File(\\EFI\\VyOS\\shimx64.efi)\n'
    GRUB = 'Boot0003* VyOS\tHD(2,GPT,1234,0x800,0x80000)/File(\\EFI\\VyOS\\grubx64.efi)\n'
    OTHER = 'Boot0001* UEFI Misc Device\tPciRoot(0x0)/Pci(0x2,0x0)/File(\\EFI\\BOOT\\shimx64.efi)\n'

    def missing(self, output: str) -> bool:
        with patch.object(efi, 'cmdl', return_value=output):
            return efi.boot_entry_missing()

    def test_entry_starts_shim(self):
        self.assertFalse(self.missing(self.HEADER + self.OTHER + self.SHIM))
        self.assertFalse(self.missing(self.HEADER + self.SHIM.replace('/File(', '/').replace(')\n', '\n')))

    def test_entry_starts_grub(self):
        self.assertTrue(self.missing(self.HEADER + self.GRUB))

    def test_no_entry(self):
        # shim of another entry does not count
        self.assertTrue(self.missing(self.HEADER + self.OTHER))

    def test_unreadable(self):
        with patch.object(efi, 'cmdl', side_effect=OSError(2, 'EFI variables are not supported')):
            self.assertFalse(efi.boot_entry_missing())


class TestEspMountedAtBoot(unittest.TestCase):
    """The ESP is already mounted read-only by vyos-mount-esp"""

    def setUp(self):
        mount = namedtuple('mount', 'device mountpoint opts')
        patcher = patch.object(efi, 'disk_partitions', return_value=[
            mount('/dev/sda2', '/boot/efi', 'ro,nosuid,nodev,noexec')])
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_read_only_check_does_not_remount(self):
        with patch.object(efi, 'cmdl') as cmdl:
            with efi.esp_mounted('/dev/sda2', writable=False) as mountpoint:
                self.assertEqual(mountpoint, '/boot/efi')
        cmdl.assert_not_called()

    def test_writable_restores_read_only(self):
        with patch.object(efi, 'cmdl') as cmdl:
            with efi.esp_mounted('/dev/sda2') as mountpoint:
                cmdl.assert_called_once_with(['mount', '-o', 'remount,rw', mountpoint])
        cmdl.assert_called_with(['mount', '-o', 'remount,ro', mountpoint])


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

    def test_read_only_mount(self):
        with patch.object(efi, 'cmdl', side_effect=self.fake_cmdl()) as cmdl:
            with efi.esp_mounted('/dev/sda2', writable=False) as mountpoint:
                pass
        cmdl.assert_any_call(['mount', '-o', 'ro', '/dev/sda2', mountpoint])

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
