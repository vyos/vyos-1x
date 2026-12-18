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
#
# Boot-time maintenance of the interface mapping store (T3871).
#
# The store is rendered into systemd .link files, so udev does the actual
# naming as each device is added. What is left here is what udev cannot do:
# name hardware the store has never seen, record it, and re-render.
#
# Nothing here reads the configuration - a name is a property of the
# hardware, not of what happens to be configured on it.

import json
import logging
import logging.handlers
import sys
import time
from pathlib import Path

from vyos.ifconfig.ifname_store import device_matches
from vyos.ifconfig.ifname_store import discover_devices
from vyos.ifconfig.ifname_store import load_store
from vyos.ifconfig.ifname_store import resolve
from vyos.ifconfig.ifname_store import running_names
from vyos.ifconfig.ifname_store import save_store
from vyos.ifconfig.ifname_store import store_lock
from vyos.ifconfig.ifname_store import sync_link_files
from vyos.ifconfig.ifname_store import waiting_renames
from vyos.system.image import is_running_as_container
from vyos.utils.process import run

# bounded wait for known hardware to appear
HARDWARE_WAIT_TIMEOUT = 10
HARDWARE_WAIT_POLL = 0.25

# unknown hardware has no specific device to wait for, so N identical
# snapshots stand in for "probing has finished"
HARDWARE_SETTLE_TIMEOUT = 10
HARDWARE_SETTLE_STABLE_POLLS = 3

status_file = Path('/run/vyos-net-name-resolve.json')

logger = logging.getLogger()


def _snapshot(devices: list) -> set:
    return {(d['name'], d['mac']) for d in devices}


def _unmatched(keys: set, devices: list) -> set:
    """Recorded slots that no device present this boot occupies."""
    return {key for key in keys
            if not any(device_matches(d['properties'], key) for d in devices)}


def wait_for_hardware(known_keys: set, timeout: float = HARDWARE_WAIT_TIMEOUT,
                      poll: float = HARDWARE_WAIT_POLL) -> tuple:
    """Poll until every slot the store knows is filled, or until timeout."""
    deadline = time.monotonic() + timeout
    devices = discover_devices()
    while True:
        missing = _unmatched(known_keys, devices)
        if not missing or time.monotonic() >= deadline:
            return devices, missing
        time.sleep(poll)
        devices = discover_devices()


def wait_for_settle(initial: list, timeout: float = HARDWARE_SETTLE_TIMEOUT,
                    poll: float = HARDWARE_WAIT_POLL,
                    stable_polls: int = HARDWARE_SETTLE_STABLE_POLLS) -> list:
    """Poll until the set of interfaces stops changing, or until timeout.
    Used before naming hardware the store has never seen, where there is no
    specific MAC to wait for.
    """
    deadline = time.monotonic() + timeout
    devices = initial
    stable = 1 if devices else 0
    while stable < stable_polls and time.monotonic() < deadline:
        time.sleep(poll)
        seen = discover_devices()
        stable = stable + 1 if _snapshot(seen) == _snapshot(devices) else 1
        devices = seen
    return devices


def get_ifindex(name: str) -> str:
    try:
        return Path(f'/sys/class/net/{name}/ifindex').read_text().strip()
    except OSError:
        return name


def interface_in_use(name: str, sys_class_net: str = '/sys/class/net') -> bool:
    """Is the running system relying on this name? Renaming it then leaves
    the configuration pointing at a name nothing answers to.

    At boot this is false for everything - the pass runs before the
    configuration is applied, so the ports are still down. Afterwards, which
    is the only time the hot-plug unit runs, it is true for every port the
    configuration touched and for a card which just arrived it is not.
    """
    try:
        flags = int((Path(sys_class_net) / name / 'flags').read_text(), 16)
    except (OSError, ValueError):
        return False
    IFF_UP = 0x1
    return (bool(flags & IFF_UP)
            or (Path(sys_class_net) / name / 'master').exists())


def refuse_renames_in_use(plan: dict,
                          sys_class_net: str = '/sys/class/net') -> tuple:
    """Split a rename plan into what may be applied and what must not."""
    allowed, refused = {}, {}
    for old, target in plan.items():
        if interface_in_use(old, sys_class_net):
            refused[old] = target
        else:
            allowed[old] = target
    return allowed, refused


def hold_pending_renames(plan: dict, store: dict) -> tuple:
    """Split off what an operator's rename asks for. The running
    configuration still uses the old name until the next boot renames it,
    so renaming the interface now would leave it unconfigured.
    """
    pending = set(running_names(store).values())
    allowed = {old: new for old, new in plan.items() if new not in pending}
    held = {old: new for old, new in plan.items() if new in pending}
    return allowed, held


