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

# Bring shim and GRUB on the EFI System Partitions up to the running image.
# An upgrade from a release without the EFI boot loader update is run by the
# old installer, which leaves the partitions untouched.

import sys

from pathlib import Path

from vyos.system.disk import find_persistence
from vyos.system.efi import update_bootloader
from vyos.system.image import get_running_image
from vyos.system.image import is_live_boot

if __name__ == '__main__':
    if is_live_boot():
        sys.exit(0)
    root_dir = find_persistence()
    image_name = get_running_image()
    squashfs = f'{root_dir}/boot/{image_name}/{image_name}.squashfs'
    if root_dir and image_name and Path(squashfs).is_file():
        update_bootloader(squashfs, root_dir, at_boot=True)
