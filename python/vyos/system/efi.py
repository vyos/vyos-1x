# Copyright (C) VyOS Inc.
#
# This library is free software; you can redistribute it and/or
# modify it under the terms of the GNU Lesser General Public
# License as published by the Free Software Foundation; either
# version 2.1 of the License, or (at your option) any later version.
#
# This library is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the GNU
# Lesser General Public License for more details.
#
# You should have received a copy of the GNU Lesser General Public
# License along with this library.  If not, see <http://www.gnu.org/licenses/>.

"""Signed shim/GRUB handling on the EFI system partition (ESP)"""

import platform

from contextlib import contextmanager
from enum import Enum
from filecmp import cmp
from os import fsync
from os import replace
from os import rmdir
from os import sync
from pathlib import Path
from shutil import copyfile
from struct import error as StructError
from struct import unpack_from
from tempfile import mkdtemp

from psutil import disk_partitions

from vyos.utils.process import cmdl
from vyos.utils.process import run

# must match the --bootloader-id passed to grub-install by grub.install()
BOOTLOADER_ID: str = 'VyOS'

SIGNED_SHIM: str = '/usr/lib/shim/shimx64.efi.signed'
SIGNED_GRUB: str = '/usr/lib/grub/x86_64-efi-signed/grubx64.efi.signed'
SIGNED_MM: str = '/usr/lib/shim/mmx64.efi.signed'
SIGNED_FB: str = '/usr/lib/shim/fbx64.efi.signed'
SHIM_CSV: str = '/usr/lib/shim/BOOTX64.CSV'

# (path on ESP, source in image, always written). Optional files are only
# refreshed when grub-install put them there. Shim goes last so that a newer
# shim, whose SBAT policy may revoke the old GRUB, never sits next to it.
ESP_FILES: list[tuple[str, str, bool]] = [
    (f'EFI/{BOOTLOADER_ID}/grubx64.efi', SIGNED_GRUB, True),
    ('EFI/BOOT/grubx64.efi', SIGNED_GRUB, True),
    (f'EFI/{BOOTLOADER_ID}/mmx64.efi', SIGNED_MM, False),
    ('EFI/BOOT/mmx64.efi', SIGNED_MM, False),
    ('EFI/BOOT/fbx64.efi', SIGNED_FB, False),
    (f'EFI/{BOOTLOADER_ID}/BOOTX64.CSV', SHIM_CSV, False),
    (f'EFI/{BOOTLOADER_ID}/shimx64.efi', SIGNED_SHIM, True),
    ('EFI/BOOT/BOOTX64.EFI', SIGNED_SHIM, True),
]

MSG_WARN_ARCH_UNSUPPORTED: str = (
    'Secure Boot shim handling is not implemented for {0}: no signed shim is '
    'checked or installed, and the EFI boot loader is not updated by '
    '"add system image". UEFI Secure Boot is not supported on this platform.'
)


class EspResult(Enum):
    UPDATED = 'updated'
    CURRENT = 'already up to date'
    NEWER_INSTALLED = 'newer boot loader already installed, kept'
    NO_LOADER = 'no VyOS boot loader found'


def is_supported_arch() -> bool:
    return platform.machine() == 'x86_64'


def missing_signed_binaries(root: str = '') -> list[str]:
    """Signed shim/GRUB binaries absent below root ('' for the running system)"""
    return [p for p in (SIGNED_SHIM, SIGNED_GRUB)
            if not Path(f'{root}{p}').is_file()]


def sbat_read(path: str) -> dict[str, tuple[int, str]] | None:
    """Read the SBAT section of a PE binary

    Returns:
        dict: component -> (generation, version), None without SBAT section
    """
    try:
        data = Path(path).read_bytes()
        pe = unpack_from('<I', data, 0x3c)[0]
        if data[pe:pe + 4] != b'PE\0\0':
            return None
        sections, = unpack_from('<H', data, pe + 6)
        opt_size, = unpack_from('<H', data, pe + 20)
        table = pe + 24 + opt_size
        for i in range(sections):
            name, vsize, _, rsize, rptr = unpack_from('<8sIIII', data,
                                                      table + 40 * i)
            if name.rstrip(b'\0') == b'.sbat':
                raw = data[rptr:rptr + min(vsize, rsize)]
                break
        else:
            return None
    except (FileNotFoundError, StructError):
        return None

    entries = {}
    for line in raw.split(b'\0')[0].decode(errors='replace').splitlines():
        fields = line.split(',')
        if len(fields) < 5 or fields[0] == 'sbat':
            continue
        try:
            entries[fields[0]] = (int(fields[1]), fields[4])
        except ValueError:
            continue
    return entries


