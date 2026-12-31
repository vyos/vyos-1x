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

from vyos.base import Warning
from vyos.config import Config
from vyos.configdict import get_interface_dict
from vyos.configdep import called_as_dependent
from vyos.configdep import set_dependents, call_dependents
from vyos.configverify import verify_mtu_ipv6
from vyos.ifconfig import Interface
from vyos.template import is_ipv6
from vyos.utils.network import get_interfaces_by_ip
from vyos.utils.process import is_systemd_service_active

from vyos.ifconfig.vpp import VPPVXLANInterface
from vyos.vpp.config_deps import deps_bridge_dict
from vyos.vpp.config_deps import deps_xconnect_dict
from vyos.vpp.config_verify import verify_vpp_remove_bridge_interface
from vyos.vpp.config_verify import verify_vpp_remove_xconnect_interface
from vyos.vpp.config_verify import verify_vpp_tunnel_source_address
from vyos.vpp.config_verify import verify_vpp_remove_interface
from vyos.vpp.utils import cli_ethernet_with_vifs_ifaces
from vyos.vpp import status as vpp_status
from vyos.vpp.interface_rollback import rollback
from vyos.vpp.interface_rollback import running_config
from vyos.vpp.state_check.interfaces import check_interfaces


def _interface_config(conf) -> dict:
    """Get the VXLAN interface dict from the session version of conf"""
    base = ['interfaces', 'vpp', 'vxlan']

    ifname, config = get_interface_dict(conf, base)
    # Added by this commit; at boot every interface is
    if not conf.exists_effective(base + [ifname]):
        config['new_interface'] = {}

    if not conf.exists(['vpp']) and not conf.exists(base):
        config['remove_vpp'] = True
        return config

    # list of all Ethernet interfaces with vifs
    config['vpp_ether_vif_ifaces'] = cli_ethernet_with_vifs_ifaces(conf)

    config['xconn_members'] = deps_xconnect_dict(conf)
    config['bridge_members'] = deps_bridge_dict(conf)

    # Get 'vpp settings' config with default values
    config['vpp_settings'] = conf.get_config_dict(
        ['vpp', 'settings'],
        key_mangling=('-', '_'),
        get_first_key=True,
        no_tag_node_value_mangle=True,
        with_defaults=True,
    )

    # VPP config for member-in-feature checks
    config['vpp'] = conf.get_config_dict(
        ['vpp'],
        key_mangling=('-', '_'),
        get_first_key=True,
        no_tag_node_value_mangle=True,
    )

    return config


def get_config(config=None) -> dict:
    """Get VXLAN interface configuration

    Args:
        config (vyos.config.Config, optional): The VyOS configuration dictionary
    Returns:
        dict: VXLAN interface configuration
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

    if ifname in config['bridge_members']:
        for bridge_iface in config['bridge_members'][ifname]:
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

    verify_vpp_remove_xconnect_interface(config)
    verify_vpp_remove_bridge_interface(config)

    if 'deleted' in config:
        verify_vpp_remove_interface(config['ifname'], config['vpp'])
        return None

    if not is_systemd_service_active('vpp.service'):
        raise ConfigError(
            'Cannot configure VPP vxlan interface: vpp.service is not running'
        )

    required_keys = {'source_address', 'remote', 'vni'}
    if not all(key in config for key in required_keys):
        missing_keys = required_keys - set(config.keys())
        raise ConfigError(
            f"Required options are missing: {', '.join(missing_keys).replace('_', '-')}"
        )

    # verify source address and remote address
    verify_vpp_tunnel_source_address(config)
    if config.get('source_address') == config.get('remote'):
        raise ConfigError('Remote address must not be the same as source address')

    # VXLAN adds at least an overhead of 50 bytes - we need to check the
    # underlying device if our VXLAN package is not going to be fragmented!
    source_address = config['source_address']
    vxlan_overhead = 50
    if is_ipv6(source_address):
        # IPv6 adds an extra 20 bytes overhead because the IPv6 header is 20
        # bytes larger than the IPv4 header - assuming no extra options are
        # in use.
        vxlan_overhead += 20

    # The source interface may be in a VRF - search all of them, like
    # verify_vpp_tunnel_source_address() does
    ifaces_with_ip = get_interfaces_by_ip(source_address, include_vrf=True)
    vpp_ifaces = config['vpp_ether_vif_ifaces']
    matching_iface = next((iface for iface in ifaces_with_ip if iface in vpp_ifaces))

    lower_mtu = Interface(matching_iface).get_mtu()
    if lower_mtu < (int(config['mtu']) + vxlan_overhead):
        Warning(
            f'Underlying device MTU is too small ({lower_mtu} bytes) '
            f'for VXLAN overhead ({vxlan_overhead} bytes!)'
        )

    verify_mtu_ipv6(config)

    # VPP resources this change takes (runtime headroom check)
    if config.get('vpp_resource_check'):
        config['vpp_resource_check'].verify()


def generate(config):
    pass


def apply(config):
    if 'remove_vpp' in config:
        return None

    ifname = config.get('ifname')
    vxlan = VPPVXLANInterface(ifname, config)

    if 'deleted' in config:
        vxlan.remove()
        vpp_status.clear_failure(ifname)
        return None

    try:
        vxlan.remove()
        vxlan.update(config)
        # The interface must be in VPP with the configured
        # admin state; a difference fails the commit
        check_interfaces(vxlan.vpp, config)
        call_dependents()
    except Exception as e:
        vpp_status.record_boot_failure(ifname, e)
        # vpp.py restores the whole previous VPP configuration itself
        if called_as_dependent():
            raise
        # A new interface has no previous version: only remove it
        if 'new_interface' in config:
            vxlan.remove_after_failure()
            raise
        # Restore the previous version, then fail the commit
        result = rollback(VPPVXLANInterface, config)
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
