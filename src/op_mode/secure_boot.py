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

import os
import platform
import sys
import vyos.opmode

from vyos.system.disk import find_esp_mounts
from vyos.utils.boot import boot_image_file
from vyos.utils.boot import is_uefi_system
from vyos.utils.system import get_secure_boot_certificates
from vyos.utils.system import get_secure_boot_signatures

# UEFI variables are exposed as files named "<VariableName>-<VendorGUID>"
EFIVARS_DIR = '/sys/firmware/efi/efivars'
# Vendor GUID of the variables defined by the UEFI spec (SecureBoot, SetupMode)
EFI_GLOBAL_GUID = '8be4df61-93ca-11d2-aa0d-00e098032b8c'
# Vendor GUID of the variables owned by shim (MokSBStateRT)
SHIM_LOCK_GUID = '605dab50-e046-4300-abb6-3dd810dd8b23'

# EFI binaries put onto the ESP by "grub-install --bootloader-id=VyOS"
ESP_VYOS_DIR = 'EFI/VyOS'
EFI_ARCH = {'x86_64': 'x64', 'aarch64': 'aa64'}

def _read_efivar(name: str, guid: str):
    """ Return the first data byte of an EFI variable, None if it does not exist """
    try:
        with open(os.path.join(EFIVARS_DIR, f'{name}-{guid}'), 'rb') as f:
            data = f.read()
    except OSError:
        return None
    # efivarfs prefixes the data with 4 bytes of variable attributes
    return data[4] if len(data) > 4 else None

def _get_raw_data(name=None):
    uefi = is_uefi_system()
    secure_boot = _read_efivar('SecureBoot', EFI_GLOBAL_GUID) if uefi else None
    setup_mode = _read_efivar('SetupMode', EFI_GLOBAL_GUID) if uefi else None
    # Set by "mokutil --disable-validation", shim then boots unsigned images
    shim_validation_disabled = bool(_read_efivar('MokSBStateRT', SHIM_LOCK_GUID)) if uefi else False

    platform_supported = secure_boot is not None
    platform_enabled = secure_boot == 1
    image_supported = bool(get_secure_boot_certificates())

    sb_data = {
        'uefi' : uefi,
        'platform_supported' : platform_supported,
        'platform_enabled' : platform_enabled,
        'setup_mode' : setup_mode == 1,
        'shim_validation' : platform_enabled and not shim_validation_disabled,
        'image_supported' : image_supported,
        'active' : platform_enabled and not shim_validation_disabled and image_supported,
    }
    return sb_data

def _yes_no(value: bool) -> str:
    return 'Yes' if value else 'No'

def _get_formatted_output(raw_data):
    from tabulate import tabulate
    rows = [
        ['Supported by firmware', _yes_no(raw_data['platform_supported'])],
        ['Enabled in firmware', _yes_no(raw_data['platform_enabled'])],
        ['Linux Kernel signed', _yes_no(raw_data['image_supported'])],
        ['Active', _yes_no(raw_data['active'])],
    ]
    out = [tabulate(rows, headers=['Secure Boot', 'State'], tablefmt='simple')]
    if not raw_data['uefi']:
        out.append('\nSystem runs in legacy BIOS mode')
    elif raw_data['setup_mode']:
        out.append('\nPlatform is in Setup Mode, no Platform Key enrolled')
    elif raw_data['platform_enabled'] and not raw_data['shim_validation']:
        out.append('\nSecure Boot validation is disabled in shim')
    return '\n'.join(out)

def show(raw: bool):
    sb_data = _get_raw_data()
    if raw:
        return sb_data
    else:
        return _get_formatted_output(sb_data)

def _get_component(name: str, path: str, device: str=None) -> dict:
    present = os.path.isfile(path)
    return {
        'name' : name,
        'path' : path,
        'device' : device,
        'present' : present,
        'signatures' : get_secure_boot_signatures(path) if present else [],
    }

def _get_raw_detail():
    arch = EFI_ARCH.get(platform.machine(), platform.machine())
    detail = []
    # Boot chain in the order it is executed, ESPs are mounted during boot
    esps = find_esp_mounts()
    for name in ['shim', 'GRUB']:
        binary = f'{name.lower()}{arch}.efi'
        for device, mountpoint in sorted(esps):
            path = f'{mountpoint}/{ESP_VYOS_DIR}/{binary}'
            detail.append(_get_component(name, path, device))
        if not esps:
            detail.append({'name' : name, 'path' : f'/{ESP_VYOS_DIR}/{binary}',
                           'device' : None, 'present' : False, 'signatures' : []})
    detail.append(_get_component('Linux Kernel', boot_image_file('vmlinuz')))
    return detail

def _common_name(dn: str) -> str:
    """ Return the CN of an OpenSSL one-line DN like "/O=Org/CN=Name" """
    return dn.split('/CN=')[-1]

def _get_formatted_detail(detail):
    from tabulate import tabulate
    rows = []
    previous = None
    for component in detail:
        # Name every component once, the rows below belong to it
        name = component['name'] if component['name'] != previous else ''
        previous = component['name']
        device = os.path.basename(component['device'] or '')
        # EFI binaries are shown as "<ESP>:<path relative to the ESP root>"
        path = component['path']
        if device:
            path = f'{device}:/{ESP_VYOS_DIR}/{os.path.basename(path)}'
        if not component['present']:
            state = 'not found'
            if component['name'] != 'Linux Kernel' and not device:
                state = 'not found, no EFI System Partition mounted'
            rows.append([name, path, state])
        elif not component['signatures']:
            rows.append([name, path, 'not signed'])
        for signature in component['signatures']:
            # Signing certificate first, then every issuer up to the root CA
            rows.append([name, path, _common_name(signature[0]['subject'])])
            name = path = ''
            for cert in signature:
                rows.append(['', '', f'-> {_common_name(cert["issuer"])}'])
    return tabulate(rows, headers=['Component', 'Path', 'Signed by'],
                    tablefmt='simple', disable_numparse=True)

def show_detail(raw: bool):
    detail = _get_raw_detail()
    if raw:
        return detail
    else:
        return _get_formatted_detail(detail)

if __name__ == "__main__":
    try:
        res = vyos.opmode.run(sys.modules[__name__])
        if res:
            print(res)
    except (ValueError, vyos.opmode.Error) as e:
        print(e)
        sys.exit(1)
