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
# You should have received a copy of the GNU Lesser General Public
# License along with this library.  If not, see <http://www.gnu.org/licenses/>.

import os
from subprocess import run

def _sysctl_key(parts: list[str]) -> str:
    normalized = (p.replace('.', '/') for p in parts)
    return '.'.join(normalized)

def sysctl_read(name: list[str]) -> str:
    """Read and return current value of sysctl() option

    Args:
        name (list[str]): sysctl key name components

    Returns:
        str: sysctl key value
    """
    key = _sysctl_key(name)
    tmp = run(['sysctl', '-nb', key], capture_output=True)
    return tmp.stdout.decode().strip()


def sysctl_read_default(name: list[str]) -> str | None:
    """Read the value the sysctl.d files set for a sysctl() option

    systemd-analyze lists the files in the order systemd-sysctl applies them,
    so the last assignment wins.

    Args:
        name (list[str]): sysctl key name components

    Returns:
        str | None: sysctl key value, None if no file sets it
    """
    key = _sysctl_key(name)
    tmp = run(['systemd-analyze', 'cat-config', 'sysctl.d'], capture_output=True)
    value = None
    for line in tmp.stdout.decode().splitlines():
        line = line.strip()
        if not line or line.startswith(('#', ';')):
            continue
        tmp_key, sep, tmp_value = line.partition('=')
        # a leading '-' only tells systemd-sysctl to ignore errors
        if sep and tmp_key.strip().lstrip('-') == key:
            value = tmp_value.strip()
    return value

def sysctl_write(name: list[str], value: str | int) -> bool:
    """Change value via sysctl()

    Args:
        name (list[str]): sysctl key name components
        value (str | int): sysctl key value

    Returns:
        bool: True if changed, False otherwise
    """
    key = _sysctl_key(name)
    # convert other types to string before comparison
    if not isinstance(value, str):
        value = str(value)
    # do not change anything if a value is already configured
    if sysctl_read(name) == value:
        return True
    # return False if sysctl call failed - stderr is captured as the return
    # code is the interface to the caller. A key may legitimately not exist,
    # e.g. net.ipv4.neigh.default.gc_thresh* is not network namespace aware
    # and thus not available when running inside a container
    if run(['sysctl', '-wq', f'{key}={value}'],
           capture_output=True).returncode != 0:
        return False
    # compare old and new values
    # sysctl may apply value, but its actual value will be
    # different from requested
    if sysctl_read(name) == value:
        return True
    # False in other cases
    return False

def sysctl_apply(sysctl_dict: dict[tuple[str, ...], str], revert: bool = True) -> bool:
    """Apply sysctl values.

    Args:
        sysctl_dict (dict[tuple[str, ...], str]): dictionary with sysctl key components (tuple) with values
        revert (bool, optional): Revert to original values if new were not
        applied. Defaults to True.

    Returns:
        bool: True if all params configured properly, False in other cases
    """
    # get current values
    sysctl_original: dict[tuple[str, ...], str] = {}
    for key_parts in sysctl_dict.keys():
        sysctl_original[key_parts] = sysctl_read(list(key_parts))
    # apply new values and revert in case one of them was not applied
    for key_parts, value in sysctl_dict.items():
        if not sysctl_write(list(key_parts), value):
            if revert:
                sysctl_apply(sysctl_original, revert=False)
            return False
    # everything applied
    return True

def find_device_file(device):
    """ Recursively search /dev for the given device file and return its full path.
        If no device file was found 'None' is returned """
    from fnmatch import fnmatch

    for root, dirs, files in os.walk('/dev'):
        for basename in files:
            if fnmatch(basename, device):
                return os.path.join(root, basename)

    return None

def load_as_module(name: str, path: str):
    import importlib.util

    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod

def load_as_module_source(name: str, path: str):
    """ Necessary modification of load_as_module for files without *.py
    extension """
    import importlib.util
    from importlib.machinery import SourceFileLoader

    loader = SourceFileLoader(name, path)
    spec = importlib.util.spec_from_loader(name, loader)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod

def get_uptime_seconds():
    """ Returns system uptime in seconds """
    from re import search
    from vyos.utils.file import read_file

    data = read_file("/proc/uptime")
    seconds = search(r"([0-9\.]+)\s", data).group(1)
    res  = int(float(seconds))

    return res

