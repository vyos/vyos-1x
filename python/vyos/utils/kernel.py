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
from typing import Tuple
from typing import Optional

from vyos.defaults import KDUMP_DEFAULT_MEMORY_AUTO
from vyos.utils.file import read_file

# A list of used Kernel constants
# https://git.kernel.org/pub/scm/linux/kernel/git/stable/linux.git/tree/drivers/net/wireguard/messages.h?h=linux-6.6.y#n45
WIREGUARD_REKEY_AFTER_TIME = 120

CMDLINE_PATH = '/proc/cmdline'

# Kernel interface files exposing crash kernel state at runtime
KEXEC_CRASH_LOADED = '/sys/kernel/kexec_crash_loaded'
KEXEC_CRASH_SIZE = '/sys/kernel/kexec_crash_size'

# Generic netlink family registered by a Kernel module
KMOD_GENL_FAMILY = {
    'l2tp_netlink': 'l2tp',
    'ovpn': 'ovpn',
    'wireguard': 'wireguard',
}

# Socket address family and protocol (IPPROTO_L2TP) served by a Kernel module
KMOD_SOCKET_PROTO = {
    'l2tp_ip': ('AF_INET', 115),
    'l2tp_ip6': ('AF_INET6', 115),
}

# nftables ruleset depending on a Kernel module. "nft -c" passes it through the
# Kernel without committing, which autoloads the module or fails with ENOENT
_NFT_NAT_CHAIN = ('add table ip vyos_kmod_probe\n'
                  'add chain ip vyos_kmod_probe p { type nat hook postrouting priority 100; }\n')
KMOD_NFT_PROBE = {
    'nft_chain_nat': _NFT_NAT_CHAIN,
    'nft_nat': _NFT_NAT_CHAIN + 'add rule ip vyos_kmod_probe p snat to 192.0.2.1\n',
}

def load_module(name: str, quiet: bool = True, dry_run: bool = False) -> int:
    """Load a kernel module via modprobe.

    Returns the modprobe return code.
    """

    from vyos.utils.process import run

    if is_module_loaded(name):
        return 0

    cmd = ['modprobe']
    if dry_run:
        cmd.append('-n')
    if quiet:
        cmd.append('-q')
    cmd.append(name)
    return run(cmd)

def unload_module(name: str) -> int:
    """Unload a kernel module via rmmod.

    Returns the rmmod return code.
    """

    from vyos.utils.process import run

    if not is_module_loaded(name):
        return 0

    return run(['rmmod', name])

def is_module_available(module: str) -> bool:
    """Check if the running Kernel provides a module.

    A module not loaded yet is requested the same way the feature using it
    does, which makes the Kernel autoload it - inside a container from the
    host. This also covers built-in drivers, which need not show up in
    /sys/module. A module without such a probe is only available if loaded.
    """
    if is_module_loaded(module):
        return True

    if module in KMOD_NFT_PROBE:
        from vyos.utils.process import run
        return run(['nft', '-c', '-f', '-'], input=KMOD_NFT_PROBE[module]) == 0

    if module in KMOD_SOCKET_PROTO:
        import socket
        family, proto = KMOD_SOCKET_PROTO[module]
        try:
            socket.socket(getattr(socket, family), socket.SOCK_DGRAM, proto).close()
        except OSError:
            return False
        return True

    if module in KMOD_GENL_FAMILY:
        from pyroute2.netlink import genlmsg
        from pyroute2.netlink.exceptions import NetlinkError
        from pyroute2.netlink.generic import GenericNetlinkSocket
        try:
            with GenericNetlinkSocket() as sock:
                # pyroute2 logs a missing family as error by default
                sock.module_err_level = 'debug'
                sock.bind(KMOD_GENL_FAMILY[module], genlmsg)
        except NetlinkError:
            return False
        return True

    return False

