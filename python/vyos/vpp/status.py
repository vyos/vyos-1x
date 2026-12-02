#
# Copyright (C) VyOS Inc.
#
# This program is free software; you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation; either version 2 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License along
# with this program; if not, write to the Free Software Foundation, Inc.,
# 51 Franklin Street, Fifth Floor, Boston, MA 02110-1301 USA.

"""VPP status for op-mode and syslog.

Kept in the 'vpp_status' JSONStorage, /run/vpp/vpp_status.json. Other
code may add its own keys to the same storage; JSONStorage keeps every key
it does not touch. Example content:

    {
        "failures": {
            "vpp": {
                "reason": "eth1: failed to create LCP pair: <error>",
                "at_boot": false,
                "crash": false
            }
        },
        "not_applied": [
            ["vpp", "sflow"],
            ["interfaces", "vpp", "loopback", "vpplo1"]
        ]
    }

- 'failures': the last failure per component (e.g. 'vpp'), with the
  reason. 'at_boot' is true when the boot commit did not apply the VPP
  configuration; op-mode then reports it as failed at boot rather than as
  not configured. 'crash' is true when it stopped outside a commit and the
  failure handler is adding the configuration back.

- 'not_applied': VPP configuration in the configuration loaded at boot,
  but left out of the running one by a failed part of the boot commit. One
  list of words per path. Op-mode shows those still missing from the
  running configuration.

Not in the storage: /run/vpp/not_applied, an empty file that makes
'configure' warn that the VPP configuration, or part of it, is not in
effect; the problems are in the system log. Set by the check after boot,
cleared once VPP is applied or removed by a commit, or by a reboot. A file,
not the storage: 'configure' runs without root, which the storage lock
needs. A state that differs from an applied configuration is a mismatch,
not a reason for the warning; it is checked live.
"""

from functools import wraps
from pathlib import Path

from vyos.logger import getLogger
from vyos.vpp.configdb import JSONStorage

STORAGE_NAME = 'vpp_status'
FAILURES = 'failures'
NOT_APPLIED = 'not_applied'
# Also read by op-mode-definitions/configure.xml.in
NOT_APPLIED_FILE = Path('/run/vpp/not_applied')

try:
    log = getLogger('vpp-status', format='%(name)s: %(message)s', address='/dev/log')
except ValueError:
    # already created by an earlier import in this process
    log = getLogger('vpp-status')


def _never_fail(default=type(None)):
    """Log and skip a storage error: the status must never fail a commit,
    the boot or op-mode

    Covers a lock that does not go away (FileExistsError), file errors
    (OSError) and a damaged file (ValueError from the JSON parser).

    Args:
        default (Callable, optional): makes the value to return instead,
            e.g. dict for {}. Defaults to returning None.
    """

    def decorator(func):
        @wraps(func)
        def wrapper(*args, **kwargs):
            try:
                return func(*args, **kwargs)
            except (OSError, ValueError) as e:
                log.error(f'VPP status storage error: {e}')
                return default()

        return wrapper

    return decorator


@_never_fail(dict)
def get_failure(component: str) -> dict:
    """Get the last failure of a component

    Args:
        component (str): component name, e.g. 'vpp'

    Returns:
        dict: {'reason': str, 'at_boot': bool, 'crash': bool}, or {} if there
            is none
    """
    with JSONStorage(STORAGE_NAME) as storage:
        return storage.read(FAILURES, {}).get(component, {})


@_never_fail()
def set_failure(
    component: str, reason: str, at_boot: bool = False, crash: bool = False
) -> None:
    """Record why a component could not be applied, or stopped

    A failure after a crash keeps the crash in front of it: the failure
    handler adds back the configuration the component ran, which can fail
    too.

    Args:
        component (str): component name, e.g. 'vpp'
        reason (str): e.g. 'eth1: failed to create LCP pair: <error>'
        at_boot (bool, optional): failed in the boot commit. Defaults to False.
        crash (bool, optional): stopped outside a commit, e.g. killed by a
            signal. Defaults to False.
    """
    with JSONStorage(STORAGE_NAME) as storage:
        failures = storage.read(FAILURES, {})
        previous = failures.get(component, {})
        if previous.get('crash') and not crash:
            reason = f"{previous['reason']}; then {reason}"
        failures[component] = {'reason': reason, 'at_boot': at_boot, 'crash': crash}
        storage.write(FAILURES, failures)


@_never_fail()
def clear_failure(component: str) -> None:
    """Remove the failure of a component, e.g. once it was applied

    Args:
        component (str): component name, e.g. 'vpp'
    """
    with JSONStorage(STORAGE_NAME) as storage:
        failures = storage.read(FAILURES, {})
        if component in failures:
            del failures[component]
            storage.write(FAILURES, failures)


@_never_fail()
def clear() -> None:
    """Remove all failures, the configuration not applied at boot and the
    not applied warning

    Used when VPP is removed, except by the failure handler, which adds it
    back: every VPP feature is configured under 'vpp' and goes with it.
    """
    try:
        # Only the keys this module owns; other code may keep its data here
        with JSONStorage(STORAGE_NAME) as storage:
            storage.write(FAILURES, {})
            storage.write(NOT_APPLIED, [])
    finally:
        # Also with a damaged storage: the warning is not kept in it
        clear_not_applied_warning()


@_never_fail(list)
def get_not_applied_paths() -> list[list[str]]:
    """Get the VPP configuration the boot commit did not apply

    Returns:
        list[list[str]]: paths, e.g. [['vpp', 'sflow'],
            ['interfaces', 'vpp', 'loopback', 'vpplo1']], or []
    """
    with JSONStorage(STORAGE_NAME) as storage:
        return storage.read(NOT_APPLIED, [])


@_never_fail()
def set_not_applied_paths(paths: list[list[str]]) -> None:
    """Record the VPP configuration the boot commit did not apply

    Args:
        paths (list[list[str]]): e.g. [['vpp', 'sflow'],
            ['interfaces', 'vpp', 'loopback', 'vpplo1']]
    """
    with JSONStorage(STORAGE_NAME) as storage:
        storage.write(NOT_APPLIED, paths)


@_never_fail()
def set_not_applied_warning() -> None:
    """Make 'configure' warn that the VPP configuration is not in effect"""
    NOT_APPLIED_FILE.parent.mkdir(parents=True, exist_ok=True)
    NOT_APPLIED_FILE.touch()


@_never_fail()
def clear_not_applied_warning() -> None:
    """Remove the warning, e.g. once VPP is applied again"""
    NOT_APPLIED_FILE.unlink(missing_ok=True)
