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
#
# Rename an ethernet interface (T9630).
#
# The interface map and the configuration have to change together. A port in
# use can not be renamed on a running system, so the map is changed now and
# the rename recorded as pending. The next boot renames the interface, and
# then renames the configuration to match before loading it.

import sys

from vyos.defaults import directories

# what the next boot loads, and so what the rename is carried into
boot_config = f"{directories['config']}/config.boot"
store_file = f"{directories['config']}/interface-mapping.json"


def list_names():
    """For completion, so kept to reading the map"""
    import json

    try:
        with open(store_file) as f:
            names = json.load(f).get('interfaces', {})
    except (OSError, ValueError, AttributeError):
        names = {}
    print(' '.join(sorted(n for n in names if n.startswith('eth'))))


def saved_config():
    try:
        with open(boot_config) as f:
            return f.read()
    except OSError:
        return None


def too_long(config, renames: dict) -> list:
    """VLAN interfaces whose name would outgrow the kernel's 15 characters"""
    found = []
    for cfg, cur in sorted(renames.items()):
        base = ['interfaces', 'ethernet', cfg]
        names = [f'{cur}.{vif}' for vif in
                 config.list_nodes(base + ['vif'], path_must_exist=False)]
        for svif in config.list_nodes(base + ['vif-s'], path_must_exist=False):
            names.append(f'{cur}.{svif}')
            names += [f'{cur}.{svif}.{cvif}' for cvif in config.list_nodes(
                base + ['vif-s', svif, 'vif-c'], path_must_exist=False)]
        found += [n for n in names if len(n) > 15]
    return found


def confirmed() -> bool:
    """Asked once - no answer is no"""
    try:
        print('Rename the interface? [y/N] ', end='', flush=True)
        return input().strip().lower() in ('y', 'yes')
    except (EOFError, KeyboardInterrupt):
        print()
        return False


def describe(store: dict, old: str, new: str) -> tuple:
    """What the rename does, and whether it takes a reboot"""
    if store.get('returning', {}).get(new) == old:
        return (f"'{new}' keeps its name, its configuration under '{old}' "
                'still waits to follow it.', False)
    if store.get('pending', {}).get(new) == old:
        if store.get('renamed', {}).get(new) == old:
            # the boot renamed the interface already, the configuration
            # could not follow
            return (f"'{old}' gets its name '{new}' back on the next boot, "
                    'where its configuration is.', True)
        return f"The pending rename is cancelled, '{new}' keeps its name.", False
    if new in store['interfaces']:
        return f"'{old}' and '{new}' swap names on the next boot.", True
    return f"'{old}' becomes '{new}' on the next boot.", True


def rename_interface(old: str, new: str, assume_yes: bool) -> int:
    from vyos.configtree import ConfigTree
    from vyos.ifconfig.ifname_rename import blocked_renames
    from vyos.ifconfig.ifname_rename import rename_in_config
    from vyos.ifconfig.ifname_store import RenameError
    from vyos.ifconfig.ifname_store import clear_renames
    from vyos.ifconfig.ifname_store import config_digest
    from vyos.ifconfig.ifname_store import discover_devices
    from vyos.ifconfig.ifname_store import load_store
    from vyos.ifconfig.ifname_store import rename
    from vyos.ifconfig.ifname_store import save_store
    from vyos.ifconfig.ifname_store import store_lock
    from vyos.ifconfig.ifname_store import sync_link_files

    store = load_store()
    text = saved_config()
    config = None
    if text is not None:
        try:
            config = ConfigTree(text)
        except ValueError:
            pass

    # a boot cut short may have carried renames into the configuration
    # without clearing them: what it recorded holds while the file does
    current = store
    record = store.get('renamed_config')
    if record and text is not None and record['digest'] == config_digest(text):
        current = clear_renames(store, record['applied'])

    try:
        new_store = rename(current, old, new)
    except RenameError as e:
        print(f'Error: {e}', file=sys.stderr)
        return 1

    pending = new_store.get('pending', {})
    changes, conflicts = [], []
    if config is not None:
        blocked = blocked_renames(config, pending)
        if blocked:
            for cfg, cur in sorted(blocked.items()):
                print(f"Error: the saved configuration still has '{cur}' for "
                      f"another interface, '{cfg}' can not take that name",
                      file=sys.stderr)
            return 1
        long_names = too_long(config, pending)
        for name in long_names:
            print(f"Error: '{name}' would be longer than 15 characters",
                  file=sys.stderr)
        if long_names:
            return 1
        changes, conflicts = rename_in_config(config, pending)
    else:
        print(f'Warning: could not read {boot_config} - its interface names '
              'are renamed at the next boot all the same')

    summary, reboot = describe(current, old, new)
    print(summary)
    if changes:
        print('\nThe next boot changes the saved configuration to match:')
        for line in changes:
            print(f'  {line}')
    if conflicts:
        print('\nNot changed, the new name is taken:')
        for line in conflicts:
            print(f'  {line}')
    if reboot:
        print('\nUnsaved configuration changes are lost on reboot - save '
              'them first to keep them.')

    if not assume_yes and not confirmed():
        print('Interface was not renamed.')
        return 1

    # not held across the question: a naming pass would wait on the answer
    with store_lock():
        # what was confirmed is only what was shown
        if load_store() != store:
            print('Error: the interface map changed meanwhile - run the '
                  'command again', file=sys.stderr)
            return 1
        if not save_store(new_store):
            print('Error: the configuration volume is not mounted - the '
                  'rename can not be stored', file=sys.stderr)
            return 1
        # the running system keeps its names until the boot renames them
        try:
            sync_link_files(new_store, devices=discover_devices(),
                            hold_pending=True)
        except OSError as e:
            print(f'Warning: the rename is stored, but the .link files could '
                  f'not be updated ({e}) - the next boot rewrites them',
                  file=sys.stderr)

    if reboot:
        print('Reboot for the new name to take effect.')
    return 0


def main() -> int:
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument('--list', action='store_true',
                        help='List the ethernet interfaces in the map')
    parser.add_argument('--interface', help='Interface to rename')
    parser.add_argument('--new-name', help='New interface name')
    parser.add_argument('--yes', action='store_true',
                        help='Do not ask for confirmation')
    args = parser.parse_args()

    if args.list:
        list_names()
        return 0
    if not args.interface or not args.new_name:
        parser.error('--interface and --new-name are required')
    return rename_interface(args.interface, args.new_name, args.yes)


if __name__ == '__main__':
    sys.exit(main())