def verify_kmod(k_mod):
    """
    Raise ConfigError if a required Kernel module is unavailable when running
    as container. The Kernel belongs to the host, modules can not be loaded
    from within the container. No-op otherwise as check_kmod() loads them.
    """
    from vyos import ConfigError
    from vyos.system.image import is_running_as_container

    if not is_running_as_container():
        return
    if isinstance(k_mod, str):
        k_mod = k_mod.split()
    for module in k_mod:
        if not is_module_available(module):
            raise ConfigError(f'Kernel module "{module}" is not available, '
                              f'load it on the container host on every boot: '
                              f'modprobe {module}')

def check_kmod(k_mod, verify=True):
    """
    Common utility function to load required kernel modules on demand.

    Inside a container modprobe can not succeed, the modules are verified to
    be available instead. Pass verify=False only if verify() of the caller
    already called verify_kmod() for the same modules.
    """
    from vyos import ConfigError
    from vyos.system.image import is_running_as_container

    if is_running_as_container():
        if verify:
            verify_kmod(k_mod)
        return
    if isinstance(k_mod, str):
        k_mod = k_mod.split()
    for module in k_mod:
        if load_module(module) != 0:
            raise ConfigError(f'Loading Kernel module {module} failed')


def is_module_loaded(module):
    """Common utility function to check whether module is loaded"""
    return os.path.exists(f'/sys/module/{module}')

def unload_kmod(k_mod):
    """ Common utility function to unload required kernel modules on demand """
    from vyos import ConfigError
    from vyos.system.image import is_running_as_container

    # The modules belong to the host Kernel and may be in use by the host
    if is_running_as_container():
        return
    if isinstance(k_mod, str):
        k_mod = k_mod.split()
    for module in k_mod:
        if unload_module(module) != 0:
            raise ConfigError(f'Unloading Kernel module {module} failed')

def list_loaded_modules():
    """ Returns the list of currently loaded kernel modules """
    from os import listdir
    from os.path import isdir, join

    base = '/sys/module'
    modules = listdir(base)

    # Only loadable modules have an directory; this skips
    # built-ins and non-directory entries such as '/sys/module/compression'
    return [module for module in modules if isdir(join(base, module))]

def get_module_data(module: str):
    """ Retrieves information about a module """
    from os import listdir
    from os.path import isfile, dirname, basename, join
    from vyos.utils.file import read_file

    def _get_file(path):
        # Some files inside some modules are not readable at all,
        # we just skip them.
        try:
            return read_file(path)
        except PermissionError:
            return None

    mod_path = join('/sys/module', module)
    mod_data = {"name": module, "fields": {}, "parameters": {}}

    for f in listdir(mod_path):
        if f in ["sections", "notes", "uevent"]:
            # The uevent file is not readable
            # and module build info and memory layout
            # in notes and sections generally aren't useful
            # for anything but kernel debugging.
            pass
        elif f == "drivers":
            # Drivers are dir symlinks,
            # we just list them
            drivers = listdir(join(mod_path, f))
            if drivers:
                mod_data["drivers"] = drivers
        elif f == "holders":
            # Holders (module that use this one)
            # are always symlink to other modules.
            # We only need the list.
            holders = listdir(join(mod_path, f))
            if holders:
                mod_data["holders"] = holders
        elif f == "parameters":
            # Many modules keep their configuration
            # in the "parameters" subdir.
            ppath = join(mod_path, "parameters")
            ps = listdir(ppath)
            for p in ps:
                data = _get_file(join(ppath, p))
                if data:
                    mod_data["parameters"][p] = data
        else:
            # Everything else...
            # There are standard fields like refcount and initstate,
            # but many modules also keep custom information or settings
            # in top-level fields.
            # For now we don't separate well-known and custom fields.
            if isfile(join(mod_path, f)):
                data = _get_file(join(mod_path, f))
                if data:
                    mod_data["fields"][f] = data
            else:
                raise RuntimeError(f"Unexpected directory inside module {module}: {f}")

    return mod_data

def lsmod():
    """ Returns information about all loaded modules.
        Like lsmod(8), but more detailed.
    """
    mods_data = []
    for m in list_loaded_modules():
        mods_data.append(get_module_data(m))
    return mods_data