def mark_renamed(store: dict, report: dict, targets: set, applied: dict):
    """Record the operator's renames this boot carried out, for the
    configuration to follow. An interface whose hardware is absent has no
    name to disagree with. One whose rename was refused or failed keeps its
    old name, and so does its configuration - it is retried next boot.
    """
    assigned = set()
    for names in report.values():
        assigned |= set(names)
    done = set(applied.values())
    renamed = dict(store.get('renamed', {}))
    for cfg, cur in waiting_renames(store).items():
        if cur not in assigned or cur not in targets or cur in done:
            renamed[cfg] = cur
        else:
            logger.error(f"'{cfg}' was not renamed to '{cur}' - its "
                         'configuration keeps the old name, the rename is '
                         'retried on the next boot')
    if renamed:
        store['renamed'] = renamed


def rename_interface(old: str, new: str) -> bool:
    run(f'ip link set dev {old} down')
    code = run(f'ip link set dev {old} name {new}')
    if code != 0:
        logger.error(f"failed to rename '{old}' -> '{new}' (exit {code})")
        return False
    logger.info(f"renamed '{old}' -> '{new}'")
    return True


def safe_bulk_rename(plan: dict, stranded: dict = None) -> dict:
    """Stage every interface under a scratch name derived from its ifindex
    before assigning the final ones, so the batch cannot collide on a
    permutation or a cycle. Only new hardware and an operator's rename reach
    this - udev has already named everything else the store knows.

    stranded collects {old: scratch name} for what is left under the
    scratch name.
    """
    if not plan:
        return {}

    applied = {}
    scratch = {}
    for old, target in plan.items():
        tmp = f'vyeth{get_ifindex(old)}'
        if old == tmp or rename_interface(old, tmp):
            scratch[tmp] = (old, target)
            applied[old] = target

    for tmp, (old, target) in scratch.items():
        if rename_interface(tmp, target):
            run(f'ip link set dev {target} up')
        else:
            # still under the scratch name - do not report it as renamed
            del applied[old]
            if stranded is not None:
                stranded[old] = tmp
            run(f'ip link set dev {tmp} up')

    return applied


def rename_groups(plan: dict, store: dict) -> list:
    """The operator's renames in the plan, grouped by the names they share -
    a swap is one group, and only whole"""
    pending = set(waiting_renames(store).values())
    groups = []
    for old, target in plan.items():
        if target not in pending:
            continue
        group = {old: target}
        for other in [g for g in groups
                      if {old, target} & (set(g) | set(g.values()))]:
            group.update(other)
            groups.remove(other)
        groups.append(group)
    return groups


def undo_partial_renames(plan: dict, store: dict, applied: dict,
                         stranded: dict):
    """Put a group back under the names it had if any of it failed: a swap
    half done would give one port's configuration to the other."""
    for group in rename_groups(plan, store):
        if all(old in applied for old in group):
            continue
        undo = {}
        for old, target in group.items():
            if old in applied:
                undo[target] = old
                del applied[old]
            elif old in stranded:
                undo[stranded[old]] = old
        logger.error(f'renaming {sorted(group)} failed - they keep their '
                     'names, the rename is retried on the next boot')
        if undo and safe_bulk_rename(undo) != undo:
            logger.error(f'could not restore the names of {sorted(group)}')


def write_status(store: dict, devices: list, applied: dict, report: dict,
                 persisted: bool, refused: dict = None) -> None:
    """Publish what this pass decided, to warn about and to inspect later."""
    absent = _unmatched(set(store['interfaces'].values()), devices)
    status = {
        'interfaces': dict(sorted(store['interfaces'].items())),
        'missing': {
            name: key for name, key in sorted(store['interfaces'].items())
            if key in absent
        },
        'renamed': applied,
        # in use, so left alone until the next boot
        'rename_refused': refused or {},
        # everything recognised from the store, however it was recognised
        'matched': {
            **report.get('matched', {}),
            **report.get('reassigned', {}),
            **report.get('moved', {}),
            **report.get('replaced', {}),
            **report.get('adopted', {}),
        },
        # the name changed hands between cards the store already knows
        'reassigned': report.get('reassigned', {}),
        # the card was found in a different slot - certain, it is the same card
        'moved': report.get('moved', {}),
        # a different card took the slot - the one case that needs verifying
        'matched_by_path': report.get('replaced', {}),
        # a recorded Hyper-V NIC was gone and its one replacement took its name
        'adopted': report.get('adopted', {}),
        'new_hardware': report.get('bootstrapped', {}),
        'persisted': persisted,
    }
    try:
        status_file.write_text(json.dumps(status, indent=2))
    except OSError as e:
        logger.error(f'could not write status file: {e}')


