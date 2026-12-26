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

from vyos.config import Config
from vyos.configdict import get_interface_dict
from vyos.configdict import is_node_changed
from vyos.configdep import called_as_dependent
from vyos.configdep import set_dependents, call_dependents
from vyos.configverify import verify_mtu_ipv6
from vyos.configverify import verify_vlan_config
from vyos import ConfigError
from vyos.vpp.config_resource_checks.capacity import ResourceCheck
from vyos.utils.assertion import assert_mac
from vyos.utils.process import is_systemd_service_active

from vyos.ifconfig import Interface
from vyos.ifconfig.vpp import VPPBondInterface
from vyos.vpp.config_deps import deps_bond_dict
from vyos.vpp.config_deps import deps_bridge_dict
from vyos.vpp.config_deps import deps_xconnect_dict
from vyos.vpp.config_verify import verify_member_conflicts
from vyos.vpp.config_verify import verify_vpp_remove_bridge_interface
from vyos.vpp.config_verify import verify_vpp_remove_xconnect_interface
from vyos.vpp.config_verify import verify_vpp_remove_interface
from vyos.vpp.config_verify import verify_vpp_interface_not_in_feature
from vyos.vpp.utils import cli_ifaces_list
from vyos.vpp.utils import vlan_members
from vyos.vpp import status as vpp_status
from vyos.vpp.interface_rollback import rollback
from vyos.vpp.interface_rollback import running_config
from vyos.vpp.state_check.interfaces import check_interfaces


def _get_bond_mode(mode_name: str) -> int:
    """Convert VyOS CLI name bonding mode to VPP compatible"""
    mode_mapping = {
        'round-robin': 1,
        'active-backup': 2,
        'xor-hash': 3,
        'broadcast': 4,
        '802.3ad': 5,
    }

    return mode_mapping.get(mode_name, 5)


def _get_bond_lb(lb_name: str) -> int:
    """Convert VyOS CLI name bonding load balance to VPP compatible"""
    lb_mapping = {
        'layer2': 0,
        'layer2+3': 2,
        'layer3+4': 1,
    }

    return lb_mapping.get(lb_name, 0)


def _interface_config(conf) -> dict:
    """Get the Bonding interface dict from the session version of conf"""
    base = ['interfaces', 'vpp', 'bonding']

    ifname, config = get_interface_dict(conf, base)
    # Added by this commit; at boot every interface is
    if not conf.exists_effective(base + [ifname]):
        config['new_interface'] = {}

    # A VLAN sub-interface inherits the parent MTU when its own is unset; set it
    # explicitly so a removed sub-interface MTU reverts to the parent instead of
    # keeping its previous value.
    if 'mtu' in config:
        for vlan in config.get('vif', {}).values():
            vlan.setdefault('mtu', config['mtu'])

    # Get pppoe-server interfaces
    config['pppoe_ifaces'] = conf.list_nodes(['service', 'pppoe-server', 'interface'])

    if not conf.exists(['vpp']) and not conf.exists(base):
        config['remove_vpp'] = True
        return config

    config['vpp_ifaces'] = cli_ifaces_list(conf, 'candidate')

    # convert values to VPP compatible
    if 'mode' in config:
        config['mode'] = _get_bond_mode(config['mode'])
    if 'hash_policy' in config:
        config['hash_policy'] = _get_bond_lb(config['hash_policy'])

    # Get 'vpp settings' config with default values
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

    iface_path = ['interfaces', 'vpp', 'bonding', ifname]
    rebuild_required_nodes = ['mode', 'hash-policy', 'mac']
    for node in rebuild_required_nodes:
        if is_node_changed(conf, iface_path + [node]):
            config.update({'rebuild_required': {}})

    config['bond_members'] = deps_bond_dict(conf)

    # Members that get detached (removed from the bond, or temporarily
    # detached and re-attached during a rebuild) keep promiscuous mode
    # enabled if they have their own VLAN (vif/vif-s) sub-interfaces
    # configured
    config['vlan_members'] = vlan_members(conf, iface_path)

    config['xconn_members'] = deps_xconnect_dict(conf)
    config['bridge_members'] = deps_bridge_dict(conf)

    return config


