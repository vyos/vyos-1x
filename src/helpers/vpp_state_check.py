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

# Check VPP once the boot configuration is applied. VPP configuration that
# was not applied is logged as an error, and 'configure' warns about it; a
# state that differs from the applied configuration is logged as a warning.
# Called by vyos-router.

import os
import sys

from vyos.config import Config
from vyos.configtree import ConfigTree
from vyos.utils.config import config_file
from vyos.utils.network import interface_exists
from vyos.utils.process import is_systemd_service_active


def boot_failure(boot_ifaces: list[str]) -> str:
    """Find out why the boot commit did not apply the VPP configuration

    Args:
        boot_ifaces (list[str]): Ethernet interfaces under
            'vpp settings interface' in the configuration loaded at boot

    Returns:
        str: reason, e.g. 'interface(s) not found in the system: eth9'
    """
    # apply() already stored the real cause; keep it. If apply() failed, the
    # interface may also be gone, and the check below would report that
    # instead
    failure = status.get_failure('vpp')
    if failure:
        return failure['reason']

    # Rejected before vpp.py ran: the ethernet-interface validator on
    # 'vpp settings interface' requires the interface to exist. Nothing else
    # logs this
    missing = [i for i in boot_ifaces if not interface_exists(i)]
    if missing:
        reason = f'interface(s) not found in the system: {", ".join(missing)}'
    else:
        # vpp.py failed before apply(), in practice in verify(); vyos-configd
        # logged its error, on several lines if it is long
        reason = 'configuration verification failed, see the system log'
    status.set_failure('vpp', reason, at_boot=True)
    return reason


def running_state(config) -> tuple[list[str], list[str]]:
    """Check VPP with its configuration applied

    Args:
        config (Config): running configuration

    Returns:
        tuple[list[str], list[str]]: problems 'configure' warns about
            (VPP not running) and mismatches, one line each
    """
    if not is_systemd_service_active('vpp.service'):
        reason = status.get_failure('vpp').get('reason', 'unknown reason')
        return [f'VPP is not running: {reason}'], []
    # One attempt: VPPControl otherwise retries for 5 seconds, which the boot
    # should not wait for
    try:
        vpp = VPPControl(attempts=1)
    except Exception as e:  # pylint: disable=broad-exception-caught
        return [], [f'VPP state not checked: cannot connect to the VPP API: {e}']
    return [], [str(m) for m in run_checks(config, vpp)]


if __name__ == '__main__':
    # The file this boot loaded: vyos-router exports BOOTFILE, which the
    # vyos-config= boot option can point to another file than config.boot
    boot = ConfigTree.load_file(os.environ.get('BOOTFILE', config_file))
    if not boot.exists(['vpp']):
        sys.exit(0)

    # Imported only with VPP configured: vyos.vpp loads the VPP API bindings,
    # which every boot would pay for otherwise
    # pylint: disable=import-outside-toplevel
    from vyos.vpp import VPPControl
    from vyos.vpp import status
    from vyos.vpp.state_check import run_checks
    from vyos.vpp.state_check.missing_config import find_not_applied
    from vyos.vpp.state_check.missing_config import not_applied_mismatch

    config = Config()
    if config.exists(['vpp']):
        # Left out of the running configuration by a failed part of the
        # boot commit; kept for 'show vpp status', which cannot find it
        # otherwise
        paths = find_not_applied(boot, config.get_config_tree())
        status.set_not_applied_paths(paths)
        problems = [str(not_applied_mismatch(p)) for p in paths]
        not_running, mismatches = running_state(config)
        problems += not_running
    else:
        # Empty without an Ethernet interface, which verify() rejects
        boot_ifaces = boot.list_nodes(
            ['vpp', 'settings', 'interface'], path_must_exist=False
        )
        reason = boot_failure(boot_ifaces)
        problems = [f'VPP configuration failed to load at boot: {reason}']
        mismatches = []

    for problem in problems:
        status.log.error(problem)
    # Applied, but the state differs: no warning, 'show vpp status' shows
    # whether it still does
    for mismatch in mismatches:
        status.log.warning(mismatch)
    if problems:
        status.set_not_applied_warning()
    else:
        status.clear_not_applied_warning()