def get_kernel_serial_console() -> Tuple[Optional[str], Optional[str], Optional[str]]:
    """
    Extract the serial console type, number, and speed setting from the kernel
    command line which was used during system boot.
    """
    import re
    from vyos.utils.file import read_file

    cmdline_console_re = re.compile(
        r'(?:^|\s)console=(?P<console_type>tty(?:S|AMA))(?P<console_num>\d+),(?P<console_speed>\d+)(?=\s|$)'
    )

    kernel_cmdline = read_file('/proc/cmdline')
    if m := cmdline_console_re.search(kernel_cmdline):
        return (
            m.group('console_type'),
            m.group('console_num'),
            m.group('console_speed'),
        )

    return (None, None, None)


def get_kernel_primary_console(cmdline: str | None = None) -> Tuple[Optional[str], Optional[str], Optional[str]]:
    """
    Extract type, number and speed of the console the kernel uses as
    /dev/console. With multiple console= arguments this is the last one, e.g.
    "console=tty0 console=ttyS0,115200" boots on ttyS0 while
    "console=ttyS0,115200 console=tty0" boots on tty0.

    Args:
        cmdline: kernel command line to parse, defaults to /proc/cmdline

    Returns:
        tuple: (console_type, console_num, console_speed), speed is None if
               not specified. (None, None, None) if no console= is present.
    """
    import re

    if cmdline is None:
        cmdline = read_file(CMDLINE_PATH)

    # speed may carry parity/bits/flow suffixes, e.g. 115200n8
    console_re = re.compile(
        r'console=(?P<console_type>[a-zA-Z]+)(?P<console_num>\d+)(?:,(?P<console_speed>\d+)\S*)?'
    )
    for part in reversed(cmdline.split()):
        if m := console_re.fullmatch(part):
            return (
                m.group('console_type'),
                m.group('console_num'),
                m.group('console_speed'),
            )

    return (None, None, None)


def get_kernel_boot_arg(argument=None) -> str | None:
    """Read and parse kernel boot arguments from the kernel command line.

    Args:
        argument: The name of a specific boot argument to look up (e.g.
                  'crashkernel'). If omitted or None, the full raw command
                  line string is returned.

    Returns:
        If argument is None: the full kernel command line string.
        If argument is given: the value of that argument (the part after '='),
        or None if the argument is not present on the command line.

    Examples:
        >>> get_kernel_boot_arg()
        'ro quiet crashkernel=256M console=tty0'

        >>> get_kernel_boot_arg('crashkernel')
        '256M'

        >>> get_kernel_boot_arg('quiet')
        ''

        >>> get_kernel_boot_arg('nonexistent')
        None
    """
    cmdline = read_file(CMDLINE_PATH)
    if not argument:
        return cmdline

    # Kernel arguments with values are formatted as 'key=value' tokens
    # separated by spaces. Build the prefix to match against:
    key = f'{argument}='

    # Kernel parses the command line from left to right.
    # A later argument will overwrite an earlier one.
    for part in reversed(cmdline.split()):
        if part.startswith(key):
            # Strip the 'key=' prefix and return only the value portion
            return part[len(key) :]
        elif part == argument:
            # Statement without value portion should be return empty string
            return ''

    return None


def is_crash_kernel_loaded() -> bool:
    """Return True when a capture kernel is currently loaded via kexec"""
    return read_file(KEXEC_CRASH_LOADED, defaultonfailure='0') == '1'


def get_crash_kernel_size() -> int:
    """Return the number of bytes reserved for the capture kernel"""

    if not is_crash_kernel_loaded():
        return 0

    raw = read_file(KEXEC_CRASH_SIZE, defaultonfailure='0')
    return int(raw) if raw.isdigit() else 0


