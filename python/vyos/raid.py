# Copyright VyOS maintainers and contributors <maintainers@vyos.io>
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
# You should have received a copy of the GNU Lesser General Public License
# along with this library.  If not, see <http://www.gnu.org/licenses/>.

from vyos.utils.boot import is_uefi_system
from vyos.utils.disk import device_from_id
from vyos.utils.disk import udev_settle
from vyos.utils.process import cmdl
from vyos.utils.process import STDOUT

def raid_sets():
    """
    Returns a list of RAID sets
    """
    with open('/proc/mdstat') as f:
        return [line.split()[0].rstrip(':') for line in f if line.startswith('md')]

def raid_set_members(raid_set_name: str):
    """
    Returns a list of members of a RAID set
    """
    with open('/proc/mdstat') as f:
        for line in f:
            fields = line.split()
            if fields and fields[0] == raid_set_name:
                # State and personality fields vary; only members carry [index]
                return [l.split('[')[0] for l in fields[2:] if '[' in l]
    return []

def partitions():
    """
    Returns a list of partitions
    """
    with open('/proc/partitions') as f:
        p = [l.strip().split()[-1] for l in list(f) if l.strip()]
    p.remove('name')
    return p

def add_raid_member(raid_set_name: str, member: str, by_id: bool = False):
    """
    Add a member to an existing RAID set
    """
    # The member may sit on a disk that was just re-partitioned
    udev_settle()
    if by_id:
        member = device_from_id(member)
    if raid_set_name not in raid_sets():
        raise ValueError(f"RAID set {raid_set_name} does not exist")
    if member not in partitions():
        raise ValueError(f"Partition {member} does not exist")
    if member in raid_set_members(raid_set_name):
        raise ValueError(f"Partition {member} is already a member of RAID set {raid_set_name}")
    try:
        cmdl(['mdadm', '--add', f'/dev/{raid_set_name}', f'/dev/{member}'], stderr=STDOUT)
    except OSError:
        from os.path import exists
        # mdadm --add closes the partition before the add ioctl; the udev-triggered
        # "mdadm --incremental" may claim or add it first, failing ours with EBUSY
        try:
            udev_settle()
        except OSError:
            pass
        if not exists(f'/sys/block/{raid_set_name}/md/dev-{member}'):
            raise
    disk = cmdl(['lsblk', '-ndo', 'PKNAME', f'/dev/{member}'])
    if is_uefi_system():
        _install_esp(f'/dev/{disk}')
    else:
        cmdl(['grub-install', f'/dev/{disk}'], stderr=STDOUT)

def _install_esp(drive: str):
    """
    Install the boot loader onto the EFI System Partition of a new member
    drive - "format disk like" copies the partition table only
    """
    from tempfile import TemporaryDirectory
    from vyos.system import grub
    from vyos.system.disk import esp_partitions
    from vyos.system.disk import filesystem_create

    esps = esp_partitions({drive})
    if not esps:
        raise ValueError(f'No EFI System Partition found on {drive}')
    esp = esps[0]
    if not cmdl(['lsblk', '-ndo', 'FSTYPE', esp]):
        filesystem_create(esp, 'efi')
    with TemporaryDirectory() as efi_dir:
        cmdl(['mount', esp, efi_dir])
        try:
            grub.install(drive, '/boot/', efi_dir)
        finally:
            cmdl(['umount', efi_dir])

def delete_raid_member(raid_set_name: str, member: str, by_id: bool = False):
    """
    Delete a member from an existing RAID set
    """
    if by_id:
        member = device_from_id(member)
    if raid_set_name not in raid_sets():
        raise ValueError(f"RAID set {raid_set_name} does not exist")
    if member not in raid_set_members(raid_set_name):
        raise ValueError(f"Partition {member} is not a member of RAID set {raid_set_name}")
    cmdl(['mdadm', '--remove', f'/dev/{raid_set_name}', f'/dev/{member}'], stderr=STDOUT)
