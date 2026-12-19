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

# Mount the EFI System Partitions of an installed UEFI system read-only, so
# the boot chain (shim, GRUB) can be inspected at runtime. Nothing writes to
# the ESP outside of "install image", which mounts it on its own.

import os
import sys

from vyos.system.disk import ESP_MOUNTPOINTS
from vyos.system.disk import find_esp
from vyos.utils.boot import is_uefi_system
from vyos.utils.process import cmdl

if __name__ == '__main__':
    if not is_uefi_system():
        sys.exit(0)

    status = 0
    for device, mountpoint in zip(find_esp(), ESP_MOUNTPOINTS):
        if os.path.ismount(mountpoint):
            continue
        os.makedirs(mountpoint, exist_ok=True)
        try:
            cmdl(['mount', '-o', 'ro,nosuid,nodev,noexec', device, mountpoint])
        except OSError as e:
            print(f'Could not mount EFI System Partition {device}: {e}')
            status = 1
    sys.exit(status)