def get_load_averages():
    """ Returns load averages for 1, 5, and 15 minutes as a dict """
    from re import search
    from vyos.utils.file import read_file
    from vyos.utils.cpu import get_core_count

    data = read_file("/proc/loadavg")
    matches = search(r"\s*(?P<one>[0-9\.]+)\s+(?P<five>[0-9\.]+)\s+(?P<fifteen>[0-9\.]+)\s*", data)

    core_count = get_core_count()

    res = {}
    res[1]  = float(matches["one"]) / core_count
    res[5]  = float(matches["five"]) / core_count
    res[15] = float(matches["fifteen"]) / core_count

    return res

def get_secure_boot_state() -> bool:
    from vyos.utils.process import cmdl
    from vyos.utils.boot import is_uefi_system
    if not is_uefi_system():
        return False
    tmp = cmdl(['mokutil', '--sb-state'], expect=[0, 255])
    return bool('enabled' in tmp)

def get_secure_boot_signatures(image: str=None) -> list:
    """
    Return the Authenticode signatures of the given EFI binary or Linux Kernel
    image (default: the running kernel). Every signature is a list of its
    certificates, each a dictionary with the keys "issuer" and "subject",
    ordered signing certificate first followed by its issuers up the chain.
    Returns an empty list if the image is unsigned or the signatures could not
    be read.
    """
    from vyos.utils.boot import boot_image_file
    from vyos.utils.process import cmdl
    if image is None:
        image = boot_image_file('vmlinuz')
    try:
        tmp = cmdl(['sbverify', '--list', image])
    except OSError:
        return []

    signatures = []
    signer_issuers = []
    subject = None
    section = None
    for line in tmp.splitlines():
        line = line.strip()
        if line.startswith('signature '):
            section = None
            signatures.append([])
            signer_issuers.append(None)
        elif line.startswith('image signature '):
            section = line
        elif section == 'image signature issuers:' and line.startswith('- ') and signatures:
            signer_issuers[-1] = line.removeprefix('- ').strip()
        elif section == 'image signature certificates:' and line.startswith('- subject:'):
            subject = line.removeprefix('- subject:').strip()
        elif section == 'image signature certificates:' and line.startswith('issuer:') and subject and signatures:
            issuer = line.removeprefix('issuer:').strip()
            signatures[-1].append({'issuer': issuer, 'subject': subject})
            subject = None

    # PKCS#7 does not define an order of the embedded certificates. Start with
    # the signer, issued by the SignerInfo issuer, and walk up its issuers.
    for index, certificates in enumerate(signatures):
        chain = []
        cert = next((c for c in certificates if c['issuer'] == signer_issuers[index]), None)
        while cert and cert not in chain:
            chain.append(cert)
            cert = next((c for c in certificates if c['subject'] == cert['issuer']), None)
        signatures[index] = chain + [c for c in certificates if c not in chain]

    return [signature for signature in signatures if signature]

def get_secure_boot_certificates(kernel: str=None) -> list:
    """
    Return the certificates of all signatures of the given Linux Kernel image
    (default: the running one) as one flat list, see get_secure_boot_signatures()
    """
    return [cert for sig in get_secure_boot_signatures(kernel) for cert in sig]

def verify_secure_boot_signature(kernel: str) -> bool:
    """
    Return True if the given Linux Kernel image is signed by one of the
    Machine Owner Keys (MOK) enrolled in the UEFI firmware, which is what
    shim checks before the Kernel is booted.
    """
    from glob import glob
    from tempfile import TemporaryDirectory
    with TemporaryDirectory() as tmp_dir:
        # mokutil always exports into the current working directory
        run(['mokutil', '--export'], cwd=tmp_dir, capture_output=True)
        for der in sorted(glob(f'{tmp_dir}/MOK-*.der')):
            pem = f'{der}.pem'
            if run(['openssl', 'x509', '-inform', 'DER', '-in', der, '-out', pem],
                   capture_output=True).returncode != 0:
                continue
            if run(['sbverify', '--cert', pem, kernel],
                   capture_output=True).returncode == 0:
                return True
    return False