def boot_adoptions(store: dict) -> dict:
    """The adoptions the boot pass reported that still hold. A pass for
    hot-plugged hardware adopts nothing, and must not wipe the record of
    what this boot did."""
    try:
        adopted = json.loads(status_file.read_text()).get('adopted') or {}
    except (OSError, ValueError, AttributeError):
        return {}
    hardware = store.get('hardware', {})
    return {name: mac for name, mac in adopted.items()
            if hardware.get(name) == mac}


def hotplug_requested(argv: list) -> bool:
    """--hotplug: started for hardware added to a running system"""
    return '--hotplug' in argv


def main(hotplug: bool = False):
    if is_running_as_container():
        # a container owns no NIC - its veth pairs have no backing bus device
        logger.info('running inside a container - skipping interface naming')
        return

    store = load_store()
    known = set(store['interfaces'].values())

    devices, _missing = wait_for_hardware(known)

    if not store['interfaces'] or any(
            not any(device_matches(d['properties'], k) for k in known)
            for d in devices):
        # unknown hardware present - let slower drivers finish registering
        # so a merely late NIC is not treated as new
        devices = wait_for_settle(devices)

    # only from here on: an operator's rename saved meanwhile would be lost
    # otherwise, and it must not wait for the hardware to settle
    with store_lock():
        naming_pass(hotplug, devices)


def naming_pass(hotplug: bool, devices: list):
    store = load_store()
    known = set(store['interfaces'].values())

    absent = _unmatched(known, devices)
    for name, key in sorted(store['interfaces'].items()):
        if key in absent:
            logger.warning(
                f"'{name}' ({key}) did not appear within "
                f'{HARDWARE_WAIT_TIMEOUT}s - hardware may be missing, still '
                'initializing, or its driver failed to load. Its name stays '
                'reserved.'
            )

    if not hotplug and 'hyperv' not in store and any(
            key.startswith('ID_NET_NAME_MAC=') and key in absent
            for key in store['interfaces'].values()):
        # a name is vacant, and the map was written by code that did not
        # record which NICs were Hyper-V ones: the name is not handed over.
        # Each pass records the Hyper-V NICs it finds, but never a vacant name
        logger.info('the interface map does not say which interfaces were '
                    'Hyper-V NICs - no vacant name is given to a new NIC '
                    'this boot')
    plan, store, report = resolve(devices, store, adopt=not hotplug)

    for name, mac in sorted(report.get('bootstrapped', {}).items()):
        logger.info(f"new hardware {mac} named '{name}'")

    # A card which took over a slot also took over the addresses configured
    # under that name. vyos-router says so for a boot, but a card swapped on
    # a running system is only ever seen here.
    for name, mac in sorted(report.get('replaced', {}).items()):
        logger.warning(
            f"'{name}' was matched to new hardware {mac} by slot - verify it "
            'is the port you expect before relying on its configuration'
        )
    for name, mac in sorted(report.get('adopted', {}).items()):
        logger.warning(
            f"'{name}' had no NIC this boot and was given to the new Hyper-V "
            f'NIC {mac}, which took its place - verify it is the port you '
            'expect before relying on its configuration'
        )
    targets = set(plan.values())
    held = {}
    if hotplug:
        plan, held = hold_pending_renames(plan, store)
        for old, target in sorted(held.items()):
            logger.info(f"'{old}' is renamed to '{target}' on the next boot")
    plan, refused = refuse_renames_in_use(plan)
    for old, target in sorted(refused.items()):
        logger.warning(
            f"'{old}' is in use and was not renamed to '{target}' - the map "
            'and the running system disagree until the next boot'
        )
    refused.update(held)
    stranded = {}
    applied = safe_bulk_rename(plan, stranded)
    if not hotplug:
        undo_partial_renames(plan, store, applied, stranded)
        mark_renamed(store, report, targets, applied)
        # renamed back before this boot: it has its name now
        store.pop('returning', None)

    persisted = save_store(store)
    if persisted:
        # render so udev applies the names on the next boot - an operator's
        # rename only once a boot has renamed the interface
        try:
            sync_link_files(store, devices=devices, hold_pending=True)
        except OSError as e:
            logger.error(f'could not write .link files: {e}')
    else:
        logger.warning(
            'the configuration volume is not mounted - interface names were '
            'resolved for this boot but could not be persisted'
        )

    if hotplug:
        # reported once, by the boot pass; kept on record until the next boot
        report = {**report, 'adopted': boot_adoptions(store)}
    write_status(store, devices, applied, report, persisted, refused)


if __name__ == '__main__':
    syslog_handler = logging.handlers.SysLogHandler(address='/dev/log')
    formatter = logging.Formatter(f'{Path(__file__).name}: %(message)s')
    syslog_handler.setFormatter(formatter)

    logger.addHandler(syslog_handler)
    logger.setLevel(logging.DEBUG)

    main(hotplug=hotplug_requested(sys.argv[1:]))