def get_config(config=None) -> dict:
    """Get Bonding interface configuration

    Args:
        config (vyos.config.Config, optional): The VyOS configuration dictionary
    Returns:
        dict: Bonding interface configuration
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

    if ifname in config['xconn_members']:
        for xconn_iface in config['xconn_members'][ifname]:
            set_dependents('vpp_interfaces_xconnect', conf, xconn_iface)

    # A bridge can also have a VLAN of the bond as a member
    for member, bridges in config['bridge_members'].items():
        if member == ifname or member.startswith(f'{ifname}.'):
            for bridge_iface in bridges:
                set_dependents('vpp_interfaces_bridge', conf, bridge_iface)

    # PPPoE dependency
    if any(i == ifname or i.startswith(f'{ifname}.') for i in config['pppoe_ifaces']):
        set_dependents('pppoe_server', conf)

    # NAT dependency
    if conf.exists(['vpp', 'nat', 'nat44']):
        set_dependents('vpp_nat_nat44', conf)
    if conf.exists(['vpp', 'nat', 'cgnat']):
        set_dependents('vpp_nat_cgnat', conf)

    # ACL dependency
    if conf.exists(['vpp', 'acl']):
        set_dependents('vpp_acl', conf)

    # IPFIX dependency
    if conf.exists(['vpp', 'ipfix']):
        set_dependents('vpp_ipfix', conf)

    # Static ARP dependency
    if 'static_arp' in config:
        set_dependents('static_arp', conf)

    # A copy for the rollback: call_dependents() empties the list
    config['dependents'] = list(conf.dependency_list)

    # VPP resources this change takes without restarting VPP
    config['vpp_resource_check'] = ResourceCheck.for_runtime(conf)

    return config


def verify(config):
    ifname = config['ifname']
    if 'deleted' in config and any(
        i == ifname or i.startswith(f'{ifname}.')
        for i in config.get('pppoe_ifaces', [])
    ):
        raise ConfigError(
            'Cannot remove interface: it is still in use by the PPPoE server'
        )

    if 'remove_vpp' in config:
        return None

    verify_vpp_remove_xconnect_interface(config)
    verify_vpp_remove_bridge_interface(config)

    if 'deleted' in config:
        verify_vpp_remove_interface(ifname, config.get('vpp'), match_vlans=True)
        return None

    if not is_systemd_service_active('vpp.service'):
        raise ConfigError(
            'Cannot configure VPP bonding interface: vpp.service is not running'
        )

    # Member must belong to VPP
    for iface in config.get('member', {}).get('interface', []):
        if iface not in config['vpp_ifaces']:
            raise ConfigError(f'{iface} must be a VPP interface for bonding')

        # Each interface can belong only to one bond
        bond_members = config['bond_members'][iface]
        if len(bond_members) > 1:
            raise ConfigError(
                f'Interface {iface} cannot be a member of multiple bonding interfaces: {", ".join(bond_members)}'
            )

        verify_member_conflicts(iface, config, 'bond')
        verify_vpp_interface_not_in_feature(iface, config.get('vpp'))

        if mtu := config.get('mtu'):
            mtu = int(mtu)
            max_mtu = Interface(iface).get_max_mtu()
            min_mtu = Interface(iface).get_min_mtu()
            if mtu > max_mtu:
                raise ConfigError(
                    f'Configured MTU is greater than member interface "{iface}" maximum of {max_mtu}!'
                )
            if mtu < min_mtu:
                raise ConfigError(
                    f'Configured MTU is less than member interface "{iface}" minimum of {min_mtu}!'
                )

    if 'mac' in config:
        mac = config['mac']
        try:
            assert_mac(mac, test_all_zero=False)
        except Exception:
            raise ConfigError(
                f'Cannot use {mac}: it is a multicast MAC address. Please provide a unicast MAC address.'
            )

    for vif_remove in config.get('vif_remove', []):
        vif_iface = f'{ifname}.{vif_remove}'
        if vif_iface in config.get('pppoe_ifaces', []):
            raise ConfigError(
                f'Cannot remove interface {vif_iface}: it is still in use by the PPPoE server'
            )
        verify_vpp_remove_interface(vif_iface, config.get('vpp'))

    verify_mtu_ipv6(config)
    # Validate VLAN sub-interfaces, incl. MTU against the parent
    verify_vlan_config(config)

    # VPP resources this change takes (runtime headroom check)
    if config.get('vpp_resource_check'):
        config['vpp_resource_check'].verify()


def generate(config):
    pass


def apply(config):
    if 'remove_vpp' in config:
        return None

    ifname = config.get('ifname')
    bond = VPPBondInterface(ifname, config)

    if 'deleted' in config:
        bond.remove()
        vpp_status.clear_failure(ifname)
        return None

    try:
        if 'rebuild_required' in config:
            bond.remove()
        bond.update(config)
        # The interface and its VLANs must be in VPP with the configured
        # admin state; a difference fails the commit
        check_interfaces(bond.vpp, config)

        call_dependents()

    except Exception as e:
        vpp_status.record_boot_failure(ifname, e)
        # vpp.py restores the whole previous VPP configuration itself
        if called_as_dependent():
            raise
        # A new interface has no previous version: only remove it
        if 'new_interface' in config:
            bond.remove_after_failure()
            raise
        # Restore the previous version, then fail the commit
        result = rollback(VPPBondInterface, config)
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