def _vendor_version(sbat: dict[str, tuple[int, str]]) -> str:
    """Package version from the first vendor entry (e.g. shim.debian)"""
    return next((v for c, (_, v) in sbat.items() if '.' in c), '')


def _version_lt(a: str, b: str) -> bool:
    return run(['dpkg', '--compare-versions', a, 'lt', b]) == 0


def sbat_is_downgrade(installed: dict | None, candidate: dict | None) -> bool:
    """Would replacing installed by candidate lower its SBAT level or version"""
    if not installed:
        return False
    if not candidate:
        return True

    common = installed.keys() & candidate.keys()
    delta = [candidate[c][0] - installed[c][0] for c in common]
    if any(d < 0 for d in delta):
        return True
    if any(d > 0 for d in delta):
        return False

    # Same generations. The vendor entry name changes with who built the
    # binary (shim.debian vs. shim.vyos), so compare its version regardless.
    old, new = _vendor_version(installed), _vendor_version(candidate)
    return bool(old and new and _version_lt(new, old))


def _install_file(src: str, dst: Path) -> None:
    tmp = dst.with_name(f'{dst.name}.new')
    copyfile(src, tmp)
    with open(tmp, 'rb+') as f:
        fsync(f.fileno())
    replace(tmp, dst)
    sync()


def update_esp(esp_dir: str, rootfs: str) -> EspResult:
    """Bring shim/GRUB on a mounted ESP up to the binaries found in rootfs"""
    esp = Path(esp_dir)
    # EFI/BOOT alone does not identify a VyOS installation
    if not (esp / f'EFI/{BOOTLOADER_ID}').is_dir():
        return EspResult.NO_LOADER
    present = {f'EFI/{BOOTLOADER_ID}'}
    if (esp / 'EFI/BOOT').is_dir():
        present.add('EFI/BOOT')

    plan = [(esp / dst, f'{rootfs}{src}') for dst, src, always in ESP_FILES
            if str(Path(dst).parent) in present
            and (always or (esp / dst).is_file())
            and Path(f'{rootfs}{src}').is_file()]

    for dst, src in plan:
        if dst.is_file() and src.endswith('.efi.signed') and \
                sbat_is_downgrade(sbat_read(str(dst)), sbat_read(src)):
            return EspResult.NEWER_INSTALLED

    plan = [(dst, src) for dst, src in plan
            if not (dst.is_file() and cmp(src, dst, shallow=False))]
    if not plan:
        return EspResult.CURRENT

    for dst, src in plan:
        _install_file(src, dst)
    return EspResult.UPDATED


@contextmanager
def esp_mounted(partition: str):
    """Mount an ESP writable, reusing the read-only mount made during boot"""
    for mounted in disk_partitions(all=True):
        if mounted.device != partition:
            continue
        read_only = 'ro' in mounted.opts.split(',')
        if read_only:
            cmdl(['mount', '-o', 'remount,rw', mounted.mountpoint])
        try:
            yield mounted.mountpoint
        finally:
            if read_only:
                cmdl(['mount', '-o', 'remount,ro', mounted.mountpoint])
        return

    # Not TemporaryDirectory: its cleanup would delete the ESP content when
    # the unmount fails. rmdir() only removes the directory once it is empty.
    mountpoint = mkdtemp(prefix='vyos-esp-')
    try:
        cmdl(['mount', partition, mountpoint])
    except OSError:
        rmdir(mountpoint)
        raise
    try:
        yield mountpoint
    finally:
        cmdl(['umount', mountpoint])
        rmdir(mountpoint)