def kexec_reload(cmdline: str) -> None:
    """Reboot into the running kernel with the given cmdline via kexec"""

    from vyos.utils.boot import boot_image_file
    from vyos.utils.process import cmdl

    cmdl(
        [
            'kexec',
            '--load',
            boot_image_file('vmlinuz'),
            f'--initrd={boot_image_file("initrd.img")}',
            f'--command-line={cmdline}',
            '--kexec-file-syscall',
        ]
    )
    os.sync()
    try:
        cmdl(['systemctl', 'kexec'])
    except OSError:
        # do not leave the image loaded for a later reboot
        try:
            cmdl(['kexec', '--unload'])
        except OSError:
            pass
        raise


def get_kernel_cmdline_options(options: dict, kdump_enabled: bool) -> list:
    """Build the Kernel cmdline options managed by "system option".

    Used both by the system option conf-mode script and by the image installer
    when writing GRUB for an upgraded image, so both produce the same cmdline.

    Args:
        options: "system option" config dict, key-mangled and with defaults
        kdump_enabled: True if "system option kdump" is configured. Needed as
            recursive defaults populate the kdump node even if it is absent.

    Returns:
        list: Kernel cmdline options
    """
    cmdline_options = []
    kernel_opts = options.get('kernel', {})
    k_cpu_opts = kernel_opts.get('cpu', {})
    k_memory_opts = kernel_opts.get('memory', {})

    if 'disable_mitigations' in kernel_opts:
        cmdline_options.append('mitigations=off')
    if 'disable_power_saving' in kernel_opts:
        cmdline_options.append('intel_idle.max_cstate=0 processor.max_cstate=1')
    if 'amd_pstate_driver' in kernel_opts:
        mode = kernel_opts['amd_pstate_driver']
        cmdline_options.append(f'initcall_blacklist=acpi_cpufreq_init amd_pstate={mode}')
    if 'quiet' in kernel_opts:
        cmdline_options.append('quiet')

    # Early reboot on kernel panic via kernel cmdline
    if 'reboot_on_panic' in options:
        cmdline_options.append('panic=60')

    if 'disable_hpet' in kernel_opts:
        cmdline_options.append('hpet=disable')

    if 'disable_mce' in kernel_opts:
        cmdline_options.append('mce=off')

    if 'disable_softlockup' in kernel_opts:
        cmdline_options.append('nosoftlockup')

    # CPU options
    isol_cpus = k_cpu_opts.get('isolate_cpus')
    if isol_cpus:
        cmdline_options.append(f'isolcpus={isol_cpus}')

    nohz_full = k_cpu_opts.get('nohz_full')
    if nohz_full:
        cmdline_options.append(f'nohz_full={nohz_full}')

    rcu_nocbs = k_cpu_opts.get('rcu_no_cbs')
    if rcu_nocbs:
        cmdline_options.append(f'rcu_nocbs={rcu_nocbs}')

    if 'disable_nmi_watchdog' in k_cpu_opts:
        cmdline_options.append('nmi_watchdog=0')

    # Memory options
    if 'disable_numa_balancing' in k_memory_opts:
        cmdline_options.append('numa_balancing=disable')

    default_hp_size = k_memory_opts.get('default_hugepage_size')
    if default_hp_size:
        cmdline_options.append(f'default_hugepagesz={default_hp_size}')

    hp_sizes = k_memory_opts.get('hugepage_size')
    if hp_sizes:
        for size, settings in hp_sizes.items():
            cmdline_options.append(f'hugepagesz={size}')
            count = settings.get('hugepage_count')
            if count:
                cmdline_options.append(f'hugepages={count}')

    if kdump_enabled:
        # Crash kernel memory reservation for the capture kernel
        kdump_memory = options.get('kdump', {}).get('memory')
        if kdump_memory:
            if kdump_memory == 'auto':
                # Tiered auto-sizing based on total system RAM
                kdump_memory = KDUMP_DEFAULT_MEMORY_AUTO
            else:
                # Append suffix (megabytes) to right format
                kdump_memory = f'{kdump_memory}M'
            cmdline_options.append(f'crashkernel={kdump_memory}')

    return cmdline_options
