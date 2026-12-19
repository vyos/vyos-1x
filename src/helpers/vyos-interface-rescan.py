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
# Make discovered interfaces visible in the configuration, so a newly
# installed NIC shows up without the operator adding it by hand.
#
# T3871: the node is created bare. Writing a 'hw-id' back into config.boot is
# what used to make a bad guess unrecoverable - naming belongs to the store.

import argparse
import logging
import os
import stat
from pathlib import Path

from vyos.configtree import ConfigTree
from vyos.defaults import directories
from vyos.ifconfig.ifname_rename import blocked_renames
from vyos.ifconfig.ifname_rename import rename_in_config
from vyos.ifconfig.ifname_store import clear_renames
from vyos.ifconfig.ifname_store import config_digest
from vyos.ifconfig.ifname_store import load_store
from vyos.ifconfig.ifname_store import save_store
from vyos.ifconfig.ifname_store import store_lock
from vyos.utils.permission import get_cfg_group_id

debug = False

vyos_log_dir = directories['log']
log_file = os.path.splitext(os.path.basename(__file__))[0]
vyos_log_file = os.path.join(vyos_log_dir, log_file)

# what the boot loads unless told otherwise
boot_config = os.path.join(directories['config'], 'config.boot')

logger = logging.getLogger(__name__)
handler = logging.FileHandler(vyos_log_file, mode='a')
formatter = logging.Formatter('%(levelname)s: %(message)s')
handler.setFormatter(formatter)
logger.addHandler(handler)


def get_interface_type(intf: str) -> str:
    if intf.startswith('eth'):
        return 'ethernet'
    if intf.startswith('wlan'):
        return 'wireless'
    logger.critical(f"Unrecognized interface type for '{intf}'")
    return ''


def get_wireless_physical_device(intf: str, sys_class_net: str) -> str:
    """The phy a wireless interface belongs to."""
    try:
        return os.path.basename(
            os.readlink(f'{sys_class_net}/{intf}/phy80211'))
    except OSError:
        return ''


def write_config(path: Path, text: str):
    """Replace the configuration in one step, so a boot cut short leaves the
    old one or the new one, never a file half written."""
    import tempfile

    st = path.stat()
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f'.{path.name}.')
    try:
        with os.fdopen(fd, 'w') as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, stat.S_IMODE(st.st_mode))
        os.chown(tmp, st.st_uid, st.st_gid)
        os.replace(tmp, path)
        dir_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def apply_renames(store: dict, config: ConfigTree, text: str) -> tuple:
    """Carry the renames this boot gave the interfaces into the
    configuration, before any node is added - or the new name would be added
    bare, and the configuration left under the old one.

    Returns whether the configuration changed, and the renames it now
    reflects. One whose new name is still configured for another interface
    is not among them: it stays on record and is retried every boot.

    A configuration this already renamed, on a boot cut short before the
    record was cleared, is not renamed again - renaming a swap again undoes
    it. Only what the record does not hold is carried out.
    """
    renamed = store.get('renamed', {})
    done = {}
    record = store.get('renamed_config')
    if record and record['digest'] == config_digest(text):
        logger.info('The interface renames were carried into the '
                    'configuration already')
        done = dict(record['applied'])
        renamed = {o: n for o, n in renamed.items() if o not in done}
    if not renamed:
        return False, done

    blocked = blocked_renames(config, renamed)
    changes, conflicts = rename_in_config(config, renamed)
    for line in changes:
        logger.info(f'Renamed {line}')
    for line in conflicts:
        logger.error(f'Not renamed, {line}')
    for old, new in sorted(blocked.items()):
        logger.error(f"'{old}' was renamed to '{new}', its configuration was "
                     f"not: the configuration has '{new}' for another "
                     'interface. Remove one of them and reboot, or rename '
                     f"'{new}' back to '{old}'")
    applied = {o: n for o, n in renamed.items() if o not in blocked}
    return bool(changes), {**done, **applied}


def interface_rescan(config_path: str, sys_class_net: str = '/sys/class/net'):
    """Add a node for every named interface which does not have one yet."""
    config_path = Path(config_path)
    with store_lock():
        store = load_store()
        # a configuration chosen at boot is not the one renames are
        # recorded for: it is left as it is, and so is the record
        if 'renamed' in store and (config_path.resolve() !=
                                   Path(boot_config).resolve()):
            logger.warning(f'{config_path} is not {boot_config}, the '
                           'interface renames are not carried into it')
            store = {k: v for k, v in store.items()
                     if k not in ('renamed', 'renamed_config')}

        try:
            text = config_path.read_text()
        except OSError as e:
            logger.critical(f'OSError {e}')
            exit(1)

        config = ConfigTree(text)
        changed, applied = apply_renames(store, config, text)

        # a reserved name whose hardware is absent has nothing to create a
        # node for
        net = Path(sys_class_net)
        names = [name for name in sorted(store.get('interfaces', {}))
                 if (net / name).is_dir()]

        # radios are not in the map - every interface on a phy carries that
        # phy's address, so there is nothing there to anchor a name to. Take
        # them from the system instead, or a new one never gets a node at all.
        names += sorted(entry.name for entry in net.iterdir()
                        if (entry / 'phy80211').exists()
                        and entry.name not in names)

        logger.debug(f'named interfaces present: {names}')

        for intf in names:
            intf_type = get_interface_type(intf)
            if not intf_type:
                continue
            if config.exists(['interfaces', intf_type, intf]):
                continue

            logger.info(f"Adding '{intf}' to the configuration")
            if not config.exists(['interfaces', intf_type]):
                config.set(['interfaces', intf_type])
                config.set_tag(['interfaces', intf_type])
            config.set(['interfaces', intf_type, intf])
            changed = True

            if intf_type == 'wireless':
                phy = get_wireless_physical_device(intf, sys_class_net)
                if phy:
                    config.set(['interfaces', intf_type, intf,
                                'physical-device'], value=phy)

        if changed:
            text = config.to_string()
            # recorded before the write, so a boot cut short after it can
            # tell the configuration was renamed, and which renames it holds
            if 'renamed' in store:
                store['renamed_config'] = {'digest': config_digest(text),
                                           'applied': applied}
                if not save_store(store):
                    logger.error('could not record the interface renames')
            try:
                write_config(config_path, text)
            except OSError as e:
                logger.critical(f'OSError {e}')
                exit(1)

        if 'renamed' in store:
            store = clear_renames(store, applied)
            if not save_store(store):
                logger.error('could not clear the interface renames')


def main():
    global debug

    argparser = argparse.ArgumentParser(
        formatter_class=argparse.RawTextHelpFormatter)
    argparser.add_argument('configfile', type=str)
    argparser.add_argument('--debug', action='store_true')
    args = argparser.parse_args()

    if args.debug:
        debug = True
        logger.setLevel(logging.DEBUG)
    else:
        logger.setLevel(logging.INFO)

    configfile = args.configfile

    # preserve vyattacfg group write access to running config
    os.setgid(get_cfg_group_id())
    os.umask(0o002)

    # log file perms are not automatic; this could be cleaner by moving to a
    # logging config file
    os.chown(vyos_log_file, 0, get_cfg_group_id())
    os.chmod(vyos_log_file,
             stat.S_IRUSR | stat.S_IWUSR | stat.S_IRGRP | stat.S_IWGRP | stat.S_IROTH)

    interface_rescan(configfile)


if __name__ == '__main__':
    main()
