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

"""Return a VPP interface to its previous configuration in the same commit.

'interfaces vpp' scripts build the previous version in get_config() and
call rollback() from apply() when a change fails. A crash of VPP or a failed
vpp.py is handled by vpp-failure-handler.service instead.
"""

from vyos.config import Config
from vyos.configsource import ConfigSourceTree
from vyos.vpp import status as vpp_status
from vyos.vpp.state_check.interfaces import check_interfaces


def running_config(conf) -> Config:
    """Config for reading the version before this commit

    Running and session are swapped, so the code that reads the new
    configuration reads the running one instead.
    """
    return Config(
        config_source=ConfigSourceTree(
            running_ct=conf.get_config_tree(),
            session_ct=conf.get_config_tree(effective=True),
        )
    )


def _apply_previous(interface_class, config: dict) -> list[str]:
    """Create the interface again as it was; return the errors of its dependents"""
    previous = config['previous']
    # A new object: it takes its settings from the config it is created with
    interface = interface_class(config['ifname'], previous)
    interface.remove()
    interface.update(previous)
    check_interfaces(interface.vpp, previous)
    # Dependents, e.g. a bridge or NAT, are applied with the configuration being
    # committed, not the previous one: their own changes must not be lost
    errors = []
    for dependent in config['dependents']:
        # One that fails must not stop the others
        try:
            dependent()
        except Exception as e:
            errors.append(
                f'dependent {dependent.__name__}: {vpp_status.unwrap_error(e)}'
            )
    return errors


def rollback(interface_class, config: dict) -> str:
    """Apply the previous version of an interface; return the result as text"""
    ifname = config['ifname']
    try:
        errors = _apply_previous(interface_class, config)
    except Exception as e:
        result = (
            f'{ifname}: failed to return to the previous configuration: '
            f'{vpp_status.unwrap_error(e)}'
        )
        # Only logged: 'show vpp status' finds a missing interface by itself
        vpp_status.log.error(result)
        return result

    vpp_status.clear_failure(ifname)
    result = f'{ifname} was returned to its previous configuration'
    if errors:
        result += f', but these failed: {". ".join(errors)}'
        vpp_status.log.error(result)
    else:
        vpp_status.log.warning(f'{ifname}: new configuration failed, previous restored')
    return result
