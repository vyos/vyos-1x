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

from vyos import ConfigError
from vyos.vpp.config_resource_checks.capacity import ResourceCheck

from vyos.config import Config
from vyos.configdict import get_interface_dict
from vyos.configverify import verify_mtu_parent
from vyos.configverify import verify_vlan_config
from vyos.configdep import called_as_dependent
from vyos.configdep import set_dependents, call_dependents
from vyos.utils.process import is_systemd_service_active

from vyos.ifconfig.vpp import VPPLoopbackInterface
from vyos.vpp.config_deps import deps_bridge_dict
from vyos.vpp.config_verify import verify_vpp_remove_bridge_interface
from vyos.vpp.config_verify import verify_vpp_remove_interface
from vyos.vpp import status as vpp_status
from vyos.vpp.interface_rollback import rollback
from vyos.vpp.interface_rollback import running_config
from vyos.vpp.state_check.interfaces import check_interfaces

# MTU VPP creates a loopback with when none is configured
VPP_LOOPBACK_DEFAULT_MTU = 9000


def _interface_config(conf) -> dict:
    """Get the Loopback interface dict from the session version of conf"""
    base = ['interfaces', 'vpp', 'loopback']

    ifname, config = get_interface_dict(conf, base)
    # Added by this commit; at boot every interface is
    if not conf.exists_effective(base + [ifname]):
        config['new_interface'] = {}

    if not conf.exists(['vpp']) and not conf.exists(base):
        config['remove_vpp'] = True
        return config

    # A VLAN sub-interface inherits the parent MTU when its own is unset; set it
    # explicitly so a removed sub-interface MTU reverts to the parent instead of
    # keeping its previous value.
    if 'mtu' in config:
        for vlan in config.get('vif', {}).values():
            vlan.setdefault('mtu', config['mtu'])

    # Get 'vpp settings' config
    config['vpp_settings'] = conf.get_config_dict(
        ['vpp', 'settings'],
        key_mangling=('-', '_'),
        get_first_key=True,
        no_tag_node_value_mangle=True,
    )

    # VPP config for member-in-feature checks
    config['vpp'] = conf.get_config_dict(
        ['vpp'],
        key_mangling=('-', '_'),
        get_first_key=True,
        no_tag_node_value_mangle=True,
    )

    config['bridge_members'] = deps_bridge_dict(conf)

    return config


def get_config(config=None) -> dict:
    """Get Loopback interface configuration

    Args:
        config (vyos.config.Config, optional): The VyOS configuration dictionary
    Returns:
        dict: Loopback interface configuration
    """
    conf = config if config else Config()

    config = _interface_config(conf)
    if 'remove_vpp' in config:
        return config

    # The version before this commit, to go back to if the change fails
    if 'new_interface' not in config and 'deleted' not in config:
        config['previous'] = _interface_config(running_config(conf))

    # Dependency
    ifname = config['ifname']

    # Bridge: reattach this loopback (BVI) or its VLANs after it is recreated
    for member, bridges in config['bridge_members'].items():
        if member == ifname or member.startswith(f'{ifname}.'):
            for bridge_iface in bridges:
                set_dependents('vpp_interfaces_bridge', conf, bridge_iface)

    # NAT dependency
    if conf.exists(['vpp', 'nat', 'nat44']):
        set_dependents('vpp_nat_nat44', conf)
    if conf.exists(['vpp', 'nat', 'cgnat']):
        set_dependents('vpp_nat_cgnat', conf)

    # ACL dependency
    if conf.exists(['vpp', 'acl']):
        set_dependents('vpp_acl', conf)

    # Static ARP dependency
    if 'static_arp' in config:
        set_dependents('static_arp', conf)

    # A copy for the rollback: call_dependents() empties the list
    config['dependents'] = list(conf.dependency_list)

    # VPP resources this change takes without restarting VPP
    config['vpp_resource_check'] = ResourceCheck.for_runtime(conf)

    return config


def verify(config):
    # No need to verify anything if vpp is removed
    if 'remove_vpp' in config:
        return None

    verify_vpp_remove_bridge_interface(config)

    if 'deleted' in config:
        verify_vpp_remove_interface(config['ifname'], config['vpp'], match_vlans=True)
        return None

    if not is_systemd_service_active('vpp.service'):
        raise ConfigError(
            'Cannot configure VPP loopback interface: vpp.service is not running'
        )

    for vif_remove in config.get('vif_remove', []):
        vif_iface = f'{config["ifname"]}.{vif_remove}'
        verify_vpp_remove_interface(vif_iface, config['vpp'])

    # Validate VLAN sub-interfaces, incl. MTU against the parent
    verify_vlan_config(config)

    # verify_vlan_config() skips the VLAN MTU check when the parent has no MTU.
    # Without a configured MTU the loopback has VPP's default; check VLAN MTUs
    # against that instead.
    if 'mtu' not in config:
        for vlan in config.get('vif', {}).values():
            verify_mtu_parent(vlan, {'mtu': VPP_LOOPBACK_DEFAULT_MTU})

    # VPP resources this change takes (runtime headroom check)
    if config.get('vpp_resource_check'):
        config['vpp_resource_check'].verify()

    return None


def generate(config):
    pass


def apply(config):
    if 'remove_vpp' in config:
        return None

    ifname = config.get('ifname')
    loopback = VPPLoopbackInterface(ifname, config)

    if 'deleted' in config:
        loopback.remove()
        vpp_status.clear_failure(ifname)
        return

    try:
        loopback.remove()
        loopback.update(config)
        # The interface and its VLANs must be in VPP with the configured
        # admin state; a difference fails the commit
        check_interfaces(loopback.vpp, config)
        call_dependents()
    except Exception as e:
        vpp_status.record_boot_failure(ifname, e)
        # vpp.py restores the whole previous VPP configuration itself
        if called_as_dependent():
            raise
        # A new interface has no previous version: only remove it
        if 'new_interface' in config:
            loopback.remove_after_failure()
            raise
        # Restore the previous version, then fail the commit
        result = rollback(VPPLoopbackInterface, config)
        raise ConfigError(f'{vpp_status.unwrap_error(e)}. {result}') from e
    vpp_status.clear_failure(ifname)

    return None


if __name__ == '__main__':
    try:
        c = get_config()
        verify(c)
        generate(c)
        apply(c)
    except ConfigError as e:
        print(e)
        exit(1)
