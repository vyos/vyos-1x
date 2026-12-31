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

"""Keep the running ACL, NAT, bridge etc. in VPP if their change is refused.

VPP loses them when an interface is recreated or VPP is restarted.
"""

from vyos.config import Config
from vyos.configdep import clear_dependents
from vyos.configsource import ConfigSourceTree
from vyos.vpp import status as vpp_status


def unchanged_config(conf) -> Config:
    """Config with the running version on both sides: scripts see no changes"""
    running = conf.get_config_tree(effective=True)
    return Config(
        config_source=ConfigSourceTree(running_ct=running, session_ct=running)
    )


def store_running_dependents(config: dict, conf, set_running) -> None:
    """Store the dependents set by set_running() for the running configuration"""
    called = getattr(conf, 'scripts_called', [])
    running_conf = unchanged_config(conf)
    # Do not run again what already ran in this commit, also not as a dependent
    # of a dependent: an ACL deleted in this commit would return to VPP.
    # run_conditionally() skips the scripts in commit_scripts
    running_conf.commit_scripts = list(called)
    set_running(running_conf)
    # Not PPPoE: it restarts only if it sees the interface change
    config['running_dependents'] = [
        d
        for d in running_conf.dependency_list
        if d.__name__.startswith('vpp_') and d.__name__ not in called
    ]
    # Those that also change in this commit
    commit_scripts = getattr(conf, 'commit_scripts', [])
    config['pending_dependents'] = [
        d for d in config['running_dependents'] if d.__name__ in commit_scripts
    ]
    # A dependent with its own dependents would run all that is left in the list
    clear_dependents(running_conf)
    # Point call_dependents() back to the list of conf
    clear_dependents(conf)


def run_dependents(dependents: list) -> list[str]:
    """Run all dependents, also after one fails; return their errors"""
    errors = []
    for dependent in dependents:
        try:
            dependent()
        except Exception as e:  # pylint: disable=broad-exception-caught
            errors.append(
                f'dependent {dependent.__name__}: {vpp_status.unwrap_error(e)}'
            )
    return errors


def apply_running_dependents(config: dict) -> None:
    """Put the running ACL, NAT, bridge etc. back after VPP lost them

    Needed for those that also change in this commit: call_dependents() skips
    them, and if their change is refused later, VPP is left without them.
    """
    # Only logged: the change itself may still be applied
    for error in run_dependents(config.get('pending_dependents', [])):
        vpp_status.log.warning(
            f'{config.get("ifname", "vpp")}: cannot apply the running '
            f'configuration: {error}'
        )
