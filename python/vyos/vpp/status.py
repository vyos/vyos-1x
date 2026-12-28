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
        }
    }

- 'failures': the last failure per component, with the reason: 'vpp'
  for VPP itself, or a VPP interface (e.g. 'vpplo1') that failed to apply
  at boot. 'at_boot' is true when it failed in the boot commit, which then
  leaves it out of the running configuration; op-mode reports it as failed
  to load at boot. 'crash' is true when VPP stopped outside a commit and
  the failure handler is adding the configuration back. An empty entry
  means that the component failed in the boot commit, but was applied or
  removed later: its boot error is not shown any more.

The scripts store only the errors of their apply(). At boot, the CLI validation
or verify() can fail before that: those errors are read from the commit output,
which the boot config loader saves to a file.
"""

import re

from functools import wraps

from vyos import ConfigError
from vyos.defaults import config_boot_error
from vyos.logger import getLogger
from vyos.utils.boot import boot_configuration_complete
from vyos.utils.file import read_file
from vyos.utils.process import cmdl
from vyos.vpp.configdb import JSONStorage

STORAGE_NAME = 'vpp_status'
FAILURES = 'failures'
FAILURE_HANDLER = 'vpp-failure-handler.service'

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


def _boot_error_reason(message: str) -> str:
    """Get the error of a boot commit message as one line"""
    # A warning ends with an empty line, the error comes after it
    message = re.sub(
        r'^(DEPRECATION )?WARNING: .*?(\n\n|\Z)', '', message, flags=re.M | re.S
    ).strip()
    # An unexpected exception: only its last line, the log has the traceback
    if 'Traceback (most recent call last)' in message:
        message = message.splitlines()[-1]
    return unwrap_error(message).removeprefix('Error: ')


def _boot_errors() -> dict:
    """Get the errors of VPP and its interfaces from the boot commit output

    The commit prints a header before each message, and a line for each
    section that failed:

        [ vpp settings interface eth9 ]
        Error: eth9 interface does not exist in the system

        [[vpp]] failed

    Returns:
        dict: component name -> failure, as get_failure() returns it
    """
    errors = {}
    output = read_file(config_boot_error, defaultonfailure='')
    # Each '[[path]] failed' line, together with the text before it
    failed = re.findall(r'(.*?)^\[\[([^\n]+)\]\] failed$', output, flags=re.M | re.S)
    for text, path in failed:
        # Skip other sections, e.g. 'system login'
        if path != 'vpp' and not path.startswith(
            ('interfaces vpp ', 'interfaces ethernet ')
        ):
            continue
        # The text can start with warnings of other sections. Take only the
        # messages of this one, after its '[ path ]' or '[ path ... ]' headers
        header = rf'^\[ {re.escape(path)}(?: .+)? \]$'
        messages = re.split(header, text, flags=re.M)[1:]
        # Only the first error: the CLI validation adds a general one after it,
        # e.g. 'Invalid interface name'
        reasons = filter(None, map(_boot_error_reason, messages))
        reason = next(reasons, 'unknown reason')

        # 'vpp' or the interface name, e.g. 'vppgre1' of 'interfaces vpp gre vppgre1'
        component = path.split()[-1]
        if component != 'vpp':
            # Add the interface name in front; some errors already have it
            reason = f'{component}: {reason.removeprefix(f"{component}: ")}'
        errors[component] = {'reason': reason, 'at_boot': True, 'crash': False}
    # If VPP failed, its interfaces failed only because it is not running
    return {'vpp': errors['vpp']} if 'vpp' in errors else errors


@_never_fail(dict)
def get_failure(component: str) -> dict:
    """Get the last failure of a component

    Args:
        component (str): component name, e.g. 'vpp'

    Returns:
        dict: {'reason': str, 'at_boot': bool, 'crash': bool}, or {} if there
            is none
    """
    return get_failures().get(component, {})


@_never_fail(dict)
def get_failures() -> dict:
    """Get the last failure of every component

    Returns:
        dict: component name -> failure, as get_failure() returns it, e.g.
            {'vpplo1': {'reason': '...', 'at_boot': True, 'crash': False}}
    """
    boot_errors = _boot_errors()
    with JSONStorage(STORAGE_NAME) as storage:
        # A stored entry replaces the boot error; an empty one hides it
        failures = boot_errors | storage.read(FAILURES, {})
    return {component: f for component, f in failures.items() if f}


def failed_at_boot(vpp_nics: list[str]) -> list[str]:
    """List the VPP interfaces that failed to load at boot

    VPP itself is left out: op-mode reports its failure on its own.

    Args:
        vpp_nics (list[str]): 'vpp settings interface' names; other NICs that
            failed are not reported

    Returns:
        list[str]: reasons, each starting with the interface name, e.g.
            ['vpplo1: VPP admin state differs from configuration
            (expected: up, actual: down)']
    """
    return [
        f['reason']
        for component, f in get_failures().items()
        if component != 'vpp'
        and f.get('at_boot')
        and (component.startswith('vpp') or component in vpp_nics)
    ]


def unwrap_error(error: Exception | str) -> str:
    """Get the text of an error without the line wrapping of ConfigError

    ConfigError wraps its text at 72 characters; the log and op-mode need
    it as one line. A line that ends inside a hyphenated word continues the
    word: textwrap breaks after its hyphens, e.g. 'pmd-init-' and 'fail'.

    Args:
        error (Exception | str): e.g. a ConfigError with
            'rte_eth_rx_queue_setup[port:0,\nerrno:-22]'

    Returns:
        str: e.g. 'rte_eth_rx_queue_setup[port:0, errno:-22]'
    """
    text = re.sub(r'(?<=\w-)\n(?=\w)', '', str(error))
    return ' '.join(text.split())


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
    boot_errors = _boot_errors()
    with JSONStorage(STORAGE_NAME) as storage:
        failures = storage.read(FAILURES, {})
        if component in boot_errors:
            # Still in the file with the boot errors: hide it
            failures[component] = {}
        elif component in failures:
            del failures[component]
        else:
            return
        storage.write(FAILURES, failures)


def record_boot_failure(component: str, error: Exception) -> None:
    """Record why a VPP interface failed to apply at boot

    Only at boot: the boot commit leaves the failed interface out of the
    running configuration, and no one sees its error. After boot, the commit
    error reports it.

    Args:
        component (str): interface name, e.g. 'vpplo1'
        error (Exception): what failed, e.g. the ConfigError of the check
    """
    if boot_configuration_complete():
        return
    # Start a new line at each interface name, e.g. 'vpplo1: ...' and
    # 'vpplo1.10: ...'
    name = rf'{re.escape(component)}(\.\d+)?: '
    text = unwrap_error(error)
    # Not a ConfigError: add the type, e.g. "KeyError: 'remote'"
    if not isinstance(error, ConfigError):
        text = f'{type(error).__name__}: {text}'
    if not re.match(name, text):
        text = f'{component}: {text}'
    set_failure(component, re.sub(rf' (?={name})', '\n', text), at_boot=True)


@_never_fail()
def clear() -> None:
    """Remove all failures

    Used when VPP is removed, except by the failure handler, which adds it
    back: every VPP feature is configured under 'vpp' and goes with it.
    """
    # The file with the boot errors stays until reboot: hide each of them with
    # an empty entry
    hidden = {component: {} for component in _boot_errors()}
    # Only the key this module owns; other code may keep its data here
    with JSONStorage(STORAGE_NAME) as storage:
        storage.write(FAILURES, hidden)


def failure_handler_running() -> bool:
    """Check if the failure handler is adding the VPP configuration back

    While it runs, 'vpp' is deleted for a moment and VPP is stopped. Op-mode
    shows 'restarting' then, not that temporary state
    """
    try:
        state = cmdl(
            ['systemctl', 'show', '--value', '-p', 'ActiveState', FAILURE_HANDLER]
        )
    except OSError:
        return False
    # A oneshot unit is 'activating' until it ends
    return state in ('active', 'activating')
