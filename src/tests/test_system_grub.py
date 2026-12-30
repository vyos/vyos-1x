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

from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from vyos.system import grub

STUB = "search.fs_uuid 1234 root\nset prefix=($root)'/boot/grub'\n"


class TestGrubInstall(TestCase):
    def _install(self, esp_dir, chroot=''):
        def fake_grub_install(command):
            # grub-install writes the stub only for the signed image
            if '--uefi-secure-boot' in command:
                stub = Path(f'{chroot}/boot/efi/EFI/VyOS')
                stub.mkdir(parents=True, exist_ok=True)
                (stub / 'grub.cfg').write_text(STUB)

        with patch('vyos.system.grub.cmdl', side_effect=fake_grub_install):
            grub.install('/dev/sda', '/boot/', esp_dir, chroot=chroot)

    def test_stub_copied_for_signed_grub(self):
        with TemporaryDirectory() as root:
            self._install('/boot/efi', chroot=root)
            debian = Path(f'{root}/boot/efi/EFI/debian/grub.cfg')
            self.assertEqual(debian.read_text(), STUB)

    def test_stub_copy_is_idempotent(self):
        with TemporaryDirectory() as root:
            self._install('/boot/efi', chroot=root)
            self._install('/boot/efi', chroot=root)
            debian = Path(f'{root}/boot/efi/EFI/debian/grub.cfg')
            self.assertEqual(debian.read_text(), STUB)

    def test_no_stub_no_debian_dir(self):
        with TemporaryDirectory() as root:
            with patch('vyos.system.grub.cmdl'):
                grub.install('/dev/sda', '/boot/', f'{root}/boot/efi')
            self.assertFalse(Path(f'{root}/boot/efi/EFI/debian').exists())
